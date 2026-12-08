"""Diagnostic-dump tests — the load-bearing one is the canary no-leak check.

A synthetic run dir is seeded with labelled secrets/PII/code in every sink the
dump could possibly read; the rendered report (markdown + JSON) must contain
none of them, while still preserving the diagnostic *structure*.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import sys
import types
import typing
from collections.abc import Mapping
from pathlib import Path

import pytest

from bmad_loop import diagnostics, sanitize
from bmad_loop.journal import UNREADABLE_LINE_KIND, Journal, load_state, save_state
from bmad_loop.model import Phase, RunState, SessionRecord, StoryTask, TokenUsage
from bmad_loop.policy import Policy

# Labelled canaries planted across the run dir. NONE may appear in the dump.
EMAIL = "victim.canary@example.com"
STORY_KEY = "1.2-AcmeQuantumBillingEngine"
PROPRIETARY = "AcmeQuantumBillingEngine"
BRANCH = "feature/AcmeSecret"
# A branch name with NO separator, for the one row that grades branch-field ROUTING.
# `BRANCH` cannot: `scrub_json`'s `_IDENTIFIER_RE` forbids `/`, so a slashed name is
# collapsed to `<redacted:str>` by the fallback and a canary sweep over it stays green
# with the routing entry deleted — the same false green `repo` has, documented on
# `test_rearm_journal_fields_are_routed`. Bare `main`/`develop`-style names are the
# common case anyway, and they are exactly the ones the fallback waves through verbatim.
REARM_BRANCH = "AcmeSecretRelease"
SECRET_GH = "ghp_CANARYxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx01"
SECRET_OPENAI = "sk-CANARYxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx99"
SECRET_AWS = "AKIACANARY0123456789"
HOME_PATH = "/home/canaryuser/secret/proj"
CODE = "def steal_creds(token): return token"
SHA = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0"
# Deliberately does NOT embed STORY_KEY: `checkpoint-pause` journals
# `task.spec_file`, which `StoryTask._serialized_spec_file` persists
# worktree-relative — a bare basename for a spec at the worktree root — and a
# spec is free to be named after the feature rather than the story. Such a name
# is identifier-shaped, so the scrub_json fallback emits it verbatim, and the
# egress backstop cannot repair what was never aliased — only per-field routing
# can. A name like `1.2-Acme….md` would be rescued by the story key inside it
# and would prove nothing.
SPEC_NAME = "AcmeVaultRotation.md"
# The same spec as the reconcile kinds journal it: absolute, under the home path.
SPEC_ABS = f"{HOME_PATH}/docs/stories/{SPEC_NAME}"

CANARIES = [
    EMAIL,
    PROPRIETARY,
    "AcmeSecret",
    SECRET_GH,
    SECRET_OPENAI,
    SECRET_AWS,
    HOME_PATH,
    "/home/",
    CODE,
    "steal_creds",
    "CANARY_REASON",
    "CANARY_PROMPT",
    "CANARY_ESCALATION",
    "CANARY_LOG",
    "CANARY_TASKPROMPT",
    "CANARY_RESULT",
    "CANARY_FEEDBACK",
    "CANARY_PATCH",
    "cHJpdmF0ZSBhcnRpZmFjdCBieXRlcw==",
    SHA,
    "AcmeVaultRotation",
]


def _seed_run(
    root,
    run_id="20260627-120000-aaaa",
    *,
    extra_journal=None,
    sweeps_triggered=(),
    sweeps_refused=None,
    repo_root="",
):
    """Build a run dir loaded with canaries in every readable sink.

    ``sweeps_triggered`` seeds a routing gap the MARKDOWN report can reach: the
    collector passes identifier-shaped entries through verbatim, and the report
    renders them inline. (``extra_journal`` seeds a gap only the JSON document
    reaches — markdown renders journal aggregates, never per-entry fields.)

    ``sweeps_refused`` is the #501 sibling and reaches both renders the same way,
    except that it is a mapping — so a seed can aim a canary at the key half, the
    value half, or both independently.
    """
    run_dir = root / ".bmad-loop" / "runs" / run_id

    task = StoryTask(
        story_key=STORY_KEY,
        epic=1,
        phase=Phase.ESCALATED,
        attempt=2,
        review_cycle=1,
        branch=BRANCH,
        baseline_commit=SHA,
        commit_sha=SHA,
        defer_reason="CANARY_REASON proprietary detail",
        spec_file=f"{HOME_PATH}/{STORY_KEY}.md",
        baseline_untracked=["AcmeSecret.py", "src/secret/thing.py"],
        worktree_path=f"{HOME_PATH}/worktrees/{BRANCH}",
        dw_ids=["DW-1", "DW-2"],
        artifact_destination=HOME_PATH,
        artifact_baseline={"AcmeSecret.py": SHA},
        artifact_source_digests={"AcmeSecret.py": SHA},
        artifact_acceptance_identity="review:1",
        artifact_payload={"AcmeSecret.py": "cHJpdmF0ZSBhcnRpZmFjdCBieXRlcw=="},
    )
    task.record_session(
        SessionRecord(
            task_id=STORY_KEY,
            role="dev",
            status="completed",
            session_id="01234567-89ab-cdef-0123-456789abcdef",
            transcript_path=f"{HOME_PATH}/.claude/x.jsonl",
            usage=TokenUsage(input_tokens=100, output_tokens=50, cache_read_tokens=10),
        )
    )
    task.record_session(SessionRecord(task_id=STORY_KEY, role="review", status="stalled"))

    state = RunState(
        run_id=run_id,
        project=f"{HOME_PATH}",
        repo_root=repo_root,
        started_at="2026-06-27T12:00:00",
        run_type="story",
        target_branch=BRANCH,
        current_epic=1,
        paused_reason="CANARY_REASON proprietary detail",
        paused_stage="escalation",
        paused_story_key=STORY_KEY,
        policy_snapshot={
            "limits": {"artifact_file_max_mb": 5, "artifact_payload_max_mb": 10},
            "adapter": {
                "name": "claude",
                "model": "claude-opus-4-8",
                "extra_args": ["--api-key", SECRET_OPENAI],
                "env": {"OPENAI_API_KEY": SECRET_OPENAI},
            },
            "scm": {"commit_message_template": "Implements {story_key} for AcmeCorp"},
            "plugins": {
                "enabled": ["unity"],
                "settings": {"unity": {"token": SECRET_GH, "unity_path": HOME_PATH}},
            },
        },
        plugin_shared={"unity": {"creds": SECRET_AWS}},
        tasks={STORY_KEY: task},
        sweeps_triggered=list(sweeps_triggered),
        sweeps_refused=dict(sweeps_refused or {}),
    )
    save_state(run_dir, state)

    j = Journal(run_dir)
    j.set_active_log(STORY_KEY)
    j.append("run-start", run_type="story")
    j.append("session-start", story_key=STORY_KEY, role="dev", prompt="CANARY_PROMPT secret code")
    j.append(
        "story-escalated",
        story_key=STORY_KEY,
        reason=f"CANARY_ESCALATION contact {EMAIL}",
    )
    j.append("story-done", story_key=STORY_KEY, commit=SHA)
    j.append("sprint-status-unknown-keys", keys=[STORY_KEY, "9.9-OtherSecret"])
    j.append("checkpoint-pause", story_key=STORY_KEY, checkpoint="plan", spec=SPEC_NAME)
    # The SAME spec, in the other shape a producer emits: engine.py's reconcile
    # and marker-repair kinds journal `str(spec_path)`, which
    # `verify.resolve_spec_path` returns absolute, while `checkpoint-pause` above
    # journals `task.spec_file` — persisted worktree-relative, so a bare basename
    # for a root-level spec. Seeded here rather than in one test so the canary
    # sweep covers the path shape too.
    j.append("spec-status-reconciled", story_key=STORY_KEY, spec=SPEC_ABS)
    for kind, fields in extra_journal or []:
        j.append(kind, **fields)

    # Danger files: contents must never reach the dump.
    logs = run_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / f"{STORY_KEY}.log").write_text(f"CANARY_LOG {CODE}\n{EMAIL}\n")
    tasks = run_dir / "tasks" / STORY_KEY
    tasks.mkdir(parents=True, exist_ok=True)
    (tasks / "prompt.txt").write_text("CANARY_TASKPROMPT confidential spec")
    (tasks / "result.json").write_text(json.dumps({"notes": "CANARY_RESULT", "secret": SECRET_GH}))
    feedback = run_dir / "feedback"
    feedback.mkdir(parents=True, exist_ok=True)
    (feedback / f"{STORY_KEY}-1.md").write_text("CANARY_FEEDBACK review prose about the code")
    failed = run_dir / "failed" / STORY_KEY
    failed.mkdir(parents=True, exist_ok=True)
    (failed / "changes.patch").write_text(f"CANARY_PATCH\n+{CODE}\n")
    return run_dir


# a plain relative project for tests that are about run payloads, not the #332
# verdict — any non-WSL path yields the same checked `False`
ANY_PROJECT = Path("p")


def _render_all(run_dirs):
    pseudo = sanitize.Pseudonymizer()
    diag = diagnostics.collect(run_dirs, pseudo=pseudo, project=ANY_PROJECT)
    md = diagnostics.render_markdown(diag, pseudo=pseudo)
    js = diagnostics.render_json(diag, pseudo=pseudo)
    return diag, pseudo, md + "\n" + js


# ----------------------------------------------------------- the no-leak test


def test_no_canary_leaks_anywhere(project):
    run_dir = _seed_run(project.project)
    _diag, _pseudo, combined = _render_all([run_dir])
    for canary in CANARIES:
        assert canary not in combined, f"LEAK: {canary!r} appeared in the dump"


def test_known_safe_values_survive(project):
    """The scrubber isn't trivially passing by redacting everything."""
    run_dir = _seed_run(project.project)
    _diag, _pseudo, combined = _render_all([run_dir])
    assert "claude-opus-4-8" in combined  # model id is safe
    assert "20260627-120000-aaaa" in combined  # run id is opaque/safe
    assert "escalated" in combined  # phase enum survives
    assert "input_tokens" in combined  # token count keys survive
    assert '"artifact_file_max_mb": 5' in combined
    assert '"artifact_payload_max_mb": 10' in combined


def test_artifact_size_refusal_keeps_counts_but_drops_path_and_error():
    """Capacity diagnostics retain the closed cause and measured bounds only."""
    secret_path = "/home/canaryuser/AcmeSecret/report.bin"
    scrubbed = diagnostics._scrub_entry(
        {
            "kind": "artifact-publication-refused",
            "story_key": STORY_KEY,
            "error": f"artifact too large: {secret_path}",
            "publication_cause": "file-limit",
            "measured_bytes": 5_242_881,
            "limit_bytes": 5_242_880,
            "measurement_is_lower_bound": True,
        },
        sanitize.Pseudonymizer(salt=b"fixed"),
        {},
        None,
    )

    assert scrubbed["publication_cause"] == "file-limit"
    assert scrubbed["measured_bytes"] == 5_242_881
    assert scrubbed["limit_bytes"] == 5_242_880
    assert scrubbed["measurement_is_lower_bound"] is True
    assert scrubbed["error_present"] is True
    assert secret_path not in json.dumps(scrubbed)


def test_plugin_note_keeps_its_code_and_drops_the_detail():
    """A `plugin-note` keeps the plugin's token `code` and `stage`; its free-text
    `detail` (a report path, a config error) is dropped to a presence marker."""
    secret_path = "/home/canaryuser/AcmeSecret/_bmad/config.toml"
    scrubbed = diagnostics._scrub_entry(
        {
            "kind": "plugin-note",
            "plugin": "tea",
            "stage": "pre_commit",
            "code": "tea.config.unreadable",
            "detail": f"cannot parse {secret_path}",
        },
        sanitize.Pseudonymizer(salt=b"fixed"),
        {},
        None,
    )

    assert scrubbed["code"] == "tea.config.unreadable"
    assert scrubbed["stage"] == "pre_commit"
    assert scrubbed["detail_present"] is True
    assert secret_path not in json.dumps(scrubbed)


def test_ticket_pick_journals_keep_tokens_but_drop_free_text():
    """The tickets pick's records keep the closed tokens (cause, stage, skip,
    phase, status), alias the ticket ref (it can be a plan's file name), and drop
    the halt's free-text detail — it can quote a plan's `blocked_reason` or a
    tickets.py error naming a path."""
    secret_path = "/home/canaryuser/AcmeSecret/plan.md"
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    halt = diagnostics._scrub_entry(
        {
            "kind": "ticket-pick-halt",
            "ref": "1.2",
            "cause": "tree-fault",
            "stage": "ticket-tree",
            "detail": f"tickets.py crashed: {secret_path}",
        },
        pseudo,
        {},
        None,
    )
    skipped = diagnostics._scrub_entry(
        {"kind": "ticket-skipped", "ref": "1.1", "skip": "touched", "phase": "deferred"},
        pseudo,
        {},
        None,
    )
    foreign = diagnostics._scrub_entry(
        {"kind": "ticket-foreign-active", "ref": "2.1", "status": "built"},
        pseudo,
        {},
        None,
    )

    assert (halt["cause"], halt["stage"]) == ("tree-fault", "ticket-tree")
    assert all(e["ref"].startswith("ticket-") for e in (halt, skipped, foreign))
    assert halt["detail_present"] is True
    assert secret_path not in json.dumps(halt)
    assert (skipped["skip"], skipped["phase"]) == ("touched", "deferred")
    assert foreign["status"] == "built"


def test_ticket_epic_retro_journals_alias_the_epic_slug():
    """Tickets mode's epic-boundary rows carry the epic slug in `epic_ref`, which
    names the customer's epic: it is aliased in its own `epic` namespace (one
    alias across the retro and its closure), while `epic` 0 and the closed
    verdict token stay readable."""
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    finished = diagnostics._scrub_entry(
        {
            "kind": "retro-auto-finished",
            "epic": 0,
            "epic_ref": "epic-acme-vault",
            "docs": ["epic-acme-vault-retrospective.md"],
            "verdict": "rejected",
        },
        pseudo,
        {},
        None,
    )
    closure = diagnostics._scrub_entry(
        {"kind": "ticket-epic-closure", "epic_ref": "epic-acme-vault", "verdict": "rejected"},
        pseudo,
        {},
        None,
    )

    assert "acme" not in json.dumps([finished, closure])
    assert finished["epic_ref"] == closure["epic_ref"]
    assert str(finished["epic_ref"]).startswith("epic-")
    assert (finished["epic"], finished["verdict"], closure["verdict"]) == (
        0,
        "rejected",
        "rejected",
    )


def test_ticket_status_write_refusal_keeps_its_closed_tokens():
    """A refused engine status write keeps the site, the plan status it targeted
    and the refusal token — all closed vocabularies — so a bundle shows which
    writer tickets mode turned away."""
    refused = diagnostics._scrub_entry(
        {
            "kind": "ticket-status-write-refused",
            "story_key": "1.1",
            "site": "salvage",
            "target": "built",
            "cause": "no-plan-reason",
        },
        sanitize.Pseudonymizer(salt=b"fixed"),
        {},
        None,
    )

    assert (refused["site"], refused["target"], refused["cause"]) == (
        "salvage",
        "built",
        "no-plan-reason",
    )


def test_artifact_size_refusal_rejects_malformed_safe_fields():
    scrubbed = diagnostics._scrub_entry(
        {
            "kind": "artifact-publication-refused",
            "publication_cause": "AcmeSecret",
            "measured_bytes": "AcmeSecret",
            "limit_bytes": {"secret": "AcmeSecret"},
            "measurement_is_lower_bound": "AcmeSecret",
        },
        sanitize.Pseudonymizer(salt=b"fixed"),
        {},
        None,
    )

    assert scrubbed == {
        "kind": "artifact-publication-refused",
        "publication_cause": None,
        "measured_bytes": None,
        "limit_bytes": None,
        "measurement_is_lower_bound": None,
    }
    assert "AcmeSecret" not in json.dumps(scrubbed)


def test_sweeps_refused_redacts_both_halves(project):
    """#501: `sweeps_refused` is a mapping, so it has two redaction surfaces.

    The value is a closed `SWEEP_REFUSED_*` slug wherever the orchestrator wrote
    it — but neither half is re-validated on load, and the key is a trigger string
    off state.json, the same untrusted footing as `sweeps_triggered`. This matters
    more than a usual scrub: a home path reaching `sanitize.guard` is not redacted
    there, it RAISES `LeakDetected` and the whole dump is refused. Filtering here
    is what keeps a malformed run diagnosable at all.

    The structure is asserted before rendering on purpose. Under ablation the
    render would raise `LeakDetected` rather than fail an assert, which says "a
    dump was refused" and not which half leaked.

    Ablation, three axes, verified by reading the diff and not just the red:
    drop the key's `looks_like_identifier` branch and ONLY the path-shaped-key
    entry differs (pytest reports the other two as identical); drop the value's
    and only the `run-end` entry does; delete the markdown `sweeps_refused` row
    and only the render asserts at the end fail."""
    run_dir = _seed_run(
        project.project,
        sweeps_refused={HOME_PATH: "dirty", "run-end": HOME_PATH, "epic-1": "not-started"},
    )
    pseudo = sanitize.Pseudonymizer()
    diag = diagnostics.collect([run_dir], pseudo=pseudo, project=ANY_PROJECT)

    (r,) = diag.runs
    assert r.sweeps_refused == {
        "<redacted:str>": "dirty",  # path-shaped KEY
        "run-end": "<redacted:str>",  # path-shaped VALUE
        "epic-1": "not-started",  # the well-formed pair is untouched
    }

    md = diagnostics.render_markdown(diag, pseudo=pseudo)
    js = diagnostics.render_json(diag, pseudo=pseudo)
    assert HOME_PATH not in md + js
    # and the row actually renders — a field collected but never surfaced would
    # satisfy every leak assertion above while shipping nothing.
    assert "**sweeps_refused:**" in md and "`epic-1`: not-started" in md
    assert json.loads(js)["runs"][0]["sweeps_refused"]["epic-1"] == "not-started"


def test_env_names_the_platform_and_the_win32_on_wsl_path_verdict(project, monkeypatch):
    """#332: `platform.system()` says "Windows" for both a native shell and a WSL
    interop launch, so the raw sys.platform token plus the verdict are what explain
    which backend default the run took."""
    from bmad_loop.adapters.multiplexer import get_multiplexer

    # `collect_env` reaches `get_multiplexer()`, an lru_cache(maxsize=1) that selects
    # on `sys.platform`; without these clears the patched window caches the Windows
    # pick for every later test in the worker.
    run_dir = _seed_run(project.project)
    get_multiplexer.cache_clear()
    try:
        monkeypatch.setattr(diagnostics.sys, "platform", "win32")
        pseudo = sanitize.Pseudonymizer()
        unc = Path("\\\\wsl.localhost\\Ubuntu-24.04\\home\\u\\p")
        diag = diagnostics.collect([run_dir], pseudo=pseudo, project=unc)
    finally:
        # pytest undoes the patch on its own, but only at teardown — a raise in
        # `collect` would leave the Windows pick cached past this test without this.
        monkeypatch.undo()
        get_multiplexer.cache_clear()
    assert diag.env.sys_platform == "win32"
    assert diag.env.win32_on_wsl_path is True
    md = diagnostics.render_markdown(diag, pseudo=pseudo)
    # the rendered *value*, not just the label: asserting the label alone passes
    # equally for the "no" verdict, which is the answer this test exists to reject.
    assert "**sys.platform:** win32" in md
    assert "**win32 on WSL distro path:** yes" in md
    # The label must not claim a WSL *shell*: `cd \\wsl.localhost\...` from native
    # PowerShell reaches this same state, and the sibling `host.win32-on-wsl-path`
    # finding is worded to that limit — the two surfaces must make the same claim.
    assert "wsl interop" not in md.lower()
    # the boolean ships; the path it was derived from never does — the redactor
    # leaves the Linux username in a \\wsl.localhost\...\home\<user> path standing.
    assert str(unc) not in md
    # the `--json` document is its own contract: pin the field names and values
    # there too, not only the markdown labels.
    js = diagnostics.render_json(diag, pseudo=pseudo)
    payload = json.loads(js)
    assert payload["env"]["sys_platform"] == "win32"
    assert payload["env"]["win32_on_wsl_path"] is True
    # Assert over the *decoded* values, never the rendered bytes. Two independent
    # reasons a substring scan of `js` cannot carry this guard, both measured:
    #   - `json.dumps` doubles every backslash, so the raw `\\wsl.localhost\...`
    #     spelling never appears in the rendered bytes it is compared against
    #     (the same trap `cli.py` already names at its diagnose egress guard);
    #   - `sanitize`'s absolute-path rules know POSIX `/home/`, `/Users/`, `/root/`
    #     and `C:\Users\` — never a backslash `\home\` under a UNC host — and its
    #     username rule compares the *Windows* account, so `assert_no_leak` returns
    #     `[]` for this shape no matter what leaked.
    # Ablation: adding a raw-path field to `EnvInfo` leaves both of those green and
    # only the check below reddens.
    assert all(str(unc) not in str(v) for v in payload["env"].values())
    assert sanitize.assert_no_leak(js) == []  # general backstop; blind to this shape


