"""tui.launch builds exact tmux/CLI argv — verified against monkeypatched
subprocess so no real tmux server is touched, plus one real-subprocess
sanity check of the captured path.

The tmux invocations now live in the multiplexer backend (launch drives the
seam), so the tmux subprocess/which seams are patched on ``tmux_base`` (the
shared backend base where the spawn primitive lives); the captured read-only
path still shells out from ``launch`` itself."""

from __future__ import annotations

import json
import os
import shlex
import signal
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from bmad_loop import envvars, runs
from bmad_loop.adapters import tmux_base
from bmad_loop.adapters.multiplexer import PARKED_BANNER, MultiplexerError, get_multiplexer
from bmad_loop.journal import Journal
from bmad_loop.model import PauseSnapshot, RunState
from bmad_loop.tui import launch

# Every test here asserts tmux-specific argv/behaviour through the multiplexer
# seam. An installed external backend can match win32 (the herdr adapter does),
# where tmux does not — get_multiplexer() would then not bottom-fall-back to
# tmux — so pin tmux by name (a no-op on a stock POSIX box).
pytestmark = pytest.mark.usefixtures("force_tmux_backend")


class FakeRun:
    """Records argv; scripts the returncode of `tmux has-session` and the rows
    `list-windows` answers. The listing defaults to showing the window
    `new-window` just minted, which is what a real backend does — and what
    ctl_window_reachable looks the minted id up in.

    Like a real backend, a PROJECT_OPTION tag a `set-option` stamps on a window
    shows up in its listed row — the only proof of ownership ctl_window_id
    accepts (#750). A scripted row with its own third field (an empty one for
    an untagged window) keeps it."""

    def __init__(
        self,
        has_session_rc: int = 1,
        windows: str = "@7\tresume-RID\n",
        pane_env: dict[str, str] | None = None,
        env_stderr: str | None = None,
    ):
        self.calls: list[list[str]] = []
        self.has_session_rc = has_session_rc
        self.windows = windows
        self.tags: dict[str, str] = {}
        # What `show-environment` reports a new pane inherits (#731): this
        # process's own env unless scripted (a server this launcher started
        # itself); `env_stderr` fails every such query instead.
        self.pane_env = pane_env
        self.env_stderr = env_stderr

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        if argv[2] == "show-environment":
            if self.env_stderr is not None:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr=self.env_stderr)
            name = argv[-1]
            env = os.environ if self.pane_env is None else self.pane_env
            out = f"{name}={env[name]}\n" if name in env else f"-{name}\n"
            return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")
        rc = self.has_session_rc if argv[2] == "has-session" else 0
        out = ""
        if argv[2] == "new-window":
            out = "@7\n"
        elif argv[2:5] == ["set-option", "-w", "-t"] and argv[6:7] == [runs.PROJECT_OPTION]:
            self.tags[argv[5]] = argv[7]  # tmux -u set-option -w -t <target> <option> <value>
        elif argv[2] == "list-windows":
            out = "".join(self._row(line) + "\n" for line in self.windows.splitlines())
        return subprocess.CompletedProcess(argv, rc, stdout=out, stderr="")

    def _row(self, line: str) -> str:
        win_id, *rest = line.split("\t")
        tag = self.tags.get(win_id)
        return f"{line}\t{tag}" if len(rest) == 1 and tag is not None else line

    def by_verb(self, verb: str) -> list[list[str]]:
        return [c for c in self.calls if c[2] == verb]


@pytest.fixture(autouse=True)
def _fresh_launch_warnings(monkeypatch):
    """Launch warnings are once per process: give every test a fresh latch and
    the default (stderr) sink, so no test's warning is consumed by another."""
    monkeypatch.setattr(launch, "_WARNED", set())
    monkeypatch.setattr(launch, "warn_sink", None)


@pytest.fixture
def fake_run(monkeypatch) -> FakeRun:
    fake = FakeRun()
    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")
    # These tests pin the POSIX tmux argv shapes; force that backend so they
    # hold on hosts where platform selection would pick another (win32 → psmux).
    monkeypatch.setenv("BMAD_LOOP_MUX_BACKEND", "tmux")
    get_multiplexer.cache_clear()
    yield fake
    get_multiplexer.cache_clear()


def expected_cli(*tail: str) -> str:
    """The parked command line: the launch marker (#925) and the launcher's
    state root (#731) ride ahead of the subcommand. Ablate the marker in
    start_detached and every launch argv assertion through this fails."""
    return shlex.join(
        [
            sys.executable,
            "-m",
            "bmad_loop.cli",
            "--ctl-launch",
            f"--state-root={runs.state_root()}",
            *tail,
        ]
    )


def test_start_run_detached_argv(fake_run, tmp_path: Path):
    launch.start_run_detached(tmp_path, "RID", epic=2, story="1-2-x", max_stories=3)

    nw0 = fake_run.by_verb("new-window")[0]
    assert nw0[nw0.index("-F") + 1] == "#{window_id}"

    # control session was missing: has-session, new-session, the state-root
    # check asks what a new pane inherits for each cascade input (#731),
    # new-window, then the project tag is stamped on the new window so
    # cross-project cleanup never closes it, then the lookup `a`/`x` use
    # re-reads the window to confirm the tag landed (#750)
    assert [c[2] for c in fake_run.calls] == [
        "has-session",
        "new-session",
        *["show-environment"] * len(runs.state_root_inputs()),
        "new-window",
        "set-option",
        "list-windows",
    ]
    assert fake_run.by_verb("set-option")[0] == [
        "tmux",
        "-u",
        "set-option",
        "-w",
        "-t",
        "@7",
        runs.PROJECT_OPTION,
        runs.project_tag(tmp_path),
    ]
    ns = fake_run.by_verb("new-session")[0]
    assert ns == [
        "tmux",
        "-u",
        "new-session",
        "-d",
        "-s",
        "bmad-loop-ctl",
        "-n",
        "shell",
        "-c",
        str(tmp_path),
        # no `-e` pairs: session env is not part of the released verb, and on
        # tmux this ONE ctl session is shared by every project on the machine,
        # so no single project's value could be right for its window 0 anyway.
        # The same invocation turns a user's destroy-unattached off (#951).
        ";",
        "set-option",
        "-t",
        "bmad-loop-ctl",
        "destroy-unattached",
        "off",
    ]
    # window 0 of the shared ctl session must never list as a run window
    assert launch._CTL_WINDOW_RE.match(ns[ns.index("-n") + 1]) is None

    nw = fake_run.by_verb("new-window")[0]
    assert nw[:3] == ["tmux", "-u", "new-window"]
    assert "-d" in nw
    assert nw[nw.index("-t") + 1] == "=bmad-loop-ctl:"
    assert nw[nw.index("-n") + 1] == "run-RID"
    assert nw[nw.index("-c") + 1] == str(tmp_path)
    assert nw[-3:-1] == ["sh", "-c"]
    shell = nw[-1]
    assert (
        expected_cli(
            "run",
            "--project",
            str(tmp_path),
            "--run-id",
            "RID",
            "--epic",
            "2",
            "--story",
            "1-2-x",
            "--max-stories",
            "3",
        )
        in shell
    )
    assert "read -r" in shell  # window stays open showing the exit status
    # after the read, return the attached client to where it came from: switch a
    # same-tmux client back to its pane, or detach a throwaway external client
    assert "@bmad_return_pane" in shell
    assert "switch-client" in shell
    assert "detach-client" in shell


def test_start_run_detached_argv_stories(fake_run, tmp_path: Path):
    launch.start_run_detached(tmp_path, "RID", spec="_bmad-output/epic-1")
    shell = fake_run.by_verb("new-window")[0][-1]
    assert (
        expected_cli(
            "run",
            "--project",
            str(tmp_path),
            "--run-id",
            "RID",
            "--spec",
            "_bmad-output/epic-1",
        )
        in shell
    )


def test_start_run_omits_blank_filters(fake_run, tmp_path: Path):
    launch.start_run_detached(tmp_path, "RID")
    shell = fake_run.by_verb("new-window")[0][-1]
    assert expected_cli("run", "--project", str(tmp_path), "--run-id", "RID") in shell
    for flag in ("--epic", "--story", "--max-stories"):
        assert flag not in shell


def test_start_sweep_detached_flags(fake_run, tmp_path: Path):
    launch.start_sweep_detached(tmp_path, "RID", no_prompt=True, decisions_only=True, max_bundles=2)
    nw = fake_run.by_verb("new-window")[0]
    assert nw[nw.index("-n") + 1] == "sweep-RID"
    shell = nw[-1]
    assert (
        expected_cli(
            "sweep",
            "--project",
            str(tmp_path),
            "--run-id",
            "RID",
            "--no-prompt",
            "--decisions-only",
            "--max-bundles",
            "2",
        )
        in shell
    )


def test_resume_detached_argv(fake_run, tmp_path: Path):
    launch.resume_detached(tmp_path, "RID")
    nw = fake_run.by_verb("new-window")[0]
    assert nw[nw.index("-n") + 1] == "resume-RID"
    assert expected_cli("resume", "--project", str(tmp_path), "RID") in nw[-1]


def test_existing_ctl_session_reused(monkeypatch, tmp_path: Path):
    fake = FakeRun(has_session_rc=0)
    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")
    launch.resume_detached(tmp_path, "RID")
    # No new-session: the ctl session already answered has-session. A reused
    # session is still asked what its new panes inherit (#731). The trailing
    # list-windows is resume's own check that the lookup now names the window it
    # minted — the one launch that mints a second window under a run id pays for
    # the answer it warns on.
    assert [c[2] for c in fake.calls] == [
        "has-session",
        *["show-environment"] * len(runs.state_root_inputs()),
        "new-window",
        "set-option",
        "list-windows",
    ]


def test_launch_without_mux_raises(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("BMAD_LOOP_MUX_BACKEND", raising=False)
    get_multiplexer.cache_clear()
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: None)
    assert not launch.mux_available()
    with pytest.raises(launch.LaunchError, match="multiplexer backend unavailable"):
        launch.start_run_detached(tmp_path, "RID")


def test_forced_launch_bypasses_availability(fake_run, monkeypatch, capsys, tmp_path: Path):
    from bmad_loop.adapters import multiplexer as mux_mod

    monkeypatch.setattr(mux_mod, "_FORCED_UNUSABLE_WARNED", False)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: None)
    launch.start_run_detached(tmp_path, "RID")
    assert fake_run.by_verb("new-window")
    # trusted, but not silently: the bypass names itself once on stderr
    assert "forced multiplexer backend" in capsys.readouterr().err


def test_observers_follow_forced_backend(fake_run, monkeypatch):
    """The observer gates (mux_available feeds attach/ctl-window/prune) must
    share the launch preflight's forced-aware rule — launch working while
    attach reports "nothing to attach to" would be a silent split."""
    from bmad_loop.adapters import multiplexer as mux_mod

    monkeypatch.setattr(mux_mod, "_usable", lambda mux: False)
    assert launch.mux_available() is True  # fake_run's fixture forces tmux by env


def test_new_window_failure_raises(monkeypatch, tmp_path: Path):
    def failing_run(argv, **kwargs):
        rc = 1 if argv[2] in ("has-session", "new-window") else 0
        return subprocess.CompletedProcess(argv, rc, stdout="", stderr="boom")

    monkeypatch.setattr(tmux_base.subprocess, "run", failing_run)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")
    with pytest.raises(launch.LaunchError, match="new-window.*failed: boom"):
        launch.start_run_detached(tmp_path, "RID")


def test_ensure_ctl_session_probe_failure_raises_launch_error(monkeypatch, tmp_path: Path):
    # has_session is raiser-side: a transport failure (timeout / missing binary) on
    # the ctl-session probe must convert to LaunchError so the TUI's launch/resume/
    # resolve handlers (which catch LaunchError) surface a toast instead of crashing
    # on the raw MultiplexerError that would otherwise slip past their except clause.
    def failing_run(argv, **kwargs):
        if argv[2] == "has-session":
            raise OSError("backend server not reachable")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", failing_run)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")
    with pytest.raises(launch.LaunchError, match="ctl-session setup failed"):
        launch.start_run_detached(tmp_path, "RID")


@pytest.mark.parametrize("rival_created", [True, False])
def test_a_ctl_session_create_that_lost_the_race_uses_the_session(
    fake_run, monkeypatch, tmp_path: Path, rival_created: bool
):
    # #952: two launches both see no control session and both create it; the
    # loser's create is refused ("duplicate session" on tmux 3.4) by a session
    # that now exists, so it re-probes and uses it. A create that failed while
    # the session is still absent stays a LaunchError. Ablation: drop the
    # re-probe and the rival_created row raises.
    probes = iter([1, 0 if rival_created else 1])

    def racing(argv, **kwargs):
        if argv[2] == "has-session":
            return subprocess.CompletedProcess(argv, next(probes), stdout="", stderr="")
        if argv[2] == "new-session":
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr="duplicate session: bmad-loop-ctl"
            )
        return fake_run(argv, **kwargs)

    monkeypatch.setattr(tmux_base.subprocess, "run", racing)
    if rival_created:
        assert launch._ensure_ctl_session(tmp_path) == launch.ctl_session(tmp_path)
    else:
        with pytest.raises(launch.LaunchError, match="duplicate session"):
            launch._ensure_ctl_session(tmp_path)


def test_session_exists(monkeypatch):
    fake = FakeRun(has_session_rc=0)
    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    assert launch.session_exists("bmad-loop-x")
    assert fake.calls[0] == ["tmux", "-u", "has-session", "-t", "=bmad-loop-x"]


def _ctl_listing(monkeypatch, rows: str, project: Path | None = None) -> list[list[str]]:
    """Script the ctl-session window listing; returns the recorded argv.

    Rows are written as `<id>\\tab<name>`, and every row that does not already
    carry a third field is tagged for `project` — the state start_detached
    leaves behind, since it stamps PROJECT_OPTION on every window it mints. Pass
    a row with its own third field to script another project's window (or an
    empty one for the untagged, pre-tag-write case).
    """
    if project is not None:
        tag = runs.project_tag(project)
        rows = "".join(
            (line if line.count("\t") >= 2 else f"{line}\t{tag}") + "\n"
            for line in rows.splitlines()
        )
    calls: list[list[str]] = []
    killed: set[str] = set()

    def fake(argv, **kwargs):
        calls.append(list(argv))
        out = ""
        if argv[2] == "kill-window":
            killed.add(argv[-1])
        elif argv[2] == "list-windows" and argv[-1] == "#{window_id}":
            # list_window_ids: the ids still alive, as a real server answers
            # after a kill (kill_ctl_window confirms its kill against this).
            ids = (line.split("\t")[0] for line in rows.splitlines())
            out = "".join(f"{i}\n" for i in ids if i and i not in killed)
        elif argv[2] == "list-windows":
            out = rows
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")
    return calls


