"""The parallel fan-out coordinator's I/O half: spawning worker runs, reading
their liveness, and adopting a finished worker's unit into the coordinator run.

:mod:`bmad_loop.coordinator` is the pure half (records, slots, hold reasons,
classification). A worker run is a separate ``bmad-loop run`` process in
worker mode (`workerrun`); it is started through :class:`WorkerSpawner`, whose
production implementation :class:`ProcessWorkerSpawner` launches it detached
(`platform_util.detach_kwargs`) with its slot pair in the child environment.
The coordinator reads only the worker's ``worker-outcome.json``
(`workerrun.read_worker_outcome`), its run state and its liveness — never a
session's prose.

:func:`adopt_worker_unit` takes ownership of a BUILT or DEFERRED worker unit
in place: its worktree stays where the worker built it, under the worker run's
``worktrees/``, and its task is copied into the coordinator's state, where the
integration lane lands it in dispatch order. The worker's ``state.json`` is
never written; its journal gets one ``worker-handoff`` pointer.

:func:`worker_liveness` is the one liveness read of a worker record, shared
by the coordinator (re-adopting and polling) and ``bmad-loop stop``: a worker
run publishes its pid file only once composed, so in its first seconds — or
after a resume relaunched it over the previous engine's stale pid file — its
run reads ``dead`` while the process the record names still runs. A record
whose launch was interrupted before its pid was saved names no process at
all: :func:`fence_worker_launch` claims its run id first, so that launch can
never compose it, before a resume re-dispatches the unit or a stop calls it
finished. :func:`workers_that_may_run` is the judgement built on it from
outside the coordinator's process (no launch handles), shared by ``bmad-loop
stop`` and a run's wait for the worker runs of a nested auto-sweep it composed.

:func:`stop_worker_runs` is the hard-stop fan-out: a coordinator's own hard
stop (`TicketsEngine._fan_out_hard_stop`, ahead of its session teardown) and
``bmad-loop stop`` of a coordinator (for the live workers of a parent that is
already dead) both stop each worker run through ``WorkerSpawner.stop``: its
engine through ``runs.stop_run`` once it published its pid, else the launched
process itself (`ProcessWorkerSpawner.stop`). A graceful stop never reaches a
worker: the coordinator drains instead. Cleanup needs no
code here: a worker run, and with it every unit worktree the coordinator
adopted from it, is spared by ``runs.worker_held`` while its coordinator is
unfinished; the coordinator tears an adopted mount down itself when the unit
lands, its rmtree fallback confined to that worker's ``worktrees/``
(`WorktreeFlow.mount_confinement_root`), and once the coordinator finishes the
worker run's own reclaim covers any mount it kept. The coordinator's
``candidates/`` lie under its own run dir, which
``runs.reconcile_orphan_worktrees`` covers.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Final, Protocol

from . import envvars, runs, statemachine, verify, workerrun
from .coordinator import WorkerRecord
from .engine import RunStopped
from .journal import Journal, load_state, state_lock
from .model import Phase, RunState, StoryTask
from .platform_util import detach_kwargs, root_identity_record, safe_segment
from .unitreplay import rehomed
from .workspace import unit_worktrees_dir


class WorkerAdoptionError(Exception):
    """A worker run's unit cannot be adopted by its coordinator; nothing was
    changed (adoption never moves the worktree). An I/O fault (``OSError``), a
    git fault (``verify.GitError``) or an unreadable worker state (any fault of
    ``load_state``, a schema ``KeyError`` included) met during adoption is
    raised as this too, so the coordinator has one refusal to drain on."""


@dataclass(frozen=True)
class WorkerSpawnRequest:
    """One worker run to start: build ``unit`` from the full ``base`` sha as run
    ``run_id`` in ``slot`` of ``slots``, for the coordinator ``parent_run_id``,
    its output appended to ``log_path``."""

    project: Path
    parent_run_id: str
    unit: str
    base: str
    run_id: str
    slot: int
    slots: int
    log_path: Path


WORKER_STOP_WAIT_S: Final = 10.0
"""Seconds `ProcessWorkerSpawner.stop` waits for a launched worker process to
exit after a terminate, and again after a force-kill, before it refuses."""

_WORKER_STOP_POLL_S: Final = 0.1


@dataclass(frozen=True)
class WorkerHandle:
    """A started worker run; ``proc`` is None for a worker this process did not
    start (liveness then reads the worker run's pid file). ``identity`` is the
    launched process's `ProcessHost.identity`, sampled at launch (None when the
    host cannot read one)."""

    run_id: str
    pid: int
    proc: subprocess.Popen[bytes] | None = None
    identity: float | None = None


class WorkerSpawner(Protocol):
    def spawn(self, req: WorkerSpawnRequest) -> WorkerHandle: ...

    def resume(
        self, project: Path, run_id: str, log_path: Path, *, slot: int, slots: int
    ) -> WorkerHandle: ...

    def liveness(self, run_dir: Path, handle: WorkerHandle | None) -> str: ...

    def stop(
        self, run_dir: Path, handle: WorkerHandle | None, *, pid: int, identity: float | None
    ) -> str: ...


def _launch_identity(pid: int) -> float | None:
    """The identity of a process this one just launched (its child, so its pid
    cannot have been reused yet). None when the host cannot read one: the
    record then degrades to a bare existence probe for liveness, and a stop
    without the launch handle refuses to signal it (`ProcessWorkerSpawner.stop`).
    The engine's hard-stop ``RunStopped`` propagates."""
    from .process_host import get_process_host

    try:
        return get_process_host().identity(pid)
    except RunStopped:
        raise  # a hard stop landing mid-read is a stop, never an unknown identity
    except Exception:  # noqa: BLE001 — unknown identity is the documented fail-closed value
        return None