@pytest.mark.skipif(
    sys.platform == "win32",
    reason=(
        "pins the POSIX half of the gate by faking sys.platform; the faked branch's\n"
        "imports (fcntl) do not exist on Windows, so the row can only run off win32"
    ),
)
def test_env_win32_on_wsl_path_is_false_off_win32(project, monkeypatch):
    """The *platform* half of the twin gate, pinned. What #332 names is a mismatched
    interpreter, not a path shape: the very distro path a win32 interpreter warns about
    is a perfectly ordinary mount for a Linux one. `runsetup`'s twin already carries
    this row (`test_win32_on_wsl_path_stays_silent_off_the_shape`'s `linux` case);
    without it here, deleting `sys.platform == "win32"` from `collect_env` reddens
    nothing in this file — measured, which is why the row exists."""
    from bmad_loop.adapters.multiplexer import get_multiplexer

    # Same cache dance as the win32 test above, and for the same reason: `collect_env`
    # reaches `get_multiplexer()`, whose lru_cache selects on the patched `sys.platform`.
    get_multiplexer.cache_clear()
    try:
        monkeypatch.setattr(diagnostics.sys, "platform", "linux")
        pseudo = sanitize.Pseudonymizer()
        unc = Path("\\\\wsl.localhost\\Ubuntu-24.04\\home\\u\\p")
        diag = diagnostics.collect([_seed_run(project.project)], pseudo=pseudo, project=unc)
    finally:
        monkeypatch.undo()
        get_multiplexer.cache_clear()
    assert diag.env.sys_platform == "linux"
    assert diag.env.win32_on_wsl_path is False


def test_env_win32_on_wsl_path_is_false_for_a_plain_project(project):
    """Both new fields render for every host, not only the interop one."""
    pseudo = sanitize.Pseudonymizer()
    diag = diagnostics.collect([_seed_run(project.project)], pseudo=pseudo, project=project.project)
    assert diag.env.win32_on_wsl_path is False
    assert diag.env.sys_platform == sys.platform
    assert "**win32 on WSL distro path:** no" in diagnostics.render_markdown(diag, pseudo=pseudo)


def test_pseudonymization_is_stable_and_correlates(project):
    run_dir = _seed_run(project.project)
    diag, _pseudo, combined = _render_all([run_dir])
    (run,) = diag.runs
    alias = run.tasks[0].alias
    assert re.fullmatch(r"s1-[0-9a-f]{12}", alias), alias
    # the same alias appears in the per-task journal event counts (correlation)
    assert alias in run.journal.per_alias_event_counts
    assert alias in combined


def test_spec_name_is_aliased_in_its_own_namespace(project):
    """The spec-carrying journal kinds carry the spec's name, which is the
    customer's feature name. `test_no_canary_leaks_anywhere` already proves it does
    not ship; this pins HOW — a per-field alias in a `spec` namespace of its own,
    so it never renders in the epic-less `story-<hex>` shape a reused "story"
    namespace would give a filename. Nothing else can cover it: the value is not
    in the legend until it is routed, so the egress backstop has no alias to
    substitute.

    The namespace, not just the routing, is what this pins: `fullmatch` on the
    `spec-` prefix is what fails if the field is moved to "story". (Correlation
    across the two shapes a producer emits is a separate contract with its own
    witness below — this test's run seeds both, but neither of its assertions can
    see the difference.)"""
    run_dir = _seed_run(project.project)
    diag, pseudo, combined = _render_all([run_dir])
    alias = next(a for _ns, orig, a in pseudo.entries() if orig == SPEC_NAME)
    assert re.fullmatch(r"spec-[0-9a-f]{12}", alias), alias
    assert alias in combined
    # distinct from the story alias, and not wearing its shape
    assert alias != diag.runs[0].tasks[0].alias


def test_one_spec_gets_one_alias_whichever_shape_it_was_journalled_in(project):
    """A spec journalled as a bare basename by `checkpoint-pause` and as an
    absolute path by the reconcile kinds is ONE spec, and must read as one.

    Aliasing is chosen over dropping precisely so a maintainer can follow one
    identifier across events (`_JOURNAL_ALIAS_FIELDS`' own docstring says so), so
    two aliases for one spec is not cosmetic — it is the feature failing silently
    in a dump that looks correct. The seeded run carries both shapes; the fixture
    can express the failure because `SPEC_ABS` and `SPEC_NAME` are different
    strings that must nonetheless collapse to a single alias.

    The legend assertion is the second half of the same fix and needs its own
    line: normalizing to the basename is also what keeps the user's absolute home
    path out of the `--legend` file. Before `spec` was routed at all, a path-shaped
    value was rejected by `scrub_json` and never entered the map; routing it
    without normalizing would have put it there."""
    run_dir = _seed_run(project.project)
    _diag, pseudo, _combined = _render_all([run_dir])
    aliases = {a for _ns, orig, a in pseudo.entries() if SPEC_NAME in orig}
    assert len(aliases) == 1, pseudo.entries()
    originals = [orig for _ns, orig, _a in pseudo.entries() if SPEC_NAME in orig]
    assert originals == [SPEC_NAME], originals
    assert HOME_PATH not in str(pseudo.legend())


def test_a_windows_spec_path_normalizes_to_the_same_alias():
    """The basename split handles backslashes, on every platform.

    A journal written on Windows is routinely read by `diagnose` on POSIX, where
    `PurePath(r"C:\\Users\\a\\x.md").name` is the WHOLE string — so the split is
    separator-agnostic by hand rather than delegated to pathlib. This test is the
    Windows witness that runs on the POSIX lanes too: it asserts on strings, never
    on the filesystem, so it must NOT be skipped off Windows — which is the only
    reason the divergence is covered at all."""
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    posix = diagnostics._scrub_entry(
        {"kind": "spec-status-reconciled", "spec": f"/home/u/docs/{SPEC_NAME}"}, pseudo, {}, None
    )
    windows = diagnostics._scrub_entry(
        {"kind": "spec-status-reconciled", "spec": f"C:\\Users\\u\\docs\\{SPEC_NAME}"},
        pseudo,
        {},
        None,
    )
    bare = diagnostics._scrub_entry(
        {"kind": "checkpoint-pause", "spec": SPEC_NAME}, pseudo, {}, None
    )
    assert posix["spec"] == windows["spec"] == bare["spec"]
    assert list(pseudo.legend().values()) == [SPEC_NAME]
    # Totality: a value ending in a separator has an empty tail, and `alias()`
    # passes "" through unaliased — the event would lose its only reference to
    # the spec rather than gain one. The `or value` fallback owns this line.
    trailing = diagnostics._scrub_entry(
        {"kind": "spec-status-reconciled", "spec": "docs/"}, pseudo, {}, None
    )
    assert trailing["spec"] != ""
    assert re.fullmatch(r"spec-[0-9a-f]{12}", trailing["spec"])


def test_verify_command_free_text_drops_to_presence_booleans():
    """A `verify-command-result` record ships its correlation half, never its text.

    `_scrub_entry` routes by field NAME, and six of this record's fields are free
    text: `command` is operator-authored shell, `output_tail` is a build's own
    output, `capture_error` is an OSError string carrying a path, `spawn_error` is
    an OSError string carrying the run's code root twice, and the two stream
    pointers embed the story key. Left to the `scrub_json` fallback they fail
    closed only by ACCIDENT of shape — `_IDENTIFIER_RE` forbids `/` and spaces, so
    paths, argv-ish commands and multi-line tails collapse — but a one-word
    command like `make` satisfies it and ships verbatim.

    Ablation: remove the six names from `_JOURNAL_DROP_FIELDS`. `command` comes
    back as the literal `make` (reddening the presence assertion AND the canary
    sweep), while `output_tail` / `capture_error` / `spawn_error` / `stdout_path`
    merely turn into `<redacted:str>` — which is why `make` is the value under
    test and not a path-shaped one: only it separates the drop list from the
    fallback.
    """
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    out = diagnostics._scrub_entry(
        {
            "ts": 1.0,
            "kind": "verify-command-result",
            "story_key": STORY_KEY,
            "attempt": 2,
            "verification_stage": "dev",
            "verification_sequence": 3,
            "command_index": 0,
            "command": "make",
            "returncode": 1,
            "output_tail": CODE,
            "capture_error": f"stdout: [Errno 28] No space left on device: '{HOME_PATH}/x'",
            "spawn_error": (
                f"child not started; cwd was {HOME_PATH}/code; "
                f"NotADirectoryError: [Errno 20] Not a directory: '{HOME_PATH}/code'"
            ),
            "stdout_path": f"verify/verify-{STORY_KEY}-dev-2-3-0.stdout.log",
            "stderr_path": None,
            "stdout_bytes": 12,
            "stdout_truncated": False,
        },
        pseudo,
        {},
        1.0,
    )

    for field in (
        "command",
        "output_tail",
        "capture_error",
        "spawn_error",
        "stdout_path",
        "stderr_path",
    ):
        assert field not in out, f"{field} must never be emitted"
    assert out["command_present"] is True
    assert out["output_tail_present"] is True
    assert out["capture_error_present"] is True
    assert out["spawn_error_present"] is True
    # the pointers keep the one fact they are worth: whether a stream was retained
    # at all — `stream_capture_kb = 0` and a failed write both leave it null.
    assert out["stdout_path_present"] is True
    assert out["stderr_path_present"] is False
    # ... while everything a maintainer correlates on still ships verbatim
    assert (out["verification_stage"], out["verification_sequence"]) == ("dev", 3)
    assert (out["command_index"], out["returncode"], out["attempt"]) == (0, 1, 2)
    assert (out["stdout_bytes"], out["stdout_truncated"]) == (12, False)

    rendered = json.dumps(out)
    for canary in ("make", CODE, HOME_PATH, PROPRIETARY, *CANARIES):
        assert canary not in rendered, f"LEAK: {canary!r}"


@pytest.mark.parametrize("located", [True, False])
def test_rearm_records_leak_neither_the_code_root_nor_a_spec_name(located):
    """The two records `runs.rearm_escalation` added must be routed by FIELD NAME,
    not left to the `scrub_json` fallback (#640, #716).

    `repo` is an absolute host path naming the run's code tree, and the fallback
    fails closed only by accident of shape — `looks_like_identifier` forbids `/`,
    so a POSIX root collapses, but a one-segment root would ship verbatim. It is
    DROPPED rather than aliased: one run has one code root, so it correlates
    nothing, and the `error` field on the same record is already dropped.

    `spec_file` is the customer's feature name (the very hazard
    `_JOURNAL_ALIAS_FIELDS`' `spec` entry exists for) and is ALIASED, so a
    maintainer can still follow one spec across events.

    `overwritten` and `baseline` are both shas on one record, so aliasing one and
    leaving the other would pseudonymize half a comparison — the assertion below
    is that BOTH come back aliased and DIFFERENT from each other.

    Ablation: drop `repo` from `_JOURNAL_DROP_FIELDS` and the PRESENCE assertion
    below reddens — not the canary sweep, which stays green because `scrub_json`
    already collapses an absolute path to `<redacted:str>` (verified by running that
    ablation: `repo` comes back as `'<redacted:str>'`, so the canary never appears).
    That is the whole point of the drop: the fallback happens to redact THIS path
    shape, so only an assertion on the field's absence can grade a routing decision
    taken for a shape the fallback would not catch. Drop `spec_file` or `overwritten`
    from `_JOURNAL_ALIAS_FIELDS` and the alias assertions redden (`spec_file` on the
    canary sweep too). Drop `target_branch` and the branch row reddens on BOTH the alias
    lookup and the canary sweep — that field is identifier-shaped by design, so unlike
    `repo` the fallback does not accidentally rescue it.
    """
    other_sha = "f" * 40
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    advance_failed = diagnostics._scrub_entry(
        {
            "ts": 1.0,
            "kind": "rearm-baseline-advance-failed",
            "story_key": STORY_KEY,
            "repo": HOME_PATH,
            "baseline": SHA,
            "error": f"GitError: git rev-parse HEAD failed in {HOME_PATH}",
        },
        pseudo,
        {},
        1.0,
    )
    restamped = diagnostics._scrub_entry(
        {
            "ts": 2.0,
            "kind": "rearm-baseline-restamped",
            "story_key": STORY_KEY,
            "spec_file": SPEC_ABS,
            "overwritten": other_sha,
            "baseline": SHA,
            "restore": False,
        },
        pseudo,
        {},
        1.0,
    )

    assert "repo" not in advance_failed and advance_failed["repo_present"] is True
    assert "error" not in advance_failed  # the sibling that was already routed
    # aliased, not dropped: the key stays and the VALUE is replaced, which is what
    # keeps the record correlatable across events
    alias = next(a for ns, orig, a in pseudo.entries() if ns == "spec" and orig == SPEC_NAME)
    assert restamped["spec_file"] == alias
    # the absolute spelling reduced to the basename first, so this spec has ONE
    # alias and the home path never entered the legend
    assert [orig for ns, orig, _a in pseudo.entries() if ns == "spec"] == [SPEC_NAME]
    # both shas aliased, and distinguishable from each other
    assert restamped["overwritten"] != other_sha and restamped["baseline"] != SHA
    assert restamped["overwritten"] != restamped["baseline"]
    assert restamped["restore"] is False  # a plain flag still ships

    # The OTHER four kinds the re-arm family journals `spec_file` on, plus the TWO
    # producers of the same pair of fields from OUTSIDE that family. Routing is
    # by field NAME, so these ride the same `_JOURNAL_ALIAS_FIELDS` entry as
    # `rearm-baseline-restamped` and are correct today for free — which is exactly why
    # they belong in the sweep: the canary is what catches a field added to one of
    # these kinds later, and a sweep that covers two of six grades the routing of a
    # record shape nobody re-checks.
    #
    # `rearm-aborted` is the fifth of the re-arm kinds and the one written by a
    # DIFFERENT function (`runs._rollback_rearm`, from the transaction guard's error
    # path) rather than by `rearm_escalation` itself — the divergence that made the routing entry's own
    # producer note undercount. It carries two fields the others do not: `error`, which
    # the free-text drop set reaches, and `rollback`, a literal enum string that is
    # declared benign rather than routed and must therefore still ship VERBATIM.
    siblings = [
        diagnostics._scrub_entry(
            {"ts": 3.0, "kind": kind, "story_key": STORY_KEY, "spec_file": SPEC_ABS, **extra},
            pseudo,
            {},
            1.0,
        )
        for kind, extra in (
            ("rearm-spec-write-unreachable", {"target_branch": REARM_BRANCH}),
            ("rearm-spec-flip-skipped", {"status": "ready-for-dev"}),
            ("rearm-baseline-restamp-skipped", {"baseline": SHA}),
            (
                "rearm-aborted",
                {"error": f"OSError: cannot write {HOME_PATH}/spec.md", "rollback": "restored"},
            ),
            # Not a re-arm record at all, and in the sweep for exactly that reason:
            # `worktree_flow._warn_accepted_spec_superseded` writes the same two
            # hazardous fields from a DIFFERENT module, mid-run, on the approval path
            # rather than the escalation one. Routing is by field NAME, so it is
            # correct today for free — and a sweep that grades only the family it was
            # written for is how the next producer of these names gets missed.
            (
                "accepted-spec-write-unreachable",
                {"target_branch": REARM_BRANCH, "compared": True},
            ),
            # The second non-re-arm producer of the same two hazardous fields, from
            # the same module and for the mirror-image loss: DW-101 says the mount
            # delivered the WRONG bytes, DW-104/DW-115 say delivery cannot be proven
            # at all. Its own discriminator is `located`, a bare boolean for
            # `compared`'s reason, and it is here because the layer that READS this
            # record is the scrubber — a kind whose routing nobody grades is how the
            # next leak ships.
            (
                "accepted-spec-delivery-unreachable",
                {"target_branch": REARM_BRANCH, "located": located},
            ),
        )
    ]
    # every one of them aliases to the SAME alias as the restamped record above: one
    # spec, one alias, however many kinds carry it — six graded here plus
    # `rearm-baseline-restamped` above, the seven producers of this field today
    assert [s["spec_file"] for s in siblings] == [alias] * 6
    # the abort record's own two fields: the free-text one is dropped (it quotes a host
    # path back), the enum one is deliberately NOT aliased — both surfaces read the
    # record for `rollback`, so pseudonymizing it would destroy the field's whole point
    assert "error" not in siblings[3] and siblings[3]["error_present"] is True
    assert siblings[3]["rollback"] == "restored"
    assert [orig for ns, orig, _a in pseudo.entries() if ns == "spec"] == [SPEC_NAME]

    # `rearm-spec-write-unreachable` names the branch the re-drive cuts its replacement
    # worktree from, so the operator is told WHERE to commit. It is journalled as
    # `target_branch` rather than a fresh spelling for exactly this reason: routing is
    # by field NAME, and that name is already in `_JOURNAL_ALIAS_FIELDS` under the
    # `branch` namespace. Graded on a SEPARATOR-FREE name (see `REARM_BRANCH`) because
    # a slashed one dies at `scrub_json` and would pass with the routing deleted.
    #
    # In a real run `ensure_target_branch` journals the same string as `branch` first,
    # so an unrouted spelling would be caught by the egress backstop and disclosed as a
    # `backstop_repairs` gap — but a truncated journal missing that event has nothing to
    # repair from, and the branch would ship verbatim in a shareable bundle.
    branch_alias = next(
        a for ns, orig, a in pseudo.entries() if ns == "branch" and orig == REARM_BRANCH
    )
    assert siblings[0]["target_branch"] == branch_alias != REARM_BRANCH
    # The approval-path record says the same thing to the same operator — commit the
    # corrected spec on THIS branch — so it is graded on the same routing, and its
    # own `compared` discriminator must survive VERBATIM: a bare boolean declared
    # benign, not aliased and not dropped, or the record stops telling a maintainer
    # whether the comparison ran at all. Selected by KIND rather than by index: a row
    # inserted above it would otherwise re-point the assertion at another record and
    # grade nothing, silently.
    superseded = next(s for s in siblings if s["kind"] == "accepted-spec-write-unreachable")
    assert superseded["target_branch"] == branch_alias != REARM_BRANCH
    assert superseded["compared"] is True
    # The delivery record says the same thing to the same operator about the same two
    # fields, so it is graded on the same routing — and its own `located`
    # discriminator must survive VERBATIM for `compared`'s reason: aliased or dropped,
    # the record stops saying WHICH silence it is ending (a containment refusal whose
    # rel is known, or a swallowed filesystem fault where it is not). Selected by KIND
    # rather than by index for the reason stated above.
    unreachable = next(s for s in siblings if s["kind"] == "accepted-spec-delivery-unreachable")
    assert unreachable["target_branch"] == branch_alias != REARM_BRANCH
    assert unreachable["located"] is located

    rendered = json.dumps([advance_failed, restamped, *siblings])
    for canary in (SHA, other_sha, SPEC_NAME, PROPRIETARY, HOME_PATH, REARM_BRANCH, *CANARIES):
        assert canary not in rendered, f"LEAK: {canary!r}"


def test_the_owed_code_root_discharge_row_keeps_both_of_its_booleans():
    """`rearm-code-root-restamped` is the record whose ONLY surviving field is a
    boolean: `repo` is in `_JOURNAL_DROP_FIELDS`, so a dump keeps a presence flag and
    the tree the row names never reaches it. That made the discharge shape — call one
    re-points the root and its append raises, the retry settles the record having moved
    nothing — read as "nothing moved" in a dump, because `code_root_changed` is about
    THIS call and correctly says `false` there (DW-128).

    `discharged_owed_move` is the second boolean that closes it, and it must survive
    VERBATIM for `compared`'s and `located`'s reason above: aliased or dropped, the row
    stops saying the one thing it was added to say. Graded here rather than only at the
    producer because the scrubber is the layer that can take it away — this kind has no
    `_JOURNAL_KIND_SCHEMAS` entry, so both booleans reach `scrub_json` and ship as
    themselves.

    Ablation: give the kind a declared schema that names neither boolean and this
    reddens while `tests/test_runs.py` stays green. Note WHICH way it reddens — the
    fail-closed arm collapses every unnamed field, so BOTH booleans become `_present`
    keys and the first tuple assertion dies on `KeyError: 'code_root_changed'`, not on
    anything spelled `discharged_owed_move_present`. `repo_present` above survives that
    ablation either way, since `_JOURNAL_DROP_FIELDS` reaches `repo` before the
    declared-schema arm does.

    Both shapes, because a field graded on one value grades nothing: the discharge row
    inverts the pair, and the ordinary move row is the control that keeps the assertion
    from passing on a hardcoded constant.
    """
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    discharge = diagnostics._scrub_entry(
        {
            "ts": 2.0,
            "kind": "rearm-code-root-restamped",
            "repo": HOME_PATH,
            "code_root_changed": False,
            "discharged_owed_move": True,
        },
        pseudo,
        {},
        1.0,
    )
    own_move = diagnostics._scrub_entry(
        {
            "ts": 3.0,
            "kind": "rearm-code-root-restamped",
            "repo": HOME_PATH,
            "code_root_changed": True,
            "discharged_owed_move": False,
        },
        pseudo,
        {},
        1.0,
    )

    # the tree is still reduced to a presence flag — the new field buys no path
    assert "repo" not in discharge and discharge["repo_present"] is True
    assert "repo" not in own_move and own_move["repo_present"] is True
    # ...while both booleans ship as themselves, inverted between the two shapes
    assert (discharge["code_root_changed"], discharge["discharged_owed_move"]) == (False, True)
    assert (own_move["code_root_changed"], own_move["discharged_owed_move"]) == (True, False)

    rendered = json.dumps([discharge, own_move])
    for canary in (HOME_PATH, PROPRIETARY, *CANARIES):
        assert canary not in rendered, f"LEAK: {canary!r}"