def _write_record(project: Path, run_id: str, win_id: str) -> Path:
    """Stand in for a launch having minted `win_id` for this run."""
    run_dir = runs.run_dir_for(project, run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    record = run_dir / launch._CTL_WINDOW_FILE
    record.write_text(win_id, encoding="utf-8")
    return record


def test_ctl_window_id_matches_run_id_suffix(monkeypatch, tmp_path: Path):
    # The id, not the name: consumers replay the value as select/kill/option
    # targets, where a by-name resolve can land on a duplicate. With no record
    # of what the run's last launch minted, the answer is the first match.
    _ctl_listing(monkeypatch, "@1\trun-AAAA\n@2\tsweep-RID\n@3\tresume-BBBB\n", tmp_path)
    assert launch.ctl_window_id(tmp_path, "RID") == "@2"
    assert launch.ctl_window_id(tmp_path, "CCCC") is None


def test_ctl_window_id_requires_the_whole_run_id(monkeypatch, tmp_path: Path):
    # `--run-id` is caller-supplied and RUN_ID_RE admits `-`, so one run id can
    # be a suffix of another. A suffix test on `-RID` admits `run-other-RID`,
    # which sorts first, so `x` would kill the LIVE other-RID orchestrator —
    # the same wrong-window class as #482, one run over. The name is parsed and
    # the captured id compared whole.
    _ctl_listing(monkeypatch, "@1\trun-other-RID\n@2\tresume-RID\n", tmp_path)
    assert launch.ctl_window_id(tmp_path, "RID") == "@2"
    # Positive control: the neighbour is still reachable under its own id, so
    # this pins whole-id matching rather than merely refusing the collision.
    assert launch.ctl_window_id(tmp_path, "other-RID") == "@1"


def test_ctl_window_id_prefers_the_window_the_last_launch_minted(monkeypatch, tmp_path: Path):
    # #482: `e` over a parked run leaves `run-RID` in front of the live
    # `resume-RID`, and the scan alone answers the parked corpse. The recorded
    # id names the window we actually created.
    _ctl_listing(monkeypatch, "@1\trun-RID\n@2\tresume-RID\n", tmp_path)
    _write_record(tmp_path, "RID", "@2")
    assert launch.ctl_window_id(tmp_path, "RID") == "@2"


def test_ctl_window_id_ignores_a_record_the_listing_no_longer_shows(monkeypatch, tmp_path: Path):
    # The recorded window was killed (`x`) or pruned. Replaying a target that no
    # longer resolves is the dangerous kind of stale — an unresolvable `-t`
    # lands on the *active* window — so fall back to a window that exists.
    _ctl_listing(monkeypatch, "@1\trun-RID\n", tmp_path)
    _write_record(tmp_path, "RID", "@2")
    assert launch.ctl_window_id(tmp_path, "RID") == "@1"


def test_ctl_window_id_ignores_a_record_that_now_names_another_run(monkeypatch, tmp_path: Path):
    # A backend that reuses a freed window id must not let a stale record hand
    # back a foreign run's window: the record is re-proved against the name too.
    _ctl_listing(monkeypatch, "@2\trun-OTHER\n@5\tresume-RID\n", tmp_path)
    _write_record(tmp_path, "RID", "@2")
    assert launch.ctl_window_id(tmp_path, "RID") == "@5"


def test_ctl_window_id_ignores_another_projects_window(monkeypatch, tmp_path: Path):
    # The ctl session is shared across projects and `--run-id` is caller-supplied,
    # so the same run id can name a window next door. Matching on the name alone
    # makes that a legal answer — and `x` would kill a LIVE orchestrator in the
    # other project. Only this project's tag counts.
    other = runs.project_tag(tmp_path / "elsewhere")
    _ctl_listing(monkeypatch, f"@1\trun-RID\t{other}\n@2\tresume-RID\n", tmp_path)
    assert launch.ctl_window_id(tmp_path, "RID") == "@2"


def test_ctl_window_id_ignores_a_record_naming_another_projects_window(monkeypatch, tmp_path: Path):
    # And the record cannot smuggle one back in: it is re-proved against the
    # scoped matches, so a record naming the neighbour's window is ignored
    # rather than replayed as a kill/select target.
    other = runs.project_tag(tmp_path / "elsewhere")
    _ctl_listing(monkeypatch, f"@1\trun-RID\t{other}\n@2\tresume-RID\n", tmp_path)
    _write_record(tmp_path, "RID", "@1")
    assert launch.ctl_window_id(tmp_path, "RID") == "@2"


def test_ctl_window_id_accepts_a_legacy_path_tag(monkeypatch, tmp_path: Path):
    # The ctl session is long-lived and shared across projects, so it survives the
    # upgrade that changes the tag's spelling from a path to a digest. Comparing
    # against the current digest alone strands this project's OWN orchestrator:
    # _ctl_window_candidates accepts the legacy tag and would prune the window,
    # while `a` and `x` resolve through here and could no longer reach it.
    legacy = str(tmp_path.resolve())
    _ctl_listing(monkeypatch, f"@1\trun-RID\t{legacy}\n", tmp_path)
    assert launch.ctl_window_id(tmp_path, "RID") == "@1"

    # Still scoped: another project's legacy path tag stays foreign, so accepting
    # the legacy spelling does not widen the boundary a stop must not cross.
    other = str((tmp_path / "elsewhere").resolve())
    _ctl_listing(monkeypatch, f"@1\trun-RID\t{other}\n", tmp_path)
    assert launch.ctl_window_id(tmp_path, "RID") is None


def test_ctl_window_id_reads_the_record_after_the_listing(monkeypatch, tmp_path: Path):
    # Listing and record are two reads of a state a concurrent relaunch moves
    # between them — it mints its window, records it, then tags it — so their
    # order is load-bearing. Read the record FIRST and this call holds the id the
    # relaunch just superseded while the listing already carries both rows, and
    # `recorded in tagged` replays the corpse. Hoist the read above the
    # list_windows call and this answers "@1".
    tag = runs.project_tag(tmp_path)
    _make_run(tmp_path)
    _write_record(tmp_path, "RID", "@1")

    def fake(argv, **kwargs):
        out = ""
        if argv[2] == "list-windows":
            # the relaunch lands here: its window is listed and its record written
            _write_record(tmp_path, "RID", "@2")
            out = f"@1\trun-RID\t{tag}\n@2\tresume-RID\t{tag}\n"
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert launch.ctl_window_id(tmp_path, "RID") == "@2"


def test_ctl_window_id_refuses_an_untagged_window_without_a_record(monkeypatch, tmp_path: Path):
    # A fresh `run`: the run dir exists but _record_ctl_window skipped it, so
    # nothing proves the untagged window is ours. Fail closed — restore the old
    # gate (`runs.is_run(run_dir_for(...))`) and this answers "@4", a window
    # that may belong to any project on the box.
    _ctl_listing(monkeypatch, "@4\tresume-RID\t\n", tmp_path)
    _make_run(tmp_path)
    assert launch.ctl_window_id(tmp_path, "RID") is None


def test_ctl_window_id_refuses_untagged_windows_the_record_does_not_name(
    monkeypatch, tmp_path: Path
):
    # A record that resolves to nothing must not license any untagged row: were
    # untagged rows a bucket of their own it would fill by listing order, and
    # `a` and `x` would land on whatever sorted first.
    _ctl_listing(monkeypatch, "@1\trun-RID\t\n@2\tresume-RID\t\n", tmp_path)
    _make_run(tmp_path)
    _write_record(tmp_path, "RID", "@9")  # killed, pruned, or never in this listing
    assert launch.ctl_window_id(tmp_path, "RID") is None


def test_ctl_window_id_refuses_an_untagged_neighbour_on_a_run_id_collision(
    monkeypatch, tmp_path: Path
):
    # #531: `--run-id` is caller-supplied, so two projects can hold a run dir
    # for the same id, and the control session is shared across them. Ownership
    # inferred from that collision let this project attach to, return-stamp and
    # kill the neighbour's LIVE orchestrator window.
    mine, theirs = tmp_path / "mine", tmp_path / "theirs"
    mine.mkdir()
    theirs.mkdir()
    _make_run(mine)  # the collision: both projects hold a run dir for RID
    _make_run(theirs)
    _write_record(theirs, "RID", "@4")  # theirs minted it; its tag write failed
    _ctl_listing(monkeypatch, "@4\tresume-RID\t\n")

    assert launch.ctl_window_id(mine, "RID") is None
    # Since #750 not even the project that recorded it reaches an untagged row.
    assert launch.ctl_window_id(theirs, "RID") is None

    # Positive control: the same row carrying theirs' tag is theirs alone, so
    # the Nones above are the tag gate refusing rather than a listing that
    # parsed to nothing or a run id that never matched.
    _ctl_listing(monkeypatch, f"@4\tresume-RID\t{runs.project_tag(theirs)}\n")
    assert launch.ctl_window_id(mine, "RID") is None
    assert launch.ctl_window_id(theirs, "RID") == "@4"


def test_ctl_window_id_refuses_a_record_naming_a_window_it_never_minted(
    monkeypatch, tmp_path: Path
):
    # #750: the record sits under the project root every coding session can
    # write (see _read_ctl_window), and every identity it could carry beside
    # the id — a pane pid included — is readable from the process table. So a
    # record naming an untagged window this project never minted must admit
    # nothing: only the tag, which needs a mux write to forge, proves a window
    # is ours. The same refusal is the price paid by our own window whose tag
    # write failed — the record cannot tell the two apart, which is the point.
    _ctl_listing(monkeypatch, "@4\tresume-RID\t\n")  # untagged, and not ours
    _make_run(tmp_path)
    _write_record(tmp_path, "RID", "@4")
    assert launch.ctl_window_id(tmp_path, "RID") is None


def test_ctl_window_lookup_counts_the_untagged_rows_it_refuses(monkeypatch, tmp_path: Path):
    # An empty tag is unset OR unreadable — psmux folds a failed option probe to
    # "" for every row — so the refusal must be countable, or a caller reads it
    # as "no window" and `x` reports a clean stop over a live one. Counted:
    # same-run untagged rows only; another run's, or another project's tagged
    # row, is an absence, not a refusal.
    other = runs.project_tag(tmp_path / "elsewhere")
    _ctl_listing(
        monkeypatch,
        f"@1\tresume-RID\t\n@2\trun-RID\t\n@3\trun-OTHER\t\n@4\tresume-RID\t{other}\n",
        tmp_path,
    )
    assert launch.ctl_window_lookup(tmp_path, "RID") == (None, 2)
    # A tagged match answers, and the refusal beside it is still counted: the
    # untagged row may be a relaunch whose tag write failed — the live
    # orchestrator — next to its parked, tagged predecessor.
    _ctl_listing(monkeypatch, "@1\tresume-RID\t\n@2\trun-RID\n", tmp_path)
    assert launch.ctl_window_lookup(tmp_path, "RID") == ("@2", 1)
    _ctl_listing(monkeypatch, "@2\trun-RID\n", tmp_path)
    assert launch.ctl_window_lookup(tmp_path, "RID") == ("@2", 0)
    # A genuine absence stays a plain None.
    _ctl_listing(monkeypatch, "@3\trun-OTHER\t\n", tmp_path)
    assert launch.ctl_window_lookup(tmp_path, "RID") == (None, 0)


def test_kill_ctl_window_reports_an_unproven_window_it_left(monkeypatch, tmp_path: Path):
    # The stop path's half of the same rule: nothing is killed — the window
    # cannot be proven ours — but the count comes back for the TUI to report.
    calls = _ctl_listing(monkeypatch, "@4\tresume-RID\t\n", tmp_path)
    assert launch.kill_ctl_window(tmp_path, "RID") == 1
    assert not any(c[2] == "kill-window" for c in calls)
    # And a clean kill reports nothing left.
    calls = _ctl_listing(monkeypatch, "@4\tresume-RID\n", tmp_path)
    assert launch.kill_ctl_window(tmp_path, "RID") == 0
    assert ["tmux", "-u", "kill-window", "-t", "@4"] in calls


class _ListingMux:
    """Just the two listing reads _list_ctl_windows makes: a primary listing
    and the list_window_ids probe that confirms an empty one."""

    def __init__(self, rows, ids):
        self.rows, self.ids = rows, ids

    def list_windows(self, session, fields):
        return list(self.rows)

    def list_window_ids(self, session):
        if isinstance(self.ids, Exception):
            raise self.ids
        return list(self.ids)


def test_list_ctl_windows_raises_when_an_empty_listing_hides_windows():
    # #750: list_windows answers [] for a FAILED query too (it only warns), so
    # an empty answer is confirmed with list_window_ids. Windows there means the
    # listing failed — a raise, never a clean absence `x` would report as such.
    with pytest.raises(MultiplexerError, match="could not list the windows"):
        launch._list_ctl_windows(_ListingMux([], ["@4"]), "ctl", ["window_id"])
    # A probe that cannot take its own listing raises through, same type.
    boom = MultiplexerError("server not reachable")
    with pytest.raises(MultiplexerError, match="server not reachable"):
        launch._list_ctl_windows(_ListingMux([], boom), "ctl", ["window_id"])


def test_list_ctl_windows_answers_a_proven_absence_and_rows_unprobed():
    # The probe's [] is a positive claim (listed empty, or proven gone): that is
    # an absence. And a non-empty listing is answered as-is — the probe runs
    # only when the listing came back empty.
    assert launch._list_ctl_windows(_ListingMux([], []), "ctl", ["window_id"]) == []
    boom = MultiplexerError("probe must not run")
    rows = [("@4", "run-RID", "")]
    assert launch._list_ctl_windows(_ListingMux(rows, boom), "ctl", ["window_id"]) == rows


def test_ctl_window_lookup_raises_on_a_failed_listing(monkeypatch, tmp_path: Path):
    # End to end over the tmux argv: the 3-field listing fails (rc 1, not a
    # proven-gone session), so the base answers [] — while the id listing shows
    # a window. The lookup must raise, not answer (None, 0), or `x` reports a
    # clean stop over a live window and attach reports an ordinary absence.
    def fake(argv, **kwargs):
        if argv[2] == "list-windows" and "#{window_name}" in argv[-1]:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="lost connection")
        out = "@4\n" if argv[2] == "list-windows" else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")
    with pytest.raises(MultiplexerError):
        launch.ctl_window_lookup(tmp_path, "RID")
    with pytest.raises(MultiplexerError):
        launch.kill_ctl_window(tmp_path, "RID")


def test_ctl_window_lookup_raises_when_the_backend_is_unavailable(monkeypatch, tmp_path: Path):
    # #750: an unavailable backend is not "no window". Availability can change
    # while the stop confirm modal is open, so the lookup re-reads it and
    # raises — `x` must not report a clean stop, attach must not report an
    # ordinary absence. Ablation: restore `return None, 0` and both pass
    # silently as (None, 0) / 0.
    monkeypatch.setattr(launch, "mux_available", lambda: False)
    with pytest.raises(MultiplexerError, match="unavailable"):
        launch.ctl_window_lookup(tmp_path, "RID")
    with pytest.raises(MultiplexerError, match="unavailable"):
        launch.kill_ctl_window(tmp_path, "RID")
    # ctl_window_reachable turns it into "could not confirm", which its
    # launchers warn on — never a confirmed window.
    assert launch.ctl_window_reachable(tmp_path, "RID", "@7") is False


def test_attach_plan_carries_on_past_an_unavailable_backend(monkeypatch):
    # The unavailable raise reaches attach_plan's on_fault like any lookup
    # fault: said, and the plan still resolves the agent session.
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(launch, "mux_available", lambda: False)
    monkeypatch.setattr(launch, "agent_session_exists", lambda s: True)
    monkeypatch.setattr(launch, "decision_pending", lambda rd: True)
    monkeypatch.setattr(launch, "select_agent_window", lambda p, r: None)
    faults: list[str] = []
    plan, unproven = launch.attach_plan(Path("/proj"), "RID", on_fault=faults.append)
    assert plan == (["tmux", "attach", "-t", "=bmad-loop-RID"], None)
    assert unproven == 0
    assert len(faults) == 1 and "unavailable" in faults[0]


def test_kill_ctl_window_raises_when_its_window_survives(monkeypatch, tmp_path: Path):
    # kill_window is best-effort: a transport failure is a silent no-op. So
    # the kill is confirmed against list_window_ids, and a window still listed
    # afterwards raises instead of letting `x` report a clean stop over it.
    tag = runs.project_tag(tmp_path)

    def fake(argv, **kwargs):
        out = ""
        if argv[2] == "list-windows":
            out = "@4\n" if argv[-1] == "#{window_id}" else f"@4\tresume-RID\t{tag}\n"
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")  # kill: no-op

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")
    with pytest.raises(MultiplexerError, match="survived the kill"):
        launch.kill_ctl_window(tmp_path, "RID")


def test_start_run_detached_reports_a_window_whose_tag_did_not_land(fake_run, tmp_path: Path):
    # #750: a fresh run mints the only window under its id, but the lookup
    # admits only tagged windows, so a tag write that did not land leaves `a`
    # and `x` blind to it. The launcher re-reads through the lookup and returns
    # None, the signal its caller warns on — as resume already did.
    fake_run.windows = "@7\trun-RID\t\n"  # listed untagged: the tag never landed
    assert launch.start_run_detached(tmp_path, "RID") is None
    assert launch.start_sweep_detached(tmp_path, "RID") is None
    # Positive control: the tag the launch stamps lands (FakeRun folds it in).
    fake_run.windows = "@7\trun-RID\n"
    assert launch.start_run_detached(tmp_path, "RID") == "@7"


def test_unproven_notice_agrees_with_its_count(tmp_path: Path):
    one = launch.unproven_ctl_window_notice(tmp_path, "RID", 1)
    many = launch.unproven_ctl_window_notice(tmp_path, "RID", 3)
    assert one.startswith("a window ") and " has no readable project tag" in one
    assert " it cannot be proven" in one and "close it by hand" in one
    assert many.startswith("3 windows ") and " have no readable project tag" in many
    assert "their tags" in many and "check them" in many
    assert " its " not in many and " it " not in many


def test_ctl_window_id_prefers_a_tagged_window_over_an_untagged_one(monkeypatch, tmp_path: Path):
    # The record is a tie-break among tagged rows, never a route to an untagged
    # one: naming the untagged row that sorts first must not steer `x` off this
    # project's correctly tagged window.
    _ctl_listing(monkeypatch, "@1\trun-RID\t\n@2\trun-RID\n", tmp_path)
    _write_record(tmp_path, "RID", "@1")
    assert launch.ctl_window_id(tmp_path, "RID") == "@2"


def test_ctl_window_id_none_when_no_window_carries_the_run_id(monkeypatch, tmp_path: Path):
    # A record can never resurrect a run whose windows are all gone.
    _ctl_listing(monkeypatch, "@1\trun-OTHER\n@3\tshell\n", tmp_path)
    _write_record(tmp_path, "RID", "@1")
    assert launch.ctl_window_id(tmp_path, "RID") is None


def test_ctl_window_id_unreadable_record_falls_back(monkeypatch, tmp_path: Path):
    # An unreadable hint is not an error — it just leaves the name scan.
    _ctl_listing(monkeypatch, "@1\trun-RID\n@2\tresume-RID\n", tmp_path)
    run_dir = runs.run_dir_for(tmp_path, "RID")
    (run_dir / launch._CTL_WINDOW_FILE).mkdir(parents=True)  # a dir, not a file
    assert launch.ctl_window_id(tmp_path, "RID") == "@1"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX FIFOs")
def test_read_record_does_not_block_on_a_fifo(tmp_path: Path):
    # A session can replace its own workspace-writable record with a FIFO, and
    # opening one for reading blocks until somebody writes. action_attach reads
    # this on Textual's event loop, so that freezes the dashboard on a keypress.
    # O_NONBLOCK returns immediately; the S_ISREG check on the opened descriptor
    # then rejects it. Under an alarm because a regression here HANGS the suite —
    # and with a handler that RAISES, so the ablation fails this test rather than
    # letting the default SIGALRM disposition kill the whole pytest process.
    run_dir = runs.run_dir_for(tmp_path, "RID")
    run_dir.mkdir(parents=True)
    os.mkfifo(run_dir / launch._CTL_WINDOW_FILE)

    # NOT TimeoutError: that is a subclass of OSError, so _read_ctl_window's own
    # `except OSError` swallows it and the ablated code still returns None — the
    # first version of this test passed against the bug, five seconds slower.
    class Blocked(Exception):
        pass

    def _blocked(_signum, _frame):
        raise Blocked("_read_ctl_window blocked on a FIFO")

    previous = signal.signal(signal.SIGALRM, _blocked)
    signal.setitimer(signal.ITIMER_REAL, 5)
    try:
        assert launch._read_ctl_window(tmp_path, "RID") is None
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX FIFOs")
def test_read_record_rejects_a_fifo_that_already_has_data(tmp_path: Path):
    # The case only the S_ISREG check catches, and the reason it is not redundant
    # with the other two guards: a writer holding the FIFO open with bytes queued
    # means the open does not block (so O_NONBLOCK is not what refuses it) and
    # the path is not a link (so O_NOFOLLOW is not either). Without the check the
    # queued bytes are simply read, letting a session forge the record through a
    # pipe it controls rather than a file. Ablate S_ISREG and this returns "@2".
    run_dir = runs.run_dir_for(tmp_path, "RID")
    run_dir.mkdir(parents=True)
    fifo = run_dir / launch._CTL_WINDOW_FILE
    os.mkfifo(fifo)

    writer = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)  # RDWR: no peer needed
    try:
        os.write(writer, b"@2")
        assert launch._read_ctl_window(tmp_path, "RID") is None
    finally:
        os.close(writer)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX device nodes")
def test_read_record_rejects_a_non_regular_file(tmp_path: Path):
    # O_NOFOLLOW, against the worst target a link can name. An endless source
    # is what bites hardest — reading one raises MemoryError, not an OSError, so
    # it would escape this function's "never raises" promise out through
    # action_attach, which has no handler at all — but the open refuses the link
    # before any of that, so this pins the refusal rather than the cap.
    #
    # NOT the S_ISREG check, despite reaching a device: O_NOFOLLOW fails the
    # open first, so the descriptor never exists to fstat. Ablating S_ISREG
    # leaves this test green (verified) — the queued-FIFO case above is the one
    # that pins it, because there the open succeeds.
    run_dir = runs.run_dir_for(tmp_path, "RID")
    run_dir.mkdir(parents=True)
    (run_dir / launch._CTL_WINDOW_FILE).symlink_to("/dev/zero")

    assert launch._read_ctl_window(tmp_path, "RID") is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_read_record_does_not_follow_a_symlink(tmp_path: Path):
    # O_NOFOLLOW: the name is read, not wherever it points. The target here is a
    # perfectly ordinary file holding a perfectly plausible window id, so every
    # other guard passes it — only the no-follow refuses. Symmetry with the
    # write side, which replaces the name rather than the link's target.
    run_dir = runs.run_dir_for(tmp_path, "RID")
    run_dir.mkdir(parents=True)
    elsewhere = tmp_path / "somewhere-else"
    elsewhere.write_text("@99", encoding="utf-8")
    (run_dir / launch._CTL_WINDOW_FILE).symlink_to(elsewhere)

    assert launch._read_ctl_window(tmp_path, "RID") is None


def test_read_record_is_bounded(tmp_path: Path):
    # The cap stands on its own, without the flags: a plain regular file can be
    # arbitrarily large, and a hint is at most a window id either way.
    run_dir = runs.run_dir_for(tmp_path, "RID")
    run_dir.mkdir(parents=True)
    (run_dir / launch._CTL_WINDOW_FILE).write_text("@" + "9" * 5_000_000, encoding="utf-8")

    recorded = launch._read_ctl_window(tmp_path, "RID")
    assert recorded is not None and len(recorded) <= launch._MAX_RECORD_BYTES


def test_ctl_window_id_invalid_utf8_record_falls_back(monkeypatch, tmp_path: Path):
    _ctl_listing(monkeypatch, "@1\trun-RID\n@2\tresume-RID\n", tmp_path)
    record = _write_record(tmp_path, "RID", "@2")
    record.write_bytes(b"\xff")
    assert launch.ctl_window_id(tmp_path, "RID") == "@1"


def test_ctl_window_id_skips_empty_id_rows(monkeypatch, tmp_path: Path):
    # An empty id must never be returned as a target — an empty `-t` resolves
    # against the current window. psmux's qualifier passes a falsy id through.
    _ctl_listing(monkeypatch, "\tsweep-RID\n@7\tsweep-RID\n", tmp_path)
    assert launch.ctl_window_id(tmp_path, "RID") == "@7"


def test_kill_ctl_window_kills_by_resolved_id_not_a_name_token(monkeypatch, tmp_path: Path):
    # The kill replays the id this listing resolved, never a `=session:name`
    # token the backend would resolve again. With no record the scan picks the
    # first match (`@7`); what the id buys is that a rename or a new window
    # between two verbs cannot re-point the second.
    calls = _ctl_listing(monkeypatch, "@2\trun-x\n@7\tsweep-RID\n@9\tsweep-RID\n", tmp_path)
    launch.kill_ctl_window(tmp_path, "RID")
    assert ["tmux", "-u", "kill-window", "-t", "@7"] in calls


def test_attach_plan_selects_and_returns_the_recorded_window(monkeypatch, tmp_path: Path):
    # #482's first two consequences: the window the attach lands on, and the one
    # its return_window stamps @bmad_return_pane on, are the same live window.
    calls = _ctl_listing(monkeypatch, "@1\trun-RID\n@2\tresume-RID\n", tmp_path)
    _write_record(tmp_path, "RID", "@2")
    monkeypatch.setattr(launch, "session_exists", lambda s: False)
    monkeypatch.setattr(launch, "decision_pending", lambda rd: False)
    plan, unproven = launch.attach_plan(tmp_path, "RID")
    assert plan is not None and unproven == 0
    _argv, return_window = plan
    assert return_window == "@2"
    assert ["tmux", "-u", "select-window", "-t", "@2"] in calls


def test_kill_ctl_window_follows_the_record(monkeypatch, tmp_path: Path):
    # #482's third consequence: `x` must not close the parked window and leave
    # the live one running.
    calls = _ctl_listing(monkeypatch, "@1\trun-RID\n@2\tresume-RID\n", tmp_path)
    _write_record(tmp_path, "RID", "@2")
    launch.kill_ctl_window(tmp_path, "RID")
    assert ["tmux", "-u", "kill-window", "-t", "@2"] in calls


def test_ctl_window_id_no_session_or_tmux(monkeypatch, tmp_path: Path):
    def fake(argv, **kwargs):
        # A wording _SESSION_GONE_STDERR recognises: an empty listing is only
        # trusted as "no window" when the confirming probe proves the session gone.
        return subprocess.CompletedProcess(
            argv, 1, stdout="", stderr="can't find session: bmad-loop-ctl"
        )

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert launch.ctl_window_id(tmp_path, "RID") is None
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: None)
    assert launch.ctl_window_id(tmp_path, "RID") is None  # no subprocess call attempted


def test_set_return_pane_argv(fake_run):
    launch.set_return_pane("=bmad-loop-ctl:sweep-RID", "%9")
    assert fake_run.calls == [
        [
            "tmux",
            "-u",
            "set-option",
            "-w",
            "-t",
            "=bmad-loop-ctl:sweep-RID",
            "@bmad_return_pane",
            "%9",
        ]
    ]


