"""Tests for the backtest engine, request mapping and performance metrics."""

from __future__ import annotations

import json

import pytest

from axiom_perp.backtest.engine import BacktestEngine, BacktestRequest, BacktestResult
from axiom_perp.backtest.metrics import compute_metrics, max_drawdown_pct
from axiom_perp.config import Settings
from axiom_perp.execution.models import TradeRecord


METRIC_KEYS = {
    "total_return_pct",
    "max_drawdown_pct",
    "sharpe",
    "sortino",
    "profit_factor",
    "win_rate_pct",
    "trades",
    "avg_r",
    "expectancy",
    "calmar",
    "final_equity",
    "starting_equity",
    "total_fees",
    "total_funding",
    "avg_bars_held",
    "wins",
    "losses",
    "best_trade",
    "worst_trade",
    "annualized_pct",
}


@pytest.fixture(scope="module")
def backtest_result(candles):
    engine = BacktestEngine(Settings())
    return engine.run(candles, BacktestRequest(limit=len(candles)), "synthetic")


def _trade(pnl: float, r_multiple: float = 1.0) -> TradeRecord:
    return TradeRecord(
        id="t-1",
        symbol="BTC/USDT:USDT",
        side="long",
        strategy="smc",
        entry_time=1_000,
        exit_time=2_000,
        entry=100.0,
        exit=100.0 + pnl,
        quantity=1.0,
        pnl=pnl,
        pnl_pct=0.0,
        r_multiple=r_multiple,
        exit_reason="target",
        fees=1.0,
        funding=0.0,
        duration_bars=3,
    )


def test_build_request_uses_settings_defaults():
    engine = BacktestEngine(Settings())
    request = engine.build_request()
    assert request.symbol == "BTC/USDT:USDT"
    assert request.timeframe == "15m"
    assert request.limit == 720
    assert request.starting_equity == 10_000.0
    assert request.fee_bps == 4.0
    assert request.slippage_bps == 1.5
    assert request.risk_per_trade_pct == 1.0
    assert request.max_leverage == 100.0
    assert request.max_open_positions == 1
    assert request.min_confidence == 68.0
    assert request.min_rr == 1.8
    assert request.target_rr == 2.5
    assert request.enabled_strategies == ["pb", "ifvg", "smc", "ote"]


def test_build_request_applies_payload_overrides():
    engine = BacktestEngine(Settings())
    request = engine.build_request(
        {
            "symbol": "ETH/USDT:USDT",
            "timeframe": "1h",
            "limit": 240,
            "risk_per_trade_pct": 2.0,
            "max_leverage": 5.0,
            "enabled_strategies": ["smc"],
            "allow_short": False,
        }
    )
    assert request.symbol == "ETH/USDT:USDT"
    assert request.timeframe == "1h"
    assert request.limit == 240
    assert request.risk_per_trade_pct == 2.0
    assert request.max_leverage == 5.0
    assert request.enabled_strategies == ["smc"]
    assert request.allow_short is False


def test_build_request_ignores_unknown_and_none_values():
    engine = BacktestEngine(Settings())
    request = engine.build_request({"unknown": 123, "symbol": None, "config": {"x": 1}})
    assert request.symbol == "BTC/USDT:USDT"
    assert not hasattr(request, "unknown")


def test_request_to_strategy_config_projects_fields():
    request = BacktestRequest(
        min_confidence=70.0,
        min_rr=2.0,
        target_rr=3.0,
        swing_length=4,
        enabled_strategies=["ote"],
    )
    config = request.to_strategy_config()
    assert config.min_confidence == 70.0
    assert config.min_rr == 2.0
    assert config.target_rr == 3.0
    assert config.swing_length == 4
    assert config.enabled_strategies == ["ote"]


def test_request_to_dict_keys():
    payload = BacktestRequest().to_dict()
    assert set(payload) == {
        "symbol",
        "timeframe",
        "limit",
        "starting_equity",
        "fee_bps",
        "slippage_bps",
        "funding_rate_bps",
        "risk_per_trade_pct",
        "max_leverage",
        "max_open_positions",
        "max_hold_bars",
        "min_confidence",
        "min_rr",
        "swing_length",
    }


def test_backtest_run_returns_complete_metrics(backtest_result, candles):
    assert isinstance(backtest_result, BacktestResult)
    assert set(backtest_result.metrics) == METRIC_KEYS
    assert backtest_result.metrics["starting_equity"] == 10_000.0
    assert backtest_result.metrics["trades"] == len(backtest_result.trades)
    assert backtest_result.metrics["final_equity"] == pytest.approx(
        backtest_result.equity_curve[-1]["equity"]
    )
    assert backtest_result.metrics["total_fees"] > 0
    assert backtest_result.signals_generated > 0
    assert backtest_result.symbol == "BTC/USDT:USDT"
    assert backtest_result.timeframe == "15m"
    assert backtest_result.data_source == "synthetic"


