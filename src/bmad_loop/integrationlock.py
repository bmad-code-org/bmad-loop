"""Cross-run integration lock: serializes every main-checkout write of the
worktree merge-back across concurrent runs over one repository.

Two `bmad-loop run` processes over the same project are permitted, and in
worktree mode each one merges its finished units back into the ONE shared main
checkout. Without serialization their merge-back steps — collision reconcile,
the merge itself, the ledger carry, post-landing writes — interleave in that
checkout. `integration_lock` is the mutex they meet on. An isolated run's
run-level commits into that checkout — the epic auto-retro commit and the
sweep's ledger and pre-answer-store publishes — take it too
(`Engine._main_checkout_commit_guard`).

The lock file lives in the repository's git COMMON directory
(`verify.git_common_dir`), so every linked worktree of the repository and every
run over it resolves the same file. It is deliberately NOT
`runs.lock_path_for(repo/".git")`: that file is the store-commit lock
`ticketstore.StoreCommitter.commit` takes, and this lock's body reaches store
commits (through the post-landing writes). A shared file would self-deadlock —
an OS advisory lock conflicts across two descriptors even inside one process.

DOCTRINE BREAK, on purpose. Every sibling lock (`sprintstatus`'s board lock,
`deferredwork`'s ledger lock) covers file I/O only and never spans a
subprocess. This one deliberately spans git subprocesses — the merge-back is a
multi-step git transaction and serializing it is the point — but it must NEVER
span a coding-CLI session or an operator pause. `RunPaused`/`RunStopped`
unwind through the `with`, releasing the lock, and no wrapped region dispatches
a session.

A waiter polls with a non-blocking acquire under a monotonic deadline, so the
wait is bounded identically on POSIX and Windows; past the deadline it raises
`IntegrationLockTimeout` (the caller pauses the run). Each contended poll also
asks the run's hard-stop channel (`childrun.hard_stop_pending`): a Windows engine
is stopped only through `stop-request.json`, and a wait that ignored it would
outlast `stop`'s grace period and be force-killed; a pending hard stop raises
`IntegrationLockInterrupted` instead (the caller stops the run). An uncontended
acquire journals nothing; a contended one journals `integration-lock-wait` once
and then `integration-lock-acquired`, `integration-lock-timeout` or
`integration-lock-interrupted`. The holder
records who it is in a sibling JSON file a waiter reads best-effort — an
unreadable record degrades to a visible `holder_unread` reason, never a crash.
"""

from __future__ import annotations

import errno
import json
import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import childrun, platform_util, verify
from .journal import Journal

LOCK_NAME = "bmad-loop-integration.lock"
HOLDER_NAME = "bmad-loop-integration.holder.json"

_BACKOFF_START_S = 0.05
_BACKOFF_CAP_S = 1.0

# The errnos a non-blocking acquire reports when ANOTHER HOLDER has the lock (flock
# LOCK_NB: EWOULDBLOCK/EAGAIN; msvcrt LK_NBLCK: EACCES, EDEADLOCK) or when the call
# was merely interrupted (EINTR). Only these are contention worth polling through;
# any other `LockUnavailableError` (ENOLCK, EBADF, ...) is an acquisition fault
# that would recur on every poll, so it propagates at once instead of burning the
# whole timeout and then blaming a holder that does not exist.
_CONTENTION_ERRNOS = frozenset(
    {errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES, errno.EDEADLK, errno.EINTR}
)

# Per-thread re-entrancy: str(lock path) -> depth. A nested acquire on the same
# thread (an outer replay wrap containing `integrate_unit`'s wrap) yields at once.
_HELD = threading.local()


def lock_path(repo_root: Path) -> Path:
    """The integration lock file for `repo_root`, shared by all its worktrees.
    A git probe failure raises `verify.GitError`."""
    return verify.git_common_dir(repo_root) / LOCK_NAME


def _holder_path(lock: Path) -> Path:
    return lock.with_name(HOLDER_NAME)


class IntegrationLockTimeout(Exception):
    """Another run held the integration lock past the caller's timeout.

    Not an `OSError`, so no `except OSError` site swallows it as an I/O fault."""

    def __init__(
        self,
        lock_path: Path,
        waited_s: float,
        holder: dict[str, Any] | None,
        holder_unread: str | None,
    ) -> None:
        self.lock_path = lock_path
        self.waited_s = waited_s
        self.holder = holder
        self.holder_unread = holder_unread
        super().__init__(str(self))

    def __str__(self) -> str:
        if self.holder is not None:
            who = (
                f"held by run {self.holder.get('run_id') or '?'} "
                f"pid {self.holder.get('pid') or '?'}, "
                f"unit {self.holder.get('story_key') or '?'}"
            )
        else:
            who = f"holder unknown: {self.holder_unread or 'no holder record'}"
        return (
            "another run is integrating into this repository: "
            f"waited {self.waited_s:.0f}s for {self.lock_path} ({who})"
        )