def test_current_return_target_bare_pane_on_tmux(monkeypatch):
    # The launch helper delegates to the backend; on tmux the seam default
    # answers the bare pane id — globally unique under the one-server model,
    # and the only form tmux's switch-client actually resolves (its window
    # resolver rejects a pane id in the `session:%N` slot). The qualified
    # composition is a psmux override, pinned in test_psmux_backend.
    def fake(argv, **kwargs):
        assert argv[-1] == "#{pane_id}"  # exactly one probe, no session probe
        return subprocess.CompletedProcess(argv, 0, stdout="%9\n", stderr="")

    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,123,0")  # inside tmux
    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    assert launch.current_return_target() == "%9"


def test_current_return_target_none_outside_tmux(monkeypatch):
    # Outside tmux the TMUX guard answers None WITHOUT shelling out: against a
    # live server, display-message would answer for some OTHER client's session
    # and misreport a plain shell as being inside tmux.
    def boom(*_a, **_k):
        raise AssertionError("outside tmux, current_* must not shell out")

    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(tmux_base.subprocess, "run", boom)
    assert launch.current_return_target() is None
    assert launch.current_session() is None


def test_current_return_target_none_on_transport_failure(monkeypatch):
    def fake(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no server")

    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,123,0")
    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    assert launch.current_return_target() is None


def test_current_return_target_none_on_empty_pane(monkeypatch):
    # rc-0 empty stdout from the pane probe must answer None, not "" — the
    # seam default's `or None` guard, which callers map to RETURN_DETACH.
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,123,0")
    monkeypatch.setattr(
        tmux_base.subprocess,
        "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, stdout="\n", stderr=""),
    )
    assert launch.current_return_target() is None


def test_start_detached_uses_the_fixed_ctl_name_on_a_namespacing_transport(
    tmp_path: Path, monkeypatch
):
    """On a namespacing transport the launcher creates and parks into the fixed
    `bmad-loop-ctl`, in the project's own registry: psmux keys its
    one-server-per-name guard on the data root too (psmux/psmux#599), so every
    project's registry can hold one, and the per-registry digest earlier
    releases minted is retired (#733). The tmux half — byte-identical argv —
    is pinned by test_start_run_detached_argv.

    Ablate (restore a per-registry name in `runs.ctl_session_for`) and this
    fails."""

    class _NamespacedStub:
        def __init__(self):
            self.created = []
            self.parked = []

        def has_registry_namespace(self):
            return True

        def registry_root(self):
            return os.environ.get(runs.PSMUX_DATA_DIR)  # as the primary psmux instance answers

        def has_session(self, name):
            return False

        def new_session(self, name, cwd, cols=None, lines=None):
            self.created.append(name)

        def new_parked_window(self, session, name, cwd, argv, return_opt):
            self.parked.append((session, name))
            return "@7"

        def set_window_option(self, window, option, value):
            pass

    stub = _NamespacedStub()
    monkeypatch.setattr(launch, "get_multiplexer", lambda: stub)
    monkeypatch.setattr(launch, "mux_usable", lambda _m: True)

    assert launch.start_detached(tmp_path, ["run"], "RID", "run") == "@7"
    assert stub.created == [runs.CTL_SESSION]
    assert stub.parked == [(runs.CTL_SESSION, "run-RID")]


@pytest.mark.parametrize(
    "drive",
    [
        lambda p: launch.resume_detached(p, "ctl"),
        lambda p: launch.start_resolve_detached(p, "ctl-0123456789abcdef"),
        lambda p: launch.start_detached(p, ["resume"], "CTL", "resume"),
    ],
)
def test_start_detached_refuses_a_control_alias_run(tmp_path: Path, drive):
    """The convergence gate: every drive path — resume, resolve, and any
    future button — mints its window and overwrites the ctl-window record
    through `start_detached`, so the control-alias refusal lives there, not
    per button (gating buttons kept finding the ungated fourth: resolve).
    First, ahead of every mux probe, so no window is minted, no record
    overwritten, and no child is launched only to bounce off the CLI gate.

    Ablate the gate in `start_detached` and all three fail (with no mux
    stubbed, the next probe raises a different LaunchError text)."""
    with pytest.raises(launch.LaunchError, match="control session's own"):
        drive(tmp_path)


def test_start_detached_returns_window_id(fake_run, tmp_path: Path):
    assert launch.start_resolve_detached(tmp_path, "RID") == "@7"


@pytest.mark.parametrize(
    ("kwargs", "extra"),
    [
        ({}, []),
        ({"reverify": True}, ["--reverify"]),
        ({"reverify": True, "story": "2-1-b"}, ["--reverify", "--story", "2-1-b"]),
    ],
    ids=["plain", "reverify", "reverify-story"],
)
def test_start_resolve_detached_argv_tail(monkeypatch, tmp_path: Path, kwargs, extra):
    """DW-524: `--reverify` / `--story <key>` ride after the run id; the window
    kind stays `resolve` and the plain call keeps its two-positional shape."""
    seen: list[tuple[list[str], str, str]] = []

    def fake_start_detached(project, argv_tail, run_id, kind):
        seen.append((list(argv_tail), run_id, kind))
        return "@7"

    monkeypatch.setattr(launch, "start_detached", fake_start_detached)
    assert launch.start_resolve_detached(tmp_path, "RID", **kwargs) == "@7"
    assert seen == [(["resolve", "--project", str(tmp_path), "RID", *extra], "RID", "resolve")]


def _make_run(project: Path, run_id: str = "RID") -> Path:
    """A run dir runs.is_run accepts — the state a resume/resolve launches over."""
    run_dir = runs.run_dir_for(project, run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "state.json").write_text("{}", encoding="utf-8")
    return run_dir


def _in_ctl_window(monkeypatch, win_id: str | None) -> None:
    """Run this process as the child of a launch, inside control window `win_id`
    (None: a control window that cannot name itself)."""
    monkeypatch.setattr(launch, "in_ctl_session", lambda: True)
    monkeypatch.setattr(type(get_multiplexer()), "current_window_id", lambda self: win_id)


def test_a_launch_leaves_the_record_to_its_child(fake_run, tmp_path: Path):
    # #920: the launcher cannot know whether its child will drive or refuse as
    # "still live", so it must not record the window it minted. A refused child
    # never claims, so the record keeps naming the window whose engine drives.
    # Ablation: restore the launcher's record write and this reads "@7".
    _make_run(tmp_path)
    record = _write_record(tmp_path, "RID", "@3")  # the driving resume's window
    assert launch.resume_detached(tmp_path, "RID") == "@7"
    assert record.read_text(encoding="utf-8") == "@3"


def test_an_uncaptured_window_id_leaves_the_record_alone(monkeypatch, tmp_path: Path):
    # A new-window that exits 0 but answers no id created no window: the launch
    # fails loud, and the record, which may name a live owner, stays in place.
    _make_run(tmp_path)
    record = _write_record(tmp_path, "RID", "@3")

    def fake(argv, **kwargs):
        # rc 0 throughout, incl. has-session: the ctl session exists, and
        # new-window succeeds but answers no id on stdout.
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")
    with pytest.raises(launch.LaunchError, match="new-window failed: .*printed no window id"):
        launch.start_resolve_detached(tmp_path, "RID")
    assert record.read_text(encoding="utf-8") == "@3"


def test_claim_records_the_window_the_child_runs_in(fake_run, tmp_path: Path, monkeypatch):
    # The accepting child publishes its own window, over whatever an earlier
    # launch left. Ablation: make claim_ctl_window return early and the
    # record keeps "@2".
    _make_run(tmp_path)
    record = _write_record(tmp_path, "RID", "@2")
    _in_ctl_window(monkeypatch, "@7")
    assert launch.claim_ctl_window(tmp_path, "RID") is None
    assert record.read_text(encoding="utf-8") == "@7"


def test_claim_outside_a_control_session_leaves_the_record(tmp_path: Path, monkeypatch):
    # A resume typed in the operator's own shell owns no control window, so it
    # neither records nor drops one.
    _make_run(tmp_path)
    record = _write_record(tmp_path, "RID", "@2")
    monkeypatch.setattr(launch, "in_ctl_session", lambda: False)
    assert launch.claim_ctl_window(tmp_path, "RID") is None
    assert record.read_text(encoding="utf-8") == "@2"


def test_a_chain_claim_renames_the_window_then_records_it(fake_run, tmp_path: Path, monkeypatch):
    # A chain's next run B starts in the window run A was launched in. The
    # window is renamed to the `run-B` start_detached would have minted, and
    # only then recorded and re-proved by name. Ablation (performed): skip the
    # rename and no rename-window is sent, so the first assertion FAILS.
    _make_run(tmp_path, "A")
    _write_record(tmp_path, "A", "@7")
    _make_run(tmp_path, "B")
    fake_run.windows = "@7\trun-B\n"  # the listing after the rename
    _in_ctl_window(monkeypatch, "@7")
    real_record = launch._record_ctl_window

    def record(project: Path, run_id: str, win_id: str) -> None:
        assert fake_run.by_verb("rename-window"), "recorded before the rename"
        real_record(project, run_id, win_id)

    monkeypatch.setattr(launch, "_record_ctl_window", record)
    assert launch.claim_renamed_ctl_window(tmp_path, "B") is None
    assert fake_run.by_verb("rename-window") == [
        ["tmux", "-u", "rename-window", "-t", "@7", "run-B"]
    ]
    assert launch.recorded_ctl_window(tmp_path, "B") == "@7"


def test_a_chain_claim_whose_rename_fails_records_nothing(fake_run, tmp_path: Path, monkeypatch):
    # The window keeps run A's name, so a record for B would name a window the
    # lookup cannot reach as B's: B gets none, A keeps its own, and the
    # operator hears. Ablation (performed): claim after a failed rename and B's
    # record is written.
    _make_run(tmp_path, "A")
    a_record = _write_record(tmp_path, "A", "@7")
    _make_run(tmp_path, "B")
    _in_ctl_window(monkeypatch, "@7")

    def run(argv, **kwargs):
        if argv[2] == "rename-window":
            fake_run.calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no server\n")
        return fake_run(argv, **kwargs)

    monkeypatch.setattr(tmux_base.subprocess, "run", run)
    warning = launch.claim_renamed_ctl_window(tmp_path, "B") or ""
    assert "could not be renamed for run B" in warning
    assert "no server" in warning
    assert launch.recorded_ctl_window(tmp_path, "B") is None
    assert not (runs.run_dir_for(tmp_path, "B") / launch._CTL_WINDOW_FILE).exists()
    assert a_record.read_text(encoding="utf-8") == "@7"


def test_a_chain_claim_outside_a_control_session_touches_nothing(
    fake_run, tmp_path: Path, monkeypatch
):
    # A chain driven from the operator's own shell has no window to rename,
    # even when the multiplexer would name the window it runs in. Ablation
    # (performed): drop the in_ctl_session gate and @7 is renamed.
    _make_run(tmp_path, "B")
    monkeypatch.setattr(launch, "in_ctl_session", lambda: False)
    monkeypatch.setattr(type(get_multiplexer()), "current_window_id", lambda self: "@7")
    assert launch.claim_renamed_ctl_window(tmp_path, "B") is None
    assert fake_run.calls == []
    assert launch.recorded_ctl_window(tmp_path, "B") is None


def test_a_launched_claim_whose_session_probe_went_unanswered_drops_the_record(
    tmp_path: Path, monkeypatch
):
    # #925: current_session() answers None when the display-message probe fails
    # inside the multiplexer too, so a launched child reads as an operator's
    # shell. Its launch marker says otherwise: the previous launch's record
    # names a window this run no longer drives from, so it goes, and the
    # operator hears. Ablation: drop the `launched` arm and the claim answers
    # None with the record kept.
    _make_run(tmp_path)
    record = _write_record(tmp_path, "RID", "@2")
    monkeypatch.setattr(launch, "in_ctl_session", lambda: False)
    assert "could not be recorded" in (
        launch.claim_ctl_window(tmp_path, "RID", launched=True) or ""
    )
    assert not record.exists()


def test_a_launched_claim_whose_probe_raised_drops_the_record(tmp_path: Path, monkeypatch):
    # A probe that raises (an unregistered backend `_configure_mux` tolerated)
    # went unanswered as surely as one answering None; unlaunched, the raise
    # still propagates. Ablation: drop the `except` and the launched claim raises.
    _make_run(tmp_path)
    record = _write_record(tmp_path, "RID", "@2")

    def raises():
        raise MultiplexerError("no such backend")

    monkeypatch.setattr(launch, "in_ctl_session", raises)
    with pytest.raises(MultiplexerError):
        launch.claim_ctl_window(tmp_path, "RID")
    assert record.exists()
    assert "could not be recorded" in (
        launch.claim_ctl_window(tmp_path, "RID", launched=True) or ""
    )
    assert not record.exists()


def test_claim_without_a_window_id_drops_the_record_and_says_so(
    fake_run, tmp_path: Path, monkeypatch
):
    # In a control window that cannot name itself: the previous record names a
    # window this run no longer drives from, so it goes, and the operator hears.
    _make_run(tmp_path)
    record = _write_record(tmp_path, "RID", "@2")
    _in_ctl_window(monkeypatch, None)
    assert "could not be recorded" in (launch.claim_ctl_window(tmp_path, "RID") or "")
    assert not record.exists()


def test_claim_reports_a_record_that_did_not_land(fake_run, tmp_path: Path, monkeypatch):
    # The write is best-effort and swallows its fault, so the claim re-reads
    # the record and says when it does not name its own window.
    _make_run(tmp_path)
    _in_ctl_window(monkeypatch, "@7")
    _fail_the_record(monkeypatch, OSError("read-only file system"))
    assert "could not be recorded" in (launch.claim_ctl_window(tmp_path, "RID") or "")


def test_a_claim_from_a_window_named_for_another_run_says_so(fake_run, tmp_path: Path, monkeypatch):
    # #937: a finished run's reverify resumes a new replay run inside the
    # `resolve-<finished>` window, which the lookup never answers for the replay
    # run. The record lands, but the claim reports the window unreachable
    # rather than success. Ablation: return None once the record lands and the
    # claim answers None.
    _make_run(tmp_path, "REPLAY")
    fake_run.windows = "@7\tresume-FINISHED\n"
    _in_ctl_window(monkeypatch, "@7")
    warning = launch.claim_ctl_window(tmp_path, "REPLAY", launched=True) or ""
    assert "not named for run REPLAY" in warning
    assert launch.recorded_ctl_window(tmp_path, "REPLAY") == "@7"


def test_a_claim_whose_window_listing_failed_cannot_confirm_it(
    fake_run, tmp_path: Path, monkeypatch
):
    # The name check is a listing: one that cannot be read is no confirmation.
    # Ablation: treat a listing fault as a pass and this answers None.
    _make_run(tmp_path)
    _in_ctl_window(monkeypatch, "@7")

    def fails(*_a, **_k):
        raise MultiplexerError("server gone")

    monkeypatch.setattr(launch, "_list_ctl_windows", fails)
    assert "could not confirm" in (launch.claim_ctl_window(tmp_path, "RID") or "")


@pytest.mark.parametrize(
    ("before", "now", "after"),
    [
        ("@2", "@7", "@2"),  # the predecessor is the run's window again
        (None, "@7", None),  # no predecessor: the record goes, as before the claim
        ("@2", "@9", "@9"),  # a claim accepted since keeps its own
    ],
)
def test_restore_hands_the_record_back_only_from_the_claimed_window(
    tmp_path: Path, before: str | None, now: str, after: str | None
):
    # #937: an interactive resolve claimed @7 and its session could not start.
    # Ablation: drop the still-names-@7 check and the third row reads @2; drop
    # the forget arm and the second reads @7.
    _make_run(tmp_path)
    _write_record(tmp_path, "RID", now)
    assert launch.restore_ctl_window(tmp_path, "RID", before, "@7") is None
    assert launch.recorded_ctl_window(tmp_path, "RID") == after


def test_a_restore_whose_write_failed_says_so(tmp_path: Path, monkeypatch):
    # Both record writers swallow their faults, so the restore re-reads the
    # record and reports when it does not name the predecessor. Ablation:
    # answer None after the write and this reads None.
    _make_run(tmp_path)
    _write_record(tmp_path, "RID", "@7")
    _fail_the_record(monkeypatch, OSError("sharing violation"))
    assert "could not be handed back" in (
        launch.restore_ctl_window(tmp_path, "RID", "@2", "@7") or ""
    )


def test_a_restore_that_could_not_drop_an_unreadable_record_says_so(tmp_path: Path, monkeypatch):
    # No predecessor, so the record must go. A delete that did not happen
    # beside a record that cannot be read back must not read as gone.
    # Ablation: compare the read-back with None and this answers None.
    _make_run(tmp_path)
    _write_record(tmp_path, "RID", "@7")
    reads = iter(["@7", None])
    monkeypatch.setattr(launch, "_read_ctl_window", lambda *_a: next(reads))
    monkeypatch.setattr(launch, "_forget_ctl_window", lambda *_a: None)
    assert "could not be handed back" in (
        launch.restore_ctl_window(tmp_path, "RID", None, "@7") or ""
    )


@pytest.mark.parametrize("second_minted", ["before", "after"])
def test_a_refused_resume_leaves_the_record_with_the_driving_window(
    fake_run, tmp_path: Path, monkeypatch, second_minted: str
):
    """#920's two concurrent orders: two resumes of one run each mint a window,
    the first one's child accepts and drives, the second one's child refuses as
    "still live". Whether the second window is minted before or after the first
    child accepted, the record names the driving window, and `a`/`x` resolve
    to it.

    The children run the real `cli._resume_paused_run` up to its engine build,
    so acceptance, refusal and the claim keep their real order under the state
    lock. Ablation: restore the launcher's record write and "after" reads @4;
    drop the claim from `_resume_paused_run` and both read @2."""
    from bmad_loop import cli

    class Drove(Exception):
        pass

    tag = runs.project_tag(tmp_path)
    fake_run.windows = f"@2\trun-RID\t{tag}\n@3\tresume-RID\t{tag}\n@4\tresume-RID\t{tag}\n"
    minted = iter(["@3", "@4"])

    def mint(argv, **kwargs):
        res = fake_run(argv, **kwargs)
        if argv[2] == "new-window":
            res.stdout = next(minted) + "\n"
        return res

    monkeypatch.setattr(tmux_base.subprocess, "run", mint)
    run_dir = _make_run(tmp_path)
    _write_record(tmp_path, "RID", "@2")  # the parked run window's
    engine = {"live": False}

    def prepare(_project, _run_dir, *, accept_baseline=False):
        engine["live"] = True  # the pid this child publishes under the lock
        # the resumed state: the sweep factory reads its parent initiative
        state = RunState(run_id="RID", project=str(tmp_path), started_at="now")
        pause = PauseSnapshot(*(None,) * 5, False, False, None)
        return (None, state, *(None,) * 6, pause, None)

    def compose(**_kwargs):
        raise Drove

    monkeypatch.setattr(
        cli.runs, "engine_liveness", lambda _rd: "alive" if engine["live"] else "dead"
    )
    monkeypatch.setattr(cli, "_prepare_resume_locked", prepare)
    monkeypatch.setattr(cli.runsetup, "compose_resume", compose)

    first = launch.resume_detached(tmp_path, "RID")
    second = launch.resume_detached(tmp_path, "RID") if second_minted == "before" else None
    _in_ctl_window(monkeypatch, first)
    with pytest.raises(Drove):
        cli._resume_paused_run(tmp_path, run_dir)  # accepts, claims, drives
    if second_minted == "after":
        second = launch.resume_detached(tmp_path, "RID")
    _in_ctl_window(monkeypatch, second)
    assert cli._resume_paused_run(tmp_path, run_dir) == 1  # refused: still live

    assert (first, second) == ("@3", "@4")
    assert launch.ctl_window_id(tmp_path, "RID") == "@3"


def test_record_conjures_no_run_dir(tmp_path: Path):
    # The record must never conjure a directory that runs.is_run would then
    # report as not a run. The explicit skip keeps this expected case out of
    # the OSError swallow; this test pins the outcome.
    launch._record_ctl_window(tmp_path, "RID", "@7")
    assert not runs.run_dir_for(tmp_path, "RID").exists()


def test_no_record_into_a_dir_that_is_not_a_run(tmp_path: Path):
    # The case the is_run guard actually gates (the missing-dir sibling above is
    # also covered by the OSError swallow — deleting the guard leaves it green):
    # a run-dir-shaped directory without state.json (pruned, partial). Here the
    # write would *succeed*, so only the guard keeps the sidecar out.
    run_dir = runs.run_dir_for(tmp_path, "RID")
    run_dir.mkdir(parents=True)
    launch._record_ctl_window(tmp_path, "RID", "@7")
    assert not (run_dir / launch._CTL_WINDOW_FILE).exists()


def test_record_survives_an_unwritable_record(tmp_path: Path, monkeypatch):
    # The window is already running by the time the record is written, so a
    # failed write degrades to the name scan rather than failing the run.
    from bmad_loop import platform_util

    run_dir = _make_run(tmp_path)
    (run_dir / launch._CTL_WINDOW_FILE).mkdir()  # a dir, not a file
    # On win32 the replace-over-a-directory denial looks like the transient
    # sharing violation atomic_replace retries; skip the ~5s backoff.
    monkeypatch.setattr(platform_util, "_REPLACE_ATTEMPTS", 1)
    launch._record_ctl_window(tmp_path, "RID", "@7")  # must not raise


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_symlinked_run_dir_is_refused(tmp_path: Path):
    # follow_symlinks=False refuses a link at the FINAL component only. Swap an
    # ancestor — the run dir itself — for a link to an external directory that
    # holds a state.json, and runs.is_run follows it, then mkstemp/os.replace
    # land the record inside the linked-to directory. Narrower than the
    # final-component escape (the name written is always `ctl-window`) but the
    # same shape, so the path has to be confined before the write.
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "state.json").write_text("{}", encoding="utf-8")  # looks like a run
    run_dir = runs.run_dir_for(tmp_path, "RID")
    run_dir.parent.mkdir(parents=True)
    run_dir.symlink_to(outside)

    launch._record_ctl_window(tmp_path, "RID", "@7")
    assert not (outside / launch._CTL_WINDOW_FILE).exists()  # nothing escaped