def test_the_two_commit_probe_records_alias_one_baseline_to_one_name():
    """`old_baseline` is a 40-hex sha on BOTH of `_stale_restore_residue`'s records,
    and routing is by field NAME, so one entry has to cover both kinds (DW-81).

    It was declared benign in `tests/test_portability_guard.py`'s inventory, which is
    the misfiling that inventory's own warning describes — "a name carrying a story
    key, a branch, a sha, a spec filename, a path, or free text belongs in a
    `diagnostics` table instead" — and the second producer is what forced it.

    The two kinds are graded together rather than one standing in for the other,
    because the value's whole use is a comparison an operator makes across them: the
    probe-failure record says "I could not tell you what sits above this sha" and the
    commits record says "these do". Aliasing one spelling and not the other would
    destroy that correlation. That is also why the producer was not respelled to the
    already-routed `baseline` — same sha, two spellings, two aliases in one dump.

    Ablation: drop `"old_baseline"` from `_JOURNAL_ALIAS_FIELDS` and the test dies at
    the `next(...)` alias lookup with `StopIteration`. The canary sweep is not the
    grade: depending on its entropy, the fallback may redact a sha as a secret rather
    than preserving the correlatable alias this table promises.

    `commits` is now routed by kind because it is a list here but an integer count on
    `rollback-manual-required`; this row therefore also sees the residue SHA enter
    the same commit namespace without changing the baseline's alias.
    """
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    probe_failed = diagnostics._scrub_entry(
        {
            "ts": 1.0,
            "kind": "rearm-commits-probe-failed",
            "story_key": STORY_KEY,
            "old_baseline": SHA,
            "error": f"GitError: git rev-list {SHA}..HEAD failed in {HOME_PATH}",
        },
        pseudo,
        {},
        1.0,
    )
    commits = diagnostics._scrub_entry(
        {
            "ts": 2.0,
            "kind": "stale-restore-commits",
            "story_key": STORY_KEY,
            "old_baseline": SHA,
            "commits": ["c" * 40],
        },
        pseudo,
        {},
        1.0,
    )

    alias = next(a for ns, orig, a in pseudo.entries() if ns == "commit" and orig == SHA)
    # aliased, not dropped — the key stays and only the VALUE is replaced
    assert probe_failed["old_baseline"] == commits["old_baseline"] == alias != SHA
    # one legend entry for the shared baseline, not one per record spelling, plus
    # the independently aliased residue commit
    assert {orig for ns, orig, _a in pseudo.entries() if ns == "commit"} == {SHA, "c" * 40}
    # the free-text sibling on the probe record quotes both the sha and a host path
    # back, and is reached by the drop set rather than aliased
    assert "error" not in probe_failed and probe_failed["error_present"] is True

    rendered = json.dumps([probe_failed, commits])
    for canary in (SHA, PROPRIETARY, HOME_PATH, *CANARIES):
        assert canary not in rendered, f"LEAK: {canary!r}"


def test_the_two_migration_reset_refusals_alias_one_snapshot_ref():
    """`snapshot_ref` names the worktree snapshot `sweep._migration_reset` parked
    before refusing its reset (DW-435), on both of that refusal's records. It is a
    ref NAME embedding the story slug and a baseline prefix, so it is aliased in a
    `ref` namespace of its own — one snapshot, one alias across both kinds — rather
    than left to `scrub_json`, which redacts it only because of its `/`.

    Ablation: drop `"snapshot_ref"` from `_JOURNAL_ALIAS_FIELDS` and the test dies at
    the `next(...)` alias lookup with `StopIteration`."""
    ref = f"refs/attempt-preserve-dirty/{PROPRIETARY}-{SHA[:8]}-2"
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    probe_failed = diagnostics._scrub_entry(
        {
            "ts": 1.0,
            "kind": "ledger-snapshot-probe-failed",
            "story_key": STORY_KEY,
            "snapshot_ref": ref,
            "error": f"GitError: git show {ref}:ledger failed in {HOME_PATH}",
        },
        pseudo,
        {},
        1.0,
    )
    diverged = diagnostics._scrub_entry(
        {
            "ts": 2.0,
            "kind": "sweep-migration-restore-diverged",
            "story_key": STORY_KEY,
            "ledger": f"{HOME_PATH}/deferred-work.md",
            "snapshot_ref": ref,
        },
        pseudo,
        {},
        1.0,
    )

    alias = next(a for ns, orig, a in pseudo.entries() if ns == "ref" and orig == ref)
    assert probe_failed["snapshot_ref"] == diverged["snapshot_ref"] == alias != ref
    assert "error" not in probe_failed and probe_failed["error_present"] is True

    rendered = json.dumps([probe_failed, diverged])
    for canary in (ref, SHA[:8], PROPRIETARY, HOME_PATH, *CANARIES):
        assert canary not in rendered, f"LEAK: {canary!r}"


def test_the_park_failure_records_alias_one_head_to_one_name():
    """`head` is the attempt HEAD sha a rollback could not park
    (`attempt-preserve-failed`) or fell through past on a re-drive
    (`attempt-preserve-fallthrough`, DW-481) — the sha a reflog rescue starts from.
    It left the routing guard's benign inventory for the `commit` namespace, so one
    HEAD gets one alias across both kinds; `leg` is a closed token and ships as-is.

    Ablation: drop `"head"` from `_JOURNAL_ALIAS_FIELDS` and the test dies at the
    `next(...)` alias lookup with `StopIteration`."""
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    failed = diagnostics._scrub_entry(
        {"ts": 1.0, "kind": "attempt-preserve-failed", "story_key": STORY_KEY, "head": SHA},
        pseudo,
        {},
        1.0,
    )
    fallthrough = diagnostics._scrub_entry(
        {
            "ts": 2.0,
            "kind": "attempt-preserve-fallthrough",
            "story_key": STORY_KEY,
            "leg": "commits-park",
            "head": SHA,
        },
        pseudo,
        {},
        1.0,
    )

    alias = next(a for ns, orig, a in pseudo.entries() if ns == "commit" and orig == SHA)
    assert failed["head"] == fallthrough["head"] == alias != SHA
    assert fallthrough["leg"] == "commits-park"

    rendered = json.dumps([failed, fallthrough])
    for canary in (SHA, PROPRIETARY, *CANARIES):
        assert canary not in rendered, f"LEAK: {canary!r}"


def test_remaining_journal_shapes_route_by_kind_and_preserve_safe_structure():
    """The overloaded names are handled according to the producer shape, not by
    their generic scalar fallback."""
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    commit_values = [SHA, "0f" * 20]
    commits = diagnostics._scrub_entry(
        {"kind": "stale-restore-commits", "commits": commit_values}, pseudo, {}, None
    )
    files = diagnostics._scrub_entry(
        {
            "kind": "stale-restore-excluded",
            "files": ["AcmePayrollExport.py", "AcmeMergerPlan.md"],
        },
        pseudo,
        {},
        None,
    )
    bare_sentinel = diagnostics._scrub_entry(
        {"kind": "sentinel-cleared", "sentinel": SPEC_NAME}, pseudo, {}, None
    )
    qualified_sentinel = diagnostics._scrub_entry(
        {"kind": "sentinel-cleared", "sentinel": SPEC_ABS}, pseudo, {}, None
    )
    manual_count = diagnostics._scrub_entry(
        {"kind": "rollback-manual-required", "commits": 2}, pseudo, {}, None
    )

    assert commits["commits"] != commit_values
    assert len(commits["commits"]) == 2
    assert all(value.startswith("commit-") for value in commits["commits"])
    expected_commit_aliases = [
        next(
            alias
            for ns, original, alias in pseudo.entries()
            if ns == "commit" and original == value
        )
        for value in commit_values
    ]
    assert commits["commits"] == expected_commit_aliases
    assert len(set(commits["commits"])) == len(commit_values)
    assert files == {"kind": "stale-restore-excluded", "files_count": 2}
    assert bare_sentinel["sentinel"] == qualified_sentinel["sentinel"]
    assert bare_sentinel["sentinel"].startswith("spec-")
    assert manual_count["commits"] == 2

    legend = pseudo.legend()
    assert SPEC_ABS not in legend.values()
    assert "AcmePayrollExport.py" not in legend.values()
    assert "AcmeMergerPlan.md" not in legend.values()


def test_non_string_sentinel_is_safely_pseudonymized():
    """A malformed sentinel still takes the explicit alias route.

    Ablation: remove the `sentinel-cleared` kind route and `scrub_json` preserves
    the identifier-shaped nested value instead of returning one opaque spec alias.
    """
    raw = {"customer_spec": "AcmeVaultRotation"}
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    scrubbed = diagnostics._scrub_entry(
        {"kind": "sentinel-cleared", "sentinel": raw}, pseudo, {}, None
    )

    assert isinstance(scrubbed["sentinel"], str)
    assert scrubbed["sentinel"].startswith("spec-")
    assert raw["customer_spec"] not in json.dumps(scrubbed)
    assert pseudo.entries() == [("spec", str(raw), scrubbed["sentinel"])]


def test_ticket_mark_ref_is_pseudonymized():
    """A ticket key is the plan's title slug and identifier-shaped.

    Ablation: remove the `ticket-mark` kind route and `scrub_json` ships the key
    verbatim.
    """
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    scrubbed = diagnostics._scrub_entry(
        {"kind": "ticket-mark", "ref": "story-acme-vault-rotation", "outcome": "marked"},
        pseudo,
        {},
        None,
    )

    assert scrubbed["ref"].startswith("ticket-")
    assert "acme" not in json.dumps(scrubbed)
    assert pseudo.entries() == [("ticket", "story-acme-vault-rotation", scrubbed["ref"])]


def test_initiative_mark_aliases_slugs_and_drops_the_file_path():
    """`initiative-mark` names two initiative folders and the closed child's file:
    both slugs alias in one `initiative` namespace, the path collapses to presence,
    and the status/outcome tokens stay readable.

    Ablation: drop the kind's `_JOURNAL_KIND_SCHEMAS` row and `file` ships through
    `scrub_json`; drop its alias row and the slugs ship verbatim."""
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    raw = {
        "kind": "initiative-mark",
        "parent": "initiative-acme-platform",
        "slug": "initiative-acme-auth",
        "file": "/home/acme/store/initiative-acme-auth/initiative-acme-auth.md",
        "before": "in-progress",
        "after": "done",
        "outcome": "written",
    }

    scrubbed = diagnostics._scrub_entry(raw, pseudo, {}, None)

    assert scrubbed["parent"].startswith("initiative-") and scrubbed["slug"].startswith(
        "initiative-"
    )
    assert scrubbed["parent"] != scrubbed["slug"]
    assert "file" not in scrubbed and scrubbed["file_present"] is True
    assert (scrubbed["before"], scrubbed["after"], scrubbed["outcome"]) == (
        "in-progress",
        "done",
        "written",
    )
    assert "acme" not in json.dumps(scrubbed)


def test_integration_held_aliases_its_head_as_a_story_key():
    """`integration-held` names the lane head and the built units behind it,
    all story keys: the head aliases in the `story` namespace its `waiting` list
    and a task row's `story_key` use, so a dump can match the blocked head to its
    task events.

    The hold row is scrubbed first, so it mints the aliases the task rows then
    reuse from the cache: the epic prefixes are asserted on the hold row itself,
    with a distinct epic per key, or a route that dropped `epic` would cache an
    unprefixed alias and the equality checks would still pass.

    Ablation: drop the kind's `head_key` alias row and `head_key`, an
    identifier-shaped string, falls to `scrub_json` and ships verbatim: FAILS.
    Ablation: pass `epic=None` on the kind-keylist route and `waiting` loses its
    `s2-` prefix: FAILS."""
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    epics = {"1-1-acme-auth": 1, "1-2-acme-billing": 2}
    held = {
        "kind": "integration-held",
        "head_key": "1-1-acme-auth",
        "head_phase": "dev_verify",
        "waiting": ["1-2-acme-billing"],
    }
    start = {"kind": "story-start", "story_key": "1-1-acme-auth"}
    waiter = {"kind": "story-start", "story_key": "1-2-acme-billing"}

    row, head_task, waiting_task = (
        diagnostics._scrub_entry(r, pseudo, epics, None) for r in (held, start, waiter)
    )

    assert "acme" not in json.dumps(row)
    assert row["head_key"].startswith("s1-")
    assert [w[:3] for w in row["waiting"]] == ["s2-"]
    assert row["head_key"] == head_task["story_key"]
    assert row["waiting"] == [waiting_task["story_key"]]
    assert row["head_phase"] == "dev_verify"


def test_initiative_chain_rows_alias_every_slug_and_keep_their_tokens():
    """The chain's kinds name the parent and child initiatives as scalars and
    as lists: every slug aliases in the one `initiative` namespace (so the parent
    and `initiative-mark`'s `parent` read alike), the pass-over and end tokens and
    the prerequisite statuses and the previous run id stay readable, and `error`
    is dropped.

    Ablation: drop the kinds' alias rows and the scalars ship verbatim; drop their
    keylist rows and the slug lists do."""
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    parent, auth, billing = (
        "initiative-acme-platform",
        "initiative-acme-auth",
        "initiative-acme-billing",
    )
    rows = [
        {
            "kind": "initiative-chain-next",
            "parent": parent,
            "from_child": auth,
            "to_child": billing,
            "passed_over": [auth],
            "passed_over_why": ["drained"],
        },
        {
            "kind": "initiative-chain-end",
            "parent": parent,
            "end": "fault",
            "waiting": [billing],
            "waiting_child": [billing],
            "waiting_on": [auth],
            "waiting_on_status": ["dropped"],
            "passed_over": [auth],
            "passed_over_why": ["no-folder"],
            "error": f"tickets.py fault: /home/acme/{auth}",
        },
        {
            "kind": "initiative-chain",
            "parent": parent,
            "previous_run": "20261028-000000-beef",
            "previous_child": auth,
        },
        {"kind": "initiative-mark", "parent": parent, "slug": auth, "outcome": "written"},
        {
            "kind": "initiative-close-skipped",
            "parent": parent,
            "slug": auth,
            "why": "run-unfinished",
            "blocking_run": "20261028-000000-cafe",
            "detail": f"run in /home/acme/{auth} is paused",
        },
    ]

    nxt, end, link, mark, skipped = (diagnostics._scrub_entry(r, pseudo, {}, None) for r in rows)

    assert "acme" not in json.dumps([nxt, end, link, mark, skipped])
    assert (skipped["parent"], skipped["slug"]) == (mark["parent"], mark["slug"])
    assert (skipped["why"], skipped["blocking_run"]) == ("run-unfinished", "20261028-000000-cafe")
    assert "detail" not in skipped
    assert nxt["parent"] == end["parent"] == link["parent"] == mark["parent"]
    assert nxt["from_child"] == nxt["passed_over"][0] == link["previous_child"] == mark["slug"]
    assert nxt["to_child"] == end["waiting"][0] != nxt["from_child"]
    assert (nxt["passed_over_why"], end["passed_over_why"]) == (["drained"], ["no-folder"])
    assert end["waiting_child"] == end["waiting"] and end["waiting_on"] == [nxt["from_child"]]
    assert end["waiting_on_status"] == ["dropped"]
    assert (end["end"], link["previous_run"]) == ("fault", "20261028-000000-beef")
    assert "error" not in end and end["error_present"] is True


@pytest.mark.parametrize(
    "kind",
    [
        "ticket-foreign-active",
        "ticket-skipped",
        "ticket-hitl-pause",
        "ticket-refine-pause",
        "ticket-pick-halt",
        "ticket-story-approved",
    ],
)
def test_ticket_engine_kinds_pseudonymize_their_ref(kind):
    """The tickets engine's pick and pause records carry the same ticket key.

    Ablation: remove a kind's route and its row ships the key verbatim."""
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    scrubbed = diagnostics._scrub_entry(
        {"kind": kind, "ref": "story-acme-vault-rotation"}, pseudo, {}, None
    )
    assert scrubbed["ref"].startswith("ticket-")
    assert "acme" not in json.dumps(scrubbed)


def test_journal_alias_routes_accept_lone_unicode_surrogates(project):
    run_dir = _seed_run(project.project)
    sentinel_value = chr(0xDC80)
    commit_values = [chr(0xDC81), chr(0xDC82)]
    journal = Journal(run_dir)
    journal.append("sentinel-cleared", sentinel=sentinel_value)
    journal.append("stale-restore-commits", commits=commit_values)

    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    diag = diagnostics.collect([run_dir], pseudo=pseudo, project=project.project)
    rendered = diagnostics.render_json(diag, pseudo=pseudo)
    entries = json.loads(rendered)["runs"][0]["journal"]["entries"]
    sentinel = next(entry for entry in entries if entry["kind"] == "sentinel-cleared")
    commits = next(entry for entry in entries if entry["kind"] == "stale-restore-commits")

    assert sentinel["sentinel"].startswith("spec-")
    assert all(value.startswith("commit-") for value in commits["commits"])
    assert len(set(commits["commits"])) == len(commit_values)
    assert sentinel_value not in rendered
    assert all(value not in rendered for value in commit_values)


@pytest.mark.parametrize(
    ("kind", "field", "values"),
    [
        ("retro-auto-dirty", "paths", ["src/AcmePayroll.py", "AcmeVault.txt"]),
        ("retro-auto-finished", "docs", ["epic-1-retro-AcmeVault.md"]),
    ],
)
def test_auto_retro_path_lists_reduce_to_counts(kind, field, values):
    """DW-389: the auto retrospective's path lists (the leftover dirty paths, the
    retro doc names) ship as counts, never as names.

    Ablation: drop the kind's row from `_JOURNAL_KIND_COUNTLIST_FIELDS` and the
    identifier-shaped names ride `scrub_json` into the dump."""
    scrubbed = diagnostics._scrub_entry(
        {"kind": kind, "epic": 1, field: values},
        sanitize.Pseudonymizer(salt=b"fixed"),
        {},
        None,
    )

    assert scrubbed == {"kind": kind, "epic": 1, f"{field}_count": len(values)}
    assert all(value not in json.dumps(scrubbed) for value in values)


def test_shared_append_paths_never_ship_by_name():
    """`[parallel] shared_append`: the composed list ships as a count and the
    overridden `{path: value}` map as presence, so a listed file name never rides
    `scrub_json` into the dump.

    Ablation: drop either kind's row from `_JOURNAL_KIND_COUNTLIST_FIELDS` and the
    identifier-shaped `AcmeVault.md` ships verbatim."""
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    composed = diagnostics._scrub_entry(
        {"kind": "candidate-composed", "shared_append": ["AcmeVault.md"]}, pseudo, {}, None
    )
    overridden = diagnostics._scrub_entry(
        {"kind": "shared-append-overridden", "overridden": {"AcmeVault.md": "binary"}},
        pseudo,
        {},
        None,
    )

    assert composed == {"kind": "candidate-composed", "shared_append_count": 1}
    assert overridden == {"kind": "shared-append-overridden", "overridden_present": True}


def test_policy_snapshot_ships_shared_append_as_a_count():
    """`parallel.shared_append` names customer files: a `diagnose` policy snapshot
    ships its length, never the names (its analogue `worktree_seed` does the same).

    Ablation: drop `shared_append` from `_POLICY_COUNT_KEYS` and the
    identifier-shaped `AcmeVault.md` ships verbatim."""
    scrubbed = diagnostics._scrub_policy({"parallel": {"shared_append": ["AcmeVault.md"]}})

    assert scrubbed == {"parallel": {"shared_append_count": 1}}
    assert "AcmeVault" not in json.dumps(scrubbed)


def test_unrecognized_severity_items_reduce_to_a_count():
    """#913: the harvest's unrecognized-severity items carry the dev session's own
    summary and severity text, so a dump ships their count, never the text.

    Ablation: drop the kind's row from `_JOURNAL_KIND_COUNTLIST_FIELDS` and the
    one-word values ride `scrub_json` into the dump."""
    items = [{"summary": "AcmeVault", "declared": "AcmePriority"}]
    scrubbed = diagnostics._scrub_entry(
        {"kind": "spec-deferrals-severity-unrecognized", "items": items},
        sanitize.Pseudonymizer(salt=b"fixed"),
        {},
        None,
    )

    assert scrubbed == {"kind": "spec-deferrals-severity-unrecognized", "items_count": 1}
    assert "Acme" not in json.dumps(scrubbed)


@pytest.mark.parametrize("verdict", ["accepted", "accepted-with-open-items", "rejected", "unknown"])
def test_auto_retro_verdict_ships_as_its_closed_token(verdict):
    """DW-487: `retro-auto-finished`'s `verdict` is a closed token the engine
    normalizes (never doc text), declared benign on that kind, so a dump keeps it
    verbatim beside the doc count — the value a maintainer reads the record for."""
    scrubbed = diagnostics._scrub_entry(
        {
            "kind": "retro-auto-finished",
            "epic": 1,
            "docs": ["epic-1-retro-2026-09-26.md"],
            "verdict": verdict,
        },
        sanitize.Pseudonymizer(salt=b"fixed"),
        {},
        None,
    )

    assert scrubbed == {
        "kind": "retro-auto-finished",
        "epic": 1,
        "docs_count": 1,
        "verdict": verdict,
    }