def _recorded_pid_alive(pid: int, identity: float | None) -> bool:
    """Whether a worker record's pid still names its launched process. A pid
    whose identity no longer matches (reused) reads gone; one whose identity
    cannot be read, and a probe that raises, read alive: never treat a worker
    that may still run as exited. The engine's hard-stop ``RunStopped``
    propagates."""
    from .process_host import get_process_host

    try:
        return get_process_host().liveness_of(pid, identity) != "dead"
    except RunStopped:
        raise  # a hard stop landing mid-probe is a stop, never a liveness answer
    except Exception:  # noqa: BLE001 — unverifiable is not dead
        return True


def worker_liveness(
    observed: str,
    run_dir: Path,
    *,
    pid: int,
    identity: float | None,
    handle: WorkerHandle | None = None,
) -> str:
    """A worker record's liveness from the ``observed`` read of its run
    (`WorkerSpawner.liveness`, or ``runs.engine_liveness`` without a spawner).

    ``dead`` reads ``unknown`` instead when this process holds no launch handle
    for it, the run's pid file does not name the record's ``pid`` (no pid file
    yet — a worker publishes it only once composed — or the previous engine's
    stale one under a resumed run), and that recorded pid still names the
    launched process (`_recorded_pid_alive`). An exited worker still reads
    ``dead``: its recorded pid is gone, or its own pid file names it and a probe
    of that pid file reads it dead. That probe is re-taken from this read of the
    pid file, never the ``observed`` one: ``observed`` may predate the worker
    publishing its pid file, and its ``dead`` then says nothing about the pid
    the file now names."""
    if observed != "dead" or not pid or (handle is not None and handle.proc is not None):
        return observed
    file_pid, file_identity = runs.read_pid_identity(run_dir)
    if file_pid == pid:
        return runs.probe_liveness(pid, file_identity)
    return "unknown" if _recorded_pid_alive(pid, identity) else observed


def composed_worker_engine(run_dir: Path) -> tuple[str, int | None, float | None]:
    """The liveness, pid and identity of composed worker run ``run_dir``'s
    engine, read once any composition of it in flight has published its pid.

    For a worker record with no pid (its coordinator died between the spawn and
    the save) whose run is composed (``state.json`` exists) but whose engine
    read ``dead``: the composer publishes ``state.json`` and then ``engine.pid``
    under the run's state lock (`runsetup.compose_run`), so that read may have
    fallen between the two writes while the launched worker runs on. Taking
    the lock waits that publication out; the pid file is then re-read and
    probed (`runs.probe_liveness`). ``dead`` means no engine published a pid
    (pid None) or the one it names exited; a pid file that cannot be read
    answers ``unknown`` with pid None (`runs.engine_liveness`), never
    ``dead``. Shared by the coordinator's re-adoption and ``bmad-loop stop``;
    the lock is the worker's, so neither caller may hold another run's."""
    with state_lock(run_dir):
        pid, identity = runs.read_pid_identity(run_dir)
        if pid is None:
            return runs.engine_liveness(run_dir), None, None
    return runs.probe_liveness(pid, identity), pid, identity