class IntegrationLockInterrupted(Exception):
    """A hard stop request arrived while waiting for another run's integration
    lock. Nothing was acquired and nothing written. Not an `OSError`, for the
    reason `IntegrationLockTimeout` is not one."""

    def __init__(self, lock_path: Path, waited_s: float) -> None:
        self.lock_path = lock_path
        self.waited_s = waited_s
        super().__init__(f"hard stop requested while waiting {waited_s:.0f}s for {lock_path}")


def _read_holder(lock: Path) -> tuple[dict[str, Any] | None, str | None]:
    """`(holder record, None)` or `(None, why it could not be read)` — never a
    silent None. A Windows read racing the holder's atomic replace can raise
    PermissionError; that degrades to a reason like any other fault."""
    path = _holder_path(lock)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "no holder record"
    except (OSError, UnicodeError) as e:
        # UnicodeDecodeError is a ValueError, not an OSError: a record holding
        # invalid UTF-8 degrades to a reason too, never escapes the wait loop.
        return None, f"{type(e).__name__}: {e}"
    try:
        data = json.loads(raw)
    except ValueError as e:
        return None, f"holder record unparseable: {e}"
    if not isinstance(data, dict):
        return None, "holder record is not a JSON object"
    return dict(data), None  # pyright: ignore[reportUnknownArgumentType]


def _depths() -> dict[str, int]:
    depths: dict[str, int] | None = getattr(_HELD, "depths", None)
    if depths is None:
        depths = {}
        _HELD.depths = depths
    return depths


@contextmanager
def integration_lock(
    repo_root: Path,
    *,
    journal: Journal,
    timeout_s: float,
    run_id: str = "",
    story_key: str = "",
    should_stop: Callable[[], bool] | None = None,
) -> Iterator[None]:
    """Hold the repository's integration lock for the body.

    Raises `IntegrationLockTimeout` once `timeout_s` passes with another holder
    in place. `verify.GitError` from locating the common dir, `OSError` from
    provisioning the lock file and a `LockUnavailableError` whose errno is not
    contention (`_CONTENTION_ERRNOS`) propagate: a lock that cannot be taken is
    never treated as taken, nor waited on as if someone held it.

    `should_stop` (default: the run's `childrun.hard_stop_pending`, read at
    call time) is asked on every contended poll; True raises
    `IntegrationLockInterrupted`."""
    stop_pending = should_stop if should_stop is not None else childrun.hard_stop_pending
    path = lock_path(repo_root)
    key = str(path)
    depths = _depths()
    if depths.get(key, 0) > 0:
        depths[key] += 1
        try:
            yield
        finally:
            depths[key] -= 1
        return

    with ExitStack() as stack:
        start = time.monotonic()
        deadline = start + timeout_s
        delay = _BACKOFF_START_S
        waited = False
        while True:
            try:
                stack.enter_context(platform_util.file_lock(path, blocking=False))
                break
            except platform_util.LockUnavailableError as e:
                if e.errno not in _CONTENTION_ERRNOS:
                    raise
                now = time.monotonic()
                if not waited:
                    waited = True
                    holder, unread = _read_holder(path)
                    h = holder or {}
                    journal.append(
                        "integration-lock-wait",
                        lock=key,
                        story_key=story_key,
                        timeout_s=timeout_s,
                        holder_pid=h.get("pid"),
                        holder_run_id=h.get("run_id"),
                        holder_story_key=h.get("story_key"),
                        holder_unread=unread,
                    )
                if stop_pending():
                    waited_s = now - start
                    journal.append(
                        "integration-lock-interrupted",
                        lock=key,
                        story_key=story_key,
                        waited_s=round(waited_s, 3),
                    )
                    raise IntegrationLockInterrupted(path, waited_s) from None
                if now >= deadline:
                    waited_s = now - start
                    holder, unread = _read_holder(path)
                    h = holder or {}
                    journal.append(
                        "integration-lock-timeout",
                        lock=key,
                        story_key=story_key,
                        timeout_s=timeout_s,
                        waited_s=round(waited_s, 3),
                        holder_pid=h.get("pid"),
                        holder_run_id=h.get("run_id"),
                        holder_story_key=h.get("story_key"),
                        holder_unread=unread,
                    )
                    raise IntegrationLockTimeout(path, waited_s, holder, unread) from None
                time.sleep(min(delay, deadline - now))
                delay = min(delay * 2, _BACKOFF_CAP_S)
        if waited:
            journal.append(
                "integration-lock-acquired",
                lock=key,
                story_key=story_key,
                waited_s=round(time.monotonic() - start, 3),
            )
        holder_file = _holder_path(path)
        try:
            platform_util.atomic_write_text(
                holder_file,
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "run_id": run_id,
                        "story_key": story_key,
                        "acquired_at": datetime.now(UTC).isoformat(),
                    }
                ),
                follow_symlinks=False,
            )
        except OSError as e:
            journal.append(
                "integration-lock-holder-unwritten",
                lock=key,
                error=f"{type(e).__name__}: {e}",
            )
        depths[key] = 1
        try:
            yield
        finally:
            # Unlink BEFORE the ExitStack releases the lock: releasing first would
            # let this unlink delete the NEXT holder's record.
            try:
                holder_file.unlink(missing_ok=True)
            except OSError:
                pass
            depths[key] = 0