@pytest.mark.parametrize(
    ("kind", "field", "value"),
    [
        ("stale-restore-commits", "commits", "AcmeCommitResidue"),
        ("stale-restore-excluded", "files", "AcmePayrollExport.py"),
    ],
)
def test_kind_scoped_container_routes_fail_closed_on_malformed_shapes(kind, field, value):
    scrubbed = diagnostics._scrub_entry(
        {"kind": kind, field: value}, sanitize.Pseudonymizer(salt=b"fixed"), {}, None
    )

    assert field not in scrubbed
    assert scrubbed[f"{field}_present"] is True
    assert f"{field}_count" not in scrubbed
    assert value not in json.dumps(scrubbed)


@pytest.mark.parametrize("raw_first", [True, False], ids=["raw-first", "raw-last"])
def test_derived_files_count_wins_raw_count_collision_in_both_orders(raw_first):
    fields = [("files_count", 999), ("files", ["one.py", "two.py"])]
    if not raw_first:
        fields.reverse()
    scrubbed = diagnostics._scrub_entry(
        {"kind": "stale-restore-excluded", **dict(fields)},
        sanitize.Pseudonymizer(salt=b"fixed"),
        {},
        None,
    )

    assert scrubbed["files_count"] == 2
    assert "files" not in scrubbed


@pytest.mark.parametrize(
    ("kind", "field", "malformed"),
    [
        ("run-start", "story_keys", "AcmeStoryKey"),
        ("stale-restore-commits", "commits", "AcmeCommitResidue"),
        ("stale-restore-excluded", "files", "AcmePayrollExport.py"),
    ],
    ids=["global-keylist", "kind-keylist", "kind-countlist"],
)
@pytest.mark.parametrize("raw_first", [True, False], ids=["raw-first", "raw-last"])
def test_derived_malformed_presence_wins_raw_collision_in_both_orders(
    kind, field, malformed, raw_first
):
    presence = f"{field}_present"
    raw_value = f"AcmeRaw{field.title()}Presence"
    fields = [(presence, raw_value), (field, malformed)]
    if not raw_first:
        fields.reverse()
    scrubbed = diagnostics._scrub_entry(
        {"kind": kind, **dict(fields)}, sanitize.Pseudonymizer(salt=b"fixed"), {}, None
    )

    assert scrubbed[presence] is True
    assert field not in scrubbed
    assert raw_value not in json.dumps(scrubbed)


def test_declared_schema_reservation_respects_routed_field_precedence():
    raw_presence = "AcmeRawStoryPresence"
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    scrubbed = diagnostics._scrub_entry(
        {
            "kind": "preference-escalation",
            "story_key": STORY_KEY,
            "story_key_present": raw_presence,
        },
        pseudo,
        {},
        None,
    )

    assert scrubbed["story_key"].startswith("story-")
    assert "story_key_present" not in scrubbed
    assert scrubbed["story_key_present_present"] is True
    assert raw_presence not in json.dumps(scrubbed)


@pytest.mark.parametrize("value", [None, ""])
def test_empty_path_becomes_a_false_presence_flag(value):
    scrubbed = diagnostics._scrub_entry(
        {"kind": "worktree-opened", "path": value},
        sanitize.Pseudonymizer(salt=b"fixed"),
        {},
        None,
    )
    assert scrubbed == {"kind": "worktree-opened", "path_present": False}


def test_unrelated_raw_presence_field_is_not_suppressed():
    scrubbed = diagnostics._scrub_entry(
        {"kind": "attempt-restored", "patch_present": False},
        sanitize.Pseudonymizer(salt=b"fixed"),
        {},
        None,
    )
    assert scrubbed["patch_present"] is False


def test_session_end_models_survive_scrub():
    """`session-end` `models` (#859) keeps each model-id-shaped element — an
    opencode `provider/model` and a claude `…[1m]` id included, which the
    `scrub_json` fallback would blank — and redacts a secret-shaped or path-ish
    element on its own; `models_unresolved` is a bool and passes as is.

    Ablation: drop the `models` branch in `_scrub_entry` and `scrub_json`
    redacts the `/` and `[1m]` ids, failing the first assertion."""
    # Model-id shaped, so only `looks_like_secret` stands between it and the dump.
    secret = "sk-ant-api03-" + "Zx8Qw3Rt7Yu1Io5Pa9Sd2Fg6Hj0Kl4ZxCvBn"
    scrubbed = diagnostics._scrub_entry(
        {
            "kind": "session-end",
            "models": [
                "claude-opus-5-5",
                "anthropic/claude-sonnet-4-5",
                "claude-opus-4-6[1m]",
                secret,
                "/home/alice/.claude/model",
                "has space",
                7,
            ],
            "models_unresolved": True,
        },
        sanitize.Pseudonymizer(salt=b"fixed"),
        {},
        None,
    )
    assert scrubbed["models"] == [
        "claude-opus-5-5",
        "anthropic/claude-sonnet-4-5",
        "claude-opus-4-6[1m]",
        "<redacted:str>",
        "<redacted:str>",
        "<redacted:str>",
        "<redacted:str>",
    ]
    assert scrubbed["models_unresolved"] is True
    for value in ("claude-opus-5-5", "x\n"):
        not_a_list = diagnostics._scrub_entry(
            {"kind": "session-end", "models": value},
            sanitize.Pseudonymizer(salt=b"fixed"),
            {},
            None,
        )
        assert not_a_list["models"] == "<redacted:str>"
    assert diagnostics._scrub_model_id("claude-opus-5-5\n") == "<redacted:str>"


def test_session_end_tokens_by_model_survive_scrub():
    """DW-618: `session-end` `tokens_by_model` keeps a model-id-shaped key (and
    the engine's `<unattributed>` sentinel) with its four int counts; a key
    that redacts merges into `<redacted:str>` by summing, and a value keeps
    only int counts of the four token fields.

    Ablation: drop the `tokens_by_model` branch in `_scrub_entry` and
    `scrub_json` blanks the `provider/model` key, failing the assertion."""
    secret = "sk-ant-api03-" + "Zx8Qw3Rt7Yu1Io5Pa9Sd2Fg6Hj0Kl4ZxCvBn"
    scrubbed = diagnostics._scrub_entry(
        {
            "kind": "session-end",
            "tokens_by_model": {
                "anthropic/claude-sonnet-4-5": {
                    "input_tokens": 3,
                    "output_tokens": 2,
                    "cache_read_tokens": 1,
                    "cache_creation_tokens": 0,
                    "note": "/home/alice/x",
                },
                "<unattributed>": {"input_tokens": 4, "output_tokens": True},
                secret: {"input_tokens": 5},
                "/home/alice/.claude/model": {"input_tokens": 6, "output_tokens": "7"},
                "claude-opus-5-5": "garbled",
            },
        },
        sanitize.Pseudonymizer(salt=b"fixed"),
        {},
        None,
    )
    assert scrubbed["tokens_by_model"] == {
        "anthropic/claude-sonnet-4-5": {
            "input_tokens": 3,
            "output_tokens": 2,
            "cache_read_tokens": 1,
            "cache_creation_tokens": 0,
        },
        "<unattributed>": {"input_tokens": 4},
        "<redacted:str>": {"input_tokens": 11},
        "claude-opus-5-5": {},
    }
    for value in ("claude-opus-5-5", ["m"], None):
        not_a_map = diagnostics._scrub_entry(
            {"kind": "session-end", "tokens_by_model": value},
            sanitize.Pseudonymizer(salt=b"fixed"),
            {},
            None,
        )
        assert not_a_map["tokens_by_model"] == "<redacted:str>"


def test_session_model_row_keeps_model_id():
    """`session-model` `model` (#859) keeps a model-id-shaped value — a claude
    `…[1m]` id included, which the `scrub_json` fallback would blank — and
    redacts a secret-shaped or non-string one.

    Ablation: drop the `session-model` branch in `_scrub_entry` and `scrub_json`
    redacts the `[1m]` id, failing the first assertion."""
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    secret = "sk-ant-api03-" + "Zx8Qw3Rt7Yu1Io5Pa9Sd2Fg6Hj0Kl4ZxCvBn"
    kept = diagnostics._scrub_entry(
        {"kind": "session-model", "model": "claude-opus-4-6[1m]", "cli": "claude"},
        pseudo,
        {},
        None,
    )
    assert kept["model"] == "claude-opus-4-6[1m]"
    assert kept["cli"] == "claude"
    for value in (secret, "/home/alice/model", 7, None):
        redacted = diagnostics._scrub_entry(
            {"kind": "session-model", "model": value}, pseudo, {}, None
        )
        assert redacted["model"] == "<redacted:str>"


def test_unpinned_artifact_observation_keeps_the_fs_type_and_drops_the_paths():
    """`artifact-observation-unpinned` (DW-444) names the absolute artifacts root
    and a filesystem label that embeds its volume path — both host paths, routed
    presence-only for `repo`'s reason. The filesystem TYPE rides its own
    `fs_type` field and survives as a value; `count` is a benign integer.

    Graded on ABSENCE, as `stories_root` is: the canary sweep alone is a false
    green because `scrub_json` already collapses a separator-bearing path.

    Ablation: drop `root` or `filesystem` from `_JOURNAL_DROP_FIELDS` and the
    matching presence assertion reddens; drop the `fs_type` branch in
    `_scrub_entry` and the path-shaped `fs_type` row ships redacted-by-accident
    rather than None, while a route that returns None unconditionally loses
    `NTFS`."""
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")

    def scrub(fs_type):
        return diagnostics._scrub_entry(
            {
                "ts": 2.0,
                "kind": "artifact-observation-unpinned",
                "story_key": STORY_KEY,
                "root": f"{HOME_PATH}/_bmad-output/implementation-artifacts",
                "filesystem": f"NTFS at {HOME_PATH}",
                "fs_type": fs_type,
                "count": 3,
            },
            pseudo,
            {},
            1.0,
        )

    scrubbed = scrub("NTFS")
    assert "root" not in scrubbed and scrubbed["root_present"] is True
    assert "filesystem" not in scrubbed and scrubbed["filesystem_present"] is True
    assert scrubbed["fs_type"] == "NTFS"
    assert scrubbed["count"] == 3
    rendered = json.dumps(scrubbed)
    for canary in (HOME_PATH, *CANARIES):
        assert canary not in rendered, f"LEAK: {canary!r}"
    assert scrub(f"NTFS at {HOME_PATH}")["fs_type"] is None


def test_sentinel_upstream_record_drops_the_stories_root_it_names():
    """`rearm-upstream-write-unreachable` carries an absolute host path naming the
    folder a sentinel's upstream correction has to land in.

    Routed like `repo` and NOT like `spec_file`, and the two precedents genuinely
    disagree: a spec filename is the customer's feature name and correlates one spec
    across four kinds, so it is ALIASED. This is a DIRECTORY, journalled by one kind,
    and one run has one spec folder — it correlates nothing, and a `spec` alias would
    additionally be wrong, since that namespace reduces to a basename and every run we
    author would collapse onto the same `epic-*` tail.

    Graded on the field's ABSENCE, because the canary sweep below is a false green on
    its own: `_IDENTIFIER_RE` forbids `/`, so `scrub_json` already collapses any real
    path to `<redacted:str>` and the home path never appears whether the field is routed
    or not. That is precisely the argument `repo`'s own row makes, and the reason both
    are asserted the same way. `target_branch` beside it is the control: identifier-
    shaped by design, so it must come back ALIASED rather than dropped, and it does leak
    through the sweep when unrouted.

    Ablation: drop `stories_root` from `_JOURNAL_DROP_FIELDS` and the presence assertion
    reddens while the canary sweep stays green; drop `target_branch` from
    `_JOURNAL_ALIAS_FIELDS` and the branch assertions redden on BOTH.
    """
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    scrubbed = diagnostics._scrub_entry(
        {
            "ts": 2.0,
            "kind": "rearm-upstream-write-unreachable",
            "story_key": STORY_KEY,
            "stories_root": f"{HOME_PATH}/_bmad-output/epic-6",
            "target_branch": REARM_BRANCH,
        },
        pseudo,
        {},
        1.0,
    )

    assert "stories_root" not in scrubbed and scrubbed["stories_root_present"] is True
    branch_alias = next(
        a for ns, orig, a in pseudo.entries() if ns == "branch" and orig == REARM_BRANCH
    )
    assert scrubbed["target_branch"] == branch_alias != REARM_BRANCH
    # the folder never entered the legend either — dropped means dropped, not aliased
    assert not [orig for ns, orig, _a in pseudo.entries() if ns == "spec"]

    rendered = json.dumps(scrubbed)
    for canary in (HOME_PATH, REARM_BRANCH, PROPRIETARY, *CANARIES):
        assert canary not in rendered, f"LEAK: {canary!r}"


_PATCH_PATH_ROUTING_ROWS = (
    (
        "stale-restore-excluded",
        "patch",
        f"{HOME_PATH}/artifacts/{SPEC_NAME}.patch",
    ),
    (
        "stale-restore-unparseable",
        "patch",
        f"{HOME_PATH}/artifacts/{SPEC_NAME}.patch",
    ),
    ("attempt-restored", "patch", "attempt.patch"),
    ("attempt-restore-failed", "patch", f"{HOME_PATH}/artifacts/attempt.patch"),
    (
        "unit-closed",
        "patch",
        f"{HOME_PATH}/.bmad-loop/runs/r1/failed/{STORY_KEY}/changes.patch",
    ),
    ("restore-patch-evacuated", "patch", f"{HOME_PATH}/artifacts/epic-x/story-x-plan.patch"),
    (
        "restore-patch-evacuated",
        "stashed_to",
        f"{HOME_PATH}/.bmad-loop/runs/r1/restore/{STORY_KEY}.patch",
    ),
    (
        "deferred-artifacts-stashed",
        "stashed_to",
        f"{HOME_PATH}/.bmad-loop/runs/r1/deferred/{STORY_KEY}/{SPEC_NAME}",
    ),
)


@pytest.mark.parametrize(
    ("kind", "field", "value"),
    _PATCH_PATH_ROUTING_ROWS,
    ids=[row[0] for row in _PATCH_PATH_ROUTING_ROWS],
)
def test_patch_and_stash_path_fields_are_dropped_at_the_routing_seam(kind, field, value):
    """Every current producer is routed by field name, including a retained
    unit's full forensic path and a bare operator latch.

    Ablation: remove either field from ``_JOURNAL_DROP_FIELDS`` and its rows fail
    the structural absence/presence assertions even when path-shaped canaries stay green.
    """
    control_story = "1.2-ControlStory"
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    scrubbed = diagnostics._scrub_entry(
        {"ts": 2.0, "kind": kind, "story_key": control_story, field: value},
        pseudo,
        {},
        1.0,
    )

    assert field not in scrubbed
    assert scrubbed[f"{field}_present"] is True
    story_alias = next(
        a for ns, orig, a in pseudo.entries() if ns == "story" and orig == control_story
    )
    assert scrubbed["story_key"] == story_alias
    assert scrubbed["story_key"] != control_story
    entries = pseudo.entries()
    assert not [orig for ns, orig, _alias in entries if ns == "spec"]
    legend_values = {orig for _ns, orig, _alias in entries}
    assert value not in legend_values
    assert Path(value).name not in legend_values
    rendered = json.dumps(scrubbed)
    for canary in (value, HOME_PATH, SPEC_NAME, PROPRIETARY, *CANARIES):
        assert canary not in rendered, f"LEAK: {canary!r}"
    legend = json.dumps(pseudo.legend())
    for canary in (value, HOME_PATH, SPEC_NAME, PROPRIETARY, *CANARIES):
        assert canary not in legend, f"LEAK via legend: {canary!r}"


def test_pinned_config_edit_descriptions_are_dropped_at_the_routing_seam():
    """`pinned-config-edit-refused` (DW-368) lists free-text edit descriptions that
    quote config paths, the operator's settings keys and error text; a dump keeps
    only their presence. Ablation: remove `edits` from ``_JOURNAL_DROP_FIELDS`` and
    the absence assertion fails."""
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    edits = [f".claude/settings.json: changed outside the relay hooks (keys: {PROPRIETARY})"]
    scrubbed = diagnostics._scrub_entry(
        {"ts": 2.0, "kind": "pinned-config-edit-refused", "story_key": STORY_KEY, "edits": edits},
        pseudo,
        {},
        1.0,
    )

    assert "edits" not in scrubbed
    assert scrubbed["edits_present"] is True
    assert PROPRIETARY not in json.dumps(scrubbed)


def test_patch_and_stash_paths_are_absent_from_public_diagnostic_renders(project):
    """Journal records flow through collect and both public renderers.

    Ablation: remove either DROP route and the decoded JSON entry retains the
    source field, so this fails even though the absolute-path leak sweep stays green.
    """
    run_dir = _seed_run(project.project)
    patch_path = f"{HOME_PATH}/artifacts/patch-{SPEC_NAME}.patch"
    stash_path = f"{HOME_PATH}/.bmad-loop/runs/r1/deferred/{STORY_KEY}/stash-{SPEC_NAME}"
    journal = Journal(run_dir)
    journal.append(
        "stale-restore-excluded",
        story_key=STORY_KEY,
        patch=patch_path,
        files=["newfile.txt"],
    )
    journal.append(
        "deferred-artifacts-stashed",
        story_key=STORY_KEY,
        stashed_to=stash_path,
    )

    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    diag = diagnostics.collect([run_dir], pseudo=pseudo, project=project.project)
    markdown = diagnostics.render_markdown(diag, pseudo=pseudo)
    json_text = diagnostics.render_json(diag, pseudo=pseudo)
    document = json.loads(json_text)
    entries = document["runs"][0]["journal"]["entries"]
    excluded = next(entry for entry in entries if entry["kind"] == "stale-restore-excluded")
    stashed = next(entry for entry in entries if entry["kind"] == "deferred-artifacts-stashed")

    assert "patch" not in excluded
    assert excluded["patch_present"] is True
    assert "stashed_to" not in stashed
    assert stashed["stashed_to_present"] is True
    story_alias = next(a for ns, orig, a in pseudo.entries() if ns == "story" and orig == STORY_KEY)
    assert excluded["story_key"] == story_alias
    assert stashed["story_key"] == story_alias
    assert story_alias in markdown
    rendered = markdown + json_text
    for canary in (patch_path, stash_path, HOME_PATH, SPEC_NAME, PROPRIETARY, *CANARIES):
        assert canary not in rendered, f"LEAK: {canary!r}"
    spec_legend_values = {orig for ns, orig, _alias in pseudo.entries() if ns == "spec"}
    assert spec_legend_values == {SPEC_NAME}
    legend_values = set(pseudo.legend().values())
    for dropped in (patch_path, Path(patch_path).name, stash_path, Path(stash_path).name):
        assert dropped not in legend_values


def test_remaining_journal_sanitization_contract_reaches_both_public_renders(project):
    """Separator-free canaries grade the explicit routes; the decoded document
    grades the retained aliases, counts, and authoritative presence booleans."""
    run_dir = _seed_run(project.project)
    commit_value = "0f" * 20
    filename = "AcmePayrollExport.py"
    sentinel_path = f"{HOME_PATH}/stories/{SPEC_NAME}"
    sweep_path = "AcmeBundleIntent"
    worktree_path = f"{HOME_PATH}/worktrees/AcmePrivateTree"
    patch_value = "AcmePatchLatch"
    raw_before = "AcmeRawPresenceBefore"
    raw_after = "AcmeRawPresenceAfter"
    raw_ts_offset = "AcmePrivateClock"
    tolerated_filename = "AcmeToleratedScene.unity"
    cleaned_filename = "AcmeCleanedPrefab.prefab"
    refused_filename = "AcmeRefusedAsset.asset"
    journal = Journal(run_dir)
    journal.append("stale-restore-commits", commits=[commit_value])
    journal.append("stale-restore-excluded", files=[filename])
    journal.append("sentinel-cleared", sentinel=sentinel_path)
    journal.append("sweep-intent-regenerated", path=sweep_path)
    journal.append("worktree-opened", path=worktree_path, ts_offset=raw_ts_offset)
    journal.append("merge-target-tolerated", paths=[tolerated_filename])
    journal.append("merge-target-cleaned", paths=[cleaned_filename])
    journal.append("merge-preflight-refused", tolerated=[refused_filename])
    journal.append(
        "attempt-restored",
        case="before",
        **{"patch_present": raw_before, "patch": patch_value},
    )
    journal.append(
        "attempt-restored",
        case="after",
        **{"patch": patch_value, "patch_present": raw_after},
    )

    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    diag = diagnostics.collect([run_dir], pseudo=pseudo, project=project.project)
    markdown = diagnostics.render_markdown(diag, pseudo=pseudo)
    json_text = diagnostics.render_json(diag, pseudo=pseudo)
    document = json.loads(json_text)
    entries = document["runs"][0]["journal"]["entries"]

    commits = next(e for e in entries if e["kind"] == "stale-restore-commits")
    excluded = next(e for e in entries if e["kind"] == "stale-restore-excluded")
    sentinel = next(e for e in entries if e["kind"] == "sentinel-cleared")
    sweep = next(e for e in entries if e["kind"] == "sweep-intent-regenerated")
    worktree = next(e for e in entries if e["kind"] == "worktree-opened")
    merge_tolerated = next(e for e in entries if e["kind"] == "merge-target-tolerated")
    merge_cleaned = next(e for e in entries if e["kind"] == "merge-target-cleaned")
    merge_refused = next(e for e in entries if e["kind"] == "merge-preflight-refused")
    collisions = [e for e in entries if e["kind"] == "attempt-restored"]

    assert commits["commits"][0].startswith("commit-")
    assert excluded["files_count"] == 1 and "files" not in excluded
    assert sentinel["sentinel"].startswith("spec-")
    assert sweep["path_present"] is True and "path" not in sweep
    assert worktree["path_present"] is True and "path" not in worktree
    assert isinstance(worktree["ts_offset"], (int, float))
    assert merge_tolerated["paths_count"] == 1 and "paths" not in merge_tolerated
    assert merge_cleaned["paths_count"] == 1 and "paths" not in merge_cleaned
    assert merge_refused["tolerated_count"] == 1 and "tolerated" not in merge_refused
    assert {entry["case"] for entry in collisions} == {"before", "after"}
    assert all(entry["patch_present"] is True for entry in collisions)

    rendered = markdown + json_text
    for canary in (
        commit_value,
        filename,
        sentinel_path,
        sweep_path,
        worktree_path,
        patch_value,
        raw_before,
        raw_after,
        raw_ts_offset,
        tolerated_filename,
        cleaned_filename,
        refused_filename,
    ):
        assert canary not in rendered, f"LEAK: {canary!r}"
    legend_values = set(pseudo.legend().values())
    for canary in (
        filename,
        sentinel_path,
        sweep_path,
        worktree_path,
        patch_value,
        tolerated_filename,
        cleaned_filename,
        refused_filename,
    ):
        assert canary not in legend_values, f"LEAK via legend: {canary!r}"


