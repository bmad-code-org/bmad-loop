"""The coordinator mixin's composition seams: where it sits in an engine's MRO,
and the base engine's DEFERRED lane-head hook it builds on."""

from __future__ import annotations

import pytest
from conftest import ticket_row
from test_coordinator_engine import (
    FakeWorkerSpawner,
    TickClock,
    _lodge,
    _tree,
    make_coordinator,
)
from test_sweep import make_sweep

from bmad_loop.checkpoints import CheckpointFlowMixin
from bmad_loop.coordinator import Drain
from bmad_loop.coordinator_flow import CoordinatorFlowMixin
from bmad_loop.model import Phase, StoryTask
from bmad_loop.runs import STOP_REQUEST_FILE
from bmad_loop.sweep import SweepEngine
from bmad_loop.tickets_engine import TicketsEngine


def test_graceful_stop_override_wins_over_checkpoint_mixin(project_v7):
    """The checkpoint mixin's `_graceful_stop_pending` does not call super, so
    the coordinator's must come first in the MRO to be the one that runs: under a
    standing ``stop`` drain a stop is pending with no request file left, and
    under a pause drain a lodged request is not.
    Ablation (performed): swap the bases to
    ``(CheckpointFlowMixin, CoordinatorFlowMixin, Engine)`` — the MRO check
    FAILS, and without it so does the stop-drain reading."""
    mro = TicketsEngine.__mro__
    assert mro.index(CoordinatorFlowMixin) < mro.index(CheckpointFlowMixin)

    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=FakeWorkerSpawner(), clock=TickClock()
    )
    engine.run_dir.mkdir(parents=True, exist_ok=True)
    assert engine._coordinating
    engine._coordination_resumed = True

    engine.state.draining = Drain(reason="stop", trigger_unit="").to_dict()
    assert engine._graceful_stop_pending()

    engine.state.draining = Drain(reason="pause", trigger_unit="1.1").to_dict()
    _lodge(engine, "graceful")
    assert not engine._graceful_stop_pending()


def test_graceful_stop_fallthrough_on_an_engine_without_checkpoint_mixin(project):
    """`SweepEngine` composes the coordinator mixin with no checkpoint mixin, so
    with no drain standing the mixin's ``super()`` call reaches the base engine:
    it answers the stop-request file check instead of raising AttributeError,
    whether or not coordination has resumed.
    Ablation (performed): delete `Engine._graceful_stop_pending` — the first call
    raises AttributeError and this FAILS."""
    assert CheckpointFlowMixin not in SweepEngine.__mro__
    engine, _ = make_sweep(project, [])
    engine.run_dir.mkdir(parents=True, exist_ok=True)
    assert engine._drain() is None

    for resumed in (False, True):
        engine._coordination_resumed = resumed
        assert not engine._graceful_stop_pending()
        request = engine.run_dir / STOP_REQUEST_FILE
        request.write_text('{"mode": "graceful"}', encoding="utf-8")
        assert engine._graceful_stop_pending()
        request.unlink()


def test_lane_step_settles_a_deferred_head_before_popping(project_v7, monkeypatch):
    """`_settle_deferred_head` runs for a DEFERRED lane head while it is still
    queued, so a crash in it leaves the head queued and the next step settles it
    again before retiring it.
    Ablation (performed): call the hook after ``queue.pop(0)`` — the head is
    gone when the hook runs and the crash loses it, and this FAILS."""
    tree = _tree(project_v7, ready_to_start=(ticket_row("1.1"),))
    engine, _, _ = make_coordinator(
        project_v7, tree, spawner=FakeWorkerSpawner(), clock=TickClock()
    )
    engine.run_dir.mkdir(parents=True, exist_ok=True)
    engine.state.tasks["1.1"] = StoryTask(
        story_key="1.1", epic=0, phase=Phase.DEFERRED, dispatch_seq=1
    )
    engine.state.integration_queue = ["1.1"]

    seen: list[list[str]] = []

    def settle(self: TicketsEngine, task: StoryTask) -> None:
        seen.append(list(self.state.integration_queue))
        if len(seen) == 1:
            raise RuntimeError("crashed mid-settle")

    monkeypatch.setattr(TicketsEngine, "_settle_deferred_head", settle)

    with pytest.raises(RuntimeError):
        engine._integration_lane_step()
    assert engine.state.integration_queue == ["1.1"]

    assert engine._integration_lane_step() == ["1.1"]
    assert seen == [["1.1"], ["1.1"]]
    assert engine.state.integration_queue == []
    assert engine.state.integration_cursor == 1