def workers_that_may_run(
    project: Path, state: RunState
) -> tuple[list[str], list[tuple[str, str, str]]]:
    """The worker records of coordinator ``state`` whose runs may still run,
    judged from outside the coordinator's process (no launch handles): the
    keys to stop, and ``(story_key, run_id, error)`` for each record whose
    liveness could not be checked (that worker may still run too).

    The one judgement ``bmad-loop stop`` (`cli._stop_live_workers`) and an
    owner run's wait for a nested sweep's workers
    (`Engine._await_nested_sweep_workers`) share. A ``built``, ``deferred`` or
    ``integrated`` record never runs, nor a ``recut`` one (pid 0: its unit
    waits for a fresh dispatch, its old run is over and may be cleaned).
    Otherwise a worker may still run when its
    liveness (`worker_liveness`) is not ``dead``: ``unknown`` counts, and so
    does a worker whose run has not published its pid file yet while the
    process its record names is alive. So does a record with no pid and no
    composed run (its launch was interrupted before the pid was saved): its
    stop fences the run id against that launch (`fence_worker_launch`). Such a
    record whose run is composed but reads dead is re-read once its composer's
    publication under the worker's state lock is done
    (`composed_worker_engine`), so a worker read between its ``state.json`` and
    its ``engine.pid`` counts, not skipped; a fault of that re-read is the
    record's check error. Whether a record with no pid has a composed run is
    looked at once: a record seen uncomposed is kept whatever it reads next
    (its caller fences it, or finds it composed), so a worker that publishes
    its ``state.json`` between two looks is never dropped."""
    keys: list[str] = []
    faults: list[tuple[str, str, str]] = []
    for key, raw in state.workers.items():
        record = WorkerRecord.from_dict(key, raw)
        if record.state in ("built", "deferred", "integrated", "recut"):
            continue
        worker_dir = runs.run_dir_for(project, record.run_id)
        liveness = worker_liveness(
            runs.engine_liveness(worker_dir),
            worker_dir,
            pid=record.pid,
            identity=record.pid_identity,
        )
        if not record.pid:
            # One look at composition decides both arms: a second look could
            # find a run composed after the first and drop a launch that went
            # through neither the fence nor the locked re-read.
            if not runs.is_run(worker_dir):
                keys.append(key)
                continue
            if liveness == "dead":
                try:
                    liveness = composed_worker_engine(worker_dir)[0]
                except RunStopped:
                    raise  # a hard stop landing mid-read is a stop, never a check fault
                except Exception as e:  # noqa: BLE001 — the caller reports it
                    faults.append((key, record.run_id, str(e)))
                    continue
        if liveness != "dead":
            keys.append(key)
    return keys, faults


WORKER_LAUNCH_FENCE: Final = "worker-launch-fence"
"""The marker `fence_worker_launch` leaves in a worker run dir it claimed."""


def fence_worker_launch(run_dir: Path) -> bool:
    """Close worker run ``run_dir`` to a launch whose pid was never recorded
    (its coordinator died between the spawn and the save), so that launch can
    never compose it. True when the run id is fenced, by this call or an earlier
    one; False when a launch already claimed the run dir (it may still be
    composing, or died mid-composition), which leaves that launch unresolved.

    The fence is the composer's own claim (`runsetup._claim_run_dir`, an
    exclusive ``mkdir``), so exactly one of the two wins: a launch that comes
    later refuses its run id and exits. The claimed dir holds a
    `WORKER_LAUNCH_FENCE` marker and stays for good, since removing it would
    reopen the run id to that launch. An ``OSError`` propagates."""
    marker = run_dir / WORKER_LAUNCH_FENCE
    try:
        run_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        return marker.is_file()
    marker.write_text(
        "fenced: a launch of this worker run was interrupted before its pid was recorded\n",
        encoding="utf-8",
    )
    return True


def _open_log(log_path: Path) -> IO[bytes]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    return log_path.open("ab")


