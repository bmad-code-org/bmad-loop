"""`coordinator`: the pure half of the parallel fan-out coordinator — worker
records, slots, the integration-lane settle and the classification of an
observed worker run. No I/O."""

from __future__ import annotations

from dataclasses import replace

import pytest

from bmad_loop import model
from bmad_loop.coordinator import (
    DRAIN_REASONS,
    HOLD_OVERLAP_SERIALIZED,
    WORKER_STATES,
    Drain,
    LanePause,
    RecutDecision,
    WorkerRecord,
    coordination_config_ok,
    decide_recut,
    drain_pause,
    drain_usage_facts,
    free_slot,
    merge_drain,
    overlap_hold,
    pending_integration_keys,
    settle_after_lane,
    stranded_parallel_reason,
    unsettled_parallel_state,
    unsettled_parallel_units,
    usage_limit_drain,
    usage_limited_workers,
    worker_state_from_observation,
)
from bmad_loop.escalation import USAGE_LIMIT_REASON_PREFIX


def _rec(key: str, *, slot: int = 1, seq: int | None = 1, state="running") -> WorkerRecord:
    return WorkerRecord(
        story_key=key,
        run_id=f"run-{key}",
        slot=slot,
        pid=100 + slot,
        dispatch_seq=seq,
        dispatch_base="abc123",
        state=state,
    )


# ------------------------------------------------------------------ free_slot


def test_free_slot_is_the_lowest_slot_no_running_record_holds():
    workers = {"1.1": _rec("1.1", slot=1), "1.3": _rec("1.3", slot=3)}
    assert free_slot(workers, 3) == 2
    assert free_slot({}, 3) == 1


@pytest.mark.parametrize("state", sorted(WORKER_STATES - {"running"}))
def test_only_a_running_record_holds_a_slot(state):
    """A worker that exited (built, deferred, paused, dead, stopped, integrated)
    frees its slot for the next admission."""
    workers = {"1.1": _rec("1.1", slot=1, state=state), "1.2": _rec("1.2", slot=2)}
    assert free_slot(workers, 2) == 1


def test_free_slot_is_none_at_the_in_flight_cap():
    workers = {"1.1": _rec("1.1", slot=1), "1.2": _rec("1.2", slot=2)}
    assert free_slot(workers, 2) is None
    assert free_slot(workers, 3) == 3
    assert free_slot({}, 0) is None


# ------------------------------------------------- pending_integration_keys


def test_pending_integration_keys_is_exactly_the_queue():
    """The queue is the pending set; the cursor is an order proof and filters
    nothing."""
    assert pending_integration_keys(["1.1", "1.2"], 0) == frozenset({"1.1", "1.2"})
    assert pending_integration_keys(["1.1", "1.2"], 99) == frozenset({"1.1", "1.2"})
    assert pending_integration_keys([], 5) == frozenset()


def test_pending_integration_keys_includes_recut_pending():
    """A re-cut unit waiting to be re-dispatched is still pending: its ``after``
    dependents stay held and its epic still counts at the barrier.
    Ablation (performed): return ``frozenset(queue)`` alone -> FAILED."""
    assert pending_integration_keys(["1.1"], 0, ["1.2"]) == frozenset({"1.1", "1.2"})
    assert pending_integration_keys([], 0, ["1.2", "1.3"]) == frozenset({"1.2", "1.3"})
    assert pending_integration_keys(["1.1"], 0) == frozenset({"1.1"})


# ------------------------------------------------------------ decide_recut


