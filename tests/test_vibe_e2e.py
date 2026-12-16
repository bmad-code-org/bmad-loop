"""Executable verification ladder for the packaged `vibe` profile — steps 1-5.

Run in order on a machine that has the real `vibe` binary installed:

    uv run pytest tests/test_vibe_e2e.py -v

    test_01  profile is packaged, valid, and wired into the dialect/parser registries
    test_02  `bmad-loop probe-adapter vibe` scan runs against the binary
    test_03  LIVE: `probe-adapter vibe --probe` captures real hook payloads
             (needs vibe + tmux; skips cleanly without them)
    test_04  a scripted fake `vibe` completes a full session over REAL tmux through
             the generic adapter (needs tmux; zero tokens)
    test_05  LIVE: one real `vibe` turn through the adapter, usage read back from
             Vibe's session store. SPENDS REAL TOKENS — only runs with
             BMAD_VIBE_E2E_LIVE=1 AND vibe AND tmux present.

Steps 3-5 skip themselves when their host requirements are absent, per the
repo's `*_e2e.py`/`*_live.py` suffix convention (docs/testing.md).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import uuid

import pytest

from bmad_loop import cli
from bmad_loop.adapters.base import SessionSpec
from bmad_loop.adapters.generic import GenericTmuxAdapter
from bmad_loop.adapters.profile import HOOK_DIALECTS, USAGE_PARSERS, get_profile
from bmad_loop.policy import LimitsPolicy, Policy
from bmad_loop.tokens import read_usage, resolve_transcript

HAVE_TMUX = sys.platform != "win32" and shutil.which("tmux") is not None


def _vibe_version() -> tuple[int, int, int] | None:
    binary = shutil.which("vibe")
    if binary is None:
        return None
    try:
        proc = subprocess.run([binary, "--version"], capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    match = re.search(rb"(\d+)\.(\d+)\.(\d+)", proc.stdout + proc.stderr)
    if match is None:
        return None
    major, minor, patch = (int(g) for g in match.groups())
    return (major, minor, patch)


# The profile's flags (--session-id, --auto-approve, --model) exist only on
# vibe >= 3.2.3 (CHANGELOG: --session-id added in 3.2.3); 2.x builds reject them.
VIBE_MIN = (3, 2, 3)
VIBE_VERSION = _vibe_version()
HAVE_VIBE = VIBE_VERSION is not None and VIBE_VERSION >= VIBE_MIN
LIVE_OPT_IN = os.environ.get("BMAD_VIBE_E2E_LIVE") == "1"


def _make_adapter(tmp_path, binary: str | None):
    run_dir = tmp_path / f"run-{uuid.uuid4().hex[:8]}"
    profile = get_profile("vibe")
    events_dir = tmp_path / "state" / run_dir.name / "events"
    return GenericTmuxAdapter(
        run_dir=run_dir,
        policy=Policy(limits=LimitsPolicy()),
        profile=profile,
        binary=binary,
        events_dir=events_dir,
    ), events_dir


def _spec(
    tmp_path, prompt: str, events_dir, timeout_s: float = 60.0, extra_env: dict | None = None
):
    # The ENGINE normally injects these (engine.py:10233); calling adapter.run
    # directly means the test must supply them, or the session's hooks have no
    # channel and the pane dies instantly.
    env = {
        "BMAD_LOOP_MODE": "1",
        "BMAD_LOOP_TASK_ID": "vibe-e2e-1",
        "BMAD_LOOP_RUN_DIR": str(tmp_path / "run-x"),
        "BMAD_LOOP_EVENTS_DIR": str(events_dir),
    }
    if extra_env:
        env.update(extra_env)
    return SessionSpec(
        task_id="vibe-e2e-1",
        role="dev",
        prompt=prompt,
        cwd=tmp_path,
        env=env,
        model="mistral-large-latest",
        timeout_s=timeout_s,
    )


def test_00_preconditions_report(capsys):
    """Step 0: automatic precondition check — no manual `which`/`--version` needed.

    Always runs and prints the checklist (visible with `-s`). The always-on steps
    (1-2) need nothing beyond this repo. The live steps (3-5) need `vibe` >= 3.2.3
    and tmux; step 5 additionally needs BMAD_VIBE_E2E_LIVE=1. If you opted into
    live runs and a precondition is missing, this FAILS with the exact gap instead
    of letting later steps skip silently."""
    lines = [
        f"vibe binary: {shutil.which('vibe') or 'NOT FOUND'}",
        f"vibe version: {'.'.join(map(str, VIBE_VERSION)) if VIBE_VERSION else 'unknown'}"
        f" (profile requires >= {'.'.join(map(str, VIBE_MIN))})",
        f"tmux: {shutil.which('tmux') or 'NOT FOUND'}",
        f"live opt-in BMAD_VIBE_E2E_LIVE: {os.environ.get('BMAD_VIBE_E2E_LIVE') or 'unset'}",
    ]
    with capsys.disabled():
        print("\npreconditions:\n  " + "\n  ".join(lines))
    if LIVE_OPT_IN:
        missing = []
        if VIBE_VERSION is None or VIBE_VERSION < VIBE_MIN:
            missing.append(f"vibe >= {'.'.join(map(str, VIBE_MIN))}")
        if not HAVE_TMUX:
            missing.append("tmux")
        if missing:
            pytest.fail(
                "live e2e requested (BMAD_VIBE_E2E_LIVE=1) but missing: " + ", ".join(missing)
            )


def test_01_vibe_profile_packaged_and_valid():
    """Step 1: the profile ships packaged and validates against the registries."""
    profile = get_profile("vibe")
    assert profile.binary == "vibe"
    assert profile.hooks.dialect in HOOK_DIALECTS
    assert profile.hooks.dialect == "vibe-hooks-toml"
    assert profile.hooks.config_path == ".vibe/hooks.toml"
    assert profile.usage_parser in USAGE_PARSERS
    assert profile.session_id_flag == "--session-id"
    assert profile.hooks.events["post_agent"] == "Stop"
    assert profile.hooks.events["session_start"] == "SessionStart"
    assert profile.hooks.notification_types.get("approval_requested") == "PermissionPrompt"


def test_02_probe_adapter_scan_runs(tmp_path):
    """Step 2: `probe-adapter vibe` (scan mode) produces a report against the binary."""
    binary = shutil.which("vibe") or "true"
    rc = cli.main(
        ["probe-adapter", "vibe", "--project", str(tmp_path), "--binary", binary, "--json"]
    )
    assert rc == 0


@pytest.mark.skipif(
    not (HAVE_VIBE and HAVE_TMUX),
    reason=f"live probe needs `vibe` >= {'.'.join(map(str, VIBE_MIN))} and tmux "
    f"(found version: {'.'.join(map(str, VIBE_VERSION)) if VIBE_VERSION else 'none'})",
)
def test_03_probe_adapter_live_captures_hook_payloads(tmp_path):
    """Step 3 (LIVE, one trivial turn): --probe captures the real hook payload shape."""
    out = tmp_path / "probe.json"
    rc = cli.main(
        [
            "probe-adapter",
            "vibe",
            "--probe",
            "--project",
            str(tmp_path),
            "--timeout",
            "300",  # one real model turn + vibe app-server startup; default 90s is tight
            "--json",
            "--out",
            str(out),
        ]
    )
    assert rc == 0, "probe-adapter --probe failed; see its report for the live payload"
    report = json.loads(out.read_text(encoding="utf-8"))
    text = json.dumps(report)
    assert "post_agent" in text, "no post_agent hook event captured — Stop mapping unverified"
    assert "session_start" in text, "no session_start hook event captured"


# A scripted fake `vibe`: accepts (and ignores) the profile's flags, pins the
# session id passed via --session-id, fires SessionStart then Stop itself, and
# stays alive briefly so the window is still up when Stop lands.
FAKE_VIBE = r"""#!/usr/bin/env bash
set -e
sid="fake-vibe-1"
while [ $# -gt 0 ]; do
  case "$1" in
    --session-id) sid="$2"; shift 2 ;;
    *) shift ;;
  esac
