"""RunState serialization + lifecycle-flag tests."""

import binascii
import errno
import json
from pathlib import Path

import pytest
from conftest import refuse_to_resolve

from bmad_loop.model import (
    ENV_FAULT_SITE_DISPATCH_PREFIX,
    ENV_FAULT_SITES,
    PAUSE_ENVIRONMENT,
    PAUSE_TICKET_HITL,
    PAUSE_TICKET_REFINE,
    PAUSE_TICKET_TREE,
    SWEEP_REFUSED_DIRTY,
    SWEEP_REFUSED_NOT_STARTED,
    UNATTRIBUTED_MODEL,
    Phase,
    RunState,
    SessionRecord,
    StoryTask,
    TicketBinding,
    TokenUsage,
    VerifyOutcome,
    env_fault_site_reverifiable,
    phase_label,
    result_mapping,
    settle_by_model,
)


def _state(**kw) -> RunState:
    return RunState(run_id="r1", project="/p", started_at="now", **kw)


def _task_with_session(usage: TokenUsage | None = None) -> StoryTask:
    task = StoryTask(story_key="1-1-a", epic=1)
    task.record_session(
        SessionRecord(task_id="1-1-a-dev-1", role="dev", status="completed", usage=usage)
    )
    return task


def test_run_state_stories_fields_default_and_round_trip():
    default = _state()
    assert default.source == "sprint-status"
    assert default.spec_folder == ""
    stories = _state(source="stories", spec_folder="_bmad-output/epic-1")
    back = RunState.from_dict(stories.to_dict())
    assert back.source == "stories"
    assert back.spec_folder == "_bmad-output/epic-1"


def test_run_state_sweep_options_version_round_trips_and_defaults_legacy():
    state = _state(run_type="sweep", sweep_options_version=2, sweep_options_digest="a" * 64)
    round_tripped = RunState.from_dict(state.to_dict())
    assert round_tripped.sweep_options_version == 2
    assert round_tripped.sweep_options_digest == "a" * 64
    legacy = state.to_dict()
    del legacy["sweep_options_version"]
    del legacy["sweep_options_digest"]
    assert RunState.from_dict(legacy).sweep_options_version == 0
    assert RunState.from_dict(legacy).sweep_options_digest == ""


def test_run_state_sweep_ledger_store_publish_owed_round_trips_and_defaults_legacy():
    state = _state(run_type="sweep", sweep_ledger_store_publish_owed=True)
    assert RunState.from_dict(state.to_dict()).sweep_ledger_store_publish_owed is True
    legacy = state.to_dict()
    del legacy["sweep_ledger_store_publish_owed"]
    assert RunState.from_dict(legacy).sweep_ledger_store_publish_owed is False


def test_dispatch_seq_round_trips_and_is_omitted_when_unset():
    """`dispatch_seq` is present-only, so legacy-shaped state round-trips
    byte-stable, and only a positive non-bool int reads back as a sequence."""
    task = StoryTask(story_key="1-1-a", epic=1)
    assert "dispatch_seq" not in task.to_dict()
    assert StoryTask.from_dict(task.to_dict()).dispatch_seq is None
    task.dispatch_seq = 3
    assert task.to_dict()["dispatch_seq"] == 3
    assert StoryTask.from_dict(task.to_dict()).dispatch_seq == 3
    for bad in (True, -1, 0, "3", 2.0):
        d = task.to_dict()
        d["dispatch_seq"] = bad
        assert StoryTask.from_dict(d).dispatch_seq is None, bad


def test_integration_queue_and_cursor_round_trip_and_default_for_legacy():
    state = _state()
    state.integration_queue = ["1-1-a", "1-2-b"]
    state.integration_cursor = 4
    round_tripped = RunState.from_dict(state.to_dict())
    assert round_tripped.integration_queue == ["1-1-a", "1-2-b"]
    assert round_tripped.integration_cursor == 4
    legacy = state.to_dict()
    del legacy["integration_queue"]
    del legacy["integration_cursor"]
    assert RunState.from_dict(legacy).integration_queue == []
    assert RunState.from_dict(legacy).integration_cursor == 0
    for bad in (True, -2, "4"):
        d = state.to_dict()
        d["integration_cursor"] = bad
        assert RunState.from_dict(d).integration_cursor == 0, bad


def test_recut_pending_and_overlap_latched_round_trip_and_default_for_legacy():
    """The coordinator's re-cut bookkeeping survives the state round trip in
    order; a state.json from before the fields existed, or a malformed value,
    reads back empty."""
    state = _state()
    assert state.recut_pending == [] and state.overlap_latched == []
    d = state.to_dict()
    assert d["recut_pending"] == [] and d["overlap_latched"] == []  # always written
    state.recut_pending = ["1-2-b", "1-1-a"]
    state.overlap_latched = ["epic-a", "epic-b"]
    back = RunState.from_dict(json.loads(json.dumps(state.to_dict())))
    assert back.recut_pending == ["1-2-b", "1-1-a"]
    assert back.overlap_latched == ["epic-a", "epic-b"]
    legacy = state.to_dict()
    del legacy["recut_pending"]
    del legacy["overlap_latched"]
    assert RunState.from_dict(legacy).recut_pending == []
    assert RunState.from_dict(legacy).overlap_latched == []
    for bad in ("x", None, 3, {"a": 1}):
        d = state.to_dict()
        d["recut_pending"] = bad
        d["overlap_latched"] = bad
        back = RunState.from_dict(d)
        assert back.recut_pending == [] and back.overlap_latched == [], bad
    d = state.to_dict()
    d["recut_pending"] = ["1-1-a", 3, None]
    assert RunState.from_dict(d).recut_pending == ["1-1-a"]


def test_recut_fields_round_trip_and_are_omitted_when_unset():
    """`recut_count` and `recut_refs` are present-only, so legacy-shaped state
    round-trips byte-stable; only a positive non-bool int reads back as a
    count."""
    task = StoryTask(story_key="1-1-a", epic=1)
    d = task.to_dict()
    assert "recut_count" not in d and "recut_refs" not in d
    back = StoryTask.from_dict(d)
    assert back.recut_count is None and back.recut_refs == []
    task.recut_count = 2
    task.recut_refs = ["refs/attempt-preserve-dirty/r-aaaa-recut", "refs/x-recut"]
    d = task.to_dict()
    assert d["recut_count"] == 2
    assert d["recut_refs"] == ["refs/attempt-preserve-dirty/r-aaaa-recut", "refs/x-recut"]
    back = StoryTask.from_dict(json.loads(json.dumps(d)))
    assert back.recut_count == 2 and back.recut_refs == task.recut_refs
    for bad in (True, -1, 0, "2", 2.0):
        d = task.to_dict()
        d["recut_count"] = bad
        assert StoryTask.from_dict(d).recut_count is None, bad
    d = task.to_dict()
    d["recut_refs"] = "refs/x"
    assert StoryTask.from_dict(d).recut_refs == []


def test_recut_placeholder_carries_accumulators_and_clears_attempt_state():
    """A re-cut unit is re-dispatched from a fresh PENDING task: it keeps the
    unit's identity and the spend accrued across attempts, counts the re-cut and
    records the kept attempt's ref; every per-attempt field is back to its
    default, so nothing of the thrown-away attempt rides into the next one. The
    session-id generation advances past the thrown-away attempt's, so no carried
    session's id is one the next attempt mints. Ablation (performed): drop the
    ``generation`` bump in `recut_placeholder` -> FAILED."""
    old = _task_with_session(TokenUsage(input_tokens=100, output_tokens=20))
    old.epic = 2
    old.phase = Phase.PENDING
    old.ticket = _binding()
    old.dw_ids = ["DW-1", "DW-2"]
    old.bundle_file = "/run/bundles/b/intent.md"
    old.token_budget_warned = True
    old.worked_s = 120.0
    old.restart_worked_s = 30.0
    old.worked_since = 1000.0
    old.recut_count = 1
    old.recut_refs = ["refs/attempt-preserve-dirty/r-aaaa1111-recut"]
    # per-attempt state the re-cut must drop
    old.attempt = 2
    old.review_cycle = 1
    old.generation = 3
    old.dispatch_seq = 4
    old.dispatch_base = "base0"
    old.worktree_path = "/run/w/worktrees/1-1-a"
    old.worktree_identity = (1, 2)
    old.branch = "bmad-loop/w/1-1-a"
    old.baseline_commit = "base0"
    old.commit_sha = "c0ffee"
    old.spec_file = "/run/w/spec.md"
    old.defer_reason = "verify failed"
    old.preserve_ref = "refs/attempt-preserve-dirty/old"
    old.integration_candidate = {"path": "/c"}
    old.integration_attempt = {"n": 1}
    old.bundle_closes_intended = ["DW-1"]
    old.harvested_deferrals = [{"title": "x"}]
    old.isolated_ledger_carried = True
    old.ledger_seed_text = "seed"
    old.artifact_baseline = {"a": "b"}
    old.artifact_acceptance_identity = "w:1-1-a"
    old.artifact_payload = {"p": 1}
    old.artifact_publication_complete = True
    old.ticket_done_pending = True

    new = old.recut_placeholder("refs/attempt-preserve-dirty/r-bbbb2222-recut")

    # carried
    assert (new.story_key, new.epic, new.phase) == ("1-1-a", 2, Phase.PENDING)
    assert new.ticket == old.ticket
    assert new.dw_ids == ["DW-1", "DW-2"] and new.dw_ids is not old.dw_ids
    assert new.bundle_file == "/run/bundles/b/intent.md"
    assert new.tokens == old.tokens and new.tokens is not old.tokens
    assert new.sessions == old.sessions and new.sessions is not old.sessions
    assert new.token_budget_warned is True
    assert (new.worked_s, new.restart_worked_s) == (120.0, 30.0)
    # counted
    assert new.recut_count == 2
    assert new.generation == 4
    assert new.recut_refs == [
        "refs/attempt-preserve-dirty/r-aaaa1111-recut",
        "refs/attempt-preserve-dirty/r-bbbb2222-recut",
    ]
    assert old.recut_refs == ["refs/attempt-preserve-dirty/r-aaaa1111-recut"]
    # cleared, field by field
    assert new.worked_since is None
    assert (new.attempt, new.review_cycle) == (0, 0)
    assert new.dispatch_seq is None and new.dispatch_base is None
    assert new.worktree_path == "" and new.worktree_identity is None and new.branch == ""
    assert new.baseline_commit is None and new.commit_sha is None
    assert new.spec_file is None and new.defer_reason is None and new.preserve_ref is None
    assert new.integration_candidate is None and new.integration_attempt is None
    assert new.bundle_closes_intended == [] and new.harvested_deferrals == []
    assert new.isolated_ledger_carried is False and new.ledger_seed_text is None
    assert new.artifact_baseline is None and new.artifact_acceptance_identity is None
    assert new.artifact_payload is None and new.artifact_publication_complete is False
    assert new.ticket_done_pending is False
    # and nothing else leaks: exactly a fresh task plus the carried fields
    fresh = StoryTask(
        story_key="1-1-a",
        epic=2,
        ticket=old.ticket,
        dw_ids=["DW-1", "DW-2"],
        bundle_file="/run/bundles/b/intent.md",
        tokens=old.tokens,
        sessions=old.sessions,
        token_budget_warned=True,
        worked_s=120.0,
        restart_worked_s=30.0,
        generation=4,
        recut_count=2,
        recut_refs=new.recut_refs,
    )
    assert new.to_dict() == fresh.to_dict()
    # the first re-cut of a never-re-cut task counts from zero
    first = StoryTask(story_key="1-1-a", epic=1).recut_placeholder("refs/r")
    assert (first.recut_count, first.recut_refs, first.generation) == (1, ["refs/r"], 1)


def test_spend_carry_round_trips_onto_a_fresh_task():
    """A re-cut unit's next worker task starts from the earlier attempts' spend:
    `spend_carry` survives JSON and `apply_spend_carry` puts tokens, sessions,
    the budget latch, the worked time and the session-id generation back;
    untracked worked time stays absent, and malformed spend fields read as
    nothing spent."""
    old = _task_with_session(TokenUsage(input_tokens=100, output_tokens=20))
    old.generation = 2
    old.token_budget_warned = True
    old.worked_s, old.restart_worked_s = 120.0, 30.0
    carry = json.loads(json.dumps(old.spend_carry()))
    new = StoryTask(story_key="1-1-a", epic=0)
    new.apply_spend_carry(carry)
    assert new.tokens == old.tokens and new.sessions == old.sessions
    assert new.token_budget_warned is True
    assert (new.worked_s, new.restart_worked_s) == (120.0, 30.0)
    assert new.generation == 2
    untracked = StoryTask(story_key="1-1-a", epic=0).spend_carry()
    assert "worked_s" not in untracked and "restart_worked_s" not in untracked
    bad = StoryTask(story_key="1-1-a", epic=0)
    bad.apply_spend_carry(
        {"tokens": "x", "sessions": [3], "token_budget_warned": "yes", "generation": 1}
    )
    assert bad.tokens == TokenUsage() and bad.sessions == []
    assert bad.token_budget_warned is False and bad.worked_s is None


@pytest.mark.parametrize("generation", [None, "1", -1, True, 1.0])
def test_apply_spend_carry_refuses_a_carry_without_a_valid_generation(generation):
    """With no generation to mint under, the fresh task's first session id would
    match a carried record, so a missing or malformed ``generation`` raises
    before anything is applied, never reads as 0. Ablation (performed): drop
    the check in `apply_spend_carry` -> FAILED (no raise)."""
    carry = StoryTask(story_key="1-1-a", epic=0).spend_carry()
    carry["tokens"] = TokenUsage(input_tokens=7).to_dict()
    if generation is None:
        del carry["generation"]
    else:
        carry["generation"] = generation
    task = StoryTask(story_key="1-1-a", epic=0)
    with pytest.raises(ValueError, match="generation"):
        task.apply_spend_carry(carry)
    assert task.tokens == TokenUsage() and task.generation == 0


def test_worker_carry_is_present_only():
    """`RunState.worker_carry` is written only when set, so every other run's
    state round-trips byte-stable; a malformed value reads back as None."""
    state = _state()
    assert "worker_carry" not in state.to_dict()
    assert RunState.from_dict(state.to_dict()).worker_carry is None
    state.worker_carry = {"tokens": {"input_tokens": 5}, "token_budget_warned": False}
    back = RunState.from_dict(json.loads(json.dumps(state.to_dict())))
    assert back.worker_carry == state.worker_carry
    d = state.to_dict()
    d["worker_carry"] = ["x"]
    assert RunState.from_dict(d).worker_carry is None