@pytest.mark.skipif(not launch.DIR_FD_ANCHORED_WRITES, reason="dir-fd anchoring is POSIX-only")
def test_record_write_is_anchored_against_an_ancestor_swap(tmp_path, monkeypatch):
    """The race a path check cannot close: the session re-plants the run dir as
    a link *after* confinement is established. A preflight check answers about a
    path and is stale the moment it returns, so the write follows the new link;
    the descriptor `open_dir_confined` hands back is bound to the directory it
    actually walked, so the swap renames something the write no longer consults.

    The swap is forced rather than raced with threads: hooking the helper is the
    exact interleaving an attacker who wins the window achieves, and it is
    deterministic. The positive control is the second assertion — the record
    must actually LAND (in the real, now-renamed-aside directory), so this
    cannot pass by the write simply having failed."""
    run_dir = _make_run(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    real_open = launch.open_dir_confined

    def swap_after_the_walk(project: Path, target: Path):
        fd = real_open(project, target)
        # attacker wins: the name now points outside, the fd still points home
        target.rename(tmp_path / "moved-aside")
        target.symlink_to(outside)
        return fd

    monkeypatch.setattr(launch, "open_dir_confined", swap_after_the_walk)
    launch._record_ctl_window(tmp_path, "RID", "@7")

    assert not (outside / launch._CTL_WINDOW_FILE).exists()  # nothing escaped
    landed = tmp_path / "moved-aside" / launch._CTL_WINDOW_FILE
    assert landed.read_text(encoding="utf-8") == "@7"  # and the write did happen
    assert run_dir.is_symlink()  # the swap really was in place for the write


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_record_falls_back_to_the_confinement_check_without_dir_fd(tmp_path, monkeypatch):
    # win32 has no *at() family to anchor against, so it keeps check-then-write.
    # Exercised here from POSIX so the fallback is not left to the Windows legs
    # alone: it still has to refuse an ancestor link, just with the weaker
    # (racy, and documented as such) guarantee.
    monkeypatch.setattr(launch, "DIR_FD_ANCHORED_WRITES", False)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "state.json").write_text("{}", encoding="utf-8")
    run_dir = runs.run_dir_for(tmp_path, "RID")
    run_dir.parent.mkdir(parents=True)
    run_dir.symlink_to(outside)

    launch._record_ctl_window(tmp_path, "RID", "@7")
    assert not (outside / launch._CTL_WINDOW_FILE).exists()

    # Positive control: with a regular run dir the same fallback branch really
    # does write, so the refusal is a refusal rather than a write that never got
    # as far as trying.
    run_dir.unlink()
    _make_run(tmp_path)
    launch._record_ctl_window(tmp_path, "RID", "@7")
    assert (run_dir / launch._CTL_WINDOW_FILE).read_text(encoding="utf-8") == "@7"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_forget_refuses_a_linked_run_dir(tmp_path: Path):
    """The forget path is a *delete*, so it needs no race to be redirected.

    `unlink` leaves a link at the final component alone, but the ancestors
    resolve normally: a run dir standing as a link to an external directory
    makes `run_dir / ctl-window` name a file over there, and dropping the hint
    drops that instead. Unlike the write's escape there is no window to win —
    the link can be planted whenever and simply waits for the next claim that
    fails to name its window.

    What this pins is the *refusal*: the standing link is caught by the
    confinement walk (`open_dir_confined` answers None), so deleting the whole
    guard is what reddens it. The residual race — a swap landing after that walk
    — is not covered here at all; `test_forget_is_anchored_against_an_ancestor_swap`
    is the one that pins the anchoring."""
    project = tmp_path / "proj"
    project.mkdir()
    outside = tmp_path / "other-project"
    outside.mkdir()
    victim = outside / launch._CTL_WINDOW_FILE
    victim.write_text("@99", encoding="utf-8")  # another project's live record

    run_dir = runs.run_dir_for(project, "RID")
    run_dir.parent.mkdir(parents=True)
    run_dir.symlink_to(outside)

    launch._forget_ctl_window(project, "RID")
    assert victim.read_text(encoding="utf-8") == "@99"  # the neighbour survived

    # Positive control: with the link gone the removal still happens, so this
    # cannot pass by _forget_ctl_window having quietly become a no-op.
    run_dir.unlink()
    run_dir.mkdir()
    (run_dir / launch._CTL_WINDOW_FILE).write_text("@2", encoding="utf-8")
    launch._forget_ctl_window(project, "RID")
    assert not (run_dir / launch._CTL_WINDOW_FILE).exists()


@pytest.mark.skipif(not launch.DIR_FD_ANCHORED_WRITES, reason="dir-fd anchoring is POSIX-only")
def test_forget_is_anchored_against_an_ancestor_swap(tmp_path: Path, monkeypatch):
    """The window the confinement walk above cannot close: the session re-plants
    the run dir as a link *after* the walk and before the removal. A path-based
    unlink resolves the new link and drops the neighbour's record; the unlink
    relative to the walked descriptor names no path, so the swap renames
    something it no longer consults.

    Forced by hooking the helper rather than raced with threads — the same
    deterministic interleaving as the write's anchoring test."""
    project = tmp_path / "proj"
    project.mkdir()
    outside = tmp_path / "other-project"
    outside.mkdir()
    victim = outside / launch._CTL_WINDOW_FILE
    victim.write_text("@99", encoding="utf-8")  # another project's live record

    run_dir = runs.run_dir_for(project, "RID")
    run_dir.parent.mkdir(parents=True)
    run_dir.mkdir()
    (run_dir / launch._CTL_WINDOW_FILE).write_text("@2", encoding="utf-8")
    real_open = launch.open_dir_confined

    def swap_after_the_walk(proj: Path, target: Path):
        fd = real_open(proj, target)
        # attacker wins: the name now points next door, the fd still points home
        target.rename(tmp_path / "moved-aside")
        target.symlink_to(outside)
        return fd

    monkeypatch.setattr(launch, "open_dir_confined", swap_after_the_walk)
    launch._forget_ctl_window(project, "RID")

    assert victim.read_text(encoding="utf-8") == "@99"  # the neighbour survived
    # Positive control: the real record was still dropped, through the
    # descriptor — so this cannot pass by the removal simply not happening.
    assert not (tmp_path / "moved-aside" / launch._CTL_WINDOW_FILE).exists()
    assert run_dir.is_symlink()  # the swap really was in place for the unlink


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_forget_falls_back_to_the_confinement_check_without_dir_fd(tmp_path: Path, monkeypatch):
    # The win32 branch of the same refusal, exercised from POSIX rather than
    # left to the Windows legs: no *at() family there, so it check-then-deletes.
    monkeypatch.setattr(launch, "DIR_FD_ANCHORED_WRITES", False)
    project = tmp_path / "proj"
    project.mkdir()
    outside = tmp_path / "other-project"
    outside.mkdir()
    victim = outside / launch._CTL_WINDOW_FILE
    victim.write_text("@99", encoding="utf-8")

    run_dir = runs.run_dir_for(project, "RID")
    run_dir.parent.mkdir(parents=True)
    run_dir.symlink_to(outside)

    launch._forget_ctl_window(project, "RID")
    assert victim.read_text(encoding="utf-8") == "@99"

    # Positive control: the same branch still removes a record it can vouch for,
    # so the refusal above is not this branch having quietly become a no-op.
    run_dir.unlink()
    run_dir.mkdir()
    (run_dir / launch._CTL_WINDOW_FILE).write_text("@2", encoding="utf-8")
    launch._forget_ctl_window(project, "RID")
    assert not (run_dir / launch._CTL_WINDOW_FILE).exists()


@pytest.mark.skipif(sys.platform == "win32", reason="tab/newline are legal POSIX name bytes")
@pytest.mark.parametrize(
    "odd_name",
    ["my\tproj", "my\nproj", "my\rproj", "my\vproj", "my\x85proj", "my\u2028proj"],
    ids=["tab", "LF", "CR", "VT", "NEL", "LS"],
)
def test_a_delimiter_in_the_project_path_does_not_hide_its_own_window(
    monkeypatch, tmp_path: Path, odd_name: str
):
    """The project tag rides the same tab-delimited, line-per-window listing it
    is compared against, and a resolved project path can legally hold any of
    these bytes. A tab truncated the tag; every separator `splitlines()` knows
    split the row. Either way the tag read back was not the tag written, so this
    project's own window looked like a *neighbour's* and was discarded — and
    `a`/`x` then could not reach a run the pre-tag lookup found. Worse than a
    missed match, because the fallthrough for an unknown tag is exclusion.

    Parametrized over all six on purpose: each is a byte a resolved project path
    can legally hold, and project_tag hashes the path rather than carrying any
    spelling of it, so none of them reaches the listing. The matrix pins that the
    digest is the single mechanism — return a raw path here and the tab and the
    separators fail again, by two different routes."""
    project = tmp_path / odd_name
    project.mkdir()
    _make_run(project)
    tag = runs.project_tag(project)
    _ctl_listing(monkeypatch, f"@7\tresume-RID\t{tag}\n")

    assert launch.ctl_window_id(project, "RID") == "@7"


@pytest.mark.skipif(sys.platform == "win32", reason="separators are illegal in win32 names")
def test_a_separator_in_the_project_path_does_not_admit_a_foreign_window(
    monkeypatch, tmp_path: Path
):
    """The other half of the delimiter story, and the dangerous half.

    An earlier fix restored reach for these projects by *not comparing* tags
    when its own could not survive the listing. That admits every row carrying
    the run id — including one tagged for another project — and `x` resolves
    through here, so a stop could kill a neighbouring project's orchestrator.
    Reach and scoping are not a trade: project_tag hashes the resolved path, so
    the tag is listing-safe by construction, the comparison stays exact, and this
    row is simply not ours.

    The two assertions differ only in whose tag the row carries, which is what
    makes the refusal about the tag rather than about the listing being
    unusable."""
    mine = tmp_path / "my\nproj"
    theirs = tmp_path / "theirproj"
    mine.mkdir()
    theirs.mkdir()
    _make_run(mine)  # a run dir here, which the pre-#531 untagged gate accepted

    _ctl_listing(monkeypatch, f"@9\trun-RID\t{runs.project_tag(theirs)}\n")
    assert launch.ctl_window_id(mine, "RID") is None

    # Positive control: the identical row tagged for THIS project is found, so
    # the None above is the tag comparison refusing, not a listing that parsed
    # to nothing or a run id that never matched.
    _ctl_listing(monkeypatch, f"@9\trun-RID\t{runs.project_tag(mine)}\n")
    assert launch.ctl_window_id(mine, "RID") == "@9"


def test_a_skipped_record_forgets_the_previous_one(fake_run, tmp_path: Path):
    """Skipping the record because there is no run must still drop the old one.

    `_record_ctl_window` returns early when `runs.is_run` says no. That early
    return is reachable with a *superseded* window live: anything that removes
    `state.json` before the claim (an external cleanup, a concurrent prune)
    lands here with a previous launch's record still on disk. That record names
    a window this one superseded, and `ctl_window_id` prefers a record that
    still resolves — so `a` attaches to and `x` kills the parked predecessor
    while this orchestrator keeps running. #482's exact symptom.

    The listing puts the live window first on purpose: the fix has to be visible
    as *the record no longer steering*, not as the record happening to agree
    with first-match order."""
    tag = runs.project_tag(tmp_path)
    fake_run.windows = f"@7\tresume-RID\t{tag}\n@2\trun-RID\t{tag}\n"
    run_dir = _write_record(tmp_path, "RID", "@2")  # a previous launch's record
    assert not runs.is_run(run_dir)  # premise: no state.json, so recording skips

    launch._record_ctl_window(tmp_path, "RID", "@7")
    assert not (run_dir / launch._CTL_WINDOW_FILE).exists()
    assert launch.ctl_window_id(tmp_path, "RID") == "@7"  # not the parked @2


def test_confinement_check_refuses_a_reparse_point_ancestor(tmp_path: Path, monkeypatch):
    """win32's junction, reachable from POSIX by faking the attribute.

    `is_symlink()` answers for the symlink reparse tag only, so a directory
    junction — which redirects traversal identically, and needs neither
    elevation nor Developer Mode to create — used to walk straight past this
    check. There is no way to make a real junction on POSIX, so the win32-only
    `st_file_attributes` field is what gets faked; `test_confinement_check_
    refuses_a_real_junction` is the same assertion against `mklink /J` and runs
    on the Windows legs."""
    project = tmp_path / "proj"
    run_dir = runs.run_dir_for(project, "RID")
    run_dir.mkdir(parents=True)
    real_lstat = os.lstat

    def lstat_with_a_reparse_bit(path, **kwargs):
        info = real_lstat(path, **kwargs)
        if Path(path) != run_dir:
            return info
        # A junction: the reparse bit is set, but S_ISLNK stays False — which is
        # exactly why is_symlink() missed it.
        return type(
            "FakeStat",
            (),
            {
                "st_mode": info.st_mode,
                "st_file_attributes": stat.FILE_ATTRIBUTE_REPARSE_POINT,
            },
        )()

    monkeypatch.setattr(launch.os, "lstat", lstat_with_a_reparse_bit)
    assert not launch._run_dir_is_confined(project, run_dir)
    # Positive control: the same dir without the bit is confined, so this cannot
    # pass by the walk having become a blanket refusal.
    monkeypatch.setattr(launch.os, "lstat", real_lstat)
    assert launch._run_dir_is_confined(project, run_dir)


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are win32-only")
def test_confinement_check_refuses_a_real_junction(tmp_path: Path):
    # The unfaked version of the test above, on the platform that has junctions.
    # `mklink /J` needs no elevation, unlike `mklink /D`, so this is the cheap
    # plant a coding session can actually make.
    project = tmp_path / "proj"
    outside = tmp_path / "outside"
    outside.mkdir()
    run_dir = runs.run_dir_for(project, "RID")
    run_dir.parent.mkdir(parents=True)
    created = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(run_dir), str(outside)],
        capture_output=True,
        text=True,
    )
    assert created.returncode == 0, created.stderr  # never silently skip the point
    assert not run_dir.is_symlink()  # the blindness this covers: not a symlink
    assert not launch._run_dir_is_confined(project, run_dir)


def test_confinement_check_refuses_an_unprobeable_ancestor(tmp_path: Path, monkeypatch):
    # `Path.is_symlink()` swallows OSError and answers False, so an ancestor
    # that cannot be probed used to be walked past as "not a link" — the
    # opposite of what the docstring promised. The probe raises now.
    project = tmp_path / "proj"
    run_dir = runs.run_dir_for(project, "RID")
    run_dir.mkdir(parents=True)
    real_lstat = os.lstat

    def lstat_denied(path, **kwargs):
        if Path(path) == run_dir:
            raise PermissionError("cannot probe")
        return real_lstat(path, **kwargs)

    monkeypatch.setattr(launch.os, "lstat", lstat_denied)
    assert not launch._run_dir_is_confined(project, run_dir)
    # Positive control: the same directory, once it can be probed again, IS
    # confined. Without this the refusal above is satisfied by the walk having
    # become a blanket no — which is every reason a negative assertion can pass.
    monkeypatch.setattr(launch.os, "lstat", real_lstat)
    assert launch._run_dir_is_confined(project, run_dir)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_symlinked_record_is_replaced_not_followed(tmp_path: Path):
    # `atomic_write_text` follows a symlink under its default contract, and the
    # run dir lives under the project root every coding session can write — so a
    # session that plants a link here would aim this *host-side* write at any
    # path the user can write, reach a workspace-confined adapter otherwise
    # denies it. The write must land on the name, never on the link's target.
    run_dir = _make_run(tmp_path)
    outside = tmp_path / "pyproject.toml"
    outside.write_text("[project]\n", encoding="utf-8")
    record = run_dir / launch._CTL_WINDOW_FILE
    record.symlink_to(outside)

    launch._record_ctl_window(tmp_path, "RID", "@7")  # must not raise
    assert outside.read_text(encoding="utf-8") == "[project]\n"  # not redirected
    # Clobbered, not refused: the record self-heals into a plain file, so the
    # next launch does not trip over a link left in place.
    assert not record.is_symlink()
    assert record.read_text(encoding="utf-8") == "@7"


def _fail_the_record(monkeypatch, exc: BaseException) -> None:
    """Make the record write raise, whichever writer this platform records with.

    POSIX anchors the write at a directory descriptor (`atomic_write_text_at`)
    and win32 falls back to the path-based `atomic_write_text`; patching both
    keeps these tests about the degradation rather than about which branch ran.

    The two forget tests write a record FIRST and assert it is gone afterwards,
    so a patch that reached neither writer would leave that record in place and
    fail — their assertions are not satisfiable by the write simply never
    happening. `test_claim_reports_a_record_that_did_not_land` does not use that
    shape: its control is `test_claim_records_the_window_the_child_runs_in`,
    which claims unpatched and reads its window back."""

    def boom(*_a, **_k):
        raise exc

    monkeypatch.setattr(launch, "atomic_write_text", boom)
    monkeypatch.setattr(launch, "atomic_write_text_at", boom)


def test_resume_returns_the_id_when_its_window_is_reachable(fake_run, tmp_path: Path):
    # #482's shape: the parked `run-RID` is still listed in front of the new
    # `resume-RID`. Both tagged, so the minted window is reachable and the
    # launch is reported plainly; the record is the child's to write.
    tag = runs.project_tag(tmp_path)
    fake_run.windows = f"@1\trun-RID\t{tag}\n@7\tresume-RID\t{tag}\n"
    _make_run(tmp_path)
    assert launch.resume_detached(tmp_path, "RID") == "@7"


def test_reachable_probe_degrades_when_the_listing_is_unreachable(tmp_path: Path, monkeypatch):
    # The probe is observation, so it degrades rather than raising into the
    # launchers — neither _do_resume nor _launch_resolve handles a
    # MultiplexerError, so an uncaught one crashes the TUI after a launch that
    # already succeeded. "Could not confirm" warns, matching the toast's hedge.
    def boom(*_a, **_k):
        raise MultiplexerError("backend server not reachable")

    monkeypatch.setattr(launch, "_scan_ctl_windows", boom)
    assert launch.ctl_window_reachable(tmp_path, "RID", "@7") is False


def test_resume_reports_a_window_id_the_listing_does_not_carry(fake_run, tmp_path: Path):
    # The divergence the seam tolerates: a backend whose new_parked_window id is
    # shaped differently from its list_windows window_id column. Such an id is
    # no target the lookup can answer, which is what the warning exists for.
    # Tagged, so the fallthrough this is about has candidates: an untagged row
    # is never one (#750), so both rows would drop out and the None would be
    # about the empty bucket rather than about the shape.
    tag = runs.project_tag(tmp_path)
    fake_run.windows = f"@1\trun-RID\t{tag}\nctl:@7\tresume-RID\t{tag}\n"
    _make_run(tmp_path)
    assert launch.resume_detached(tmp_path, "RID") is None


def test_failed_record_forgets_the_previous_one(tmp_path: Path, monkeypatch):
    # A claim that cannot record its window must not leave the *previous* id
    # authoritative — that id names a window this one just superseded, so the
    # honest state is no record at all.
    run_dir = _make_run(tmp_path)
    _write_record(tmp_path, "RID", "@2")

    _fail_the_record(monkeypatch, OSError("disk full"))
    launch._record_ctl_window(tmp_path, "RID", "@7")
    assert not (run_dir / launch._CTL_WINDOW_FILE).exists()


def test_failed_record_survives_a_non_oserror(tmp_path: Path, monkeypatch):
    """`OSError` was too narrow to keep the docstring's promise that a failed
    write must not fail the run. `atomic_write_text` resolves the path before
    its own try, and below 3.13 `Path.resolve` reports a symlink loop as
    `RuntimeError` — so a run dir reached through a looping link crashed the
    run in a window that is *already running*, on the 3.11/3.12 legs.

    The fault is injected rather than built from a real symlink loop on purpose:
    3.13+ resolves loops without raising, so a loop-based version would pass on
    the interpreter this suite usually runs and only ever fail on the older legs
    — green here, red in CI, for a guard that was never exercised. Same reasoning
    as tests/test_engine.py's `test_failed_rollback_does_not_displace_the_commit_failure`.
    """
    run_dir = _make_run(tmp_path)
    _write_record(tmp_path, "RID", "@2")

    _fail_the_record(monkeypatch, RuntimeError("Symlink loop from '/x'"))
    launch._record_ctl_window(tmp_path, "RID", "@7")  # must not raise
    assert not (run_dir / launch._CTL_WINDOW_FILE).exists()