@pytest.mark.parametrize(
    ("trigger", "attempts", "limit", "recut_on", "action", "why"),
    [
        pytest.param("conflict", 0, 0, {"conflict"}, "escalate", "re-cut is off", id="limit-0"),
        pytest.param(
            "conflict", 1, 1, {"conflict"}, "escalate", "re-cut 1 time(s) already", id="spent"
        ),
        pytest.param(
            "conflict", 3, 2, {"conflict"}, "escalate", "re-cut 3 time(s) already", id="overspent"
        ),
        pytest.param(
            "verify", 0, 2, {"conflict"}, "escalate", "verify failure is not re-cut", id="not-on"
        ),
        pytest.param(
            "conflict",
            0,
            2,
            {"verify"},
            "escalate",
            "conflict failure is not re-cut",
            id="conflict-not-on",
        ),
        pytest.param(
            "conflict", 0, 2, set(), "escalate", "conflict failure is not re-cut", id="empty-on"
        ),
        pytest.param("conflict", 0, 1, {"conflict"}, "recut", "re-cut 1 of 1", id="recut"),
        pytest.param(
            "verify", 1, 2, {"conflict", "verify"}, "recut", "re-cut 2 of 2", id="recut-verify"
        ),
    ],
)
def test_decide_recut_table(trigger, attempts, limit, recut_on, action, why):
    """Re-cut only when it is on, the trigger is one ``recut_on`` names and the
    unit's re-cuts are not spent; otherwise escalate as before."""
    decision = decide_recut(trigger, attempts=attempts, limit=limit, recut_on=frozenset(recut_on))
    assert isinstance(decision, RecutDecision)
    assert decision.action == action
    assert why in decision.why


def test_decide_recut_off_wins_over_everything():
    """``limit`` 0 escalates even when the trigger is listed and nothing was
    spent: re-cut off is today's escalation."""
    decision = decide_recut("conflict", attempts=0, limit=0, recut_on=frozenset({"conflict"}))
    assert decision.action == "escalate"


# ------------------------------------------------------------ overlap_hold


@pytest.mark.parametrize(
    ("latched", "busy", "expected"),
    [
        pytest.param({"e1"}, {"e1"}, HOLD_OVERLAP_SERIALIZED, id="latched-busy"),
        pytest.param({"e1"}, set(), None, id="latched-idle"),
        pytest.param({"e1"}, {"e2"}, None, id="latched-other-busy"),
        pytest.param(set(), {"e1"}, None, id="unlatched-busy"),
        pytest.param(set(), set(), None, id="unlatched-idle"),
    ],
)
def test_overlap_hold(latched, busy, expected):
    """A latched scope holds a unit only while another unit of that scope is
    busy; an unlatched scope never holds.
    Ablation (performed): drop the ``scope in busy`` check -> FAILED
    (latched-idle and latched-other-busy hold)."""
    assert overlap_hold("e1", latched=frozenset(latched), busy=frozenset(busy)) == expected


# -------------------------------------------------------- settle_after_lane


@pytest.mark.parametrize("state", ["built", "deferred"])
def test_settle_marks_a_retired_unit_integrated(state):
    workers = {"1.1": _rec("1.1", seq=1, state=state), "1.2": _rec("1.2", seq=2, state=state)}
    out = settle_after_lane(workers, ["1.2"], 1)
    assert out["1.1"].state == "integrated"
    assert out["1.1"] == replace(workers["1.1"], state="integrated")
    # still queued: untouched
    assert out["1.2"] is workers["1.2"]


def test_settle_needs_the_cursor_to_have_reached_the_seq():
    """A built unit popped off the queue but past the cursor is not retired."""
    workers = {"1.1": _rec("1.1", seq=3, state="built")}
    assert settle_after_lane(workers, [], 2)["1.1"].state == "built"
    assert settle_after_lane(workers, [], 3)["1.1"].state == "integrated"


def test_settle_leaves_a_seqless_record_alone():
    workers = {"1.1": _rec("1.1", seq=None, state="built")}
    assert settle_after_lane(workers, [], 99)["1.1"].state == "built"


@pytest.mark.parametrize("state", ["running", "paused", "dead", "stopped", "integrated"])
def test_settle_touches_only_built_or_deferred(state):
    workers = {"1.1": _rec("1.1", seq=1, state=state)}
    out = settle_after_lane(workers, [], 5)
    assert out["1.1"] is workers["1.1"]


def test_recut_record_is_never_settled_integrated():
    """A re-cut record's unit left the queue without landing: settling never
    marks it ``integrated``, even with its seq at or below the cursor.
    Ablation (performed): add ``"recut"`` to ``_SETTLED`` -> FAILED."""
    workers = {"1.1": _rec("1.1", seq=1, state="recut"), "1.2": _rec("1.2", seq=2, state="built")}
    out = settle_after_lane(workers, [], 5)
    assert out["1.1"] is workers["1.1"]
    assert out["1.1"].state == "recut"
    assert out["1.2"].state == "integrated"


