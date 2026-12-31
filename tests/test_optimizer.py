"""Tests for the walk-forward optimizer and its parameter-space helpers."""

from __future__ import annotations

import random

import optuna
import pytest

from axiom_perp.backtest.engine import BacktestRequest
from axiom_perp.config import Settings
from axiom_perp.optimize.walker import (
    DEFAULT_SPACE,
    INTEGER_PARAMS,
    OOSGates,
    OptimizerResult,
    ParameterSpace,
    TrialResult,
    WalkForwardOptimizer,
    score_metrics,
)


def test_parameter_space_sample_respects_bounds():
    space = ParameterSpace()
    params = space.sample(random.Random(42))
    assert set(params) == set(DEFAULT_SPACE)
    for name, (low, high) in DEFAULT_SPACE.items():
        assert low <= params[name] <= high
        if name in INTEGER_PARAMS:
            assert params[name] == int(params[name])


def test_parameter_space_clip_clamps_out_of_range():
    space = ParameterSpace()
    clipped = space.clip(
        {
            "min_confidence": 999.0,
            "min_rr": -5.0,
            "swing_length": 0.2,
            "order_block_lookback": 100.0,
        }
    )
    assert clipped["min_confidence"] == 90.0
    assert clipped["min_rr"] == 1.0
    assert clipped["swing_length"] == 2.0
    assert clipped["order_block_lookback"] == 20.0
    assert set(clipped) == set(DEFAULT_SPACE)


def test_parameter_space_neighbourhood_stays_inside_bounds():
    space = ParameterSpace()
    base = space.sample(random.Random(7))
    rng = random.Random(8)
    for _ in range(10):
        neighbour = space.neighbourhood(base, rng)
        assert set(neighbour) == set(DEFAULT_SPACE)
        for name, (low, high) in DEFAULT_SPACE.items():
            assert low <= neighbour[name] <= high


def test_parameter_space_suggest_uses_optuna_trial():
    optuna.logging.set_verbosity(optuna.logging.WARNING)
    study = optuna.create_study(direction="maximize")
    trial = study.ask()
    params = ParameterSpace().suggest(trial)
    assert set(params) == set(DEFAULT_SPACE)
    for name, (low, high) in DEFAULT_SPACE.items():
        assert low <= params[name] <= high
        if name in INTEGER_PARAMS:
            assert params[name] == int(params[name])


def test_score_metrics_min_trades_gate():
    assert score_metrics({"trades": 0}) == pytest.approx(-999.0)
    assert score_metrics({"trades": 2, "sharpe": 5.0}) == pytest.approx(-997.0)
    assert score_metrics({"trades": 3}) == pytest.approx(-996.0)


def test_score_metrics_rewards_profitability():
    good = score_metrics(
        {
            "trades": 20,
            "sharpe": 2.0,
            "profit_factor": 2.0,
            "total_return_pct": 10.0,
            "max_drawdown_pct": 5.0,
            "win_rate_pct": 60.0,
        }
    )
    bad = score_metrics(
        {
            "trades": 20,
            "sharpe": -1.0,
            "profit_factor": 0.5,
            "total_return_pct": -10.0,
            "max_drawdown_pct": 20.0,
            "win_rate_pct": 35.0,
        }
    )
    assert good > 0
    assert bad < good


def test_score_metrics_clamps_extreme_inputs():
    extreme = score_metrics(
        {
            "trades": 10,
            "sharpe": 100.0,
            "profit_factor": 100.0,
            "total_return_pct": 0.0,
            "max_drawdown_pct": 0.0,
            "win_rate_pct": 50.0,
        }
    )
    clamped = score_metrics(
        {
            "trades": 10,
            "sharpe": 10.0,
            "profit_factor": 10.0,
            "total_return_pct": 0.0,
            "max_drawdown_pct": 0.0,
            "win_rate_pct": 50.0,
        }
    )
    assert extreme == clamped


def test_optimizer_too_few_candles_returns_failed(candles):
    optimizer = WalkForwardOptimizer(Settings())
    frame = candles.iloc[:60].reset_index(drop=True)
    result = optimizer.optimize(
        frame, BacktestRequest(limit=60), trials=2, data_source="synthetic"
    )
    assert isinstance(result, OptimizerResult)
    assert result.status == "failed"
    assert result.error
    assert result.best is None


def test_optimizer_small_run_returns_valid_result(candles):
    frame = candles.iloc[:300].reset_index(drop=True)
    optimizer = WalkForwardOptimizer(Settings())
    result = optimizer.optimize(
        frame,
        BacktestRequest(limit=300),
        trials=3,
        seed=7,
        data_source="synthetic",
        significance_trials=10,
        plateau_samples=3,
    )
    assert isinstance(result, OptimizerResult)
    assert result.status == "done"
    assert result.progress == pytest.approx(100.0)
    assert result.id.startswith("opt-")
    assert result.data_source == "synthetic"
    assert len(result.results) == 3
    assert [item["rank"] for item in result.results] == [1, 2, 3]
    for item in result.results:
        assert {
            "params",
            "score",
            "metrics",
            "train_metrics",
            "oos_metrics",
            "oos_score",
            "oos_trades",
            "rank",
            "significance",
            "plateau",
            "eligible",
        } <= set(item)
    if result.best is not None:
        assert {
            "params",
            "score",
            "metrics",
            "train_score",
            "train_metrics",
            "significance",
            "plateau",
        } <= set(result.best)
        assert result.best["plateau"]["samples"] <= 3
        assert isinstance(result.best["plateau"]["flat"], bool)


