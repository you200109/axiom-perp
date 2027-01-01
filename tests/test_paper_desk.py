"""Tests for the simulated paper-trading desk."""

from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest

from axiom_perp.data.service import MarketDataService
from axiom_perp.execution.desk import PaperDesk

MS_15M = 900_000
DAY_MS = 86_400_000
# 2026-01-01 00:00:00 UTC
DAY1 = 1_767_225_600_000


class _Signal:
    """Minimal stand-in for an analysis signal (only what the desk reads)."""

    def __init__(self, index, *, side="long", stop=98.0, take_profit=105.0):
        self.index = index
        self.id = f"sig-{index}"
        self.side = side
        self.stop = stop
        self.take_profit = take_profit
        self.strategy = "ifvg"
        self.confidence = 80.0
        self.rr = 2.5
        self.reasons = ["test"]

    def to_dict(self):
        return {"id": self.id, "index": self.index}


def _bar_frame(start_ts: int, count: int, price: float = 100.0) -> pd.DataFrame:
    rows = [
        {
            "ts": start_ts + offset * MS_15M,
            "open": price,
            "high": price * 1.001,
            "low": price * 0.999,
            "close": price,
            "volume": 1.0,
        }
        for offset in range(count)
    ]
    return pd.DataFrame(rows)


def _no_signals() -> SimpleNamespace:
    return SimpleNamespace(signals=[])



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
    # The snapshot mirrors the settings the desk runs on (default.json says 3,
    # but TradingConfig now clamps max_leverage into the 10x-100x band); pin
    # the mirror rather than a specific policy value.
    assert snapshot["risk"]["max_leverage"] == desk.settings.trading.max_leverage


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
        "halt_kind",
        "day_start_equity",
        "risk_per_trade_pct",
        "max_leverage",
    }
    assert risk["risk_per_trade_pct"] == 1.0
    assert risk["halt_kind"] == ""


def test_paper_desk_daily_halt_rearms_on_a_new_utc_day(desk):
    desk._process(_bar_frame(DAY1, 2), _no_signals(), "15m")
    # Same UTC day: a -4% mark-to-market trips the *daily* breaker.
    desk._ledger.balance = 9_600.0
    desk._process(_bar_frame(DAY1, 3), _no_signals(), "15m")
    risk = desk.snapshot()["risk"]
    assert risk["kill_switch"] is True
    assert risk["halt_kind"] == "daily"
    assert "日内亏损" in risk["kill_reason"]

    # First bar of the next UTC day: the daily limit re-arms against the
    # day-boundary equity (9,600), exactly like BacktestEngine.  The old desk
    # never reset day_start_equity and stayed halted forever.
    desk._process(_bar_frame(DAY1 + DAY_MS, 4), _no_signals(), "15m")
    risk = desk.snapshot()["risk"]
    assert risk["kill_switch"] is False
    assert risk["halt_kind"] == ""
    assert risk["kill_reason"] == ""
    assert risk["day_start_equity"] == pytest.approx(9_600.0)
    assert risk["daily_pnl"] == pytest.approx(0.0)


def test_paper_desk_drawdown_halt_stays_latched_across_days(desk):
    desk._process(_bar_frame(DAY1, 2), _no_signals(), "15m")
    # -17% vs the 10k peak: the max-drawdown breaker is a hard stop.
    desk._ledger.balance = 8_300.0
    desk._process(_bar_frame(DAY1, 3), _no_signals(), "15m")
    risk = desk.snapshot()["risk"]
    assert risk["kill_switch"] is True
    assert risk["halt_kind"] == "drawdown"

    desk._process(_bar_frame(DAY1 + DAY_MS, 4), _no_signals(), "15m")
    risk = desk.snapshot()["risk"]
    assert risk["kill_switch"] is True
    assert risk["halt_kind"] == "drawdown"
    assert "回撤" in risk["kill_reason"]


def test_paper_desk_processes_new_bars_with_a_full_rolling_window(desk):
    # The live window is a fixed-size tail (`candles(limit=720)`): its length
    # never changes, only its timestamps shift.  A three-bar stand-in makes
    # the regression obvious: with the old index cursor the desk stopped at
    # ``range(window, window)`` and never saw another bar.
    window = 3
    desk._process(_bar_frame(DAY1, window), _no_signals(), "15m")
    assert desk._last_ts == DAY1 + (window - 1) * MS_15M

    # One new closed bar arrives; the window slides but keeps its length.
    signal = _Signal(index=window - 1)
    desk._process(
        _bar_frame(DAY1 + MS_15M, window), SimpleNamespace(signals=[signal]), "15m"
    )
    assert desk._last_ts == DAY1 + window * MS_15M
    assert [item.id for item in desk._pending] == [signal.id]

    # The queued order fills on the following bar's open.
    desk._process(_bar_frame(DAY1 + 2 * MS_15M, window), _no_signals(), "15m")
    positions = desk.snapshot()["positions"]
    assert len(positions) == 1
    assert positions[0]["strategy"] == "ifvg"


def test_paper_desk_charges_funding_on_utc_8h_boundary(desk):
    open_ts = DAY1 + 30 * MS_15M  # 07:30 UTC
    desk._process(_bar_frame(open_ts, 2), _no_signals(), "15m")  # adopts 07:30/07:45
    desk._ledger.open_position(
        symbol="BTC/USDT:USDT",
        side="long",
        quantity=1.0,
        entry_price=100.0,
        stop_price=90.0,
        take_profit=120.0,
        strategy="ifvg",
        ts=open_ts,
        leverage=10.0,
    )
    assert desk._ledger.funding_paid == 0.0
    # Adds the 08:00 and 08:15 bars; funding settles on the 08:00 bar.
    desk._process(_bar_frame(open_ts, 4), _no_signals(), "15m")
    assert desk._ledger.funding_paid > 0.0
    assert desk.snapshot()["positions"][0]["entry_time"] == open_ts
