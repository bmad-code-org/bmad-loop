"""The cross-run integration lock (`integrationlock.integration_lock`).

Contention is staged across a real process boundary — a HOLDER child takes the
lock and parks on a file rendezvous — because that is the only shape that
exercises the OS lock the way two runs do (flock on POSIX, msvcrt on Windows).
Waits are monotonic-deadline polls, never bare sleeps, and the child is always
reaped in `finally`."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from bmad_loop import integrationlock, platform_util, runs, ticketstore, verify
from bmad_loop.integrationlock import IntegrationLockTimeout, integration_lock, lock_path
from bmad_loop.journal import Journal

# The holder child: take the lock as run "holder-run" on unit "9-9-z", report its
# own pid through the ready file once inside, then park until released. Its pid is
# self-reported rather than read off `Popen.pid`: a Windows venv `python.exe` is a
# launcher whose interpreter is a CHILD process with a different pid.
HOLDER = (
    "import os, pathlib, sys, time\n"
    "from bmad_loop.integrationlock import integration_lock\n"
    "from bmad_loop.journal import Journal\n"
    "repo, jdir, ready, release = (pathlib.Path(a) for a in sys.argv[1:5])\n"
    "with integration_lock(repo, journal=Journal(jdir), timeout_s=5,\n"
    "                      run_id='holder-run', story_key='9-9-z'):\n"
    "    ready.write_text(str(os.getpid()))\n"
    "    deadline = time.monotonic() + 60\n"
    "    while time.monotonic() < deadline and not release.exists():\n"
    "        time.sleep(0.01)\n"
    "    if not release.exists():\n"
    "        sys.exit(3)\n"  # never released — what a broken rendezvous looks like
)


class _Holder:
    """A running HOLDER child and its rendezvous files."""

    def __init__(self, repo: Path, tmp_path: Path) -> None:
        self.ready = tmp_path / "holder-ready"
        self.release = tmp_path / "holder-release"
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                HOLDER,
                str(repo),
                str(tmp_path / "holder-journal"),
                str(self.ready),
                str(self.release),
            ]
        )

    def wait_ready(self) -> int:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not self._ready_pid():
            if self.proc.poll() is not None:
                break
            time.sleep(0.02)
        pid = self._ready_pid()
        assert pid, "the holder never took the lock"
        return pid

    def _ready_pid(self) -> int:
        try:
            return int(self.ready.read_text())
        except (FileNotFoundError, ValueError):
            return 0

    def finish(self) -> None:
        self.release.write_text("go")
        try:
            self.proc.wait(timeout=60)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(timeout=10)


def _kinds(rows: list[dict[str, Any]]) -> list[str]:
    return [r["kind"] for r in rows if str(r.get("kind", "")).startswith("integration-lock")]


def test_waiter_times_out_naming_the_holder(project, tmp_path):
    repo = project.project
    holder = _Holder(repo, tmp_path)
    try:
        holder_pid = holder.wait_ready()
        journal = Journal(tmp_path / "waiter")
        with pytest.raises(IntegrationLockTimeout) as ei:
            with integration_lock(repo, journal=journal, timeout_s=0.3, story_key="1-1-a"):
                pytest.fail("acquired a lock another process holds")
        rows = journal.entries()
    finally:
        holder.finish()

    waits = [r for r in rows if r["kind"] == "integration-lock-wait"]
    assert len(waits) == 1
    assert waits[0]["holder_pid"] == holder_pid
    assert waits[0]["holder_run_id"] == "holder-run"
    assert waits[0]["holder_story_key"] == "9-9-z"
    assert waits[0]["holder_unread"] is None
    assert _kinds(rows) == ["integration-lock-wait", "integration-lock-timeout"]
    assert "integration-lock-acquired" not in _kinds(rows)
    err = ei.value
    assert err.holder is not None and err.holder["run_id"] == "holder-run"
    assert "another run is integrating into this repository" in str(err)
    assert "held by run holder-run" in str(err)
    assert not isinstance(err, OSError)


class _ReleasingJournal:
    """Records rows, and releases the holder the moment the waiter journals its
    wait — a deterministic handoff with no sleep in the test."""

    def __init__(self, release: Path) -> None:
        self.release = release
        self.rows: list[dict[str, Any]] = []

    def append(self, kind: str, **fields: Any) -> None:
        self.rows.append({"kind": kind, **fields})
        if kind == "integration-lock-wait":
            self.release.write_text("go")


def test_waiter_acquires_once_the_holder_releases(project, tmp_path):
    repo = project.project
    holder = _Holder(repo, tmp_path)
    try:
        holder.wait_ready()
        journal = _ReleasingJournal(holder.release)
        with integration_lock(
            repo,
            journal=journal,  # pyright: ignore[reportArgumentType]
            timeout_s=60,
            run_id="waiter-run",
            story_key="1-1-a",
        ):
            record = json.loads(lock_path(repo).with_name(integrationlock.HOLDER_NAME).read_text())
    finally:
        holder.finish()

    assert [r["kind"] for r in journal.rows] == [
        "integration-lock-wait",
        "integration-lock-acquired",
    ]
    assert journal.rows[1]["story_key"] == "1-1-a"
    assert record["run_id"] == "waiter-run"
    assert record["story_key"] == "1-1-a"


def test_uncontended_acquire_journals_nothing(project, tmp_path):
    repo = project.project
    journal = Journal(tmp_path / "j")
    with integration_lock(repo, journal=journal, timeout_s=1, run_id="r", story_key="1-1-a"):
        holder_file = lock_path(repo).with_name(integrationlock.HOLDER_NAME)
        assert json.loads(holder_file.read_text())["pid"] > 0
    assert journal.entries() == []
    assert not holder_file.exists()


def test_nested_acquire_is_reentrant(project, tmp_path):
    repo = project.project
    journal = Journal(tmp_path / "j")
    path = lock_path(repo)
    with integration_lock(repo, journal=journal, timeout_s=0.01):
        with integration_lock(repo, journal=journal, timeout_s=0.01):
            pass
        # the inner exit did not release the outer hold
        with pytest.raises(platform_util.LockUnavailableError):
            with platform_util.file_lock(path, blocking=False):
                pass
        assert path.with_name(integrationlock.HOLDER_NAME).exists()
    with platform_util.file_lock(path, blocking=False):
        pass
    assert not path.with_name(integrationlock.HOLDER_NAME).exists()
    assert journal.entries() == []


def test_linked_worktree_shares_the_lock(project, tmp_path):
    repo = project.project
    wt = tmp_path / "linked"
    verify.worktree_add(repo, wt, "feat", "main")
    try:
        assert lock_path(wt) == lock_path(repo)
        assert lock_path(repo).parent == (repo / ".git").resolve()
    finally:
        verify.worktree_remove(repo, wt, force=True)


def test_store_commit_lock_is_a_different_file(project, tmp_path):
    """The ticket-store non-deadlock regression, store repo == code repo: the
    integration lock's body reaches store commits, which take
    `runs.lock_path_for(<store>/.git)`. Were the two one file, the store commit
    would wait on its own process's integration hold for ever.

    Ablation: make `lock_path` return `runs.lock_path_for(repo / ".git")` and the
    non-blocking acquire below raises `LockUnavailableError`."""
    repo = project.project
    journal = Journal(tmp_path / "j")
    with integration_lock(repo, journal=journal, timeout_s=1):
        with platform_util.file_lock(runs.lock_path_for(repo / ".git"), blocking=False):
            pass
        p = repo / "store-note.txt"
        p.write_text("store write\n", encoding="utf-8")
        result = ticketstore.StoreCommitter(repo, repo).commit("1-1-a", [p], "chore: store write")
    assert result.sha and result.foreign == ()


def test_unreadable_utf8_holder_record_degrades_to_a_reason(project):
    """A holder record of invalid UTF-8 raises `UnicodeDecodeError` — a
    ValueError, not an OSError — from the read itself. It must degrade to a
    `holder_unread` reason like any other unreadable record.

    Ablation: narrow `_read_holder`'s read arm back to `except OSError` and the
    decode error escapes."""
    lock = lock_path(project.project)
    lock.with_name(integrationlock.HOLDER_NAME).write_bytes(b"\xff\xfe{not utf-8")
    holder, unread = integrationlock._read_holder(lock)
    assert holder is None
    assert unread is not None and unread.startswith("UnicodeDecodeError")


def _refuse_acquire(monkeypatch, err: int, calls: list[int]) -> None:
    @contextlib.contextmanager
    def refusing(path, *, blocking=True):
        calls.append(err)
        raise platform_util.LockUnavailableError(err, os.strerror(err), str(path))
        yield  # pragma: no cover - generator shape only

    monkeypatch.setattr(platform_util, "file_lock", refusing)


def test_acquisition_fault_propagates_without_waiting(project, tmp_path, monkeypatch):
    """A non-contention acquisition fault (ENOLCK) recurs on every poll: it
    propagates on the first attempt instead of being waited on as a holder and
    reported as a timeout naming nobody.

    Ablation: drop the `_CONTENTION_ERRNOS` check and this times out instead."""
    calls: list[int] = []
    _refuse_acquire(monkeypatch, errno.ENOLCK, calls)
    journal = Journal(tmp_path / "j")
    with pytest.raises(platform_util.LockUnavailableError) as ei:
        with integration_lock(project.project, journal=journal, timeout_s=5):
            pytest.fail("acquired a lock whose acquisition faulted")
    assert ei.value.errno == errno.ENOLCK
    assert calls == [errno.ENOLCK]
    assert journal.entries() == []


def test_contention_errno_is_polled_until_the_timeout(project, tmp_path, monkeypatch):
    calls: list[int] = []
    _refuse_acquire(monkeypatch, errno.EWOULDBLOCK, calls)
    journal = Journal(tmp_path / "j")
    with pytest.raises(IntegrationLockTimeout):
        with integration_lock(project.project, journal=journal, timeout_s=0.2):
            pytest.fail("acquired a held lock")
    assert len(calls) > 1
    assert _kinds(journal.entries()) == ["integration-lock-wait", "integration-lock-timeout"]


def test_hard_stop_request_interrupts_a_contended_wait(project, tmp_path):
    """A Windows engine is stopped only through `stop-request.json`; a wait that
    never asked the stop channel would outlast `stop`'s grace period and be
    force-killed. A pending hard stop ends the wait with
    `IntegrationLockInterrupted` well before the timeout.

    Ablation: drop the `stop_pending()` check and this raises
    `IntegrationLockTimeout` instead."""
    repo = project.project
    holder = _Holder(repo, tmp_path)
    try:
        holder.wait_ready()
        journal = Journal(tmp_path / "waiter")
        with pytest.raises(integrationlock.IntegrationLockInterrupted):
            with integration_lock(repo, journal=journal, timeout_s=0.5, should_stop=lambda: True):
                pytest.fail("acquired a lock another process holds")
        rows = journal.entries()
    finally:
        holder.finish()
    assert _kinds(rows) == ["integration-lock-wait", "integration-lock-interrupted"]


def test_stop_channel_is_not_asked_when_uncontended(project, tmp_path):
    """An uncontended acquire never consults the stop channel: a stop pending
    while this run integrates unopposed is the caller's to honor at its own
    boundaries, not a reason to refuse a free lock."""
    journal = Journal(tmp_path / "j")
    with integration_lock(project.project, journal=journal, timeout_s=1, should_stop=lambda: True):
        pass
    assert journal.entries() == []
