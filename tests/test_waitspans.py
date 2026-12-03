"""The journal fold of a session's quota waits and parked prompts into wall spans."""

from __future__ import annotations

import pytest

from bmad_loop.waitspans import wait_spans, waited_within

T = "1-1-a-dev-1"


def _row(kind: str, ts: object, task_id: str = T, **fields: object) -> dict[str, object]:
    return {"kind": kind, "ts": ts, "task_id": task_id, **fields}


def test_wait_spans_pairs_opens_with_closers():
    """A quota wait runs from `quota-wait-started` to `quota-wait-ended`; a parked
    prompt from its first `session-parked` (a re-emit keeps the start) to
    `session-unparked` or an operator's `parked-answered`. A wait still open
    after the last row comes back open-ended.

    ABLATION: open the park on every `session-parked` and the re-emit at 130
    moves its start."""
    entries = [
        _row("quota-wait-started", 100.0),
        _row("quota-wait-ended", 110.0),
        _row("session-parked", 120.0),
        _row("session-parked", 130.0, auto_deny_at=999.0),
        _row("session-unparked", 140.0),
        _row("session-parked", 150.0),
        _row("parked-answered", 155.0),
        _row("session-parked", 160.0),
    ]
    assert wait_spans(entries, {T}) == [
        (100.0, 110.0),
        (120.0, 140.0),
        (150.0, 155.0),
        (160.0, None),
    ]


def test_wait_spans_session_bounds_close_and_other_tasks_are_skipped():
    """A `session-start` or `session-end` for the task id closes whatever it still
    has open (a wait cannot outlive its session). Rows for another task id, or
    without a finite numeric `ts`, are skipped without raising.

    ABLATION: drop `session-end` from `_SESSION_BOUNDS` and the park stays open."""
    other = "2-2-b-dev-1"
    entries = [
        _row("session-parked", 100.0),
        _row("quota-wait-started", 105.0, task_id=other),
        _row("session-end", 120.0),
        _row("quota-wait-started", 130.0),
        _row("session-start", 140.0),
        _row("session-parked", None),
        _row("session-parked", float("nan")),
        _row("session-parked", True),
        {"kind": "session-parked", "ts": 1.0},
        _row("session-parked", 10**400),
    ]
    assert wait_spans(entries, {T}) == [(100.0, 120.0), (130.0, 140.0)]
    assert wait_spans(entries, {other}) == [(105.0, None)]
    assert wait_spans(entries, set()) == []


def test_wait_spans_run_resume_closes_every_open_wait():
    """A `run-resume` (no task id) ends whatever any task id still has open: the
    engine that left it open died, and a resumed engine never re-adopts a live
    session. Without it a dead session's park would clip over the stretch a
    later session of the same story works.

    ABLATION: drop `_RUN_BOUNDS` handling and both waits come back open."""
    other = "1-1-a-dev-2"
    entries = [
        _row("session-parked", 100.0),
        _row("quota-wait-started", 105.0, task_id=other),
        {"kind": "run-resume", "ts": 150.0},
        _row("session-start", 200.0, task_id=other),
        _row("session-parked", 210.0, task_id=other),
    ]
    assert wait_spans(entries, {T, other}) == [(100.0, 150.0), (105.0, 150.0), (210.0, None)]


def test_wait_spans_skips_rows_that_are_not_objects_or_have_no_string_kind():
    """`Journal.entries()` returns whatever each line decodes to: a `null`, a list
    or a scalar row, or a `kind` that is not a string, is skipped without raising
    and the valid rows around it still fold.

    ABLATION: drop the `isinstance(raw, dict)` guard and the `None` row raises
    `AttributeError`; drop the string-`kind` guard and `kind=[]` raises
    `TypeError` (unhashable)."""
    entries: list[object] = [
        _row("session-parked", 100.0),
        None,
        [1, 2],
        "session-unparked",
        7,
        _row([], 110.0),
        {"kind": {"a": 1}, "ts": 115.0, "task_id": T},
        _row("session-unparked", 120.0),
    ]
    assert wait_spans(entries, {T}) == [(100.0, 120.0)]


@pytest.mark.parametrize(
    ("spans", "lo", "hi", "expected"),
    [
        ([], 0.0, 100.0, 0.0),
        ([(10.0, 20.0)], 0.0, 100.0, 10.0),
        # clipped at both ends of the window
        ([(-50.0, 10.0), (90.0, 150.0)], 0.0, 100.0, 20.0),
        # an open span runs to `hi`
        ([(60.0, None)], 0.0, 100.0, 40.0),
        # overlapping and nested spans count once
        ([(10.0, 30.0), (20.0, 40.0), (25.0, 26.0), (50.0, None)], 0.0, 100.0, 80.0),
        # entirely outside, and a backward window
        ([(200.0, 300.0)], 0.0, 100.0, 0.0),
        ([(10.0, 20.0)], 100.0, 50.0, 0.0),
    ],
)
def test_waited_within_clips_and_merges(spans, lo, hi, expected):
    """Only the part of each span inside `[lo, hi]` counts, overlaps once, so the
    figure never exceeds the window.

    ABLATION: sum the clipped spans without merging and the overlap case reads
    91."""
    assert waited_within(spans, lo, hi) == expected