def test_a_recut_record_holds_no_slot_and_drains_nothing():
    """A re-cut record names no live process: it frees its slot, and a drain
    does not list it as a blocking worker run."""
    workers = {"1.1": _rec("1.1", slot=1, state="recut")}
    assert free_slot(workers, 1) == 1
    reason, _, _ = drain_pause(Drain("pause", ""), workers, parent_run_id="P")
    assert "run-1.1" not in reason


def test_settle_does_not_mutate_its_input():
    workers = {"1.1": _rec("1.1", seq=1, state="built")}
    settle_after_lane(workers, [], 1)
    assert workers["1.1"].state == "built"


# ------------------------------------------- worker_state_from_observation


@pytest.mark.parametrize(
    ("liveness", "outcome_phase", "paused", "expected"),
    [
        pytest.param("alive", None, False, "running", id="alive"),
        pytest.param("unknown", None, False, "running", id="unknown-liveness"),
        pytest.param("alive", "built", False, "running", id="alive-with-outcome"),
        pytest.param("dead", "built", False, "built", id="dead-built"),
        pytest.param("dead", "deferred", False, "deferred", id="dead-deferred"),
        pytest.param("dead", "built", True, "built", id="dead-built-wins-over-pause"),
        pytest.param("dead", None, True, "paused", id="dead-paused-no-phase"),
        pytest.param("dead", "escalated", True, "paused", id="dead-paused-escalated"),
        pytest.param("dead", None, False, "dead", id="dead-no-outcome"),
        pytest.param("dead", "escalated", False, "dead", id="dead-unadoptable-phase"),
        pytest.param("dead", "done", False, "dead", id="dead-done-phase"),
    ],
)
def test_worker_state_from_observation(liveness, outcome_phase, paused, expected):
    state = worker_state_from_observation(
        outcome_phase=outcome_phase, paused=paused, liveness=liveness
    )
    assert state == expected


# ---------------------------------------------------------------- WorkerRecord


def test_worker_record_round_trips():
    rec = WorkerRecord(
        story_key="1.2",
        run_id="20261204-000000-beef",
        slot=2,
        pid=4242,
        dispatch_seq=7,
        dispatch_base="deadbeef",
        state="built",
        detail="why",
        pid_identity=1733.25,
    )
    d = rec.to_dict()
    assert "story_key" not in d
    assert WorkerRecord.from_dict("1.2", d) == rec


@pytest.mark.parametrize(("raw", "want"), [(17, 17.0), (True, None), ("1.5", None), (None, None)])
def test_a_malformed_pid_identity_reads_as_none(raw, want):
    """An identity that is not a number reads unknown, never a value a live
    process could match (absent, as in a record written before it was kept)."""
    d = _rec("1.1").to_dict()
    d["pid_identity"] = raw
    assert WorkerRecord.from_dict("1.1", d).pid_identity == want
    del d["pid_identity"]
    assert WorkerRecord.from_dict("1.1", d).pid_identity is None


@pytest.mark.parametrize("state", sorted(WORKER_STATES))
def test_every_known_state_round_trips(state):
    rec = _rec("1.1", state=state)
    assert WorkerRecord.from_dict("1.1", rec.to_dict()).state == state


@pytest.mark.parametrize("raw", ["zombie", "", None, 3, "RUNNING"])
def test_an_unknown_state_reads_as_dead(raw):
    d = _rec("1.1").to_dict()
    d["state"] = raw
    assert WorkerRecord.from_dict("1.1", d).state == "dead"
    del d["state"]
    assert WorkerRecord.from_dict("1.1", d).state == "dead"


@pytest.mark.parametrize("raw", [True, False, "3", 3.0, None])
def test_a_malformed_seq_reads_as_none(raw):
    d = _rec("1.1").to_dict()
    d["dispatch_seq"] = raw
    assert WorkerRecord.from_dict("1.1", d).dispatch_seq is None


@pytest.mark.parametrize("raw", [True, "2", 2.0, None])
def test_malformed_slot_and_pid_read_as_zero(raw):
    d = _rec("1.1").to_dict()
    d["slot"] = raw
    d["pid"] = raw
    back = WorkerRecord.from_dict("1.1", d)
    assert (back.slot, back.pid) == (0, 0)


