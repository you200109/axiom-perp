"""Tests for the random-entry null baseline and significance maths."""

from __future__ import annotations

import math

import pytest

from axiom_perp.backtest.engine import BacktestRequest
from axiom_perp.backtest.validation import (
    DEFAULT_METRICS,
    NullDistribution,
    compare_to_null,
    observed_metrics,
    random_signal_baseline,
    significance_report,
    trades_as_records,
)
from axiom_perp.data.models import empty_candles
from axiom_perp.execution.models import TradeRecord


def _null() -> NullDistribution:
    return NullDistribution(trials=5, avg_r=[0.0, 1.0, 2.0, 3.0, 4.0])


def test_null_distribution_mean_stdev_percentile():
    null = _null()
    assert null.mean("avg_r") == pytest.approx(2.0)
    assert null.stdev("avg_r") == pytest.approx(math.sqrt(2.5))
    assert null.percentile("avg_r", 2.0) == pytest.approx(60.0)
    assert null.percentile("avg_r", 10.0) == pytest.approx(100.0)
    assert null.percentile("avg_r", -1.0) == pytest.approx(0.0)
    assert null.values("avg_r") == [0.0, 1.0, 2.0, 3.0, 4.0]


def test_null_distribution_values_returns_copy():
    null = _null()
    values = null.values("avg_r")
    values.append(999.0)
    assert len(null.values("avg_r")) == 5


def test_null_distribution_unknown_metric_raises_keyerror():
    null = _null()
    with pytest.raises(KeyError):
        null.values("does_not_exist")
    with pytest.raises(KeyError):
        null.mean("does_not_exist")


def test_null_distribution_single_sample_stdev_zero():
    null = NullDistribution(trials=1, avg_r=[1.5])
    assert null.stdev("avg_r") == 0.0
    assert null.mean("avg_r") == 1.5


def test_null_distribution_to_dict_structure():
    payload = _null().to_dict()
    assert payload["trials"] == 5
    assert set(payload["metrics"]) == set(DEFAULT_METRICS)
    avg = payload["metrics"]["avg_r"]
    assert avg["mean"] == pytest.approx(2.0)
    assert avg["stdev"] == pytest.approx(round(math.sqrt(2.5), 6))
    assert avg["min"] == 0.0
    assert avg["max"] == 4.0
    empty = NullDistribution(trials=0).to_dict()
    assert empty["metrics"]["avg_r"] == {
        "mean": 0.0,
        "stdev": 0.0,
        "min": 0.0,
        "max": 0.0,
    }


def test_compare_to_null_z_and_p_value_are_mathematically_correct():
    null = _null()
    result = compare_to_null({"avg_r": 5.0}, null, metric="avg_r", alpha=0.05)
    expected_std = math.sqrt(2.5)
    expected_z = (5.0 - 2.0) / expected_std
    expected_p = 0.5 * (1.0 - math.erf(expected_z / math.sqrt(2.0)))
    assert result.null_mean == pytest.approx(2.0)
    assert result.null_std == pytest.approx(expected_std)
    assert result.z_score == pytest.approx(expected_z)
    assert result.p_value == pytest.approx(expected_p)
    assert result.percentile == pytest.approx(100.0)
    assert result.passed is True
    assert result.alpha == 0.05
    assert result.trials == 5
    assert result.verdict
    assert "显著" in result.verdict


def test_compare_to_null_noise_at_mean_is_not_significant():
    result = compare_to_null({"avg_r": 2.0}, _null(), metric="avg_r")
    assert result.z_score == pytest.approx(0.0)
    assert result.p_value == pytest.approx(0.5)
    assert result.percentile == pytest.approx(60.0)
    assert result.passed is False


def test_compare_to_null_below_mean_is_not_significant():
    result = compare_to_null({"avg_r": 1.0}, _null(), metric="avg_r")
    assert result.z_score < 0
    assert result.p_value > 0.5
    assert result.passed is False


def test_compare_to_null_stricter_alpha_rejects():
    result = compare_to_null({"avg_r": 5.0}, _null(), metric="avg_r", alpha=0.01)
    assert result.p_value > 0.01
    assert result.passed is False


