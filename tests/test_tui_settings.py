"""PolicyDoc edit-model semantics (comment preservation, unset-vs-empty,
stage-table lifecycle, authoritative validation) plus Pilot tests proving the
settings screen produces a minimal diff on save and blocks invalid values.

Structural assertions parse the dumped TOML instead of substring-matching:
POLICY_TEMPLATE contains commented example lines like '# [adapter.dev]' that
make substring checks lie."""

from __future__ import annotations

import shutil
import sys
import tomllib

import pytest
from conftest import grant_plugin, write_repo_root_override
from test_tui_app import until
from textual.widgets import Collapsible, Input, Select, Switch

from bmad_loop import platform_util
from bmad_loop import policy as policy_mod
from bmad_loop import runs
from bmad_loop.plugins import GrantSet, load_plugins, store
from bmad_loop.plugins.digest import read_tree
from bmad_loop.plugins.loader import PLUGIN_FILE, USER_PLUGINS_REL
from bmad_loop.policy import POLICY_FILE, POLICY_TEMPLATE
from bmad_loop.settings_schema import plugin_field_wid
from bmad_loop.tui import settings as settings_mod
from bmad_loop.tui.app import BmadLoopApp
from bmad_loop.tui.screens.dashboard import DashboardScreen
from bmad_loop.tui.screens.settings_screen import SettingsScreen, plugin_wid
from bmad_loop.tui.settings import PolicyDoc


def fresh_doc(tmp_path) -> PolicyDoc:
    return PolicyDoc.load(tmp_path / "missing-policy.toml")  # template-backed


def test_load_missing_file_starts_from_template(tmp_path):
    doc = fresh_doc(tmp_path)
    assert doc.get("limits", "max_review_cycles") == 3
    assert "# bmad-loop orchestration policy" in doc.dumps()
    assert doc.validate() is None


def test_set_preserves_comments_with_minimal_diff(tmp_path):
    path = tmp_path / "policy.toml"
    path.write_text(POLICY_TEMPLATE, encoding="utf-8")
    doc = PolicyDoc.load(path)
    doc.set("limits", "max_review_cycles", 5)
    doc.save(path, confine_root=tmp_path)
    new = path.read_text(encoding="utf-8")
    assert "# cache reads bill at ~0.1x" in new
    changed = set(POLICY_TEMPLATE.splitlines()) ^ set(new.splitlines())
    assert changed == {"max_review_cycles = 3", "max_review_cycles = 5"}


def test_clear_deletes_key_and_default_applies(tmp_path):
    doc = fresh_doc(tmp_path)
    doc.set("gates", "mode", None)
    assert doc.get("gates", "mode") is None
    assert "mode" not in tomllib.loads(doc.dumps())["gates"]
    assert policy_mod.loads(doc.dumps()).gates.mode == "per-epic"


def test_stage_table_set_and_clear(tmp_path):
    doc = fresh_doc(tmp_path)
    doc.set("adapter.dev", "model", "opus")
    assert policy_mod.loads(doc.dumps()).adapter.dev.model == "opus"
    doc.set("adapter.dev", "model", None)
    # the emptied stage table is dropped entirely: unset = inherit
    assert "dev" not in tomllib.loads(doc.dumps())["adapter"]
    assert policy_mod.loads(doc.dumps()).adapter.dev.model is None
    # the base [adapter] table is untouched
    assert doc.get("adapter", "name") == "claude"


def test_stage_table_with_remaining_keys_survives_clear(tmp_path):
    doc = fresh_doc(tmp_path)
    doc.set("adapter.review", "name", "codex")
    doc.set("adapter.review", "model", "gpt-5-codex")
    doc.set("adapter.review", "model", None)
    assert tomllib.loads(doc.dumps())["adapter"]["review"] == {"name": "codex"}


def test_extra_args_none_vs_empty(tmp_path):
    doc = fresh_doc(tmp_path)
    assert policy_mod.loads(doc.dumps()).adapter.extra_args is None
    doc.set("adapter", "extra_args", [])
    assert policy_mod.loads(doc.dumps()).adapter.extra_args == ()
    doc.set("adapter", "extra_args", None)
    assert policy_mod.loads(doc.dumps()).adapter.extra_args is None


def test_scalar_added_next_to_existing_stage_table_parses(tmp_path):
    # tomlkit must place a new [adapter] scalar before the [adapter.dev]
    # header, not after it (where TOML would assign it to the stage table)
    doc = fresh_doc(tmp_path)
    doc.set("adapter.dev", "model", "opus")
    doc.set("adapter", "extra_args", ["--foo"])
    pol = policy_mod.loads(doc.dumps())
    assert pol.adapter.extra_args == ("--foo",)
    assert pol.adapter.dev.model == "opus"


def test_adapter_timing_knobs_round_trip(tmp_path):
    # unset -> inherit (None on base and stages); set a number -> persisted;
    # clear -> back to inherit. Mirrors how the TUI int/float collect maps an
    # empty box to None (delete key) and a value to the parsed number.
    doc = fresh_doc(tmp_path)
    base = policy_mod.loads(doc.dumps()).adapter
    assert base.usage_grace_s is None and base.stop_without_result_nudges is None

    doc.set("adapter", "usage_grace_s", 6.0)
    doc.set("adapter.review", "stop_without_result_nudges", 5)
    pol = policy_mod.loads(doc.dumps())
    assert pol.adapter.usage_grace_s == 6.0
    assert pol.adapter.resolved("review").stop_without_result_nudges == 5
    assert doc.validate() is None

    doc.set("adapter", "usage_grace_s", None)
    assert policy_mod.loads(doc.dumps()).adapter.usage_grace_s is None


def test_validate_surfaces_policy_error(tmp_path):
    doc = fresh_doc(tmp_path)
    doc.set("gates", "mode", "bogus")
    error = doc.validate()
    assert error is not None and "gates.mode" in error
    doc.set("gates", "mode", "none")
    assert doc.validate() is None


def test_save_creates_parent_and_leaves_no_tmp(tmp_path):
    path = tmp_path / ".bmad-loop" / "policy.toml"
    doc = PolicyDoc.load(path)
    doc.set("limits", "max_dev_attempts", 3)
    doc.save(path, confine_root=tmp_path)
    assert policy_mod.load(path).limits.max_dev_attempts == 3
    # name-agnostic on purpose: it grades "nothing left behind", not which name the
    # temp had, so it survived the #363 move from a fixed `.toml.tmp` to the helper's
    # mkstemp name unchanged.
    assert list(path.parent.iterdir()) == [path]