def test_landing_phase_follows_operator_actions():
    task = StoryTask(story_key="1-1-a", epic=1)
    assert task.landing_phase is Phase.DONE
    task.operator_actions = ["publish the DNS record"]
    assert task.landing_phase is Phase.AWAITING_OPERATOR
    # read off persisted state, so a resumed task reaches the same verdict
    assert StoryTask.from_dict(task.to_dict()).landing_phase is Phase.AWAITING_OPERATOR


def test_phase_label_renames_built_only_and_keeps_the_persisted_value():
    """DW-673: the run phase `built` reads `awaiting-merge` on screen, apart from
    the v7 plan status `built`; every other phase shows its value. The persisted
    value is untouched."""
    assert phase_label(Phase.BUILT) == "awaiting-merge"
    for phase in Phase:
        if phase is not Phase.BUILT:
            assert phase_label(phase) == phase.value
    assert StoryTask(story_key="1-1-a", epic=1, phase=Phase.BUILT).to_dict()["phase"] == "built"


def test_run_state_code_root_restamp_pending_round_trips_and_defaults_false():
    """The intent marker `runs.restamp_code_root` sets between the moved root and its
    journal record survives the state round trip, and a state.json from before the
    field existed reads back False — a pre-upgrade run owes no record."""
    state = _state(repo_root="/code")
    assert state.code_root_restamp_pending is False
    state.code_root_restamp_pending = True
    back = RunState.from_dict(state.to_dict())
    assert back.code_root_restamp_pending is True
    d = state.to_dict()
    del d["code_root_restamp_pending"]
    assert RunState.from_dict(d).code_root_restamp_pending is False


def test_run_state_workers_round_trip_and_default_empty():
    """A coordinator's worker records survive the state round trip; a state.json
    from before the field existed, or a malformed value, reads back empty, and a
    non-mapping record is dropped."""
    state = _state()
    assert state.workers == {}
    record = {
        "run_id": "20261204-000000-beef",
        "slot": 1,
        "pid": 4242,
        "dispatch_seq": 3,
        "dispatch_base": "deadbeef",
        "state": "running",
        "detail": "",
    }
    state.workers = {"1.1": record}
    back = RunState.from_dict(json.loads(json.dumps(state.to_dict())))
    assert back.workers == {"1.1": record}
    assert back.workers["1.1"] is not record
    legacy = state.to_dict()
    del legacy["workers"]
    assert RunState.from_dict(legacy).workers == {}
    for bad in ([], "x", None, 3):
        d = state.to_dict()
        d["workers"] = bad
        assert RunState.from_dict(d).workers == {}, bad
    d = state.to_dict()
    d["workers"] = {"1.1": record, "1.2": "junk", "1.3": None}
    assert RunState.from_dict(d).workers == {"1.1": record}


def test_in_flight_keys_lists_running_workers_in_dispatch_order():
    """Only ``running`` records are in flight, by ``dispatch_seq``; a missing,
    non-int or bool seq sorts last, ties broken by key."""
    state = _state()
    state.workers = {
        "1.5": {"state": "running", "dispatch_seq": 2},
        "1.4": {"state": "running", "dispatch_seq": 1},
        "1.9": {"state": "running"},
        "1.8": {"state": "running", "dispatch_seq": True},
        "1.7": {"state": "running", "dispatch_seq": "0"},
        "1.6": {"state": "running", "dispatch_seq": 2},
        "1.1": {"state": "built", "dispatch_seq": 0},
        "1.2": {"state": "paused", "dispatch_seq": 0},
        "1.3": {"dispatch_seq": 0},
    }
    assert state.in_flight_keys() == ["1.4", "1.5", "1.6", "1.7", "1.8", "1.9"]
    assert _state().in_flight_keys() == []


def test_is_coordinator_reads_worker_records_not_the_snapshot_alone():
    """A run coordinates when a worker run of its own is running, or when its
    snapshot allows ``max_parallel`` > 1 and it holds a worker record. A parallel
    snapshot alone (a replay, a sweep that may not fan out) and settled records at
    ``max_parallel`` 1 build one item at a time: not a coordinator."""
    parallel = {"scm": {"max_parallel": 3}}
    assert not _state().is_coordinator()
    assert not _state(policy_snapshot=parallel).is_coordinator()
    assert not _state(policy_snapshot=parallel, replay_of="20260101-000000-beef").is_coordinator()
    assert not _state(workers={"1.1": {"state": "integrated"}}).is_coordinator()
    assert _state(workers={"1.1": {"state": "running"}}).is_coordinator()
    assert _state(policy_snapshot=parallel, workers={"1.1": {"state": "built"}}).is_coordinator()


def test_run_state_replay_of_round_trips_and_defaults_empty():
    """DW-525: the finished run a replay run replays survives the state round trip,
    and a state.json from before the field existed reads back "" — an ordinary run."""
    state = _state(repo_root="/code")
    assert state.replay_of == ""
    state.replay_of = "20260101-000000-beef"
    assert RunState.from_dict(state.to_dict()).replay_of == "20260101-000000-beef"
    d = state.to_dict()
    del d["replay_of"]
    assert RunState.from_dict(d).replay_of == ""


def test_run_state_owner_run_round_trips_and_defaults_none():
    """A nested auto-sweep's `owner_run` pin survives the state round trip; an
    ordinary run, and a state.json from before the field existed, read back None.

    Ablation (performed): drop `"owner_run": self.owner_run` from `to_dict` ->
    the key was missing from the persisted dict and this FAILED."""
    state = _state(repo_root="/code")
    assert state.owner_run is None
    assert state.to_dict()["owner_run"] is None
    state.owner_run = "20261210-000000-0wner"

    back = RunState.from_dict(json.loads(json.dumps(state.to_dict())))
    assert back.owner_run == "20261210-000000-0wner"
    d = _state(repo_root="/code").to_dict()
    del d["owner_run"]
    assert RunState.from_dict(d).owner_run is None


def test_run_state_worker_fields_round_trip_and_default_none():
    """A worker run's four pins survive the state round trip, an ordinary run (and
    a state.json from before the fields existed) reads back all None, and a
    persisted slot that is not an int fails loud rather than reading as unset.

    Ablation (performed): drop `"worker_slot": self.worker_slot` from `to_dict`
    -> the slot read back None and this FAILED; drop the `not isinstance(raw,
    int)` check in `_optional_int` -> the string slot read back "2" with no
    ValueError and this FAILED."""
    state = _state(repo_root="/code")
    assert (state.worker_of, state.worker_slot, state.worker_slots, state.worker_base) == (
        None,
        None,
        None,
        None,
    )
    state.worker_of = "20260101-000000-beef"
    state.worker_slot, state.worker_slots = 2, 3
    state.worker_base = "a" * 40

    back = RunState.from_dict(json.loads(json.dumps(state.to_dict())))
    assert (back.worker_of, back.worker_slot, back.worker_slots, back.worker_base) == (
        "20260101-000000-beef",
        2,
        3,
        "a" * 40,
    )
    d = _state(repo_root="/code").to_dict()
    for key in ("worker_of", "worker_slot", "worker_slots", "worker_base"):
        del d[key]
    old = RunState.from_dict(d)
    assert (old.worker_of, old.worker_slot, old.worker_slots, old.worker_base) == (
        None,
        None,
        None,
        None,
    )
    for bad in ("2", True, 2.0):
        d = state.to_dict()
        d["worker_slot"] = bad
        with pytest.raises(ValueError, match="worker slot"):
            RunState.from_dict(d)


def test_run_state_retro_commit_owed_round_trips_and_defaults_none():
    """The owed epic auto-retro commit survives the state round trip, a
    state.json from before the field existed reads None (nothing owed), and a
    persisted value that is not an int fails loud rather than reading as unset.

    Ablation: drop `"retro_commit_owed"` from `to_dict` and the round trip reads
    back None; drop `_optional_int` on the load and the string reads back "1"."""
    state = _state()
    assert state.retro_commit_owed is None
    state.retro_commit_owed = 1

    back = RunState.from_dict(json.loads(json.dumps(state.to_dict())))
    assert back.retro_commit_owed == 1
    d = state.to_dict()
    del d["retro_commit_owed"]
    assert RunState.from_dict(d).retro_commit_owed is None
    for bad in ("1", True, 1.0):
        d = state.to_dict()
        d["retro_commit_owed"] = bad
        with pytest.raises(ValueError, match="retro_commit_owed"):
            RunState.from_dict(d)


def test_mint_time_root_identities_round_trip_as_two_int_lists():
    """DW-446: `RunState.run_dir_identity` and `StoryTask.worktree_identity` persist
    as a two-int JSON list (or null) and read back as the same tuple.

    Ablation: drop either key from `to_dict` and its round trip reads None."""
    task = StoryTask(story_key="1-1-a", epic=1, worktree_path="/p/wt", worktree_identity=(7, 42))
    state = _state(run_dir_identity=(3, 9), tasks={"1-1-a": task})

    d = json.loads(json.dumps(state.to_dict()))
    assert d["run_dir_identity"] == [3, 9]
    assert d["tasks"]["1-1-a"]["worktree_identity"] == [7, 42]
    back = RunState.from_dict(d)
    assert back.run_dir_identity == (3, 9)
    assert back.tasks["1-1-a"].worktree_identity == (7, 42)

    unset = json.loads(json.dumps(_state(tasks={"x": StoryTask("x", 1)}).to_dict()))
    assert unset["run_dir_identity"] is None
    assert unset["tasks"]["x"]["worktree_identity"] is None


def test_mint_time_root_identities_default_none_for_legacy_or_malformed_state():
    """A state.json from before the fields existed reads back None (no record, which
    every pin refuses), and so does anything that is not a list of exactly two ints —
    never a raise out of `from_dict`, which would keep the run from loading."""
    task = StoryTask(story_key="1-1-a", epic=1, worktree_identity=(7, 42))
    legacy = _state(run_dir_identity=(3, 9), tasks={"1-1-a": task}).to_dict()
    del legacy["run_dir_identity"]
    del legacy["tasks"]["1-1-a"]["worktree_identity"]
    back = RunState.from_dict(legacy)
    assert back.run_dir_identity is None
    assert back.tasks["1-1-a"].worktree_identity is None

    for bad in ([1], [1, 2, 3], ["1", 2], [True, 2], [1.0, 2], {"dev": 1}, "1,2", 12, [None, 2]):
        d = _state(run_dir_identity=(3, 9), tasks={"1-1-a": task}).to_dict()
        d["run_dir_identity"] = bad
        d["tasks"]["1-1-a"]["worktree_identity"] = bad
        back = RunState.from_dict(d)
        assert back.run_dir_identity is None, bad
        assert back.tasks["1-1-a"].worktree_identity is None, bad


def test_run_state_repo_root_round_trips_and_backs_code_root():
    """The git root a run's code work happens in, persisted because
    `runs.rearm_escalation` runs OUT OF PROCESS from the engine and had only
    `project` to reach for."""
    state = _state(repo_root="/code")
    back = RunState.from_dict(state.to_dict())
    assert back.repo_root == "/code"
    assert back.code_root == Path("/code")


def test_run_state_code_root_falls_back_to_project_for_legacy_state():
    """A state.json written before the field existed reads back empty, and
    `code_root` then answers `project` — exactly the pre-upgrade behavior, and the
    correct answer for every run without a `repo_root:` override."""
    d = _state().to_dict()
    del d["repo_root"]  # state.json from before the field existed
    back = RunState.from_dict(d)
    assert back.repo_root == ""
    assert back.code_root == Path("/p")


def test_run_state_stories_fields_default_when_absent_from_dict():
    # a pre-stories state.json (no source/spec_folder keys) reads as sprint mode
    d = _state().to_dict()
    del d["source"]
    del d["spec_folder"]
    back = RunState.from_dict(d)
    assert back.source == "sprint-status" and back.spec_folder == ""


def test_run_state_round_trips_initiative_pin():
    default = _state()
    assert default.initiative == "" and default.initiative_folder == ""
    pinned = _state(initiative="initiative-checkout", initiative_folder="/p/_bmad-output/i")
    d = pinned.to_dict()
    assert d["initiative"] == "initiative-checkout"
    assert d["initiative_folder"] == "/p/_bmad-output/i"
    back = RunState.from_dict(d)
    assert back.initiative == "initiative-checkout"
    assert back.initiative_folder == "/p/_bmad-output/i"


def test_old_state_json_defaults_initiative_empty():
    # a state.json written before the v7 pin existed reads as "no initiative pinned"
    d = _state().to_dict()
    del d["initiative"]
    del d["initiative_folder"]
    back = RunState.from_dict(d)
    assert back.initiative == "" and back.initiative_folder == ""


def test_run_state_round_trips_parent_initiative():
    assert _state().parent_initiative is None
    assert _state().to_dict()["parent_initiative"] is None
    chained = _state(initiative="initiative-auth", parent_initiative="initiative-platform")
    d = json.loads(json.dumps(chained.to_dict()))
    assert d["parent_initiative"] == "initiative-platform"
    back = RunState.from_dict(d)
    assert back.parent_initiative == "initiative-platform"
    assert back.initiative == "initiative-auth"


def test_old_state_json_without_parent_initiative_loads_unchained():
    """A state.json written before the field existed reads as a run that builds
    the active initiative itself. Ablation (performed): drop the `from_dict`
    default (`d["parent_initiative"]`) and this FAILS with a KeyError."""
    d = json.loads(json.dumps(_state(initiative="initiative-checkout").to_dict()))
    del d["parent_initiative"]
    back = RunState.from_dict(d)
    assert back.parent_initiative is None
    assert back.initiative == "initiative-checkout"


def _binding(**kw) -> TicketBinding:
    base = dict(
        ref="2.1",
        id="1",
        epic_slug="epic-checkout",
        epic_id="2",
        title="Checkout form",
        plan="/p/_bmad-output/i/epic-checkout/story-checkout-form-plan.md",
        risk="high",
        refined=True,
        plan_checkpoint=True,
        done_checkpoint=False,
        hitl=False,
    )
    base.update(kw)
    return TicketBinding(**base)