def test_compare_to_null_zero_std_cannot_pass():
    null = NullDistribution(trials=3, avg_r=[1.0, 1.0, 1.0])
    result = compare_to_null({"avg_r": 2.0}, null, metric="avg_r")
    assert result.null_std == 0.0
    assert result.z_score == 0.0
    assert result.p_value == pytest.approx(0.5)
    assert result.percentile == pytest.approx(100.0)
    assert result.passed is False


def test_compare_to_null_unknown_metric_raises():
    with pytest.raises(KeyError):
        compare_to_null({"avg_r": 1.0}, _null(), metric="not_a_metric")


def test_significance_result_to_dict_keys():
    payload = compare_to_null({"avg_r": 5.0}, _null()).to_dict()
    assert set(payload) == {
        "passed",
        "metric",
        "observed",
        "null_mean",
        "null_std",
        "z_score",
        "p_value",
        "percentile",
        "alpha",
        "trials",
        "verdict",
        "detail",
    }
    assert payload["observed"] == 5.0
    assert payload["passed"] is True


def test_observed_metrics_projects_comparable_subset():
    metrics = {
        "avg_r": 0.4,
        "expectancy": None,
        "win_rate_pct": 55,
        "sharpe": "1.25",
        "unrelated": 99,
    }
    projected = observed_metrics(metrics)
    assert set(projected) == set(DEFAULT_METRICS)
    assert projected["avg_r"] == 0.4
    assert projected["expectancy"] == 0.0
    assert projected["win_rate_pct"] == 55.0
    assert projected["sharpe"] == 1.25
    assert projected["total_return_pct"] == 0.0
    assert projected["profit_factor"] == 0.0


def test_random_signal_baseline_returns_distribution(candles):
    frame = candles.iloc[:160].reset_index(drop=True)
    request = BacktestRequest(limit=160)
    baseline = random_signal_baseline(frame, request, trials=6, seed=123)
    assert isinstance(baseline, NullDistribution)
    assert baseline.trials == 6
    for metric in DEFAULT_METRICS:
        assert len(baseline.values(metric)) == 6
        assert all(math.isfinite(value) for value in baseline.values(metric))


def test_random_signal_baseline_is_deterministic_for_same_seed(candles):
    frame = candles.iloc[:140].reset_index(drop=True)
    request = BacktestRequest(limit=140)
    first = random_signal_baseline(frame, request, trials=4, seed=99)
    second = random_signal_baseline(frame, request, trials=4, seed=99)
    third = random_signal_baseline(frame, request, trials=4, seed=100)
    assert first.values("avg_r") == second.values("avg_r")
    assert first.values("total_return_pct") == second.values("total_return_pct")
    assert first.values("avg_r") != third.values("avg_r")


def test_random_signal_baseline_parallel_threads_match_serial_exactly(candles, monkeypatch):
    import axiom_perp.backtest.validation as validation

    frame = candles.iloc[:160].reset_index(drop=True)
    request = BacktestRequest(limit=160)
    monkeypatch.setattr(validation, "_null_trial_workers", lambda trials: 4)
    parallel = random_signal_baseline(frame, request, trials=32, seed=123)
    monkeypatch.setattr(validation, "_null_trial_workers", lambda trials: 1)
    serial = random_signal_baseline(frame, request, trials=32, seed=123)
    assert parallel.trials == serial.trials == 32
    for metric in DEFAULT_METRICS:
        assert parallel.values(metric) == serial.values(metric)
    # Deterministic across repeated parallel runs (trial order is preserved).
    monkeypatch.setattr(validation, "_null_trial_workers", lambda trials: 4)
    again = random_signal_baseline(frame, request, trials=32, seed=123)
    for metric in DEFAULT_METRICS:
        assert again.values(metric) == serial.values(metric)
    # Small trial counts stay serial (deterministic single-thread default path).
    monkeypatch.undo()
    assert validation._null_trial_workers(8) == 1


def test_random_signal_baseline_rejects_empty_and_none():
    request = BacktestRequest(limit=120)
    with pytest.raises(ValueError):
        random_signal_baseline(None, request, trials=2)
    with pytest.raises(ValueError):
        random_signal_baseline(empty_candles(), request, trials=2)


