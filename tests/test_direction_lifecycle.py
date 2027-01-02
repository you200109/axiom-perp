"""Tests for direction summary truthfulness and BacktestEngine-aligned signal lifecycle."""

from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest

from axiom_perp.analysis.engine import SMCEngine
from axiom_perp.analysis.models import Signal, Swing, StructureEvent
from axiom_perp.api.serializers import STRATEGY_NAMES, _direction_summary, _signal_lifecycle, dashboard_payload
from axiom_perp.backtest.engine import BacktestEngine, BacktestRequest
from axiom_perp.config import load_settings
from axiom_perp.data.synthetic import generate_synthetic_candles


def _frame(rows: list[tuple[float, float, float, float]], start_ts: int = 1_700_000_000_000, step: int = 900_000) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"ts": start_ts + i * step, "open": o, "high": h, "low": l, "close": c, "volume": 100.0}
            for i, (o, h, l, c) in enumerate(rows)
        ]
    )


def _sig(index: int = 0, side: str = "long", entry: float = 100.0, stop: float = 95.0, tp: float = 110.0, **kw) -> Signal:
    return Signal(
        id=kw.get("id", f"sig-{index}-ifvg"),
        index=index,
        ts=1_700_000_000_000 + index * 900_000,
        side=side,
        strategy=kw.get("strategy", "ifvg"),
        entry=entry,
        stop=stop,
        take_profit=tp,
        confidence=kw.get("confidence", 78.0),
        rr=abs(tp - entry) / abs(entry - stop),
        reasons=["test"],
    )


# ---------------------------------------------------------------- lifecycle
def test_lifecycle_latest_bar_is_active_unfilled_without_fake_price():
    candles = _frame([(100, 101, 99, 100), (100, 101, 99, 100)])
    item = _signal_lifecycle(_sig(index=1), candles, last_index=1, max_hold_bars=10)
    assert item["status"] == "active"
    assert item["fill_price"] is None
    assert item["entry_price"] is None
    assert item["entry"] == 100.0  # signal reference price preserved
    assert item["signal_entry"] == 100.0
    assert item["pnl_r"] is None


def test_lifecycle_market_fills_next_open_with_slippage_and_initial_risk_fixed():
    # signal on bar 0 close=100, stop=95, tp=110 -> next open 102 fills at 102 (+slip)
    candles = _frame([
        (100, 101, 99, 100),
        (102, 103, 101, 102.5),
        (102.5, 104, 102, 103),
        (103, 120, 102.5, 119),  # hits TP 110 easily
    ])
    item = _signal_lifecycle(_sig(0, tp=112.5), candles, 3, 20, fee_bps=0.0, slippage_bps=10.0, trailing_stop_atr=0.0)
    assert item["status"] == "tp"
    assert item["entry_price"] == pytest.approx(102.102)  # 102 * 1.001
    assert item["fill_price"] == pytest.approx(102.102)
    assert item["close_price"] == pytest.approx(112.5)
    risk = 102.102 - 95.0
    assert item["risk_distance"] == pytest.approx(risk)
    assert item["pnl_r"] == pytest.approx(round((112.5 - 102.102) / risk, 3), abs=1e-3)


def test_lifecycle_same_bar_tp_and_sl_prefers_stop_with_gap_aware_fill():
    # Both SL and TP touched on entry bar -> SL wins (same as BacktestEngine).
    candles = _frame([
        (100, 101, 99, 100),
        (100, 115, 94, 110),
    ])
    item = _signal_lifecycle(_sig(0), candles, 1, 10, slippage_bps=0.0, fee_bps=0.0, trailing_stop_atr=0.0)
    assert item["status"] == "sl"
    assert item["exit_reason"] == "stop"
    assert item["close_price"] == pytest.approx(95.0)
    assert item["pnl_r"] == pytest.approx(-1.0)

    # After entering at 100 on bar 1, bar 2 gaps down to 92 below stop 95 -> fills at bar open 92 (worse than stop).
    candles_gap = _frame([
        (100, 101, 99, 100),
        (100, 102, 99.5, 101),
        (92.0, 93.0, 91.0, 92.5),
    ])
    item_gap = _signal_lifecycle(_sig(0), candles_gap, 2, 10, slippage_bps=0.0, fee_bps=0.0, trailing_stop_atr=0.0)
    assert item_gap["status"] == "sl"
    assert item_gap["close_price"] == pytest.approx(92.0)
    assert item_gap["pnl_r"] == pytest.approx(-1.6)  # (92-100)/5, not (95-100)/5