def test_run_state_ticket_fields_default_and_round_trip():
    default = _state()
    assert (default.ticket_epic_filter, default.ticket_story_approvals) == ("", [])
    assert default.ticket_epic_closures == {}
    state = _state(
        ticket_epic_filter="epic-cart",
        ticket_story_approvals=["2.1"],
        ticket_epic_closures={"epic-cart": "rejected"},
    )
    back = RunState.from_dict(json.loads(json.dumps(state.to_dict())))
    assert back.ticket_epic_filter == "epic-cart"
    assert back.ticket_story_approvals == ["2.1"]
    assert back.ticket_epic_closures == {"epic-cart": "rejected"}


def test_old_state_json_defaults_ticket_fields_empty():
    d = _state().to_dict()
    for key in ("ticket_epic_filter", "ticket_story_approvals", "ticket_epic_closures"):
        del d[key]
    back = RunState.from_dict(d)
    assert (back.ticket_epic_filter, back.ticket_story_approvals) == ("", [])
    assert back.ticket_epic_closures == {}


def test_run_state_store_topology_round_trips_exactly():
    topology = {
        "layout": "T3",
        "placement": "shared-in-project",
        "versioning": "store-repo",
        "store_root": "/p/_bmad-output",
        "store_repo": "/p/_bmad-output",
    }
    assert _state().store_topology == {}
    back = RunState.from_dict(json.loads(json.dumps(_state(store_topology=topology).to_dict())))
    assert back.store_topology == topology
    old = _state().to_dict()
    del old["store_topology"]
    assert RunState.from_dict(old).store_topology == {}


@pytest.mark.parametrize("mangled", [["T1"], {"layout": 1}, "T1", {"layout": ["T1"]}])
def test_run_state_mangled_store_topology_reads_as_unreadable(mangled):
    """A hand-mangled topology never raises out of `from_dict` and never reads as
    "nothing recorded" (which would skip resume's comparison): it becomes a
    marker no classified topology equals. Ablation (performed): return `{}` for a
    mangled shape and this FAILS."""
    d = _state().to_dict()
    d["store_topology"] = mangled
    back = RunState.from_dict(d)
    assert back.store_topology and "unreadable" in back.store_topology


def test_story_task_ticket_binding_round_trips():
    task = StoryTask(story_key="2.1", epic=0)
    task.ticket = _binding()
    state = _state(source="tickets", tasks={"2.1": task})
    back = RunState.from_dict(json.loads(json.dumps(state.to_dict()))).tasks["2.1"]
    assert back.ticket == _binding()
    assert back.ticket is not None and back.ticket.to_dict() == _binding().to_dict()


def test_story_task_ticket_defaults_none_and_reads_legacy_state():
    task = StoryTask(story_key="1-1-a", epic=1)
    assert task.ticket is None
    d = task.to_dict()
    assert d["ticket"] is None
    del d["ticket"]
    assert StoryTask.from_dict(d).ticket is None


def test_story_task_post_landing_latches_round_trip_and_default_off():
    """The shared-store post-landing latches survive a save, and a legacy state
    file (no keys) reads them unset — never as a mark owed."""
    task = StoryTask(story_key="2.1", epic=0)
    assert (task.ticket_done_pending, task.ticket_park_pending, task.ticket_commit_pending) == (
        False,
        "",
        False,
    )
    task.ticket_done_pending = True
    task.ticket_park_pending = "awaiting operator: rotate the key"
    task.ticket_commit_pending = True
    state = _state(source="tickets", tasks={"2.1": task})
    back = RunState.from_dict(json.loads(json.dumps(state.to_dict()))).tasks["2.1"]
    assert back.ticket_done_pending is True
    assert back.ticket_park_pending == "awaiting operator: rotate the key"
    assert back.ticket_commit_pending is True
    d = StoryTask(story_key="1-1-a", epic=1).to_dict()
    del d["ticket_done_pending"], d["ticket_park_pending"], d["ticket_commit_pending"]
    legacy = StoryTask.from_dict(d)
    assert (
        legacy.ticket_done_pending,
        legacy.ticket_park_pending,
        legacy.ticket_commit_pending,
    ) == (False, "", False)


def test_story_task_t1_premark_latch_round_trips_and_defaults_empty():
    """The T1 pre-window plan latch (status + digest) survives a save, and a
    legacy state file (no keys) reads it empty — never as a plan marked by an
    earlier window."""
    task = StoryTask(story_key="2.1", epic=0)
    assert (task.ticket_premark_status, task.ticket_premark_digest) == ("", "")
    task.ticket_premark_status = "built"
    task.ticket_premark_digest = "ab" * 32
    state = _state(source="tickets", tasks={"2.1": task})
    back = RunState.from_dict(json.loads(json.dumps(state.to_dict()))).tasks["2.1"]
    assert (back.ticket_premark_status, back.ticket_premark_digest) == ("built", "ab" * 32)
    d = StoryTask(story_key="1-1-a", epic=1).to_dict()
    del d["ticket_premark_status"], d["ticket_premark_digest"]
    legacy = StoryTask.from_dict(d)
    assert (legacy.ticket_premark_status, legacy.ticket_premark_digest) == ("", "")


def test_story_task_clock_banks_open_stretches():
    """The worked-time clock starts untracked (None), opens at 0.0, banks each open
    stretch into both totals, and a repeated open keeps the stretch's start. A
    backwards wall step banks nothing."""
    task = StoryTask(story_key="1-1-a", epic=1)
    assert (task.worked_s, task.restart_worked_s, task.worked_since) == (None, None, None)
    task.clock_bank(100.0)  # closed: a no-op, still untracked
    assert task.worked_s is None
    task.clock_open(100.0)
    assert (task.worked_s, task.restart_worked_s, task.worked_since) == (0.0, 0.0, 100.0)
    task.clock_open(130.0)  # already open: the stretch keeps its start
    assert task.worked_since == 100.0
    task.clock_bank(160.0)
    assert (task.worked_s, task.restart_worked_s, task.worked_since) == (60.0, 60.0, 160.0)
    task.clock_bank(150.0)  # the wall stepped back: clamped at 0
    assert (task.worked_s, task.restart_worked_s, task.worked_since) == (60.0, 60.0, 150.0)
    task.clock_bank(175.5)
    assert (task.worked_s, task.restart_worked_s) == (85.5, 85.5)
    assert task.clock_is_open


def test_story_task_clock_restart_keeps_cumulative():
    """A restart zeroes only `restart_worked_s`; `worked_s` keeps every earlier
    attempt, and the next stretch counts toward both. A never-opened clock refuses
    a restart."""
    task = StoryTask(story_key="1-1-a", epic=1)
    with pytest.raises(ValueError, match="never-opened"):
        task.clock_restart(0.0)
    task.clock_open(0.0)
    task.clock_close(50.0)
    task.clock_open(200.0)
    task.clock_restart(200.0)
    assert (task.worked_s, task.restart_worked_s) == (50.0, 0.0)
    task.clock_close(230.0)
    assert (task.worked_s, task.restart_worked_s, task.worked_since) == (80.0, 30.0, None)


def test_story_task_clock_restart_banks_the_open_stretch_first():
    """A restart on a clock already open banks the stretch up to the restart
    before zeroing the fresh figure, so `restart_worked_s` never counts time from
    before the restart; the cumulative keeps it.

    ABLATION: drop the `clock_bank(now)` in `clock_restart` and the next bank
    credits the restart figure with 40 s, the 20 s before the restart included."""
    task = StoryTask(story_key="1-1-a", epic=1)
    task.clock_open(100.0)
    task.clock_restart(120.0)
    assert (task.worked_s, task.restart_worked_s, task.worked_since) == (20.0, 0.0, 120.0)
    task.clock_bank(140.0)
    assert (task.worked_s, task.restart_worked_s) == (40.0, 20.0)


@pytest.mark.parametrize("bad", [-5.0, float("nan"), float("inf"), float("-inf"), 0.0])
def test_story_task_clock_exclude_ignores_negative_and_non_finite(bad):
    task = StoryTask(story_key="1-1-a", epic=1)
    task.clock_open(0.0)
    task.clock_close(100.0)
    task.clock_exclude(bad)
    assert (task.worked_s, task.restart_worked_s) == (100.0, 100.0)


def test_story_task_clock_exclude_floors_at_zero():
    """An adapter-measured wait is subtracted from both totals, each floored at 0
    (the restart figure can be shorter than the wait); an untracked clock stays
    untracked rather than turning into 0.

    ABLATION: drop the `max(0.0, ...)` floor on `restart_worked_s` and it reads
    negative."""
    task = StoryTask(story_key="1-1-a", epic=1)
    task.clock_exclude(30.0)
    assert (task.worked_s, task.restart_worked_s) == (None, None)
    task.clock_open(0.0)
    task.clock_bank(100.0)
    task.clock_restart(100.0)
    task.clock_close(140.0)
    assert (task.worked_s, task.restart_worked_s) == (140.0, 40.0)
    task.clock_exclude(60.0)
    assert (task.worked_s, task.restart_worked_s) == (80.0, 0.0)
    task.clock_exclude(500.0)
    assert (task.worked_s, task.restart_worked_s) == (0.0, 0.0)


def test_story_task_clock_close_and_discard():
    """`clock_close` banks the open stretch then closes; `clock_discard_open`
    closes WITHOUT banking (an unknowable end), keeping the banked totals. Both
    are no-ops on a closed clock."""
    task = StoryTask(story_key="1-1-a", epic=1)
    task.clock_close(10.0)
    assert (task.worked_s, task.worked_since) == (None, None)
    task.clock_open(0.0)
    task.clock_close(40.0)
    assert (task.worked_s, task.restart_worked_s, task.worked_since) == (40.0, 40.0, None)
    assert not task.clock_is_open
    task.clock_close(90.0)  # already closed: nothing banked
    assert task.worked_s == 40.0
    task.clock_open(100.0)
    task.clock_discard_open()
    assert (task.worked_s, task.restart_worked_s, task.worked_since) == (40.0, 40.0, None)


_CLOCK_KEYS = ("worked_s", "restart_worked_s", "worked_since")


def test_story_task_clock_fields_present_only_roundtrip():
    """The clock keys are written only once the clock has opened: a legacy task
    dict (none of them) round-trips with no new key, so legacy-shaped state stays
    byte-stable and reads back untracked (None, never 0). An opened clock
    round-trips its values, an open stretch's start included.

    ABLATION: make `to_dict` write the three keys unconditionally and the
    legacy round trip grows them."""
    legacy = StoryTask(story_key="1-1-a", epic=1).to_dict()
    assert not set(_CLOCK_KEYS) & legacy.keys()
    back = StoryTask.from_dict(json.loads(json.dumps(legacy)))
    assert (back.worked_s, back.restart_worked_s, back.worked_since) == (None, None, None)
    assert json.dumps(back.to_dict(), sort_keys=True) == json.dumps(legacy, sort_keys=True)

    task = StoryTask(story_key="1-1-a", epic=1)
    task.clock_open(1000.0)
    task.clock_bank(1090.5)
    task.clock_restart(1090.5)
    task.clock_bank(1100.0)
    doc = json.loads(json.dumps(task.to_dict()))
    assert {k: doc[k] for k in _CLOCK_KEYS} == {
        "worked_s": 100.0,
        "restart_worked_s": 9.5,
        "worked_since": 1100.0,
    }
    back = StoryTask.from_dict(doc)
    assert (back.worked_s, back.restart_worked_s, back.worked_since) == (100.0, 9.5, 1100.0)

    task.clock_close(1100.0)  # closed: worked_since persists as null
    closed = StoryTask.from_dict(json.loads(json.dumps(task.to_dict())))
    assert (closed.worked_s, closed.worked_since) == (100.0, None)
    assert "worked_since" in task.to_dict()


def test_story_task_clock_field_refuses_a_non_number():
    doc = StoryTask(story_key="1-1-a", epic=1).to_dict()
    doc["worked_s"] = "12"
    with pytest.raises(ValueError, match="worked-time field"):
        StoryTask.from_dict(doc)


def test_story_task_refuses_a_corrupt_ticket_binding():
    """A binding that is not an object is a corrupt state file: loading refuses it
    rather than dropping the ticket a resume needs. Ablation (performed): read a
    non-mapping as None and this FAILS."""
    d = StoryTask(story_key="2.1", epic=0).to_dict()
    d["ticket"] = "2.1"
    with pytest.raises(ValueError, match="ticket binding"):
        StoryTask.from_dict(d)


def test_ticket_pause_stages_are_distinct():
    stages = (PAUSE_TICKET_HITL, PAUSE_TICKET_REFINE, PAUSE_TICKET_TREE)
    assert stages == ("ticket-hitl", "ticket-refine", "ticket-tree")


def test_sweeps_refused_round_trips():
    """#501's visibility record: trigger -> a closed SWEEP_REFUSED_* slug.

    Kept apart from `sweeps_triggered` deliberately — that list is the re-fire
    latch, and a refusal must not spend it. The two are independent here."""
    state = _state()
    state.sweeps_refused["run-end"] = SWEEP_REFUSED_DIRTY
    state.sweeps_refused["epic-1"] = SWEEP_REFUSED_NOT_STARTED
    back = RunState.from_dict(json.loads(json.dumps(state.to_dict())))
    assert back.sweeps_refused == {"run-end": "dirty", "epic-1": "not-started"}
    assert back.sweeps_triggered == []


def test_sweeps_refused_defaults_when_absent_from_dict():
    """A state.json written before #501 carries no `sweeps_refused` key at all.

    Ablation: change from_dict's `d.get("sweeps_refused", {})` to
    `d["sweeps_refused"]`. This test fails with KeyError; the round-trip above
    stays green, because to_dict always writes the key. The two tests cover
    disjoint halves — neither substitutes for the other."""
    d = _state().to_dict()
    del d["sweeps_refused"]
    assert RunState.from_dict(d).sweeps_refused == {}


def test_sweep_decision_quarantines_round_trip():
    """DW-124. The two dispositions a sweep run reaches about a decision — skipped
    unattended, and answer dropped — are the run's own, so they ride `state.json`
    and a pause/resume of the SAME run does not re-announce them. `list[str]` and
    not `set[str]` because `save_state` serializes through `json.dumps`, which
    cannot encode a set; `sweeps_triggered` beside them already has that shape.

    `sweep_unlanded_decisions` (DW-200) rides the same way for a different reason,
    and is deliberately not folded into either: it records a VERDICT — this `build`
    answer's `decision:` line never landed — observed in the decision phase and
    consumed in materialization, so an interruption between those two phases must
    not lose it. The drop that announces it clears it, so the two lists never both
    hold an id.

    The dumps/loads here is the point: a set would raise on the way out."""
    state = _state()
    assert state.sweep_skipped_decisions == [] and state.sweep_dropped_decisions == []
    assert state.sweep_unlanded_decisions == []
    state.sweep_skipped_decisions.append("DW-1")
    state.sweep_dropped_decisions.extend(["DW-2", "DW-3"])
    state.sweep_unlanded_decisions.append("DW-4")
    back = RunState.from_dict(json.loads(json.dumps(state.to_dict())))
    assert back.sweep_skipped_decisions == ["DW-1"]
    assert back.sweep_dropped_decisions == ["DW-2", "DW-3"]
    assert back.sweep_unlanded_decisions == ["DW-4"]