@pytest.mark.parametrize("render_format", ["markdown", "json"])
@pytest.mark.parametrize(
    "refuse_cause",
    ["target-absent", "target-unreadable", "target-not-a-file", "target-undecodable"],
)
@pytest.mark.parametrize(
    "stop_cause",
    [
        "no-open",
        "no-progress",
        "max-cycles",
        "legacy-appeared",
        "ledger-unreadable",
        "ledger-inaccessible",
        "no-selected",
    ],
)
def test_the_sweep_diagnostic_identity_fields_survive_both_public_renders(
    project, render_format, stop_cause, refuse_cause
):
    """Each public render independently retains all FOUR publication identities,
    the seven stop slugs, and the dropped fields' presence booleans.

    The refusal row (DW-199/203/205) carries two surviving fields, not one: `file`
    says WHICH of the two published files went unpublished and `refuse_cause` says
    WHY, and the two are separate claims — the causes are a closed quartet
    (`target-absent` | `target-unreadable` | `target-not-a-file` |
    `target-undecodable`) whose natural spelling, `reason`, is dropped, so without
    the minted field a scrubbed dump could not tell a ledger that vanished from one
    nobody could decode, nor either of those from a store a directory replaced.

    Ablation: remove Markdown's sweep-entry emission, drop
    `sweep-ledger-commit-refused` from the collected kind set, or add
    file/stop_cause/refuse_cause to _JOURNAL_DROP_FIELDS, and the corresponding
    positive assertions fail. Remove message/error/repo/reason from that set and
    the presence assertions fail.
    """
    run_dir = _seed_run(project.project)
    repo_value = f"{HOME_PATH}/_bmad-output/implementation-artifacts"
    error_value = "fatal: not a git repository"
    message_value = "chore(sweep): close resolved deferred-work entries"
    journal = Journal(run_dir)
    journal.append(
        "sweep-ledger-commit-unavailable",
        message=message_value,
        repo=repo_value,
        error=error_value,
        file="deferred-work.md",
    )
    journal.append("sweep-ledger-commit-clean", message=message_value, file="decisions.json")
    journal.append(
        "sweep-ledger-commit-refused",
        message=message_value,
        file="deferred-work.md",
        refuse_cause=refuse_cause,
        **(
            {"error": error_value}
            if refuse_cause in ("target-unreadable", "target-undecodable")
            else {}
        ),
    )
    journal.append(
        "sweep-ledger-commit", message=message_value, commit="a" * 40, file="deferred-work.md"
    )
    journal.append("sweep-repeat-done", cycles=2, reason=stop_cause, stop_cause=stop_cause)

    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    diag = diagnostics.collect([run_dir], pseudo=pseudo, project=project.project)
    markdown = diagnostics.render_markdown(diag, pseudo=pseudo)
    json_text = diagnostics.render_json(diag, pseudo=pseudo)
    if render_format == "markdown":
        # Assert against the Markdown body itself, not JSON rendered beside it.
        blocks = re.findall(r"```json\n(.*?)\n```", markdown, flags=re.DOTALL)
        assert len(blocks) == 1
        entries = json.loads(blocks[0])
    else:
        entries = json.loads(json_text)["runs"][0]["journal"]["entries"]

    failed = next(e for e in entries if e["kind"] == "sweep-ledger-commit-unavailable")
    clean = next(e for e in entries if e["kind"] == "sweep-ledger-commit-clean")
    refused = next(e for e in entries if e["kind"] == "sweep-ledger-commit-refused")
    published = next(e for e in entries if e["kind"] == "sweep-ledger-commit")
    stopped = next(e for e in entries if e["kind"] == "sweep-repeat-done")

    # the whole point: these two survive verbatim, on every row that carries them
    assert failed["file"] == "deferred-work.md"
    assert clean["file"] == "decisions.json"
    assert published["file"] == "deferred-work.md"
    assert refused["file"] == "deferred-work.md"
    assert refused["refuse_cause"] == refuse_cause
    assert stopped["stop_cause"] == stop_cause
    # ...while every field they were minted to replace still collapses
    assert failed["repo_present"] is True and "repo" not in failed
    assert failed["error_present"] is True and "error" not in failed
    assert failed["message_present"] is True and "message" not in failed
    assert clean["message_present"] is True and "message" not in clean
    assert published["message_present"] is True and "message" not in published
    assert refused["message_present"] is True and "message" not in refused
    assert "error" not in refused
    if refuse_cause in ("target-unreadable", "target-undecodable"):
        assert refused["error_present"] is True
    else:
        assert "error_present" not in refused
    assert published["commit"].startswith("commit-")  # aliased, not shipped
    assert stopped["reason_present"] is True and "reason" not in stopped
    assert stopped["cycles"] == 2  # the unrelated field is untouched

    for rendered in (markdown, json_text):
        for canary in (repo_value, error_value, message_value, HOME_PATH, *CANARIES):
            assert canary not in rendered, f"LEAK: {canary!r}"
    for canary in (repo_value, error_value, message_value):
        assert canary not in set(pseudo.legend().values()), "LEAK via legend"


def test_a_withheld_bundle_dispatch_keeps_its_count_through_a_dump(project):
    """Markdown preserves the withheld cycle/count and scrubs the fixed reason.

    Ablation: remove `sweep-bundles-withheld` from the Markdown collected-kind
    set; the JSON entry block disappears. JSON rendering does not use that set.
    """
    run_dir = _seed_run(project.project)
    journal = Journal(run_dir)
    journal.append("sweep-bundles-withheld", cycle=3, bundles_not_run=2, reason="ledger-unreadable")

    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    diag = diagnostics.collect([run_dir], pseudo=pseudo, project=project.project)
    markdown = diagnostics.render_markdown(diag, pseudo=pseudo)
    blocks = re.findall(r"```json\n(.*?)\n```", markdown, flags=re.DOTALL)
    assert len(blocks) == 1
    entries = json.loads(blocks[0])

    withheld = next(e for e in entries if e["kind"] == "sweep-bundles-withheld")
    # the point: the identity of the withhold survives, not just its kind
    assert withheld["bundles_not_run"] == 2
    assert withheld["cycle"] == 3
    # ...while the free-text reason collapses exactly as it does on the stop row
    assert withheld["reason_present"] is True and "reason" not in withheld


def test_a_withheld_ledger_publish_keeps_its_file_through_a_dump(project):
    """DW-246: `sweep-ledger-commit-withheld` — a publish the run declined over
    its own ledger doubt — is collected into the Markdown dump beside its
    `_commit_ledger` siblings, with `file` verbatim (the already-benign lexical
    basename) and `message`/`reason` collapsed to presence booleans.

    Ablation: remove `sweep-ledger-commit-withheld` from the Markdown
    collected-kind set; the JSON entry block disappears. Add `file` to
    `_JOURNAL_DROP_FIELDS` and the `file` assertion fails.
    """
    run_dir = _seed_run(project.project)
    message_value = "chore(sweep): close resolved deferred-work entries"
    journal = Journal(run_dir)
    journal.append(
        "sweep-ledger-commit-withheld",
        message=message_value,
        file="deferred-work.md",
        reason="ledger-in-doubt",
    )

    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    diag = diagnostics.collect([run_dir], pseudo=pseudo, project=project.project)
    markdown = diagnostics.render_markdown(diag, pseudo=pseudo)
    blocks = re.findall(r"```json\n(.*?)\n```", markdown, flags=re.DOTALL)
    assert len(blocks) == 1
    entries = json.loads(blocks[0])

    withheld = next(e for e in entries if e["kind"] == "sweep-ledger-commit-withheld")
    assert withheld["file"] == "deferred-work.md"
    assert withheld["message_present"] is True and "message" not in withheld
    assert withheld["reason_present"] is True and "reason" not in withheld
    assert message_value not in markdown


def test_the_engine_ledger_commit_rows_keep_their_identity_through_a_dump(project):
    """#772: the engine's own pre-session ledger bookkeeping commits — published,
    failed, refused — are collected into the Markdown dump's JSON block beside the
    sweep's `_commit_ledger` rows. `site` (the closed session role, or `defer`),
    the bare `added` boolean and the closed `refuse_cause` survive verbatim;
    `story_key` and `commit` alias; the free-text `error` collapses to presence.

    Ablation: remove any one of the three kinds from the Markdown collected-kind
    set and its `next(...)` lookup finds no entry. Drop `site` from its kind's
    `_JOURNAL_KIND_SCHEMAS` row and that row's `site` assertion fails."""
    run_dir = _seed_run(project.project)
    error_value = f"fatal: unable to write {HOME_PATH}/deferred-work.md"
    journal = Journal(run_dir)
    journal.append(
        "engine-ledger-commit", story_key=STORY_KEY, site="review", commit="a" * 40, added=True
    )
    journal.append(
        "engine-ledger-commit-failed", story_key=STORY_KEY, site="dev", error=error_value
    )
    journal.append(
        "engine-ledger-commit-refused",
        story_key=STORY_KEY,
        site="defer",
        refuse_cause="target-unreadable",
        error=error_value,
    )

    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    diag = diagnostics.collect([run_dir], pseudo=pseudo, project=project.project)
    markdown = diagnostics.render_markdown(diag, pseudo=pseudo)
    blocks = re.findall(r"```json\n(.*?)\n```", markdown, flags=re.DOTALL)
    assert len(blocks) == 1
    entries = json.loads(blocks[0])

    published = next(e for e in entries if e["kind"] == "engine-ledger-commit")
    failed = next(e for e in entries if e["kind"] == "engine-ledger-commit-failed")
    refused = next(e for e in entries if e["kind"] == "engine-ledger-commit-refused")
    assert published["site"] == "review"
    assert published["added"] is True
    assert published["commit"].startswith("commit-")  # aliased, not shipped
    assert failed["site"] == "dev"
    assert refused["site"] == "defer"
    assert refused["refuse_cause"] == "target-unreadable"
    story_alias = next(a for ns, orig, a in pseudo.entries() if ns == "story" and orig == STORY_KEY)
    for entry in (published, failed, refused):
        assert entry["story_key"] == story_alias
    for entry in (failed, refused):
        assert entry["error_present"] is True and "error" not in entry
    for canary in (STORY_KEY, error_value, HOME_PATH, "a" * 40):
        assert canary not in markdown, f"LEAK: {canary!r}"


def test_target_field_routes_by_kind_because_it_carries_two_kinds_of_value():
    """`target` is a BRANCH on the merge kinds and a sprint STATUS on `board-advance-*`.

    That overload is why the field is absent from `_JOURNAL_ALIAS_FIELDS`: routing there
    is by field NAME, so a single entry would have to be wrong for one of the two
    families. Leaving it unrouted was the wrong half to be wrong on — a bare
    `main`/`release`-style branch name is identifier-shaped, so `scrub_json` ships it
    VERBATIM into a bundle whose guiding assumption is that it will be posted publicly.

    The backstop is not the answer here. It repairs only values already in the legend,
    so it rescues this exactly when `ensure_target_branch` journalled the same string as
    `branch` earlier in the same file — and then discloses a `backstop_repairs` gap on a
    routine run. A journal truncated past that event has nothing to repair from.

    Both directions are graded, because either alone is satisfied by a wrong fix:

    - the three merge kinds ALIAS, to the branch namespace, and to the SAME alias as the
      `branch` field beside them when the value matches — a by-name entry would pass
      this too.
    - `board-advance-carried` keeps its `target` VERBATIM. A by-name entry reddens here,
      rendering the sprint status a maintainer reads that kind for as `branch-<hex>`.

    Separator-free names throughout: `_IDENTIFIER_RE` forbids `/`, so a `feature/x`
    spelling is collapsed by the FALLBACK and every assertion below would pass with the
    routing deleted (the same false green documented for `repo` above).

    Ablation: empty `_JOURNAL_KIND_ALIAS_FIELDS` and the three merge rows redden on the
    legend lookup (`StopIteration`); move `"target": "branch"` into
    `_JOURNAL_ALIAS_FIELDS` instead and the board-advance row reddens on the status.
    """
    target_branch = "AcmeSecretIntegration"
    unit_branch = "AcmeSecretUnit"
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    merges = [
        diagnostics._scrub_entry(
            {
                "ts": 1.0,
                "kind": kind,
                "story_key": STORY_KEY,
                "branch": unit_branch,
                "target": target_branch,
            },
            pseudo,
            {},
            1.0,
        )
        for kind in ("unit-merge-started", "unit-merged", "resume-unit-merge")
    ]
    board = diagnostics._scrub_entry(
        {
            "ts": 2.0,
            "kind": "board-advance-carried",
            "story_key": STORY_KEY,
            "target": "done",
            "status": "done",
        },
        pseudo,
        {},
        1.0,
    )

    target_alias = next(
        a for ns, orig, a in pseudo.entries() if ns == "branch" and orig == target_branch
    )
    unit_alias = next(
        a for ns, orig, a in pseudo.entries() if ns == "branch" and orig == unit_branch
    )
    # every merge kind aliases the same target to the same alias — one branch, one alias,
    # however many kinds name it
    assert [m["target"] for m in merges] == [target_alias] * 3
    # ...and the unit branch beside it stays DISTINGUISHABLE, so a maintainer can still
    # read "this branch merged into that one" off the scrubbed record
    assert [m["branch"] for m in merges] == [unit_alias] * 3
    assert target_alias != unit_alias

    # the other family keeps the same field verbatim: it is a sprint status, and
    # aliasing it would destroy the only thing the record is read for
    assert board["target"] == "done" and board["status"] == "done"
    assert not [orig for ns, orig, _a in pseudo.entries() if ns == "branch" and orig == "done"]

    rendered = json.dumps([*merges, board])
    for canary in (target_branch, unit_branch, *CANARIES):
        assert canary not in rendered, f"LEAK: {canary!r}"


def test_integration_receipt_identities_are_pseudonymized_in_merge_records():
    operation = "AcmeSecretOperation"
    revision = "a" * 40
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")

    scrubbed = []
    for kind in ("unit-merge-started", "resume-unit-merge", "unit-merged"):
        entry = {
            "ts": 1.0,
            "kind": kind,
            "story_key": STORY_KEY,
            "branch": "unit",
            "target": "main",
            "strategy": "merge",
            "source": revision,
            "operation_id": operation,
        }
        if kind == "unit-merge-started":
            entry["pre_target_revision"] = revision
        scrubbed.append(diagnostics._scrub_entry(entry, pseudo, {}, 1.0))

    operation_aliases = [entry["operation_id"] for entry in scrubbed]
    assert operation_aliases == [operation_aliases[0]] * 3
    assert operation_aliases[0] != operation
    assert scrubbed[0]["pre_target_revision"] != revision
    # DW-318: `source` is the same revision namespace — one SHA, one alias across
    # every merge kind and `pre_target_revision`. Ablation: drop the `source` rows
    # from `_JOURNAL_KIND_ALIAS_FIELDS` and the 40-hex value survives `scrub_json`.
    commit_alias = scrubbed[0]["pre_target_revision"]
    assert commit_alias.startswith("commit-")
    assert [entry["source"] for entry in scrubbed] == [commit_alias] * 3
    assert revision not in json.dumps(scrubbed), "LEAK: raw merge revision"
    assert any(ns == "operation" and original == operation for ns, original, _ in pseudo.entries())
    assert any(ns == "commit" and original == revision for ns, original, _ in pseudo.entries())


def test_stranded_bundle_story_keys_are_aliased_element_wise():
    """`sweep-inflight-stranded` carries a LIST of story keys, and a list of
    identifier-shaped strings is the one shape `scrub_json` passes through
    untouched — `scrub_json(["1-1-acme-auth"]) == ["1-1-acme-auth"]`, verbatim.

    So the plural field needs the same routing as the singular `story_key` beside
    it, which was already aliased: `_JOURNAL_KEYLIST_FIELDS` reduces a list
    element-wise, and the namespace selection has to send this one to `story` (not
    to `dw`, which is only `dw_ids`) or one dump would carry two different aliases
    for the same story. The epic lookup rides along, exactly as it does for `keys`.

    Ablation: drop `story_keys` from `_JOURNAL_KEYLIST_FIELDS` and the alias
    assertions redden with the raw keys coming back verbatim; flip the namespace
    selection back to `"story" if k == "keys" else "dw"` and the cross-field
    identity assertion reddens (a `dw-` alias for a story key).
    """
    other_key = "3.4-AcmeVaultRotation"
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    scrubbed = diagnostics._scrub_entry(
        {
            "ts": 2.0,
            "kind": "sweep-inflight-stranded",
            "story_keys": [STORY_KEY, other_key],
        },
        pseudo,
        {STORY_KEY: 1, other_key: 3},
        1.0,
    )
    # the SAME story, journalled singular by a neighbouring record, must resolve to
    # the same alias — that identity is the whole reason this is aliased not dropped
    singular = diagnostics._scrub_entry(
        {"ts": 3.0, "kind": "sweep-bundle-recovered", "story_key": STORY_KEY},
        pseudo,
        {STORY_KEY: 1},
        1.0,
    )

    assert scrubbed["story_keys"] == [singular["story_key"], scrubbed["story_keys"][1]]
    assert STORY_KEY not in scrubbed["story_keys"]
    assert other_key not in scrubbed["story_keys"]
    assert scrubbed["story_keys"][0] != scrubbed["story_keys"][1]
    # the epic lookup still applies: `Pseudonymizer.alias` prefixes a story alias
    # with `s<epic>`, so each element carries the epic it was looked up under —
    # drop the `epic=` argument from the keylist branch and both prefixes become a
    # bare `story-`
    assert [a.split("-")[0] for a in scrubbed["story_keys"]] == ["s1", "s3"]
    # …and nothing landed in the deferred-work namespace, which is where the old
    # `"story" if k == "keys" else "dw"` selection would have put both of them
    assert not [orig for ns, orig, _a in pseudo.entries() if ns == "dw"]

    rendered = json.dumps([scrubbed, singular])
    for canary in (STORY_KEY, other_key, *CANARIES):
        assert canary not in rendered, f"LEAK: {canary!r}"


def test_scalar_story_keys_fails_closed_instead_of_shipping_verbatim():
    """`_JOURNAL_KEYLIST_FIELDS` routing was gated on `isinstance(v, list)`, so a
    SCALAR value on one of those names fell straight through to `scrub_json` — which
    is the identity on an identifier-shaped string. `story_keys="1-1-acme-auth"` came
    back verbatim.

    Every producer passes a list today, so this is latent rather than live. That is
    the argument FOR closing it rather than against: the routing decision would
    otherwise rest on a survey of producers staying true, and the neighbouring
    `story_keys` row above is graded on lists only, so nothing would notice.

    Asserted on the raw value's ABSENCE, not on the presence key alone — a
    presence-key assertion passes for every reason a value could be missing,
    including the field never having been read.

    Ablation: restore the `and isinstance(v, list)` gate on the `elif` and the
    absence assertions redden with the raw key coming back."""
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    scrubbed = diagnostics._scrub_entry(
        {"ts": 2.0, "kind": "sweep-inflight-stranded", "story_keys": STORY_KEY},
        pseudo,
        {STORY_KEY: 1},
        1.0,
    )

    assert "story_keys" not in scrubbed, "the unknown-shaped value survived under its own name"
    assert scrubbed["story_keys_present"] is True
    rendered = json.dumps(scrubbed)
    assert STORY_KEY not in rendered
    for canary in CANARIES:
        assert canary not in rendered, f"LEAK: {canary!r}"