def test_backtest_equity_curve_is_monotonic_in_time(backtest_result, candles):
    curve = backtest_result.equity_curve
    assert len(curve) == len(candles)
    times = [point["time"] for point in curve]
    assert times == [int(value) for value in candles["ts"].tolist()]
    assert all(later > earlier for earlier, later in zip(times, times[1:]))
    for point in curve:
        assert {"time", "equity", "balance", "drawdown", "benchmark"} <= set(point)
        assert point["drawdown"] >= 0.0


def test_backtest_drawdown_curve_aligns_with_equity_curve(backtest_result):
    curve = backtest_result.drawdown_curve
    assert len(curve) == len(backtest_result.equity_curve)
    assert [p["time"] for p in curve] == [
        p["time"] for p in backtest_result.equity_curve
    ]
    assert all(p["drawdown"] >= 0.0 for p in curve)


def test_backtest_trades_have_expected_structure(backtest_result, candles):
    timestamps = {int(value) for value in candles["ts"].tolist()}
    assert len(backtest_result.trades) > 0
    for trade in backtest_result.trades:
        assert {
            "id",
            "symbol",
            "side",
            "strategy",
            "entry_time",
            "exit_time",
            "entry",
            "exit",
            "quantity",
            "pnl",
            "r_multiple",
            "exit_reason",
            "fees",
            "funding",
            "duration_bars",
        } <= set(trade)
        assert trade["side"] in {"long", "short"}
        assert trade["strategy"] in {"pb", "ifvg", "smc", "ote"}
        assert trade["quantity"] > 0
        assert trade["fees"] > 0
        assert trade["exit_reason"]
        assert trade["entry_time"] in timestamps
        assert trade["exit_time"] in timestamps
        assert trade["exit_time"] >= trade["entry_time"]


def test_backtest_significance_field_exists(backtest_result):
    assert backtest_result.significance == {}
    assert "significance" in backtest_result.to_dict()


def test_backtest_result_to_dict_keys(backtest_result):
    payload = backtest_result.to_dict()
    assert set(payload) == {
        "id",
        "symbol",
        "timeframe",
        "metrics",
        "equity_curve",
        "drawdown_curve",
        "trades",
        "settings",
        "data_source",
        "signals_generated",
        "warnings",
        "significance",
    }
    assert payload["id"].startswith("bt-")


def test_backtest_without_strategies_produces_no_trades(candles):
    engine = BacktestEngine(Settings())
    request = BacktestRequest(limit=len(candles), enabled_strategies=[])
    result = engine.run(candles, request, "synthetic")
    assert result.trades == []
    assert result.metrics["trades"] == 0
    assert result.metrics["final_equity"] == pytest.approx(10_000.0)
    assert result.signals_generated == 0
    assert any("成交" in warning for warning in result.warnings)
    assert all(point["equity"] == pytest.approx(10_000.0) for point in result.equity_curve)


def test_backtest_is_causal_for_prefix_equity_curve(candles):
    engine = BacktestEngine(Settings())
    full = engine.run(candles, BacktestRequest(limit=len(candles)), "synthetic")
    prefix_frame = candles.iloc[:250].reset_index(drop=True)
    prefix = engine.run(prefix_frame, BacktestRequest(limit=250), "synthetic")
    for index in range(250):
        assert prefix.equity_curve[index]["equity"] == pytest.approx(
            full.equity_curve[index]["equity"]
        )
        assert prefix.equity_curve[index]["drawdown"] == pytest.approx(
            full.equity_curve[index]["drawdown"]
        )


def test_backtest_allow_long_false_only_takes_shorts(candles):
    engine = BacktestEngine(Settings())
    request = BacktestRequest(limit=len(candles), allow_long=False)
    result = engine.run(candles, request, "synthetic")
    assert all(trade["side"] == "short" for trade in result.trades)


def test_backtest_allow_short_false_only_takes_longs(candles):
    engine = BacktestEngine(Settings())
    request = BacktestRequest(limit=len(candles), allow_short=False)
    result = engine.run(candles, request, "synthetic")
    assert all(trade["side"] == "long" for trade in result.trades)


