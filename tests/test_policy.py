import json
import re
import sys
import warnings

import pytest

from bmad_loop import platform_util, policy


def test_defaults_when_file_missing(tmp_path):
    pol = policy.load(tmp_path / "nope.toml")
    assert pol.gates.mode == "per-epic"
    assert pol.limits.max_review_cycles == 3
    assert pol.limits.artifact_file_max_mb == 5
    assert pol.limits.artifact_payload_max_mb == 10
    assert pol.adapter.name == "claude"
    assert pol.adapter.extra_args is None  # None = use the profile's bypass flags
    assert pol.dev.skill == "bmad-dev-auto"  # the sole supported dev skill


def test_dev_skill_select_and_validate():
    assert policy.loads('[dev]\nskill = "bmad-dev-auto"\n').dev.skill == "bmad-dev-auto"
    assert policy.loads("").dev.skill == "bmad-dev-auto"
    with pytest.raises(policy.PolicyError, match="dev.skill"):
        policy.loads('[dev]\nskill = "nope"\n')
    # the retired legacy fork is no longer an accepted value
    with pytest.raises(policy.PolicyError, match="dev.skill"):
        policy.loads('[dev]\nskill = "bmad-loop-dev"\n')


def test_review_enabled_default_and_parse():
    assert policy.loads("").review.enabled is True
    assert policy.loads("[review]\nenabled = false\n").review.enabled is False


def test_review_trigger_default_and_parse():
    assert policy.loads("").review.trigger == "recommended"
    assert policy.loads('[review]\ntrigger = "always"\n').review.trigger == "always"


def test_review_trigger_invalid():
    with pytest.raises(policy.PolicyError, match="review.trigger"):
        policy.loads('[review]\ntrigger = "sometimes"\n')


def test_review_on_timeout_default_and_parse():
    assert policy.loads("").review.on_timeout == "retry"
    for mode in ("salvage-if-done", "defer"):
        assert policy.loads(f'[review]\non_timeout = "{mode}"\n').review.on_timeout == mode


def test_review_on_timeout_invalid():
    with pytest.raises(policy.PolicyError, match="review.on_timeout"):
        policy.loads('[review]\non_timeout = "salvage"\n')


def test_review_on_status_contradiction_default_parse_and_template():
    import tomllib

    # "escalate" is the default and the only legal value (#334, #813).
    assert policy.loads("").review.on_status_contradiction == "escalate"
    for mode in sorted(policy.REVIEW_ON_STATUS_CONTRADICTION_MODES):
        loaded = policy.loads(f'[review]\non_status_contradiction = "{mode}"\n')
        assert loaded.review.on_status_contradiction == mode
    # the emitted template documents the knob at its dataclass default
    doc = tomllib.loads(policy.POLICY_TEMPLATE)
    assert doc["review"]["on_status_contradiction"] == policy.ReviewPolicy.on_status_contradiction


def test_review_on_status_contradiction_retry_is_refused():
    """The removed `retry` mode is refused with its own migration text, not the
    generic membership error, and nothing warns first.

    Ablations: delete the inline `retry` refusal in `loads()` → fails (the
    generic "must be one of ['escalate']" error carries no `was removed`)."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(policy.PolicyError) as exc:
            policy.loads('[review]\non_status_contradiction = "retry"\n')
    msg = str(exc.value)
    assert 'review.on_status_contradiction = "retry" was removed' in msg
    assert 'set it to "escalate"' in msg
    assert not caught


def test_review_on_status_contradiction_invalid():
    with pytest.raises(policy.PolicyError, match=r"review\.on_status_contradiction"):
        policy.loads('[review]\non_status_contradiction = "defer"\n')


def test_stories_defaults():
    pol = policy.loads("")
    assert pol.stories.source == "sprint-status"
    assert pol.stories.spec_folder == ""


def test_stories_parse_and_folder():
    pol = policy.loads('[stories]\nsource = "stories"\nspec_folder = "_bmad-output/epic-1"\n')
    assert pol.stories.source == "stories"
    assert pol.stories.spec_folder == "_bmad-output/epic-1"


def test_stories_source_invalid():
    with pytest.raises(policy.PolicyError, match="stories.source"):
        policy.loads('[stories]\nsource = "manifest"\n')


def test_stories_source_accepts_tickets():
    """The ticket-tree source is a known source (its runs land later, but policy
    must load it so `validate` can check the project). It needs no spec folder."""
    pol = policy.loads('[stories]\nsource = " tickets "\n')
    assert pol.stories.source == "tickets"
    assert pol.stories.spec_folder == ""
    assert "tickets" in policy.STORIES_SOURCES


def test_tickets_policy_defaults_parse_and_template():
    """`[tickets]` defaults to marking done automatically and thorough-reviewing only
    high-risk tickets; every mode parses (stripped), and the template ships both
    keys at their defaults."""
    assert policy.loads("").tickets == policy.TicketsPolicy("auto", "high-risk")
    for mode in sorted(policy.TICKETS_MARK_DONE_MODES):
        assert policy.loads(f'[tickets]\nmark_done = " {mode} "\n').tickets.mark_done == mode
    for mode in sorted(policy.TICKETS_THOROUGH_REVIEW_MODES):
        loaded = policy.loads(f'[tickets]\nthorough_review = " {mode} "\n')
        assert loaded.tickets.thorough_review == mode
    assert policy.loads(policy.POLICY_TEMPLATE).tickets == policy.TicketsPolicy()
    assert 'mark_done = "auto"' in policy.POLICY_TEMPLATE
    assert 'thorough_review = "high-risk"' in policy.POLICY_TEMPLATE
    assert policy.loads("").to_dict()["tickets"] == {
        "mark_done": "auto",
        "thorough_review": "high-risk",
    }


def test_tickets_mark_done_rejects_unknown():
    """Ablation: drop the `TICKETS_MARK_DONE_MODES` check and this FAILS."""
    with pytest.raises(policy.PolicyError, match=r"tickets\.mark_done"):
        policy.loads('[tickets]\nmark_done = "always"\n')


def test_tickets_thorough_review_rejects_unknown():
    """Ablation: drop the `TICKETS_THOROUGH_REVIEW_MODES` check and this FAILS."""
    with pytest.raises(policy.PolicyError, match=r"tickets\.thorough_review"):
        policy.loads('[tickets]\nthorough_review = "low-risk"\n')


def test_stories_mode_requires_spec_folder():
    with pytest.raises(policy.PolicyError, match="requires stories.spec_folder"):
        policy.loads('[stories]\nsource = "stories"\n')


def test_stories_spec_folder_under_sprint_mode_is_tolerated():
    # a leftover spec_folder while source stays sprint-status is not an error —
    # it's ignored at run time, so flipping source back and forth keeps the path.
    pol = policy.loads('[stories]\nspec_folder = "_bmad-output/epic-1"\n')
    assert pol.stories.source == "sprint-status"
    assert pol.stories.spec_folder == "_bmad-output/epic-1"


def test_cleanup_session_on_finish_default_and_override(tmp_path):
    assert policy.load(None).adapter.cleanup_session_on_finish is True
    p = tmp_path / "policy.toml"
    p.write_text("""
[adapter]
cleanup_session_on_finish = false
""")
    assert policy.load(p).adapter.cleanup_session_on_finish is False


def test_load_values(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text("""
[gates]
mode = "none"
[limits]
max_review_cycles = 5
[verify]
commands = ["pytest -q"]
[adapter]
model = "haiku"
extra_args = ["--permission-mode", "plan"]
""")
    pol = policy.load(p)
    assert pol.gates.mode == "none"
    assert pol.limits.max_review_cycles == 5
    assert pol.limits.max_dev_attempts == 2  # default survives partial table
    assert pol.verify.commands == ("pytest -q",)
    assert pol.adapter.model == "haiku"
    assert pol.adapter.extra_args == ("--permission-mode", "plan")
    # no stage tables: both roles resolve to the base
    assert pol.adapter.resolved("dev") == policy.ResolvedAdapter(
        "claude", "haiku", ("--permission-mode", "plan")
    )
    assert pol.adapter.resolved("review").model == "haiku"


def test_stage_overrides_and_inheritance(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text("""
[adapter]
name = "claude"
model = "opus"
extra_args = ["--permission-mode", "plan"]
[adapter.review]
name = "codex"
model = "gpt-5-codex"
""")
    pol = policy.load(p)
    dev = pol.adapter.resolved("dev")
    assert dev == policy.ResolvedAdapter("claude", "opus", ("--permission-mode", "plan"))
    review = pol.adapter.resolved("review")
    assert review.name == "codex"
    assert review.model == "gpt-5-codex"
    # client switch: claude-specific extra_args must not leak into codex
    assert review.extra_args is None


def test_stage_client_switch_drops_base_model_and_extra_args(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text("""
[adapter]
name = "claude"
model = "opus"
extra_args = ["--permission-mode", "plan"]
[adapter.review]
name = "codex"
""")
    review = policy.load(p).adapter.resolved("review")
    assert review == policy.ResolvedAdapter("codex", "", None)


def test_permission_mode_defaults_to_bypass_for_every_role():
    pol = policy.loads('[adapter]\nname = "claude"\n')
    assert pol.adapter.permission_mode == "bypass"
    for role in (*policy.STAGES, "migration"):
        assert pol.adapter.resolved(role).permission_mode == "bypass"


def test_permission_mode_base_value_reaches_every_role():
    pol = policy.loads('[adapter]\nname = "claude"\npermission_mode = "sandboxed"\n')
    for role in (*policy.STAGES, "migration"):
        assert pol.adapter.resolved(role).permission_mode == "sandboxed"


def test_permission_mode_stage_override_wins_over_the_base():
    pol = policy.loads(
        '[adapter]\nname = "claude"\npermission_mode = "sandboxed"\n'
        '[adapter.triage]\npermission_mode = "bypass"\n'
    )
    assert pol.adapter.resolved("triage").permission_mode == "bypass"
    assert pol.adapter.resolved("dev").permission_mode == "sandboxed"


def test_permission_mode_survives_a_stage_client_switch():
    """Unlike model/effort/extra_args, the mode is operator intent rather than a
    client flag: a stage that switches client keeps it, and the new client's
    profile maps (or refuses) it."""
    pol = policy.loads(
        '[adapter]\nname = "claude"\nmodel = "opus"\npermission_mode = "sandboxed"\n'
        '[adapter.review]\nname = "codex"\n'
    )
    review = pol.adapter.resolved("review")
    assert review.name == "codex" and review.model == ""  # the switch still resets model
    assert review.permission_mode == "sandboxed"


@pytest.mark.parametrize(
    "body",
    [
        '[adapter]\npermission_mode = "yolo"\n',
        "[adapter]\npermission_mode = 1\n",
        '[adapter]\n[adapter.dev]\npermission_mode = "auto"\n',
    ],
)
def test_permission_mode_outside_the_enum_is_refused(body):
    with pytest.raises(policy.PolicyError, match="permission_mode"):
        policy.loads(body)


def test_snapshot_without_permission_mode_rebuilds_as_bypass():
    """A run stamped before the field existed launched with bypass args."""
    snap = _roundtrip_snapshot(policy.loads('[adapter]\nname = "claude"\n'))
    del snap["adapter"]["permission_mode"]
    for stage in policy.STAGES:
        del snap["adapter"][stage]["permission_mode"]
    rebuilt = policy.adapter_policy_from_snapshot(snap)
    assert rebuilt is not None
    assert rebuilt.permission_mode == "bypass"
    assert rebuilt.resolved("dev").permission_mode == "bypass"


def test_stage_client_switch_drops_base_effort(tmp_path):
    """Effort is client-specific like `model`: its legal names belong to one
    provider's models, so a stage that switches client must NOT inherit the base
    value and falls back to "" (provider default).

    ABLATION: replace the `same_client` fallback for effort in `resolved()` with a
    plain `self.effort` and the review assert reddens."""
    p = tmp_path / "policy.toml"
    p.write_text("""
[adapter]
name = "opencode-http"
effort = "max"
[adapter.review]
name = "claude"
""")
    pol = policy.load(p)
    assert pol.adapter.resolved("review").effort == ""
    # controls: the stages that keep the client inherit the base value
    assert pol.adapter.resolved("dev").effort == "max"
    assert pol.adapter.resolved("triage").effort == "max"


@pytest.mark.parametrize(
    ("base", "stage"),
    [("opencode", "opencode-http"), ("opencode-http", "opencode"), ("claude-code-tmux", "claude")],
)
def test_stage_naming_an_alias_of_the_base_client_is_not_a_switch(tmp_path, base, stage):
    """`get_profile` resolves an alias and its canonical name to ONE profile, so a
    stage spelling the base client the other way runs the same client and must
    inherit the client-specific keys (model, effort, extra_args) rather than
    falling back to that profile's defaults.

    ABLATION: compare raw names in `resolved()`'s `same_client` and every row
    reddens on all three keys."""
    p = tmp_path / "policy.toml"
    p.write_text(f"""