class ProcessWorkerSpawner:
    """Start worker runs as detached ``python -m bmad_loop`` processes in the
    project, output appended to a per-unit log under the coordinator run dir."""

    def _launch(self, argv: list[str], project: Path, log_path: Path, env: dict[str, str]):
        with _open_log(log_path) as log:
            return subprocess.Popen(
                argv,
                cwd=project,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=env,
                **detach_kwargs(),  # type: ignore[arg-type]
            )

    def spawn(self, req: WorkerSpawnRequest) -> WorkerHandle:
        argv = [
            sys.executable,
            "-m",
            "bmad_loop",
            "run",
            "--project",
            str(req.project),
            "--worker-of",
            req.parent_run_id,
            "--worker-unit",
            req.unit,
            "--worker-base",
            req.base,
            "--run-id",
            req.run_id,
        ]
        proc = self._launch(
            argv, req.project, req.log_path, envvars.child_env_with_slot(req.slot, req.slots)
        )
        return WorkerHandle(req.run_id, proc.pid, proc, _launch_identity(proc.pid))

    def resume(
        self, project: Path, run_id: str, log_path: Path, *, slot: int, slots: int
    ) -> WorkerHandle:
        argv = [sys.executable, "-m", "bmad_loop", "resume", "--project", str(project), run_id]
        proc = self._launch(argv, project, log_path, envvars.child_env_with_slot(slot, slots))
        return WorkerHandle(run_id, proc.pid, proc, _launch_identity(proc.pid))

    def liveness(self, run_dir: Path, handle: WorkerHandle | None) -> str:
        if handle is not None and handle.proc is not None:
            return "alive" if handle.proc.poll() is None else "dead"
        return runs.engine_liveness(run_dir)

    def stop(
        self, run_dir: Path, handle: WorkerHandle | None, *, pid: int, identity: float | None
    ) -> str:
        """Hard-stop one worker run: ``stopped`` | ``already-finished``, or raise.

        Once its engine has published its pid (`runs.engine_liveness` is not
        ``dead``), through ``runs.stop_run``, as any run. Before that — a fresh
        worker composing, or a resume relaunched over the previous engine's
        stale pid file, where ``stop_run`` would mark a run ``stopped`` that is
        about to start — the launched process itself is terminated: through
        ``handle`` (this process's own child) or else the recorded ``pid``,
        which is signalled only while its ``identity`` proves it the launched
        process. A pid file that exists but cannot be read (``engine_liveness``
        ``unknown`` with no pid in it) takes that path too: ``stop_run`` could
        signal nothing through it, and would still mark the run stopped.
        ``stopped`` only once that process is seen gone; one still
        running past the grace window, or a recorded pid that cannot be proven
        the worker's, raises `runs.StopRunError` (never reported stopped). With
        no launched process left, a composed run is settled by ``stop_run``
        and an uncomposed one is ``already-finished``. A record with no pid
        (its launch interrupted before the pid was saved) and no composed run
        is fenced (`_stop_unrecorded_launch`); with a composed run whose pid
        file cannot be read, nothing names its process, so it is refused."""
        published = runs.engine_liveness(run_dir)
        if published == "alive" or (published == "unknown" and runs.read_pid(run_dir) is not None):
            return _stop_run(run_dir)
        proc = handle.proc if handle is not None else None
        if proc is not None:
            if proc.poll() is None:
                # Our own unreaped child: its pid cannot be reused while it runs.
                _stop_launched(proc.pid, alive=lambda: proc.poll() is None, ours=lambda: True)
                return "stopped"
        elif not pid and not runs.is_run(run_dir):
            return _stop_unrecorded_launch(run_dir)
        elif worker_liveness("dead", run_dir, pid=pid, identity=identity) != "dead":
            from .process_host import get_process_host

            host = get_process_host()
            if identity is None or not host.alive_and_ours(pid, identity):
                raise runs.StopRunError(
                    f"worker pid {pid} is running before its run published a pid file and "
                    "cannot be verified as the launched worker process; stop it yourself"
                )
            _stop_launched(
                pid,
                alive=lambda: _recorded_pid_alive(pid, identity),
                ours=lambda: host.alive_and_ours(pid, identity),
            )
            return "stopped"
        if runs.is_run(run_dir):
            if published == "unknown" and proc is None and not pid:
                raise runs.StopRunError(
                    f"worker run {run_dir.name}: its pid file cannot be read and its record "
                    "names no launched pid, so it cannot be stopped or proven gone; "
                    "stop it yourself"
                )
            return _stop_run(run_dir)
        return "already-finished"


def _stop_run(run_dir: Path) -> str:
    return "stopped" if runs.stop_run(run_dir) else "already-finished"


def _stop_unrecorded_launch(run_dir: Path) -> str:
    """Stop the worker run of a record whose launch pid was never saved and
    whose run is not composed: fence the run id (`fence_worker_launch`), so a
    launch still starting can never compose it, and answer
    ``already-finished``. A run dir such a launch already claimed is stopped as
    any run once it is composed; while it is not, it is refused, never
    reported stopped."""
    if fence_worker_launch(run_dir):
        return "already-finished"
    if runs.is_run(run_dir):
        return _stop_run(run_dir)
    raise runs.StopRunError(
        f"worker run {run_dir.name} was claimed by a launch whose pid was never recorded "
        "and is not composed yet, so it may still be starting; stop it once it is "
        f"composed, or remove {run_dir} if no worker process runs"
    )


