"""Tests for the simulated paper-trading desk."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pandas as pd
import pytest

from axiom_perp.data.models import InstrumentSpec
from axiom_perp.data.service import MarketDataService
from axiom_perp.execution.desk import PaperDesk, default_state_path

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


# --------------------------------------------------------------------------
# Why-does-it-not-trade diagnostics + market switching
# --------------------------------------------------------------------------
def test_snapshot_exposes_tick_freshness_bar_diag_and_gate(desk):
    desk._process(_bar_frame(DAY1, 2), _no_signals(), "15m")
    first_updated = desk.snapshot()["updated_at"]
    desk._process(_bar_frame(DAY1, 3), _no_signals(), "15m")
    snap = desk.snapshot()
    assert snap["last_bar_time"] == "2026-01-01T00:30:00Z"
    assert snap["last_bar_ts"] == DAY1 + 2 * MS_15M
    assert snap["last_tick_at"].endswith("Z")
    assert snap["updated_at"] >= first_updated
    assert snap["last_bar"]["signals"] == 0
    assert snap["last_bar"]["passed"] == 0
    assert snap["last_bar"]["best"] is None
    assert snap["gate"]["min_rr"] == desk.settings.strategy.min_rr
    assert snap["gate"]["target_rr"] == desk.settings.strategy.target_rr
    assert snap["gate"]["enabled_strategies"] == desk.settings.strategy.enabled_strategies
    assert snap["pending_signals"] == []
    # One closed bar was processed without any signal -> the idle desk says so.
    assert len(snap["recent_bars"]) == 1
    assert any("没有产出任何信号" in w for w in snap["warnings"])


def test_bar_diag_reports_signals_dropped_by_desk_gate(desk):
    desk._process(_bar_frame(DAY1, 2), _no_signals(), "15m")
    # The new closed bar is index 1 of the 2-bar window.
    low_conf = _Signal(index=1)
    low_conf.confidence = 10.0
    low_rr = _Signal(index=1)
    low_rr.rr = 0.5
    foreign = _Signal(index=1)
    foreign.strategy = "vp"  # not in default enabled_strategies
    desk._process(
        _bar_frame(DAY1 + MS_15M, 2),
        SimpleNamespace(signals=[low_conf, low_rr, foreign]),
        "15m",
    )
    bar = desk.snapshot()["last_bar"]
    assert bar["signals"] == 3
    assert bar["passed"] == 0
    assert bar["dropped_confidence"] == 1
    assert bar["dropped_rr"] == 1
    assert bar["dropped_strategy"] == 1
    assert desk._pending == []


def test_min_rr_above_target_rr_is_reported_as_take_profit_floor(desk):
    # min_rr is a floor: the engines place the take-profit at
    # max(target_rr, min_rr), so a min_rr above target_rr is honoured (rr == 3R)
    # and the desk still surfaces that the effective target is not target_rr.
    assert desk.snapshot()["warnings"] == []
    desk.settings.strategy.min_rr = 3.0
    desk.settings.strategy.target_rr = 2.5
    warnings = desk.snapshot()["warnings"]
    assert len(warnings) == 1
    assert "min_rr=3" in warnings[0] and "target_rr=2.5" in warnings[0]
    assert "正常产生" in warnings[0]
    # A signal carrying the engine's rr == max(target_rr, min_rr) is queued.
    signal = _Signal(index=1)
    signal.rr = 3.0
    desk._process(_bar_frame(DAY1, 2), _no_signals(), "15m")
    desk._process(_bar_frame(DAY1 + MS_15M, 2), SimpleNamespace(signals=[signal]), "15m")
    assert len(desk._pending) == 1
    assert desk.snapshot()["last_bar"]["passed"] == 1
    # One that is below the floor is still dropped by the desk gate.
    desk._process(_bar_frame(DAY1 + 2 * MS_15M, 2), _no_signals(), "15m")
    low = _Signal(index=1)
    low.rr = 2.5
    desk._process(_bar_frame(DAY1 + 3 * MS_15M, 2), SimpleNamespace(signals=[low]), "15m")
    assert desk.snapshot()["last_bar"]["dropped_rr"] == 1


def test_empty_enabled_strategies_is_reported(desk):
    desk.settings.strategy.enabled_strategies = []
    assert any("enabled_strategies" in w for w in desk.snapshot()["warnings"])


def test_set_market_switches_timeframe_and_readopts_history(desk):
    desk._process(_bar_frame(DAY1, 2), _no_signals(), "15m")
    assert desk.snapshot()["timeframe"] == desk.settings.paper.timeframe
    assert desk.set_market("ETH/USDT:USDT", "4h") == "4h"
    snap = desk.snapshot()
    assert snap["symbol"] == "ETH/USDT:USDT"
    assert snap["timeframe"] == "4h"
    assert desk.settings.paper.timeframe == "4h"
    assert desk._last_ts is None  # next tick adopts 4h history without trading it
    assert desk.snapshot()["last_bar"] is None
    # Re-applying the same market is a no-op.
    desk._process(_bar_frame(DAY1, 2), _no_signals(), "4h")
    assert desk._last_ts is not None
    assert desk.set_market("ETH/USDT:USDT", "4h") == "4h"
    assert desk._last_ts is not None


def test_set_market_keeps_timeframe_while_positions_or_pending_exist(desk):
    desk._process(_bar_frame(DAY1, 2), _no_signals(), "15m")
    signal = _Signal(index=1)
    desk._process(_bar_frame(DAY1 + MS_15M, 2), SimpleNamespace(signals=[signal]), "15m")
    assert len(desk._pending) == 1
    # A pending order was built on 15m: refuse the timeframe switch, keep the market.
    assert desk.set_market("BTC/USDT:USDT", "1h") == "15m"
    snap = desk.snapshot()
    assert snap["timeframe"] == "15m"
    assert len(desk._pending) == 1
    # Fill the pending order, then flatten -> the switch is allowed again.
    desk._process(_bar_frame(DAY1 + 2 * MS_15M, 2), _no_signals(), "15m")
    assert len(desk.snapshot()["positions"]) == 1
    assert desk.set_market("BTC/USDT:USDT", "1h") == "15m"
    for position_id in [p["id"] for p in desk.snapshot()["positions"]]:
        desk._ledger.close_position(position_id, 100.0, DAY1 + 3 * MS_15M, "test", bars_held=1)
    assert desk.set_market("BTC/USDT:USDT", "1h") == "1h"
    assert desk.snapshot()["timeframe"] == "1h"


# --------------------------------------------------------------------------
# Persistence (state_path, restore, reset cleanup, corruption tolerance)
# --------------------------------------------------------------------------
def test_pytest_environment_disables_default_persistence(synthetic_settings, monkeypatch, tmp_path):
    default_file = tmp_path / "var" / "paper_desk_state.json"
    monkeypatch.setenv("AXIOM_PAPER_STATE_PATH", str(default_file))
    assert "PYTEST_CURRENT_TEST" in __import__("os").environ

    desk = PaperDesk(synthetic_settings, MarketDataService(synthetic_settings))
    assert desk._state_path is None
    desk._process(_bar_frame(DAY1, 2), _no_signals(), "15m")
    assert not default_file.exists()

    # Explicit state_path still works inside pytest.
    explicit = tmp_path / "explicit.json"
    desk2 = PaperDesk(synthetic_settings, MarketDataService(synthetic_settings), state_path=explicit)
    desk2._process(_bar_frame(DAY1, 2), _no_signals(), "15m")
    assert explicit.exists()


def test_paper_desk_restores_position_equity_and_cursor_after_rebuild(synthetic_settings, tmp_path):
    state_file = tmp_path / "paper_state.json"
    service = MarketDataService(synthetic_settings)
    desk = PaperDesk(synthetic_settings, service, state_path=state_file)

    # Adopt 2 bars, queue a signal on bar 1, fill it on bar 2.
    desk._process(_bar_frame(DAY1, 2), _no_signals(), "15m")
    signal = _Signal(index=1, stop=90.0, take_profit=150.0)
    signal.entry = 100.0
    signal.ts = DAY1 + MS_15M
    desk._process(
        _bar_frame(DAY1 + MS_15M, 2), SimpleNamespace(signals=[signal]), "15m"
    )
    assert len(desk._pending) == 1
    # Also exercise pending-signal persistence separately below.
    desk._process(
        _bar_frame(DAY1 + 2 * MS_15M, 2), _no_signals(), "15m"
    )
    assert len(desk._ledger.positions) == 1
    assert state_file.exists()

    expected_balance = desk._ledger.balance
    expected_equity = desk._ledger.equity
    expected_last_ts = desk._last_ts
    expected_pos_id = next(iter(desk._ledger.positions))

    # Rebuild a fresh instance pointing at the same file.
    rebuilt = PaperDesk(synthetic_settings, MarketDataService(synthetic_settings), state_path=state_file)
    snap = rebuilt.snapshot()
    assert len(snap["positions"]) == 1
    assert snap["positions"][0]["id"] == expected_pos_id
    assert rebuilt._ledger.balance == pytest.approx(expected_balance)
    assert rebuilt._ledger.equity == pytest.approx(expected_equity)
    assert rebuilt._last_ts == expected_last_ts
    assert rebuilt._state.day_start_equity == pytest.approx(desk._state.day_start_equity)
    # Ledger id counter resumed beyond the restored ids (no duplicate pos-1).
    assert rebuilt._ledger.next_id("pos") != expected_pos_id

    # New bars after restart resume from _last_ts (not re-adopting from scratch).
    # Window has 3 bars: idx0 = DAY1+2*15m (old), idx1 = DAY1+3*15m (= last_ts, old),
    # idx2 = DAY1+4*15m (new).
    signal2 = _Signal(index=2, stop=90.0, take_profit=150.0)
    signal2.ts = DAY1 + 4 * MS_15M
    rebuilt._process(
        _bar_frame(DAY1 + 2 * MS_15M, 3), SimpleNamespace(signals=[signal2]), "15m"
    )
    assert rebuilt._last_ts == DAY1 + 4 * MS_15M
    assert [s.id for s in rebuilt._pending] == [signal2.id]
    # A tick through the real data service also advances only bars > _last_ts.
    rebuilt.tick()
    assert rebuilt._last_ts >= DAY1 + 4 * MS_15M


def test_paper_desk_persists_pending_orders_kill_switch_and_overrides(synthetic_settings, tmp_path):
    state_file = tmp_path / "paper_state.json"
    desk = PaperDesk(synthetic_settings, MarketDataService(synthetic_settings), state_path=state_file)
    desk.set_market("ETH/USDT:USDT", "15m")
    desk._process(_bar_frame(DAY1, 2), _no_signals(), "15m")
    signal = _Signal(index=1)
    signal.entry = 100.0
    signal.ts = DAY1 + MS_15M
    desk._process(
        _bar_frame(DAY1 + MS_15M, 2), SimpleNamespace(signals=[signal]), "15m"
    )
    desk._state.kill_switch = True
    desk._state.halt_kind = "drawdown"
    desk._state.kill_reason = "test halt"
    desk._save_state()

    rebuilt = PaperDesk(synthetic_settings, MarketDataService(synthetic_settings), state_path=state_file)
    snap = rebuilt.snapshot()
    assert rebuilt._symbol_override == "ETH/USDT:USDT"
    assert snap["symbol"] == "ETH/USDT:USDT"
    assert len(rebuilt._pending) == 1
    assert rebuilt._pending[0].strategy == "ifvg"
    assert rebuilt._pending[0].stop == pytest.approx(98.0)
    assert snap["risk"]["kill_switch"] is True
    assert snap["risk"]["halt_kind"] == "drawdown"
    assert snap["risk"]["kill_reason"] == "test halt"


def test_paper_desk_reset_removes_state_file_and_corrupt_file_is_tolerated(synthetic_settings, tmp_path):
    state_file = tmp_path / "paper_state.json"
    desk = PaperDesk(synthetic_settings, MarketDataService(synthetic_settings), state_path=state_file)
    desk._process(_bar_frame(DAY1, 2), _no_signals(), "15m")
    assert state_file.exists()
    desk.reset()
    assert not state_file.exists()
    rebuilt = PaperDesk(synthetic_settings, MarketDataService(synthetic_settings), state_path=state_file)
    assert rebuilt.snapshot()["equity"] == pytest.approx(10_000.0)

    # Corrupt JSON: starts fresh with a warning instead of raising.
    state_file.write_text("{not valid json", encoding="utf-8")
    recovered = PaperDesk(synthetic_settings, MarketDataService(synthetic_settings), state_path=state_file)
    snap = recovered.snapshot()
    assert snap["equity"] == pytest.approx(10_000.0)
    assert snap["positions"] == []
    assert any("损坏" in w for w in snap["warnings"])


def test_default_state_path_not_created_during_tests(monkeypatch):
    monkeypatch.delenv("AXIOM_PAPER_STATE_PATH", raising=False)
    assert default_state_path().name == "paper_desk_state.json"


# --------------------------------------------------------------------------
# Instrument spec wiring into risk sizing
# --------------------------------------------------------------------------
def test_refresh_spec_from_data_service_updates_risk_spec_and_quantizes(synthetic_settings):
    real_spec = InstrumentSpec(
        symbol="BTC/USDT:USDT", tick_size=0.1, step_size=0.01, min_qty=0.01, min_notional=5.0
    )

    class _Data:
        def __init__(self):
            self.spec_calls = 0

        def spec(self, symbol):
            self.spec_calls += 1
            return real_spec

        def candles(self, symbol, timeframe, limit=720):
            return _bar_frame(DAY1, 4)

    data = _Data()
    desk = PaperDesk(synthetic_settings, data)
    desk._refresh_spec("BTC/USDT:USDT")
    assert desk.risk.spec is real_spec
    # Quantisation to 0.01 step applies inside risk.evaluate.
    decision = desk.risk.evaluate(
        equity=10_000.0, entry=100.0, stop=98.5, side="long", leverage=10.0
    )
    assert decision.quantity == pytest.approx(int(decision.quantity * 100) / 100, abs=1e-9)
    # Second tick within SPEC_REFRESH_TICKS reuses cache (no repeated fetch).
    desk.tick()
    desk.tick()
    assert data.spec_calls == 1


def test_refresh_spec_degrades_silently_for_mocks_and_exceptions(synthetic_settings):
    # MagicMock-like object with a non-InstrumentSpec spec() must not leak into risk.spec.
    class _WeirdSpecData:
        def spec(self, symbol):
            return object()

        def candles(self, symbol, timeframe, limit=720):
            return _bar_frame(DAY1, 3)

    desk = PaperDesk(synthetic_settings, _WeirdSpecData())
    desk.tick()
    assert desk.risk.spec is None
    decision = desk.risk.evaluate(equity=10_000.0, entry=100.0, stop=99.0, side="long")
    assert decision.approved is True

    # Raising spec() is swallowed and tick still succeeds.
    class _RaisingSpecData:
        def spec(self, symbol):
            raise RuntimeError("venue down")

        def candles(self, symbol, timeframe, limit=720):
            return _bar_frame(DAY1, 3)

    desk2 = PaperDesk(synthetic_settings, _RaisingSpecData())
    desk2.tick()
    assert desk2.risk.spec is None
    assert desk2.snapshot()["last_bar_ts"] == DAY1 + 2 * MS_15M

    # set_market refreshes the spec for the new symbol.
    seen = []

    class _RecordingSpecData:
        def spec(self, symbol):
            seen.append(symbol)
            return InstrumentSpec(symbol=symbol, step_size=0.001, min_qty=0.001)

    desk3 = PaperDesk(synthetic_settings, _RecordingSpecData())
    desk3.set_market("SOL/USDT:USDT", "15m")
    assert "SOL/USDT:USDT" in seen
    assert desk3.risk.spec is not None and desk3.risk.spec.symbol == "SOL/USDT:USDT"


# --------------------------------------------------------------------------
# apply_settings market auto-follow
# --------------------------------------------------------------------------
def test_apply_settings_follows_paper_market_when_flat(synthetic_settings, tmp_path):
    settings_copy = synthetic_settings.model_copy(deep=True)
    desk = PaperDesk(settings_copy, MarketDataService(settings_copy), state_path=tmp_path / "s.json")
    assert (desk._symbol_override, desk._timeframe_override) == (None, None)

    new_settings = settings_copy.model_copy(deep=True)
    new_settings.paper.symbol = "SOL/USDT:USDT"
    new_settings.paper.timeframe = "1h"
    desk.apply_settings(new_settings)
    snap = desk.snapshot()
    assert snap["symbol"] == "SOL/USDT:USDT"
    assert snap["timeframe"] == "1h"
    assert desk._last_ts is None


def test_apply_settings_keeps_market_and_warns_when_position_open(synthetic_settings, tmp_path):
    settings_copy = synthetic_settings.model_copy(deep=True)
    desk = PaperDesk(settings_copy, MarketDataService(settings_copy), state_path=tmp_path / "s.json")
    desk._process(_bar_frame(DAY1, 2), _no_signals(), "15m")
    desk._ledger.open_position(
        symbol=desk.settings.paper.symbol,
        side="long",
        quantity=0.1,
        entry_price=100.0,
        stop_price=90.0,
        take_profit=130.0,
        strategy="ifvg",
        ts=DAY1,
        leverage=10.0,
    )
    original_symbol = desk.settings.paper.symbol
    original_timeframe = desk.settings.paper.timeframe

    new_settings = settings_copy.model_copy(deep=True)
    new_settings.paper.symbol = "DOGE/USDT:USDT"
    new_settings.paper.timeframe = "1h"
    desk.apply_settings(new_settings)
    snap = desk.snapshot()
    assert snap["symbol"] == original_symbol
    assert snap["timeframe"] == original_timeframe
    assert any("平仓后自动跟随" in w for w in snap["warnings"])

    # Once flat, the next settings apply follows the pending change.
    for pos_id in list(desk._ledger.positions):
        desk._ledger.close_position(pos_id, 100.0, DAY1 + MS_15M, "test", bars_held=1)
    desk.apply_settings(new_settings)
    assert desk.snapshot()["symbol"] == "DOGE/USDT:USDT"
    assert desk.snapshot()["timeframe"] == "1h"


def test_legacy_override_disagreeing_with_paper_settings_is_ignored(synthetic_settings, tmp_path):
    """Stale 15m override (no market_source) must not pin the desk after paper.* moves to 1h."""
    settings_copy = synthetic_settings.model_copy(deep=True)
    settings_copy.paper.symbol = "BTC/USDT:USDT"
    settings_copy.paper.timeframe = "15m"
    state_file = tmp_path / "paper_state.json"
    desk = PaperDesk(settings_copy, MarketDataService(settings_copy), state_path=state_file)
    desk._process(_bar_frame(DAY1, 3), _no_signals(), "15m")
    # Inject an explicit-looking override pair but WITHOUT market_source (legacy file).
    desk._symbol_override = "BTC/USDT:USDT"
    desk._timeframe_override = "15m"
    desk._market_source = None
    desk._pending.append(_Signal(index=2))
    desk._save_state()
    raw = json.loads(state_file.read_text(encoding="utf-8"))
    assert "market_source" not in raw or raw["market_source"] is None

    # User updated settings.paper to ETH 1h.
    new_settings = settings_copy.model_copy(deep=True)
    new_settings.paper.symbol = "ETH/USDT:USDT"
    new_settings.paper.timeframe = "1h"

    calls: list[tuple[str, str]] = []

    class _Data:
        def candles(self, symbol, timeframe, limit=720):
            calls.append((symbol, timeframe))
            step = 3_600_000 if timeframe == "1h" else MS_15M
            base = DAY1 + 5 * step
            return pd.DataFrame(
                [
                    {"ts": base + i * step, "open": 200.0, "high": 201.0, "low": 199.0, "close": 200.0, "volume": 1.0}
                    for i in range(4)
                ]
            )

    rebuilt = PaperDesk(new_settings, _Data(), state_path=state_file)
    assert rebuilt._symbol_override is None
    assert rebuilt._timeframe_override is None
    assert rebuilt._last_ts is None  # old market's cursor was not reused
    assert rebuilt._pending == []  # old market's pending orders were dropped
    rebuilt.tick()
    assert calls[-1] == ("ETH/USDT:USDT", "1h")
    snap = rebuilt.snapshot()
    assert snap["symbol"] == "ETH/USDT:USDT"
    assert snap["timeframe"] == "1h"
    assert rebuilt._last_ts == DAY1 + 5 * 3_600_000 + 3 * 3_600_000


def test_explicit_user_market_survives_restart_even_if_paper_settings_differ(synthetic_settings, tmp_path):
    settings_copy = synthetic_settings.model_copy(deep=True)
    state_file = tmp_path / "paper_state.json"
    desk = PaperDesk(settings_copy, MarketDataService(settings_copy), state_path=state_file)
    desk.set_market("SOL/USDT:USDT", "4h")
    assert json.loads(state_file.read_text(encoding="utf-8"))["market_source"] == "explicit"

    # Rebuild with different paper.* settings: explicit user choice wins.
    other = settings_copy.model_copy(deep=True)
    other.paper.symbol = "ETH/USDT:USDT"
    other.paper.timeframe = "1h"
    rebuilt = PaperDesk(other, MarketDataService(other), state_path=state_file)
    snap = rebuilt.snapshot()
    assert (snap["symbol"], snap["timeframe"]) == ("SOL/USDT:USDT", "4h")


def test_apply_settings_trading_timeframe_change_is_independent_of_paper(synthetic_settings, tmp_path):
    settings_copy = synthetic_settings.model_copy(deep=True)
    settings_copy.trading.timeframe = "15m"
    settings_copy.paper.symbol = "ETH/USDT:USDT"
    settings_copy.paper.timeframe = "15m"
    desk = PaperDesk(settings_copy, MarketDataService(settings_copy), state_path=tmp_path / "s.json")

    # Only system trading.timeframe changed -> desk keeps paper.timeframe (15m).
    changed_trading = settings_copy.model_copy(deep=True)
    changed_trading.trading.timeframe = "4h"
    desk.apply_settings(changed_trading)
    assert desk.snapshot()["timeframe"] == "15m"

    # Changing paper.timeframe while flat switches; with a position it keeps and warns.
    changed_paper = changed_trading.model_copy(deep=True)
    changed_paper.paper.timeframe = "1h"
    desk.apply_settings(changed_paper)
    assert desk.snapshot()["timeframe"] == "1h"
    assert desk.settings.paper.timeframe == "1h"

    desk._ledger.open_position(
        symbol="ETH/USDT:USDT",
        side="long",
        quantity=0.1,
        entry_price=100.0,
        stop_price=90.0,
        take_profit=130.0,
        strategy="ifvg",
        ts=DAY1,
        leverage=10.0,
    )
    changed_paper2 = changed_paper.model_copy(deep=True)
    changed_paper2.paper.timeframe = "30m"
    desk.apply_settings(changed_paper2)
    snap = desk.snapshot()
    assert snap["timeframe"] == "1h"
    assert any("平仓后自动跟随" in w for w in snap["warnings"])

