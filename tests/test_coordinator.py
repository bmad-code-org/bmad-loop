"""`coordinator`: the pure half of the parallel fan-out coordinator — worker
records, slots, the integration-lane settle and the classification of an
observed worker run. No I/O."""

from __future__ import annotations

from dataclasses import replace

import pytest

from bmad_loop.coordinator import (
    WORKER_STATES,
    WorkerRecord,
    free_slot,
    pending_integration_keys,
    settle_after_lane,
    worker_state_from_observation,
)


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
    )
    d = rec.to_dict()
    assert "story_key" not in d
    assert WorkerRecord.from_dict("1.2", d) == rec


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