def test_optimizer_progress_callback_is_invoked(candles):
    frame = candles.iloc[:200].reset_index(drop=True)
    optimizer = WalkForwardOptimizer(Settings())
    progress: list[float] = []
    optimizer.optimize(
        frame,
        BacktestRequest(limit=200),
        trials=2,
        seed=3,
        data_source="synthetic",
        progress_cb=progress.append,
        enable_significance=False,
        plateau_samples=0,
    )
    assert len(progress) == 2
    assert progress[-1] == pytest.approx(80.0)
    assert all(0.0 <= value <= 80.0 for value in progress)


def test_optimizer_without_significance_marks_candidates_eligible(candles):
    frame = candles.iloc[:240].reset_index(drop=True)
    optimizer = WalkForwardOptimizer(Settings())
    result = optimizer.optimize(
        frame,
        BacktestRequest(limit=240),
        trials=2,
        seed=1,
        data_source="synthetic",
        enable_significance=False,
        plateau_samples=0,
        # With significance disabled, eligibility is decided by the OOS gates
        # alone; open them wide so this test keeps exercising that path.
        min_oos_trades=0,
        min_oos_sharpe=float("-inf"),
        min_oos_return_pct=float("-inf"),
    )
    assert result.status == "done"
    assert result.significance_enabled is False
    assert all(item["eligible"] for item in result.results)
    assert result.best is not None
    assert result.best["plateau"]["samples"] == 0
    assert result.best["plateau"]["flat"] is True
    assert result.best["significance"] == {}


def test_optimizer_result_to_dict_keys():
    payload = OptimizerResult(id="opt-x", progress=42.346).to_dict()
    assert set(payload) == {
        "id",
        "status",
        "progress",
        "best",
        "results",
        "data_source",
        "error",
        "train_ratio",
        "warmup_bars",
        "note",
        "sampler",
        "significance_enabled",
    }
    assert payload["progress"] == 42.35
    assert payload["status"] == "done"


def test_trial_result_to_dict_keys():
    trial = TrialResult(params={"min_rr": 1.5}, score=1.23456, metrics={"trades": 5})
    payload = trial.to_dict()
    assert payload["params"] == {"min_rr": 1.5}
    assert payload["score"] == 1.2346
    assert payload["metrics"] == {"trades": 5}
    assert payload["eligible"] is False


def test_split_index_respects_bounds():
    assert WalkForwardOptimizer._split_index(100, 0.7) == 60
    assert WalkForwardOptimizer._split_index(200, 0.7) == 140
    assert WalkForwardOptimizer._split_index(1000, 0.7) == 700
    assert WalkForwardOptimizer._split_index(1000, 0.99) == 940
    assert WalkForwardOptimizer._split_index(1000, 0.01) == 60


def test_oos_gates_report_failures():
    gates = OOSGates(min_trades=8, min_sharpe=0.0, min_return_pct=-2.0)
    reasons = gates.reasons({"trades": 2, "sharpe": -1.0, "total_return_pct": -5.0})
    assert len(reasons) == 3
    assert any("成交" in reason for reason in reasons)
    assert gates.passed({"trades": 8, "sharpe": 0.0, "total_return_pct": -2.0}) is True
    assert gates.passed({"trades": 7, "sharpe": 0.0, "total_return_pct": 0.0}) is False


def test_optimizer_rejects_candidates_that_fail_oos_gates(candles):
    frame = candles.iloc[:300].reset_index(drop=True)
    optimizer = WalkForwardOptimizer(Settings())
    result = optimizer.optimize(
        frame,
        BacktestRequest(limit=300),
        trials=3,
        seed=7,
        data_source="synthetic",
        significance_trials=10,
        plateau_samples=3,
        min_oos_trades=10_000,
    )
    assert result.status == "done"
    assert result.best is None
    for item in result.results:
        assert item["eligible"] is False
        assert item["oos_gates"]["passed"] is False
        assert any("成交" in reason for reason in item["oos_gates"]["reasons"])


def test_optimizer_default_gates_follow_evolution_settings(candles):
    frame = candles.iloc[:240].reset_index(drop=True)
    settings = Settings()
    settings.evolution.min_oos_trades = 10_000
    optimizer = WalkForwardOptimizer(settings)
    result = optimizer.optimize(
        frame,
        BacktestRequest(limit=240),
        trials=2,
        seed=1,
        data_source="synthetic",
        enable_significance=False,
        plateau_samples=0,
    )
    assert result.best is None
    assert all(item["eligible"] is False for item in result.results)
    assert all(
        item["oos_gates"]["gates"]["min_trades"] == 10_000
        for item in result.results
    )


def test_bars_per_year_matches_timeframe():
    assert WalkForwardOptimizer._bars_per_year("15m") == pytest.approx(35_040.0)
    assert WalkForwardOptimizer._bars_per_year("1h") == pytest.approx(8_760.0)