def test_sweep_decision_quarantines_default_when_absent_from_dict():
    """A `state.json` written before DW-124 carries neither key, and must resume
    exactly as it does today: both quarantines empty, every decision re-evaluated.

    A `state.json` written before DW-200 is the same case for the third list, and
    the default matters more there than for a quarantine: reading it absent as
    empty means an old paused run resumes with no unlanded verdicts, which is
    exactly what it had.

    Ablation: change from_dict's `d.get("sweep_dropped_decisions", [])` to
    `d["sweep_dropped_decisions"]` (or the same for `sweep_unlanded_decisions`)
    and this fails with KeyError while the round-trip above stays green — to_dict
    always writes all three keys, so the two tests cover disjoint halves."""
    d = _state().to_dict()
    del d["sweep_skipped_decisions"]
    del d["sweep_dropped_decisions"]
    del d["sweep_unlanded_decisions"]
    back = RunState.from_dict(d)
    assert back.sweep_skipped_decisions == [] and back.sweep_dropped_decisions == []
    assert back.sweep_unlanded_decisions == []


def test_sweep_decision_quarantines_coerce_their_elements():
    """Coerced with `str()` like `sweeps_triggered`'s elements: a hand-edited or
    foreign state file is reachable, and every consumer membership-tests these
    lists against a DW id string.

    Ablation: drop any `str()` in from_dict and the matching half fails."""
    d = _state().to_dict()
    d["sweep_skipped_decisions"] = [1]
    d["sweep_dropped_decisions"] = [2]
    d["sweep_unlanded_decisions"] = [3]
    back = RunState.from_dict(d)
    assert back.sweep_skipped_decisions == ["1"] and back.sweep_dropped_decisions == ["2"]
    assert back.sweep_unlanded_decisions == ["3"]


def test_sweep_ledger_in_doubt_round_trips():
    """DW-218/219. The sweep's ledger-publication doubt is CYCLE-scoped on the
    engine instance (`_ledger_in_doubt`, `_close_ledger_in_doubt`) and so is lost
    the moment the process ends — which is precisely what a stop request observed
    in the withheld branch, or a crash between the arming site and the dispatch
    gate's report, does. The RUN's copy of the verdict rides `state.json` so the
    resume withholds instead of dispatching.

    A plain bool, so `json.dumps` encodes it directly; the dumps/loads here is the
    same round-trip discipline the three lists above carry.

    Ablation: delete `"sweep_ledger_in_doubt"` from `to_dict` and this fails while
    the absent-key row below stays green — to_dict always writes the key, so the
    two rows cover disjoint halves."""
    state = _state()
    assert state.sweep_ledger_in_doubt is False
    state.sweep_ledger_in_doubt = True
    back = RunState.from_dict(json.loads(json.dumps(state.to_dict())))
    assert back.sweep_ledger_in_doubt is True


def test_sweep_ledger_in_doubt_defaults_when_absent_from_dict():
    """A `state.json` written before DW-218/219 carries no such key, and reading it
    absent as False is what makes an old paused run resume with no doubt — which is
    exactly what it had. The default is the SAFE direction only because no such run
    ever armed the latch; a True default would withhold every bundle of every
    resumed sweep in the archive.

    Ablation: change from_dict's `d.get("sweep_ledger_in_doubt", False)` to
    `d["sweep_ledger_in_doubt"]` and this fails with KeyError."""
    d = _state().to_dict()
    del d["sweep_ledger_in_doubt"]
    assert RunState.from_dict(d).sweep_ledger_in_doubt is False


def test_sweep_ledger_in_doubt_coerces_a_hand_edited_value():
    """Coerced with `bool()` the way `finished`/`stopped`/`crashed` are, so every
    reader of `_ledger_unfit_to_publish()` sees a bool rather than whatever a
    hand-edited or foreign state file put there. The gate is an `or` chain, so a
    truthy non-bool would work by accident today and stop working the moment a
    reader asserts identity.

    Ablation: drop the `bool()` in from_dict and the `is True` / `is False` below
    fail on the coerced values."""
    d = _state().to_dict()
    d["sweep_ledger_in_doubt"] = 1
    assert RunState.from_dict(d).sweep_ledger_in_doubt is True
    d["sweep_ledger_in_doubt"] = ""
    assert RunState.from_dict(d).sweep_ledger_in_doubt is False


def test_sweeps_refused_coerces_both_halves():
    """Both halves are coerced with str(). The value is the JSON-reachable one —
    a number survives a dumps/loads round trip as a number — and the key is
    reachable from a hand-edited or foreign state file. Coercion here is the
    precondition for diagnostics' `looks_like_identifier` filter, which is typed
    over strings on both sides.

    Ablation: drop either `str()` in from_dict and the matching half fails."""
    d = _state().to_dict()
    d["sweeps_refused"] = {1: 2}
    assert RunState.from_dict(d).sweeps_refused == {"1": "2"}


def test_attach_session_usage_folds_usage_into_record_and_totals():
    task = _task_with_session()
    task.attach_session_usage("1-1-a-dev-1", TokenUsage(input_tokens=10, output_tokens=5))
    assert task.sessions[0].usage is not None
    assert task.sessions[0].usage.total == 15
    assert task.tokens.total == 15


def test_attach_session_usage_raises_on_unknown_task_id():
    task = _task_with_session()
    with pytest.raises(KeyError):
        task.attach_session_usage("nope", TokenUsage(input_tokens=1))


def test_attach_session_usage_is_noop_on_none():
    task = _task_with_session()
    task.attach_session_usage("1-1-a-dev-1", None)
    assert task.sessions[0].usage is None
    assert task.tokens.total == 0


def test_attach_session_usage_does_not_double_count_existing_usage():
    task = _task_with_session(usage=TokenUsage(input_tokens=10, output_tokens=5))
    task.attach_session_usage("1-1-a-dev-1", TokenUsage(input_tokens=100))
    assert task.sessions[0].usage.total == 15  # original usage kept
    assert task.tokens.total == 15


def test_attach_session_usage_copies_observed_models():
    task = _task_with_session()
    task.attach_session_usage("1-1-a-dev-1", TokenUsage(input_tokens=1, models=("m1", "m2")))
    assert task.sessions[0].models == ("m1", "m2")
    assert task.sessions[0].model == ""  # the configured model is untouched


@pytest.mark.parametrize("models", [None, ()])
def test_attach_session_usage_leaves_models_empty_when_unobserved(models):
    task = _task_with_session()
    task.attach_session_usage("1-1-a-dev-1", TokenUsage(input_tokens=1, models=models))
    assert task.sessions[0].models == ()


def test_attach_session_usage_copies_the_per_model_split():
    """DW-618: a non-empty `by_model` lands on the record's `tokens_by_model`
    and never on the task total, which counts the usage once.

    Ablation: drop the `by_model` copy and the record's map stays empty."""
    task = _task_with_session()
    split = {"m1": TokenUsage(input_tokens=3), UNATTRIBUTED_MODEL: TokenUsage(input_tokens=1)}
    task.attach_session_usage(
        "1-1-a-dev-1", TokenUsage(input_tokens=4, models=("m1",), by_model=split)
    )
    assert task.sessions[0].tokens_by_model == split
    assert task.tokens == TokenUsage(input_tokens=4)


@pytest.mark.parametrize("by_model", [None, {}])
def test_attach_session_usage_leaves_the_split_empty_when_absent(by_model):
    task = _task_with_session()
    task.attach_session_usage("1-1-a-dev-1", TokenUsage(input_tokens=1, by_model=by_model))
    assert task.sessions[0].tokens_by_model == {}


def test_token_usage_by_model_is_diagnostic_only():
    """`by_model` re-cuts a figure without changing it: equality, `add` and the
    persisted dict ignore it, and a hand-built TokenUsage defaults to None.

    Ablation: drop `compare=False` and the equality assertion fails."""
    usage = TokenUsage(input_tokens=10, by_model={"m": TokenUsage(input_tokens=10)})
    assert usage == TokenUsage(input_tokens=10)
    assert TokenUsage().by_model is None
    assert "by_model" not in usage.to_dict()
    total = TokenUsage()
    total.add(usage)
    assert total.by_model is None
    assert TokenUsage.from_dict(usage.to_dict()).by_model is None


def test_settle_by_model_orders_by_models_and_folds_strays():
    """Model buckets follow `models` order; a None bucket and any key outside
    `models` fold into the sentinel, which is dropped when zero.

    Ablation: keep a stray key as-is and the key invariant breaks."""
    buckets = {
        None: TokenUsage(input_tokens=1),
        "b": TokenUsage(output_tokens=2),
        "stray": TokenUsage(input_tokens=4),
        "a": TokenUsage(input_tokens=8),
    }
    settled = settle_by_model(buckets, ("a", "b", "unused"))
    assert list(settled) == ["a", "b", UNATTRIBUTED_MODEL]
    assert settled[UNATTRIBUTED_MODEL] == TokenUsage(input_tokens=5)
    assert settle_by_model({None: TokenUsage(), "a": TokenUsage()}, ("a",)) == {"a": TokenUsage()}


def test_token_usage_unread_is_diagnostic_only():
    """`unread` qualifies a figure without changing it: equality, `add` and the
    persisted dict ignore it, so a skip never alters stored totals or `--json`.

    Ablation: drop `compare=False` and the equality assertion fails."""
    usage = TokenUsage(input_tokens=10, unread=("rollout-x.jsonl: OSError",))
    assert usage == TokenUsage(input_tokens=10)
    assert "unread" not in usage.to_dict()
    total = TokenUsage()
    total.add(usage)
    assert total.unread == ()


def test_token_usage_models_is_diagnostic_only():
    """`models` describes a figure without changing it: equality, `add` and the
    persisted dict ignore it, and a hand-built TokenUsage defaults to None (no
    model source), never `()`.

    Ablation: drop `compare=False` and the equality assertion fails."""
    usage = TokenUsage(input_tokens=10, models=("claude-opus-5-5",))
    assert usage == TokenUsage(input_tokens=10)
    assert TokenUsage().models is None
    assert "models" not in usage.to_dict()
    total = TokenUsage()
    total.add(usage)
    assert total.models is None
    assert TokenUsage.from_dict(usage.to_dict()).models is None


def test_session_record_result_json_round_trips():
    record = SessionRecord(
        task_id="1-1-a-dev-1",
        role="dev",
        status="completed",
        result_json={"workflow": "auto-dev", "status": "done"},
    )
    back = SessionRecord.from_dict(record.to_dict())
    assert back.result_json == {"workflow": "auto-dev", "status": "done"}


def test_session_record_result_json_defaults_none_for_legacy_state():
    doc = SessionRecord(task_id="1-1-a-dev-1", role="dev", status="completed").to_dict()
    del doc["result_json"]  # state.json from before the field existed
    assert SessionRecord.from_dict(doc).result_json is None


def test_session_record_adapter_identity_round_trips():
    record = SessionRecord(
        task_id="1-1-a-dev-1",
        role="dev",
        status="completed",
        adapter="claude",
        model="opus",
    )
    back = SessionRecord.from_dict(record.to_dict())
    assert back.adapter == "claude"
    assert back.model == "opus"


def test_session_record_adapter_identity_defaults_for_legacy_state():
    # a state.json from before #153 has no adapter/model keys — it must load with
    # "" defaults (adapter "" flags a record that predates identity stamping)
    doc = SessionRecord(task_id="1-1-a-dev-1", role="dev", status="completed").to_dict()
    del doc["adapter"]
    del doc["model"]
    back = SessionRecord.from_dict(doc)
    assert back.adapter == ""
    assert back.model == ""


def test_session_record_label_round_trips_and_defaults_for_legacy_state():
    record = SessionRecord(task_id="1-1-a-tea.gate-1", role="dev", status="completed")
    record.label = "tea.gate"
    assert SessionRecord.from_dict(record.to_dict()).label == "tea.gate"
    doc = record.to_dict()
    del doc["label"]  # state.json from before the field existed
    assert SessionRecord.from_dict(doc).label == ""


def test_session_record_models_round_trip_and_default():
    record = SessionRecord(task_id="1-1-a-dev-1", role="dev", status="completed")
    doc = record.to_dict()
    assert "models" not in doc  # empty is not written
    assert SessionRecord.from_dict(doc).models == ()  # absent key (legacy state)
    record.models = ("claude-opus-5-5", "claude-haiku-5-5")
    doc = record.to_dict()
    assert doc["models"] == ["claude-opus-5-5", "claude-haiku-5-5"]
    assert SessionRecord.from_dict(doc).models == ("claude-opus-5-5", "claude-haiku-5-5")
    # only a list of str is accepted from a hand-edited or foreign state file
    for bad in ("claude-opus-5-5", ["claude-opus-5-5", 3], {"m": 1}, None):
        doc["models"] = bad
        assert SessionRecord.from_dict(doc).models == ()


def test_session_record_tokens_by_model_round_trip_and_default():
    """DW-618: written only when non-empty, so a legacy-shaped record's dict
    is unchanged; read back tolerantly, skipping a malformed entry.

    Ablation: write the key unconditionally and the legacy doc gains it."""
    record = SessionRecord(task_id="1-1-a-dev-1", role="dev", status="completed")
    legacy = record.to_dict()
    assert "tokens_by_model" not in legacy  # empty is not written
    assert SessionRecord.from_dict(legacy).tokens_by_model == {}  # absent key
    assert SessionRecord.from_dict(legacy).to_dict() == legacy  # byte-stable
    record.tokens_by_model = {
        "claude-opus-5-5": TokenUsage(input_tokens=3, cache_read_tokens=9),
        UNATTRIBUTED_MODEL: TokenUsage(output_tokens=1),
    }
    doc = record.to_dict()
    assert doc["tokens_by_model"] == {
        "claude-opus-5-5": TokenUsage(input_tokens=3, cache_read_tokens=9).to_dict(),
        UNATTRIBUTED_MODEL: TokenUsage(output_tokens=1).to_dict(),
    }
    back = SessionRecord.from_dict(json.loads(json.dumps(doc)))
    assert back.tokens_by_model == record.tokens_by_model
    assert back.to_dict() == doc
    for bad in ("x", ["m"], None, 3):
        doc["tokens_by_model"] = bad
        assert SessionRecord.from_dict(doc).tokens_by_model == {}
    doc["tokens_by_model"] = {
        "ok": {"input_tokens": 2},
        "not-a-dict": 5,
        "bad-count": {"input_tokens": "lots"},
    }
    assert SessionRecord.from_dict(doc).tokens_by_model == {"ok": TokenUsage(input_tokens=2)}