def test_a_sparse_dict_reads_back_with_defaults():
    back = WorkerRecord.from_dict("1.1", {})
    assert back == WorkerRecord(
        story_key="1.1",
        run_id="",
        slot=0,
        pid=0,
        dispatch_seq=None,
        dispatch_base="",
        state="dead",
        detail="",
    )


# ----------------------------------------------------------------- Drain


@pytest.mark.parametrize(
    ("current", "incoming", "expected"),
    [
        pytest.param(None, Drain("stop", ""), Drain("stop", ""), id="none-takes-incoming"),
        pytest.param(
            Drain("stop", ""), Drain("pause", "A"), Drain("pause", "A"), id="pause-beats-stop"
        ),
        pytest.param(
            Drain("pause", "A"), Drain("stop", ""), Drain("pause", "A"), id="stop-never-downgrades"
        ),
        pytest.param(
            Drain("pause", "A"),
            Drain("usage-limit", "B"),
            Drain("pause", "A"),
            id="tie-keeps-first-pause",
        ),
        pytest.param(
            Drain("usage-limit", "A"),
            Drain("usage-limit", "B"),
            Drain("usage-limit", "A"),
            id="usage-limit-latch",
        ),
        pytest.param(
            Drain("stop", ""), Drain("stop", "other"), Drain("stop", ""), id="stop-tie-keeps-first"
        ),
        pytest.param(
            Drain("policy-drift", "", pause_reason="drift"),
            Drain("pause", "A"),
            Drain("policy-drift", "", pause_reason="drift"),
            id="drift-tie-keeps-first",
        ),
        pytest.param(
            Drain("stop", ""),
            Drain("policy-drift", "", pause_reason="drift"),
            Drain("policy-drift", "", pause_reason="drift"),
            id="drift-beats-stop",
        ),
    ],
)
def test_merge_drain_priority_and_tie_keeps_first(current, incoming, expected):
    assert merge_drain(current, incoming) == expected


_LANE = LanePause("escalation", "merge-back escalated", "A")


def test_merge_drain_records_a_lane_pause_apart_from_the_cause():
    """A lane pause arriving on a tie keeps the standing cause and its usage
    facts, and is recorded beside it; a later lane pause never replaces the
    first; a cause that outranks the standing one carries the recorded lane
    pause with it.
    Ablation (performed): return `current` on a tie (the old merge) — the lane
    pause is dropped and this FAILS."""
    usage = Drain("usage-limit", "W1", reset_at="2026-12-04T05:00:00Z", limit_class="five-hour")
    merged = merge_drain(usage, Drain("pause", "A", lane=_LANE))
    assert merged == replace(usage, lane=_LANE)
    other = LanePause("story-checkpoint", "review B", "B")
    assert merge_drain(merged, Drain("pause", "B", lane=other)) == merged
    stop_with_none = merge_drain(Drain("stop", ""), Drain("pause", "A", lane=_LANE))
    assert stop_with_none == Drain("pause", "A", lane=_LANE)
    assert merge_drain(Drain("pause", "A", lane=_LANE), Drain("stop", "")).lane == _LANE


def test_drain_round_trips_and_unknown_reason_reads_pause():
    drain = Drain(
        "usage-limit",
        "1.2",
        pause_reason="why",
        reset_at="2026-12-04T10:00:00Z",
        limit_class="weekly",
        lane=LanePause("escalation", "boom", "1.1", reset_at="r", limit_class="c"),
    )
    assert Drain.from_dict(drain.to_dict()) == drain
    assert Drain.from_dict(replace(drain, lane=None).to_dict()).lane is None
    assert DRAIN_REASONS == {"pause", "usage-limit", "stop", "policy-drift"}
    assert Drain.from_dict({"reason": "bogus"}).reason == "pause"
    assert Drain.from_dict({}) == Drain("pause", "")


def _w(key: str, seq: int, state, detail: str = "", pause_stage: str = "") -> WorkerRecord:
    return WorkerRecord(
        key, f"2026010{seq}-000000-aaaa", seq, 0, seq, "base", state, detail, pause_stage
    )