def test_save_failure_raises_and_keeps_the_file(tmp_path, monkeypatch):
    """#363. `save` is a read-modify-rewrite of `.bmad-loop/policy.toml`, and its
    hand-rolled temp was the fixed name `policy.toml.tmp` — gitignored by nothing,
    and byte-identical to the one `policy.write_mux_backend` built, so the settings
    editor and the mux writer raced on one name. The helper's per-write `mkstemp`
    name removes the collision and the temp on any raise.

    It must RAISE rather than degrade: `settings_screen` catches OSError to show
    "save failed: …", so a swallowed error would render a success the operator's
    file does not have.

    Patched at the settings module's OWN binding, never `Path.write_text`: the
    helper writes through an `mkstemp` fd via `os.fdopen`, so a `Path` patch never
    fires and the test would pass having exercised nothing.

    Ablation A6: revert `save` to `tmp.write_text(...)` + `atomic_replace` and this
    reddens alone, as an AttributeError from `monkeypatch.setattr` — the binding
    disappears with the revert."""
    path = tmp_path / ".bmad-loop" / "policy.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[limits]\nmax_dev_attempts = 3\n", encoding="utf-8")
    before = path.read_bytes()

    doc = PolicyDoc.load(path)
    doc.set("limits", "max_dev_attempts", 9)

    def boom(path, text, *, confine_root, require_writable_target=False):
        raise OSError("disk full")

    monkeypatch.setattr(settings_mod, "atomic_write_text_confined", boom)
    with pytest.raises(OSError, match="disk full"):
        doc.save(path, confine_root=tmp_path)

    assert path.read_bytes() == before
    assert b"max_dev_attempts = 9" not in path.read_bytes()  # the mutation, not landed


def test_validate_with_project_enforces_plugin_coupling(tmp_path):
    """Passing project= runs every enabled in-process plugin's self-validation
    (the same check the engine runs at startup): unity's editor_mode='shared'
    requires scm.isolation='none', a coupling a flat per-key schema can't express
    and which loads()-only validation therefore misses."""
    schemas = {"unity": load_plugins()["unity"].settings}
    doc = PolicyDoc.load(tmp_path / "missing.toml")  # template-backed
    doc.set("plugins", "enabled", ["unity"])
    doc.set("plugins.unity", "editor_mode", "shared")
    doc.set("scm", "isolation", "worktree")  # invalid with shared
    # per-key validation alone can't see the coupling -> passes
    assert doc.validate(schemas) is None
    # with the project, the plugin's validate() rejects it
    err = doc.validate(schemas, project=tmp_path)
    assert err is not None and "isolation" in err


def test_validate_with_project_accepts_valid_coupling(tmp_path):
    schemas = {"unity": load_plugins()["unity"].settings}
    doc = PolicyDoc.load(tmp_path / "missing.toml")
    doc.set("plugins", "enabled", ["unity"])
    doc.set("plugins.unity", "editor_mode", "per_worktree")
    doc.set("scm", "isolation", "worktree")  # valid per_worktree combo
    assert doc.validate(schemas, project=tmp_path) is None


def test_validate_with_project_probes_that_project_not_cwd(tmp_path, monkeypatch):
    """The settings screen validates plugins against the project it edits, the way
    the engine does at startup: TEA's readiness gate reads `project`, never the
    process cwd. A TEA install in cwd must not satisfy a project that has none, and
    a project that has one validates from anywhere.

    ABLATION: drop `project=project` from the `.validate(pol, ...)` call in
    `PolicyDoc.validate` and the call raises TypeError (the registry requires it)."""
    selected = tmp_path / "selected"
    selected.mkdir()
    cwd = tmp_path / "cwd"
    (cwd / "_bmad" / "tea").mkdir(parents=True)
    (cwd / "_bmad" / "tea" / "config.yaml").write_text("test_artifacts: x\n", encoding="utf-8")
    monkeypatch.chdir(cwd)
    schemas = {"tea": load_plugins()["tea"].settings}
    doc = PolicyDoc.load(tmp_path / "missing.toml")
    doc.set("plugins", "enabled", ["tea"])
    error = doc.validate(schemas, project=selected)
    assert error is not None and "not installed" in error
    assert str(selected) in error

    (selected / "_bmad").mkdir()
    (selected / "_bmad" / "config.toml").write_text("[modules.tea]\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)  # no TEA here either way
    assert doc.validate(schemas, project=selected) is None


def test_validate_survives_an_undecodable_plugin_manifest(tmp_path):
    """The consumer half of `plugins/loader.py`'s read guard, and the reason that
    guard is not loader hygiene. `validate(project=...)` degrades on
    `except (PolicyError, PluginError)` and hands the message to the settings
    screen to render, but a non-UTF-8 project `plugin.toml` reached it as a raw
    `UnicodeDecodeError` — a ValueError, outside that tuple — so the settings
    surface died at construction instead of naming the file to fix.

    Not the coupling tests over again: those raise PluginError out of a plugin's
    own `validate()`, the *second* half of this try block. This one raises it out
    of `PluginRegistry.build`'s `load_plugins`, the half nothing graded. And
    `build` loads EVERY discovered plugin, not just the enabled ones, so the drop
    alone arms it — `plugins.enabled` is deliberately left untouched.

    ABLATION: revert the project read in `_discover_project` to
    `load_manifest(toml.read_text(encoding="utf-8"), ...)` and `validate` raises
    UnicodeDecodeError instead of returning a string."""
    pdir = tmp_path / USER_PLUGINS_REL / "bad"
    pdir.mkdir(parents=True)
    manifest = pdir / PLUGIN_FILE
    manifest.write_bytes(b'[plugin]\nname = "b\xffad"\napi_version = 1\n')
    # Self-verify the fixture before trusting what it proves: a file that decoded
    # fine would make the assertion below pass for the wrong reason.
    with pytest.raises(UnicodeDecodeError):
        manifest.read_text(encoding="utf-8")

    doc = PolicyDoc.load(tmp_path / "missing.toml")  # template-backed, valid
    assert doc.validate() is None  # the POLICY is fine; only the plugin read is not
    error = doc.validate(project=tmp_path)
    assert error is not None and "not valid UTF-8" in error
    assert str(manifest) in error  # the operator is told which file to fix


def test_validate_with_project_skips_disabled_plugin_coupling(tmp_path):
    """A bad coupling for a plugin that is NOT enabled is not flagged — its
    in-process module is never built, so there is nothing to self-validate."""
    schemas = {"unity": load_plugins()["unity"].settings}
    doc = PolicyDoc.load(tmp_path / "missing.toml")
    doc.set("plugins.unity", "editor_mode", "shared")
    doc.set("scm", "isolation", "worktree")  # would be invalid IF unity were enabled
    assert doc.validate(schemas, project=tmp_path) is None


def test_dotted_plugin_name_round_trips_as_one_quoted_table(tmp_path):
    """A manifest name is any non-empty string, so the settings section
    ``plugins.acme.tools`` names the ONE table [plugins."acme.tools"] that
    policy.py's per-plugin parse reads — get, set and delete alike — while an
    undotted plugin keeps its plain [plugins.<name>] header.

    ABLATION: split every section on "." in `PolicyDoc._path` and the value
    lands in nested [plugins.acme.tools] tables policy.py never matches."""
    path = tmp_path / "policy.toml"
    path.write_text(
        '[plugins]\nenabled = []\n\n[plugins."acme.tools"]\nretries = 2\n', encoding="utf-8"
    )
    doc = PolicyDoc.load(path)
    assert doc.get("plugins.acme.tools", "retries") == 2  # reads the existing quoted table

    doc.set("plugins.acme.tools", "retries", 7)
    doc.set("plugins.web.ui.v2", "port", 8080)  # a table created fresh
    doc.set("plugins.plain", "mode", "x")
    text = doc.dumps()
    parsed = tomllib.loads(text)["plugins"]
    assert parsed["acme.tools"] == {"retries": 7}
    assert parsed["web.ui.v2"] == {"port": 8080}
    assert set(parsed) == {"enabled", "acme.tools", "web.ui.v2", "plain"}  # nothing nested
    assert "[plugins.plain]" in text  # undotted output unchanged
    pol = policy_mod.loads(text)
    assert pol.plugin_setting("acme.tools", "retries") == 7
    assert pol.plugin_setting("web.ui.v2", "port") == 8080

    doc.set("plugins.web.ui.v2", "port", None)  # emptied table is dropped
    doc.set("plugins.acme.tools", "retries", None)
    assert doc.get("plugins.acme.tools", "retries") is None
    assert set(tomllib.loads(doc.dumps())["plugins"]) == {"enabled", "plain"}


# ----------------------------------------------------------- settings screen


async def open_settings(app, pilot) -> SettingsScreen:
    await until(pilot, lambda: isinstance(app.screen, DashboardScreen))
    await pilot.press("g")
    await until(pilot, lambda: isinstance(app.screen, SettingsScreen))
    # push_screen swaps app.screen before the form's fields mount; a bare screen-type
    # wait lets the first query_one NoMatches on a slow CI runner. The fields mount as
    # one batch, so waiting for any Input gates every later query_one in the callers.
    await until(pilot, lambda: bool(app.screen.query(Input)))
    return app.screen


def expand_all(screen) -> None:
    """Sections start collapsed; expand them so inner fields are focusable."""
    for c in screen.query(Collapsible):
        c.collapsed = False


def write_policy(project) -> None:
    path = project.project / POLICY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(POLICY_TEMPLATE, encoding="utf-8")


async def test_settings_screen_saves_minimal_diff(project):
    write_policy(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        screen.query_one("#limits-max_review_cycles", Input).value = "5"
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))
        new = (project.project / POLICY_FILE).read_text(encoding="utf-8")
        changed = set(POLICY_TEMPLATE.splitlines()) ^ set(new.splitlines())
        assert changed == {"max_review_cycles = 3", "max_review_cycles = 5"}