def _stop_launched(pid: int, *, alive: Callable[[], bool], ours: Callable[[], bool]) -> None:
    """Terminate a launched worker process proven to be ``pid`` and wait for
    ``alive()`` to read False; past `WORKER_STOP_WAIT_S` force-kill it (the
    whole tree on Windows) while ``ours()`` still proves it the launched
    process, and raise `runs.StopRunError` if it still runs (or can no longer be
    proven ours, so is never force-killed). A worker that published its pid in
    between takes the terminate as its own hard stop (the launched process is
    the engine)."""
    from .process_host import get_process_host

    host = get_process_host()

    def still_alive() -> bool:
        # This process's own child, once exited, is a zombie ``alive()`` may
        # read alive until it is collected (its ``Popen`` dropped, or never
        # polled here): collect it first. A no-op for any other pid. A pid this
        # call collected is gone, and may already be reused: never probe it.
        if host.reap_exited_child(pid):
            return False
        return alive()

    try:
        host.terminate(pid)
    except ProcessLookupError:
        return
    if _gone_within(still_alive):
        return
    if not ours():
        raise runs.StopRunError(
            f"worker pid {pid} did not exit after a terminate and can no longer be verified "
            "as the launched worker process, so it was not force-killed; stop it yourself"
        )
    try:
        host.force_kill(pid)
    except ProcessLookupError:
        return
    if not _gone_within(still_alive):
        raise runs.StopRunError(
            f"worker pid {pid} did not exit after a terminate and a force-kill; stop it yourself"
        )