@pytest.mark.parametrize(
    ("field", "value", "legacy_default"),
    [
        ("followup_review_recommended", True, False),
        # DW-405/407: the escalated-from-COMMITTING fact
        ("migration_commit_escalated", True, False),
        # DW-429: the refused-a-rival latch
        ("migration_ledger_rival", True, False),
        # DW-436: the validation-retry rejection latch
        ("migration_rewrite_rejected", True, False),
        # DW-646: the uncharged-pause rewrite digest
        ("migration_uncharged_rewrite", "sha256:" + "a" * 64, None),
        ("followup_reviews_spent", 2, 0),
        ("resolved_redrive", True, False),
        ("plan_checkpoint_pending", True, False),
        ("sentinel_kind", "unresolved", ""),
        ("restore_patch", "artifacts/attempt.patch", None),
        ("token_budget_warned", True, False),
        (
            "dispatched_spec_file",
            "_bmad-output/implementation-artifacts/spec-1-1-a.md",
            None,
        ),
        # a pre-#860 state.json loads fail-closed: no absence was ever observed
        ("dispatched_spec_absent", True, False),
    ],
    ids=[
        "followup_review_recommended",
        "migration_commit_escalated",
        "migration_ledger_rival",
        "migration_rewrite_rejected",
        "migration_uncharged_rewrite",
        "followup_reviews_spent",
        "resolved_redrive",
        "plan_checkpoint_pending",
        "sentinel_kind",
        "restore_patch",
        "token_budget_warned",
        "dispatched_spec_file",
        "dispatched_spec_absent",
    ],
)
def test_story_task_scalar_field_round_trips_and_defaults_for_legacy_state(
    field, value, legacy_default
):
    """Each scalar StoryTask field survives a JSON round trip of state.json, and a
    state.json written before the field existed loads its legacy default. The legacy
    doc is built from a task holding the non-default value, so a load that ignored
    the missing key and kept a stale value would fail rather than pass by accident."""
    task = StoryTask(story_key="1-1-a", epic=1, **{field: value})
    restored = StoryTask.from_dict(json.loads(json.dumps(task.to_dict())))
    assert getattr(restored, field) == value

    doc = task.to_dict()
    del doc[field]  # state.json from before the field existed
    assert getattr(StoryTask.from_dict(doc), field) == legacy_default


@pytest.mark.parametrize("pending", [False, True])
def test_salvage_refile_pending_round_trips(pending):
    task = StoryTask(story_key="1-1-a", epic=1, salvage_refile_pending=pending)
    assert StoryTask.from_dict(task.to_dict()).salvage_refile_pending is pending


def test_salvage_refile_pending_defaults_false_for_legacy_state():
    doc = StoryTask(story_key="1-1-a", epic=1).to_dict()
    del doc["salvage_refile_pending"]
    assert StoryTask.from_dict(doc).salvage_refile_pending is False


@pytest.mark.parametrize("stamp", [0.0, 1764720000.125])
def test_gate_started_at_round_trips(stamp):
    task = StoryTask(story_key="1-1-a", epic=1, gate_started_at=stamp)
    restored = StoryTask.from_dict(json.loads(json.dumps(task.to_dict())))
    assert restored.gate_started_at == stamp


def test_gate_started_at_defaults_unstamped_for_legacy_state():
    doc = StoryTask(story_key="1-1-a", epic=1, gate_started_at=5.0).to_dict()
    del doc["gate_started_at"]  # state.json from before the stamp existed
    assert StoryTask.from_dict(doc).gate_started_at == 0.0


def test_migration_delivery_fields_round_trip():
    """DW-317: the completion identity, latch and replay counts survive state.json."""
    counts = {"converted": 2, "entries_now": 3, "open_now": 1}
    task = StoryTask(
        story_key="sweep-migrate",
        epic=0,
        migration_delivery_id="abc123",
        migration_delivery_pending=True,
        migration_delivery_counts=counts,
    )
    back = StoryTask.from_dict(json.loads(json.dumps(task.to_dict())))
    assert back.migration_delivery_id == "abc123"
    assert back.migration_delivery_pending is True
    assert back.migration_delivery_counts == counts


def test_migration_delivery_fields_default_for_pre_upgrade_state():
    doc = StoryTask(story_key="sweep-migrate", epic=0).to_dict()
    for key in (
        "migration_delivery_id",
        "migration_delivery_pending",
        "migration_delivery_counts",
    ):
        del doc[key]
    back = StoryTask.from_dict(doc)
    assert back.migration_delivery_id is None
    assert back.migration_delivery_pending is False
    assert back.migration_delivery_counts is None


def test_legacy_park_eligible_state_loads_but_is_not_persisted():
    """Retired authorization state is tolerated but cannot influence new runs."""
    doc = StoryTask(story_key="1-1-a", epic=1).to_dict()
    doc["park_eligible"] = True

    loaded = StoryTask.from_dict(doc)

    assert not hasattr(loaded, "park_eligible")
    assert "park_eligible" not in loaded.to_dict()


def test_verify_outcome_park_fields_are_absent_by_default():
    """Both park fields are opt-in on the one leg that waives proof-of-work, and
    every other outcome must leave them at the inert pair — `park_proof_skipped`
    is what `Engine._verify_dev_artifacts` journals on, so a default of True
    anywhere would file every ordinary story as a waived gate.

    They are asserted TOGETHER because the whole point of splitting them is that
    `park_zero_diff is None` no longer means "no waiver": on a waived leg whose
    probe faulted it means "unknown", and only `park_proof_skipped` separates the
    two."""
    assert VerifyOutcome.passed().park_proof_skipped is False
    assert VerifyOutcome.passed().park_zero_diff is None
    assert VerifyOutcome.retry("nope").park_proof_skipped is False
    assert VerifyOutcome.retry("nope").park_zero_diff is None
    assert VerifyOutcome.escalate("boom").park_proof_skipped is False
    assert VerifyOutcome.escalate("boom").park_zero_diff is None

    # settable, and independently: the waived-but-unanswerable pair is a real
    # state, not an unreachable combination
    waived = VerifyOutcome.passed(park_proof_skipped=True, park_zero_diff=True)
    assert waived.park_proof_skipped is True and waived.park_zero_diff is True
    unknown = VerifyOutcome.passed(park_proof_skipped=True)
    assert unknown.park_proof_skipped is True and unknown.park_zero_diff is None


def test_usage_relaunch_counters_round_trip_and_default_on_old_state():
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        attempt=3,
        review_cycle=4,
        dev_usage_relaunches=2,
        review_usage_relaunches=1,
    )
    back = StoryTask.from_dict(task.to_dict())
    assert back.dev_usage_relaunches == 2
    assert back.review_usage_relaunches == 1
    # the refunds are subtracted only in the charged views; the raw counters stand
    assert back.attempt == 3 and back.review_cycle == 4
    assert back.charged_attempts == 1
    assert back.charged_review_cycles == 3
    assert back.usage_relaunches == 3
    # state.json from before the fields existed reads as no refunds
    doc = task.to_dict()
    del doc["dev_usage_relaunches"]
    del doc["review_usage_relaunches"]
    old = StoryTask.from_dict(doc)
    assert old.dev_usage_relaunches == 0
    assert old.review_usage_relaunches == 0
    assert old.charged_attempts == 3
    assert old.charged_review_cycles == 4
    assert old.usage_relaunches == 0


def test_generation_round_trips():
    task = StoryTask(story_key="1-1-a", epic=1, generation=2)
    assert StoryTask.from_dict(task.to_dict()).generation == 2


def test_generation_defaults_zero_for_legacy_state():
    """A run in flight across the upgrade must resume at generation 0, which is the
    value `engine._session_task_id` renders as no suffix at all — so every task id
    already on disk still matches and its `tasks/` directory is still found (#705)."""
    doc = StoryTask(story_key="1-1-a", epic=1).to_dict()
    del doc["generation"]  # state.json from before the field existed
    assert StoryTask.from_dict(doc).generation == 0


def test_escalations_resolved_upto_round_trips():
    task = StoryTask(story_key="1-1-a", epic=1, escalations_resolved_upto=3)
    assert StoryTask.from_dict(task.to_dict()).escalations_resolved_upto == 3


def test_escalations_resolved_upto_defaults_zero_for_legacy_state():
    """A `state.json` written before DW-11 must resume UNFILTERED. 0 is the value
    `resolve._gather_escalations` reads as "nothing answered yet", so every escalation
    the run recorded is still shown and nothing is reported withheld — byte-for-byte
    today's behavior. Any other default would hide entries the human never saw, on a
    run that was mid-escalation across the upgrade."""
    doc = StoryTask(story_key="1-1-a", epic=1).to_dict()
    del doc["escalations_resolved_upto"]  # state.json from before the field existed
    assert StoryTask.from_dict(doc).escalations_resolved_upto == 0


def test_env_fault_site_round_trips_and_defaults_none():
    task = StoryTask(story_key="1-1-a", epic=1, env_fault_site="probe:decision:dev")
    restored = StoryTask.from_dict(json.loads(json.dumps(task.to_dict())))
    assert restored.env_fault_site == "probe:decision:dev"
    assert StoryTask(story_key="1-1-a", epic=1).env_fault_site is None
    doc = StoryTask(story_key="1-1-a", epic=1).to_dict()
    del doc["env_fault_site"]  # state.json from before the field existed
    assert StoryTask.from_dict(doc).env_fault_site is None


def test_env_fault_sites_vocabulary():
    assert ENV_FAULT_SITES == {
        "verify:dev",
        "verify:fix",
        "verify:review",
        "probe:decision:dev",
        "probe:decision:fix",
        "probe:decision:review",
        "probe:decision:workflow",
        "probe:claim:dev",
        "probe:claim:fix",
        "probe:claim:review",
        "probe:claim:workflow",
        "probe:dispatch:dev",
        "probe:dispatch:review",
    }
    dispatch = {s for s in ENV_FAULT_SITES if s.startswith(ENV_FAULT_SITE_DISPATCH_PREFIX)}
    assert dispatch == {"probe:dispatch:dev", "probe:dispatch:review"}
    assert PAUSE_ENVIRONMENT == "environment"


def test_reverify_from_round_trips():
    task = StoryTask(story_key="1-1-a", epic=1, reverify_from="deferred")
    restored = StoryTask.from_dict(json.loads(json.dumps(task.to_dict())))
    assert restored.reverify_from == "deferred"


def test_reverify_from_defaults_empty_for_legacy_state():
    doc = StoryTask(story_key="1-1-a", epic=1).to_dict()
    del doc["reverify_from"]  # state.json from before the field existed
    assert StoryTask.from_dict(doc).reverify_from == ""
    doc["reverify_from"] = None  # a null is not a pending replay either
    assert StoryTask.from_dict(doc).reverify_from == ""


def test_reverify_from_unknown_value_is_kept_not_dropped():
    """Any non-empty latch means a replay is pending, so a value this version does
    not know (a newer writer's) must survive the read rather than silently turning
    the replay into a dev re-drive."""
    doc = StoryTask(story_key="1-1-a", epic=1).to_dict()
    doc["reverify_from"] = "from-the-future"
    assert StoryTask.from_dict(doc).reverify_from == "from-the-future"


def test_reverify_replayed_round_trips():
    task = StoryTask(story_key="1-1-a", epic=1, reverify_replayed="escalated")
    restored = StoryTask.from_dict(json.loads(json.dumps(task.to_dict())))
    assert restored.reverify_replayed == "escalated"


def test_reverify_replayed_defaults_empty_for_legacy_state():
    doc = StoryTask(story_key="1-1-a", epic=1).to_dict()
    del doc["reverify_replayed"]  # state.json from before the field existed (DW-527)
    assert StoryTask.from_dict(doc).reverify_replayed == ""
    doc["reverify_replayed"] = None  # a null is not a replay continuation either
    assert StoryTask.from_dict(doc).reverify_replayed == ""


def _dev_record(status: str) -> SessionRecord:
    return SessionRecord(task_id="1-1-a-dev-1", role="dev", status=status)


@pytest.mark.parametrize(
    ("site", "latest_dev_status", "expected"),
    [
        (None, "completed", False),
        ("not-a-site", "completed", False),
        ("verify:dev", None, True),
        ("verify:fix", None, True),
        ("verify:review", None, True),
        ("probe:decision:review", None, True),
        ("probe:decision:workflow", None, True),
        ("probe:claim:review", None, True),
        ("probe:claim:workflow", None, True),
        ("probe:dispatch:dev", "completed", False),
        ("probe:dispatch:review", "completed", False),
        ("probe:decision:dev", "completed", True),
        ("probe:decision:dev", "crashed", False),
        ("probe:decision:dev", None, False),
        ("probe:decision:fix", "completed", True),
        ("probe:decision:fix", "timeout", False),
        ("probe:claim:dev", "completed", True),
        ("probe:claim:dev", "crashed", False),
        ("probe:claim:dev", None, False),
        ("probe:claim:fix", "completed", True),
        ("probe:claim:fix", "timeout", False),
    ],
)
def test_env_fault_site_reverifiable_matrix(site, latest_dev_status, expected):
    """Dispatch sites fired before any session ran, and a decision- or claim-site
    fault after a crashed/timed-out dev (or fix — recorded under the dev role)
    session left no product: neither is reverifiable. Every other site in the closed vocabulary is.

    Ablation, performed: drop the latest-record status check and the `crashed` /
    `timeout` / no-record rows redden; drop the dispatch-prefix check and both
    dispatch rows redden."""
    task = StoryTask(story_key="1-1-a", epic=1, env_fault_site=site)
    if latest_dev_status is not None:
        # an older completed record must not vouch for the latest attempt
        task.sessions.append(_dev_record("completed"))
        task.sessions.append(
            SessionRecord(task_id="1-1-a-review-1", role="review", status="crashed")
        )
        task.sessions.append(_dev_record(latest_dev_status))
    assert env_fault_site_reverifiable(task) is expected


