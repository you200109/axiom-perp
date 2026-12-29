"""Tests for the simulated paper-trading desk."""

from __future__ import annotations

import pytest

from axiom_perp.data.service import MarketDataService
from axiom_perp.execution.desk import PaperDesk


@pytest.fixture
def desk(synthetic_settings):
    service = MarketDataService(synthetic_settings)
    return PaperDesk(synthetic_settings, service)


def test_paper_desk_initial_snapshot(desk):
    snapshot = desk.snapshot()
    assert snapshot["running"] is False
    assert snapshot["mode"] == "paper"
    assert snapshot["balance"] == 10_000.0
    assert snapshot["equity"] == 10_000.0
    assert snapshot["positions"] == []
    assert snapshot["trades"] == []
    assert snapshot["orders"] == []
    assert snapshot["updated_at"].endswith("Z")
    assert snapshot["risk"]["kill_switch"] is False
    assert snapshot["risk"]["max_leverage"] == 3.0


def test_paper_desk_tick_with_synthetic_data_does_not_raise(desk):
    desk.tick()
    snapshot = desk.snapshot()
    assert snapshot["balance"] == pytest.approx(10_000.0)
    assert snapshot["equity"] == pytest.approx(10_000.0)
    desk.tick()
    assert desk.snapshot()["equity"] > 0


def test_paper_desk_reset_restores_starting_equity(desk):
    desk.tick()
    desk.reset()
    snapshot = desk.snapshot()
    assert snapshot["balance"] == 10_000.0
    assert snapshot["equity"] == 10_000.0
    assert snapshot["positions"] == []
    assert snapshot["running"] is False


def test_paper_desk_start_and_stop(desk):
    desk.start()
    try:
        assert desk.running is True
        assert desk.snapshot()["running"] is True
    finally:
        desk.stop()
    assert desk.running is False
    assert desk.snapshot()["running"] is False


def test_paper_desk_drain_events_after_start_stop(desk):
    desk.start()
    desk.stop()
    events = desk.drain_events()
    assert any(event["kind"] == "engine" for event in events)
    assert desk.drain_events() == []


def test_paper_desk_snapshot_contains_risk_block(desk):
    risk = desk.snapshot()["risk"]
    assert set(risk) == {
        "daily_pnl",
        "daily_loss_limit_pct",
        "drawdown_pct",
        "exposure_pct",
        "kill_switch",
        "kill_reason",
        "risk_per_trade_pct",
        "max_leverage",
    }
    assert risk["risk_per_trade_pct"] == 1.0