def test_adopted_bundle_dw_ids_alias_into_the_same_namespace_as_dw_ids():
    """`sweep-bundle-dwids-adopted` (DW-144) is the one record carrying TWO
    deferred-work id lists: `dw_ids`, routed by name, and `previous_dw_ids`, routed
    by KIND in `_JOURNAL_KIND_KEYLIST_FIELDS`. The kind-scoped table names a
    namespace per field, and picking the wrong one is silent — the field is still
    aliased, still element-wise, still nothing verbatim, so every canary sweep and
    the portability guard's routed/benign decision stay green while one ledger
    entry acquires TWO aliases and the record stops being readable as "these ids
    became those ids".

    So the namespace itself is what this grades, the way
    `test_stranded_bundle_story_keys_are_aliased_element_wise` grades `story_keys`'.
    The same id is journalled under `previous_dw_ids` here and under `dw_ids` on a
    neighbouring `sweep-bundle-closed`, and the two must resolve to ONE alias.

    Ablation: repoint the `previous_dw_ids` row from `"dw"` to `"story"` (or any
    other namespace) and the cross-field identity assertion reddens; delete the row
    and the ids come back verbatim."""
    carried, adopted = "DW-41", "DW-42"
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    scrubbed = diagnostics._scrub_entry(
        {
            "ts": 2.0,
            "kind": "sweep-bundle-dwids-adopted",
            "story_key": STORY_KEY,
            "previous_dw_ids": [carried],
            "dw_ids": [adopted],
        },
        pseudo,
        {STORY_KEY: 1},
        1.0,
    )
    # the SAME ledger entry, journalled as `dw_ids` by a neighbouring record: the
    # cross-field identity is the whole reason the previous ids are aliased into
    # `dw` rather than into a namespace of their own
    closed = diagnostics._scrub_entry(
        {"ts": 3.0, "kind": "sweep-bundle-closed", "story_key": STORY_KEY, "dw_ids": [carried]},
        pseudo,
        {STORY_KEY: 1},
        1.0,
    )

    assert scrubbed["previous_dw_ids"] == closed["dw_ids"]
    # ...and the two lists on the one record stay DISTINGUISHABLE, so the record is
    # still read as "these ids became those ids"
    assert scrubbed["previous_dw_ids"] != scrubbed["dw_ids"]
    assert all(a.startswith("dw-") for a in scrubbed["previous_dw_ids"] + scrubbed["dw_ids"])
    # nothing landed in the `story` namespace, which is where a mis-pointed row
    # would have put them — and where the epic-prefixed story aliases live
    assert [orig for ns, orig, _a in pseudo.entries() if ns == "story"] == [STORY_KEY]

    rendered = json.dumps([scrubbed, closed])
    for canary in (carried, adopted, STORY_KEY, *CANARIES):
        assert canary not in rendered, f"LEAK: {canary!r}"


def test_off_schema_preference_escalation_keys_are_collapsed_to_presence():
    """`engine._review_and_commit` splats `escalation.preference_escalations(rj)`
    into `journal.append`, and those entries come out of a session's own
    `result.json` — so an LLM chooses the journal FIELD NAMES. No by-name table can
    route a name nobody can enumerate, and `scrub_json` is the identity on an
    identifier-shaped scalar, so `customer="AcmeVault"` shipped byte-identical into
    a dump whose module docstring ends "the dump will be posted publicly".

    `_JOURNAL_KIND_SCHEMAS` declares the record to be `{type, severity, detail}` and
    collapses everything else on that kind. Both halves are graded here: the
    off-schema value must be GONE, and the declared fields must NOT be — a policy
    that flattened the whole record would pass an absence-only assertion while
    destroying the field the record is read for.

    ACCEPTED RESIDUAL, asserted so it stays honest rather than drifting: the key
    NAME still reaches the dump as `<name>_present`. That was decided on 2026-08-30
    over a name-free `unrouted_field_count` collapse; this row PINS it, so a future
    reader finds it recorded as a decision rather than re-discovering it as a bug.

    Ablation: drop the `preference-escalation` row from `_JOURNAL_KIND_SCHEMAS` and
    the `AcmeVault` absence assertions redden."""
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    scrubbed = diagnostics._scrub_entry(
        {
            "ts": 2.0,
            "kind": "preference-escalation",
            "story_key": STORY_KEY,
            "type": "preference",
            "severity": "MEDIUM",
            "detail": "CANARY_ESCALATION prose about " + PROPRIETARY,
            "customer": "AcmeVault",
        },
        pseudo,
        {STORY_KEY: 1},
        1.0,
    )

    # the off-schema key: collapsed, and its VALUE gone from the entry entirely
    assert "customer" not in scrubbed
    assert scrubbed["customer_present"] is True
    assert "AcmeVault" not in json.dumps(scrubbed), "LEAK: off-schema preference value"
    # the declared schema is NOT collapsed — these are why the record is read
    assert scrubbed["type"] == "preference"
    assert scrubbed["severity"] == "MEDIUM"
    # `detail` is in the schema but `_JOURNAL_DROP_FIELDS` reaches it first, which is
    # the intended precedence: a stricter table always wins over this one
    assert "detail" not in scrubbed and scrubbed["detail_present"] is True
    # the entry stays correlatable — the kind policy replaces the FALLBACK only, so
    # every routing rule above it still runs
    assert scrubbed["story_key"] != STORY_KEY and scrubbed["story_key"].startswith("s1-")

    rendered = json.dumps(scrubbed)
    for canary in (STORY_KEY, *CANARIES):
        assert canary not in rendered, f"LEAK: {canary!r}"


def test_self_minted_fields_survive_a_declared_schema_kind():
    """`Journal.append` stamps `log_task`/`log_pos` onto EVERY entry with
    `setdefault`, including one whose kind carries a declared schema. They are
    engine-authored, not LLM-authored, so the fail-closed arm must not touch them.

    It did: `log_pos` is outside `{type, severity, detail}`, so a real
    `preference-escalation` rendered `log_pos_present: true` and the pane-log byte
    offset was gone — on exactly the records an operator opens a dump to trace.
    `log_task` was never affected, since aliasing reaches it first; `log_pos` was the
    only casualty, which is why a test naming the pair would have stayed green.

    The exemption reads `journal.SELF_MINTED_FIELDS` rather than restating the pair,
    so it cannot drift from the `setdefault` calls that create the fields.

    Ablation: drop the `k not in SELF_MINTED_FIELDS` clause from `_scrub_entry`'s
    fail-closed arm and the integer assertion reddens with `log_pos_present`."""
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    scrubbed = diagnostics._scrub_entry(
        {
            "ts": 2.0,
            "kind": "preference-escalation",
            "log_task": STORY_KEY,
            "log_pos": 4096,
            "type": "preference",
            "customer": "AcmeVault",
        },
        pseudo,
        {STORY_KEY: 1},
        1.0,
    )

    # the byte offset survives as an INTEGER — the whole point of the exemption
    assert scrubbed["log_pos"] == 4096
    assert "log_pos_present" not in scrubbed
    # the pane-log task pointer is still aliased, not dropped and not raw
    assert scrubbed["log_task"] != STORY_KEY and scrubbed["log_task"].startswith("s1-")
    # ...while the LLM-authored key on the same record is still collapsed, so the
    # exemption did not widen into a general escape from the fail-closed arm
    assert "customer" not in scrubbed and scrubbed["customer_present"] is True

    rendered = json.dumps(scrubbed)
    for canary in (STORY_KEY, *CANARIES):
        assert canary not in rendered, f"LEAK: {canary!r}"


def test_decision_pending_question_is_dropped_not_scrubbed():
    """`sweep.py` journals `question=decision.question` on `decision-pending`, and it
    was declared benign. A MULTI-WORD question does collapse — but only by accident
    of `_IDENTIFIER_RE` forbidding spaces, which is not a property to route on. A
    ONE-TOKEN question is identifier-shaped and shipped verbatim.

    So it joins `detail`/`reason`/`blocker`/`suggestion`/`note` in
    `_JOURNAL_DROP_FIELDS`, under the same free-text rule. No user-facing surface
    loses the text: `tui/data.py`'s `decision_pending` reads the RAW journal on the
    operator's own machine, not this dump.

    The one-token case is the load-bearing one — grade the multi-word case alone and
    the row stays green with the routing deleted, because the fallback happens to
    redact it.

    Ablation: drop `question` from `_JOURNAL_DROP_FIELDS` and the one-token absence
    assertion reddens (the multi-word one does not — which is the point)."""
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    one_token = diagnostics._scrub_entry(
        {"ts": 2.0, "kind": "decision-pending", "dw_id": "DW-7", "question": "AcmeVault"},
        pseudo,
        {},
        1.0,
    )

    assert "question" not in one_token
    assert one_token["question_present"] is True
    assert "AcmeVault" not in json.dumps(one_token), "LEAK: one-token decision question"
    # the dw id beside it is untouched — it is the record's correlation handle
    assert one_token["dw_id"] == "DW-7"

    # an unset question still reports as absent rather than as set
    empty = diagnostics._scrub_entry(
        {"ts": 2.0, "kind": "decision-pending", "dw_id": "DW-7", "question": ""},
        pseudo,
        {},
        1.0,
    )
    assert empty["question_present"] is False

    rendered = json.dumps([one_token, empty])
    for canary in CANARIES:
        assert canary not in rendered, f"LEAK: {canary!r}"


def test_unreadable_line_is_counted_but_does_not_move_the_clock(tmp_path):
    """A journal with one unreadable line reports the reader-minted marker in
    `kind_histogram` — the loss is COUNTED on the dump an operator ships — while
    `first_ts`/`last_ts`/`duration_s` stay exactly what the real records say.

    That separation is the whole reason `unreadable_line_entry` carries no `ts`: the
    true write time of a torn line is unknowable, and a fabricated one would silently
    stretch or shift the run's measured duration. `summarize_journal` skips a
    `ts`-less entry for timestamps, so the omission is what keeps the clock honest.

    The marker is also an UNDECLARED kind here, which exercises `_scrub_entry`'s
    generic arm: it survives scrubbing intact rather than needing a routing row.

    Ablation: give `unreadable_line_entry` a `ts` of `time.time()` and the
    duration/last_ts assertions redden — verified."""
    (tmp_path / "journal.jsonl").write_text(
        '{"ts": 100.0, "kind": "run-start"}\n'
        "not json at all\n"
        '{"ts": 130.0, "kind": "run-complete"}\n',
        encoding="utf-8",
    )
    entries = Journal(tmp_path).entries()
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    summary = diagnostics.summarize_journal(entries, pseudo, {}, cap=10)

    assert summary.total_entries == 3
    assert summary.kind_histogram[UNREADABLE_LINE_KIND] == 1
    assert summary.first_ts == 100.0
    assert summary.last_ts == 130.0
    assert summary.duration_s == 30.0

    scrubbed = next(e for e in summary.entries if e["kind"] == UNREADABLE_LINE_KIND)
    assert "ts_offset" not in scrubbed  # no timestamp to offset from
    assert scrubbed["bytes"] == len("not json at all")


def test_summarize_journal_counts_plugin_hook_errors(tmp_path):
    """The plugin-errors total counts both failure kinds the plugin layer journals:
    `plugin-error` and the hook bus's `plugin-hook-error` (#779). Counting only the
    first read 0 plugin errors beside a histogram showing plugin-hook-error=1."""
    (tmp_path / "journal.jsonl").write_text(
        '{"ts": 100.0, "kind": "plugin-error"}\n'
        '{"ts": 110.0, "kind": "plugin-hook-error"}\n'
        '{"ts": 120.0, "kind": "plugin-hook-error"}\n',
        encoding="utf-8",
    )
    entries = Journal(tmp_path).entries()
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    summary = diagnostics.summarize_journal(entries, pseudo, {}, cap=10)

    assert summary.plugin_error_count == 3


def test_structure_is_preserved(project):
    run_dir = _seed_run(project.project)
    diag, _pseudo, _combined = _render_all([run_dir])
    (run,) = diag.runs
    assert run.n_tasks == 1
    assert run.journal.kind_histogram["story-escalated"] == 1
    assert run.journal.escalation_count == 1
    assert run.phase_histogram["escalated"] == 1
    assert run.session_tally.by_status == {"completed": 1, "stalled": 1}
    # token totals equal the one session's usage (the other session has none)
    assert run.token_totals["input_tokens"] == 100
    assert run.token_totals["total"] == 160
    # both units, so a bundle reader isn't left recomputing the weighted figure
    # the budgets actually judged (#129): 100 + 50 + round(10 * 0.1)
    assert run.token_totals["weighted"] == 151
    assert run.tasks[0].tokens["weighted"] == 151
    # logs file group reports a nonzero size but no path/content (covered above)
    logs = next(g for g in run.files if g.category == "logs")
    assert logs.count == 1 and logs.total_bytes > 0 and logs.total_lines == 2
    # high-risk policy keys reduced, not leaked
    assert run.policy["adapter"]["extra_args_count"] == 2
    assert run.policy["scm"]["commit_message_template_set"] is True
    assert run.policy["plugins"]["settings"] == ["unity"]
    assert run.plugin_shared_keys == 1


def test_unknown_future_field_is_safe_by_default(project):
    run_dir = _seed_run(
        project.project,
        extra_journal=[("future-event", {"secret_field": "CANARY_FUTURE long prose detail"})],
    )
    _diag, _pseudo, combined = _render_all([run_dir])
    assert "CANARY_FUTURE" not in combined
    assert "future-event" in combined  # the kind itself is structural


def test_all_runs_scope(project):
    a = _seed_run(project.project, run_id="20260627-120000-aaaa")
    b = _seed_run(project.project, run_id="20260627-130000-bbbb")
    diag, _pseudo, _combined = _render_all([a, b])
    assert len(diag.runs) == 2


def test_legend_reverses_locally_but_never_ships(project):
    run_dir = _seed_run(project.project)
    pseudo = sanitize.Pseudonymizer()
    diag = diagnostics.collect([run_dir], pseudo=pseudo, project=ANY_PROJECT)
    combined = diagnostics.render_markdown(diag, pseudo=pseudo) + diagnostics.render_json(
        diag, pseudo=pseudo
    )
    legend = pseudo.legend()
    # the legend maps an alias back to the real story key (local convenience)...
    assert STORY_KEY in legend.values()
    # ...but the real key never appears in the shipped dump
    assert STORY_KEY not in combined
    assert PROPRIETARY not in combined


def test_unreadable_run_does_not_crash(project):
    run_dir = project.project / ".bmad-loop" / "runs" / "20260627-120000-cccc"
    run_dir.mkdir(parents=True)
    (run_dir / "state.json").write_text("{ this is not valid json")
    pseudo = sanitize.Pseudonymizer()
    diag = diagnostics.collect([run_dir], pseudo=pseudo, project=ANY_PROJECT)
    assert len(diag.runs) == 1
    assert diag.runs[0].warnings  # flagged as unreadable
    # still renders without raising
    diagnostics.render_markdown(diag, pseudo=pseudo)


# ------------------------------------------------------ backstop repair (#186)


def _seed_routing_gap(project):
    """A run whose journal carries a real story key in an UNLISTED field — the
    _scrub_entry else-branch gap: identifier-shaped, so scrub_json passes it
    verbatim while its aliased twin put the original into the legend."""
    return _seed_run(
        project.project,
        extra_journal=[("custom-event", {"mystery_ref": STORY_KEY})],
    )


def test_routing_gap_is_repaired_end_to_end(project):
    run_dir = _seed_routing_gap(project)
    pseudo = sanitize.Pseudonymizer()
    diag = diagnostics.collect([run_dir], pseudo=pseudo, project=ANY_PROJECT)
    reps: list[tuple[str, int]] = []
    js = diagnostics.render_json(diag, pseudo=pseudo, repairs=reps)  # must not raise
    alias = next(a for ns, orig, a in pseudo.entries() if orig == STORY_KEY)
    assert STORY_KEY not in js
    assert alias in js
    # the repair is disclosed in the dump itself and reported to the caller
    assert json.loads(js)["backstop_repairs"] == {f"story:{alias}": 1}
    assert reps == [(f"story:{alias}", 1)]
    for canary in CANARIES:
        assert canary not in js, f"LEAK after repair: {canary!r}"


def test_render_json_keys_are_sorted(project):
    """`sort_keys=True` keeps two dumps diffable. Only object_pairs_hook can see
    key ORDER — json.loads into a dict preserves insertion order, so a plain
    round-trip cannot detect the flag being dropped."""
    run_dir = _seed_run(project.project)
    pseudo = sanitize.Pseudonymizer()
    diag = diagnostics.collect([run_dir], pseudo=pseudo, project=ANY_PROJECT)
    js = diagnostics.render_json(diag, pseudo=pseudo)

    def hook(pairs):
        keys = [k for k, _ in pairs]
        assert keys == sorted(keys), f"object keys not sorted: {keys}"
        return dict(pairs)

    json.loads(js, object_pairs_hook=hook)


def test_no_repairs_on_fully_routed_run(project):
    """The canonical seeded run needs ZERO repairs — the repair path must never
    silently normalize a new per-field routing gap (CI keeps catching them)."""
    run_dir = _seed_run(project.project)
    pseudo = sanitize.Pseudonymizer()
    diag = diagnostics.collect([run_dir], pseudo=pseudo, project=ANY_PROJECT)
    reps: list[tuple[str, int]] = []
    md = diagnostics.render_markdown(diag, pseudo=pseudo, repairs=reps)
    js = diagnostics.render_json(diag, pseudo=pseudo, repairs=reps)
    assert reps == []
    assert "Backstop repairs" not in md
    assert "backstop_repairs" not in js


def test_leakdetected_is_the_shared_sanitize_exception():
    """The re-export must stay importable as diagnostics.LeakDetected — cli.py's
    except clause resolves it here, and ruff's F401 autofix deletes a bare
    re-export (the noqa carries it; this pin catches the regression)."""
    assert diagnostics.LeakDetected is sanitize.LeakDetected


def test_repair_note_is_inside_verified_bytes(project):
    """The disclosure appended after repair is itself covered by the self-check."""
    run_dir = _seed_routing_gap(project)
    pseudo = sanitize.Pseudonymizer()
    diag = diagnostics.collect([run_dir], pseudo=pseudo, project=ANY_PROJECT)
    js = diagnostics.render_json(diag, pseudo=pseudo)
    extras = [(orig, f"{ns}:{alias}") for ns, orig, alias in pseudo.entries()]
    assert sanitize.assert_no_leak(js, extra=extras) == []


# ---- JSON-encoding fidelity of the guard (regression: #195 dropped the second render) ----
#
# Until `--json` became a pure document, EVERY dump was rendered to markdown too,
# and that raw-text pass is what actually caught these two. Once JSON mode stopped
# calling render_markdown, the JSON render became the only guard — and json.dumps
# is not a faithful carrier of the bytes assert_no_leak matches on: it doubles
# backslashes, and by default escapes non-ASCII to \uXXXX. Both evasions were live.
#
# These inject at the render boundary (the collector would scrub such a value long
# before it got here, which is exactly why the escape only ever bites on a routing
# gap — the case the backstop exists for). Everything downstream of _to_jsonable is
# the real path: real json.dumps options, real _guard, real fail-closed behavior.


def _render_json_over(monkeypatch, payload, *, pseudo=None):
    monkeypatch.setattr(diagnostics, "_to_jsonable", lambda _d: payload)
    return diagnostics.render_json(object(), pseudo=pseudo)


def test_json_escaped_windows_home_path_still_fails_closed(monkeypatch):
    """json.dumps doubles the separator: `C:\\Users\\x` serializes as `C:\\\\Users\\\\x`.
    A guard anchored on the raw form alone matched nothing and emitted the path."""
    with pytest.raises(diagnostics.LeakDetected) as exc:
        _render_json_over(monkeypatch, {"spec_file": r"C:\Users\alice\proj\story.md"})
    assert "absolute-home-path" in exc.value.rules
    # the POSIX form must keep firing too — the fix widened the rule, not moved it
    with pytest.raises(diagnostics.LeakDetected) as exc:
        _render_json_over(monkeypatch, {"spec_file": "/home/alice/proj/story.md"})
    assert "absolute-home-path" in exc.value.rules


def test_non_ascii_sensitive_value_reaches_the_guard(monkeypatch):
    """With the default ensure_ascii=True the value is escaped to `caf\\u00e9-user`,
    which matches no rule — yet json.loads hands the consumer back the original.
    The document a consumer parses is therefore what must be asserted on."""
    pseudo = sanitize.Pseudonymizer()
    original = "café-user"
    alias = pseudo.alias(original, ns="story", epic=1)

    rendered = _render_json_over(monkeypatch, {"mystery_ref": original}, pseudo=pseudo)

    # what a consumer actually receives — the escape hid the leak from `in rendered`
    assert json.loads(rendered)["mystery_ref"] == alias
    assert original not in rendered
    assert json.loads(rendered)["backstop_repairs"] == {f"story:{alias}": 1}