def test_rebase_spec_paths_on_reanchors_both_ownership_fields(tmp_path):
    """The read-side inverse of `_serialized_worktree_path`, on both fields at once.

    `to_dict` relativizes `spec_file` and `dispatched_spec_file` together, so a
    re-anchor that moved only one would leave a task naming two trees. Absolute
    values are already anchored (a spec outside the mount persists verbatim) and
    must pass through, which is also what makes the call idempotent.
    """
    mount = tmp_path / ".bmad-loop" / "runs" / "r1" / "worktrees" / "1-1-a"
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        spec_file="_out/accepted.md",
        dispatched_spec_file="_out/dispatched.md",
    )

    task.rebase_spec_paths_on(mount)

    assert task.spec_file == str(mount / "_out/accepted.md")
    assert task.dispatched_spec_file == str(mount / "_out/dispatched.md")

    # idempotent: a second pass finds both absolute and leaves them alone
    task.rebase_spec_paths_on(mount)
    assert task.spec_file == str(mount / "_out/accepted.md")
    assert task.dispatched_spec_file == str(mount / "_out/dispatched.md")


def test_rebase_spec_paths_on_leaves_absolute_and_empty_values_untouched(tmp_path):
    """An out-of-mount spec and an unbound field are both already correct.

    `_serialized_worktree_path` keeps a path verbatim exactly when
    `relative_to(worktree_path)` raises, so an absolute value beside a set
    `worktree_path` is the out-of-mount shape — joining it onto the mount would
    invent a path no tree contains. `None` must survive as `None` rather than
    becoming the mount root: `Path("")` is `.`, so a bare join would answer the
    tree root, which is a write target, not a spec.
    """
    outside = str(tmp_path / "outside" / "spec.md")
    task = StoryTask(story_key="1-1-a", epic=1, spec_file=outside)

    task.rebase_spec_paths_on(tmp_path / "alternate-root" / "wt")

    assert task.spec_file == outside
    assert task.dispatched_spec_file is None


def test_project_local_absolute_accepted_spec_becomes_canonical_relative(tmp_path):
    project = tmp_path / "project"
    spec = project / "artifacts" / "spec.md"
    spec.parent.mkdir(parents=True)
    spec.write_text("spec\n", encoding="utf-8")
    (project / "hop").mkdir()
    raw = str(project / "hop" / ".." / "artifacts" / "spec.md")
    task = StoryTask(story_key="1-1-a", epic=1, spec_file=raw)

    task.relativize_project_local_accepted_spec(project)

    assert task.spec_file == "artifacts/spec.md"


def test_prior_attempt_binding_survives_accepted_spec_relocation(tmp_path):
    """Only accepted-spec portability changes before fresh attempt binding."""
    project = tmp_path / "project"
    spec = project / "spec.md"
    project.mkdir()
    spec.write_text("spec\n", encoding="utf-8")
    old_dispatch = str(tmp_path / "old-worktree" / "spec.md")
    old_snapshot = b"prior attempt bytes\x00"
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        spec_file=str(spec),
        dispatched_spec_file=old_dispatch,
        dispatched_spec_snapshot=old_snapshot,
    )

    task.relativize_project_local_accepted_spec(project)

    assert task.spec_file == "spec.md"
    assert task.dispatched_spec_file == old_dispatch
    assert task.dispatched_spec_snapshot == old_snapshot


def test_external_and_symlink_external_accepted_specs_keep_their_spelling(tmp_path):
    project = tmp_path / "project"
    external = tmp_path / "external"
    project.mkdir()
    external.mkdir()
    spec = external / "spec.md"
    spec.write_text("spec\n", encoding="utf-8")
    link = project / "linked"
    link.symlink_to(external, target_is_directory=True)

    for raw in (str(spec), str(link / "spec.md")):
        task = StoryTask(story_key="1-1-a", epic=1, spec_file=raw)
        task.relativize_project_local_accepted_spec(project)
        assert task.spec_file == raw


def test_relative_accepted_spec_keeps_its_exact_spelling():
    """A relative value already carries the intended dispatch authority.

    Ablation: delete the absolute-path guard and ``./pyproject.toml`` is normalized
    to ``pyproject.toml``.
    """
    raw = "./pyproject.toml"
    task = StoryTask(story_key="1-1-a", epic=1, spec_file=raw)

    task.relativize_project_local_accepted_spec(Path.cwd())

    assert task.spec_file == raw


def test_missing_absolute_accepted_spec_is_unchanged(tmp_path):
    """A missing target has no canonical containment fact to transfer.

    INVERSE ablation: resolve the target non-strictly; the missing in-project
    spelling is rewritten despite having no accepted artifact.
    """
    project = tmp_path / "project"
    project.mkdir()
    raw = str(project / "missing.md")
    task = StoryTask(story_key="1-1-a", epic=1, spec_file=raw)

    task.relativize_project_local_accepted_spec(project)

    assert task.spec_file == raw


def test_non_file_absolute_accepted_spec_is_unchanged(tmp_path):
    """A contained directory cannot gain relative fallback authority.

    Ablation: remove the regular-file guard and the accepted directory is
    rewritten to a relative spelling that can probe an unrelated artifact root.
    """
    project = tmp_path / "project"
    directory = project / "artifacts" / "spec.md"
    directory.mkdir(parents=True)
    raw = str(directory)
    task = StoryTask(story_key="1-1-a", epic=1, spec_file=raw)

    task.relativize_project_local_accepted_spec(project)

    assert task.spec_file == raw


def test_resolution_fault_accepted_spec_is_unchanged(tmp_path, monkeypatch):
    """Uncertain canonical containment fails safe with the exact original spelling.

    INVERSE ablation: fall back to lexical containment after the resolution error;
    the faulted in-project absolute value is rewritten.
    """
    project = tmp_path / "project"
    project.mkdir()
    faulted = project / "faulted.md"
    refuse_to_resolve(monkeypatch, faulted)
    raw = str(faulted)
    task = StoryTask(story_key="1-1-a", epic=1, spec_file=raw)

    task.relativize_project_local_accepted_spec(project)

    assert task.spec_file == raw


def test_probe_fault_accepted_spec_is_unchanged_and_does_not_raise(tmp_path, monkeypatch):
    """The regular-file probe may not raise out of the relativizer (DW-116).

    `worktree_flow.run_isolated` calls this method BEFORE its first `try`, so an
    `OSError` here kills the whole run rather than leaving the spelling alone.

    The injected errno is deliberately NOT EACCES. An unsearchable parent cannot
    reach this probe at all: the `strict=True` resolve two lines above raises EACCES
    first, and the `except` already covers that. What CAN reach the probe is a TOCTOU
    between those two syscalls, or a non-EACCES `OSError` from the stat itself — so
    EIO is what this row injects. An EACCES injection would grade a shape that never
    occurs here.

    Ablation: move the probe back BELOW the `except` block and this row reddens with
    the `OSError` escaping the call.
    """
    project = tmp_path / "project"
    spec = project / "artifacts" / "spec.md"
    spec.parent.mkdir(parents=True)
    spec.write_text("spec\n", encoding="utf-8")
    raw = str(spec)
    resolved = spec.resolve()
    real_is_file = Path.is_file
    faulted: list[Path] = []

    def fake(self, *a, **kw):
        if Path(self) == resolved:
            faulted.append(Path(self))
            raise OSError(errno.EIO, "Input/output error")
        return real_is_file(self, *a, **kw)

    monkeypatch.setattr(Path, "is_file", fake)
    task = StoryTask(story_key="1-1-a", epic=1, spec_file=raw)

    task.relativize_project_local_accepted_spec(project)

    # the fault really fired on the arm this row grades — a path-identity predicate
    # would otherwise go green while probing nothing
    assert faulted == [resolved]
    assert task.spec_file == raw


def test_dispatched_spec_snapshot_round_trips_byte_exactly():
    snapshot = b"---\r\nstatus: ready-for-dev\r\n---\r\n\xffoperator intent\r\n"
    task = StoryTask(story_key="1-1-a", epic=1, dispatched_spec_snapshot=snapshot)

    restored = StoryTask.from_dict(json.loads(json.dumps(task.to_dict())))

    assert restored.dispatched_spec_snapshot == snapshot


def test_dispatched_spec_snapshot_defaults_none_for_legacy_state():
    doc = StoryTask(story_key="1-1-a", epic=1).to_dict()
    del doc["dispatched_spec_snapshot"]
    assert StoryTask.from_dict(doc).dispatched_spec_snapshot is None


@pytest.mark.parametrize(
    ("encoded", "cause_type"),
    [("%%%", binascii.Error), ("é", UnicodeEncodeError)],
    ids=["malformed-base64", "non-ascii"],
)
def test_dispatched_spec_snapshot_decode_error_names_story_and_field(encoded, cause_type):
    """Corrupt persisted authority fails with stable task and field context.

    Ablation: restore the inline unguarded decode and both rows leak their
    low-level exception type and message instead of this contextual ValueError.
    """
    doc = StoryTask(story_key="1-1-a", epic=1).to_dict()
    doc["dispatched_spec_snapshot"] = encoded

    with pytest.raises(
        ValueError,
        match=r"story '1-1-a': dispatched_spec_snapshot is not valid base64",
    ) as caught:
        StoryTask.from_dict(doc)

    assert type(caught.value) is ValueError
    assert isinstance(caught.value.__cause__, cause_type)


def test_board_advance_intended_round_trips_through_json():
    """#350's carry payload. The JSON leg is the point: this crosses state.json to
    reach the post-merge carry, and `_replay_unlatched_ledger_carries` reads it from
    a RELOADED state after a host loss, never from the object that recorded it."""
    task = StoryTask(story_key="1-1-a", epic=1, board_advance_intended="awaiting-operator")
    restored = StoryTask.from_dict(json.loads(json.dumps(task.to_dict())))
    assert restored.board_advance_intended == "awaiting-operator"


def test_board_advance_intended_defaults_none_for_legacy_state():
    doc = StoryTask(story_key="1-1-a", epic=1).to_dict()
    del doc["board_advance_intended"]  # state.json from before the field existed
    assert StoryTask.from_dict(doc).board_advance_intended is None


def test_board_advance_intended_keeps_none_distinct_from_a_status():
    """None means the sync never ran (a sweep bundle, stories mode, the legacy
    path) and is the whole of the carry's guard — collapsing it to "" would still
    read falsy, but a str() over None would coin the string "None" and hand the
    carry a target `advance` would refuse in silence."""
    doc = StoryTask(story_key="1-1-a", epic=1).to_dict()
    assert doc["board_advance_intended"] is None
    assert StoryTask.from_dict(doc).board_advance_intended is None


_DEFERRED_STATE_KEYS = (
    "baseline_ledger_digest",
    "pre_harvest_ledger",
    "pre_harvest_ledger_captured",
    "harvest_wrote_ledger",
    "ledger_changed_before_harvest",
    "harvested_deferrals",
    "bundle_closes_intended",
    "story_closes_intended",
    "accepted_dev_session_index",
    "harvest_carry_commit_pending",
    "isolated_ledger_carried",
    "ledger_seed_text",
    "pinned_config_rewrites",
)


def test_deferred_work_state_fields_round_trip_through_json():
    """All thirteen fields are hand-enumerated in both serializers. Non-default
    values make a missing line on either side observable, while the JSON leg pins
    the on-disk container shape rather than only an in-memory dataclass copy."""
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        baseline_ledger_digest="a" * 64,
        pre_harvest_ledger="",
        pre_harvest_ledger_captured=True,
        harvest_wrote_ledger=True,
        ledger_changed_before_harvest=True,
        harvested_deferrals=[{"origin": "spec-deferred abc", "title": "finding"}],
        bundle_closes_intended=["DW-3", "DW-7"],
        story_closes_intended=["DW-4"],
        accepted_dev_session_index=3,
        harvest_carry_commit_pending=True,
        isolated_ledger_carried=True,
        ledger_seed_text="# Deferred Work\n",
        pinned_config_rewrites={
            ".claude/settings.json": {"dialect": "claude-settings-json", "text": "{}\n"}
        },
    )
    restored = StoryTask.from_dict(json.loads(json.dumps(task.to_dict())))

    assert restored.baseline_ledger_digest == "a" * 64
    assert restored.pre_harvest_ledger == ""
    assert restored.pre_harvest_ledger is not None
    assert restored.pre_harvest_ledger_captured is True
    assert restored.harvest_wrote_ledger is True
    assert restored.ledger_changed_before_harvest is True
    assert restored.harvested_deferrals == [{"origin": "spec-deferred abc", "title": "finding"}]
    assert restored.bundle_closes_intended == ["DW-3", "DW-7"]
    assert restored.story_closes_intended == ["DW-4"]
    assert restored.accepted_dev_session_index == 3
    assert restored.harvest_carry_commit_pending is True
    assert restored.isolated_ledger_carried is True
    assert restored.ledger_seed_text == "# Deferred Work\n"
    assert restored.pinned_config_rewrites == {
        ".claude/settings.json": {"dialect": "claude-settings-json", "text": "{}\n"}
    }


def test_deferred_work_state_fields_default_for_one_old_state_dict():
    """A state.json written before this package has none of the thirteen keys.
    Every load must use ``d.get`` so resume reaches the old behavior instead of
    raising KeyError; one shared old document prevents testing only a subset."""
    doc = StoryTask(story_key="1-1-a", epic=1).to_dict()
    for key in _DEFERRED_STATE_KEYS:
        del doc[key]

    restored = StoryTask.from_dict(doc)
    assert restored.baseline_ledger_digest is None
    assert restored.pre_harvest_ledger is None
    assert restored.pre_harvest_ledger_captured is False
    assert restored.harvest_wrote_ledger is False
    assert restored.ledger_changed_before_harvest is False
    assert restored.harvested_deferrals == []
    assert restored.bundle_closes_intended == []
    assert restored.story_closes_intended == []
    assert restored.accepted_dev_session_index is None
    assert restored.harvest_carry_commit_pending is False
    assert restored.isolated_ledger_carried is False
    assert restored.ledger_seed_text is None
    assert restored.pinned_config_rewrites == {}