[adapter]
name = "{base}"
model = "anthropic/claude-x"
effort = "max"
extra_args = ["--foo"]
[adapter.review]
name = "{stage}"
""")
    review = policy.load(p).adapter.resolved("review")
    assert review.name == stage  # the stage's own spelling is kept for get_profile
    assert review.model == "anthropic/claude-x"
    assert review.effort == "max"
    assert review.extra_args == ("--foo",)


def test_profile_aliases_are_the_table_get_profile_uses():
    """`resolved()`'s same-client test and `get_profile`'s lookup must collapse
    the same aliases: one table, re-exported, never two copies that can drift."""
    from bmad_loop.adapters import profile as profile_mod

    assert profile_mod.ALIASES is policy.PROFILE_ALIASES
    for alias, canonical in policy.PROFILE_ALIASES.items():
        assert profile_mod.get_profile(alias).name == canonical
        assert policy.canonical_profile_name(alias) == canonical
    assert policy.canonical_profile_name("claude") == "claude"  # canonical is a fixed point


def test_base_effort_inherits_into_every_stage(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text("""
[adapter]
name = "opencode-http"
effort = "high"
""")
    pol = policy.load(p)
    assert pol.adapter.effort == "high"
    for role in ("dev", "review", "triage", "retro"):
        assert pol.adapter.resolved(role).effort == "high"
    # the base-only (unknown role) branch constructs ResolvedAdapter positionally
    # and must carry effort too. (Not "retro": that became a stage in DW-389.)
    assert pol.adapter.resolved("no-such-role").effort == "high"


def test_stage_effort_overrides_base(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text("""
[adapter]
effort = "low"
[adapter.review]
effort = "max"
""")
    pol = policy.load(p)
    assert pol.adapter.resolved("review").effort == "max"
    assert pol.adapter.resolved("dev").effort == "low"
    assert pol.adapter.resolved("triage").effort == "low"


def test_effort_defaults_empty_everywhere(tmp_path):
    pol = policy.load(None)
    assert pol.adapter.effort == ""
    for role in ("dev", "review", "triage", "retro"):
        assert pol.adapter.resolved(role).effort == ""


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ("[adapter]\neffort = 3\n", r"adapter\.effort must be a string"),
        ("[adapter.dev]\neffort = 3\n", r"adapter\.dev\.effort must be a string"),
        ("[adapter.review]\neffort = true\n", r"adapter\.review\.effort must be a string"),
    ],
)
def test_effort_wrong_type_rejected(tmp_path, body, match):
    """Effort is free-form (no catalog validation) but it IS typed: a non-string is
    loud at policy load, like every other `[adapter]` string key."""
    p = tmp_path / "policy.toml"
    p.write_text(body)
    with pytest.raises(policy.PolicyError, match=match):
        policy.load(p)


def test_stage_same_client_inherits_and_overrides(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text("""
[adapter]
model = "opus"
[adapter.dev]
model = ""
[adapter.review]
extra_args = ["--foo"]
""")
    pol = policy.load(p)
    # explicit empty model in the stage table means "CLI default", beating the base
    assert pol.adapter.resolved("dev") == policy.ResolvedAdapter("claude", "", None)
    assert pol.adapter.resolved("review") == policy.ResolvedAdapter("claude", "opus", ("--foo",))


def test_adapter_timing_knobs_base_and_per_stage(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text("""
[adapter]
name = "copilot"
usage_grace_s = 3.5
[adapter.review]
stop_without_result_nudges = 7
""")
    pol = policy.load(p)
    assert pol.adapter.usage_grace_s == 3.5
    assert pol.adapter.stop_without_result_nudges is None
    # base usage_grace_s inherits into every stage; review adds a nudge override
    review = pol.adapter.resolved("review")
    assert review.usage_grace_s == 3.5
    assert review.stop_without_result_nudges == 7
    # dev inherits the base grace and leaves nudges unset (= fall back to profile/global)
    dev = pol.adapter.resolved("dev")
    assert dev.usage_grace_s == 3.5
    assert dev.stop_without_result_nudges is None


def _roundtrip_snapshot(pol):
    # RunState.policy_snapshot is the json-round-tripped asdict(Policy).
    return json.loads(json.dumps(pol.to_dict()))


@pytest.mark.parametrize(
    "body",
    [
        # (a) base-only config
        '[adapter]\nname = "claude"\nmodel = "opus"\nextra_args = ["--permission-mode", "plan"]\n',
        # (b) a stage model override (same client keeps the base model inheritable)
        '[adapter]\nname = "claude"\nmodel = "opus"\n[adapter.dev]\nmodel = "haiku"\n',
        # (c) a stage name override — the client switch resets model to ""
        '[adapter]\nname = "claude"\nmodel = "opus"\n'
        'extra_args = ["--permission-mode", "plan"]\n[adapter.review]\nname = "codex"\n',
        # (d) base effort inherited by every stage
        '[adapter]\nname = "opencode-http"\neffort = "high"\n',
        # (e) a stage effort override beside a base one
        '[adapter]\nname = "opencode-http"\neffort = "low"\n[adapter.review]\neffort = "max"\n',
        # (f) a stage name override — the client switch resets effort to ""
        '[adapter]\nname = "opencode-http"\neffort = "max"\n[adapter.review]\nname = "claude"\n',
        # (g) a base permission_mode, plus a stage that switches client and keeps it
        '[adapter]\nname = "claude"\npermission_mode = "sandboxed"\n[adapter.review]\nname = "codex"\n',
        # (h) a stage permission_mode override under the default base
        '[adapter]\nname = "claude"\n[adapter.dev]\npermission_mode = "sandboxed"\n',
    ],
)
def test_adapter_policy_from_snapshot_roundtrips_resolved(body):
    # a snapshot rebuild resolves identically to the live policy for every role,
    # so downstream display paths can reuse AdapterPolicy.resolved() verbatim.
    pol = policy.loads(body)
    rebuilt = policy.adapter_policy_from_snapshot(_roundtrip_snapshot(pol))
    assert rebuilt is not None
    for role in ("dev", "review", "triage", "retro"):
        assert rebuilt.resolved(role) == pol.adapter.resolved(role)


def test_adapter_policy_from_snapshot_extra_args_back_to_tuple():
    # asdict turns extra_args into a list; the rebuild must restore the tuple so
    # the reconstruction compares equal to a freshly-parsed policy (#189 trap).
    pol = policy.loads('[adapter]\nname = "claude"\nextra_args = ["--foo", "--bar"]\n')
    rebuilt = policy.adapter_policy_from_snapshot(_roundtrip_snapshot(pol))
    assert rebuilt is not None
    assert isinstance(rebuilt.extra_args, tuple)
    assert rebuilt.extra_args == ("--foo", "--bar")


@pytest.mark.parametrize(
    "snapshot",
    [
        None,  # no snapshot at all
        {},  # snapshot without an adapter table
        {"adapter": "garbage"},  # adapter present but not a table
        {"adapter": {}},  # adapter table with no name -> would falsely display "claude"
    ],
)
def test_adapter_policy_from_snapshot_returns_none(snapshot):
    assert policy.adapter_policy_from_snapshot(snapshot) is None


def test_adapter_timing_knobs_default_none(tmp_path):
    # unset = None on both base and stages, so the adapter falls back to the profile
    pol = policy.load(None)
    assert pol.adapter.usage_grace_s is None
    assert pol.adapter.stop_without_result_nudges is None
    assert pol.adapter.resolved("dev").usage_grace_s is None
    assert pol.adapter.resolved("dev").stop_without_result_nudges is None


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ("[adapter]\nusage_grace_s = -1\n", r"adapter\.usage_grace_s"),
        ("[adapter]\nstop_without_result_nudges = -1\n", r"adapter\.stop_without_result_nudges"),
        ("[adapter.review]\nusage_grace_s = -1\n", r"adapter\.review\.usage_grace_s"),
        (
            "[adapter.review]\nstop_without_result_nudges = -1\n",
            r"adapter\.review\.stop_without_result_nudges",
        ),
    ],
)
def test_adapter_timing_knobs_reject_negatives(tmp_path, body, match):
    p = tmp_path / "policy.toml"
    p.write_text(body)
    with pytest.raises(policy.PolicyError, match=match):
        policy.load(p)


def test_legacy_model_keys_rejected(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text('[adapter]\nmodel_dev = "haiku"\n')
    with pytest.raises(policy.PolicyError, match=r"adapter\.model_dev"):
        policy.load(p)
    p.write_text('[adapter]\nmodel_review = "haiku"\n')
    with pytest.raises(policy.PolicyError, match=r"adapter\.model_review"):
        policy.load(p)


def test_stage_scalar_rejected(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text('[adapter]\ndev = "opus"\n')
    with pytest.raises(policy.PolicyError, match=r"\[adapter\.dev\] must be a table"):
        policy.load(p)


def test_bad_toml(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text("[gates\nmode=")
    with pytest.raises(policy.PolicyError, match="invalid policy TOML"):
        policy.load(p)


def test_non_utf8_file_raises_policy_error(tmp_path):
    """An undecodable policy.toml is as much a PolicyError as a malformed one.
    `read_text` raises UnicodeDecodeError, which is a ValueError and NOT an OSError,
    so raw it slips past every `except (PolicyError, OSError)` degrade handler —
    `cli._configure_mux` (which runs before argument dispatch on every command),
    `tui/app.py`, and the dashboard constructor — and kills the process instead of
    falling back to defaults. Asserting the type is the point: UnicodeDecodeError is
    an exception too."""
    p = tmp_path / "policy.toml"
    p.write_bytes(b'[gates]\nmode = "\xff\xfe"\n')
    with pytest.raises(policy.PolicyError, match="not valid UTF-8"):
        policy.load(p)


def test_load_prefixes_path_in_errors(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text('[gates]\nmode = "sometimes"\n')
    with pytest.raises(policy.PolicyError, match=r"policy\.toml.*gates\.mode"):
        policy.load(p)


def test_zero_budget_rejected(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text("[limits]\nmax_dev_attempts = 0\n")
    with pytest.raises(policy.PolicyError):
        policy.load(p)


@pytest.mark.parametrize(
    ("key", "minimum"),
    [
        pytest.param("session_timeout_min", 1, id="timeout-minimum"),
        pytest.param("stop_without_result_nudges", 0, id="nudges-minimum"),
    ],
)
def test_limits_schema_minimum_boundaries(key, minimum):
    loaded = policy.loads(f"[limits]\n{key} = {minimum}\n")
    assert getattr(loaded.limits, key) == minimum


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        pytest.param(
            "session_timeout_min",
            0,
            "limits.session_timeout_min must be >= 1: got 0",
            id="timeout-zero",
        ),
        pytest.param(
            "session_timeout_min",
            -1,
            "limits.session_timeout_min must be >= 1: got -1",
            id="timeout-negative-one",
        ),
        pytest.param(
            "session_timeout_min",
            -9,
            "limits.session_timeout_min must be >= 1: got -9",
            id="timeout-negative-nine",
        ),
        pytest.param(
            "stop_without_result_nudges",
            -1,
            "limits.stop_without_result_nudges must be >= 0: got -1",
            id="nudges-negative-one",
        ),
        pytest.param(
            "stop_without_result_nudges",
            -9,
            "limits.stop_without_result_nudges must be >= 0: got -9",
            id="nudges-negative-nine",
        ),
    ],
)
def test_limits_schema_minima_reject_below_minimum(key, value, expected):
    """ABLATION A1: Delete only the `session_timeout_min` gate; the timeout rows
    fail because invalid values load.
    ABLATION A2: Delete only the `stop_without_result_nudges` gate; the nudge
    rows fail because invalid values load."""
    with pytest.raises(policy.PolicyError) as exc:
        policy.loads(f"[limits]\n{key} = {value}\n")
    assert str(exc.value) == expected


def test_git_timeout_default_parse_and_template():
    import tomllib

    assert policy.loads("").limits.git_timeout_s == 120
    assert policy.loads("[limits]\ngit_timeout_s = 600\n").limits.git_timeout_s == 600
    # the emitted template documents the knob at its dataclass default
    doc = tomllib.loads(policy.POLICY_TEMPLATE)
    assert doc["limits"]["git_timeout_s"] == 120


def test_skills_user_roots_default_parse_and_template():
    import tomllib

    assert policy.loads("").skills == policy.SkillsPolicy()
    assert policy.loads("").skills.user_roots is False
    assert policy.loads("[skills]\nuser_roots = true\n").skills.user_roots is True
    with pytest.raises(policy.PolicyError, match=r"skills\.user_roots must be a boolean"):
        policy.loads('[skills]\nuser_roots = "yes"\n')
    # the emitted template documents the knob, commented out at its default
    assert "\n[skills]\n" in policy.POLICY_TEMPLATE
    assert "\n# user_roots = false\n" in policy.POLICY_TEMPLATE
    assert tomllib.loads(policy.POLICY_TEMPLATE)["skills"] == {}
    assert policy.loads(policy.POLICY_TEMPLATE).skills == policy.SkillsPolicy()


def test_artifact_publication_limits_parse_validate_and_render():
    import tomllib

    loaded = policy.loads("[limits]\nartifact_file_max_mb = 7\nartifact_payload_max_mb = 21\n")
    assert loaded.limits.artifact_file_max_mb == 7
    assert loaded.limits.artifact_payload_max_mb == 21
    template = tomllib.loads(policy.POLICY_TEMPLATE)["limits"]
    assert template["artifact_file_max_mb"] == policy.LimitsPolicy.artifact_file_max_mb
    assert template["artifact_payload_max_mb"] == policy.LimitsPolicy.artifact_payload_max_mb


@pytest.mark.parametrize("key", ["artifact_file_max_mb", "artifact_payload_max_mb"])
@pytest.mark.parametrize("bad", [0, -1])
def test_artifact_publication_limits_must_be_positive(key, bad):
    with pytest.raises(policy.PolicyError, match=rf"limits\.{key}"):
        policy.loads(f"[limits]\n{key} = {bad}\n")


@pytest.mark.parametrize("bad", [0, -5])
def test_git_timeout_must_be_positive(bad):
    with pytest.raises(policy.PolicyError, match=r"limits\.git_timeout_s"):
        policy.loads(f"[limits]\ngit_timeout_s = {bad}\n")


def test_teardown_grace_default_parse_and_template():
    import tomllib

    assert policy.loads("").limits.teardown_grace_s == 20
    assert policy.loads("[limits]\nteardown_grace_s = 45\n").limits.teardown_grace_s == 45
    # 0 is legal: the rollback lever back to the single unverified best-effort kill
    assert policy.loads("[limits]\nteardown_grace_s = 0\n").limits.teardown_grace_s == 0
    # the emitted template documents the knob at its dataclass default
    doc = tomllib.loads(policy.POLICY_TEMPLATE)
    assert doc["limits"]["teardown_grace_s"] == policy.LimitsPolicy.teardown_grace_s


def test_teardown_grace_must_be_nonnegative():
    with pytest.raises(policy.PolicyError, match=r"limits\.teardown_grace_s"):
        policy.loads("[limits]\nteardown_grace_s = -1\n")


def test_session_start_grace_default_parse_and_template():
    import tomllib

    assert policy.loads("").limits.session_start_grace_s == 120
    loaded = policy.loads("[limits]\nsession_start_grace_s = 45\n")
    assert loaded.limits.session_start_grace_s == 45
    # 0 is legal: no session-start-missing notice
    assert policy.loads("[limits]\nsession_start_grace_s = 0\n").limits.session_start_grace_s == 0
    # the emitted template documents the knob at its dataclass default
    doc = tomllib.loads(policy.POLICY_TEMPLATE)
    assert doc["limits"]["session_start_grace_s"] == policy.LimitsPolicy.session_start_grace_s


def test_session_start_grace_must_be_nonnegative():
    with pytest.raises(policy.PolicyError, match=r"limits\.session_start_grace_s must be >= 0"):
        policy.loads("[limits]\nsession_start_grace_s = -1\n")


def test_workflow_stall_nudges_cap_default_parse_and_template():
    import tomllib

    assert policy.loads("").limits.workflow_stall_nudges_cap == 3
    loaded = policy.loads("[limits]\nworkflow_stall_nudges_cap = 0\n")
    assert loaded.limits.workflow_stall_nudges_cap == 0
    # the emitted template documents the knob at its dataclass default
    doc = tomllib.loads(policy.POLICY_TEMPLATE)
    assert (
        doc["limits"]["workflow_stall_nudges_cap"] == policy.LimitsPolicy.workflow_stall_nudges_cap
    )
    with pytest.raises(policy.PolicyError, match="workflow_stall_nudges_cap"):
        policy.loads("[limits]\nworkflow_stall_nudges_cap = -1\n")


def test_dev_stall_nudges_cap_default_parse_and_template():
    import tomllib

    assert policy.loads("").limits.dev_stall_nudges_cap == 6
    loaded = policy.loads("[limits]\ndev_stall_nudges_cap = 0\n")
    assert loaded.limits.dev_stall_nudges_cap == 0
    # the emitted template documents the knob at its dataclass default
    doc = tomllib.loads(policy.POLICY_TEMPLATE)
    assert doc["limits"]["dev_stall_nudges_cap"] == policy.LimitsPolicy.dev_stall_nudges_cap
    with pytest.raises(policy.PolicyError, match="dev_stall_nudges_cap"):
        policy.loads("[limits]\ndev_stall_nudges_cap = -1\n")


def test_quota_wait_max_min_default_parse_and_template():
    import tomllib

    assert policy.loads("").limits.quota_wait_max_min == 300
    loaded = policy.loads("[limits]\nquota_wait_max_min = 0\n")
    assert loaded.limits.quota_wait_max_min == 0  # 0 = off
    # the emitted template documents the knob at its dataclass default
    doc = tomllib.loads(policy.POLICY_TEMPLATE)
    assert doc["limits"]["quota_wait_max_min"] == policy.LimitsPolicy.quota_wait_max_min
    with pytest.raises(policy.PolicyError, match="quota_wait_max_min"):
        policy.loads("[limits]\nquota_wait_max_min = -1\n")


def test_usage_limit_action_default_parse_and_template():
    import tomllib

    assert policy.loads("").limits.usage_limit_action == "pause"
    loaded = policy.loads('[limits]\nusage_limit_action = "relaunch"\n')
    assert loaded.limits.usage_limit_action == "relaunch"
    # surrounding whitespace is stripped before the membership check
    padded = policy.loads('[limits]\nusage_limit_action = "  relaunch "\n')
    assert padded.limits.usage_limit_action == "relaunch"
    assert policy.USAGE_LIMIT_ACTIONS == frozenset({"pause", "relaunch"})
    # the emitted template documents the knob at its dataclass default
    doc = tomllib.loads(policy.POLICY_TEMPLATE)
    assert doc["limits"]["usage_limit_action"] == policy.LimitsPolicy.usage_limit_action
    assert policy.loads(policy.POLICY_TEMPLATE).limits.usage_limit_action == "pause"
    with pytest.raises(policy.PolicyError, match="usage_limit_action"):
        policy.loads('[limits]\nusage_limit_action = "rotate"\n')


def test_max_usage_relaunches_default_parse_and_template():
    import tomllib

    assert policy.loads("").limits.max_usage_relaunches == 3
    assert policy.loads("[limits]\nmax_usage_relaunches = 0\n").limits.max_usage_relaunches == 0
    assert policy.loads("[limits]\nmax_usage_relaunches = 5\n").limits.max_usage_relaunches == 5
    # the emitted template documents the knob at its dataclass default
    doc = tomllib.loads(policy.POLICY_TEMPLATE)
    assert doc["limits"]["max_usage_relaunches"] == policy.LimitsPolicy.max_usage_relaunches
    with pytest.raises(policy.PolicyError, match="max_usage_relaunches"):
        policy.loads("[limits]\nmax_usage_relaunches = -1\n")


def test_session_start_exit_default_parse_and_template():
    import tomllib

    # defaults off (opt-in); overridable to true
    assert policy.loads("").limits.session_start_exit is False
    loaded = policy.loads("[limits]\nsession_start_exit = true\n")
    assert loaded.limits.session_start_exit is True
    # the emitted template documents the knob at its dataclass default
    doc = tomllib.loads(policy.POLICY_TEMPLATE)
    assert doc["limits"]["session_start_exit"] == policy.LimitsPolicy.session_start_exit


def test_session_start_exit_rejects_non_boolean():
    """Ablation: parse the key with a bare `limits_d.get` instead of
    `_typed_bool`; this test fails because the string is accepted."""
    with pytest.raises(policy.PolicyError, match=r"limits\.session_start_exit must be a boolean"):
        policy.loads('[limits]\nsession_start_exit = "true"\n')


def test_dev_contract_nudge_default_parse_and_template():
    import tomllib

    # defaults on; overridable to false (no range validation — it is a bool)
    assert policy.loads("").limits.dev_contract_nudge is True
    loaded = policy.loads("[limits]\ndev_contract_nudge = false\n")
    assert loaded.limits.dev_contract_nudge is False
    # the emitted template documents the knob at its dataclass default
    doc = tomllib.loads(policy.POLICY_TEMPLATE)
    assert doc["limits"]["dev_contract_nudge"] == policy.LimitsPolicy.dev_contract_nudge


def test_dev_contract_nudge_rejects_non_boolean():
    """Ablation: delete `_typed_bool`'s conditional and raise, retaining
    `return value`; this test fails because the string is returned unchanged."""
    with pytest.raises(policy.PolicyError, match=r"limits\.dev_contract_nudge must be a boolean"):
        policy.loads('[limits]\ndev_contract_nudge = "false"\n')


@pytest.mark.parametrize("bad", ["true", "1.5", '"1"'])
@pytest.mark.parametrize(
    "key",
    [
        "max_review_cycles",
        "max_dev_attempts",
        "artifact_file_max_mb",
        "artifact_payload_max_mb",
        "max_followup_reviews",
        "session_timeout_min",
        "git_timeout_s",
        "teardown_grace_s",
        "stop_without_result_nudges",
        "dev_stall_grace_s",
        "session_start_grace_s",
        "dev_stall_nudges",
        "dev_stall_nudges_cap",
        "workflow_stall_nudges_cap",
        "max_tokens_per_story",
        "max_tokens_per_session",
        "session_budget_grace_s",
    ],
)
def test_limits_integer_fields_reject_non_integer(key, bad):
    """Ablation: delete `_typed_int`'s conditional and raise, retaining
    `return value`; all rows fail because bad scalars are accepted or reach
    downstream validation without the required integer `PolicyError`."""
    with pytest.raises(policy.PolicyError, match=rf"limits\.{key} must be an integer"):
        policy.loads(f"[limits]\n{key} = {bad}\n")


@pytest.mark.parametrize("bad", ["true", "1.5", '"1"'])
@pytest.mark.parametrize(
    ("section", "key"),
    [
        ("verify", "stream_capture_kb"),
        ("verify", "env_fault_rc"),
        ("environment", "probe_timeout_s"),
        ("sweep", "max_bundles"),
        ("sweep", "max_triage_attempts"),
        ("sweep", "max_migration_attempts"),
        ("sweep", "max_cycles"),
        ("scm", "max_parallel"),
        ("scm", "failed_diff_max_mb"),
        ("cleanup", "run_retention"),
        ("cleanup", "retention_days"),
    ],
)
def test_numeric_policy_fields_reject_non_integer(section, key, bad):
    """The [limits] grid above, for the sections #587 did not reach. Every one of
    these was a bare `int()`: `"1"` and `1.5` came back as a raw ValueError and
    `true` came back as 1, none of them a PolicyError, so all three walked past the
    `except (PolicyError, OSError)` handlers that exist to degrade to defaults.

    Ablation: delete `_typed_int`'s conditional and raise, retaining `return value`;
    every row fails — the quoted and float rows raise ValueError instead of
    PolicyError, and `true` is accepted outright."""
    with pytest.raises(policy.PolicyError, match=rf"{section}\.{key} must be an integer"):
        policy.loads(f"[{section}]\n{key} = {bad}\n")


@pytest.mark.parametrize("table", ["adapter", "adapter.review"])
@pytest.mark.parametrize(
    ("key", "kind", "bad"),
    [
        ("usage_grace_s", "a number", "true"),
        ("usage_grace_s", "a number", '"3"'),
        ("stop_without_result_nudges", "an integer", "true"),
        ("stop_without_result_nudges", "an integer", "2.5"),
        ("stop_without_result_nudges", "an integer", '"1"'),
    ],
)
def test_adapter_timing_knobs_reject_non_numeric(table, key, kind, bad):
    """`_opt_grace`/`_opt_nudges` return None for "inherit from the profile", so they
    cannot take `_typed_*`'s default — they carry the same guard inline. Before it,
    `usage_grace_s = true` resolved to a 1.0-second grace and the quoted rows raised
    a raw ValueError past every degrade handler.

    Ablation: delete the isinstance conditional in the named helper (singly),
    retaining the coercion below it; that helper's rows fail on both tables."""
    with pytest.raises(policy.PolicyError, match=rf"{re.escape(table)}\.{key} must be {kind}"):
        policy.loads(f"[{table}]\n{key} = {bad}\n")