def test_markdown_sweep_unknown_key_fails_closed_before_the_backstop(project):
    """An unknown key on a Markdown sweep kind never reaches the egress backstop
    with its VALUE: the declared schema collapses it to `<name>_present` in the
    collector, so an identifier-shaped value — the one shape `scrub_json` ships
    verbatim — is gone before the block is serialized, and the backstop has nothing
    to repair. The key NAME still ships, suffixed, as the table's disclosed
    residual; the suffix also puts it past the backstop's standalone match, which
    is why the collector, not the backstop, has to be the guard here.

    Driven through the real collector and render, not `_scrub_entry`, because the
    claim is about what the pasted block contains.

    Ablation: drop `sweep-ledger-commit-clean` from `_JOURNAL_KIND_SCHEMAS` and
    `AcmeVault` reaches the block byte-identical."""
    run_dir = _seed_run(project.project)
    original = "café-user"
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    Journal(run_dir).append(
        "sweep-ledger-commit-clean", file="deferred-work.md", **{original: "AcmeVault"}
    )
    diag = diagnostics.collect([run_dir], pseudo=pseudo, project=project.project)
    [entry] = [e for e in diag.runs[0].journal.entries if e["kind"] == "sweep-ledger-commit-clean"]
    assert entry[f"{original}_present"] is True
    assert original not in entry
    repairs: list[tuple[str, int]] = []

    rendered = diagnostics.render_markdown(diag, pseudo=pseudo, repairs=repairs)

    [block] = re.findall(r"```json\n(.*?)\n```", rendered, flags=re.DOTALL)
    [published] = json.loads(block)
    assert published[f"{original}_present"] is True
    assert "AcmeVault" not in block, "LEAK: off-schema value reached the Markdown block"
    assert published["file"] == "deferred-work.md"
    assert repairs == []  # nothing left for the backstop to repair
    assert "Backstop repairs" not in rendered


@pytest.mark.parametrize(
    "kind, declared",
    [
        ("sweep-ledger-commit", {"message": "m", "commit": "a" * 40, "file": "deferred-work.md"}),
        ("sweep-ledger-commit-clean", {"message": "m", "file": "decisions.json"}),
        (
            "sweep-ledger-commit-refused",
            {"message": "m", "file": "deferred-work.md", "refuse_cause": "target-absent"},
        ),
        (
            "sweep-ledger-commit-unavailable",
            {"message": "m", "repo": HOME_PATH, "error": "fatal", "file": "deferred-work.md"},
        ),
        (
            "sweep-ledger-commit-withheld",
            {
                "message": "m",
                "file": "deferred-work.md",
                "reason": "ledger-in-doubt",
                "dw_ids": ["DW-7"],
            },
        ),
        ("sweep-repeat-done", {"cycles": 2, "reason": "no-open", "stop_cause": "no-open"}),
        (
            "sweep-bundles-withheld",
            {
                "cycle": 3,
                "bundles_not_run": 2,
                "reason": "ledger-unreadable",
                "story_keys": [STORY_KEY],
            },
        ),
        (
            "engine-ledger-commit",
            {"story_key": STORY_KEY, "site": "review", "commit": "a" * 40, "added": True},
        ),
        (
            "engine-ledger-commit-failed",
            {"story_key": STORY_KEY, "site": "dev", "error": "fatal"},
        ),
        (
            "engine-ledger-commit-refused",
            {
                "story_key": STORY_KEY,
                "site": "defer",
                "refuse_cause": "target-unreadable",
                "error": "fatal",
            },
        ),
    ],
)
def test_an_unrouted_field_on_a_markdown_sweep_kind_fails_closed(kind, declared):
    """The ten kinds `render_markdown` prints as a JSON block carry a declared
    schema, so a field a future producer adds WITHOUT routing collapses to a
    presence marker instead of riding `scrub_json` into the pasted dump. Graded
    both ways, as the `preference-escalation` row is: the off-schema value is GONE
    and the declared identity fields (`file`, `refuse_cause`, `stop_cause`,
    `cycles`, `cycle`, `bundles_not_run`, `site`, `added`) are NOT — a schema that flattened the
    record would pass an absence-only assertion while destroying what the block is
    rendered for.

    Ablation: drop `kind`'s row from `_JOURNAL_KIND_SCHEMAS` and the `AcmeVault`
    absence assertion reds — `scrub_json` is the identity on that string."""
    pseudo = sanitize.Pseudonymizer(salt=b"fixed")
    scrubbed = diagnostics._scrub_entry(
        {"ts": 2.0, "kind": kind, **declared, "customer": "AcmeVault"}, pseudo, {}, 1.0
    )

    assert "customer" not in scrubbed
    assert scrubbed["customer_present"] is True
    assert "AcmeVault" not in json.dumps(scrubbed), "LEAK: off-schema sweep value"
    for name in (
        "file",
        "refuse_cause",
        "stop_cause",
        "cycles",
        "cycle",
        "bundles_not_run",
        "site",
        "added",
    ):
        if name in declared:
            assert scrubbed[name] == declared[name]
    for name in ("message", "repo", "error", "reason"):
        if name in declared:
            assert name not in scrubbed and scrubbed[f"{name}_present"] is True
    if "commit" in declared:
        assert scrubbed["commit"].startswith("commit-")
    if "dw_ids" in declared:
        # the keylist route runs ahead of the schema: aliased, never collapsed
        assert len(scrubbed["dw_ids"]) == 1 and "DW-7" not in json.dumps(scrubbed)
    if "story_keys" in declared:
        # same precedence for the story-key list on `sweep-bundles-withheld`
        assert len(scrubbed["story_keys"]) == 1 and STORY_KEY not in json.dumps(scrubbed)
    if "story_key" in declared:
        assert scrubbed["story_key"].startswith("story-")
        assert STORY_KEY not in json.dumps(scrubbed)


def test_env_tmux_version_folds_a_multi_line_probe(monkeypatch):
    """tmux_version is a scalar JSON field. Pre-fold (#321), a two-line probe
    hit scrub_text's line cap, whose "(N more lines redacted)" marker line
    re-introduced the very newline the cap was meant to remove."""
    from bmad_loop.adapters import multiplexer as mux_mod

    class _TwoLineMux:
        def version(self):
            return "tmux 3.3.7\npsmux 3.3.7"

    monkeypatch.setattr(mux_mod, "get_multiplexer", lambda: _TwoLineMux())

    env = diagnostics.collect_env(ANY_PROJECT)
    assert env.tmux_version == "tmux 3.3.7; psmux 3.3.7"
    assert env.multiplexer == "_TwoLineMux"


def test_env_tmux_version_stays_bounded(monkeypatch):
    """Nothing between here and the rendered dump bounds this field — asdict,
    json.dumps and sanitize.guard all pass it through — and scrub_text's cap
    only ever counted lines, so the fold owns the bound (#321)."""
    from bmad_loop.adapters import multiplexer as mux_mod

    class _ChattyMux:
        def version(self):
            return "tmux 3.3.7\n" + "\n".join("build detail " + "y" * 40 for _ in range(20))

    monkeypatch.setattr(mux_mod, "get_multiplexer", lambda: _ChattyMux())

    env = diagnostics.collect_env(ANY_PROJECT)
    assert env.tmux_version is not None
    assert len(env.tmux_version) == mux_mod.VERSION_MAX_CHARS
    assert "\n" not in env.tmux_version
    assert env.tmux_version.startswith("tmux 3.3.7")


def test_env_tmux_version_is_redacted_before_it_is_cut(monkeypatch):
    """The scrub runs on the whole probe, not on what survives the fold.

    The home path has to *straddle* the cut for this to mean anything: a probe
    that fits under the bound passes whichever way round the two run. Padded so
    the cut lands inside the path, folding first leaves a fragment `redact_home`
    can no longer match — and its `~` never appears, which is what discriminates
    the orders. `home not in ...` alone does not: the fragment isn't the whole
    path either.
    """
    from bmad_loop.adapters import multiplexer as mux_mod

    # A fixed home, not the host's: the padding below is arithmetic against its
    # length, and CI's home differs per runner. expanduser reads HOME on POSIX
    # and USERPROFILE on Windows, so set both (tests/test_sanitize.py does too).
    home = "/private/bmad-loop-home"
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("USERPROFILE", home)
    lead = "tmux 3.3.7 "
    pad = lead + "x" * (mux_mod.VERSION_MAX_CHARS - len(lead) - 3)

    class _HomeyMux:
        def version(self):
            return f"{pad}{home}/src/tmux"

    monkeypatch.setattr(mux_mod, "get_multiplexer", lambda: _HomeyMux())

    env = diagnostics.collect_env(ANY_PROJECT)
    assert env.tmux_version is not None
    assert env.tmux_version.endswith("…")  # the cut really fired
    assert home not in env.tmux_version
    assert "~" in env.tmux_version  # redaction saw the whole path, then the cut


def test_non_ascii_survives_the_utf8_round_trip(tmp_path, monkeypatch):
    """ensure_ascii=False emits real non-ASCII, so confirm the document still
    round-trips through the encoding the CLI writes it with."""
    rendered = _render_json_over(monkeypatch, {"note": "café — naïve ✓"})
    path = tmp_path / "diag.json"
    path.write_text(rendered, encoding="utf-8")  # exactly what cmd_diagnose --out does
    assert json.loads(path.read_text(encoding="utf-8"))["note"] == "café — naïve ✓"


# --------------------------------------------- the out-of-tree events channel


def _seed_bare_run(project_dir, run_id="20260812-090000-bbbb"):
    """A run dir with just enough state to collect: this test family is about
    WHERE `summarize_files` looks, not about the canary sweep."""
    run_dir = project_dir / ".bmad-loop" / "runs" / run_id
    save_state(
        run_dir,
        RunState(
            run_id=run_id,
            project=str(project_dir),
            started_at="2026-08-12T09:00:00",
            run_type="story",
        ),
    )
    return run_dir


def _events_group(run_dir, project_dir):
    diag = diagnostics.collect(
        [run_dir], pseudo=sanitize.Pseudonymizer(), project=Path(project_dir)
    )
    return next((g for g in diag.runs[0].files if g.category == "events"), None)


def _write_events(events_dir, n, *, prefix=""):
    events_dir.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        (events_dir / f"{prefix}17550000{i}-t-Stop.json").write_text("{}", encoding="utf-8")


def test_events_are_counted_at_the_out_of_tree_state_root(project, tmp_path, monkeypatch):
    """#494: the events channel left the project tree for the user state root, and
    `_FILE_CATEGORIES` listed "events" as a run-dir-relative name. That made the
    group VANISH silently rather than redden — the `is_dir()` guard turns a
    category with no directory into a no-op, so the dump simply stopped mentioning
    events at all, on exactly the runs a maintainer reads a dump to understand.

    The count is derived through the real `collect` path, not by handing
    `summarize_files` the directory: what has to hold is that a collector given
    only a run dir finds the channel, and the derivation (from the run's OWN
    recorded project and id) is the part that can break.

    Ablation guard: making `_events_dir` return None, or dropping the primary from
    `_category_roots`, makes this FAIL on the count."""
    from bmad_loop import envvars, runs

    monkeypatch.setenv(envvars.STATE_DIR, str(tmp_path / "state"))
    run_dir = _seed_bare_run(project.project)
    _write_events(runs.events_dir_for(project.project, run_dir.name), 3)

    group = _events_group(run_dir, project.project)
    assert group is not None and group.count == 3
    assert group.total_bytes > 0
    # The in-tree location is genuinely empty — the count above came from the
    # state root, not from a legacy directory a fixture happened to create.
    assert not (run_dir / "events").exists()


def test_legacy_in_tree_events_still_counted_and_summed_with_the_primary(
    project, tmp_path, monkeypatch
):
    """Both roots are live at once. The hook relay is COPIED into the project by
    `init`, so an upgraded orchestrator routinely drives sessions whose relay
    predates the move and still writes in-tree; `SignalWatcher` dual-polls for
    exactly that reason. A dump that counted only the primary would report zero
    for such a session, which is the same blind spot in a different place.

    Ablation guard: dropping the legacy root from `_category_roots` makes this
    FAIL (2 instead of 5)."""
    from bmad_loop import envvars, runs

    monkeypatch.setenv(envvars.STATE_DIR, str(tmp_path / "state"))
    run_dir = _seed_bare_run(project.project)
    _write_events(runs.events_dir_for(project.project, run_dir.name), 3, prefix="new-")
    _write_events(run_dir / "events", 2, prefix="old-")

    group = _events_group(run_dir, project.project)
    assert group is not None
    # ONE group, summed — the schema-versioned payload shape does not split.
    assert group.count == 5


def test_events_degrade_to_the_legacy_root_when_the_state_root_is_underivable(
    project, tmp_path, monkeypatch
):
    """A dump is routinely read on a machine that did not produce the run, and the
    state root is a HOST fact. `runs.state_root()` raises rather than guessing when
    no candidate answers (it is a write path); observation must not inherit that —
    the events count is worth losing, the dump is not.

    Ablation guard: narrowing `_events_dir`'s except clause so the raise escapes
    makes this FAIL — and the way it fails is the point. `collect` catches per
    run, so the escape does not crash the dump; it demotes the WHOLE run to
    `_unreadable_run`, losing its tasks, journal and every other file group to a
    host fact that has nothing to do with the run. Silent, and far worse than the
    count this degradation gives up."""
    from bmad_loop import envvars, runs

    run_dir = _seed_bare_run(project.project)
    _write_events(run_dir / "events", 2)
    monkeypatch.delenv(envvars.STATE_DIR, raising=False)
    monkeypatch.setattr(runs, "state_root", _raise_no_state_root)

    group = _events_group(run_dir, project.project)
    assert group is not None and group.count == 2


def _raise_no_state_root():
    from bmad_loop.runs import StateRootError

    raise StateRootError("no state root on this host")


def test_state_root_path_is_redacted_in_the_dump(project, tmp_path, monkeypatch):
    """#494 put a control-plane directory under the user's home, and every home is
    an egress hazard: `/home/<user>/.local/state/bmad-loop/...` and
    `C:\\Users\\<user>\\AppData\\Local\\bmad-loop\\state\\...` both name a real
    person. The dump only ever *stats* that directory, so no field carries it
    today — this pins the two backstops that must hold if one ever does.

    Both spellings are asserted on ONE host on purpose: `_ABS_HOME_RE` is
    platform-independent by construction (a Windows-shaped path is diagnosed on
    POSIX whenever a Windows run's dump is read on Linux), and a rule that only
    fired on its native platform would pass CI on the runner that never sees it.
    Neither uses the host's own home, which `redact_home` would rewrite to `~`
    before the rule was ever consulted — that would prove the wrong mechanism."""
    monkeypatch.setenv("BMAD_LOOP_STATE_DIR", str(tmp_path / "state"))
    posix_root = "/home/canaryoperator/.local/state/bmad-loop/9f1c2d3e4a5b6c7d/r/events"
    win_root = r"C:\Users\canaryoperator\AppData\Local\bmad-loop\state\9f1c2d3e4a5b6c7d\r\events"

    # The realistic vector: an unknown journal field. Unknown fields fall to
    # `scrub_json`, so this half proves per-field routing catches the path.
    for i, planted in enumerate((posix_root, win_root)):
        run_dir = _seed_bare_run(project.project, run_id=f"20260812-09000{i}-cccc")
        Journal(run_dir).append("events-routed", events_dir=planted)
        _diag, _pseudo, combined = _render_all([run_dir])
        assert planted not in combined
        assert "canaryoperator" not in combined

    # And this half proves the egress guard would have refused the path anyway —
    # which is what actually covers a field nobody has written yet. It runs LAST
    # and in its own loop: `_render_json_over` leaves `_to_jsonable` monkeypatched
    # for the rest of the test, so a later `_render_all` would re-render this
    # payload instead of its own run.
    for planted in (posix_root, win_root):
        with pytest.raises(diagnostics.LeakDetected) as exc:
            _render_json_over(monkeypatch, {"events_dir": planted})
        assert "absolute-home-path" in exc.value.rules


# ------------------------------------- the _scrub_policy key invariant (#202)
#
# `_scrub_policy` emits dict KEYS verbatim (the else-branch passthrough), unlike
# `sanitize._scrub`, which scrubs keys as well as values. That is safe only while
# no policy section is a free-keyed table. These pin the invariant so the rule is
# discoverable from a failure rather than only from the comment beside the code.


def _policy_free_keyed_fields(dc, prefix="", seen=frozenset()):
    """Dotted paths of every Mapping-typed field in ``dc``'s dataclass tree.

    `policy.py` uses `from __future__ import annotations`, so `field.type` is a
    STRING and only `typing.get_type_hints` gives back a comparable type."""
    if dc in seen:  # defensive: the policy tree is a DAG today, not a cycle
        return
    seen = seen | {dc}
    hints = typing.get_type_hints(dc)
    for fld in dataclasses.fields(dc):
        yield from _classify_policy_type(hints[fld.name], f"{prefix}{fld.name}", seen)


def _classify_policy_type(tp, path, seen):
    """Walk one resolved annotation, yielding ``path`` when it is a free-keyed
    table. `get_origin` covers the subscripted `dict[str, X]` case; the bare
    `dict`/`Mapping` case falls through to `tp` itself."""
    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if origin in (typing.Union, types.UnionType):
        for arg in args:
            yield from _classify_policy_type(arg, path, seen)
        return
    base = origin or tp
    if isinstance(base, type) and issubclass(base, Mapping):
        # A free-keyed table: report it and stop. Descending into its value type
        # would report the same field twice for `dict[str, dict[str, Any]]`.
        yield path
        return
    if dataclasses.is_dataclass(base):
        yield from _policy_free_keyed_fields(base, f"{path}.", seen)
        return
    for arg in args:  # tuple[X, ...] / list[X] could nest a policy dataclass
        yield from _classify_policy_type(arg, f"{path}[]", seen)


def test_no_policy_section_has_a_free_keyed_table():
    """The invariant `_scrub_policy`'s key passthrough rests on: no policy section
    is a free-keyed table, so every key in a diagnose dump is a compile-time field
    name rather than user data. `plugins.settings` is the sole exception and is
    intercepted by `_POLICY_KEYSET_KEYS` before it can reach the passthrough.

    This walks the field TYPES, and that is the load-bearing half of the pair. A
    newly added free-keyed section — `adapter.overrides: dict[str, str]` keyed by
    binary path, say — defaults to an EMPTY dict, so `Policy().to_dict()` yields
    none of its keys and the value-level twin
    (`test_every_policy_snapshot_key_is_identifier_shaped`) stays green while the
    hazard is live. At declaration time the type is the only evidence there is,
    and this test is what reads it.

    The assertion is an EXACT set rather than a subset for the same reason: a
    subset check is satisfied by a tree that grew a table, which is precisely the
    event it would exist to catch.

    When this fails, a new table was added. Either route it through
    `_POLICY_KEYSET_KEYS` / `_POLICY_COUNT_KEYS` in `diagnostics.py` so its keys
    are reduced before they ship, or establish that its keys cannot carry user
    data. Do not simply widen the expected set (#202)."""
    assert set(_policy_free_keyed_fields(Policy)) == {"plugins.settings"}


def test_every_policy_snapshot_key_is_identifier_shaped():
    """Every key the policy snapshot actually ships is a machine slug, never PII
    — the value-level companion to the type-level check above (#202)."""
    offenders: list[str] = []

    def walk(obj, path):
        if isinstance(obj, dict):
            for key, value in obj.items():
                if not sanitize.looks_like_identifier(str(key)):
                    offenders.append(f"{path}.{key}")
                walk(value, f"{path}.{key}")
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                walk(item, f"{path}[]")

    # Belt to `test_no_policy_section_has_a_free_keyed_table`'s braces: this
    # catches a field NAME that is not slug-shaped, where a leading-underscore
    # private field is the realistic case (`sanitize._IDENTIFIER_RE` requires the
    # first character to be alphanumeric). It cannot catch an empty-by-default
    # free-keyed table — there are no keys to walk — which is why the type-level
    # test is the load-bearing one and this cannot replace it.
    walk(Policy().to_dict(), "policy")
    assert offenders == []


def test_scrub_policy_passes_unknown_section_keys_verbatim():
    """Characterization of the else-branch: an unknown section's keys are emitted
    VERBATIM — even a home path — while `sanitize.scrub_json` redacts the same key.

    This pins the CURRENT, deliberate behavior (field names are the point of the
    snapshot, and redacting them would cost the reader the dump's whole index) and
    is the exact hazard `test_no_policy_section_has_a_free_keyed_table` guards. It
    is not an endorsement: if `_scrub_policy` is ever changed to scrub keys, this
    test is expected to change with it rather than to stand in the way (#202).

    The passthrough is KEYS ONLY, and the value row below is what says so."""
    snapshot = {"future": {HOME_PATH: {"model": HOME_PATH}}}
    scrubbed = diagnostics._scrub_policy(snapshot)
    assert list(scrubbed["future"]) == [HOME_PATH]
    # Keys only. An unknown section's VALUES still go through the standard gate,
    # so the same home path IS redacted one level down. This row is load-bearing
    # against the shape of fix a reader reaches for when they want the keys kept:
    # flattening the else-branch's `_scrub_policy(value)` recursion to a bare
    # `value` keeps every other assertion here green while turning the whole
    # branch into a leak, so without it this test would characterize one.
    assert scrubbed["future"][HOME_PATH]["model"] == "<redacted:str>"
    # The contrast that makes the passthrough a deliberate divergence rather than
    # an oversight: the shared value gate would not have let this key through.
    assert HOME_PATH not in sanitize.scrub_json(snapshot)["future"]


# The pure guard-mechanics tests (hard-rule refusal, repair tally, cyclic
# termination) live in tests/test_sanitize.py since #199 made guard shared API;
# this file keeps the integration surface: real collectors, real renders.