def test_rejected_dev_task_id_round_trips_and_defaults_for_old_state():
    """The DW-617 dev RETRY latch survives the JSON state file, and a state.json
    written before the field existed loads with it unarmed."""
    task = StoryTask(story_key="1-1-a", epic=1, rejected_dev_task_id="1-1-a-dev-2-g1")
    restored = StoryTask.from_dict(json.loads(json.dumps(task.to_dict())))
    assert restored.rejected_dev_task_id == "1-1-a-dev-2-g1"

    doc = StoryTask(story_key="1-1-a", epic=1).to_dict()
    del doc["rejected_dev_task_id"]
    assert StoryTask.from_dict(doc).rejected_dev_task_id == ""


def test_pre_harvest_ledger_preserves_absent_empty_and_text_states():
    """Empty text means an existing empty ledger; None means no file. Collapsing
    them would turn the common empty-ledger restore into an unlink."""
    for value in (None, "", "# Deferred Work\n"):
        restored = StoryTask.from_dict(
            StoryTask(story_key="1-1-a", epic=1, pre_harvest_ledger=value).to_dict()
        ).pre_harvest_ledger
        assert restored == value
        assert (restored is None) is (value is None)


def test_deferred_work_state_containers_do_not_alias_the_persisted_doc():
    doc = StoryTask(
        story_key="1-1-a",
        epic=1,
        harvested_deferrals=[
            {"title": "original", "metadata": {"labels": ["review"]}},
        ],
        bundle_closes_intended=["DW-1"],
    ).to_dict()
    restored = StoryTask.from_dict(doc)
    restored.harvested_deferrals[0]["title"] = "mutated"
    restored.harvested_deferrals[0]["metadata"]["labels"].append("follow-up")
    restored.bundle_closes_intended.append("DW-2")
    assert doc["harvested_deferrals"] == [
        {"title": "original", "metadata": {"labels": ["review"]}},
    ]
    assert doc["bundle_closes_intended"] == ["DW-1"]


def test_deferred_work_state_container_defaults_are_not_shared():
    one = StoryTask(story_key="1-1-a", epic=1)
    other = StoryTask(story_key="1-2-b", epic=1)
    one.harvested_deferrals.append({"title": "one"})
    one.bundle_closes_intended.append("DW-1")
    assert other.harvested_deferrals == []
    assert other.bundle_closes_intended == []


def test_preserve_ref_round_trips():
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        preserve_ref="attempt-preserve/run-1-abcd1234",
        preserve_partial=True,
    )
    restored = StoryTask.from_dict(task.to_dict())
    assert restored.preserve_ref == "attempt-preserve/run-1-abcd1234"
    # the partial marker must survive resume too, or a resumed run's defer notice
    # silently re-acquires the whole-attempt promise for a commits-only ref
    assert restored.preserve_partial is True


def test_preserve_ref_defaults_none_for_legacy_state():
    doc = StoryTask(story_key="1-1-a", epic=1).to_dict()
    del doc["preserve_ref"]  # state.json from before the field existed
    del doc["preserve_partial"]
    restored = StoryTask.from_dict(doc)
    assert restored.preserve_ref is None and restored.preserve_partial is False


def test_operator_actions_round_trip():
    task = StoryTask(
        story_key="1-1-a",
        epic=1,
        phase=Phase.AWAITING_OPERATOR,
        operator_actions=["buy the domain", "publish the DKIM TXT record"],
    )
    restored = StoryTask.from_dict(task.to_dict())
    # the phase travels as its plain token, so a parked run resumes parked
    assert restored.phase is Phase.AWAITING_OPERATOR
    assert task.to_dict()["phase"] == "awaiting-operator"
    # order is meaningful — the human works the list top-down
    assert restored.operator_actions == ["buy the domain", "publish the DKIM TXT record"]


def test_operator_actions_defaults_empty_for_legacy_state():
    doc = StoryTask(story_key="1-1-a", epic=1).to_dict()
    del doc["operator_actions"]  # state.json from before the field existed
    assert StoryTask.from_dict(doc).operator_actions == []


def test_operator_actions_are_not_shared_between_tasks():
    """`field(default_factory=list)` rather than a shared `[]` default: two parked
    stories in one run must not accumulate each other's actions."""
    one = StoryTask(story_key="1-1-a", epic=1)
    other = StoryTask(story_key="1-2-b", epic=1)
    one.operator_actions.append("buy the domain")
    assert other.operator_actions == []


def test_stopped_round_trips():
    state = _state(stopped=True)
    assert RunState.from_dict(state.to_dict()).stopped is True


def test_stopped_defaults_false_for_legacy_state():
    doc = _state().to_dict()
    del doc["stopped"]  # a state.json written before the field existed
    assert RunState.from_dict(doc).stopped is False


def test_run_filters_round_trip():
    state = _state(epic_filter=9, story_filter="9-0", max_stories=3)
    back = RunState.from_dict(state.to_dict())
    assert (back.epic_filter, back.story_filter, back.max_stories) == (9, "9-0", 3)


def test_run_filters_default_none_for_legacy_state():
    doc = _state().to_dict()
    for key in ("epic_filter", "story_filter", "max_stories"):
        del doc[key]  # a state.json written before the fields existed
    back = RunState.from_dict(doc)
    assert back.epic_filter is None and back.story_filter is None and back.max_stories is None


def test_clear_pause_also_clears_stopped():
    state = _state(stopped=True, paused_reason="escalation", paused_stage="x")
    state.clear_pause()
    assert state.stopped is False
    assert state.paused is False


def test_crashed_round_trips():
    state = _state(crashed=True, crash_error="RuntimeError: boom")
    loaded = RunState.from_dict(state.to_dict())
    assert loaded.crashed is True
    assert loaded.crash_error == "RuntimeError: boom"


def test_crashed_defaults_for_legacy_state():
    doc = _state().to_dict()
    del doc["crashed"]  # a state.json written before the fields existed
    del doc["crash_error"]
    loaded = RunState.from_dict(doc)
    assert loaded.crashed is False
    assert loaded.crash_error is None


def test_clear_pause_also_clears_crashed():
    state = _state(crashed=True, crash_error="RuntimeError: boom", paused_reason="crash")
    state.clear_pause()
    assert state.crashed is False
    assert state.crash_error is None
    assert state.paused is False


def test_usage_limit_pause_fields_round_trip_and_default_legacy():
    """DW-591: a usage-limit pause's reset and limit class persist; a state.json
    written before the fields existed loads both as None."""
    state = _state(
        paused_reason="usage limit: dev session stalled (x)",
        paused_reset_at="2026-10-25T19:20:00+07:00",
        paused_limit_class="wait",
    )
    loaded = RunState.from_dict(state.to_dict())
    assert loaded.paused_reset_at == "2026-10-25T19:20:00+07:00"
    assert loaded.paused_limit_class == "wait"
    legacy = state.to_dict()
    del legacy["paused_reset_at"]
    del legacy["paused_limit_class"]
    loaded = RunState.from_dict(legacy)
    assert loaded.paused_reset_at is None
    assert loaded.paused_limit_class is None


def test_clear_pause_also_clears_usage_limit_fields():
    state = _state(
        paused_reason="usage limit",
        paused_reset_at="2026-10-25T19:20:00+07:00",
        paused_limit_class="blocked",
    )
    state.clear_pause()
    assert state.paused_reset_at is None
    assert state.paused_limit_class is None


def test_record_pause_never_inherits_usage_limit_fields():
    """A pause that is not a usage limit stores None for both facts, even over
    values a previous pause left on the state (DW-591)."""
    state = _state()
    state.record_pause("usage limit", "escalation", "s1", reset_at="r", limit_class="wait")
    assert (state.paused_reset_at, state.paused_limit_class) == ("r", "wait")
    state.record_pause("CRITICAL escalation", "escalation", "s2")
    assert state.paused_reason == "CRITICAL escalation"
    assert state.paused_story_key == "s2"
    assert state.paused_reset_at is None
    assert state.paused_limit_class is None


def test_restore_pause_undoes_clear_pause():
    """`pause_snapshot` captures exactly the fields `clear_pause` clears, so a resume
    that fails before its engine starts can put the pause back. Every field is set
    to a non-default value: a field the snapshot missed would come back cleared."""
    state = _state(
        paused_reason="CRITICAL escalation",
        paused_stage="escalation",
        paused_story_key="s1",
        paused_reset_at="2026-10-25T19:20:00+07:00",
        paused_limit_class="wait",
        stopped=True,
        crashed=True,
        crash_error="RuntimeError: boom",
    )
    before = state.to_dict()
    snapshot = state.pause_snapshot()
    state.clear_pause()
    assert state.to_dict() != before
    state.restore_pause(snapshot)
    assert state.to_dict() == before


def test_cache_read_weight_from_snapshot():
    state = _state(policy_snapshot={"limits": {"cache_read_weight": 0.5}})
    assert state.cache_read_weight() == 0.5


def test_cache_read_weight_defaults_when_snapshot_absent():
    assert _state().cache_read_weight() == 0.1  # empty snapshot


def test_cache_read_weight_defaults_when_limits_missing():
    state = _state(policy_snapshot={"gates": {}})  # no limits section
    assert state.cache_read_weight() == 0.1


def test_cache_read_weight_defaults_when_limits_not_a_dict():
    state = _state(policy_snapshot={"limits": "oops"})
    assert state.cache_read_weight() == 0.1


def test_cache_read_weight_defaults_when_value_not_a_number():
    state = _state(policy_snapshot={"limits": {"cache_read_weight": "high"}})
    assert state.cache_read_weight() == 0.1


def test_release_spec_paths_from_mount_relativizes_the_accepted_spec():
    """The accepted spec goes back to the spelling the REPLACEMENT mount re-resolves.

    `_discard_unit_for_restart` deletes the mount and the next attempt mounts a fresh
    one carrying the same story's spec at the same relative place. An absolute path
    into the deleted tree is what `verify.resolve_spec_path` passes through untouched,
    so `_dispatched_spec_for_attempt` resolves it `strict=True` and the fresh attempt
    starts unbound; the relative spelling is re-probed against the live workspace and
    binds. `spec_file` outlives the attempt, so it is relativized rather than cleared.

    Ablation: drop the `_serialized_worktree_path` call from
    `release_spec_paths_from_mount` and this reddens on the absolute spelling.
    """
    task = StoryTask("1-1-a", 1)
    task.worktree_path = "/runs/r1/worktrees/1"
    task.spec_file = "/runs/r1/worktrees/1/_bmad-output/spec.md"

    task.release_spec_paths_from_mount()

    assert task.spec_file == "_bmad-output/spec.md"


def test_release_spec_paths_from_mount_clears_the_attempt_binding():
    """The attempt-owned pair died with its tree, and both halves go together.

    `dispatched_spec_file`/`dispatched_spec_snapshot` are the authority pair
    `recovery_flow` restores bytes through. A path without its snapshot is a shape
    `_bind_dispatched_spec_for_attempt` never persists, so clearing one and not the
    other would invent it.

    Ablation: drop either `= None` and this reddens on that half.
    """
    task = StoryTask("1-1-a", 1)
    task.worktree_path = "/runs/r1/worktrees/1"
    task.dispatched_spec_file = "/runs/r1/worktrees/1/_bmad-output/spec.md"
    task.dispatched_spec_snapshot = b"frozen bytes"

    task.release_spec_paths_from_mount()

    assert task.dispatched_spec_file is None
    assert task.dispatched_spec_snapshot is None


def test_release_spec_paths_from_mount_keeps_an_out_of_mount_spec_verbatim():
    """A spec outside the mount was never the mount's to give up.

    `_serialized_worktree_path` keeps such a path verbatim exactly when
    `relative_to` raises — the shared-artifact-dir shape that survives the re-drive.
    Relativizing it would be meaningless, and reusing that one helper is what makes
    the discarded-mount spelling and the persisted one agree by construction.

    Ablation: replace the helper call with an unconditional `relative_to`/join and
    this reddens (or raises) while the in-mount row above stays green.
    """
    task = StoryTask("1-1-a", 1)
    task.worktree_path = "/runs/r1/worktrees/1"
    task.spec_file = "/shared-artifacts/spec.md"

    task.release_spec_paths_from_mount()

    assert task.spec_file == "/shared-artifacts/spec.md"


# ------------------------------------------------------- result_mapping


@pytest.mark.parametrize(
    "document",
    [
        None,
        # truthy non-mappings: the shapes that RAISED out of `.get` before
        # DW-206, because `(doc or {})` substituted only on a falsy value
        ["nope"],
        "escalations",
        7,
        3.5,
        ("nope",),
        {"a", "b"},
        object(),
        # falsy non-mappings: the shapes the old idiom already absorbed
        [],
        "",
        0,
        False,
        (),
    ],
)
def test_result_mapping_answers_empty_for_every_non_mapping(document):
    """The one shape predicate every read of a session result document goes
    through. A result document is parsed JSON, so its top level can be any JSON
    value, while every consumer reads it with `.get` — so each truthy row here
    raised `AttributeError` at whichever frame touched it first (DW-206:
    `Engine._run_session`, one frame upstream of DW-181's own guards). All of
    them now refuse through the empty-document channel the absent-document row
    already takes.

    Ablation: replace the body with `result_json or {}` and every truthy
    non-mapping row reddens (it is returned as itself), while `None` and the
    falsy rows stay green — which is exactly why the falsy rows are here."""
    assert result_mapping(document) == {}


def test_result_mapping_returns_a_mapping_by_identity_never_a_copy():
    """Returning the caller's OWN object is load-bearing, not incidental:
    `Engine._reconcile_generic_terminal_status` mutates the document in place
    under its own `isinstance` guard, and `_dev_phase` / the review loop bind
    the result and pass it on. A copy would silently strand every such write.

    Ablation: return `dict(result_json)` instead and the `is` assertions redden
    while an `==` -only test would not notice."""
    document = {"spec_file": "x.md"}

    assert result_mapping(document) is document

    empty: dict = {}
    assert result_mapping(empty) is empty


def test_result_mapping_falsy_mapping_answers_identically_to_the_old_substitute():
    """`{}` is the one input the replaced `(doc or {})` idiom substituted for
    while the input was already the right shape. `isinstance` lets it fall
    through to `.get`, which answers the same thing the substitute would have —
    the equivalence that preserves field-read behavior at the converted sites."""
    assert result_mapping({}).get("spec_file") is None
    assert result_mapping(None).get("spec_file") is None