done
tid="${BMAD_LOOP_TASK_ID:-vibe-e2e-1}"
ed="${BMAD_LOOP_EVENTS_DIR:-/tmp/bmad-vibe-fake-events}"
rd="${BMAD_LOOP_RUN_DIR:-/tmp/bmad-vibe-fake-run}"
mkdir -p "$ed" "$rd/tasks/$tid"
ts=$(date +%s%N)
printf '{"ts": %s, "event": "SessionStart", "task_id": "%s", "session_id": "%s"}' \
  "$ts" "$tid" "$sid" > "$ed/$ts-$tid-SessionStart.json"
# a terminal result artifact BEFORE Stop, so the post-Stop window death reads
# as a completed session, not a crash (mirrors the stories-e2e fake CLI)
printf '{"status": "done"}' > "$rd/tasks/$tid/result.json"
ts2=$(( ts + 1 ))
printf '{"ts": %s, "event": "Stop", "task_id": "%s", "session_id": "%s"}' \
  "$ts2" "$tid" "$sid" > "$ed/$ts2-$tid-Stop.json"
# stay alive until the orchestrator kills the window after Stop
sleep 30
"""


@pytest.mark.skipif(not HAVE_TMUX, reason="fake-vibe e2e drives a real tmux server")
def test_04_fake_vibe_completes_over_real_tmux(tmp_path, monkeypatch, force_tmux_backend):
    """Step 4 (zero tokens): a scripted fake `vibe` runs a full session through the
    generic adapter over real tmux — launch flags, --session-id pinning, hook
    attribution and Stop-driven completion all exercised."""
    fake = tmp_path / "bin" / "vibe"
    fake.parent.mkdir(parents=True)
    fake.write_text(FAKE_VIBE, encoding="utf-8")
    fake.chmod(0o755)
    adapter, events_dir = _make_adapter(tmp_path, binary=str(fake))
    result = adapter.run(_spec(tmp_path, "do the thing", events_dir))
    log = adapter.logs_dir / "vibe-e2e-1.log"
    pane = log.read_text(encoding="utf-8", errors="replace") if log.is_file() else "<no pane log>"
    assert result.status == "completed", f"{result}\npane log:\n{pane}"
    assert result.stop_seen
    assert result.session_id == "fake-vibe-1"


@pytest.mark.skipif(
    not (LIVE_OPT_IN and HAVE_VIBE and HAVE_TMUX),
    reason="LIVE real-model turn: set BMAD_VIBE_E2E_LIVE=1 and have `vibe` >= 3.2.3 + tmux; spends real tokens",
)
def test_05_live_real_vibe_turn_and_usage(tmp_path, monkeypatch, force_tmux_backend):
    """Step 5 (LIVE, real tokens): one real `vibe` turn through the adapter, then the
    usage parser reads Vibe's own session store (~/.vibe/logs/session/<id>/meta.json)."""
    home = tmp_path / "home"
    (home / ".vibe").mkdir(parents=True)
    adapter, events_dir = _make_adapter(tmp_path, binary=shutil.which("vibe"))
    spec = _spec(
        tmp_path,
        "Reply with exactly: OK",
        events_dir,
        timeout_s=180.0,
        extra_env={"HOME": str(home), "VIBE_HOME": str(home / ".vibe")},
    )
    result = adapter.run(spec)
    assert result.status == "completed", result
    assert result.session_id, "expected the --session-id pin to be reported"
    meta = resolve_transcript("vibe-session-meta", result.session_id, {"HOME": str(home)})
    assert meta is not None, "no meta.json under the scratch VIBE_HOME for the pinned id"
    usage = read_usage("vibe-session-meta", meta)
    assert usage is not None and usage.input_tokens + usage.output_tokens > 0