# --------------------------------------------- the verifier stream store


def test_verify_streams_are_counted_but_never_read(project, tmp_path):
    """`verify/` is stat-only: its SIZE is the diagnostic, its contents are not.

    The store can be one of the larger things in a run dir — `stream_capture_kb`
    defaults to 256 KiB per stream, so up to 512 KiB per command per attempt, with
    no GC behind it yet — so a dump that omits it cannot show the retention or
    disk-usage problem a maintainer opens a dump to find. It is equally the one
    category that must never be READ into the output: retained verifier output is
    a build's own stdout/stderr and may carry anything the project's test suite
    prints.

    Ablation guard: drop `VERIFY_DIR` from `_FILE_CATEGORIES` and the group is
    None — the `is_dir()` guard makes an unregistered category vanish silently
    rather than redden, which is exactly how this was missed. Verified.
    """
    run_dir = _seed_bare_run(project.project)
    verify_dir = run_dir / "verify"
    verify_dir.mkdir(parents=True, exist_ok=True)
    secret = "SUPER-SECRET-BUILD-OUTPUT-DO-NOT-EMIT"
    (verify_dir / "verify-1-1-a-dev-1-1-0.stdout.log").write_text(secret, encoding="utf-8")
    (verify_dir / "verify-1-1-a-dev-1-1-0.stderr.log").write_text("err", encoding="utf-8")

    diag = diagnostics.collect(
        [run_dir], pseudo=sanitize.Pseudonymizer(), project=Path(project.project)
    )
    group = next((g for g in diag.runs[0].files if g.category == "verify"), None)

    assert group is not None, "verify/ is not registered as a diagnostic category"
    assert group.count == 2
    assert group.total_bytes == len(secret) + len("err")

    # the half that matters as much as the count: the dump STATS, never reads
    assert secret not in diagnostics.render_markdown(diag)
    assert secret not in diagnostics.render_json(diag)


@pytest.mark.skipif(
    sys.platform == "win32", reason="planting a directory symlink needs privilege on win32"
)
def test_a_redirected_verify_root_is_not_counted_as_this_runs_output(project, tmp_path):
    """A planted redirect at `verify/` must not make `diagnose` report someone
    else's tree as this run's retained verifier output.

    `summarize_files` admits a category root on `root.is_dir()`, which FOLLOWS a
    link, and then walked it with `rglob("*")`. Measured before the fix: two files
    and 3100 bytes from outside the run, attributed to this run. Registering
    `verify/` as a category — the fix for the earlier "invisible store" gap — is
    what put a session-plantable directory on that traversal at all; every other
    category root is engine-created, which is why the hole opened here and not
    years ago.

    Ablation: walk the root with `rglob("*")` again and the group comes back
    naming the target's count and bytes. Verified.
    """
    run_dir = _seed_bare_run(project.project)
    outside = tmp_path / "somewhere-else"
    outside.mkdir()
    (outside / "a.bin").write_bytes(b"a" * 3000)
    (outside / "b.bin").write_bytes(b"b" * 100)
    (run_dir / "verify").symlink_to(outside, target_is_directory=True)

    diag = diagnostics.collect(
        [run_dir], pseudo=sanitize.Pseudonymizer(), project=Path(project.project)
    )
    group = next((g for g in diag.runs[0].files if g.category == "verify"), None)

    assert group is None  # nothing of ours is in there, so there is nothing to report
    assert (outside / "a.bin").is_file()  # and the dump did not touch what it found


# ---------------------------------------------------- planted non-regular files
#
# `summarize_files` walks with `walk_files_unlinked`, and `os.walk` reports every
# NON-DIRECTORY entry — FIFOs and symlinks included. The `is_file()` guard the old
# `rglob` loop carried came off with that switch, and the `logs` arm OPENS what it
# counts. Four ablation axes, and each reddens exactly one test below — the
# loop's `S_ISREG` inventory filter, and `_count_lines`' `O_NONBLOCK`,
# `O_NOFOLLOW`, and `S_ISREG`-on-the-fd. Disjoint failures are what shows the
# four guards are not standing in for each other.

_FIFO = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFOs")


@_FIFO
def test_count_lines_refuses_an_idle_fifo_instead_of_blocking(tmp_path):
    """A FIFO nobody is feeding: opening it read-only without ``O_NONBLOCK``
    blocks until a writer arrives, which for a run directory the session owns
    means `diagnose` never returns and the operator's terminal is wedged.

    Bounded with ``SIGALRM`` rather than a subprocess, following
    `test_runs.py`'s twin: a hang is the failure under test, so the test needs a
    deadline of its own or an ablation wedges the suite instead of reddening it.

    ABLATION: drop ``O_NONBLOCK`` from the flags and the alarm fires. Dropping the
    fd ``S_ISREG`` check instead does NOT show up here — with no writer the read
    hits EOF and answers 0 either way, which is exactly why the fed twin below
    exists. Verified."""
    import signal

    path = tmp_path / "session.log"
    os.mkfifo(path)

    def _blew_up(signum, frame):
        raise AssertionError("the line count blocked on the FIFO instead of refusing it")

    previous = signal.signal(signal.SIGALRM, _blew_up)
    signal.alarm(20)
    try:
        assert diagnostics._count_lines(path) == 0
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


@_FIFO
def test_count_lines_refuses_a_fed_fifo_without_consuming_it(tmp_path):
    """The half the alarm above cannot see. There the FIFO is idle, so the harm is
    a hang and the bytes read are merely empty; here a writer holds it open and is
    feeding it, so a reader that gets past the open never blocks — it counts
    whatever the session piped in as this run's log lines, and drains the pipe on
    the way through. Neither shows up as a hang, so the alarm above would never
    notice.

    ``O_RDWR`` for the holder deliberately — a write-only open on a FIFO blocks
    until a reader arrives and would wedge the test itself, and ``O_RDWR`` never
    blocks.

    ABLATION: delete the ``S_ISREG(os.fstat(fd))`` check and this answers **3** —
    the piped lines, billed to this run. The byte assert grades the second harm on
    the same axis: the read consumed them, so the holder's own read no longer
    finds what it wrote. Verified."""
    path = tmp_path / "session.log"
    os.mkfifo(path)

    holder = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    try:
        os.write(holder, b"one\ntwo\nthree\n")
        assert diagnostics._count_lines(path) == 0
        assert os.read(holder, 64) == b"one\ntwo\nthree\n"  # untouched
    finally:
        os.close(holder)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink + O_NOFOLLOW")
def test_count_lines_refuses_a_symlink_instead_of_reading_its_target(tmp_path):
    """``O_NOFOLLOW``: the walk refuses to descend THROUGH a redirect, but the
    final component it hands back is still a name, and the inventory filter that
    normally screens a symlinked entry out is a check-then-open race on a
    directory the session can write. The read anchors on the flag instead.

    ABLATION: drop ``O_NOFOLLOW`` and this returns 2 — the target's lines,
    attributed to this run. Verified."""
    outside = tmp_path / "elsewhere.txt"
    outside.write_bytes(b"theirs\nnot ours\n")
    link = tmp_path / "session.log"
    link.symlink_to(outside)

    assert diagnostics._count_lines(link) == 0


@_FIFO
def test_a_planted_fifo_is_not_counted_as_this_runs_log_output(project, tmp_path):
    """The inventory half, at the level a maintainer reads: a FIFO and a symlink
    planted in the run's own `logs/` are not this run's retained output, and
    counting either bills the report for bytes nobody wrote.

    Alarmed like the unit twin because an ablation that reaches the open would
    hang `collect` rather than fail it.

    ABLATION: delete the two ``S_ISREG`` inventory lines in `summarize_files` and
    the group reports 3 files and the symlink target's 3000 bytes instead of the
    one real log. Verified."""
    import signal

    run_dir = _seed_bare_run(project.project)
    logs = run_dir / "logs"
    logs.mkdir(parents=True)
    (logs / "dev.log").write_bytes(b"one\ntwo\n")
    os.mkfifo(logs / "piped.log")
    outside = tmp_path / "theirs.log"
    outside.write_bytes(b"t" * 3000)
    (logs / "linked.log").symlink_to(outside)

    def _blew_up(signum, frame):
        raise AssertionError("collect blocked on the planted FIFO")

    previous = signal.signal(signal.SIGALRM, _blew_up)
    signal.alarm(30)
    try:
        diag = diagnostics.collect(
            [run_dir], pseudo=sanitize.Pseudonymizer(), project=Path(project.project)
        )
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)

    group = next(g for g in diag.runs[0].files if g.category == "logs")
    assert (group.count, group.total_bytes, group.total_lines) == (1, 8, 2)


def test_env_git_version_is_recorded(monkeypatch):
    """The field a floor refusal is read against: a dump has to be able to say which
    git ran, since `verify.GIT_FLOOR` is what `run` aborts below."""
    import subprocess

    from bmad_loop import verify

    monkeypatch.setattr(
        verify,
        "git_bytes",
        lambda *a, **k: subprocess.CompletedProcess(
            args=["git", "version"], returncode=0, stdout=b"git version 2.34.1\n", stderr=b""
        ),
    )

    env = diagnostics.collect_env(ANY_PROJECT)
    assert env.git_version == "git version 2.34.1"


def test_env_git_version_probe_is_bounded(monkeypatch):
    """The probe carries its own short deadline instead of inheriting the engine's
    `GIT_TIMEOUT_S`. `diagnose` is the command an operator reaches for once the host
    is already broken, and a git that hangs is one of the states it has to stay
    usable in — on the engine bound it sat silent for two minutes and then swallowed
    the fault anyway, so the entire wait bought the same `None` a five-second bound
    reaches. Asserted through the seam rather than by timing anything, so the row
    cannot go flaky on a loaded box.

    Both halves matter: `is not None` catches a probe that went back to inheriting,
    and the comparison catches a "bound" that is no bound at all.

    Ablation: drop `timeout_s=5` in `collect_env` and this fails on the first
    assertion."""
    import subprocess

    from bmad_loop import verify

    seen = {}

    def probe(_project, *args, timeout_s=None):
        seen["args"] = args
        seen["timeout_s"] = timeout_s
        return subprocess.CompletedProcess(
            args=["git", "version"], returncode=0, stdout=b"git version 2.34.1\n", stderr=b""
        )

    monkeypatch.setattr(verify, "git_bytes", probe)

    env = diagnostics.collect_env(ANY_PROJECT)
    assert env.git_version == "git version 2.34.1"  # the probe still answers
    assert seen["args"] == ("version",)
    assert seen["timeout_s"] is not None, "the probe inherits the engine's git deadline"
    assert seen["timeout_s"] < verify.GIT_TIMEOUT_S


def test_env_git_version_is_none_when_the_probe_fails(monkeypatch):
    """`verify.git_bytes` ANSWERS a non-zero rc rather than raising, so a failed
    probe reaches the fold with whatever it wrote to stdout.

    Recording that as the version would put a fabricated fact in a dump read
    precisely to explain a refusal — worse than the honest `None`, because a
    plausible-looking version is not obviously absent. The stdout here is
    deliberately version-SHAPED: an empty one would pass on `or None` even with the
    rc guard gone, which is the vacuous form of this test.

    Ablation: drop the `probed.returncode == 0` guard in `collect_env` and this
    fails — the dump reports `git version 9.9.9`."""
    import subprocess

    from bmad_loop import verify

    monkeypatch.setattr(
        verify,
        "git_bytes",
        lambda *a, **k: subprocess.CompletedProcess(
            args=["git", "version"], returncode=128, stdout=b"git version 9.9.9\n", stderr=b"fatal"
        ),
    )

    env = diagnostics.collect_env(ANY_PROJECT)
    assert env.git_version is None


def test_diag_surfaces_the_split_code_root_and_the_task_generation(project):
    """The two state fields this wave ADDED must be legible in a bug report.

    `RunState.repo_root` and `StoryTask.generation` are new here, and both name the
    exact conditions under which the re-anchored gates and the re-minted session ids
    behave differently — yet neither reached the projection. `repo` was simultaneously
    dropped from journal records (correctly: an absolute host path), which removed the
    last trace of a split root from a dump altogether.

    `generation` matters because without it a #705-class replay dumps as
    `rearmed=True, attempt=1, n_sessions=2` — byte-identical to a HEALTHY post-re-arm
    task, so the one field that separates "minted a fresh id" from "collided with the
    abandoned record" is the one a triager cannot see.

    Both are privacy-safe by construction and are asserted to be: a boolean in the
    `paused_reason_present` / `worktree_isolated` style, and a small counter. The path
    itself must NOT appear — that is what `_JOURNAL_DROP_FIELDS` drops.

    `escalations_resolved_upto` (DW-11) is projected on the same warrant and asserted
    here for the same reason: a task whose older escalations are filtered out of
    `context.json` dumps identically to one that only ever raised the entries shown,
    so a support bundle cannot explain a short resolve context without it. A counter
    too — it indexes `task.sessions`, so it carries no customer content.

    Ablation: delete `repo_root_diverges=` from `collect_run` (or `generation=` /
    `escalations_resolved_upto=` from `_task_diag`) and this reddens on the
    corresponding assertion; deleting the field from the dataclass reddens as a
    TypeError at construction.
    """
    run_dir = _seed_run(project.project)
    state = load_state(run_dir)
    state.repo_root = str(project.project / "code-tree")
    state.tasks[STORY_KEY].generation = 2
    state.tasks[STORY_KEY].escalations_resolved_upto = 3
    save_state(run_dir, state)

    diag, _pseudo, combined = _render_all([run_dir])
    (run,) = diag.runs

    assert run.repo_root_diverges is True
    assert run.tasks[0].generation == 2
    assert run.tasks[0].escalations_resolved_upto == 3
    # a presence flag, never the path — the same rule `repo` is dropped under
    assert "code-tree" not in combined


def test_diag_repo_root_diverges_is_false_for_the_ordinary_layout(project):
    """The flag distinguishes; it is not simply always on.

    Without this the assertion above passes for a hardcoded `True`, and the field
    stops carrying the one bit it exists to carry.

    Seeds `repo_root` EQUAL to `project`, which is what makes this the ordinary
    layout rather than the legacy one. `repo_root_diverges` is
    `bool(state.repo_root) and Path(state.repo_root) != Path(state.project)`, so a
    run with no recorded root short-circuits on the first term and the equality arm
    is never evaluated — the row would be named for a layout it does not build.
    `runsetup` writes the field unconditionally on every run, equal to `project`
    unless a `repo_root:` override exists, so this is the modal shape an operator's
    dump carries.

    Ablation: drop the `repo_root=` argument and the row still passes, on the legacy
    guard instead of the comparison.
    """
    run_dir = _seed_run(project.project, repo_root=f"{HOME_PATH}")
    diag, _pseudo, _combined = _render_all([run_dir])
    (run,) = diag.runs

    assert run.repo_root_diverges is False
    assert run.tasks[0].generation == 0
    assert run.tasks[0].escalations_resolved_upto == 0


def _md_task_row(md: str) -> list[str]:
    """The one task row of the report's task table, split into its cells."""
    (row,) = [ln for ln in md.splitlines() if ln.startswith("| `")]
    return [c.strip() for c in row.strip("|").split("|")]


def test_the_markdown_report_carries_the_split_root_and_the_generation(project):
    """Both fields must reach the report `diagnose` emits BY DEFAULT, not only `--json`.

    The sibling tests above grade the collector, which is what `--json` dumps whole via
    `asdict`. The markdown report is a different renderer that samples fields by hand,
    and it is the artifact an operator actually produces and hands a maintainer — the
    header says so ("Safe to share"). A field whose entire warrant is "a bug report that
    cannot show this cannot be triaged" is not delivered until it renders here, so the
    warrant is graded where it is spent.

    `generation` rides beside `attempt` because that is the column pair a #705-class
    replay turns on: a collided re-drive and a healthy post-re-arm task agree on every
    other cell in this row. DW-11's `escalations_resolved_upto` rides beside it on the
    same warrant, stated verbatim in its own field comment: it is the only field that
    separates "this story raised one escalation" from "its earlier ones are filtered
    out of `context.json` as already answered", and that question is asked of a bug
    report. Seeded to a value that is neither the attempt, the generation nor the
    review cycle, so a cell reading a NEIGHBOUR cannot pass.

    Ablation: drop the `code root differs from project` line from `render_markdown` and
    both this test and the sibling below redden on their first assertion. Drop
    `{t.generation}` from the row f-string together with its header and separator cells
    and this test reddens at `names[4]` (`"esc-upto" != "gen"`) while the sibling
    reddens at the row cell — the review cycle shifted left rather than a missing key,
    which is why the cell is read positionally and the three widths are compared. Drop
    `{t.escalations_resolved_upto}` the same way and this test reddens at `names[5]`
    (`"rev" != "esc-upto"`); drop ONLY the row cell and it reddens on the width
    comparison, which is what a skewed table actually looks like.
    """
    run_dir = _seed_run(project.project)
    state = load_state(run_dir)
    state.repo_root = str(project.project / "code-tree")
    state.tasks[STORY_KEY].generation = 2
    state.tasks[STORY_KEY].escalations_resolved_upto = 3
    save_state(run_dir, state)

    pseudo = sanitize.Pseudonymizer()
    diag = diagnostics.collect([run_dir], pseudo=pseudo, project=ANY_PROJECT)
    md = diagnostics.render_markdown(diag, pseudo=pseudo)

    assert "- **code root differs from project:** yes" in md
    cells = _md_task_row(md)
    (header,) = [ln for ln in md.splitlines() if ln.startswith("| alias |")]
    (rule,) = [ln for ln in md.splitlines() if ln.startswith("|---|")]
    names = [c.strip() for c in header.strip("|").split("|")]
    assert names[4] == "gen"
    assert names[5] == "esc-upto"
    # header, separator and row must agree on width or the table renders skewed
    assert len(cells) == len(names) == len(rule.strip("|").split("|")) == 14
    assert cells[3] == "2"  # attempt, seeded by `_seed_run`
    assert cells[4] == "2"  # generation — NOT the review cycle, which is 1
    assert cells[5] == "3"  # the DW-11 watermark, in its own column
    assert cells[6] == "1"  # review cycle, still in its own column
    # still a flag and a counter: the path itself never renders
    assert "code-tree" not in md


def test_diag_task_carries_the_usage_relaunch_refunds(project):
    """DW-614: `attempt` / `review_cycle` count the #959 uncharged usage-limit
    relaunches, so without the refund counters a dump shows `att` past
    `max_dev_attempts` and reads as a broken cap. Both counters reach the
    `--json` collector (`asdict(TaskDiag)`) and the markdown `relaunch` cell
    (`dev/review`, beside `rev`).

    Seeded to values that are neither the attempt (2), the review cycle (1) nor
    each other, so a field reading a neighbour cannot pass.

    Ablation: drop `dev_usage_relaunches=` from `_task_diag` and this reddens as a
    TypeError at construction; drop the `relaunch` row cell (keeping its header) and
    it reddens on the width comparison.
    """
    run_dir = _seed_run(project.project)
    state = load_state(run_dir)
    state.tasks[STORY_KEY].dev_usage_relaunches = 3
    state.tasks[STORY_KEY].review_usage_relaunches = 4
    save_state(run_dir, state)

    pseudo = sanitize.Pseudonymizer()
    diag = diagnostics.collect([run_dir], pseudo=pseudo, project=ANY_PROJECT)
    (run,) = diag.runs
    assert run.tasks[0].dev_usage_relaunches == 3
    assert run.tasks[0].review_usage_relaunches == 4

    md = diagnostics.render_markdown(diag, pseudo=pseudo)
    cells = _md_task_row(md)
    (header,) = [ln for ln in md.splitlines() if ln.startswith("| alias |")]
    names = [c.strip() for c in header.strip("|").split("|")]
    assert names[6] == "rev"
    assert names[7] == "relaunch"
    assert len(cells) == len(names)
    assert cells[6] == "1"  # review cycle, unshifted
    assert cells[7] == "3/4"


def test_diag_task_usage_relaunches_default_to_zero(project):
    """A run that never relaunched (or predates #959) dumps `0` / `0/0`, not a
    missing field: a hardcoded nonzero would pass the sibling above."""
    run_dir = _seed_run(project.project)
    pseudo = sanitize.Pseudonymizer()
    diag = diagnostics.collect([run_dir], pseudo=pseudo, project=ANY_PROJECT)
    (run,) = diag.runs
    assert run.tasks[0].dev_usage_relaunches == 0
    assert run.tasks[0].review_usage_relaunches == 0
    md = diagnostics.render_markdown(diag, pseudo=pseudo)
    assert _md_task_row(md)[7] == "0/0"


def test_the_markdown_report_says_no_for_the_ordinary_layout(project):
    """The rendered line distinguishes; a hardcoded "yes" would pass the test above.

    Seeds `repo_root` equal to `project` for the same reason as its JSON twin: an
    unset root answers `no` through the legacy guard without ever reaching the
    comparison.
    """
    run_dir = _seed_run(project.project, repo_root=f"{HOME_PATH}")
    pseudo = sanitize.Pseudonymizer()
    diag = diagnostics.collect([run_dir], pseudo=pseudo, project=ANY_PROJECT)
    md = diagnostics.render_markdown(diag, pseudo=pseudo)

    assert "- **code root differs from project:** no" in md
    assert _md_task_row(md)[4] == "0"