@pytest.mark.parametrize("table", ["adapter", "adapter.review"])
def test_usage_grace_s_accepts_a_toml_integer(table):
    """A grace in whole seconds is the natural spelling and stays legal — the guard
    rejects wrong TYPES, not int-shaped numbers (`limits.cache_read_weight` above
    makes the same promise)."""
    pol = policy.loads(f"[{table}]\nusage_grace_s = 30\n")
    stage = pol.adapter if table == "adapter" else pol.adapter.review
    assert stage.usage_grace_s == 30.0
    assert isinstance(stage.usage_grace_s, float)


@pytest.mark.parametrize("bad", ['"pytest"', "5", "[1]"])
@pytest.mark.parametrize(
    ("table", "key"),
    [
        ("verify", "commands"),
        ("environment", "probes"),
        ("adapter", "extra_args"),
        ("adapter.dev", "extra_args"),
    ],
)
def test_array_policy_fields_reject_scalars(table, key, bad):
    """The `scm.worktree_seed` trap, in the three argv-shaped fields that still had
    it. `tuple(str(a) for a in raw)` accepts anything iterable, so a bare TOML string
    exploded CHARACTER-WISE — `commands = "pytest"` became six one-character commands
    while reading as applied configuration — and a scalar int raised a bare TypeError
    out of `loads`, untyped, where every other malformed value here raises
    PolicyError. `[1]` is the third shape: right container, wrong entries, silently
    stringified.

    Ablation: delete `_typed_str_tuple`'s two conditionals (singly); the shape check
    fails the string and int rows, the entry check fails the `[1]` rows."""
    with pytest.raises(
        policy.PolicyError, match=rf"{re.escape(table)}\.{key} must be an array of strings"
    ):
        policy.loads(f"[{table}]\n{key} = {bad}\n")