async def test_settings_screen_untouched_save_writes_nothing_new(project):
    write_policy(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        await open_settings(app, pilot)
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))
        assert (project.project / POLICY_FILE).read_text(encoding="utf-8") == POLICY_TEMPLATE


async def test_settings_screen_blocks_invalid_value(project):
    write_policy(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        screen.query_one("#limits-cache_read_weight", Input).value = "5"
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert isinstance(app.screen, SettingsScreen)
        from textual.widgets import Static

        strip = screen.query_one("#errors", Static)
        assert "cache_read_weight" in str(strip.content)
        assert (project.project / POLICY_FILE).read_text(encoding="utf-8") == POLICY_TEMPLATE


async def test_settings_screen_mux_backend_select_roundtrip(project):
    """The mux backend dropdown persists a chosen backend through the same save
    path as every other field — a regression guard for the str->select change and
    the runtime-injected options (assigning a value that isn't an offered option
    raises, so this also asserts tmux is on the menu)."""
    write_policy(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        screen.query_one("#mux-backend", Select).value = "tmux"
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))
        saved = policy_mod.loads((project.project / POLICY_FILE).read_text(encoding="utf-8"))
        assert saved.mux.backend == "tmux"


async def test_settings_screen_review_toggle_roundtrip(project):
    write_policy(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        screen.query_one("#review-enabled", Switch).value = False
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))
        pol = policy_mod.load(project.project / POLICY_FILE)
        assert pol.review.enabled is False


async def test_settings_screen_low_frame_rate_toggle_roundtrip(project):
    write_policy(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        screen.query_one("#tui-low_frame_rate", Switch).value = True
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))
        pol = policy_mod.load(project.project / POLICY_FILE)
        assert pol.tui.low_frame_rate is True


# ----------------------------------------- engine-is-now-a-plugin (Unity) settings


def write_policy_enabling_unity(project) -> None:
    """A policy that turns the Unity engine plugin on, so its settings render
    under [plugins.unity] in the settings screen."""
    path = project.project / POLICY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[plugins]\nenabled = ["unity"]\n', encoding="utf-8")


async def test_settings_screen_unity_roster_reveals_settings_on_enable(project):
    """Unity (a trust-gated [python] plugin) appears in the Plugins roster with an
    enable toggle. While off, its settings sub-collapsible is hidden so the roster
    stays clean; flipping the toggle reveals it live (no save/reopen needed). With
    the policy already enabling unity, its settings are visible on open."""
    write_policy(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        assert screen.query_one("#plugin-enabled-unity", Switch).value is False
        cfg = screen.query_one("#plugin-cfg-unity", Collapsible)
        assert cfg.display is False  # settings hidden until enabled
        screen.query_one("#plugin-enabled-unity", Switch).value = True
        # Switch.Changed reveals the sub-collapsible on a later tick; a single
        # pause() can race that delivery on a slow CI runner, so wait it out.
        await until(pilot, lambda: cfg.display is True)  # revealed live on enable

    write_policy_enabling_unity(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        assert screen.query_one("#plugin-enabled-unity", Switch).value is True
        assert screen.query_one("#plugin-cfg-unity", Collapsible).display is True


async def test_settings_screen_enable_toggle_roundtrip(project):
    """Flipping a trust-gated plugin's enable toggle on writes [plugins] enabled;
    flipping it off again empties the list. The default editor_mode='shared' is a
    valid coupling with the default scm.isolation='none', so the save succeeds."""
    write_policy(project)  # template: enabled = []
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        screen.query_one("#plugin-enabled-unity", Switch).value = True
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))
        assert policy_mod.load(project.project / POLICY_FILE).plugins.enabled == ("unity",)

    write_policy_enabling_unity(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        screen.query_one("#plugin-enabled-unity", Switch).value = False
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))
        assert policy_mod.load(project.project / POLICY_FILE).plugins.enabled == ()


async def test_settings_screen_enable_toggle_preserves_unmanaged_names(project):
    """Saving the toggles never drops a name the UI doesn't manage (a data-only or
    undiscovered plugin already trusted): only trust-gated toggles are reconciled."""
    path = project.project / POLICY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[plugins]\nenabled = ["ghost"]\n', encoding="utf-8")
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        screen.query_one("#plugin-enabled-unity", Switch).value = True
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))
        assert set(policy_mod.load(path).plugins.enabled) == {"ghost", "unity"}


