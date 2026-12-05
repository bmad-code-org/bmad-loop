"""Cross-run open-session projection (parked.open_sessions_by_run)."""

from bmad_loop.parked import open_sessions_by_run


def _start(task_id, ts):
    return {"kind": "session-start", "task_id": task_id, "ts": ts}


def _end(task_id, ts):
    return {"kind": "session-end", "task_id": task_id, "ts": ts}


def test_open_sessions_by_run_across_interleaved_worker_journals():
    """Each worker run journals its own sessions; their starts interleave in
    time. The open set is taken per journal and gathered across runs, so a run
    whose session ended drops out and the others keep their own open start."""
    journals = {
        "coord": [{"kind": "run-start", "ts": 0.0}, _start("1-1-a", 1.0)],
        "w1": [_start("1-2-b", 2.0), _end("1-2-b", 5.0)],
        "w2": [{"kind": "run-start", "ts": 0.5}, {"kind": "note", "ts": 1.5}, _start("1-3-c", 3.0)],
    }
    assert open_sessions_by_run(journals) == {
        "coord": (_start("1-1-a", 1.0), 1),
        "w2": (_start("1-3-c", 3.0), 2),
    }
    assert list(open_sessions_by_run(journals)) == ["coord", "w2"]


def test_open_sessions_by_run_keeps_last_start_wins_within_one_journal():
    journals = {"run": [_start("A", 1.0), _start("B", 2.0), _end("A", 3.0)]}
    assert open_sessions_by_run(journals) == {"run": (_start("B", 2.0), 1)}