def test_array_policy_fields_keep_unset_distinct_from_empty():
    """`extra_args` is a tri-state: unset (None) inherits the profile's arguments,
    `[]` is an explicit "no arguments". The shape guard must not fold one into the
    other — `verify.commands` is not optional and normalizes both to ()."""
    assert policy.loads("").adapter.extra_args is None
    assert policy.loads("").adapter.dev.extra_args is None
    assert policy.loads("[adapter]\nextra_args = []\n").adapter.extra_args == ()
    assert policy.loads('[adapter]\nextra_args = ["-p"]\n').adapter.extra_args == ("-p",)
    assert policy.loads("").verify.commands == ()
    assert policy.loads('[verify]\ncommands = ["pytest -q"]\n').verify.commands == ("pytest -q",)


# The two silent-coercion grids below share their field lists with their positive
# twin, so the "still parses" claim is made about the same keys the rejection grid
# names rather than a hand-picked subset of them.
_BOOLEAN_POLICY_FIELDS = [
    ("notify", "desktop"),
    ("notify", "file"),
    ("review", "enabled"),
    ("adapter", "cleanup_session_on_finish"),
    ("sweep", "repeat"),
    ("scm", "delete_branch"),
    ("scm", "keep_failed"),
    ("scm", "rollback_on_failure"),
    ("scm", "failed_diff_unlimited"),
    ("scm", "seed_adapter_defaults"),
    ("cleanup", "trim_artifacts"),
    ("cleanup", "archive_old"),
    ("cleanup", "auto_clean_on_finish"),
    ("cleanup", "clean_tmp"),
    ("tui", "low_frame_rate"),
    ("operator", "enabled"),
    ("mux", "honor_ambient_psmux_data_dir"),
    ("skills", "user_roots"),
]


@pytest.mark.parametrize("bad", ['"false"', "1", "[true]"])
@pytest.mark.parametrize(("section", "key"), _BOOLEAN_POLICY_FIELDS)
def test_boolean_policy_fields_reject_non_boolean(section, key, bad):
    """The silent half of #440: unlike the raw `int()` fields, a bare `bool()` never
    raised at all — it accepted every one of these and rewrote the knob. `"false"` is
    the hazard #278 was filed for, because a non-empty string is truthy, so the one
    spelling a user reaches for to turn a feature OFF turned it ON; `1` and `[true]`
    are the other two truthy shapes TOML can produce here. No degrade handler ever
    saw a fault, because there was no fault to see — the run just behaved differently
    from its configuration.

    Ablation: delete `_typed_bool`'s conditional and raise, retaining `return value`;
    every row fails because each bad value is returned unchanged and truthy."""
    with pytest.raises(policy.PolicyError, match=rf"{section}\.{key} must be a boolean"):
        policy.loads(f"[{section}]\n{key} = {bad}\n")


@pytest.mark.parametrize(("section", "key"), _BOOLEAN_POLICY_FIELDS)
def test_boolean_policy_fields_accept_a_real_toml_false(section, key):
    """The guard rejects wrong TYPES, not falsy values — a real TOML `false` is how
    every one of these knobs is legitimately turned off, and it must still parse to
    `False` rather than tripping the new check."""
    pol = policy.loads(f"[{section}]\n{key} = false\n")
    assert getattr(getattr(pol, section), key) is False


@pytest.mark.parametrize("bad", ["5", "true"])
@pytest.mark.parametrize(
    ("section", "key"),
    [
        ("gates", "mode"),
        ("gates", "on_escalation"),
        ("gates", "retrospective"),
        ("review", "trigger"),
        ("review", "on_timeout"),
        ("review", "on_status_contradiction"),
        ("stories", "source"),
        ("stories", "spec_folder"),
        ("dev", "skill"),
        ("adapter", "name"),
        ("adapter", "model"),
        ("adapter.dev", "name"),
        ("adapter.dev", "model"),
        ("adapter.review", "name"),
        ("adapter.review", "model"),
        ("sweep", "auto"),
        ("scm", "isolation"),
        ("scm", "branch_per"),
        ("scm", "target_branch"),
        ("scm", "merge_strategy"),
        ("scm", "verify_candidate"),
        ("scm", "commit_message_template"),
        ("operator", "on_review_demotion"),
        ("mux", "backend"),
    ],
)
def test_string_policy_fields_reject_non_string(section, key, bad):
    """`str()` never raises either, so a wrong-typed value became its `repr` and was
    then judged as a string. Two outcomes, both wrong: the fields with a downstream
    allowlist blamed the VALUE for a TYPE fault ("gates.mode must be one of [...]: got
    '5'", naming a quoted 5 the file does not contain), and the free-form ones
    (`scm.target_branch`, `scm.commit_message_template`, `adapter.model`) took the
    stringified value silently. The allowlist and regex checks still run — they just
    run second now.

    Ablation: two disjoint conditionals. Delete `_typed_str`'s and raise, retaining
    `return value`; every row fails except the four `adapter.dev`/`adapter.review`
    ones, which are the per-stage overrides and go through `_opt_typed_str` — delete
    that one instead and exactly those four fail."""
    with pytest.raises(policy.PolicyError, match=rf"{re.escape(section)}\.{key} must be a string"):
        policy.loads(f"[{section}]\n{key} = {bad}\n")


@pytest.mark.parametrize("bad", ["5", "true", "[]"])
def test_plugins_enabled_entries_reject_non_strings(bad):
    """The list SHAPE was already typed; its entries were not, so `[str(n) for n in
    raw_enabled]` turned any scalar into a plugin name that no loader can resolve —
    `enabled = [5]` asked for a plugin literally named "5". The sibling entry guard on
    `scm.worktree_seed` is the precedent this matches.

    Ablation: delete the isinstance conditional and its raise, retaining the append;
    all rows fail because every entry is collected whatever its type."""
    with pytest.raises(policy.PolicyError, match=r"plugins\.enabled entries must be strings"):
        policy.loads(f"[plugins]\nenabled = [{bad}]\n")


def test_policy_deprecation_warning_is_shown_to_end_users():
    """A policy.toml deprecation must reach the person running bmad-loop (#835).
    Python's default filters hide ``DeprecationWarning`` outside ``__main__`` and
    show ``FutureWarning``, and policy loads run in library code.

    Ablation: revert the base to ``DeprecationWarning`` → both asserts fail."""
    assert issubclass(policy.PolicyDeprecationWarning, FutureWarning)
    assert not issubclass(policy.PolicyDeprecationWarning, DeprecationWarning)