def test_record_round_trips_a_session_qualified_id(monkeypatch, tmp_path: Path):
    # The re-prove is a pure string match, so any qualified form works as long
    # as the mint and the window_id column agree (multiplexer's symmetry note);
    # `session:@N` is the shape psmux actually emits on both sides.
    _ctl_listing(
        monkeypatch,
        "bmad-loop-ctl:@1\trun-RID\nbmad-loop-ctl:@2\tresume-RID\n",
        tmp_path,
    )
    _write_record(tmp_path, "RID", "bmad-loop-ctl:@2")
    assert launch.ctl_window_id(tmp_path, "RID") == "bmad-loop-ctl:@2"


def test_record_with_trailing_newline_still_matches(monkeypatch, tmp_path: Path):
    # A newline-terminated record (hand-edited, foreign writer) must not fail
    # the `recorded in matches` check and silently answer the parked corpse.
    _ctl_listing(monkeypatch, "@1\trun-RID\n@2\tresume-RID\n", tmp_path)
    _write_record(tmp_path, "RID", "@2\n")
    assert launch.ctl_window_id(tmp_path, "RID") == "@2"


# What a window parked after its command exited shows (new_parked_window).
_PARKED_SCREEN = "some output\n" + PARKED_BANNER.format(ec=0) + "\n\n"


def _ctl_prune_fake(
    monkeypatch,
    tmp_path: Path,
    *,
    kill: str = "lands",
    kill_boom: str | None = None,
    screens: dict[str, str | BaseException | Callable[[], str]] | None = None,
) -> tuple[list[list[str]], list[int]]:
    """Stand a fake ctl session up for the prune; returns (kill-argv log, liveness
    probe log) — the second is what proves the verdict costs ONE listing.

    Two tagged-ours orphans (`@3`, `@6`) are the candidates — two, so a wrong
    one-probe-per-window implementation cannot pass the probe-count assertion.
    ``kill`` picks what the
    post-kill liveness listing then shows: `lands` (gone), `fails` (still there),
    `unknowable` (the listing itself dies in transport), `undecodable` (its
    capture defeats the strict POSIX decode — the same transport verdict),
    `session-gone` (empty —
    the session died with its last window). Those are the prune's whole verdict
    space (#435), and the listing is the only thing that distinguishes them —
    `kill-window` exits 0 in all of them.

    ``kill_boom`` names a window id whose kill-window call raises a strict-POSIX
    decode fault AFTER the command is recorded — the command may have reached
    the server, so the kill is "attempted" like any other and the listing still
    owns the verdict (#380 tracks the seam guard it escapes).

    ``screens`` overrides what capture-pane shows per window id (default: the
    park banner, so every window reads as parked); an exception there is
    raised from that capture instead, and a callable is called for the screen.
    """
    from bmad_loop import runs

    mine = runs.project_tag(tmp_path)
    # one live run (this process's pid); the others have no run dir
    live = tmp_path / ".bmad-loop" / "runs" / "20260101-000000-live"
    live.mkdir(parents=True)
    (live / "state.json").write_text("{}")
    runs.write_pid(live)

    # window format is window_id\twindow_name\t@bmad_project
    rows = [
        ("@1", "0", ""),  # the session's initial shell — not a run window
        ("@2", "run-20260101-000000-live", mine),  # live run, ours — keep
        ("@3", "sweep-20260101-000000-dead", mine),  # tagged-ours orphan — kill
        ("@5", "sweep-20260101-000000-other", "/some/other/project"),  # not ours — skip
        ("@4", "resume-20260101-000000-cur", mine),  # matches, but is the current window
        ("@6", "run-20260101-000000-dead2", mine),  # a SECOND orphan — kill
    ]
    killed: list[list[str]] = []
    probes: list[int] = []

    def fake(argv, **kwargs):
        verb = argv[2]
        if verb == "has-session":
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if verb == "display-message":  # we are sitting in @4
            return subprocess.CompletedProcess(argv, 0, stdout="@4\n", stderr="")
        if verb == "capture-pane":
            screen = (screens or {}).get(argv[-1], _PARKED_SCREEN)
            if isinstance(screen, BaseException):
                raise screen
            if callable(screen):
                screen = screen()
            return subprocess.CompletedProcess(argv, 0, stdout=screen, stderr="")
        if verb == "list-windows":
            if argv[-1] == "#{window_id}":  # the post-kill liveness probe
                # The session it asks about is half the verdict: tmux exits
                # nonzero with proved-gone stderr on a session it cannot find,
                # which list_window_ids folds to [] — so a probe aimed at the
                # wrong session reads every candidate as removed, the pre-#435
                # optimism restored silently.
                assert argv[argv.index("-t") + 1] == f"={launch.CTL_SESSION}"
                probes.append(len(killed))
                if kill == "unknowable":
                    raise OSError("server gone")
                if kill == "undecodable":
                    raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
                if kill == "unproven-nonzero":
                    # A server that errored while its windows are alive: rc 1,
                    # and a stderr that proves nothing about the session. psmux
                    # 3.3.8's verbatim answer to a listing whose auth the live
                    # server rejected — the shape #525 is about.
                    return subprocess.CompletedProcess(
                        argv, 1, stdout="", stderr="psmux: Invalid session key"
                    )
                if kill == "session-gone":
                    # rc 1, not rc 0 with empty stdout: real tmux answers a
                    # vanished session with a nonzero exit and list_window_ids
                    # folds it to [] — same verdict, and the path the transport
                    # actually takes. The stderr is tmux 3.4's verbatim wording
                    # and is load-bearing since #525: it is what makes this a
                    # PROVED vanish rather than a listing that merely failed,
                    # and an rc 1 without it now lands in `unverifiable`
                    # instead (test_prune_ctl_windows_..._unproven_nonzero).
                    return subprocess.CompletedProcess(
                        argv, 1, stdout="", stderr=f"can't find session: {launch.CTL_SESSION}"
                    )
                gone = {a[-1] for a in killed} if kill == "lands" else set()
                return subprocess.CompletedProcess(
                    argv, 0, stdout="\n".join(r[0] for r in rows if r[0] not in gone), stderr=""
                )
            return subprocess.CompletedProcess(
                argv, 0, stdout="".join("\t".join(r) + "\n" for r in rows), stderr=""
            )
        if verb == "kill-window":
            killed.append(list(argv))
            if kill_boom is not None and argv[-1] == kill_boom:
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,123,0")  # we sit in a pane of @4
    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")
    return killed, probes


def test_prune_ctl_windows(monkeypatch, tmp_path: Path):
    killed, probes = _ctl_prune_fake(monkeypatch, tmp_path)

    both = ["sweep-20260101-000000-dead", "run-20260101-000000-dead2"]
    assert launch.prunable_ctl_windows(tmp_path)[0] == both
    assert killed == []  # dry-run view kills nothing
    assert probes == []  # ...and asks nothing about liveness either
    assert launch.prune_ctl_windows(tmp_path) == (both, [], [], [])
    assert killed == [
        ["tmux", "-u", "kill-window", "-t", "@3"],
        ["tmux", "-u", "kill-window", "-t", "@6"],
    ]
    # ONE listing for BOTH windows, and only after every kill: the recorded value
    # is the kill count at probe time, so a per-window implementation would read
    # [1, 2] and a probe-before-kill 0.
    assert probes == [2]


def test_prune_ctl_windows_keeps_a_window_whose_command_still_runs(monkeypatch, tmp_path: Path):
    """A dead engine does not make a window parked (#876): an interactive resolve
    runs in its window while engine.pid still names the engine that exited at
    the pause, and a run window starts before its engine writes engine.pid.
    Only a screen ending on the park banner is closed. Ablate the
    `parked_screen` gate and `@3` is planned and killed."""
    running = "resolving the escalation...\n> "
    # the banner scrolled up by later output is not a park either
    scrolled = _PARKED_SCREEN + "output after the banner\n"
    killed, _probes = _ctl_prune_fake(
        monkeypatch, tmp_path, screens={"@3": running, "@6": scrolled}
    )
    assert launch.prunable_ctl_windows(tmp_path)[0] == []
    assert launch.prune_ctl_windows(tmp_path) == ([], [], [], [])
    assert killed == []
    assert launch.prune_ctl_windows(tmp_path)[3] == []  # read, so not undetermined


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        (OSError("capture timed out"), "capture timed out"),  # the seam's MultiplexerError
        # a strict-POSIX decode fault the seam does not normalize (#380)
        (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"), "invalid start byte"),
    ],
)
def test_prune_ctl_windows_keeps_and_reports_a_window_it_cannot_read(
    monkeypatch, tmp_path: Path, fault, reason
):
    """A capture that fails says nothing about the window's command, so it is
    kept and listed for the callers to surface — and the readable parked window
    beside it is still pruned. Ablate the `except` arm and the scan raises; drop
    the append and the fourth list is empty."""
    killed, _probes = _ctl_prune_fake(monkeypatch, tmp_path, screens={"@3": fault})
    plan, plan_undetermined = launch.prunable_ctl_windows(tmp_path)
    assert plan == ["run-20260101-000000-dead2"]
    assert [name for name, _reason in plan_undetermined] == ["sweep-20260101-000000-dead"]
    removed, survived, unverifiable, undetermined = launch.prune_ctl_windows(tmp_path)
    assert (removed, survived, unverifiable) == (["run-20260101-000000-dead2"], [], [])
    assert killed == [["tmux", "-u", "kill-window", "-t", "@6"]]
    assert [name for name, _reason in undetermined] == ["sweep-20260101-000000-dead"]
    assert reason in undetermined[0][1]


def test_overlapping_ctl_scans_each_keep_their_own_undetermined_windows(
    monkeypatch, tmp_path: Path
):
    """Two scans at once (two TUI cleanup workers) must not lose or swap each
    other's unreadable windows: the outer scan's capture fault on `@3` stays
    its own while an inner scan, started mid-way, reads `@3` fine. Ablate the
    per-scan list into one shared, cleared-per-scan list and the inner scan
    wipes the outer's fault: the outer reports nothing and the operator sees
    a clean-looking result."""
    captures_of_3 = 0
    inner: list[tuple[str, str]] | None = None

    def screen_3() -> str:
        nonlocal captures_of_3
        captures_of_3 += 1
        if captures_of_3 == 1:
            raise OSError("capture timed out")  # only the outer scan's read fails
        return "still resolving...\n> "

    def screen_6() -> str:
        nonlocal inner
        if inner is None:  # the outer scan, mid-way: the second scan runs now
            inner = []
            inner = launch.prunable_ctl_windows(tmp_path)[1]
        return _PARKED_SCREEN

    _ctl_prune_fake(monkeypatch, tmp_path, screens={"@3": screen_3, "@6": screen_6})
    _plan, outer = launch.prunable_ctl_windows(tmp_path)
    assert [name for name, _reason in outer] == ["sweep-20260101-000000-dead"]
    assert inner == []


def test_prune_ctl_windows_kill_decode_fault_does_not_abort_the_fan_out(
    monkeypatch, tmp_path: Path
):
    """kill_window is best-effort and reports nothing; a strict-POSIX decode
    fault of its own capture is more of the same nothing (#380), not a scan
    failure. The fan-out must continue past it and the one post-kill listing
    still hands down the verdict — a kill that landed is reported removed,
    never surfaced to the cleanup callers as an empty-armed scan failure that
    denies the kills just fired."""
    killed, probes = _ctl_prune_fake(monkeypatch, tmp_path, kill_boom="@3")

    both = ["sweep-20260101-000000-dead", "run-20260101-000000-dead2"]
    assert launch.prune_ctl_windows(tmp_path) == (both, [], [], [])
    assert [argv[-1] for argv in killed] == ["@3", "@6"]  # the fault did not stop @6
    assert probes == [2]  # and the verdict still cost ONE listing, after both


def test_prune_ctl_windows_reports_a_survivor_separately(monkeypatch, tmp_path: Path):
    """kill-window is best-effort and exits 0 either way, so a window still in the
    post-kill listing must land in `survived`, never in `removed` (#435) — the
    whole point is that the report stops being optimistic."""
    _ctl_prune_fake(monkeypatch, tmp_path, kill="fails")

    assert launch.prune_ctl_windows(tmp_path) == (
        [],
        ["sweep-20260101-000000-dead", "run-20260101-000000-dead2"],
        [],
        [],
    )


def test_prune_ctl_windows_unprobeable_liveness_claims_nothing(monkeypatch, tmp_path: Path):
    """A transport failure on the liveness listing says nothing about the kill —
    it may well have landed — so the candidate is neither removed nor survived,
    and the raise must not escape a prune that already fired its kills."""
    _ctl_prune_fake(monkeypatch, tmp_path, kill="unknowable")

    assert launch.prune_ctl_windows(tmp_path) == (
        [],
        [],
        ["sweep-20260101-000000-dead", "run-20260101-000000-dead2"],
        [],
    )


def test_prune_ctl_windows_undecodable_liveness_is_a_transport_fault(monkeypatch, tmp_path: Path):
    """The strict POSIX decode raising on the liveness capture is the listing
    dying in transport by another name: same verdict — unverifiable, receipt
    intact — not a raw UnicodeDecodeError escaping a prune that already fired
    its kills (the seam folds it to MultiplexerError; #380 tracks the rest)."""
    _ctl_prune_fake(monkeypatch, tmp_path, kill="undecodable")

    assert launch.prune_ctl_windows(tmp_path) == (
        [],
        [],
        ["sweep-20260101-000000-dead", "run-20260101-000000-dead2"],
        [],
    )


def test_prune_ctl_windows_reads_an_empty_listing_as_the_session_going_with_it(
    monkeypatch, tmp_path: Path
):
    """`[]` is the seam's "no windows", not a failed probe — a ctl session that
    died with its last window really did take the candidate, so pessimism here
    would report a phantom survivor forever.

    The other half of #525's discrimination, and the reason narrowing the
    sentinel could not simply be "raise on rc != 0": a vanished session exits
    non-zero too, and turning THAT into `unverifiable` is the same dishonest
    report from the other side — one that every subsequent cleanup re-reports
    and nothing ever clears."""
    _ctl_prune_fake(monkeypatch, tmp_path, kill="session-gone")

    assert launch.prune_ctl_windows(tmp_path) == (
        ["sweep-20260101-000000-dead", "run-20260101-000000-dead2"],
        [],
        [],
        [],
    )


def test_prune_ctl_windows_unproven_nonzero_listing_claims_nothing(monkeypatch, tmp_path: Path):
    """A listing that exits non-zero WITHOUT proving the session gone is a failed
    probe, and the kills it was meant to verify stay unverifiable (#525).

    This is the exact over-optimistic report #435 exists to eliminate, reached
    by the one route it left open: the backend folded every non-zero exit to
    `[]`, so a server erroring while its windows are alive answered "this
    session has no windows" and every candidate was classified verifiably
    removed — with no error anywhere and nothing to re-try.

    Ablation: drop the `_session_proved_gone` guard in
    `BaseTmuxBackend.list_window_ids` (return `[]` on any non-zero exit) and
    this fails on `removed` carrying both windows, while its `session-gone`
    sibling above still passes — the two together pin the discrimination
    rather than either direction alone."""
    _ctl_prune_fake(monkeypatch, tmp_path, kill="unproven-nonzero")

    assert launch.prune_ctl_windows(tmp_path) == (
        [],
        [],
        ["sweep-20260101-000000-dead", "run-20260101-000000-dead2"],
        [],
    )


def test_prune_ctl_windows_with_no_candidates_never_probes(monkeypatch, tmp_path: Path):
    """The listing is a real round trip; a prune with nothing to kill must not
    pay for it (and must not read an empty ctl session as anything at all)."""
    _killed, probes = _ctl_prune_fake(monkeypatch, tmp_path)
    # no runs dir for this project => every window is another project's / untagged
    other = tmp_path / "elsewhere"
    other.mkdir()

    assert launch.prune_ctl_windows(other) == ([], [], [], [])
    assert probes == []


def test_prune_ctl_windows_accepts_legacy_path_tag(monkeypatch, tmp_path: Path):
    """A ctl window carrying a pre-digest tag remains owned after upgrade."""
    from bmad_loop import runs

    legacy = str(tmp_path.resolve())
    windows = (
        f"@2\trun-20260101-000000-dead\t{legacy}\n"  # our own pre-upgrade window — kill
        "@3\trun-20260101-000000-alien\t/some/other/project\n"  # foreign — skip
    )

    def fake(argv, **kwargs):
        verb = argv[2]
        if verb == "capture-pane":
            return subprocess.CompletedProcess(argv, 0, stdout=_PARKED_SCREEN, stderr="")
        if verb == "list-windows":
            return subprocess.CompletedProcess(argv, 0, stdout=windows, stderr="")
        if verb == "display-message":
            return subprocess.CompletedProcess(argv, 0, stdout="@9\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,123,0")
    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")

    assert launch.prunable_ctl_windows(tmp_path)[0] == ["run-20260101-000000-dead"]
    assert runs.project_tag(tmp_path) != legacy  # the shapes really are different


def test_prune_ctl_windows_skips_invalid_run_ids(monkeypatch, tmp_path: Path):
    """A ctl-window name is untrusted input (anyone can rename a tmux window).
    Stripping the kind prefix off `run-../../x` would hand run_dir_for a
    traversing id, steering the liveness read — and, for an untagged window,
    the run-dir ownership fallback — at a path outside the runs dir. Reject
    before recomposing (mirrors runs.prunable_sessions)."""
    from bmad_loop import runs

    mine = runs.project_tag(tmp_path)
    # a real runs dir, so the traversal has an existing anchor to climb from
    (tmp_path / ".bmad-loop" / "runs").mkdir(parents=True)
    # where the un-gated recomposition of `run-../../planted` would land: an
    # outside dir whose state.json would otherwise claim the untagged window
    planted = tmp_path / "planted"
    planted.mkdir()
    (planted / "state.json").write_text("{}")

    windows = (
        f"@2\tsweep-20260101-000000-dead\t{mine}\n"  # legit orphan — still killed
        f"@3\trun-../../x\t{mine}\n"  # traversal — skipped
        f"@5\tsweep-a.b\t{mine}\n"  # invalid charset — skipped
        "@6\trun-../../planted\t\n"  # untagged — outside state.json must not claim it
    )
    killed: list[list[str]] = []

    def fake(argv, **kwargs):
        verb = argv[2]
        if verb == "capture-pane":
            return subprocess.CompletedProcess(argv, 0, stdout=_PARKED_SCREEN, stderr="")
        if verb == "has-session":
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if verb == "display-message":  # current window is none of the rows
            return subprocess.CompletedProcess(argv, 0, stdout="@1\n", stderr="")
        if verb == "list-windows":
            if argv[-1] == "#{window_id}":  # post-kill liveness: the kill landed
                gone = {a[-1] for a in killed}
                ids = [line.split("\t")[0] for line in windows.splitlines()]
                return subprocess.CompletedProcess(
                    argv, 0, stdout="\n".join(i for i in ids if i not in gone), stderr=""
                )
            return subprocess.CompletedProcess(argv, 0, stdout=windows, stderr="")
        if verb == "kill-window":
            killed.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,123,0")
    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")

    assert launch.prunable_ctl_windows(tmp_path)[0] == ["sweep-20260101-000000-dead"]
    assert launch.prune_ctl_windows(tmp_path) == (["sweep-20260101-000000-dead"], [], [], [])
    assert killed == [["tmux", "-u", "kill-window", "-t", "@2"]]


def test_prune_ctl_windows_reads_a_pre_upgrade_ctl_shaped_run_id(monkeypatch, tmp_path: Path):
    """The sweep asks the PARSE question about a window that already exists,
    never the mint's.

    `--run-id ctl-foo` was accepted before the control-session shape was
    reserved, so `run-ctl-foo` windows are parked in real control sessions
    right now. `is_valid_run_id` — the mint-side predicate — refuses that id,
    so borrowing it here leaked every such window out of `cleanup` and its
    `--dry-run` forever: never listed, never closed, and no error anywhere.
    `runs.is_parsable_run_id` asks what the name IS instead.

    What stays excluded is the narrow alias shape (`ctl`, `ctl-<16 hex>`):
    those ids are the ones a control session's own name can be, and the read
    paths keep them out of run-shaped handling everywhere.

    Ablate to `runs.is_valid_run_id` and the `run-ctl-foo` assertions fail;
    drop the alias half of `is_parsable_run_id` and the `run-ctl` /
    digest-shaped rows are pruned, failing the killed-argv assertion."""
    from bmad_loop import runs

    mine = runs.project_tag(tmp_path)
    windows = (
        f"@2\trun-ctl-foo\t{mine}\n"  # pre-upgrade run: a genuine parked window
        f"@3\trun-ctl\t{mine}\n"  # aliases the fixed control session — skipped
        f"@4\tsweep-ctl-0123456789abcdef\t{mine}\n"  # aliases a per-registry name
        f"@5\trun-ctl-0123456789abcde\t{mine}\n"  # 15 hex: not a mintable ctl name
    )
    killed: list[list[str]] = []

    def fake(argv, **kwargs):
        verb = argv[2]
        if verb == "capture-pane":
            return subprocess.CompletedProcess(argv, 0, stdout=_PARKED_SCREEN, stderr="")
        if verb == "has-session":
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if verb == "display-message":  # current window is none of the rows
            return subprocess.CompletedProcess(argv, 0, stdout="@1\n", stderr="")
        if verb == "list-windows":
            if argv[-1] == "#{window_id}":  # post-kill liveness: the kills landed
                gone = {a[-1] for a in killed}
                ids = [line.split("\t")[0] for line in windows.splitlines()]
                return subprocess.CompletedProcess(
                    argv, 0, stdout="\n".join(i for i in ids if i not in gone), stderr=""
                )
            return subprocess.CompletedProcess(argv, 0, stdout=windows, stderr="")
        if verb == "kill-window":
            killed.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,123,0")
    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")

    expected = ["run-ctl-foo", "run-ctl-0123456789abcde"]
    assert launch.prunable_ctl_windows(tmp_path)[0] == expected
    assert launch.prune_ctl_windows(tmp_path) == (expected, [], [], [])
    assert killed == [
        ["tmux", "-u", "kill-window", "-t", "@2"],
        ["tmux", "-u", "kill-window", "-t", "@5"],
    ]