def test_drain_pause_names_every_blocking_worker_and_its_remedy():
    # inserted out of dispatch order: the reason must still follow dispatch_seq
    workers = {
        "C": _w("C", 3, "dead"),
        "B": _w("B", 2, "built"),
        "A": _w("A", 1, "paused", "escalated: x", model.PAUSE_ESCALATION),
    }
    a_run, c_run = workers["A"].run_id, workers["C"].run_id
    reason, stage, key = drain_pause(Drain("pause", "A"), workers, parent_run_id="P")
    assert stage == model.PAUSE_WORKER_DRAIN == "worker-drain"
    assert key == "A"
    assert "escalated: x" in reason
    assert f"bmad-loop resolve {a_run}" in reason
    assert f"{c_run} for C died" in reason
    assert "bmad-loop resume P re-dispatches it" in reason
    assert "built and waiting behind them: B" in reason
    assert reason.index(a_run) < reason.index(c_run)
    assert reason.endswith("bmad-loop resume P")
    assert not reason.startswith(USAGE_LIMIT_REASON_PREFIX)


def test_a_faulted_record_round_trips():
    rec = replace(_rec("1.1", state="faulted"), detail="its unit cannot be adopted (gone)")
    assert WorkerRecord.from_dict("1.1", rec.to_dict()) == rec


def test_drain_pause_names_a_faulted_worker_with_the_parent_resume_retry():
    """A ``faulted`` worker (its outcome could not be taken) blocks the drain
    and is named with its detail and the parent resume that retries it, never a
    per-worker ``resolve``.
    Ablation (performed): drop ``faulted`` from `_BLOCKING` — the reason reads
    "worker runs drained" and this FAILS."""
    workers = {
        "A": _w("A", 1, "faulted", "unreadable worker-outcome.json (bad); inspect it"),
        "B": _w("B", 2, "built"),
    }
    a_run = workers["A"].run_id
    reason, stage, key = drain_pause(Drain("pause", ""), workers, parent_run_id="P")
    assert (stage, key) == (model.PAUSE_WORKER_DRAIN, "A")
    assert f"{a_run} for A faulted: unreadable worker-outcome.json (bad); inspect it" in reason
    assert "bmad-loop resume P retries it" in reason
    assert "resolve" not in reason
    assert "built and waiting behind them: B" in reason


def test_a_paused_record_round_trips_its_pause_stage_and_reads_one_without_it():
    rec = replace(_rec("1.1", state="paused"), pause_stage=model.PAUSE_PLAN_CHECKPOINT)
    assert WorkerRecord.from_dict("1.1", rec.to_dict()) == rec
    legacy = {k: v for k, v in rec.to_dict().items() if k != "pause_stage"}
    assert WorkerRecord.from_dict("1.1", legacy).pause_stage == ""


@pytest.mark.parametrize("stage", [model.PAUSE_PLAN_CHECKPOINT, model.PAUSE_SPEC_APPROVAL])
def test_drain_pause_sends_an_approval_stage_to_the_worker_own_resume(stage):
    """A worker paused at an approval stage is approved only by resuming that
    worker run (the parent resume never resumes it): the remedy names
    ``bmad-loop resume <worker>``, never ``resolve`` (which refuses the stage)
    nor the parent resume as its answer.
    Ablation (performed): drop the `APPROVAL_STAGES` arm of `_remedy` — the
    remedy reads "bmad-loop resume P resumes it" and this FAILS."""
    workers = {"A": _w("A", 1, "paused", "plan checkpoint for A (spec /w/a.md)", stage)}
    a_run = workers["A"].run_id
    reason, stage_out, key = drain_pause(Drain("pause", "A"), workers, parent_run_id="P")
    assert (stage_out, key) == (model.PAUSE_WORKER_DRAIN, "A")
    assert "(spec /w/a.md) — review its plan, then " in reason
    assert f"bmad-loop resume {a_run} to approve it" in reason
    assert "resolve" not in reason
    assert "resume P resumes it" not in reason
    assert reason.endswith("then bmad-loop resume P")