def test_result_mapping_absorbs_the_unchecked_session_record_rehydration():
    """`SessionRecord.from_dict` takes `result_json` off state.json with no shape
    check, so a hand-edited or corrupted run state is one of the two named
    producers of a non-mapping document. Reading that record through the
    predicate is total; reading it with `.get` is not."""
    record = SessionRecord.from_dict(
        {
            "task_id": "1-1-a-dev-1",
            "role": "dev",
            "status": "completed",
            "result_json": ["nope"],
        }
    )

    assert record.result_json == ["nope"]  # rehydrated verbatim, unchecked
    assert result_mapping(record.result_json) == {}


def test_artifact_publication_state_round_trips_and_releases_with_mount():
    task = StoryTask(story_key="dw-fix", epic=0)
    old = StoryTask.from_dict({"story_key": "dw-fix", "epic": 0, "phase": "pending"})
    assert old.artifact_baseline is None and old.artifact_payload is None
    assert old.artifact_source_digests is None
    assert old.artifact_tracked_source_oids is None
    assert old.artifact_acceptance_identity is None
    assert old.artifact_publication_complete is False
    assert old.integration_attempt is None
    task.artifact_baseline = {"report.bin": "before"}
    task.artifact_destination = "/project/artifacts"
    task.artifact_source_digests = {"report.bin": "accepted"}
    task.artifact_tracked_source_oids = {"tracked.bin": "blob-id"}
    task.artifact_acceptance_identity = "review:2"
    task.artifact_payload = {"report.bin": "AP8="}
    task.artifact_publication_complete = True
    task.integration_attempt = {
        "target_ref": "refs/heads/main",
        "strategy": "merge",
        "source_revision": "source",
        "operation_identity": "operation",
        "pre_target_revision": "before",
        "old_revision": "actual-before",
        "new_revision": "integrated",
    }
    loaded = StoryTask.from_dict(task.to_dict())
    assert loaded.artifact_baseline == task.artifact_baseline
    assert loaded.artifact_payload == task.artifact_payload
    assert loaded.artifact_destination == task.artifact_destination
    assert loaded.artifact_source_digests == task.artifact_source_digests
    assert loaded.artifact_tracked_source_oids == task.artifact_tracked_source_oids
    assert loaded.artifact_acceptance_identity == "review:2"
    assert loaded.artifact_publication_complete
    assert loaded.integration_attempt == task.integration_attempt
    loaded.release_mount_owned_state()
    assert loaded.artifact_baseline is None and loaded.artifact_payload is None
    assert loaded.artifact_source_digests is None
    assert loaded.artifact_tracked_source_oids is None
    assert loaded.artifact_acceptance_identity is None
    assert loaded.artifact_destination is None and not loaded.artifact_publication_complete
    assert loaded.integration_attempt is None


def test_candidate_integration_state_round_trips_and_only_the_candidate_releases():
    """`dispatch_base` and `integration_candidate` survive `to_dict`/`from_dict`
    (through JSON); a legacy record without the keys loads both as None; releasing
    the mount drops the candidate (it was composed for that mount's commit) but
    keeps `dispatch_base`, the dispatch fact a later worker pin relies on."""
    legacy = StoryTask.from_dict({"story_key": "s", "epic": 0, "phase": "pending"})
    assert legacy.dispatch_base is None and legacy.integration_candidate is None
    task = StoryTask(story_key="s", epic=0)
    task.dispatch_base = "a" * 40
    task.integration_candidate = {
        "target_before": "b" * 40,
        "candidate_sha": "c" * 40,
        "composed_at": 1_700_000_000.5,
        "verify": "skipped",
        "verify_ok": None,
    }
    loaded = StoryTask.from_dict(json.loads(json.dumps(task.to_dict())))
    assert loaded.dispatch_base == "a" * 40
    assert loaded.integration_candidate == task.integration_candidate
    assert loaded.integration_candidate is not task.integration_candidate
    loaded.release_mount_owned_state()
    assert loaded.integration_candidate is None
    assert loaded.dispatch_base == "a" * 40


# ------------------------------------ the artifact-only receipt's snapshot (DW-273)


def test_story_task_baseline_artifacts_round_trips_and_defaults_none():
    """`baseline_artifacts` — path -> `[mtime_ns, size]` or `None` for an entry
    listed but unmeasurable at attempt start — survives `to_dict`/`from_dict`
    byte-for-byte, and a pre-upgrade record with no key reads as `None` (no
    snapshot), on which the receipt refuses rather than guesses."""
    task = StoryTask(story_key="dw-bundle", epic=0, dw_ids=["DW-1"])
    assert task.baseline_artifacts is None
    task.baseline_artifacts = {
        "_bmad-output/impl/spec.md": [1_700_000_000_123_456_789, 42],
        "_bmad-output/impl/gone.md": None,
    }

    rehydrated = StoryTask.from_dict(json.loads(json.dumps(task.to_dict())))

    assert rehydrated.baseline_artifacts == task.baseline_artifacts
    legacy = task.to_dict()
    del legacy["baseline_artifacts"]
    assert StoryTask.from_dict(legacy).baseline_artifacts is None


@pytest.mark.parametrize(
    "mangled",
    [
        "not a mapping",
        ["_bmad-output/impl/spec.md"],
        {"_bmad-output/impl/spec.md": [1]},
        {"_bmad-output/impl/spec.md": "1700000000:42"},
        {"_bmad-output/impl/spec.md": [1, 2, 3]},
        {"_bmad-output/impl/spec.md": ["bad", 42]},
        {"_bmad-output/impl/spec.md": [None, 42]},
        {"_bmad-output/impl/spec.md": [1.5, 42]},
        {"_bmad-output/impl/spec.md": [True, 42]},
    ],
)
def test_story_task_baseline_artifacts_mangled_shape_reads_as_no_snapshot(mangled):
    """A hand-edited state.json whose snapshot is not path -> 2-int list (or None)
    is not partially trusted: the whole field reads as `None`, so the receipt
    refuses for want of a snapshot instead of crediting entries against a
    baseline half of which was dropped — and a non-integer element never RAISES
    out of `from_dict`, which would keep the whole run state (and `bmad-loop
    resume`) from loading over one mangled fingerprint.

    Ablation: convert with `int(value[0])` and the `"bad"`/`None` rows raise."""
    d = StoryTask(story_key="dw-bundle", epic=0).to_dict()
    d["baseline_artifacts"] = mangled

    assert StoryTask.from_dict(d).baseline_artifacts is None


# ------------------------------------ the engine's ledger bookkeeping commits (#772)


def test_story_task_bookkeeping_ledger_round_trips_and_defaults_none():
    """`bookkeeping_ledger` — the baseline it was minted on, whether the ledger was
    absent from that baseline's tree, and the engine's commit shas — survives a
    JSON `to_dict`/`from_dict` trip, and a pre-upgrade record with no key reads as
    `None` (no record), the conservative pre-bookkeeping path."""
    task = StoryTask(story_key="1-1-a", epic=1, baseline_commit="b" * 40)
    assert task.bookkeeping_ledger is None
    task.bookkeeping_ledger = {"baseline": "b" * 40, "added": True, "shas": ["c" * 40, "d" * 40]}

    rehydrated = StoryTask.from_dict(json.loads(json.dumps(task.to_dict())))

    assert rehydrated.bookkeeping_ledger == task.bookkeeping_ledger
    assert rehydrated.bookkeeping_ledger is not task.bookkeeping_ledger
    empty = StoryTask(story_key="1-1-a", epic=1)
    empty.bookkeeping_ledger = {"baseline": "b" * 40, "added": False, "shas": []}
    assert StoryTask.from_dict(empty.to_dict()).bookkeeping_ledger == empty.bookkeeping_ledger
    legacy = task.to_dict()
    del legacy["bookkeeping_ledger"]
    assert StoryTask.from_dict(legacy).bookkeeping_ledger is None


@pytest.mark.parametrize(
    "mangled",
    [
        None,
        "not a mapping",
        ["b" * 40],
        {"added": True, "shas": []},
        {"baseline": "", "added": True, "shas": []},
        {"baseline": 7, "added": True, "shas": []},
        {"baseline": "b" * 40, "shas": []},
        {"baseline": "b" * 40, "added": "true", "shas": []},
        {"baseline": "b" * 40, "added": 1, "shas": []},
        {"baseline": "b" * 40, "added": None, "shas": []},
        {"baseline": "b" * 40, "added": True},
        {"baseline": "b" * 40, "added": True, "shas": "c" * 40},
        {"baseline": "b" * 40, "added": True, "shas": {"c" * 40: 1}},
        {"baseline": "b" * 40, "added": True, "shas": ["c" * 40, 7]},
        {"baseline": "b" * 40, "added": True, "shas": ["c" * 40, None]},
        {"baseline": "b" * 40, "added": True, "shas": [""]},
    ],
)
def test_story_task_bookkeeping_ledger_mangled_shape_reads_as_no_record(mangled):
    """A hand-edited record that is not exactly `{baseline: str, added: bool,
    shas: [str]}` is not partially trusted: the whole field reads as `None`, which
    only re-enables the conservative paths (a preserve that parks the commits, a
    gate that counts the ledger). A truthy `"true"` or `1` is not `added`, and a
    non-string sha is never coerced into one — nor does it RAISE out of
    `from_dict`, which would keep the whole run state from loading.

    Ablation: return `raw` from `_bookkeeping_ledger_from` whenever it is a dict
    and every mapping row fails."""
    d = StoryTask(story_key="1-1-a", epic=1).to_dict()
    d["bookkeeping_ledger"] = mangled

    assert StoryTask.from_dict(d).bookkeeping_ledger is None


def test_story_task_bookkeeping_for_baseline_drops_a_record_once_baseline_moves():
    """The record is SELF-INVALIDATING: `bookkeeping_for_baseline()` hands it back
    only while `baseline_commit` is the baseline it names. A new attempt's
    baseline, or a cleared one, reads as no record without any reset site having
    to clear the field — which stays stored untouched either way.

    Ablation: return `self.bookkeeping_ledger` unconditionally and the two `is
    None` assertions after the baseline moves fail."""
    record = {"baseline": "b" * 40, "added": False, "shas": ["c" * 40]}
    task = StoryTask(story_key="1-1-a", epic=1, baseline_commit="b" * 40)
    assert task.bookkeeping_for_baseline() is None
    task.bookkeeping_ledger = record

    assert task.bookkeeping_for_baseline() == record

    task.baseline_commit = "e" * 40
    assert task.bookkeeping_for_baseline() is None
    task.baseline_commit = None
    assert task.bookkeeping_for_baseline() is None
    assert task.bookkeeping_ledger == record


# ------------------------------------------- nested mount project (DW-379)


def _nested_state() -> RunState:
    """A run whose project `/r/app` is nested in its code root `/r`."""
    return RunState(run_id="r1", project="/r/app", repo_root="/r", started_at="now")


def test_mount_project_keeps_a_nested_projects_offset():
    """`RunState.mount_project` is `ProjectPaths.rebased(<mount>).project` from what
    state records: the mount itself by default, `<mount>/<offset>` when the project is
    nested in the code root, None without a mount."""
    task = StoryTask("1-1-a", 1)
    assert _nested_state().mount_project(task) is None
    task.worktree_path = "/r/app/.bmad-loop/runs/r1/worktrees/1"
    assert _nested_state().mount_project(task) == Path(task.worktree_path) / "app"
    assert _state().mount_project(task) == Path(task.worktree_path)


def test_nested_spec_paths_round_trip_through_the_mount_project():
    """DW-379: a relative spec spelling is always PROJECT-relative. In a nested mount
    `to_dict` persists the spec relative to `<mount>/app`, reopening re-anchors it
    there, and releasing the mount keeps the same project-relative spelling — the
    one a replacement mount (or the main checkout) re-resolves against its own
    project.

    Ablation: drop the mount project from `RunState.to_dict`'s task call and the
    persisted spelling reddens as `app/_bmad-output/...`, which the reopen then joins
    onto `<mount>/app` a second time."""
    state = _nested_state()
    wt = "/r/app/.bmad-loop/runs/r1/worktrees/1"
    task = StoryTask("1-1-a", 1)
    task.worktree_path = wt
    task.spec_file = f"{wt}/app/_bmad-output/impl/s.md"
    task.dispatched_spec_file = f"{wt}/app/_bmad-output/impl/s.md"
    state.tasks[task.story_key] = task

    persisted = state.to_dict()["tasks"]["1-1-a"]
    assert persisted["spec_file"] == "_bmad-output/impl/s.md"
    assert persisted["dispatched_spec_file"] == "_bmad-output/impl/s.md"

    reopened = RunState.from_dict(json.loads(json.dumps(state.to_dict())))
    back = reopened.tasks["1-1-a"]
    mount_project = reopened.mount_project(back)
    assert mount_project is not None
    back.rebase_spec_paths_on(mount_project)
    assert back.spec_file == str(Path(wt) / "app" / "_bmad-output" / "impl" / "s.md")
    assert back.dispatched_spec_file == back.spec_file

    back.release_mount_owned_state(mount_project)
    assert back.spec_file == "_bmad-output/impl/s.md"
    assert back.dispatched_spec_file is None


def test_default_config_spec_paths_keep_the_mount_relative_spelling():
    """Byte-identical when `project == repo_root`: the mount project IS the mount, so
    the persisted spelling is exactly today's mount-relative one, and a bare
    `to_dict()` (no anchor) agrees with the state-level call."""
    state = _state()
    wt = "/p/.bmad-loop/runs/r1/worktrees/1"
    task = StoryTask("1-1-a", 1)
    task.worktree_path = wt
    task.spec_file = f"{wt}/_bmad-output/impl/s.md"
    state.tasks[task.story_key] = task

    assert state.to_dict()["tasks"]["1-1-a"]["spec_file"] == "_bmad-output/impl/s.md"
    assert task.to_dict()["spec_file"] == "_bmad-output/impl/s.md"


def test_nested_spec_outside_the_mount_project_stays_verbatim():
    """A spec inside the mount but OUTSIDE its project (the checkout's other tree) is
    not project-relative, so it is persisted absolute — never spelled `../...`."""
    state = _nested_state()
    wt = "/r/app/.bmad-loop/runs/r1/worktrees/1"
    task = StoryTask("1-1-a", 1)
    task.worktree_path = wt
    task.spec_file = f"{wt}/other/s.md"
    state.tasks[task.story_key] = task

    assert state.to_dict()["tasks"]["1-1-a"]["spec_file"] == f"{wt}/other/s.md"