async def test_settings_screen_blocks_invalid_plugin_coupling(project):
    """editor_mode='shared' requires scm.isolation='none'. Pairing it with
    'worktree' is rejected at save time — the engine's startup coupling check now
    runs on the TUI save path — so the save is blocked and the screen stays open."""
    write_policy_enabling_unity(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        screen.query_one(f"#{plugin_field_wid('unity', 'editor_mode')}", Select).value = "shared"
        screen.query_one("#scm-isolation", Select).value = "worktree"
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert isinstance(app.screen, SettingsScreen)  # save blocked
        from textual.widgets import Static

        assert "isolation" in str(screen.query_one("#errors", Static).content)


async def test_settings_screen_blocks_max_parallel_without_worktree(project):
    """max_parallel above 1 needs worktree isolation (and a tickets source); on a
    default policy policy.loads refuses it on the TUI save path, so the save is
    blocked and the screen stays open. Ablation (performed): delete the
    max_parallel guard in policy.loads and the save lands — this FAILS."""
    from textual.widgets import Static

    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        screen.query_one("#scm-max_parallel", Input).value = "2"
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert isinstance(app.screen, SettingsScreen)  # save blocked
        assert "max_parallel" in str(screen.query_one("#errors", Static).content)


async def test_settings_screen_unity_editor_mode_roundtrip(project):
    write_policy_enabling_unity(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        screen.query_one(f"#{plugin_field_wid('unity', 'editor_mode')}", Select).value = (
            "per_worktree"
        )
        screen.query_one(f"#{plugin_field_wid('unity', 'mcp')}", Select).value = "coplaydev"
        screen.query_one("#scm-isolation", Select).value = "worktree"  # valid per_worktree combo
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))
        pol = policy_mod.load(project.project / POLICY_FILE)
        assert pol.plugin_setting("unity", "editor_mode") == "per_worktree"
        assert pol.plugin_setting("unity", "mcp") == "coplaydev"
        assert pol.plugins.enabled == ("unity",)


async def test_settings_screen_unity_ready_fields_roundtrip(project):
    write_policy_enabling_unity(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        screen.query_one(f"#{plugin_field_wid('unity', 'ready_timeout_sec')}", Input).value = "300"
        screen.query_one(f"#{plugin_field_wid('unity', 'ready_grace_sec')}", Input).value = "30"
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))
        pol = policy_mod.load(project.project / POLICY_FILE)
        assert pol.plugin_setting("unity", "ready_timeout_sec") == 300
        assert pol.plugin_setting("unity", "ready_grace_sec") == 30


async def test_settings_screen_stage_override_roundtrip(project):
    write_policy(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        screen.query_one("#adapter-review-model", Input).value = "gpt-5-codex"
        override = screen.query_one("#adapter-extra_args-override", Switch)
        override.value = True
        args_box = screen.query_one("#adapter-extra_args", Input)
        # Switch.Changed enables the Input on a later tick; a single pause() can
        # race that delivery on a slow CI runner, so wait for the derived state.
        await until(pilot, lambda: not args_box.disabled)  # override enables input
        args_box.value = "--permission-mode bypassPermissions"
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))
        pol = policy_mod.load(project.project / POLICY_FILE)
        assert pol.adapter.review.model == "gpt-5-codex"
        assert pol.adapter.extra_args == ("--permission-mode", "bypassPermissions")


# ------------------------------------------------------ plugin-contributed settings


def write_policy_enabling_example(project) -> None:
    """A policy that turns the builtin data-only `example` plugin on, so its
    [[settings]] render a section in the screen."""
    path = project.project / POLICY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[plugins]\nenabled = ["example"]\n', encoding="utf-8")


async def test_data_only_plugin_renders_without_toggle(project):
    """A data-only plugin (example: no [python]) is always active, so it appears in
    the Plugins roster with no enable toggle and its settings are visible (not
    hidden) by default."""
    write_policy(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        titles = [str(c.title) for c in screen.query(Collapsible)]
        assert any(t.startswith("example") for t in titles)
        assert screen.query("#plugins-example-greeting")  # settings render
        assert not screen.query("#plugin-enabled-example")  # data-only: no toggle
        assert screen.query_one("#plugin-cfg-example", Collapsible).display is True


async def test_enabled_plugin_section_renders_and_round_trips(project):
    """An enabled plugin's setting renders and persists under [plugins.<name>]."""
    write_policy_enabling_example(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        titles = [str(c.title) for c in screen.query(Collapsible)]
        assert any(t.startswith("example") for t in titles)
        screen.query_one("#plugins-example-greeting", Input).value = "howdy"
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))
        pol = policy_mod.load(project.project / POLICY_FILE)
        assert pol.plugin_setting("example", "greeting") == "howdy"
        # the trust allowlist is untouched by the settings write
        assert pol.plugins.enabled == ("example",)


async def test_save_preserves_disabled_plugin_settings(project):
    """A disabled plugin's existing [plugins.<name>] table is data, not collected
    from its (hidden) widgets, so an unrelated save leaves it untouched."""
    path = project.project / POLICY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '[plugins]\nenabled = []\n\n[plugins.unity]\nmcp = "coplaydev"\n', encoding="utf-8"
    )
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        assert screen.query_one("#plugin-cfg-unity", Collapsible).display is False  # hidden
        screen.query_one("#limits-max_review_cycles", Input).value = "5"  # unrelated edit
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))
        pol = policy_mod.load(path)
        assert pol.plugin_setting("unity", "mcp") == "coplaydev"  # preserved untouched
        assert pol.plugins.enabled == ()  # still disabled


# ----------------------------------------------- section collapse / expand-all