@pytest.mark.parametrize(
    "stage",
    [model.PAUSE_ENVIRONMENT, model.PAUSE_STORY_GATE, ""],
    ids=["environment", "story-gate", "unknown"],
)
def test_drain_pause_leaves_any_other_worker_pause_to_the_parent_resume(stage):
    """A worker paused short of an escalation or an approval (an environment
    fault, a story gate, an unrecorded stage) is resumed by the parent resume,
    so the remedy names no per-worker command. A usage limit is not among them:
    it pauses the worker at ``escalation``.
    Ablation (performed): render every paused record with `resolve` again — this
    FAILS."""
    workers = {"A": _w("A", 1, "paused", "env probe failed", stage)}
    a_run = workers["A"].run_id
    reason, _, _ = drain_pause(Drain("pause", "A"), workers, parent_run_id="P")
    assert "paused: env probe failed — bmad-loop resume P resumes it" in reason
    assert "resolve" not in reason
    assert f"resume {a_run}" not in reason


def test_drain_pause_usage_limit_reason_starts_with_the_prefix():
    workers = {"A": _w("A", 1, "paused", "usage limit hit")}
    reason, stage, key = drain_pause(Drain("usage-limit", "A"), workers, parent_run_id="P")
    assert reason.startswith(USAGE_LIMIT_REASON_PREFIX)
    assert (stage, key) == (model.PAUSE_WORKER_DRAIN, "A")


def test_drain_pause_lists_recut_pending():
    """Re-cut units waiting to be re-dispatched are named after the built units
    waiting behind blockers, and a lane pause keeps them visible.
    Ablation (performed): drop the ``recut_pending`` part -> FAILED."""
    workers = {
        "A": _w("A", 1, "dead"),
        "B": _w("B", 2, "built"),
        "C": _w("C", 3, "recut"),
    }
    reason, stage, key = drain_pause(
        Drain("pause", "A"), workers, parent_run_id="P", recut_pending=["C"]
    )
    assert (stage, key) == (model.PAUSE_WORKER_DRAIN, "A")
    assert "built and waiting behind them: B; re-cut, re-dispatches on resume: C" in reason
    assert reason.endswith("then bmad-loop resume P")
    lane = Drain("pause", "B", lane=LanePause("escalation", "boom", "B"))
    reason, stage, key = drain_pause(
        lane, {"C": _w("C", 3, "recut")}, parent_run_id="P", recut_pending=["C"]
    )
    assert (stage, key) == ("escalation", "B")
    assert reason.startswith("boom; also: ")
    assert "re-cut, re-dispatches on resume: C" in reason
    # with none pending, the lane pause is still re-raised verbatim
    assert drain_pause(lane, {"C": _w("C", 3, "recut")}, parent_run_id="P") == (
        "boom",
        "escalation",
        "B",
    )


def test_drain_pause_reraises_a_lane_pause_verbatim():
    workers = {"B": _w("B", 1, "built")}
    drain = Drain("pause", "A", lane=LanePause("escalation", "boom", "A"))
    assert drain_pause(drain, workers, parent_run_id="P") == ("boom", "escalation", "A")


def test_drain_pause_leads_with_the_lane_pause_and_keeps_blockers_visible():
    """A lane pause recorded under a usage-limit drain: the pause raised is the
    lane's (stage, key, reason first), and the usage-limited worker run and its
    remedy still follow in the reason.
    Ablation (performed): return the lane pause verbatim whatever blocks — W1's
    run drops out of the reason and this FAILS."""
    workers = {
        "W1": _w("W1", 1, "paused", "usage limit hit", model.PAUSE_ESCALATION),
        "A": _w("A", 2, "built"),
    }
    w1_run = workers["W1"].run_id
    drain = Drain("usage-limit", "W1", reset_at="r", limit_class="five-hour", lane=_LANE)
    reason, stage, key = drain_pause(drain, workers, parent_run_id="P")
    assert (stage, key) == ("escalation", "A")
    assert reason.startswith("merge-back escalated; also: " + USAGE_LIMIT_REASON_PREFIX)
    assert f"worker run {w1_run} for W1 paused: usage limit hit — bmad-loop resolve {w1_run}" in (
        reason
    )
    assert reason.endswith("then bmad-loop resume P")


def test_drain_pause_keeps_a_policy_drift_cause_visible_behind_a_lane_pause():
    drain = Drain("policy-drift", "", pause_reason="policy changed", lane=_LANE)
    reason, stage, key = drain_pause(drain, {}, parent_run_id="P")
    assert (stage, key) == ("escalation", "A")
    assert reason.startswith("merge-back escalated; also: policy changed; ")