@pytest.mark.parametrize(("bad", "shown"), [("5", "5"), ("true", "True")])
def test_engine_name_of_wrong_type_is_refused(bad, shown):
    """A wrong-typed `[engine] name` is not an empty one: it cannot be read as the
    inert leftover that only warns, so it is refused with the `[plugins]`
    migration and the bad value, and nothing warns first.

    Ablations: read a wrong-typed name as empty in `_refuse_removed_engine` instead
    of refusing it → both rows fail (the block warns and loads)."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(policy.PolicyError) as exc:
            policy.loads(f"[engine]\nname = {bad}\n")
    msg = str(exc.value)
    assert '[plugins] enabled = ["<name>"]' in msg
    assert f"engine.name must be a string: got {shown}" in msg
    assert not [w for w in caught if issubclass(w.category, policy.PolicyDeprecationWarning)]


@pytest.mark.parametrize("bad", ["true", '"0.5"'])
def test_cache_read_weight_rejects_non_number(bad):
    """Ablation: delete `_typed_float`'s conditional and raise; both rows fail
    because `float` accepts the boolean and quoted-number values."""
    with pytest.raises(policy.PolicyError, match=r"limits\.cache_read_weight must be a number"):
        policy.loads(f"[limits]\ncache_read_weight = {bad}\n")


def test_cache_read_weight_accepts_integer_as_float():
    value = policy.loads("[limits]\ncache_read_weight = 1\n").limits.cache_read_weight
    assert value == 1.0
    assert isinstance(value, float)


def test_session_budget_mode_default_parse_and_template():
    import tomllib

    assert policy.loads("").limits.session_budget_mode == "warn"
    for mode in sorted(policy.SESSION_BUDGET_MODES):
        loaded = policy.loads(f'[limits]\nsession_budget_mode = "{mode}"\n')
        assert loaded.limits.session_budget_mode == mode
    # the emitted template documents the knob at its dataclass default
    doc = tomllib.loads(policy.POLICY_TEMPLATE)
    assert doc["limits"]["session_budget_mode"] == policy.LimitsPolicy.session_budget_mode


def test_invalid_session_budget_mode():
    with pytest.raises(policy.PolicyError, match=r"limits\.session_budget_mode"):
        policy.loads('[limits]\nsession_budget_mode = "sometimes"\n')


def test_session_budget_mode_rejects_non_string():
    """Ablation: delete `_typed_str`'s conditional and raise; this test fails
    because the downstream options check raises a different `PolicyError`."""
    with pytest.raises(policy.PolicyError, match=r"limits\.session_budget_mode must be a string"):
        policy.loads("[limits]\nsession_budget_mode = 1\n")


def test_max_tokens_per_story_default_and_parse():
    assert policy.loads("").limits.max_tokens_per_story == 2_000_000
    assert policy.loads("[limits]\nmax_tokens_per_story = 500\n").limits.max_tokens_per_story == 500


@pytest.mark.parametrize("bad", [0, -1])
def test_max_tokens_per_story_must_be_positive(bad):
    """Documented as int >= 1 (core.toml `minimum = 1`), but the parser used a
    bare int() and took 0 — which now warns on every story at its first session
    boundary rather than once post-done."""
    with pytest.raises(policy.PolicyError, match=r"limits\.max_tokens_per_story"):
        policy.loads(f"[limits]\nmax_tokens_per_story = {bad}\n")


def test_max_tokens_per_session_default_parse_and_template():
    import tomllib

    assert policy.loads("").limits.max_tokens_per_session == 4_000_000
    loaded = policy.loads("[limits]\nmax_tokens_per_session = 123\n")
    assert loaded.limits.max_tokens_per_session == 123
    # the emitted template documents the knob at its dataclass default
    doc = tomllib.loads(policy.POLICY_TEMPLATE)
    assert doc["limits"]["max_tokens_per_session"] == policy.LimitsPolicy.max_tokens_per_session


@pytest.mark.parametrize("bad", [0, -5])
def test_max_tokens_per_session_must_be_positive(bad):
    with pytest.raises(policy.PolicyError, match=r"limits\.max_tokens_per_session"):
        policy.loads(f"[limits]\nmax_tokens_per_session = {bad}\n")


def test_session_budget_grace_default_parse_and_template():
    import tomllib

    assert policy.loads("").limits.session_budget_grace_s == 240
    loaded = policy.loads("[limits]\nsession_budget_grace_s = 30\n")
    assert loaded.limits.session_budget_grace_s == 30
    # 0 is legal: terminate at trip, no wrap-up nudge
    assert policy.loads("[limits]\nsession_budget_grace_s = 0\n").limits.session_budget_grace_s == 0
    # the emitted template documents the knob at its dataclass default
    doc = tomllib.loads(policy.POLICY_TEMPLATE)
    assert doc["limits"]["session_budget_grace_s"] == policy.LimitsPolicy.session_budget_grace_s


def test_session_budget_grace_must_be_nonnegative():
    with pytest.raises(policy.PolicyError, match=r"limits\.session_budget_grace_s"):
        policy.loads("[limits]\nsession_budget_grace_s = -1\n")


def test_max_followup_reviews_default_parse_and_template():
    import tomllib

    assert policy.loads("").limits.max_followup_reviews == 1  # default: honor one follow-up
    assert policy.loads("[limits]\nmax_followup_reviews = 0\n").limits.max_followup_reviews == 0
    assert policy.loads("[limits]\nmax_followup_reviews = 3\n").limits.max_followup_reviews == 3
    # the emitted template documents the knob at its dataclass default
    doc = tomllib.loads(policy.POLICY_TEMPLATE)
    assert doc["limits"]["max_followup_reviews"] == policy.LimitsPolicy.max_followup_reviews
    # >= 0 validation is a separate check from the neighbors' >= 1 requirement
    with pytest.raises(policy.PolicyError, match="max_followup_reviews"):
        policy.loads("[limits]\nmax_followup_reviews = -1\n")


def test_cache_read_weight_default_and_override(tmp_path):
    assert policy.load(None).limits.cache_read_weight == 0.1
    p = tmp_path / "policy.toml"
    p.write_text("[limits]\ncache_read_weight = 1.0\n")
    assert policy.load(p).limits.cache_read_weight == 1.0
    p.write_text("[limits]\ncache_read_weight = 1.5\n")
    with pytest.raises(policy.PolicyError, match="cache_read_weight"):
        policy.load(p)


def test_sweep_defaults_and_override(tmp_path):
    pol = policy.load(None)
    assert pol.sweep.auto == "never"
    assert pol.sweep.max_bundles == 5
    assert pol.sweep.max_triage_attempts == 2
    assert pol.sweep.repeat is False
    assert pol.sweep.max_cycles == 5
    p = tmp_path / "policy.toml"
    p.write_text('[sweep]\nauto = "run-end"\nmax_bundles = 2\nrepeat = true\nmax_cycles = 3\n')
    pol = policy.load(p)
    assert pol.sweep.auto == "run-end"
    assert pol.sweep.max_bundles == 2
    assert pol.sweep.repeat is True
    assert pol.sweep.max_cycles == 3


def test_sweep_invalid_values(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text('[sweep]\nauto = "always"\n')
    with pytest.raises(policy.PolicyError, match="sweep.auto"):
        policy.load(p)
    p.write_text("[sweep]\nmax_bundles = 0\n")
    with pytest.raises(policy.PolicyError, match="max_bundles"):
        policy.load(p)
    p.write_text("[sweep]\nmax_cycles = 0\n")
    with pytest.raises(policy.PolicyError, match="max_cycles"):
        policy.load(p)


def test_triage_stage_adapter(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text('[adapter]\nmodel = "opus"\n[adapter.triage]\nmodel = "sonnet"\n')
    pol = policy.load(p)
    assert pol.adapter.resolved("triage").model == "sonnet"
    assert pol.adapter.resolved("dev").model == "opus"
    # without a stage table, triage inherits the base
    assert policy.load(None).adapter.resolved("triage") == policy.ResolvedAdapter(
        "claude", "", None
    )


def test_triage_client_switch_uses_profile_defaults(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text(
        '[adapter]\nmodel = "opus"\nextra_args = ["--foo"]\n[adapter.triage]\nname = "gemini"\n'
    )
    pol = policy.load(p)
    # base model/extra_args are client-specific and must not follow a client switch
    assert pol.adapter.resolved("triage") == policy.ResolvedAdapter("gemini", "", None)
    assert pol.adapter.resolved("dev") == policy.ResolvedAdapter("claude", "opus", ("--foo",))


def test_retro_stage_adapter_parses_resolves_and_roundtrips():
    """`[adapter.retro]` (DW-389) is a stage like `[adapter.triage]`: it parses,
    resolves with the same client-switch rule, and survives the snapshot rebuild.

    Ablation: drop `retro=_stage_adapter(adapter_d, "retro")` from `loads` and the
    first assert fails (the stage falls back to the base `claude`); drop it from
    `adapter_policy_from_snapshot` and the round-trip assert fails."""
    pol = policy.loads(
        '[adapter]\nmodel = "opus"\nextra_args = ["--foo"]\n'
        '[adapter.retro]\nname = "codex"\nmodel = "gpt-5-codex"\n'
    )
    assert pol.adapter.resolved("retro").name == "codex"
    assert pol.adapter.resolved("retro") == policy.ResolvedAdapter("codex", "gpt-5-codex", None)
    # the other stages are untouched
    assert pol.adapter.resolved("dev") == policy.ResolvedAdapter("claude", "opus", ("--foo",))
    rebuilt = policy.adapter_policy_from_snapshot(_roundtrip_snapshot(pol))
    assert rebuilt is not None
    assert rebuilt.retro == pol.adapter.retro
    assert rebuilt.resolved("retro") == pol.adapter.resolved("retro")
    # without a stage table, retro inherits the base
    assert policy.load(None).adapter.resolved("retro") == policy.ResolvedAdapter("claude", "", None)


def test_retro_stage_adapter_must_be_a_table():
    with pytest.raises(policy.PolicyError, match=r"\[adapter\.retro\] must be a table"):
        policy.loads('[adapter]\nretro = "codex"\n')


def test_scm_defaults_reproduce_today(tmp_path):
    pol = policy.load(None)
    assert pol.scm.isolation == "none"
    assert pol.scm.branch_per == "story"
    assert pol.scm.target_branch == ""
    assert pol.scm.merge_strategy == "merge"
    assert pol.scm.delete_branch is True
    assert pol.scm.keep_failed is True
    assert pol.scm.preserve_keep == 20
    assert pol.scm.failed_diff_max_mb == 5
    assert pol.scm.failed_diff_unlimited is False
    assert pol.scm.commit_message_template == ""
    assert pol.scm.max_parallel == 1
    # worktree config-seeding is on by default with no extra paths
    assert pol.scm.seed_adapter_defaults is True
    assert pol.scm.worktree_seed == ()


def test_scm_worktree_seed_settings(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text(
        "[scm]\nseed_adapter_defaults = false\n" 'worktree_seed = [".mcp.json", ".envrc"]\n'
    )
    pol = policy.load(p)
    assert pol.scm.seed_adapter_defaults is False
    assert pol.scm.worktree_seed == (".mcp.json", ".envrc")


@pytest.mark.parametrize(
    "entry",
    [
        "",  # the harmful one — see below
        ".",  # …and the SAME harm, one spelling later
        "./",
        "./.",
        ".\\",  # a root ref only Windows parsing normalizes away
        "/etc/passwd",  # POSIX-absolute
        "C:\\secrets",  # Windows drive-absolute (rejected on POSIX too)
        "../../etc",  # climbs out without being absolute
    ],
)
def test_scm_worktree_seed_rejects_non_project_relative_entries(tmp_path, entry):
    """`worktree_seed` was the only one of the three seed sources feeding
    provision_worktree that arrived unvalidated — profiles and plugin manifests
    both already apply this rule to their own entries.

    A ROOT-NAMING entry is the one that does damage rather than merely no-op: it
    makes the seed loop resolve src to the repo ROOT and dst to the worktree, both
    of which pass its containment checks, so the whole repo is copied in — and since
    a worktree mounts under the repo, that copy recurses into itself until the path
    length fails. The "/" it renders is inert (git strips a bare slash to a pattern
    matching nothing), so none of the surplus is even shielded from `git add -A`.

    `""` is only ONE spelling of the root, which is why the guard is
    `names_tree_root` and not an emptiness check. Measured: `""` and `"."` produce a
    byte-identical (src, raw, dst) triple in that loop, and a real run seeded with
    `["."]` copied an untracked `secret.env` into the worktree and self-recursed 127
    levels — with `provision_worktree` reporting no skipped entry at all.

    Ablation: restore `not seed` in place of `names_tree_root(seed)` and the four
    dot spellings fail while `""` keeps passing — which is what makes them worth
    parametrizing separately."""
    p = tmp_path / "policy.toml"
    p.write_text(f"[scm]\nworktree_seed = [{entry!r}]\n".replace("'", '"'))

    with pytest.raises(policy.PolicyError, match="worktree_seed entries must be project-relative"):
        policy.load(p)


@pytest.mark.parametrize(
    "entry",
    [
        "NUL",  # a device rather than a directory, and project-relative by every other measure
        "sub/NUL",  # non-final component — `_is_reserved_basename` alone answers False here
        "aux.json",  # lowercase with an extension: the shape a seed entry actually takes
        "PRN  ",  # trailing spaces are trimmed away before the device name is compared
        ".claude/skills.",  # the trim rule one component up from the leaf
        "cfg ",  # …and at the leaf, on a name that is otherwise entirely ordinary
    ],
)
def test_scm_worktree_seed_rejects_win32_alias_entries(tmp_path, entry):
    """The second refusal at this site, and the one the first cannot make: every row
    here IS project-relative, so `names_tree_root`, `is_absolute_path` and
    `has_parent_ref` all pass it. What it is not is the same path on both platforms,
    which is why it carries its own message instead of a fourth spelling of "must be
    project-relative".

    The harm is a seed entry that quietly means something else on Windows. A reserved
    name resolves to a device rather than to the file it spells, and a component
    ending in a period or space is created trimmed — so the entry the shield later
    renders as an exclude pattern names a path that does not exist, the line is inert,
    and the surplus it fails to shield is staged by the unit's `git add -A`. Both
    halves of that are cited (Microsoft, Wine, Project Zero) rather than measured:
    this suite runs on POSIX, where every row here is an ordinary name.

    Ablation: delete the `names_win32_alias(seed)` arm and all six rows fail while
    `test_scm_worktree_seed_rejects_non_project_relative_entries` stays green — the
    two arms reject disjoint sets, which is what keeps each separately ablatable."""
    p = tmp_path / "policy.toml"
    p.write_text(f"[scm]\nworktree_seed = [{entry!r}]\n".replace("'", '"'))

    with pytest.raises(
        policy.PolicyError,
        match="must not name a Windows device or end a component in a period or space",
    ):
        policy.load(p)


@pytest.mark.parametrize(
    ("value", "match"),
    [
        ('""', "must be a list of paths"),  # iterates to an EMPTY tuple: silently inert
        ('"foo"', "must be a list of paths"),  # iterates to ('f','o','o')
        ("5", "must be a list of paths"),  # raised a bare TypeError out of loads()
        ("[1]", "entries must be strings"),  # str()'d into the path "1"
    ],
)
def test_scm_worktree_seed_rejects_value_shapes_that_are_not_a_list_of_paths(
    tmp_path, value, match
):
    """The per-entry guard runs over whatever `tuple(str(s) for s in raw)` produced,
    and that coercion accepts things a list of paths never is. A scalar string is
    the trap: TOML permits it, it iterates CHARACTER-WISE, and every character then
    passes the per-entry rule — so `worktree_seed = "foo"` seeded three
    one-character paths while reading as applied configuration. A scalar int did not
    even reach a PolicyError; it raised TypeError out of `loads`, untyped, where
    every other malformed value in this file escalates as PolicyError.

    Ablation: drop the shape check and all four cases pass (three silently, the int
    as a TypeError rather than the PolicyError this asserts)."""
    p = tmp_path / "policy.toml"
    p.write_text(f"[scm]\nworktree_seed = {value}\n")

    with pytest.raises(policy.PolicyError, match=match):
        policy.load(p)


@pytest.mark.parametrize(
    ("entry", "match"),
    [
        ("", "got ''"),  # root-naming: caught by the project-relative arm
        ("NUL", "got 'NUL'"),  # …and by the win32-alias arm that follows it in the same loop
    ],
)
def test_scm_worktree_seed_rejects_a_bad_entry_beside_good_ones(tmp_path, entry, match):
    """Every entry is checked, not just the first: a valid leading entry must not
    let a later empty one through. The win32-alias arm sits inside that same loop, so
    the row for it pins that it inherits the property rather than re-earning it."""
    p = tmp_path / "policy.toml"
    p.write_text(f'[scm]\nworktree_seed = [".mcp.json", "{entry}", ".envrc"]\n')

    with pytest.raises(policy.PolicyError, match=match):
        policy.load(p)


def test_parallel_shared_append_defaults_empty():
    """Default `[parallel] shared_append` is empty: no union composition."""
    assert policy.loads("").parallel.shared_append == ()
    assert policy.loads("[parallel]\n").parallel == policy.ParallelPolicy()


def _uncommented_parallel_template_line(key: str) -> str:
    """The `[parallel]` template's commented-out ``# <key> = <value>`` line, with
    the comment marker dropped."""
    [line] = [ln for ln in policy.POLICY_TEMPLATE.splitlines() if ln.startswith(f"# {key} = ")]
    return line.removeprefix("# ")


def test_recut_attempts_default_parse_and_template():
    """`[parallel] recut_attempts` defaults to 0 (re-cut off: escalate and drain,
    as before); the template documents it commented out at that default; a
    negative or non-integer value is refused."""
    import tomllib

    assert policy.loads("").parallel.recut_attempts == 0
    assert policy.loads("[parallel]\nrecut_attempts = 2\n").parallel.recut_attempts == 2
    doc = tomllib.loads(policy.POLICY_TEMPLATE)
    assert "recut_attempts" not in doc["parallel"]  # documented, commented out
    line = _uncommented_parallel_template_line("recut_attempts")
    parsed = policy.loads(f"[parallel]\n{line}\n").parallel.recut_attempts
    assert parsed == policy.ParallelPolicy.recut_attempts
    with pytest.raises(policy.PolicyError, match=r"parallel\.recut_attempts must be >= 0"):
        policy.loads("[parallel]\nrecut_attempts = -1\n")
    for bad in ("true", '"1"', "1.5"):
        with pytest.raises(policy.PolicyError, match=r"parallel\.recut_attempts"):
            policy.loads(f"[parallel]\nrecut_attempts = {bad}\n")


def test_recut_on_default_parse_and_template():
    """`[parallel] recut_on` defaults to conflict only; verify is opt-in, a
    duplicate collapses, and the template documents it commented out at the
    default."""
    assert policy.loads("").parallel.recut_on == ("conflict",)
    pol = policy.loads('[parallel]\nrecut_on = ["verify", "conflict", "verify"]\n')
    assert pol.parallel.recut_on == ("verify", "conflict")
    assert policy.loads("[parallel]\nrecut_on = []\n").parallel.recut_on == ()
    line = _uncommented_parallel_template_line("recut_on")
    assert policy.loads(f"[parallel]\n{line}\n").parallel.recut_on == ("conflict",)


def test_recut_triggers_match_the_coordinator_literal():
    """The policy's option set is exactly what `coordinator.decide_recut` takes."""
    from typing import get_args

    from bmad_loop.coordinator import RecutTrigger

    assert policy.RECUT_TRIGGERS == frozenset(get_args(RecutTrigger))


