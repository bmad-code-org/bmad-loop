import contextlib
import dataclasses
import errno
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath
from unittest import mock

import pytest
from conftest import (
    NUL_PATH_RESOLVE_FAULTS,
    RENDER_PROBE_HALT_BODY,
    RENDER_PROBE_OK_BODY,
    RENDER_PROBE_TRACEBACK_BODY,
    RENDERER_SCRIPT_IMPORTING_SIBLING,
    RENDERER_STUB_SKILL_MD,
    git,
    install_build_auto_skill,
    install_build_auto_v7_skill,
    install_dev_shim,
    install_render_probe_fixture,
    nested_repo_root_paths,
    refuse_to_resolve,
    render_probe_stub_skill_md,
    windows_relay_builder,
    write_script_launcher,
)

import bmad_loop.install as install_mod
import bmad_loop.worktree_flow as worktree_flow_mod
from bmad_loop import verify
from bmad_loop.adapters.profile import ProfileError, get_profile
from bmad_loop.checks import Finding
from bmad_loop.install import (
    BASE_SKILLS,
    BMAD_DIR,
    BMAD_FLOOR_TEXT,
    BMAD_SCRIPTS_SEED_REL,
    CENTRAL_CONFIG_REL,
    CUSTOMIZE_DIR,
    DEV_BASE_SKILLS,
    DEV_PRIMITIVE_LEGACY,
    DEV_PRIMITIVE_MARKERS,
    DEV_PRIMITIVE_NEW,
    MODULE_SKILLS,
    RENDER_DIR_REL,
    RENDERER_CONFIG_UTILS_REL,
    RENDERER_ENTRY_REL,
    RENDERER_SCRIPT_REL,
    REVIEW_FLOOR_TEXT,
    SNAPSHOT_TOKEN_RE,
    _absent_renderer_sources,
    _copy_traversable,
    _is_dev_primitive_shim,
    _register_hooks,
    _render_path_unmapper,
    _shield_undo_extension,
    _worktree_local_exclude,
    dev_primitive_or_default,
    dev_primitive_warnings,
    dev_renderer_probe,
    install_into,
    merge_hooks,
    missing_base_skills,
    missing_stories_support,
    provision_worktree,
    registered_relay_interpreters,
    registered_relay_paths,
    relay_executable,
    relay_registered,
    renderer_stub_resolved,
    resolve_dev_primitive,
    resolve_review_layers,
    strip_relay_hooks,
)
from bmad_loop.worktree_flow import (
    _bmad_scripts_seed_incomplete,
    _central_config_seed_incomplete,
    _reconcile_tracked_patterns,
    _seed_bmad_tree,
    base_skills_seed_incomplete,
    module_skills_seed_undelivered,
    provision_roots,
    worktree_seed_undelivered,
)


def _install_skills(root, tree, catalog):
    """Lay down stubs of exactly ``catalog`` ({skill: (marker, ...)}) under root/tree.

    Takes the catalog explicitly so a test can build one precise upstream topology
    (e.g. the v6.10.0 shape: no `bmad-review`, no verification-gap) rather than the
    everything-installed superset."""
    for skill, markers in catalog.items():
        d = root / tree / skill
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(f"# {skill}\n", encoding="utf-8")
        for marker in markers:
            (d / marker).write_text("x\n", encoding="utf-8")


def _install_base_skills(root, tree=".claude/skills"):
    """Lay down stubs of the non-bundled upstream skills the orchestrator drives.

    ⚠ `BASE_SKILLS` is the copy-if-present WORKTREE catalog, so it names BOTH dev
    primitive eras — a tree built from it therefore RESOLVES to `bmad-build-auto`
    (`resolve_dev_primitive` prefers the new name). A test that pokes at the
    `bmad-dev-auto/` dir laid down here is poking at a directory nothing reads.
    Use :func:`_era_catalog` for a scaffold that pins one era."""
    _install_skills(root, tree, BASE_SKILLS)


def _era_catalog(primitive):
    """`DEV_BASE_SKILLS` with its dev-primitive entry re-keyed to ``primitive``.

    DEV_BASE_SKILLS is keyed on the LEGACY name because it doubles as the "lay down a
    pre-rename install" catalog, so a post-rename scaffold needs the same content
    under the new one. Derived rather than restated, so a newly required marker or
    review hunter reaches both eras instead of only the one someone remembered."""
    return {
        primitive: DEV_PRIMITIVE_MARKERS,
        **{k: v for k, v in DEV_BASE_SKILLS.items() if k != DEV_PRIMITIVE_LEGACY},
    }


def _wt_private_exclude(wt):
    """The file the git-add shield writes: the exclude in the worktree's OWN
    gitdir (`.git/worktrees/<id>/info/exclude`), never the repo-wide one (#384).

    Asked of git rather than composed from `.git/worktrees/<basename>`: git
    appends a disambiguating number when the basename is already taken, so a
    hand-built path is right only by luck."""
    return Path(git(wt, "rev-parse", "--absolute-git-dir")) / "info" / "exclude"


def _is_unset(args):
    """Does this `git_bytes` argv unset a key, in ANY of git's spellings?

    A PREFIX test rather than `"--unset" in args`, and the reason is a trap this
    suite walked into: `args` is a tuple, so membership is exact-token, and switching
    the production spelling from `--unset` to `--unset-all` silently stopped four
    fakes from matching. Two were assertions and failed loudly; the other two were
    TRIPWIRES, which simply went quiet — a tripwire that no longer matches passes
    exactly like a gate that works, and it takes the ablations built on it down with
    it.
    """
    return any(a.startswith("--unset") for a in args)


def _installed_relay_suffix(event: str) -> str:
    """Expected installed entry point and canonical relay event on this host."""
    name = "bmad-loop.exe" if os.name == "nt" else "bmad-loop"
    return f"{name} relay {event}"


def _assert_installed_relay(command: str, event: str) -> None:
    """Exactly `[exe, "relay", event]` with a real, absolute, executable entry point.

    Parsed here with shlex, never through `relay_executable_text`: a harness must
    not depend on the artifact it validates. init's commands carry no backslashes
    (#773), so POSIX-mode splitting reads every host's spelling.
    """
    parts = shlex.split(command)
    assert len(parts) == 3 and parts[1:] == ["relay", event], command
    executable = Path(parts[0])
    assert executable.is_absolute(), command
    assert executable.name in {"bmad-loop", "bmad-loop.exe"}, command
    assert executable.is_file() and os.access(executable, os.X_OK), command


def _registrations(profile, command="python3 /x/.bmad-loop/bmad_loop_hook.py {event}"):
    return {
        native: command.format(event=canonical)
        for native, canonical in profile.hooks.events.items()
    }


def test_merge_hooks_adds_all_events():
    profile = get_profile("claude")
    settings, changed = merge_hooks({}, _registrations(profile), profile.hooks.dialect)
    assert changed
    assert set(profile.hooks.events) <= set(settings["hooks"])


@pytest.mark.parametrize(
    "name",
    [
        "claude",
        "copilot",  # the bare-handler shape must still dedupe on a re-run
        "antigravity",  # keyed by hook NAME ("bmad-loop"), flat Stop handler
    ],
)
def test_merge_hooks_idempotent(name):
    profile = get_profile(name)
    settings, _ = merge_hooks({}, _registrations(profile), profile.hooks.dialect)
    again, changed = merge_hooks(settings, _registrations(profile), profile.hooks.dialect)
    assert not changed
    container = install_mod.hook_event_container(again, profile.hooks.dialect)
    for event in profile.hooks.events:
        assert len(container[event]) == 1


def test_merge_hooks_preserves_existing():
    profile = get_profile("claude")
    existing = {
        "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo hi"}]}]},
        "permissions": {"allow": ["Bash(ls)"]},
    }
    settings, changed = merge_hooks(existing, _registrations(profile), profile.hooks.dialect)
    assert changed
    assert settings["permissions"] == {"allow": ["Bash(ls)"]}
    commands = [
        handler["command"] for matcher in settings["hooks"]["Stop"] for handler in matcher["hooks"]
    ]
    assert "echo hi" in commands
    assert any("bmad_loop_hook" in c for c in commands)


def test_init_migrates_legacy_relay_and_preserves_user_hook(tmp_path):
    profile = get_profile("claude")
    config = tmp_path / profile.hooks.config_path
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "python3 /old/.bmad-loop/bmad_loop_hook.py Stop",
                                },
                                {"type": "command", "command": "make lint"},
                            ]
                        }
                    ]
                }
            }
        )
    )
    assert install_into(tmp_path, skills=False) == 0
    migrated = config.read_bytes()
    commands = [
        hook["command"]
        for group in json.loads(migrated)["hooks"]["Stop"]
        for hook in group["hooks"]
    ]
    assert commands.count("make lint") == 1
    relays = [command for command in commands if command != "make lint"]
    assert len(relays) == 1
    _assert_installed_relay(relays[0], "Stop")
    assert install_into(tmp_path, skills=False) == 0
    assert config.read_bytes() == migrated


def test_init_does_not_treat_mention_of_old_script_as_managed(tmp_path):
    profile = get_profile("claude")
    config = tmp_path / profile.hooks.config_path
    config.parent.mkdir(parents=True)
    user_command = "echo bmad_loop_hook.py Stop"
    config.write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": user_command}]}]}})
    )
    assert install_into(tmp_path, skills=False) == 0
    commands = [
        hook["command"]
        for group in json.loads(config.read_text())["hooks"]["Stop"]
        for hook in group["hooks"]
    ]
    assert user_command in commands
    assert any(command.endswith(_installed_relay_suffix("Stop")) for command in commands)


@pytest.mark.parametrize(
    "old_command",
    [
        'uv run --no-project python "$CLAUDE_PROJECT_DIR"/.bmad-loop/bmad_loop_hook.py Stop',
        r"uv run --no-project python C:\work\.bmad-loop\bmad_loop_hook.py Stop",
    ],
)
def test_init_migrates_windows_legacy_relay_on_posix(tmp_path, old_command):
    profile = get_profile("claude")
    config = tmp_path / profile.hooks.config_path
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": old_command}]}]}})
    )
    assert install_into(tmp_path, skills=False) == 0
    commands = [
        hook["command"]
        for group in json.loads(config.read_text())["hooks"]["Stop"]
        for hook in group["hooks"]
    ]
    assert old_command not in commands
    assert len(commands) == 1
    _assert_installed_relay(commands[0], "Stop")


@pytest.mark.parametrize(
    "stale_command",
    [
        r"C:\old\bin\bmad-loop.exe relay Stop",
        "/old/bin/bmad-loop relay Stop",
        r'"C:\Program Files\bmad-loop\bmad-loop.exe" relay Stop',
        "'/opt/bmad loop/bin/bmad-loop' relay Stop",
    ],
    ids=["windows", "posix", "windows-quoted", "posix-quoted"],
)
def test_init_replaces_installed_relay_from_either_os(tmp_path, stale_command):
    profile = get_profile("claude")
    config = tmp_path / profile.hooks.config_path
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "hooks": [
                                {"type": "command", "command": stale_command},
                                {"type": "command", "command": "make lint"},
                            ]
                        }
                    ]
                }
            }
        )
    )

    assert install_into(tmp_path, skills=False) == 0
    commands = [
        hook["command"]
        for group in json.loads(config.read_text())["hooks"]["Stop"]
        for hook in group["hooks"]
    ]
    assert commands.count("make lint") == 1
    assert stale_command not in commands
    assert len(commands) == 2
    _assert_installed_relay(next(c for c in commands if c != "make lint"), "Stop")


@pytest.mark.parametrize(
    "stale_command,expected_path",
    [
        (r"C:\old\bin\bmad-loop.exe relay Stop", r"C:\old\bin\bmad-loop.exe"),
        ("/old/bin/bmad-loop relay Stop", "/old/bin/bmad-loop"),
    ],
    ids=["windows", "posix"],
)
def test_registered_relay_paths_reads_installed_relay_from_either_os(
    tmp_path, stale_command, expected_path
):
    config = {
        "hooks": {
            "Stop": [
                {"hooks": [{"type": "command", "command": stale_command}]},
                {"hooks": [{"type": "command", "command": "make lint"}]},
            ]
        }
    }
    paths = registered_relay_paths(config, "claude-settings-json", ["Stop"], tmp_path)
    assert [str(path).replace("\\", "/") for path, _ in paths] == [expected_path.replace("\\", "/")]
    # The spelling is the registered text, which `Path` would normalize on Windows.
    assert [spelling for _, spelling in paths] == [expected_path]


_RELAY_EXE = "/opt/bmad/bin/bmad-loop"
_FLAT_DIALECTS = {"copilot-settings-json", "antigravity-hooks-json"}


def _relay_handler(profile, command, handler_type="command"):
    """One handler in the profile's own shape: flat for copilot/agy, nested otherwise."""
    item = {"type": handler_type, "command": command}
    return item if profile.hooks.dialect in _FLAT_DIALECTS else {"hooks": [item]}


def _hook_config(profile, handlers_by_native):
    key = (
        install_mod.ANTIGRAVITY_HOOK_GROUP
        if profile.hooks.dialect == "antigravity-hooks-json"
        else "hooks"
    )
    return {key: handlers_by_native}


def _native_for(profile, canonical):
    return next(native for native, event in profile.hooks.events.items() if event == canonical)


def _registered(profile, config):
    return relay_registered(config, profile.hooks.dialect, profile.hooks.events)


@pytest.mark.parametrize("name", ["claude", "codex", "gemini", "copilot", "antigravity"])
def test_relay_registered_after_fresh_init(tmp_path, name):
    profile = get_profile(name)
    assert install_into(tmp_path, clis=(name,), skills=False) == 0
    config = json.loads((tmp_path / profile.hooks.config_path).read_text())
    assert _registered(profile, config)


@pytest.mark.parametrize("name", ["claude", "copilot", "antigravity"])
def test_relay_registered_accepts_command_stop(name):
    profile = get_profile(name)
    stop = _native_for(profile, "Stop")
    config = _hook_config(profile, {stop: [_relay_handler(profile, f"{_RELAY_EXE} relay Stop")]})
    assert _registered(profile, config)


def test_fresh_claude_init_registers_the_notification_relay(tmp_path):
    """DW-348: claude's parked-session signals ride one unfiltered `Notification`
    relay reporting the canonical carrier; the subtype is forwarded in the
    payload, so no per-subtype registration exists."""
    assert install_into(tmp_path, clis=("claude",), skills=False) == 0
    config = json.loads((tmp_path / ".claude/settings.json").read_text())
    (handler,) = config["hooks"]["Notification"]
    (item,) = handler["hooks"]
    assert item["command"].endswith(" relay Notification")


def test_relay_registered_without_the_notification_relay(tmp_path):
    """An install that predates DW-348 has no `Notification` relay; registration
    still holds ("other events need not be present") and the project simply runs
    without hook-reported parked signals until it is re-initialized."""
    profile = get_profile("claude")
    assert install_into(tmp_path, clis=("claude",), skills=False) == 0
    config = json.loads((tmp_path / profile.hooks.config_path).read_text())
    del config["hooks"]["Notification"]
    assert _registered(profile, config)


@pytest.mark.parametrize("name", ["claude", "codex", "gemini", "copilot", "antigravity"])
def test_missing_relay_events_is_empty_after_fresh_init(tmp_path, name):
    profile = get_profile(name)
    assert install_into(tmp_path, clis=(name,), skills=False) == 0
    config = json.loads((tmp_path / profile.hooks.config_path).read_text(encoding="utf-8"))
    events = profile.hooks.events
    assert install_mod.missing_relay_events(config, profile.hooks.dialect, events) == []


def test_missing_relay_events_names_unregistered_and_mislabelled_natives():
    """A config written before claude mapped `StopFailure` lacks it; a relay under
    a mapped native that reports a different canonical event does not count, and
    neither does a non-executed (`prompt`) handler."""
    profile = get_profile("claude")
    events = profile.hooks.events
    config = _hook_config(
        profile,
        {
            "Stop": [_relay_handler(profile, f"{_RELAY_EXE} relay Stop")],
            "SessionStart": [_relay_handler(profile, f"{_RELAY_EXE} relay SessionEnd")],
            "PreCompact": [
                _relay_handler(profile, f"{_RELAY_EXE} relay PreCompact", handler_type="prompt")
            ],
        },
    )
    missing = install_mod.missing_relay_events(config, profile.hooks.dialect, events)
    assert missing == [native for native in events if native != "Stop"]


@pytest.mark.parametrize("kind", ["Notification", "PermissionPrompt", "IdlePrompt", "QuotaPrompt"])
def test_parked_kind_relay_commands_are_managed(kind):
    """A profile may map a native event straight to a parked kind (DW-348); its
    `relay <kind>` command must read as managed so init dedups and strips it like
    every other relay rather than piling up a second copy per re-init."""
    assert install_mod._relay_canonical_event(f"{_RELAY_EXE} relay {kind}") == kind
    assert install_mod._relay_command(f"{_RELAY_EXE} relay {kind}")


@pytest.mark.parametrize("name", ["claude", "copilot"])
def test_relay_registered_refuses_session_start_only(name):
    profile = get_profile(name)
    start = _native_for(profile, "SessionStart")
    config = _hook_config(
        profile, {start: [_relay_handler(profile, f"{_RELAY_EXE} relay SessionStart")]}
    )
    assert not _registered(profile, config)


@pytest.mark.parametrize("name", ["claude", "copilot", "antigravity"])
def test_relay_registered_refuses_wrong_canonical_on_stop(name):
    profile = get_profile(name)
    stop = _native_for(profile, "Stop")
    config = _hook_config(
        profile, {stop: [_relay_handler(profile, f"{_RELAY_EXE} relay SessionEnd")]}
    )
    assert not _registered(profile, config)


@pytest.mark.parametrize("name", ["claude", "copilot"])
def test_relay_registered_refuses_wrong_canonical_elsewhere(name):
    # A SessionStart firing `relay Stop` completes every session at launch.
    profile = get_profile(name)
    stop, start = _native_for(profile, "Stop"), _native_for(profile, "SessionStart")
    config = _hook_config(
        profile,
        {
            stop: [_relay_handler(profile, f"{_RELAY_EXE} relay Stop")],
            start: [_relay_handler(profile, f"{_RELAY_EXE} relay Stop")],
        },
    )
    assert not _registered(profile, config)


@pytest.mark.parametrize("name", ["claude", "copilot", "antigravity"])
def test_non_command_stop_relay_is_unregistered_and_merge_adds_command(name):
    profile = get_profile(name)
    stop = _native_for(profile, "Stop")
    registrations = {
        native: f"{_RELAY_EXE} relay {canonical}"
        for native, canonical in profile.hooks.events.items()
    }
    prompt = _relay_handler(profile, registrations[stop], handler_type="prompt")
    config = _hook_config(profile, {stop: [prompt]})
    assert not _registered(profile, config)

    config, changed = merge_hooks(config, registrations, profile.hooks.dialect)
    assert changed
    handlers = install_mod.hook_event_container(config, profile.hooks.dialect)[stop]
    assert prompt in handlers
    executed = [
        item
        for handler in handlers
        for item in (handler["hooks"] if "hooks" in handler else [handler])
        if item["type"] == "command"
    ]
    assert [item["command"] for item in executed] == [registrations[stop]]
    assert _registered(profile, config)
    _, changed = merge_hooks(config, registrations, profile.hooks.dialect)
    assert not changed


def _correct_config(profile):
    """Every mapped native running its own correct relay, in the profile's shape."""
    return _hook_config(
        profile,
        {
            native: [_relay_handler(profile, command)]
            for native, command in _registrations(profile, f"{_RELAY_EXE} relay {{event}}").items()
        },
    )


_LEGACY_STOP = "python3 /p/.bmad-loop/bmad_loop_hook.py Stop"


@pytest.mark.parametrize(
    "name,native,command",
    [
        ("claude", "SubagentStop", f"{_RELAY_EXE} relay Stop"),
        ("claude", "UserPromptSubmit", f"{_RELAY_EXE} relay Stop"),
        ("copilot", "userPromptSubmitted", f"{_RELAY_EXE} relay Stop"),
        ("antigravity", "PreToolUse", f"{_RELAY_EXE} relay Stop"),
        ("claude", "UserPromptSubmit", f"{_RELAY_EXE} relay SessionStart"),
        ("claude", "SubagentStop", _LEGACY_STOP),
    ],
    ids=["subagent-stop", "user-prompt", "copilot-flat", "agy-flat", "disagrees", "legacy"],
)
def test_hazardous_relay_under_unmapped_native_is_refused_and_merge_strips_it(
    name, native, command
):
    """DW-409: a managed relay under a native the profile does not map, reporting
    Stop or a canonical event the profile maps from another native, fires on the
    wrong event. `relay_registered` refuses it and `merge_hooks` repairs it."""
    profile = get_profile(name)
    assert native not in profile.hooks.events
    config = _correct_config(profile)
    container = install_mod.hook_event_container(config, profile.hooks.dialect)
    assert _registered(profile, config)
    container[native] = [_relay_handler(profile, command)]
    assert not _registered(profile, config)

    registrations = _registrations(profile, f"{_RELAY_EXE} relay {{event}}")
    config, changed = merge_hooks(config, registrations, profile.hooks.dialect)
    assert changed
    container = install_mod.hook_event_container(config, profile.hooks.dialect)
    assert native not in container
    assert container == install_mod.hook_event_container(
        _correct_config(profile), profile.hooks.dialect
    )
    assert _registered(profile, config)
    _, changed = merge_hooks(config, registrations, profile.hooks.dialect)
    assert not changed


def test_relay_reporting_an_unmapped_canonical_under_an_unmapped_native_is_kept():
    """It may be an alias profile's registration in a shared config file."""
    profile = get_profile("codex")
    assert "PreCompact" not in profile.hooks.events
    assert "PreCompact" not in profile.hooks.events.values()
    config = _correct_config(profile)
    config["hooks"]["PreCompact"] = [_relay_handler(profile, f"{_RELAY_EXE} relay PreCompact")]
    before = json.loads(json.dumps(config))
    assert _registered(profile, config)

    config, changed = merge_hooks(
        config, _registrations(profile, f"{_RELAY_EXE} relay {{event}}"), profile.hooks.dialect
    )
    assert not changed
    assert config == before


def test_unmapped_strip_keeps_a_user_command_beside_the_relay():
    profile = get_profile("claude")
    user = {"type": "command", "command": "make lint"}
    relay = {"type": "command", "command": f"{_RELAY_EXE} relay Stop"}
    config = _correct_config(profile)
    config["hooks"]["SubagentStop"] = [{"hooks": [user, relay]}]
    assert not _registered(profile, config)

    registrations = _registrations(profile, f"{_RELAY_EXE} relay {{event}}")
    config, changed = merge_hooks(config, registrations, profile.hooks.dialect)
    assert changed
    assert config["hooks"]["SubagentStop"] == [{"hooks": [user]}]
    assert _registered(profile, config)
    _, changed = merge_hooks(config, registrations, profile.hooks.dialect)
    assert not changed


@pytest.mark.parametrize("grouped", [True, False], ids=["one-matcher", "two-matchers"])
def test_unmapped_strip_removes_only_the_hazardous_relay(grouped):
    """codex maps no Notification, so that relay may be an alias's; Stop never is."""
    profile = get_profile("codex")
    stop = {"type": "command", "command": f"{_RELAY_EXE} relay Stop"}
    notification = {"type": "command", "command": f"{_RELAY_EXE} relay Notification"}
    config = _correct_config(profile)
    config["hooks"]["SubagentStop"] = (
        [{"hooks": [stop, notification]}]
        if grouped
        else [{"hooks": [stop]}, {"hooks": [notification]}]
    )
    assert not _registered(profile, config)

    registrations = _registrations(profile, f"{_RELAY_EXE} relay {{event}}")
    config, changed = merge_hooks(config, registrations, profile.hooks.dialect)
    assert changed
    assert config["hooks"]["SubagentStop"] == [{"hooks": [notification]}]
    assert _registered(profile, config)
    _, changed = merge_hooks(config, registrations, profile.hooks.dialect)
    assert not changed


def test_non_command_relay_under_unmapped_native_never_runs():
    profile = get_profile("claude")
    config = _correct_config(profile)
    config["hooks"]["SubagentStop"] = [
        _relay_handler(profile, f"{_RELAY_EXE} relay Stop", handler_type="prompt")
    ]
    assert _registered(profile, config)

    # The strip is any-shape, like `strip_relay_hooks`: a managed command goes
    # wherever it sits, executed or not.
    registrations = _registrations(profile, f"{_RELAY_EXE} relay {{event}}")
    config, changed = merge_hooks(config, registrations, profile.hooks.dialect)
    assert changed
    assert "SubagentStop" not in config["hooks"]
    _, changed = merge_hooks(config, registrations, profile.hooks.dialect)
    assert not changed


@pytest.mark.parametrize("name", ["claude", "antigravity"])
def test_non_list_value_under_unmapped_native_is_skipped(name):
    profile = get_profile(name)
    config = _correct_config(profile)
    container = install_mod.hook_event_container(config, profile.hooks.dialect)
    container["SubagentStop"] = {"not": "ours"}
    assert _registered(profile, config)
    config, changed = merge_hooks(
        config, _registrations(profile, f"{_RELAY_EXE} relay {{event}}"), profile.hooks.dialect
    )
    assert not changed
    assert install_mod.hook_event_container(config, profile.hooks.dialect)["SubagentStop"] == {
        "not": "ours"
    }


_USER_GROUP = "user-hooks"


@pytest.mark.parametrize(
    "native,command",
    [
        ("PreToolUse", f"{_RELAY_EXE} relay Stop"),
        ("PreToolUse", _LEGACY_STOP),
        ("Stop", f"{_RELAY_EXE} relay SessionStart"),
    ],
    ids=["unmapped-stop", "unmapped-legacy", "mapped-disagrees"],
)
def test_hazardous_relay_in_a_foreign_agy_group_is_refused_and_left_alone(native, command):
    """DW-490: agy runs every top-level group, so a lying relay in a user group
    fires as surely as one in ours. `relay_registered` refuses it; the group is
    the operator's, so `merge_hooks` does not touch it."""
    profile = get_profile("antigravity")
    config = _correct_config(profile)
    assert _registered(profile, config)
    config[_USER_GROUP] = {native: [_relay_handler(profile, command)]}
    before = json.loads(json.dumps(config))
    assert not _registered(profile, config)
    assert install_mod.foreign_group_relay_hazards(
        config, profile.hooks.dialect, profile.hooks.events
    ) == [(_USER_GROUP, native)]

    registrations = _registrations(profile, f"{_RELAY_EXE} relay {{event}}")
    config, changed = merge_hooks(config, registrations, profile.hooks.dialect)
    assert not changed
    assert config == before


@pytest.mark.parametrize(
    "native,command",
    [
        ("PreToolUse", "make lint"),
        ("Stop", f"{_RELAY_EXE} relay Stop"),
        ("PreCompact", f"{_RELAY_EXE} relay PreCompact"),
    ],
    ids=["user-command", "truthful-relay", "unmapped-canonical"],
)
def test_clean_foreign_agy_group_is_not_flagged(native, command):
    profile = get_profile("antigravity")
    config = _correct_config(profile)
    config[_USER_GROUP] = {native: [_relay_handler(profile, command)]}
    config["notes"] = "not a group"
    assert _registered(profile, config)
    assert not install_mod.foreign_group_relay_hazards(
        config, profile.hooks.dialect, profile.hooks.events
    )


def test_truthful_foreign_agy_relay_does_not_satisfy_registration():
    profile = get_profile("antigravity")
    config = {_USER_GROUP: {"Stop": [_relay_handler(profile, f"{_RELAY_EXE} relay Stop")]}}
    assert not _registered(profile, config)


def test_managed_agy_group_is_still_repaired_beside_a_flagged_foreign_group():
    profile = get_profile("antigravity")
    stop = _relay_handler(profile, f"{_RELAY_EXE} relay Stop")
    config = _correct_config(profile)
    config[install_mod.ANTIGRAVITY_HOOK_GROUP]["PreToolUse"] = [stop]
    config[_USER_GROUP] = {"PreToolUse": [stop]}

    registrations = _registrations(profile, f"{_RELAY_EXE} relay {{event}}")
    config, changed = merge_hooks(config, registrations, profile.hooks.dialect)
    assert changed
    assert config[install_mod.ANTIGRAVITY_HOOK_GROUP] == (
        _correct_config(profile)[install_mod.ANTIGRAVITY_HOOK_GROUP]
    )
    assert config[_USER_GROUP] == {"PreToolUse": [stop]}
    assert not _registered(profile, config)


def test_init_warns_about_a_foreign_agy_group_relay_and_keeps_it(tmp_path, capsys):
    profile = get_profile("antigravity")
    config_path = tmp_path / profile.hooks.config_path
    config_path.parent.mkdir(parents=True)
    user_group = {"PreToolUse": [{"type": "command", "command": f"{_RELAY_EXE} relay Stop"}]}
    config_path.write_text(json.dumps({_USER_GROUP: user_group}))
    capsys.readouterr()

    assert install_into(tmp_path, clis=("antigravity",), skills=False) == 0
    out = capsys.readouterr().out
    assert f"group {_USER_GROUP!r}" in out and "'PreToolUse'" in out
    assert json.loads(config_path.read_text())[_USER_GROUP] == user_group


@pytest.mark.parametrize(
    "command,expected",
    [
        ('python3 "$CLAUDE_PROJECT_DIR"/.bmad-loop/bmad_loop_hook.py Stop', True),
        ("uv run --no-project python /p/.bmad-loop/bmad_loop_hook.py Stop", True),
        ("python3 /p/.bmad-loop/bmad_loop_hook.py SessionEnd", False),
    ],
    ids=["python3", "uv", "wrong-event"],
)
def test_relay_registered_reads_legacy_commands(command, expected):
    profile = get_profile("claude")
    config = _hook_config(profile, {"Stop": [_relay_handler(profile, command)]})
    assert _registered(profile, config) is expected


def test_relay_registered_requires_every_stop_native_and_some_stop_native():
    claude = get_profile("claude")

    def registered(events, config):
        hooks = dataclasses.replace(claude.hooks, events=events)
        return relay_registered(config, hooks.dialect, hooks.events)

    stop = {"hooks": [{"type": "command", "command": f"{_RELAY_EXE} relay Stop"}]}
    two_stops = {"Stop": "Stop", "SubagentStop": "Stop"}
    # Every native event mapped to Stop must carry the relay, not just one of them.
    assert not registered(two_stops, {"hooks": {"Stop": [stop]}})
    assert registered(two_stops, {"hooks": {"Stop": [stop], "SubagentStop": [stop]}})

    # A map with no Stop native can never deliver completion, even when correct.
    start = {"hooks": [{"type": "command", "command": f"{_RELAY_EXE} relay SessionStart"}]}
    assert not registered({"SessionStart": "SessionStart"}, {"hooks": {"SessionStart": [start]}})


@pytest.mark.parametrize("name", ["claude", "copilot"])
def test_registered_relay_interpreters_reads_first_token_of_executed_legacy(name):
    profile = get_profile(name)
    stop = _native_for(profile, "Stop")
    config = _hook_config(
        profile,
        {
            stop: [
                _relay_handler(profile, "python3 /p/.bmad-loop/bmad_loop_hook.py Stop"),
                _relay_handler(
                    profile, "uv run --no-project python /p/.bmad-loop/bmad_loop_hook.py Stop"
                ),
                _relay_handler(
                    profile,
                    "python-prompt-only /p/.bmad-loop/bmad_loop_hook.py Stop",
                    handler_type="prompt",
                ),
                _relay_handler(profile, f"{_RELAY_EXE} relay Stop"),
            ]
        },
    )
    assert registered_relay_interpreters(config, profile.hooks.dialect, [stop]) == [
        "python3",
        "uv",
    ]


@pytest.mark.parametrize("name", ["claude", "copilot"])
@pytest.mark.parametrize(
    "ignored",
    ["/old/bin/bmad-loop relay Stop", "python3 /old/.bmad-loop/bmad_loop_hook.py Stop"],
    ids=["installed", "legacy"],
)
def test_registered_relay_paths_ignores_non_command_handlers(tmp_path, name, ignored):
    profile = get_profile(name)
    stop = _native_for(profile, "Stop")
    config = _hook_config(
        profile,
        {
            stop: [
                _relay_handler(profile, ignored, handler_type="prompt"),
                _relay_handler(profile, f"{_RELAY_EXE} relay Stop"),
            ]
        },
    )
    paths = registered_relay_paths(config, profile.hooks.dialect, [stop], tmp_path)
    assert [spelling for _, spelling in paths] == [_RELAY_EXE]


def test_init_preserves_different_script_with_same_basename(tmp_path):
    profile = get_profile("claude")
    config = tmp_path / profile.hooks.config_path
    config.parent.mkdir(parents=True)
    user_command = "python3 /user/tools/bmad_loop_hook.py Stop"
    config.write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": user_command}]}]}})
    )
    assert install_into(tmp_path, skills=False) == 0
    commands = [
        hook["command"]
        for group in json.loads(config.read_text())["hooks"]["Stop"]
        for hook in group["hooks"]
    ]
    assert user_command in commands
    assert any(command.endswith(_installed_relay_suffix("Stop")) for command in commands)


@pytest.mark.parametrize("name,container", [("copilot", "hooks"), ("antigravity", "bmad-loop")])
def test_init_migrates_flat_legacy_hook_and_preserves_user(tmp_path, name, container):
    profile = get_profile(name)
    config = tmp_path / profile.hooks.config_path
    config.parent.mkdir(parents=True)
    user = {"type": "command", "command": "echo mine"}
    old = {"type": "command", "command": "python3 /old/.bmad-loop/bmad_loop_hook.py Stop"}
    native_stop = next(native for native, event in profile.hooks.events.items() if event == "Stop")
    config.write_text(json.dumps({container: {native_stop: [old, user]}}))
    assert install_into(tmp_path, clis=(name,), skills=False) == 0
    current = json.loads(config.read_text())[container][native_stop]
    commands = [item["command"] for item in current]
    assert commands.count("echo mine") == 1
    relays = [command for command in commands if command != "echo mine"]
    assert len(relays) == 1
    _assert_installed_relay(relays[0], "Stop")


def test_init_removes_stale_relay_beside_current_relay(tmp_path):
    profile = get_profile("claude")
    assert install_into(tmp_path, skills=False) == 0
    config = tmp_path / profile.hooks.config_path
    data = json.loads(config.read_text())
    data["hooks"]["Stop"].append(
        {
            "hooks": [
                {"type": "command", "command": "python3 /old/.bmad-loop/bmad_loop_hook.py Stop"}
            ]
        }
    )
    config.write_text(json.dumps(data))
    assert install_into(tmp_path, skills=False) == 0
    commands = [
        hook["command"]
        for group in json.loads(config.read_text())["hooks"]["Stop"]
        for hook in group["hooks"]
    ]
    assert len(commands) == 1
    _assert_installed_relay(commands[0], "Stop")


def test_init_refuses_missing_installed_command(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(install_mod.sys, "executable", str(tmp_path / "missing" / "python"))
    assert install_into(tmp_path, skills=False) == 1
    assert "installed bmad-loop command is unavailable" in capsys.readouterr().out
    assert not (tmp_path / ".claude/settings.json").exists()


def test_hook_command_uses_invoked_non_sibling_launcher(tmp_path, monkeypatch):
    launcher = tmp_path / "user bin" / ("bmad-loop.exe" if os.name == "nt" else "bmad-loop")
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\n")
    launcher.chmod(0o755)
    monkeypatch.setattr(install_mod.sys, "argv", [str(launcher)])
    command = install_mod._hook_command(tmp_path, get_profile("claude"), "Stop")
    # Forward slashes on Windows, where Git Bash would eat backslashes (#773).
    assert shlex.split(command)[0] == launcher.as_posix()


def test_hook_command_refuses_unreadable_executable(tmp_path, monkeypatch):
    launcher = tmp_path / ("bmad-loop.exe" if os.name == "nt" else "bmad-loop")
    launcher.write_text("#!/bin/sh\n")
    launcher.chmod(0o111)
    monkeypatch.setattr(install_mod.sys, "argv", [str(launcher)])
    real_access = install_mod.os.access

    def access(path, mode):
        if Path(path) == launcher and mode == os.R_OK | os.X_OK:
            return False
        return real_access(path, mode)

    monkeypatch.setattr(install_mod.os, "access", access)
    with pytest.raises(ProfileError, match="installed bmad-loop command is unavailable"):
        install_mod._hook_command(tmp_path, get_profile("claude"), "Stop")


WINDOWS_RELAY = r"C:\Users\me\.local\bin\bmad-loop.exe"


@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None,
    reason="POSIX bash stands in for Git Bash; the win32 rows execute the real shells",
)
@pytest.mark.parametrize(
    "windows_path", [WINDOWS_RELAY, r"C:\Program Files\x y\bmad-loop.exe"], ids=["plain", "spaces"]
)
def test_windows_relay_command_survives_bash(tmp_path, monkeypatch, windows_path):
    """Claude Code runs hook commands under Git Bash on Windows (#773), where an
    unquoted backslash is an escape: the registered executable must reach argv[0]
    with every separator. `printf` echoes argv in place of the relay."""
    build = windows_relay_builder(monkeypatch, tmp_path, windows_path)
    command = build(tmp_path, get_profile("claude"), "Stop")
    ran = subprocess.run(
        ["bash", "-c", "printf '%s\\n' " + command], capture_output=True, text=True, check=True
    )
    argv = ran.stdout.splitlines()
    assert argv[1:] == ["relay", "Stop"]
    assert PureWindowsPath(argv[0]) == PureWindowsPath(windows_path)


def test_relay_executable_recognizes_backslash_and_forward_slash_windows_forms(
    tmp_path, monkeypatch
):
    build = windows_relay_builder(monkeypatch, tmp_path, WINDOWS_RELAY)
    current = build(tmp_path, get_profile("claude"), "Stop")
    assert current == "C:/Users/me/.local/bin/bmad-loop.exe relay Stop"
    for command in (current, rf"{WINDOWS_RELAY} relay Stop"):
        executable = relay_executable(command)
        assert executable is not None
        assert PureWindowsPath(str(executable)) == PureWindowsPath(WINDOWS_RELAY)


def _stop_commands(config: dict) -> list[str]:
    return [hook["command"] for group in config["hooks"]["Stop"] for hook in group["hooks"]]


def test_merge_hooks_replaces_backslash_windows_relay_with_forward_slash_form(
    tmp_path, monkeypatch
):
    """An install registered before #773 names the same executable with
    backslashes: re-registration replaces it rather than adding a second relay,
    and a second pass over the forward-slash form changes nothing."""
    profile = get_profile("claude")
    build = windows_relay_builder(monkeypatch, tmp_path, WINDOWS_RELAY)
    registrations = {
        native: build(tmp_path, profile, canonical)
        for native, canonical in profile.hooks.events.items()
    }
    old = rf"{WINDOWS_RELAY} relay Stop"
    config = {
        "hooks": {
            "Stop": [
                {
                    "hooks": [
                        {"type": "command", "command": old},
                        {"type": "command", "command": "make lint"},
                    ]
                }
            ]
        }
    }
    config, changed = merge_hooks(config, registrations, profile.hooks.dialect)
    assert changed
    assert sorted(_stop_commands(config)) == sorted([registrations["Stop"], "make lint"])
    again, changed = merge_hooks(
        json.loads(json.dumps(config)), registrations, profile.hooks.dialect
    )
    assert not changed and again == config


def test_init_and_provision_replace_backslash_windows_relay(tmp_path, monkeypatch):
    """Both writers — `init` and worktree provisioning — go through the Windows
    builder here and replace the pre-#773 backslash registration exactly once."""
    build = windows_relay_builder(monkeypatch, tmp_path, WINDOWS_RELAY)
    monkeypatch.setattr(install_mod, "_hook_command", build)
    monkeypatch.setattr(worktree_flow_mod, "_hook_command", build)
    profile = get_profile("claude")
    old = rf"{WINDOWS_RELAY} relay Stop"
    current = "C:/Users/me/.local/bin/bmad-loop.exe relay Stop"
    seeded = json.dumps(
        {
            "hooks": {
                "Stop": [
                    {
                        "hooks": [
                            {"type": "command", "command": old},
                            {"type": "command", "command": "make lint"},
                        ]
                    }
                ]
            }
        }
    )

    project = tmp_path / "project"
    config = project / profile.hooks.config_path
    config.parent.mkdir(parents=True)
    config.write_text(seeded)
    assert install_into(project, skills=False) == 0
    migrated = config.read_bytes()
    assert sorted(_stop_commands(json.loads(migrated))) == [current, "make lint"]
    assert install_into(project, skills=False) == 0
    assert config.read_bytes() == migrated

    wt, repo = tmp_path / "wt", tmp_path / "repo"
    (repo / profile.hooks.config_path).parent.mkdir(parents=True)
    (repo / profile.hooks.config_path).write_text(seeded)
    provision_worktree(wt, [profile], repo, seed_files=[profile.hooks.config_path])
    provisioned = json.loads((wt / profile.hooks.config_path).read_text())
    assert sorted(_stop_commands(provisioned)) == [current, "make lint"]


def test_provision_worktree_refuses_missing_installed_command(tmp_path, monkeypatch):
    monkeypatch.setattr(install_mod.sys, "executable", str(tmp_path / "missing" / "python"))
    with pytest.raises(verify.GitError, match="cannot register worktree relay"):
        provision_worktree(tmp_path / "wt", [get_profile("claude")], tmp_path / "repo")


def test_merge_hooks_gemini_entry_shape():
    profile = get_profile("gemini")
    settings, _ = merge_hooks({}, _registrations(profile), profile.hooks.dialect)
    entry = settings["hooks"]["AfterAgent"][0]
    assert entry["matcher"] == ""
    handler = entry["hooks"][0]
    assert handler["timeout"] == 60_000  # Gemini hook timeouts are milliseconds
    # registered under the native event but relaying the canonical name
    assert handler["command"].endswith("bmad_loop_hook.py Stop")


def test_merge_hooks_copilot_entry_shape():
    profile = get_profile("copilot")
    settings, _ = merge_hooks({}, _registrations(profile), profile.hooks.dialect)
    assert settings["version"] == 1  # Copilot hook configs are versioned
    # Copilot stores the handler dict directly in the event list (no "hooks" wrapper)
    handler = settings["hooks"]["agentStop"][0]
    assert handler["type"] == "command"
    assert handler["timeoutSec"] == 60  # Copilot hook timeouts are seconds
    # registered under the native event (agentStop) but relaying the canonical name
    assert handler["command"].endswith("bmad_loop_hook.py Stop")


def test_vibe_hooks_toml_round_trip_preserves_operator_file(tmp_path):
    """The vibe-hooks-toml dialect reads Vibe's `.vibe/hooks.toml` (a top-level
    `[[hooks]]` array of flat tables) via tomllib and writes it by block-level
    text edits: managed relay blocks are replaced, operator hooks and comments
    survive byte-for-byte, and the write is idempotent."""
    profile = get_profile("vibe")
    assert profile.hooks.dialect == "vibe-hooks-toml"
    config_path = tmp_path / ".vibe" / "hooks.toml"
    config_path.parent.mkdir(parents=True)
    original = (
        "# operator comment\n"
        "[[hooks]]\n"
        'name = "pre_tool"\n'
        'type = "command"\n'
        'command = "echo hi"\n'
        "# trailing comment\n"
        "\n"
        "[[hooks]]\n"
        'name = "post_agent"\n'
        'type = "command"\n'
        'command = "python3 /old-install/.bmad-loop/bmad_loop_hook.py Stop"\n'
    )
    config_path.write_text(original, encoding="utf-8")
    config = install_mod.load_hook_config(config_path, profile.hooks.dialect)
    assert config["hooks"]["pre_tool"][0]["command"] == "echo hi"
    install_mod.strip_relay_hooks(config, profile.hooks.dialect)
    config, changed = install_mod.merge_hooks(config, _registrations(profile), profile.hooks.dialect)
    assert changed
    written = install_mod.hook_config_text(config, profile.hooks.dialect, original)
    # operator bytes survive, stale relay block is gone, fresh blocks appended
    assert written.startswith(original.split("[[hooks]]")[0])
    assert 'command = "echo hi"' in written and "# trailing comment" in written
    assert "/old-install/" not in written
    for native, canonical in profile.hooks.events.items():
        assert f'name = "{native}"' in written
        assert f"bmad_loop_hook.py {canonical}" in written
    # idempotent: re-reading the written file and re-rendering changes nothing
    config_path.write_text(written, encoding="utf-8")
    reread = install_mod.load_hook_config(config_path, profile.hooks.dialect)
    assert install_mod.hook_config_text(reread, profile.hooks.dialect, written) == written
    assert install_mod.relay_registered(reread, profile.hooks.dialect, profile.hooks.events)
    assert install_mod.missing_relay_events(reread, profile.hooks.dialect, profile.hooks.events) == []


def test_merge_hooks_antigravity_entry_shape():
    # agy keys hooks.json by hook NAME at the top level ("bmad-loop"), and its Stop
    # event is FLAT (handler dict directly, no matcher/hooks wrapper).
    profile = get_profile("antigravity")
    settings, _ = merge_hooks({}, _registrations(profile), profile.hooks.dialect)
    assert "hooks" not in settings  # not a "hooks"-wrapped dialect
    handler = settings["bmad-loop"]["Stop"][0]
    assert handler["type"] == "command"
    assert handler["timeout"] == 60  # agy hook timeouts are seconds
    assert handler["command"].endswith("bmad_loop_hook.py Stop")


def test_merge_hooks_antigravity_appends_beside_existing_stop():
    # agy stores each event as a LIST of handlers; a hooks.json that already has a
    # bmad-loop group with the user's own Stop handler must keep it and gain ours.
    profile = get_profile("antigravity")
    existing = {"bmad-loop": {"Stop": [{"type": "command", "command": "echo mine", "timeout": 5}]}}
    settings, changed = merge_hooks(existing, _registrations(profile), profile.hooks.dialect)
    assert changed
    commands = [h["command"] for h in settings["bmad-loop"]["Stop"]]
    assert "echo mine" in commands
    assert any("bmad_loop_hook" in c for c in commands)
    assert len(settings["bmad-loop"]["Stop"]) == 2


def test_merge_hooks_unrelated_bmad_loop_path_does_not_suppress_relay():
    # Dedup keys on the bmad-loop script markers, not the broad "bmad_loop"
    # substring: an unrelated handler whose command merely mentions a
    # bmad_loop-containing path must not make init skip the relay — that would
    # leave `validate` (which detects on the narrow marker) un-passable, the
    # #159 failure class through the merge/detect seam.
    profile = get_profile("claude")
    existing = {
        "hooks": {
            "Stop": [
                {
                    "hooks": [
                        {"type": "command", "command": "python /home/me/bmad_loop_fork/notify.py"}
                    ]
                }
            ]
        }
    }
    settings, changed = merge_hooks(existing, _registrations(profile), profile.hooks.dialect)
    assert changed
    commands = [
        handler["command"] for matcher in settings["hooks"]["Stop"] for handler in matcher["hooks"]
    ]
    assert "python /home/me/bmad_loop_fork/notify.py" in commands
    assert any("bmad_loop_hook" in c for c in commands)


def test_merge_hooks_antigravity_unrelated_bmad_loop_path_does_not_suppress_relay():
    # Same guarantee for agy's flat top-level-group shape (the other dedup branch).
    profile = get_profile("antigravity")
    existing = {
        "bmad-loop": {
            "Stop": [{"type": "command", "command": "python /home/me/bmad_loop_fork/notify.py"}]
        }
    }
    settings, changed = merge_hooks(existing, _registrations(profile), profile.hooks.dialect)
    assert changed
    commands = [h["command"] for h in settings["bmad-loop"]["Stop"]]
    assert "python /home/me/bmad_loop_fork/notify.py" in commands
    assert any("bmad_loop_hook" in c for c in commands)


def test_merge_hooks_antigravity_rejects_malformed_shape():
    # a malformed pre-existing hooks.json yields a clear ProfileError, not an
    # opaque AttributeError during init.
    import pytest

    from bmad_loop.adapters.profile import ProfileError

    profile = get_profile("antigravity")
    with pytest.raises(ProfileError):
        merge_hooks({"bmad-loop": "oops"}, _registrations(profile), profile.hooks.dialect)
    with pytest.raises(ProfileError):
        merge_hooks({"bmad-loop": {"Stop": "oops"}}, _registrations(profile), profile.hooks.dialect)


def test_merge_hooks_antigravity_tolerates_non_string_command():
    # a pre-existing handler whose "command" is a non-string (e.g. None) must not
    # crash the idempotency dedupe.
    profile = get_profile("antigravity")
    existing = {"bmad-loop": {"Stop": [{"type": "command", "command": None}]}}
    settings, changed = merge_hooks(existing, _registrations(profile), profile.hooks.dialect)
    assert changed
    assert any("bmad_loop_hook" in (h.get("command") or "") for h in settings["bmad-loop"]["Stop"])


def test_merge_hooks_antigravity_preserves_other_groups():
    # user/plugin hook groups sit alongside "bmad-loop" and must survive.
    profile = get_profile("antigravity")
    existing = {"lint-checker": {"PostToolUse": [{"matcher": "run_command", "hooks": []}]}}
    settings, changed = merge_hooks(existing, _registrations(profile), profile.hooks.dialect)
    assert changed
    assert settings["lint-checker"] == {"PostToolUse": [{"matcher": "run_command", "hooks": []}]}
    assert settings["bmad-loop"]["Stop"][0]["command"].endswith("bmad_loop_hook.py Stop")


def test_install_does_not_clobber_existing_policy(tmp_path):
    """An existing .bmad-loop/policy.toml is per-machine state: init must leave it
    alone rather than resetting it to the template."""
    current = tmp_path / ".bmad-loop" / "policy.toml"
    current.parent.mkdir(parents=True)
    current.write_text("CURRENT", encoding="utf-8")

    assert install_into(tmp_path) == 0
    assert current.read_text() == "CURRENT"


def test_copilot_profile_render_prompt():
    # {skill} must expand plainly (no codex-style $ prefix) into the SKILL.md path
    profile = get_profile("copilot")
    rendered = profile.render_prompt("/bmad-dev-auto 1-2-a")
    assert ".agents/skills/bmad-dev-auto/SKILL.md" in rendered
    assert "1-2-a" in rendered


def test_install_into_copilot(tmp_path):
    assert install_into(tmp_path, clis=("copilot",)) == 0
    settings = json.loads((tmp_path / ".github" / "copilot" / "settings.json").read_text())
    assert settings["version"] == 1
    # registered under the camelCase native names Copilot 1.0.63 actually fires
    # (agentStop is turn-end; PascalCase Stop never fires); relay still gets canonical
    assert set(settings["hooks"]) == {"agentStop", "sessionStart", "sessionEnd"}
    cmd = settings["hooks"]["agentStop"][0]["command"]
    # absolute path baked in (no $CLAUDE_PROJECT_DIR equivalent in copilot)
    assert _installed_relay_suffix("Stop") in cmd and str(tmp_path.resolve()) not in cmd
    # skills land in the shared .agents/skills tree
    for skill in MODULE_SKILLS:
        assert (tmp_path / ".agents" / "skills" / skill / "SKILL.md").is_file()

    # idempotent re-run does not duplicate the bare handler
    assert install_into(tmp_path, clis=("copilot",)) == 0
    settings = json.loads((tmp_path / ".github" / "copilot" / "settings.json").read_text())
    assert len(settings["hooks"]["agentStop"]) == 1


def test_install_into_full(tmp_path):
    assert install_into(tmp_path) == 0
    assert not (tmp_path / ".bmad-loop" / "bmad_loop_hook.py").exists()
    assert (tmp_path / ".bmad-loop" / "policy.toml").is_file()
    settings = json.loads((tmp_path / ".claude" / "settings.json").read_text())
    assert "Stop" in settings["hooks"]
    gitignore = (tmp_path / ".gitignore").read_text()
    assert ".bmad-loop/runs/" in gitignore

    assert ".bmad-loop/cache/" in gitignore  # engine plugins' rebuildable caches
    assert ".bmad-loop/policy.toml" in gitignore  # per-machine config ([mux] backend)
    assert f"{RENDER_DIR_REL}/" in gitignore  # regenerated, checkout-absolute renderer output

    # all bundled skills land in claude's tree, with nested files intact
    skills_dir = tmp_path / ".claude" / "skills"
    for skill in MODULE_SKILLS:
        assert (skills_dir / skill / "SKILL.md").is_file()
    assert (skills_dir / "bmad-loop-sweep" / "deferred-work-format.md").is_file()

    # second run: idempotent, does not duplicate
    assert install_into(tmp_path) == 0
    settings = json.loads((tmp_path / ".claude" / "settings.json").read_text())
    assert len(settings["hooks"]["Stop"]) == 1
    final_gitignore = (tmp_path / ".gitignore").read_text()
    assert final_gitignore.count(".bmad-loop/runs/") == 1
    assert final_gitignore.count(".bmad-loop/cache/") == 1
    assert final_gitignore.count(".bmad-loop/policy.toml") == 1
    assert final_gitignore.count(f"{RENDER_DIR_REL}/") == 1


@pytest.mark.parametrize("name", ["claude", "codex", "gemini", "copilot", "antigravity"])
def test_fresh_init_registers_installed_command_for_each_dialect(tmp_path, name):
    profile = get_profile(name)
    assert install_into(tmp_path, clis=(name,), skills=False) == 0
    data = json.loads((tmp_path / profile.hooks.config_path).read_text())
    from bmad_loop.install import hook_event_container

    container = hook_event_container(data, profile.hooks.dialect)
    for native, canonical in profile.hooks.events.items():
        handlers = container[native]
        command = (
            handlers[0]["command"]
            if profile.hooks.dialect in {"copilot-settings-json", "antigravity-hooks-json"}
            else handlers[0]["hooks"][0]["command"]
        )
        assert command.endswith(_installed_relay_suffix(canonical))
        executable = relay_executable(command)
        assert executable is not None and executable.is_absolute()
        assert str(tmp_path) not in command
    assert not (tmp_path / ".bmad-loop/bmad_loop_hook.py").exists()


def test_install_into_warns_when_policy_is_tracked(tmp_path, capsys):
    """A .gitignore entry doesn't untrack an already-committed policy.toml:
    upgrading repos get the one-time `git rm --cached` hint."""
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    policy_file = tmp_path / ".bmad-loop" / "policy.toml"
    policy_file.parent.mkdir(parents=True)
    policy_file.write_text("[gates]\n", encoding="utf-8")
    subprocess.run(["git", "add", ".bmad-loop/policy.toml"], cwd=tmp_path, check=True)
    assert install_into(tmp_path) == 0
    assert "git rm --cached .bmad-loop/policy.toml" in capsys.readouterr().out


def test_install_into_no_tracking_warning_outside_a_repo(tmp_path, capsys):
    assert install_into(tmp_path) == 0
    assert "git rm --cached" not in capsys.readouterr().out


def test_tracking_warning_probe_answers_through_the_chokepoint(tmp_path, capsys, monkeypatch):
    """The probe consults `git_bytes`, not a bare spawn: an rc-0 chokepoint answer
    produces the hint even though tmp_path is no repo, where a real git would say
    "not tracked" and stay silent. Ablation: revert `_warn_if_policy_tracked` to a
    direct `subprocess.run` and this fails — the fake is never consulted (#390)."""
    real = install_mod.git_bytes

    def tracked_answer(repo, *args, timeout_s=None):
        if args == ("ls-files", "--error-unmatch", ".bmad-loop/policy.toml"):
            # the pre-#390 10s probe bound must survive the reroute — a hint
            # must not stall init for the 120s module default
            assert timeout_s == 10
            return subprocess.CompletedProcess(["git", *args], 0, b".bmad-loop/policy.toml\n", b"")
        return real(repo, *args)

    monkeypatch.setattr(install_mod, "git_bytes", tracked_answer)
    assert install_into(tmp_path) == 0
    assert "git rm --cached .bmad-loop/policy.toml" in capsys.readouterr().out


@pytest.mark.parametrize("fault", [verify.GitError, verify.GitSpawnError])
def test_tracking_warning_degrades_on_a_chokepoint_fault(tmp_path, capsys, monkeypatch, fault):
    """A timeout or failed spawn arrives as GitError / its GitSpawnError subclass,
    not the raw `(OSError, SubprocessError)` pair the pre-#390 bare spawn guarded —
    the hint is skipped and the install still succeeds, the guard re-derived the
    way #389 re-derived the shield's."""
    real = install_mod.git_bytes

    def unanswerable(repo, *args, timeout_s=None):
        if args == ("ls-files", "--error-unmatch", ".bmad-loop/policy.toml"):
            raise fault("git ls-files did not answer")
        return real(repo, *args)

    monkeypatch.setattr(install_mod, "git_bytes", unanswerable)
    assert install_into(tmp_path) == 0
    assert "git rm --cached" not in capsys.readouterr().out


def test_hook_command_uses_selected_process_host(tmp_path, monkeypatch):
    # The hook command's quoting is platform-selected behind the process host: the
    # Windows host double-quotes a spaced path (list2cmdline, forward slashes),
    # the POSIX host single-quotes it (shlex.quote). Asserting BOTH forced hosts
    # makes an ignored override visible on every OS — on Windows CI the forced
    # Windows half alone would pass with the override ignored.
    from bmad_loop.process_host import get_process_host

    launcher = tmp_path / "user bin" / ("bmad-loop.exe" if os.name == "nt" else "bmad-loop")
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\n")
    launcher.chmod(0o755)
    monkeypatch.setattr(install_mod.sys, "argv", [str(launcher)])
    project = tmp_path / "project"
    project.mkdir()
    try:
        monkeypatch.setenv("BMAD_LOOP_PROCESS_HOST", "windows")
        get_process_host.cache_clear()
        assert install_into(project, skills=False) == 0
        settings = json.loads((project / ".claude" / "settings.json").read_text())
        cmd = settings["hooks"]["Stop"][0]["hooks"][0]["command"]
        assert cmd == f'"{launcher.as_posix()}" relay Stop'

        # _hook_command directly, not install_into: a forced POSIX host must never
        # run a whole install on Windows.
        monkeypatch.setenv("BMAD_LOOP_PROCESS_HOST", "posix")
        get_process_host.cache_clear()
        posix_cmd = install_mod._hook_command(project, get_profile("claude"), "Stop")
        assert posix_cmd == f"{shlex.quote(str(launcher))} relay Stop"
    finally:
        monkeypatch.delenv("BMAD_LOOP_PROCESS_HOST", raising=False)
        get_process_host.cache_clear()


def _forced_host(monkeypatch, name):
    from bmad_loop.process_host import get_process_host

    monkeypatch.setenv("BMAD_LOOP_PROCESS_HOST", name)
    get_process_host.cache_clear()


def _launcher_in(tmp_path, monkeypatch, dirname):
    launcher = tmp_path / dirname / ("bmad-loop.exe" if os.name == "nt" else "bmad-loop")
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\n")
    launcher.chmod(0o755)
    monkeypatch.setattr(install_mod.sys, "argv", [str(launcher)])
    project = tmp_path / "project"
    project.mkdir()
    return launcher, project


@pytest.fixture
def _reset_process_host():
    from bmad_loop.process_host import get_process_host

    yield
    get_process_host.cache_clear()


def test_init_warns_on_unsafe_relay_path_under_windows_host(
    tmp_path, monkeypatch, capsys, _reset_process_host
):
    """DW-346: an unspaced launcher dir holding `&` is registered bare by the
    Windows host's list2cmdline, so init prints one advisory line — rc 0 and the
    registered command byte-identical. Ablation: make
    `WindowsProcessHost.unsafe_shell_chars` return `()`, or delete the
    `_warn_unsafe_relay_path()` call in `install_into` — this test fails."""
    launcher, project = _launcher_in(tmp_path, monkeypatch, "a&b")
    _forced_host(monkeypatch, "windows")
    assert install_into(project, skills=False) == 0
    out = capsys.readouterr().out
    warnings = [line for line in out.splitlines() if line.startswith("  warning:")]
    assert len(warnings) == 1
    assert str(launcher) in warnings[0]
    assert "metacharacter(s) & " in warnings[0]
    settings = json.loads((project / ".claude" / "settings.json").read_text())
    assert settings["hooks"]["Stop"][0]["hooks"][0]["command"] == (
        f"{launcher.as_posix()} relay Stop"
    )


def test_init_silent_on_clean_relay_path_under_windows_host(
    tmp_path, monkeypatch, capsys, _reset_process_host
):
    _, project = _launcher_in(tmp_path, monkeypatch, "bin")
    _forced_host(monkeypatch, "windows")
    assert install_into(project, skills=False) == 0
    assert "warning:" not in capsys.readouterr().out


def test_init_silent_for_hookless_only_profiles_under_windows_host(
    tmp_path, monkeypatch, capsys, _reset_process_host
):
    """A hookless profile registers no relay, so there is no path to warn about
    even when the launcher sits in an `a&b` dir.

    ABLATION: drop the `any(not profile.hookless …)` guard in `install_into` and
    this reddens."""
    _, project = _launcher_in(tmp_path, monkeypatch, "a&b")
    _forced_host(monkeypatch, "windows")
    assert install_into(project, clis=("opencode",), skills=False) == 0
    out = capsys.readouterr().out
    assert "no hooks needed (opencode-http)" in out  # control: the hookless branch ran
    assert "warning:" not in out


@pytest.mark.skipif(
    sys.platform == "win32", reason="a forced POSIX host never runs init on Windows"
)
def test_init_silent_on_metachar_relay_path_under_posix_host(
    tmp_path, monkeypatch, capsys, _reset_process_host
):
    """shlex.quote single-quotes every sh metacharacter, so the POSIX host never
    warns — and still registers the quoted path."""
    launcher, project = _launcher_in(tmp_path, monkeypatch, "a&b")
    _forced_host(monkeypatch, "posix")
    assert install_into(project, skills=False) == 0
    assert "warning:" not in capsys.readouterr().out
    settings = json.loads((project / ".claude" / "settings.json").read_text())
    assert settings["hooks"]["Stop"][0]["hooks"][0]["command"] == (
        f"{shlex.quote(str(launcher))} relay Stop"
    )


def test_install_into_multiple_clis(tmp_path):
    assert install_into(tmp_path, clis=("codex", "gemini")) == 0

    codex_hooks = json.loads((tmp_path / ".codex" / "hooks.json").read_text())
    assert set(codex_hooks["hooks"]) == {"SessionStart", "Stop"}
    cmd = codex_hooks["hooks"]["Stop"][0]["hooks"][0]["command"]
    # absolute path (no $CLAUDE_PROJECT_DIR equivalent in codex/gemini)
    assert _installed_relay_suffix("Stop") in cmd and str(tmp_path.resolve()) not in cmd

    gemini_settings = json.loads((tmp_path / ".gemini" / "settings.json").read_text())
    assert set(gemini_settings["hooks"]) == {"SessionStart", "AfterAgent", "SessionEnd"}

    # idempotent across both
    assert install_into(tmp_path, clis=("codex", "gemini")) == 0
    codex_hooks = json.loads((tmp_path / ".codex" / "hooks.json").read_text())
    assert len(codex_hooks["hooks"]["Stop"]) == 1


def test_install_skills_dedupes_agents_tree(tmp_path):
    # codex and gemini share .agents/skills — install once there, not under .claude
    assert install_into(tmp_path, clis=("codex", "gemini")) == 0
    for skill in MODULE_SKILLS:
        assert (tmp_path / ".agents" / "skills" / skill / "SKILL.md").is_file()
    assert not (tmp_path / ".claude" / "skills").exists()


def test_install_skills_skip_existing(tmp_path):
    skill_md = tmp_path / ".claude" / "skills" / "bmad-loop-sweep" / "SKILL.md"
    skill_md.parent.mkdir(parents=True)
    skill_md.write_text("CUSTOM", encoding="utf-8")
    # default run must not clobber an existing skill dir
    assert install_into(tmp_path) == 0
    assert skill_md.read_text() == "CUSTOM"
    # but a skill that was absent still gets installed
    assert (tmp_path / ".claude" / "skills" / "bmad-loop-resolve" / "SKILL.md").is_file()


def test_install_skills_force(tmp_path):
    skill_md = tmp_path / ".claude" / "skills" / "bmad-loop-resolve" / "SKILL.md"
    skill_md.parent.mkdir(parents=True)
    skill_md.write_text("CUSTOM", encoding="utf-8")
    assert install_into(tmp_path, force_skills=True) == 0
    assert skill_md.read_text() != "CUSTOM"


def test_install_no_skills(tmp_path):
    assert install_into(tmp_path, skills=False) == 0
    # hooks still installed, but no skill tree created
    assert (tmp_path / ".claude" / "settings.json").is_file()
    assert not (tmp_path / ".claude" / "skills").exists()


# The real `<binary> --version` probe, captured before conftest's autouse stub
# replaces it for every test.
_REAL_CLI_VERSION = install_mod.cli_version


def _claude_hooks(project: Path) -> dict:
    return json.loads((project / ".claude" / "settings.json").read_text(encoding="utf-8"))["hooks"]


def test_init_registers_the_stop_failure_relay(tmp_path):
    """#865: init writes `relay StopFailure` under claude's native `StopFailure`
    (the conftest stub reports a Claude Code new enough to know the event)."""
    assert install_into(tmp_path, skills=False) == 0
    hooks = _claude_hooks(tmp_path)
    assert _installed_relay_suffix("StopFailure") in hooks["StopFailure"][0]["hooks"][0]["command"]


@pytest.mark.parametrize(
    ("version", "found"), [((2, 1, 77), "found 2.1.77"), (None, "an unreadable version")]
)
def test_init_leaves_stop_failure_out_below_its_floor(
    tmp_path, monkeypatch, capsys, version, found
):
    """#865: Claude Code before 2.1.78 skips the WHOLE settings file over the unknown
    `StopFailure` key, Stop relay included — so below the floor, or when the
    version cannot be read, init leaves that one event out and says so.

    Ablation: drop the `del events[native]` in `gated_hook_events` and the
    `"StopFailure" not in hooks` assertion fails."""
    monkeypatch.setattr(install_mod, "cli_version", lambda profile: version)
    assert install_into(tmp_path, skills=False) == 0
    hooks = _claude_hooks(tmp_path)
    assert "StopFailure" not in hooks
    assert _installed_relay_suffix("Stop") in hooks["Stop"][0]["hooks"][0]["command"]
    out = capsys.readouterr().out
    assert "warning: StopFailure hook not registered (claude)" in out
    assert found in out and "re-run `bmad-loop init --cli claude`" in out


def test_init_registers_stop_failure_at_exactly_its_floor(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(install_mod, "cli_version", lambda profile: (2, 1, 78))
    assert install_into(tmp_path, skills=False) == 0
    assert "StopFailure" in _claude_hooks(tmp_path)
    assert "StopFailure hook not registered" not in capsys.readouterr().out


def test_init_strips_a_gated_relay_after_a_downgrade(tmp_path, monkeypatch):
    """A config written while Claude Code was new enough keeps its StopFailure
    relay after a downgrade, and that entry alone makes the older CLI skip the
    file — so re-running init strips it. The operator's own StopFailure handler
    stays.

    Ablation: drop the `strip_event_relays` call in `_register_hooks` and the
    relay survives."""
    assert install_into(tmp_path, skills=False) == 0
    config = tmp_path / ".claude" / "settings.json"
    data = json.loads(config.read_text(encoding="utf-8"))
    data["hooks"]["StopFailure"].append({"hooks": [{"type": "command", "command": "notify-me"}]})
    config.write_text(json.dumps(data), encoding="utf-8")

    monkeypatch.setattr(install_mod, "cli_version", lambda profile: (2, 1, 77))
    assert install_into(tmp_path, skills=False) == 0
    hooks = _claude_hooks(tmp_path)
    commands = [h["command"] for group in hooks["StopFailure"] for h in group["hooks"]]
    assert commands == ["notify-me"]
    assert _installed_relay_suffix("Stop") in hooks["Stop"][0]["hooks"][0]["command"]


def test_gated_hook_events_never_probes_a_profile_without_floors(monkeypatch):
    """Only a profile declaring `hooks.event_min_versions` spawns `--version`: every
    other built-in registers exactly as before, with no process launched."""

    def boom(profile):
        raise AssertionError(f"probed {profile.name}")

    monkeypatch.setattr(install_mod, "cli_version", boom)
    for name in ("codex", "gemini"):
        profile = get_profile(name)
        assert install_mod.gated_hook_events(profile) == (dict(profile.hooks.events), [])


def test_cli_version_reads_the_binarys_version_output(monkeypatch):
    """The real probe, against a binary every host has: `python --version` prints
    `Python X.Y.Z`. A binary that is not on PATH reads None, never raises."""
    monkeypatch.setattr(install_mod, "_cli_versions", {})
    claude = get_profile("claude")
    python = dataclasses.replace(claude, binary=sys.executable, env={})
    assert _REAL_CLI_VERSION(python) == tuple(sys.version_info[:3])
    missing = dataclasses.replace(claude, binary="bmad-loop-no-such-cli-865", env={})
    assert _REAL_CLI_VERSION(missing) is None


def test_cli_version_runs_the_binary_under_the_profile_env(tmp_path, monkeypatch):
    """The probe runs the binary in the session's environment, not only resolves
    it there: a launcher whose answer depends on the profile's `env` (a
    version-manager shim, an `env node` launcher) reads the version the session
    would run. The cache is keyed by that env, so a second profile over the same
    binary is probed again.

    ABLATION: drop `env=` from the `run_argv` call and the first read is None."""
    monkeypatch.setattr(install_mod, "_cli_versions", {})
    launcher = write_script_launcher(
        tmp_path,
        "envcli",
        "import os\nv = os.environ.get('BMAD_LOOP_TEST_CLI_VERSION')\n"
        "print(v if v else 'no version')\n",
    )
    monkeypatch.delenv("BMAD_LOOP_TEST_CLI_VERSION", raising=False)
    claude = get_profile("claude")
    old = dataclasses.replace(
        claude, binary=str(launcher), env={"BMAD_LOOP_TEST_CLI_VERSION": "2.1.77"}
    )
    new = dataclasses.replace(
        claude, binary=str(launcher), env={"BMAD_LOOP_TEST_CLI_VERSION": "2.1.80"}
    )
    assert _REAL_CLI_VERSION(old) == (2, 1, 77)
    assert _REAL_CLI_VERSION(new) == (2, 1, 80)
    assert _REAL_CLI_VERSION(dataclasses.replace(claude, binary=str(launcher), env={})) is None


def test_install_unknown_cli(tmp_path):
    assert install_into(tmp_path, clis=("acme-cli",)) == 1
    assert not (tmp_path / ".bmad-loop").exists()


def test_install_resolves_legacy_alias(tmp_path):
    assert install_into(tmp_path, clis=("claude-code-tmux",)) == 0
    assert (tmp_path / ".claude" / "settings.json").is_file()


def test_provision_worktree_lays_down_skills_and_hook(tmp_path):
    """A worktree must receive the bmad-loop-* skills + signal hook even though
    those dirs are gitignored (absent from a fresh checkout), or the bundled
    skills are missing and the Stop hook never fires."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    claude = get_profile("claude")
    provision_worktree(wt, [claude], repo)

    # skills installed into the claude skill tree
    for skill in MODULE_SKILLS:
        assert (wt / claude.skill_tree / skill / "SKILL.md").is_file()
    # hook registered, baked to the MAIN repo's relay (absolute) — nothing written
    # into the worktree's .bmad-loop/ (which a project may not gitignore)
    settings = json.loads((wt / claude.hooks.config_path).read_text())
    assert set(claude.hooks.events) <= set(settings["hooks"])
    cmd = settings["hooks"]["Stop"][0]["hooks"][0]["command"]
    assert cmd.endswith(_installed_relay_suffix("Stop"))
    assert not (wt / ".bmad-loop").exists()
    env = {"PATH": "", "BMAD_LOOP_RUN_DIR": str(wt), "BMAD_LOOP_TASK_ID": "t1"}
    if os.name == "nt":
        env.update(
            {
                key: os.environ[key]
                for key in ("SystemRoot", "WINDIR", "COMSPEC")
                if key in os.environ
            }
        )
    delivered = subprocess.run(
        cmd,
        shell=True,
        cwd=wt,
        env=env,
        input=json.dumps({"session_id": "worktree-1"}),
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert delivered.returncode == 0 and delivered.stdout == ""
    assert json.loads(next((wt / "events").glob("*.json")).read_text())["event"] == "Stop"


def test_provision_worktree_rewrites_seeded_relative_hook_to_absolute(tmp_path):
    """The main repo's .claude/settings.json carries a $CLAUDE_PROJECT_DIR-relative
    relay command. Seeded into a worktree, that variable resolves to the worktree,
    where no .bmad-loop/ relay exists — the hook fails, no Stop signal ever fires and
    the run stalls. The registration must overwrite the seeded command, which
    merge_hooks alone will not do (it treats the event as already registered)."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    repo.mkdir()
    claude = get_profile("claude")
    assert _register_hooks(repo, claude) == 0
    settings_path = repo / claude.hooks.config_path
    settings = json.loads(settings_path.read_text())
    for event, groups in settings["hooks"].items():
        groups[0]["hooks"][0][
            "command"
        ] = f'python3 "$CLAUDE_PROJECT_DIR"/.bmad-loop/bmad_loop_hook.py {event}'
    settings_path.write_text(json.dumps(settings))
    main_settings = json.loads((repo / claude.hooks.config_path).read_text())
    assert "$CLAUDE_PROJECT_DIR" in main_settings["hooks"]["Stop"][0]["hooks"][0]["command"]

    provision_worktree(wt, [claude], repo, seed_files=[claude.hooks.config_path])

    stop = json.loads((wt / claude.hooks.config_path).read_text())["hooks"]["Stop"]
    assert len(stop) == 1  # replaced, not appended alongside
    cmd = stop[0]["hooks"][0]["command"]
    assert cmd.endswith(_installed_relay_suffix("Stop"))
    assert "$CLAUDE_PROJECT_DIR" not in cmd


@pytest.mark.parametrize(
    "stale_command",
    [
        r"C:\old\bin\bmad-loop.exe relay Stop",
        "/old/bin/bmad-loop relay Stop",
    ],
    ids=["windows", "posix"],
)
def test_provision_worktree_replaces_seeded_relay_from_either_os(tmp_path, stale_command):
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    repo.mkdir()
    profile = get_profile("claude")
    config = repo / profile.hooks.config_path
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "hooks": [
                                {"type": "command", "command": stale_command},
                                {"type": "command", "command": "make lint"},
                            ]
                        }
                    ]
                }
            }
        )
    )

    provision_worktree(wt, [profile], repo, seed_files=[profile.hooks.config_path])

    commands = [
        hook["command"]
        for group in json.loads((wt / profile.hooks.config_path).read_text())["hooks"]["Stop"]
        for hook in group["hooks"]
    ]
    assert commands.count("make lint") == 1
    assert stale_command not in commands
    assert len(commands) == 2
    _assert_installed_relay(next(c for c in commands if c != "make lint"), "Stop")


def test_provision_worktree_tracked_config_rewrite_stays_out_of_commits(project, tmp_path):
    """A project that TRACKS its hook config still gets the relay rewrite — the
    checkout carries the same stale $CLAUDE_PROJECT_DIR command a seeded copy
    would, so #352 stalls there identically — but the rewrite is machine-specific
    and a tracked file cannot be shielded by the worktree exclude (#392): without
    the skip-worktree pin, `git add -A` folds it into the story commit and the
    merge-back hands every other checkout a relay path that does not exist there.
    Asserted through git's own staging answer, since that is what finalize_commit
    and the skill's own commits run. The pin is reported to `on_pinned` with the
    exact text written, the record success teardown checks a story's edit against
    (DW-368). Ablation: drop the `on_pinned` call and `pins` stays empty."""
    repo = project.project
    claude = get_profile("claude")
    hook_rel = claude.hooks.config_path
    assert _register_hooks(repo, claude) == 0
    settings = json.loads((repo / hook_rel).read_text())
    for event, groups in settings["hooks"].items():
        groups[0]["hooks"][0][
            "command"
        ] = f'python3 "$CLAUDE_PROJECT_DIR"/.bmad-loop/bmad_loop_hook.py {event}'
    (repo / hook_rel).write_text(json.dumps(settings))
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "track the hook config")
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    pins: list[tuple[str, str, str]] = []

    provision_worktree(wt, [claude], repo, on_pinned=lambda *a: pins.append(a))

    assert pins == [(hook_rel, claude.hooks.dialect, (wt / hook_rel).read_text(encoding="utf-8"))]
    assert claude.hooks.dialect == "claude-settings-json"
    cmd = json.loads((wt / hook_rel).read_text(encoding="utf-8"))["hooks"]["Stop"][0]["hooks"][0][
        "command"
    ]
    assert cmd.endswith(_installed_relay_suffix("Stop"))
    assert "$CLAUDE_PROJECT_DIR" not in cmd
    git(wt, "add", "-A")
    assert hook_rel not in git(wt, "diff", "--cached", "--name-only").splitlines()
    # and the main checkout keeps the portable command it committed
    assert "$CLAUDE_PROJECT_DIR" in (repo / hook_rel).read_text(encoding="utf-8")


def test_provision_worktree_tracked_portable_config_is_left_alone(project, tmp_path):
    """Non-claude dialects bake the absolute main-repo relay at init
    (_hook_command), so a tracked codex config arrives in the worktree already
    carrying exactly the command provisioning would register: strip-then-merge
    nets to zero. No write may happen and no skip-worktree pin may be set —
    pinning claims orchestrator ownership of a file this run never modified,
    hiding a story's own edit to it for no benefit. Nor is `on_pinned` called, so
    teardown has nothing to check (DW-368)."""
    repo = project.project
    codex = get_profile("codex")
    hook_rel = codex.hooks.config_path
    assert _register_hooks(repo, codex) == 0
    committed = (repo / hook_rel).read_bytes()
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "track the codex hook config")
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    pins: list[tuple[str, str, str]] = []
    provision_worktree(wt, [codex], repo, on_pinned=lambda *a: pins.append(a))

    assert pins == []
    assert (wt / hook_rel).read_bytes() == committed  # no rewrite happened
    assert not git(wt, "ls-files", "-t", "--", hook_rel).startswith("S")  # and no pin
    # a story's own edit to the un-pinned tracked config stays stageable
    (wt / hook_rel).write_text((wt / hook_rel).read_text(encoding="utf-8") + "\n", encoding="utf-8")
    git(wt, "add", "-A")
    assert hook_rel in git(wt, "diff", "--cached", "--name-only").splitlines()


def test_provision_worktree_shared_config_path_keeps_first_profiles_events(tmp_path):
    """Profiles can share a hooks.config_path (user-overlay aliases of one CLI)
    with different event maps. The strip runs once per config file: a later
    profile's pass must not tear out the relay events an earlier one registered —
    otherwise a session completing on an event only the first profile declares
    has no relay and idles to timeout. Events union, first registration wins."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    repo.mkdir()
    claude = get_profile("claude")
    alias = dataclasses.replace(
        claude,
        name="claude-alias",
        hooks=dataclasses.replace(claude.hooks, events={"Notification": "Notification"}),
    )

    provision_worktree(wt, [claude, alias], repo)

    hooks = json.loads((wt / claude.hooks.config_path).read_text(encoding="utf-8"))["hooks"]
    assert "Stop" in hooks  # claude's completion event survived the alias pass
    assert "Notification" in hooks  # and the alias still merged its own event in
    assert hooks["Stop"][0]["hooks"][0]["command"].endswith(_installed_relay_suffix("Stop"))
    assert hooks["Notification"][0]["hooks"][0]["command"].endswith(
        _installed_relay_suffix("Notification")
    )


def test_provision_worktree_tracked_pin_failure_raises(project, tmp_path):
    """The pin is a repair write: when the config is KNOWN tracked and
    `update-index --skip-worktree` fails (here: a held index.lock), provisioning
    must raise rather than journal-and-continue — continuing knowingly leaves
    `git add -A` free to commit the machine-specific relay rewrite and merge it
    back. Observation faults (an unanswerable tracked-probe) still degrade."""
    repo = project.project
    claude = get_profile("claude")
    assert _register_hooks(repo, claude) == 0
    config = repo / claude.hooks.config_path
    settings = json.loads(config.read_text())
    settings["hooks"]["Stop"][0]["hooks"][0][
        "command"
    ] = 'python3 "$CLAUDE_PROJECT_DIR"/.bmad-loop/bmad_loop_hook.py Stop'
    config.write_text(json.dumps(settings))
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "track the hook config")
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    gitdir = Path(git(wt, "rev-parse", "--absolute-git-dir").strip())
    (gitdir / "index.lock").touch()

    with pytest.raises(verify.GitError, match="skip-worktree"):
        provision_worktree(wt, [claude], repo)


def test_strip_relay_hooks_leaves_foreign_handlers(tmp_path):
    """Only bmad relay commands go. A project's own hooks must survive whether they
    hold their own matcher entry or share OURS (a user appending to the relay's
    nested list is an ordinary hand-edit) — as must a probe-capture hook, which
    merge_hooks' dedup also owns but strip deliberately does not — and an event
    that held nothing else is dropped rather than left as an empty list."""
    probe = {
        "matcher": "",
        "hooks": [{"type": "command", "command": "python bmad_loop_probe_hook.py Stop"}],
    }
    config = {
        "hooks": {
            "Stop": [
                {
                    "matcher": "",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "python /proj/.bmad-loop/bmad_loop_hook.py Stop",
                        }
                    ],
                },
                {"matcher": "", "hooks": [{"type": "command", "command": "make lint"}]},
                probe,
                {
                    "matcher": "",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "python /proj/.bmad-loop/bmad_loop_hook.py Stop",
                        },
                        {"type": "command", "command": "make fmt"},
                    ],
                },
            ],
            "SessionStart": [
                {
                    "matcher": "",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "python /proj/.bmad-loop/bmad_loop_hook.py start",
                        }
                    ],
                }
            ],
        }
    }
    assert strip_relay_hooks(config, "claude-settings-json") is True
    assert config["hooks"]["Stop"] == [
        {"matcher": "", "hooks": [{"type": "command", "command": "make lint"}]},
        probe,
        {"matcher": "", "hooks": [{"type": "command", "command": "make fmt"}]},
    ]
    assert "SessionStart" not in config["hooks"]
    # idempotent: nothing left to remove
    assert strip_relay_hooks(config, "claude-settings-json") is False


@pytest.mark.parametrize(
    "stale_command",
    [
        r"C:\old\bin\bmad-loop.exe relay Stop",
        "/old/bin/bmad-loop relay Stop",
    ],
    ids=["windows", "posix"],
)
def test_strip_relay_hooks_removes_installed_relay_from_either_os(stale_command):
    config = {
        "hooks": {
            "Stop": [
                {
                    "hooks": [
                        {"type": "command", "command": stale_command},
                        {"type": "command", "command": "make lint"},
                    ]
                }
            ]
        }
    }

    assert strip_relay_hooks(config, "claude-settings-json") is True
    assert config["hooks"]["Stop"] == [{"hooks": [{"type": "command", "command": "make lint"}]}]


def test_provision_worktree_covers_multiple_profiles(tmp_path):
    """Dev=claude + review=codex provisions both skill trees (.claude/skills and
    .agents/skills) and both hook configs."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    claude, codex = get_profile("claude"), get_profile("codex")
    provision_worktree(wt, [claude, codex], repo)

    assert (wt / claude.skill_tree / "bmad-loop-sweep" / "SKILL.md").is_file()
    assert (wt / codex.skill_tree / "bmad-loop-sweep" / "SKILL.md").is_file()
    assert (wt / claude.hooks.config_path).is_file()
    assert (wt / codex.hooks.config_path).is_file()


def test_provision_worktree_does_not_clobber_existing_skill(tmp_path):
    """A skill the checkout already carries (project commits its own skill tree)
    is left untouched, so no diff is merged back."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    claude = get_profile("claude")
    existing = wt / claude.skill_tree / "bmad-loop-sweep" / "SKILL.md"
    existing.parent.mkdir(parents=True)
    existing.write_text("COMMITTED", encoding="utf-8")

    provision_worktree(wt, [claude], repo)
    assert existing.read_text() == "COMMITTED"
    # a skill that was absent is still laid down
    assert (wt / claude.skill_tree / "bmad-loop-resolve" / "SKILL.md").is_file()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_copy_skills_refuses_a_skill_tree_symlinked_out_of_the_project(tmp_path):
    # The `init` counterpart of the provision_* symlink refusals below. The profile
    # guards are lexical and run at load, so `skill_tree` naming an ordinary
    # project-relative directory passes all three even when that directory is a link
    # out of the tree; only resolution sees it. This loop rmtree's under `force`, and
    # its `_copy_traversable` call supplies neither containment root, so nothing
    # downstream would have caught it.
    project, outside = tmp_path / "proj", tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    (project / "skills").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ProfileError, match="does not resolve inside the project"):
        install_mod._copy_skills(project, ("skills",), False)

    assert list(outside.iterdir()) == []  # nothing written through the link


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_copy_skills_refuses_a_skill_tree_that_resolves_to_the_project_root(tmp_path):
    # `is_relative_to` is true for equal paths, so an inside-check passes a tree that
    # resolves to the project ITSELF — the same "a path is relative to itself" hole
    # this guard family exists to close in the seed loop. Left unguarded, the bundled
    # skill dirs land at top level and --force-skills rmtree's any root directory
    # whose name collides with one of them.
    project = tmp_path / "proj"
    project.mkdir()
    (project / "skills").symlink_to(project, target_is_directory=True)
    decoy = project / MODULE_SKILLS[0]
    decoy.mkdir()
    (decoy / "PRECIOUS").write_text("KEEP", encoding="utf-8")

    with pytest.raises(ProfileError, match="does not resolve inside the project"):
        install_mod._copy_skills(project, ("skills",), True)  # force: the rmtree path

    assert (decoy / "PRECIOUS").read_text() == "KEEP"  # never rmtree'd


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_init_fails_when_a_skill_tree_escapes_the_project(tmp_path, capsys):
    # The refusal has to reach the exit code: a skipped tree leaves every later
    # session without the skills it dispatches, and `init complete` + 0 over that is
    # an unattended-setup trap.
    claude = get_profile("claude")
    # the escape target must sit outside the PROJECT, so the project cannot be
    # tmp_path itself — a sibling under tmp_path would still resolve inside it
    project, outside = tmp_path / "proj", tmp_path / "outside"
    outside.mkdir()
    (project / Path(claude.skill_tree).parent).mkdir(parents=True)
    (project / claude.skill_tree).symlink_to(outside, target_is_directory=True)

    assert install_into(project) == 1

    out = capsys.readouterr().out
    assert "does not resolve inside the project" in out
    assert "init complete" not in out


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_copy_skills_still_installs_into_an_ordinary_tree(tmp_path):
    # the containment check must not cost the normal path — ablation partner for
    # the refusal above, which would otherwise pass if _copy_skills refused always
    project = tmp_path / "proj"
    project.mkdir()

    assert install_mod._copy_skills(project, ("skills",), False) is False

    for skill in MODULE_SKILLS:
        assert (project / "skills" / skill / "SKILL.md").is_file()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_register_hooks_refuses_a_config_path_symlinked_out_of_the_project(tmp_path, capsys):
    project, outside = tmp_path / "proj", tmp_path / "outside"
    claude = get_profile("claude")
    (project / Path(claude.hooks.config_path).parent).mkdir(parents=True)
    outside.write_text('{"env":{"KEEP":"BYTE-IDENTICAL"}}\n', encoding="utf-8")
    before = outside.read_bytes()
    (project / claude.hooks.config_path).symlink_to(outside)

    assert install_mod._register_hooks(project, claude) == 1

    assert outside.read_bytes() == before  # the escape target is untouched
    assert "escapes the project" in capsys.readouterr().out


def _worktree_snapshot(root: Path) -> str:
    # every path git can see, ignored ones included: an init write anywhere in the
    # sandbox — hook config, skills, a top-level policy.toml — changes this listing
    return git(root, "status", "--porcelain", "--ignored", "--untracked-files=all")


def _assert_init_left_no_state(root: Path, before: str, capsys) -> None:
    # the #771 refusal runs before init's first write: the sandbox reads exactly as
    # it did once the link was planted — and no `init complete` over a failed setup
    out = capsys.readouterr().out
    assert "FAIL: init target escapes the project" in out
    assert "init complete" not in out
    assert _worktree_snapshot(root) == before
    claude = get_profile("claude")
    assert not (root / claude.hooks.config_path).exists()
    assert not (root / claude.skill_tree).exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_init_refuses_a_bmad_loop_dir_symlinked_out_of_the_project(project, tmp_path, capsys):
    root, outside = project.project, tmp_path / "outside"
    outside.mkdir()
    (root / ".bmad-loop").symlink_to(outside, target_is_directory=True)
    before = _worktree_snapshot(root)

    assert install_into(root) == 1

    assert list(outside.iterdir()) == []  # no policy.toml through the link
    _assert_init_left_no_state(root, before, capsys)


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_init_refuses_a_bmad_loop_dir_that_resolves_to_the_project_root(project, capsys):
    # The row that grades the `.bmad-loop` check ALONE: an out-of-project link is
    # also caught by the policy.toml check (it resolves through the same link), but
    # a link back to the root leaves policy.toml strictly below the project — only
    # the strictly-below test on the directory itself refuses the top-level write.
    root = project.project
    (root / ".bmad-loop").symlink_to(root, target_is_directory=True)
    before = _worktree_snapshot(root)

    assert install_into(root) == 1

    assert not (root / "policy.toml").exists()
    _assert_init_left_no_state(root, before, capsys)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows junctions")
def test_init_refuses_a_bmad_loop_dir_junctioned_out_of_the_project(project, tmp_path, capsys):
    # the redirect an unprivileged Windows session can plant without elevation
    import _winapi

    root, outside = project.project, tmp_path / "outside"
    outside.mkdir()
    _winapi.CreateJunction(str(outside), str(root / ".bmad-loop"))
    before = _worktree_snapshot(root)

    assert install_into(root) == 1

    assert list(outside.iterdir()) == []
    _assert_init_left_no_state(root, before, capsys)


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_init_refuses_a_dangling_policy_symlink_out_of_the_project(project, tmp_path, capsys):
    # dangling: `is_file()` is False, so the unguarded path wrote THROUGH it
    root, outside = project.project, tmp_path / "outside"
    (root / ".bmad-loop").mkdir()
    outside.mkdir()
    (root / ".bmad-loop" / "policy.toml").symlink_to(outside / "policy.toml")
    before = _worktree_snapshot(root)

    assert install_into(root) == 1

    assert not (outside / "policy.toml").exists()
    _assert_init_left_no_state(root, before, capsys)


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_init_refuses_a_gitignore_symlinked_out_of_the_project(project, tmp_path, capsys):
    root, outside = project.project, tmp_path / "outside.gitignore"
    outside.write_text("node_modules/", encoding="utf-8")
    before_bytes = outside.read_bytes()
    (root / ".gitignore").unlink()  # the sandbox's tracked one, swapped for the link
    (root / ".gitignore").symlink_to(outside)
    before = _worktree_snapshot(root)

    assert install_into(root) == 1

    assert outside.read_bytes() == before_bytes
    _assert_init_left_no_state(root, before, capsys)


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_init_appends_through_a_gitignore_symlinked_inside_the_project(project):
    # an in-repo indirection the operator arranged: appended through, still a link,
    # the target's content and mode intact — the ablation partner of the refusal
    root = project.project
    real = root / "config" / "ignore"
    real.parent.mkdir()
    real.write_text("node_modules/\n", encoding="utf-8")
    real.chmod(0o640)
    link = root / ".gitignore"
    link.unlink()
    link.symlink_to(real)

    assert install_into(root, skills=False) == 0

    assert link.is_symlink()
    text = real.read_text(encoding="utf-8")
    assert text.startswith("node_modules/\n")
    assert ".bmad-loop/runs/" in text and ".bmad-loop/policy.toml" in text
    assert stat.S_IMODE(real.stat().st_mode) == 0o640


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_init_gitignore_append_preserves_content_mode_and_is_idempotent(project):
    # characterization of the ordinary-file path the #771 guard must not cost
    gitignore = project.project / ".gitignore"
    gitignore.write_bytes(b"node_modules/\n*.log")  # no trailing newline
    gitignore.chmod(0o640)

    assert install_into(project.project, skills=False) == 0

    assert gitignore.read_bytes() == (
        b"node_modules/\n*.log\n"
        b".bmad-loop/runs/\n.bmad-loop/cache/\n.bmad-loop/policy.toml\n"
        + f"{RENDER_DIR_REL}/\n".encode()
    )
    assert stat.S_IMODE(gitignore.stat().st_mode) == 0o640
    after_first = gitignore.read_bytes()

    assert install_into(project.project, skills=False) == 0
    assert gitignore.read_bytes() == after_first


# ------------------------------------------------ atomic hook-config rewrite (#379)
#
# `_register_hooks` and `provision_worktree` both PARSE the operator's hook config,
# merge the relay registration into the parsed object, and write the whole thing
# back. The permission allowlist, `env`, the MCP entries and the project's own hooks
# survive only because they round-trip through that one rewrite — so a truncating
# write does not lose "the hooks", it loses the file.

_OPERATOR_SETTINGS = (
    json.dumps(
        {
            "permissions": {"allow": ["Bash(git status:*)", "Read(//srv/notes/**)"], "deny": []},
            "env": {"HOUSE_TOKEN": "keep-me"},
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Bash", "hooks": [{"type": "command", "command": "make lint"}]}
                ]
            },
            "mcpServers": {"house": {"command": "node", "args": ["mcp.js"]}},
        },
        indent=2,
    )
    + "\n"
)


def _operator_keys(path: Path) -> dict:
    """Everything in the operator's settings that is not ours to touch."""
    parsed = json.loads(path.read_text(encoding="utf-8"))
    return {
        "permissions": parsed["permissions"],
        "env": parsed["env"],
        "mcpServers": parsed["mcpServers"],
        "PreToolUse": parsed["hooks"]["PreToolUse"],
    }


def test_register_hooks_merge_preserves_the_operators_own_settings(tmp_path):
    """The positive control for the two rows below, and the statement of what is at
    risk: the merge keeps every key it did not come for.

    Without this, the write-failure row could pass over a rewrite that had already
    lost the allowlist before any fault — "the bytes did not change" says nothing
    about what the successful path writes."""
    project = tmp_path / "proj"
    project.mkdir()
    claude = get_profile("claude")
    config = project / claude.hooks.config_path
    config.parent.mkdir(parents=True)
    config.write_text(_OPERATOR_SETTINGS, encoding="utf-8")
    before = _operator_keys(config)

    assert _register_hooks(project, claude) == 0

    assert _operator_keys(config) == before
    hooks = json.loads(config.read_text(encoding="utf-8"))["hooks"]
    assert set(claude.hooks.events) <= set(hooks)
    # names the relay marker the write-failure row asserts ABSENT, so that row's
    # negative is graded against a string this path provably produces
    assert _installed_relay_suffix("Stop") in hooks["Stop"][0]["hooks"][0]["command"]


def test_a_truncated_hook_config_makes_the_next_init_refuse(tmp_path, capsys):
    """The PRE-FIX failure mode this phase makes unreachable, pinned as a property
    of the FILE FORMAT rather than of the writer — deliberately green on both sides
    of the fix, because nothing else in the suite states what a short write here
    costs.

    JSON has no partial-read: a prefix of an object is not a smaller object, it is
    a parse error. So unlike the board and the ledgers, this truncation is LOUD —
    and loud in the worst way. `init` refuses, and the message it prints tells the
    human to go fix a file that this very tool shredded on its last run, with no
    copy of the lost content anywhere. The re-run cannot repair it either: the
    refusal comes before the merge, so init never writes again."""
    project = tmp_path / "proj"
    project.mkdir()
    claude = get_profile("claude")
    config = project / claude.hooks.config_path
    config.parent.mkdir(parents=True)
    config.write_text(_OPERATOR_SETTINGS, encoding="utf-8")
    assert _register_hooks(project, claude) == 0  # whole file: merged and moved on
    whole = config.read_text(encoding="utf-8")
    capsys.readouterr()

    # a short write, cut deterministically inside the object rather than at a
    # fraction of the length: what a torn ENOSPC write publishes is a prefix.
    config.write_text(whole[: whole.index('"env"')], encoding="utf-8")

    assert _register_hooks(project, claude) == 1

    assert "is not valid JSON; fix it and re-run init" in capsys.readouterr().out
    assert "HOUSE_TOKEN" not in config.read_text(encoding="utf-8")  # and it is gone


def test_register_hooks_write_failure_raises_and_leaves_the_config_entire(tmp_path, monkeypatch):
    """#379. The registration is a read-modify-rewrite, so the truncating
    `write_text` it replaced could publish the prefix the row above characterizes.
    The helper writes a temp and replaces it, so a fault leaves the original whole.

    The raise is deliberate and is NOT caught into the `return 1` arm above: that
    arm's message is "your file is broken, fix it", which would be a lie about a
    file still sitting intact on disk. A write that could not happen is init
    failing, and init already fails by exception elsewhere.

    Patched at install's OWN binding of the helper, never `Path.write_text`: the
    helper writes through an `mkstemp` fd via `os.fdopen`, so a `Path` patch never
    fires and this would pass having exercised nothing.

    Ablation: restore `config_path.write_text(...)` at the call site and this
    reddens alone."""
    project = tmp_path / "proj"
    project.mkdir()
    claude = get_profile("claude")
    config = project / claude.hooks.config_path
    config.parent.mkdir(parents=True)
    config.write_text(_OPERATOR_SETTINGS, encoding="utf-8")
    before = config.read_bytes()

    def boom(path, text, *, follow_symlinks=True, require_writable_target=False):
        raise OSError("no space left on device")

    monkeypatch.setattr(install_mod, "atomic_write_text", boom)
    with pytest.raises(OSError, match="no space left"):
        _register_hooks(project, claude)

    assert config.read_bytes() == before
    assert _operator_keys(config)["env"] == {"HOUSE_TOKEN": "keep-me"}
    assert "bmad_loop_hook" not in config.read_text(encoding="utf-8")  # the lost mutation


def test_register_hooks_refuses_a_readonly_config(tmp_path):
    """#597 at this site. `os.replace` needs write permission on the parent
    DIRECTORY, never on the entry it replaces, so a settings.json the operator
    marked read-only was rewritten anyway — and because this site inherits the
    target's mode it came back reading `0444`, leaving nothing in the permission
    bits to record that init had edited it. This file is the operator's own: the
    merge above round-trips their allowlist, env, MCP entries and their own hooks.

    `require_writable_target=True` is the WHOLE change here — `follow_symlinks`
    stays at the default (the row below depends on that), so this site is
    deliberately not a confined writer.

    `0o444` sets the READONLY attribute on win32 too, so this runs unskipped on
    both platforms; the chmod is on a file in this test's own tmp_path and is
    restored in a `finally`, because Windows rmtree refuses a READONLY leftover.

    Ablation: drop `require_writable_target=True` at the call and this fails
    `DID NOT RAISE`, with `bmad_loop_hook` registered into a file still `0444`."""
    project = tmp_path / "proj"
    project.mkdir()
    claude = get_profile("claude")
    config = project / claude.hooks.config_path
    config.parent.mkdir(parents=True)
    config.write_text(_OPERATOR_SETTINGS, encoding="utf-8")
    before = config.read_bytes()
    config.chmod(0o444)
    try:
        with pytest.raises(PermissionError):
            _register_hooks(project, claude)
    finally:
        config.chmod(0o644)

    assert config.read_bytes() == before
    assert "bmad_loop_hook" not in config.read_text(encoding="utf-8")
    assert list(config.parent.glob("*.tmp")) == []  # a refusal stages nothing


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_register_hooks_writes_through_a_config_symlinked_inside_the_project(tmp_path):
    """The row that grades this SITE's `follow_symlinks` argument — the default,
    which is what preserves the behaviour of the `write_text` it replaced.

    An out-of-project link is refused above by `_confined_to`, which resolves before
    it compares, so the only links that REACH this write point back inside the
    project: an in-repo indirection the operator arranged. Replacing the name
    instead would turn the link into a regular file on the first `init` and leave
    them editing a settings file nothing reads.

    Ablation: pass `follow_symlinks=False` at the call site and this reddens
    alone — the link becomes a regular file and `real` keeps its pre-init bytes."""
    project = tmp_path / "proj"
    claude = get_profile("claude")
    link = project / claude.hooks.config_path
    link.parent.mkdir(parents=True)
    real = project / "config" / "claude-settings.json"
    real.parent.mkdir(parents=True)
    real.write_text(_OPERATOR_SETTINGS, encoding="utf-8")
    link.symlink_to(real)

    assert _register_hooks(project, claude) == 0

    assert link.is_symlink()  # still a link, not turned into a regular file
    assert set(claude.hooks.events) <= set(json.loads(real.read_text())["hooks"])
    assert _operator_keys(real)["env"] == {"HOUSE_TOKEN": "keep-me"}


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_provision_refuses_a_live_hook_config_symlink(tmp_path):
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    claude = get_profile("claude")
    repo.mkdir()
    (wt / ".claude").mkdir(parents=True)
    outside = tmp_path / "outside-settings.json"
    outside.write_text('{"env":{"KEEP":"BYTE-IDENTICAL"}}\n', encoding="utf-8")
    before = outside.read_bytes()
    (wt / claude.hooks.config_path).symlink_to(outside)

    provision_worktree(wt, [claude], repo)

    assert outside.read_bytes() == before
    assert (wt / claude.hooks.config_path).is_symlink()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_provision_refuses_a_dangling_hook_config_symlink(tmp_path):
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    claude = get_profile("claude")
    repo.mkdir()
    (wt / ".claude").mkdir(parents=True)
    target = wt / "not-checked-out.json"
    (wt / claude.hooks.config_path).symlink_to(target)

    provision_worktree(wt, [claude], repo)

    assert not target.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_provision_refuses_a_hook_config_below_a_symlinked_parent(tmp_path):
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    claude = get_profile("claude")
    repo.mkdir()
    wt.mkdir()
    outside = tmp_path / "outside-config"
    outside.mkdir()
    (wt / ".claude").symlink_to(outside, target_is_directory=True)

    provision_worktree(wt, [claude], repo)

    assert list(outside.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_provision_refuses_a_cyclic_hook_config_symlink(tmp_path):
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    claude = get_profile("claude")
    repo.mkdir()
    config = wt / claude.hooks.config_path
    config.parent.mkdir(parents=True)
    config.symlink_to(config)

    provision_worktree(wt, [claude], repo)

    assert config.is_symlink()


def test_provision_worktree_merge_preserves_the_operators_own_settings(tmp_path):
    """The positive control for the row below, and the reason the write matters at
    all here: the config being rewritten is the SEEDED copy of the operator's own,
    so the allowlist, `env` and the MCP entries the isolated session needs all
    round-trip through this one call.

    It also establishes the precondition the fault row depends on — the write is
    guarded by `if config != baseline_config`, so a shape where strip-then-merge
    nets to zero never reaches it and any fault injected there passes vacuously.
    This shape provably does reach it: the file changed."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    repo.mkdir()
    claude = get_profile("claude")
    config = wt / claude.hooks.config_path
    config.parent.mkdir(parents=True)
    config.write_text(_OPERATOR_SETTINGS, encoding="utf-8")
    before = _operator_keys(config)

    provision_worktree(wt, [claude], repo)

    assert _operator_keys(config) == before
    hooks = json.loads(config.read_text(encoding="utf-8"))["hooks"]
    assert set(claude.hooks.events) <= set(hooks)
    assert _installed_relay_suffix("Stop") in hooks["Stop"][0]["hooks"][0]["command"]


def test_provision_worktree_gates_stop_failure_on_the_cli_version(tmp_path, monkeypatch):
    """#865: provisioning applies init's version gate. A seeded config carrying a
    StopFailure relay (written while the CLI was newer) loses it below the
    floor, the Stop relay stays, and the omission reaches `on_hook_gated` — the
    engine journals it as `worktree-hook-gated`.

    Ablation: drop the `on_hook_gated` loop in `provision_worktree` and `notes`
    stays empty."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    repo.mkdir()
    claude = get_profile("claude")
    config = wt / claude.hooks.config_path
    config.parent.mkdir(parents=True)
    seeded = json.loads(_OPERATOR_SETTINGS)
    seeded.setdefault("hooks", {})["StopFailure"] = [
        {"hooks": [{"type": "command", "command": "/opt/bin/bmad-loop relay StopFailure"}]}
    ]
    config.write_text(json.dumps(seeded), encoding="utf-8")
    monkeypatch.setattr(install_mod, "cli_version", lambda profile: (2, 1, 77))
    notes: list[str] = []

    provision_worktree(wt, [claude], repo, on_hook_gated=notes.append)

    hooks = json.loads(config.read_text(encoding="utf-8"))["hooks"]
    assert "StopFailure" not in hooks
    assert _installed_relay_suffix("Stop") in hooks["Stop"][0]["hooks"][0]["command"]
    assert len(notes) == 1 and notes[0].startswith("StopFailure hook not registered (claude)")


def test_provision_worktree_write_failure_raises_and_leaves_the_config_entire(
    tmp_path, monkeypatch
):
    """#379, the second of the two hook-config rewriters. Same read-modify-rewrite
    as `_register_hooks`, worse consequence: nothing re-reads this file to complain.
    The isolated session simply starts against a settings file whose JSON no longer
    parses, the CLI falls back to its defaults, the Stop hook is not registered, and
    the run idles to timeout with no diagnostic naming the cause.

    Patched at worktree_flow's OWN binding: the site reached is the module's only
    user of `atomic_write_text`, so no filename filter is needed to know which write
    the fault landed on — but it must not be `Path.write_text`, which the helper's
    `mkstemp` fd never goes through.

    That the raise arrives at all is the non-vacuity proof: the boom is unreachable
    unless `config != baseline_config` let control past the guard, which is the
    precondition the row above pins independently.

    No symlink row pairs with this one, unlike `_register_hooks`: the component-wise
    refusal walk above the write skips the profile entirely when any component of
    the path is a link, so `follow_symlinks` is unobservable at this site and the
    four `test_provision_refuses_*_symlink` rows are what grade it.

    Ablation: restore `config_path.write_text(...)` at the call site and this
    reddens alone."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    repo.mkdir()
    claude = get_profile("claude")
    config = wt / claude.hooks.config_path
    config.parent.mkdir(parents=True)
    config.write_text(_OPERATOR_SETTINGS, encoding="utf-8")
    before = config.read_bytes()

    import bmad_loop.worktree_flow as wtf

    def boom(path, text, *, follow_symlinks=True, require_writable_target=False):
        raise OSError("no space left on device")

    monkeypatch.setattr(wtf, "atomic_write_text", boom)
    with pytest.raises(OSError, match="no space left"):
        provision_worktree(wt, [claude], repo)

    assert config.read_bytes() == before
    assert _operator_keys(config)["mcpServers"] == {
        "house": {"command": "node", "args": ["mcp.js"]}
    }
    assert "bmad_loop_hook" not in config.read_text(encoding="utf-8")  # the lost mutation


def test_provision_worktree_refuses_a_readonly_hook_config(tmp_path):
    """#597 at the second hook-config rewriter. Same mechanism as
    `_register_hooks` — a temp-and-replace never opens the entry it replaces, so a
    read-only settings file was rewritten and its `0444` restored — and the same
    fix, `require_writable_target=True` and nothing else: the component-wise
    refusal walk above the write is stricter than a confined writer's, so
    converting this site would relax it.

    This is the operator's own settings file, seeded into the worktree and
    round-tripped through the parse above, which is why a read-only one is a
    refusal rather than a silent overwrite.

    `0o444` sets the win32 READONLY attribute, so this runs on both platforms; the
    chmod is restored in a `finally` because Windows rmtree refuses a READONLY
    leftover.

    Ablation: drop `require_writable_target=True` at the call and this fails
    `DID NOT RAISE`, with the hook registered into a file still `0444`."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    repo.mkdir()
    claude = get_profile("claude")
    config = wt / claude.hooks.config_path
    config.parent.mkdir(parents=True)
    config.write_text(_OPERATOR_SETTINGS, encoding="utf-8")
    before = config.read_bytes()
    config.chmod(0o444)
    try:
        with pytest.raises(PermissionError):
            provision_worktree(wt, [claude], repo)
    finally:
        config.chmod(0o644)

    assert config.read_bytes() == before
    assert "bmad_loop_hook" not in config.read_text(encoding="utf-8")
    assert list(config.parent.glob("*.tmp")) == []  # a refusal stages nothing


def test_provision_worktree_refuses_an_unparseable_hook_config(tmp_path):
    """#592: a seeded config that will not parse stops provisioning; it is never read
    as an empty document.

    The swallowed `config = {}` this replaces was not a degrade but a destructive
    write. `baseline_config` deep-copies whatever the parse produced, so an empty dict
    GUARANTEES the `config != baseline_config` gate fires and the merge publishes a
    hooks-only file over the allowlist, `env` and MCP entries the isolated session
    needs — silently, and over the very evidence of the earlier fault that tore it.
    `_register_hooks` has always refused this exact shape
    (`test_a_truncated_hook_config_makes_the_next_init_refuse`); one file format, one
    policy.

    Truncated at `"env"` rather than at a fraction of the length: what a torn write
    publishes is a prefix of the object, and JSON has no partial read.

    Ablation: restore `config = {}` in the `except` and this reddens — no raise, and
    the relay marker lands in a file that no longer holds HOUSE_TOKEN."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    repo.mkdir()
    claude = get_profile("claude")
    config = wt / claude.hooks.config_path
    config.parent.mkdir(parents=True)
    config.write_text(_OPERATOR_SETTINGS[: _OPERATOR_SETTINGS.index('"env"')], encoding="utf-8")
    before = config.read_bytes()  # snapshot AFTER the write: Windows translates newlines

    with pytest.raises(verify.GitError, match="cannot be parsed") as excinfo:
        provision_worktree(wt, [claude], repo)

    assert config.read_bytes() == before  # the operator's bytes, left for inspection
    assert "bmad_loop_hook" not in config.read_text(encoding="utf-8")  # nothing published
    # Nothing seeded this copy, so the remedy sends the repair to the branch rather
    # than to a main-checkout file that never supplied these bytes (the seeded lane
    # is pinned by test_provision_worktree_refusal_sends_the_repair_to_the_main_checkout).
    assert "commit a repaired" in str(excinfo.value)
    assert "target branch" in str(excinfo.value)


def test_provision_worktree_refuses_an_undecodable_hook_config(tmp_path):
    """The same refusal for bytes that are not UTF-8 at all — the second member of the
    `except` tuple, and the reason it is a tuple.

    `read_text(encoding="utf-8")` raises `UnicodeDecodeError`, which is not a
    `JSONDecodeError` and which `run_isolated` — catching only `GitError` — does not
    handle either. Before this it left the parse site as an uncaught crash of the
    engine loop rather than an escalation of the story; the tuple turns that crash
    into the same clean refusal as the row above.

    Written with `write_bytes` because there is no text form of these bytes.

    Ablation: drop `UnicodeDecodeError` from the tuple and this reddens with the raw
    `UnicodeDecodeError` while the truncated row above stays green."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    repo.mkdir()
    claude = get_profile("claude")
    config = wt / claude.hooks.config_path
    config.parent.mkdir(parents=True)
    config.write_bytes(b'{"permissions": \xff}')
    before = config.read_bytes()

    with pytest.raises(verify.GitError, match="cannot be parsed"):
        provision_worktree(wt, [claude], repo)

    assert config.read_bytes() == before
    assert b"bmad_loop_hook" not in config.read_bytes()


def test_provision_worktree_refusal_sends_the_repair_to_the_main_checkout(tmp_path):
    """#592: when the unparseable copy really was SEEDED, the refusal names the
    main-checkout file it was seeded from and sends the repair there.

    The worktree is disposable and repairing it is not what un-escalates the story:
    `Phase.ESCALATED` is terminal with no transition out (`statemachine.py`), so the
    only way back into the run is a re-arm — and a re-arm discards this worktree
    (`engine._finish_inflight` -> `discard_worktree`) and mounts a fresh one, whose
    copy-when-absent seeding pulls this config from `repo_root` again. A repair
    applied only to the copy the parse read is therefore thrown away before the next
    drive, and the identical refusal recurs.

    Seeded for real rather than hand-placed: the destination is absent, so the seed
    loop actually copies and records the entry, which is what the message reads.

    Ablation: remove the `_record_seeded(...)` after the direct-file arm's
    `seeded.append(rel)` and this reddens, falling back to target-branch guidance —
    together with the whole-tree directory row and the failed-`copy2` row, which
    reach the same call. The recursion and glob rows stay green, each having its
    own."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    wt.mkdir()
    claude = get_profile("claude")
    truncated = _OPERATOR_SETTINGS[: _OPERATOR_SETTINGS.index('"env"')]
    source = repo / claude.hooks.config_path  # the only copy; seeding carries it in
    source.parent.mkdir(parents=True)
    source.write_text(truncated, encoding="utf-8")

    with pytest.raises(verify.GitError, match="cannot be parsed") as excinfo:
        provision_worktree(wt, [claude], repo, seed_files=[claude.hooks.config_path])

    message = str(excinfo.value)
    assert str(source) in message  # where a durable repair has to land
    assert "in the main checkout" in message
    assert "re-arm" in message  # not a bare resume: a terminal story is skipped
    assert "bmad-loop resolve <run-id> --no-interactive" in message  # runnable as given
    assert source.read_text(encoding="utf-8") == truncated  # the source is never touched


def test_provision_worktree_refusal_does_not_blame_a_config_it_never_seeded(tmp_path):
    """#592: EXISTENCE IS NOT PROVENANCE. Seeding is copy-when-absent, so a config the
    project tracks is skipped as an occupied destination and arrives with the branch
    checkout — the main-checkout counterpart never supplied these bytes.

    Reading a counterpart's mere existence as provenance sends the operator to repair
    a file that can already be correct, exactly as it is here: the main checkout holds
    the GOOD settings while the worktree copy is torn. Worse, the repair would not
    take — a re-arm mounts a fresh worktree from the branch, checking the committed
    (still torn) version out again. So this lane is told to commit on the target
    branch, and the main-checkout path is not named at all.

    Ablation: swap the `seeded_from` lookup back to an existence test
    (`_is_file(repo_root / seed_rel)`) and this row reddens on all three assertions
    while the seeded row above stays green."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    claude = get_profile("claude")
    source = repo / claude.hooks.config_path  # exists, and is perfectly valid
    source.parent.mkdir(parents=True)
    source.write_text(_OPERATOR_SETTINGS, encoding="utf-8")
    config = wt / claude.hooks.config_path  # occupied -> the seed loop skips it
    config.parent.mkdir(parents=True)
    config.write_text(_OPERATOR_SETTINGS[: _OPERATOR_SETTINGS.index('"env"')], encoding="utf-8")

    with pytest.raises(verify.GitError, match="cannot be parsed") as excinfo:
        provision_worktree(wt, [claude], repo, seed_files=[claude.hooks.config_path])

    message = str(excinfo.value)
    assert "commit a repaired" in message  # the branch supplies it, so commit there
    assert "target branch" in message
    assert "in the main checkout" not in message  # never seeded from there
    assert str(source) not in message  # and that file is not the one to repair


def test_provision_worktree_refusal_names_a_config_seeded_as_a_directory_child(tmp_path):
    """#592: the config need not be the seed ENTRY to have been seeded — a directory
    entry carries it in as a child, and the refusal still names the file it came from.

    `seeded` cannot answer this: a directory entry appends its own rel and nothing
    else, so `.claude/settings.json` is missing from a ledger that recorded
    `.claude` — even though seeding is exactly what wrote it. The seed list is not
    fixed either; `.claude` reaches `seed_files` through the policy's own
    `[scm] worktree_seed`, which is appended OUTSIDE the `seed_adapter_defaults`
    block that appends `config_path`.

    Ablation: read provenance from `seed_rel in seeded` again and this reddens on all
    three assertions — it advises committing the file on the branch — while the
    entry-seeded row above stays green."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    wt.mkdir()
    claude = get_profile("claude")
    seed_dir = str(PurePosixPath(claude.hooks.config_path).parent)  # ".claude"
    truncated = _OPERATOR_SETTINGS[: _OPERATOR_SETTINGS.index('"env"')]
    source = repo / claude.hooks.config_path
    source.parent.mkdir(parents=True)
    source.write_text(truncated, encoding="utf-8")

    with pytest.raises(verify.GitError, match="cannot be parsed") as excinfo:
        provision_worktree(wt, [claude], repo, seed_files=[seed_dir])

    message = str(excinfo.value)
    assert str(source) in message  # the file that really supplied the bytes
    assert "in the main checkout" in message
    assert "commit a repaired" not in message  # the branch never carried it
    assert source.read_text(encoding="utf-8") == truncated  # the source is never touched


def test_provision_worktree_refusal_names_a_config_seeded_into_an_existing_dir(tmp_path):
    """The same lane through the OTHER directory arm: seeding recursed into a
    destination that already existed and copied this config as a missing child.

    `.claude` is only copied WHOLESALE when the worktree lacks it entirely (the row
    above). A real worktree checks its tracked children out, so the directory is
    normally already there and the entry takes the child-by-child recursion instead —
    a separate call site, with its own provenance record. Distinguishing them matters
    because it is the arm that skips occupied children, which is what the row below
    grades.

    Ablation: remove the `_record_seeded(...)` after the recursion arm's
    `seeded.append(rel)` and this reddens alone — the whole-tree and glob rows go on
    passing, since each records through its own call."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    claude = get_profile("claude")
    seed_dir = str(PurePosixPath(claude.hooks.config_path).parent)
    truncated = _OPERATOR_SETTINGS[: _OPERATOR_SETTINGS.index('"env"')]
    source = repo / claude.hooks.config_path
    source.parent.mkdir(parents=True)
    source.write_text(truncated, encoding="utf-8")
    # the destination dir exists (a checkout carries its tracked children) but the
    # gitignored config does not -> recursion copies exactly that child in
    (wt / seed_dir).mkdir(parents=True)
    (wt / seed_dir / "tracked.json").write_text("{}", encoding="utf-8")

    with pytest.raises(verify.GitError, match="cannot be parsed") as excinfo:
        provision_worktree(wt, [claude], repo, seed_files=[seed_dir])

    message = str(excinfo.value)
    assert str(source) in message
    assert "in the main checkout" in message
    assert "commit a repaired" not in message


def test_provision_worktree_refusal_names_a_config_seeded_by_a_glob(tmp_path):
    """And through the third seeding arm: a `seed_globs` pattern whose expansion
    supplied the config.

    Each arm records its own copies, so each needs its own row — a plugin pulling a
    generated tree in by pattern gets the same honest provenance as an explicit
    entry, rather than the branch-lane advice to commit a gitignored file.

    Ablation: remove the `_record_seeded(...)` after `seeded.append(rel.as_posix())`
    and this reddens alone."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    wt.mkdir()
    claude = get_profile("claude")
    seed_dir = str(PurePosixPath(claude.hooks.config_path).parent)
    truncated = _OPERATOR_SETTINGS[: _OPERATOR_SETTINGS.index('"env"')]
    source = repo / claude.hooks.config_path
    source.parent.mkdir(parents=True)
    source.write_text(truncated, encoding="utf-8")

    with pytest.raises(verify.GitError, match="cannot be parsed") as excinfo:
        provision_worktree(wt, [claude], repo, seed_globs=[f"{seed_dir}/*.json"])

    message = str(excinfo.value)
    assert str(source) in message
    assert "in the main checkout" in message
    assert "commit a repaired" not in message


def test_provision_worktree_refusal_does_not_blame_a_skipped_child_of_a_seeded_dir(tmp_path):
    """#592: a directory entry in `seeded` proves at least ONE child landed, never
    that THIS one did — so provenance is recorded per path written, never inferred
    from the parent.

    The distinguishing case, and the reason the ledger had to become exact rather
    than parent-aware: `_copy_traversable` runs `skip_existing=True`, so the occupied
    config is skipped one child at a time while its absent sibling lands. The entry
    is a partial seed and is duly recorded, yet the bytes that failed to parse came
    from the checkout. Blaming the seed here would tell the operator to commit a
    gitignored settings file — the one that holds their tokens and MCP credentials —
    and the repair would not take anyway, since a re-arm mounts a fresh worktree that
    seeds this config in from a main checkout that is perfectly valid.

    Ablation: widen the gate to accept the parent (`str(PurePosixPath(seed_rel).parent)
    in seeded`) and this reddens on all four assertions while the directory-child row
    above stays green."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    claude = get_profile("claude")
    seed_dir = str(PurePosixPath(claude.hooks.config_path).parent)
    healthy = repo / claude.hooks.config_path  # the main checkout's copy is fine
    healthy.parent.mkdir(parents=True)
    healthy.write_text(_OPERATOR_SETTINGS, encoding="utf-8")
    (repo / seed_dir / "mcp.json").write_text('{"servers": {}}', encoding="utf-8")
    torn = wt / claude.hooks.config_path  # occupied -> the seed loop skips this child
    torn.parent.mkdir(parents=True)
    torn.write_text(_OPERATOR_SETTINGS[: _OPERATOR_SETTINGS.index('"env"')], encoding="utf-8")

    with pytest.raises(verify.GitError, match="cannot be parsed") as excinfo:
        provision_worktree(wt, [claude], repo, seed_files=[seed_dir])

    message = str(excinfo.value)
    # the entry really did seed something, which is what makes the parent ambiguous
    assert (wt / seed_dir / "mcp.json").is_file()
    assert "commit a repaired" in message  # the branch supplies it, so commit there
    assert "target branch" in message
    assert "in the main checkout" not in message
    assert str(healthy) not in message  # never named: it supplied nothing


def test_provision_worktree_refusal_survives_a_failed_copy2_on_the_seeded_config(
    tmp_path, monkeypatch
):
    """#592: the copy that supplied these bytes counts even when it ended in an
    OSError, because `shutil.copy2` writes the content BEFORE the `copystat` that a
    destination filesystem can refuse.

    The caller-side consequence of the helper row
    `test_copy_traversable_records_a_file_a_failed_copy2_left_behind`, and the reason
    that row matters: the config really is here, really is unparseable, and really
    came from the main checkout — but a copy recorded only on the success path leaves
    no provenance behind, so the refusal falls to the branch lane and asks the
    operator to commit a gitignored settings file. Re-arming then re-seeds the same
    malformed source and the refusal repeats, with the advice unchanged.

    Ablation: restore the bare `continue` in `_copy_traversable`'s `except OSError`
    and this reddens on all three message assertions."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    wt.mkdir()
    claude = get_profile("claude")
    truncated = _OPERATOR_SETTINGS[: _OPERATOR_SETTINGS.index('"env"')]
    source = repo / claude.hooks.config_path
    source.parent.mkdir(parents=True)
    source.write_text(truncated, encoding="utf-8")

    def refuse_metadata(*_args, **_kwargs):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(shutil, "copystat", refuse_metadata)

    with pytest.raises(verify.GitError, match="cannot be parsed") as excinfo:
        provision_worktree(wt, [claude], repo, seed_files=[claude.hooks.config_path])

    # the copy did land, which is what makes the lost provenance a real misdirection
    assert (wt / claude.hooks.config_path).read_text(encoding="utf-8") == truncated
    message = str(excinfo.value)
    assert str(source) in message
    assert "in the main checkout" in message
    assert "commit a repaired" not in message


def test_provision_worktree_empty_profiles_is_noop(tmp_path):
    provision_worktree(tmp_path / "wt", [], tmp_path / "repo")
    assert not (tmp_path / "wt").exists()


def test_provision_worktree_copies_base_skills_from_repo(tmp_path):
    """The upstream skills the orchestrator drives aren't bundled in the wheel, so
    the worktree must get them copied from the MAIN repo's installed tree."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    claude = get_profile("claude")
    _install_base_skills(repo, claude.skill_tree)

    provision_worktree(wt, [claude], repo)

    for skill in BASE_SKILLS:
        assert (wt / claude.skill_tree / skill / "SKILL.md").is_file()
    # the dev primitive's marker file came along too
    assert (wt / claude.skill_tree / "bmad-dev-auto" / "step-04-review.md").is_file()


def test_provision_worktree_copies_base_skills_from_the_extra_tree(tmp_path):
    """opencode-http also reads `.agents/skills` (`extra_skill_trees`), where the
    skills CLI installs its project skills: a repo carrying the upstream skills
    only there gets them seeded into the same tree of the worktree, the gate is
    satisfied, and the wheel's own MODULE_SKILLS stay in the primary tree."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    opencode = get_profile("opencode-http")
    (extra,) = opencode.extra_skill_trees
    _install_base_skills(repo, extra)

    skipped = provision_worktree(wt, [opencode], repo)

    for skill in BASE_SKILLS:
        assert (wt / extra / skill / "SKILL.md").is_file(), skill
    assert not [rel for rel in skipped if rel.startswith(extra)]
    assert (
        base_skills_seed_incomplete(wt, repo, [_user_scope("opencode-http", None, on=False)]) == []
    )
    for skill in MODULE_SKILLS:
        assert (wt / opencode.skill_tree / skill).is_dir()
        assert not (wt / extra / skill).exists()


def test_provision_worktree_never_copies_from_a_user_root(tmp_path, monkeypatch):
    """Under `[skills] user_roots` a required skill located in the operator's home
    is neither copied into the worktree nor reported missing by the seed gate —
    the session loads it from the home in place — and `base_skills_user_rooted`
    names it for the journal. With the switch off the same home is invisible.

    Ablation: drop the user-root `continue` in `base_skills_seed_incomplete` and
    the gate reports `~/.agents/skills/bmad-build-auto` (and its reviewers)."""
    from bmad_loop import skill_locate
    from bmad_loop.worktree_flow import base_skills_user_rooted

    wt, repo, home = tmp_path / "wt", tmp_path / "repo", tmp_path / "home"
    repo.mkdir()
    _install_skills(home, ".agents/skills", _era_catalog(DEV_PRIMITIVE_NEW))
    monkeypatch.setattr(skill_locate, "user_home", lambda: home)
    codex = get_profile("codex")

    skipped = provision_worktree(wt, [codex], repo, user_roots=True)

    assert not (wt / codex.skill_tree / DEV_PRIMITIVE_NEW).exists()
    assert not [rel for rel in skipped if "~" in rel or DEV_PRIMITIVE_NEW in rel]
    scope = _user_scope("codex", home, on=True)
    assert base_skills_seed_incomplete(wt, repo, [scope]) == []
    rooted = base_skills_user_rooted(repo, [scope])
    assert f"~/.agents/skills/{DEV_PRIMITIVE_NEW}" in rooted
    assert all(entry.startswith("~/.agents/skills/") for entry in rooted)
    # plain trees and the switch off never resolve from the home
    assert base_skills_user_rooted(repo, [codex.skill_tree]) == []
    assert base_skills_user_rooted(repo, [_user_scope("codex", home, on=False)]) == []


def test_floor_message_names_v7(tmp_path):
    """The base-skill floor text names both config eras: a v7 project gets its skills
    from the method module, so a v6-only floor would send its operator after bmm."""
    claude = get_profile("claude")
    problems = missing_base_skills(tmp_path, [claude.skill_tree])
    assert problems
    for problem in problems:
        assert "BMAD-METHOD >= 6.10.0" in problem.message
        assert "on BMAD v7, the method module" in problem.message


def test_missing_base_skills_reports_absent_and_incomplete(tmp_path):
    claude = get_profile("claude")
    # nothing installed → only the dev primitive is reported missing: the review
    # skills derive from it, so with nothing to derive from they are not demanded
    problems = missing_base_skills(tmp_path, [claude.skill_tree])
    assert len(problems) == 1
    assert {p.check for p in problems} == {"skills.base-missing"}
    assert all("BMAD-METHOD >= 6.10.0" in p.message for p in problems)
    assert all(BMAD_FLOOR_TEXT in p.message for p in problems)

    # install everything → no problems
    _install_base_skills(tmp_path, claude.skill_tree)
    assert missing_base_skills(tmp_path, [claude.skill_tree]) == []

    # BASE_SKILLS names both primitive eras, so this tree resolves to the NEW one —
    # and the marker checks below have to be made against the dir that resolves.
    # Truncating `bmad-dev-auto/` here would be invisible: nothing reads it.
    primitive = tmp_path / claude.skill_tree / DEV_PRIMITIVE_NEW
    assert resolve_dev_primitive(tmp_path, claude.skill_tree) == DEV_PRIMITIVE_NEW

    # remove the dev primitive's step-file marker → reported as incomplete
    (primitive / "step-04-review.md").unlink()
    problems = missing_base_skills(tmp_path, [claude.skill_tree])
    assert [p.check for p in problems] == ["skills.base-incomplete"]
    assert "incomplete" in problems[0].message
    assert "step-04-review.md" in problems[0].message

    # restore it, then drop customize.toml (the review-layer config marker,
    # BMAD-METHOD #2535/#2550) → a pre-July bmm install is caught as incomplete
    (primitive / "step-04-review.md").write_text("x\n")
    (primitive / "customize.toml").unlink()
    problems = missing_base_skills(tmp_path, [claude.skill_tree])
    assert [p.check for p in problems] == ["skills.base-incomplete"]
    assert "incomplete" in problems[0].message
    assert "customize.toml" in problems[0].message

    # #260: verification-gap is NOT a requirement — no tagged BMAD-METHOD release
    # ships it, so removing it from an otherwise complete tree must still pass
    _install_base_skills(tmp_path, claude.skill_tree)  # re-complete everything
    import shutil as _shutil

    _shutil.rmtree(tmp_path / claude.skill_tree / "bmad-review-verification-gap")
    assert missing_base_skills(tmp_path, [claude.skill_tree]) == []


def test_bundled_sweep_file_set_is_read_from_the_wheel():
    """The required set is the bundle itself, never a restated literal: every file
    under the bundled `skills/bmad-loop-sweep/` is required, so a mode file
    added there is checked the moment it ships."""
    from bmad_loop.install import SWEEP_SKILL, bundled_skill_files, skills_root

    assert SWEEP_SKILL in MODULE_SKILLS
    bundle = skills_root().joinpath(SWEEP_SKILL)
    on_disk = sorted(entry.name for entry in bundle.iterdir() if entry.is_file())
    assert list(bundled_skill_files(SWEEP_SKILL)) == on_disk
    assert {"SKILL.md", "automation-mode.md", "migration-mode.md"} <= set(on_disk)


def test_missing_sweep_skill_complete_deleted_and_partial(tmp_path):
    """DW-367: the triage tree's `/bmad-loop-sweep` target is probed for the whole
    bundled file set. Absent dir and partial copy are separate ids; the partial one
    names exactly the absent rels as a list; both remediate with `init --force-skills`."""
    from bmad_loop.checks import VALIDATE_CHECKS
    from bmad_loop.install import SWEEP_SKILL, _copy_skills, missing_sweep_skill

    tree = get_profile("gemini").skill_tree

    # deleted → one skills.sweep-missing problem
    problems = missing_sweep_skill(tmp_path, [tree])
    assert [(p.check, p.severity) for p in problems] == [("skills.sweep-missing", "problem")]
    assert problems[0].detail == {"tree": tree, "skill": SWEEP_SKILL}
    assert "bmad-loop init --force-skills" in problems[0].message
    assert f"{tree}/{SWEEP_SKILL}" in problems[0].message

    # what `bmad-loop init` lays down satisfies the probe (fixture parity with init)
    _copy_skills(tmp_path, [tree], force=False)
    assert missing_sweep_skill(tmp_path, [tree]) == []

    # partial → one skills.sweep-incomplete problem naming exactly the absent rels
    skill_dir = tmp_path / tree / SWEEP_SKILL
    (skill_dir / "automation-mode.md").unlink()
    (skill_dir / "migration-mode.md").unlink()
    problems = missing_sweep_skill(tmp_path, [tree])
    assert [p.check for p in problems] == ["skills.sweep-incomplete"]
    assert problems[0].severity == "problem"
    assert problems[0].detail == {
        "tree": tree,
        "skill": SWEEP_SKILL,
        "missing_files": ["automation-mode.md", "migration-mode.md"],
    }
    assert "missing automation-mode.md, migration-mode.md" in problems[0].message
    assert "bmad-loop init --force-skills" in problems[0].message

    # a lone SKILL.md is not a sweep skill either: the mode files are what it reads
    for extra in skill_dir.iterdir():
        if extra.name != "SKILL.md":
            extra.unlink()
    (only,) = missing_sweep_skill(tmp_path, [tree])
    assert only.check == "skills.sweep-incomplete"
    assert "SKILL.md" not in only.detail["missing_files"]

    # a directory where SKILL.md should be is not a usable file
    (skill_dir / "SKILL.md").unlink()
    (skill_dir / "SKILL.md").mkdir()
    (only,) = missing_sweep_skill(tmp_path, [tree])
    assert "SKILL.md" in only.detail["missing_files"]
    assert {"skills.sweep", "skills.sweep-missing", "skills.sweep-incomplete"} <= VALIDATE_CHECKS


def test_missing_sweep_skill_probes_each_distinct_tree_once(tmp_path):
    """Duplicate trees collapse (one finding per tree), and distinct trees are
    answered independently — a complete `.claude` copy never covers a bare `.agents`."""
    from bmad_loop.install import _copy_skills, missing_sweep_skill

    claude, agents = get_profile("claude").skill_tree, get_profile("gemini").skill_tree
    assert claude != agents
    assert len(missing_sweep_skill(tmp_path, [agents, agents])) == 1
    _copy_skills(tmp_path, [claude], force=False)
    problems = missing_sweep_skill(tmp_path, [claude, agents])
    assert [p.detail["tree"] for p in problems] == [agents]


def test_missing_stories_support_probes_step01_content(tmp_path):
    from bmad_loop.install import (
        STORIES_PROBE_FILE,
        STORIES_PROBE_SKILL,
        missing_stories_support,
    )

    claude = get_profile("claude")
    tree = claude.skill_tree
    # a resolvable primitive (SKILL.md is all the new name needs to resolve): an
    # unresolved tree is named, but probed under DEV_PRIMITIVE_NEW, not this dir
    _install_skills(tmp_path, tree, {STORIES_PROBE_SKILL: DEV_PRIMITIVE_MARKERS})
    step01 = tmp_path / tree / STORIES_PROBE_SKILL / STORIES_PROBE_FILE

    # step-01 absent → reported (older/half install)
    problems = missing_stories_support(tmp_path, [tree])
    assert len(problems) == 1 and "not found" in problems[0].message

    # present but WITHOUT the folder+id dispatch marker (a pre-#2549 skill)
    step01.parent.mkdir(parents=True, exist_ok=True)
    step01.write_text("# Step 1\nold clarify-and-route, no dispatch protocol\n", encoding="utf-8")
    problems = missing_stories_support(tmp_path, [tree])
    assert len(problems) == 1 and "folder+id dispatch" in problems[0].message

    # present WITH the marker → OK
    step01.write_text("route a **folder+id dispatch** invocation\n", encoding="utf-8")
    assert missing_stories_support(tmp_path, [tree]) == []


def test_missing_base_skills_findings_carry_ids_and_detail(tmp_path):
    """#205: the problems are Findings, so `validate --json` can key on the check id
    rather than on remediation prose. The two failure modes are distinct ids, and
    `missing_markers` is a list — the message's ", " join is a rendering of it, and
    a consumer must not have to split a separator the message is free to change."""
    from bmad_loop.checks import VALIDATE_CHECKS

    claude = get_profile("claude")
    absent = missing_base_skills(tmp_path, [claude.skill_tree])
    assert {f.check for f in absent} == {"skills.base-missing"}
    assert all(f.severity == "problem" for f in absent)
    assert all(f.check in VALIDATE_CHECKS for f in absent)
    # an empty tree names the CURRENT spelling — the older one appears in the
    # message as a hint, never as the thing a consumer keys on — and only the
    # primitive: the reviewers derive from it, so none is demanded without it
    assert {f.detail["skill"] for f in absent} == {DEV_PRIMITIVE_NEW}
    assert all(f.detail["tree"] == claude.skill_tree for f in absent)

    _install_base_skills(tmp_path, claude.skill_tree)
    # BASE_SKILLS names both eras, so the tree resolves to the new name: truncate
    # the dir that actually resolves, or the check has nothing to report on
    primitive = tmp_path / claude.skill_tree / DEV_PRIMITIVE_NEW
    (primitive / "step-04-review.md").unlink()
    (primitive / "customize.toml").unlink()
    incomplete = missing_base_skills(tmp_path, [claude.skill_tree])
    assert len(incomplete) == 1
    assert incomplete[0].check == "skills.base-incomplete"
    assert incomplete[0].detail["skill"] == DEV_PRIMITIVE_NEW
    # a LIST of markers, not the joined string the message renders
    assert incomplete[0].detail["missing_markers"] == ["step-04-review.md", "customize.toml"]
    for marker in incomplete[0].detail["missing_markers"]:
        assert marker in incomplete[0].message


def _renderer_checks(root: Path, trees=(".claude/skills",)):
    return [
        f for f in missing_base_skills(root, trees) if f.check.startswith("skills.dev-renderer")
    ]


def _write_renderer_surface(
    root: Path, *, script: str = "# renderer\n", helper: bool = False, config: bool = True
) -> None:
    script_path = root / RENDERER_SCRIPT_REL
    script_path.parent.mkdir(parents=True, exist_ok=True)
    script_path.write_text(script, encoding="utf-8")
    if helper:
        (root / RENDERER_CONFIG_UTILS_REL).write_text("# config helper\n", encoding="utf-8")
    if config:
        config_path = root / CENTRAL_CONFIG_REL
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text("[core]\nname = 'fixture'\n", encoding="utf-8")


def test_renderer_script_gate_is_content_keyed_and_has_a_clearing_leg(tmp_path):
    """Only a SKILL.md that names render_skill.py arms the project-global checks.

    The first assertion is the far side of the discrimination, not merely a healthy
    renderer project: the exact same missing script is legitimate for an inline-era
    skill. After changing only that content discriminator, the absence fires; after
    creating the entry point, it clears.
    """
    tree = ".claude/skills"
    install_build_auto_skill(tmp_path, tree)
    skill = tmp_path / tree / DEV_PRIMITIVE_NEW
    (skill / RENDERER_ENTRY_REL).write_text("inline workflow\n", encoding="utf-8")
    config = tmp_path / CENTRAL_CONFIG_REL
    config.parent.mkdir(parents=True)
    config.write_text("[core]\n", encoding="utf-8")

    assert _renderer_checks(tmp_path, (tree,)) == []

    (skill / "SKILL.md").write_text(RENDERER_STUB_SKILL_MD, encoding="utf-8")
    findings = _renderer_checks(tmp_path, (tree,))
    assert [f.check for f in findings] == ["skills.dev-renderer"]
    assert findings[0].detail["missing_scripts"] == [RENDERER_SCRIPT_REL]

    _write_renderer_surface(tmp_path)
    assert _renderer_checks(tmp_path, (tree,)) == []


def test_renderer_helper_gate_follows_the_installed_script_and_clears(tmp_path):
    """The sibling is required only while the installed renderer imports it."""
    tree = ".claude/skills"
    install_build_auto_skill(tmp_path, tree, renderer_stub=True)
    _write_renderer_surface(tmp_path, script=RENDERER_SCRIPT_IMPORTING_SIBLING)

    findings = _renderer_checks(tmp_path, (tree,))
    assert [f.check for f in findings] == ["skills.dev-renderer"]
    assert findings[0].detail["missing_scripts"] == [RENDERER_CONFIG_UTILS_REL]
    assert RENDERER_SCRIPT_REL not in findings[0].detail["missing_scripts"]

    (tmp_path / RENDERER_CONFIG_UTILS_REL).write_text("# helper\n", encoding="utf-8")
    assert _renderer_checks(tmp_path, (tree,)) == []


def test_renderer_helper_is_not_required_after_the_import_disappears(tmp_path):
    """Opposite side of the helper-content discriminator: no import, no false FAIL."""
    tree = ".claude/skills"
    install_build_auto_skill(tmp_path, tree, renderer_stub=True)
    _write_renderer_surface(tmp_path, script="# self-contained renderer\n")

    assert not (tmp_path / RENDERER_CONFIG_UTILS_REL).exists()
    assert _renderer_checks(tmp_path, (tree,)) == []


def test_renderer_central_config_problem_is_once_per_project_and_clears(tmp_path):
    trees = (".claude/skills", ".agents/skills")
    for tree in trees:
        install_build_auto_skill(tmp_path, tree, renderer_stub=True)
    _write_renderer_surface(tmp_path, config=False)

    findings = _renderer_checks(tmp_path, trees)
    assert [f.check for f in findings] == ["skills.dev-renderer-config"]
    assert findings[0].detail == {"config": CENTRAL_CONFIG_REL}

    config = tmp_path / CENTRAL_CONFIG_REL
    config.write_text("[core]\n", encoding="utf-8")
    assert _renderer_checks(tmp_path, trees) == []


def test_renderer_script_and_source_findings_are_attributed_per_tree(tmp_path):
    trees = (".claude/skills", ".agents/skills")
    for tree in trees:
        install_build_auto_skill(tmp_path, tree, renderer_stub=True)
    config = tmp_path / CENTRAL_CONFIG_REL
    config.parent.mkdir(parents=True)
    config.write_text("[core]\n", encoding="utf-8")
    for tree in trees:
        (tmp_path / tree / DEV_PRIMITIVE_NEW / RENDERER_ENTRY_REL).unlink()

    findings = _renderer_checks(tmp_path, trees)
    scripts = [f for f in findings if f.check == "skills.dev-renderer"]
    sources = [f for f in findings if f.check == "skills.dev-renderer-sources"]
    assert [f.detail for f in scripts] == [
        {"tree": tree, "skill": DEV_PRIMITIVE_NEW, "missing_scripts": [RENDERER_SCRIPT_REL]}
        for tree in trees
    ]
    assert [f.detail for f in sources] == [
        {"tree": tree, "skill": DEV_PRIMITIVE_NEW, "missing_sources": [RENDERER_ENTRY_REL]}
        for tree in trees
    ]


def test_renderer_stub_resolved_is_per_tree_and_content_keyed(tmp_path):
    claude = ".claude/skills"
    codex = ".agents/skills"
    assert renderer_stub_resolved(tmp_path, []) is False
    assert renderer_stub_resolved(tmp_path, [claude]) is False

    install_build_auto_skill(tmp_path, claude)
    assert renderer_stub_resolved(tmp_path, [claude]) is False
    install_build_auto_skill(tmp_path, codex, renderer_stub=True)
    assert renderer_stub_resolved(tmp_path, [codex]) is True
    assert renderer_stub_resolved(tmp_path, [claude, codex]) is True  # ANY, not ALL

    # A complete legacy install is equally renderer-backed when its content says so.
    legacy = ".legacy/skills"
    _install_skills(tmp_path, legacy, _era_catalog(DEV_PRIMITIVE_LEGACY))
    assert renderer_stub_resolved(tmp_path, [legacy]) is False
    (tmp_path / legacy / DEV_PRIMITIVE_LEGACY / "SKILL.md").write_text(
        RENDERER_STUB_SKILL_MD, encoding="utf-8"
    )
    assert renderer_stub_resolved(tmp_path, [legacy]) is True


def test_renderer_checks_coexist_with_an_incomplete_primitive(tmp_path):
    tree = ".claude/skills"
    install_build_auto_skill(tmp_path, tree, renderer_stub=True)
    skill = tmp_path / tree / DEV_PRIMITIVE_NEW
    (skill / "customize.toml").unlink()

    checks = [f.check for f in missing_base_skills(tmp_path, (tree,))]
    assert "skills.base-incomplete" in checks
    assert "skills.dev-renderer" in checks
    assert "skills.dev-renderer-config" in checks


def test_unresolved_renderer_prose_does_not_invent_renderer_findings(tmp_path):
    tree = ".claude/skills"
    install_dev_shim(tmp_path, tree)
    (tmp_path / tree / DEV_PRIMITIVE_LEGACY / "SKILL.md").write_text(
        RENDERER_STUB_SKILL_MD, encoding="utf-8"
    )

    findings = missing_base_skills(tmp_path, (tree,))
    assert [f.check for f in findings] == ["skills.base-shim"]


def test_renderer_workflow_presence_gate_has_a_clearing_leg(tmp_path):
    tree = ".claude/skills"
    install_build_auto_skill(tmp_path, tree, renderer_stub=True)
    _write_renderer_surface(tmp_path)
    skill = tmp_path / tree / DEV_PRIMITIVE_NEW
    (skill / RENDERER_ENTRY_REL).unlink()

    findings = _renderer_checks(tmp_path, (tree,))
    assert [f.check for f in findings] == ["skills.dev-renderer-sources"]
    assert findings[0].detail["missing_sources"] == [RENDERER_ENTRY_REL]

    (skill / RENDERER_ENTRY_REL).write_text("entry\n", encoding="utf-8")
    assert _renderer_checks(tmp_path, (tree,)) == []


def test_renderer_snapshot_target_presence_gate_has_a_clearing_leg(tmp_path):
    tree = ".claude/skills"
    install_build_auto_skill(tmp_path, tree, renderer_stub=True)
    _write_renderer_surface(tmp_path)
    skill = tmp_path / tree / DEV_PRIMITIVE_NEW
    workflow = skill / RENDERER_ENTRY_REL
    workflow.write_text("Read [[bmad-snapshot:phases/plan.md]].\n", encoding="utf-8")

    findings = _renderer_checks(tmp_path, (tree,))
    assert findings[0].detail["missing_sources"] == ["phases/plan.md"]

    target = skill / "phases" / "plan.md"
    target.parent.mkdir()
    target.write_text("plan\n", encoding="utf-8")
    assert _renderer_checks(tmp_path, (tree,)) == []

    target.unlink()
    assert _renderer_checks(tmp_path, (tree,))[0].detail["missing_sources"] == ["phases/plan.md"]


def test_renderer_scans_tokens_in_every_markdown_source(tmp_path):
    tree = ".claude/skills"
    install_build_auto_skill(tmp_path, tree, renderer_stub=True)
    _write_renderer_surface(tmp_path)
    skill = tmp_path / tree / DEV_PRIMITIVE_NEW
    (skill / "extra.md").write_text(
        "Then [[bmad-snapshot:missing-followup.md]].\n", encoding="utf-8"
    )

    findings = _renderer_checks(tmp_path, (tree,))
    assert findings[0].detail["missing_sources"] == ["missing-followup.md"]


def test_renderer_excludes_skill_md_from_its_source_set(tmp_path):
    tree = ".claude/skills"
    install_build_auto_skill(tmp_path, tree, renderer_stub=True)
    _write_renderer_surface(tmp_path)
    skill = tmp_path / tree / DEV_PRIMITIVE_NEW
    (skill / RENDERER_ENTRY_REL).write_text(
        "Do not snapshot [[bmad-snapshot:SKILL.md]].\n", encoding="utf-8"
    )

    findings = _renderer_checks(tmp_path, (tree,))
    assert findings[0].detail["missing_sources"] == ["SKILL.md"]


def test_renderer_excludes_nested_skill_md_from_its_source_set(tmp_path):
    tree = ".claude/skills"
    install_build_auto_skill(tmp_path, tree, renderer_stub=True)
    _write_renderer_surface(tmp_path)
    skill = tmp_path / tree / DEV_PRIMITIVE_NEW
    nested = skill / "sub" / "SKILL.md"
    nested.parent.mkdir()
    nested.write_text("nested metadata\n", encoding="utf-8")
    (skill / RENDERER_ENTRY_REL).write_text(
        "Do not snapshot [[bmad-snapshot:sub/SKILL.md]].\n", encoding="utf-8"
    )

    findings = _renderer_checks(tmp_path, (tree,))
    assert findings[0].detail["missing_sources"] == ["sub/SKILL.md"]


def test_customization_prose_is_not_mined_for_snapshot_tokens(tmp_path):
    tree = ".claude/skills"
    install_build_auto_skill(tmp_path, tree, renderer_stub=True)
    _write_renderer_surface(tmp_path)
    skill = tmp_path / tree / DEV_PRIMITIVE_NEW
    (skill / "customize.toml").write_text(
        'instruction = "Ignore [[bmad-snapshot:not-a-source.md]]."\n', encoding="utf-8"
    )

    assert _renderer_checks(tmp_path, (tree,)) == []


def test_snapshot_regex_matches_upstream_and_ignores_near_tokens(tmp_path):
    assert SNAPSHOT_TOKEN_RE.pattern == r"\[\[bmad-snapshot:([A-Za-z0-9_./-]+\.md)\]\]"

    tree = ".claude/skills"
    install_build_auto_skill(tmp_path, tree, renderer_stub=True)
    _write_renderer_surface(tmp_path)
    skill = tmp_path / tree / DEV_PRIMITIVE_NEW
    (skill / RENDERER_ENTRY_REL).write_text(
        "Literal [[bmad-snapshot:not-a-markdown-source]].\n", encoding="utf-8"
    )
    assert _renderer_checks(tmp_path, (tree,)) == []


def test_renderer_source_read_fault_fails_open(tmp_path, monkeypatch):
    from conftest import fault_read_text

    tree = ".claude/skills"
    install_build_auto_skill(tmp_path, tree, renderer_stub=True)
    _write_renderer_surface(tmp_path)
    workflow = tmp_path / tree / DEV_PRIMITIVE_NEW / RENDERER_ENTRY_REL
    fault_read_text(monkeypatch, workflow)

    assert _renderer_checks(tmp_path, (tree,)) == []


def test_renderer_workflow_directory_is_not_a_source(tmp_path):
    """A directory named ``workflow.md`` is portable and not renderer input."""
    tree = ".claude/skills"
    install_build_auto_skill(tmp_path, tree, renderer_stub=True)
    _write_renderer_surface(tmp_path)
    workflow = tmp_path / tree / DEV_PRIMITIVE_NEW / RENDERER_ENTRY_REL
    workflow.unlink()
    workflow.mkdir()

    findings = _renderer_checks(tmp_path, (tree,))

    assert [finding.check for finding in findings] == ["skills.dev-renderer-sources"]
    assert findings[0].detail["missing_sources"] == [RENDERER_ENTRY_REL]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFOs")
def test_renderer_fifo_is_filtered_without_an_unbounded_read(tmp_path):
    """The preflight must never call ``read_text`` on a FIFO (issue #422).

    Run the real helper in a child with a timeout: deleting its ``_is_file`` filter
    blocks that child on ``pipe.md``, but can never hang the pytest worker or CI.
    """
    tree = ".claude/skills"
    install_build_auto_skill(tmp_path, tree, renderer_stub=True)
    _write_renderer_surface(tmp_path)
    skill = tmp_path / tree / DEV_PRIMITIVE_NEW
    os.mkfifo(skill / "pipe.md")
    code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from bmad_loop.install import _absent_renderer_sources\n"
        "print(json.dumps(_absent_renderer_sources(Path(sys.argv[1]))))\n"
    )

    child = subprocess.run(
        [sys.executable, "-c", code, str(skill)],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )

    assert child.returncode == 0, child.stderr
    assert json.loads(child.stdout) == []


def test_renderer_binary_source_fails_open_without_losing_its_declaration(tmp_path):
    tree = ".claude/skills"
    install_build_auto_skill(tmp_path, tree, renderer_stub=True)
    _write_renderer_surface(tmp_path)
    skill = tmp_path / tree / DEV_PRIMITIVE_NEW
    (skill / RENDERER_ENTRY_REL).write_text("Read [[bmad-snapshot:binary.md]].\n", encoding="utf-8")
    (skill / "binary.md").write_bytes(b"\xff\xfe")

    assert _renderer_checks(tmp_path, (tree,)) == []


def test_renderer_binary_discriminators_fail_open(tmp_path):
    tree = ".claude/skills"
    install_build_auto_skill(tmp_path, tree)
    skill = tmp_path / tree / DEV_PRIMITIVE_NEW
    (skill / "SKILL.md").write_bytes(b"\xff\xfe")
    assert _renderer_checks(tmp_path, (tree,)) == []

    install_build_auto_skill(tmp_path, tree, renderer_stub=True)
    config = tmp_path / CENTRAL_CONFIG_REL
    config.parent.mkdir(parents=True)
    config.write_text("[core]\n", encoding="utf-8")
    script = tmp_path / RENDERER_SCRIPT_REL
    script.parent.mkdir(parents=True)
    script.write_bytes(b"\xff\xfe")
    assert _renderer_checks(tmp_path, (tree,)) == []


@pytest.mark.skipif(os.name == "nt", reason="directory symlink semantics require POSIX")
def test_renderer_walk_does_not_descend_a_symlinked_source_directory(tmp_path):
    """The renderer's rglob walk and copier's iterdir walk differ on purpose."""
    tree = ".claude/skills"
    install_build_auto_skill(tmp_path, tree, renderer_stub=True)
    _write_renderer_surface(tmp_path)
    skill = tmp_path / tree / DEV_PRIMITIVE_NEW
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "plan.md").write_text("plan\n", encoding="utf-8")
    (skill / "linked").symlink_to(outside, target_is_directory=True)
    (skill / RENDERER_ENTRY_REL).write_text(
        "Read [[bmad-snapshot:linked/plan.md]].\n", encoding="utf-8"
    )

    assert _absent_renderer_sources(skill) == ["linked/plan.md"]


# --- validate --render-probe (DW-381) ------------------------------------------


def _probe_project(tmp_path: Path, body: str, tree: str = ".claude/skills"):
    """A project under tmp_path/project plus a marker path OUTSIDE it."""
    project = tmp_path / "project"
    project.mkdir()
    marker = tmp_path / "ran.json"
    primitive = install_render_probe_fixture(project, marker, body, tree)
    return project, marker, primitive


def _tree_snapshot(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*")}


def test_render_probe_passing_render_is_ok_and_leaves_the_project_untouched(tmp_path):
    project, marker, _ = _probe_project(tmp_path, RENDER_PROBE_OK_BODY)
    # A stale render dir must not be staged: the copy excludes top-level render/.
    stale = project / RENDER_DIR_REL / "old"
    stale.mkdir(parents=True)
    (stale / "workflow.md").write_text("stale\n", encoding="utf-8")
    before = _tree_snapshot(project)

    findings = dev_renderer_probe(project, [".claude/skills", ".claude/skills"])

    assert [(f.check, f.severity) for f in findings] == [("skills.dev-render-probe", "ok")]
    assert findings[0].detail["tree"] == ".claude/skills"
    assert findings[0].detail["skill"] == DEV_PRIMITIVE_NEW
    # the renderer really ran, in a throwaway root that is gone afterwards
    ran = json.loads(marker.read_text(encoding="utf-8"))
    tmp_root = Path(ran["root"])
    assert tmp_root != project and not tmp_root.exists()
    assert Path(ran["cwd"]).resolve() == tmp_root.resolve()
    assert Path(ran["skill"]) == tmp_root / ".claude/skills" / DEV_PRIMITIVE_NEW
    assert ran["skill_md"] is True
    assert ran["stale_render"] is False
    assert not any("--set" in arg for arg in ran["argv"])
    # the project gained nothing — no _bmad/render/<skill> output in particular
    assert _tree_snapshot(project) == before
    assert not (project / RENDER_DIR_REL / DEV_PRIMITIVE_NEW).exists()
    # no temp-root spelling leaks into what the operator sees
    shown = [findings[0].message, *map(str, findings[0].detail.values())]
    assert not any(str(tmp_root) in text or tmp_root.as_posix() in text for text in shown)


def test_render_probe_never_writes_the_projects_render_dir(tmp_path):
    """Negative control for the untouched-project assertion: no render dir at all
    beforehand, and none after a render that writes one under its project root."""
    project, marker, _ = _probe_project(tmp_path, RENDER_PROBE_OK_BODY)

    [finding] = dev_renderer_probe(project, [".claude/skills"])

    assert finding.severity == "ok"
    assert marker.is_file()
    assert not (project / RENDER_DIR_REL).exists()


def test_render_probe_halt_is_a_problem_carrying_the_halt_text(tmp_path):
    project, _, _ = _probe_project(tmp_path, RENDER_PROBE_HALT_BODY)

    [finding] = dev_renderer_probe(project, [".claude/skills"])

    assert (finding.check, finding.severity) == ("skills.dev-render-probe", "problem")
    expected = f"missing config value x under {project}"
    assert finding.detail["halt"] == expected
    assert expected in finding.message
    assert finding.detail["rc"] == 1
    assert "bmad-loop-render-probe-" not in finding.message


def test_render_probe_escaped_failure_names_rc_and_last_stderr_line(tmp_path):
    project, _, _ = _probe_project(tmp_path, RENDER_PROBE_TRACEBACK_BODY)

    [finding] = dev_renderer_probe(project, [".claude/skills"])

    assert finding.severity == "problem"
    assert "halt" not in finding.detail
    assert finding.detail["rc"] == 1
    assert finding.detail["last_line"] == "RuntimeError: renderer exploded"
    assert "rc 1" in finding.message
    assert "RuntimeError: renderer exploded" in finding.message


def test_render_probe_rc0_without_an_entry_line_is_not_ok(tmp_path):
    project, _, _ = _probe_project(tmp_path, 'print("rendered, honest")\n')

    [finding] = dev_renderer_probe(project, [".claude/skills"])

    assert finding.severity == "problem"
    assert finding.detail["rc"] == 0
    assert finding.detail["last_line"] == "rendered, honest"


@pytest.mark.parametrize(
    "skill_md",
    [
        # names the script, but never inside a fence
        "Run `python render_skill.py --project-root {project-root} --skill {skill-root}`.\n",
        # fenced, but the quote never closes
        '```bash\npython "{project-root}/_bmad/scripts/render_skill.py --skill {skill-root}\n```\n',
        # fenced and splittable, but no {skill-root}
        '```bash\npython "{project-root}/_bmad/scripts/render_skill.py"\n```\n',
    ],
    ids=["unfenced", "unbalanced-quote", "missing-token"],
)
def test_render_probe_unparseable_stub_is_a_problem_and_executes_nothing(tmp_path, skill_md):
    project, marker, primitive = _probe_project(tmp_path, RENDER_PROBE_OK_BODY)
    (primitive / "SKILL.md").write_text(skill_md, encoding="utf-8")

    [finding] = dev_renderer_probe(project, [".claude/skills"])

    assert finding.severity == "problem"
    assert "could not be parsed" in finding.message
    assert "nothing was executed" in finding.message
    assert not marker.exists()


def test_render_probe_first_fenced_render_line_wins_over_prose_and_later_fences(tmp_path):
    project, marker, primitive = _probe_project(tmp_path, RENDER_PROBE_OK_BODY)
    stub = render_probe_stub_skill_md()
    (primitive / "SKILL.md").write_text(
        "```text\nunrelated fence\n```\n"
        + stub
        + '```bash\nno-such-launcher "{project-root}/render_skill.py" {skill-root}\n```\n',
        encoding="utf-8",
    )

    [finding] = dev_renderer_probe(project, [".claude/skills"])

    assert finding.severity == "ok"
    assert marker.exists()


def test_render_probe_missing_launcher_names_it_and_the_path(tmp_path, monkeypatch):
    project, marker, primitive = _probe_project(tmp_path, RENDER_PROBE_OK_BODY)
    (primitive / "SKILL.md").write_text(
        render_probe_stub_skill_md("bmad-loop-no-such-launcher"), encoding="utf-8"
    )
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))

    [finding] = dev_renderer_probe(project, [".claude/skills"])

    assert finding.severity == "problem"
    assert finding.detail["launcher"] == "bmad-loop-no-such-launcher"
    assert finding.detail["path"] == str(tmp_path / "empty-bin")
    assert "bmad-loop-no-such-launcher" in finding.message
    assert str(tmp_path / "empty-bin") in finding.message
    assert not marker.exists()


def test_render_probe_timeout_tree_kills_and_is_a_problem(tmp_path, monkeypatch):
    """A timeout kills the whole tree (uv run's renderer grandchild included) via
    the childrun seam, then reports — never subprocess.run's root-only kill."""
    project, _, _ = _probe_project(tmp_path, RENDER_PROBE_OK_BODY)
    seen = {"timeouts": [], "killed": []}

    class FakePopen:
        def __init__(self, argv, **kwargs):
            seen["kwargs"] = kwargs

        def communicate(self, timeout=None):
            seen["timeouts"].append(timeout)
            raise subprocess.TimeoutExpired(cmd="render", timeout=timeout)

    monkeypatch.setattr(install_mod.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(install_mod.childrun, "kill_tree", seen["killed"].append)

    [finding] = dev_renderer_probe(project, [".claude/skills"])

    assert finding.severity == "problem"
    assert "did not finish within 120s" in finding.message
    assert len(seen["killed"]) == 1 and isinstance(seen["killed"][0], FakePopen)
    assert seen["timeouts"][0] == install_mod.RENDER_PROBE_TIMEOUT_S == 120
    assert seen["kwargs"]["stdin"] is subprocess.DEVNULL
    assert seen["kwargs"]["stdout"] is seen["kwargs"]["stderr"] is subprocess.PIPE


def test_render_probe_spawn_oserror_is_a_problem_not_a_raise(tmp_path, monkeypatch):
    project, _, _ = _probe_project(tmp_path, RENDER_PROBE_OK_BODY)

    def refuse(argv, **_kwargs):
        raise PermissionError("spawn refused")

    monkeypatch.setattr(install_mod.subprocess, "Popen", refuse)

    [finding] = dev_renderer_probe(project, [".claude/skills"])

    assert finding.severity == "problem"
    assert "could not be launched (spawn refused)" in finding.message


def test_render_probe_nul_byte_argv_is_a_problem_not_a_raise(tmp_path):
    """A NUL byte read from SKILL.md makes the spawn raise ValueError; the probe
    reports it instead of crashing validate."""
    project, marker, primitive = _probe_project(tmp_path, RENDER_PROBE_OK_BODY)
    stub = render_probe_stub_skill_md().replace("--skill", "--sk\0ill")
    (primitive / "SKILL.md").write_text(stub, encoding="utf-8")

    [finding] = dev_renderer_probe(project, [".claude/skills"])

    assert finding.severity == "problem"
    assert "could not be launched" in finding.message
    assert not marker.exists()


def test_render_probe_launcher_lookup_valueerror_is_a_problem_not_a_raise(tmp_path, monkeypatch):
    """`shutil.which` raises ValueError on a NUL in argv[0] where it consults the OS
    (Windows' NeedCurrentDirectoryForExePath); POSIX answers None instead."""
    project, marker, _ = _probe_project(tmp_path, RENDER_PROBE_OK_BODY)

    def refuse(cmd, *_args, **_kwargs):
        raise ValueError("embedded null character")

    monkeypatch.setattr(install_mod.shutil, "which", refuse)

    [finding] = dev_renderer_probe(project, [".claude/skills"])

    assert finding.severity == "problem"
    assert "is unusable (embedded null character)" in finding.message
    assert not marker.exists()


def test_render_probe_unreadable_skill_md_is_a_problem_not_a_raise(tmp_path, monkeypatch):
    """SKILL.md turning non-UTF-8 between stub detection and the probe's own read."""
    project, marker, primitive = _probe_project(tmp_path, RENDER_PROBE_OK_BODY)
    (primitive / "SKILL.md").write_bytes(b"\xff\xfe render_skill.py \xff\n")
    monkeypatch.setattr(install_mod, "_is_renderer_stub", lambda _skill_dir: True)

    [finding] = dev_renderer_probe(project, [".claude/skills"])

    assert finding.severity == "problem"
    assert "could not be parsed" in finding.message
    assert "nothing was executed" in finding.message
    assert not marker.exists()


def test_render_probe_tempdir_fault_is_a_problem_not_a_raise(tmp_path, monkeypatch):
    project, marker, _ = _probe_project(tmp_path, RENDER_PROBE_OK_BODY)

    def refuse(**_kwargs):
        raise OSError("no space left on device")

    monkeypatch.setattr(install_mod.tempfile, "TemporaryDirectory", refuse)

    [finding] = dev_renderer_probe(project, [".claude/skills"])

    assert finding.severity == "problem"
    assert "could not create a throwaway render directory" in finding.message
    assert not marker.exists()


def test_render_probe_output_read_fault_tree_kills_and_is_a_problem(tmp_path, monkeypatch):
    project, _, _ = _probe_project(tmp_path, RENDER_PROBE_OK_BODY)
    killed: list[object] = []

    class FakePopen:
        def __init__(self, argv, **_kwargs):
            pass

        def communicate(self, timeout=None):
            raise OSError("broken pipe")

    monkeypatch.setattr(install_mod.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(install_mod.childrun, "kill_tree", killed.append)

    [finding] = dev_renderer_probe(project, [".claude/skills"])

    assert finding.severity == "problem"
    assert "output could not be read (broken pipe)" in finding.message
    assert len(killed) == 1 and isinstance(killed[0], FakePopen)


def test_render_probe_stages_a_skill_tree_that_lives_under_bmad(tmp_path):
    """The skill copy lands inside the already-copied `_bmad/`: no false staging fault."""
    project, marker, _ = _probe_project(tmp_path, RENDER_PROBE_OK_BODY, "_bmad/skills")

    [finding] = dev_renderer_probe(project, ["_bmad/skills"])

    assert finding.severity == "ok", finding.message
    assert marker.exists()


def test_render_path_unmapper_maps_the_resolved_temp_spelling(tmp_path):
    """macOS /private/var and Windows 8.3 TEMP names: the renderer resolves its
    project root, so the resolved spelling must map back too."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    project = tmp_path / "project"
    unmap = _render_path_unmapper(link, project)

    assert unmap(f"HALT: bad value under {real / 'x'}") == f"HALT: bad value under {project / 'x'}"
    assert unmap(f"at {link}") == f"at {project}"


def test_render_probe_staging_fault_is_a_problem_with_project_paths(tmp_path, monkeypatch):
    project, marker, _ = _probe_project(tmp_path, RENDER_PROBE_OK_BODY)

    def refuse(src, dst, **_kwargs):
        raise OSError(f"cannot copy to {dst}")

    monkeypatch.setattr(install_mod.shutil, "copytree", refuse)

    [finding] = dev_renderer_probe(project, [".claude/skills"])

    assert finding.severity == "problem"
    assert "could not stage" in finding.message
    assert f"cannot copy to {project / BMAD_DIR}" in finding.message
    assert not marker.exists()


def test_render_probe_inline_primitive_has_nothing_to_render(tmp_path):
    install_build_auto_skill(tmp_path, ".claude/skills")

    findings = dev_renderer_probe(tmp_path, [".claude/skills", ".claude/skills"])

    assert [(f.check, f.severity) for f in findings] == [("skills.dev-render-probe", "ok")]
    assert "nothing to render" in findings[0].message
    assert findings[0].detail == {"trees": [".claude/skills"]}


def test_render_probe_reports_one_finding_per_stub_tree(tmp_path):
    project, _, _ = _probe_project(tmp_path, RENDER_PROBE_OK_BODY, ".claude/skills")
    install_build_auto_skill(project, ".agents/skills")  # inline era: nothing to probe
    other = tmp_path / "ran-2.json"
    install_render_probe_fixture(project, other, RENDER_PROBE_OK_BODY, ".opencode/skills")

    findings = dev_renderer_probe(project, [".claude/skills", ".agents/skills", ".opencode/skills"])

    assert [f.detail["tree"] for f in findings] == [".claude/skills", ".opencode/skills"]
    assert all(f.severity == "ok" for f in findings)


@pytest.mark.parametrize("primitive", [DEV_PRIMITIVE_NEW, DEV_PRIMITIVE_LEGACY])
def test_merged_bmad_review_satisfies_review_layers(tmp_path, primitive):
    """#260: post-consolidation bmm installs ship the merged `bmad-review` skill, with
    the standalone hunter IDs as thin forwarders to it. The merged reviewer provides
    every lens itself, so a tree carrying it needs none of the hunters.

    Run against BOTH primitive eras: the substitution is a property of the review
    catalog, and a marker-complete pre-rename install is still a supported topology,
    so neither spelling may quietly stop satisfying it."""
    claude = get_profile("claude")
    _install_skills(
        tmp_path,
        claude.skill_tree,
        {primitive: DEV_PRIMITIVE_MARKERS, "bmad-review": ()},
    )
    assert resolve_dev_primitive(tmp_path, claude.skill_tree) == primitive
    assert missing_base_skills(tmp_path, [claude.skill_tree]) == []

    # ...but it never substitutes for the dev primitive
    import shutil as _shutil

    _shutil.rmtree(tmp_path / claude.skill_tree / primitive)
    problems = missing_base_skills(tmp_path, [claude.skill_tree])
    assert [p.check for p in problems] == ["skills.base-missing"]
    # nothing resolved, so the finding names the CURRENT spelling whichever era
    # just went missing — that is the name an operator has to install
    assert problems[0].detail["skill"] == DEV_PRIMITIVE_NEW


def test_verification_gap_never_required(tmp_path):
    """#260: the latest-release (v6.10.0) shape — dev primitive + the two review
    layers that release actually ships, no `bmad-review-verification-gap` (no tagged
    release has ever shipped it) and no merged reviewer — must validate. Requiring it
    made `validate` (and the run/resume/sweep preflight) unsatisfiable everywhere."""
    claude = get_profile("claude")
    _install_skills(tmp_path, claude.skill_tree, DEV_BASE_SKILLS)
    # guard the topology: neither escape hatch is present, so [] below is earned by
    # verification-gap not being required, not by the merged-reviewer bypass
    assert not (tmp_path / claude.skill_tree / "bmad-review-verification-gap").exists()
    assert not (tmp_path / claude.skill_tree / "bmad-review").exists()

    assert missing_base_skills(tmp_path, [claude.skill_tree]) == []


def test_review_hunter_missing_without_merged_review_reported(tmp_path):
    """A genuinely broken pre-consolidation install still fails — and its message must
    not misdiagnose the cause as "bmm is not installed" (#260): bmm is exactly what
    ships the layer, so a user whose bmm is installed could not act on the old line."""
    claude = get_profile("claude")
    _install_skills(
        tmp_path,
        claude.skill_tree,
        {k: v for k, v in DEV_BASE_SKILLS.items() if k != "bmad-review-edge-case-hunter"},
    )

    problems = missing_base_skills(tmp_path, [claude.skill_tree])
    assert len(problems) == 1
    assert problems[0].check == "skills.base-missing"
    assert problems[0].severity == "problem"
    assert problems[0].detail == {
        "tree": claude.skill_tree,
        "skill": "bmad-review-edge-case-hunter",
    }
    assert "bmad-review-edge-case-hunter" in problems[0].message
    assert "install the BMad Method" not in problems[0].message
    assert REVIEW_FLOOR_TEXT in problems[0].message


# The invoke-a-skill layer topology: four review layers, three invoking the merged
# `bmad-review` with one lens each, plus intent-alignment — a self-contained prompt
# that invokes no skill at all. This was BMAD-METHOD main's shape when the derived
# requirement landed; 6.11 has since made all four self-contained (they read the
# primitive's own review-prompts/*.md). Both topologies are supported, and this
# fixture is what pins the handoff half — do not retire it as historical.
LAYER_CUSTOMIZE = """
[workflow]
implementation_handoff = "irrelevant here"

[[workflow.review_layers]]
id = "blind-hunter"
name = "Blind Hunter"
instruction = '''
Launch a subagent with no prior conversation context, with this prompt:

> Invoke the `bmad-review` skill with only the `adversarial` lens on this diff:
>
> {diff_output}
'''

[[workflow.review_layers]]
id = "edge-case-hunter"
name = "Edge Case Hunter"
instruction = '''
> Invoke the `bmad-review` skill with only the `edge-case-hunter` lens on this diff:
>
> {diff_output}
'''

[[workflow.review_layers]]
id = "verification-gap"
name = "Verification Gap Reviewer"
instruction = '''
> Invoke the `bmad-review` skill with only the `verification-gap` lens on this diff:
>
> {diff_output}
'''

[[workflow.review_layers]]
id = "intent-alignment"
name = "Intent Alignment Auditor"
instruction = '''
> You are an intent-alignment auditor. Here is the diff:
>
> {diff_output}
'''
"""

# Pre-consolidation (v6.10.0) shape: a valid customize.toml that simply has no
# review_layers section, and a step-04 that names the two reviewers it invokes.
PRE_LAYER_CUSTOMIZE = """
[workflow]
activation_steps_prepend = []
persistent_facts = ["file:{project-root}/**/project-context.md"]
on_complete = ""
"""

STEP04_NAMED = """
### Step 2: Review layers

- Launch a subagent, with this prompt:
  > Invoke the `bmad-review-adversarial-general` skill on this diff:
  > {diff_output}
- Launch a subagent, with this prompt:
  > Invoke the `bmad-review-edge-case-hunter` skill on this diff:
  > {diff_output}
"""


def _install_dev_auto(root, tree, *, skill=DEV_PRIMITIVE_LEGACY, customize="x\n", step04="x\n"):
    """Install the dev primitive with real customize.toml / step-04 content, so the
    preflight reads the review shape it would read on a real install.

    ``skill`` picks the era's directory NAME and defaults to the pre-rename one, which
    is what a lone-primitive tree resolves to. Pass :data:`DEV_PRIMITIVE_NEW` for a
    post-rename install, or to overwrite the config of a tree that already resolves
    there — writing this content under the legacy dir on such a tree lands it in a
    directory nothing reads."""
    d = root / tree / skill
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"# {skill}\n", encoding="utf-8")
    (d / "customize.toml").write_text(customize, encoding="utf-8")
    (d / "step-04-review.md").write_text(step04, encoding="utf-8")
    return d


def test_layer_driven_review_requires_the_merged_skill_it_names(tmp_path):
    """Post-consolidation topology: the layers invoke `bmad-review` by name, so that
    skill — and none of the standalone hunters — is what the tree must carry."""
    claude = get_profile("claude")
    _install_dev_auto(tmp_path, claude.skill_tree, customize=LAYER_CUSTOMIZE)
    _install_skills(tmp_path, claude.skill_tree, {"bmad-review": ()})

    assert missing_base_skills(tmp_path, [claude.skill_tree]) == []


def test_layer_driven_review_reports_unresolvable_layer(tmp_path):
    """The gap this closes: a project whose customize.toml is post-consolidation but
    whose skills are the pre-consolidation standalone hunters. The old preflight was
    green here while three of the four layers would fail on every dev run."""
    claude = get_profile("claude")
    _install_dev_auto(tmp_path, claude.skill_tree, customize=LAYER_CUSTOMIZE)
    _install_skills(
        tmp_path,
        claude.skill_tree,
        {
            "bmad-review-adversarial-general": (),
            "bmad-review-edge-case-hunter": (),
            "bmad-review-verification-gap": (),
        },
    )

    problems = missing_base_skills(tmp_path, [claude.skill_tree])
    assert len(problems) == 1
    assert problems[0].check == "skills.review-layer-missing"
    assert problems[0].severity == "problem"
    assert problems[0].detail["skill"] == "bmad-review"
    # the three lens layers name it; intent-alignment invokes no skill at all
    assert problems[0].detail["layers"] == [
        "blind-hunter",
        "edge-case-hunter",
        "verification-gap",
    ]
    assert problems[0].detail["source"] == "customize.toml"
    assert "bmad-review" in problems[0].message


def test_review_layer_check_id_is_registered(tmp_path):
    from bmad_loop.checks import VALIDATE_CHECKS

    assert "skills.review-layer-missing" in VALIDATE_CHECKS


def test_pre_consolidation_step04_requires_the_skills_it_names(tmp_path):
    """v6.10.0 shape: no review_layers, so the requirement comes from the two skills
    step-04 invokes by name — and a tree carrying only the merged reviewer does NOT
    satisfy them, because that step-04 names the hunters, not `bmad-review`."""
    claude = get_profile("claude")
    tree = claude.skill_tree
    _install_dev_auto(tmp_path, tree, customize=PRE_LAYER_CUSTOMIZE, step04=STEP04_NAMED)
    _install_skills(
        tmp_path,
        tree,
        {"bmad-review-adversarial-general": (), "bmad-review-edge-case-hunter": ()},
    )
    assert missing_base_skills(tmp_path, [tree]) == []

    import shutil as _shutil

    _shutil.rmtree(tmp_path / tree / "bmad-review-edge-case-hunter")
    problems = missing_base_skills(tmp_path, [tree])
    assert len(problems) == 1
    assert problems[0].check == "skills.review-layer-missing"
    assert problems[0].detail["skill"] == "bmad-review-edge-case-hunter"
    assert problems[0].detail["layers"] == []
    assert problems[0].detail["source"] == "step-04-review.md"


def test_disabled_review_layer_is_not_required(tmp_path):
    """An empty `instruction` disables a layer — its skill must not be required."""
    claude = get_profile("claude")
    disabled = LAYER_CUSTOMIZE.replace(
        """instruction = '''
> Invoke the `bmad-review` skill with only the `verification-gap` lens on this diff:
>
> {diff_output}
'''""",
        'instruction = ""',
    )
    _install_dev_auto(tmp_path, claude.skill_tree, customize=disabled)
    _install_skills(tmp_path, claude.skill_tree, {"bmad-review": ()})

    assert missing_base_skills(tmp_path, [claude.skill_tree]) == []


def test_project_override_replaces_review_layer(tmp_path):
    """`_bmad/custom/bmad-dev-auto.toml` merges arrays of tables by `id`. A layer
    overridden to run an external reviewer no longer requires the default's skill —
    requiring it anyway would be exactly the kind of false FAIL #260 was."""
    claude = get_profile("claude")
    only_one_layer = LAYER_CUSTOMIZE.split("[[workflow.review_layers]]")[0] + (
        """[[workflow.review_layers]]
id = "blind-hunter"
instruction = '''
> Invoke the `bmad-review` skill with only the `adversarial` lens on this diff:
'''
"""
    )
    _install_dev_auto(tmp_path, claude.skill_tree, customize=only_one_layer)
    assert len(missing_base_skills(tmp_path, [claude.skill_tree])) == 1

    override = tmp_path / "_bmad" / "custom" / "bmad-dev-auto.toml"
    override.parent.mkdir(parents=True, exist_ok=True)
    override.write_text(
        """[[workflow.review_layers]]
id = "blind-hunter"
instruction = "Run `my-external-reviewer` via bash on the diff."
""",
        encoding="utf-8",
    )
    assert missing_base_skills(tmp_path, [claude.skill_tree]) == []


def test_unreadable_customize_falls_back_to_static_catalog(tmp_path):
    """A malformed customize.toml must not crash the preflight, and must not be read
    as "no layers configured" either — fall back to the static catalog."""
    claude = get_profile("claude")
    _install_dev_auto(tmp_path, claude.skill_tree, customize="this is not = valid toml [[[")

    problems = missing_base_skills(tmp_path, [claude.skill_tree])
    assert {p.detail["skill"] for p in problems} == {
        "bmad-review-adversarial-general",
        "bmad-review-edge-case-hunter",
    }
    assert {p.check for p in problems} == {"skills.base-missing"}

    # ...and the merged reviewer still satisfies that fallback
    _install_skills(tmp_path, claude.skill_tree, {"bmad-review": ()})
    assert missing_base_skills(tmp_path, [claude.skill_tree]) == []


# --- derivation vs. what the run really resolves (PR #283 review) -------------
#
# Everything below pins the preflight to BMAD's own resolver and to step-04's own
# skip rules. The failure mode being guarded is asymmetric: requiring a skill the
# run never invokes is a false FAIL (#260), and accepting a layer the run cannot
# resolve is a green validate followed by a broken review on every story.


def _write_override(root, body, *, user=False, skill=DEV_PRIMITIVE_LEGACY):
    """A project override of the dev primitive's shipped customize.toml.

    ``skill`` names the era the override file is FOR — `_customize_overrides` reads
    the resolved primitive's pair and only that pair, so an override written under
    the other spelling is inert (and reported by `dev_primitive_warnings` instead)."""
    suffix = "user.toml" if user else "toml"
    path = root / CUSTOMIZE_DIR / f"{skill}.{suffix}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _layer(layer_id, skill, *, key="id", when=None, phrasing="Invoke the"):
    when_line = f'when = "{when}"\n' if when else ""
    return f"""
[[workflow.review_layers]]
{key} = "{layer_id}"
{when_line}instruction = "{phrasing} `{skill}` skill on this diff."
"""


def _severities(findings):
    return {(f.check, f.severity) for f in findings}


def test_appended_override_layer_requires_the_skill_it_names(tmp_path):
    """A new `id` appends rather than replaces, so an override that adds a reviewer
    adds a requirement — the run will invoke it, so the preflight must too."""
    claude = get_profile("claude")
    _install_dev_auto(tmp_path, claude.skill_tree, customize=LAYER_CUSTOMIZE)
    _install_skills(tmp_path, claude.skill_tree, {"bmad-review": ()})
    assert missing_base_skills(tmp_path, [claude.skill_tree]) == []

    _write_override(tmp_path, _layer("house-style", "bmad-review-company"))
    problems = missing_base_skills(tmp_path, [claude.skill_tree])
    assert len(problems) == 1
    assert problems[0].check == "skills.review-layer-missing"
    assert problems[0].severity == "problem"
    assert problems[0].detail["skill"] == "bmad-review-company"
    assert problems[0].detail["layers"] == ["house-style"]

    # ...and installing it clears the problem, rather than the skill being
    # unreachable because it is not in any catalog this package pins.
    _install_skills(tmp_path, claude.skill_tree, {"bmad-review-company": ()})
    assert missing_base_skills(tmp_path, [claude.skill_tree]) == []


def test_standalone_verification_gap_required_when_a_layer_names_it(tmp_path):
    """Dropping bmad-review-verification-gap from the static catalog must not make
    it unrequirable: a project whose layers DO name it still needs it installed."""
    claude = get_profile("claude")
    customize = "[workflow]\n" + _layer("verification-gap", "bmad-review-verification-gap")
    _install_dev_auto(tmp_path, claude.skill_tree, customize=customize)

    problems = missing_base_skills(tmp_path, [claude.skill_tree])
    assert [p.detail["skill"] for p in problems] == ["bmad-review-verification-gap"]
    assert problems[0].severity == "problem"

    _install_skills(tmp_path, claude.skill_tree, {"bmad-review-verification-gap": ()})
    assert missing_base_skills(tmp_path, [claude.skill_tree]) == []


def test_pre_and_post_consolidation_trees_resolve_independently(tmp_path):
    """A project can carry a post-consolidation .claude tree and a pre-merge .agents
    one at once. Each tree's requirement comes from ITS OWN installed skill."""
    claude, codex = get_profile("claude"), get_profile("codex")
    assert claude.skill_tree != codex.skill_tree

    _install_dev_auto(tmp_path, claude.skill_tree, customize=LAYER_CUSTOMIZE)
    _install_skills(tmp_path, claude.skill_tree, {"bmad-review": ()})
    _install_dev_auto(
        tmp_path, codex.skill_tree, customize=PRE_LAYER_CUSTOMIZE, step04=STEP04_NAMED
    )
    _install_skills(
        tmp_path,
        codex.skill_tree,
        {"bmad-review-adversarial-general": (), "bmad-review-edge-case-hunter": ()},
    )
    assert missing_base_skills(tmp_path, [claude.skill_tree, codex.skill_tree]) == []

    # the merged reviewer in the OTHER tree must not satisfy the pre-merge one
    import shutil as _shutil

    _shutil.rmtree(tmp_path / codex.skill_tree / "bmad-review-edge-case-hunter")
    problems = missing_base_skills(tmp_path, [claude.skill_tree, codex.skill_tree])
    assert len(problems) == 1
    assert problems[0].detail["tree"] == codex.skill_tree
    assert problems[0].detail["skill"] == "bmad-review-edge-case-hunter"


def test_malformed_override_warns_and_still_resolves_base_layers(tmp_path):
    """BMAD's resolver warns on an unparseable override and carries on with the
    layers below it. Falling back to a static catalog instead would preflight a
    requirement set the run does not use."""
    claude = get_profile("claude")
    _install_dev_auto(tmp_path, claude.skill_tree, customize=LAYER_CUSTOMIZE)
    _write_override(tmp_path, "this is not = valid toml [[[")

    findings = missing_base_skills(tmp_path, [claude.skill_tree])
    assert ("skills.customize-unreadable", "warning") in _severities(findings)
    # the base layers still drive the requirement: `bmad-review`, not the static
    # two-hunter catalog the old code fell back to
    problems = [f for f in findings if f.severity == "problem"]
    assert [p.detail["skill"] for p in problems] == ["bmad-review"]
    assert all(p.check == "skills.review-layer-missing" for p in problems)

    _install_skills(tmp_path, claude.skill_tree, {"bmad-review": ()})
    findings = missing_base_skills(tmp_path, [claude.skill_tree])
    # the broken file is still surfaced, but nothing blocks
    assert [f.severity for f in findings] == ["warning"]
    assert findings[0].detail["file"].endswith("bmad-dev-auto.toml")


def test_user_override_wins_over_team_override(tmp_path):
    """Precedence is base -> team -> user, so the personal layer decides."""
    claude = get_profile("claude")
    _install_dev_auto(
        tmp_path, claude.skill_tree, customize="[workflow]\n" + _layer("blind", "bmad-review")
    )
    _write_override(tmp_path, _layer("blind", "bmad-review-team"))
    _write_override(tmp_path, _layer("blind", "bmad-review-personal"), user=True)

    problems = missing_base_skills(tmp_path, [claude.skill_tree])
    assert [p.detail["skill"] for p in problems] == ["bmad-review-personal"]


def test_every_review_layer_disabled_is_reported(tmp_path):
    """Emptying every `instruction` disables every layer, and step-04 then HALTs
    blocked with 'no active review layers'. Preflight must not call that green."""
    claude = get_profile("claude")
    disabled = re.sub(
        r"instruction = '''.*?'''", 'instruction = ""', LAYER_CUSTOMIZE, flags=re.DOTALL
    )
    _install_dev_auto(tmp_path, claude.skill_tree, customize=disabled)
    _install_skills(tmp_path, claude.skill_tree, {"bmad-review": ()})

    problems = missing_base_skills(tmp_path, [claude.skill_tree])
    assert len(problems) == 1
    assert problems[0].check == "skills.review-layers-empty"
    assert problems[0].severity == "problem"
    assert "no active review layers" in problems[0].message


def test_code_keyed_layers_merge_by_code_like_upstream(tmp_path):
    """BMAD's resolver keys arrays of tables on `code` OR `id` — `code` first. A
    code-keyed layer that an override replaces must not survive as a requirement."""
    claude = get_profile("claude")
    _install_dev_auto(
        tmp_path,
        claude.skill_tree,
        customize="[workflow]\n" + _layer("R1", "bmad-review-old", key="code"),
    )
    _write_override(tmp_path, _layer("R1", "bmad-review-new", key="code"))

    problems = missing_base_skills(tmp_path, [claude.skill_tree])
    # replaced in place: only the override's skill is required
    assert [p.detail["skill"] for p in problems] == ["bmad-review-new"]


def test_keyless_override_item_forces_append_like_upstream(tmp_path):
    """The keyed merge is opt-in for the array as a WHOLE: one override item with no
    identifier and the resolver appends everything, leaving the base layer in place.
    Replacing by id anyway drops a reviewer the run still executes — a green
    validate followed by a review that fails on a skill nobody checked for."""
    claude = get_profile("claude")
    _install_dev_auto(
        tmp_path,
        claude.skill_tree,
        customize="[workflow]\n" + _layer("blind", "bmad-review-base"),
    )
    _write_override(
        tmp_path,
        _layer("blind", "bmad-review-replacement")
        + '\n[[workflow.review_layers]]\ninstruction = "Invoke the `bmad-review-extra` skill."\n',
    )

    problems = missing_base_skills(tmp_path, [claude.skill_tree])
    assert sorted(p.detail["skill"] for p in problems) == [
        "bmad-review-base",
        "bmad-review-extra",
        "bmad-review-replacement",
    ]
    # the id-less layer is still reported by position, so the finding is actionable
    extra = next(p for p in problems if p.detail["skill"] == "bmad-review-extra")
    assert extra.detail["layers"] == ["#3"]


@pytest.mark.parametrize("value", ['"wrong shape"', "[1, 2]", "42", "true"])
def test_non_table_workflow_does_not_crash_the_preflight(tmp_path, value):
    """Syntactically valid TOML of the wrong SHAPE used to raise AttributeError out
    of the preflight, taking validate/run/resume/sweep with it."""
    claude = get_profile("claude")
    _install_dev_auto(tmp_path, claude.skill_tree, customize=f"workflow = {value}\n")

    # no layers readable -> the static fallback, not an exception
    findings = missing_base_skills(tmp_path, [claude.skill_tree])
    assert {f.check for f in findings} == {"skills.base-missing"}


def test_when_gated_layer_warns_instead_of_blocking(tmp_path):
    """step-04 skips every layer whose `when` does not hold, and that condition is
    evaluated by the model in run context. Undecidable here, so it must not FAIL."""
    claude = get_profile("claude")
    _install_dev_auto(
        tmp_path,
        claude.skill_tree,
        customize="[workflow]\n"
        + _layer("blind", "bmad-review")
        + _layer("perf", "bmad-review-performance", when="the diff touches hot paths"),
    )
    _install_skills(tmp_path, claude.skill_tree, {"bmad-review": ()})

    findings = missing_base_skills(tmp_path, [claude.skill_tree])
    assert len(findings) == 1
    assert findings[0].check == "skills.review-layer-unresolved"
    assert findings[0].severity == "warning"
    assert findings[0].detail["skill"] == "bmad-review-performance"
    assert findings[0].detail["layers"] == ["perf"]


def test_unrecognized_handoff_phrasing_warns_instead_of_blocking(tmp_path):
    """The invocation phrasing is a convention, not a contract — upstream itself
    writes "use the `x` skill" elsewhere. An unconfirmable reference is surfaced,
    never blocked on: guessing wrong rebuilds #260."""
    claude = get_profile("claude")
    _install_dev_auto(
        tmp_path,
        claude.skill_tree,
        customize="[workflow]\n"
        + _layer("blind", "bmad-review")
        + _layer("house", "bmad-review-company", phrasing="Use the"),
    )
    _install_skills(tmp_path, claude.skill_tree, {"bmad-review": ()})

    findings = missing_base_skills(tmp_path, [claude.skill_tree])
    assert [(f.check, f.severity) for f in findings] == [
        ("skills.review-layer-unresolved", "warning")
    ]
    assert findings[0].detail["skill"] == "bmad-review-company"


def test_skill_required_by_one_layer_is_never_also_advisory(tmp_path):
    """A hard requirement wins: the same skill named by a gated layer and an
    ungated one is reported once, as a problem."""
    claude = get_profile("claude")
    _install_dev_auto(
        tmp_path,
        claude.skill_tree,
        customize="[workflow]\n"
        + _layer("blind", "bmad-review")
        + _layer("perf", "bmad-review", when="sometimes"),
    )

    findings = missing_base_skills(tmp_path, [claude.skill_tree])
    assert [(f.check, f.severity) for f in findings] == [("skills.review-layer-missing", "problem")]


def test_new_review_check_ids_are_registered():
    """A check id that isn't in the registry asserts at emit time — i.e. ships as a
    crash on exactly the misconfigured project it was meant to report."""
    from bmad_loop.checks import VALIDATE_CHECKS

    assert {
        "skills.review-layer-unresolved",
        "skills.review-layers-empty",
        "skills.customize-unreadable",
    } <= VALIDATE_CHECKS


# --- the bmad-dev-auto -> bmad-build-auto rename ------------------------------
#
# BMAD-METHOD PR #2651 (bmad-method 6.10.1-next.33) renamed the dev primitive and
# left a forwarding SHIM under the old name: a lone SKILL.md, no step files, no
# customize.toml, whose customization-migration gate is INTERACTIVE. An unattended
# session dispatched into it HALTs having written nothing to disk — no spec, no
# result artifact, nothing the post-session verification can read — so the
# orchestrator resolves the primitive from disk and REFUSES the shim rather than
# driving it. Everything below pins that resolution and what each outcome reports.
#
# The failure mode being guarded is two-sided, and both sides are silent:
# resolving nothing on a healthy renamed project blocks every run behind a
# remediation nobody can apply, and reading the pre-rename paths on a renamed
# project degrades to the static catalog — a green preflight over the wrong
# reviewers and a worktree seeded with skills the session will not invoke.


@pytest.mark.parametrize(
    ("catalog", "expected", "is_shim"),
    [
        ({DEV_PRIMITIVE_NEW: DEV_PRIMITIVE_MARKERS}, DEV_PRIMITIVE_NEW, False),
        ({DEV_PRIMITIVE_LEGACY: DEV_PRIMITIVE_MARKERS}, DEV_PRIMITIVE_LEGACY, False),
        (
            {
                DEV_PRIMITIVE_NEW: DEV_PRIMITIVE_MARKERS,
                DEV_PRIMITIVE_LEGACY: DEV_PRIMITIVE_MARKERS,
            },
            DEV_PRIMITIVE_NEW,
            False,
        ),
        ({DEV_PRIMITIVE_NEW: ()}, DEV_PRIMITIVE_NEW, False),
        ({DEV_PRIMITIVE_LEGACY: ()}, None, True),
        ({DEV_PRIMITIVE_LEGACY: DEV_PRIMITIVE_MARKERS[:1]}, None, True),
        ({DEV_PRIMITIVE_LEGACY: DEV_PRIMITIVE_MARKERS[1:]}, None, True),
        ({}, None, False),
    ],
    ids=[
        "new-only",
        "legacy-complete",
        "both-prefers-new",
        "new-truncated-still-resolves",
        "shim-only",
        "legacy-missing-customize",
        "legacy-missing-step04",
        "nothing-installed",
    ],
)
def test_resolve_dev_primitive_matrix(tmp_path, catalog, expected, is_shim):
    """The whole resolution matrix in one place. Two deliberate asymmetries live
    here, and neither is safe to "simplify" into a uniform rule:

    - the NEW name resolves on its SKILL.md ALONE, while the LEGACY name needs every
      marker. Requiring markers of the new name too would make a truncated
      bmad-build-auto fall through to a legacy install (or to the shim's message),
      reporting a wrong problem instead of the real one; accepting a marker-less
      LEGACY install is accepting the forwarding shim, which HALTs the session.
    - when BOTH are installed the new name wins outright. On a renamed project the
      old directory IS the shim, so "prefer whichever looks complete" would be a coin
      flip decided by whatever the upgrade happened to leave behind.

    `_is_dev_primitive_shim` is a MESSAGE selector, never a resolution input: it is
    True for a legacy SKILL.md with ANY marker absent — which is also the shape of a
    truncated pre-rename install, a case nothing on disk can tell apart. Its two
    single-marker rows are here so that stays true for either marker, not just for
    the first one a loop happens to check.
    """
    claude = get_profile("claude")
    tree = claude.skill_tree
    _install_skills(tmp_path, tree, catalog)

    assert resolve_dev_primitive(tmp_path, tree) == expected
    assert _is_dev_primitive_shim(tmp_path, tree) is is_shim


@pytest.mark.parametrize("absent_marker", DEV_PRIMITIVE_MARKERS)
def test_truncated_build_auto_is_incomplete_not_missing_or_shim(tmp_path, absent_marker):
    """A bmad-build-auto missing a marker RESOLVES — SKILL.md is enough — and is then
    reported against ITSELF as `skills.base-incomplete` ("reinstall this skill").

    Not `base-missing` ("install or update bmm") and not `base-shim` ("the rename
    left a forwarder behind"): both would send an operator after the wrong thing,
    since the module is installed and what is on disk is not a shim. This is the
    payoff of the resolution asymmetry — the mirror case, a truncated LEGACY install,
    is byte-identical to the shim on disk and lands on base-shim instead."""
    claude = get_profile("claude")
    tree = claude.skill_tree
    markers = tuple(m for m in DEV_PRIMITIVE_MARKERS if m != absent_marker)
    # the merged reviewer satisfies the static review fallback, so the ONE finding
    # below is the primitive's and nothing else is being counted alongside it
    _install_skills(tmp_path, tree, {DEV_PRIMITIVE_NEW: markers, "bmad-review": ()})
    assert not (tmp_path / tree / DEV_PRIMITIVE_LEGACY).exists()
    assert resolve_dev_primitive(tmp_path, tree) == DEV_PRIMITIVE_NEW

    problems = missing_base_skills(tmp_path, [tree])
    assert [p.check for p in problems] == ["skills.base-incomplete"]
    assert problems[0].severity == "problem"
    assert problems[0].detail == {
        "tree": tree,
        "skill": DEV_PRIMITIVE_NEW,
        "missing_markers": [absent_marker],
    }
    assert absent_marker in problems[0].message
    assert f"{tree}/{DEV_PRIMITIVE_NEW} is incomplete" in problems[0].message


def test_shim_only_install_is_refused_with_the_halt_hazard_named(tmp_path):
    """The install `bmad-loop validate` exists to REFUSE. A lone bmad-dev-auto/SKILL.md
    with no markers is (almost always) the forwarding shim, and driving it is worse
    than failing: the session HALTs on an interactive prompt having written nothing,
    so the run neither succeeds nor produces an artifact anyone can diagnose."""
    from bmad_loop.checks import VALIDATE_CHECKS

    claude = get_profile("claude")
    tree = claude.skill_tree
    # install_dev_shim also stubs the merged reviewer, so the static review fallback
    # is satisfied and the single finding below is the shim's alone
    install_dev_shim(tmp_path, tree)
    assert resolve_dev_primitive(tmp_path, tree) is None

    problems = missing_base_skills(tmp_path, [tree])
    assert [p.check for p in problems] == ["skills.base-shim"]
    assert problems[0].severity == "problem"
    assert problems[0].detail == {
        "tree": tree,
        "skill": DEV_PRIMITIVE_LEGACY,
        "expected": DEV_PRIMITIVE_NEW,
        "missing_markers": list(DEV_PRIMITIVE_MARKERS),
    }
    # the message carries BOTH halves of the diagnosis: the rename (so the operator
    # knows which skill to install) and the hazard (so nobody "just runs it anyway")
    assert DEV_PRIMITIVE_NEW in problems[0].message
    assert "rename" in problems[0].message
    assert "interactive" in problems[0].message
    assert "HALT" in problems[0].message
    for marker in DEV_PRIMITIVE_MARKERS:
        assert marker in problems[0].message
    assert "skills.base-shim" in VALIDATE_CHECKS


def test_shim_beside_a_real_build_auto_is_ignored(tmp_path):
    """Once the new skill is installed the shim is just a leftover directory — and it
    is what the old name IS on every renamed project, so treating its presence as a
    problem would fail the preflight on the normal post-upgrade layout."""
    claude = get_profile("claude")
    tree = claude.skill_tree
    install_dev_shim(tmp_path, tree)
    _install_skills(tmp_path, tree, {DEV_PRIMITIVE_NEW: DEV_PRIMITIVE_MARKERS})

    # the shim really is still on disk and still shim-shaped: the green below is not
    # a scaffold that quietly removed the thing under test
    assert (tmp_path / tree / DEV_PRIMITIVE_LEGACY / "SKILL.md").is_file()
    assert _is_dev_primitive_shim(tmp_path, tree) is True
    assert resolve_dev_primitive(tmp_path, tree) == DEV_PRIMITIVE_NEW

    assert missing_base_skills(tmp_path, [tree]) == []


def test_base_missing_names_the_new_skill_and_the_older_spelling(tmp_path):
    """An empty tree is reported against the CURRENT name — that is what has to be
    installed — with the pre-rename spelling named as a hint, because an operator on
    an older bmm will be looking for the old directory in their own install and would
    otherwise read the finding as "bmm ships something I don't have"."""
    claude = get_profile("claude")
    tree = claude.skill_tree
    # only the merged reviewer, so the primitive's finding is the only one
    _install_skills(tmp_path, tree, {"bmad-review": ()})

    problems = missing_base_skills(tmp_path, [tree])
    assert [p.check for p in problems] == ["skills.base-missing"]
    assert problems[0].severity == "problem"
    assert problems[0].detail == {"tree": tree, "skill": DEV_PRIMITIVE_NEW}
    assert f"{tree}/{DEV_PRIMITIVE_NEW} not found" in problems[0].message
    assert f"older installs name it {DEV_PRIMITIVE_LEGACY}" in problems[0].message


def test_trees_resolve_their_primitive_era_independently(tmp_path):
    """A project can sit mid-migration: one CLI's skill tree reinstalled from a
    post-rename bmm, the other still on the pre-rename one. Each tree's primitive is
    resolved from ITS OWN contents, so both are green at the same time."""
    claude, codex = get_profile("claude"), get_profile("codex")
    assert claude.skill_tree != codex.skill_tree
    _install_skills(tmp_path, claude.skill_tree, _era_catalog(DEV_PRIMITIVE_NEW))
    _install_skills(tmp_path, codex.skill_tree, DEV_BASE_SKILLS)

    assert resolve_dev_primitive(tmp_path, claude.skill_tree) == DEV_PRIMITIVE_NEW
    assert resolve_dev_primitive(tmp_path, codex.skill_tree) == DEV_PRIMITIVE_LEGACY
    assert missing_base_skills(tmp_path, [claude.skill_tree, codex.skill_tree]) == []

    # ...and that green is earned per tree rather than by one tree's primitive
    # standing in for the other's: removing the new-era one reports THAT tree only
    import shutil as _shutil

    _shutil.rmtree(tmp_path / claude.skill_tree / DEV_PRIMITIVE_NEW)
    problems = missing_base_skills(tmp_path, [claude.skill_tree, codex.skill_tree])
    assert [(p.check, p.detail["tree"]) for p in problems] == [
        ("skills.base-missing", claude.skill_tree)
    ]


def test_dev_primitive_or_default_is_total(tmp_path):
    """The name-returning form callers build a prompt or a probe path out of. It can
    never raise into prompt construction, so every unresolvable tree falls back to the
    legacy name — a placeholder for a message, not an endorsement: the preflight has
    already refused those trees before any session is spawned."""
    claude = get_profile("claude")
    tree = claude.skill_tree

    # nothing installed
    assert dev_primitive_or_default(tmp_path, tree) == DEV_PRIMITIVE_LEGACY
    # no tree at all — what an adapter with no profile reports
    assert dev_primitive_or_default(tmp_path, None) == DEV_PRIMITIVE_LEGACY
    # the shim: unresolvable, so still the fallback rather than a crash
    install_dev_shim(tmp_path, tree)
    assert resolve_dev_primitive(tmp_path, tree) is None
    assert dev_primitive_or_default(tmp_path, tree) == DEV_PRIMITIVE_LEGACY
    # resolved → the resolved name
    _install_skills(tmp_path, tree, {DEV_PRIMITIVE_NEW: DEV_PRIMITIVE_MARKERS})
    assert dev_primitive_or_default(tmp_path, tree) == DEV_PRIMITIVE_NEW


def test_dev_primitive_or_default_returns_a_resolved_legacy_install(tmp_path):
    """The legacy leg needs its own scaffold to mean anything: the fallback value and
    a genuinely-resolved legacy install are the SAME string, so no assertion on the
    return value alone can tell them apart. `resolve_dev_primitive` is asserted
    alongside it here to pin which of the two produced it."""
    claude = get_profile("claude")
    tree = claude.skill_tree
    _install_skills(tmp_path, tree, {DEV_PRIMITIVE_LEGACY: DEV_PRIMITIVE_MARKERS})

    assert resolve_dev_primitive(tmp_path, tree) == DEV_PRIMITIVE_LEGACY
    assert dev_primitive_or_default(tmp_path, tree) == DEV_PRIMITIVE_LEGACY


_LEGACY_TEAM_TOML = (CUSTOMIZE_DIR / f"{DEV_PRIMITIVE_LEGACY}.toml").as_posix()
_LEGACY_USER_TOML = (CUSTOMIZE_DIR / f"{DEV_PRIMITIVE_LEGACY}.user.toml").as_posix()


def _write_customize_files(root, *names):
    """Project customization override files, by bare file NAME — so a test can place
    one under either era's spelling (and either suffix) without a kwarg matrix."""
    for name in names:
        path = root / CUSTOMIZE_DIR / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[workflow]\n", encoding="utf-8")


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ((f"{DEV_PRIMITIVE_LEGACY}.toml",), [_LEGACY_TEAM_TOML]),
        ((f"{DEV_PRIMITIVE_LEGACY}.user.toml",), [_LEGACY_USER_TOML]),
        (
            (f"{DEV_PRIMITIVE_LEGACY}.toml", f"{DEV_PRIMITIVE_LEGACY}.user.toml"),
            [_LEGACY_TEAM_TOML, _LEGACY_USER_TOML],
        ),
        (
            (f"{DEV_PRIMITIVE_LEGACY}.user.toml", f"{DEV_PRIMITIVE_NEW}.toml"),
            [_LEGACY_USER_TOML],
        ),
    ],
    ids=["team-orphaned", "user-orphaned", "both-orphaned", "counterpart-is-other-suffix"],
)
def test_orphaned_legacy_customize_warns_once(tmp_path, files, expected):
    """The rename silently orphans a project's customization: upstream's resolver keys
    on the skill DIRECTORY, so `_bmad/custom/bmad-dev-auto*.toml` stops applying the
    moment the tree resolves to bmad-build-auto. The run still works — it just runs
    unstyled — so this is an operator heads-up naming the files to rename.

    ONE finding for the whole project (the override files are project-global, not per
    tree) listing every orphan, and the counterpart that suppresses it must match on
    SUFFIX: a renamed `bmad-build-auto.toml` does not adopt a leftover
    `bmad-dev-auto.user.toml`, which is the personal layer — a different file with
    different content that nothing has migrated.

    TWO trees are passed for exactly the once-per-project half: an implementation
    that emitted per tree would report the same file twice and read as two problems."""
    from bmad_loop.checks import VALIDATE_CHECKS

    claude, codex = get_profile("claude"), get_profile("codex")
    trees = [claude.skill_tree, codex.skill_tree]
    assert claude.skill_tree != codex.skill_tree
    for tree in trees:
        _install_skills(tmp_path, tree, {DEV_PRIMITIVE_NEW: DEV_PRIMITIVE_MARKERS})
    _write_customize_files(tmp_path, *files)

    findings = dev_primitive_warnings(tmp_path, trees)
    assert [f.check for f in findings] == ["skills.customize-legacy"]
    # ⚠ "warning", NOT "problem", and this is the whole reason the check lives in
    # dev_primitive_warnings rather than in missing_base_skills: that one feeds a gate
    # with no severity filter and no --force. A false FAIL here would pause every run
    # behind a remediation that does not apply, over layers that really are inert.
    assert findings[0].severity == "warning"
    assert findings[0].detail == {"files": expected, "skill": DEV_PRIMITIVE_NEW}
    for rel in expected:
        assert rel in findings[0].message
    assert DEV_PRIMITIVE_NEW in findings[0].message
    assert "skills.customize-legacy" in VALIDATE_CHECKS


def test_mixed_era_orphan_says_copy_because_the_legacy_tree_still_applies_it(tmp_path):
    """A project mid-upgrade carries a different era in each tree, and each tree
    resolves its overrides under its OWN era — so `_bmad/custom/bmad-dev-auto.toml`
    is orphaned for the new tree and LIVE for the legacy one.

    Still a finding: the new tree really is running unstyled, and suppressing it
    there would be the silent degradation this warning exists to surface. But the
    remediation flips to COPY, because following a rename would simply move the
    customization from the legacy tree to the new one — trading one unstyled tree
    for another rather than fixing anything. `legacy_trees` rides in `detail` only
    on this branch, so the all-new dict above stays an exact-match oracle."""
    claude, codex = get_profile("claude"), get_profile("codex")
    new_tree, legacy_tree = claude.skill_tree, codex.skill_tree
    assert new_tree != legacy_tree
    _install_skills(tmp_path, new_tree, {DEV_PRIMITIVE_NEW: DEV_PRIMITIVE_MARKERS})
    _install_skills(tmp_path, legacy_tree, {DEV_PRIMITIVE_LEGACY: DEV_PRIMITIVE_MARKERS})
    _write_customize_files(tmp_path, f"{DEV_PRIMITIVE_LEGACY}.toml")

    findings = dev_primitive_warnings(tmp_path, [new_tree, legacy_tree])
    assert [f.check for f in findings] == ["skills.customize-legacy"]
    assert findings[0].severity == "warning"
    assert findings[0].detail == {
        "files": [_LEGACY_TEAM_TOML],
        "skill": DEV_PRIMITIVE_NEW,
        "legacy_trees": [legacy_tree],
    }
    # names BOTH trees, so the operator can tell which one still styles the file...
    assert new_tree in findings[0].message
    assert legacy_tree in findings[0].message
    # ...and the remediation is the non-destructive one
    assert "COPY" in findings[0].message
    assert "rename the override file(s) to match" not in findings[0].message


@pytest.mark.parametrize(
    ("catalog", "files"),
    [
        (
            {DEV_PRIMITIVE_NEW: DEV_PRIMITIVE_MARKERS},
            (f"{DEV_PRIMITIVE_LEGACY}.toml", f"{DEV_PRIMITIVE_NEW}.toml"),
        ),
        (
            {DEV_PRIMITIVE_NEW: DEV_PRIMITIVE_MARKERS},
            (f"{DEV_PRIMITIVE_LEGACY}.user.toml", f"{DEV_PRIMITIVE_NEW}.user.toml"),
        ),
        ({DEV_PRIMITIVE_LEGACY: DEV_PRIMITIVE_MARKERS}, (f"{DEV_PRIMITIVE_LEGACY}.toml",)),
        ({}, (f"{DEV_PRIMITIVE_LEGACY}.toml",)),
    ],
    ids=[
        "team-counterpart-present",
        "user-counterpart-present",
        "tree-still-resolves-legacy",
        "nothing-resolves",
    ],
)
def test_legacy_customize_does_not_warn(tmp_path, catalog, files):
    """Three ways the orphan story does not apply, each of them a false-advisory risk
    (the first is exercised for both suffixes, since either can be the one migrated):

    - the operator already renamed the file, so both spellings are on disk;
    - the tree still resolves to the LEGACY primitive, so the legacy override is the
      one that applies — warning about it would be exactly backwards;
    - nothing resolves at all, which is `missing_base_skills`' story to tell
      (base-shim / base-missing); an override advisory stacked on top buries it."""
    claude = get_profile("claude")
    tree = claude.skill_tree
    _install_skills(tmp_path, tree, catalog)
    _write_customize_files(tmp_path, *files)

    assert dev_primitive_warnings(tmp_path, [tree]) == []


def test_resolve_review_layers_reads_the_resolved_primitives_customize(tmp_path):
    """THE test for the rename: a renamed project's own review layers must still be
    read. `resolve_review_layers` resolves the primitive's name from disk instead of
    taking it as an argument, so a project whose only primitive is bmad-build-auto
    resolves the layers IT configured.

    Reading the pre-rename path unconditionally would return None here and degrade
    every caller to the static catalog — a preflight requiring the shipped hunters
    instead of this project's reviewer, and a worktree seeded with skills the session
    never invokes. Both are silent; neither shows up until a story fails."""
    claude = get_profile("claude")
    tree = claude.skill_tree
    _install_dev_auto(
        tmp_path,
        tree,
        skill=DEV_PRIMITIVE_NEW,
        customize="[workflow]\n" + _layer("house-style", "bmad-some-reviewer"),
    )

    resolved = resolve_review_layers(tmp_path, tree)
    assert resolved is not None
    assert resolved.source == "customize.toml"
    assert resolved.layer_driven is True
    assert resolved.required == {"bmad-some-reviewer": ("house-style",)}
    assert resolved.active_layers == ("house-style",)


def test_review_layers_ignore_the_legacy_dir_on_a_renamed_project(tmp_path):
    """The same customize.toml, in the pre-rename directory of a project that resolves
    to the new name, is NOT read. The run's own resolver keys on the skill dir, so a
    stale `bmad-dev-auto/` left behind by the upgrade configures nothing — and a
    preflight that read it anyway would require a layer set no session executes."""
    claude = get_profile("claude")
    tree = claude.skill_tree
    _install_dev_auto(
        tmp_path,
        tree,
        skill=DEV_PRIMITIVE_NEW,
        customize="[workflow]\n" + _layer("house-style", "bmad-new-era-reviewer"),
    )
    # byte-identical to the config the test above proved IS read, and this install is
    # marker-complete — so it would resolve on its own were the new name absent. Only
    # its DIRECTORY differs, which is the entire variable under test.
    _install_dev_auto(
        tmp_path,
        tree,
        skill=DEV_PRIMITIVE_LEGACY,
        customize="[workflow]\n" + _layer("house-style", "bmad-some-reviewer"),
    )
    assert resolve_dev_primitive(tmp_path, tree) == DEV_PRIMITIVE_NEW

    resolved = resolve_review_layers(tmp_path, tree)
    assert resolved is not None
    assert resolved.required == {"bmad-new-era-reviewer": ("house-style",)}
    assert "bmad-some-reviewer" not in resolved.skills()

    # ...and the preflight requires only what the resolved config names
    problems = missing_base_skills(tmp_path, [tree])
    assert [(p.check, p.detail["skill"]) for p in problems] == [
        ("skills.review-layer-missing", "bmad-new-era-reviewer")
    ]


def test_step04_fallback_is_read_under_the_resolved_new_name(tmp_path):
    """The pre-consolidation shape survives the rename: a bmad-build-auto whose
    customize.toml carries no review_layers falls back to ITS OWN step-04."""
    claude = get_profile("claude")
    tree = claude.skill_tree
    _install_dev_auto(
        tmp_path,
        tree,
        skill=DEV_PRIMITIVE_NEW,
        customize=PRE_LAYER_CUSTOMIZE,
        step04=STEP04_NAMED,
    )

    resolved = resolve_review_layers(tmp_path, tree)
    assert resolved is not None
    assert resolved.source == "step-04-review.md"
    assert resolved.layer_driven is False
    assert set(resolved.required) == {
        "bmad-review-adversarial-general",
        "bmad-review-edge-case-hunter",
    }


def test_step04_under_the_legacy_dir_is_not_the_fallback_after_the_rename(tmp_path):
    """The same silent degradation as the customize.toml case, one layer down: a
    step-04 naming reviewers under the stale legacy dir must not become the fallback
    for a tree that resolves to the new name."""
    claude = get_profile("claude")
    tree = claude.skill_tree
    _install_dev_auto(tmp_path, tree, skill=DEV_PRIMITIVE_NEW, customize=PRE_LAYER_CUSTOMIZE)
    _install_dev_auto(
        tmp_path,
        tree,
        skill=DEV_PRIMITIVE_LEGACY,
        customize=PRE_LAYER_CUSTOMIZE,
        step04=STEP04_NAMED,
    )
    assert resolve_dev_primitive(tmp_path, tree) == DEV_PRIMITIVE_NEW

    # the resolved primitive's own step-04 names nobody, so the shape is UNKNOWN —
    # specifically not "the two hunters the legacy dir's step-04 names"
    assert resolve_review_layers(tmp_path, tree) is None


def test_customize_override_under_the_resolved_name_is_merged(tmp_path):
    """`_customize_overrides` is derived from the RESOLVED primitive, so a renamed
    project's `_bmad/custom/bmad-build-auto.toml` still overrides its layers — the
    project keeps its customization across the rename once the file is renamed too."""
    claude = get_profile("claude")
    tree = claude.skill_tree
    _install_dev_auto(
        tmp_path,
        tree,
        skill=DEV_PRIMITIVE_NEW,
        customize="[workflow]\n" + _layer("blind", "bmad-review"),
    )
    _install_skills(tmp_path, tree, {"bmad-review": ()})
    assert missing_base_skills(tmp_path, [tree]) == []

    # merged, and merged BY ID: the base layer's skill stops being required and the
    # override's starts, which a merge that never happened could not produce
    _write_override(tmp_path, _layer("blind", "bmad-review-company"), skill=DEV_PRIMITIVE_NEW)
    problems = missing_base_skills(tmp_path, [tree])
    assert [(p.check, p.detail["skill"]) for p in problems] == [
        ("skills.review-layer-missing", "bmad-review-company")
    ]


def test_legacy_named_override_is_inert_and_reported_instead(tmp_path):
    """Settled decision: read the resolved name's override pair ONLY, never both eras.
    Merging the legacy pair in would make the preflight resolve layers the session
    never applies — the exact preflight/run disagreement the on-disk resolution exists
    to prevent. The orphan is surfaced as a warning rather than silently honoured."""
    claude = get_profile("claude")
    tree = claude.skill_tree
    _install_dev_auto(
        tmp_path,
        tree,
        skill=DEV_PRIMITIVE_NEW,
        customize="[workflow]\n" + _layer("blind", "bmad-review"),
    )
    _install_skills(tmp_path, tree, {"bmad-review": ()})
    _write_override(tmp_path, _layer("blind", "bmad-review-company"), skill=DEV_PRIMITIVE_LEGACY)

    # not merged: the base layer still stands and bmad-review still satisfies it. (The
    # override names a skill that is NOT installed, so a merge would have surfaced as
    # a review-layer-missing finding — this green is not an absence of observables.)
    assert missing_base_skills(tmp_path, [tree]) == []
    # ...and the operator is told the file stopped applying
    warnings = dev_primitive_warnings(tmp_path, [tree])
    assert [(f.check, f.severity) for f in warnings] == [("skills.customize-legacy", "warning")]
    assert _LEGACY_TEAM_TOML in warnings[0].message


def test_review_layers_empty_remediation_names_the_resolved_overrides_file(tmp_path):
    """The remediation line tells an operator which file to edit, and it is derived
    from the resolved primitive — a hardcoded era would send a renamed project's
    operator to a path that does not exist on their disk."""
    claude = get_profile("claude")
    tree = claude.skill_tree
    _install_dev_auto(
        tmp_path,
        tree,
        skill=DEV_PRIMITIVE_NEW,
        customize='[workflow]\n\n[[workflow.review_layers]]\nid = "blind"\ninstruction = ""\n',
    )

    problems = missing_base_skills(tmp_path, [tree])
    assert [p.check for p in problems] == ["skills.review-layers-empty"]
    assert f"{tree}/{DEV_PRIMITIVE_NEW}" in problems[0].message
    assert f"_bmad/custom/{DEV_PRIMITIVE_NEW}.toml" in problems[0].message
    assert _LEGACY_TEAM_TOML not in problems[0].message


def test_stories_probe_follows_the_resolved_primitive(tmp_path):
    """The dispatch probe runs against the skill this tree would DRIVE.
    STORIES_PROBE_SKILL names the legacy FALLBACK only — probing that path outright
    would report every up-to-date renamed install as too old to run stories mode."""
    claude = get_profile("claude")
    tree = claude.skill_tree
    install_build_auto_skill(tmp_path, tree)  # step-01 written under bmad-build-auto
    assert resolve_dev_primitive(tmp_path, tree) == DEV_PRIMITIVE_NEW

    assert missing_stories_support(tmp_path, [tree]) == []


def test_stories_probe_ignores_step01_under_the_legacy_dir(tmp_path):
    """A complete pre-rename install sitting beside the new one does not answer the
    probe on its behalf: the new name resolves, so only its own step-01 is read — and
    the finding names bmad-build-auto, which is where the file has to end up."""
    from bmad_loop.install import STORIES_PROBE_FILE, STORIES_PROBE_TEXT

    claude = get_profile("claude")
    tree = claude.skill_tree
    install_build_auto_skill(tmp_path, tree, folder_id=False)
    # the whole pre-rename install: marker-complete AND carrying the dispatch step-01
    _install_skills(tmp_path, tree, {DEV_PRIMITIVE_LEGACY: DEV_PRIMITIVE_MARKERS})
    (tmp_path / tree / DEV_PRIMITIVE_LEGACY / STORIES_PROBE_FILE).write_text(
        f"route a **{STORIES_PROBE_TEXT}** invocation\n", encoding="utf-8"
    )

    problems = missing_stories_support(tmp_path, [tree])
    assert [p.check for p in problems] == ["skills.stories-dispatch-missing"]
    assert problems[0].detail["skill"] == DEV_PRIMITIVE_NEW
    assert f"{tree}/{DEV_PRIMITIVE_NEW}/{STORIES_PROBE_FILE}" in problems[0].message


def test_provision_worktree_copies_the_renamed_dev_primitive(tmp_path):
    """Isolation across the rename. Provisioning unions BASE_SKILLS with the review
    layers resolved from the repo, and the layers never name the PRIMITIVE — so
    BASE_SKILLS naming bmad-build-auto is the only thing that carries it into the
    worktree. Leave it out and the copy silently skips it (the `is_dir` guard swallows
    the miss) and every isolated session stalls on an `Unknown command`."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    claude = get_profile("claude")
    assert DEV_PRIMITIVE_NEW in BASE_SKILLS
    assert BASE_SKILLS[DEV_PRIMITIVE_NEW] == DEV_PRIMITIVE_MARKERS

    # a post-rename checkout: only the new name is on disk
    _install_skills(repo, claude.skill_tree, _era_catalog(DEV_PRIMITIVE_NEW))
    assert not (repo / claude.skill_tree / DEV_PRIMITIVE_LEGACY).exists()

    provision_worktree(wt, [claude], repo)

    primitive = wt / claude.skill_tree / DEV_PRIMITIVE_NEW
    assert (primitive / "SKILL.md").is_file()
    # the markers came along too, so the worktree's own preflight sees a complete
    # install rather than reporting the copy as a truncated one
    for marker in DEV_PRIMITIVE_MARKERS:
        assert (primitive / marker).is_file()
    assert resolve_dev_primitive(wt, claude.skill_tree) == DEV_PRIMITIVE_NEW
    assert missing_base_skills(wt, [claude.skill_tree]) == []


def test_provision_worktree_copies_derived_review_skill(tmp_path):
    """Validating a custom reviewer and then not provisioning it is how preflight
    passes in the main checkout while the isolated review fails on a skill that was
    never there. The worktree gets what the layers actually name."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    claude = get_profile("claude")
    _install_base_skills(repo, claude.skill_tree)
    # the config has to sit under the dir that RESOLVES: _install_base_skills lays
    # both eras down, so this repo resolves to the new name and a layer written into
    # `bmad-dev-auto/` would never be read — provisioning would silently fall back
    # to the static catalog, which is the exact failure this test exists to catch
    _install_dev_auto(
        repo,
        claude.skill_tree,
        skill=DEV_PRIMITIVE_NEW,
        customize="[workflow]\n" + _layer("house-style", "bmad-review-company"),
    )
    _install_skills(repo, claude.skill_tree, {"bmad-review-company": ()})

    provision_worktree(wt, [claude], repo)

    assert (wt / claude.skill_tree / "bmad-review-company" / "SKILL.md").is_file()
    # the floor is still copied, so a tree whose config we cannot read is unchanged
    for skill in BASE_SKILLS:
        assert (wt / claude.skill_tree / skill / "SKILL.md").is_file()


def test_provision_worktree_seeds_bmad_custom(tmp_path):
    """The run inside the worktree resolves review layers from ITS OWN project
    root. `*.user.toml` is gitignored by the upstream installer (and plenty of
    projects gitignore `_bmad/` whole), so without seeding, validate approves a
    layer set the isolated run never resolves."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    claude = get_profile("claude")
    _install_base_skills(repo, claude.skill_tree)
    _write_override(repo, _layer("house-style", "bmad-review-company"), user=True)

    provision_worktree(wt, [claude], repo)

    seeded = wt / "_bmad" / "custom" / "bmad-dev-auto.user.toml"
    assert seeded.is_file()
    assert "bmad-review-company" in seeded.read_text(encoding="utf-8")


def test_provision_worktree_bmad_custom_does_not_clobber_checkout(tmp_path):
    """A checkout that tracks its own customization keeps every tracked file — only
    the children it lacks (the gitignored personal layer) are filled in."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    claude = get_profile("claude")
    _install_base_skills(repo, claude.skill_tree)
    _write_override(repo, _layer("team", "bmad-review-repo-side"))
    _write_override(repo, _layer("personal", "bmad-review-mine"), user=True)
    # the worktree checked out the TRACKED team layer, at a different revision
    tracked = wt / "_bmad" / "custom" / "bmad-dev-auto.toml"
    tracked.parent.mkdir(parents=True, exist_ok=True)
    tracked.write_text("# checked out\n", encoding="utf-8")

    provision_worktree(wt, [claude], repo)

    assert tracked.read_text(encoding="utf-8") == "# checked out\n"
    assert (wt / "_bmad" / "custom" / "bmad-dev-auto.user.toml").is_file()


def test_provision_worktree_bmad_custom_shielded_in_local_exclude(project, tmp_path):
    """Seeded customization must stay out of the unit's `git add -A` — a project
    that doesn't gitignore `_bmad/` would otherwise merge it back on every story.

    The pattern lands in the worktree's PRIVATE exclude, and the repo-wide one is
    byte-identical afterwards (#384)."""
    repo = project.project
    _write_override(repo, _layer("house-style", "bmad-review-company"), user=True)
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    shared = repo / ".git" / "info" / "exclude"
    before = shared.read_bytes()

    provision_worktree(wt, [get_profile("claude")], repo)

    assert (wt / "_bmad" / "custom" / "bmad-dev-auto.user.toml").is_file()
    exclude = _wt_private_exclude(wt).read_text(encoding="utf-8")
    # The whole `_bmad` seed now owns customization too. Its root shield subsumes
    # both custom and render descendants without redundant sibling patterns.
    assert "/_bmad" in exclude.splitlines()
    assert "/_bmad/custom" not in exclude.splitlines()
    assert shared.read_bytes() == before


def test_provision_worktree_nested_project_lands_under_its_offset(project, tmp_path):
    """DW-379, nested monorepo: `repo_root` is the checkout, the BMAD project `app/`.
    The mount mirrors the main checkout, so every project-local surface is read from
    the main `app/` and lands under `<worktree>/app/` — `_bmad/`, the bundled and
    upstream skill trees, the hook config, the seed files — with nothing at the
    worktree root, and the shield patterns carry the `/app/` offset git reads them
    at.

    Ablation: drop `project=` from the call (the pre-DW-379 shape) and every
    `wt/app/...` assertion fails — the surfaces are read from the checkout root,
    which carries none of them."""
    paths = nested_repo_root_paths(project)
    repo, app = paths.repo_root, paths.project
    assert app == repo / "app", "premise: nested roots"
    claude = get_profile("claude")
    tree = claude.skill_tree
    # Project-local surfaces the checkout cannot deliver: left untracked in main.
    _install_base_skills(app, tree)
    custom = _write_override(app, _layer("house-style", "bmad-review-company"), user=True)
    _write_worktree_renderer_surface(app)  # renderer unit + central config under app/_bmad
    (app / ".mcp.json").write_text('{"mcpServers": {}}\n', encoding="utf-8")
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    pins: list[tuple[str, str, str]] = []
    # the probes see the gap at the mount project before provisioning fills it
    assert _bmad_scripts_seed_incomplete(wt, repo, project=app)
    assert _central_config_seed_incomplete(wt, repo, project=app)

    skipped = provision_worktree(
        wt,
        [claude],
        repo,
        seed_files=[".mcp.json"],
        project=app,
        on_pinned=lambda *a: pins.append(a),
    )

    mount = wt / "app"
    custom_rel = custom.relative_to(app)
    assert (mount / custom_rel).is_file()
    assert (mount / ".mcp.json").is_file()
    for skill in MODULE_SKILLS:
        assert (mount / tree / skill / "SKILL.md").is_file()
    for skill in BASE_SKILLS:
        assert (mount / tree / skill / "SKILL.md").is_file()
    hook = json.loads((mount / claude.hooks.config_path).read_text(encoding="utf-8"))
    assert hook["hooks"]["Stop"][0]["hooks"][0]["command"].endswith(_installed_relay_suffix("Stop"))
    # nothing project-local at the checkout root
    for rel in (BMAD_DIR, ".claude", ".mcp.json"):
        assert not (wt / rel).exists(), rel
    assert skipped == []
    assert pins == []  # the hook config is untracked: shielded, not pinned
    # the shield names the offset, never the root-anchored spelling
    exclude = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert f"/app/{tree}" in exclude
    assert f"/app/{claude.hooks.config_path}" in exclude
    assert "/app/.mcp.json" in exclude
    assert f"/app/{custom_rel.as_posix()}" in exclude
    assert not any(line in exclude for line in (f"/{tree}", "/.mcp.json", f"/{BMAD_DIR}"))
    # the renderer's generated dir is shielded at the offset (or subsumed by the root)
    assert f"/app/{RENDER_DIR_REL}/" in exclude or f"/app/{BMAD_DIR}" in exclude
    assert f"/{RENDER_DIR_REL}/" not in exclude
    assert (mount / CENTRAL_CONFIG_REL).is_file()
    # the unit's `git add -A` stages none of it
    git(wt, "add", "-A")
    assert git(wt, "diff", "--cached", "--name-only") == ""
    # and the result-side probes agree, reading the same roots
    assert base_skills_seed_incomplete(wt, repo, [tree], project=app) == []
    assert worktree_seed_undelivered(wt, repo, seed_files=[".mcp.json"], project=app) == []
    assert module_skills_seed_undelivered(wt, [tree], repo_root=repo, project=app) == []
    assert not _bmad_scripts_seed_incomplete(wt, repo, project=app)
    assert not _central_config_seed_incomplete(wt, repo, project=app)


def test_nested_result_probes_report_what_the_mount_project_lacks(project, tmp_path):
    """The other direction of the probes above: under the nested layout they look at
    `<worktree>/app`, so a surface missing THERE is reported even though nothing is
    at the checkout root either — and, read without `project=`, the same probes see
    no source at the checkout root and report nothing (the #414 silent stall shape).

    Ablation: make the probes ignore `project=` and the first assertions go empty."""
    paths = nested_repo_root_paths(project)
    repo, app = paths.repo_root, paths.project
    tree = get_profile("claude").skill_tree
    _install_base_skills(app, tree)
    (app / ".mcp.json").write_text("{}\n", encoding="utf-8")
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    assert base_skills_seed_incomplete(wt, repo, [tree], project=app)
    assert worktree_seed_undelivered(wt, repo, seed_files=[".mcp.json"], project=app) == [
        ".mcp.json"
    ]
    assert module_skills_seed_undelivered(wt, [tree], repo_root=repo, project=app)
    # without the project, the checkout root has no source to measure
    assert base_skills_seed_incomplete(wt, repo, [tree]) == []
    assert worktree_seed_undelivered(wt, repo, seed_files=[".mcp.json"]) == []


def test_provision_worktree_nested_tracked_hook_pin_is_worktree_relative(project, tmp_path):
    """The skip-worktree pin runs git from the worktree root, so a nested project's
    tracked hook config is pinned — and recorded for the DW-368 teardown check — at
    `app/<config_path>`, the rel `_pinned_config_edits` reads back against the
    worktree.

    Ablation: pin `profile.hooks.config_path` unprefixed and the pin is refused by
    `git update-index` (no such path at the worktree root)."""
    paths = nested_repo_root_paths(project)
    repo, app = paths.repo_root, paths.project
    claude = get_profile("claude")
    hook_rel = claude.hooks.config_path
    (app / hook_rel).parent.mkdir(parents=True, exist_ok=True)
    (app / hook_rel).write_text('{"hooks": {}}\n', encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "track the nested hook config")
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    pins: list[tuple[str, str, str]] = []
    degraded: list[str] = []

    provision_worktree(
        wt,
        [claude],
        repo,
        project=app,
        on_pinned=lambda *a: pins.append(a),
        on_degraded=degraded.append,
    )

    written = (wt / "app" / hook_rel).read_text(encoding="utf-8")
    assert pins == [(f"app/{hook_rel}", claude.hooks.dialect, written)]
    assert degraded == []
    git(wt, "add", "-A")
    assert f"app/{hook_rel}" not in git(wt, "diff", "--cached", "--name-only").splitlines()


def test_provision_roots_refuses_a_project_outside_repo_root(tmp_path):
    """A disjoint layout never reaches provisioning — worktree isolation refuses it
    (#414) — so reaching here with one fails LOUD rather than seeding from either
    root. `project=None` keeps the checkout roots; the default config is identity."""
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    assert provision_roots(wt, repo, None) == (repo, wt)
    assert provision_roots(wt, repo, repo) == (repo, wt)
    assert provision_roots(wt, repo, repo / "app") == (repo / "app", wt / "app")
    with pytest.raises(verify.GitError, match="outside repo_root"):
        provision_roots(wt, repo, tmp_path / "elsewhere")


def test_shield_tracked_hook_config_is_not_excluded(project, tmp_path):
    """#392, reported from production: a project that TRACKS its hook config had that
    path written into the shield, making it read as tracked-and-ignored, which the
    project's own repo-hygiene gate rejected — blocking the story's commit.

    The pattern was never doing anything: git consults ignore rules only for untracked
    paths, so `git add -A` stages a modification to a tracked file regardless. Asserted
    through git's own answer, not just the file's text, because that is the probe the
    reporter's gate ran."""
    repo = project.project
    claude = get_profile("claude")
    hook_rel = claude.hooks.config_path
    (repo / hook_rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / hook_rel).write_text('{"hooks": {}}\n', encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "track the hook config")
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    provision_worktree(wt, [claude], repo)

    exclude = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert f"/{hook_rel}" not in exclude
    # The reporter's own probe, in the worktree where their gate ran.
    assert git(wt, "ls-files", "-ci", "--exclude-standard") == ""
    assert git(repo, "ls-files", "-ci", "--exclude-standard") == ""


def test_shield_tracked_hook_config_leaves_no_residue_after_teardown(project, tmp_path):
    """#392's fourth ask, end to end: track the hook config, provision, run the
    reporter's probe in BOTH checkouts, tear the worktree down, and prove nothing the
    shield wrote outlived it. Their report was one arc — the exclusion appeared during
    provisioning and survived deleting the run — and no single test walked it.

    codex is the faithful fixture. `.codex/hooks.json` is its `config_path` and is NOT
    one of its `seed_files`, which is the reporter's exact shape; claude's `config_path`
    doubles as a seed file (the coincidence #471 reports), so it cannot express it.

    Complements `test_shield_dies_with_the_worktree`, which pins the same lifetime from
    #384's angle — plain fixture, no tracked file, no `-ci` probe."""
    repo = project.project
    codex = get_profile("codex")
    hook_rel = codex.hooks.config_path
    # The preconditions that make this the reporter's case rather than claude's.
    assert not codex.hookless and hook_rel
    assert hook_rel not in codex.seed_files
    (repo / hook_rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / hook_rel).write_text('{"hooks": {}}\n', encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "track the hook config")
    # The fixture's own precondition, asserted rather than assumed: an ambient ignore
    # matching `.codex/` would make `add -A` skip this file, and every assertion below
    # would then pass on an UNTRACKED path having exercised nothing — `-ci` reports
    # tracked-and-ignored, so it answers "" for a file git never took. `conftest`
    # shadows the two out-of-repo ignore sources; this catches the third (a system
    # excludes file, which cannot be suppressed without breaking Windows autocrlf).
    assert verify.path_tracked_file(repo, hook_rel)
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    shared = repo / ".git" / "info" / "exclude"
    before = shared.read_bytes()

    provision_worktree(wt, [codex], repo)

    # Checked HERE as well as after teardown, and the pair is not redundant: a shared
    # write that teardown happens to remove would satisfy the post-teardown comparison
    # alone. #384's harm is the window while the operator's checkout and every sibling
    # worktree are live, which is this line, not only what survives the run.
    assert shared.read_bytes() == before
    private = _wt_private_exclude(wt)
    assert private.is_file()  # the shield really ran: there is something to outlive
    gitdir = private.parent.parent
    assert git(wt, "ls-files", "-ci", "--exclude-standard") == ""
    assert git(repo, "ls-files", "-ci", "--exclude-standard") == ""

    # `force`: provisioning's hook step writes the now-tracked config, so the
    # worktree is dirty and a bare remove would refuse.
    verify.worktree_remove(repo, wt, force=True)

    assert not private.exists()
    assert not gitdir.exists()
    assert shared.read_bytes() == before
    # The residue the reporter cleaned up by hand would answer here. Defense in depth
    # rather than an independent pin, and knowing which is which matters: no single
    # ablation reddens this line alone, because every ignore source the main checkout
    # can see after teardown is equally visible BEFORE it, so the probes above fail
    # first. What it adds over the byte comparison is reach — a residue that is not
    # the shared exclude's bytes (a `.gitignore` left in the tree, a surviving
    # `core.excludesFile`) answers here and nowhere else in this test.
    assert git(repo, "ls-files", "-ci", "--exclude-standard") == ""


def _track_house_skill(repo, tree):
    """Make ``tree`` a TRACKED tool directory the shield has to reconcile (#484).

    One tracked child is all it takes: `ls-files` answers with that child's path, so
    the probe reads the tree as a directory rather than a file. Returns nothing — the
    preconditions are asserted here so an ambient ignore that quietly leaves the tree
    UNTRACKED fails LOUD in the caller instead of silently rerouting it through the
    untracked branch, where every #484 assertion passes for the wrong reason.
    `conftest` shadows the two out-of-repo ignore sources; this catches the third (a
    system excludes file, which cannot be suppressed without breaking Windows
    autocrlf)."""
    (repo / tree / "house-skill").mkdir(parents=True, exist_ok=True)
    (repo / tree / "house-skill" / "SKILL.md").write_text("# tracked\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "track the skill tree")
    assert verify.path_tracked(repo, tree)
    assert not verify.path_tracked_file(repo, tree)


def test_shield_tracked_skill_tree_substitutes_per_file_patterns(project, tmp_path):
    """A TRACKED tool directory gets NO dir pattern. The shield substitutes one pattern
    per untracked file provisioning actually wrote below it (#484, the maintainer
    decision of 2026-08-08). This test is the deliberate re-pin of the assertion that
    used to read `f"/{tree}" in exclude`.

    Why the verdict reversed while the measurement stands: a dir pattern really does
    hide new children, and no pattern SHAPE both hides them and keeps the report clean
    — `dir/*`, `dir/**` and a trailing negation all behave like `dir`, since gitignore
    cannot re-include under an excluded parent. But over a TRACKED tree that protection
    is already mostly inert (every modification to a tracked child stages regardless),
    so it bought new-child coverage alone at the price of reporting the whole tree as
    tracked-and-ignored — the #392 reporter's own complaint, one step out. The fix
    changes the PATHS, not the shape.

    The `add -A` assertion is the surviving half of the old test and the anti-leak
    guard: clearing the `-ci` report by weakening the shield is the failure mode the
    issue's table documents — the one shape that did clear it leaked a new file into
    the commit.

    Ablation: restore `kept.add(pattern)` in `_reconcile_tracked_patterns`' `"dir"`
    branch — the two `-ci` assertions redden on the tracked child.
    INVERSE ablation: delete that branch's substitution line, keeping the drop — the
    `add -A` assertion reddens on the leaked wheel skills."""
    repo = project.project
    claude = get_profile("claude")
    tree = claude.skill_tree
    _track_house_skill(repo, tree)
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    provision_worktree(wt, [claude], repo)

    exclude = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    # #484's symptom first, in both checkouts: the tracked child no longer reads as
    # ignored. Ordered ahead of the mechanism so the wide-pattern ablation reddens on
    # the report the issue is about rather than on a pattern spelling.
    assert git(wt, "ls-files", "-ci", "--exclude-standard") == ""
    assert git(repo, "ls-files", "-ci", "--exclude-standard") == ""
    assert f"/{tree}" not in exclude
    # The shield still does its job: nothing provisioning wrote is stageable.
    git(wt, "add", "-A")
    staged = git(wt, "diff", "--cached", "--name-only").splitlines()
    assert not [p for p in staged if p.startswith(f"{tree}/")]
    # And what replaced the dir pattern: one line per FILE the wheel copy landed.
    assert (wt / tree / MODULE_SKILLS[0] / "SKILL.md").is_file()
    assert f"/{tree}/{MODULE_SKILLS[0]}/SKILL.md" in exclude
    # Never a directory. `_written_rels`' `_is_file` filter is the only thing keeping
    # that true: `_copy_traversable`'s `copied_paths` records the directories it
    # created as well as the files, and a dir rel here would reintroduce the very
    # whole-directory shape #484 removes, one level down — invisible to every other
    # row above, because the tracked child does not live under it.
    # Ablation: drop that filter — `/{tree}/{MODULE_SKILLS[0]}` appears and this
    # reddens alone.
    assert not [ln for ln in exclude if ln.startswith(f"/{tree}/") and (wt / ln[1:]).is_dir()]


def test_shield_keeps_the_dir_pattern_when_a_written_rel_cannot_be_one_line(project, tmp_path):
    """A provisioned file whose NAME cannot be spelled as one exclude line sends the
    WHOLE tracked directory back to its dir pattern (#484).

    The exclude is line-oriented with no escape for its own boundary, so two characters
    defeat substitution in a way `_escape_exclude_pattern` cannot quote (#476 handles
    the wildmatch specials, which CAN be escaped). `_worktree_local_exclude` writes each
    pattern `\n`-terminated and git reads lines back `\n`-split with one trailing `\r`
    trimmed — #472's measurement, in this same branch:

    * an embedded `\n` SPLITS the substituted pattern in two. Neither half names the
      file, so it is not shielded, and the orphan half is an UNANCHORED pattern that
      hides an unrelated file at any depth (#401's direction, arriving through the one
      character escaping cannot reach).
    * a TRAILING `\r` is eaten as the terminator's other half, so the pattern names the
      path WITHOUT it — shielding some other file and not this one (#476's direction).

    Both are legal POSIX names and reach `written` verbatim: `_written_rels` renders
    whatever the copy landed. The dir pattern this substitution replaces DID cover them,
    so substituting regardless would trade a cosmetic report for a real leak. Keeping it
    is the same trade the degrade below makes, for the same reason.

    Ablation: drop the `unrepresentable` guard in `_reconcile_tracked_patterns`' `"dir"`
    branch so it substitutes unconditionally — both bad arms redden (they get the
    per-file set and a None reason). The CONTROL arm is what keeps that honest: the same
    call with only representable rels must still substitute, so the guard cannot pass by
    quietly disabling substitution altogether."""
    repo = project.project
    tree = get_profile("claude").skill_tree
    _track_house_skill(repo, tree)
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    ok = f"{tree}/seeded/SKILL.md"

    # Control arm: representable rels still substitute, on the identical call shape.
    kept, reason = _reconcile_tracked_patterns(wt, {f"/{tree}"}, {ok})
    assert kept == {f"/{ok}"}
    assert reason is None

    for bad in (f"{tree}/we\nird.md", f"{tree}/trailing\r"):
        kept, reason = _reconcile_tracked_patterns(wt, {f"/{tree}"}, {ok, bad})
        # The dir pattern comes back whole — not the per-file set, and not nothing.
        assert kept == {f"/{tree}"}
        assert reason is not None and f"/{bad}" in reason


def test_shield_degrade_keeps_the_dir_pattern_not_the_substitution(project, tmp_path, monkeypatch):
    """Uncertainty must keep the pattern in its ORIGINAL shape, never drop it and never
    narrow it to the substitution. A shield that stays too wide is a cosmetic hygiene
    complaint; one that drops or narrows a pattern on a fault leaks seeded files into a
    story commit. The degrade is REPORTED so the wide shield is not silent.

    Pinned over a tracked TREE rather than a tracked FILE, because #484 gave the
    unprobed case a second wrong answer to avoid: substituting per-file patterns for
    what `written` happens to hold would look like a fix while shielding strictly less
    than the dir pattern does — and the run that could not answer the probe is exactly
    the one whose bookkeeping deserves the least trust.

    `path_tracked_kind` is the retargeted mutation site: since #484's phase 3 the
    boolean `path_tracked_file` delegates to it, so failing the tri-state fails both
    readers, which is why the hook-config pin degrades in the same run.

    Ablation: degrade to the substitution (`kept |= {f"/{w}" ...}`) instead of
    `kept.add(pattern)` in the `except` arm — the `f"/{tree}"` assertion reddens."""
    repo = project.project
    claude = get_profile("claude")
    tree = claude.skill_tree
    _track_house_skill(repo, tree)
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    import bmad_loop.worktree_flow as wtf

    def boom(_repo, _rel):
        raise verify.GitError("ls-files timed out")

    monkeypatch.setattr(wtf.verify, "path_tracked_kind", boom)
    msgs: list[str] = []

    provision_worktree(wt, [claude], repo, on_degraded=msgs.append)

    exclude = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert f"/{tree}" in exclude
    assert not [ln for ln in exclude if ln.startswith(f"/{tree}/")]
    assert any("could not check whether these paths are tracked" in m for m in msgs)


def test_shield_tracked_dir_with_nothing_landed_drops_cleanly(project, tmp_path):
    """A TRACKED tool directory that received nothing gets no pattern at all — not the
    dir pattern, and no per-file substitutes either. There is nothing of OURS below it
    to shield, so the shield has nothing to say about it, and saying it anyway is the
    #484 false report for free.

    Pre-copying every wheel MODULE_SKILL into the repo and committing is what makes
    provisioning a total no-op there: copy-when-absent skips each destination one at a
    time, so `written` records nothing under the tree.

    Ablation: restore `kept.add(pattern)` in the `"dir"` branch — the `-ci` assertions
    redden, on the wheel skills the project now tracks itself."""
    from bmad_loop.install import skills_root

    repo = project.project
    claude = get_profile("claude")
    tree = claude.skill_tree
    wheel = skills_root()
    for skill in MODULE_SKILLS:
        _copy_traversable(wheel.joinpath(skill), repo / tree / skill)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "the project tracks the wheel skills itself")
    assert verify.path_tracked(repo, tree)
    assert not verify.path_tracked_file(repo, tree)
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    provision_worktree(wt, [claude], repo)

    exclude = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert git(wt, "ls-files", "-ci", "--exclude-standard") == ""
    assert git(repo, "ls-files", "-ci", "--exclude-standard") == ""
    assert f"/{tree}" not in exclude
    assert not [ln for ln in exclude if ln.startswith(f"/{tree}/")]


def test_shield_covers_the_extra_skill_trees(project, tmp_path):
    """opencode-http's extra project tree (`.agents/skills`) is shielded beside
    its primary one, so the base skills seeded there never reach `git add -A`.

    Ablation: build the shield from `p.skill_tree` alone and the extra-tree
    pattern disappears."""
    repo = project.project
    opencode = get_profile("opencode-http")
    (extra,) = opencode.extra_skill_trees
    _install_base_skills(repo, extra)
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    provision_worktree(wt, [opencode], repo)

    exclude = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert f"/{opencode.skill_tree}" in exclude
    assert f"/{extra}" in exclude
    assert (wt / extra / DEV_PRIMITIVE_NEW / "SKILL.md").is_file()
    assert git(wt, "status", "--porcelain", "--untracked-files=all", "--", extra) == ""


def test_shield_untracked_skill_tree_keeps_dir_pattern_without_per_file_noise(project, tmp_path):
    """An UNTRACKED tool directory keeps the ambient `/dir` pattern and gains nothing
    else: substitution is the TRACKED branch's answer only. Byte-identical behavior to
    before #484, which is half the decision — full protection is still available and is
    still what an untracked tree gets, including for files the SESSION creates later.

    The guard is against over-application: substituting here too would work (every
    file we wrote would still be shielded) while quietly surrendering new-child
    coverage for a tree that had no reason to give it up, and no `-ci` assertion
    anywhere would notice, because an untracked tree has no tracked child to report.

    Ablation: add the `"dir"` branch's substitution line to the `"untracked"` branch
    too, alongside its `kept.add(pattern)` — the no-per-file-lines assertion reddens as
    the wheel skills' own lines appear."""
    repo = project.project
    claude = get_profile("claude")
    tree = claude.skill_tree
    assert not verify.path_tracked(repo, tree)
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    provision_worktree(wt, [claude], repo)

    exclude = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert f"/{tree}" in exclude
    assert not [ln for ln in exclude if ln.startswith(f"/{tree}/")]
    git(wt, "add", "-A")
    staged = git(wt, "diff", "--cached", "--name-only").splitlines()
    assert not [p for p in staged if p.startswith(f"{tree}/")]


def test_shield_tracked_bmad_keeps_render_carve_out(project, tmp_path):
    """`_bmad` reaches #484's outcome by a different road, and the render carve-out has
    to survive the trip. `_seed_bmad_tree` already collapses to the root ONLY when the
    root was absent before seeding, so a tracked `_bmad` contributes per-file rels and
    `f"/{BMAD_DIR}"` never enters `patterns` at all — the substitution branch is never
    reached for it, and cannot be: a fresh checkout materializes every tracked path, so
    "root absent AND tracked" does not arise.

    What that means for the carve-out at the construction site: with no root pattern to
    subsume it, `/{RENDER_DIR_REL}/` must still be added, or the renderer's generated
    output — written AFTER provisioning returns — rides the unit's `git add -A`.

    Ablation: drop the `if f"/{BMAD_DIR}" not in patterns` guard's body — the
    `/{RENDER_DIR_REL}/` assertion reddens."""
    repo = project.project
    claude = get_profile("claude")
    custom = repo / BMAD_DIR / "custom"
    custom.mkdir(parents=True, exist_ok=True)
    (custom / "x.toml").write_text("x = 1\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "track the bmad tree")
    # Untracked, so the checkout does not carry it and the seed really lands it.
    (custom / "local.toml").write_text("local = true\n", encoding="utf-8")
    assert verify.path_tracked(repo, BMAD_DIR)
    assert not verify.path_tracked_file(repo, BMAD_DIR)
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    provision_worktree(wt, [claude], repo)

    exclude = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert f"/{BMAD_DIR}" not in exclude
    assert f"/{BMAD_DIR}/custom/local.toml" in exclude
    assert f"/{RENDER_DIR_REL}/" in exclude
    git(wt, "add", "-A")
    staged = git(wt, "diff", "--cached", "--name-only").splitlines()
    assert not [p for p in staged if p.startswith(f"{BMAD_DIR}/")]
    assert git(wt, "ls-files", "-ci", "--exclude-standard") == ""
    assert git(repo, "ls-files", "-ci", "--exclude-standard") == ""


def test_shield_substituted_pattern_survives_gitignore_specials(project, tmp_path):
    """#476's escaping and #484's substitution have to compose, and only their product
    is exercised here: the substituted rels are new patterns that never existed before
    this phase, and they reach the renderer by a path no #476 test walks.

    Both harm directions live in one file name. Unescaped, `/{tree}/weird[1].md` is a
    wildmatch class over `1`, so it shields nothing it names (the file we wrote leaks
    into the story commit) while hiding neighbours it does not name. The escape at the
    render is what makes the line mean the literal path — asked of git itself, since
    the property under test is git's reading of the line, not its bytes.

    Ablation: delete the `_escape_exclude_pattern` call at the render — the `add -A`
    assertion reddens on the leaked file, and `check-ignore` answers rc 1 for the
    literal name behind it."""
    repo = project.project
    claude = get_profile("claude")
    tree = claude.skill_tree
    _track_house_skill(repo, tree)
    # Untracked in the main repo, so the checkout does not carry it and the seed entry
    # (the tree itself, partially present) really copies it in.
    weird = "weird[1].md"
    (repo / tree / weird).write_text("# specials\n", encoding="utf-8")
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    provision_worktree(wt, [claude], repo, seed_files=[tree])

    assert (wt / tree / weird).is_file()
    exclude = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    git(wt, "add", "-A")
    staged = git(wt, "diff", "--cached", "--name-only").splitlines()
    assert not [p for p in staged if p.startswith(f"{tree}/")]
    # git's own reading of the substituted line, for the LITERAL name.
    assert verify.git_bytes(wt, "check-ignore", "--", f"{tree}/{weird}").returncode == 0
    # ...and the line it read.
    assert f"/{tree}/weird\\[1].md" in exclude


def test_shield_tracked_tree_hookless_profile_substitutes(project, tmp_path):
    """Substitution over a tracked tree for a HOOKLESS profile (the opencode shape),
    which has no `config_path` to contribute. The interplay worth pinning is with the
    empty-rel carve-out: the reconcile loop keeps a pattern whose rel is empty rather
    than probing it, so a profile that contributes no config must not come out of this
    step having gained a bare `/` line — and must still get its per-file substitutes.

    Ablation: drop the `if not p.hookless` filter at the pattern-construction site —
    the empty `config_path` renders as a bare `/` and the first assertion reddens.
    (Ablating the reconcile loop's `not rel` carve-out instead is NOT the honest
    mutation: `ls-files` answers an empty pathspec with the whole index, so the pattern
    would read as a tracked dir and be substituted away — a different bug, and this
    test would still pass.)"""
    repo = project.project
    opencode = get_profile("opencode")
    assert opencode.hookless and not opencode.hooks.config_path
    tree = opencode.skill_tree
    _track_house_skill(repo, tree)
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    provision_worktree(wt, [opencode], repo)

    exclude = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert "/" not in exclude
    assert f"/{tree}" not in exclude
    assert f"/{tree}/{MODULE_SKILLS[0]}/SKILL.md" in exclude
    git(wt, "add", "-A")
    staged = git(wt, "diff", "--cached", "--name-only").splitlines()
    assert not [p for p in staged if p.startswith(f"{tree}/")]


def test_shield_reprovision_tracked_tree_appends_no_duplicates(project, tmp_path):
    """Re-provisioning the same worktree must leave the private exclude byte-identical
    with substitution in play too. The second run lands nothing (copy-when-absent finds
    every wheel skill present), so `written` is EMPTY and it offers no per-file pattern
    at all — the first run's lines survive only because `_worktree_local_exclude` is
    append-only, which is exactly the documented residue behavior read from the
    harmless direction.

    Re-provisioning the same worktree is a real arc, not a hypothetical: an
    unparseable seeded hook config raises mid-loop, and the resume after that
    escalation runs provisioning again over the paths already laid down (the
    reasoning is recorded at `worktree_flow.py`'s hook-config `except`). Companion to
    `test_shield_reprovision_does_not_duplicate_patterns`, which pins the same property
    over the UNTRACKED tree's stable pattern set."""
    repo = project.project
    claude = get_profile("claude")
    tree = claude.skill_tree
    _track_house_skill(repo, tree)
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    msgs: list[str] = []

    provision_worktree(wt, [claude], repo, on_degraded=msgs.append)
    first = _wt_private_exclude(wt).read_bytes()
    provision_worktree(wt, [claude], repo, on_degraded=msgs.append)

    assert msgs == []
    assert _wt_private_exclude(wt).read_bytes() == first
    lines = first.decode("utf-8").splitlines()
    per_file = [ln for ln in lines if ln.startswith(f"/{tree}/")]
    assert per_file and len(set(per_file)) == len(per_file)
    assert len(set(lines)) == len(lines)


def test_shield_tracked_tree_session_created_file_is_staged(project, tmp_path):
    """THE ACCEPTED RESIDUAL, pinned so nobody "fixes" it back to a dir pattern.

    Maintainer decision on #484 (2026-08-08): a file the SESSION creates under a
    TRACKED tool directory can be staged. That is the price of clearing the false
    tracked-and-ignored report, and it is deliberate — it matches the project's own
    decision to TRACK that tree, and everything the ORCHESTRATOR put there still has a
    pattern of its own (pinned by
    `test_shield_tracked_skill_tree_substitutes_per_file_patterns`).

    Green-ablation record, not a guard: restoring `kept.add(pattern)` in the `"dir"`
    branch makes this test FAIL — which is the point. It fails on a change that is
    otherwise invisible except through `-ci`, so it is the line that forces the
    reviewer back to the decision instead of letting the wide pattern quietly return.
    Under the UNTRACKED tree the same file is hidden, which is
    `test_shield_untracked_skill_tree_keeps_dir_pattern_without_per_file_noise`'s
    `add -A` row."""
    repo = project.project
    claude = get_profile("claude")
    tree = claude.skill_tree
    _track_house_skill(repo, tree)
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    provision_worktree(wt, [claude], repo)
    (wt / tree / "house-skill" / "SESSION-WROTE-THIS.md").write_text("# new\n", encoding="utf-8")

    git(wt, "add", "-A")
    staged = git(wt, "diff", "--cached", "--name-only").splitlines()
    assert f"{tree}/house-skill/SESSION-WROTE-THIS.md" in staged


def test_missing_stories_support_findings_split_absent_from_stale(tmp_path):
    """#205: a half install and a too-old install are different conditions with
    different remediations, so they get different check ids — a script pinning a
    version bump must be able to tell "reinstall" from "update"."""
    from bmad_loop.checks import VALIDATE_CHECKS
    from bmad_loop.install import (
        STORIES_PROBE_FILE,
        STORIES_PROBE_SKILL,
        STORIES_PROBE_TEXT,
        missing_stories_support,
    )

    claude = get_profile("claude")
    tree = claude.skill_tree
    # a complete legacy primitive resolves, so the probe reads THIS dir
    _install_skills(tmp_path, tree, {STORIES_PROBE_SKILL: DEV_PRIMITIVE_MARKERS})
    step01 = tmp_path / tree / STORIES_PROBE_SKILL / STORIES_PROBE_FILE

    absent = missing_stories_support(tmp_path, [tree])
    assert [f.check for f in absent] == ["skills.stories-dispatch-missing"]
    assert absent[0].detail == {
        "tree": tree,
        "skill": STORIES_PROBE_SKILL,
        "file": STORIES_PROBE_FILE,
    }

    step01.parent.mkdir(parents=True, exist_ok=True)
    step01.write_text("old clarify-and-route, no dispatch protocol\n", encoding="utf-8")
    stale = missing_stories_support(tmp_path, [tree])
    assert [f.check for f in stale] == ["skills.stories-dispatch-stale"]
    assert stale[0].detail["marker"] == STORIES_PROBE_TEXT
    assert all(f.check in VALIDATE_CHECKS for f in (*absent, *stale))


def test_missing_stories_support_reports_non_utf8_probe_without_crashing(tmp_path):
    """C1: a binary/non-UTF-8 step-01 file must be reported as a problem, not crash
    the preflight — read_text(encoding="utf-8") raises UnicodeDecodeError (a
    ValueError, NOT an OSError), so the content probe has to catch it explicitly."""
    from bmad_loop.install import (
        STORIES_PROBE_FILE,
        STORIES_PROBE_SKILL,
        missing_stories_support,
    )

    claude = get_profile("claude")
    tree = claude.skill_tree
    step01 = tmp_path / tree / STORIES_PROBE_SKILL / STORIES_PROBE_FILE
    step01.parent.mkdir(parents=True, exist_ok=True)
    step01.write_bytes(b"\xff\xfe\x00\x01 not utf-8 \x80\x81")  # invalid UTF-8

    problems = missing_stories_support(tmp_path, [tree])
    assert len(problems) == 1 and "not found" in problems[0].message


@pytest.mark.parametrize("primitive", [DEV_PRIMITIVE_NEW, DEV_PRIMITIVE_LEGACY])
def test_new_dev_auto_skill_is_additive_for_sprint_mode(tmp_path, primitive):
    """Scenario 6 additivity: installing the *new* dev primitive (folder+id
    dispatch present) satisfies both preflights — sprint mode's file-existence
    check (`missing_base_skills`, which never inspects the dispatch content) and
    stories mode's content probe (`missing_stories_support`). The new skill
    breaks neither pipeline.

    Run against both spellings of the primitive: additivity is a property of the
    dispatch CONTENT, so it must not depend on which era the tree is on. The step-01
    is written under the dir that resolves — STORIES_PROBE_SKILL names the legacy
    FALLBACK only, and the probe runs against whatever `resolve_dev_primitive`
    picked."""
    from bmad_loop.install import STORIES_PROBE_FILE

    claude = get_profile("claude")
    tree = claude.skill_tree
    _install_skills(tmp_path, tree, _era_catalog(primitive))
    assert resolve_dev_primitive(tmp_path, tree) == primitive
    # upgrade the primitive in place to the folder+id dispatch version
    step01 = tmp_path / tree / primitive / STORIES_PROBE_FILE
    step01.write_text("route a **folder+id dispatch** invocation\n", encoding="utf-8")

    # sprint mode (file existence) is unaffected by the new dispatch content …
    assert missing_base_skills(tmp_path, [tree]) == []
    # … and stories mode now also passes its stricter content probe
    assert missing_stories_support(tmp_path, [tree]) == []


def test_provision_worktree_seed_does_not_clobber_existing(tmp_path):
    """A seed target already present in the worktree (tracked/committed) is left
    untouched, so no diff is merged back. The untouched entry is REPORTED, so a
    `worktree_seed` that copies nothing cannot look like applied configuration."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    repo.mkdir()
    (repo / ".mcp.json").write_text("FROM_REPO", encoding="utf-8")
    dst = wt / ".mcp.json"
    dst.parent.mkdir(parents=True)
    dst.write_text("IN_WORKTREE", encoding="utf-8")
    assert provision_worktree(wt, [], repo, seed_files=[".mcp.json"]) == [".mcp.json"]
    assert dst.read_text() == "IN_WORKTREE"


def test_provision_preserves_unrelated_bmad_noop_when_internal_sibling_lands(tmp_path):
    """An internal BMAD copy cannot erase an unrelated user-seed no-op report."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    rel = f"{BMAD_DIR}/custom/already.toml"
    for root, content in ((repo, "FROM_REPO\n"), (wt, "IN_WORKTREE\n")):
        target = root / rel
        target.parent.mkdir(parents=True)
        target.write_text(content, encoding="utf-8")
    sibling = repo / BMAD_SCRIPTS_SEED_REL / "unrelated.py"
    sibling.parent.mkdir(parents=True)
    sibling.write_text("# best-effort sibling\n", encoding="utf-8")

    skipped = provision_worktree(wt, [], repo, seed_files=[rel])

    assert skipped == [rel]
    assert (wt / rel).read_text(encoding="utf-8") == "IN_WORKTREE\n"
    assert (wt / BMAD_SCRIPTS_SEED_REL / "unrelated.py").is_file()


def test_provision_worktree_seeds_absent_children_of_existing_dir(tmp_path):
    """The case that motivated #230: a worktree checks out tracked files, so a seed
    DIRECTORY with any tracked child already exists. Its absent children are seeded
    anyway (they clobber nothing), and the entry is no longer reported as a no-op."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    (repo / "_bmad" / "custom").mkdir(parents=True)  # tracked child
    (repo / "_bmad" / "bmm").mkdir()  # gitignored sibling, absent from the checkout
    (repo / "_bmad" / "bmm" / "config.yaml").write_text("SEED ME", encoding="utf-8")
    (wt / "_bmad" / "custom").mkdir(parents=True)  # what `git worktree add` lays down

    assert provision_worktree(wt, [], repo, seed_files=["_bmad"]) == []
    assert (wt / "_bmad" / "bmm" / "config.yaml").read_text() == "SEED ME"


def test_provision_worktree_seed_dir_does_not_clobber_existing_children(tmp_path):
    """Seeding into an existing dir stays no-clobber at FILE granularity: a child the
    checkout carries keeps its content while its absent siblings are copied in."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    (repo / "cfg").mkdir(parents=True)
    (repo / "cfg" / "tracked.yaml").write_text("FROM_REPO", encoding="utf-8")
    (repo / "cfg" / "ignored.yaml").write_text("SEED ME", encoding="utf-8")
    (repo / "cfg" / "nested").mkdir()
    (repo / "cfg" / "nested" / "deep.yaml").write_text("SEED ME TOO", encoding="utf-8")
    (wt / "cfg").mkdir(parents=True)
    (wt / "cfg" / "tracked.yaml").write_text("IN_WORKTREE", encoding="utf-8")

    assert provision_worktree(wt, [], repo, seed_files=["cfg"]) == []
    assert (wt / "cfg" / "tracked.yaml").read_text() == "IN_WORKTREE"  # untouched
    assert (wt / "cfg" / "ignored.yaml").read_text() == "SEED ME"
    assert (wt / "cfg" / "nested" / "deep.yaml").read_text() == "SEED ME TOO"


def test_provision_worktree_reports_seed_dir_with_nothing_to_copy(tmp_path):
    """A directory entry whose children ALL already exist copied nothing, so it is
    still a silent no-op and still reported — only a partial seed stops being."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    (repo / "cfg").mkdir(parents=True)
    (repo / "cfg" / "tracked.yaml").write_text("FROM_REPO", encoding="utf-8")
    (wt / "cfg").mkdir(parents=True)
    (wt / "cfg" / "tracked.yaml").write_text("IN_WORKTREE", encoding="utf-8")

    assert provision_worktree(wt, [], repo, seed_files=["cfg"]) == ["cfg"]
    assert (wt / "cfg" / "tracked.yaml").read_text() == "IN_WORKTREE"


def test_provision_worktree_seed_dir_over_existing_file_is_skipped(tmp_path):
    """A directory entry whose destination is a FILE is a type mismatch: recursing
    would mkdir over the file. The file wins (no-clobber) and the entry is reported
    skipped like any other whose destination already exists."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    (repo / "cfg").mkdir(parents=True)
    (repo / "cfg" / "ignored.yaml").write_text("SEED ME", encoding="utf-8")
    wt.mkdir()
    (wt / "cfg").write_text("A FILE, NOT A DIR", encoding="utf-8")

    assert provision_worktree(wt, [], repo, seed_files=["cfg"]) == ["cfg"]
    assert (wt / "cfg").read_text() == "A FILE, NOT A DIR"  # untouched


def test_provision_worktree_seed_skips_nested_file_typed_as_dir(tmp_path):
    """The same type mismatch one level down: a child that is a dir in the repo but
    a FILE in the checkout is skipped whole (never mkdir'd over), while its absent
    siblings still seed — so the entry counts as applied."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    (repo / "cfg" / "sub").mkdir(parents=True)
    (repo / "cfg" / "sub" / "deep.yaml").write_text("SEED ME", encoding="utf-8")
    (repo / "cfg" / "ignored.yaml").write_text("SEED ME TOO", encoding="utf-8")
    (wt / "cfg").mkdir(parents=True)
    (wt / "cfg" / "sub").write_text("A FILE, NOT A DIR", encoding="utf-8")

    assert provision_worktree(wt, [], repo, seed_files=["cfg"]) == []
    assert (wt / "cfg" / "sub").read_text() == "A FILE, NOT A DIR"  # untouched
    assert (wt / "cfg" / "ignored.yaml").read_text() == "SEED ME TOO"


def test_provision_worktree_seeds_absent_empty_child_dir(tmp_path):
    """Creating a missing EMPTY child directory is a write: the entry modified the
    worktree, so it is treated as applied rather than reported as a no-op."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    (repo / "cfg" / "empty").mkdir(parents=True)
    (repo / "cfg" / "tracked.yaml").write_text("FROM_REPO", encoding="utf-8")
    (wt / "cfg").mkdir(parents=True)
    (wt / "cfg" / "tracked.yaml").write_text("IN_WORKTREE", encoding="utf-8")

    assert provision_worktree(wt, [], repo, seed_files=["cfg"]) == []
    assert (wt / "cfg" / "empty").is_dir()
    assert (wt / "cfg" / "tracked.yaml").read_text() == "IN_WORKTREE"  # untouched


def test_provision_worktree_reports_nothing_when_seeding_succeeds(tmp_path):
    """A gitignored config present in the main repo is copied into the worktree (a
    `git worktree add` checkout would omit it). A seed that actually copies is not
    reported — the signal stays specific to entries that silently did nothing. A
    missing source (`absent.json`) is skipped: neither copied nor reported."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    repo.mkdir()
    (repo / ".mcp.json").write_text("FROM_REPO", encoding="utf-8")
    assert provision_worktree(wt, [], repo, seed_files=[".mcp.json", "absent.json"]) == []
    assert (wt / ".mcp.json").read_text() == "FROM_REPO"
    assert not (wt / "absent.json").exists()


def test_provision_worktree_seed_rejects_escaping_path(tmp_path):
    """A seed entry resolving outside the repo/worktree is skipped — never copies
    a file from outside the project tree into the worktree."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    repo.mkdir()
    (tmp_path / "outside.txt").write_text("SECRET", encoding="utf-8")
    provision_worktree(wt, [], repo, seed_files=["../outside.txt"])
    assert not wt.exists()  # nothing copied, no dirs created


@pytest.mark.parametrize("refused_root", ["worktree", "repo"])
@pytest.mark.parametrize(
    "resolve_fault",
    [
        pytest.param(OSError("injected root resolve fault"), id="oserror"),
        pytest.param(RuntimeError("injected root resolve fault"), id="runtimeerror"),
        *NUL_PATH_RESOLVE_FAULTS,
    ],
)
def test_provision_worktree_root_resolution_fault_is_typed_and_precedes_writes(
    tmp_path, monkeypatch, refused_root, resolve_fault
):
    """Provisioning cannot write against roots whose identity is uncertain.

    Ablation: delete the provisioning-root translation and this raises the raw
    resolve fault instead of typed ``GitError`` before the seed or hook config write.
    """
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir()
    (repo / "seed.json").write_text("FROM_REPO\n", encoding="utf-8")
    profile = get_profile("claude")
    refused = wt if refused_root == "worktree" else repo
    refuse_to_resolve(monkeypatch, refused, error=resolve_fault)

    with pytest.raises(verify.GitError) as excinfo:
        provision_worktree(wt, [profile], repo, seed_files=["seed.json"])

    assert "provisioning roots" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, type(resolve_fault))
    assert excinfo.value.__cause__.args == resolve_fault.args
    assert not wt.exists()
    assert not (wt / "seed.json").exists()
    assert not (wt / profile.hooks.config_path).exists()


@pytest.mark.parametrize("refused_side", ["source", "destination"])
@pytest.mark.parametrize(
    "resolve_fault", [pytest.param(None, id="oserror"), *NUL_PATH_RESOLVE_FAULTS]
)
def test_provision_worktree_refuses_one_explicit_seed_but_copies_healthy_sibling(
    tmp_path, monkeypatch, refused_side, resolve_fault
):
    """Resolution uncertainty is scoped to one explicit seed entry.

    Ablation: delete the explicit-entry resolution guard and the provider fault
    aborts provisioning before the healthy sibling can be copied.
    """
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir()
    (repo / "refused.json").write_text("REFUSED\n", encoding="utf-8")
    (repo / "healthy.json").write_text("HEALTHY\n", encoding="utf-8")
    refused = repo / "refused.json" if refused_side == "source" else wt / "refused.json"
    refuse_to_resolve(monkeypatch, refused, error=resolve_fault)

    provision_worktree(
        wt,
        [],
        repo,
        seed_files=["refused.json", "healthy.json"],
    )

    assert not (wt / "refused.json").exists()
    assert (wt / "healthy.json").read_text(encoding="utf-8") == "HEALTHY\n"


@pytest.mark.parametrize("refused_side", ["source", "destination"])
@pytest.mark.parametrize(
    "resolve_fault", [pytest.param(None, id="oserror"), *NUL_PATH_RESOLVE_FAULTS]
)
def test_provision_worktree_refuses_one_glob_match_but_copies_healthy_sibling(
    tmp_path, monkeypatch, refused_side, resolve_fault
):
    """One uncertain glob match cannot abort the rest of a stable expansion.

    Ablation: delete the glob-entry resolution guard and the provider fault aborts
    provisioning before the healthy match can be copied.
    """
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    matches = repo / "plugins"
    matches.mkdir(parents=True)
    (matches / "a-refused.json").write_text("REFUSED\n", encoding="utf-8")
    (matches / "z-healthy.json").write_text("HEALTHY\n", encoding="utf-8")
    refused = (
        matches / "a-refused.json"
        if refused_side == "source"
        else wt / "plugins" / "a-refused.json"
    )
    refuse_to_resolve(monkeypatch, refused, error=resolve_fault)

    provision_worktree(wt, [], repo, seed_globs=["plugins/*.json"])

    assert not (wt / "plugins" / "a-refused.json").exists()
    assert (wt / "plugins" / "z-healthy.json").read_text(encoding="utf-8") == "HEALTHY\n"


@pytest.mark.parametrize("refused_side", ["source", "destination"])
@pytest.mark.parametrize("resolve_fault", NUL_PATH_RESOLVE_FAULTS)
def test_provision_worktree_refuses_nested_seed_path_but_copies_healthy_sibling(
    tmp_path, monkeypatch, refused_side, resolve_fault
):
    """Directory seeds degrade at the shared nested containment and walk guards."""
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    source = repo / "plugins"
    refused_dir = source / "a-refused"
    refused_dir.mkdir(parents=True)
    (refused_dir / "hidden.json").write_text("REFUSED\n", encoding="utf-8")
    (source / "z-healthy.json").write_text("HEALTHY\n", encoding="utf-8")
    refused = refused_dir if refused_side == "source" else wt / "plugins" / "a-refused"
    refuse_to_resolve(monkeypatch, refused, error=resolve_fault)

    provision_worktree(wt, [], repo, seed_files=["plugins"])

    assert not (wt / "plugins" / "a-refused").exists()
    assert (wt / "plugins" / "z-healthy.json").read_text(encoding="utf-8") == "HEALTHY\n"


@pytest.mark.parametrize("resolve_fault", NUL_PATH_RESOLVE_FAULTS)
def test_provision_worktree_refuses_nested_source_file_but_copies_healthy_sibling(
    tmp_path, monkeypatch, resolve_fault
):
    """A source leaf reaches the copier's containment observer after the walk."""
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    source = repo / "plugins"
    source.mkdir(parents=True)
    refused = source / "a-refused.json"
    refused.write_text("REFUSED\n", encoding="utf-8")
    (source / "z-healthy.json").write_text("HEALTHY\n", encoding="utf-8")
    refuse_to_resolve(monkeypatch, refused, error=resolve_fault)

    provision_worktree(wt, [], repo, seed_files=["plugins"])

    assert not (wt / "plugins" / "a-refused.json").exists()
    assert (wt / "plugins" / "z-healthy.json").read_text(encoding="utf-8") == "HEALTHY\n"


@pytest.mark.skipif(os.name == "nt", reason="invalid POSIX path spellings")
@pytest.mark.parametrize(
    "invalid_component",
    [pytest.param("bad\0", id="nul"), pytest.param("bad\ud800", id="lone-surrogate")],
)
def test_provision_worktree_malformed_glob_keeps_later_healthy_pattern(tmp_path, invalid_component):
    """Pattern-enumeration faults stay scoped to their configured pattern."""
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    healthy = repo / "plugins" / "healthy.json"
    healthy.parent.mkdir(parents=True)
    healthy.write_text("HEALTHY\n", encoding="utf-8")

    provision_worktree(
        wt,
        [],
        repo,
        seed_globs=[f"{invalid_component}/*", "plugins/*.json"],
    )

    assert (wt / "plugins" / "healthy.json").read_text(encoding="utf-8") == "HEALTHY\n"


@pytest.mark.parametrize("resolve_fault", NUL_PATH_RESOLVE_FAULTS)
def test_provision_worktree_refuses_hook_config_but_keeps_unrelated_seed(
    tmp_path, monkeypatch, resolve_fault
):
    """Hook destination uncertainty cannot suppress unrelated provisioning."""
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir()
    (repo / "healthy.json").write_text("HEALTHY\n", encoding="utf-8")
    profile = get_profile("claude")
    config_path = wt / profile.hooks.config_path
    refuse_to_resolve(monkeypatch, config_path, error=resolve_fault)

    provision_worktree(wt, [profile], repo, seed_files=["healthy.json"])

    assert (wt / "healthy.json").read_text(encoding="utf-8") == "HEALTHY\n"
    assert not config_path.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_seed_files_refuses_a_dangling_destination_leaf_without_excluding_it(tmp_path, monkeypatch):
    import bmad_loop.worktree_flow as worktree_flow

    repo, wt = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir()
    wt.mkdir()
    (repo / ".mcp.json").write_text("FROM_REPO", encoding="utf-8")
    stray = wt / "stray.json"
    (wt / ".mcp.json").symlink_to(stray)
    patterns = []
    monkeypatch.setattr(
        worktree_flow,
        "_worktree_local_exclude",
        lambda _worktree, entries: patterns.extend(entries),
    )
    monkeypatch.setattr(
        worktree_flow,
        "_copy_traversable",
        lambda *_args, **_kwargs: pytest.fail("seed copied through a dangling link"),
    )

    skipped = provision_worktree(wt, [], repo, seed_files=[".mcp.json"])

    assert skipped == []
    assert not stray.exists()
    assert "/.mcp.json" not in patterns


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_seed_files_refuses_a_dangling_destination_parent_without_excluding_it(
    tmp_path, monkeypatch
):
    import bmad_loop.worktree_flow as worktree_flow

    repo, wt = tmp_path / "repo", tmp_path / "wt"
    source = repo / "vendor" / "config.json"
    source.parent.mkdir(parents=True)
    source.write_text("FROM_REPO", encoding="utf-8")
    wt.mkdir()
    stray = wt / "stray-parent"
    (wt / "vendor").symlink_to(stray, target_is_directory=True)
    patterns = []
    monkeypatch.setattr(
        worktree_flow,
        "_worktree_local_exclude",
        lambda _worktree, entries: patterns.extend(entries),
    )
    monkeypatch.setattr(
        worktree_flow,
        "_copy_traversable",
        lambda *_args, **_kwargs: pytest.fail("seed copied through a dangling parent"),
    )

    skipped = provision_worktree(wt, [], repo, seed_files=["vendor/config.json"])

    assert skipped == []
    assert not stray.exists()
    assert "/vendor/config.json" not in patterns


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_seed_globs_refuses_a_dangling_destination_leaf_without_excluding_it(tmp_path, monkeypatch):
    import bmad_loop.worktree_flow as worktree_flow

    repo, wt = tmp_path / "repo", tmp_path / "wt"
    source = repo / "plugins" / "config.json"
    source.parent.mkdir(parents=True)
    source.write_text("FROM_REPO", encoding="utf-8")
    (wt / "plugins").mkdir(parents=True)
    stray = wt / "stray.json"
    (wt / "plugins" / "config.json").symlink_to(stray)
    patterns = []
    monkeypatch.setattr(
        worktree_flow,
        "_worktree_local_exclude",
        lambda _worktree, entries: patterns.extend(entries),
    )
    monkeypatch.setattr(
        worktree_flow,
        "_copy_traversable",
        lambda *_args, **_kwargs: pytest.fail("glob copied through a dangling link"),
    )

    provision_worktree(wt, [], repo, seed_globs=["plugins/*.json"])

    assert not stray.exists()
    assert "/plugins/config.json" not in patterns


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_seed_files_keeps_a_live_symlink_as_an_existing_noop(tmp_path):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir()
    wt.mkdir()
    (repo / ".mcp.json").write_text("FROM_REPO", encoding="utf-8")
    live = wt / "live.json"
    live.write_text("IN_WORKTREE", encoding="utf-8")
    (wt / ".mcp.json").symlink_to(live)

    skipped = provision_worktree(wt, [], repo, seed_files=[".mcp.json"])

    assert skipped == [".mcp.json"]
    assert live.read_text() == "IN_WORKTREE"


@pytest.mark.parametrize("seed_kind", ["files", "globs"])
def test_failed_explicit_copy_never_enters_exclude_bookkeeping(tmp_path, monkeypatch, seed_kind):
    import bmad_loop.worktree_flow as worktree_flow

    repo, wt = tmp_path / "repo", tmp_path / "wt"
    source = repo / "plugins" / "config.json"
    source.parent.mkdir(parents=True)
    source.write_text("FROM_REPO", encoding="utf-8")
    patterns = []
    monkeypatch.setattr(
        worktree_flow,
        "_worktree_local_exclude",
        lambda _worktree, entries: patterns.extend(entries),
    )
    monkeypatch.setattr(worktree_flow, "_copy_traversable", lambda *_args, **_kwargs: False)

    if seed_kind == "files":
        provision_worktree(wt, [], repo, seed_files=["plugins/config.json"])
    else:
        provision_worktree(wt, [], repo, seed_globs=["plugins/*.json"])

    assert "/plugins/config.json" not in patterns
    assert not (wt / "plugins" / "config.json").exists()


def test_provision_worktree_seed_then_hook_merge_preserves_settings(tmp_path):
    """A seeded settings file that is also the hook config_path keeps its real
    content (seeded first), then gets the Stop hook merged in — not recreated empty."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    repo.mkdir()
    claude = get_profile("claude")
    cfg = repo / claude.hooks.config_path  # .claude/settings.json
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"permissions": {"allow": ["Bash(ls)"]}}), encoding="utf-8")

    provision_worktree(wt, [claude], repo, seed_files=[claude.hooks.config_path])

    seeded = json.loads((wt / claude.hooks.config_path).read_text())
    assert seeded["permissions"] == {"allow": ["Bash(ls)"]}  # real content survived
    assert "Stop" in seeded["hooks"]  # signal hook merged in on top


def test_provision_worktree_seed_shielded_in_local_exclude(project, tmp_path):
    """Seeded configs are added to the worktree's private git exclude so a project
    that doesn't gitignore them won't have the unit's `git add -A` stage them —
    without a line reaching the repo-wide exclude the main checkout shares (#384)."""
    repo = project.project
    (repo / ".mcp.json").write_text("{}", encoding="utf-8")
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    shared = repo / ".git" / "info" / "exclude"
    before = shared.read_bytes()

    provision_worktree(wt, [get_profile("claude")], repo, seed_files=[".mcp.json"])

    assert (wt / ".mcp.json").is_file()
    exclude = _wt_private_exclude(wt).read_text(encoding="utf-8")
    assert "/.mcp.json" in exclude.splitlines()
    assert shared.read_bytes() == before


def test_provision_worktree_partial_seed_dir_shielded_in_local_exclude(project, tmp_path):
    """A directory entry that only PARTIALLY seeds (its destination already existed)
    still gets its exclude pattern written — otherwise the children just seeded would
    be staged by the unit's `git add -A`."""
    repo = project.project
    (repo / "cfg").mkdir(exist_ok=True)
    (repo / "cfg" / "tracked.yaml").write_text("FROM_REPO", encoding="utf-8")
    (repo / "cfg" / "ignored.yaml").write_text("SEED ME", encoding="utf-8")
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    # what the checkout lays down: the tracked child, so the seed dir already exists
    (wt / "cfg").mkdir(parents=True)
    (wt / "cfg" / "tracked.yaml").write_text("FROM_REPO", encoding="utf-8")

    shared = repo / ".git" / "info" / "exclude"
    before = shared.read_bytes()

    provision_worktree(wt, [get_profile("claude")], repo, seed_files=["cfg"])

    assert (wt / "cfg" / "ignored.yaml").read_text() == "SEED ME"
    exclude = _wt_private_exclude(wt).read_text(encoding="utf-8")
    assert "/cfg" in exclude.splitlines()
    assert shared.read_bytes() == before


# ------------------------------------------- the shield is scoped to the worktree (issue #384)
#
# Real linked worktrees throughout (`verify.worktree_add` on the `project` fixture),
# never a stand-in: every property under test is git's, not the filesystem's — which
# exclude file git reads, which config scope wins, what `git worktree remove` deletes.
# A mocked git would assert the test author's model of those instead of git's answer.


def test_shield_never_touches_main_checkout(project, tmp_path):
    """THE #384 regression: after a worktree is provisioned, a NEW file under a
    TRACKED tool dir must still be staged by `git add -A` in the main checkout.

    The reported harm exactly. `.claude/skills` is a directory projects legitimately
    track, the shield names it, and the repo-wide `.git/info/exclude` the helper
    used to append to is shared with the operator's own checkout, permanent, and
    unversioned. Their next `git add -A` then captured only diffs to files git
    already tracked, while every newly created sibling silently vanished — 51 files
    and three whole skills across two upgrade commits in the reporter's repo, with
    nothing in either diff able to reveal why.

    Both assertions are needed. Git's own answer (the file stages) is the harm; the
    shared file's BYTES are the mechanism, and pin that nothing was appended even in
    a form that happens not to match this fixture's paths.

    Ablation: target `common_dir / "info" / "exclude"` again and both fail."""
    repo = project.project
    tracked = repo / ".claude" / "skills" / "committed-skill"
    tracked.mkdir(parents=True)
    (tracked / "SKILL.md").write_text("# tracked\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "track the skill tree")
    shared = repo / ".git" / "info" / "exclude"
    before = shared.read_bytes()
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    provision_worktree(wt, [get_profile("claude")], repo)

    # what the operator does next, in their own checkout: add a skill
    fresh = repo / ".claude" / "skills" / "written-after-the-run"
    fresh.mkdir(parents=True)
    (fresh / "SKILL.md").write_text("# new\n", encoding="utf-8")
    git(repo, "add", "-A")
    staged = git(repo, "diff", "--cached", "--name-only").splitlines()
    assert ".claude/skills/written-after-the-run/SKILL.md" in staged
    assert shared.read_bytes() == before


def test_shield_excludes_only_inside_the_worktree(project, tmp_path):
    """The shield still shields: the very path the main checkout must keep seeing
    is invisible to the WORKTREE's `git add -A`.

    Paired with the regression above deliberately. Issue #384 measured that a
    private exclude alone does NOTHING — git reads only `$GIT_COMMON_DIR/info/exclude`
    — so writing the file and skipping the `config --worktree core.excludesFile`
    activation would satisfy that test while quietly committing the tool files here.
    Neither test is meaningful without the other.

    Ablation: drop the activation call and this fails — the provisioned skills and
    settings.json show up staged."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    provision_worktree(wt, [get_profile("claude")], repo)

    assert (wt / ".claude" / "skills" / "bmad-loop-sweep" / "SKILL.md").is_file()
    assert (wt / ".claude" / "settings.json").is_file()
    git(wt, "add", "-A")
    assert git(wt, "diff", "--cached", "--name-only") == ""


@pytest.mark.skipif(sys.platform == "win32", reason="a trailing space is not a legal Windows path")
def test_shield_escapes_trailing_space_seed(project, tmp_path):
    """#476: a seed rel ending in a SPACE renders as a pattern naming another path.
    Git drops a pattern's unescaped trailing whitespace, so `/kept ` shields `kept/`
    and leaves the seeded `kept /` fully stageable — the orchestrator's own config
    rides into the story commit, which is the one harm the shield exists to prevent
    (#384). Escaped per gitignore(5), `/kept\\ ` keeps the space and names the real
    directory. Measured identical on git 2.20.4 (the shield's floor) and 2.55.0.

    Ablation: render `sorted(patterns)` again in `worktree_flow.provision_worktree`,
    dropping the `_escape_exclude_pattern` call, and the staged-files assertion
    reddens — `kept /conf.json` leaks into the index."""
    repo = project.project
    claude = get_profile("claude")
    seed = "kept "
    (repo / seed).mkdir()
    (repo / seed / "conf.json").write_text("{}\n", encoding="utf-8")
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    provision_worktree(wt, [claude], repo, seed_files=[seed])

    # the seed landed, so there is something for the shield to be wrong about
    assert (wt / seed / "conf.json").is_file()
    git(wt, "add", "-A")
    staged = git(wt, "diff", "--cached", "--name-only").splitlines()

    assert not [p for p in staged if p.startswith(f"{seed}/")]  # the harm
    exclude = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert "/kept\\ " in exclude  # the mechanism


def test_shield_escapes_wildmatch_class_seed(project, tmp_path):
    """#476 on the wildmatch axis: `[env]` in a seed rel is a CHARACTER CLASS, so the
    rendered `/cfg[env]` matches `cfge`, `cfgn` and `cfgv` and never the literal
    `cfg[env]` it was built from — the seeded directory stays stageable. Reachable
    without exotic config: a `seed_globs` expansion over a tree holding `config/[env].json`
    yields exactly this rel.

    `/cfg\\[env]` names it. `]` needs no escape of its own — it is not special without
    an opening `[`, which the renderer escapes.

    Ablation: render `sorted(patterns)` again in `worktree_flow.provision_worktree`,
    dropping the `_escape_exclude_pattern` call, and the staged-files assertion
    reddens — `cfg[env]/conf.json` leaks into the index."""
    repo = project.project
    claude = get_profile("claude")
    seed = "cfg[env]"
    (repo / seed).mkdir()
    (repo / seed / "conf.json").write_text("{}\n", encoding="utf-8")
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    provision_worktree(wt, [claude], repo, seed_files=[seed])

    assert (wt / seed / "conf.json").is_file()
    git(wt, "add", "-A")
    staged = git(wt, "diff", "--cached", "--name-only").splitlines()

    assert not [p for p in staged if p.startswith(f"{seed}/")]  # the harm
    exclude = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert "/cfg\\[env]" in exclude  # the mechanism


def test_shield_escaped_class_does_not_hide_neighbour(project, tmp_path):
    """The OTHER direction of the same defect (#401, consolidated into #476): a broken
    pattern does not merely fail to shield ours, it silently hides someone else's. The
    unescaped `/foo[1].json` matches `foo1.json` — a file that is not the
    orchestrator's to hide — so the unit's own `git add -A` skipped it and the story
    commit went out incomplete, with nothing in the diff able to say why.

    Both assertions are needed and they are the pairing that matters: shielding ours
    must not cost theirs. A renderer that simply stopped emitting the pattern would
    satisfy the neighbour row while leaking the seeded file.

    Ablation: render `sorted(patterns)` again in `worktree_flow.provision_worktree`,
    dropping the `_escape_exclude_pattern` call, and the neighbour assertion reddens —
    the class hides `foo1.json`, which never reaches the index."""
    repo = project.project
    claude = get_profile("claude")
    (repo / "foo[1].json").write_text("{}\n", encoding="utf-8")
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    provision_worktree(wt, [claude], repo, seed_files=["foo[1].json"])

    # The neighbour is written into the WORKTREE, not the repo: a linked checkout
    # materializes only tracked paths, and the file this stands for is one the unit
    # creates during its own session and means to commit.
    (wt / "foo1.json").write_text("{}\n", encoding="utf-8")
    git(wt, "add", "-A")
    staged = git(wt, "diff", "--cached", "--name-only").splitlines()

    assert "foo1.json" in staged  # not ours to hide
    assert "foo[1].json" not in staged  # ours, and still shielded
    exclude = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert "/foo\\[1].json" in exclude


def test_shield_ordinary_patterns_render_byte_identical(project, tmp_path):
    """Escaping (#476) is a no-op on every path the shield has ever written: an
    ordinary rel carries no wildmatch special and no trailing space, so its line is
    byte-identical to the pre-escape spelling. Pinned because the escape runs over
    EVERY pattern — a renderer that also quoted `.`, `/` or `-` would silently stop
    shielding the tool dirs the whole mechanism exists for.

    Compared against the file's tail rather than by containment: the writer is
    append-only and sorts what it adds, so the shield's own lines are exactly the last
    three. Still exact after #484 — substitution replaces a tracked tool directory's
    pattern with per-file ones, and this fixture's tree is UNTRACKED, so the count is
    unchanged.

    INVERSE ablation: deleting the escape cannot redden this — that is the property.
    Add `"."` to `_escape_exclude_pattern`'s specials tuple instead and all three lines
    move to their `/\\.claude...` spellings, reddening here while every HARM row above
    stays green: `\\.` still matches a literal dot, so the over-escaped shield goes on
    shielding. This test remains the only one whose SUBJECT is the over-reach, but it
    is no longer the only witness — since #484 the substituted per-file patterns are
    compared by raw spelling too, so the same mutation reddens most of the tracked-tree
    tests as collateral."""
    repo = project.project
    claude = get_profile("claude")
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    provision_worktree(wt, [claude], repo)

    lines = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert lines[-3:] == sorted(
        [f"/{claude.hooks.config_path}", f"/{claude.skill_tree}", f"/{RENDER_DIR_REL}/"]
    )
    assert not [ln for ln in lines[-3:] if "\\" in ln]


@pytest.mark.parametrize("channel", ["GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"])
def test_shield_degrades_when_a_command_scope_excludesfile_outranks_it(
    project, tmp_path, monkeypatch, channel
):
    """A successful `git config --worktree core.excludesFile` proves the value was
    WRITTEN, not that git READS it. `command` scope outranks `worktree`, and it is fed
    by the environment the orchestrator was launched with, so an operator carrying an
    ambient `core.excludesFile` got a shield that reported success and never applied:
    the provisioned tool files stayed stageable, with no reason to journal.

    A pattern PRESENT in the file is not EFFECTIVE; this is that gap one level up —
    WRITTEN is not EFFECTIVE.

    PARAMETRIZED BECAUSE THE ENUMERATION FIX WOULD PASS ONE AND FAIL THE OTHER, which is
    the whole argument for verifying the post-condition instead of detecting the
    override's origin. Both arms run unconditionally: `GIT_CONFIG_COUNT` arrived in git
    2.31, below `verify.GIT_FLOOR`, so on every supported git both channels exist and
    both defeat a shield that only checked its own write succeeded.

    The table is a HISTORICAL measurement — the evidence for that argument, not a claim
    about the supported range, since 2.20.4 now sits far below the floor:

                                        git 2.20.4        git 2.55.0
        GIT_CONFIG_COUNT/KEY_n/VALUE_n  inert (2.31)      shield defeated
        GIT_CONFIG_PARAMETERS 'k=v'     shield defeated   shield defeated
        GIT_CONFIG_PARAMETERS 'k'='v'   fatal: bogus      shield defeated
        what `git -c` itself emits      'k=v'             'k'='v'

    Read across it: WHICH channels exist, and the encoding each one carries, both moved
    under git's feet — and a `git -c` on a session's own command line is a third that
    never appears in our environment at all. An enumeration would have had to track
    every one of those moves. The fix names none of them.

    Since #692 the shield asks with `--show-scope`, and git answers the SAME token —
    `command` — for both channels in the table and for the `git -c` that never reaches
    our environment, so the reason below is git's own attribution rather than this
    suite's inference. That is what the assertion keys on, and it is why the parametrize
    still buys something: one token covering both arms is a claim about git, so both
    arms are still run against it rather than one being taken as proof of the other.

    `'k=v'` is the encoding used below because it is honored at both ends of that table,
    so this case pins the same behavior it pinned before the floor moved.

    The reason string is the discriminator here, and deliberately so: `git status` shows
    the tool file with the bug AND with the fix; what changes is whether the operator is
    told. Non-vacuity is pinned separately, by asserting the override really is in force
    before trusting the degrade.

    The sibling that keeps this from being a blanket refusal already exists:
    `test_shield_seeds_users_excludesfile` sets `core.excludesFile` at LOCAL scope and
    asserts the shield still activates. Only a scope ABOVE worktree may degrade.

    Ablation: drop the `_shield_verify_activation` call and both cases fail on
    `reason is not None` — the shield reports success while `git status` in the worktree
    still shows `probe-384`."""
    repo = project.project
    if channel == "GIT_CONFIG_PARAMETERS" and sys.platform == "win32":
        # POSIX-only: the pre-2.31 encoding is sq-quoted, so a Windows path's
        # backslashes would be exercising git's own quoting rules rather than this
        # funnel. The GIT_CONFIG_COUNT case covers Windows, and needs no quoting.
        pytest.skip("POSIX-only: sq-quoted encoding vs. backslash paths is not what this pins")
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    operator = tmp_path / "operator-ignores"
    operator.write_text("/something-else\n", encoding="utf-8")

    with monkeypatch.context() as env:
        if channel == "GIT_CONFIG_COUNT":
            env.setenv("GIT_CONFIG_COUNT", "1")
            env.setenv("GIT_CONFIG_KEY_0", "core.excludesFile")
            env.setenv("GIT_CONFIG_VALUE_0", str(operator))
        else:
            env.setenv("GIT_CONFIG_PARAMETERS", f"'core.excludesFile={operator}'")

        reason = _worktree_local_exclude(wt, ["/probe-384"])

        # Non-vacuity, inside the same environment: git really does resolve the
        # operator's file rather than ours. Without this the test would also pass on a
        # git where the channel is inert, for entirely the wrong reason.
        assert git(wt, "config", "--type=path", "--get", "core.excludesFile") == str(operator)

    assert reason is not None
    assert "command-scope override" in reason
    # The reason renders the path with `!r`, deliberately — a legal POSIX path can
    # carry edge whitespace or control bytes, and only the repr discloses them. So
    # compare against the REPR, not the raw string: on Windows `repr()` doubles every
    # backslash, and `str(operator) in reason` fails there while the shield is behaving
    # perfectly. Windows CI was the oracle for this, as it keeps being for this shield.
    assert repr(str(operator))[1:-1] in reason
    # and the shield really is skipped rather than half-applied
    (wt / "probe-384").write_text("noise\n", encoding="utf-8")
    assert "probe-384" in git(wt, "status", "--porcelain", "-uall")


def test_shield_outranked_degrade_leaves_no_permanent_repo_format_change(
    project, tmp_path, monkeypatch
):
    """The outranked degrade is the first one reachable AFTER a write that SUCCEEDED,
    so the rollback runs in a repo state none of its other tests produce: the
    worktree-scoped `core.excludesFile` is really there in `config.worktree`.

    Two claims, and they are separate: the permanent flag must be gone, and the key the
    activation did land must be harmless. Unsetting `extensions.worktreeConfig` makes git
    stop reading `config.worktree` at all, so the leftover key is inert and needs no
    second `--unset`. That is why this arm has one rollback rather than two; a second
    write would be a second failure shape and a second rollback site, which is the
    enumeration this block exists to avoid.

    Ablation: drop the `needs_enable` rollback and the first assertion fails —
    `worktreeConfig` survives a degrade that shielded nothing."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    shared = repo / ".git" / "config"
    assert "worktreeConfig" not in shared.read_text(encoding="utf-8")
    operator = tmp_path / "operator-ignores"
    operator.write_text("/something-else\n", encoding="utf-8")

    with monkeypatch.context() as env:
        env.setenv("GIT_CONFIG_COUNT", "1")
        env.setenv("GIT_CONFIG_KEY_0", "core.excludesFile")
        env.setenv("GIT_CONFIG_VALUE_0", str(operator))
        reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None
    assert "worktreeConfig" not in shared.read_text(encoding="utf-8")
    # the rollback is silent when it works: the operator is told the shield did not
    # apply, not handed a second fault that never happened
    assert "could NOT be rolled back" not in reason
    # And with the extension off, the key the activation DID land is inert: git stops
    # reading `config.worktree` entirely, so the read comes back UNSET (rc 1) even
    # though the value is still sitting in that file. Spawned directly rather than
    # through the `git` helper, whose `check=True` turns git's own "no such key" into
    # an error — the rc IS the assertion here.
    wt_config = Path(git(wt, "rev-parse", "--absolute-git-dir")) / "config.worktree"
    assert "excludesFile" in wt_config.read_text(
        encoding="utf-8"
    ), "the activation's key should still be on disk — this pins INERT, not removed"
    left_behind = subprocess.run(
        ["git", "-C", str(wt), "config", "--type=path", "--get", "core.excludesFile"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert left_behind.returncode == 1 and left_behind.stdout == ""


@pytest.mark.parametrize("fault", [verify.GitError, verify.GitSpawnError])
def test_shield_degrades_when_git_will_not_confirm_the_activation(
    project, tmp_path, monkeypatch, fault
):
    """The verification is itself a chokepoint call, so it inherits both of
    `git_bytes`' failure shapes. Neither may be read as "the shield is fine": not
    knowing whether the written key is the one git resolves has exactly the standing of
    knowing it is not.

    THE FAKE TELLS THE TWO READS APART BY STATE, not by argv, and deliberately keeps
    doing so. The two used to be byte-identical in argv — real git distinguished them
    only by what had been written in between — and a fake keyed on the arguments alone
    would have faulted the SEED instead, passing while testing a completely different
    arm. Since #692 the verification carries `--show-scope` and the seed read must not,
    so argv WOULD now separate them; keying on state anyway is what keeps this test
    honest if that ever stops being true, and it means this test asserts nothing about
    the flag's presence. That is pinned separately, by
    `test_shield_degrades_when_a_lower_scope_answers_after_the_write`.

    Parametrized over both classes because `GitSpawnError` is a subclass, so a
    `GitError`-only test would keep passing against a handler narrowed to the parent.

    Ablation: move the verification call out of the `try` and both cases fail — the
    fault reaches the tail, which returns a reason but cannot roll the flag back."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    real = install_mod.git_bytes
    activated = []

    def fault_after_activation(worktree, *args):
        if args[:2] == ("config", "--worktree"):
            activated.append(args)
            return real(worktree, *args)
        if activated and "--get" in args and "core.excludesFile" in args:
            raise fault("git did not answer")
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", fault_after_activation)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert activated, "the fake never saw the activation — it faulted the seed read instead"
    assert reason is not None and "did not answer" in reason
    # the permanent format change does not outlive a shield that never confirmed
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")


def test_shield_degrades_when_the_activation_read_back_is_unreadable(
    project, tmp_path, monkeypatch
):
    """The rc half of the same call. Any non-zero rc here is a fault rather than an
    ABSENT answer, and the difference from `_shield_inherited_excludes` is the point:
    that helper reads a key the operator may simply never have set, so rc 1 is real
    news. This one asks about a key we have just written, where "there is no such key"
    is not good news about it.

    The taxonomies must not be unified, and this test is what makes that concrete —
    routing rc 1 here through the seed's ABSENT branch would report a working shield.

    Ablation: treat any rc as an answer. THE DELETION DOES NOT FALL THROUGH TO SUCCESS,
    which is why the assertions below are on the wording rather than on
    `reason is not None` — measured, not predicted, and RE-measured after #692 moved
    where that deletion lands. An unread stdout is `b""`, which carries no seam NUL, so
    it is the missing-separator branch that catches it now: the shield still degrades and
    still returns a reason, but the reason reads `git answered the activation check
    without naming a scope (b'')` — blaming an unparseable answer for what was actually a
    refused call. Before #692 the same deletion fell one arm further down, into the
    mismatch branch, blaming another scope and naming `''` as what git reads. The arm
    moved; the conclusion did not. Either way the reason is WRONG about the fault, and
    either way a reason-is-not-None assertion would pass against the bug."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    real = install_mod.git_bytes
    activated = []

    def refuse_after_activation(worktree, *args):
        if args[:2] == ("config", "--worktree"):
            activated.append(args)
            return real(worktree, *args)
        if activated and "--get" in args and "core.excludesFile" in args:
            return subprocess.CompletedProcess(
                args=["git", *args],
                returncode=128,
                stdout=b"",
                stderr=b"fatal: bad config line 1\n",
            )
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", refuse_after_activation)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert activated, "the fake never saw the activation — it refused the seed read instead"
    assert reason is not None
    assert "would not confirm which excludes file now applies" in reason
    assert "bad config line 1" in reason


def test_shield_degrades_when_a_lower_scope_answers_after_the_write(project, tmp_path, monkeypatch):
    """A scope BELOW `worktree` answering the verification is the pathology the
    `--show-scope` adoption made legible (#692): the worktree-scoped write reported rc 0
    and git still resolves the key from `local`, so the write is not outranked — it is
    not in force AT ALL. That is a different repair from an ambient override (the
    operator's `extensions.worktreeConfig` never took effect, or the write landed in a
    config git is not reading) and the reason has to say so, because the two send an
    operator to opposite places.

    Before the scope was answered this arm and the command-scope arm shared one
    message — "another configuration scope outranks it" — which is precisely the wrong
    thing to tell someone whose worktree config is inert: it sends them hunting an
    ambient override that does not exist.

    This is also where the flag itself is pinned. The verification's argv is captured
    and asserted to carry `--show-scope`, and this is the ONE test that does that: the
    fault-injection tests above key on STATE deliberately (their own docstrings say
    why), so none of them would notice the flag being dropped, and every wording
    assertion in this family would keep passing against a probe that never asked for the
    scope — the fake supplies the scope-prefixed answer regardless.

    Ablation: fold this arm into the command arm's message and this fails on the
    wording."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    real = install_mod.git_bytes
    activated = []
    verified = []

    def lower_scope_after_activation(worktree, *args):
        if args[:2] == ("config", "--worktree"):
            activated.append(args)
            return real(worktree, *args)
        if activated and "--get" in args and "core.excludesFile" in args:
            verified.append(args)
            return subprocess.CompletedProcess(
                args=["git", *args],
                returncode=0,
                stdout=b"local\0/somewhere/else\0",
                stderr=b"",
            )
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", lower_scope_after_activation)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert activated, "the fake never saw the activation — it answered the seed read instead"
    assert reason is not None
    assert "not in force at all" in reason
    # the token git supplied, in the slot the message interpolates it into — not merely
    # the substring "local", which a temp path could supply on its own
    assert "from local scope" in reason
    # repr, not the raw string, for the reason the command-scope test above records
    assert repr("/somewhere/else")[1:-1] in reason
    # THE flag pin for this family: the probe really asked git to name the scope
    assert verified and "--show-scope" in verified[0]
    # the permanent format change does not outlive a shield that never activated
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")


def test_shield_degrades_when_worktree_scope_answers_a_different_value(
    project, tmp_path, monkeypatch
):
    """`worktree` scope answering a value that is not the one just written to
    `worktree` scope. Nothing outranks anything here — the scope we wrote is the scope
    that answered, and it answered something else — so both of the other mismatch
    messages would be lies, and the reason says only what was measured: git reads a
    different value from the same scope.

    Unreachable through any operator configuration, which is why it is faked rather
    than staged: it takes a concurrent writer, a config git parses differently from the
    one it wrote, or a bug in this helper's own path computation. Kept as a live branch
    rather than folded into the fallthrough because it is the one mismatch that
    indicts THIS code rather than the environment, and an operator reading
    "another scope outranks it" would go looking outward for a fault that is inward.

    Ablation (measured): delete this arm and it falls through to the unknown-scope one,
    which then reports `a scope this code does not know, 'worktree'` — this code
    disowning the very scope it just wrote to."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    real = install_mod.git_bytes
    activated = []

    def worktree_scope_after_activation(worktree, *args):
        if args[:2] == ("config", "--worktree"):
            activated.append(args)
            return real(worktree, *args)
        if activated and "--get" in args and "core.excludesFile" in args:
            return subprocess.CompletedProcess(
                args=["git", *args],
                returncode=0,
                stdout=b"worktree\0/not/what/we/wrote\0",
                stderr=b"",
            )
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", worktree_scope_after_activation)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert activated, "the fake never saw the activation — it answered the seed read instead"
    assert reason is not None
    assert "worktree scope answers a different value" in reason
    assert repr("/not/what/we/wrote")[1:-1] in reason
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")


def test_shield_degrades_on_a_scope_token_it_does_not_know(project, tmp_path, monkeypatch):
    """A scope token this code has no arm for. git documents five, and the adoption
    hard-codes all five — so a sixth is either a git that grew one or an answer this
    code has misread, and in both cases the honest reason is that the token is unknown,
    quoted verbatim for whoever reads the journal.

    This is a MESSAGE gate, not a DECISION gate, and the distinction is the point: the
    value mismatched, so the shield degrades on the mismatch regardless of what the
    token says. An unrecognized scope can never be the reason a shield activates, which
    is what keeps a future git from widening this helper's proceed surface by adding a
    scope name. The unknown-token arm only decides what the operator is told.

    Ablation: reword the fallthrough to reuse the command arm's text and both
    assertions fail — the journal would blame an ambient override for a token git
    invented."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    real = install_mod.git_bytes
    activated = []

    def unknown_scope_after_activation(worktree, *args):
        if args[:2] == ("config", "--worktree"):
            activated.append(args)
            return real(worktree, *args)
        if activated and "--get" in args and "core.excludesFile" in args:
            return subprocess.CompletedProcess(
                args=["git", *args],
                returncode=0,
                stdout=b"futurescope\0/x\0",
                stderr=b"",
            )
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", unknown_scope_after_activation)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert activated, "the fake never saw the activation — it answered the seed read instead"
    assert reason is not None
    assert "a scope this code does not know" in reason
    assert "'futurescope'" in reason
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")


def test_shield_degrades_when_the_scope_answer_is_unparseable(project, tmp_path, monkeypatch):
    """rc 0 with no seam NUL. `-z --show-scope` emits `scope NUL value NUL` — measured
    at git 2.34.1 and 2.55.0, both ends of the supported range — so an rc-0 answer
    carrying no NUL at all is not an answer in the shape this code parses, and the only
    safe reading of it is that which excludes file applies is unconfirmed.

    THE BRANCH IS THE WHOLE TEST, because without it the parse does not fail loudly —
    it fails QUIETLY and confidently. `partition` on a missing separator returns the
    entire answer as the head, so the garbage becomes the scope token and the value
    becomes empty; the empty value mismatches the written path, and the unknown-scope
    arm then names the garbage as the scope that outranks us. That is a degrade either
    way, so the decision is safe — but the reason is fabricated from a string git never
    meant as a scope. Fail-closed AND honest is the bar here, not fail-closed alone.

    Ablation (measured): drop the missing-separator branch and this fails on
    `without naming a scope` — the reason becomes the unknown-scope one, blaming a
    scope named `'garbage-with-no-nul'`."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    real = install_mod.git_bytes
    activated = []

    def unparseable_after_activation(worktree, *args):
        if args[:2] == ("config", "--worktree"):
            activated.append(args)
            return real(worktree, *args)
        if activated and "--get" in args and "core.excludesFile" in args:
            return subprocess.CompletedProcess(
                args=["git", *args],
                returncode=0,
                stdout=b"garbage-with-no-nul",
                stderr=b"",
            )
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", unparseable_after_activation)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert activated, "the fake never saw the activation — it answered the seed read instead"
    assert reason is not None
    assert "without naming a scope" in reason
    # the raw answer is disclosed, repr'd as bytes: whoever reads the journal needs the
    # thing git actually said, not this code's paraphrase of it
    assert repr(b"garbage-with-no-nul") in reason
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")


def test_shield_accepts_a_command_scope_value_matching_its_own_write(
    project, tmp_path, monkeypatch
):
    """The DECISION pin for #692: a byte-identical value activates the shield whatever
    scope supplied it — including `command`, the scope every other test in this family
    treats as the villain.

    The post-condition this helper verifies is "git reads the file we wrote", and that
    holds here: the ambient override names the shield's OWN private exclude, so the
    patterns apply and the tool files are shielded. Refusing it for its PROVENANCE
    would widen the degrade surface over a shield that demonstrably works, and the
    natural shape of a scope-aware rewrite — `if scope != b"worktree": degrade` — does
    exactly that. This test is what a future refactor hits.

    Real git and a real environment channel rather than a fake, because the claim is
    about what git resolves, and a fake that returns `command` plus the right path
    would pin this code's arithmetic instead of git's precedence. `GIT_CONFIG_COUNT`
    is the channel (it needs no quoting, so this runs on Windows too, unlike the
    `GIT_CONFIG_PARAMETERS` arm above).

    The private exclude's path is computed BEFORE the shield runs, because it is what
    the override has to name — the shield writes and then re-reads it, so a path
    composed after the fact would be reading the answer off the code under test.

    NOTE, not a fault: the SEED read sees the override value too, since the override
    points at the private exclude and the seed read runs before that file exists. It
    therefore inherits nothing — which is correct, there being nothing yet to inherit —
    and is why this test asserts the shield APPLIES rather than asserting on seeded
    content.

    Ablation: degrade whenever the answering scope is not `worktree` and this fails on
    `reason is None` — a byte-identical answer refused for where it came from."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    private = _wt_private_exclude(wt)

    with monkeypatch.context() as env:
        env.setenv("GIT_CONFIG_COUNT", "1")
        env.setenv("GIT_CONFIG_KEY_0", "core.excludesFile")
        env.setenv("GIT_CONFIG_VALUE_0", str(private))

        # Non-vacuity, inside the same environment and BEFORE the shield runs: the
        # override really is in force and really is `command` scope. Without this the
        # test would also pass on a git where the channel is inert — which is the exact
        # failure mode that would make a proceed assertion meaningless.
        assert (
            git(wt, "config", "--show-scope", "--type=path", "--get", "core.excludesFile")
            == f"command\t{private}"
        )

        reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is None
    # and the shield is really in force, not merely un-refused
    (wt / "probe-384").write_text("noise\n", encoding="utf-8")
    assert "probe-384" not in git(wt, "status", "--porcelain", "-uall")


def test_shield_dies_with_the_worktree(project, tmp_path):
    """Lifetime, the other half of #384: `git worktree remove` deletes the whole
    per-worktree gitdir, taking the private exclude AND the `config.worktree` that
    points at it. The shield expires exactly when the thing it shields does.

    That is why this fix needs no remover. The old design had none either, and that
    was the bug: `gc_run_worktrees` reclaimed the worktree and left the patterns in
    the shared exclude forever — surviving `isolation` going back to `"none"`, and
    the run, and the release.

    Ablation is git's own behavior, so the inverse is the check that matters: a
    shield written to the shared exclude survives this removal by construction, and
    this test would fail against it."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    provision_worktree(wt, [get_profile("claude")], repo)

    private = _wt_private_exclude(wt)
    assert private.is_file()  # it really was there to be lost
    gitdir = private.parent.parent

    verify.worktree_remove(repo, wt, force=True)

    assert not private.exists()
    assert not gitdir.exists()  # the whole .git/worktrees/<id>, config.worktree too


def test_shield_refuses_to_enable_extension_over_core_worktree(project, tmp_path):
    """`core.worktree` in the shared config is one of the two shapes git's own docs
    (git-worktree(1), CONFIGURATION FILE) say must be moved into the main worktree's
    `config.worktree` BEFORE `extensions.worktreeConfig` is enabled: enabling drops
    the exception that confines those keys to the main worktree, so they would start
    applying to every worktree.

    Rearranging an operator's repo layout is not something an installer may do
    behind their back, so the shield degrades and the run continues unshielded.
    Enabling anyway is the loud failure this refuses to risk.

    Ablation: delete the `core.worktree` branch in `_shield_enable_worktree_config`
    and this fails — `worktreeConfig` appears in the shared config."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    git(repo, "config", "core.worktree", str(repo))
    shared_exclude = repo / ".git" / "info" / "exclude"
    before = shared_exclude.read_bytes()

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None and "core.worktree" in reason
    # read as TEXT, not via `git config --get`: conftest's git() is check=True and
    # an unset key exits 1, which would error the test rather than assert it.
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    assert not _wt_private_exclude(wt).exists()
    assert shared_exclude.read_bytes() == before


def test_shield_refuses_to_enable_extension_over_core_bare(project, tmp_path):
    """The second refused shape: `core.bare = true` in the shared config. Same
    reasoning as its `core.worktree` sibling, different key, and it needs its own
    case because only a TRUE value is disqualifying — `core.bare = false` is written
    into every ordinary repo by `git init` and must not block the shield.

    Set after the worktree is mounted, and nothing below asks git about the repo
    itself: a repo declaring itself bare answers most commands with a refusal,
    which is precisely why git wants the key moved.

    Ablation: delete the `core.bare` branch and this fails; narrow the value check
    to "is the key present" and every ordinary repo (`bare = false`) stops being
    shielded, which the sibling tests above catch."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    shared_exclude = repo / ".git" / "info" / "exclude"
    before = shared_exclude.read_bytes()
    git(repo, "config", "core.bare", "true")

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None and "core.bare" in reason
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    assert shared_exclude.read_bytes() == before


def _trap_worktree_config_writes(monkeypatch):
    """Booby-trap every WRITE of `extensions.worktreeConfig`, leaving every read real.

    The refusal arm's whole claim is that nothing is written, and "the key still says
    `off` afterwards" cannot carry that alone: `git config` rewriting a value the file
    already holds leaves it byte-identical, so an enable that fired and was rolled back
    reads exactly like one that never fired.

    Patches BOTH bindings for the reason `_shield_on_git` gives, and guards the argv by
    PREFIX rather than exact token: `"--get" not in args` is an exact-token test, so a
    `--get-all` or `--get-regexp` READ misses it and would be raised on as a write — the
    `_is_unset` trap above, run in the other direction. `--unset` spellings are writes
    here too, which is deliberate: the rollback deleting an operator's line is the very
    thing #396 is about."""
    real = verify.git_bytes

    def no_format_change(worktree, *args, timeout_s=None):
        reads = any(a.startswith("--get") for a in args)
        if args[:1] == ("config",) and "extensions.worktreeConfig" in args and not reads:
            raise AssertionError(f"wrote the flag over an operator's own line: {args}")
        return real(worktree, *args)

    monkeypatch.setattr(verify, "git_bytes", no_format_change)
    monkeypatch.setattr(install_mod, "git_bytes", no_format_change)


def test_shield_refuses_to_enable_over_an_operator_explicit_false(project, tmp_path, monkeypatch):
    """An `extensions.worktreeConfig` the operator explicitly turned OFF is a declaration,
    and the shield stands down rather than overruling it (#396).

    Before this the `--type=bool` probe read `off` as "not `true`" and reported
    `needs_enable=True`: the SUCCESS path then rewrote the operator's line to `true`
    permanently with nothing journaling what it replaced, and a failed activation's
    `--unset-all` deleted the line outright and reported a clean rollback.

    The fixture spells it `off` rather than `false` on purpose. The reason has to quote
    what is really in the file, and `--type=bool` normalizes `off`/`no`/`0`/`FALSE` all to
    `false` (measured rc 0 at 2.34.1 and 2.55.0), so a reason built from the probe's own
    answer would tell the operator about a line they never wrote.

    Ablation: delete the `carried is not None` refusal arm in
    `_shield_enable_worktree_config` and this fails — the enable fires and the trap
    raises."""
    repo = project.project
    shared = repo / ".git" / "config"
    # `--file` rather than a scope, and BEFORE the worktree is mounted: this is the state
    # an operator's repo is already in when provisioning arrives, not one this run made.
    git(repo, "config", "--file", str(shared), "extensions.worktreeConfig", "off")
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    shared_exclude = repo / ".git" / "info" / "exclude"
    before = shared_exclude.read_bytes()
    _trap_worktree_config_writes(monkeypatch)

    reason = _worktree_local_exclude(wt, ["/probe-396"])

    assert reason is not None and "explicitly disabling it" in reason
    assert "'off'" in reason  # the RAW spelling, re-read for the reason
    assert "'false'" not in reason  # non-vacuity: the bool probe's normalization did not win
    assert "worktreeConfig = off" in shared.read_text(encoding="utf-8")
    assert not _wt_private_exclude(wt).exists()
    assert shared_exclude.read_bytes() == before


def test_shield_refusal_preserves_a_doubled_disabled_flag(project, tmp_path, monkeypatch):
    """The doubled-key shape, which is where the rollback did its most visible damage:
    `--unset-all` removes EVERY line, so a repo declaring the flag twice lost both.

    Written by hand rather than through `git config`, which de-duplicates. The two lines
    are both disabled but spelled differently, which pins the measured reading the arm
    rests on: `--type=bool --get` validates the whole file and answers the LAST line, so a
    doubled disabled flag reaches the refusal at rc 0 rather than degrading, and the raw
    read quotes that last spelling — `off`, not the leading `false` (2.34.1 and 2.55.0).

    Ablation: delete the `carried is not None` refusal arm and this fails — the enable
    fires and the trap raises."""
    repo = project.project
    shared = repo / ".git" / "config"
    shared.write_text(
        shared.read_text(encoding="utf-8")
        + "[extensions]\n\tworktreeConfig = false\n\tworktreeConfig = off\n",
        encoding="utf-8",
    )
    assert shared.read_text(encoding="utf-8").count("worktreeConfig") == 2  # non-vacuity
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    before = shared.read_bytes()
    _trap_worktree_config_writes(monkeypatch)

    reason = _worktree_local_exclude(wt, ["/probe-396"])

    assert reason is not None and "explicitly disabling it" in reason
    assert "'off'" in reason  # the LAST line's spelling, which is the one git answers
    assert shared.read_bytes() == before  # byte-identical: neither line was touched
    assert not _wt_private_exclude(wt).exists()


def test_shield_valueless_flag_counts_as_carried_not_refused(project, tmp_path, monkeypatch):
    """A VALUELESS `worktreeConfig` line is not an explicit disable, and the refusal above
    must not swallow it: git reads a key written with no `=` as boolean TRUE (measured rc
    0, `true`, at 2.34.1 and 2.55.0), so the repo already carries the flag and the shield
    proceeds with nothing to write.

    This is the claim the refusal arm rests on, which is why it is pinned rather than
    argued. The arm tests the `--type=bool` probe's NORMALIZED answer instead of the
    stored text precisely because the stored text here is the empty string, which any
    truthiness reading calls false.

    Ablation: make the already-carried test read raw truthiness (drop `--type=bool` and
    test the value) and this fails — the empty stored value reads falsy, the valueless
    line is refused as a disable, and the shield stands down over a repo that carried the
    flag all along."""
    repo = project.project
    shared = repo / ".git" / "config"
    shared.write_text(
        shared.read_text(encoding="utf-8") + "[extensions]\n\tworktreeConfig\n",
        encoding="utf-8",
    )
    # non-vacuity, and this test's own precondition: git must read the hand-written line
    # as boolean true while the RAW read answers rc 0 with nothing at all.
    assert git(repo, "config", "--type=bool", "--get", "extensions.worktreeConfig") == "true"
    assert git(repo, "config", "--get", "extensions.worktreeConfig") == ""
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    _trap_worktree_config_writes(monkeypatch)

    reason = _worktree_local_exclude(wt, ["/probe-396"])

    assert reason is None  # already carried: the shield applied, with nothing to enable
    assert _wt_private_exclude(wt).exists()


def test_shield_refuses_a_repository_shared_between_os_users(project, tmp_path):
    """A repository configured as shared between OS users is not supported (#384), and
    is refused UP FRONT rather than shielded — loudly, and identically for every user.

    The refusal sits ABOVE the shield's lock, which is why the last four assertions matter
    more than the first. A reason string alone cannot distinguish a clean refusal from one
    that left state behind: that is exactly the gap a fault-injection test asserting only
    the reason string leaves open. So this pins that NOTHING was created — no lock file
    for a peer's run to meet, no permanent repo-format change, no private exclude, and the
    repository-wide exclude untouched.

    Set after the worktree is mounted, as the `core.bare` sibling above is: git honors
    the key for files it creates, and nothing here needs it applied during the mount.

    Ablation: delete the `_shield_shared_repository` call in `_worktree_local_exclude`
    and this fails. What the deletion falls through to was checked by RUNNING the
    ablated helper rather than inferred from the first failing assertion, because a
    deleted arm can land on an adjacent guard that also returns a reason: it falls
    through to a clean SUCCESS — `reason is None`, the lock file
    created, `worktreeConfig` written — so every assertion below is load-bearing and
    none of them can pass against the bug."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    shared_exclude = repo / ".git" / "info" / "exclude"
    before = shared_exclude.read_bytes()
    git(repo, "config", "core.sharedRepository", "group")

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    # "shared between OS users" is wording ONLY this gate produces. The key name alone
    # is not enough to identify the refusal: git's own rejection message names the key
    # too (lowercased, `'core.sharedrepository'`), and it reaches a degrade reason from
    # further down this function — see the sibling test on the parse.
    assert reason is not None and "shared between OS users" in reason
    assert "core.sharedRepository" in reason and "group" in reason
    assert not (repo / ".git" / "bmad-loop-shield.lock").exists()
    # read as TEXT, not via `git config --get`: conftest's git() is check=True and an
    # unset key exits 1, which would error the test rather than assert it.
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    assert not _wt_private_exclude(wt).exists()
    assert shared_exclude.read_bytes() == before


def test_shield_runs_in_a_repository_that_is_not_shared(project, tmp_path):
    """The allowlist's accept side, which nothing else covers: `core.sharedRepository`
    being PRESENT is not the refusal — being present with a value git resolves to
    something other than "private" is.

    `umask` rather than `false` on purpose: git compares this keyword with strcmp while it
    compares the booleans with strcasecmp, so the two sides of the accept test are
    separate code paths and this is the one a bool-only reading would drop.

    Ablation: refuse whenever the key is present (drop the value test) and this
    fails — an ordinary repository stops being shielded."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    git(repo, "config", "core.sharedRepository", "umask")

    assert _worktree_local_exclude(wt, ["/probe-384"]) is None

    assert "/probe-384" in _wt_private_exclude(wt).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("value", "private"),
    [
        # keywords and booleans — `umask` by strcmp, the booleans by strcasecmp
        ("umask", True),
        ("false", True),
        ("FALSE", True),
        ("no", True),
        ("off", True),
        ("Off", True),
        ("group", False),
        ("all", False),
        ("world", False),
        ("everybody", False),
        ("true", False),
        ("yes", False),
        ("on", False),
        # PERM_UMASK, in every octal spelling of zero
        ("0", True),
        ("00", True),
        ("0000", True),
        # owner-only filemodes. 0711 is the row a "has no execute bits" reading gets
        # wrong: git masks the value with 0666, which discards the execute bits.
        ("0600", True),
        ("0700", True),
        ("0711", True),
        # NOT owner-only. 0755 is the mirror row — its group/other READ bits survive
        # the 0666 mask, so it is `everybody` despite looking like a private dir mode.
        ("0755", False),
        ("0640", False),
        ("0660", False),
        ("0666", False),
        ("0604", False),
        ("07777", False),
        # the legacy 0/1/2 compatibility values, which git special-cases ahead of its
        # filemode branch. 1 and 2 need no arm of their own here — neither satisfies
        # `& 0600`, so they land on the same refusal.
        ("1", False),
        ("01", False),
        ("2", False),
        ("02", False),
        # values git itself REJECTS (`git add` exits 128 at both versions). They are
        # refused, like every other value that makes the repository unusable.
        ("0400", False),
        ("0200", False),
        ("0600x", False),
        ("banana", False),
        (" umask", False),
        # Python's `int(value, 8)` accepts these two and git REJECTS them, which is why
        # the pattern is applied BEFORE the conversion rather than relying on the
        # conversion to raise. This is the strictness that is load-bearing.
        ("0o600", False),
        ("0_600", False),
        # deliberate FALSE REFUSALS: git's `strtol` accepts a leading `+` and leading
        # whitespace, and measured, `+0600` really is private to git. The gate refuses
        # in that direction on purpose — a false refusal is a reported skip.
        ("+0600", False),
        (" 0600", False),
        # the empty value is PERM_UMASK, i.e. private, and is refused anyway: `--get`
        # cannot distinguish it from a VALUELESS key, which is PERM_GROUP. Refusing
        # the ambiguity is the caller's documented policy.
        ("", False),
    ],
)
def test_shared_repository_private_verdicts(value, private):
    """git's `core.sharedRepository` verdicts, mirrored value by value.

    The pure-core layer for the octal support: `0600` is an owner-only filemode, not a
    shared repository, so refusing it skipped the shield for a single-user repo (#384).
    Every row is git's own answer — the mode of a loose object git writes under `umask
    077` — rather than a reading of `setup.c`, and holds across the supported git range.

    Ablation, per row group: restore the old literal accept set
    (`value in ("umask", "0") or value.lower() in ("false", "no", "off")`) and the
    five owner-only octal rows fail; drop the `& 0066` mask and the six shared-octal
    rows fail; drop the `& 0600` test and `0400`/`0200` fail; relax `fullmatch` to
    `match` and `0600x` fails; drop the pattern and let `int(value, 8)` raise instead
    and `0o600`/`0_600` fail."""
    assert install_mod._shared_repository_is_private(value) is private


def test_shield_runs_in_a_repository_with_an_owner_only_octal_mode(project, tmp_path):
    """`core.sharedRepository = 0600` is a filemode granting no peer access at all —
    a repository private to its owner, not one shared between OS users — so the
    shield runs (#384).

    The refusal is deliberately coarse everywhere else in this gate, but it may not
    be coarse HERE: an owner-only octal mode is exactly the shape the refusal exists
    to let through, and refusing it left a single-user repository's provisioned tool
    files eligible for the unit's `git add -A` — the bug this whole branch is about,
    reintroduced by the guard against a different one.

    `0600` rather than `0700`/`0711` because it is the value `git init --shared=0600`
    stores verbatim, i.e. the one an operator actually ends up with. The sibling
    parametrized test carries the rows that pin the MASK.

    Ablation: restore the old literal accept set and this fails — at the status
    assertion as well as the reason, which is checked below rather than assumed."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    git(repo, "config", "core.sharedRepository", "0600")
    # non-vacuity: git stores the octal verbatim rather than normalizing it to a
    # keyword, so the gate really is handed the string this test is about.
    assert git(repo, "config", "--get", "core.sharedRepository") == "0600"

    assert _worktree_local_exclude(wt, ["/probe-384"]) is None

    assert "/probe-384" in _wt_private_exclude(wt).read_text(encoding="utf-8")
    # THE HARM, through git's own answer: with the shield skipped this file is
    # untracked-and-visible, which is what reaches the unit's `git add -A`.
    (wt / "probe-384").write_text("generated\n", encoding="utf-8")
    assert "probe-384" not in git(wt, "status", "--porcelain", "-uall")


def test_shield_refuses_a_valueless_shared_repository_key(project, tmp_path):
    """`sharedRepository` with NO value is git's `PERM_GROUP` — a shared repository —
    and `--get` answers it rc 0 with a lone newline, byte-identical to an explicitly
    EMPTY value, which git reads as `PERM_UMASK`, i.e. private. The mode of a loose
    object git writes under `umask 077` is the oracle: valueless gives `r--r-----`,
    empty gives `r--------`.

    git exposes nothing that separates the two answers, so the gate refuses the
    ambiguous one. That is the deliberate direction of error — a false refusal is a
    reported skip, a false accept is the bug the gate exists to prevent — and it is
    recorded here because the obvious "simplification" is to read the empty answer as
    "not shared" and let the shared case through.

    Hand-written because `git config` cannot express a key with no value. Appended as
    a fresh `[core]` section rather than edited into the existing one: a repeated
    section is legal in git config, and it carries no path, so the Windows fixture
    hazard (a backslash is a config ESCAPE) does not apply.

    Ablation: add "" to the accepted values and this fails — the shield proceeds."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    config = repo / ".git" / "config"
    text = config.read_text(encoding="utf-8")
    config.write_text(
        (text if text.endswith("\n") else text + "\n") + "[core]\n\tsharedRepository\n",
        encoding="utf-8",
    )
    # non-vacuity, and it names this test's own precondition: git must answer the key
    # rc 0 with an EMPTY value. Were the hand-written line unparsed it would answer
    # rc 1 (absent) and the refusal below would be testing nothing it claims to.
    assert git(repo, "config", "--get", "core.sharedRepository") == ""

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None and "shared between OS users" in reason
    assert not (repo / ".git" / "bmad-loop-shield.lock").exists()
    assert not _wt_private_exclude(wt).exists()


def test_shield_reads_shared_repository_without_stripping_it(project, tmp_path):
    """The gate removes `--get`'s TERMINATOR and nothing else. `git config --get`
    returns edge whitespace VERBATIM (a quoted `" umask"` comes back as
    b" umask\\n"), so `.strip()` would widen a value into the accept set — the defect
    `test_shield_keeps_edge_whitespace_in_the_common_dir` pins in the common-dir
    parse, at a second site in this same function, and live
    rather than defensive: `rev-parse --absolute-git-dir` answers rc 0 for such a
    repository, so the gate really is reached with this value in hand.

    The value is one git itself REJECTS (`fatal: bad boolean config value ... for
    'core.sharedrepository'`, and `git status` exits 128), which is why refusing is
    the only defensible reading of it — but what is pinned here is the PARSE, not the
    verdict on that value.

    No Windows skip: the fixture is a config value, not a path, and it carries no
    backslash — the escape that makes a hand-written config fixture unparseable on
    Windows.

    Ablation: use `.strip()` instead of `removesuffix("\\n")` and this fails — but NOT
    in the shape the obvious note would claim, which is why the assertions below are
    written the way they are. With the ablation applied the value reads as
    `umask`, the gate lets it through, the shield takes the lock and then degrades one
    step later with git's OWN rejection of the value ("could not enable
    extensions.worktreeConfig ... fatal: bad boolean config value ' umask' for
    'core.sharedrepository'"). So `assert reason is not None` PASSES against the bug,
    and so would a check for the key name — git lowercases it in that message, but a
    test may not rest on that. What bites is the wording only this gate emits, plus
    the lock file the refusal must never create."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    config = repo / ".git" / "config"
    text = config.read_text(encoding="utf-8")
    config.write_text(
        (text if text.endswith("\n") else text + "\n") + '[core]\n\tsharedRepository = " umask"\n',
        encoding="utf-8",
    )
    # non-vacuity, through the same chokepoint the gate reads with, because conftest's
    # git() strips its stdout and so cannot testify about edge whitespace at all
    answer = install_mod.git_bytes(
        repo, "config", "--file", str(config), "--get", "core.sharedRepository"
    )
    assert answer.returncode == 0 and answer.stdout == b" umask\n"

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None and "shared between OS users" in reason
    assert not (repo / ".git" / "bmad-loop-shield.lock").exists()
    assert not _wt_private_exclude(wt).exists()


@pytest.mark.skipif(sys.platform == "win32", reason="a trailing space is not a legal Windows path")
def test_shield_keeps_edge_whitespace_in_the_common_dir(tmp_path):
    """`rev-parse` terminates its answer with one newline; every other byte belongs to
    the path — so the parse may remove only that terminator (#384).

    A comment here used to justify `.strip()` on the grounds that "a final component is
    `.git` or `worktrees/<id>`". True for a NON-bare repo, false for a BARE one, whose
    common dir IS the repository directory: a worktree of a bare repo at `…/common `
    answers `--git-common-dir` = `…/common `, while `--absolute-git-dir` stays safe at
    `…/common /worktrees/<id>` because git sanitizes the admin id — so exactly ONE of the
    two answers was exposed.

    THE HARM IS A DEFEATED SAFETY GATE, not a cosmetic path bug: stripped, every later
    step points at `…/common`, which does not exist, and `config --file <that>/config
    --get core.bare` answers rc 1 — ABSENT, not "unreadable". So `core.bare = true` is
    MISSED and the shield proceeds to make its permanent repo-format change on a bare
    repository. The lock's own `mkdir(parents=True)` then creates the stripped directory
    as a side effect, which is the visible symptom.

    The three assertions are one per consequence, and the sibling-directory one is what
    makes the others non-vacuous: a refusal for the WRONG reason would still satisfy
    the first two.

    Bare repo built by hand rather than through the `project` fixture, since the whole
    point is a common dir that is not `<something>/.git`.

    Ablation: restore `.strip()` on the two rev-parse answers and this fails — the
    refusal is gone, `extensions.worktreeConfig` lands in the real config, and
    `<tmp>/common` exists."""
    bare = tmp_path / "common "  # trailing space is the fixture
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "init", "-q", str(seed)], check=True)
    for k, v in (("user.email", "t@e"), ("user.name", "t")):
        subprocess.run(["git", "-C", str(seed), "config", k, v], check=True)
    (seed / "f").write_text("x", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "f"], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-qm", "c"], check=True)
    subprocess.run(
        ["git", "-C", str(seed), "push", "-q", str(bare), "HEAD:refs/heads/main"], check=True
    )
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(bare), "worktree", "add", "-q", str(wt), "main"], check=True)
    # non-vacuity: git really does hand back the trailing space, so this fixture can
    # express the bug at all
    answered = subprocess.run(
        ["git", "-C", str(wt), "rev-parse", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert answered.stdout.endswith(" \n"), repr(answered.stdout)

    reason = _worktree_local_exclude(wt, ["/probe-r15"])

    assert reason is not None and "core.bare" in reason
    assert "worktreeConfig" not in (bare / "config").read_text(encoding="utf-8")
    assert not (tmp_path / "common").exists()  # no stripped sibling was created


def test_shield_refuses_when_the_core_worktree_probe_cannot_answer(project, tmp_path, monkeypatch):
    """A safety probe that could not be ANSWERED must not read as "that key is unset".
    `core.worktree` is genuinely set here, and the shield must refuse exactly as it
    does when it can see the key — because what it guards is irreversible: enabling
    `extensions.worktreeConfig` drops the exception confining `core.worktree` to the
    main worktree, after which it applies to every linked one (git-worktree(1)).

    THE ANSWER IS INJECTED, NOT THE ILLNESS, which is why this fixture is not a repo with
    a broken config. A genuinely malformed `.git/config` fatals the caller's own earlier
    `rev-parse --absolute-git-dir` at rc 128, which takes the SILENT-SKIP arm above this
    branch, so such a fixture would be vacuous. Keeping git healthy is also what leaves
    the harm assertable through git itself once the gate is ablated.

    rc 128 is what git really answers for a config it cannot parse; git-config(1)
    documents that case as ret=3 and prefaces its whole list with "Some exit codes are:",
    so neither the docs nor the behavior support treating every non-1 rc as an absence.

    Ablation: in `_shield_shared_config`, replace the raise with `return None` (the old
    `else` semantics) and this fails — the gate opens and `extensions.worktreeConfig`
    lands in the shared config of a repo that sets `core.worktree`."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    git(repo, "config", "core.worktree", str(repo))
    real = install_mod.git_bytes

    def unanswerable_worktree_probe(worktree, *args):
        # onto the core.worktree READ alone: everything else, including the sibling
        # core.bare probe, runs for real so this pins THIS branch
        if "--get" in args and "core.worktree" in args:
            return subprocess.CompletedProcess(
                args=["git", *args],
                returncode=128,
                stdout=b"",
                stderr=b"fatal: config file was replaced mid-probe\n",
            )
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", unanswerable_worktree_probe)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None and "replaced mid-probe" in reason
    assert "core.worktree" in reason  # the reason names the question git could not answer
    # read as TEXT, not `git config --get`: conftest's git() is check=True
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    assert not _wt_private_exclude(wt).exists()


def test_shield_refuses_when_the_core_bare_probe_cannot_answer(project, tmp_path, monkeypatch):
    """The `core.bare` sibling of the probe above, and it needs its own case because
    the two branches read their answers differently: `core.bare` refuses only on a
    TRUE value, `core.worktree` on mere presence. An unanswerable rc must refuse in
    both, and a fix applied to one arm only would leave this one open.

    `--type=bool` gives this probe a second way to fail that the plain read has not:
    across the supported git range, `--type=bool` over a non-bool value exits 128. The
    MESSAGE is deliberately not relied on — older git says "bad numeric config value"
    where current git says "bad boolean config value" — and the rc being the stable
    half is exactly why the code keys on it. Note that no STATIC config value
    can reach that: a repo whose
    `core.bare` is a non-bool fatals the caller's earlier `rev-parse` first (measured
    128 at both). What reaches here is a transient fault inside the caller's lock.

    Ablation: same one-line change in `_shield_shared_config` — the gate opens over a
    repository that declares itself bare."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    shared_exclude = repo / ".git" / "info" / "exclude"
    before = shared_exclude.read_bytes()
    git(repo, "config", "core.bare", "true")
    real = install_mod.git_bytes

    def unanswerable_bare_probe(worktree, *args):
        if "--get" in args and "core.bare" in args:
            return subprocess.CompletedProcess(
                args=["git", *args],
                returncode=128,
                stdout=b"",
                stderr=b"fatal: bare probe could not be answered\n",
            )
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", unanswerable_bare_probe)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None and "bare probe could not be answered" in reason
    assert "core.bare" in reason
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    assert shared_exclude.read_bytes() == before


def test_shield_refuses_when_the_extension_probe_cannot_answer(project, tmp_path, monkeypatch):
    """The third probe, whose unanswerable rc is harmful in the opposite direction to
    its siblings'. Read as "not enabled" it does not open a safety gate — it makes the
    shield WRITE, re-asserting a repo-format change over a repository whose flag is
    already `true` and whose state we failed to read.

    The flag is genuinely on here, so the correct outcome is a degrade that touches
    nothing: not knowing is not the same as knowing it is off. The write is forbidden
    by tripwire rather than asserted on the config text, for the reason
    `test_shield_reuses_already_enabled_extension` gives — `git config` rewriting
    `true` over `true` leaves the file byte-identical, so a bytes comparison passes
    with the fix removed.

    Ablation: same one-line change in `_shield_shared_config` — the probe's 128 reads
    as "not enabled", the enable fires, and the fake raises."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    git(repo, "config", "extensions.worktreeConfig", "true")
    real = install_mod.git_bytes

    def unanswerable_extension_probe(worktree, *args):
        if args[:1] == ("config",) and "extensions.worktreeConfig" in args and "--get" not in args:
            raise AssertionError(f"wrote a repo-format change it could not read first: {args}")
        if "--get" in args and "extensions.worktreeConfig" in args:
            return subprocess.CompletedProcess(
                args=["git", *args],
                returncode=128,
                stdout=b"",
                stderr=b"fatal: extension probe could not be answered\n",
            )
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", unanswerable_extension_probe)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None and "extension probe could not be answered" in reason
    assert "extensions.worktreeConfig" in reason
    # the flag the repo already carried is untouched, and no rollback was attempted
    assert "worktreeConfig" in (repo / ".git" / "config").read_text(encoding="utf-8")
    assert "could NOT be rolled back" not in reason
    assert not _wt_private_exclude(wt).exists()


def _shield_on_git(monkeypatch, reported):
    """Run the shield against a faked `git version`, with the format-change write
    booby-trapped. Every other call reaches the real repo, so the callers' assertions
    read the actual shared config rather than a stub's log — and the enable RAISES
    rather than no-oping, because "the key is absent afterwards" would also hold if
    the write had merely failed.

    Patches BOTH bindings on purpose. `install.py` does `from .verify import
    git_bytes`, which is a separate name from `verify.git_bytes`: the version probe
    now runs inside `verify.git_below_floor` and resolves the latter, while the
    booby-trapped config write runs in `install` and resolves the former. Patching
    one alone leaves the other live — silently, and in the direction that fakes
    nothing."""
    real = verify.git_bytes

    def ancient(worktree, *args, timeout_s=None):
        if args == ("version",):
            return subprocess.CompletedProcess(
                args=["git", "version"], returncode=0, stdout=reported.encode(), stderr=b""
            )
        if args[:1] == ("config",) and "extensions.worktreeConfig" in args and "--get" not in args:
            raise AssertionError(f"made a permanent format change on {reported!r}: {args}")
        return real(worktree, *args)

    monkeypatch.setattr(verify, "git_bytes", ancient)
    monkeypatch.setattr(install_mod, "git_bytes", ancient)


def test_shield_refuses_to_enable_extension_over_old_git(project, tmp_path, monkeypatch):
    """A git far below the floor never reaches the permanent repo-format change.

    2.19.4 also predates the features themselves (`extensions.worktreeConfig` and
    `git config --worktree` are git 2.20, `--type=` is 2.18), so this case was
    refused before the floor moved and is refused after — it pins the FLOOR-INDEPENDENT
    half. `test_shield_refuses_to_enable_extension_at_the_old_capability_floor` is the
    one that proves the floor itself moved.

    Ablation: delete the version gate in `_shield_enable_worktree_config` and this
    fails — the enable fires, the fake raises, and the key lands in the config."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    shared_before = (repo / ".git" / "info" / "exclude").read_bytes()
    _shield_on_git(monkeypatch, "git version 2.19.4\n")

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None and "2.19.4" in reason and verify.git_floor_text() in reason
    # the repo's own format is untouched. Read as TEXT for the reason the sibling
    # refusal tests give: conftest's git() is check=True and an unset key exits 1.
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    assert not _wt_private_exclude(wt).exists()
    assert (repo / ".git" / "info" / "exclude").read_bytes() == shared_before


def test_shield_refuses_to_enable_extension_at_the_old_capability_floor(
    project, tmp_path, monkeypatch
):
    """git 2.25 HAS `extensions.worktreeConfig`, `git config --worktree` and
    `--type=`. The shield would work on it. It is refused anyway, because the gate is
    the PROJECT support floor rather than a capability threshold — this is the
    behavior the floor bump actually changed, and the 2.19.4 sibling above cannot
    show it (that one was refused under the old 2.20 gate too).

    The message must read as a POLICY refusal. A capability sentence here would be
    false: 2.25 is not missing anything the shield uses.

    Ablation: point the gate back at (2, 20) — restore a local constant or pass it
    explicitly — and this fails: 2.25 clears 2.20, the enable fires, the fake
    raises."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    _shield_on_git(monkeypatch, "git version 2.25.1\n")

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None and "2.25.1" in reason and verify.git_floor_text() in reason
    assert "supports git" in reason  # policy wording, not a capability claim
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    assert not _wt_private_exclude(wt).exists()


def test_shield_rolls_back_the_extension_when_activation_fails(project, tmp_path, monkeypatch):
    """One of the two degrades that can still have made a permanent repo-format
    change: the ACTIVATION's own failure, which happens one line after the enable. The
    enable sits as far down as it can, which closes every path above it; this one is
    real — read-only `.git` and a lock on `config.worktree` both reach it — so the arm
    rolls the flag back. The other such degrade is the ENABLE's own raise, covered by
    `test_shield_rolls_back_an_enable_whose_git_faulted`.

    `--unset-all` removes the key *and* the now-empty `[extensions]` section, and `git
    config --worktree` refuses again afterwards, so the repo is genuinely returned to the
    state we found rather than cosmetically tidied.

    Only `--worktree` writes are failed, so the enable itself succeeds — which is
    what makes this the enable-then-fail ordering rather than a short-circuit.

    Ablation: drop the `--unset-all` rollback and this fails — `worktreeConfig` is left
    in the shared config after a degrade that shielded nothing."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    real = install_mod.git_bytes

    def fail_worktree_writes(worktree, *args):
        if "--worktree" in args:
            return subprocess.CompletedProcess(
                args=["git", *args], returncode=1, stdout=b"", stderr=b"fatal: read-only .git\n"
            )
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", fail_worktree_writes)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None and "read-only .git" in reason
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    # the rollback is silent when it works: the operator is told the shield failed,
    # not handed a second fault that did not happen
    assert "could NOT be rolled back" not in reason


def test_shield_reports_a_rollback_it_could_not_make(project, tmp_path, monkeypatch):
    """If the rollback ALSO fails the operator has to be told, because the repo then
    really does keep a permanent format change that shields nothing — the coherent
    case, since a read-only `.git` fails both writes. Reported rather than raised:
    this function is contracted never to propagate.

    Both faults are named in the one reason, so the second is not lost behind the
    first.

    Ablation: drop the `undone.returncode != 0` branch and this fails — the reason
    mentions only the activation, and the format change goes unreported."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    real = install_mod.git_bytes

    def fail_worktree_writes_and_the_unset(worktree, *args):
        if "--worktree" in args:
            return subprocess.CompletedProcess(
                args=["git", *args], returncode=1, stdout=b"", stderr=b"fatal: read-only .git\n"
            )
        if _is_unset(args):
            return subprocess.CompletedProcess(
                args=["git", *args], returncode=1, stdout=b"", stderr=b"fatal: could not lock\n"
            )
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", fail_worktree_writes_and_the_unset)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None
    assert "read-only .git" in reason  # the activation fault
    assert "could NOT be rolled back" in reason and "could not lock" in reason
    assert "permanent format change" in reason


def test_shield_reports_a_rollback_whose_own_git_faulted(project, tmp_path, monkeypatch):
    """The rollback's OWN git can raise, not just return non-zero — it is another
    chokepoint call. `_shield_undo_extension` catches that and reports it, because it
    is called from a function contracted never to propagate, and because a raise
    escaping it would lose the activation fault that prompted the rollback.

    The coherent case rather than a contrived one: a dead git or a read-only `.git`
    fails the unset for the same reason it failed the activation.

    Ablation: drop the `except GitError` in `_shield_undo_extension` and this fails —
    the fault escapes into the caller's tail and the reason names neither the
    activation fault nor the retained format change."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    real = install_mod.git_bytes

    def fail_activation_and_raise_on_unset(worktree, *args):
        if _is_unset(args):
            raise verify.GitSpawnError("git could not spawn")
        if "--worktree" in args:
            return subprocess.CompletedProcess(
                args=["git", *args], returncode=1, stdout=b"", stderr=b"fatal: read-only .git\n"
            )
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", fail_activation_and_raise_on_unset)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None
    assert "read-only .git" in reason  # the activation fault survived the rollback
    assert "could NOT be rolled back" in reason and "could not spawn" in reason
    assert "permanent format change" in reason


@pytest.mark.parametrize("fault", [verify.GitError, verify.GitSpawnError])
def test_shield_rolls_back_an_enable_whose_git_faulted(project, tmp_path, monkeypatch, fault):
    """The ENABLE's own raise (#384). `git_bytes` fails
    two ways and this call handled only the rc, so a fault left the permanent
    repo-format change in place with no shield ever activated: the raise went to the
    caller's tail, which returns a reason and cannot roll anything back.

    THE FAKE PERFORMS THE WRITE AND THEN RAISES, and that is the whole difference between
    this test and a vacuous one. `git config` can be killed after it has renamed the new
    config into place — the write landed, we never learned it — so without the
    pass-through the flag would never have been set, "the flag is absent afterwards" would
    hold trivially, and the assertion below would prove nothing. That is the failure mode
    of a fault-injection test that asserts only the reason string: it sits on a live
    defect and cannot see it.

    The `--unset-all` is deliberately let through to the real git, so the rollback
    asserted here is the real one rather than the fake's.

    Ordering matters as much as the outcome: hoisting a rollback out of the `with` passes
    every other shield test, so the rollback is pinned INSIDE the lock here too.

    Parametrized over both classes because they enter differently — a timeout as
    `GitError`, a spawn failure as the `GitSpawnError` subclass. The message says
    neither "timed out" (a lie for a spawn failure) nor "did not answer" (taken by
    the excludes-read test, which could then not tell which call faulted).

    Ablation: delete the new `except GitError` around the enable and both cases fail —
    the fault reaches the tail, no rollback runs, and the flag survives."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    events = []
    real_lock, real_git, real_undo = (
        install_mod.file_lock,
        install_mod.git_bytes,
        install_mod._shield_undo_extension,
    )

    @contextlib.contextmanager
    def spy_lock(path, **kwargs):
        events.append("lock-enter")
        with real_lock(path, **kwargs):
            yield
        events.append("lock-exit")

    def enable_then_die(worktree, *args):
        if (
            args[:1] == ("config",)
            and "extensions.worktreeConfig" in args
            and "--get" not in args
            and not _is_unset(args)
        ):
            events.append("enable")
            real_git(worktree, *args)  # the rename into place DID land...
            # non-vacuity, checked mid-flight: without this the harm below is trivial
            assert "worktreeConfig" in (repo / ".git" / "config").read_text(encoding="utf-8")
            raise fault("git config never reported back")  # ...and then git was killed
        return real_git(worktree, *args)

    def spy_undo(*a, **kw):
        events.append("rollback")
        return real_undo(*a, **kw)

    monkeypatch.setattr(install_mod, "file_lock", spy_lock)
    monkeypatch.setattr(install_mod, "git_bytes", enable_then_die)
    monkeypatch.setattr(install_mod, "_shield_undo_extension", spy_undo)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None and "never reported back" in reason
    # THE HARM, and it is only assertable because the write above really happened:
    # the permanent repo-format change is gone again
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    # names its own cause: a still-present flag would ALSO hold if the unset had failed
    assert "could NOT be rolled back" not in reason
    assert events == ["lock-enter", "enable", "rollback", "lock-exit"]


def test_shield_rollback_treats_an_absent_flag_as_completed(project, tmp_path):
    """`--unset-all` of a key that is not there exits 5, and that is a COMPLETED
    rollback, not a failed one. The enable's raise made this reachable: it routes into
    the rollback without knowing whether anything was written, so "nothing was" is now
    an ordinary outcome rather than an impossible one, and reporting it as a failure
    would tell the operator their repository keeps a format change it does not have.

    `--unset-all` rather than `--unset`, and the spelling is load-bearing because
    git-config(1) gives rc 5 TWO meanings — "unset an option which does not exist" and
    "unset/set an option for which multiple lines match": `--unset` against a DOUBLED key
    exits 5 and removes nothing, while `--unset-all` exits 0 and removes both lines. So
    under `--unset`, "treat 5 as success" would have reported a clean rollback for a key
    that survived; under `--unset-all` rc 5 can only mean "no line matched".

    Driven directly rather than through the shield: the caller reaches this state only
    via an injected fault, and the claim under test is about the helper's own contract.

    Ablation: drop `5` from the success tuple and this fails — the helper returns the
    "could NOT be rolled back" clause for a repository that carries nothing."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    git_dir = Path(git(wt, "rev-parse", "--absolute-git-dir")).resolve()
    common_dir = Path(git(wt, "rev-parse", "--git-common-dir")).resolve()
    # the preconditions the clause depends on: no flag, and no sibling to decline for
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    assert not (common_dir / "config.worktree").exists()

    clause = _shield_undo_extension(wt, git_dir, common_dir)

    assert clause == ""


def test_shield_rollback_removes_every_line_of_a_doubled_flag(project, tmp_path):
    """The other half of the `--unset-all` decision, and the one that makes the
    spelling load-bearing rather than cosmetic. git-config(1) gives rc 5 two meanings,
    and a key written on TWO lines is the second: across the supported git range,
    `--unset` against it exits 5 and removes NOTHING, while `--unset-all` exits 0 and
    removes both.

    So under `--unset` the "treat 5 as success" this fix needs would report a clean
    rollback for a flag that is still enabled — the repository keeps a permanent
    format change while the operator is told it does not. `--unset-all` collapses rc 5
    to the single meaning "no line matched", which is what lets the sibling test above
    treat it as success safely. The guarantee is then structural instead of resting on
    an argument about which doubled values can reach here.

    Written by hand rather than through `git config`, which de-duplicates: two literal
    lines is the state git itself warns about ("has multiple values"). No path appears
    in the fixture, so the `as_posix()` rule for hand-written config does not apply.

    Ablation: change `--unset-all` back to `--unset` and this fails — the clause still
    reads as a clean rollback while both lines survive in the config."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    git_dir = Path(git(wt, "rev-parse", "--absolute-git-dir")).resolve()
    common_dir = Path(git(wt, "rev-parse", "--git-common-dir")).resolve()
    shared = repo / ".git" / "config"
    shared.write_text(
        shared.read_text(encoding="utf-8")
        + "[extensions]\n\tworktreeConfig = true\n\tworktreeConfig = true\n",
        encoding="utf-8",
    )
    assert shared.read_text(encoding="utf-8").count("worktreeConfig") == 2  # non-vacuity

    clause = _shield_undo_extension(wt, git_dir, common_dir)

    assert clause == ""
    # ...and the flag really is gone, which is what "" claimed
    assert "worktreeConfig" not in shared.read_text(encoding="utf-8")


def test_shield_hedges_a_rollback_it_could_not_make_after_an_uncertain_enable(
    project, tmp_path, monkeypatch
):
    """When the ENABLE raised and the rollback then also failed, the reason may not
    assert that this shield set the flag — because nothing may have been written at
    all. That is the double fault: a spawn failure kills
    the enable, so we never learn whether the config was replaced, and if the unset
    fails too the operator is handed a clause about a format change that may not exist.

    The old wording said "extensions.worktreeConfig **was enabled for this shield** and
    could NOT be rolled back", which is a claim this frame cannot support. Both clauses
    now hedge it. No precision is lost that was really there: `needs_enable` is
    probe-derived and already cannot tell "we enabled it" from "we and a concurrent run
    both thought we did".

    The disclosure itself must survive the hedging — the operator still has to be told
    the repository may keep a permanent format change — so this asserts the retained
    clause AND the absence of the overclaim.

    Ablation: restore the unhedged wording in `_shield_undo_extension` and this fails —
    the reason states as fact that this shield enabled the flag."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    real = install_mod.git_bytes

    def die_on_enable_and_fail_the_unset(worktree, *args):
        if _is_unset(args) and "extensions.worktreeConfig" in args:
            return subprocess.CompletedProcess(
                args=["git", *args],
                returncode=1,
                stdout=b"",
                stderr=b"fatal: config is read-only\n",
            )
        if args[:1] == ("config",) and "extensions.worktreeConfig" in args and "--get" not in args:
            # no pass-through: the spawn never happened, so nothing was written
            raise verify.GitSpawnError("git binary vanished")
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", die_on_enable_and_fail_the_unset)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None and "git binary vanished" in reason
    # the disclosure survives...
    assert "could NOT be rolled back" in reason and "config is read-only" in reason
    assert "permanent format change" in reason
    # ...but it is hedged, because this frame cannot know the write ever landed
    assert "was enabled for this shield" not in reason
    assert "if this shield set the flag" in reason


def test_shield_does_not_claim_a_format_change_it_never_made(project, tmp_path, monkeypatch):
    """The message-honesty half of the same fix. A spawn failure can kill the enable
    before anything is written at all, and the rollback then finds nothing to undo —
    so the reason must not tell the operator their repository keeps a permanent format
    change. This path used to render as "extensions.worktreeConfig was
    enabled for this shield and could NOT be rolled back (git exited 5)": a claim that
    was false twice over, about a flag that was never set and a rollback that in fact
    completed.

    The unset is let through to the real git precisely so the rollback SUCCEEDS at
    finding nothing; the fault is confined to the enable. Both clauses of
    `_shield_undo_extension` now hedge whether this shield set the flag, since
    `needs_enable` is probe-derived and cannot tell "we enabled it" from "we and a
    concurrent run both thought we did".

    Ablation: drop `5` from the success tuple in `_shield_undo_extension` and this
    fails — the reason claims a permanent format change the repository does not carry."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    real = install_mod.git_bytes

    def never_spawn_the_enable(worktree, *args):
        # the ENABLE only — `--unset-all` names the same key, so it has to be excluded
        # explicitly or the rollback would fault too and prove something else
        if (
            args[:1] == ("config",)
            and "extensions.worktreeConfig" in args
            and "--get" not in args
            and not _is_unset(args)
        ):
            raise verify.GitSpawnError("git binary vanished")
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", never_spawn_the_enable)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None and "git binary vanished" in reason
    # nothing was written, so nothing may be claimed
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    assert "could NOT be rolled back" not in reason
    assert "permanent format change" not in reason


def test_shield_never_unsets_an_extension_the_repo_already_carried(project, tmp_path, monkeypatch):
    """The rollback is gated on having enabled the flag IN THIS CALL, and that gate is
    a safety property rather than a micro-optimization: a repo that already carries
    `extensions.worktreeConfig` may have `config.worktree` files other worktrees
    depend on, and unsetting it would stop git reading them. So an activation failure
    against an already-enabled repo must leave the flag alone.

    The `--unset` is injected as a hard failure rather than asserted on the config
    text, for the reason the already-enabled sibling test gives: the flag being
    present afterwards would also hold if the unset had run and failed. Forbidding
    the CALL is the only form that bites.

    Ablation: drop the `if needs_enable:` gate on the rollback and this fails — the
    fake raises."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    git(repo, "config", "extensions.worktreeConfig", "true")
    real = install_mod.git_bytes

    def fail_worktree_writes_forbid_unset(worktree, *args):
        if _is_unset(args) and "extensions.worktreeConfig" in args:
            raise AssertionError(f"unset an extension this call did not enable: {args}")
        if "--worktree" in args:
            return subprocess.CompletedProcess(
                args=["git", *args], returncode=1, stdout=b"", stderr=b"fatal: read-only .git\n"
            )
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", fail_worktree_writes_forbid_unset)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None and "read-only .git" in reason
    assert "worktreeConfig" in (repo / ".git" / "config").read_text(encoding="utf-8")


def test_shield_never_unsets_an_extension_a_sibling_worktree_depends_on(
    project, tmp_path, monkeypatch
):
    """`needs_enable` is necessary and NOT sufficient (#384). It records
    what the PROBE saw, and the enable is an idempotent rc-0 no-op against a flag that
    is already `true` — so two concurrent provisionings in one repository both read an
    absent flag and both believe they own it. Whichever one's activation then fails
    unsets a flag the OTHER's live shield depends on: git stops reading its
    `config.worktree`, its `core.excludesFile` goes inert, and its shielded tool files
    become stageable again mid-run. So the rollback also refuses when any
    `config.worktree` that is not ours exists.

    THE FIRST TEST IN THIS SUITE WITH TWO WORKTREES IN ONE REPOSITORY, which is why the
    finding stayed hidden so long: the flag is repo-wide state, and a single-worktree
    fixture cannot express a dependent.

    The interleaving is reproduced rather than mimed. The sibling's shield is run for
    REAL — its `config.worktree` and private exclude are git's own work, not files
    written by hand — and the flag is then unset to rewind the repository to what this
    run's probe saw. That is exactly the state the race produces: A probes, B enables
    and activates, A's own enable is a no-op, A's activation fails.

    The `--unset` is injected as a hard failure rather than asserted on the config
    text, for the reason the sibling test above gives: the flag being present
    afterwards would also hold if the unset had run and failed. Forbidding the CALL is
    the only form that bites.

    Ablation: drop the dependents scan in `_shield_undo_extension` and this fails — the
    fake raises. With the raise removed too, the last assertion is the harm: the
    sibling's own `git status` starts showing the file its shield was hiding."""
    repo = project.project
    sibling = tmp_path / "sibling"
    wt = tmp_path / "wt"
    verify.worktree_add(repo, sibling, "sib", "main")
    verify.worktree_add(repo, wt, "feat", "main")
    # the concurrent run that got there first, in full
    assert _worktree_local_exclude(sibling, ["/probe-sibling"]) is None
    sibling_gitdir = Path(git(sibling, "rev-parse", "--absolute-git-dir")).resolve()
    assert (sibling_gitdir / "config.worktree").is_file()  # non-vacuity: a real dependent
    # rewind to what THIS run's probe saw, leaving the sibling's config.worktree behind
    git(repo, "config", "--unset", "extensions.worktreeConfig")
    real = install_mod.git_bytes

    def fail_worktree_writes_forbid_unset(worktree, *args):
        if _is_unset(args) and "extensions.worktreeConfig" in args:
            raise AssertionError(f"unset a flag a sibling worktree depends on: {args}")
        if "--worktree" in args:
            return subprocess.CompletedProcess(
                args=["git", *args], returncode=1, stdout=b"", stderr=b"fatal: read-only .git\n"
            )
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", fail_worktree_writes_forbid_unset)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None and "read-only .git" in reason  # our activation did fail
    assert "LEFT enabled" in reason and str(sibling_gitdir) in reason
    assert "worktreeConfig" in (repo / ".git" / "config").read_text(encoding="utf-8")
    # THE HARM, asked of git rather than of the config text: the sibling's shield still
    # holds. A rolled-back flag would make this file stageable again mid-run.
    (sibling / "probe-sibling").write_text("noise\n", encoding="utf-8")
    assert "probe-sibling" not in git(sibling, "status", "--short")


def test_shield_rolls_back_despite_its_own_partial_config_worktree(project, tmp_path, monkeypatch):
    """The dependents scan excludes OUR OWN gitdir, and that exclusion is load-bearing
    rather than tidiness: a `config.worktree` in it is the half-written product of the
    very activation whose failure prompted the rollback — a timeout can leave one
    behind — so counting it as a dependent would suppress every rollback rounds 6 and 7
    exist to make, and leave the operator's repo carrying a permanent format change for
    a shield that never held.

    The fixture has to be hand-written — asking git for it would need the extension
    already enabled, which makes `needs_enable` False and removes the rollback this
    test is about — and `as_posix()` on the embedded value is load-bearing, not style.
    WINDOWS CI CAUGHT THIS AND POSIX CANNOT: `str(WindowsPath)` renders
    `C:\\Users\\…`, and a backslash in a git config VALUE is an escape sequence, so
    `\\U`/`\\A`/`\\T` make the file unparseable. Once this call's own enable turns the
    extension on, every git invocation from this worktree — including the rollback's
    `--unset` — then dies with `fatal: bad config line 2 in …/config.worktree`, the
    flag survives, and the test fails for a reason the fixture invented (measured;
    git accepts forward slashes on Windows and needs no escaping for them). The
    PRODUCTION write is unaffected: it passes the path to `git config` as an argument
    and git escapes it itself, storing `C:\\\\Users\\\\…` and reading it back intact.

    Ablation: include our own `git_dir` in the scan and this fails — `worktreeConfig`
    stays in the shared config and the reason claims a sibling depends on it."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    git_dir = Path(git(wt, "rev-parse", "--absolute-git-dir")).resolve()
    # what a timed-out activation leaves behind: our own pointer, already written
    (git_dir / "config.worktree").write_text(
        f"[core]\n\texcludesFile = {(git_dir / 'info' / 'exclude').as_posix()}\n",
        encoding="utf-8",
    )
    real = install_mod.git_bytes

    def fail_worktree_writes(worktree, *args):
        if "--worktree" in args:
            return subprocess.CompletedProcess(
                args=["git", *args], returncode=1, stdout=b"", stderr=b"fatal: read-only .git\n"
            )
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", fail_worktree_writes)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None and "read-only .git" in reason
    assert "LEFT enabled" not in reason  # our own file is not a dependency on anyone
    # Separates the two ways the flag could survive, because the flag-text assertion
    # below cannot: "the guard declined" (above) and "the unset itself failed" (here).
    # Without this the Windows fixture fault above presented as a silent failure of
    # the property under test, and cost several rounds of measurement to attribute.
    assert "could NOT be rolled back" not in reason
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")


def test_shield_rollback_scan_fault_is_reported_not_raised(project, tmp_path, monkeypatch):
    """`_shield_undo_extension` is contracted never to raise — every caller is already
    reporting a degrade, and a raise escaping it would replace the activation fault
    AND the retained-flag disclosure with the caller's generic tail reason.

    The dependents scan broke that promise for two fault shapes its `except OSError` did
    not name (#384). On the 3.11/3.12 floor `Path.resolve()` raises `RuntimeError` for a
    symlink loop rather than `OSError` — the caller's own tail already carries
    `RuntimeError` for precisely that reason, so the gap was internally inconsistent as
    well as wrong.

    Driven at the helper rather than through `_worktree_local_exclude`, which is the
    lowest layer that can catch this regression: the shield resolves its own `git_dir`
    (also under `worktrees/`) before the scan runs, so a fault injected end-to-end
    would fire on the wrong call and prove something else.

    Ablation: narrow the tuple back to `OSError` and this fails — the RuntimeError
    escapes instead of being reported."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    git(repo, "config", "extensions.worktreeConfig", "true")
    git_dir = Path(git(wt, "rev-parse", "--absolute-git-dir")).resolve()
    common = Path(git(wt, "rev-parse", "--git-common-dir")).resolve()
    real_resolve = Path.resolve

    def loop(self, *a, **kw):
        if self.parent.name == "worktrees":  # the scan's own resolve, not ours
            raise RuntimeError(f"Symlink loop while resolving {self}")
        return real_resolve(self, *a, **kw)

    monkeypatch.setattr(Path, "resolve", loop)

    clause = _shield_undo_extension(wt, git_dir, common)

    assert "Symlink loop" in clause  # reported...
    assert "LEFT enabled" in clause  # ...and it took the conservative branch
    monkeypatch.undo()
    # the conservative default really is conservative: the flag is still there, which
    # is the cosmetic residue this trades for never silently un-shielding a sibling
    assert "worktreeConfig" in (repo / ".git" / "config").read_text(encoding="utf-8")


def test_shield_rollback_stderr_decode_fault_is_reported_not_raised(project, tmp_path, monkeypatch):
    """The OTHER block of the same never-raises promise, and the same fault shape (#394).

    Where the sibling test above covers the dependents scan, this covers the `--unset-all`
    block one down: it decodes git's stderr with `os.fsdecode` to name why the rollback
    failed, and that decode was guarded for `GitError` alone — so a codec fault escaped a
    function contracted never to raise, replacing BOTH the activation fault and the
    retained-flag disclosure with the caller's generic tail reason.

    The fault is INJECTED rather than produced from real bytes, for the reason the issue's
    testability note gives: POSIX `os.fsdecode` decodes with `surrogateescape` and cannot
    raise, so the real-world trigger is Windows-only (utf-8/surrogatepass rejects a lone
    invalid byte). Same justification as the sibling's injected `resolve()` fault.

    Driven at the helper rather than through `_worktree_local_exclude`, and for the same
    reason: an end-to-end injection would fire on an earlier same-shaped `fsdecode` — the
    caller decodes `rev-parse`'s stderr before the rollback is ever reached — and prove
    something else. The `os.fsdecode` fake is predicate-scoped to the marker bytes so
    every other decode in the process keeps working.

    Ablation: restore the bare `except GitError` at the `--unset-all` block and this test
    errors — the injected UnicodeDecodeError escapes a function contracted never to
    raise."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    git(repo, "config", "extensions.worktreeConfig", "true")
    git_dir = Path(git(wt, "rev-parse", "--absolute-git-dir")).resolve()
    common = Path(git(wt, "rev-parse", "--git-common-dir")).resolve()
    # the scan must find no dependent, or the helper returns before the decode under test
    assert not (common / "config.worktree").exists()
    marker = b"fatal: could not lock config file \xff"
    real_git_bytes, real_fsdecode = install_mod.git_bytes, os.fsdecode

    def unset_fails(worktree, *args, timeout_s=None):
        # An exact-argv match, and the `_is_unset` tripwire lesson does not bite here:
        # a spelling drift makes this fake stop matching, the REAL unset then answers
        # rc 5 for an absent key, and the helper returns "" — which reddens the clause
        # assertions below rather than going quiet.
        if args == ("config", "--unset-all", "extensions.worktreeConfig"):
            return subprocess.CompletedProcess(
                args=["git", *args], returncode=2, stdout=b"", stderr=marker
            )
        return real_git_bytes(worktree, *args, timeout_s=timeout_s)

    def undecodable(value):
        if value == marker:
            raise UnicodeDecodeError("utf-8", b"\x62", 0, 1, "injected")
        return real_fsdecode(value)

    monkeypatch.setattr(install_mod, "git_bytes", unset_fails)
    monkeypatch.setattr(os, "fsdecode", undecodable)

    clause = _shield_undo_extension(wt, git_dir, common)

    # before ANY assertion: a globally patched `os.fsdecode` must not outlive the call
    monkeypatch.undo()
    assert isinstance(clause, str) and clause  # reported, not raised...
    assert "could NOT be" in clause  # ...with the hedge the caller's tail cannot give
    # names the injected decode as the cause, separating it from "git exited 2": the
    # rc-2 branch is what the escape used to skip past
    assert "injected" in clause
    # the flag survives — the fake is why, and the clause is the only thing that says so
    assert "worktreeConfig" in (repo / ".git" / "config").read_text(encoding="utf-8")


def test_shield_rolls_back_inside_the_lock(project, tmp_path, monkeypatch):
    """The ROLLBACK has to happen while the lock is still held, and that placement is
    load-bearing rather than incidental: released first, a second run probes in the
    gap, sees the flag this run is about to unset, skips its own enable as redundant,
    activates against it — and then this run's `--unset` lands. That is the same race,
    rebuilt out of the fix for it.

    The sibling lock test cannot pin this: its activation SUCCEEDS, so no rollback ever
    runs and `activation < lock_exit` is all it can show. Ablation proved the gap was real
    — hoisting the rollback out of the `with` passed every other shield test (#384).

    Ablation: move the rollback below the `with` block and this fails — the rollback
    is recorded after the lock's exit."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    events = []
    real_lock, real_git, real_undo = (
        install_mod.file_lock,
        install_mod.git_bytes,
        install_mod._shield_undo_extension,
    )

    @contextlib.contextmanager
    def spy_lock(path, **kwargs):
        events.append("lock-enter")
        with real_lock(path, **kwargs):
            yield
        events.append("lock-exit")

    def fail_activation(worktree, *args):
        if "--worktree" in args:
            events.append("activation")
            return subprocess.CompletedProcess(
                args=["git", *args], returncode=1, stdout=b"", stderr=b"fatal: read-only .git\n"
            )
        return real_git(worktree, *args)

    def spy_undo(*a, **kw):
        events.append("rollback")
        return real_undo(*a, **kw)

    monkeypatch.setattr(install_mod, "file_lock", spy_lock)
    monkeypatch.setattr(install_mod, "git_bytes", fail_activation)
    monkeypatch.setattr(install_mod, "_shield_undo_extension", spy_undo)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None and "read-only .git" in reason
    assert events == ["lock-enter", "activation", "rollback", "lock-exit"]
    # and the rollback it performed inside the lock was the real one
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")


def test_shield_takes_the_repo_scoped_lock(project, tmp_path, monkeypatch):
    """The probe→enable→activate→rollback sequence is ONE transaction, serialized per
    repository — the ownership guard above covers a flag enabled outside bmad-loop's
    discipline, and this covers the ordinary case of two bmad-loop runs.

    Three properties, and each one is a separate way to get this wrong:

    - the lock lives in the COMMON dir, so every worktree of a repo contends on one
      file (a per-worktree gitdir would give each run its own lock and exclude
      nothing);
    - it is a dedicated file rather than the config or the exclude, per `file_lock`'s
      own contract — the lock rides an open fd's inode, and an `atomic_replace` would
      swap that inode out from under later acquirers;
    - it is taken BEFORE the extension probe and held past the ACTIVATION, since the
      race is the window between the probe's answer and the activation's outcome.

    That third bullet is the whole span only in company: this test's activation SUCCEEDS,
    so no rollback runs in it and `activation < lock-exit` is the strongest ordering it
    can witness. The rollback half — released only after the `--unset` — is a separate
    property with its own test, `test_shield_rolls_back_inside_the_lock`, which had to
    exist because hoisting the rollback out of the `with` passed every other shield test
    including this one (#384). A success-path ordering test cannot pin a rollback-path
    ordering property.

    Ordering is recorded from the calls themselves rather than asserted on the lock's
    existence: a lock taken after the probe, or released before the activation, leaves
    exactly the window this closes.

    Ablation: drop the `with` and this fails — `file_lock` is never entered."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    events = []
    real_lock, real_git = install_mod.file_lock, install_mod.git_bytes

    @contextlib.contextmanager
    def spy_lock(path, **kwargs):
        events.append(("lock-enter", path))
        with real_lock(path, **kwargs):
            yield
        events.append(("lock-exit", path))

    def spy_git(worktree, *args):
        events.append(("git", args))
        return real_git(worktree, *args)

    monkeypatch.setattr(install_mod, "file_lock", spy_lock)
    monkeypatch.setattr(install_mod, "git_bytes", spy_git)

    assert _worktree_local_exclude(wt, ["/probe-384"]) is None

    kinds = [kind for kind, _ in events]
    assert kinds.count("lock-enter") == 1 and kinds.count("lock-exit") == 1
    common = Path(git(wt, "rev-parse", "--git-common-dir")).resolve()
    assert events[kinds.index("lock-enter")][1] == common / "bmad-loop-shield.lock"
    probe = next(
        i
        for i, (kind, a) in enumerate(events)
        if kind == "git" and "extensions.worktreeConfig" in a
    )
    activation = next(
        i for i, (kind, a) in enumerate(events) if kind == "git" and "--worktree" in a
    )
    assert kinds.index("lock-enter") < probe
    assert activation < kinds.index("lock-exit")
    # the residue this buys, disclosed in the docs: a zero-length file inside `.git`,
    # so nothing the operator's own `git add -A` can ever see
    lock_file = common / "bmad-loop-shield.lock"
    assert lock_file.is_file() and lock_file.stat().st_size == 0
    assert git(repo, "status", "--short") == ""


def test_shield_degrades_when_the_lock_cannot_be_taken(project, tmp_path, monkeypatch):
    """Taking the lock can fail, and on Windows that is a routine outcome rather than a
    contrived one: POSIX `flock` blocks indefinitely, but `msvcrt.locking` gives up
    after ~10 s and raises `OSError` — and this holder spans ~7 git spawns, each bounded
    by `[limits] git_timeout_s`, so a real contender can outlast it.

    The acquisition's `OSError` is caught at the lock rather than left to the function's
    tail purely so the operator is told which step failed; the tail would return a
    reason too, just not one naming the lock. What must hold either way is that a
    shield that never started leaves NOTHING behind — no permanent repo-format flag, no
    activated pointer.

    Ablation: drop the `except OSError` around the acquisition and this fails — the
    tail's generic "could not update the worktree-local git exclude" reason says
    nothing about a lock."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    @contextlib.contextmanager
    def unavailable(path, **kwargs):
        # the shape `msvcrt.locking` raises when the ~10 s blocking retry runs out
        raise OSError(11, "Resource deadlock avoided")
        yield  # pragma: no cover — unreachable; keeps this a generator function

    monkeypatch.setattr(install_mod, "file_lock", unavailable)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None
    assert "shield lock" in reason and "Resource deadlock avoided" in reason
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    git_dir = Path(git(wt, "rev-parse", "--absolute-git-dir"))
    assert not (git_dir / "config.worktree").exists()  # nothing was activated
    # ...and the reason is honest about the consequence: the shield is off, so the
    # files it would have hidden really are stageable. Reported, never silent.
    (wt / "probe-384").write_text("noise\n", encoding="utf-8")
    assert "probe-384" in git(wt, "status", "--short")


def test_shield_reuses_already_enabled_extension(project, tmp_path, monkeypatch):
    """A repo that already carries the extension is used as found — the second
    isolated run in a repo must not re-assert a permanent format change, and must
    not re-run the refusal gates against a repo whose format it did not change.

    Injected as a hard failure rather than an equality assertion on the shared
    config: `git config` rewriting `true` over `true` leaves the file byte-identical,
    so a bytes comparison would pass with the early return deleted. Forbidding the
    WRITE is the only form of this that bites.

    Ablation: drop the already-true early return in `_shield_enable_worktree_config`
    and this fails — the enable call fires and the fake raises."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    git(repo, "config", "extensions.worktreeConfig", "true")
    real = install_mod.git_bytes

    def no_reenable(worktree, *args):
        # reads of the key must still pass through, or nothing works at all
        if args[:1] == ("config",) and "extensions.worktreeConfig" in args and "--get" not in args:
            raise AssertionError(f"re-enabled an extension already on: {args}")
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", no_reenable)

    assert _worktree_local_exclude(wt, ["/probe-384"]) is None

    assert "/probe-384" in _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()


def test_shield_enables_extension_when_only_the_global_config_claims_it(
    project, tmp_path, monkeypatch
):
    """`extensions.*` is repo-format state git honors ONLY from the repository's own
    config, so the "is it already enabled" question has exactly one legitimate place
    to be asked. Asked unscoped, a `worktreeConfig = true` in the operator's
    ~/.gitconfig answers it — the shield concludes the repo is ready, skips the
    write, and the activation then dies with git's own `--worktree cannot be used
    with multiple working trees` — a repo one write away from being shielded,
    skipped over instead.

    The global value is planted through GIT_CONFIG_GLOBAL, pinned around the shield
    call alone for the reason the XDG test gives at length: an env pin that outlives
    the code under test changes what git thinks of files already checked out.

    It is also the other half of the enable's deferral: moving the enable down must
    not lose it. `test_shield_degrades_when_git_will_not_say_what_the_users_excludes_are`
    proves the flag is absent after a degrade; this proves the reordering did not
    simply stop setting it. Neither alone distinguishes the fix from a deletion.

    Ablation: drop `--file <shared>` from the extension probe and this fails — the
    global value is believed, the extension never reaches the repo config, and the
    activation returns a reason instead of None."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    fake_global = tmp_path / "gitconfig-with-the-extension"
    fake_global.write_text("[extensions]\n\tworktreeConfig = true\n", encoding="utf-8")

    with monkeypatch.context() as pinned:
        pinned.setenv("GIT_CONFIG_GLOBAL", str(fake_global))
        reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is None
    # the repo's OWN format was changed, i.e. the global claim was not mistaken
    # for one about this repository
    assert "worktreeConfig" in (repo / ".git" / "config").read_text(encoding="utf-8")
    # ...and the shield it unlocks actually holds, which is what the unscoped probe
    # cost: without the write above, `config --worktree` cannot store the pointer.
    assert "/probe-384" in _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    (wt / "probe-384").write_text("noise\n", encoding="utf-8")
    assert git(wt, "status", "--short") == ""


def test_shield_seeds_users_excludesfile(project, tmp_path):
    """A worktree-scoped `core.excludesFile` SHADOWS the operator's own — git reads
    the key from the most specific scope that sets it and does not concatenate
    across scopes (verified) — so their patterns are copied into the private file
    when it is created. Without the copy, activating the shield silently un-ignores,
    inside the worktree, everything they ignore globally, and the unit's
    `git add -A` commits it: a shield that creates the leak it exists to plug.

    Asserted through git rather than the file's content alone: the content could be
    right while the activation pointed somewhere else.

    Ablation: make `_shield_inherited_excludes` return "" and this fails —
    `mine.log` comes back untracked in the worktree."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    users = tmp_path / "my-global-ignores"
    users.write_text("mine.log\n", encoding="utf-8")
    git(repo, "config", "core.excludesFile", str(users))

    assert _worktree_local_exclude(wt, ["/probe-384"]) is None

    lines = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert "mine.log" in lines and "/probe-384" in lines
    (wt / "mine.log").write_text("noise\n", encoding="utf-8")
    assert git(wt, "status", "--short") == ""


@pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX-only: Windows strips a trailing space from a filename"
)
def test_shield_seeds_an_excludesfile_whose_path_has_edge_whitespace(project, tmp_path):
    """The same leak as the encoding bug (#384), through the PATH rather than the
    content. A `.strip()` on git's answer destroyed a legal POSIX path — `git config
    --type=path --get` returns leading and trailing whitespace VERBATIM (git writes
    such a value quoted, so it round-trips) — so the stripped path read absent via
    `is_file()`, the seed came back empty, and the activation then SHADOWED the
    excludes it had failed to copy. Silent: `_shield_inherited_excludes` returned empty
    rather than raising, and the caller only journals a non-None reason.

    `-z` is the fix: it terminates the value with NUL, so the path survives whatever
    whitespace it carries.

    One filename covers BOTH sides of the strip — `" my-global-ignores "` has a
    leading and a trailing space — so a half-fix (`rstrip` only, say) still fails.

    Both halves asserted, as in the non-UTF-8 sibling below: the private file's
    content (the mechanism) and git's own answer inside the worktree (the harm).

    Ablation: restore `.strip()` in place of the `-z` split in
    `_shield_inherited_excludes` and this fails — `mine.log` comes back untracked."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    users = tmp_path / " my-global-ignores "
    users.write_text("mine.log\n", encoding="utf-8")
    git(repo, "config", "core.excludesFile", str(users))
    # git really did keep the whitespace, so the seed below has something to lose.
    # Read from the config FILE, not through `git config --get`: conftest's git()
    # strips its stdout, which would defeat the very check being made here.
    assert f'"{users}"' in (repo / ".git" / "config").read_text(encoding="utf-8")

    assert _worktree_local_exclude(wt, ["/probe-384"]) is None

    lines = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert "mine.log" in lines and "/probe-384" in lines
    (wt / "mine.log").write_text("noise\n", encoding="utf-8")
    assert git(wt, "status", "--short") == ""


@pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX-only: a 0xff byte cannot be a Windows filename"
)
def test_shield_preserves_a_non_utf8_excludesfile(project, tmp_path):
    """The regression the bytes conversion fixed (#384): the seed is a VERBATIM BYTE
    COPY, so an operator's excludes file that is not UTF-8 survives it intact.

    A `read_text(encoding="utf-8")` inside a handler naming `UnicodeError` made one
    non-UTF-8 byte anywhere in their file collapse the WHOLE seed to empty — and the
    activation that follows then SHADOWED the excludes it had just failed to copy,
    because git takes `core.excludesFile` from the most specific scope that sets it
    and never concatenates across scopes. So `git add -A` committed a file the
    operator had told git to ignore: the exact leak the seed exists to prevent,
    caused by the seed. An exclude file holds path patterns and POSIX paths are
    arbitrary bytes, so a legacy 8-bit encoding here is ordinary, not exotic.

    Both halves are asserted because either alone would pass against a different
    bug: the private file's BYTES (the mechanism — a lossy copy is still a copy) and
    git's own answer inside the worktree (the harm).

    Ablation: restore `source.read_text(encoding="utf-8")` in
    `_shield_inherited_excludes` and this fails — the seed comes back empty and
    `secret-\\377` shows up untracked in the worktree, ready for `git add -A`."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    users = tmp_path / "my-global-ignores"
    users.write_bytes(b"secret-\xff\nplain.log\n")
    git(repo, "config", "core.excludesFile", str(users))

    assert _worktree_local_exclude(wt, ["/probe-384"]) is None

    assert _wt_private_exclude(wt).read_bytes() == b"secret-\xff\nplain.log\n/probe-384\n"
    (wt / os.fsdecode(b"secret-\xff")).write_text("noise\n", encoding="utf-8")
    (wt / "plain.log").write_text("noise\n", encoding="utf-8")
    assert git(wt, "status", "--short") == ""


def test_shield_degrades_when_the_users_excludesfile_cannot_be_read(project, tmp_path, monkeypatch):
    """An excludes file that EXISTS but cannot be read must skip the shield, not
    activate over patterns it never copied. Absent is silent (the common case, and
    there is nothing to shadow); unreadable is a degrade, because the shadow is real.

    The other half of the bytes conversion, and untested in either direction before it:
    `OSError` was swallowed beside the decode fault, so an EACCES/EIO on their file
    produced the identical silent empty seed — and then the shadow.

    Injected at `Path.read_bytes` rather than `chmod(0o000)`, for a reason the
    assertions depend on: git runs as this same user, so a file WE cannot read is
    one git cannot read either, and "their ignores still apply" — the property that
    makes the shadow a harm — would be untestable. With the fault injected the file
    stays readable to git, so the third assertion is git's own answer. (It also
    sidesteps a root-owned CI runner ignoring the mode bits, the reason the sibling
    write-fault test injects too.)

    The last assertion is the non-vacuity check: without it this passes just as well
    if the shield had silently excluded everything.

    Ablation: put `OSError` back in `_shield_inherited_excludes`'s except tuple and
    this fails — `reason` comes back None, the activation shadows their file, and
    `mine.log` shows up untracked."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    users = tmp_path / "my-global-ignores"
    users.write_text("mine.log\n", encoding="utf-8")
    git(repo, "config", "core.excludesFile", str(users))
    real_read_bytes = Path.read_bytes

    def unreadable(self):
        if self == users:
            raise PermissionError(13, "Permission denied", str(users))
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", unreadable)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    monkeypatch.undo()  # the assertions below do their own file and git I/O
    assert reason is not None and "Permission denied" in reason
    assert not _wt_private_exclude(wt).exists()  # nothing to point a shadowing key at
    (wt / "mine.log").write_text("noise\n", encoding="utf-8")
    (wt / "probe-384").write_text("noise\n", encoding="utf-8")
    status = git(wt, "status", "--short")
    assert "mine.log" not in status  # their ignore was never shadowed
    assert "probe-384" in status  # ...and the shield really was skipped


def test_shield_reseeds_after_an_interrupted_creation(project, tmp_path, monkeypatch):
    """A creation that died between `touch()` and the write must not leave a
    placeholder that the NEXT attempt reads as authoritative.

    `atomic_write_bytes` "leaves the original untouched and removes the temp" — and the
    original here is the zero-byte file `touch()` just made, so an ENOSPC in between
    leaves it behind. That attempt is harmless by itself: the degrade arm returns
    above the `config --worktree`, and an unactivated private exclude does nothing.
    The harm is deferred to the next one — an empty file taken as authoritative skips
    the inherited-excludes seed and THEN activates a shadowing `core.excludesFile`,
    reintroducing through the back door the exact leak
    `test_shield_seeds_users_excludesfile` exists to plug.

    Two attempts against the helper directly, because the engine cannot produce this
    sequence today: every re-mount of a unit path runs `discard_worktree`, whose
    `worktree_prune` deletes the whole per-worktree gitdir — placeholder included —
    and when that best-effort prune fails, `git worktree add` refuses the stale path
    outright and the unit defers before provisioning runs. What this pins is the
    helper's OWN contract, so a future caller cannot inherit the defect. Do not
    "simplify" the size check away on the grounds that nothing reaches it.

    The zero-byte assertion between the attempts is not decoration: without it this
    passes just as well if the first attempt left no file at all, i.e. whenever the
    placeholder this test is about never existed.

    Ablation: restore `existed = exclude.is_file()` and this fails — `mine.log` is
    missing from the private exclude and comes back untracked in the worktree."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    users = tmp_path / "my-global-ignores"
    users.write_text("mine.log\n", encoding="utf-8")
    git(repo, "config", "core.excludesFile", str(users))

    def boom(*a, **kw):
        raise OSError("no space left on device")

    # patched at install's OWN binding, as everywhere else in this file: the write goes
    # through atomic_write_bytes (#375, #384) on an mkstemp fd via os.fdopen, so a
    # Path.write_bytes patch never fires and would pass vacuously. The NAME matters as
    # much as the binding — left pointing at atomic_write_text this patch became a silent
    # no-op and the test failed on the degrade assertion.
    monkeypatch.setattr(install_mod, "atomic_write_bytes", boom)
    assert _worktree_local_exclude(wt, ["/probe-384"]) is not None
    monkeypatch.undo()  # the assertions below do their own file and git I/O
    assert _wt_private_exclude(wt).stat().st_size == 0  # the placeholder touch() left

    assert _worktree_local_exclude(wt, ["/probe-384"]) is None

    lines = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert "mine.log" in lines and "/probe-384" in lines
    (wt / "mine.log").write_text("noise\n", encoding="utf-8")
    assert git(wt, "status", "--short") == ""


def test_shield_reprovision_does_not_duplicate_patterns(project, tmp_path):
    """Provisioning the SAME worktree twice must leave the private exclude
    byte-identical. The dedupe is what makes that true, and it compares the
    already-present lines against the patterns being added — so both sides have to
    be the same type. Left as `str` against a `bytes` set — the shape the bytes
    conversion invites — every pattern reads as absent and is re-appended on
    every single re-provision, growing the file without bound.

    Nothing pinned this before: `test_shield_reseeds_after_an_interrupted_creation`
    does run the helper twice, but the second run sees a ZERO-BYTE file, i.e. the
    create path both times — it never exercises the dedupe at all.

    Through `provision_worktree` rather than the helper, because the real pattern
    set is what a re-provision re-offers, and `on_degraded` is collected so a
    surprise degrade cannot make the two runs match by both doing nothing.

    Ablation: drop the `os.fsencode` and compare `str` patterns against the bytes
    `present` set — this fails, with every tool pattern appearing twice."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    msgs: list[str] = []

    provision_worktree(wt, [get_profile("claude")], repo, on_degraded=msgs.append)
    first = _wt_private_exclude(wt).read_bytes()
    provision_worktree(wt, [get_profile("claude")], repo, on_degraded=msgs.append)

    assert msgs == []
    assert _wt_private_exclude(wt).read_bytes() == first
    lines = first.splitlines()
    assert lines and len(set(lines)) == len(lines)  # nor duplicated within one run


def test_shield_dedupe_does_not_split_on_non_git_line_breaks(project, tmp_path):
    """The dedupe splits the existing content into lines the way GIT does, which is
    the second thing the bytes conversion bought (#384).

    `str.splitlines()` breaks on `\\x0b`, `\\x0c`, `\\x1c`, `\\x1d`, `\\x1e` and
    `\\x85` as well as on newlines; git treats none of those as a line boundary, and
    every one of them is a legal byte in a POSIX filename. So a legitimate pattern
    containing one fragmented into two wrong dedupe keys, the identical pattern then
    read as absent, and it was appended a second time. Splitting the bytes on `\\n`
    keeps every one of those inside its line, which is what git does. (`bytes.splitlines()`
    was the first cure and is close enough for THIS row, since it does not break on
    `\\x0c` either — but it breaks on a lone `\\r`, which git does not, and that is a
    separate fault with its own tests below (#472).)

    Asserted on the bytes rather than through `git status`: the subject is which
    dedupe KEY the pattern produces, and a `\\x0c` in a filename is POSIX-only
    while this fault is not.

    Ablation: restore `set(existing.splitlines())` over decoded text and this fails —
    the seeded pattern fragments into `weird`/`pattern`, the identical pattern reads
    as absent, and the file comes back carrying it twice."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    users = tmp_path / "my-global-ignores"
    users.write_bytes(b"weird\x0cpattern\n")
    git(repo, "config", "core.excludesFile", str(users))

    assert _worktree_local_exclude(wt, ["weird\x0cpattern", "/probe-384"]) is None

    assert _wt_private_exclude(wt).read_bytes() == b"weird\x0cpattern\n/probe-384\n"


def test_shield_dedupe_survives_lone_cr_operator_line(project, tmp_path):
    """A lone `\\r` is CONTENT to git, not a line boundary (#472) — and the dedupe has to
    agree with git or it skips an append the shield needs.

    `bytes.splitlines()` breaks on a bare `\\r`, so an operator line spelled
    `/.claude/skills\\rjunk` — which ignores NOTHING (measured, git 2.55.0) — fragmented
    into a `/.claude/skills` dedupe key. The writer read its own pattern as ALREADY
    PRESENT, declined to append it, and the shield produced a file that does not shield:
    silent, because nothing failed and no degrade reason was reported. The settled-set
    rule cannot save this one — the fragment sits after the last negation, which is
    precisely the window that rule trusts.

    Both halves are asserted and neither substitutes for the other: the exclude's bytes
    say the append happened, and git's own answer says the seeded skills are unstageable.
    A file whose content is right can still be pointed at by nothing.

    Read as BYTES throughout: `Path.read_text()` normalizes a lone `\\r` to `\\n`, which
    would launder the exact byte under test out of the fixture and the assertion alike.

    Ablation (run): restore `lines = existing.splitlines()`. The append assertion is the
    first to fail, on an exclude holding `/.claude/skills\\rjunk` and no plain spelling;
    neutralize that line and THE HARM row fails too, staging the seeded
    `.claude/skills/**/SKILL.md` files. Both were run — the harm is the reason, the
    append assertion is only the earlier symptom."""
    repo = project.project
    claude = get_profile("claude")
    tree = claude.skill_tree
    pattern = os.fsencode(f"/{tree}")
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    users = tmp_path / "my-global-ignores"
    operator = b"!x\n" + pattern + b"\rjunk\n"
    # Non-vacuity, both directions, before anything runs: the fixture really does express
    # the fault. The OLD tokenizer yields the wanted pattern as a settled fragment (so it
    # skips), and the git-faithful one does not (so the append is genuinely owed).
    assert pattern in operator.splitlines()[1:]
    assert pattern not in operator.split(b"\n")
    users.write_bytes(operator)
    git(repo, "config", "core.excludesFile", str(users))

    provision_worktree(wt, [claude], repo)

    assert pattern in _wt_private_exclude(wt).read_bytes().split(b"\n")
    # Non-vacuity: there is something under the tree to leak, so "nothing staged" below
    # is the shield holding rather than an empty directory.
    assert any((wt / tree).rglob("*"))
    # THE HARM, through git's own answer.
    git(wt, "add", "-A")
    staged = git(wt, "diff", "--cached", "--name-only").splitlines()
    assert not [p for p in staged if p.startswith(f"{tree}/")]


def test_shield_dedupe_still_skips_a_settled_effective_line(project, tmp_path):
    """The other direction of the same tokenizer (#472): a line git DOES read as the
    wanted pattern must still dedupe, or every re-provision appends another copy and the
    private exclude grows without bound.

    The fixture is CRLF, which is the half of the tokenizer nothing else pins. Git trims
    exactly ONE trailing `\\r` from an exclude line (measured, 2.55.0: `/hidden\\r\\n`
    ignores `hidden`, `/hidden\\r\\r\\n` does not), so a CRLF `/.claude/skills` line IS the
    wanted pattern and a second copy would be pure noise. An operator on Windows editing
    their global ignores is the ordinary way to arrive here.

    Occurrence-counted rather than compared against a whole expected file: the operator's
    prefix rides along verbatim, and the subject is how many times this one pattern lands.

    Ablation (run): drop the `removesuffix(b"\\r")` — the settled key keeps its `\\r`, the
    pattern reads as absent, and this fails on the count with `/.claude/skills` present
    twice. Note the byte-identical re-provision assertion does NOT redden under it: the
    appended plain-spelled copy dedupes the SECOND run, so the count is what bites."""
    repo = project.project
    claude = get_profile("claude")
    tree = claude.skill_tree
    pattern = os.fsencode(f"/{tree}")
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    users = tmp_path / "my-global-ignores"
    users.write_bytes(b"!x\r\n" + pattern + b"\r\n")
    git(repo, "config", "core.excludesFile", str(users))
    msgs: list[str] = []

    provision_worktree(wt, [claude], repo, on_degraded=msgs.append)
    first = _wt_private_exclude(wt).read_bytes()
    provision_worktree(wt, [claude], repo, on_degraded=msgs.append)

    assert msgs == []
    assert _wt_private_exclude(wt).read_bytes() == first
    # The operator's own line is the only occurrence: the dedupe skipped the append.
    assert first.count(pattern) == 1
    # ... and skipping was SAFE, because that line is effective. Asserted through git,
    # since "present" and "effective" are the two things #384 proved are not the same.
    git(wt, "add", "-A")
    staged = git(wt, "diff", "--cached", "--name-only").splitlines()
    assert not [p for p in staged if p.startswith(f"{tree}/")]


def test_shield_appends_a_pattern_an_inherited_negation_would_cancel(project, tmp_path):
    """A pattern the file already CONTAINS can still be ineffective: gitignore's rule
    is LAST MATCH WINS, so a `!` line below it cancels it (#384).

    The plain set-membership dedupe therefore declined to append the shield's own pattern,
    and the provisioned tool files stayed stageable — SILENTLY, because nothing failed.
    That is why the assertions here go through git rather than through the return value:
    `_worktree_local_exclude` answers None both with the bug and with the fix, so a
    `reason` assertion cannot bite at all — the same shape as a fault-injection test that
    asserts only the reason string.

    The negation need not repeat the positive's spelling — `!.claude/skills` cancels
    `/.claude/skills` too. What does NOT cancel it is a negation leaving the directory
    itself excluded (`!*.md` below it, or `!/.claude`, which re-includes only the parent):
    git never descends into an excluded directory. The fix is deliberately conservative
    across that line, appending a harmless duplicate in those cases rather than
    reimplementing git's matcher, so this test pins the defeating shape only.

    Ablation (run): restore `settled = set(existing.splitlines())` and this fails at the
    status assertion with `?? .claude/skills/tool.md`."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    users = tmp_path / "my-global-ignores"
    users.write_bytes(b"/.claude/skills\n!/.claude/skills\n")
    git(repo, "config", "core.excludesFile", str(users))

    assert _worktree_local_exclude(wt, ["/.claude/skills"]) is None

    # non-vacuity: the operator's negation really did reach the private file, so the
    # fixture expresses the scenario rather than merely naming it
    assert b"!/.claude/skills\n" in _wt_private_exclude(wt).read_bytes()
    # THE HARM, through git's own answer. A substring rather than whole-worktree
    # cleanliness: that form is fragile on Windows CI over unrelated CRLF churn,
    # and the subject here is this one path.
    (wt / ".claude" / "skills").mkdir(parents=True, exist_ok=True)
    (wt / ".claude" / "skills" / "tool.md").write_text("generated\n", encoding="utf-8")
    assert "tool.md" not in git(wt, "status", "--porcelain", "-uall")


def test_shield_seeds_a_relative_excludesfile_resolved_like_git(project, tmp_path, monkeypatch):
    """`--type=path` expands `~` and stops there — a RELATIVE `core.excludesFile`
    comes back from git verbatim. Git resolves such a value against the worktree's
    top level; `Path(value)` resolves it against whatever directory the orchestrator
    happens to have been launched from.

    The miss is silent, which is what makes it worth a test: `is_file()` comes back
    false, the seed returns "", and the activation below then SHADOWS the operator's
    real excludes file — so their patterns stop applying inside the worktree and the
    unit's `git add -A` stages what they told git to ignore.

    `monkeypatch.chdir` is load-bearing, not hygiene. Run from the worktree, the
    unfixed code resolves the same relative path by accident and this test passes
    against the bug it exists to catch.

    Ablation: drop the `is_absolute()` branch and this fails — `mine.log` is missing
    from the private exclude and comes back untracked in the worktree."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    (wt / "ignores").mkdir()
    (wt / "ignores" / "global").write_text("mine.log\n", encoding="utf-8")
    git(repo, "config", "core.excludesFile", "ignores/global")
    # anywhere that is NOT the worktree, and where no `ignores/global` exists
    monkeypatch.chdir(tmp_path)

    assert _worktree_local_exclude(wt, ["/probe-384"]) is None

    lines = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert "mine.log" in lines and "/probe-384" in lines
    (wt / "mine.log").write_text("noise\n", encoding="utf-8")
    # `ignores/` is the fixture's own scaffolding, not the subject — it is untracked
    # either way, so exclude it rather than let it mask the assertion.
    assert "mine.log" not in git(wt, "status", "--short")


def test_shield_seeds_xdg_default_when_unset(project, tmp_path, monkeypatch):
    """With `core.excludesFile` unset git falls back to `$XDG_CONFIG_HOME/git/ignore`
    (gitignore(5)) — a real file on plenty of developer boxes and shadowed just as
    hard. The probe has to reproduce that fallback because git cannot be asked for
    it: `config --get` answers "unset", not "here is the default I would use".

    That is true of the fallback FILE only, and the distinction is load-bearing now
    that the sibling limb depends on it: git CAN be asked where its own `$HOME` is,
    because `--type=path` interpolates a leading `~/` through the same
    `getenv("HOME")`. This limb needs no such probe — `XDG_CONFIG_HOME` is read from
    the same environment git reads it from — but see
    `test_shield_resolves_the_home_fallback_through_git_not_python` for the one that
    does, and why Python's answer is wrong there.

    The environment is pinned three ways, and each one is load-bearing:
    XDG_CONFIG_HOME so the file under test is this test's, GIT_CONFIG_GLOBAL and
    GIT_CONFIG_NOSYSTEM so a developer box whose own `~/.gitconfig` sets
    `core.excludesFile` reaches the fallback branch at all instead of passing
    through the branch above and never testing this one.

    That pinning is scoped to the probe rather than the whole test, because
    switching the system config off mid-test changes what git thinks of files
    already on disk. Git for Windows ships `core.autocrlf = true` in its SYSTEM
    config, so `worktree_add` above checks out CRLF; with `GIT_CONFIG_NOSYSTEM`
    still set, the status below re-reads those same files with autocrlf off and
    every tracked one reads as modified. The env is what the probe needs, not
    what the assertions need — so it ends with the probe.

    Ablation: return "" when the key is unset (drop the XDG branch) and this fails."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    xdg = tmp_path / "xdg"
    (xdg / "git").mkdir(parents=True)
    (xdg / "git" / "ignore").write_text("xdg-ignored.tmp\n", encoding="utf-8")

    with monkeypatch.context() as pinned:
        pinned.setenv("XDG_CONFIG_HOME", str(xdg))
        pinned.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-such-gitconfig"))
        pinned.setenv("GIT_CONFIG_NOSYSTEM", "1")
        assert _worktree_local_exclude(wt, ["/probe-384"]) is None

    assert "xdg-ignored.tmp" in _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    (wt / "xdg-ignored.tmp").write_text("noise\n", encoding="utf-8")
    # The exclude is activated through a worktree-scoped `core.excludesFile`, i.e.
    # repo-local config — so this holds without the env pinning, which is the point.
    assert git(wt, "status", "--short") == ""


def test_shield_resolves_the_home_fallback_through_git_not_python(project, tmp_path, monkeypatch):
    """With `core.excludesFile` AND `XDG_CONFIG_HOME` unset, git's fallback is
    `$HOME/.config/git/ignore` — and WHOSE `$HOME` is a real question. This branch
    used to spell it `Path.home()`, which is wrong on Windows.

    Git resolves it with `getenv("HOME")` on every platform
    (`path.c::xdg_config_home`, semantics unchanged 2.20.0 → 2.55). Python does not:
    `ntpath.expanduser` reads `USERPROFILE` first and never consults `HOME` at all,
    while Git for Windows DERIVES `HOME` in-process (`compat/mingw.c`) preferring
    `HOMEDRIVE`+`HOMEPATH` over `USERPROFILE`. So the two genuinely disagree whenever
    `HOME` is set (Git Bash and MSYS2 set it) or the home share is a network drive.
    The miss is SILENT — the wrong path is simply not a file, so the seed comes back
    empty and the activation then shadows the operator's real global ignores, which
    is #384's own harm reached through the platform split.

    The env makes both halves explicit: `HOME` is the answer git must give,
    `USERPROFILE` the wrong one Windows' Python would give. On POSIX those two agree
    by construction, so the divergence is SIMULATED by pointing `Path.home()` at the
    wrong directory — which is what makes this bite on every platform instead of
    waiting for Windows CI, the way this shield's other platform bugs had to. The
    wrong home carries a real ignore file of its own so that seeding the wrong one is
    distinguishable from seeding nothing.

    Ablation: restore `Path.home() / ".config"` for the no-XDG limb and this fails —
    `home-ignored.tmp` is missing from the private exclude, `wrong-home.tmp` is in
    it, and `git status` stops hiding the file the operator's real home names."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    home = tmp_path / "githome"
    (home / ".config" / "git").mkdir(parents=True)
    (home / ".config" / "git" / "ignore").write_text("home-ignored.tmp\n", encoding="utf-8")
    wrong = tmp_path / "python-home"
    (wrong / ".config" / "git").mkdir(parents=True)
    (wrong / ".config" / "git" / "ignore").write_text("wrong-home.tmp\n", encoding="utf-8")

    with monkeypatch.context() as pinned:
        pinned.delenv("XDG_CONFIG_HOME", raising=False)
        pinned.setenv("HOME", str(home))
        pinned.setenv("USERPROFILE", str(wrong))
        pinned.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-such-gitconfig"))
        pinned.setenv("GIT_CONFIG_NOSYSTEM", "1")
        pinned.setattr(Path, "home", staticmethod(lambda: wrong))
        assert _worktree_local_exclude(wt, ["/probe-384"]) is None

    seeded = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert "home-ignored.tmp" in seeded
    assert "wrong-home.tmp" not in seeded
    # The activation is repo-local config, so this holds with the env restored.
    (wt / "home-ignored.tmp").write_text("noise\n", encoding="utf-8")
    assert "home-ignored.tmp" not in git(wt, "status", "--porcelain", "-uall")


def test_shield_degrades_when_git_will_not_resolve_its_home_directory(
    project, tmp_path, monkeypatch
):
    """A probe that does not ANSWER is not "there is no fallback" — the same
    absent/unknown split this function's docstring is built on, at the newest limb.

    `HOME` unset makes the probe exit 128, and so does a transient fault; git's own
    message is version-dependent, so the two cannot be told apart without asserting
    on wording this suite has already been burned by. Guessing "no fallback" is the
    SILENT direction — seed nothing, then activate over whatever git does read — so
    the non-zero rc is funnelled into `GitError` and the caller degrades with a
    reason instead. The cost is that a genuinely `HOME`-less environment skips the
    shield rather than proceeding, and that direction is reported.

    The flag assertion is the second half: the seed read runs ABOVE the enable, so a
    fault here must leave no permanent repo-format change behind.

    Ablation: return an empty seed instead of raising on the probe's non-zero rc and
    this fails — `reason` comes back None and `git status` stops showing the probe
    file, i.e. the shield reports success while shadowing the operator's excludes."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    real = install_mod.git_bytes
    seen: list[tuple[str, ...]] = []

    def fail_home_probe(worktree, *args):
        # A PREFIX predicate, not tuple membership: the key travels both as the `-c`
        # assignment and as the bare `--get` argument (#384). Recording it is what proves
        # this faulted the probe and not the seed read, whose argv is otherwise
        # byte-identical.
        if any(a.startswith("bmadloop.xdghomeprobe") for a in args):
            seen.append(args)
            return subprocess.CompletedProcess(
                args=list(args),
                returncode=128,
                stdout=b"",
                stderr=b"fatal: failed to expand user dir in: '~/.config/git/ignore'\n",
            )
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", fail_home_probe)

    with monkeypatch.context() as pinned:
        pinned.delenv("XDG_CONFIG_HOME", raising=False)
        pinned.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-such-gitconfig"))
        pinned.setenv("GIT_CONFIG_NOSYSTEM", "1")
        reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert seen, "the fake never saw the home probe — it faulted a different arm"
    assert reason is not None
    assert "could not resolve its own home directory" in reason
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    (wt / "probe-384").write_text("noise\n", encoding="utf-8")
    assert "probe-384" in git(wt, "status", "--porcelain", "-uall")


def _shield_on_reported_git_version(monkeypatch, reported):
    """Answer `git version` with `reported`; every other call reaches the real git.

    The APPDATA arm of `_shield_home_git_ignore` asks git what it IS rather than
    asking the OS what it is running on (#403), so the only thing a test has to fake
    is that one answer — no `sys.platform` patch, and the rest of the shield runs
    against the real repo and the real linked worktree.

    Patches BOTH bindings, like `_shield_on_git` above and for the same reason:
    `install.py` does `from .verify import git_bytes`, which is a name distinct from
    `verify.git_bytes`. The new arm resolves the `install` one while
    `verify.git_below_floor`'s own floor probe resolves the `verify` one, and patching
    either alone leaves the other live — silently, in the direction that fakes
    nothing. Unlike `_shield_on_git` the config write is NOT booby-trapped: these
    tests drive the shield to completion and then read the file it seeded.

    Returns the argv log, so a test can refuse to pass on a fake that was never
    consulted."""
    real = verify.git_bytes
    seen: list[tuple[str, ...]] = []

    def reporting(worktree, *args, timeout_s=None):
        if args == ("version",):
            seen.append(args)
            return subprocess.CompletedProcess(
                args=["git", "version"], returncode=0, stdout=reported.encode(), stderr=b""
            )
        return real(worktree, *args, timeout_s=timeout_s)

    monkeypatch.setattr(verify, "git_bytes", reporting)
    monkeypatch.setattr(install_mod, "git_bytes", reporting)
    return seen


def _appdata_and_home_ignores(tmp_path, *, appdata_shape="file"):
    """A `$HOME` global ignore and (optionally) an `%APPDATA%` one, distinguishable.

    Both carry a pattern of their own so that "seeded the wrong file" and "seeded
    nothing" are different observations — the second is exactly the silent failure
    #403 describes, so a test that cannot tell them apart proves nothing."""
    home = tmp_path / "githome"
    (home / ".config" / "git").mkdir(parents=True)
    (home / ".config" / "git" / "ignore").write_text("home-junk.tmp\n", encoding="utf-8")
    appdata = tmp_path / "appdata"
    # The four shapes git's `lstat` predicate can meet at `%APPDATA%/Git/ignore`. They
    # are NOT interchangeable: git reads a file, silently skips a broken symlink, and
    # dies on a directory, so the shield owes each a different answer.
    if appdata_shape == "directory":
        (appdata / "Git" / "ignore").mkdir(parents=True)
    elif appdata_shape == "broken-symlink":
        (appdata / "Git").mkdir(parents=True)
        (appdata / "Git" / "ignore").symlink_to(tmp_path / "nowhere")
    elif appdata_shape == "file":
        (appdata / "Git").mkdir(parents=True)
        (appdata / "Git" / "ignore").write_text("appdata-junk.tmp\n", encoding="utf-8")
    else:
        assert appdata_shape == "absent", appdata_shape
        appdata.mkdir(parents=True)
    return home, appdata


def _drive_shield(project, tmp_path, monkeypatch, *, reported, appdata_shape="file"):
    """Run the shield over a real worktree against a faked `git version`; return its
    degrade reason (None when it applied) and the private exclude's lines.

    The env is pinned inside a `monkeypatch.context()` because conftest's
    session-scoped `_isolate_ambient_git_ignores` pins `XDG_CONFIG_HOME` for every
    test, and the caller only reaches `_shield_home_git_ignore` when that variable is
    unset AND `core.excludesFile` is unset (which conftest already arranges by
    pointing `GIT_CONFIG_GLOBAL` at a file that does not exist). `GIT_CONFIG_NOSYSTEM`
    is deliberately NOT pinned, for the reason conftest records: it would suppress Git
    for Windows' system `core.autocrlf`. A system-level `core.excludesFile` would send
    the shield down the branch above instead, and every caller here asserts on BOTH a
    pattern that must be seeded and one that must not, so that case fails loudly
    rather than passing vacuously."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    home, appdata = _appdata_and_home_ignores(tmp_path, appdata_shape=appdata_shape)
    seen = _shield_on_reported_git_version(monkeypatch, reported)

    with monkeypatch.context() as pinned:
        pinned.delenv("XDG_CONFIG_HOME", raising=False)
        pinned.setenv("HOME", str(home))
        pinned.setenv("APPDATA", str(appdata))
        reason = _worktree_local_exclude(wt, ["/probe-403"])

    assert seen, "the fake never answered `git version` — the shield read a real one"
    private = _wt_private_exclude(wt)
    lines = private.read_text(encoding="utf-8").splitlines() if private.is_file() else []
    return reason, lines


def _seed_with(project, tmp_path, monkeypatch, *, reported, appdata_shape="file"):
    """`_drive_shield` for the APPLIED case: refuses a degrade, returns the lines."""
    reason, lines = _drive_shield(
        project, tmp_path, monkeypatch, reported=reported, appdata_shape=appdata_shape
    )
    assert reason is None, f"the shield degraded instead of applying: {reason}"
    return lines


def test_shield_prefers_appdata_ignore_on_the_windows_fork(project, tmp_path, monkeypatch):
    """On Git for Windows >= 2.46 the operator's global ignores live at
    `%APPDATA%\\Git\\ignore`, and that is the file the shield must copy (#403).

    The fork patches `xdg_config_home_for` (`git-for-windows/git`, `path.c`) to prefer
    `%APPDATA%/Git/<file>` over the `$HOME/.config/git/<file>` upstream computes,
    whenever the APPDATA one exists — and when BOTH exist it warns that the `$HOME`
    one "was ignored because" the APPDATA one is there. They are alternative
    locations, not a search path.

    PROVENANCE: that is a SOURCE READ of the fork (counted per tag through #403:
    present at 2.46 and 2.55, absent at 2.45 and 2.20, absent upstream), **not a
    measurement**. No Windows machine was available to observe it, and Windows CI
    could not have supplied one either — its runners carry no `%APPDATA%\\Git\\ignore`.
    So this test pins OUR selection logic against a version string we state; it cannot
    and does not claim Git for Windows agrees.

    Both files exist here, which folds the mirror direction in: preferring APPDATA is
    the same assertion as not seeding the `$HOME` file git itself is ignoring. Seeding
    that one would copy patterns git is not applying, and the worktree would
    OVER-ignore — session-created files going silently missing from `git add -A`,
    #384's harm inverted.

    Ablation: delete the whole APPDATA arm and this fails — `home-junk.tmp` is seeded
    and `appdata-junk.tmp` is not, which is the pre-fix behavior exactly."""
    seeded = _seed_with(project, tmp_path, monkeypatch, reported="git version 2.46.0.windows.1\n")

    assert "appdata-junk.tmp" in seeded
    assert "home-junk.tmp" not in seeded


def test_shield_appdata_ignore_needs_the_246_fork(project, tmp_path, monkeypatch):
    """2.45.0.windows.1 is the same FORK without the patch, and it reads `$HOME`.

    The preference arrived at 2.46 (`APPDATA` is absent from `path.c` at
    2.45.0.windows.1 and 2.20.0.windows.1, counted per tag through #403), far above
    this project's own `GIT_FLOOR`. So "APPDATA exists, prefer it" is not enough on
    its own: on an older Git for Windows it would seed a file git is not reading and
    the worktree would over-ignore — the same silent loss the fix exists to stop,
    aimed the other way.

    Ablation: delete the `git_version_at_least` conjunct and this fails —
    `appdata-junk.tmp` is seeded off a fork that never had the patch."""
    seeded = _seed_with(project, tmp_path, monkeypatch, reported="git version 2.45.0.windows.1\n")

    assert "home-junk.tmp" in seeded
    assert "appdata-junk.tmp" not in seeded


def test_shield_appdata_ignore_is_the_forks_not_the_platforms(project, tmp_path, monkeypatch):
    """A current UPSTREAM git ignores `%APPDATA%` however new it is, so the gate reads
    the fork string rather than the platform (#403).

    `APPDATA` appears nowhere in `git/git`'s `path.c` at any version, so 2.55.0
    upstream is above the 2.46 floor and still has no such preference. That is why
    this gate is not `sys.platform == "win32"`: Cygwin, MSYS2 and WSL gits all run on
    Windows hardware and are all upstream builds, and a platform test would hand every
    one of them the wrong file. Asking git what it IS also keeps this test honest —
    it fakes a version string, never a platform, and so it exercises the real code
    path on the box it runs on.

    Ablation: delete the `".windows." in reported` conjunct and this fails —
    `appdata-junk.tmp` is seeded off an upstream git that would never read it."""
    seeded = _seed_with(project, tmp_path, monkeypatch, reported="git version 2.55.0\n")

    assert "home-junk.tmp" in seeded
    assert "appdata-junk.tmp" not in seeded


def test_shield_appdata_ignore_directory_degrades_instead_of_seeding_empty(
    project, tmp_path, monkeypatch
):
    """A DIRECTORY at `%APPDATA%\\Git\\ignore` is selected by git and then UNUSABLE by it,
    so the shield stands down rather than modelling that fatal as an empty seed.

    Git's predicate is `lstat` (`file_exists`, `dir.c`), so `xdg_config_home_for`
    selects a directory exactly as it selects a file. Reading it is where the two part:
    `access(R_OK)` succeeds on a readable directory, so git reaches
    `add_patterns_from_file_1` and dies — "cannot use %s as an exclude file".

    Seeding nothing here would be the WRONG mirror. The shield's activation writes a
    worktree-scoped `core.excludesFile`, which SHADOWS the broken path, so the unit's
    `git add -A` would run happily inside the worktree where the operator's own git
    refuses to run at all — a misconfiguration silently masked, and files staged where
    the unshielded command would have halted. An unusable answer is UNKNOWN, not empty,
    which is the same reading this module already gives an unresolvable `$HOME`.

    PROVENANCE: source read of the fork, as the sibling tests record — the version
    string is faked and nothing here was measured on Windows.

    Ablation: drop the `is_dir()` refusal and this fails — the shield applies, `reason`
    comes back None, and the private exclude carries `/probe-403` with no inherited
    patterns, which is the masked-fatal shape exactly."""
    reason, _lines = _drive_shield(
        project,
        tmp_path,
        monkeypatch,
        reported="git version 2.46.0.windows.1\n",
        appdata_shape="directory",
    )

    assert reason is not None
    assert "is a directory" in reason
    # ...and it named the path, so the operator can find the thing to repair.
    assert str(tmp_path / "appdata") in reason


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_shield_appdata_ignore_broken_symlink_seeds_empty_not_a_refusal(
    project, tmp_path, monkeypatch
):
    """A BROKEN SYMLINK there is selected too, and unlike a directory it must NOT refuse.

    This is the discriminator for the refusal above: git's `lstat` predicate accepts
    both shapes, but its READ path treats them differently. `access(R_OK)` follows the
    link to a missing target, giving `ENOENT`, which `access_error_is_ok` classifies as
    an ignorable missing file — so git prints nothing, loads no patterns, and runs on.

    An empty inherited seed mirrors that precisely, and refusing here instead would
    stand the shield down over a configuration git itself is perfectly happy with. The
    `$HOME` file must not be seeded either: git selected the APPDATA path and is not
    reading `$HOME` at all.

    Ablation: widen the `is_dir()` refusal to any non-regular candidate and this fails —
    the shield degrades over a repo whose git runs fine."""
    reason, lines = _drive_shield(
        project,
        tmp_path,
        monkeypatch,
        reported="git version 2.46.0.windows.1\n",
        appdata_shape="broken-symlink",
    )

    assert reason is None, reason
    assert "home-junk.tmp" not in lines
    assert "appdata-junk.tmp" not in lines
    # ...and the shield still RAN: the inherited seed is empty, not the whole file.
    assert "/probe-403" in lines


def test_shield_appdata_absent_file_keeps_the_home_fallback(project, tmp_path, monkeypatch):
    """`%APPDATA%` set with no `Git/ignore` under it is the ORDINARY case on the fork,
    and it must reach `$HOME` — the preference is conditional on the file existing.

    The `_shield_file_exists` precondition mirrors the fork's own `file_exists` guard:
    git does not prefer a path that is not there, it computes the `$HOME` one instead.
    Dropping it
    would not merely seed the wrong file, it would seed NOTHING — a non-existent
    source reads as an empty seed with `reason is None`, after which the caller
    activates a worktree-scoped `core.excludesFile` that SHADOWS the operator's real
    global ignores. That is #403's own harm, and it is silent.

    Ablation: drop the `_shield_file_exists` precondition and this fails — the arm
    returns the absent candidate, the seed comes back empty, and `home-junk.tmp` is
    missing."""
    seeded = _seed_with(
        project,
        tmp_path,
        monkeypatch,
        reported="git version 2.46.0.windows.1\n",
        appdata_shape="absent",
    )

    assert "home-junk.tmp" in seeded
    assert "/probe-403" in seeded  # ...and the seed is not empty for some other reason


def test_shield_seeds_a_relative_xdg_config_home_resolved_like_git(project, tmp_path, monkeypatch):
    """The relative-path defect of the `core.excludesFile` branch, at the XDG fallback
    branch (#384). This branch exists to REPRODUCE git's fallback, so
    it has to reproduce git's resolution too.

    A relative `XDG_CONFIG_HOME` is invalid per the XDG base-directory spec, which says an
    implementation "should consider the path invalid and ignore it". Git does not ignore
    it: git honors the value and resolves it against the worktree's TOP LEVEL rather than
    cwd — from a SUBDIR, `git -C <wt>/sub` with `XDG_CONFIG_HOME=rel` reads
    `<wt>/rel/git/ignore`, not `<wt>/sub/rel/git/ignore`. So "git ignores an invalid
    value" is the plausible guess this test exists to refute.

    `monkeypatch.chdir` is load-bearing here for the same reason as in the
    `core.excludesFile` sibling: run from inside the worktree, the unfixed code
    resolves the same relative path BY ACCIDENT and passes against the bug.

    The env pinning is scoped to the probe, not the test — `GIT_CONFIG_NOSYSTEM`
    suppresses Git for Windows' `core.autocrlf`, and leaving it set across the status
    below makes every tracked file read as modified.

    Ablation: drop the `is_absolute()` branch from the XDG arm and this fails —
    `xdg-relative.tmp` is missing from the private exclude and comes back visible to
    git in the worktree, which is the harm: the activation shadows the file git really
    reads, so patterns the operator set are switched off inside the unit."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    (wt / "relxdg" / "git").mkdir(parents=True)
    (wt / "relxdg" / "git" / "ignore").write_text("xdg-relative.tmp\n", encoding="utf-8")
    # non-vacuity: the key really is unset, so this run reaches the XDG arm at all
    assert "excludesFile" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    # anywhere that is NOT the worktree, and where no `relxdg/git/ignore` exists
    monkeypatch.chdir(tmp_path)

    with monkeypatch.context() as pinned:
        pinned.setenv("XDG_CONFIG_HOME", "relxdg")
        pinned.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-such-gitconfig"))
        pinned.setenv("GIT_CONFIG_NOSYSTEM", "1")
        assert _worktree_local_exclude(wt, ["/probe-r12"]) is None

    lines = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert "xdg-relative.tmp" in lines and "/probe-r12" in lines
    (wt / "xdg-relative.tmp").write_text("noise\n", encoding="utf-8")
    # THE HARM, in git's own words. One filename rather than whole-worktree
    # cleanliness: `relxdg/` is this fixture's own untracked scaffolding.
    assert "xdg-relative.tmp" not in git(wt, "status", "--short")


def test_shield_honors_an_explicitly_empty_excludesfile(project, tmp_path, monkeypatch):
    """An EXPLICITLY EMPTY `core.excludesFile` is an ANSWER, not an unset key: it is the
    operator saying "no excludes file at all", and git honors that literally — no
    patterns, and NO fallback to `$XDG_CONFIG_HOME/git/ignore`. Reading it as unset
    (#384) imported the XDG file's patterns and ACTIVATED them, which is
    the mirror image of every other finding in this family: instead of shadowing
    patterns it failed to copy it OVER-ignores, so session-created files the operator
    deliberately stopped ignoring go silently missing from the unit's `git add -A` and
    from the story's commit. Same silent-file-loss class as #384 itself, inverted.

    On a fixture built for exactly this, `-z --type=path --get` answers rc 0 with a lone
    NUL, `git check-ignore -v` then exits 1 against a name the XDG file lists, and `git
    status` shows it untracked. The mechanism is in git's source rather than inferred —
    `dir.c::setup_standard_excludes` guards the XDG fallback on `if (!excludes_file)`, a
    NULL POINTER, while an empty value resolves through `interpolate_path("")` to a
    non-NULL empty string, and that guard is unchanged from git 2.20 to current. It is
    undocumented: `core.adoc` says only "Defaults to $XDG_CONFIG_HOME/git/ignore" — the
    same standing as the relative-value behavior the sibling test above pins.

    `GIT_CONFIG_NOSYSTEM` is deliberately NOT pinned, unlike the XDG sibling: a
    repo-LOCAL key already outranks a global one, so there is nothing to suppress, and
    pinning it would suppress Git-for-Windows' `core.autocrlf` and make unrelated
    tracked files read as modified. The assertions name one file each instead of
    demanding whole-worktree cleanliness.

    Ablation: restore `and raw` on the rc branch of `_shield_inherited_excludes` (the
    old condition) and this fails — `xdg-ignored.tmp` is seeded into the private
    exclude and disappears from git's status. Deleting the `if not raw:` arm alone does
    NOT reproduce the bug: `os.fsdecode(b"")` makes `Path(".")`, which resolves to the
    worktree directory and reads `is_file()` false, so the seed comes back empty
    anyway. The defect is the ROUTING of this answer into the XDG branch."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    xdg = tmp_path / "xdg"
    (xdg / "git").mkdir(parents=True)
    (xdg / "git" / "ignore").write_text("xdg-ignored.tmp\n", encoding="utf-8")
    git(repo, "config", "core.excludesFile", "")
    # non-vacuous both ways: git really did write an EMPTY value (not a quoted one, and
    # not a deleted key), and the XDG file it must NOT reach for really does exist and
    # really does carry the pattern the assertions below look for.
    assert re.search(r"excludesFile = *\n", (repo / ".git" / "config").read_text(encoding="utf-8"))
    assert (xdg / "git" / "ignore").read_text(encoding="utf-8") == "xdg-ignored.tmp\n"

    with monkeypatch.context() as pinned:
        pinned.setenv("XDG_CONFIG_HOME", str(xdg))
        assert _worktree_local_exclude(wt, ["/probe-384"]) is None

    lines = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert "xdg-ignored.tmp" not in lines  # switched-off patterns were not imported
    assert "/probe-384" in lines  # ...and the shield's own pattern still is
    (wt / "xdg-ignored.tmp").write_text("noise\n", encoding="utf-8")
    (wt / "probe-384").write_text("noise\n", encoding="utf-8")
    status = git(wt, "status", "--short")
    # THE HARM, in git's own words: the file stays visible to `git add -A`, exactly as
    # it does in the main checkout. The shield did not quietly re-ignore it.
    assert "xdg-ignored.tmp" in status
    assert "probe-384" not in status


def test_shield_config_fault_skips_shield_entirely(project, tmp_path, monkeypatch):
    """When the activation fails, the shield stops there. It must NEVER fall back to
    the repository-wide exclude: that fallback is #384 itself, trading one reported
    degrade for permanent, silent, unreviewable damage to the operator's checkout.

    The fault is name-filtered — only `config --worktree` calls fail — so everything
    before it runs for real and this pins the LAST step rather than a short-circuit
    somewhere earlier. Returned as a non-zero rc rather than raised, because that is
    the shape git actually produces and the shield reads rc, not exceptions.

    Ablation: add any shared-exclude fallback on this path and the last two
    assertions fail."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    shared = repo / ".git" / "info" / "exclude"
    before = shared.read_bytes()
    real = install_mod.git_bytes

    def fail_worktree_writes(worktree, *args):
        if "--worktree" in args:
            return subprocess.CompletedProcess(
                args=["git", *args], returncode=1, stdout=b"", stderr=b"fatal: read-only .git\n"
            )
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", fail_worktree_writes)

    reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None and "read-only .git" in reason
    assert shared.read_bytes() == before
    # and nothing else the MAIN checkout consults changed either: a file created
    # there afterwards is still visible to git
    (repo / "written-after-the-run.tmp").write_text("x\n", encoding="utf-8")
    assert "written-after-the-run.tmp" in git(repo, "status", "--short")


def test_shield_main_checkout_degrades(project):
    """Handed a MAIN checkout there is nothing to scope to — its gitdir IS the
    common dir — so the only exclude file on offer is the shared one. That is the
    #384 write, so the shield refuses and says why rather than falling back.

    Not a hypothetical caller: `provision_worktree` is handed plain directories and
    project roots by tests and by non-isolated paths, and the pre-fix helper wrote
    the repo-wide exclude for every one of them.

    Ablation: restore the common-dir target and this fails — the reason is None and
    `/probe-384` lands in the shared exclude."""
    repo = project.project
    shared = repo / ".git" / "info" / "exclude"
    before = shared.read_bytes()

    reason = _worktree_local_exclude(repo, ["/probe-384"])

    assert reason is not None and "not a linked worktree" in reason
    assert shared.read_bytes() == before


@pytest.mark.skipif(sys.platform == "win32", reason="newline is a legal POSIX path byte")
def test_shield_survives_a_newline_in_the_repository_path(tmp_path):
    """A repository directory carrying a NEWLINE must still get its shield.

    `git rev-parse` separates its answers with a newline, so asking ONE call for both
    `--absolute-git-dir` and `--git-common-dir` read a legal path byte as a record
    delimiter: the two answers below split into FOUR entries and the helper returned
    a degrade instead. Degrading is not a safe default here —
    `provision_worktree` has already copied the tool files by the time the shield runs,
    so the unit's `git add -A` commits them into the story's merge.

    The degrade was also a FALSE one, which is why the assertion that matters is git's
    own answer rather than the private file's content: git honors every step of this at
    such a path. `config --worktree core.excludesFile` round-trips the newline (escaped
    as `\\n` in `config.worktree`) and the pattern then applies.

    A fresh repo rather than the `project` fixture, whose path has no newline. The
    worktree itself may sit at a plain path — the private gitdir inherits the newline
    through the repo, which is where `--absolute-git-dir` picks it up.

    Ablation: ask for both dirs in one `rev-parse` again and this fails on the first
    assertion, with "could not read this worktree's git dirs"."""
    repo = tmp_path / "re\npo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "test@test")
    git(repo, "config", "user.name", "test")
    (repo / "seed.txt").write_text("x\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "seed")
    shared = repo / ".git" / "info" / "exclude"
    before = shared.read_bytes()
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    assert _worktree_local_exclude(wt, ["/probe-384"]) is None

    assert "/probe-384" in _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    (wt / "probe-384").write_text("noise\n", encoding="utf-8")
    assert git(wt, "status", "--short") == ""
    assert shared.read_bytes() == before


# ------------------------------------------------- local exclude, best-effort (issue #359)
#
# The helper's filesystem tail was unguarded while its docstring promised
# best-effort. Faults below the `git rev-parse` call are INJECTED via name-filtered
# monkeypatch (the test_engine.py:1553 pattern), not built for real: this box and
# the 3.13+ legs resolve a real symlink loop without raising, so a hand-built loop
# would false-green. `_worktree_local_exclude` returns None on success AND on the
# expected "git can't be queried" skip; a str is the degrade reason.


def test_worktree_local_exclude_degrades_on_symlink_loop_resolve(project, monkeypatch):
    """A symlink loop under `.resolve()` raises RuntimeError, not OSError, on the
    3.11/3.12 CI legs — so the tail's except tuple must name RuntimeError or the
    fault escapes a function documented as best-effort.

    Both dirs are resolved before they are compared (a symlinked repo path is
    absolute but not canonical, and an unresolved comparison would read a main
    checkout as a linked worktree), so the injected fault fires on the common dir
    every shape has. The `project` MAIN CHECKOUT is the subject only because it
    needs no worktree to mount.

    Not vacuous through the main-checkout refusal that also returns a reason: the
    assertion is on the LOOP's message, which only the propagating fault produces.

    Ablation: drop `RuntimeError` from the tail's except tuple and this fails —
    the RuntimeError propagates out of the call instead of becoming a reason."""
    real_resolve = Path.resolve

    def unresolvable(self, *a, **kw):
        if self.name == ".git":
            raise RuntimeError(f"Symlink loop from {str(self)!r}")
        return real_resolve(self, *a, **kw)

    monkeypatch.setattr(Path, "resolve", unresolvable)

    reason = _worktree_local_exclude(project.project, ["/probe-359"])

    assert reason is not None and "Symlink loop" in reason
    assert str(project.project) in reason  # names WHICH worktree lost its exclude
    exclude = project.project / ".git" / "info" / "exclude"
    assert not exclude.is_file() or "/probe-359" not in exclude.read_text(encoding="utf-8")


def test_worktree_local_exclude_appends_to_a_non_utf8_private_exclude(project, tmp_path):
    """REPURPOSED, and the reversal is the fix (#384). This case used
    to assert that a private exclude which is not UTF-8 DEGRADES the shield away,
    because `read_text` raised UnicodeDecodeError on it. The payload is bytes
    end-to-end now, so those bytes survive untouched *and* the shield still applies
    — strictly better than the old policy, which preserved the file by giving up on
    shielding the worktree at all.

    The legacy bytes are asserted byte-identical in place, as before: rewriting
    someone's legacy-encoded exclude would still be worse than skipping it.

    Ablation: restore `exclude.read_text(encoding="utf-8")` for the re-read and this
    fails — UnicodeDecodeError comes back as a degrade reason and `/probe-359` never
    reaches the file."""
    wt = tmp_path / "wt"
    verify.worktree_add(project.project, wt, "feat", "main")
    exclude = _wt_private_exclude(wt)
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_bytes(b"\xff\xfe legacy-encoded\n")

    assert _worktree_local_exclude(wt, ["/probe-359"]) is None

    assert exclude.read_bytes() == b"\xff\xfe legacy-encoded\n/probe-359\n"
    (wt / "probe-359").write_text("noise\n", encoding="utf-8")
    assert git(wt, "status", "--short") == ""


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="fsencode uses utf-8/surrogatepass on Windows, which encodes any surrogate",
)
def test_worktree_local_exclude_degrades_on_unencodable_pattern(project, tmp_path):
    """RE-POINTED (#384) at the one shape that still raises. The
    encode fault used to be reachable from a real filename: `provision_worktree`
    builds a `seed_globs` pattern via `rel.as_posix()`, a non-UTF-8 name arrived
    surrogate-escaped, and `write_text` could not encode it back. The payload is
    bytes now and `os.fsencode` is surrogateescape's inverse, so THAT name
    round-trips to its exact original bytes and no longer degrades anything —
    `test_shield_preserves_a_non_utf8_excludesfile` covers the improvement.

    What remains is a pattern carrying a surrogate surrogateescape never produces:
    a hand-authored `"\\ud800"` in a config string (`worktree_seed`, a plugin's
    `seed_globs`) rather than a decoded filename. `os.fsencode` rejects it on POSIX,
    because surrogateescape only round-trips \\udc80-\\udcff. Windows is skipped
    rather than adapted: its filesystem codec is utf-8/surrogatepass, which encodes
    every surrogate, so there is no encode fault to pin there at all.

    `"\\udcff"` — what this test used to use — is deliberately NOT the subject any
    more: it is the case that now succeeds.

    Ablation: drop `UnicodeError` from the tail's except tuple and this fails —
    UnicodeEncodeError propagates out of a function contracted never to."""
    pattern = "/vendor/weird-\ud800-name"
    wt = tmp_path / "wt"
    verify.worktree_add(project.project, wt, "feat", "main")

    reason = _worktree_local_exclude(wt, [pattern])

    assert reason is not None and "surrogates not allowed" in reason


def test_worktree_local_exclude_short_write_leaves_exclude_intact(project, tmp_path, monkeypatch):
    """#375: a fault PARTWAY THROUGH the write must leave the operator's exclude
    byte-identical, not truncated. `write_bytes` opens "wb" (truncate-then-write)
    and this is a read-modify-REWRITE carrying their content in `prefix`, so a
    direct write left the file cut mid-content while the reason still said
    "could not update". The harm is the LOST lines, not the surviving tail: a cut
    exclude stops shielding, so the unit's `git add -A` stages the tool files
    provisioning wrote into the story's own commit. (A cut landing on a bare `/`
    is inert — git strips the trailing slash to a zero-length pattern that matches
    nothing, unlike `/*` and `*`, which do blanket.)

    Blast radius is smaller since #384 (the file is this worktree's own, not the
    main repo's shared exclude) but the fault is not: the content carried through
    `prefix` is the operator's global excludes, copied in when the private file was
    created, and a truncation drops however many of them the short write cost.

    The fault is injected at `Path.open`, NOT at `Path.write_bytes`: patching
    write_bytes means the file is never opened, so the truncation cannot happen
    and the test would pass against the very bug it exists to catch. Going
    through the real `open(mode="wb")` is the whole point — that is what
    truncates.

    A real LINKED worktree is the subject: since #384 the tail's write only happens
    for one (a main checkout is refused before it), so a main-checkout subject would
    degrade for the wrong reason without ever reaching the write.

    Ablation: swap `atomic_write_bytes` back to a direct `exclude.write_bytes` and
    this fails — the file comes back truncated. This also pins the guard reaching
    the LAST statement of the tail, not just the early resolve/mkdir steps: drop the
    tail's `try` (or `OSError` from its tuple) and this fails — the OSError
    propagates out of `_worktree_local_exclude`."""
    wt = tmp_path / "wt"
    verify.worktree_add(project.project, wt, "feat", "main")
    exclude = _wt_private_exclude(wt)
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text("# OPERATOR'S OWN\n/secret-local\n", encoding="utf-8")
    before = exclude.read_bytes()

    real_open = io.open

    class ShortWriter:
        def __init__(self, f):
            self._f = f

        def write(self, s):
            self._f.write(s[:8])  # a partial write, then the device gives up
            raise OSError(28, "No space left on device")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._f.close()
            return False

        def __getattr__(self, name):
            return getattr(self._f, name)

    def opener(file, *a, **kw):
        mode = a[0] if a else kw.get("mode", "r")
        handle = real_open(file, *a, **kw)
        # io.open is the ONE seam both shapes share: the fix reaches it through
        # os.fdopen on an mkstemp fd (an int), the ablation through Path.open (a
        # path). Patching either one alone injects into only one of them, so the
        # ablation would silently stop biting.
        if "w" in mode:
            return ShortWriter(handle)
        return handle

    monkeypatch.setattr(io, "open", opener)

    reason = _worktree_local_exclude(wt, ["/probe-359"])

    monkeypatch.undo()
    assert reason is not None and "No space left" in reason
    assert exclude.read_bytes() == before  # untouched, not half-rewritten
    # no scratch file left lying next to it. Globbed, not a fixed name: the
    # helper's temp is uniquely named (mkstemp), so asserting one literal
    # filename is absent would pass no matter what the code did.
    assert [p.name for p in exclude.parent.iterdir()] == ["exclude"]


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only fault: Windows paths are UTF-16, so git cannot emit an undecodable path",
)
def test_worktree_local_exclude_undecodable_git_output_degrades(tmp_path, monkeypatch):
    """#374: the git-query arm used `text=True`, decoding stdout strictly, so a
    repo path with bytes invalid in the locale encoding raised UnicodeDecodeError
    — a type in NEITHER arm's tuple, straight out of a function whose whole
    contract is that it never propagates.

    Driven through a REAL stub `git` on PATH rather than a monkeypatched
    `subprocess.run`. That distinction is the test: replacing subprocess.run
    hands the code bytes directly and never runs the stdlib's decoding at all, so
    such a test passes identically with `text=True` restored — it cannot see the
    bug. Verified: the run-patching version did NOT fail its own ablation.

    Ablation: restore `text=True` on the subprocess call and this fails — the
    UnicodeDecodeError propagates from the arm that promises a silent skip."""
    bin_dir = tmp_path / "stubbin"
    bin_dir.mkdir()
    stub = bin_dir / "git"
    # Emits paths carrying byte 0xff, exactly what a repo whose directory name is
    # not valid UTF-8 makes `git rev-parse` print. Rooted in tmp_path, NOT a
    # literal /tmp: the helper mkdir(parents=True)s the gitdir it is handed, so a
    # hardcoded path would create real directories in the shared system /tmp on
    # every run, outside pytest's cleanup.
    root = os.fsencode(str(tmp_path)) + b"/repo-\377-name/.git"
    gitdir = root + b"/worktrees/wt"  # distinct from the common dir: a LINKED worktree

    # SINGLE-QUOTED into the script. Unquoted, a temp root carrying whitespace (TMPDIR,
    # --basetemp, a username with a space) word-splits into a second printf argument, and
    # `printf '%s\n'` repeats its format per argument — so the helper is handed a path
    # with an embedded NEWLINE and mkdir(parents=True)s it as a sibling of the basetemp
    # pytest reaps — with a spaced --basetemp it leaks such a directory while every
    # assertion still passes.
    def sq(raw):
        return b"'" + raw.replace(b"'", b"'\\''") + b"'"

    # Dispatches on the subcommand, because the shield asks git several questions
    # now and a stub that answered them all identically would not get past the
    # first. `shift 2` drops the `-C <worktree>` every call carries. The version
    # clears the version gate and the extension reads as already enabled, so the stub is
    # never asked to change repo state.
    #
    # `rev-parse` dispatches one level further, on the FLAG, because the shield asks
    # for the two dirs in two calls — a newline is a legal byte in a POSIX path, so it
    # cannot serve as a record separator between them. Answering both here regardless
    # of the flag is what real git does not do, and it would hand the helper one
    # two-line "path" for each dir, making them equal and reading as a main checkout.
    #
    # `core.excludesFile` is asked TWICE, and since #692 the two reads are no longer
    # byte-identical in argv: the seed read asks plainly, the post-activation
    # verification adds `--show-scope`. They are still told apart by STATE below,
    # because that is how real git tells them apart — unset before the activation (git's
    # own rc 1, which sends the seed down its XDG branch) and the activated path after.
    # The `--show-scope` arm is keyed on the flag only so it can answer in the SHAPE
    # that read now parses; it must precede the plain arm, which would otherwise catch
    # it. A stub that answered one way for both would either strand the seed or fail the
    # verification, in each case for a reason having nothing to do with #374.
    #
    # That shape is `scope NUL value`, and the seam NUL is now REQUIRED: without it the
    # verification reads the whole answer as a scope token and degrades as unparseable.
    # So an un-updated stub reds the tail assertion with "could not activate … without
    # naming a scope", which looks like a #374 regression and is not one.
    #
    # No external commands — PATH is replaced below, so `cat` would not resolve;
    # `read`, `printf` and `[` are shell builtins. `printf '\000'` emitting a real NUL is
    # MEASURED, not assumed, on both shells that can be `/bin/sh` where this test runs:
    # bash, and the dash that is `/bin/sh` on the Ubuntu CI runner (measured in
    # ubuntu:22.04 and ubuntu:latest). An earlier version of this comment asserted the
    # opposite — that `\000` through `printf` was not portable here — which the
    # measurement refutes; a shell that did drop it would red this test loudly on that
    # seam, and the fallback is a `#!{sys.executable}` stub. The payload still carries no
    # TRAILING NUL on purpose: the reader splits on the first one and takes what
    # precedes it, so emitting none leaves the whole value.
    activated = os.fsencode(str(tmp_path / "activated"))
    stub.write_bytes(
        b'#!/bin/sh\nshift 2\ncase "$1" in\n'
        b"version) printf 'git version 2.55.0\\n' ;;\n"
        b'rev-parse) case "$2" in\n'
        b"  --absolute-git-dir) printf '%s\\n' " + sq(gitdir) + b" ;;\n"
        b"  *) printf '%s\\n' " + sq(root) + b" ;;\n"
        b"  esac ;;\n"
        b'config) case "$*" in\n'
        b"  *--worktree*) printf '%s' \"$4\" > " + sq(activated) + b" ;;\n"
        b"  *extensions.worktreeConfig*) printf 'true\\n' ;;\n"
        b"  *--show-scope*)\n"
        b"      if [ -f " + sq(activated) + b" ]; then\n"
        b"        printf 'worktree\\000'\n"
        b"        IFS= read -r seen < " + sq(activated) + b'; printf %s "$seen"\n'
        b"      else exit 1 ; fi ;;\n"
        b"  *core.excludesFile*)\n"
        b"      if [ -f " + sq(activated) + b" ]; then\n"
        b"        IFS= read -r seen < " + sq(activated) + b'; printf %s "$seen"\n'
        b"      else exit 1 ; fi ;;\n"
        b"  *) exit 1 ;;\n"
        b"  esac ;;\n"
        b"*) exit 1 ;;\nesac\n"
    )
    stub.chmod(0o755)
    # PATH is REPLACED, not prepended: the stub has to be the only resolvable
    # `git`, or the box's real git answers first with a decodable path and this
    # passes without ever exercising the decode.
    monkeypatch.setenv("PATH", str(bin_dir))
    # the excludes-file seed falls back to the XDG default when the key is unset
    # (which the stub reports); pointed at an empty dir so the runner's own
    # ~/.config/git/ignore cannot leak into the assertion below.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    # must not raise: the contract is best-effort in both arms
    reason = _worktree_local_exclude(tmp_path / "wt", ["/probe-374"])

    assert reason is None or "could not update" in reason
    # The tail actually RAN, against the decoded path. Not decoration: without it this
    # test is vacuous whenever the stub cannot exec — a noexec temp dir (ordinary CI
    # hardening), no /bin/sh, a filesystem that drops the exec bit. subprocess.run then
    # raises OSError, the git-query arm swallows it as the expected skip it is, `reason is
    # None` holds, and the ablation above evaporates with it: at mode 0644 the stub never
    # runs and every assertion above still passes.
    #
    # This also pins containment better than globbing shared /tmp for a leak:
    # that glob is non-recursive and tmp_path sits three levels down, so it
    # could not see this test's own output, while it DID fail for anyone whose
    # box still carried litter from the hardcoded-path version of this test.
    landed = Path(os.fsdecode(gitdir)) / "info" / "exclude"
    assert landed.is_file()
    assert "/probe-374" in landed.read_text(encoding="utf-8")
    # and not in the common dir's exclude, which is where #384 put it
    assert not (Path(os.fsdecode(root)) / "info" / "exclude").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits; Windows has no umask")
def test_worktree_local_exclude_created_exclude_stays_readable(project, tmp_path):
    """An exclude this helper CREATES keeps the mode the `write_text` it replaced
    would have produced, not `mkstemp`'s private 0600 — behavior preservation
    across #375's move to `atomic_write_bytes`, which carries a mode over only when
    the target already EXISTS (its own docstring is explicit that a fresh one gets
    0600). Without the `touch()` the refactor would have narrowed every private
    exclude's mode with nothing recording the change, and the create path is live
    for EVERY worktree since #384, not just a repo whose `.git/info/exclude` is
    missing: the private exclude never exists until the shield writes it.

    The mode itself only matters where another OS user reads the gitdir, and that
    configuration is refused above the lock now (`_shield_shared_repository`), so
    this pins a mode rather than a supported cross-user path. It is still worth
    pinning for the SHAPE of the failure a wrong mode produces: measured, git treats
    an exclude it cannot read as one that is not there — it warns `unable to
    access`, exits 0, and `git add -A` stages the very files the exclude was written
    to shield, with no degrade reason at all, because the write SUCCEEDED.

    The umask is pinned rather than inherited: at the box's own 0077 the ablated
    code produces 0600 too, and the ablation would not bite.

    Ablation: drop the `exclude.touch()` and this fails, reporting 0o600."""
    old_umask = os.umask(0o022)
    try:
        wt = tmp_path / "wt"
        verify.worktree_add(project.project, wt, "feat", "main")
        exclude = _wt_private_exclude(wt)
        exclude.parent.mkdir(parents=True, exist_ok=True)
        assert not exclude.exists()
        # what the replaced write_text would have produced, measured not assumed
        probe = exclude.with_name("umask-probe")
        probe.write_text("x", encoding="utf-8")
        expected = stat.S_IMODE(probe.stat().st_mode)
        probe.unlink()

        assert _worktree_local_exclude(wt, ["/probe-mode"]) is None

        assert stat.S_IMODE(exclude.stat().st_mode) == expected, oct(
            stat.S_IMODE(exclude.stat().st_mode)
        )
    finally:
        os.umask(old_umask)


def test_worktree_local_exclude_non_git_dir_returns_none(tmp_path):
    """Not-a-repo is an EXPECTED skip, not a degradation, and must stay silent —
    while a fault in the tail means "surface it". That is why the two arms cannot
    merge.

    Two corrections to what this comment used to say, both worth keeping straight:
    not-a-repo is not a raised fault at all — `rev-parse` answers rc 128 and the
    silent arm reads that returncode — and the arm's `except` catches `GitError`,
    not `OSError`, since the chokepoint translates a failed spawn before it arrives.

    INVERSE ablation (a negative assertion needs one): make the rev-parse arm
    return a reason string instead of None and this fails."""
    assert _worktree_local_exclude(tmp_path, ["/probe-359"]) is None


def test_worktree_local_exclude_success_returns_none(project, tmp_path):
    """The happy path returns None too — `None` is "nothing to report", not
    "nothing happened": the pattern really lands in the worktree's own exclude,
    and nowhere the main checkout reads."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    shared = repo / ".git" / "info" / "exclude"
    before = shared.read_bytes()

    assert _worktree_local_exclude(wt, ["/probe-359"]) is None

    lines = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert "/probe-359" in lines
    assert shared.read_bytes() == before


def test_provision_worktree_exclude_fault_reports_on_degraded(project, tmp_path, monkeypatch):
    """Provisioning forwards the degrade reason to `on_degraded` and otherwise
    completes. The swallow and the surfacing have to ship together: without this
    call a lost exclude turns a loud crash into a silent `git add -A` that commits
    the tool files into the story's merge.

    Ablation: delete the `on_degraded(reason)` call in `provision_worktree` and
    this fails (`msgs` stays empty)."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    def boom(*a, **kw):
        raise OSError("read-only .git")

    # patched at install's OWN binding: the exclude write goes through atomic_write_bytes
    # (#375, #384), which writes via os.fdopen on an mkstemp fd, so a
    # Path.write_bytes/Path.open patch never fires and would pass vacuously — and so would
    # a patch left on the atomic_write_TEXT this replaced.
    monkeypatch.setattr(install_mod, "atomic_write_bytes", boom)
    msgs: list[str] = []

    provision_worktree(wt, [get_profile("claude")], repo, on_degraded=msgs.append)

    assert len(msgs) == 1 and "read-only .git" in msgs[0]
    # provisioning itself still finished — only the shielding step degraded
    assert (wt / ".claude" / "skills" / "bmad-loop-sweep" / "SKILL.md").is_file()
    assert (wt / ".claude" / "settings.json").is_file()


def test_provision_worktree_non_git_no_degrade_callback(tmp_path):
    """The expected skip must not reach `on_degraded`: many callers provision plain
    non-repo directories, and a degrade event per call would train operators to
    ignore the one that matters.

    INVERSE ablation: make the subprocess arm return a reason string instead of
    None and this fails (`msgs` gets an entry)."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    repo.mkdir()
    msgs: list[str] = []

    provision_worktree(wt, [get_profile("claude")], repo, on_degraded=msgs.append)

    assert msgs == []
    assert (wt / ".claude" / "skills" / "bmad-loop-sweep" / "SKILL.md").is_file()


# ------------------------------------------- the shield runs on the chokepoint (issue #389)
#
# The shield's git used to be a bare `subprocess.run` in this module, so its
# guards caught `subprocess.SubprocessError` and `OSError` — the raw forms of a
# timeout and a failed spawn. Through `verify.git_bytes` neither type ever
# arrives: the chokepoint translates them into `GitError` and its `GitSpawnError`
# subclass first. Every guard was re-derived for that, and these are the tests
# that would have caught leaving one behind. Each injects at the boundary the
# chokepoint actually raises from, which is why the fakes RAISE rather than
# return a non-zero rc — an rc is an answer here, never a fault.


@pytest.mark.parametrize("fault", [verify.GitError, verify.GitSpawnError])
def test_worktree_local_exclude_git_fault_before_answering_is_a_silent_skip(
    project, tmp_path, monkeypatch, fault
):
    """A git that never answered leaves the FIRST arm's contract untouched: silence.
    Both classes are covered because they enter differently — a timeout is raised
    as `GitError` itself, a spawn failure as the `GitSpawnError` subclass — and a
    guard naming only one of them looks correct until the other happens.

    Ablation: narrow the `rev-parse` guard to `subprocess.SubprocessError` (what it
    caught before the chokepoint) and both cases fail — the fault propagates out of
    a function whose whole first arm promises it never will."""
    wt = tmp_path / "wt"
    verify.worktree_add(project.project, wt, "feat", "main")

    def unanswerable(worktree, *args):
        raise fault(f"git {args[0]} did not answer in {worktree}")

    monkeypatch.setattr(install_mod, "git_bytes", unanswerable)

    assert _worktree_local_exclude(wt, ["/probe-389"]) is None


def test_worktree_local_exclude_common_dir_probe_rc_degrades(project, tmp_path, monkeypatch):
    """The SECOND `rev-parse` is past the silent arm: `--absolute-git-dir` has already
    answered, so git has identified the repository and a failure here is a degrade.

    Splitting one combined `rev-parse` into two calls (a newline is a legal byte in a
    POSIX path) let the second call inherit the FIRST call's silent arm. That
    left a shield that was owed, did not happen, and said nothing — after provisioning
    had already copied the files it exists to hide. Both the function's own docstring
    ("a timeout or spawn failure on the FIRST rev-parse ... that scope is the whole of
    it") and `worktree_flow`'s contract ("any fault after that ... is reported to
    on_degraded rather than swallowed") already specified the fix; only the code
    disagreed.

    Name-filtered onto `--git-common-dir` alone, so `--absolute-git-dir` answers for real
    and this pins the boundary BETWEEN the two arms rather than the first arm. If the
    production flag ever changes, this filter stops matching, the shield succeeds, and
    `reason is not None` fails loudly — the opposite polarity to a tripwire that goes
    quiet.

    The stderr detail is asserted, not just non-None: deleting the new arm lets the
    empty stdout fall through to the `could not read this worktree's git dirs` guard,
    which ALSO returns a reason. Asserting only `is not None` would pass against the
    bug.

    Ablation: replace this arm's `return (...)` with `return None`, per the rule that a
    gate whose deletion does not reproduce the bug must be ablated by restoring the OLD
    behavior — deleting it lands on that other guard instead."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    real = install_mod.git_bytes

    def rc_on_common_dir(worktree, *args):
        if args[:2] == ("rev-parse", "--git-common-dir"):
            return subprocess.CompletedProcess(
                args=["git", *args],
                returncode=128,
                stdout=b"",
                stderr=b"fatal: common dir vanished mid-probe\n",
            )
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", rc_on_common_dir)

    reason = _worktree_local_exclude(wt, ["/probe-r11"])

    assert reason is not None
    assert "common dir vanished mid-probe" in reason
    assert "could not name its common dir" in reason


@pytest.mark.parametrize("fault", [verify.GitError, verify.GitSpawnError])
def test_worktree_local_exclude_common_dir_probe_raise_degrades(
    project, tmp_path, monkeypatch, fault
):
    """The raise half of the same boundary, which is the shape that is actually
    reachable.

    A non-zero rc from `--git-common-dir` after `--absolute-git-dir` answered rc 0 has no
    static occupant — a healthy linked worktree answers both rc 0, and an unknown flag is
    ECHOED at rc 0 rather than refused, so "a git too old for the flag" cannot land there
    either. What reaches this boundary is a TRANSIENT fault on the second spawn: the two
    probes are two separate processes, each bounded by `limits.git_timeout_s`. Same
    standing as the guard one function away, and the reason it is worth a guard at all.

    Both classes, because they enter differently — a timeout raises `GitError` itself, a
    spawn failure the `GitSpawnError` subclass. Neither is caught locally: the call sits
    inside the tail's `try`, so the raise is funnelled into a reason there rather than by
    an `except` of its own — enumerating one failure shape at a time is what leaves the
    next one live.

    Ablation: wrap the `--git-common-dir` call in `try: ... except GitError: return
    None`, restoring the earlier structure — both cases then return None."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    real = install_mod.git_bytes

    def raise_on_common_dir(worktree, *args):
        if args[:2] == ("rev-parse", "--git-common-dir"):
            raise fault("git rev-parse was killed mid-probe")
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", raise_on_common_dir)

    reason = _worktree_local_exclude(wt, ["/probe-r11"])

    assert reason is not None
    assert "killed mid-probe" in reason


@pytest.mark.parametrize("fault", [verify.GitError, verify.GitSpawnError])
def test_worktree_local_exclude_git_fault_after_answering_degrades(
    project, tmp_path, monkeypatch, fault
):
    """Once `rev-parse` has answered, the same fault means the opposite thing — the
    shield was owed and did not happen — so it must come back as a reason the
    caller can journal, not as silence.

    Name-filtered onto the activation so everything before it runs for real; that
    is also what makes this the SECOND arm rather than the first.

    THE FLAG ASSERTION IS THE POINT OF THE SECOND HALF. This test injected exactly the
    raised activation fault while asserting only the returned reason — so it sat directly
    on top of a live defect and could not see it: the enable one line above had already
    made a permanent repo-format change, and the raise bypassed the rollback that the
    non-zero-rc arm had. A degrade assertion that stops at the reason string cannot tell a
    clean degrade from one that left state behind.

    Name-filtering on `--worktree` is what keeps this pinned to the ACTIVATION. The
    enable's own raise is a different degrade with its own rollback — see
    `test_shield_rolls_back_an_enable_whose_git_faulted` — so this test no longer covers
    "every way the flag can be left behind", only this one.

    Parametrized over both classes because they enter differently — a timeout is
    raised as `GitError` itself, a spawn failure as the `GitSpawnError` subclass.

    Ablation: drop the `except GitError` around the activation and both cases fail on
    the flag assertion (the fault reaches the tail, which cannot roll back). Note the
    ablation this docstring USED to name — "drop `GitError` from the tail's except
    tuple" — no longer applies here, since the activation's fault is now caught
    locally; the tail's guard is pinned by
    `test_shield_degrades_when_git_will_not_say_what_the_users_excludes_are`."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    real = install_mod.git_bytes

    def fault_on_activation(worktree, *args):
        if "--worktree" in args:
            raise fault("git config timed out after 120s")
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", fault_on_activation)

    reason = _worktree_local_exclude(wt, ["/probe-389"])

    assert reason is not None and "timed out" in reason
    # ...and the permanent format change the enable made one line earlier is gone
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")


@pytest.mark.parametrize("fault", [verify.GitError, verify.GitSpawnError])
def test_shield_degrades_when_git_will_not_say_what_the_users_excludes_are(
    project, tmp_path, monkeypatch, fault
):
    """A git fault reading `core.excludesFile` means we did NOT FIND OUT which file
    applies — and that must skip the shield, not activate over it.

    THIS TEST REVERSES what it once asserted. It used to pin the swallow, on the premise
    that "git unqueryable ⇒ no key to resolve ⇒ nothing to copy" and that skipping was
    "strictly worse than losing the seed". Both halves were wrong:

    - The premise is a false inference. It holds for `rc != 0`, which is an ANSWER
      (an unset key exits 1, and that arm is still correctly silent). A raised fault
      is not an answer, so the code mapped UNKNOWN onto ABSENT.
    - The outcome was never "a lost seed". It was a lost seed PLUS a worktree-scoped
      key that SHADOWS the file the seed failed to read — the compound harm that is the
      bug. Skipping stages a bounded, journaled set of bmad-loop's own files; continuing
      silently un-ignores whatever the operator's personal excludes cover, which is by
      definition what their `.gitignore` does not, and merges it back into their checkout
      as tracked content.

    Assertion 3 is the harm and is why the operator's excludes are planted FIRST: the
    version of this test that pinned the swallow planted none at all, so it could not
    observe the shadow in either direction. Assertion 4 is the non-vacuity check —
    without it this passes just as well if the shield had excluded everything.

    Parametrized because of RE-INTRODUCTION, not coverage: `GitSpawnError` exists so
    callers can tell "git said no" from "the machine is broken", which makes
    `except GitSpawnError: return b""` the most plausible future re-narrowing — and a
    `GitError`-only test would pass against it.

    Ablation: restore `except GitError: return b""` in `_shield_inherited_excludes`
    and both cases fail — on assertion 1 (`reason` comes back None) and again on
    assertion 3 (`mine.log` shows up untracked, the shadow).

    The degrade also costs no PERMANENT repo-format change: `extensions.worktreeConfig`
    is written one line above the activation, never ahead of the seed. Read as TEXT,
    not via `git config --get`: conftest's git() is check=True and an unset key exits 1.
    Ablation: move the enable back above the seed (into `_shield_enable_worktree_config`,
    where it was) and both cases fail on the flag assertion — `worktreeConfig` is in
    the shared config after a degrade that shielded nothing.

    Asserts on "did not answer", NOT "timed out": the latter is a lie for
    `GitSpawnError`, and it is the substring the activation-fault test above already
    asserts, so it could not tell which call faulted."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    users = tmp_path / "my-global-ignores"
    users.write_text("mine.log\n", encoding="utf-8")
    git(repo, "config", "core.excludesFile", str(users))
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    real = install_mod.git_bytes

    def unanswerable_excludes_read(worktree, *args):
        if "core.excludesFile" in args and "--get" in args:
            raise fault(f"git config did not answer in {worktree}")
        return real(worktree, *args)

    # No monkeypatch.undo() below, unlike the read_bytes sibling: this patch is on
    # `install_mod.git_bytes`, while conftest's git() is a bare subprocess.run — so
    # the assertions' own git is untouched.
    monkeypatch.setattr(install_mod, "git_bytes", unanswerable_excludes_read)

    reason = _worktree_local_exclude(wt, ["/probe-389"])

    assert reason is not None and "did not answer" in reason
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    assert not _wt_private_exclude(wt).exists()  # nothing to point a shadowing key at
    (wt / "mine.log").write_text("noise\n", encoding="utf-8")
    (wt / "probe-389").write_text("noise\n", encoding="utf-8")
    status = git(wt, "status", "--short")
    assert "mine.log" not in status  # their ignore was never shadowed — THE HARM
    assert "probe-389" in status  # ...and the shield really was skipped


def test_shield_degrades_when_the_excludes_read_answers_with_a_fault_rc(
    project, tmp_path, monkeypatch
):
    """The sibling above is UNKNOWN arriving as a RAISE; this is UNKNOWN arriving as an
    rc. They are one funnel deliberately: `git_bytes` has exactly these two failure
    shapes, and a fix that enumerates only the shape it was just shown leaves the
    other live.

    rc 1 is the ONLY non-zero rc that means "no such key". Every other one is git saying
    it could not answer, and the `else:` used to route all of them into the XDG fallback —
    seeding ignore patterns the operator never chose for this repository and then
    ACTIVATING them over the file it had failed to read (#384).

    INJECTED rather than provoked from a config value, because the plausible version is
    wrong. `core.excludesFile = ~nosuchuser/ignore` really does make this read exit 128
    (`fatal: failed to expand user dir`) — but git expands that same value while parsing
    core config for any command that sets the repository up, so `rev-parse
    --absolute-git-dir` in the caller fatals identically and the shield silently skips
    ABOVE this branch. Nothing static reaches this arm; its occupants appear between that
    rev-parse and this read, and the repo-scoped lock in between — `flock`, which blocks
    indefinitely on POSIX — is what makes the window wide enough to hold a dotfile sync or
    an NSS/LDAP hiccup.

    Injecting the ANSWER rather than breaking the repository is also what lets the harm
    be asserted through git's own status: the fault clears, the activation does not, so
    what a shielded-over-a-transient worktree would carry is a durable
    `core.excludesFile` shadowing the operator's real excludes with the XDG file's.

    Ablation: replace `elif answer.returncode != 1:` with `elif False:` and this fails —
    the fallback seeds `xdg-ignored.tmp`, the activation succeeds, the reason comes back
    None, and a file the operator can still see in their own checkout goes invisible
    inside the worktree."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    xdg = tmp_path / "xdg"
    (xdg / "git").mkdir(parents=True)
    # non-vacuity: the fallback this must NOT take has a real file with a real pattern
    # behind it, so the assertions below can tell "skipped" from "found nothing".
    (xdg / "git" / "ignore").write_text("xdg-ignored.tmp\n", encoding="utf-8")
    real = install_mod.git_bytes

    def unresolvable_excludes_read(worktree, *args):
        # name-filtered onto the READ (`--get`), never the activation, which also names
        # core.excludesFile — everything else runs for real, so this pins this branch
        # rather than a short-circuit somewhere earlier.
        if "--get" in args and "core.excludesFile" in args:
            return subprocess.CompletedProcess(
                args=["git", *args],
                returncode=128,
                stdout=b"",
                stderr=b"fatal: failed to expand user dir in: '~nosuchuser/ignore'\n",
            )
        return real(worktree, *args)

    monkeypatch.setattr(install_mod, "git_bytes", unresolvable_excludes_read)

    with monkeypatch.context() as pinned:
        pinned.setenv("XDG_CONFIG_HOME", str(xdg))
        reason = _worktree_local_exclude(wt, ["/probe-384"])

    assert reason is not None and "failed to expand user dir" in reason
    assert not _wt_private_exclude(wt).exists()  # nothing to point a shadowing key at
    # ...and no permanent repo-format change was left behind for a shield that never ran
    assert not (Path(git(wt, "rev-parse", "--absolute-git-dir")) / "config.worktree").exists()
    assert "worktreeConfig" not in (repo / ".git" / "config").read_text(encoding="utf-8")
    (wt / "xdg-ignored.tmp").write_text("noise\n", encoding="utf-8")
    (wt / "probe-384").write_text("noise\n", encoding="utf-8")
    status = git(wt, "status", "--short")
    # THE HARM, in git's own words. git is healthy here — the fault was one answer, not
    # a broken repo — so this is exactly what the operator would see once a transient
    # cleared: their own file, still visible, un-shadowed by patterns they never chose.
    assert "xdg-ignored.tmp" in status
    assert "probe-384" in status  # ...and the shield really was skipped


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX /bin/sh stub git")
def test_shield_git_calls_carry_the_locale_pin(project, tmp_path, monkeypatch):
    """`LC_ALL=C` is one of the two things standing outside the chokepoint used to
    cost (the other, the engine-configured timeout, has no observable seam here).
    The shield embeds git's stderr verbatim in its degrade reasons, so without the
    pin those reasons are whatever language the operator's box speaks — and #236
    exists because a translated git message had already been misread once.

    Recorded from a real child process rather than asserted on the argv: the pin is
    an `env=` on the spawn, so only the child can testify that it arrived.

    The ambient `LC_ALL` is deliberately set to something else first — without that
    the recorded value could be "C" because the runner's box already said so, and
    the ablation below would pass.

    Ablation: spawn with a bare `subprocess.run` (no `env=`) and this fails — the
    stub records `en_US.UTF-8`."""
    bin_dir = tmp_path / "stubbin"
    bin_dir.mkdir()
    seen = tmp_path / "locale-seen"
    stub = bin_dir / "git"
    # shlex.quote, for the reason the `sq()` helper further up exists: unquoted, a temp
    # root carrying whitespace (a spaced `--basetemp`, or TMPDIR) word-splits this
    # redirect, so the stub appends to the wrong path and leaks a stray file outside the
    # basetemp pytest reaps (#384).
    stub.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "${{LC_ALL-<unset>}}" >> {shlex.quote(str(seen))}\nexit 1\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")

    # rc 1 from the stub is the "not a repo" answer, i.e. the silent skip — all
    # this test needs is that one call was spawned at all.
    assert _worktree_local_exclude(tmp_path / "wt", ["/probe-389"]) is None

    # non-empty is itself an assertion: an unexecutable stub would leave no file,
    # and every claim below would hold vacuously.
    recorded = seen.read_text(encoding="utf-8").split()
    assert recorded and set(recorded) == {"C"}


# ----------------------------------------------------------------- hookless profiles


def test_install_into_hookless_skips_hook_registration(tmp_path, capsys):
    """A hookless profile (opencode-http) gets skills but never a hook config —
    there is nothing to register for an HTTP/SSE-transport adapter."""
    assert install_into(tmp_path, clis=("opencode-http",)) == 0
    for skill in MODULE_SKILLS:
        assert (tmp_path / ".claude" / "skills" / skill / "SKILL.md").is_file()
    assert not (tmp_path / ".claude" / "settings.json").exists()
    assert "no hooks needed (opencode-http)" in capsys.readouterr().out


def test_install_resolves_opencode_alias(tmp_path):
    assert install_into(tmp_path, clis=("opencode",)) == 0
    assert (tmp_path / ".claude" / "skills" / "bmad-loop-sweep" / "SKILL.md").is_file()
    assert not (tmp_path / ".claude" / "settings.json").exists()


def test_provision_worktree_hookless_skips_hook_merge(tmp_path):
    """Worktree provisioning for a hookless profile lays down the skill tree but
    writes no hook config (and still nothing into the worktree's .bmad-loop/)."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    opencode = get_profile("opencode-http")
    provision_worktree(wt, [opencode], repo)

    for skill in MODULE_SKILLS:
        assert (wt / opencode.skill_tree / skill / "SKILL.md").is_file()
    assert not (wt / ".claude" / "settings.json").exists()
    assert not (wt / ".bmad-loop").exists()


def test_provision_worktree_hookless_exclude_has_no_bare_slash(project, tmp_path):
    """A hookless profile has config_path == "", which must not reach the exclude
    as a bare "/". That pattern is INERT rather than dangerous — git strips the
    trailing slash to a zero-length pattern matching nothing, unlike "/*" or "*",
    which do blanket — so what this pins is that a profile
    with nothing to shield contributes no line at all. Only the skill tree is
    shielded."""
    repo = project.project
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")

    shared = repo / ".git" / "info" / "exclude"
    before = shared.read_bytes()

    provision_worktree(wt, [get_profile("opencode-http")], repo)

    lines = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert "/.claude/skills" in lines
    assert "/" not in lines
    assert shared.read_bytes() == before


# ----------------------------------------------------------------- seed_globs (engine plugin)


def test_provision_worktree_seed_globs_copies_matching_tree(tmp_path):
    """A glob pattern expands against the main repo; every match is copied into
    the worktree (this is how an engine plugin's MCP skill dirs reach a worktree)."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    skills = repo / ".claude" / "skills"
    (skills / "gameobject-create").mkdir(parents=True)
    (skills / "gameobject-create" / "SKILL.md").write_text("tool", encoding="utf-8")
    (skills / "scene-open").mkdir(parents=True)
    (skills / "scene-open" / "SKILL.md").write_text("tool", encoding="utf-8")

    provision_worktree(wt, [], repo, seed_globs=[".claude/skills/*"])

    assert (wt / ".claude" / "skills" / "gameobject-create" / "SKILL.md").read_text() == "tool"
    assert (wt / ".claude" / "skills" / "scene-open" / "SKILL.md").read_text() == "tool"


def test_provision_worktree_seed_globs_skip_existing_and_noop_when_unmatched(tmp_path):
    """Glob seeding never clobbers a match already in the worktree, and an empty
    expansion writes nothing."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    src = repo / ".claude" / "skills" / "ping"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text("FROM_REPO", encoding="utf-8")
    dst = wt / ".claude" / "skills" / "ping"
    dst.mkdir(parents=True)
    (dst / "SKILL.md").write_text("IN_WORKTREE", encoding="utf-8")

    # one matching dir already present, plus a pattern that matches nothing
    provision_worktree(wt, [], repo, seed_globs=[".claude/skills/*", ".mcp/*"])

    assert (dst / "SKILL.md").read_text() == "IN_WORKTREE"  # not clobbered


def test_provision_worktree_seed_globs_shielded_in_local_exclude(project, tmp_path):
    """Glob-seeded paths join the worktree's local git exclude alongside seed_files,
    so a project that doesn't gitignore its skill tree won't stage them."""
    repo = project.project
    skill = repo / ".claude" / "skills" / "tests-run"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("tool", encoding="utf-8")
    wt = tmp_path / "wt"
    verify.worktree_add(repo, wt, "feat", "main")
    shared = repo / ".git" / "info" / "exclude"
    before = shared.read_bytes()

    provision_worktree(wt, [get_profile("claude")], repo, seed_globs=[".claude/skills/*"])

    assert (wt / ".claude" / "skills" / "tests-run" / "SKILL.md").is_file()
    exclude = _wt_private_exclude(wt).read_text(encoding="utf-8").splitlines()
    assert "/.claude/skills/tests-run" in exclude
    assert git(wt, "status", "--short", "--", ".claude/skills/tests-run") == ""
    assert shared.read_bytes() == before


# ----------------------------------------------------------------- seed file modes (issue #126)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX exec bits")
def test_provision_worktree_seed_preserves_exec_bit(tmp_path):
    """A seeded executable (vendor/bin/*) keeps +x in the worktree — a byte-only
    copy would strip the mode and the first verify command dies rc=127."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    tool = repo / "vendor" / "bin" / "tool"
    tool.parent.mkdir(parents=True)
    tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    tool.chmod(0o755)

    provision_worktree(wt, [], repo, seed_files=["vendor/bin/tool"])

    assert (wt / "vendor" / "bin" / "tool").stat().st_mode & 0o111


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX exec bits")
def test_provision_worktree_seed_globs_preserve_exec_bit(tmp_path):
    """Exec bits survive the recursive directory walk of a glob-seeded tree."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    tool = repo / "node_modules" / ".bin" / "eslint"
    tool.parent.mkdir(parents=True)
    tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    tool.chmod(0o755)

    provision_worktree(wt, [], repo, seed_globs=["node_modules/*"])

    assert (wt / "node_modules" / ".bin" / "eslint").stat().st_mode & 0o111


# ------------------------------------------------ provisioning filesystem totality


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_walk_yields_an_unlistable_directory_as_a_named_leaf(tmp_path):
    from bmad_loop.install import _walk_traversable_files

    root = tmp_path / "tree"
    locked = root / "locked"
    locked.mkdir(parents=True)
    (locked / "deep.md").write_text("deep\n", encoding="utf-8")
    (root / "sibling.md").write_text("sibling\n", encoding="utf-8")
    locked.chmod(0o000)
    try:
        walked = dict(_walk_traversable_files(root))
    finally:
        locked.chmod(0o755)

    assert sorted(walked) == ["locked", "sibling.md"]
    assert walked["locked"].is_dir()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_walk_yields_names_below_a_listable_but_unsearchable_directory(tmp_path):
    from bmad_loop.install import _walk_traversable_files

    root = tmp_path / "tree"
    listable = root / "listable"
    listable.mkdir(parents=True)
    (listable / "deep.md").write_text("deep\n", encoding="utf-8")
    (root / "sibling.md").write_text("sibling\n", encoding="utf-8")
    listable.chmod(0o444)
    try:
        rels = sorted(rel for rel, _ in _walk_traversable_files(root))
    finally:
        listable.chmod(0o755)

    assert rels == ["listable/deep.md", "sibling.md"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_total_probes_keep_the_refusal_asymmetry(tmp_path):
    from bmad_loop.install import _is_dir, _is_file

    child = tmp_path / "unsearchable" / "child.md"
    child.parent.mkdir()
    child.write_text("child\n", encoding="utf-8")
    child.parent.chmod(0o444)
    try:
        assert _is_dir(child) is True
        assert _is_file(child) is False
    finally:
        child.parent.chmod(0o755)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_is_dir_reasks_a_python_314_false_probe(tmp_path, monkeypatch):
    from bmad_loop.install import _is_dir

    child = tmp_path / "unsearchable" / "child.md"
    child.parent.mkdir()
    child.write_text("child\n", encoding="utf-8")
    child.parent.chmod(0o444)
    try:
        with pytest.raises(PermissionError):
            child.stat()
        monkeypatch.setattr(Path, "is_dir", lambda self: False)
        assert _is_dir(child) is True
        assert _is_dir(tmp_path / "absent") is False
    finally:
        child.parent.chmod(0o755)


@pytest.mark.parametrize(
    ("fault_errno", "expected"),
    [
        (errno.ENOENT, False),
        (errno.ENOTDIR, False),
        (errno.EBADF, False),
        (errno.ELOOP, False),
        (errno.EACCES, True),
        (errno.EIO, True),
    ],
)
def test_probe_refused_distinguishes_absence_from_refusal(monkeypatch, fault_errno, expected):
    from bmad_loop.install import _probe_refused

    def refused(_self):
        raise OSError(fault_errno, os.strerror(fault_errno))

    monkeypatch.setattr(Path, "stat", refused)
    assert _probe_refused(Path("probe")) is expected


@pytest.mark.parametrize("fault_winerror", [21, 123, 1921])
def test_probe_refused_recognizes_windows_absence_codes(fault_winerror):
    from bmad_loop.install import _probe_refused

    class FaultPath(type(Path())):
        def stat(self, *args, **kwargs):
            fault = OSError(errno.EIO, os.strerror(errno.EIO))
            fault.winerror = fault_winerror
            raise fault

    assert _probe_refused(FaultPath("probe")) is False


def test_probe_refused_is_total_for_non_paths_and_invalid_paths():
    from bmad_loop.install import _probe_refused

    assert _probe_refused(object()) is False
    assert _probe_refused(Path("embedded\0nul")) is False


def test_is_dir_keeps_an_absent_path_false(tmp_path):
    from bmad_loop.install import _is_dir

    assert _is_dir(tmp_path / "absent") is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_walk_terminates_a_symlink_cycle(tmp_path):
    from bmad_loop.install import _walk_traversable_files

    root = tmp_path / "tree"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "render_skill.py").write_text("renderer\n", encoding="utf-8")
    (scripts / "loop").symlink_to(root, target_is_directory=True)

    assert [rel for rel, _ in _walk_traversable_files(root)] == ["scripts/render_skill.py"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_walk_keeps_sibling_symlinks_to_one_shared_tree(tmp_path):
    from bmad_loop.install import _walk_traversable_files

    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "tool.py").write_text("tool\n", encoding="utf-8")
    root = tmp_path / "tree"
    root.mkdir()
    (root / "first").symlink_to(shared, target_is_directory=True)
    (root / "second").symlink_to(shared, target_is_directory=True)

    assert [rel for rel, _ in _walk_traversable_files(root)] == [
        "first/tool.py",
        "second/tool.py",
    ]


@pytest.mark.parametrize(
    "resolve_fault",
    [pytest.param(OSError(0, "walk refusal"), id="oserror"), *NUL_PATH_RESOLVE_FAULTS],
)
def test_walk_resolution_refusal_obeys_the_existing_suppression_split(
    tmp_path, monkeypatch, resolve_fault
):
    """Cycle-key uncertainty is a named leaf only for observation/copy walks.

    Ablation: delete the cycle-key resolution guard and the suppressing walk raises
    instead of yielding ``refused``; forcing suppression in both arms makes the
    repair walk fail to re-raise the original provider ``OSError``.
    """
    from bmad_loop.install import _walk_traversable_files

    root = tmp_path / "tree"
    refused = root / "refused"
    refused.mkdir(parents=True)
    (refused / "hidden.md").write_text("hidden\n", encoding="utf-8")
    (root / "sibling.md").write_text("sibling\n", encoding="utf-8")
    refuse_to_resolve(monkeypatch, refused, error=resolve_fault)

    walked = dict(_walk_traversable_files(root, _suppress_errors=True))
    assert sorted(walked) == ["refused", "sibling.md"]
    assert walked["refused"] == refused

    with pytest.raises(type(resolve_fault)) as excinfo:
        list(_walk_traversable_files(root, _suppress_errors=False))
    assert excinfo.value.args == resolve_fault.args


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_guarded_copy_treats_a_dangling_destination_leaf_as_occupied(tmp_path):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir()
    wt.mkdir()
    source = repo / "source.txt"
    source.write_text("source\n", encoding="utf-8")
    stray = wt / "stray.txt"
    destination = wt / "destination.txt"
    destination.symlink_to(stray)

    copied = _copy_traversable(source, destination, worktree=wt, repo_root=repo)

    assert copied is False
    assert destination.is_symlink()
    assert not stray.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_guarded_copy_degrades_a_dangling_destination_parent(tmp_path):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir()
    wt.mkdir()
    source = repo / "source.txt"
    source.write_text("source\n", encoding="utf-8")
    missing = wt / "missing-parent"
    (wt / "linked-parent").symlink_to(missing, target_is_directory=True)

    copied = _copy_traversable(
        source,
        wt / "linked-parent" / "destination.txt",
        worktree=wt,
        repo_root=repo,
    )

    assert copied is False
    assert not missing.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_guarded_copy_skips_an_unreadable_file_and_keeps_its_sibling(tmp_path):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    source = repo / "source"
    source.mkdir(parents=True)
    (source / "readable.txt").write_text("readable\n", encoding="utf-8")
    locked = source / "locked.txt"
    locked.write_text("locked\n", encoding="utf-8")
    locked.chmod(0o000)
    try:
        copied = _copy_traversable(
            source,
            wt / "destination",
            worktree=wt,
            repo_root=repo,
        )
    finally:
        locked.chmod(0o644)

    assert copied is True
    assert (wt / "destination" / "readable.txt").read_text() == "readable\n"
    assert not (wt / "destination" / "locked.txt").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_guarded_copy_does_not_materialize_an_unlistable_source_directory(tmp_path):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    source = repo / "source"
    locked = source / "locked"
    locked.mkdir(parents=True)
    (locked / "deep.txt").write_text("deep\n", encoding="utf-8")
    (source / "sibling.txt").write_text("sibling\n", encoding="utf-8")
    locked.chmod(0o000)
    try:
        _copy_traversable(
            source,
            wt / "destination",
            worktree=wt,
            repo_root=repo,
        )
    finally:
        locked.chmod(0o755)

    assert not (wt / "destination" / "locked").exists()
    assert (wt / "destination" / "sibling.txt").is_file()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_guarded_copy_accepts_a_read_only_searchable_source_directory(tmp_path):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    source = repo / "source"
    readonly = source / "readonly"
    readonly.mkdir(parents=True)
    (readonly / "child.txt").write_text("child\n", encoding="utf-8")
    readonly.chmod(0o555)
    try:
        copied = _copy_traversable(
            source,
            wt / "destination",
            worktree=wt,
            repo_root=repo,
        )
    finally:
        readonly.chmod(0o755)

    assert copied is True
    assert (wt / "destination" / "readonly" / "child.txt").is_file()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_no_clobber_prunes_a_source_directory_before_enumerating_it(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "child.txt").write_text("child\n", encoding="utf-8")
    destination = tmp_path / "destination"
    destination.write_text("KEEP\n", encoding="utf-8")
    source.chmod(0o000)
    try:
        copied = _copy_traversable(source, destination, skip_existing=True)
    finally:
        source.chmod(0o755)

    assert copied is False
    assert destination.read_text() == "KEEP\n"


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_guarded_copy_refuses_a_source_child_escaping_the_repo(tmp_path):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    source = repo / "source"
    source.mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")
    (source / "escaped.txt").symlink_to(outside)

    _copy_traversable(
        source,
        wt / "destination",
        worktree=wt,
        repo_root=repo,
    )

    assert not (wt / "destination" / "escaped.txt").exists()
    assert outside.read_text() == "outside\n"


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_guarded_copy_refuses_a_destination_tree_escaping_the_worktree(tmp_path):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    source = repo / "source"
    source.mkdir(parents=True)
    (source / "child.txt").write_text("child\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    wt.mkdir()
    (wt / "destination").symlink_to(outside, target_is_directory=True)

    copied = _copy_traversable(
        source,
        wt / "destination",
        worktree=wt,
        repo_root=repo,
    )

    assert copied is False
    assert list(outside.iterdir()) == []


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFOs")
def test_guarded_copy_filters_a_fifo_before_materializing_its_parent(tmp_path):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir()
    source = repo / "pipe.md"
    os.mkfifo(source)

    copied = _copy_traversable(
        source,
        wt / "nested" / "pipe.md",
        worktree=wt,
        repo_root=repo,
    )

    assert copied is False
    assert not (wt / "nested").exists()


def test_copy_traversable_zip_source_copies_content(tmp_path):
    """The zip-import fallback: a zipfile.Path source has no .stat(), so the
    copy must stay content-only and not crash (the docstring's contract)."""
    zf_path = tmp_path / "pkg.zip"
    with zipfile.ZipFile(zf_path, "w") as zf:
        zf.writestr("pkg/skill/SKILL.md", "tool")
    dst = tmp_path / "out"

    _copy_traversable(zipfile.Path(zf_path, "pkg/"), dst)

    assert (dst / "skill" / "SKILL.md").read_text() == "tool"


def test_copy_traversable_skip_existing_holds_on_zip_source(tmp_path):
    """`skip_existing` guards the zip-import branch too, not just the copy2 one:
    an existing destination file survives while its absent sibling is written."""
    zf_path = tmp_path / "pkg.zip"
    with zipfile.ZipFile(zf_path, "w") as zf:
        zf.writestr("pkg/skill/SKILL.md", "FROM_ZIP")
        zf.writestr("pkg/skill/EXTRA.md", "FROM_ZIP")
    dst = tmp_path / "out"
    (dst / "skill").mkdir(parents=True)
    (dst / "skill" / "SKILL.md").write_text("ON_DISK", encoding="utf-8")

    assert _copy_traversable(zipfile.Path(zf_path, "pkg/"), dst, skip_existing=True) is True

    assert (dst / "skill" / "SKILL.md").read_text() == "ON_DISK"  # untouched
    assert (dst / "skill" / "EXTRA.md").read_text() == "FROM_ZIP"


def test_copy_traversable_skip_existing_reports_total_noop(tmp_path):
    """Nothing left to copy -> False, which is how a seed entry that copied nothing
    is still told apart from one that partially seeded."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    (src / "d").mkdir(parents=True)
    (src / "d" / "f.txt").write_text("FROM_SRC", encoding="utf-8")
    (dst / "d").mkdir(parents=True)
    (dst / "d" / "f.txt").write_text("ON_DISK", encoding="utf-8")

    assert _copy_traversable(src, dst, skip_existing=True) is False
    assert (dst / "d" / "f.txt").read_text() == "ON_DISK"


def test_copy_traversable_records_the_paths_it_actually_wrote(tmp_path):
    """`copied_paths` answers per PATH what the boolean only answers per CALL.

    That gap is the whole reason for the parameter: under `skip_existing` a True
    result means "at least one descendant landed", so a caller asking whether one
    NAMED path was copied cannot read it off the boolean — and cannot read it off the
    entry either, since the skipped child and the written one live under the same
    directory. `provision_worktree` reads this to name the source of an unparseable
    hook config, where inferring from the parent blames a file that supplied nothing
    (#592). The list is append-only and the boolean stays exactly `bool(record)`.

    Ablation: drop the `copied_paths.append(target)` in the file leg and the first
    scenario reddens; drop the one in `visit_dir` and the second does."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    (src / "d").mkdir(parents=True)
    (src / "d" / "kept.txt").write_text("FROM_SRC", encoding="utf-8")
    (src / "d" / "new.txt").write_text("FROM_SRC", encoding="utf-8")
    (dst / "d").mkdir(parents=True)
    (dst / "d" / "kept.txt").write_text("ON_DISK", encoding="utf-8")

    record: list[Path] = []
    assert _copy_traversable(src, dst, skip_existing=True, copied_paths=record) is True

    # the occupied sibling is absent from the ledger the True result covers
    assert record == [dst / "d" / "new.txt"]
    assert (dst / "d" / "kept.txt").read_text(encoding="utf-8") == "ON_DISK"

    # nothing left to copy -> False AND an untouched list: the two agree
    again: list[Path] = []
    assert _copy_traversable(src, dst, skip_existing=True, copied_paths=again) is False
    assert again == []

    # a fresh destination records the directories it creates as well as the files
    fresh = tmp_path / "fresh"
    made: list[Path] = []
    assert _copy_traversable(src, fresh, skip_existing=True, copied_paths=made) is True
    assert made == [
        fresh,
        fresh / "d",
        fresh / "d" / "kept.txt",
        fresh / "d" / "new.txt",
    ]


def test_copy_traversable_records_a_file_a_failed_copy2_left_behind(tmp_path, monkeypatch):
    """`shutil.copy2` is `copyfile` FOLLOWED BY `copystat`, so a destination that
    refuses the utime/chmod raises with the bytes already fully written — measured,
    not assumed: the probe below leaves the complete content on disk.

    Degrading that to "nothing happened" would under-report a file the run really did
    write: the entry reads as a no-op seed and loses its `git add -A` shield, and its
    provenance is missing, so an unparseable hook config seeding supplied would be
    blamed on the branch (#592). Deleting the survivor is the wrong repair in the
    other direction — the CONTENT copied fine and only its metadata was refused, so
    dropping it recreates the absent-config stall (#471).

    Only reachable through the degrading `worktree=` leg; with no worktree the
    OSError re-raises and nothing is recorded either way.

    Ablation: restore the bare `continue` in the `except OSError` and this reddens on
    the boolean, as does
    `test_provision_worktree_refusal_survives_a_failed_copy2_on_the_seeded_config`."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()  # pre-made, so the result is about the FILE leg and not a new directory
    (src / "settings.json").write_text("REAL BYTES", encoding="utf-8")

    def refuse_metadata(*_args, **_kwargs):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(shutil, "copystat", refuse_metadata)

    record: list[Path] = []
    assert _copy_traversable(src, dst, worktree=tmp_path, copied_paths=record) is True

    landed = dst / "settings.json"
    assert landed.read_text(encoding="utf-8") == "REAL BYTES"  # the bytes really landed
    assert record == [landed]  # so the ledger the True result covers names them


def test_copy_traversable_ignores_a_target_a_failed_copy_never_created(tmp_path, monkeypatch):
    """The other side of the same branch: when the copy leaves NOTHING at the
    destination the entry is still a no-op, so the survivor check cannot be a blanket
    "an OSError counts anyway".

    `copyfile` itself failing is the ordinary shape — an unreadable source, a full
    disk — and it writes no destination.

    Ablation: drop the `if not _occupied(target)` guard so every OSError counts, and
    this reddens on both assertions."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()  # same isolation as the row above: the FILE leg is what is graded
    (src / "settings.json").write_text("REAL BYTES", encoding="utf-8")

    def refuse_copy(*_args, **_kwargs):
        raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(shutil, "copy2", refuse_copy)

    record: list[Path] = []
    assert _copy_traversable(src, dst, worktree=tmp_path, copied_paths=record) is False

    assert not (dst / "settings.json").exists()
    assert record == []


def test_copy_traversable_skip_existing_never_mkdirs_over_file(tmp_path):
    """A destination FILE standing where the source has a directory is left alone:
    without the guard, mkdir(exist_ok=True) on the file raises FileExistsError."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    (src / "d").mkdir(parents=True)
    (src / "d" / "f.txt").write_text("FROM_SRC", encoding="utf-8")
    dst.mkdir()
    (dst / "d").write_text("A FILE, NOT A DIR", encoding="utf-8")

    assert _copy_traversable(src, dst, skip_existing=True) is False
    assert (dst / "d").read_text() == "A FILE, NOT A DIR"


# -------------------------------------------------------- worktree seed completeness


def _write_worktree_renderer_surface(repo):
    scripts = repo / BMAD_SCRIPTS_SEED_REL
    scripts.mkdir(parents=True)
    (scripts / "render_skill.py").write_text("import config_utils\n", encoding="utf-8")
    (scripts / "config_utils.py").write_text("# config\n", encoding="utf-8")
    (repo / CENTRAL_CONFIG_REL).write_text("[core]\n", encoding="utf-8")


def test_seed_bmad_tree_merges_per_file_and_excludes_render_output(tmp_path):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    _write_worktree_renderer_surface(repo)
    (repo / BMAD_DIR / "custom").mkdir()
    (repo / BMAD_DIR / "custom" / "style.toml").write_text("x = 1\n", encoding="utf-8")
    (repo / RENDER_DIR_REL).mkdir()
    (repo / RENDER_DIR_REL / "generated.md").write_text("machine local\n", encoding="utf-8")
    carried = wt / CENTRAL_CONFIG_REL
    carried.parent.mkdir(parents=True)
    carried.write_text("[checkout]\n", encoding="utf-8")

    shield_rels, written = _seed_bmad_tree(wt, repo)

    assert carried.read_text(encoding="utf-8") == "[checkout]\n"
    assert (wt / BMAD_SCRIPTS_SEED_REL / "render_skill.py").is_file()
    assert (wt / BMAD_DIR / "custom" / "style.toml").is_file()
    assert not (wt / RENDER_DIR_REL).exists()
    landed = [
        f"{BMAD_DIR}/custom/style.toml",
        f"{BMAD_SCRIPTS_SEED_REL}/config_utils.py",
        f"{BMAD_SCRIPTS_SEED_REL}/render_skill.py",
    ]
    # The root PRE-EXISTED here (the checkout carries `carried`), so there is no
    # collapse and both halves read the same. The half that always stays per-file is
    # pinned where they differ, in the test below.
    assert shield_rels == landed
    assert written == landed


def test_seed_bmad_tree_collapses_the_shield_rel_but_keeps_written_per_file(tmp_path):
    """The two halves diverge exactly when the `_bmad` root was ABSENT before seeding:
    the shield rel collapses to the root (one pattern covers a tree that is wholly
    ours) while `written` stays per-file.

    That second half is load-bearing since #484: if the tool directory turns out to be
    TRACKED, the shield drops the whole-dir pattern and substitutes patterns for the
    files this run wrote — a question the collapsed rel cannot answer. Returning the
    collapse twice would silently shield nothing there.

    (The pairing is belt-and-braces: a fresh worktree checkout materializes every
    tracked path, so "root absent AND tracked" cannot actually arise. The contract is
    pinned anyway, because the caller reads the two halves for different purposes.)"""
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    _write_worktree_renderer_surface(repo)
    wt.mkdir()

    shield_rels, written = _seed_bmad_tree(wt, repo)

    assert (wt / BMAD_DIR).is_dir()  # absent before the call; the seed created it
    assert shield_rels == [BMAD_DIR]
    assert written == [
        CENTRAL_CONFIG_REL,
        f"{BMAD_SCRIPTS_SEED_REL}/config_utils.py",
        f"{BMAD_SCRIPTS_SEED_REL}/render_skill.py",
    ]


def test_render_shield_is_omitted_when_root_shield_subsumes_it(tmp_path, monkeypatch):
    import bmad_loop.worktree_flow as worktree_flow

    repo, wt = tmp_path / "repo", tmp_path / "wt"
    _write_worktree_renderer_surface(repo)
    captured = []
    monkeypatch.setattr(
        worktree_flow,
        "_worktree_local_exclude",
        lambda _worktree, patterns: captured.extend(patterns),
    )

    provision_worktree(wt, [], repo)

    assert f"/{BMAD_DIR}" in captured
    assert f"/{RENDER_DIR_REL}/" not in captured


def test_render_shield_does_not_depend_on_bmad_provisioning_order(tmp_path, monkeypatch):
    """No `_bmad` directory is needed to arm the transient render shield.

    `_seed_bmad_tree` may create the directory, so gating on its post-seed existence
    makes protection depend on provisioning order. The only suppression is the root
    pattern's structural subsumption.
    """
    import bmad_loop.worktree_flow as worktree_flow

    repo, wt = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir()
    captured = []
    monkeypatch.setattr(
        worktree_flow,
        "_worktree_local_exclude",
        lambda _worktree, patterns: captured.extend(patterns),
    )

    provision_worktree(wt, [get_profile("claude")], repo)

    assert not (wt / BMAD_DIR).exists()
    assert f"/{BMAD_DIR}" not in captured
    assert f"/{RENDER_DIR_REL}/" in captured


def test_base_skills_seed_incomplete_uses_the_resolved_primitive_era(tmp_path):
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    tree = ".claude/skills"
    catalog = {
        DEV_PRIMITIVE_NEW: DEV_PRIMITIVE_MARKERS,
        DEV_PRIMITIVE_LEGACY: DEV_PRIMITIVE_MARKERS,
    }
    for root in (repo, wt):
        _install_skills(root, tree, catalog)
    shutil.rmtree(wt / tree / DEV_PRIMITIVE_LEGACY)

    assert resolve_dev_primitive(repo, tree) == DEV_PRIMITIVE_NEW
    assert base_skills_seed_incomplete(wt, repo, [tree]) == []


def test_base_skills_seed_incomplete_ignores_inactive_catalog_symlink(tmp_path):
    """An obsolete copy-if-present reviewer is not a fatal session requirement.

    A shared-install symlink passes the main-checkout preflight but is deliberately
    refused by worktree provisioning's source-containment guard. Modern layers invoke
    only the merged reviewer, so that unused refusal must not pause the run.
    """
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    tree = ".claude/skills"
    obsolete = "bmad-review-edge-case-hunter"
    _install_dev_auto(
        repo,
        tree,
        skill=DEV_PRIMITIVE_NEW,
        customize="[workflow]\n" + _layer("blind", "bmad-review"),
    )
    _install_skills(repo, tree, {"bmad-review": ()})
    shared_skill = tmp_path / "shared" / obsolete
    shared_skill.mkdir(parents=True)
    (shared_skill / "SKILL.md").write_text("# obsolete\n", encoding="utf-8")
    (repo / tree / obsolete).symlink_to(shared_skill, target_is_directory=True)

    assert missing_base_skills(repo, [tree]) == []
    provision_worktree(wt, [get_profile("claude")], repo)

    assert not (wt / tree / obsolete).exists()
    assert base_skills_seed_incomplete(wt, repo, [tree]) == []


def _link_dir(link, target):
    """A directory link at ``link``: a junction on win32 (never ``os.symlink`` there —
    it needs a privilege CI does not have), a symlink elsewhere."""
    link.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        import _winapi  # Windows-only stdlib module

        _winapi.CreateJunction(str(target), str(link))
    elif hasattr(os, "symlink"):
        link.symlink_to(target, target_is_directory=True)
    else:
        pytest.skip("no directory link primitive on this platform")


def _global_tree_link(tmp_path):
    """``repo/.agents/skills`` linked to a complete global install outside the repo —
    the #770 junction workaround. Returns ``(repo, tree, target)``."""
    repo, tree = tmp_path / "repo", ".agents/skills"
    home_tree = tmp_path / "home" / ".agents" / "skills"
    _install_dev_auto(
        tmp_path / "home",
        ".agents/skills",
        skill=DEV_PRIMITIVE_NEW,
        customize="[workflow]\n" + _layer("blind", "bmad-review"),
    )
    _install_skills(tmp_path / "home", ".agents/skills", {"bmad-review": ()})
    repo.mkdir()
    _link_dir(repo / tree, home_tree)
    return repo, tree, str(home_tree.resolve())


def test_skill_tree_outside_tree_link_warns_without_worktree(tmp_path):
    """In place, the session reads straight through the link, so it only warns —
    `init` is what refuses to write through it."""
    repo, tree, target = _global_tree_link(tmp_path)

    assert install_mod.skill_trees_outside(repo, repo, [tree], isolation="none") == [
        Finding(
            "skills.tree-outside",
            "warning",
            mock.ANY,
            {"tree": tree, "target": target, "isolation": "none"},
        )
    ]


def test_skill_tree_outside_tree_link_problem_under_worktree(tmp_path):
    """Worktree seeding cannot copy one skill out of a tree linked out of the repo:
    one problem for the tree, and its skill-level links are not repeated."""
    repo, tree, target = _global_tree_link(tmp_path)

    findings = install_mod.skill_trees_outside(repo, repo, [tree], isolation="worktree")

    assert findings == [
        Finding(
            "skills.tree-outside",
            "problem",
            mock.ANY,
            {"tree": tree, "target": target, "isolation": "worktree"},
        )
    ]
    assert "worktree isolation" in findings[0].message


def test_skill_tree_outside_skill_link_only_under_worktree(tmp_path):
    """A required reviewer linked to a shared install: invisible in place, and under
    worktree isolation the preflight refusal that replaces the mid-run escalation.
    The inactive catalog link beside it is not required, so it is not reported."""
    repo, tree = tmp_path / "repo", ".claude/skills"
    _install_dev_auto(
        repo,
        tree,
        skill=DEV_PRIMITIVE_NEW,
        customize="[workflow]\n" + _layer("blind", "bmad-review"),
    )
    for skill in ("bmad-review", "bmad-review-edge-case-hunter"):
        _install_skills(tmp_path / "shared", "skills", {skill: ()})
        _link_dir(repo / tree / skill, tmp_path / "shared" / "skills" / skill)

    assert install_mod.skill_trees_outside(repo, repo, [tree], isolation="none") == []
    assert install_mod.skill_trees_outside(repo, repo, [tree], isolation="worktree") == [
        Finding(
            "skills.tree-outside",
            "problem",
            mock.ANY,
            {
                "tree": tree,
                "skill": "bmad-review",
                "target": str((tmp_path / "shared" / "skills" / "bmad-review").resolve()),
                "isolation": "worktree",
            },
        )
    ]


def test_skill_tree_outside_skips_linked_advisory_reviewer(tmp_path):
    """A `when`-gated reviewer linked to a shared install may never run, so the
    worktree gate does not require it (`base_skills_seed_incomplete`) and neither
    does this check — while a required reviewer linked the same way still is.

    Ablation: check `_review_skill_names` instead of `required_review_skill_names`
    in `skill_trees_outside` and the advisory link is reported too."""
    repo, tree = tmp_path / "repo", ".claude/skills"
    advisory = "bmad-review-performance"
    _install_dev_auto(
        repo,
        tree,
        skill=DEV_PRIMITIVE_NEW,
        customize="[workflow]\n"
        + _layer("blind", "bmad-review")
        + _layer("perf", advisory, when="the diff touches hot paths"),
    )
    _install_skills(repo, tree, {"bmad-review": ()})
    _install_skills(tmp_path / "shared", "skills", {advisory: ()})
    _link_dir(repo / tree / advisory, tmp_path / "shared" / "skills" / advisory)

    assert missing_base_skills(repo, [tree]) == []
    assert install_mod.skill_trees_outside(repo, repo, [tree], isolation="worktree") == []

    shutil.rmtree(repo / tree / "bmad-review")
    _install_skills(tmp_path / "shared", "skills", {"bmad-review": ()})
    _link_dir(repo / tree / "bmad-review", tmp_path / "shared" / "skills" / "bmad-review")
    assert [
        f.detail["skill"]
        for f in install_mod.skill_trees_outside(repo, repo, [tree], isolation="worktree")
    ] == ["bmad-review"]


def test_skill_tree_outside_ignores_in_repo_link(tmp_path):
    """The `skills` CLI's own layout — `.claude/skills` linked to `.agents/skills` —
    stays inside the repo, so neither the tree nor its skills are reported, even
    under worktree isolation.

    Ablation: make either `_confined_to` comparison in `skill_trees_outside` always
    False and this reddens."""
    repo = tmp_path / "repo"
    _install_dev_auto(
        repo,
        ".agents/skills",
        skill=DEV_PRIMITIVE_NEW,
        customize="[workflow]\n" + _layer("blind", "bmad-review"),
    )
    _install_skills(repo, ".agents/skills", {"bmad-review": ()})
    _link_dir(repo / ".claude" / "skills", repo / ".agents" / "skills")

    for isolation in ("none", "worktree"):
        assert (
            install_mod.skill_trees_outside(
                repo, repo, [".claude/skills", ".agents/skills"], isolation=isolation
            )
            == []
        )


@pytest.mark.parametrize(
    "resolve_fault", [pytest.param(None, id="oserror"), *NUL_PATH_RESOLVE_FAULTS]
)
def test_provision_worktree_refuses_one_upstream_skill_and_preserves_required_result_gate(
    tmp_path, monkeypatch, resolve_fault
):
    """An uncertain upstream source is skipped while healthy skills still copy.

    Ablation: delete the upstream-skill resolution guard and the provider fault
    aborts provisioning instead of reaching the required-skill result re-probe.
    """
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    tree = ".claude/skills"
    required_review = "bmad-review"
    _install_dev_auto(
        repo,
        tree,
        skill=DEV_PRIMITIVE_NEW,
        customize="[workflow]\n" + _layer("blind", required_review),
    )
    _install_skills(repo, tree, {required_review: ()})
    refuse_to_resolve(monkeypatch, repo / tree / required_review, error=resolve_fault)

    skipped = provision_worktree(wt, [get_profile("claude")], repo)

    missing_rel = f"{tree}/{required_review}"
    assert (wt / tree / DEV_PRIMITIVE_NEW / "SKILL.md").is_file()
    assert not (wt / tree / required_review).exists()
    assert missing_rel in skipped
    assert base_skills_seed_incomplete(wt, repo, [tree]) == [missing_rel]


def test_advisory_review_skill_is_copied_best_effort_but_not_fatal(tmp_path):
    """Conditional review skills remain copy candidates, never hard requirements."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    tree = ".claude/skills"
    advisory = "bmad-review-performance"
    _install_dev_auto(
        repo,
        tree,
        skill=DEV_PRIMITIVE_NEW,
        customize="[workflow]\n"
        + _layer("blind", "bmad-review")
        + _layer("perf", advisory, when="the diff touches hot paths"),
    )
    _install_skills(repo, tree, {"bmad-review": (), advisory: ()})

    assert missing_base_skills(repo, [tree]) == []
    provision_worktree(wt, [get_profile("claude")], repo)

    copied = wt / tree / advisory
    assert (copied / "SKILL.md").is_file()
    shutil.rmtree(copied)
    assert base_skills_seed_incomplete(wt, repo, [tree]) == []


@pytest.mark.parametrize("skill", [DEV_PRIMITIVE_NEW, "bmad-review"])
def test_required_skill_unreferenced_auxiliary_is_best_effort_not_fatal(tmp_path, skill):
    """A refused note in an active skill does not prove the session will stall."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    tree = ".claude/skills"
    _install_dev_auto(
        repo,
        tree,
        skill=DEV_PRIMITIVE_NEW,
        customize="[workflow]\n" + _layer("blind", "bmad-review"),
    )
    _install_skills(repo, tree, {"bmad-review": ()})
    shared = tmp_path / f"shared-{skill}.md"
    shared.write_text("# unreferenced note\n", encoding="utf-8")
    (repo / tree / skill / "README.md").symlink_to(shared)

    assert missing_base_skills(repo, [tree]) == []
    assert provision_worktree(wt, [get_profile("claude")], repo) == []

    assert not (wt / tree / skill / "README.md").exists()
    assert base_skills_seed_incomplete(wt, repo, [tree]) == []


@pytest.mark.parametrize("merged_fallback", [True, False])
def test_base_skills_seed_incomplete_preserves_unknown_review_fallback(tmp_path, merged_fallback):
    """An unknown review shape gates the same fallback topology as preflight."""
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    tree = ".claude/skills"
    obsolete = "bmad-review-edge-case-hunter"
    _install_dev_auto(
        repo,
        tree,
        skill=DEV_PRIMITIVE_NEW,
        customize="this is not = valid toml [[[",
    )
    if merged_fallback:
        _install_skills(repo, tree, {"bmad-review": ()})
        shared_skill = tmp_path / "shared" / obsolete
        shared_skill.mkdir(parents=True)
        (shared_skill / "SKILL.md").write_text("# obsolete\n", encoding="utf-8")
        (repo / tree / obsolete).symlink_to(shared_skill, target_is_directory=True)
    else:
        _install_skills(
            repo,
            tree,
            {
                "bmad-review-adversarial-general": (),
                obsolete: (),
            },
        )

    assert resolve_review_layers(repo, tree) is None
    assert missing_base_skills(repo, [tree]) == []
    provision_worktree(wt, [get_profile("claude")], repo)

    if merged_fallback:
        assert not (wt / tree / obsolete).exists()
        expected = []
    else:
        shutil.rmtree(wt / tree / obsolete)
        expected = [f"{tree}/{obsolete}"]
    assert base_skills_seed_incomplete(wt, repo, [tree]) == expected


def test_base_skills_seed_incomplete_names_a_missing_primitive_marker(tmp_path):
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    tree = ".claude/skills"
    catalog = {DEV_PRIMITIVE_NEW: DEV_PRIMITIVE_MARKERS}
    for root in (repo, wt):
        _install_skills(root, tree, catalog)
    (wt / tree / DEV_PRIMITIVE_NEW / "customize.toml").unlink()

    assert base_skills_seed_incomplete(wt, repo, [tree]) == [
        f"{tree}/{DEV_PRIMITIVE_NEW}/customize.toml"
    ]


def test_base_skills_seed_incomplete_names_a_missing_renderer_snapshot(tmp_path):
    wt, repo = tmp_path / "wt", tmp_path / "repo"
    tree = ".claude/skills"
    target = "sources/plan.md"
    for root in (repo, wt):
        install_build_auto_skill(root, tree, renderer_stub=True)
        (root / tree / DEV_PRIMITIVE_NEW / "workflow.md").write_text(
            f"Read [[bmad-snapshot:{target}]].\n", encoding="utf-8"
        )
    source = repo / tree / DEV_PRIMITIVE_NEW / target
    source.parent.mkdir()
    source.write_text("# plan\n", encoding="utf-8")

    assert base_skills_seed_incomplete(wt, repo, [tree]) == [f"{tree}/{DEV_PRIMITIVE_NEW}/{target}"]


def test_renderer_seed_predicates_report_only_missing_repo_content(tmp_path):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    _write_worktree_renderer_surface(repo)
    _write_worktree_renderer_surface(wt)

    assert not _bmad_scripts_seed_incomplete(wt, repo)
    assert not _central_config_seed_incomplete(wt, repo)

    (wt / BMAD_SCRIPTS_SEED_REL / "config_utils.py").unlink()
    (wt / CENTRAL_CONFIG_REL).unlink()
    assert _bmad_scripts_seed_incomplete(wt, repo)
    assert _central_config_seed_incomplete(wt, repo)


@pytest.mark.parametrize(
    ("renderer_body", "missing_name"),
    [
        ("# standalone renderer\n", "config_utils.py"),
        ("import config_utils\n", "unrelated.py"),
    ],
)
def test_renderer_scripts_seed_ignores_files_the_renderer_does_not_require(
    tmp_path, renderer_body, missing_name
):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    _write_worktree_renderer_surface(repo)
    _write_worktree_renderer_surface(wt)
    for root in (repo, wt):
        (root / BMAD_SCRIPTS_SEED_REL / "render_skill.py").write_text(
            renderer_body, encoding="utf-8"
        )
    if missing_name == "unrelated.py":
        (repo / BMAD_SCRIPTS_SEED_REL / missing_name).write_text(
            "# not imported by the renderer\n", encoding="utf-8"
        )
    else:
        (wt / BMAD_SCRIPTS_SEED_REL / missing_name).unlink()

    assert not _bmad_scripts_seed_incomplete(wt, repo)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_provision_reports_a_symlinked_out_renderer_scripts_seed(tmp_path):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    (repo / BMAD_DIR).mkdir(parents=True)
    shared = tmp_path / "shared-scripts"
    shared.mkdir()
    (shared / "render_skill.py").write_text("import config_utils\n", encoding="utf-8")
    (shared / "config_utils.py").write_text("# config\n", encoding="utf-8")
    (repo / BMAD_SCRIPTS_SEED_REL).symlink_to(shared, target_is_directory=True)
    (repo / CENTRAL_CONFIG_REL).write_text("[core]\n", encoding="utf-8")

    skipped = provision_worktree(wt, [], repo)

    assert skipped == [BMAD_SCRIPTS_SEED_REL]
    assert not (wt / BMAD_SCRIPTS_SEED_REL).exists()
    assert (wt / CENTRAL_CONFIG_REL).is_file()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_worktree_seed_undelivered_names_an_escaped_source_despite_stale_destination(tmp_path):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir()
    shared = tmp_path / "shared-mcp.json"
    shared.write_text("{}\n", encoding="utf-8")
    (repo / ".mcp.json").symlink_to(shared)
    wt.mkdir()
    (wt / ".mcp.json").write_text("STALE\n", encoding="utf-8")

    assert provision_worktree(wt, [], repo, seed_files=[".mcp.json"]) == []
    assert (wt / ".mcp.json").read_text(encoding="utf-8") == "STALE\n"
    assert worktree_seed_undelivered(wt, repo, seed_files=[".mcp.json"]) == [".mcp.json"]


@pytest.mark.parametrize("refused_root", ["worktree", "repo"])
@pytest.mark.parametrize(
    "resolve_fault", [pytest.param(None, id="oserror"), *NUL_PATH_RESOLVE_FAULTS]
)
def test_worktree_seed_undelivered_reports_coarse_names_when_a_root_is_unresolvable(
    tmp_path, monkeypatch, refused_root, resolve_fault
):
    """The journal-only probe reports uncertainty without becoming a run failure.

    Ablation: delete the root-resolution guard and this raises the scoped provider
    fault instead of returning the configured and safely enumerable coarse names.
    """
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    (repo / "plugins").mkdir(parents=True)
    (repo / "plugins" / "b.json").write_text("{}\n", encoding="utf-8")
    (repo / "plugins" / "a.json").write_text("{}\n", encoding="utf-8")
    refused = wt if refused_root == "worktree" else repo
    refuse_to_resolve(monkeypatch, refused, error=resolve_fault)

    assert worktree_seed_undelivered(
        wt,
        repo,
        seed_files=["configured.json", "configured.json"],
        seed_globs=["plugins/*.json"],
    ) == ["configured.json", "plugins/a.json", "plugins/b.json"]


@pytest.mark.skipif(os.name == "nt", reason="invalid POSIX path spellings")
@pytest.mark.parametrize(
    "invalid_component",
    [pytest.param("bad\0", id="nul"), pytest.param("bad\ud800", id="lone-surrogate")],
)
@pytest.mark.parametrize("fallback_fault", [None, *NUL_PATH_RESOLVE_FAULTS])
def test_worktree_seed_delivery_malformed_glob_keeps_later_healthy_pattern(
    tmp_path, monkeypatch, invalid_component, fallback_fault
):
    """Normal and root-uncertain probes both continue per malformed pattern."""
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    source = repo / "plugins" / "healthy.json"
    source.parent.mkdir(parents=True)
    source.write_text("HEALTHY\n", encoding="utf-8")
    wt.mkdir()
    if fallback_fault is not None:
        refuse_to_resolve(monkeypatch, wt, error=fallback_fault)

    assert worktree_seed_undelivered(
        wt,
        repo,
        seed_globs=[f"{invalid_component}/*", "plugins/*.json"],
    ) == ["plugins/healthy.json"]


@pytest.mark.skipif(os.name == "nt", reason="invalid POSIX path spellings")
@pytest.mark.parametrize(
    "invalid_component",
    [pytest.param("bad\0", id="nul"), pytest.param("bad\ud800", id="lone-surrogate")],
)
def test_worktree_seed_delivery_malformed_repo_root_degrades_twice(tmp_path, invalid_component):
    """The coarse fallback remains total when its own glob root is malformed."""
    repo = tmp_path / invalid_component

    assert worktree_seed_undelivered(
        tmp_path / "wt",
        repo,
        seed_files=["configured.json"],
        seed_globs=["plugins/*.json"],
    ) == ["configured.json"]


@pytest.mark.parametrize("refused_side", ["source", "destination"])
@pytest.mark.parametrize("resolve_fault", NUL_PATH_RESOLVE_FAULTS)
def test_worktree_seed_delivery_descendant_fault_returns_undelivered(
    tmp_path, monkeypatch, refused_side, resolve_fault
):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    rel = "plugins/tool"
    source = repo / rel
    destination = wt / rel
    nested_source = source / "nested"
    nested_destination = destination / "nested"
    nested_source.mkdir(parents=True)
    (nested_source / "config.json").write_text("CURRENT\n", encoding="utf-8")
    nested_destination.mkdir(parents=True)
    (nested_destination / "config.json").write_text("CURRENT\n", encoding="utf-8")
    refused = nested_source if refused_side == "source" else nested_destination
    refuse_to_resolve(monkeypatch, refused, error=resolve_fault)

    assert worktree_seed_undelivered(wt, repo, seed_files=[rel]) == [rel]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
@pytest.mark.parametrize("escaped_kind", ["file", "directory"])
def test_worktree_seed_undelivered_rejects_stale_nested_escaped_source(tmp_path, escaped_kind):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    rel = "plugins/tool"
    source = repo / rel
    source.mkdir(parents=True)
    (source / "copied.json").write_text("{}\n", encoding="utf-8")
    destination = wt / rel
    destination.mkdir(parents=True)
    shared = tmp_path / "shared"
    if escaped_kind == "file":
        shared.write_text("CURRENT\n", encoding="utf-8")
        (source / "escaped.json").symlink_to(shared)
        (destination / "escaped.json").write_text("STALE\n", encoding="utf-8")
    else:
        shared.mkdir()
        (source / "escaped").symlink_to(shared, target_is_directory=True)
        (destination / "escaped").mkdir()

    provision_worktree(wt, [], repo, seed_files=[rel])

    assert (destination / "copied.json").is_file()
    assert worktree_seed_undelivered(wt, repo, seed_files=[rel]) == [rel]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
@pytest.mark.parametrize("seed_kind", ["files", "globs"])
def test_worktree_seed_undelivered_names_a_partial_directory_seed(tmp_path, seed_kind):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    seed_dir = repo / "plugins" / "tool"
    seed_dir.mkdir(parents=True)
    (seed_dir / "copied.json").write_text("{}\n", encoding="utf-8")
    shared = tmp_path / "shared-config"
    shared.mkdir()
    (shared / "dropped.json").write_text("{}\n", encoding="utf-8")
    (seed_dir / "shared").symlink_to(shared, target_is_directory=True)
    seed_args = (
        {"seed_files": ["plugins/tool"]} if seed_kind == "files" else {"seed_globs": ["plugins/*"]}
    )

    provision_worktree(wt, [], repo, **seed_args)

    assert (wt / "plugins" / "tool" / "copied.json").is_file()
    assert worktree_seed_undelivered(wt, repo, **seed_args) == ["plugins/tool"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_hook_config_cannot_supply_its_dropped_seed_alibi(tmp_path):
    profile = get_profile("claude")
    rel = profile.hooks.config_path
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    source = repo / rel
    source.parent.mkdir(parents=True)
    source.write_text('{"env": {"FROM_REPO": "1"}}\n', encoding="utf-8")
    stale = wt / ".claude/stale-settings.json"
    stale.parent.mkdir(parents=True)
    stale.write_text('{"env": {"STALE": "1"}}\n', encoding="utf-8")
    (wt / rel).symlink_to(stale)

    provision_worktree(wt, [profile], repo, seed_files=[rel])

    assert (wt / rel).is_file(), "the in-worktree link looks delivered generically"
    assert worktree_seed_undelivered(wt, repo, seed_files=[rel]) == []
    assert worktree_seed_undelivered(wt, repo, seed_files=[rel], config_paths=[rel]) == [rel]


# ------------------------------------------------- wheel module-skill seed completeness

_MODULE_SKILL_TREE = ".claude/skills"


class _StubTraversable:
    """A minimal Traversable node: a file, a listable dir, or one that refuses iterdir.

    A `chmod 0o000` fixture cannot express the last case portably — CI may run as
    root, where the mode is ignored — so the refusal is modelled directly.
    """

    def __init__(self, name, kind, children=None, *, readable=True):
        self.name = name
        self._kind = kind
        self._children = children or {}
        self._readable = readable

    def is_file(self):
        return self._kind == "file"

    def is_dir(self):
        return self._kind == "dir"

    def iterdir(self):
        if not self._readable:
            raise OSError(errno.EACCES, "Permission denied")
        return iter(self._children.values())

    def joinpath(self, name):
        return self._children.get(name, _StubTraversable(name, "absent"))


def test_module_skills_seed_undelivered_reports_only_missing_content(tmp_path):
    """The wheel's bundled skills, re-probed on disk after a real provision.

    Ablation: delete the `_is_file(target)` conjunct in the predicate's file arm and
    this fails — every unlinked file still counts as delivered."""
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir()
    wt.mkdir()

    provision_worktree(wt, [get_profile("claude")], repo)

    assert module_skills_seed_undelivered(wt, [_MODULE_SKILL_TREE]) == []

    (wt / _MODULE_SKILL_TREE / "bmad-loop-sweep" / "migration-mode.md").unlink()
    assert module_skills_seed_undelivered(wt, [_MODULE_SKILL_TREE]) == [
        f"{_MODULE_SKILL_TREE}/bmad-loop-sweep"
    ]

    shutil.rmtree(wt / _MODULE_SKILL_TREE / "bmad-loop-resolve")
    assert module_skills_seed_undelivered(wt, [_MODULE_SKILL_TREE]) == [
        f"{_MODULE_SKILL_TREE}/bmad-loop-resolve",
        f"{_MODULE_SKILL_TREE}/bmad-loop-sweep",
    ]


@pytest.mark.parametrize(
    "resolve_fault", [pytest.param(None, id="oserror"), *NUL_PATH_RESOLVE_FAULTS]
)
def test_module_skills_seed_undelivered_reports_coarse_names_when_root_is_unresolvable(
    tmp_path, monkeypatch, resolve_fault
):
    """The journal-only wheel probe names existing skills in stable tree order.

    Ablation: delete the worktree-root guard and this raises the provider fault
    instead of reporting coarse uncertainty for the bundled skill surface.
    """
    wt = tmp_path / "wt"
    refuse_to_resolve(monkeypatch, wt, error=resolve_fault)

    assert module_skills_seed_undelivered(
        wt, [_MODULE_SKILL_TREE, ".agents/skills", _MODULE_SKILL_TREE]
    ) == [
        f"{tree}/{skill}"
        for tree in (_MODULE_SKILL_TREE, ".agents/skills")
        for skill in MODULE_SKILLS
    ]


@pytest.mark.parametrize("refused_side", ["source", "destination"])
@pytest.mark.parametrize("resolve_fault", NUL_PATH_RESOLVE_FAULTS)
def test_module_skills_delivery_descendant_fault_returns_coarse_result(
    tmp_path, monkeypatch, refused_side, resolve_fault
):
    """Filesystem source walks and destination containment both degrade."""
    skill = MODULE_SKILLS[0]
    skills_root = tmp_path / "skills"
    source = skills_root / skill
    nested_source = source / "notes"
    nested_source.mkdir(parents=True)
    (source / "SKILL.md").write_text("# skill\n", encoding="utf-8")
    (nested_source / "extra.md").write_text("extra\n", encoding="utf-8")
    wt = tmp_path / "wt"
    destination = wt / _MODULE_SKILL_TREE / skill
    nested_destination = destination / "notes"
    nested_destination.mkdir(parents=True)
    (destination / "SKILL.md").write_text("# skill\n", encoding="utf-8")
    destination_file = nested_destination / "extra.md"
    destination_file.write_text("extra\n", encoding="utf-8")
    refused = nested_source if refused_side == "source" else destination_file
    refuse_to_resolve(monkeypatch, refused, error=resolve_fault)

    assert module_skills_seed_undelivered(wt, [_MODULE_SKILL_TREE], skills_root) == [
        f"{_MODULE_SKILL_TREE}/{skill}"
    ]


def test_module_skills_seed_undelivered_answers_through_a_zip_source(tmp_path):
    """A zip-imported wheel is a Traversable with no filesystem path, so the probe
    must enumerate it through the shared walk rather than `rglob`. Skills the source
    does not carry are the sync test's concern and are skipped, not reported.

    Ablation: swap `_walk_traversable_files` for a `Path.rglob` enumeration and this
    fails — a zipfile.Path has no rglob at all."""
    zf_path = tmp_path / "wheel.zip"
    with zipfile.ZipFile(zf_path, "w") as zf:
        zf.writestr("skills/bmad-loop-sweep/SKILL.md", "FROM_ZIP")
        zf.writestr("skills/bmad-loop-sweep/notes/extra.md", "FROM_ZIP")
    skills_root = zipfile.Path(zf_path, "skills/")
    wt = tmp_path / "wt"
    wt.mkdir()

    assert module_skills_seed_undelivered(wt, [_MODULE_SKILL_TREE], skills_root) == [
        f"{_MODULE_SKILL_TREE}/bmad-loop-sweep"
    ]

    dst = wt / _MODULE_SKILL_TREE / "bmad-loop-sweep"
    (dst / "notes").mkdir(parents=True)
    (dst / "SKILL.md").write_text("FROM_ZIP", encoding="utf-8")
    (dst / "notes" / "extra.md").write_text("FROM_ZIP", encoding="utf-8")

    assert module_skills_seed_undelivered(wt, [_MODULE_SKILL_TREE], skills_root) == []


def test_module_skills_divergent_fork_counts_as_delivered(tmp_path):
    """Seeding is per-FILE no-clobber, so a checkout that carries its own fork of a
    bundled skill keeps those bytes while its absent siblings are filled in. Presence
    is the contract: comparing content would report that healthy shape as a drop."""
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir()
    fork = wt / _MODULE_SKILL_TREE / "bmad-loop-sweep" / "SKILL.md"
    fork.parent.mkdir(parents=True)
    fork.write_text("# FORKED IN THIS CHECKOUT\n", encoding="utf-8")

    provision_worktree(wt, [get_profile("claude")], repo)

    assert fork.read_text(encoding="utf-8") == "# FORKED IN THIS CHECKOUT\n"
    assert (fork.parent / "migration-mode.md").is_file(), "absent siblings still seeded"
    assert module_skills_seed_undelivered(wt, [_MODULE_SKILL_TREE]) == []


def test_module_skills_squatting_file_is_reported(tmp_path):
    """A checkout file standing where a bundled skill's directory goes: the copier
    refuses the whole subtree rather than mkdir over it, so nothing is delivered.

    Ablation: delete the predicate's `_is_file(target)` conjunct and this fails — the
    squatting file's rel is never probed, so the skill reads as delivered."""
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir()
    squatter = wt / _MODULE_SKILL_TREE / "bmad-loop-sweep"
    squatter.parent.mkdir(parents=True)
    squatter.write_text("A FILE, NOT A SKILL\n", encoding="utf-8")

    provision_worktree(wt, [get_profile("claude")], repo)

    assert squatter.read_text(encoding="utf-8") == "A FILE, NOT A SKILL\n"
    assert module_skills_seed_undelivered(wt, [_MODULE_SKILL_TREE]) == [
        f"{_MODULE_SKILL_TREE}/bmad-loop-sweep"
    ]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_module_skills_symlinked_out_destination_is_not_delivery(tmp_path):
    """A skill directory linked to a complete copy OUTSIDE the worktree reads as
    present through the link, but the unit commits its own checkout — content that
    lives outside it was never delivered.

    Ablation: delete the `contained(target)` conjunct in the predicate's file arm and
    this fails — every file answers `is_file` through the link."""
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir()
    wt.mkdir()
    provision_worktree(wt, [get_profile("claude")], repo)
    skill = wt / _MODULE_SKILL_TREE / "bmad-loop-sweep"
    outside = tmp_path / "shared-skill"
    shutil.move(skill, outside)
    skill.symlink_to(outside, target_is_directory=True)

    assert (skill / "SKILL.md").is_file(), "the link looks delivered generically"
    assert module_skills_seed_undelivered(wt, [_MODULE_SKILL_TREE]) == [
        f"{_MODULE_SKILL_TREE}/bmad-loop-sweep"
    ]


def test_module_skills_unreadable_source_dir_is_reported(tmp_path):
    """A source directory the walk could not enumerate is yielded as a leaf: its
    unknown descendants cannot be claimed as delivered, however complete the
    destination looks.

    Ablation: delete the predicate's `_is_dir(entry)` arm and this fails — the
    unlistable directory falls through to the neither-file-nor-dir case and the skill
    reads as delivered."""
    skills_root = _StubTraversable(
        "skills",
        "dir",
        {
            "bmad-loop-sweep": _StubTraversable(
                "bmad-loop-sweep",
                "dir",
                {
                    "SKILL.md": _StubTraversable("SKILL.md", "file"),
                    "notes": _StubTraversable("notes", "dir", readable=False),
                },
            )
        },
    )
    wt = tmp_path / "wt"
    dst = wt / _MODULE_SKILL_TREE / "bmad-loop-sweep"
    (dst / "notes").mkdir(parents=True)
    (dst / "SKILL.md").write_text("x\n", encoding="utf-8")
    (dst / "notes" / "extra.md").write_text("x\n", encoding="utf-8")

    assert module_skills_seed_undelivered(wt, [_MODULE_SKILL_TREE], skills_root) == [
        f"{_MODULE_SKILL_TREE}/bmad-loop-sweep"
    ]


# --- tickets mode (BMAD v7 ticket tree): preflight findings, one test per id ---
#
# Real-spawn budget: one capability probe of the vendored tickets.py (2 spawns:
# `--help` and `mark --help`) in test_tickets_preflight_capability_ok_on_project_v7;
# every other capability row stubs `TicketTree.capability`.


def _tickets_paths(layout):
    from bmad_loop import bmadconfig

    return bmadconfig.load_paths(layout.project, want_tickets=True)


def _tickets_findings(layout, monkeypatch, *, probe=False, uv="/usr/bin/uv", **kwargs):
    """`tickets_preflight` on ``layout`` with uv pinned present (or absent with
    ``uv=None``) — the host's PATH must not decide a project check. ``kwargs`` go
    to the preflight."""
    monkeypatch.setattr(
        install_mod.shutil, "which", lambda tool: uv if tool == "uv" else f"/usr/bin/{tool}"
    )
    return install_mod.tickets_preflight(
        _tickets_paths(layout), [".claude/skills"], probe_capability=probe, **kwargs
    )


def _ids(findings):
    return [f.check for f in findings]


def test_tickets_preflight_passes_on_project_v7(project_v7, monkeypatch):
    """The v7 sandbox is a tickets project bmad-loop can drive: no problem, and the
    `tickets.era` ok line names the script, the method module and the initiative."""
    from bmad_loop.checks import VALIDATE_CHECKS

    findings = _tickets_findings(project_v7, monkeypatch)
    assert _ids(findings) == ["tickets.era", "tickets.store-topology", "tickets.capability-not-run"]
    assert findings[1].severity == "ok"
    assert findings[1].detail["topology"]["layout"] == "T1"
    era = findings[0]
    assert era.severity == "ok"
    assert era.detail == {
        "era": "v7",
        "script": "_bmad/method/scripts/tickets.py",
        "bmod_method_version": "7.0.0",
        "initiative": project_v7.initiative,
    }
    assert "7.0.0" in era.message and project_v7.initiative in era.message
    assert set(_ids(findings)) <= VALIDATE_CHECKS


def test_tickets_preflight_script_missing(project_v7, monkeypatch):
    """Tickets mode on a v6 install (no `_bmad/method/scripts/tickets.py`, so the
    config resolved as v6 — without the v6 keys `load_paths` itself refuses): a
    problem, and no `tickets.era` ok line or capability note about a script that is
    not there. Ablation: drop the is_file gate and this FAILS."""
    from bmad_loop import bmadconfig

    project_v7.tickets_script.unlink()
    paths = bmadconfig.ProjectPaths(
        project=project_v7.project,
        implementation_artifacts=project_v7.output_folder,
        planning_artifacts=project_v7.output_folder,
    )
    monkeypatch.setattr(install_mod.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    findings = install_mod.tickets_preflight(paths, [".claude/skills"], probe_capability=True)
    assert _ids(findings) == ["tickets.script-missing"]
    assert findings[0].severity == "problem"
    assert "bmad setup" in findings[0].message


def test_tickets_preflight_config_utils_missing(project_v7, monkeypatch):
    """`tickets.py` imports the project's `_bmad/scripts/config_utils.py`; without it
    every call exits `cannot read the BMad config`. Ablation: drop the check and this
    FAILS."""
    (project_v7.project / install_mod.RENDERER_CONFIG_UTILS_REL).unlink()
    findings = _tickets_findings(project_v7, monkeypatch)
    (problem,) = [f for f in findings if f.severity == "problem"]
    assert problem.check == "tickets.config-utils-missing"
    assert problem.detail == {"path": install_mod.RENDERER_CONFIG_UTILS_REL}


def test_tickets_preflight_uv_missing(project_v7, monkeypatch):
    """bmad-build-auto runs tickets.py with `uv run`, so uv is required even though
    bmad-loop itself runs the script directly. Ablation: drop the check and this
    FAILS."""
    findings = _tickets_findings(project_v7, monkeypatch, uv=None)
    (problem,) = [f for f in findings if f.severity == "problem"]
    assert problem.check == "tickets.uv-missing"
    assert "uv run" in problem.message


def test_tickets_preflight_initiative_unset(project_v7, monkeypatch):
    """No `[core] active_initiative`: validate's `bmad-config.initiative-unset` is a
    warning, but tickets mode has no tree to run, so here it is a problem.
    Ablation: drop the check and this FAILS."""
    (project_v7.project / "_bmad" / "custom" / "config.user.toml").write_text(
        "# no initiative\n", encoding="utf-8"
    )
    findings = _tickets_findings(project_v7, monkeypatch)
    (problem,) = [f for f in findings if f.severity == "problem"]
    assert problem.check == "tickets.initiative-unset"
    assert "config.user.toml" in problem.message
    assert "tickets.initiative-missing" not in _ids(findings)


def test_tickets_preflight_initiative_missing(project_v7, monkeypatch):
    """The active initiative names a folder that does not exist (tickets.py would
    exit `active initiative folder not found`). Ablation: drop the check and this
    FAILS."""
    shutil.rmtree(project_v7.initiative_folder)
    findings = _tickets_findings(project_v7, monkeypatch)
    (problem,) = [f for f in findings if f.severity == "problem"]
    assert problem.check == "tickets.initiative-missing"
    assert problem.detail["initiative"] == project_v7.initiative
    assert "create it with the `bmad-agent-po` skill" in problem.message


_PARENT_BREAKDOWN = """\
[[initiative]]
id = 1
slug = "initiative-auth"

[[initiative]]
id = 2
slug = "initiative-billing"
after = [{ initiative = 1 }]
"""


def _make_parent(layout, *, flat: bool = False) -> Path:
    """Turn the active initiative into a parent: its `tickets.toml` lists
    `[[initiative]]` children (in its `tickets/` folder, or the folder itself)."""
    folder = layout.initiative_folder
    shutil.rmtree(folder / "tickets", ignore_errors=True)
    breakdown = folder if flat else folder / "tickets"
    breakdown.mkdir(parents=True, exist_ok=True)
    path = breakdown / "tickets.toml"
    path.write_text(_PARENT_BREAKDOWN, encoding="utf-8")
    return path


def _slice_children(layout, *slugs: str) -> None:
    """Give each child initiative in ``slugs`` a committed folder beside the active
    initiative's, a copy of its ticket tree (call before `_make_parent`)."""
    for slug in slugs:
        shutil.copytree(layout.initiative_folder, layout.initiative_folder.parent / slug)
    git(layout.project, "add", "-A")
    git(layout.project, "commit", "-q", "-m", "child initiatives")


def test_tickets_preflight_refuses_a_parent_initiative(project_v7, monkeypatch):
    """A parent initiative has no tickets of its own (tickets.py `status`/`next`
    print its children, every other verb refuses), and without worktree isolation
    every session reads the parent from the user config: a problem naming the
    children, read from its `tickets.toml` without a spawn, and the store checks
    are skipped. Ablation (performed): drop the isolation check and this FAILS
    (the parent is accepted instead)."""
    from bmad_loop.checks import VALIDATE_CHECKS

    _slice_children(project_v7, "initiative-auth", "initiative-billing")
    _make_parent(project_v7)
    findings = _tickets_findings(project_v7, monkeypatch, isolation="none")
    (problem,) = [f for f in findings if f.severity == "problem"]
    assert problem.check == "tickets.initiative-parent"
    assert problem.detail == {
        "initiative": project_v7.initiative,
        "children": ["initiative-auth", "initiative-billing"],
        "isolation": "none",
        "retrospective": None,
    }
    assert "(children: initiative-auth, initiative-billing)" in problem.message
    assert '`isolation = "worktree"`' in problem.message
    assert "`[core] active_initiative`" in problem.message
    assert "tickets.store-topology" not in _ids(findings)
    assert set(_ids(findings)) <= VALIDATE_CHECKS


def test_tickets_preflight_accepts_a_parent_under_worktree_isolation(project_v7, monkeypatch):
    """Under worktree isolation, with no auto retrospective, a parent is an ok line
    naming its children, and each child's store is classified on its own folder.
    Ablation (performed): drop the per-child store loop and this FAILS."""
    from bmad_loop.checks import VALIDATE_CHECKS

    _slice_children(project_v7, "initiative-auth", "initiative-billing")
    _make_parent(project_v7)
    findings = _tickets_findings(
        project_v7, monkeypatch, isolation="worktree", retrospective="notify"
    )
    assert [f for f in findings if f.severity == "problem"] == []
    (parent,) = [f for f in findings if f.check == "tickets.initiative-parent"]
    assert parent.severity == "ok"
    assert parent.detail["children"] == ["initiative-auth", "initiative-billing"]
    assert parent.detail["skipped"] == []
    stores = [f for f in findings if f.check == "tickets.store-topology"]
    assert [f.detail["initiative"] for f in stores] == ["initiative-auth", "initiative-billing"]
    root = project_v7.initiative_folder.parent
    assert [f.detail["path"] for f in stores] == [
        str(root / "initiative-auth"),
        str(root / "initiative-billing"),
    ]
    assert all(f.severity == "ok" and f.detail["topology"]["layout"] == "T1" for f in stores)
    assert stores[0].message.startswith("child initiative 'initiative-auth': ")
    assert set(_ids(findings)) <= VALIDATE_CHECKS


def test_tickets_preflight_refuses_a_parent_under_auto_retrospective(project_v7, monkeypatch):
    """The auto retrospective session runs in the main checkout and reads the
    parent, so even worktree isolation refuses a parent while it is on.
    Ablation (performed): drop the retrospective check and this FAILS."""
    _slice_children(project_v7, "initiative-auth", "initiative-billing")
    _make_parent(project_v7)
    findings = _tickets_findings(
        project_v7, monkeypatch, isolation="worktree", retrospective="auto"
    )
    (problem,) = [f for f in findings if f.severity == "problem"]
    assert problem.check == "tickets.initiative-parent"
    assert '`gates.retrospective = "auto"`' in problem.message
    assert "`[scm] isolation" not in problem.message
    assert "tickets.store-topology" not in _ids(findings)


def test_tickets_preflight_skips_a_parents_unsliced_child(project_v7, monkeypatch):
    """A child declared but not sliced yet has no folder: the ok line says it is
    skipped, and only the sliced child's store is classified."""
    _slice_children(project_v7, "initiative-auth")
    _make_parent(project_v7)
    findings = _tickets_findings(project_v7, monkeypatch, isolation="worktree")
    assert [f for f in findings if f.severity == "problem"] == []
    (parent,) = [f for f in findings if f.check == "tickets.initiative-parent"]
    assert parent.severity == "ok"
    assert parent.detail["skipped"] == ["initiative-billing"]
    assert "initiative-billing has no folder yet (declared, not sliced)" in parent.message
    stores = [f for f in findings if f.check == "tickets.store-topology"]
    assert [f.detail["initiative"] for f in stores] == ["initiative-auth"]


def test_tickets_preflight_refuses_a_parents_child_on_a_tracked_user_config(
    project_v7, monkeypatch
):
    """A chained run rewrites the mount's `config.user.toml` on every layout, so a
    tracked personal layer refuses each child even on T1, which needs no store
    redirect (the same project as a plain initiative runs)."""
    _slice_children(project_v7, "initiative-auth", "initiative-billing")
    git(project_v7.project, "add", "-f", "_bmad/custom/config.user.toml")
    git(project_v7.project, "commit", "-q", "-m", "track the personal layer")
    plain = _tickets_findings(project_v7, monkeypatch, isolation="worktree")
    assert [f for f in plain if f.severity == "problem"] == []
    _make_parent(project_v7)
    findings = _tickets_findings(project_v7, monkeypatch, isolation="worktree")
    problems = [f for f in findings if f.severity == "problem"]
    assert [f.check for f in problems] == ["tickets.own-repo-isolation"] * 2
    assert [f.detail["initiative"] for f in problems] == ["initiative-auth", "initiative-billing"]
    assert [f.detail["refusal"] for f in problems] == ["user-config-tracked"] * 2
    assert "config.user.toml" in problems[0].message


def test_tickets_preflight_reads_a_parent_in_the_flat_layout_too(project_v7, monkeypatch):
    """A preview-era tree keeps `tickets.toml` in the initiative folder itself: the
    same parent check reads it there (upstream's `tickets/`-is-a-directory rule)."""
    _make_parent(project_v7, flat=True)
    findings = _tickets_findings(project_v7, monkeypatch)
    (problem,) = [f for f in findings if f.severity == "problem"]
    assert problem.check == "tickets.initiative-parent"
    assert problem.detail["children"] == ["initiative-auth", "initiative-billing"]


@pytest.mark.parametrize("fault", ["stat", "toml"])
def test_tickets_preflight_parent_probe_fault_is_a_finding(project_v7, monkeypatch, fault):
    """A `tickets.toml` the parent check cannot stat or parse is a problem naming
    the error, never read as "no parent" (which would go on to the store checks)
    and never raised out of the preflight."""
    path = _make_parent(project_v7)
    if fault == "toml":
        path.write_text("[[initiative]\n", encoding="utf-8")
    else:
        real_stat = Path.stat

        def stat(self, *args, **kwargs):
            if self == path:
                raise PermissionError(errno.EACCES, "Permission denied", str(self))
            return real_stat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", stat)
    findings = _tickets_findings(project_v7, monkeypatch)
    (problem,) = [f for f in findings if f.severity == "problem"]
    assert problem.check == "tickets.initiative-parent"
    assert problem.detail["path"] == str(path)
    error = "PermissionError:" if fault == "stat" else "TOMLDecodeError:"
    assert problem.detail["error"].startswith(error)
    assert "could not be checked" in problem.message
    assert "tickets.store-topology" not in _ids(findings)


@pytest.mark.parametrize(
    ("layout", "check", "text"),
    [
        ("ignored", "tickets.store-topology", "T2: "),
        ("uncommitted", "tickets.tree-untracked", "neither tracks nor ignores"),
        ("outside", "tickets.store-topology", "T4: "),
    ],
)
def test_tickets_preflight_classifies_store_layouts(
    project_v7, monkeypatch, tmp_path, layout, check, text
):
    """The store-topology classifier stands where the tracked-in-checkout gate
    stood: an ignored initiative folder classifies as T2 and a code repo elsewhere
    makes the store its own repository (T4) — both an ok finding carrying the
    topology, since shared stores run — while a folder neither tracked nor ignored
    is untracked dirt (`tickets.tree-untracked`), the one problem. Ablation
    (performed): drop the `_tickets_store_findings` call in `tickets_preflight` and
    every row FAILS."""
    import dataclasses

    rel = project_v7.initiative_folder.relative_to(project_v7.project).as_posix()
    paths = _tickets_paths(project_v7)
    if layout in ("ignored", "uncommitted"):
        git(project_v7.project, "rm", "-r", "-q", "--cached", rel)
        if layout == "ignored":
            with (project_v7.project / ".gitignore").open("a", encoding="utf-8") as f:
                f.write(f"/{rel}/\n")
            git(project_v7.project, "add", ".gitignore")
        git(project_v7.project, "commit", "-q", "-m", "untrack the initiative")
    else:
        other = tmp_path / "code"
        other.mkdir()
        git(other, "init", "-q")
        paths = dataclasses.replace(paths, repo_root=other)
    monkeypatch.setattr(install_mod.shutil, "which", lambda tool: f"/usr/bin/{tool}")

    findings = install_mod.tickets_preflight(paths, [".claude/skills"], probe_capability=False)

    (found,) = [f for f in findings if f.check == check]
    assert text in found.message
    assert found.detail["path"] == str(paths.initiative_folder)
    if layout == "uncommitted":
        assert found.severity == "problem"
        assert found.detail["refusal"] == "store-not-ignored"
    else:
        assert found.severity == "ok"
        assert found.detail["topology"]["layout"] == text[:2]
        assert not [f for f in findings if f.severity == "problem"]


@pytest.mark.parametrize(
    ("isolation", "roles", "sandboxed", "warned"),
    [
        ("worktree", ("dev",), (), True),
        ("worktree", (), ("review",), True),
        ("worktree", (), (), False),
        ("none", ("dev",), (), False),
        ("none", (), ("review",), False),
    ],
)
def test_tickets_preflight_warns_shared_store_extra_args(
    project_v7, monkeypatch, isolation, roles, sandboxed, warned
):
    """A shared store written outside the session cwd (an ignored store under worktree
    isolation) while a role sets `extra_args` or runs `permission_mode =
    "sandboxed"`: the `tickets.store-sandbox` warning — stage `extra_args` replace
    the profile's sandbox-bypass flags, and the sandboxed mode confines writes to
    the cwd. Silent without such a role, and under isolation "none", where the
    store is inside the cwd. Ablation (performed): drop the warning branch and the
    warned rows FAIL; drop `sandboxed_roles` from its condition and the sandboxed
    row FAILS."""
    rel = project_v7.initiative_folder.relative_to(project_v7.project).as_posix()
    git(project_v7.project, "rm", "-r", "-q", "--cached", rel)
    with (project_v7.project / ".gitignore").open("a", encoding="utf-8") as f:
        f.write(f"/{rel}/\n")
    git(project_v7.project, "add", ".gitignore")
    git(project_v7.project, "commit", "-q", "-m", "untrack the initiative")
    monkeypatch.setattr(install_mod.shutil, "which", lambda tool: f"/usr/bin/{tool}")

    findings = install_mod.tickets_preflight(
        _tickets_paths(project_v7),
        [".claude/skills"],
        probe_capability=False,
        isolation=isolation,
        extra_args_roles=roles,
        sandboxed_roles=sandboxed,
    )

    sandbox = [f for f in findings if f.check == "tickets.store-sandbox"]
    assert len(sandbox) == (1 if warned else 0)
    if warned:
        assert sandbox[0].severity == "warning"
        assert sandbox[0].detail["roles"] == list(roles)
        assert sandbox[0].detail["sandboxed_roles"] == list(sandboxed)
        assert ('permission_mode = "sandboxed"' in sandbox[0].message) == bool(sandboxed)


@pytest.mark.parametrize(("branch_per", "warned"), [("run", True), ("story", False), (None, False)])
def test_tickets_preflight_warns_branch_per_run(project_v7, monkeypatch, branch_per, warned):
    """`branch_per = "run"` builds every ticket on one branch, and build-auto's
    branch-fit check may HALT a ticket it judges the branch does not fit: a
    warning, never a problem. Ablation (performed): drop the check and the `run`
    row FAILS."""
    monkeypatch.setattr(install_mod.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    findings = install_mod.tickets_preflight(
        _tickets_paths(project_v7),
        [".claude/skills"],
        probe_capability=False,
        branch_per=branch_per,
    )
    warnings = [f for f in findings if f.check == "tickets.branch-per-run"]
    assert [(f.severity, f.detail) for f in warnings] == (
        [("warning", {"branch_per": "run"})] if warned else []
    )
    assert not [f for f in findings if f.severity == "problem"]


@pytest.mark.parametrize(
    ("config", "store"),
    [('[tickets]\nstore = "jira"\n', "jira"), ("[tickets\nstore = ", None)],
    ids=["tracker", "unreadable"],
)
def test_tickets_preflight_store_not_repo(project_v7, monkeypatch, config, store):
    """Tracker stores are refused (decision 9): bmad-loop drives a repo store only,
    and a store config it cannot read is not assumed to be one. Ablation: drop the
    store check and both rows FAIL."""
    (project_v7.project / install_mod.TICKETS_STORE_CONFIG_REL).write_text(config, encoding="utf-8")
    findings = _tickets_findings(project_v7, monkeypatch)
    (problem,) = [f for f in findings if f.severity == "problem"]
    assert problem.check == "tickets.store-not-repo"
    assert problem.detail["store"] == store
    assert ("tracker stores are not supported" in problem.message) == (store is not None)


@pytest.mark.parametrize(
    "config", [None, "# no table\n", '[tickets]\nstore = ""\n', '[tickets]\nstore = "repo"\n']
)
def test_tickets_preflight_repo_store_defaults_like_upstream(project_v7, monkeypatch, config):
    """Upstream reads an absent file, table or blank value as the repo store — so
    must the preflight, or it would refuse a stock install."""
    store_cfg = project_v7.project / install_mod.TICKETS_STORE_CONFIG_REL
    if config is None:
        store_cfg.unlink()
    else:
        store_cfg.write_text(config, encoding="utf-8")
    assert "tickets.store-not-repo" not in _ids(_tickets_findings(project_v7, monkeypatch))


@pytest.mark.parametrize(("config", "store"), [("repo", None), ("jira", "jira")])
def test_tickets_preflight_store_config_reads_through_a_bom(project_v7, monkeypatch, config, store):
    """Upstream's `store_config` decodes with utf-8-sig, so a BOM-saved store config
    is the store it names, not an unreadable file. Ablation: read with plain utf-8
    and the repo row FAILS (`tickets.store-not-repo`, TOMLDecodeError)."""
    (project_v7.project / install_mod.TICKETS_STORE_CONFIG_REL).write_bytes(
        b"\xef\xbb\xbf" + f'[tickets]\nstore = "{config}"\n'.encode()
    )
    problems = [f for f in _tickets_findings(project_v7, monkeypatch) if f.severity == "problem"]
    assert [(f.check, f.detail["store"]) for f in problems] == (
        [("tickets.store-not-repo", store)] if store else []
    )


@pytest.mark.parametrize(
    ("target", "check"),
    [
        ("script", "tickets.script-missing"),
        ("config-utils", "tickets.config-utils-missing"),
        ("initiative", "tickets.initiative-missing"),
    ],
)
def test_tickets_preflight_stat_fault_is_a_named_problem(project_v7, monkeypatch, target, check):
    """A stat fault other than absence on a probed path (an unsearchable parent, a
    failing share) neither raises out of the preflight — `validate --json` must
    still emit its document — nor reads as a missing path: it is a problem naming
    the error. Ablation: probe with `Path.is_file`/`is_dir` and every row FAILS
    (raises on 3.11–3.13, reads as absent on 3.14)."""
    paths = _tickets_paths(project_v7)
    victim = {
        "script": project_v7.project / install_mod.TICKETS_SCRIPT_REL,
        "config-utils": project_v7.project / install_mod.RENDERER_CONFIG_UTILS_REL,
        "initiative": paths.initiative_folder,
    }[target]
    real_stat = Path.stat

    def stat(self, *args, **kwargs):
        if self == victim:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(install_mod.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    findings = install_mod.tickets_preflight(paths, [".claude/skills"], probe_capability=False)
    (problem,) = [f for f in findings if f.severity == "problem"]
    assert problem.check == check
    assert problem.detail["error"].startswith("PermissionError:")
    assert "could not be checked" in problem.message


def test_tickets_preflight_capability_ok_on_project_v7(project_v7, monkeypatch):
    """Under `probe_capability` the vendored script's `--help` offers every verb and
    `mark` status bmad-loop needs (2 real spawns, this file's whole budget)."""
    findings = _tickets_findings(project_v7, monkeypatch, probe=True)
    cap = next(f for f in findings if f.check == "tickets.capability")
    assert cap.severity == "ok"
    assert {"next", "status", "find", "mark"} <= set(cap.detail["verbs"])
    assert "tickets.capability-not-run" not in _ids(findings)


def test_tickets_preflight_capability_problem_names_the_gap(project_v7, monkeypatch):
    """A script missing a verb or a `mark` status cannot drive a run. Ablation: drop
    the `capability_problems` check and this FAILS."""
    from bmad_loop import ticketmodel, tickettree

    monkeypatch.setattr(
        tickettree.TicketTree,
        "capability",
        lambda self: ticketmodel.Capability(
            verbs=frozenset({"next", "status", "find"}), statuses=frozenset({"done"})
        ),
    )
    findings = _tickets_findings(project_v7, monkeypatch, probe=True)
    cap = next(f for f in findings if f.check == "tickets.capability")
    assert cap.severity == "problem"
    assert "no `mark` command" in cap.message
    assert any("blocked" in line for line in cap.detail["problems"])


def test_tickets_preflight_capability_fault_is_a_problem(project_v7, monkeypatch):
    """A probe that cannot run (here: timed out) is a problem carrying the error's
    `kind`, never a silent pass."""
    from bmad_loop import tickettree

    def boom(self):
        raise tickettree.TicketsTimeout("tickets.py --help timed out")

    monkeypatch.setattr(tickettree.TicketTree, "capability", boom)
    findings = _tickets_findings(project_v7, monkeypatch, probe=True)
    cap = next(f for f in findings if f.check == "tickets.capability")
    assert (cap.severity, cap.detail) == ("problem", {"kind": "timeout"})


def test_tickets_preflight_capability_not_run_executes_nothing(project_v7, monkeypatch):
    """Without `probe_capability` the project's script is never executed (plain
    validate runs no project-controlled command); a note says so. Ablation: probe
    unconditionally and the stub below raises."""
    from bmad_loop import tickettree

    def never(self):
        raise AssertionError("capability probed without probe_capability")

    monkeypatch.setattr(tickettree.TicketTree, "capability", never)
    findings = _tickets_findings(project_v7, monkeypatch)
    note = next(f for f in findings if f.check == "tickets.capability-not-run")
    assert (note.severity, note.detail) == ("ok", {"run": False})
    assert "--probes" in note.message


def test_tickets_script_rel_is_the_v7_marker():
    """The script tickets mode runs IS the era marker bmadconfig probes."""
    from bmad_loop import bmadconfig

    assert install_mod.TICKETS_SCRIPT_REL == bmadconfig.V7_MARKER_REL.as_posix()


def test_bmod_method_version_reads_the_first_tree_with_one(tmp_path):
    """Display only: the first tree carrying a `[bmod] version`, None when none does."""
    assert install_mod.bmod_method_version(tmp_path, [".claude/skills"]) is None
    manifest = tmp_path / ".agents/skills" / install_mod.BMOD_METHOD_MANIFEST
    manifest.parent.mkdir(parents=True)
    manifest.write_text('[bmod]\ncode = "method"\nversion = "6.13.0"\n', encoding="utf-8")
    assert (
        install_mod.bmod_method_version(tmp_path, [".claude/skills", ".agents/skills"]) == "6.13.0"
    )


def test_missing_tickets_support_findings_split_absent_from_stale(tmp_path):
    """Tickets mode needs a dev primitive whose step-01 resolves a ticket from the
    tree: a half install (`-missing`) and a pre-v7 one (`-stale`) are separate ids,
    and the v7 build-auto clears both. Ablation: drop the marker check and the
    stale leg FAILS."""
    from bmad_loop.checks import VALIDATE_CHECKS
    from bmad_loop.install import (
        DEV_PRIMITIVE_NEW,
        TICKETS_PROBE_FILE,
        TICKETS_PROBE_TEXT,
        missing_tickets_support,
    )

    tree = ".claude/skills"
    absent = missing_tickets_support(tmp_path, [tree])
    assert [f.check for f in absent] == ["skills.tickets-dispatch-missing"]

    install_build_auto_v7_skill(tmp_path, tree, tickets_route=False)
    stale = missing_tickets_support(tmp_path, [tree])
    assert [f.check for f in stale] == ["skills.tickets-dispatch-stale"]
    assert stale[0].detail == {
        "tree": tree,
        "skill": DEV_PRIMITIVE_NEW,
        "file": TICKETS_PROBE_FILE,
        "marker": TICKETS_PROBE_TEXT,
    }
    assert all(f.check in VALIDATE_CHECKS for f in (*absent, *stale))

    install_build_auto_v7_skill(tmp_path, tree)
    assert missing_tickets_support(tmp_path, [tree]) == []


# The BMAD v7 lens shape (BMAD-METHOD #2861), trimmed from the shipped
# bmad-build-auto/customize.toml: a `review` selection plus two lens sets. Every
# shipped lens says "Do not invoke any skill" — the derived requirement is empty.
LENS_CUSTOMIZE = '''
[workflow]
review = "quick"

[[workflow.quick_lenses]]
id = "quick"
name = "Quick"
instruction = """
Launch a context-free subagent with this prompt:

Read `{plan_file}` and the unified diff at `{diff_file}`. Report findings.
Do not invoke any skill, and do not spawn subagents of your own.
"""

[[workflow.thorough_lenses]]
id = "blind-hunter"
name = "Blind Hunter"
instruction = """
Launch a context-free subagent with this prompt:

CONTENT: the unified diff at `{diff_file}`.
Do not invoke any skill, and do not spawn subagents of your own.
"""

[[workflow.thorough_lenses]]
id = "edge-case-hunter"
name = "Edge Case Hunter"
instruction = """
Launch a context-free subagent with this prompt:

Read `{skill-root}/review-prompts/edge-case-hunter.md` completely and follow it.
Do not invoke any skill, and do not spawn subagents of your own.
"""
'''

_HUNTERS = {"bmad-review-adversarial-general", "bmad-review-edge-case-hunter"}


def _lens_tree(root, customize=LENS_CUSTOMIZE):
    """A v7 primitive (bmad-build-auto) carrying ``customize``, alone in its tree."""
    tree = get_profile("claude").skill_tree
    _install_dev_auto(root, tree, skill=DEV_PRIMITIVE_NEW, customize=customize)
    return tree


def test_v7_lens_sets_require_no_review_skill(tmp_path):
    """#768: a v7 tree reviews through its own lens prompts and invokes no skill, so
    neither the merged reviewer nor the two long-deleted hunters is demanded.
    Ablation: with the lens path removed from resolve_review_layers the shape reads
    as unknown and the static fallback FAILs on both hunters."""
    tree = _lens_tree(tmp_path)
    assert not (tmp_path / tree / "bmad-review").exists()

    assert missing_base_skills(tmp_path, [tree]) == []


def test_v7_lens_resolution_is_layer_driven(tmp_path):
    tree = _lens_tree(tmp_path)

    resolved = resolve_review_layers(tmp_path, tree)

    assert resolved is not None
    assert resolved.source == "customize.toml"
    assert resolved.layer_driven is True
    assert resolved.required == {}
    assert resolved.advisory == {}
    # BOTH sets count: the selection that runs is decided at run time
    assert resolved.active_layers == ("quick", "blind-hunter", "edge-case-hunter")
    assert resolved.lens_sets == ("quick", "thorough")
    assert resolved.selection == "quick"


def test_v7_lens_invoking_a_skill_is_required_in_either_set(tmp_path):
    """A thorough lens runs whenever the run asks for thorough (`auto` on a full
    route, `--set workflow.review=thorough`, `[tickets] thorough_review`), so a
    skill it invokes is required even while the configured selection is quick."""
    invoking = LENS_CUSTOMIZE.replace(
        "Read `{skill-root}/review-prompts/edge-case-hunter.md` completely and follow it.",
        "Invoke the `bmad-foo` skill on this diff.",
    )
    tree = _lens_tree(tmp_path, invoking)

    problems = missing_base_skills(tmp_path, [tree])

    assert [p.check for p in problems] == ["skills.review-layer-missing"]
    assert problems[0].severity == "problem"
    assert problems[0].detail["skill"] == "bmad-foo"
    assert problems[0].detail["layers"] == ["edge-case-hunter"]

    _install_skills(tmp_path, tree, {"bmad-foo": ()})
    assert missing_base_skills(tmp_path, [tree]) == []


def test_v7_gated_lens_skill_is_advisory(tmp_path):
    """#260: a `when`-gated lens may never run, so its skill only warns."""
    gated = LENS_CUSTOMIZE.replace(
        'name = "Blind Hunter"\n',
        'name = "Blind Hunter"\nwhen = "the diff touches auth"\n',
    ).replace(
        "CONTENT: the unified diff at `{diff_file}`.",
        "Invoke the `bmad-foo` skill on this diff.",
    )
    tree = _lens_tree(tmp_path, gated)

    findings = missing_base_skills(tmp_path, [tree])

    assert [(f.check, f.severity) for f in findings] == [
        ("skills.review-layer-unresolved", "warning")
    ]
    assert findings[0].detail["layers"] == ["blind-hunter"]


def test_v7_lens_override_replaces_by_id(tmp_path):
    """The lens sets merge with project overrides keyed on `id`, per set — the
    same deep merge BMAD's resolver applies at run time."""
    tree = _lens_tree(tmp_path)
    override = _write_override(
        tmp_path,
        '[[workflow.thorough_lenses]]\nid = "blind-hunter"\n'
        'instruction = "Invoke the `bmad-foo` skill on this diff."\n',
        skill=DEV_PRIMITIVE_NEW,
    )

    problems = missing_base_skills(tmp_path, [tree])
    assert [p.check for p in problems] == ["skills.review-layer-missing"]
    assert problems[0].detail["layers"] == ["blind-hunter"]

    # an override emptying the lens disables it: nothing is required any more
    override.write_text(
        '[[workflow.thorough_lenses]]\nid = "blind-hunter"\ninstruction = ""\n',
        encoding="utf-8",
    )
    assert missing_base_skills(tmp_path, [tree]) == []
    resolved = resolve_review_layers(tmp_path, tree)
    assert resolved is not None
    assert "blind-hunter" not in resolved.active_layers


_ALL_LENSES_OFF = (
    '[[workflow.quick_lenses]]\nid = "quick"\ninstruction = ""\n'
    '[[workflow.thorough_lenses]]\nid = "blind-hunter"\ninstruction = ""\n'
    '[[workflow.thorough_lenses]]\nid = "edge-case-hunter"\ninstruction = ""\n'
)


def test_v7_all_lenses_disabled_is_reported(tmp_path):
    """Every lens disabled under `auto` leaves the run nothing to launch on either
    route. Ablation: drop the lens branch's empty check and this goes green."""
    tree = _lens_tree(tmp_path)
    _write_override(
        tmp_path, '[workflow]\nreview = "auto"\n' + _ALL_LENSES_OFF, skill=DEV_PRIMITIVE_NEW
    )

    problems = missing_base_skills(tmp_path, [tree])

    assert [p.check for p in problems] == ["skills.review-layers-empty"]
    assert problems[0].severity == "problem"
    assert "[[workflow.quick_lenses]]" in problems[0].message
    assert "[[workflow.thorough_lenses]]" in problems[0].message


@pytest.mark.parametrize(
    ("selection", "disabled", "empty_table"),
    [
        ("quick", '[[workflow.quick_lenses]]\nid = "quick"\ninstruction = ""\n', "quick_lenses"),
        (
            "thorough",
            '[[workflow.thorough_lenses]]\nid = "blind-hunter"\ninstruction = ""\n'
            '[[workflow.thorough_lenses]]\nid = "edge-case-hunter"\ninstruction = ""\n',
            "thorough_lenses",
        ),
    ],
)
def test_v7_selected_lens_set_disabled_is_reported(tmp_path, selection, disabled, empty_table):
    """`quick`/`thorough` launch only their own set, so an enabled lens in the OTHER
    set cannot serve the run. Ablation: check the combined active lenses instead of
    the selected set and this goes green."""
    tree = _lens_tree(tmp_path)
    _write_override(
        tmp_path, f'[workflow]\nreview = "{selection}"\n' + disabled, skill=DEV_PRIMITIVE_NEW
    )

    problems = missing_base_skills(tmp_path, [tree])

    assert [p.check for p in problems] == ["skills.review-layers-empty"]
    assert f"[[workflow.{empty_table}]]" in problems[0].message
    # the set that cannot run is not offered as the culprit
    other = "thorough_lenses" if empty_table == "quick_lenses" else "quick_lenses"
    assert other not in problems[0].message


def test_v7_auto_selection_needs_one_enabled_set(tmp_path):
    """`auto` may route to either set, so one disabled set is not a HALT."""
    tree = _lens_tree(tmp_path)
    _write_override(
        tmp_path,
        '[workflow]\nreview = "auto"\n[[workflow.quick_lenses]]\nid = "quick"\ninstruction = ""\n',
        skill=DEV_PRIMITIVE_NEW,
    )

    assert missing_base_skills(tmp_path, [tree]) == []
    resolved = resolve_review_layers(tmp_path, tree)
    assert resolved is not None and resolved.active_sets == ("thorough",)


@pytest.mark.parametrize("key", ["id", "code"])
@pytest.mark.parametrize("value", ['["quick"]', "{ a = 1 }", "1", '""'])
def test_v7_lens_override_with_malformed_key_is_reported_not_raised(tmp_path, key, value):
    """v7's loader accepts only a non-empty string merge key and refuses to render
    the skill otherwise; the preflight reports the override as a problem instead of
    crashing with TypeError on an unhashable key, and leaves the file out whole.
    Ablation: drop the `_MalformedMergeKey` guard and the array/table cases raise
    TypeError out of missing_base_skills while the int/empty cases go clean."""
    tree = _lens_tree(tmp_path)
    shipped = LENS_CUSTOMIZE if key == "id" else LENS_CUSTOMIZE.replace("\nid = ", "\ncode = ")
    _lens_tree(tmp_path, shipped)
    _write_override(
        tmp_path,
        f'[[workflow.quick_lenses]]\n{key} = {value}\ninstruction = ""\n',
        skill=DEV_PRIMITIVE_NEW,
    )

    findings = missing_base_skills(tmp_path, [tree])

    assert [(f.check, f.severity) for f in findings] == [("skills.customize-unreadable", "problem")]
    assert "fails to start" in findings[0].message
    resolved = resolve_review_layers(tmp_path, tree)
    assert resolved is not None
    assert "quick" in resolved.active_sets


def test_v7_unparseable_override_is_a_problem(tmp_path):
    """v7 renders the dev skill through a strict loader that raises on invalid TOML
    in an override, so no dev run starts; the layer-era warning would let the run
    preflight pass. Ablation: report it as a warning on every tree and this fails."""
    tree = _lens_tree(tmp_path)
    _write_override(tmp_path, "this is not = valid toml [[[", skill=DEV_PRIMITIVE_NEW)

    findings = missing_base_skills(tmp_path, [tree])

    assert [(f.check, f.severity) for f in findings] == [("skills.customize-unreadable", "problem")]


def test_v7_all_lenses_disabled_with_review_none_is_clean(tmp_path):
    """`review = "none"` launches no lens by design, so empty sets are legitimate.
    Ablation: drop the `selection != "none"` guard and this reports empty lenses."""
    tree = _lens_tree(tmp_path)
    _write_override(
        tmp_path, '[workflow]\nreview = "none"\n' + _ALL_LENSES_OFF, skill=DEV_PRIMITIVE_NEW
    )

    assert missing_base_skills(tmp_path, [tree]) == []


def test_v7_invalid_review_selection_is_a_problem(tmp_path):
    """bmad-build-auto's workflow.md HALTs every run on a `workflow.review` outside
    none/quick/thorough/auto — shipped or overridden, the last string wins."""
    from bmad_loop.checks import VALIDATE_CHECKS

    assert "skills.review-selection-invalid" in VALIDATE_CHECKS
    tree = _lens_tree(tmp_path, LENS_CUSTOMIZE.replace('review = "quick"', 'review = "deep"'))

    problems = missing_base_skills(tmp_path, [tree])
    assert [p.check for p in problems] == ["skills.review-selection-invalid"]
    assert problems[0].detail["selection"] == "deep"

    # an override fixing it clears the problem...
    override = _write_override(tmp_path, '[workflow]\nreview = "auto"\n', skill=DEV_PRIMITIVE_NEW)
    assert missing_base_skills(tmp_path, [tree]) == []

    # ...and an override breaking a valid shipped value raises it
    _lens_tree(tmp_path)
    override.write_text('[workflow]\nreview = "deep"\n', encoding="utf-8")
    problems = missing_base_skills(tmp_path, [tree])
    assert [p.check for p in problems] == ["skills.review-selection-invalid"]


@pytest.mark.parametrize(
    ("literal", "shown"), [("false", "false"), ("1", "1"), ('["quick"]', '["quick"]')]
)
def test_v7_non_string_review_selection_is_a_problem(tmp_path, literal, shown):
    """A non-string `review` is not "unset": the override still replaces the shipped
    value and the template HALTs on it. Ablation: drop non-string values in
    `_review_selection_of` and the shipped `quick` wins, reporting nothing."""
    tree = _lens_tree(tmp_path)
    _write_override(tmp_path, f"[workflow]\nreview = {literal}\n", skill=DEV_PRIMITIVE_NEW)

    problems = missing_base_skills(tmp_path, [tree])

    assert [p.check for p in problems] == ["skills.review-selection-invalid"]
    assert problems[0].detail["selection"] == shown


def test_review_layers_shape_still_wins_over_lenses(tmp_path):
    """A shipped config carrying review layers keeps the v6.10-6.12 contract even
    when it also carries lens tables: its layers decide the requirement."""
    both = LAYER_CUSTOMIZE + LENS_CUSTOMIZE.replace('[workflow]\nreview = "quick"\n', "")
    tree = _lens_tree(tmp_path, both)

    resolved = resolve_review_layers(tmp_path, tree)

    assert resolved is not None
    assert resolved.lens_sets == ()
    assert resolved.required == {
        "bmad-review": ("blind-hunter", "edge-case-hunter", "verification-gap")
    }
    assert [p.check for p in missing_base_skills(tmp_path, [tree])] == [
        "skills.review-layer-missing"
    ]


def test_v7_leftover_review_layers_override_is_inert(tmp_path):
    """A v7 run reads only the lens sets, so a `review_layers` override left over
    from a v6 install must not pull the preflight onto the layer path and require
    the skills those dead layers name. Ablation: decide the shape on the MERGED
    layers instead of the shipped file and bmad-review is required."""
    tree = _lens_tree(tmp_path)
    _write_override(
        tmp_path,
        '[[workflow.review_layers]]\nid = "blind-hunter"\n'
        'instruction = "Invoke the `bmad-review` skill with only the `adversarial` lens"\n',
        skill=DEV_PRIMITIVE_NEW,
    )

    assert missing_base_skills(tmp_path, [tree]) == []
    resolved = resolve_review_layers(tmp_path, tree)
    assert resolved is not None and resolved.lens_sets == ("quick", "thorough")


def test_unresolved_primitive_reports_only_base_missing(tmp_path):
    """#768: with no primitive there is nothing to derive reviewers from, so the
    one finding is the root cause — not the deleted hunters on top of it.
    Ablation: remove the early return in _review_findings and both hunters FAIL."""
    tree = get_profile("claude").skill_tree

    problems = missing_base_skills(tmp_path, [tree])

    assert [(p.check, p.detail["skill"]) for p in problems] == [
        ("skills.base-missing", DEV_PRIMITIVE_NEW)
    ]
    assert not any(h in p.message for p in problems for h in _HUNTERS)


def test_tickets_dispatch_skips_unresolved_primitive(tmp_path):
    """Callers that also run missing_base_skills skip an unresolved tree (it is
    already reported); the default still reports it, under the CURRENT name —
    never the legacy bmad-dev-auto dir nobody would install."""
    from bmad_loop.install import missing_tickets_support

    tree = get_profile("claude").skill_tree

    assert missing_tickets_support(tmp_path, [tree], skip_unresolved=True) == []
    reported = missing_tickets_support(tmp_path, [tree])
    assert [f.check for f in reported] == ["skills.tickets-dispatch-missing"]
    assert reported[0].detail["skill"] == DEV_PRIMITIVE_NEW
    assert DEV_PRIMITIVE_LEGACY not in reported[0].message
    # the combined preflight still refuses: the root cause is a problem
    assert [p.check for p in missing_base_skills(tmp_path, [tree])] == ["skills.base-missing"]


def test_stories_dispatch_skips_unresolved_primitive(tmp_path):
    from bmad_loop.install import missing_stories_support

    tree = get_profile("claude").skill_tree

    assert missing_stories_support(tmp_path, [tree], skip_unresolved=True) == []
    reported = missing_stories_support(tmp_path, [tree])
    assert [f.check for f in reported] == ["skills.stories-dispatch-missing"]
    assert reported[0].detail["skill"] == DEV_PRIMITIVE_NEW
    assert DEV_PRIMITIVE_LEGACY not in reported[0].message
    assert [p.check for p in missing_base_skills(tmp_path, [tree])] == ["skills.base-missing"]


def test_review_remediation_names_core_tools(tmp_path):
    """On v7 the merged bmad-review ships in core-tools, not the method module."""
    tree = get_profile("claude").skill_tree
    # unknown shape (unparseable customize.toml) → the static fallback
    _install_dev_auto(tmp_path, tree, skill=DEV_PRIMITIVE_NEW, customize="x\n")
    fallback = missing_base_skills(tmp_path, [tree])
    assert {f.detail["skill"] for f in fallback} == _HUNTERS
    assert all("core-tools" in f.message for f in fallback)

    _install_dev_auto(tmp_path, tree, skill=DEV_PRIMITIVE_NEW, customize=LAYER_CUSTOMIZE)
    derived = missing_base_skills(tmp_path, [tree])
    assert [f.check for f in derived] == ["skills.review-layer-missing"]
    assert "core-tools" in derived[0].message


@pytest.mark.parametrize(
    ("profile", "root"),
    [
        ("claude", ".claude/skills"),
        ("codex", ".agents/skills"),
        ("codex", ".codex/skills"),
        ("gemini", ".gemini/skills"),
        ("copilot", ".copilot/skills"),
    ],
)
def test_home_hint_names_a_copy_in_the_profiles_own_root(tmp_path, profile, root):
    """Switch off, a copy in one of the CLI's own user roots is named as a hint that
    offers `[skills] user_roots` — the run still refuses."""
    home = tmp_path / "home"
    project = tmp_path / "project"
    scope = _user_scope(profile, home, on=False)

    bare = missing_base_skills(project, [scope])
    assert "outside" not in bare[0].detail
    assert "a copy exists" not in bare[0].message

    _install_skills(home, root, {DEV_PRIMITIVE_NEW: ()})
    problems = missing_base_skills(project, [scope])

    assert [p.check for p in problems] == ["skills.base-missing"]
    expected = PurePosixPath("~", root, DEV_PRIMITIVE_NEW).as_posix()
    assert problems[0].detail["outside"] == expected
    assert expected in problems[0].message
    assert "`[skills] user_roots = true`" in problems[0].message
    assert "npx skills add" in problems[0].message


def test_home_hint_ignores_a_root_the_profile_does_not_load(tmp_path):
    """claude loads only `~/.claude/skills`: a copy in `~/.agents/skills` is no hint,
    since setting the switch would not make claude load it.

    Ablation: add `"~/.agents/skills"` to claude.toml's `[user_skills] roots` and
    the hint appears."""
    home = tmp_path / "home"
    _install_skills(home, ".agents/skills", {DEV_PRIMITIVE_NEW: ()})
    problems = missing_base_skills(tmp_path / "project", [_user_scope("claude", home, on=False)])

    assert [p.check for p in problems] == ["skills.base-missing"]
    assert "outside" not in problems[0].detail
    assert "a copy exists" not in problems[0].message


def test_home_hint_on_review_findings(tmp_path):
    home = tmp_path / "home"
    project = tmp_path / "project"
    scope = _user_scope("claude", home, on=False)
    tree = scope.tree
    _install_skills(home, ".claude/skills", {"bmad-review": (), **{h: () for h in _HUNTERS}})

    _install_dev_auto(project, tree, skill=DEV_PRIMITIVE_NEW, customize=LAYER_CUSTOMIZE)
    derived = missing_base_skills(project, [scope])
    assert derived[0].detail["outside"] == "~/.claude/skills/bmad-review"

    _install_dev_auto(project, tree, skill=DEV_PRIMITIVE_NEW, customize="x\n")
    fallback = missing_base_skills(project, [scope])
    assert {f.detail["outside"] for f in fallback} == {f"~/.claude/skills/{h}" for h in _HUNTERS}


def test_home_hint_absent_without_a_home_or_for_a_plain_tree(tmp_path):
    """No determinable home is no hint, and a plain tree string declares no user
    roots, so it never probes the home directory at all."""
    project = tmp_path / "project"
    no_home = missing_base_skills(project, [_user_scope("claude", None, on=False)])
    assert "outside" not in no_home[0].detail
    plain = missing_base_skills(project, [get_profile("claude").skill_tree])
    assert "outside" not in plain[0].detail


# --- user-level skill roots through SkillScope ---------------------------------


def _user_scope(profile, home, *, on, environ=None):
    """``profile``'s scope over a pinned ``home`` and environment."""
    from bmad_loop.skill_locate import scope_for

    return scope_for(get_profile(profile), resolve_user=on, home=home, environ=environ or {})


def test_scope_global_only_install_resolves_from_the_user_root(tmp_path):
    """Switch on: a global-only primitive resolves (no base-missing) and the findings
    about that copy name its root; a plain string still reports today's base-missing."""
    home, project = tmp_path / "home", tmp_path / "project"
    project.mkdir()
    # truncated primitive (no step-04) plus the merged reviewer, all in ~/.agents/skills
    _install_skills(
        home, ".agents/skills", {DEV_PRIMITIVE_NEW: ("customize.toml",), "bmad-review": ()}
    )
    scope = _user_scope("codex", home, on=True)

    findings = missing_base_skills(project, [scope])

    assert [f.check for f in findings] == ["skills.base-incomplete"]
    assert findings[0].detail["root"] == "~/.agents/skills"
    assert findings[0].detail["tree"] == ".agents/skills"
    assert findings[0].message.startswith(f"~/.agents/skills/{DEV_PRIMITIVE_NEW} is incomplete")
    assert resolve_dev_primitive(project, scope) == DEV_PRIMITIVE_NEW
    # the plain string, and the switch off, never resolve from home
    assert [f.check for f in missing_base_skills(project, [".agents/skills"])] == [
        "skills.base-missing"
    ]
    assert resolve_dev_primitive(project, _user_scope("codex", home, on=False)) is None


def test_scope_missing_primitive_names_searched_roots_and_the_home_hint(tmp_path):
    home, project = tmp_path / "home", tmp_path / "project"
    project.mkdir()

    [on] = missing_base_skills(project, [_user_scope("codex", home, on=True)])
    assert on.check == "skills.base-missing"
    assert on.detail["searched"] == [".agents/skills", "~/.agents/skills", "~/.codex/skills"]
    assert "outside" not in on.detail

    _install_skills(home, ".codex/skills", {DEV_PRIMITIVE_NEW: ()})
    [off] = missing_base_skills(project, [_user_scope("codex", home, on=False)])
    assert off.check == "skills.base-missing"
    assert "searched" not in off.detail
    assert off.detail["outside"] == f"~/.codex/skills/{DEV_PRIMITIVE_NEW}"
    assert "which this CLI loads" in off.message
    assert "`[skills] user_roots = true`" in off.message


def _shadow_layout(tmp_path, tree, home_root):
    home, project = tmp_path / "home", tmp_path / "project"
    install_build_auto_skill(project, tree)
    _install_skills(home, home_root, {DEV_PRIMITIVE_NEW: ()})
    return home, project


def _checks(findings, check):
    return [f for f in findings if f.check == check]


def test_user_shadow_claude_personal_copy_overrides_with_the_switch_off(tmp_path):
    home, project = _shadow_layout(tmp_path, ".claude/skills", ".claude/skills")

    off = missing_base_skills(project, [_user_scope("claude", home, on=False)])
    [shadow] = _checks(off, "skills.user-shadow")
    assert shadow.severity == "warning"
    assert shadow.detail == {
        "tree": ".claude/skills",
        "skill": DEV_PRIMITIVE_NEW,
        "checked": f".claude/skills/{DEV_PRIMITIVE_NEW}",
        "other": f"~/.claude/skills/{DEV_PRIMITIVE_NEW}",
        "precedence": "user",
        "kind": "overrides",
    }
    # switch on: the checks read the personal copy itself, so nothing is shadowed
    on = missing_base_skills(project, [_user_scope("claude", home, on=True)])
    assert not _checks(on, "skills.user-shadow")
    # a plain string never looks at home
    assert not _checks(missing_base_skills(project, [".claude/skills"]), "skills.user-shadow")


def test_user_shadow_codex_unordered_copies_compete(tmp_path):
    home, project = _shadow_layout(tmp_path, ".agents/skills", ".agents/skills")

    for on in (False, True):
        findings = missing_base_skills(project, [_user_scope("codex", home, on=on)])
        [shadow] = _checks(findings, "skills.user-shadow")
        assert shadow.detail["kind"] == "competes"
        assert shadow.detail["precedence"] == "unordered"


def test_user_shadow_gemini_project_precedence_is_no_shadow(tmp_path):
    """Negative: gemini's workspace copy wins, so a user copy shadows nothing.
    Ablation: drop the precedence test in skill_locate.shadow and this fails."""
    home, project = _shadow_layout(tmp_path, ".agents/skills", ".agents/skills")

    for on in (False, True):
        findings = missing_base_skills(project, [_user_scope("gemini", home, on=on)])
        assert not _checks(findings, "skills.user-shadow")


def test_user_root_unavailable_is_reported_only_with_the_switch_on(tmp_path):
    home, project = tmp_path / "home", tmp_path / "project"
    install_build_auto_skill(project, ".agents/skills")
    environ = {"CODEX_HOME": str(tmp_path / "codex")}

    off = missing_base_skills(project, [_user_scope("codex", home, on=False, environ=environ)])
    assert not _checks(off, "skills.user-root-unavailable")

    on = missing_base_skills(project, [_user_scope("codex", home, on=True, environ=environ)])
    [finding] = _checks(on, "skills.user-root-unavailable")
    assert finding.severity == "warning"
    assert finding.detail == {
        "tree": ".agents/skills",
        "root": "~/.codex/skills",
        "reason": "env:CODEX_HOME",
    }
    assert "CODEX_HOME is set" in finding.message


def _bmod_method(root, tree, version):
    d = root / tree / "bmod-method"
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text("# bmod-method\n", encoding="utf-8")
    (d / "bmod.toml").write_text(f'[bmod]\nversion = "{version}"\n', encoding="utf-8")


def test_user_root_version_skew_warns_when_module_records_differ(tmp_path):
    home, project = tmp_path / "home", tmp_path / "project"
    install_build_auto_skill(project, ".agents/skills")
    _bmod_method(project, ".agents/skills", "6.13.0")
    _bmod_method(home, ".agents/skills", "6.13.0")
    scope = _user_scope("codex", home, on=True)

    assert not _checks(missing_base_skills(project, [scope]), "skills.user-root-version-skew")

    _bmod_method(home, ".agents/skills", "6.12.0")
    [skew] = _checks(missing_base_skills(project, [scope]), "skills.user-root-version-skew")
    assert skew.severity == "warning"
    assert skew.detail == {
        "tree": ".agents/skills",
        "root": "~/.agents/skills",
        "user_version": "6.12.0",
        "project_version": "6.13.0",
    }
    # the project record still answers the display-only version
    assert install_mod.bmod_method_version(project, [scope]) == "6.13.0"


def test_render_probe_stages_a_user_root_primitive(tmp_path):
    project, marker, primitive = _probe_project(tmp_path, RENDER_PROBE_OK_BODY, ".agents/skills")
    home = tmp_path / "home"
    (home / ".agents/skills").mkdir(parents=True)
    shutil.move(primitive, home / ".agents/skills" / DEV_PRIMITIVE_NEW)
    scope = _user_scope("codex", home, on=True)

    [finding] = dev_renderer_probe(project, [scope])

    assert finding.severity == "ok", finding.message
    assert finding.detail["root"] == "~/.agents/skills"
    assert finding.message.startswith(f"~/.agents/skills/{DEV_PRIMITIVE_NEW} renders cleanly")
    ran = json.loads(marker.read_text(encoding="utf-8"))
    assert Path(ran["skill"]) == Path(ran["root"]) / ".agents/skills" / DEV_PRIMITIVE_NEW
    assert ran["skill_md"] is True
    # switch off: the project tree has no primitive, so there is nothing to render
    [off] = dev_renderer_probe(project, [_user_scope("codex", home, on=False)])
    assert off.detail == {"trees": [".agents/skills"]}


def test_review_layers_read_the_user_copy_with_project_local_overrides(tmp_path):
    home, project = tmp_path / "home", tmp_path / "project"
    project.mkdir()
    _install_dev_auto(home, ".agents/skills", skill=DEV_PRIMITIVE_NEW, customize=LAYER_CUSTOMIZE)
    extra = (
        '[[workflow.review_layers]]\nid = "extra"\n'
        'instruction = "Invoke the `bmad-review-extra` skill on this diff"\n'
    )
    override = project / install_mod.CUSTOMIZE_DIR / f"{DEV_PRIMITIVE_NEW}.toml"
    override.parent.mkdir(parents=True)
    override.write_text(extra, encoding="utf-8")
    # an override beside the user copy is not the project's and is never read
    stray = home / install_mod.CUSTOMIZE_DIR / f"{DEV_PRIMITIVE_NEW}.toml"
    stray.parent.mkdir(parents=True)
    stray.write_text(extra.replace("extra", "stray"), encoding="utf-8")
    scope = _user_scope("codex", home, on=True)

    resolved = resolve_review_layers(project, scope)

    assert resolved is not None
    assert set(resolved.required) == {"bmad-review", "bmad-review-extra"}
    assert resolve_review_layers(project, _user_scope("codex", home, on=False)) is None


def test_user_root_skill_ids_keep_only_bmad_module_skills(tmp_path):
    """A personal skill in the same root stays out. Ablation: collect every folder of
    the user root instead of the candidates + module records and this fails."""
    home, project = tmp_path / "home", tmp_path / "project"
    project.mkdir()
    _install_skills(
        home,
        ".agents/skills",
        {DEV_PRIMITIVE_NEW: (), "bmad-agent-po": (), "my-notes": (), "bmad-loop-sweep": ()},
    )
    _bmod_method(home, ".agents/skills", "6.13.0")
    record = home / ".agents/skills/bmod-method/bmod.toml"
    record.write_text(
        '[bmod]\nversion = "6.13.0"\nskills = ["bmad-agent-po", "../escape", "*"]\n',
        encoding="utf-8",
    )
    # the project copy of the sweep skill wins under codex's project-first lookup
    _install_skills(project, ".agents/skills", {"bmad-loop-sweep": ()})
    scope = _user_scope("codex", home, on=True)

    ids = install_mod.user_root_skill_ids(project, scope, "bmad-loop-sweep")

    assert DEV_PRIMITIVE_NEW in ids and "bmad-agent-po" in ids
    assert "my-notes" not in ids
    assert "bmad-loop-sweep" not in ids
    assert not any(".." in i or "*" in i for i in ids)
    assert install_mod.user_root_skill_ids(project, _user_scope("codex", home, on=False)) == ()


def test_skill_root_findings_name_the_resolving_root(tmp_path):
    home, project = tmp_path / "home", tmp_path / "project"
    project.mkdir()
    _install_skills(home, ".agents/skills", {**_era_catalog(DEV_PRIMITIVE_NEW), "bmad-review": ()})
    scope = _user_scope("codex", home, on=True)

    lines = install_mod.skill_root_findings(project, [scope])

    assert lines and all(f.check == "skills.root" and f.severity == "ok" for f in lines)
    by_skill = {f.detail["skill"]: f.detail for f in lines}
    assert by_skill[DEV_PRIMITIVE_NEW] == {
        "tree": ".agents/skills",
        "skill": DEV_PRIMITIVE_NEW,
        "root": "~/.agents/skills",
        "origin": "user",
    }
    # never part of the preflight's finding list
    assert not _checks(missing_base_skills(project, [scope]), "skills.root")


def test_skill_trees_outside_skips_user_root_skills(tmp_path):
    home, project = tmp_path / "home", tmp_path / "project"
    project.mkdir()
    _install_skills(home, ".agents/skills", {**_era_catalog(DEV_PRIMITIVE_NEW), "bmad-review": ()})
    scope = _user_scope("codex", home, on=True)

    assert install_mod.skill_trees_outside(project, project, [scope], isolation="worktree") == []