class _NamespacedMux:
    """Duck-typed namespacing backend recording every session name the launch
    layer addresses. Only what the three ctl-name sites and their pre-gates
    consult — a psmux-shaped transport with no psmux."""

    def __init__(self, rows):
        self._rows = rows
        self.sessions: list[str] = []
        self.killed: list[str] = []

    def available(self):
        return True

    def has_registry_namespace(self):
        return True

    def registry_root(self):
        return os.environ.get(runs.PSMUX_DATA_DIR)  # as the primary psmux instance answers

    def has_session(self, session):
        self.sessions.append(session)
        return True

    def target(self, session):
        self.sessions.append(session)
        return f"={session}"

    def current_window_id(self):
        return "@1"

    def list_windows(self, session, fields):
        self.sessions.append(session)
        return list(self._rows)

    def list_window_ids(self, session):
        self.sessions.append(session)
        return [w for w, _n, _t in self._rows if w not in self.killed]

    def kill_window(self, win_id):
        self.killed.append(win_id)

    def capture_pane(self, win_id):
        return _PARKED_SCREEN


def test_launch_addresses_the_resolved_control_session(monkeypatch, tmp_path: Path):
    """Every launch-layer read of the control session resolves its name through
    `runs.ctl_session_for`, never the `CTL_SESSION` constant.

    The two agree today on every bundled transport, so the resolver is pinned
    to a distinct name here: a site spelling the constant would address a
    session that does not exist wherever they part — `list_windows` answers
    empty and attach reports "nothing to attach", while the post-kill listing
    reads every candidate as removed, so cleanup claims windows it never
    closed. All three fail silently, which is why the constant survived at
    these sites once already.

    Ablate any one of `ctl_window_id`'s listing, `ctl_target`'s token, or
    `prune_ctl_windows`' post-kill listing back to `runs.CTL_SESSION` and the
    final assertion fails naming that call."""
    from bmad_loop import runs

    mine = runs.project_tag(tmp_path)
    mux = _NamespacedMux([("@2", "run-20260101-000000-dead", mine)])
    monkeypatch.setattr(launch, "get_multiplexer", lambda: mux)
    expected = "bmad-loop-ctl-resolved"
    monkeypatch.setattr(runs, "ctl_session_for", lambda _p, _m=None: expected)

    assert launch.ctl_window_id(tmp_path, "20260101-000000-dead") == "@2"
    assert launch.ctl_target(tmp_path) == f"={expected}"
    assert launch.prune_ctl_windows(tmp_path) == (["run-20260101-000000-dead"], [], [], [])

    assert mux.sessions and set(mux.sessions) == {expected}


def test_prune_ctl_windows_no_session(monkeypatch, tmp_path: Path):
    # No server at all: has-session says no, and the id listing PROVES it (tmux
    # 3.4's verbatim stderr), so the scan answers a clean absence.
    def fake(argv, **kwargs):
        err = "no server running on /tmp/tmux-1000/default"
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr=err)

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert launch.prune_ctl_windows(tmp_path) == ([], [], [], [])


def test_prune_ctl_windows_raises_when_a_false_has_session_proves_nothing(
    monkeypatch, tmp_path: Path
):
    # #750: a False has-session is not proof (a refused connect reads the same),
    # so the scan asks list_window_ids before reporting nothing to prune — and
    # an rc 1 that proves nothing raises there, for both prune entry points.
    def fake(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="lost connection")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")
    with pytest.raises(MultiplexerError):
        launch.prune_ctl_windows(tmp_path)
    with pytest.raises(MultiplexerError):
        launch.prunable_ctl_windows(tmp_path)


def test_prune_ctl_windows_raises_when_the_candidate_listing_fails(monkeypatch, tmp_path: Path):
    # The session is there, but its formatted listing fails while the id
    # listing shows windows: the scan raises instead of reading nothing to
    # prune — revert it to a bare list_windows and this answers ([], [], []).
    def fake(argv, **kwargs):
        if argv[2] == "list-windows" and argv[-1] != "#{window_id}":
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="lost connection")
        out = "@3\n" if argv[2] == "list-windows" else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")
    with pytest.raises(MultiplexerError, match="could not list the windows"):
        launch.prune_ctl_windows(tmp_path)
    with pytest.raises(MultiplexerError, match="could not list the windows"):
        launch.prunable_ctl_windows(tmp_path)


def test_select_ctl_window_id_argv(fake_run):
    launch.select_ctl_window_id("@7")
    assert fake_run.calls == [["tmux", "-u", "select-window", "-t", "@7"]]


class _WindowListingMux:
    """Answers list_windows with fixed rows and records select_window."""

    def __init__(self, rows: list[tuple[str, ...]]):
        self.rows = rows
        self.listed: list[tuple[str, list[str]]] = []
        self.selected: list[str] = []

    def list_windows(self, session, fields):
        self.listed.append((session, fields))
        return self.rows

    def select_window(self, target):
        self.selected.append(target)


def _open_session(project: Path, task_id: str | None, *, ended: bool = False) -> None:
    run_dir = runs.run_dir_for(project, "RID")
    run_dir.mkdir(parents=True)
    if task_id is None:
        return
    Journal(run_dir).append("session-start", task_id=task_id)
    if ended:
        Journal(run_dir).append("session-end", task_id=task_id)


_LONG_TASK = "story-" + "x" * 60  # its window name is runs.task_window_name's last-40 slice


@pytest.mark.parametrize(
    ("task_id", "ended", "rows", "selected"),
    [
        # the open session's window, even with an operator's window listed after it
        ("dev-1", False, [("@1", "shell"), ("@5", "dev-1"), ("@9", "zsh")], ["@5"]),
        # a long task id is matched on the truncated name the adapter gave it
        (
            _LONG_TASK,
            False,
            [("@1", "shell"), ("@5", runs.task_window_name(_LONG_TASK)), ("@9", "zsh")],
            ["@5"],
        ),
        # the adapter strips a dash-leading slice, so the attach must look up the
        # same name; the literal is the name the window really gets
        (
            "3-2-aaaaaa-a-bbbbbbbbb-c-dd-eeeeeee-ff-ggggggg-dev-1",
            False,
            [("@1", "shell"), ("@5", "bbbbbbbbb-c-dd-eeeeeee-ff-ggggggg-dev-1"), ("@9", "zsh")],
            ["@5"],
        ),
        # psmux's qualified id is replayed verbatim, never re-composed
        (
            "dev-1",
            False,
            [("bmad-loop-RID:@1", "shell"), ("bmad-loop-RID:@5", "dev-1")],
            ["bmad-loop-RID:@5"],
        ),
        # no window under the name (a CLI retitled it): the highest-index window
        ("dev-1", False, [("@1", "shell"), ("@5", "claude")], ["@5"]),
        # no open session in the journal: the highest-index window
        ("dev-1", True, [("@1", "shell"), ("@5", "dev-1"), ("@9", "zsh")], ["@9"]),
        (None, False, [("@1", "shell"), ("@5", "dev-1")], ["@5"]),
        # only window 0: selecting it is harmless, the attach proceeds
        ("dev-1", False, [("@1", "shell")], ["@1"]),
        # an unanswerable listing selects nothing (the backend warned already)
        ("dev-1", False, [], []),
    ],
    ids=[
        "open-task-window",
        "truncated-name",
        "dash-stripped-name",
        "psmux-qualified",
        "renamed-window",
        "session-ended",
        "no-journal",
        "shell-only",
        "listing-failed",
    ],
)
def test_select_agent_window_selects_the_open_task_window(
    monkeypatch, tmp_path, task_id, ended, rows, selected
):
    # DW-635: task windows open detached, so an agent attach selects the
    # window named for the journal's open session first. Ablate the name
    # match and open-task-window/truncated-name pick the operator's @9;
    # ablate the select and every non-empty case reads [].
    _open_session(tmp_path, task_id, ended=ended)
    mux = _WindowListingMux(rows)
    monkeypatch.setattr(launch, "get_multiplexer", lambda: mux)
    launch.select_agent_window(tmp_path, "RID")
    assert mux.listed == [("bmad-loop-RID", ["window_id", "window_name"])]
    assert mux.selected == selected


def test_select_agent_window_argv(fake_run, tmp_path):
    _open_session(tmp_path, "dev-1")
    fake_run.windows = "@1\tshell\n@5\tdev-1\n@9\tzsh"
    launch.select_agent_window(tmp_path, "RID")
    assert fake_run.calls == [
        [
            "tmux",
            "-u",
            "list-windows",
            "-t",
            "=bmad-loop-RID",
            "-F",
            "#{window_id}\t#{window_name}",
        ],
        ["tmux", "-u", "select-window", "-t", "@5"],
    ]


def test_in_ctl_session(monkeypatch):
    # in_ctl_session is backend-honest: it trusts current_session(), which is
    # None whenever this process is not inside the selected multiplexer (the
    # old direct TMUX sniff lives in the tmux backend's _display_message now —
    # see test_in_ctl_session_outside_tmux).
    monkeypatch.setattr(launch, "current_session", lambda: "bmad-loop-ctl")
    assert launch.in_ctl_session() is True
    # ...and a per-registry name (runs.ctl_session_for on a namespacing
    # transport): the question is "am I in A control session".
    monkeypatch.setattr(launch, "current_session", lambda: "bmad-loop-ctl-0123456789abcdef")
    assert launch.in_ctl_session() is True
    monkeypatch.setattr(launch, "current_session", lambda: "some-other-session")
    assert launch.in_ctl_session() is False
    monkeypatch.setattr(launch, "current_session", lambda: None)
    assert launch.in_ctl_session() is False  # not inside the multiplexer


def test_in_ctl_session_outside_tmux(monkeypatch):
    # End-to-end through the real tmux backend: outside tmux (no TMUX env) the
    # backend's current_session() is None without shelling out, even when a
    # live server would answer display-message for some other client.
    def boom(*_a, **_k):
        raise AssertionError("outside tmux, in_ctl_session must not shell out")

    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(tmux_base.subprocess, "run", boom)
    assert launch.in_ctl_session() is False


def test_detach_client_argv(fake_run):
    launch.detach_client()
    assert fake_run.calls == [["tmux", "-u", "detach-client"]]


def _return_fake(
    monkeypatch,
    *,
    win="@5",
    option="=main:%9",
    switch_rc=0,
    fallback_rc=0,
    detach_rc=0,
    switch_exc=None,
    attached="1",
):
    """Script tmux for return_attached_client: display-message -> window id,
    show-options -> the recorded RETURN_OPTION, switch-client -t -> switch_rc,
    switch-client -l -> fallback_rc, detach-client -> detach_rc.
    return_attached_client runs inside a ctl window, so TMUX is set (the
    backend's current_window_id answers None otherwise).

    ``attached`` answers `#{session_attached}`, which switch_client's FAILURE
    path reads to tell "that target is unreachable" from "there is no client
    here at all" — tmux spends one nonzero rc on both. None makes the read
    itself fail. It defaults to "1" because a client sitting in this window is
    the premise of every case that expects ATTENDED."""
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,123,0")
    calls: list[list[str]] = []

    def fake(argv, **kwargs):
        calls.append(list(argv))
        verb = argv[2]
        if verb == "display-message" and argv[-1] == "#{session_attached}":
            out, rc = (f"{attached}\n", 0) if attached is not None else ("", 1)
        elif verb == "display-message":
            out, rc = (f"{win}\n", 0) if win is not None else ("", 1)
        elif verb == "show-options":
            out, rc = (f"{option}\n" if option else "", 0)
        elif verb == "switch-client" and argv[3] == "-t":
            if switch_exc is not None:
                raise switch_exc
            out, rc = "", switch_rc
        elif verb == "switch-client" and argv[3] == "-l":
            out, rc = "", fallback_rc
        elif verb == "detach-client":
            out, rc = "", detach_rc
        else:
            out, rc = "", 0
        return subprocess.CompletedProcess(argv, rc, stdout=out, stderr="")

    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")
    return calls


def test_return_attached_client_switches_to_pane(monkeypatch):
    calls = _return_fake(monkeypatch, option="=main:%9")
    assert launch.return_attached_client() is launch.ReturnOutcome.RETURNED
    assert ["tmux", "-u", "switch-client", "-t", "=main:%9"] in calls
    assert ["tmux", "-u", "set-option", "-wu", "-t", "@5", "@bmad_return_pane"] in calls
    assert ["tmux", "-u", "switch-client", "-l"] not in calls  # no fallback when -t works
    assert not any(c[2] == "detach-client" for c in calls)


def test_return_attached_client_switch_fallback(monkeypatch):
    calls = _return_fake(monkeypatch, option="=main:%9", switch_rc=1)
    assert launch.return_attached_client() is launch.ReturnOutcome.RETURNED
    assert ["tmux", "-u", "switch-client", "-l"] in calls
    # the fallback returned a client too, so the option is consumed — without
    # this the unset could regress to primary-success-only and stay green
    assert ["tmux", "-u", "set-option", "-wu", "-t", "@5", "@bmad_return_pane"] in calls


def test_return_attached_client_switch_fails_stays_attended(monkeypatch):
    """Stale target plus no last client, with a client still attached here: the
    refusal is a real one, the client never left this window, and the human is
    in front of it — ATTENDED, and RETURN_OPTION stays set or the post-exit
    trailer loses its retry.

    The attached count is what earns that claim rather than assuming it; the two
    tests below are the same rc with the count answering differently."""
    calls = _return_fake(monkeypatch, option="=main:%9", switch_rc=1, fallback_rc=1, attached="1")
    assert launch.return_attached_client() is launch.ReturnOutcome.ATTENDED
    assert ["tmux", "-u", "switch-client", "-l"] in calls  # fallback was attempted
    assert not any(c[2] == "set-option" for c in calls)  # option survives


def test_return_attached_client_switch_fails_with_no_client_is_unreachable(monkeypatch):
    """tmux spends ONE nonzero rc on two different facts. Measured on 3.7c from
    inside a pane whose server had no attached client, `-t <live session>`,
    `-t <other session>`, `-l` and `-t <nonexistent>` all exit 1 with "no current
    client" — so a bare rc reads "nobody is here" as "the client is still here".
    That is #659's hazard on the DEFAULT backend: the sweep keeps prompting a
    window no one is viewing and a later --repeat cycle blocks on input().

    Same rc as the test above; only the count differs, which is the whole point.
    The option survives — nothing was handed back, so a real return is still
    owed."""
    calls = _return_fake(monkeypatch, option="=main:%9", switch_rc=1, fallback_rc=1, attached="0")
    assert launch.return_attached_client() is launch.ReturnOutcome.UNREACHABLE
    assert ["tmux", "-u", "switch-client", "-l"] in calls  # the fallback still ran
    assert not any(c[2] == "set-option" for c in calls)


def test_return_attached_client_switch_fails_with_an_unreadable_count_is_unreachable(monkeypatch):
    """The count probe itself fails, so the rc stays two facts wide and neither
    can be ruled out. Unreadable and zero are different facts that meet at the
    same verdict: neither vouches that a human is still in front of this
    window."""
    calls = _return_fake(monkeypatch, option="=main:%9", switch_rc=1, fallback_rc=1, attached=None)
    assert launch.return_attached_client() is launch.ReturnOutcome.UNREACHABLE
    assert not any(c[2] == "set-option" for c in calls)


def test_return_attached_client_unvouched_switch_is_unreachable(monkeypatch):
    """A switch whose answer never arrived: the server may already have put the
    client on the target, so this must not report that a human is still in front
    of this window. UNREACHABLE stops the prompting a later --repeat cycle would
    block on, and RETURN_OPTION survives so a real hand-back is still owed.

    ATTENDED here is #659's hazard one seam up, and the surviving option is no
    rescue for it: the parked trailer sits behind the same blocking read the
    stuck cycle never reaches. The `-l` leg must stay unreached too — firing it
    at a client that already went where it was asked is the drag itself."""
    calls = _return_fake(
        monkeypatch,
        option="=main:%9",
        switch_exc=subprocess.TimeoutExpired(["tmux"], 30),
    )
    assert launch.return_attached_client() is launch.ReturnOutcome.UNREACHABLE
    assert ["tmux", "-u", "switch-client", "-t", "=main:%9"] in calls
    assert ["tmux", "-u", "switch-client", "-l"] not in calls
    assert not any(c[2] == "set-option" for c in calls)  # option survives


def test_return_attached_client_detach_fails_is_unreachable(monkeypatch):
    """`detach-client` fails only when there is no current client, so a failed
    detach is positive evidence that nobody is watching — the opposite of a
    failed switch, and NOT the same answer. RETURN_OPTION still survives."""
    calls = _return_fake(monkeypatch, option="detach", detach_rc=1)
    assert launch.return_attached_client() is launch.ReturnOutcome.UNREACHABLE
    assert ["tmux", "-u", "detach-client"] in calls
    assert not any(c[2] == "set-option" for c in calls)


def test_return_attached_client_detaches(monkeypatch):
    calls = _return_fake(monkeypatch, option="detach")
    assert launch.return_attached_client() is launch.ReturnOutcome.RETURNED
    assert ["tmux", "-u", "detach-client"] in calls
    assert ["tmux", "-u", "set-option", "-wu", "-t", "@5", "@bmad_return_pane"] in calls
    assert not any(c[2] == "switch-client" for c in calls)


def test_return_attached_client_noop_when_unset(monkeypatch):
    """No return target recorded — a plain foreground sweep. Nothing was
    attempted, so nothing can be concluded about who is at the terminal: the
    conservative ATTENDED, never UNREACHABLE."""
    calls = _return_fake(monkeypatch, option="")
    assert launch.return_attached_client() is launch.ReturnOutcome.ATTENDED
    assert not any(c[2] in ("switch-client", "detach-client", "set-option") for c in calls)


def test_return_attached_client_noop_without_tmux(monkeypatch):
    # This is a NEGATIVE gate test: the module-wide force_tmux_backend pin makes
    # mux_usable trust the backend regardless of available(), so drop the pin
    # (and the pinned selection) or — inside a real tmux session, TMUX set —
    # the trusted path reaches display-message and shells out after all.
    monkeypatch.delenv("BMAD_LOOP_MUX_BACKEND", raising=False)
    get_multiplexer.cache_clear()
    ran: list = []
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: None)
    monkeypatch.setattr(tmux_base.subprocess, "run", lambda *a, **k: ran.append(a))
    assert launch.return_attached_client() is launch.ReturnOutcome.ATTENDED
    assert ran == []  # never shells out when tmux is missing


def test_decision_pending_true(tmp_path: Path):
    from bmad_loop.journal import Journal

    rd = tmp_path / "run"
    j = Journal(rd)
    j.append("triage-done")
    j.append("decision-pending", dw_id="DW-90", question="?")
    assert launch.decision_pending(rd) is True


def test_decision_pending_false_after_answer(tmp_path: Path):
    from bmad_loop.journal import Journal

    rd = tmp_path / "run"
    j = Journal(rd)
    j.append("decision-pending", dw_id="DW-90", question="?")
    j.append("decision-answered", dw_id="DW-90", key="1")
    assert launch.decision_pending(rd) is False


def test_decision_pending_false_when_empty(tmp_path: Path):
    assert launch.decision_pending(tmp_path / "missing") is False


def test_decision_pending_false_once_an_unreadable_line_follows(tmp_path: Path):
    """A reader-minted marker is a LATER entry, so it clears the pending decision —
    the same way an answer does, and on the same documented ground (the prompter
    blocks on input right after writing the announcement).

    This is not cosmetic: `attach_plan` routes `a` to the ctl window only while this
    is True, so a torn journal line after a `decision-pending` steers an operator to
    the agent session instead of the blocked prompt. `data.pending_decision` is the
    twin of this function and was already pinned; this pins the copy the CLI uses.

    Ablation: restore `except json.JSONDecodeError: continue` in `Journal.entries`
    and the second assertion reddens — the marker disappears and the stale
    `decision-pending` stays last."""
    from bmad_loop.journal import UNREADABLE_LINE_KIND, Journal

    rd = tmp_path / "run"
    Journal(rd).append("decision-pending", dw_id="DW-90", question="?")
    assert launch.decision_pending(rd) is True

    with (rd / "journal.jsonl").open("a", encoding="utf-8") as f:
        f.write("{not json\n")
    assert Journal(rd).entries()[-1]["kind"] == UNREADABLE_LINE_KIND
    assert launch.decision_pending(rd) is False