async def test_sections_start_collapsed_and_toggle_all(project):
    write_policy(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        sections = list(screen.query(Collapsible))
        assert sections  # sanity: the form is grouped into sections
        assert all(c.collapsed for c in sections)  # every section starts collapsed

        await pilot.press("ctrl+e")  # expand all
        await pilot.pause()
        assert all(not c.collapsed for c in sections)

        await pilot.press("ctrl+e")  # collapse all again
        await pilot.pause()
        assert all(c.collapsed for c in sections)


# -------------------------------------------------- arrow nav + enter-to-edit


async def test_arrow_keys_navigate_fields(project):
    write_policy(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        expand_all(screen)
        await pilot.pause()
        screen.query_one("#limits-max_review_cycles", Input).focus()
        await pilot.pause()
        before = app.focused
        await pilot.press("down")
        await pilot.pause()
        assert app.focused is not before  # arrow advanced focus
        await pilot.press("up")
        await pilot.pause()
        assert app.focused is before  # and back again


async def test_arrow_down_skips_disabled_args_input(project):
    write_policy(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        expand_all(screen)
        await pilot.pause()
        # override off -> the args Input is disabled and out of the focus chain
        args_box = screen.query_one("#adapter-extra_args", Input)
        assert args_box.disabled
        screen.query_one("#adapter-extra_args-override", Switch).focus()
        await pilot.pause()
        await pilot.press("down")
        await pilot.pause()
        assert app.focused is not args_box


async def test_enter_opens_select_and_arrows_pick(project):
    write_policy(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        from textual.widgets import Select

        screen = await open_settings(app, pilot)
        expand_all(screen)
        await pilot.pause()
        select = screen.query_one("#gates-mode", Select)
        start = select.value
        select.focus()
        await pilot.pause()
        await pilot.press("enter")  # open the dropdown
        await pilot.pause()
        assert select.expanded
        await pilot.press("down")  # dropdown owns up/down while open
        await pilot.press("enter")  # pick the highlighted option
        await pilot.pause()
        assert not select.expanded
        assert select.value != start


async def test_textarea_enter_edit_mode_and_escape(project):
    write_policy(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        from textual.widgets import TextArea

        screen = await open_settings(app, pilot)
        expand_all(screen)
        await pilot.pause()
        area = screen.query_one("#verify-commands", TextArea)

        # nav mode: down leaves the TextArea
        area.focus()
        await pilot.pause()
        await pilot.press("down")
        await pilot.pause()
        assert app.focused is not area

        # enter -> edit mode: down keeps focus (cursor moves within the box)
        area.focus()
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert area.has_class("-editing")
        await pilot.press("down")
        await pilot.pause()
        assert app.focused is area

        # escape exits edit mode without leaving the screen
        await pilot.press("escape")
        await pilot.pause()
        assert not area.has_class("-editing")
        assert isinstance(app.screen, SettingsScreen)


async def test_escape_in_nav_mode_pops_screen(project):
    write_policy(project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        await open_settings(app, pilot)
        await pilot.press("escape")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))


# ------------------------------------- the policy write's confinement (#593, #597)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_save_refuses_a_symlinked_bmad_loop(tmp_path):
    """The escape #593 names, at the settings editor's write. `follow_symlinks=False`
    refused a link planted at `policy.toml` itself and nothing above it, while
    `save`'s own `mkdir(parents=True, exist_ok=True)` ACCEPTS a
    symlink-to-a-directory — so a link planted at `.bmad-loop/` survives the setup
    step, and both the mkstemp temp and the published document land wherever it
    points.

    Not a hypothetical writer: `runsetup` documents `.bmad-loop/policy.toml` as a
    path a driven session may write, so an unattended session already holds a handle
    on this tree, and the escalation the no-follow was added to close costs a
    directory swap instead of a file swap.

    The second assertion is the load-bearing one — refusing loudly buys nothing if
    the document already landed outside the confine root.

    Positive control: `test_save_creates_parent_and_leaves_no_tmp` saves to the same
    target under the same confine root with no link planted and reads the value back
    through `policy_mod.load`, so a `save` wired to refuse everything fails there —
    this refusal is the planted link, not every reason a file could be absent from
    `outside/`.

    Ablation: revert `save` to `atomic_write_text(path, self.dumps(),
    follow_symlinks=False)` and this fails `DID NOT RAISE`, with `policy.toml`
    sitting in `outside/`."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / ".bmad-loop").symlink_to(outside, target_is_directory=True)
    doc = fresh_doc(tmp_path)
    doc.set("limits", "max_review_cycles", 7)

    with pytest.raises(platform_util.UnconfinedWriteError):
        doc.save(tmp_path / ".bmad-loop" / "policy.toml", confine_root=tmp_path)

    assert list(outside.iterdir()) == []  # nothing escaped the confine root


def test_save_refuses_a_readonly_policy_toml(tmp_path):
    """#597 at this site: policy.toml is hand-edited configuration — the settings
    screen is one editor of it, an operator with a text editor is another — so a file
    marked read-only is a stated intent, not an accident. A temp-and-replace write
    never opens the file it replaces and `os.replace` needs write permission on the
    DIRECTORY only, so 0444 was rewritten anyway; the bare `Path.write_text` this
    write replaced refused it as a side effect of opening the target, and going
    atomic dropped that refusal silently.

    No skipif, unlike the symlink test above: 0444 sets the READONLY attribute on
    win32 too, where `O_WRONLY` is then denied with `ERROR_ACCESS_DENIED` and
    arrives as this same `PermissionError` — so the dir_fd-anchored probe and the
    win32 by-path one are both graded here.

    `PermissionError` and not `UnconfinedWriteError` on purpose: the read-only
    refusal re-raises the kernel's own error rather than the confinement class, and
    both reach the settings screen's existing `except OSError` -> "save failed".

    The second assertion is the load-bearing one — a raise after the replace had
    already published would be a refusal in name only. The `finally` restore is not
    tidiness: Windows rmtree refuses a READONLY file at cleanup.

    Ablation: drop `require_writable_target=True` from `save` and this fails
    `DID NOT RAISE`, with the edited document written over a file still reading
    0444."""
    path = tmp_path / ".bmad-loop" / "policy.toml"
    path.parent.mkdir(parents=True)
    path.write_text("[limits]\nmax_review_cycles = 3\n", encoding="utf-8")
    before = path.read_bytes()

    doc = PolicyDoc.load(path)
    doc.set("limits", "max_review_cycles", 9)
    path.chmod(0o444)
    try:
        with pytest.raises(PermissionError):
            doc.save(path, confine_root=tmp_path)
    finally:
        path.chmod(0o644)

    assert path.read_bytes() == before  # the edit never landed


# ---------------------------------------- project plugin grants (#496/#497)
#
# A project plugin's toggle is its out-of-tree content grant, not [plugins]
# enabled: toggling it on records a grant after a successful save, toggling it
# off revokes it, and a plugin changed since its grant is only ever re-pinned by
# `bmad-loop plugins accept`. Grants never touch policy.toml.

HOOK_PLUGIN = '[plugin]\nname = "hooky"\napi_version = 1\n[hooks.pre_run]\ncmd = "echo hi"\n'


def write_hook_plugin(root, name="hooky"):
    pdir = root / USER_PLUGINS_REL / name
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / PLUGIN_FILE).write_text(HOOK_PLUGIN.replace("hooky", name), encoding="utf-8")
    return pdir


def _errors(screen) -> str:
    from textual.widgets import Static

    return str(screen.query_one("#errors", Static).content)


def _status(screen, name="hooky") -> str:
    from textual.widgets import Static

    return str(screen.query_one(f"#plugin-status-{name}", Static).content)


async def test_toggle_on_records_a_grant_after_a_successful_save(project):
    """Toggling an ungranted project plugin on and saving records a grant of the
    dir as it is at save, in the out-of-tree store keyed by the project — and its
    name never enters [plugins] enabled (the grant subsumes it for project origin).

    ABLATION: let `_save_enabled` manage project toggles too and "hooky" lands in
    [plugins] enabled."""
    write_policy(project)
    pdir = write_hook_plugin(project.project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        assert _status(screen) == "not granted"
        toggle = screen.query_one("#plugin-enabled-hooky", Switch)
        assert toggle.value is False
        toggle.value = True
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))

    record = store.load_grants(project.project).get("hooky")
    assert record is not None
    assert record.digest == read_tree(pdir).digest
    assert record.path == (USER_PLUGINS_REL / "hooky").as_posix()
    assert policy_mod.load(project.project / POLICY_FILE).plugins.enabled == ()


async def test_a_plugin_name_unsafe_as_a_widget_id_still_opens_and_grants(project):
    """A manifest name is any non-empty string, so a hooks-only project plugin
    named with a space, a dot and an underscore still opens the screen, and its
    encoded toggle grants it under its real name.

    ABLATION: return ``name`` unchanged from `plugin_wid` and the screen fails to
    open (Textual rejects the id)."""
    name = "acme tools.v2_x"
    assert plugin_wid(name) == "acme_20tools_2ev2_5fx"
    assert plugin_wid("a.b") != plugin_wid("a_2eb")  # the escape is itself escaped
    write_policy(project)
    pdir = project.project / USER_PLUGINS_REL / "acme"
    pdir.mkdir(parents=True)
    (pdir / PLUGIN_FILE).write_text(HOOK_PLUGIN.replace("hooky", name), encoding="utf-8")
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        assert _status(screen, plugin_wid(name)) == "not granted"
        screen.query_one(f"#plugin-enabled-{plugin_wid(name)}", Switch).value = True
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))

    assert store.load_grants(project.project).get(name) is not None


async def test_a_plugin_setting_unsafe_as_a_widget_id_still_opens_and_saves(project):
    """A manifest name and setting key are any non-empty strings, so data-only
    project plugins whose name and key hold a space and a dot still open the
    screen with each field under its encoded id, and an edited field saves under
    its real name and key.

    ABLATION: drop the ``id=plugin_field_wid(...)`` in `_plugin_fields` and the
    screen fails to open (Textual rejects the raw id). Split every section on "."
    in `PolicyDoc._path` and the save never lands: the dotted plugin's value nests
    as an unknown key ``v2`` of ``[plugins."acme tools"]``, validation refuses it,
    and the wait for the dashboard times out."""
    assert (
        plugin_field_wid("acme tools", "max.retries x") == "plugins-acme_20tools-max_2eretries_20x"
    )
    assert plugin_field_wid("a", "b-c") != plugin_field_wid("a-b", "c")  # last '-' splits
    write_policy(project)
    for name, key in (("acme tools", "max.retries x"), ("acme tools.v2", "dotted.key")):
        pdir = project.project / USER_PLUGINS_REL / name.replace(" ", "-")
        pdir.mkdir(parents=True)
        (pdir / PLUGIN_FILE).write_text(
            f'[plugin]\nname = "{name}"\napi_version = 1\n\n'
            f'[[settings]]\nkey = "{key}"\ntype = "int"\ndefault = 3\n',
            encoding="utf-8",
        )
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        screen.query_one("#plugins-acme_20tools-max_2eretries_20x", Input).value = "7"
        screen.query_one("#plugins-acme_20tools_2ev2-dotted_2ekey", Input).value = "9"
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))

    pol = policy_mod.load(project.project / POLICY_FILE)
    assert pol.plugin_setting("acme tools", "max.retries x") == 7
    assert pol.plugin_setting("acme tools.v2", "dotted.key") == 9  # [plugins."acme tools.v2"]


async def test_toggle_on_refuses_a_manifest_swapped_after_discovery(project, monkeypatch):
    """The save's grant binds the manifest its discovery parsed: a plugin.toml
    swapped in before the hash blocks the save instead of granting those bytes.

    ABLATION: grant from a bare `read_tree` in `_candidate_grants` and the
    swapped manifest is stored as the grant."""
    from bmad_loop.plugins import registry as registry_mod

    write_policy(project)
    pdir = write_hook_plugin(project.project)
    manifest = pdir / PLUGIN_FILE
    swapped = manifest.read_text(encoding="utf-8") + "# swapped\n[hooks.post_run]\ncmd = 'x'\n"
    real = registry_mod.read_tree

    def swap_then_read(root, **kw):
        manifest.write_text(swapped, encoding="utf-8")
        return real(root, **kw)

    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        monkeypatch.setattr(registry_mod, "read_tree", swap_then_read)
        screen.query_one("#plugin-enabled-hooky", Switch).value = True
        await pilot.press("ctrl+s")
        await until(pilot, lambda: "changed while it was being verified" in _errors(screen))
        assert isinstance(app.screen, SettingsScreen)  # save blocked

    assert store.load_grants(project.project).get("hooky") is None


@pytest.mark.parametrize("change", ["settings-only", "override-removed"])
async def test_toggle_on_refuses_a_plugin_that_no_longer_needs_a_grant(project, change):
    """A plugin toggled on, then changed before Save so its name no longer needs a
    grant (it lost its exec surface, or the project override of a builtin was
    removed and the builtin now answers), blocks the save instead of recording a
    grant that activates nothing and later fails as a mismatch.

    ABLATION: drop the `needs_grant` check in `_candidate_grants` and a grant of
    the settings-only dir / the builtin's tree is stored."""
    import shutil

    name = "hooky" if change == "settings-only" else "tea"
    write_policy(project)
    pdir = write_hook_plugin(project.project, name)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        if change == "settings-only":
            (pdir / PLUGIN_FILE).write_text(
                f'[plugin]\nname = "{name}"\napi_version = 1\n', encoding="utf-8"
            )
        else:
            shutil.rmtree(pdir)
        screen.query_one(f"#plugin-enabled-{plugin_wid(name)}", Switch).value = True
        await pilot.press("ctrl+s")
        await until(pilot, lambda: "no longer needs a grant" in _errors(screen))
        assert isinstance(app.screen, SettingsScreen)  # save blocked

    assert store.load_grants(project.project).get(name) is None


async def test_toggle_on_never_erases_a_grant_recorded_while_it_saved(project, monkeypatch):
    """A grant recorded by another writer while the save is hashing survives: the
    save, built on the store it read first, is refused rather than replacing it.

    ABLATION: save without `expected=base` in `action_save` and "other"'s grant
    is erased by the toggle's write."""
    from bmad_loop.plugins import registry as registry_mod

    write_policy(project)
    write_hook_plugin(project.project)
    write_hook_plugin(project.project, "other")
    real = registry_mod.read_tree

    def grant_other_then_read(root, **kw):
        monkeypatch.setattr(registry_mod, "read_tree", real)
        grant_plugin(project.project, "other", store_project=project.project)
        return real(root, **kw)

    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        monkeypatch.setattr(registry_mod, "read_tree", grant_other_then_read)
        screen.query_one("#plugin-enabled-hooky", Switch).value = True
        await pilot.press("ctrl+s")
        await until(pilot, lambda: "changed while this was being decided" in _errors(screen))

    grants = store.load_grants(project.project)
    assert grants.get("other") is not None
    assert grants.get("hooky") is None


async def test_failed_validate_records_no_grant(project):
    """A save the validate round-trip blocks writes nothing — neither policy.toml
    nor the grant the toggle asked for.

    ABLATION: record the grant before `PolicyDoc.validate` in `action_save` and the
    blocked save leaves it in the store."""
    write_policy_enabling_unity(project)
    before = (project.project / POLICY_FILE).read_bytes()
    write_hook_plugin(project.project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        screen.query_one("#plugin-enabled-hooky", Switch).value = True
        screen.query_one(f"#{plugin_field_wid('unity', 'editor_mode')}", Select).value = "shared"
        screen.query_one("#scm-isolation", Select).value = "worktree"  # invalid with shared
        await pilot.press("ctrl+s")
        await until(pilot, lambda: "isolation" in _errors(screen))
        assert isinstance(app.screen, SettingsScreen)  # save blocked

    assert not runs.plugin_grants_path(project.project).exists()
    assert store.load_grants(project.project).records == ()
    assert (project.project / POLICY_FILE).read_bytes() == before


async def test_unrelated_save_never_reblesses_a_changed_plugin(project):
    """A granted plugin edited afterwards keeps its old grant through a save that
    only touches a core field. The save is judged against the grants as stored,
    so it is refused with the accept pointer, the same refusal a launch gives —
    and nothing is re-pinned or written.

    ABLATION: treat every toggled-on project plugin whose status isn't `granted`
    as one to grant in `_grant_flips` and the save re-pins the edited bytes."""
    write_policy(project)
    pdir = write_hook_plugin(project.project)
    old = grant_plugin(project.project, "hooky", store_project=project.project).records[0]
    (pdir / "extra.py").write_text("print('new')\n", encoding="utf-8")
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        assert screen.query_one("#plugin-enabled-hooky", Switch).value is True
        screen.query_one("#limits-max_review_cycles", Input).value = "5"
        await pilot.press("ctrl+s")
        await until(pilot, lambda: "plugins accept hooky" in _errors(screen))
        assert isinstance(app.screen, SettingsScreen)

    assert store.load_grants(project.project).get("hooky") == old
    assert (project.project / POLICY_FILE).read_text(encoding="utf-8") == POLICY_TEMPLATE


async def test_mismatched_plugin_shows_accept_pointer(project):
    """A plugin changed since its grant says so on its row and names the CLI verb
    that re-pins it; its toggle stays on, so toggling it off still revokes."""
    write_policy(project)
    pdir = write_hook_plugin(project.project)
    grant_plugin(project.project, "hooky", store_project=project.project)
    (pdir / PLUGIN_FILE).write_text(HOOK_PLUGIN.replace("echo hi", "echo bye"), encoding="utf-8")
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        assert _status(screen) == "changed — run `bmad-loop plugins accept hooky`"
        assert screen.query_one("#plugin-status-hooky").has_class("-attention")
        assert screen.query_one("#plugin-enabled-hooky", Switch).value is True


async def test_toggle_off_revokes(project):
    """Toggling a granted project plugin off and saving drops its grant, leaving
    policy.toml's [plugins] enabled alone.

    ABLATION: drop the revoke arm of `_grant_flips` and the grant survives."""
    write_policy(project)
    write_hook_plugin(project.project)
    grant_plugin(project.project, "hooky", store_project=project.project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        assert _status(screen) == "granted"
        toggle = screen.query_one("#plugin-enabled-hooky", Switch)
        assert toggle.value is True
        toggle.value = False
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))

    assert store.load_grants(project.project).get("hooky") is None
    assert (project.project / POLICY_FILE).read_text(encoding="utf-8") == POLICY_TEMPLATE


async def test_toggle_off_revokes_a_grant_renamed_in_place(project):
    """A granted plugin renamed in its own dir shows as changed under its new
    name, and toggling it off revokes the grant it was recorded under.

    ABLATION: revoke `info.name` in `_grant_flips` and the old grant survives."""
    write_policy(project)
    pdir = write_hook_plugin(project.project)
    grant_plugin(project.project, "hooky", store_project=project.project)
    (pdir / PLUGIN_FILE).write_text(HOOK_PLUGIN.replace("hooky", "hooky2"), encoding="utf-8")
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        assert _status(screen, "hooky2") == "changed — run `bmad-loop plugins accept hooky2`"
        toggle = screen.query_one("#plugin-enabled-hooky2", Switch)
        assert toggle.value is True
        toggle.value = False
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))

    assert store.load_grants(project.project).records == ()


async def test_toggle_off_revokes_the_grant_of_a_plugin_stripped_of_its_hooks(project):
    """A granted plugin that lost its whole surface keeps a toggle (on), so the
    stale grant a launch refuses on can be revoked here; left on, the save is
    blocked with the same refusal.

    ABLATION: build `grant_required` from `needs_grant` alone in `build_registry`
    and the plugin has no toggle to turn off."""
    write_policy(project)
    pdir = write_hook_plugin(project.project)
    grant_plugin(project.project, "hooky", store_project=project.project)
    (pdir / PLUGIN_FILE).write_text('[plugin]\nname = "hooky"\napi_version = 1\n')
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        assert "`bmad-loop plugins revoke hooky`" in _status(screen)
        toggle = screen.query_one("#plugin-enabled-hooky", Switch)
        assert toggle.value is True
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert "no longer has any hooks" in _errors(screen)
        toggle.value = False
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))

    assert store.load_grants(project.project).records == ()