def test_backtest_high_leverage_cross_does_not_falsely_liquidate(candles):
    """全仓（cross）下高杠杆不会像逐仓那样被「提前爆仓」。

    旧实现把全仓当逐仓算强平价，50x 时合成数据里频繁出现虚假 liquidation。
    全仓后账户整体权益共同承担保证金，多头在价格跌破 (N-E)/(qty*(1-mm))
    之前不会被强平（N ≤ E 时强平价为 0，即价格上不可被强平）。
    """
    engine = BacktestEngine(Settings())
    request = BacktestRequest(limit=len(candles), max_leverage=100.0, margin_mode="cross")
    result = engine.run(candles, request, "synthetic")
    reasons = {trade["exit_reason"] for trade in result.trades}
    assert "liquidation" not in reasons


def test_backtest_high_leverage_isolated_still_liquidates(candles):
    """逐仓（isolated）下高杠杆保留真实的强平语义，作为对照。"""
    engine = BacktestEngine(Settings())
    request = BacktestRequest(limit=len(candles), max_leverage=100.0, margin_mode="isolated")
    result = engine.run(candles, request, "synthetic")
    reasons = {trade["exit_reason"] for trade in result.trades}
    assert "liquidation" in reasons


def test_daily_loss_limit_rearms_on_a_new_utc_day(candles):
    """Regression: the daily loss limit used to latch for the whole backtest.

    With a tight limit the engine must still be allowed to trade on later UTC
    days (the *drawdown* circuit breaker stays latched, the daily one does not).
    """
    engine = BacktestEngine(Settings())
    request = BacktestRequest(
        limit=len(candles), daily_loss_limit_pct=0.2, max_drawdown_pct=99.0
    )
    result = engine.run(candles, request, "synthetic")
    days = {int(trade["entry_time"]) // 86_400_000 for trade in result.trades}
    assert len(days) >= 2


def test_request_projects_pb_trend_alignment_flag():
    request = BacktestRequest(pb_credit_trend_alignment=True)
    assert request.to_strategy_config().pb_credit_trend_alignment is True
    assert BacktestRequest().to_strategy_config().pb_credit_trend_alignment is False
    assert "pb_credit_trend_alignment" not in BacktestRequest().to_dict()


def test_backtest_result_is_json_serialisable(backtest_result):
    text = json.dumps(backtest_result.to_dict())
    assert "total_return_pct" in text


def test_max_drawdown_pct_known_series():
    assert max_drawdown_pct([100.0, 120.0, 90.0, 130.0]) == pytest.approx(25.0)
    assert max_drawdown_pct([100.0, 101.0, 102.0]) == pytest.approx(0.0)
    assert max_drawdown_pct([]) == 0.0


def test_compute_metrics_with_known_trades():
    curve = [{"equity": 10_000.0}, {"equity": 10_025.0}]
    trades = [_trade(10.0, 2.0), _trade(-5.0, -1.0), _trade(20.0, 4.0)]
    metrics = compute_metrics(curve, trades, 10_000.0)
    assert metrics["total_return_pct"] == pytest.approx(0.25)
    assert metrics["trades"] == 3
    assert metrics["wins"] == 2
    assert metrics["losses"] == 1
    assert metrics["profit_factor"] == pytest.approx(6.0)
    assert metrics["win_rate_pct"] == pytest.approx(66.6667)
    assert metrics["avg_r"] == pytest.approx(1.6667)
    assert metrics["expectancy"] == pytest.approx(8.3333)
    assert metrics["total_fees"] == pytest.approx(3.0)
    assert metrics["best_trade"] == pytest.approx(20.0)
    assert metrics["worst_trade"] == pytest.approx(-5.0)
    assert metrics["final_equity"] == pytest.approx(10_025.0)
    assert metrics["max_drawdown_pct"] == pytest.approx(0.0)


def test_compute_metrics_with_empty_curve_and_no_trades():
    metrics = compute_metrics([], [], 10_000.0)
    assert metrics["final_equity"] == 10_000.0
    assert metrics["total_return_pct"] == 0.0
    assert metrics["trades"] == 0
    assert metrics["sharpe"] == 0.0
    assert metrics["sortino"] == 0.0
    assert metrics["profit_factor"] == 0.0
    assert metrics["win_rate_pct"] == 0.0
    assert metrics["calmar"] == 0.0


def test_compute_metrics_profit_factor_without_losses():
    curve = [{"equity": 10_000.0}, {"equity": 10_100.0}]
    metrics = compute_metrics(curve, [_trade(100.0, 3.0)], 10_000.0)
    assert metrics["profit_factor"] == 999.0
    assert metrics["wins"] == 1
    assert metrics["win_rate_pct"] == 100.0