def test_attach_plan_prefers_ctl_when_decision_pending(monkeypatch):
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(launch, "ctl_window_lookup", lambda proj, rid: ("@2", 0))
    monkeypatch.setattr(launch, "session_exists", lambda s: True)
    monkeypatch.setattr(launch, "decision_pending", lambda rd: True)
    selected: list[str] = []
    monkeypatch.setattr(launch, "select_ctl_window_id", lambda w: selected.append(w))
    agent_selected: list[str] = []
    monkeypatch.setattr(launch, "select_agent_window", lambda p, r: agent_selected.append(r))
    plan, unproven = launch.attach_plan(Path("/proj"), "RID")
    assert plan == (["tmux", "attach", "-t", "=bmad-loop-ctl"], "@2")
    assert unproven == 0
    assert selected == ["@2"]
    assert agent_selected == []  # the ctl attach leaves the agent session alone


def test_attach_plan_prefers_ctl_when_no_agent_session(monkeypatch):
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(launch, "ctl_window_lookup", lambda proj, rid: ("@2", 0))
    monkeypatch.setattr(launch, "session_exists", lambda s: False)
    monkeypatch.setattr(launch, "decision_pending", lambda rd: False)
    monkeypatch.setattr(launch, "select_ctl_window_id", lambda w: None)
    agent_selected: list[str] = []
    monkeypatch.setattr(launch, "select_agent_window", lambda p, r: agent_selected.append(r))
    plan, _unproven = launch.attach_plan(Path("/proj"), "RID")
    assert plan == (["tmux", "attach", "-t", "=bmad-loop-ctl"], "@2")
    assert agent_selected == []


def test_attach_plan_agent_session_when_no_decision(monkeypatch):
    # DW-635: task windows open detached, so the agent session's current
    # window is its shell; the plan selects the task window before handing
    # back the attach. Ablate the call in attach_plan and `selected` is empty.
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(launch, "ctl_window_lookup", lambda proj, rid: (None, 0))
    monkeypatch.setattr(launch, "session_exists", lambda s: True)
    monkeypatch.setattr(launch, "decision_pending", lambda rd: False)
    selected: list[str] = []
    monkeypatch.setattr(launch, "select_agent_window", lambda p, r: selected.append(r))
    assert launch.attach_plan(Path("/proj"), "RID") == (
        (["tmux", "attach", "-t", "=bmad-loop-RID"], None),
        0,
    )
    assert selected == ["RID"]


def test_attach_plan_reports_a_raising_agent_select_and_still_attaches(monkeypatch, capsys):
    # The select is best-effort (DW-635): a MultiplexerError from it is warned
    # on stderr under its own name — never through on_fault, which cmd_attach
    # prints as a control-window fault — and the plan still attaches to the
    # agent session; with no sink it propagates, like the ctl-lookup fault.
    # Ablation: drop the except and the first call raises instead.
    def boom(_project, _run_id):
        raise MultiplexerError("select lost the server")

    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(launch, "ctl_window_lookup", lambda proj, rid: (None, 0))
    monkeypatch.setattr(launch, "session_exists", lambda s: True)
    monkeypatch.setattr(launch, "decision_pending", lambda rd: False)
    monkeypatch.setattr(launch, "select_agent_window", boom)
    faults: list[str] = []
    plan, unproven = launch.attach_plan(Path("/proj"), "RID", on_fault=faults.append)
    assert plan == (["tmux", "attach", "-t", "=bmad-loop-RID"], None)
    assert unproven == 0
    assert faults == []
    err = capsys.readouterr().err
    assert "could not select the run's task window" in err
    assert "select lost the server" in err
    with pytest.raises(MultiplexerError):
        launch.attach_plan(Path("/proj"), "RID")


def test_attach_plan_none_when_nothing_to_attach(monkeypatch):
    monkeypatch.setattr(launch, "ctl_window_lookup", lambda proj, rid: (None, 0))
    monkeypatch.setattr(launch, "session_exists", lambda s: False)
    monkeypatch.setattr(launch, "decision_pending", lambda rd: False)
    assert launch.attach_plan(Path("/proj"), "RID") == (None, 0)


@pytest.mark.parametrize("agent_live", [True, False], ids=["agent-fallback", "nothing"])
def test_attach_plan_carries_the_unproven_count(monkeypatch, agent_live: bool):
    # #750: a decision is waiting in a window whose tag reads empty, so the
    # lookup refuses it. The plan must carry that refusal out - whether it then
    # falls back to the agent session (bypassing the waiting decision) or has
    # nothing at all - or the CLI reads it as an ordinary absence.
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(launch, "ctl_window_lookup", lambda proj, rid: (None, 1))
    monkeypatch.setattr(launch, "session_exists", lambda s: agent_live)
    monkeypatch.setattr(launch, "decision_pending", lambda rd: True)
    monkeypatch.setattr(launch, "select_agent_window", lambda p, r: None)
    plan, unproven = launch.attach_plan(Path("/proj"), "RID")
    assert unproven == 1
    if agent_live:
        assert plan == (["tmux", "attach", "-t", "=bmad-loop-RID"], None)
    else:
        assert plan is None


class _SharedRegistryWithForeignSession:
    """A shared (honoured, #729) registry where `bmad-loop-RID` is another
    project's tagged session."""

    def has_registry_namespace(self):
        return True

    def registry_root(self):
        return "/shared-registry"

    def session_name_key(self, name):
        return name

    def has_session(self, name):
        return name == "bmad-loop-RID"

    def list_sessions_reporting(self, *, on_fault=None):
        return ["bmad-loop-RID"]

    def session_options(self, _option):
        return {"bmad-loop-RID": "0123456789abcdef"}


def test_attach_plan_will_not_attach_to_another_projects_session(monkeypatch, tmp_path, capsys):
    """In a registry shared with another project, `bmad-loop-RID` may be that
    project's live coding session; attaching the operator to it is the by-name
    hazard. `agent_session_exists` reads it as absent and says why, so with no
    ctl window there is nothing to attach.

    Ablate the gate in `agent_session_exists` and the plan attaches to it."""
    monkeypatch.setattr(launch, "get_multiplexer", lambda: _SharedRegistryWithForeignSession())
    monkeypatch.setattr(runs, "_SETTLED_PROJECT", tmp_path)
    monkeypatch.setattr(launch, "ctl_window_lookup", lambda proj, rid: (None, 0))
    monkeypatch.setattr(launch, "decision_pending", lambda rd: False)

    assert launch.attach_plan(tmp_path, "RID") == (None, 0)
    assert "treating bmad-loop-RID as absent" in capsys.readouterr().err


def test_session_exists_stays_a_plain_existence_check_in_a_shared_registry(monkeypatch, tmp_path):
    """`session_exists` also answers for the control session, which carries no
    project tag (its name is already per project), so the shared-registry
    ownership gate must not reach it: gated, a prune in an operator's honoured
    root read its own ctl session as absent and swept nothing.

    Ablate by moving the gate back into `session_exists` and this fails."""

    class _UntaggedCtl(_SharedRegistryWithForeignSession):
        def has_session(self, name):
            return name == "ctl-under-test"

        def list_sessions_reporting(self, *, on_fault=None):
            return ["ctl-under-test"]

        def session_options(self, _option):
            return {}

    monkeypatch.setattr(launch, "get_multiplexer", lambda: _UntaggedCtl())
    monkeypatch.setattr(runs, "_SETTLED_PROJECT", tmp_path)

    assert launch.session_exists("ctl-under-test") is True
    assert launch.agent_session_exists("ctl-under-test") is False


class _HonouredRegistry:
    """A namespacing backend whose registry in force is `root`."""

    def __init__(self, root):
        self._root = root

    def has_registry_namespace(self):
        return True

    def registry_root(self):
        return self._root


def _write_honour_flag(project: Path, on: bool) -> None:
    from bmad_loop import policy as policy_mod

    path = project / policy_mod.POLICY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"[mux]\nhonor_ambient_psmux_data_dir = {'true' if on else 'false'}\n", encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("root", "flag_now", "drift"),
    [
        ("pinned", False, True),  # started honouring, switch turned off since
        ("pinned", True, False),  # still honouring
        ("derived", True, False),  # switch turned on since, but nothing was displaced to honour
        ("derived", False, False),  # unchanged
    ],
)
def test_registry_drift_predicts_where_a_child_would_settle(
    monkeypatch, tmp_path, root, flag_now, drift
):
    """The detached child re-reads the switch from policy.toml and settles its
    registry from the root it inherits (this process's). A TUI that started
    honouring the operator's root and then had the switch turned off would
    launch into a registry it does not watch; the other three combinations
    land where the TUI looks.

    Ablate the `child == root` comparison (never refuse) and the first row
    fails."""
    in_force = (
        str(tmp_path / "pinned") if root == "pinned" else str(runs.mux_registry_root(tmp_path))
    )
    _write_honour_flag(tmp_path, flag_now)
    monkeypatch.setattr(runs, "_SETTLED_PROJECT", tmp_path)

    refusal = launch._registry_drift(tmp_path, _HonouredRegistry(in_force))

    assert (refusal is not None) is drift
    if drift:
        assert "restart the TUI" in refusal and in_force in refusal