def test_significance_report_structure(candles):
    frame = candles.iloc[:180].reset_index(drop=True)
    request = BacktestRequest(limit=180)
    observed = observed_metrics({"avg_r": 0.5, "trades": 5, "win_rate_pct": 60.0})
    report = significance_report(frame, request, observed, trials=5, seed=7)
    assert set(report) == {"result", "null", "baseline"}
    assert report["null"]["trials"] == 5
    assert set(report["null"]["metrics"]) == set(DEFAULT_METRICS)
    result = report["result"]
    assert result["metric"] == "avg_r"
    assert result["observed"] == 0.5
    assert isinstance(result["passed"], bool)
    assert isinstance(report["baseline"], str) and report["baseline"]


def test_pure_noise_observation_fails_significance(candles):
    frame = candles.iloc[:160].reset_index(drop=True)
    request = BacktestRequest(limit=160)
    baseline = random_signal_baseline(frame, request, trials=8, seed=11)
    noise_observation = {"avg_r": baseline.mean("avg_r")}
    result = compare_to_null(noise_observation, baseline, metric="avg_r")
    assert result.passed is False
    assert result.p_value == pytest.approx(0.5)


def test_trades_as_records_serialises_trade_records():
    trade = TradeRecord(
        id="t-1",
        symbol="BTC/USDT:USDT",
        side="long",
        strategy="smc",
        entry_time=1,
        exit_time=2,
        entry=100.0,
        exit=110.0,
        quantity=1.0,
        pnl=9.9,
        pnl_pct=9.9,
        r_multiple=1.98,
        exit_reason="target",
        fees=0.1,
    )
    records = trades_as_records([trade])
    assert records == [trade.to_dict()]
    assert records[0]["id"] == "t-1"


def _random_trial_avg_r(frame, request, seeds):
    import random

    from axiom_perp.analysis.indicators import wilder_atr
    from axiom_perp.backtest.validation import (
        _shadow_settings,
        _simulate_random_trial,
        _strategy_geometry,
    )
    from axiom_perp.risk.manager import RiskManager

    highs = frame["high"].to_numpy(dtype="float64")
    lows = frame["low"].to_numpy(dtype="float64")
    opens = frame["open"].to_numpy(dtype="float64")
    closes = frame["close"].to_numpy(dtype="float64")
    timestamps = frame["ts"].to_numpy(dtype="int64")
    atr = wilder_atr(highs, lows, closes, 14)
    widths, long_share = _strategy_geometry(frame, request, highs, lows, closes, atr)
    risk = RiskManager(_shadow_settings(request, None), None)
    return [
        _simulate_random_trial(
            frame,
            request,
            random.Random(seed),
            widths,
            long_share,
            highs,
            lows,
            opens,
            closes,
            timestamps,
            atr,
            risk,
            35040.0,
        )["avg_r"]
        for seed in seeds
    ]


def test_random_control_pays_the_same_costs_as_the_backtest(candles):
    """Regression: the null control must not be cheaper than the strategy.

    The previous implementation anchored the stop/target on the slipped fill and
    never charged the entry fee, funding or exit slippage, so the null hypothesis
    was systematically cheaper than the strategy it was compared with.
    """
    frame = candles.iloc[:300].reset_index(drop=True)
    seeds = list(range(100, 115))
    # Stress the two costs (16 bps fee, 50 bps slippage) so the signal clearly
    # exceeds the path noise of this 15-trial mean under any exit geometry
    # (e.g. with the default ATR trailing stop enabled).
    cheap = _random_trial_avg_r(
        frame,
        BacktestRequest(limit=300, fee_bps=0.0, slippage_bps=0.0, funding_rate_bps=0.0),
        seeds,
    )
    costly = _random_trial_avg_r(
        frame,
        BacktestRequest(limit=300, fee_bps=16.0, slippage_bps=0.0, funding_rate_bps=0.0),
        seeds,
    )
    slipped = _random_trial_avg_r(
        frame,
        BacktestRequest(limit=300, fee_bps=0.0, slippage_bps=50.0, funding_rate_bps=0.0),
        seeds,
    )

    def mean(values):
        return sum(values) / len(values)

    assert mean(cheap) > mean(costly) + 0.05
    assert mean(cheap) > mean(slipped) + 0.05