@pytest.mark.parametrize(
    "value", ['["merge"]', '["conflict", "flaky"]', '"conflict"', "[1]", '["Conflict"]']
)
def test_recut_on_rejects_unknown(value):
    """An unknown trigger, a scalar string or a non-string entry is refused,
    naming the key.
    Ablation (performed): drop `_recut_on`'s unknown-entry check -> FAILED
    (the unknown names load)."""
    with pytest.raises(policy.PolicyError, match=r"parallel\.recut_on"):
        policy.loads(f"[parallel]\nrecut_on = {value}\n")


def test_serialize_after_overlap_default():
    """`[parallel] serialize_after_overlap` defaults on, parses a boolean only,
    and the template documents it commented out at the default."""
    assert policy.loads("").parallel.serialize_after_overlap is True
    pol = policy.loads("[parallel]\nserialize_after_overlap = false\n")
    assert pol.parallel.serialize_after_overlap is False
    line = _uncommented_parallel_template_line("serialize_after_overlap")
    assert policy.loads(f"[parallel]\n{line}\n").parallel.serialize_after_overlap is True
    with pytest.raises(policy.PolicyError, match=r"parallel\.serialize_after_overlap"):
        policy.loads('[parallel]\nserialize_after_overlap = "yes"\n')


def test_parallel_shared_append_parses_literal_paths():
    pol = policy.loads('[parallel]\nshared_append = ["CHANGELOG.md", "docs/index.md"]\n')
    assert pol.parallel.shared_append == ("CHANGELOG.md", "docs/index.md")


@pytest.mark.parametrize(
    "entry",
    [
        "",
        ".",
        "/abs",
        "../x",
        "a/../b",
        "./a",
        "a//b",
        "dir/",
        "a b",
        "*.md",
        "a?",
        "[a]",
        "a\\b",
        '"q"',
        "NUL",
        "a\x00b",
        "a\tb",
        "a\nb",
        "C:x",
        "notes. ",
    ],
)
def test_parallel_shared_append_rejects_entries_that_are_not_one_literal_path(entry):
    """R5: each entry becomes one anchored `/<path> merge=union` attributes line, so
    an entry that names the root, leaves the tree, spells a path two ways, globs,
    quotes, escapes, splits on whitespace or names a Win32 alias is refused, naming
    the key.

    Ablation: drop `_shared_append_paths`' per-entry loop and every row loads."""
    doc = f"[parallel]\nshared_append = [{json.dumps(entry)}]\n"
    with pytest.raises(policy.PolicyError, match=r"parallel\.shared_append"):
        policy.loads(doc)


@pytest.mark.parametrize("value", ['"CHANGELOG.md"', '""', "5", "[1]", '["a.md", 2]'])
def test_parallel_shared_append_rejects_shapes_that_are_not_a_list_of_strings(value):
    """A scalar string would explode into one-character entries (the
    `scm.worktree_seed` trap); a non-string entry is no path at all."""
    with pytest.raises(policy.PolicyError, match=r"parallel\.shared_append"):
        policy.loads(f"[parallel]\nshared_append = {value}\n")


def test_parallel_shared_append_rejects_a_bad_entry_beside_good_ones():
    with pytest.raises(policy.PolicyError, match=r"parallel\.shared_append.*'\*\.md'"):
        policy.loads('[parallel]\nshared_append = ["CHANGELOG.md", "*.md"]\n')


def test_parallel_shared_append_is_not_refused_at_max_parallel_one():
    """It applies to every candidate composition, serial runs included."""
    pol = policy.loads(
        '[scm]\nisolation = "worktree"\nmax_parallel = 1\n'
        '[parallel]\nshared_append = ["CHANGELOG.md"]\n'
    )
    assert pol.scm.max_parallel == 1
    assert pol.parallel.shared_append == ("CHANGELOG.md",)