def test_lifecycle_break_even_move_applies_next_bar_not_same_bar():
    # break_even_after_r=1, risk=5 -> bar1 high reaches 105 (1R) so stop moves to entry (100) AFTER exit check.
    candles = _frame([
        (100, 100.5, 99.5, 100),
        (100, 106.0, 99.0, 105.0),  # hits 1R intra-bar but low stays above entry
        (104, 104.5, 99.5, 100.0),  # next bar dips to 99.5 -> exits at break-even 100
    ])
    item = _signal_lifecycle(
        _sig(0), candles, 2, 20, break_even_after_r=1.0, trailing_stop_atr=0.0, fee_bps=0.0, slippage_bps=0.0
    )
    assert item["status"] == "closed_time"
    assert item["exit_reason"] == "breakeven"
    assert item["close_price"] == pytest.approx(100.0)
    assert item["pnl_r"] == pytest.approx(0.0)


def test_lifecycle_timeout_reason_is_time_stop():
    candles = _frame([(100, 101, 99, 100)] + [(100 + i * 0.1, 101 + i * 0.1, 99 + i * 0.1, 100 + i * 0.1) for i in range(1, 8)])
    item = _signal_lifecycle(_sig(0), candles, 7, 3, break_even_after_r=0.0, trailing_stop_atr=0.0, fee_bps=0.0, slippage_bps=0.0)
    assert item["status"] == "closed_time"
    assert item["exit_reason"] == "time_stop"
    assert item["bars_held"] == 3


def test_lifecycle_matches_backtest_engine_end_to_end():
    settings = load_settings()
    strategy = settings.strategy.model_copy(
        update={
            "enabled_strategies": ["ifvg", "smc", "pb"],
            "min_confidence": 60.0,
            "min_rr": 1.5,
        }
    )
    candles = generate_synthetic_candles("BTC/USDT:USDT", "15m", limit=600, seed=11)
    analysis = SMCEngine(strategy).run(candles, "BTC/USDT:USDT", "15m")
    assert len(analysis.signals) >= 5

    # Run BacktestEngine with risk/position limits wide enough that every signal fills,
    # funding disabled so per-trade R is exactly reproducible by _signal_lifecycle.
    req = BacktestRequest(
        symbol="BTC/USDT:USDT",
        timeframe="15m",
        fee_bps=2.0,
        slippage_bps=0.2,
        funding_interval_bars=0,
        min_confidence=float(strategy.min_confidence),
        min_rr=float(strategy.min_rr),
        target_rr=float(strategy.target_rr),
        swing_length=int(strategy.swing_length),
        max_hold_bars=int(strategy.max_hold_bars),
        break_even_after_r=float(strategy.break_even_after_r),
        trailing_stop_atr=float(strategy.trailing_stop_atr),
        enabled_strategies=list(strategy.enabled_strategies),
        max_open_positions=100,
        max_drawdown_pct=99.0,
        daily_loss_limit_pct=99.0,
        max_leverage=100.0,
        risk_per_trade_pct=0.01,
    )
    bt_settings = settings.model_copy(deep=True)
    bt_settings.trading.max_drawdown_pct = 99.0
    bt_settings.trading.daily_loss_limit_pct = 99.0
    bt = BacktestEngine(bt_settings).run(candles, req)

    lifecycle_by_sig = {}
    for sig in analysis.signals:
        item = _signal_lifecycle(
            sig,
            analysis.candles,
            len(candles) - 1,
            req.max_hold_bars,
            break_even_after_r=req.break_even_after_r,
            trailing_stop_atr=req.trailing_stop_atr,
            fee_bps=req.fee_bps,
            slippage_bps=req.slippage_bps,
            atr_series=analysis.atr_series,
        )
        lifecycle_by_sig[sig.id] = item

    # Verify every backtest trade's fill price and net R matches our lifecycle for that signal.
    assert len(bt.trades) >= 5
    compared = 0
    for trade in bt.trades:
        item = lifecycle_by_sig.get(trade["signal_id"])
        assert item is not None
        assert item["fill_price"] == pytest.approx(trade["entry"], rel=1e-5)
        if item["status"] in ("tp", "sl", "closed_time") and trade["exit_reason"] != "end_of_data":
            assert item["close_price"] == pytest.approx(trade["exit"], rel=1e-5)
            assert item["pnl_r"] == pytest.approx(trade["r_multiple"], abs=0.01)
            compared += 1
    assert compared >= 3