async def test_a_grant_whose_plugin_is_gone_is_named_and_blocks_the_save(project):
    """A grant no discovered plugin claims has no row to toggle: the screen names
    it with the revoke that clears it, and a save is refused as a launch would be.

    ABLATION: drop the `missing_grants` banner in `_compose_plugins` and the
    screen never mentions the grant."""
    from textual.widgets import Static

    write_policy(project)
    pdir = write_hook_plugin(project.project)
    grant_plugin(project.project, "hooky", store_project=project.project)
    shutil.rmtree(pdir)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        [banner] = screen.query(".plugin-grant-missing").results(Static)
        assert "`bmad-loop plugins revoke hooky`" in str(banner.content)
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert "no longer discovered" in _errors(screen)
        assert not isinstance(app.screen, DashboardScreen)

    assert store.load_grants(project.project).get("hooky") is not None


async def test_toggle_off_drops_a_legacy_enabled_entry(project):
    """A granted project plugin still named in [plugins] enabled (the upgrade case)
    can be toggled off: its name leaves the list with its grant, or the revoked
    grant would read as "enabled but never granted" and block the save. Names the
    UI doesn't manage stay.

    ABLATION: drop `revoked` from `_save_enabled`'s dropped set and the save is
    blocked with the `plugins enable hooky` pointer, the grant still recorded."""
    path = project.project / POLICY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[plugins]\nenabled = ["ghost", "hooky"]\n', encoding="utf-8")
    write_hook_plugin(project.project)
    grant_plugin(project.project, "hooky", store_project=project.project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        toggle = screen.query_one("#plugin-enabled-hooky", Switch)
        assert toggle.value is True
        toggle.value = False
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))

    assert store.load_grants(project.project).get("hooky") is None
    assert policy_mod.load(path).plugins.enabled == ("ghost",)