@pytest.mark.parametrize(
    ("drain", "expected"),
    [
        pytest.param(
            Drain("usage-limit", "W1", reset_at="r", limit_class="five-hour"),
            ("r", "five-hour"),
            id="usage-limit-drain",
        ),
        pytest.param(Drain("usage-limit", "W1"), (None, None), id="usage-limit-no-facts"),
        pytest.param(Drain("pause", "W1"), None, id="plain-pause"),
        pytest.param(
            Drain("usage-limit", "W1", reset_at="r", limit_class="five-hour", lane=_LANE),
            None,
            id="lane-escalation-over-usage-limit",
        ),
        pytest.param(
            Drain("pause", "W1", lane=replace(_LANE, reset_at="r2", limit_class="weekly")),
            ("r2", "weekly"),
            id="lane-usage-limit",
        ),
    ],
)
def test_drain_usage_facts_follow_the_pause_raised(drain, expected):
    """Usage-limit facts ride a settled pause only when that pause is itself a
    usage-limit one: a lane escalation over a usage-limit drain carries none, so
    `resolve --at-reset` never resumes over it.
    Ablation (performed): fall through to the drain's own facts when a lane
    pause carries none — `lane-escalation-over-usage-limit` FAILS."""
    assert drain_usage_facts(drain) == expected


def test_drain_pause_policy_drift_leads_with_its_cause():
    drain = Drain("policy-drift", "", pause_reason="policy changed")
    reason, stage, key = drain_pause(drain, {}, parent_run_id="P")
    assert reason.startswith("policy changed; ")
    assert "restore them, then bmad-loop resume P" in reason
    assert (stage, key) == (model.PAUSE_WORKER_DRAIN, "")


_USAGE = f"{USAGE_LIMIT_REASON_PREFIX}dev session failed (limit hit)"


def test_usage_limited_workers_are_the_paused_escalated_prefix_records_in_dispatch_order():
    """Only a ``paused`` record at the escalation stage whose detail carries the
    usage-limit prefix is usage-limited — the coordinator's own drain
    classification — and they come back in dispatch order, not insertion order.
    Ablation (performed): drop the prefix (or the stage) clause of
    `is_usage_limited` — "plain" (or "approval") is selected and this FAILS."""
    workers = {
        "C": _w("C", 3, "paused", _USAGE, model.PAUSE_ESCALATION),
        "plain": _w("plain", 4, "paused", "escalated: spec gap", model.PAUSE_ESCALATION),
        "approval": _w("approval", 5, "paused", _USAGE, model.PAUSE_PLAN_CHECKPOINT),
        "dead": _w("dead", 6, "dead", _USAGE, model.PAUSE_ESCALATION),
        "built": _w("built", 7, "built"),
        "A": _w("A", 1, "paused", _USAGE, model.PAUSE_ESCALATION),
    }
    assert [r.story_key for r in usage_limited_workers(workers)] == ["A", "C"]
    assert usage_limited_workers({}) == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(Drain("usage-limit", "A").to_dict(), True, id="usage-limit"),
        pytest.param(Drain("pause", "A").to_dict(), False, id="pause"),
        pytest.param(Drain("policy-drift", "").to_dict(), False, id="policy-drift"),
        pytest.param(Drain("stop", "").to_dict(), False, id="stop"),
        pytest.param(Drain("usage-limit", "A", lane=_LANE).to_dict(), False, id="lane"),
        pytest.param(None, False, id="no-drain"),
    ],
)
def test_usage_limit_drain_is_a_usage_limit_cause_with_no_lane_pause(raw, expected):
    """Ablation (performed): drop the `lane is None` clause — `lane` FAILS."""
    assert usage_limit_drain(raw) is expected


def test_drain_pause_usage_limit_tail_names_the_one_gesture_parent_resolve():
    """A usage-limit drain with no lane pause ends with the parent resume and the
    one-gesture alternative, ``bmad-loop resolve <parent>``; the per-worker
    remedies stay.
    Ablation (performed): drop the usage-limit tail arm — this FAILS."""
    workers = {
        "A": _w("A", 1, "paused", _USAGE, model.PAUSE_ESCALATION),
        "B": _w("B", 2, "paused", _USAGE, model.PAUSE_ESCALATION),
    }
    reason, stage, _ = drain_pause(Drain("usage-limit", "A"), workers, parent_run_id="P")
    assert stage == model.PAUSE_WORKER_DRAIN
    assert reason.startswith(USAGE_LIMIT_REASON_PREFIX)
    assert f"bmad-loop resolve {workers['A'].run_id}" in reason
    assert reason.endswith(
        "; then bmad-loop resume P, or bmad-loop resolve P to re-arm every "
        "usage-limited worker run and resume"
    )