# ------------------------------------------------------------ direction summary
def _analysis_with(signals: list[Signal], trend: str = "up_weak", struct_trend: str = "bearish", n: int = 120):
    candles = generate_synthetic_candles("BTC/USDT:USDT", "15m", limit=n, seed=3)
    a = SMCEngine().run(candles, "BTC/USDT:USDT", "15m")
    a.signals = list(signals)
    a.stats = dict(a.stats)
    a.stats["trend"] = trend
    a.stats["structure_trend"] = struct_trend
    return a, candles


def test_direction_never_fabricates_order_without_fresh_signal():
    # Only an old signal from 30 bars ago, already closed by SL.
    last_ts = 1_700_000_000_000 + 119 * 900_000
    old_sig = _sig(index=90, side="short", strategy="smc")
    old_sig.ts = last_ts - 30 * 900_000
    item_old = {
        **old_sig.to_dict(),
        "time": old_sig.ts,
        "status": "sl",
    }
    a, _ = _analysis_with([old_sig], trend="up_weak", struct_trend="bearish")
    a.signals[0].index = 90
    # Pass lifecycle-shaped dicts like dashboard_payload does
    summary = _direction_summary(a, [item_old], dict(a.stats), 96)
    assert summary["action"] == "watch"
    assert summary["label"] not in ("做多", "做空")
    assert summary["confidence"] == 0.0
    assert summary["signal_id"] is None
    assert summary["reference_entry"] == 0.0
    assert summary["reference_stop"] == 0.0
    assert summary["reference_target"] == 0.0
    # EMA up_weak + SMC bearish must not claim bullish bias.
    assert summary["bias_hint"] != "long"


def test_direction_fresh_real_signal_gives_actionable_order_with_its_own_id():
    a, candles = _analysis_with([])
    last_ts = int(candles["ts"].iloc[-1])
    fresh = _sig(index=len(candles) - 1, side="long", entry=101.0, stop=97.0, tp=111.0, confidence=82.0)
    fresh.ts = last_ts
    d = fresh.to_dict()
    item = {
        **d,
        "status": "active",
        "time": last_ts,
        "fill_price": None,
    }
    summary = _direction_summary(a, [item], dict(a.stats), 96)
    assert summary["kind"] == "signal"
    assert summary["action"] == "long"
    assert summary["label"] == "做多"
    assert summary["signal_id"] == fresh.id
    assert summary["confidence"] == 82.0
    assert summary["reference_entry"] == 101.0
    assert summary["reference_stop"] == 97.0
    assert summary["reference_target"] == 111.0


def test_direction_short_fresh_signal_and_bias_labels_not_imperative():
    a, candles = _analysis_with([])
    last_ts = int(candles["ts"].iloc[-1])
    fresh = _sig(index=len(candles) - 1, side="short", confidence=75.0)
    fresh.ts = last_ts
    item = {**fresh.to_dict(), "status": "active", "time": last_ts}
    s_short = _direction_summary(a, [item], dict(a.stats), 96)
    assert s_short["action"] == "short"
    assert s_short["label"] == "做空"
    assert s_short["signal_id"] == fresh.id

    # Without any signal and bullish structure + EMA agreement, label is observational.
    a.stats["structure_trend"] = "bullish"
    a.stats["trend"] = "up"
    s_bias = _direction_summary(a, [], dict(a.stats), 96)
    assert s_bias["action"] == "watch"
    assert s_bias["label"] in ("偏多观察", "偏空观察", "多空分歧观望", "观望")
    assert s_bias["signal_id"] is None
    assert s_bias["confidence"] == 0.0


def test_ote_retained_in_serializers_and_payload():
    assert STRATEGY_NAMES["ote"] == "OTE 黄金回调"
    candles = generate_synthetic_candles("BTC/USDT:USDT", "15m", limit=300, seed=5)
    analysis = SMCEngine().run(candles, "BTC/USDT:USDT", "15m")
    payload = dashboard_payload(
        analysis,
        source="synthetic",
        symbol="BTC/USDT:USDT",
        timeframe="15m",
        generated_at="2026-01-01T00:00:00+00:00",
    )
    assert isinstance(payload["overlays"]["ote"], dict)
    assert "active" in payload["overlays"]["ote"]
    assert "direction" in payload
    for sig in payload["signals"]:
        assert "fill_price" in sig and "exit_reason" in sig and "initial_stop" in sig