async def test_toggle_off_clears_an_ungranted_legacy_entry(project):
    """A project plugin named in [plugins] enabled but never granted (the upgrade
    case before any grant) starts on, with a row pointing at `plugins enable`, so
    toggling it off drops the legacy entry and the save goes through. Left off,
    the fatal "enabled but never granted" state would block every save with no
    toggle to clear it. Nothing is granted.

    ABLATION: drop the ``info.enabled`` arm of `_initial_toggle` and the toggle
    starts off, so there is nothing to flip and the save stays blocked."""
    path = project.project / POLICY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[plugins]\nenabled = ["ghost", "hooky"]\n', encoding="utf-8")
    write_hook_plugin(project.project)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        assert _status(screen) == (
            "enabled, not granted — run `bmad-loop plugins enable hooky` or toggle off"
        )
        assert screen.query_one("#plugin-status-hooky").has_class("-attention")
        toggle = screen.query_one("#plugin-enabled-hooky", Switch)
        assert toggle.value is True
        toggle.value = False
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))

    assert store.load_grants(project.project).get("hooky") is None
    assert policy_mod.load(path).plugins.enabled == ("ghost",)


async def test_toggle_on_refuses_to_overwrite_an_unreadable_store(project):
    """A grant store that exists but can't be read is never rewritten — its
    grants would be lost — so the toggle's save is blocked and both files stay.

    ABLATION: drop the fault arm of `_candidate_grants` and the store is replaced."""
    write_policy(project)
    write_hook_plugin(project.project)
    path = runs.plugin_grants_path(project.project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        assert screen.query("#plugin-grants-fault")
        screen.query_one("#plugin-enabled-hooky", Switch).value = True
        await pilot.press("ctrl+s")
        await until(pilot, lambda: "could not be read" in _errors(screen))
        assert isinstance(app.screen, SettingsScreen)

    assert path.read_text(encoding="utf-8") == "{not json"
    assert (project.project / POLICY_FILE).read_text(encoding="utf-8") == POLICY_TEMPLATE


async def test_save_surfaces_a_grant_store_that_went_bad(project, monkeypatch):
    """A grant store that turns unreadable after the screen opened (no open-time
    banner) and a save that flips no plugin toggle: the policy still saves — it
    doesn't touch grants — but the success toast becomes a warning naming the
    fault, since a launch will refuse every project plugin that needs a grant.

    ABLATION: drop the fault arm in `action_save` and the toast is plain success."""
    write_policy(project)
    write_hook_plugin(project.project)
    grant_plugin(project.project, "hooky", store_project=project.project)
    toasts: list[tuple[str, str]] = []
    real_notify = BmadLoopApp.notify

    def notify(self, message, *, severity="information", **kwargs):
        toasts.append((str(message), severity))
        return real_notify(self, message, severity=severity, **kwargs)

    monkeypatch.setattr(BmadLoopApp, "notify", notify)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        assert not screen.query("#plugin-grants-fault")
        runs.plugin_grants_path(project.project).write_text("{not json", encoding="utf-8")
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))

    saved = [(m, s) for m, s in toasts if m.startswith("policy saved")]
    assert len(saved) == 1
    message, severity = saved[0]
    assert severity == "warning"
    assert "plugin grants could not be read" in message


