"""Journal projection of a session's adapter-measured waits as wall spans.

The generic adapter journals two kinds of time a session spends not working: a
usage-limit quota wait (`quota-wait-started` / `quota-wait-ended`, DW-396) and a
permission prompt parked on a human (`session-parked` / a `parked.PARK_CLOSERS`
row, #855). Worked time leaves both out. A session that returns a `SessionResult`
carries the adapter's own totals (`quota_wait_s`, `parked_wait_s`) and the engine
subtracts those. This fold serves the readers with no result to go on: a session
an abort unwound, the stretch a dead engine left open, and the TUI's live time
column. All of them read the same spans. Plain stdlib, like `parked`.
"""

from __future__ import annotations

import math
from collections.abc import Collection
from typing import Any

from .parked import PARK_CLOSERS

# One span: wall `(start, end)` epoch seconds; `end` is None while the wait is open.
Span = tuple[float, float | None]

# Rows that end a session for their task id. A wait cannot outlive its session, so
# either one closes whatever the task id still has open (a session the adapter never
# got to close a wait for, say an engine that died parked).
_SESSION_BOUNDS = frozenset({"session-start", "session-end"})


def _stamp(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        value = float(raw)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def wait_spans(entries: list[dict[str, Any]], task_ids: Collection[str]) -> list[Span]:
    """The quota waits and parked prompts the journal records for `task_ids`, in
    journal order, as wall spans. A wait opens at its first open row (a repeat
    `session-parked` re-emit keeps the start) and ends at its closer, or at the
    task id's next `session-start` / `session-end`. A wait still open after the
    last row comes back with `end` None. Rows without a finite `ts`, or for other
    task ids, are skipped. Never raises on a malformed entry."""
    open_at: dict[tuple[str, str], float] = {}
    spans: list[Span] = []

    def close(key: tuple[str, str], at: float) -> None:
        start = open_at.pop(key, None)
        if start is not None:
            spans.append((start, at))

    for entry in entries:
        task_id = entry.get("task_id")
        if not isinstance(task_id, str) or task_id not in task_ids:
            continue
        ts = _stamp(entry.get("ts"))
        if ts is None:
            continue
        kind = entry.get("kind")
        if kind == "quota-wait-started":
            open_at.setdefault((task_id, "quota"), ts)
        elif kind == "quota-wait-ended":
            close((task_id, "quota"), ts)
        elif kind == "session-parked":
            open_at.setdefault((task_id, "park"), ts)
        elif kind in PARK_CLOSERS:
            close((task_id, "park"), ts)
        elif kind in _SESSION_BOUNDS:
            close((task_id, "quota"), ts)
            close((task_id, "park"), ts)
    spans.extend((start, None) for start in open_at.values())
    return spans


def waited_within(spans: Collection[Span], lo: float, hi: float) -> float:
    """Seconds of `spans` that fall inside `[lo, hi]`. An open span runs to `hi`,
    and overlapping spans count once, so the answer never exceeds `hi - lo`. 0.0
    when `hi <= lo`."""
    if hi <= lo:
        return 0.0
    clipped = sorted((max(start, lo), min(hi if end is None else end, hi)) for start, end in spans)
    total = 0.0
    run_start: float | None = None
    run_end = lo
    for start, end in clipped:
        if end <= start:
            continue
        if run_start is None or start > run_end:
            if run_start is not None:
                total += run_end - run_start
            run_start, run_end = start, end
        else:
            run_end = max(run_end, end)
    if run_start is not None:
        total += run_end - run_start
    return total