@pytest.mark.parametrize(
    "drain",
    [
        pytest.param(Drain("pause", "A"), id="pause-drain"),
        pytest.param(Drain("usage-limit", "A", lane=_LANE), id="lane"),
    ],
)
def test_drain_pause_other_drains_do_not_name_the_parent_resolve(drain):
    """A ``pause`` drain (even over a usage-limited record) and a lane pause keep
    their wording: ``resolve <parent>`` answers only the usage-limit drain."""
    workers = {"A": _w("A", 1, "paused", _USAGE, model.PAUSE_ESCALATION)}
    reason, _, _ = drain_pause(drain, workers, parent_run_id="P")
    assert "resolve P" not in reason
    assert reason.endswith("then bmad-loop resume P")


def test_drain_pause_usage_limit_tail_needs_a_usage_limited_worker():
    """With no usage-limited worker record left, there is nothing for the parent
    resolve to re-arm, so the tail names only the parent resume."""
    workers = {"A": _w("A", 1, "dead")}
    reason, _, _ = drain_pause(Drain("usage-limit", "A"), workers, parent_run_id="P")
    assert "resolve P" not in reason
    assert reason.endswith("then bmad-loop resume P")


# ------------------------------------------------ leftover parallel state


def _persisted(**states: str) -> dict[str, dict]:
    return {k: _rec(k, seq=i + 1, state=st).to_dict() for i, (k, st) in enumerate(states.items())}


@pytest.mark.parametrize(
    ("workers", "queue", "units"),
    [
        # never dispatched a worker: a sequential run's own queue is not parallel state
        ({}, [], []),
        ({}, ["1.1"], []),
        # every worker landed, the lane empty: nothing left to coordinate
        (_persisted(**{"1.1": "integrated", "1.2": "integrated"}), [], []),
        # queued units first (dispatch order), then other unsettled records by key
        (_persisted(**{"1.1": "running", "1.2": "built"}), ["1.1", "1.2"], ["1.1", "1.2"]),
        (
            _persisted(**{"1.3": "paused", "1.1": "integrated", "1.2": "built"}),
            ["1.2"],
            ["1.2", "1.3"],
        ),
        (_persisted(**{"1.2": "stopped", "1.1": "dead"}), [], ["1.1", "1.2"]),
        # a queued key with every record integrated still needs the lane
        (_persisted(**{"1.1": "integrated"}), ["1.1"], ["1.1"]),
        # a queued key with no worker record is the run's own (handed over to the
        # sequential pick loop): its sequential recovery lands it, whatever
        # worker records an earlier coordinator left
        (_persisted(**{"1.1": "integrated"}), ["1.2"], []),
        (_persisted(**{"1.1": "built"}), ["1.1", "1.2"], ["1.1"]),
    ],
)
def test_unsettled_parallel_units(workers, queue, units):
    assert unsettled_parallel_units(workers, queue) == units
    assert unsettled_parallel_state(workers, queue) is bool(units)


@pytest.mark.parametrize(
    ("isolation", "branch_per", "merge_strategy", "ok"),
    [
        ("worktree", "story", "merge", True),
        ("worktree", "story", "squash", True),
        ("worktree", "story", "ff", False),
        ("worktree", "run", "merge", False),
        ("none", "story", "merge", False),
    ],
)
def test_coordination_config_ok(isolation, branch_per, merge_strategy, ok):
    assert (
        coordination_config_ok(
            isolation=isolation, branch_per=branch_per, merge_strategy=merge_strategy
        )
        is ok
    )


def test_stranded_parallel_reason_names_the_units_and_the_settings_to_restore():
    reason = stranded_parallel_reason("r1", ["1.2", "1.3"])
    assert reason.startswith("run r1: its parallel units 1.2, 1.3 are not landed yet")
    assert 'isolation = "worktree"' in reason and 'branch_per = "story"' in reason