async def test_settings_screen_discovers_from_repo_root(project, tmp_path):
    """Plugins are discovered from the code root a run loads (`repo_root`), as
    `bmad-loop plugins` and a launch do, while the grant stays keyed by the
    project. A plugin only the project dir holds is not what a run loads.

    ABLATION: build the registry from `project` instead of the code root and the
    code root's plugin has no row."""
    write_policy(project)
    write_hook_plugin(project.project, "ignored")
    code_root = tmp_path / "code"
    pdir = write_hook_plugin(code_root)
    write_repo_root_override(project, code_root)
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        assert not screen.query("#plugin-enabled-ignored")
        screen.query_one("#plugin-enabled-hooky", Switch).value = True
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))

    record = store.load_grants(project.project).get("hooky")
    assert record is not None and record.digest == read_tree(pdir).digest
    assert record.path == (USER_PLUGINS_REL / "hooky").as_posix()


@pytest.mark.parametrize("enable", [True, False])
async def test_workspace_toggle_checks_grants_under_the_pending_root(project, tmp_path, enable):
    from textual.app import App

    parent = project.project
    code = tmp_path / "code"
    code.mkdir()
    write_repo_root_override(project, code)
    opening = code if enable else parent
    write_hook_plugin(opening)
    grant_plugin(opening, "hooky", store_project=parent)
    path = parent / POLICY_FILE
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        f'[workspace]\nenabled = {str(not enable).lower()}\nbmad = "docs"\n'
        '[workspace.repos]\napp = "app"\n'
    )
    app = App()
    async with app.run_test() as pilot:
        screen = SettingsScreen(parent, PolicyDoc.load(path))
        await app.push_screen(screen)
        await pilot.pause()
        screen.query_one("#workspace-enabled", Switch).value = enable
        screen.action_save()
        assert "no longer discovered" in _errors(screen)
        assert policy_mod.load_workspace(path).enabled is not enable
        # Revoking the old grant makes the switch safe.
        screen.query_one("#plugin-enabled-hooky", Switch).value = False
        screen.action_save()
        await pilot.pause()
    assert policy_mod.load_workspace(path).enabled is enable
    assert store.load_grants(parent).records == ()


async def test_workspace_toggle_cannot_grant_a_plugin_from_the_old_root(project, tmp_path):
    parent = project.project
    code = tmp_path / "code"
    write_repo_root_override(project, code)
    for root in (parent, code):
        write_hook_plugin(root)
    path = parent / POLICY_FILE
    path.write_text('[workspace]\nbmad = "docs"\n[workspace.repos]\napp = "app"\n')
    app = BmadLoopApp(parent)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        screen.query_one("#workspace-enabled", Switch).value = True
        screen.query_one("#plugin-enabled-hooky", Switch).value = True
        screen.action_save()
        assert "reopen settings" in _errors(screen)
    assert not policy_mod.load_workspace(path).enabled
    assert store.load_grants(parent).records == ()


async def test_settings_save_checks_tea_in_the_project_not_the_code_root(project, tmp_path):
    """A plugin's own check reads the BMAD project, as it does when a run starts."""
    write_policy(project)
    policy_file = project.project / POLICY_FILE
    policy_file.write_text(policy_file.read_text().replace("enabled = []", 'enabled = ["tea"]', 1))
    code_root = tmp_path / "code"
    code_root.mkdir()
    write_repo_root_override(project, code_root)
    tea = project.project / "_bmad" / "tea" / "config.yaml"
    tea.parent.mkdir(parents=True)
    tea.write_text("test_artifacts: '{project-root}/test-artifacts'\n", encoding="utf-8")
    app = BmadLoopApp(project.project)
    async with app.run_test(size=(100, 40)) as pilot:
        screen = await open_settings(app, pilot)
        assert screen.query_one("#plugin-enabled-tea", Switch).value is True
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, DashboardScreen))


PY_PLUGIN_MANIFEST = (
    '[plugin]\nname = "pyplug"\napi_version = 1\n[python]\nmodule = "hooks.py"\nclass = "P"\n'
)
PY_PLUGIN_MODULE = (
    "from pathlib import Path\nfrom bmad_loop.plugins import Plugin\n"
    "Path({marker!r}).write_text('ran')\n"
    "class P(Plugin):\n    pass\n"
)


def test_validate_never_execs_an_ungranted_project_module(tmp_path):
    """`PolicyDoc.validate` builds the registry against the grants it is handed:
    an ungranted project module named in [plugins] enabled fails with the verb
    that grants it, before anything executes. Granted, the same module runs —
    which is the human-present enable moment of a TUI toggle.

    ABLATION: drop `grants=` from validate's `PluginRegistry.build` call and the
    granted leg is refused too; delete the registry's fatal raise and the
    ungranted leg runs the module."""
    marker = tmp_path / "marker.txt"  # absolute, outside the plugin dir and its snapshot
    pdir = tmp_path / USER_PLUGINS_REL / "pyplug"
    pdir.mkdir(parents=True)
    (pdir / PLUGIN_FILE).write_text(PY_PLUGIN_MANIFEST, encoding="utf-8")
    (pdir / "hooks.py").write_text(PY_PLUGIN_MODULE.format(marker=str(marker)), encoding="utf-8")
    doc = PolicyDoc.load(tmp_path / "missing.toml")
    doc.set("plugins", "enabled", ["pyplug"])

    error = doc.validate(project=tmp_path, grants=GrantSet.empty())
    assert error is not None and "bmad-loop plugins enable pyplug" in error
    assert not marker.exists()
    error = doc.validate(project=tmp_path)  # no grants given: fail closed
    assert error is not None and "bmad-loop plugins enable pyplug" in error
    assert not marker.exists()

    assert doc.validate(project=tmp_path, grants=grant_plugin(tmp_path, "pyplug")) is None
    assert marker.read_text() == "ran"