def test_scm_override(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text(
        '[scm]\nisolation = "worktree"\nbranch_per = "story"\n'
        'target_branch = "integration"\nmerge_strategy = "squash"\n'
        "delete_branch = false\nkeep_failed = false\n"
        'commit_message_template = "feat: {story_key} ({run_id})"\n'
    )
    pol = policy.load(p)
    assert pol.scm.isolation == "worktree"
    assert pol.scm.branch_per == "story"
    assert pol.scm.target_branch == "integration"
    assert pol.scm.merge_strategy == "squash"
    assert pol.scm.delete_branch is False
    assert pol.scm.keep_failed is False
    assert pol.scm.commit_message_template == "feat: {story_key} ({run_id})"


def test_scm_branch_per_run_forces_delete_branch_off(tmp_path):
    # branch_per="run" shares one branch across the run; deleting it after each
    # merge would defeat that, so delete_branch is coerced off even if set true.
    p = tmp_path / "policy.toml"
    p.write_text('[scm]\nbranch_per = "run"\ndelete_branch = true\n')
    assert policy.load(p).scm.delete_branch is False


_PARALLEL_SCM = 'isolation = "worktree"\nmax_parallel = 4\n'
_PARALLEL_STORIES = 'source = "tickets"\n'


def test_scm_max_parallel_accepted_for_parallel_safe_tickets_config(tmp_path):
    # Above 1 it is accepted as written for a tickets run under worktree
    # isolation, one branch per story and a merge or squash landing.
    p = tmp_path / "policy.toml"
    p.write_text(f"[scm]\n{_PARALLEL_SCM}[stories]\n{_PARALLEL_STORIES}")
    assert policy.load(p).scm.max_parallel == 4
    p.write_text(f'[scm]\n{_PARALLEL_SCM}merge_strategy = "squash"\n[stories]\n{_PARALLEL_STORIES}')
    assert policy.load(p).scm.max_parallel == 4
    p.write_text("[scm]\nmax_parallel = 0\n")
    with pytest.raises(policy.PolicyError, match="scm.max_parallel"):
        policy.load(p)


@pytest.mark.parametrize(
    ("scm_extra", "stories", "match"),
    [
        ('isolation = "none"\n', _PARALLEL_STORIES, r"scm\.isolation"),
        ('branch_per = "run"\n', _PARALLEL_STORIES, r"scm\.branch_per"),
        ('merge_strategy = "ff"\n', _PARALLEL_STORIES, r"scm\.merge_strategy"),
        ("", 'source = "sprint-status"\n', r"stories\.source"),
        ("", 'source = "stories"\nspec_folder = "specs"\n', r"stories\.source"),
    ],
    ids=["isolation-none", "branch-per-run", "merge-ff", "sprint-source", "stories-source"],
)
def test_scm_max_parallel_above_one_refuses_unsafe_config(tmp_path, scm_extra, stories, match):
    # max_parallel > 1 lands each ticket from its own worker run and worktree on a
    # target that moves under it, so loads() refuses every config that cannot:
    # a shared checkout, one branch per run, a fast-forward landing, a non-tickets
    # source. Each row breaks exactly one rule (the isolation row drops the base
    # line, since TOML refuses a duplicate key). Ablation: delete each arm of the
    # guard alone and only its row fails.
    scm = _PARALLEL_SCM
    if scm_extra.startswith("isolation"):
        scm = scm.replace('isolation = "worktree"\n', "")
    p = tmp_path / "policy.toml"
    p.write_text(f"[scm]\n{scm}{scm_extra}[stories]\n{stories}")
    with pytest.raises(policy.PolicyError, match=rf"max_parallel > 1 needs {match}"):
        policy.load(p)


def test_scm_preserve_keep_settings(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text("[scm]\npreserve_keep = 5\n")
    assert policy.load(p).scm.preserve_keep == 5
    # 0 = never prune (maximum safety) — valid
    p.write_text("[scm]\npreserve_keep = 0\n")
    assert policy.load(p).scm.preserve_keep == 0
    p.write_text("[scm]\npreserve_keep = -1\n")
    with pytest.raises(policy.PolicyError, match="scm.preserve_keep"):
        policy.load(p)
    # strict typing: bool/float/string must not coerce into a smaller budget
    for bad in ("true", "1.9", '"5"'):
        p.write_text(f"[scm]\npreserve_keep = {bad}\n")
        with pytest.raises(policy.PolicyError, match="scm.preserve_keep must be an integer"):
            policy.load(p)


def test_scm_integration_lock_timeout_settings(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text("[scm]\n")
    assert policy.load(p).scm.integration_lock_timeout_min == 30
    p.write_text("[scm]\nintegration_lock_timeout_min = 5\n")
    assert policy.load(p).scm.integration_lock_timeout_min == 5
    p.write_text("[scm]\nintegration_lock_timeout_min = 0\n")
    with pytest.raises(policy.PolicyError, match="scm.integration_lock_timeout_min"):
        policy.load(p)
    for bad in ("true", "1.5", '"5"'):
        p.write_text(f"[scm]\nintegration_lock_timeout_min = {bad}\n")
        with pytest.raises(policy.PolicyError, match="must be an integer"):
            policy.load(p)


def test_scm_failed_diff_settings(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text("[scm]\nfailed_diff_max_mb = 25\nfailed_diff_unlimited = true\n")
    pol = policy.load(p)
    assert pol.scm.failed_diff_max_mb == 25
    assert pol.scm.failed_diff_unlimited is True
    # the cap must be a positive size
    p.write_text("[scm]\nfailed_diff_max_mb = 0\n")
    with pytest.raises(policy.PolicyError, match="scm.failed_diff_max_mb"):
        policy.load(p)


def test_verify_stream_capture_kb(tmp_path):
    """The retain cap parses, defaults, and admits 0 as "capture nothing" —
    unlike scm.failed_diff_max_mb, whose 0 is rejected. The opt-out is the whole
    point of the knob, so the floor is 0 and only a negative is refused."""
    p = tmp_path / "policy.toml"
    p.write_text("[verify]\nstream_capture_kb = 8\n")
    assert policy.load(p).verify.stream_capture_kb == 8
    p.write_text('[verify]\ncommands = ["pytest -q"]\n')
    assert policy.load(p).verify.stream_capture_kb == 256  # default survives a partial table
    p.write_text("[verify]\nstream_capture_kb = 0\n")
    assert policy.load(p).verify.stream_capture_kb == 0  # opting out is legal
    p.write_text("[verify]\nstream_capture_kb = -1\n")
    with pytest.raises(policy.PolicyError, match=r"verify\.stream_capture_kb"):
        policy.load(p)


def test_environment_policy_parses_and_defaults():
    """`[environment]` (DW-523): absent, nothing is probed and the timeout is 60s;
    present, the probes keep their order (they run fail-fast in sequence)."""
    default = policy.loads("")
    assert default.environment == policy.EnvironmentPolicy()
    assert default.environment.probes == () and default.environment.probe_timeout_s == 60
    assert default.verify.env_fault_rc == 0

    parsed = policy.loads(
        '[environment]\nprobes = ["pg_isready", "curl -fsS http://x"]\nprobe_timeout_s = 5\n'
    )
    assert parsed.environment.probes == ("pg_isready", "curl -fsS http://x")
    assert parsed.environment.probe_timeout_s == 5
    # a partial table keeps the other default
    assert policy.loads("[environment]\nprobe_timeout_s = 9\n").environment.probes == ()


@pytest.mark.parametrize("bad", [0, -1])
def test_environment_probe_timeout_must_be_positive(bad):
    """A 0s bound would fail every probe before it could answer. Ablation: drop
    the `probe_timeout_s < 1` check and both rows parse."""
    with pytest.raises(policy.PolicyError, match=r"environment\.probe_timeout_s must be >= 1"):
        policy.loads(f"[environment]\nprobe_timeout_s = {bad}\n")


def test_verify_command_timeout_default_parse_and_template():
    import tomllib

    assert policy.loads("").verify.command_timeout_min == 30
    assert policy.loads("[verify]\ncommand_timeout_min = 60\n").verify.command_timeout_min == 60
    # a partial table keeps the default
    assert policy.loads('[verify]\ncommands = ["pytest -q"]\n').verify.command_timeout_min == 30
    # the emitted template documents the knob at its dataclass default
    doc = tomllib.loads(policy.POLICY_TEMPLATE)
    assert doc["verify"]["command_timeout_min"] == policy.VerifyPolicy.command_timeout_min


@pytest.mark.parametrize("bad", [0, -5])
def test_verify_command_timeout_must_be_positive(bad):
    """A 0-minute bound would kill every verify command before it could answer,
    and core.toml's `minimum = 1` is not enforced at load. Ablation: drop the
    `command_timeout_min < 1` check and both rows parse."""
    with pytest.raises(policy.PolicyError, match=r"verify\.command_timeout_min must be >= 1"):
        policy.loads(f"[verify]\ncommand_timeout_min = {bad}\n")


@pytest.mark.parametrize("bad", ["true", "2.5", '"60"'])
def test_verify_command_timeout_rejects_non_integers(bad):
    """`true` would read as a 1-minute bound and a string as a type error mid-run.
    Ablation: read the value with `.get` instead of `_typed_int` and every row
    loads or fails with something other than a PolicyError naming the key."""
    with pytest.raises(policy.PolicyError, match=r"verify\.command_timeout_min"):
        policy.loads(f"[verify]\ncommand_timeout_min = {bad}\n")


@pytest.mark.parametrize("bad", ['[""]', '["   "]', '["pg_isready", "\\t"]'])
def test_environment_probes_reject_blank_entries(bad):
    """A blank probe is `sh -c ""`, which exits 0 — a check of nothing that reads
    as a healthy environment. Ablation: drop the blank-entry check and every row
    parses."""
    with pytest.raises(policy.PolicyError, match=r"environment\.probes entries must be non-blank"):
        policy.loads(f"[environment]\nprobes = {bad}\n")


@pytest.mark.parametrize("value", [0, 75, 255])
def test_verify_env_fault_rc_bounds_accept(value):
    assert policy.loads(f"[verify]\nenv_fault_rc = {value}\n").verify.env_fault_rc == value


@pytest.mark.parametrize(
    ("bad", "match"),
    [
        ("-1", r"verify\.env_fault_rc must be 0 \(disabled\) or an exit status 1-255: got -1"),
        ("256", r"verify\.env_fault_rc must be 0 \(disabled\) or an exit status 1-255: got 256"),
        ("true", r"verify\.env_fault_rc must be an integer"),
    ],
)
def test_verify_env_fault_rc_bounds(bad, match):
    """0 disables; an exit status is 1-255, so anything else could never match a
    real exit and would read as configured while doing nothing. Ablation: drop the
    range check and the -1/256 rows parse."""
    with pytest.raises(policy.PolicyError, match=match):
        policy.loads(f"[verify]\nenv_fault_rc = {bad}\n")


def test_verify_reuse_unchanged_defaults_off_and_parses():
    """Opt-in (#1002): off unless the operator sets it, and the template agrees."""
    assert policy.loads("").verify.reuse_unchanged is False
    assert policy.loads("[verify]\nreuse_unchanged = true\n").verify.reuse_unchanged is True
    assert policy.loads(policy.POLICY_TEMPLATE).verify.reuse_unchanged is False


@pytest.mark.parametrize("bad", ['"true"', "1", "0"])
def test_verify_reuse_unchanged_rejects_non_bool(bad):
    """Ablation: parse the key with a bare `bool(...)`; every row is accepted."""
    with pytest.raises(policy.PolicyError, match=r"verify\.reuse_unchanged must be a boolean"):
        policy.loads(f"[verify]\nreuse_unchanged = {bad}\n")


def test_scm_invalid_values(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text('[scm]\nisolation = "vm"\n')
    with pytest.raises(policy.PolicyError, match="scm.isolation"):
        policy.load(p)
    p.write_text('[scm]\nbranch_per = "epic"\n')
    with pytest.raises(policy.PolicyError, match="scm.branch_per"):
        policy.load(p)
    p.write_text('[scm]\nmerge_strategy = "rebase"\n')
    with pytest.raises(policy.PolicyError, match="scm.merge_strategy"):
        policy.load(p)


def test_verify_candidate_defaults_to_if_moved_and_loads_each_mode(tmp_path):
    assert policy.ScmPolicy().verify_candidate == "if-moved"
    p = tmp_path / "policy.toml"
    p.write_text("[scm]\n")
    assert policy.load(p).scm.verify_candidate == "if-moved"
    for mode in sorted(policy.VERIFY_CANDIDATE_MODES):
        p.write_text(f'[scm]\nverify_candidate = "{mode}"\n')
        assert policy.load(p).scm.verify_candidate == mode


def test_verify_candidate_rejects_an_unknown_mode(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text('[scm]\nverify_candidate = "sometimes"\n')
    with pytest.raises(policy.PolicyError, match="scm.verify_candidate must be one of"):
        policy.load(p)


# The game-engine layer is the "unity" plugin. A named [engine] block is refused
# with the [plugins] migration; an empty-name one is ignored with a warning. The
# editor_mode↔scm.isolation coupling lives in the plugin (UnityPlugin.validate,
# exercised in test_engine_plugin.py); policy.loads does not enforce it.


def test_no_engine_block_by_default():
    pol = policy.load(None)
    assert pol.plugins.enabled == ()
    assert pol.plugins.settings == {}


def test_engine_block_with_a_name_is_refused(tmp_path):
    """`loads` never rejects unknown sections, so ignoring a named `[engine]` block
    would silently disable the plugin it names. It is refused with the migration
    instead, and the refusal is not preceded by a deprecation warning.

    Ablations: delete the named-block refusal in `_refuse_removed_engine` → the
    test fails (the block warns and loads with no plugin enabled)."""
    p = tmp_path / "policy.toml"
    p.write_text("""
[engine]
name = "unity"
editor_mode = "shared"
mcp = "coplaydev"
""")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(policy.PolicyError, match=r'enabled = \["unity"\]') as exc:
            policy.load(p)
    assert "[plugins.unity]" in str(exc.value)
    assert "editor_mode, mcp" in str(exc.value)
    assert not [w for w in caught if issubclass(w.category, policy.PolicyDeprecationWarning)]


@pytest.mark.parametrize(
    "engine_block",
    [
        '[engine]\nname = ""\neditor_mode = "shared"\n',
        '[engine]\nname = "  "\neditor_mode = "shared"\n',
        '[engine]\neditor_mode = "shared"\n',
        "[engine]\n",
    ],
    ids=["empty-name", "whitespace-name", "no-name", "bare-table"],
)
def test_engine_block_without_a_name_is_ignored_with_a_warning(tmp_path, engine_block):
    """An empty-name `[engine]` block (what the v0.4.3/v0.4.4 init templates wrote)
    never enabled anything: it loads, enables nothing, leaves `scm.isolation` alone,
    and warns once to delete the section. A bare `[engine]` table warns too —
    presence, not content, is what is checked.

    Ablations: delete the `warnings.warn` → every row fails; key the tombstone on
    `engine_d` truthiness instead of `"engine" in doc` → the bare-table row fails."""
    p = tmp_path / "policy.toml"
    p.write_text(engine_block + '[scm]\nisolation = "worktree"\n')
    with pytest.warns(policy.PolicyDeprecationWarning) as caught:
        pol = policy.load(p)
    assert pol.plugins.enabled == ()
    assert pol.plugins.settings == {}
    assert pol.scm.isolation == "worktree"
    (msg,) = [str(w.message) for w in caught]
    assert "remove the [engine] section" in msg
    assert "unity" not in msg


def test_template_parses():
    import tomllib

    doc = tomllib.loads(policy.POLICY_TEMPLATE)
    assert doc["gates"]["mode"] == "per-epic"
    assert doc["review"]["enabled"] is True
    assert policy.loads(policy.POLICY_TEMPLATE).scm.isolation == "none"
    assert (
        policy.loads(
            policy.POLICY_TEMPLATE + '\n[workspace]\nenabled=true\nbmad="docs"\nrepos={api="api"}'
        ).scm.isolation
        == "worktree"
    )
    assert "engine" not in doc  # the game-engine layer is now a plugin
    assert doc["plugins"]["enabled"] == []


def test_to_dict_roundtrips_for_snapshot():
    pol = policy.load(None)
    snapshot = pol.to_dict()
    assert snapshot["limits"]["max_review_cycles"] == 3
    assert snapshot["limits"]["max_followup_reviews"] == 1


# ---------------------------------------------------------------------------
# [operator] — awaiting-operator parks (issue #335)


def test_operator_park_defaults_on():
    """Default-on because without it a story owing a human action has no honest
    outcome: `done` hides the outstanding work, `blocked` halts the run over work
    the loop was never going to do."""
    assert policy.loads("").operator.enabled is True


def test_operator_scalar_section_rejected():
    with pytest.raises(policy.PolicyError, match=r"\[operator\] must be a table"):
        policy.loads('operator = "on"\n')


def test_template_operator_block_parses_to_the_default():
    # unlike [mux]'s commented anchor, this key ships uncommented — the template
    # must therefore agree with the dataclass, not merely parse
    assert policy.loads(policy.POLICY_TEMPLATE).operator.enabled is True


def test_operator_on_review_demotion_default_parse_and_template():
    """Default "escalate" is today's behavior byte-for-byte (DW-383); "park" is the
    opt-in. The template ships the key commented at its default, so the template
    must still parse to the dataclass default."""
    assert policy.loads("").operator.on_review_demotion == "escalate"
    assert policy.OperatorPolicy().on_review_demotion == "escalate"
    for mode in sorted(policy.OPERATOR_ON_REVIEW_DEMOTION_MODES):
        loaded = policy.loads(f'[operator]\non_review_demotion = " {mode} "\n')
        assert loaded.operator.on_review_demotion == mode
    assert policy.loads(policy.POLICY_TEMPLATE).operator.on_review_demotion == "escalate"
    assert '# on_review_demotion = "escalate"' in policy.POLICY_TEMPLATE


def test_operator_on_review_demotion_invalid():
    with pytest.raises(policy.PolicyError, match=r"operator\.on_review_demotion"):
        policy.loads('[operator]\non_review_demotion = "defer"\n')


# ---------------------------------------------------------------------------
# [mux] — machine-scoped terminal-multiplexer backend choice (issue #87)


def test_mux_defaults_to_auto():
    pol = policy.loads("")
    assert pol.mux.backend == ""


def test_mux_backend_parses_and_strips():
    pol = policy.loads('[mux]\nbackend = " psmux "\n')
    assert pol.mux.backend == "psmux"


def test_mux_honor_ambient_psmux_data_dir_defaults_off_and_parses():
    assert policy.loads("").mux.honor_ambient_psmux_data_dir is False
    pol = policy.loads("[mux]\nhonor_ambient_psmux_data_dir = true\n")
    assert pol.mux.honor_ambient_psmux_data_dir is True


def test_mux_backend_rejects_junk():
    with pytest.raises(policy.PolicyError, match="mux.backend"):
        policy.loads('[mux]\nbackend = "not a name!"\n')


def test_mux_scalar_section_rejected():
    with pytest.raises(policy.PolicyError, match=r"\[mux\] must be a table"):
        policy.loads('mux = "tmux"\n')


def test_template_mux_block_parses_to_defaults():
    pol = policy.loads(policy.POLICY_TEMPLATE)
    assert pol.mux.backend == ""  # the anchor line ships commented out


def test_write_mux_backend_uncomments_template_anchor(tmp_path):
    p = tmp_path / "policy.toml"
    policy.write_mux_backend(p, "psmux", confine_root=tmp_path)
    text = p.read_text(encoding="utf-8")
    assert 'backend = "psmux"' in text
    assert policy.load(p).mux.backend == "psmux"
    # created from the template: full documentation retained
    assert "[gates]" in text and "[scm]" in text


def test_write_mux_backend_replaces_existing_value(tmp_path):
    p = tmp_path / "policy.toml"
    policy.write_mux_backend(p, "psmux", confine_root=tmp_path)
    before = p.read_text(encoding="utf-8")
    policy.write_mux_backend(p, "tmux", confine_root=tmp_path)
    after = p.read_text(encoding="utf-8")
    assert policy.load(p).mux.backend == "tmux"
    # a targeted line replace: everything but the anchor line is byte-identical
    diff = [(a, b) for a, b in zip(before.splitlines(), after.splitlines(), strict=True) if a != b]
    assert diff == [('backend = "psmux"', 'backend = "tmux"')]


def test_write_mux_backend_clear_recomments(tmp_path):
    p = tmp_path / "policy.toml"
    policy.write_mux_backend(p, "psmux", confine_root=tmp_path)
    policy.write_mux_backend(p, None, confine_root=tmp_path)
    assert policy.load(p).mux.backend == ""
    assert '# backend = "tmux"' in p.read_text(encoding="utf-8")


def test_write_mux_backend_appends_table_to_legacy_file(tmp_path):
    p = tmp_path / "policy.toml"
    legacy = '# my notes\n[gates]\nmode = "none"\n'
    p.write_text(legacy, encoding="utf-8")
    policy.write_mux_backend(p, "psmux", confine_root=tmp_path)
    text = p.read_text(encoding="utf-8")
    assert text.startswith(legacy)  # untouched prefix, table appended at EOF
    pol = policy.load(p)
    assert pol.mux.backend == "psmux"
    assert pol.gates.mode == "none"


def test_write_mux_backend_reinserts_deleted_key_line(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text("[mux]\n# hand-trimmed file: no key line\n", encoding="utf-8")
    policy.write_mux_backend(p, "tmux", confine_root=tmp_path)
    assert policy.load(p).mux.backend == "tmux"


def test_write_mux_backend_preserves_hand_edits(tmp_path):
    p = tmp_path / "policy.toml"
    hand = '[limits]\nmax_dev_attempts = 7  # keep my comment\n\n[mux]\nbackend = "old"\n'
    p.write_text(hand, encoding="utf-8")
    policy.write_mux_backend(p, "new", confine_root=tmp_path)
    pol = policy.load(p)
    assert pol.mux.backend == "new"
    assert pol.limits.max_dev_attempts == 7
    assert "# keep my comment" in p.read_text(encoding="utf-8")


def test_write_mux_backend_preserves_trailing_comment_on_anchor_line(tmp_path):
    """A hand-added comment on the backend line itself survives a replace —
    'preserving every other byte' includes the anchor line's own comment."""
    p = tmp_path / "policy.toml"
    p.write_text('[mux]\nbackend = "old"  # pinned per teammate X\n', encoding="utf-8")
    policy.write_mux_backend(p, "new", confine_root=tmp_path)
    text = p.read_text(encoding="utf-8")
    assert 'backend = "new"  # pinned per teammate X\n' in text
    assert policy.load(p).mux.backend == "new"


def test_write_mux_backend_clear_preserves_trailing_comment(tmp_path):
    """Clearing re-comments the line but keeps the hand-added trailing comment."""
    p = tmp_path / "policy.toml"
    p.write_text('[mux]\nbackend = "old"  # pinned per teammate X\n', encoding="utf-8")
    policy.write_mux_backend(p, None, confine_root=tmp_path)
    text = p.read_text(encoding="utf-8")
    assert '# backend = "tmux"  # pinned per teammate X\n' in text
    assert policy.load(p).mux.backend == ""


def test_write_mux_backend_preserves_crlf_line_ending(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_bytes(b'[mux]\r\nbackend = "old"\r\n')
    policy.write_mux_backend(p, "new", confine_root=tmp_path)
    assert b'backend = "new"\r\n' in p.read_bytes()


def test_write_mux_backend_hands_the_helper_bytes(tmp_path, monkeypatch):
    """#363. The CRLF pin above does NOT grade the bytes-vs-text choice on Linux:
    `atomic_write_text` passes `newline=None`, whose translation is a no-op wherever
    `os.linesep == "\\n"`, so swapping the text helper in reddens that row on WINDOWS
    ONLY and CI's Linux leg would call the swap green.

    This grades it platform-independently by inspecting the payload the helper is
    handed, upstream of any newline translation: bytes, carrying CRLF verbatim. The
    binding is WRAPPED rather than replaced so the real write still happens and the
    surrounding round-trip behaviour is unchanged.

    Ablation: swap `atomic_write_bytes_confined` for `atomic_write_text_confined` in
    `write_mux_backend` (dropping the `.encode`) and this reddens on every platform,
    on the `isinstance(..., bytes)` row. The exact-length assertion also pins
    "exactly one write", so a retry loop cannot creep in unnoticed."""
    seen: list[bytes] = []
    real = policy.atomic_write_bytes_confined

    def record(path, data, *, confine_root, require_writable_target=False):
        seen.append(data)
        real(path, data, confine_root=confine_root, require_writable_target=require_writable_target)

    monkeypatch.setattr(policy, "atomic_write_bytes_confined", record)
    p = tmp_path / "policy.toml"
    p.write_bytes(b'[mux]\r\nbackend = "old"\r\n')

    policy.write_mux_backend(p, "new", confine_root=tmp_path)

    assert len(seen) == 1
    assert isinstance(seen[0], bytes)
    assert b'backend = "new"\r\n' in seen[0]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_write_mux_backend_replaces_a_planted_symlink(tmp_path):
    """#363. The one row that grades this SITE's choice of a writer that replaces
    the NAME rather than the helper's implementation of it — everything else about
    no-follow is pinned in test_platform_util.py, where the helper is called
    directly. The site no longer spells that choice as `follow_symlinks=False`:
    since #593 it calls `atomic_write_bytes_confined`, which is no-follow by
    construction — the anchored arm publishes with a dir_fd-relative `os.replace`
    that does not dereference its destination, and the win32 arm passes the
    no-follow itself.

    Behaviour-preserving first: `os.replace` never dereferenced this destination
    either, so a follow-the-link writer here would have CHANGED what the function
    does, not merely relaxed it. It is also the security choice — `runsetup`
    states a driven session can write `.bmad-loop/policy.toml`, so writing
    THROUGH a link planted at that name would hand the session a host-side write
    to any operator-writable path.

    Ablation: swap `write_mux_backend`'s writer for `atomic_write_bytes(path, ...)`
    at its follow-the-link default and this reddens on the link surviving and the
    planted target rewritten (the confined-parent and binding-pin rows redden with
    it — the swap removes the call they patch and the guard they raise on). This
    is still the one row that reddens on the LINK: no other consumer test plants a
    symlink at the paths these five sites write."""
    real = tmp_path / "someone-elses-file"
    real.write_bytes(b'[mux]\nbackend = "old"\n')
    link = tmp_path / "policy.toml"
    link.symlink_to(real)

    policy.write_mux_backend(link, "new", confine_root=tmp_path)

    assert not link.is_symlink()  # the NAME was replaced
    assert policy.load(link).mux.backend == "new"
    assert real.read_bytes() == b'[mux]\nbackend = "old"\n'  # not written through


def test_write_mux_backend_write_failure_raises_and_keeps_the_file(tmp_path, monkeypatch):
    """#363. The hand-rolled temp this replaced was the fixed name
    `.bmad-loop/policy.toml.tmp`, which nothing gitignores — the init line is the
    anchored literal `.bmad-loop/policy.toml`, which does not cover a `.tmp` suffix —
    so a failed replace stranded an untracked file that held `worktree_clean` False.
    The helper removes its own temp on any raise, and the raise still propagates.

    Patched at policy's OWN binding: the helper writes through an `mkstemp` fd via
    `os.fdopen`, so a `Path.write_bytes` patch never fires and passes vacuously.

    Ablation A5: revert `write_mux_backend` to `tmp.write_bytes(...)` +
    `atomic_replace` and this reddens together with the bytes pin above — both as
    an AttributeError from `monkeypatch.setattr`, since the
    `atomic_write_bytes_confined` binding they share disappears with the revert. The
    pre-existing CRLF row stays green, which is the point of the bytes pin: CRLF
    alone does not grade this."""
    p = tmp_path / "policy.toml"
    p.write_bytes(b'[mux]\nbackend = "old"\n')
    before = p.read_bytes()

    def boom(path, data, *, confine_root, require_writable_target=False):
        raise OSError("disk full")

    monkeypatch.setattr(policy, "atomic_write_bytes_confined", boom)
    with pytest.raises(OSError, match="disk full"):
        policy.write_mux_backend(p, "new", confine_root=tmp_path)

    assert p.read_bytes() == before
    assert b'backend = "new"' not in p.read_bytes()  # the mutation that must not land


def test_write_mux_backend_rejects_bad_name(tmp_path):
    p = tmp_path / "policy.toml"
    with pytest.raises(policy.PolicyError, match="mux.backend"):
        policy.write_mux_backend(p, "bad name!", confine_root=tmp_path)
    assert not p.exists()  # rejected before any write


def test_write_mux_backend_refuses_broken_file(tmp_path):
    p = tmp_path / "policy.toml"
    p.write_text("[gates\nmode = ", encoding="utf-8")
    with pytest.raises(policy.PolicyError):
        policy.write_mux_backend(p, "tmux", confine_root=tmp_path)
    assert p.read_text(encoding="utf-8") == "[gates\nmode = "  # never half-writes


# ------------------------------------- the confined policy write (#593, #597)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_write_mux_backend_refuses_a_symlinked_policy_parent(tmp_path):
    """The escape #593 names, at this site. `follow_symlinks=False` refused a link
    planted at `policy.toml` itself and nothing above it, so a link at `.bmad-loop/`
    left every directory component resolved by NAME: `mkstemp(dir=...)` and
    `os.replace`'s destination both walked it, and the temp and the published
    policy.toml landed wherever the link pointed. `write_mux_backend`'s own
    `mkdir(parents=True, exist_ok=True)` ACCEPTS a symlink-to-a-directory, so the
    planted parent survives the setup step rather than being replaced by it.

    That matters here because `runsetup` states a driven session can write
    `.bmad-loop/policy.toml` — so the redirect is a session's choice, and honouring
    it turns `bmad-loop mux set` into a host-side write to any operator-writable
    path outside the project.

    The second assertion is the load-bearing one: raising is worth nothing if the
    bytes already landed outside the project.

    Ablation: revert the call to
    `atomic_write_bytes(path, result.encode("utf-8"), follow_symlinks=False)` and
    this fails `DID NOT RAISE`, with a full policy.toml sitting in `outside/`."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / ".bmad-loop").symlink_to(outside, target_is_directory=True)
    p = tmp_path / ".bmad-loop" / "policy.toml"

    with pytest.raises(platform_util.UnconfinedWriteError):
        policy.write_mux_backend(p, "psmux", confine_root=tmp_path)

    assert list(outside.iterdir()) == []  # nothing escaped the project


def test_write_mux_backend_creates_a_real_policy_parent(tmp_path):
    """The positive control for the refusal above, in the same `.bmad-loop/`
    shape. Without it that test passes for a `write_mux_backend` wired to refuse
    every write, which is one of the reasons a file could be absent from
    `outside/` — and for one that refuses whenever the parent does not exist yet,
    which is `bmad-loop mux set` on a project that has never been configured.

    The parent is deliberately NOT pre-created: the confined helper requires an
    existing parent, so this also grades the site's own `mkdir` running first."""
    p = tmp_path / ".bmad-loop" / "policy.toml"

    policy.write_mux_backend(p, "psmux", confine_root=tmp_path)

    assert p.parent.is_dir() and not p.parent.is_symlink()  # a real dir, freshly made
    assert policy.load(p).mux.backend == "psmux"


def test_write_mux_backend_refuses_a_read_only_policy_file(tmp_path):
    """#597 at this site. policy.toml is the operator's own orchestration config,
    hand-edited and sometimes deliberately chmod'ed read-only; a bare
    `Path.write_bytes` refused that write as a side effect of opening the file.
    Going atomic dropped the refusal silently — a temp-and-replace never opens the
    target, and `os.replace` needs write permission on the DIRECTORY, so 0444 was
    routed around and the file came back rewritten and still reading 0444.

    The mode is restored in a `finally` because Windows rmtree refuses a READONLY
    file at cleanup; 0444 sets that attribute there too, which is why this row has
    no `skipif` — `O_WRONLY` is denied on both platforms.

    Ablation: drop `require_writable_target=True` from the `write_mux_backend`
    call and this fails `DID NOT RAISE`, with `backend = "new"` on disk."""
    p = tmp_path / "policy.toml"
    before = b'[mux]\nbackend = "old"\n'
    p.write_bytes(before)
    p.chmod(0o444)
    try:
        with pytest.raises(PermissionError):
            policy.write_mux_backend(p, "new", confine_root=tmp_path)
    finally:
        p.chmod(0o644)

    assert p.read_bytes() == before  # the rewrite never landed
    assert list(tmp_path.glob("*.tmp")) == []  # and a refusal stages nothing