def test_registry_drift_names_an_unreadable_policy(monkeypatch, tmp_path):
    """A policy.toml that cannot be read is not a switch turned off: the child
    falls back to off as well, so the launch is still refused, but the refusal
    names the real cause rather than claiming the switch changed — and a
    restart would not help, fixing the policy would.

    Ablate the fault arm and the refusal says the switch changed."""
    from bmad_loop import policy as policy_mod

    pinned = str(tmp_path / "pinned")
    path = tmp_path / policy_mod.POLICY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[mux\nhonor_ambient_psmux_data_dir = true\n", encoding="utf-8")
    monkeypatch.setattr(runs, "_SETTLED_PROJECT", tmp_path)

    refusal = launch._registry_drift(tmp_path, _HonouredRegistry(pinned))

    assert refusal is not None
    assert refusal.startswith("policy.toml could not be read (")
    assert "fix the policy, then launch" in refusal and pinned in refusal
    assert "changed since this TUI started" not in refusal


def test_registry_drift_refuses_after_the_switch_was_turned_on(monkeypatch, tmp_path):
    """The switch turned ON under a TUI that overrode the operator's root R:
    its children inherit the derived root and stay there, while every shell
    carrying R would now honour it — runs started from the two places would land
    in two registries. The TUI cannot follow without a restart, so it refuses.

    Ablate the flip-ON arm in `_registry_drift` and this returns None."""
    from bmad_loop.adapters import psmux_backend

    derived = str(runs.mux_registry_root(tmp_path))
    theirs = str(tmp_path / "their-own-registry")
    _write_honour_flag(tmp_path, True)
    monkeypatch.setattr(runs, "_SETTLED_PROJECT", tmp_path)
    monkeypatch.setattr(psmux_backend, "_DISPLACED_ROOT", theirs)

    refusal = launch._registry_drift(tmp_path, _HonouredRegistry(derived))

    assert refusal is not None
    assert refusal.startswith("[mux] honor_ambient_psmux_data_dir was turned on")
    assert derived in refusal and theirs in refusal and "restart the TUI" in refusal


@pytest.mark.parametrize("displaced", ["none", "unhonourable"])
def test_registry_drift_has_nothing_to_refuse_without_an_honourable_displaced_root(
    monkeypatch, tmp_path, displaced
):
    """The control: a TUI started without R in its environment displaced nothing
    and cannot know R, and a displaced value the rule would not honour anyway (a
    derived-registry shape) leaves every shell on the derived root too.

    Ablate the `resolve_psmux_registry_root(...) == displaced` condition and the
    second row refuses."""
    from bmad_loop.adapters import psmux_backend

    derived = runs.mux_registry_root(tmp_path)
    if displaced == "unhonourable":
        other = tmp_path / "elsewhere" / derived.parent.name / derived.name
        monkeypatch.setattr(psmux_backend, "_DISPLACED_ROOT", str(other))
    _write_honour_flag(tmp_path, True)
    monkeypatch.setattr(runs, "_SETTLED_PROJECT", tmp_path)

    assert launch._registry_drift(tmp_path, _HonouredRegistry(str(derived))) is None


class _ParkingRegistry(_HonouredRegistry):
    """A namespacing (or not) backend that records the argv each parked window
    would run."""

    def __init__(self, root, *, namespaced=True):
        super().__init__(root)
        self._namespaced = namespaced
        self.argvs: list[list[str]] = []

    def has_registry_namespace(self):
        return self._namespaced

    def new_parked_window(self, session, name, cwd, argv, return_opt):
        self.argvs.append(list(argv))
        return "@7"

    def set_window_option(self, window, option, value):
        pass


def _park(monkeypatch, tmp_path, mux) -> list[str]:
    monkeypatch.setattr(launch, "get_multiplexer", lambda: mux)
    monkeypatch.setattr(launch, "mux_usable", lambda _m: True)
    monkeypatch.setattr(launch, "_ensure_ctl_session", lambda _p: "ctl")
    launch.start_detached(tmp_path, ["resume", "--project", str(tmp_path)], "RID", "resume")
    (argv,) = mux.argvs
    return argv


def test_start_detached_forwards_the_displaced_registry(monkeypatch, tmp_path):
    """The child inherits the derived root and so displaces nothing; without
    the launcher's record a TUI-launched resume or cleanup never sweeps the
    operator's pre-#537 registry. Forwarded top-level, ahead of the subcommand.

    Ablate the forwarding in `start_detached` and the option is absent."""
    from bmad_loop.adapters import psmux_backend

    theirs = str(tmp_path / "their-own-registry")
    monkeypatch.setattr(psmux_backend, "_DISPLACED_ROOT", theirs)

    derived = str(tmp_path / "derived")
    argv = _park(monkeypatch, tmp_path, _ParkingRegistry(derived))

    assert argv == launch.cli_argv(
        "--ctl-launch",
        f"--state-root={runs.state_root()}",
        f"--registry-root={derived}",
        f"--displaced-registry-root={theirs}",
        "resume",
        "--project",
        str(tmp_path),
    )


@pytest.mark.parametrize("case", ["nothing-displaced", "namespace-less", "displaced-in-force"])
def test_start_detached_omits_it_without_a_displaced_root(monkeypatch, tmp_path, case):
    """Nothing to forward — nothing displaced, a transport with no registry, or
    a displaced root that is the one in force — leaves the option out.

    Ablate the `has_registry_namespace()` gate and the second row forwards."""
    from bmad_loop.adapters import psmux_backend

    in_force = str(tmp_path / "derived")
    if case != "nothing-displaced":
        displaced = in_force if case == "displaced-in-force" else str(tmp_path / "theirs")
        monkeypatch.setattr(psmux_backend, "_DISPLACED_ROOT", displaced)
    mux = _ParkingRegistry(in_force, namespaced=case != "namespace-less")

    argv = _park(monkeypatch, tmp_path, mux)

    registry = [] if case == "namespace-less" else [f"--registry-root={in_force}"]
    assert argv == launch.cli_argv(
        "--ctl-launch",
        f"--state-root={runs.state_root()}",
        *registry,
        "resume",
        "--project",
        str(tmp_path),
    )


def test_start_detached_skips_a_corruptible_displaced_root(monkeypatch, tmp_path):
    """A share root with whitespace keeps its trailing separator through
    normalisation, and that is the shape Windows PowerShell older than 7.3
    corrupts in a parked window's argv (ADR 0001 §6). Not forwarding it is the
    behaviour before the option existed; forwarding it would name a registry
    nobody used. The positive control — the same share one level down — is
    forwarded, so the skip is the shape and not the share.

    `isabs` is answered for these two literals so the win32 shape runs on POSIX
    too. Ablate the skip and the first launch forwards."""
    from bmad_loop.adapters import psmux_backend

    share_root = r"\\srv\my share" + "\\"
    below = r"\\srv\my share\registry"
    real_isabs = os.path.isabs
    monkeypatch.setattr(os.path, "isabs", lambda p: p in (share_root, below) or real_isabs(p))
    monkeypatch.setattr(psmux_backend, "_DISPLACED_ROOT", share_root)

    argv = _park(monkeypatch, tmp_path, _ParkingRegistry(str(tmp_path / "derived")))
    assert not any(a.startswith("--displaced-registry-root=") for a in argv)

    monkeypatch.setattr(psmux_backend, "_DISPLACED_ROOT", below)
    argv = _park(monkeypatch, tmp_path, _ParkingRegistry(str(tmp_path / "derived")))
    assert argv[6] == f"--displaced-registry-root={below}"


def test_start_detached_hands_the_window_an_honoured_registry_root(monkeypatch, tmp_path):
    """An operator's honoured root is the one in force here, and a parked engine
    under `PSMUX_BARE_ENV` would not inherit it: it rides the argv, ahead of the
    subcommand, beside the state root.

    Ablate the `--registry-root` insertion in `start_detached` and this fails."""
    pinned = str(tmp_path / "their-pinned-registry")

    argv = _park(monkeypatch, tmp_path, _ParkingRegistry(pinned))

    assert argv[4:7] == [f"--state-root={runs.state_root()}", f"--registry-root={pinned}", "resume"]


def test_start_detached_on_an_out_of_tree_backend_uses_the_released_verbs(monkeypatch, tmp_path):
    """A backend declared with only the released signatures is handed the
    state root through the argv it already runs verbatim: `new_parked_window`
    receives exactly its five released parameters, and the recorded argv
    carries `--state-root=<root>` ahead of the subcommand. Nothing about the
    seam changed for it."""
    from test_multiplexer import StubMux

    class _ReleasedParkingMux(StubMux):
        def __init__(self):
            super().__init__()
            self.parked: list[tuple] = []
            self.tagged: list[tuple] = []

        def new_parked_window(self, session, name, cwd, argv, return_opt):
            self.parked.append((session, name, cwd, argv, return_opt))
            return "@9"

        def set_window_option(self, target, option, value):
            self.tagged.append((target, option, value))

    stub = _ReleasedParkingMux()
    monkeypatch.setattr(launch, "get_multiplexer", lambda: stub)

    assert (
        launch.start_detached(tmp_path, ["run", "--project", str(tmp_path)], "RID", "run") == "@9"
    )

    ((session, name, cwd, argv, return_opt),) = stub.parked
    assert (session, name, cwd, return_opt) == (
        launch.ctl_session(tmp_path),
        "run-RID",
        tmp_path,
        launch.RETURN_OPTION,
    )
    assert argv == launch.cli_argv(
        "--ctl-launch", f"--state-root={runs.state_root()}", "run", "--project", str(tmp_path)
    )
    assert stub.tagged == [("@9", runs.PROJECT_OPTION, runs.project_tag(tmp_path))]


def test_registry_drift_is_not_asked_of_an_unconfigured_process(monkeypatch, tmp_path):
    """Nothing to disagree with when this process never settled a registry for
    the project (library or test use): the live psmux tests drive launches
    under an isolated root without a CLI entry.

    Ablate the `settled_project()` precondition and this refuses."""
    _write_honour_flag(tmp_path, False)
    monkeypatch.setattr(runs, "_SETTLED_PROJECT", None)

    assert launch._registry_drift(tmp_path, _HonouredRegistry(str(tmp_path / "pinned"))) is None


def test_start_detached_refuses_a_launch_into_a_registry_it_does_not_watch(monkeypatch, tmp_path):
    """The refusal sits at the one mutation every TUI launch converges on, ahead
    of the control-session mint, and reaches the operator as a LaunchError.

    Ablate the `_registry_drift` call in `start_detached` and the ctl session is
    minted."""
    minted: list[Path] = []
    _write_honour_flag(tmp_path, False)
    monkeypatch.setattr(runs, "_SETTLED_PROJECT", tmp_path)
    monkeypatch.setattr(
        launch, "get_multiplexer", lambda: _HonouredRegistry(str(tmp_path / "pinned"))
    )
    monkeypatch.setattr(launch, "mux_usable", lambda _m: True)
    monkeypatch.setattr(launch, "_ensure_ctl_session", lambda p: minted.append(p) or "ctl")

    with pytest.raises(launch.LaunchError, match="restart the TUI"):
        launch.start_detached(tmp_path, ["run"], "20260611-100000-aaaa", "run")
    assert minted == []


def test_attach_plan_reports_a_ctl_lookup_fault_and_reaches_the_agent(monkeypatch):
    # #750: a ctl listing that could not be read goes to on_fault, and the plan
    # carries on exactly as with no ctl window — here to the live agent
    # session. Ablation: let the raise propagate and the attach is refused for
    # a window it could not even check.
    def boom(proj, rid):
        raise MultiplexerError("could not list the windows of bmad-loop-ctl")

    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(launch, "ctl_window_lookup", boom)
    monkeypatch.setattr(launch, "agent_session_exists", lambda s: True)
    monkeypatch.setattr(launch, "decision_pending", lambda rd: True)
    monkeypatch.setattr(launch, "select_agent_window", lambda p, r: None)
    faults: list[str] = []
    plan, unproven = launch.attach_plan(Path("/proj"), "RID", on_fault=faults.append)
    assert plan == (["tmux", "attach", "-t", "=bmad-loop-RID"], None)
    assert unproven == 0
    assert faults == ["could not list the windows of bmad-loop-ctl"]
    # Without a sink the fault is not swallowed: it propagates.
    with pytest.raises(MultiplexerError):
        launch.attach_plan(Path("/proj"), "RID")


def test_run_captured_merges_streams(monkeypatch):
    def fake(argv, **kwargs):
        assert argv[:3] == [sys.executable, "-m", "bmad_loop.cli"]
        assert argv[3:] == ["validate", "--project", "/p"]
        # encoding= puts subprocess in text mode without setting the `text`
        # kwarg, so assert on the decoding that is actually pinned. UTF-8 at
        # errors="replace" is the point: text=True would decode with the
        # locale encoding at errors="strict" (the #200 failure family).
        assert kwargs.get("capture_output")
        assert kwargs.get("encoding") == "utf-8" and kwargs.get("errors") == "replace"
        return subprocess.CompletedProcess(argv, 1, stdout="ok line", stderr="FAIL line\n")

    monkeypatch.setattr(launch.subprocess, "run", fake)
    rc, out = launch.run_captured(["validate", "--project", "/p"])
    assert rc == 1
    assert out == "ok line\nFAIL line\n"


def test_run_captured_streams_keeps_stderr_off_stdout(monkeypatch):
    """The reason the seam exists: a caller parsing stdout as one JSON document
    must not receive a dependency's stderr warning appended to it. Merged, this
    is exactly the input that makes json.loads raise "Extra data"."""
    payload = '{"schema_version": 1, "ok": true}'

    def fake(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv, 0, stdout=payload, stderr="DeprecationWarning: whatever\n"
        )

    monkeypatch.setattr(launch.subprocess, "run", fake)
    rc, out, err = launch.run_captured_streams(["validate", "--project", "/p", "--json"])
    assert rc == 0
    assert out == payload
    assert "DeprecationWarning" in err
    assert json.loads(out) == {"schema_version": 1, "ok": True}
    # and the merging caller still gets the blob it wants, from the same call
    assert launch.run_captured(["validate", "--project", "/p"])[1] == (
        payload + "\nDeprecationWarning: whatever\n"
    )


def test_run_captured_streams_real_subprocess():
    """End-to-end: the module really is invocable as `python -m bmad_loop.cli`. The
    separated form against the real CLI: a `--json` document parses off stdout
    alone, with stderr empty (the machine.py purity contract)."""
    rc, out, err = launch.run_captured_streams(["--version"])
    assert rc == 0
    assert "bmad-loop" in out
    assert err == ""
    # with stderr empty, the merging wrapper hands stdout back unchanged
    assert launch.run_captured(["--version"]) == (rc, out)


# ------------------------------------------- stale state-root warning (#731)


def _posix_env(monkeypatch, **env: str) -> dict[str, str]:
    """Fake the POSIX cascade and set exactly ``env`` among its inputs for this
    process, the launcher. Returns ``env`` for scripting a pane alike."""
    monkeypatch.setattr(runs.sys, "platform", "linux")
    for name in runs.state_root_inputs():
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return env


def _launch_against(monkeypatch, tmp_path: Path, fake: FakeRun) -> list[str]:
    """Launch a run against ``fake``; returns what reached the warn sink."""
    warned: list[str] = []
    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(launch, "warn_sink", warned.append)
    launch.start_run_detached(tmp_path, "RID")
    assert fake.by_verb("new-window"), "the warning must never block the launch"
    return warned


@pytest.mark.parametrize("reuse", [True, False], ids=["reused", "created"])
def test_stale_server_root_warns_once_after_either_arm(monkeypatch, tmp_path: Path, reuse):
    """A server started under another root hands every new pane that root —
    on a reused control session AND on one created just now, since a new
    session on a stale server inherits its global env too. One note names
    both roots, through the sink, once per process; the launch goes ahead.

    Ablation: drop the `_warn_if_stale_state_root` call from
    `_ensure_ctl_session` and both rows fail on the empty sink."""
    home = str(tmp_path / "home")
    _posix_env(monkeypatch, **{envvars.STATE_DIR: str(tmp_path / "s2"), "HOME": home})
    pane = {envvars.STATE_DIR: str(tmp_path / "s1"), "HOME": home}
    fake = FakeRun(has_session_rc=0 if reuse else 1, pane_env=pane)

    warned = _launch_against(monkeypatch, tmp_path, fake)
    assert len(warned) == 1
    assert str(tmp_path / "s1") in warned[0] and str(tmp_path / "s2") in warned[0]
    assert "Runs launched from this TUI are unaffected" in warned[0]

    queries = len(fake.by_verb("show-environment"))
    launch.start_run_detached(tmp_path, "RID2")
    assert len(warned) == 1  # once per process
    assert len(fake.by_verb("show-environment")) == queries  # and no re-asking


def test_warns_when_only_xdg_state_home_differs(monkeypatch, tmp_path: Path):
    """Neither side sets the override, but the pane's default cascade still
    lands elsewhere: the comparison is of resolved roots, from every input."""
    home = str(tmp_path / "home")
    _posix_env(monkeypatch, XDG_STATE_HOME=str(tmp_path / "x2"), HOME=home)
    pane = {"XDG_STATE_HOME": str(tmp_path / "x1"), "HOME": home}

    warned = _launch_against(monkeypatch, tmp_path, FakeRun(pane_env=pane))
    assert len(warned) == 1 and str(tmp_path / "x1" / "bmad-loop") in warned[0]


def test_silent_when_an_override_names_the_default_root(monkeypatch, tmp_path: Path):
    """An override that names exactly the root the pane's default reaches is
    the same root: equal resolutions never warn, whichever inputs made them.

    Ablation: compare the raw override values instead of resolved roots and
    this warns."""
    xdg = str(tmp_path / "xdg")
    _posix_env(
        monkeypatch,
        **{envvars.STATE_DIR: str(tmp_path / "xdg" / "bmad-loop"), "XDG_STATE_HOME": xdg},
    )
    pane = {"XDG_STATE_HOME": xdg}

    assert _launch_against(monkeypatch, tmp_path, FakeRun(pane_env=pane)) == []


def test_warns_when_the_pane_value_is_relative(monkeypatch, tmp_path: Path):
    """A relative inherited override is refused by the pane's own resolution,
    so the pane cannot land on the launcher's root: a mismatch, not a crash."""
    _posix_env(monkeypatch, **{envvars.STATE_DIR: str(tmp_path / "s2")})
    pane = {envvars.STATE_DIR: "relative/state"}

    warned = _launch_against(monkeypatch, tmp_path, FakeRun(pane_env=pane))
    assert len(warned) == 1 and "no usable state root" in warned[0]


def test_unknown_is_silent_but_a_query_fault_is_reported(monkeypatch, tmp_path: Path):
    """A failed query makes the comparison unknown: no mismatch is claimed,
    but the fault itself reaches the sink rather than vanishing into silence.

    Ablation: drop the `on_fault=fault` argument in `_warn_if_stale_state_root`
    and the sink is empty."""
    _posix_env(monkeypatch, **{envvars.STATE_DIR: str(tmp_path / "s2")})
    fake = FakeRun(env_stderr="no server running on /tmp/tmux-1000/default\n")

    warned = _launch_against(monkeypatch, tmp_path, fake)
    assert len(warned) == 1
    assert "no server running" in warned[0] and "would resolve" not in warned[0]


def test_an_underivable_launcher_root_is_reported_by_the_check(monkeypatch, tmp_path: Path):
    """With no root of its own there is nothing to compare: the check says so
    through the sink and raises nothing. Refusing is the launcher's job (below)."""
    _posix_env(monkeypatch, **{envvars.STATE_DIR: "relative/state"})
    warned: list[str] = []
    monkeypatch.setattr(tmux_base.subprocess, "run", FakeRun())
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(launch, "warn_sink", warned.append)

    launch._ensure_ctl_session(tmp_path)
    assert len(warned) == 1 and envvars.STATE_DIR in warned[0]


def test_a_ctl_session_setup_warning_reaches_the_sink(monkeypatch, tmp_path: Path):
    """Textual captures stderr for the whole TUI run, so a step the backend
    could not finish at create (psmux turning a user's destroy-unattached off)
    is routed to the sink as well. Ablation: drop the take_setup_notes read
    and the sink is empty."""

    class _Mux:
        notes: list[str] = []

        def has_session(self, name):
            return False

        def new_session(self, name, project):
            self.notes = [f"could not set destroy-unattached off on {name}"]

        def take_setup_notes(self):
            notes, self.notes = self.notes, []
            return notes

    warned: list[str] = []
    monkeypatch.setattr(launch, "get_multiplexer", lambda: _Mux())
    monkeypatch.setattr(launch.runs, "ctl_session_for", lambda project, mux: "ctl")
    monkeypatch.setattr(launch, "_warn_if_stale_state_root", lambda mux, name: None)
    monkeypatch.setattr(launch, "warn_sink", warned.append)
    assert launch._ensure_ctl_session(tmp_path) == "ctl"
    assert warned == ["could not set destroy-unattached off on ctl"]


def test_an_underivable_launcher_root_refuses_the_launch(monkeypatch, tmp_path: Path):
    """A launcher that cannot name a state root cannot hand the window one, and
    omitting `--state-root` would let the engine inherit whatever root the
    server holds, where this launcher never looks. So the launch is refused
    before anything is minted.

    Ablation: fall back to omitting the option instead of raising and a window
    is minted."""
    _posix_env(monkeypatch, **{envvars.STATE_DIR: "relative/state"})
    fake = FakeRun()
    monkeypatch.setattr(tmux_base.subprocess, "run", fake)
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")

    with pytest.raises(launch.LaunchError, match="no state root"):
        launch.start_run_detached(tmp_path, "RID")
    assert fake.by_verb("new-session") == [] and fake.by_verb("new-window") == []


def test_without_a_sink_the_warning_goes_to_stderr(monkeypatch, tmp_path: Path, capsys):
    """The CLI-side default: no sink installed means a `note:` line."""
    _posix_env(monkeypatch, **{envvars.STATE_DIR: str(tmp_path / "s2")})
    pane = {envvars.STATE_DIR: str(tmp_path / "s1")}
    monkeypatch.setattr(tmux_base.subprocess, "run", FakeRun(pane_env=pane))
    monkeypatch.setattr(tmux_base.shutil, "which", lambda name: f"/usr/bin/{name}")

    launch.start_run_detached(tmp_path, "RID")
    assert "note: new shells in" in capsys.readouterr().err


def test_an_out_of_tree_backend_goes_through_both_arms_silently(
    monkeypatch, tmp_path: Path, capsys
):
    """A backend implementing only the released abstract set inherits the
    Unknown default: `_ensure_ctl_session` completes on the create arm and on
    the reuse arm, and nothing is warned on either channel."""
    from test_multiplexer import StubMux

    stub = StubMux()
    warned: list[str] = []
    monkeypatch.setattr(launch, "get_multiplexer", lambda: stub)
    monkeypatch.setattr(launch, "warn_sink", warned.append)
    _posix_env(monkeypatch, **{envvars.STATE_DIR: str(tmp_path / "s2")})

    name = launch._ensure_ctl_session(tmp_path)  # create
    assert launch._ensure_ctl_session(tmp_path) == name  # reuse
    assert stub.calls == ["has_session", "new_session", "has_session"]
    assert stub.inherited_env(name, "HOME") is None
    assert warned == []
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("pane_home", "warns"),
    [pytest.param(None, False, id="unset-takes-passwd"), pytest.param("", True, id="empty")],
)
def test_pane_home_unset_and_empty_are_different_inputs(
    monkeypatch, tmp_path: Path, pane_home, warns
):
    """An inherited HOME confirmed absent takes the passwd fallback, exactly as
    the launcher's own absent HOME does — the same root, silent. An inherited
    `HOME=""` is present and folds to `/`, which no cascade accepts — a mismatch.
    Folding the two would hide the second.

    Ablation: keep only truthy answers in the pane mapping (`if value:`) and the
    `empty` row stops warning."""
    _posix_env(monkeypatch)  # the launcher: no override, no XDG, no HOME
    monkeypatch.setattr(runs, "passwd_home", lambda: str(tmp_path / "pw"))
    pane = {} if pane_home is None else {"HOME": pane_home}

    warned = _launch_against(monkeypatch, tmp_path, FakeRun(pane_env=pane))
    assert len(warned) == int(warns)
    if warns:
        assert "no usable state root" in warned[0]


def test_the_comparison_skips_the_passwd_lookup_it_does_not_need(monkeypatch, tmp_path: Path):
    """Both sides resolve from an override, so neither needs the passwd entry,
    and the comparison does not look it up."""
    _posix_env(monkeypatch, **{envvars.STATE_DIR: str(tmp_path / "s")})

    def no_lookup() -> str:
        raise AssertionError("passwd consulted although no side needs it")

    monkeypatch.setattr(runs, "passwd_home", no_lookup)
    assert _launch_against(monkeypatch, tmp_path, FakeRun()) == []


@pytest.mark.parametrize("launcher", ["s2", "s1"])
def test_stale_root_note_on_a_shared_server(monkeypatch, tmp_path: Path, launcher):
    """Two roots on one tmux server: a launcher under S2 against a
    `bmad-loop-ctl` whose new panes resolve S1 says that a command typed into
    one of its shells would use S1, and that its own runs are unaffected; a
    launcher under S1 against the same server stays silent. No remedy is
    offered: the session is shared by every project on the server, so no value
    set there is right for all of them, and the parked engine is handed its
    root anyway.

    Ablation: restore the `set-environment` / `kill-server` remedy and the S2
    row fails."""
    s1 = str(tmp_path / "s1")
    _posix_env(monkeypatch, **{envvars.STATE_DIR: str(tmp_path / launcher)})
    pane = {envvars.STATE_DIR: s1}

    warned = _launch_against(monkeypatch, tmp_path, FakeRun(has_session_rc=0, pane_env=pane))
    if launcher == "s1":
        assert warned == []
        return
    (note,) = warned
    assert note == (
        f"new shells in {runs.CTL_SESSION} resolve {s1}, not this TUI's state root "
        f"{tmp_path / 's2'}, so a bmad-loop command typed into one would use that root. "
        "Runs launched from this TUI are unaffected: each is handed its root (#731). "
        "A shell already open there can differ either way; no query can see it."
    )
    assert "set-environment" not in note and "kill-server" not in note


def test_silent_on_a_set_empty_inherited_override(monkeypatch, tmp_path: Path):
    """Unlike HOME, an empty override reads as unset: a pane reporting
    `BMAD_LOOP_STATE_DIR=` resolves exactly as if it had none, so with both
    defaults agreeing there is no mismatch to report.

    Ablation: read the override by key presence in `resolve_state_root` and
    the empty value refuses as relative, which warns."""
    home = str(tmp_path / "h")
    _posix_env(monkeypatch, HOME=home)
    pane = {envvars.STATE_DIR: "", "HOME": home}

    assert _launch_against(monkeypatch, tmp_path, FakeRun(pane_env=pane)) == []


# ------------------------------------- unavailable backend + evidence (#864)


def test_ctl_candidates_raise_for_an_unavailable_backend_with_a_recorded_window(
    monkeypatch, tmp_path: Path
):
    # A recorded ctl window says one of ours may still be standing on a server
    # this process cannot reach: an empty answer would read as nothing to prune.
    run_dir = _make_run(tmp_path, "20260101-000000-fin")
    (run_dir / "ctl-window").write_text("@7", encoding="utf-8")
    monkeypatch.setattr(launch, "mux_usable", lambda _m: False)
    monkeypatch.setattr(runs, "engine_liveness", lambda _rd: "dead")
    with pytest.raises(MultiplexerError, match="control window recorded for run 20260101"):
        launch.prunable_ctl_windows(tmp_path)
    with pytest.raises(MultiplexerError, match="is unavailable"):
        launch.prune_ctl_windows(tmp_path)


def test_ctl_candidates_raise_for_an_unavailable_backend_with_a_live_run(
    monkeypatch, tmp_path: Path
):
    run_dir = _make_run(tmp_path, "20260101-000000-live")
    monkeypatch.setattr(launch, "mux_usable", lambda _m: False)
    monkeypatch.setattr(runs, "engine_liveness", lambda rd: "alive" if rd == run_dir else "dead")
    with pytest.raises(MultiplexerError, match="live run 20260101-000000-live"):
        launch.prunable_ctl_windows(tmp_path)


def test_ctl_candidates_stay_empty_for_an_unavailable_backend_without_evidence(
    monkeypatch, tmp_path: Path, capsys
):
    # A host with no multiplexer and nothing of ours to reach: a clean scan,
    # silently — not a failure on every cleanup.
    _make_run(tmp_path, "20260101-000000-fin")
    monkeypatch.setattr(launch, "mux_usable", lambda _m: False)
    monkeypatch.setattr(runs, "engine_liveness", lambda _rd: "dead")
    assert launch.prunable_ctl_windows(tmp_path)[0] == []
    assert launch.prune_ctl_windows(tmp_path) == ([], [], [], [])
    assert capsys.readouterr().err == ""


def test_ctl_candidates_ignore_evidence_for_a_usable_backend(monkeypatch, tmp_path: Path):
    # The module pins a forced backend, which mux_usable trusts: the evidence
    # gate is never consulted and the scan runs as before, live run included.
    _killed, _probes = _ctl_prune_fake(monkeypatch, tmp_path)
    (runs.run_dir_for(tmp_path, "20260101-000000-live") / "ctl-window").write_text(
        "@9", encoding="utf-8"
    )
    monkeypatch.setattr(
        launch, "_ctl_window_evidence", lambda _p: pytest.fail("evidence read for a usable mux")
    )
    assert launch.prunable_ctl_windows(tmp_path)[0] == [
        "sweep-20260101-000000-dead",
        "run-20260101-000000-dead2",
    ]


def test_ctl_candidates_see_a_recorded_window_whose_run_lost_its_state_file(
    monkeypatch, tmp_path: Path
):
    # The record outlives a lost state.json, so the evidence listing is ungated.
    run_dir = runs.run_dir_for(tmp_path, "20260101-000000-fin")
    run_dir.mkdir(parents=True)
    (run_dir / "ctl-window").write_text("@7", encoding="utf-8")
    monkeypatch.setattr(launch, "mux_usable", lambda _m: False)
    monkeypatch.setattr(runs, "engine_liveness", lambda _rd: "dead")
    with pytest.raises(MultiplexerError, match="control window recorded for run 20260101"):
        launch.prunable_ctl_windows(tmp_path)


def test_ctl_candidates_count_an_unreadable_window_record_as_evidence(monkeypatch, tmp_path: Path):
    # A record that cannot be read (here: a directory where the file belongs)
    # still says a window was minted; reading it as absent would be clean.
    run_dir = _make_run(tmp_path, "20260101-000000-fin")
    (run_dir / "ctl-window").mkdir()
    monkeypatch.setattr(launch, "mux_usable", lambda _m: False)
    monkeypatch.setattr(runs, "engine_liveness", lambda _rd: "dead")
    with pytest.raises(MultiplexerError, match="control window recorded for run 20260101"):
        launch.prunable_ctl_windows(tmp_path)


def test_ctl_candidates_count_an_unstattable_window_record_as_evidence(monkeypatch, tmp_path: Path):
    # Only a proved absence is absence: a stat that fails otherwise counts.
    _make_run(tmp_path, "20260101-000000-fin")
    real_lstat = os.lstat

    def lstat(path, *args, **kwargs):
        if Path(path).name == "ctl-window":
            raise PermissionError("denied")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(launch.os, "lstat", lstat)
    monkeypatch.setattr(launch, "mux_usable", lambda _m: False)
    monkeypatch.setattr(runs, "engine_liveness", lambda _rd: "dead")
    with pytest.raises(MultiplexerError, match="control window recorded for run 20260101"):
        launch.prunable_ctl_windows(tmp_path)


def test_a_verified_prune_keeps_the_record_and_a_later_unavailable_scan_reports(
    monkeypatch, tmp_path: Path
):
    # Records are sticky evidence by decision: a verified kill does not prove
    # the run's other windows gone, so nothing drops the record with it.
    _ctl_prune_fake(monkeypatch, tmp_path, kill="lands")
    record = _make_run(tmp_path, "20260101-000000-dead2") / "ctl-window"
    record.write_text("@6", encoding="utf-8")
    removed, _survived, _unverifiable, _undetermined = launch.prune_ctl_windows(tmp_path)
    assert "run-20260101-000000-dead2" in removed
    assert record.read_text(encoding="utf-8") == "@6"
    monkeypatch.setattr(launch, "mux_usable", lambda _m: False)
    monkeypatch.setattr(runs, "engine_liveness", lambda _rd: "dead")
    with pytest.raises(MultiplexerError, match="control window recorded"):
        launch.prunable_ctl_windows(tmp_path)