def _gone_within(alive: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + WORKER_STOP_WAIT_S
    while alive():
        if time.monotonic() >= deadline:
            return False
        time.sleep(_WORKER_STOP_POLL_S)
    return True


def stop_worker_runs(
    project: Path,
    state: RunState,
    *,
    spawner: WorkerSpawner,
    keys: Iterable[str] | None = None,
    handles: Mapping[str, WorkerHandle] | None = None,
) -> list[tuple[str, str, str, str | None]]:
    """Stop the worker runs of the coordinator ``state`` named by ``keys``
    (default: every running record) through ``spawner.stop``, one at a time, so
    one that cannot be stopped never spares the rest. Each stop gets the
    record's launch handle from ``handles`` (the coordinator's own; none from
    ``bmad-loop stop``) and its recorded pid and identity. A stopped worker's record
    is marked ``stopped`` in ``state`` (saving it is the caller's call); a failed stop leaves
    it as it was. Returns ``(story_key, run_id, outcome, error)`` per worker:
    ``outcome`` is the spawner's token (``stopped`` | ``already-finished``) or
    ``error``, with the error text in ``error``: a stop that raises
    `runs.StopRunError`, a host or OS fault, or a worker ``state.json`` that
    cannot be decoded (a ``KeyError``/``TypeError``/``ValueError``/
    ``AttributeError`` out of its read) — the worker may still run. The engine's
    hard-stop ``RunStopped`` propagates."""
    from .process_host import ProcessHostError

    out: list[tuple[str, str, str, str | None]] = []
    for key in list(keys) if keys is not None else state.in_flight_keys():
        record = state.workers.get(key)
        if record is None:
            continue
        run_id = str(record.get("run_id", ""))
        rec = WorkerRecord.from_dict(key, record)
        try:
            outcome = spawner.stop(
                runs.run_dir_for(project, run_id),
                (handles or {}).get(key),
                pid=rec.pid,
                identity=rec.pid_identity,
            )
        except (runs.StopRunError, ProcessHostError, OSError) as e:
            out.append((key, run_id, "error", str(e)))
            continue
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            # `runs.stop_run` decodes the worker's state.json before it requests
            # anything: a malformed one stops nothing, so it is this worker's
            # error, never an abort of the rest of the fan-out.
            out.append(
                (key, run_id, "error", f"its run state cannot be read ({type(e).__name__}: {e})")
            )
            continue
        state.workers[key] = {**record, "state": "stopped"}
        out.append((key, run_id, outcome, None))
    return out


def worker_log_path(parent_run_dir: Path, story_key: str) -> Path:
    """Where a worker run's process output is appended."""
    return parent_run_dir / "workers" / f"{safe_segment(story_key)}.log"


def adopt_worker_unit(
    *,
    project: Path,
    parent_run_dir: Path,
    parent_run_id: str,
    worker_run_dir: Path,
    story_key: str,
    dispatch_seq: int | None,
    dispatch_base: str | None,
    on_degrade: Callable[[str], None] | None = None,
) -> StoryTask:
    """Take ownership of ``story_key``'s unit from the finished worker run at
    ``worker_run_dir`` and return the coordinator's copy of its task.

    Under the worker's state lock: the worker must name ``parent_run_id`` as its
    coordinator, its task must be adoptable
    (`statemachine.check_worker_adoption`: BUILT or DEFERRED) and, when it has
    a worktree, recorded as cut from ``dispatch_base`` (a missing record refuses
    too). The worktree is adopted IN PLACE, under the worker run's
    ``worktrees/``: nothing is moved (git refuses ``git worktree move`` for a
    tree whose build initialized a submodule, at every force level). The tree
    must still be the worker's own (`_check_worker_mount`: not a link, the
    inode the worker recorded, registered with its code root, and — when no
    identity was recorded — its branch checked out there); the copy keeps the
    worker's ``worktree_path`` and ``worktree_identity``, and the worker run is
    held against reclaim while this coordinator is unfinished
    (``runs.worker_held``).

    A tree gone from the worker but present at ``<parent_run_dir>/worktrees/<key>``
    is the legacy shape: an adoption by an earlier binary moved it there, then
    crashed. It is accepted only as the worker's own registered tree on its
    branch (`_check_moved_mount`), and the copy's spellings are re-homed onto
    it. A DEFERRED unit whose tree is gone from both places was torn down by
    its own worker (``keep_failed = false``): it lands nothing, so it is adopted
    unmounted (``worktree_path`` cleared, the handoff row's ``worktree``
    empty); a BUILT one is refused. The copy goes through the persisted form
    and carries the coordinator's ``dispatch_seq``/``dispatch_base``. The
    worker's ``state.json`` is never written; its journal gets one
    ``worker-handoff`` row (`_journal_handoff`; a replayed adoption adds
    none), so the adoption is an idempotent state copy a crash can retry.
    When the worker's journal cannot be read, that dedupe cannot run: the row
    is appended anyway and ``on_degrade`` receives the reason once the
    worker's state lock is released (the coordinator journals it), so the
    unread journal is never mistaken for a clean scan.

    Raises :class:`WorkerAdoptionError`, an ``OSError``/``ValueError``/
    ``GitError`` included; the engine's hard-stop ``RunStopped`` and anything
    that is not an ``Exception`` propagate as is, so a stop signal landing
    mid-adoption is a stop, never a refused unit."""
    degrade: str | None = None
    try:
        with state_lock(worker_run_dir):
            try:
                worker = load_state(worker_run_dir)
            except RunStopped:
                raise  # a hard stop landing mid-read is a stop, never a refusal
            except (
                Exception
            ) as e:  # noqa: BLE001 — a schema fault (KeyError, TypeError) refuses too
                raise WorkerAdoptionError(
                    f"worker run dir {worker_run_dir}: its run state cannot be read "
                    f"({type(e).__name__}: {e})"
                ) from e
            if worker.worker_of != parent_run_id:
                raise WorkerAdoptionError(
                    f"run {worker.run_id} is not a worker of run {parent_run_id} "
                    f"(its coordinator is {worker.worker_of or 'none'})"
                )
            task = worker.tasks.get(story_key)
            if task is None:
                raise WorkerAdoptionError(f"worker run {worker.run_id} has no task for {story_key}")
            try:
                statemachine.check_worker_adoption(story_key, task.phase)
            except statemachine.IllegalTransition as e:
                raise WorkerAdoptionError(f"worker run {worker.run_id}: {e}") from e
            src: Path | None = Path(task.worktree_path) if task.worktree_path else None
            # A unit with a worktree must have been cut from the base the parent
            # dispatched it on; one that never mounted (a failed worktree open,
            # DEFERRED) built nothing, so it carries no base to compare.
            if dispatch_base and src is not None and task.dispatch_base != dispatch_base:
                built_from = (
                    f"from {task.dispatch_base[:12]}"
                    if task.dispatch_base
                    else "with no recorded base"
                )
                raise WorkerAdoptionError(
                    f"worker run {worker.run_id} built {story_key} {built_from}, "
                    f"not its dispatch base {dispatch_base[:12]}"
                )
            copy = StoryTask.from_dict(
                json.loads(json.dumps(task.to_dict(worker.mount_project(task))))
            )
            # Read only for the legacy shape: an earlier binary moved the tree here.
            dst = unit_worktrees_dir(parent_run_dir) / safe_segment(story_key)
            torn_down = (
                src is not None
                and task.phase is Phase.DEFERRED
                and not os.path.lexists(src)
                and not dst.is_dir()
            )
            if src is not None and not torn_down:
                if os.path.lexists(src):
                    # In place: the copy already carries the worker's path and
                    # identity, so nothing is re-homed.
                    _check_worker_mount(worker, task, story_key, src, moved=False)
                    copy.worktree_path = str(src)
                elif not dst.is_dir():
                    raise WorkerAdoptionError(
                        f"worker run {worker.run_id}'s worktree of {story_key} is gone "
                        f"({src}) and was not moved to {dst}"
                    )
                else:
                    _check_moved_mount(worker, task, story_key, dst)
                    copy.spec_file = rehomed(copy.spec_file, src, dst)
                    copy.dispatched_spec_file = rehomed(copy.dispatched_spec_file, src, dst)
                    copy.restore_patch = rehomed(copy.restore_patch, src, dst)
                    for record in copy.sessions:
                        result = record.result_json
                        if result is not None and isinstance(result.get("spec_file"), str):
                            result["spec_file"] = rehomed(result["spec_file"], src, dst)
                    copy.worktree_path = str(dst)
                    copy.worktree_identity = root_identity_record(dst)
            copy.dispatch_seq = dispatch_seq
            copy.dispatch_base = dispatch_base or copy.dispatch_base
            mount = worker.mount_project(copy)
            if mount is not None:
                copy.rebase_spec_paths_on(mount)
            if torn_down:
                # Spec spellings stay anchored (absolute) on the gone mount above.
                copy.worktree_path = ""
                copy.worktree_identity = None
            degrade = _journal_handoff(worker_run_dir, worker, parent_run_id, story_key, src, copy)
    except (OSError, ValueError, verify.GitError) as exc:
        raise WorkerAdoptionError(
            f"adopting {story_key} from worker run dir {worker_run_dir} failed "
            f"({type(exc).__name__}: {exc})"
        ) from exc
    if degrade is not None and on_degrade is not None:
        on_degrade(degrade)
    return copy


def _check_worker_mount(
    worker: RunState, task: StoryTask, story_key: str, path: Path, *, moved: bool
) -> None:
    """Accept ``path`` as the worker's own tree only when it still is that tree:
    not a link, the same inode the worker recorded for its mount (``st_dev`` is
    not compared, it can renumber across a reboot; a ``git worktree move`` is a
    rename, so the inode follows a legacy move too), registered as a worktree of
    the worker's code root, and — see below — the worktree git has the task's
    ``branch`` checked out at. A plain directory refuses.

    The branch check is what proves ownership when the worker recorded no
    identity (`platform_util.root_identity_record` answers None on an unpinnable
    or zero-inode mount): registration alone would accept any other worktree of
    the same repository sitting at ``path``. In place (``moved=False``) it runs
    only then: the inode already proves the worker's tree, and the lane checks
    the branch itself when it reopens the unit (`WorktreeFlow.reopen_unit`). For
    the legacy moved tree (``moved=True``) it always runs: an inode can be
    reused once the moved tree is deleted, and fan-out units are always
    ``branch_per = "story"`` trees attached to their own branch (the lane lands
    that branch), so the worker's own tree never fails it — one a session
    detached is refused with the ``checkout`` that re-attaches it."""
    where = f"worker run {worker.run_id}'s worktree of {story_key} at {path}"
    what = "the moved worktree" if moved else "the worker's worktree"
    if path.is_symlink():
        raise WorkerAdoptionError(f"{where} is a symlink, not {what}")
    if task.worktree_identity is not None:
        try:
            ino = os.lstat(path).st_ino
        except OSError as e:
            raise WorkerAdoptionError(f"{where} cannot be read ({e})") from e
        if ino != task.worktree_identity[1]:
            raise WorkerAdoptionError(f"{where} is not the tree the worker built (another inode)")
    try:
        registered = verify.worktree_is_registered(worker.code_root, path)
    except verify.GitError as e:
        raise WorkerAdoptionError(f"{where}: its git registration cannot be read ({e})") from e
    if not registered:
        raise WorkerAdoptionError(
            f"{where} is not a registered worktree of {worker.code_root}; if it is "
            f"{what}, run `git worktree repair {path}`, then resume"
        )
    if not moved and task.worktree_identity is not None:
        return
    if not task.branch:
        raise WorkerAdoptionError(f"{where}: the worker recorded no branch to prove it")
    try:
        holder = verify.branch_checkout_path(worker.code_root, task.branch)
        ours = holder is not None and holder.resolve(strict=True) == path.resolve(strict=True)
    except verify.GitError as e:
        raise WorkerAdoptionError(f"{where}: its branch cannot be read ({e})") from e
    except (OSError, RuntimeError) as e:
        raise WorkerAdoptionError(f"{where}: its branch checkout cannot be resolved ({e})") from e
    if not ours:
        raise WorkerAdoptionError(
            f"{where} does not have the unit branch {task.branch} checked out "
            f"({f'it is checked out at {holder}' if holder else 'no worktree has it'}); "
            f"if it is {what}, run `git -C {path} checkout {task.branch}`, then resume"
        )


def _check_moved_mount(worker: RunState, task: StoryTask, story_key: str, dst: Path) -> None:
    """Accept ``dst`` as the worker's tree an adoption by an earlier binary
    already moved there before it crashed (its source gone): the legacy crash
    retry. Every check of `_check_worker_mount` runs, the branch check always."""
    _check_worker_mount(worker, task, story_key, dst, moved=True)


def republish_worker_outcome(
    worker_run_dir: Path, *, parent_run_id: str, story_key: str
) -> str | None:
    """Publish ``worker-outcome.json`` for a worker run that saved its finished
    BUILT or DEFERRED state but never published it (it died between the save and
    the write, or the write faulted: ``worker-outcome-unwritten``), and return
    the phase published. The file is either absent or a stale one an earlier
    session of the same run left: nothing clears it on ``resume``, so a worker
    the operator resumed past a pause (an approval) that then built and died
    before its rewrite still shows its old pause. A finished run refuses
    ``resume``, so without this its coordinator would relaunch it on every
    resume and never adopt it.

    Under the worker's state lock, from its validated state: it must name
    ``parent_run_id`` as its coordinator, be scoped to ``story_key``, be
    ``finished`` and hold that task BUILT or DEFERRED; the payload is the one the
    worker itself builds (`workerrun.build_worker_outcome`). Returns None, writing
    nothing, when the run does not qualify or the outcome there already reads
    BUILT or DEFERRED (a current one is never rewritten). A read or write fault
    raises, an unreadable outcome included (`workerrun.WorkerOutcomeError`)."""
    with state_lock(worker_run_dir):
        current = workerrun.read_worker_outcome(worker_run_dir)
        if current is not None and current.get("phase") in (
            Phase.BUILT.value,
            Phase.DEFERRED.value,
        ):
            return None
        worker = load_state(worker_run_dir)
        task = worker.tasks.get(story_key)
        if (
            not worker.finished
            or worker.worker_of != parent_run_id
            or worker.story_filter != story_key
            or task is None
            or task.phase not in (Phase.BUILT, Phase.DEFERRED)
        ):
            return None
        workerrun.write_worker_outcome(worker_run_dir, workerrun.build_worker_outcome(worker))
        return task.phase.value


def _journal_handoff(
    worker_run_dir: Path,
    worker: RunState,
    parent_run_id: str,
    story_key: str,
    src: Path | None,
    copy: StoryTask,
) -> str | None:
    """Journal ``worker-handoff`` in the worker run, once per
    ``parent_run``/``story_key``: a replayed adoption (the coordinator crashed
    before saving the copy) finds its row and adds none. A journal that cannot
    be read appends anyway — a duplicate row is harmless, as nothing in
    ``src/`` reads it back, while skipping could leave no pointer at all — and
    returns the degrade's reason for the caller to surface (a failed
    observation is not a clean scan); None otherwise."""
    entries = runs.journal_entries_or_none(worker_run_dir)
    if entries is not None and any(
        e.get("kind") == "worker-handoff"
        and e.get("parent_run") == parent_run_id
        and e.get("story_key") == story_key
        for e in entries
    ):
        return None
    Journal(worker_run_dir, pin=worker).append(
        "worker-handoff",
        parent_run=parent_run_id,
        story_key=story_key,
        from_worktree=str(src) if src is not None else "",
        worktree=copy.worktree_path or "",
    )
    if entries is None:
        return (
            f"worker run {worker.run_id}'s journal could not be read, so its "
            "worker-handoff row was appended without the duplicate check"
        )
    return None
