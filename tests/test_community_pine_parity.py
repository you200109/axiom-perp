"""Offline tests for the community SMC parity engine (Pine PRO twin).

Everything here is deterministic and offline: the session fixtures ``candles`` /
``candles_720`` / ``small_candles`` are seeded synthetic series, and the
hand-built frames pin down single rules (sweep filters, FVG strictness, OB
breaker flip, outcome simulation).
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from axiom_perp.analysis.community_pine_parity import (
    BASE,
    MAX_BLOCKS,
    MAX_GAPS,
    MAX_POOLS,
    STRATEGIES,
    WEIGHTS,
    CommunityConfig,
    CommunitySignal,
    CommunitySMCEngine,
    _simulate_outcome,
    compare_with_engine,
    run_community,
)
from axiom_perp.analysis.engine import SMCEngine
from axiom_perp.config import StrategyConfig
from axiom_perp.data.models import empty_candles


# ------------------------------------------------------------------ helpers
def _frame(rows: list[tuple[float, float, float, float]], volume: float = 100.0) -> pd.DataFrame:
    """Build a canonical candle frame from ``(open, high, low, close)`` rows."""
    ts = [1_700_000_000_000 + 60_000 * i for i in range(len(rows))]
    return pd.DataFrame(
        {
            "ts": pd.Series(ts, dtype="int64"),
            "open": [float(r[0]) for r in rows],
            "high": [float(r[1]) for r in rows],
            "low": [float(r[2]) for r in rows],
            "close": [float(r[3]) for r in rows],
            "volume": [float(volume)] * len(rows),
        }
    )


def _relaxed(**overrides) -> CommunityConfig:
    """Config with the confidence / RR gates removed so setups are observable."""
    base = dict(min_confidence=0.0, min_rr=0.1, target_rr=2.5)
    base.update(overrides)
    return CommunityConfig(**base)


# ------------------------------------------------------------------ config
def test_from_strategy_copies_project_fields():
    strategy = StrategyConfig()
    cfg = CommunityConfig.from_strategy(strategy)
    assert cfg.swing_length == strategy.swing_length
    assert cfg.equal_level_tolerance_atr == strategy.equal_level_tolerance_atr
    assert cfg.order_block_lookback == strategy.order_block_lookback
    assert cfg.stop_buffer_atr == strategy.stop_buffer_atr
    assert cfg.sweep_lookback == strategy.sweep_lookback
    assert cfg.signal_cooldown_bars == strategy.signal_cooldown_bars
    assert cfg.ote_start == strategy.ote_start
    assert cfg.ote_end == strategy.ote_end
    assert cfg.ote_max_age_bars == strategy.ote_max_age_bars
    assert cfg.min_confidence == strategy.min_confidence
    assert cfg.min_rr == strategy.min_rr
    assert cfg.target_rr == strategy.target_rr
    assert cfg.pb_credit_trend == strategy.pb_credit_trend_alignment
    assert cfg.enabled_strategies == tuple(strategy.enabled_strategies)
    # community defaults
    assert cfg.ob_use_body is True
    assert cfg.ob_mit_mode == "wick"
    assert cfg.use_breaker is True
    assert cfg.fvg_strict is False
    assert cfg.sweep_require_open is False


def test_from_strategy_applies_known_overrides_only():
    cfg = CommunityConfig.from_strategy(
        StrategyConfig(enabled_strategies=["PB", "ifvg"]),
        ob_use_body=False,
        use_breaker=False,
        not_a_field=123,
    )
    assert cfg.ob_use_body is False
    assert cfg.use_breaker is False
    assert cfg.enabled_strategies == ("pb", "ifvg")
    assert not hasattr(cfg, "not_a_field")


def test_weights_and_base_mirror_engine():
    from axiom_perp.analysis.engine import CONFIDENCE_WEIGHTS, STRATEGY_BASE_CONFIDENCE

    for key, value in WEIGHTS.items():
        assert CONFIDENCE_WEIGHTS[key] == value
    for key, value in BASE.items():
        assert STRATEGY_BASE_CONFIDENCE[key] == value
    assert STRATEGIES == ("smc", "ifvg", "ote", "pb")


# ------------------------------------------------------------- run basics
def test_run_is_deterministic(candles_720):
    first = run_community(candles_720)
    second = run_community(candles_720)
    assert [s.to_dict() for s in first.signals] == [s.to_dict() for s in second.signals]
    assert first.stats == second.stats


def test_empty_and_short_candles_do_not_crash():
    empty = run_community(empty_candles())
    assert empty.signals == []
    assert empty.stats["bars"] == 0
    short = run_community(_frame([(100.0, 101.0, 99.0, 100.0)] * 5))
    assert short.signals == []
    assert short.stats["bars"] == 5


def test_relaxed_config_emits_signals_with_valid_schema(candles_720):
    cfg = _relaxed()
    result = run_community(candles_720, cfg)
    assert result.signals, "relaxed gates must let setups through on 720 bars"
    ts_values = {int(value) for value in candles_720["ts"]}
    previous_index = -1
    for signal in result.signals:
        assert signal.index >= previous_index
        previous_index = signal.index
        assert signal.side in {"long", "short"}
        assert signal.strategy in STRATEGIES
        assert signal.ts == int(candles_720["ts"].iloc[signal.index])
        assert signal.ts in ts_values
        assert cfg.min_confidence <= signal.confidence <= 99.0
        assert signal.rr >= cfg.min_rr
        assert signal.rr == pytest.approx(cfg.target_rr, abs=1e-9)
        assert signal.entry > 0 and signal.stop > 0 and signal.take_profit > 0
        if signal.side == "long":
            assert signal.stop < signal.entry < signal.take_profit
        else:
            assert signal.take_profit < signal.entry < signal.stop
        assert set(signal.factors) <= set(WEIGHTS)
        assert len(signal.factors) == len(set(signal.factors))
        assert isinstance(signal.reasons, list) and signal.reasons
        expected = min(99.0, BASE[signal.strategy] + sum(WEIGHTS[f] for f in signal.factors))
        assert signal.confidence == pytest.approx(expected, abs=1e-9)


def test_default_config_respects_confidence_gate(candles_720):
    cfg = CommunityConfig()
    result = run_community(candles_720, cfg)
    for signal in result.signals:
        assert signal.confidence >= cfg.min_confidence
        assert signal.rr >= cfg.min_rr


def test_stats_counters_are_consistent(candles_720):
    result = run_community(candles_720, _relaxed())
    stats = result.stats
    assert stats["bars"] == len(candles_720)
    assert stats["signals"] == len(result.signals)
    assert sum(stats["by_strategy"].values()) == stats["signals"]
    for name in STRATEGIES:
        assert stats["by_strategy"][name] == sum(1 for s in result.signals if s.strategy == name)
    for key in ("bos", "choch", "sweeps", "gaps", "ifvg", "blocks", "breakers"):
        assert stats[key] >= 0
    assert stats["ifvg"] <= stats["gaps"]
    assert stats["breakers"] <= stats["blocks"]


def test_cooldown_is_respected_per_strategy_and_side(candles_720):
    cfg = _relaxed()
    result = run_community(candles_720, cfg)
    last: dict[str, int] = {}
    for signal in result.signals:
        key = f"{signal.strategy}:{signal.side}"
        if key in last:
            assert signal.index - last[key] >= cfg.signal_cooldown_bars
        last[key] = signal.index


def test_enabled_strategies_filter(candles_720):
    only_pb = CommunityConfig.from_strategy(
        StrategyConfig(enabled_strategies=["pb"]), min_confidence=0.0, min_rr=0.1
    )
    result = run_community(candles_720, only_pb)
    assert all(s.strategy == "pb" for s in result.signals)

    none = CommunityConfig(enabled_strategies=())
    assert run_community(candles_720, none).signals == []


def test_max_risk_atr_gate_blocks_everything(candles_720):
    cfg = _relaxed(max_risk_atr=1e-6)
    assert run_community(candles_720, cfg).signals == []


def test_engine_is_causal_on_truncated_prefix(candles):
    full = run_community(candles, _relaxed())
    prefix = candles.iloc[:350].reset_index(drop=True)
    partial = run_community(prefix, _relaxed())
    full_prefix = [s.to_dict() for s in full.signals if s.index < len(prefix)]
    partial_signals = [s.to_dict() for s in partial.signals]
    assert partial_signals == full_prefix


def test_bounded_arrays_match_pine_limits(candles_720):
    """The Pine script trims its arrays at fixed sizes; the twin keeps the same limits."""
    pine = (
        Path(__file__).resolve().parents[1]
        / "integrations"
        / "tradingview"
        / "axiom_smc_pro.pine"
    ).read_text(encoding="utf-8")
    assert f"array.size(fvgTop) > {MAX_GAPS}" in pine
    assert f"array.size(obTop) > {MAX_BLOCKS}" in pine
    assert f"array.size(liqPrice) > {MAX_POOLS}" in pine
    assert (MAX_GAPS, MAX_BLOCKS, MAX_POOLS) == (24, 16, 40)
    # trimming must not break determinism
    cfg = _relaxed()
    first = CommunitySMCEngine(cfg).run(candles_720)
    again = CommunitySMCEngine(cfg).run(candles_720)
    assert [s.to_dict() for s in first.signals] == [s.to_dict() for s in again.signals]
    assert first.stats["gaps"] > MAX_GAPS  # 720 bars produce more gaps than the cap


# ------------------------------------------------------- hand-built rules
def test_sweep_require_open_filter():
    # pivot low 98 at index 4 (confirmed at 7); bar 8 wicks to 96 but opens above 98.
    rows = [
        (100.0, 100.8, 99.2, 100.5),
        (100.5, 101.5, 100.0, 101.0),
        (101.0, 102.0, 100.8, 101.8),
        (101.8, 103.0, 101.5, 102.5),
        (102.5, 102.8, 98.0, 99.0),
        (99.0, 101.0, 99.0, 100.5),
        (100.5, 102.0, 100.0, 101.0),
        (101.0, 102.5, 100.5, 102.0),
        (102.0, 102.5, 96.0, 102.0),
        (102.0, 102.4, 100.0, 102.0),
        (102.0, 102.4, 100.0, 101.5),
        (101.5, 102.2, 100.0, 101.0),
        (101.0, 102.0, 99.5, 100.0),
    ]
    frame = _frame(rows)
    loose = run_community(frame, CommunityConfig())
    strict = run_community(frame, CommunityConfig(sweep_require_open=True))
    assert loose.stats["sweeps"] == 1
    assert strict.stats["sweeps"] == 0


def test_fvg_strict_requires_middle_close_beyond():
    loose_rows = [
        (99.0, 100.0, 98.5, 99.5),
        (99.5, 100.6, 99.3, 99.9),  # close 99.9 < high[0] = 100.0 -> strict filter rejects
        (100.3, 101.0, 100.1, 100.8),
    ]
    strict_rows = [
        (99.0, 100.0, 98.5, 99.5),
        (99.5, 100.6, 99.3, 100.2),  # close 100.2 > high[0] = 100.0 -> strict filter accepts
        (100.3, 101.0, 100.1, 100.8),
    ]
    assert run_community(_frame(loose_rows), CommunityConfig()).stats["gaps"] == 1
    assert run_community(_frame(loose_rows), CommunityConfig(fvg_strict=True)).stats["gaps"] == 0
    assert run_community(_frame(strict_rows), CommunityConfig(fvg_strict=True)).stats["gaps"] == 1
    assert run_community(_frame(strict_rows), CommunityConfig()).stats["gaps"] == 1


def test_min_fvg_atr_filter():
    rows = [
        (99.0, 100.0, 98.5, 99.5),
        (99.5, 100.6, 99.3, 100.2),
        (100.3, 101.0, 100.1, 100.8),  # gap = 100.1 - 100.0 = 0.1 (tiny vs ATR)
    ]
    frame = _frame(rows)
    assert run_community(frame, CommunityConfig()).stats["gaps"] == 1
    assert run_community(frame, CommunityConfig(min_fvg_atr=5.0)).stats["gaps"] == 0


def test_order_block_breaker_flip_and_dead_block():
    # swing high 103 at bar 3 (confirmed bar 6); close 103.2 at bar 7 breaks it.
    # last down candle before the break is bar 4 (open 102.0, close 100.8).
    # bar 9 closes 99.2 < 100.8 -> the bullish OB flips to a bearish breaker.
    rows = [
        (100.0, 101.0, 99.0, 100.5),
        (100.5, 101.5, 100.0, 101.0),
        (101.0, 102.0, 100.5, 101.5),
        (101.5, 103.0, 101.0, 102.0),
        (102.0, 102.5, 100.5, 100.8),
        (100.8, 101.8, 100.2, 101.5),
        (101.5, 102.2, 100.8, 101.8),
        (101.8, 103.5, 101.5, 103.2),
        (103.2, 103.4, 101.0, 101.2),
        (101.2, 101.5, 99.0, 99.2),
    ]
    frame = _frame(rows)
    with_breaker = run_community(frame, CommunityConfig())
    without_breaker = run_community(frame, CommunityConfig(use_breaker=False))
    assert with_breaker.stats["blocks"] >= 1
    assert with_breaker.stats["bos"] == 1
    assert with_breaker.stats["breakers"] == 1
    assert without_breaker.stats["breakers"] == 0


# ------------------------------------------------------------ outcome sim
def test_simulate_outcome_hits_and_ties():
    rows = [
        (100.0, 100.5, 99.5, 100.0),
        (100.0, 100.5, 99.5, 100.0),  # signal bar (index 1)
        (100.0, 101.0, 99.8, 100.5),  # neither
        (100.5, 104.0, 100.0, 103.0),  # target hit (long target 103.5)
    ]
    frame = _frame(rows)
    long_signal = CommunitySignal(1, 0, "long", "smc", 100.0, 98.0, 103.5, 80.0, 1.75)
    assert _simulate_outcome(frame, long_signal, max_hold_bars=10) == 1.0

    stop_first = _frame(
        [
            (100.0, 100.5, 99.5, 100.0),
            (100.0, 100.5, 99.5, 100.0),
            (100.0, 104.0, 97.0, 100.0),  # both stop 98 and target 103.5 inside one bar
        ]
    )
    assert _simulate_outcome(stop_first, long_signal, max_hold_bars=10) == -1.0

    timeout = _frame([(100.0, 100.5, 99.5, 100.0)] * 4)
    assert _simulate_outcome(timeout, long_signal, max_hold_bars=10) == 0.0

    short_signal = CommunitySignal(1, 0, "short", "smc", 100.0, 102.0, 96.5, 80.0, 1.75)
    short_frame = _frame(
        [
            (100.0, 100.5, 99.5, 100.0),
            (100.0, 100.5, 99.5, 100.0),
            (100.0, 100.2, 96.0, 97.0),
        ]
    )
    assert _simulate_outcome(short_frame, short_signal, max_hold_bars=10) == 1.0


# ------------------------------------------------------- compare_with_engine
def test_compare_with_engine_structure(candles_720):
    report = compare_with_engine(candles_720, include_signals=True)
    assert report["symbol"] == "BTC/USDT:USDT"
    assert report["timeframe"] == "15m"
    assert report["bars"] == len(candles_720)
    assert report["config"]["min_confidence"] == StrategyConfig().min_confidence
    for side in ("engine", "community"):
        summary = report[side]
        assert summary["count"] == len(report[f"{side}_signals"])
        assert summary["wins"] + summary["losses"] + summary["timeouts"] == summary["count"]
        assert sum(summary["by_strategy"].values()) == summary["count"]
        assert sum(summary["by_side"].values()) == summary["count"]
        assert 0.0 <= summary["win_rate"] <= 1.0
    overlap = report["overlap"]
    assert overlap["same_bar_same_strategy_side"] <= overlap["same_bar_same_side"]
    assert overlap["same_bar_same_side"] <= min(report["engine"]["count"], report["community"]["count"])
    assert 0.0 <= overlap["jaccard_bar_side"] <= 1.0
    for key in ("structure_events", "fvgs", "order_blocks", "liquidity", "sweeps", "swings"):
        assert key in report["engine_stats"]
        assert report["engine_stats"][key] >= 0
    assert report["community_stats"]["bars"] == len(candles_720)
    for payload in report["engine_signals"]:
        assert {"index", "time", "side", "strategy", "entry", "stop", "take_profit", "confidence", "rr"} <= set(payload)
    for payload in report["community_signals"]:
        assert {"index", "ts", "side", "strategy", "entry", "stop", "take_profit", "confidence", "rr", "factors"} <= set(payload)


def test_compare_engine_summary_matches_smce_engine(candles):
    report = compare_with_engine(candles)
    engine = SMCEngine(StrategyConfig()).run(candles)
    assert report["engine"]["count"] == len(engine.signals)
    assert report["engine_stats"]["fvgs"] == len(engine.fvgs)
    assert report["engine_stats"]["order_blocks"] == len(engine.order_blocks)
    assert report["engine_stats"]["swings"] == len(engine.swings)
    assert "engine_signals" not in report


def test_compare_applies_community_overrides(candles):
    default = compare_with_engine(candles)
    strict = compare_with_engine(
        candles, community_overrides={"ob_use_body": False, "use_breaker": False}
    )
    assert default["community_config"]["ob_use_body"] is True
    assert strict["community_config"]["ob_use_body"] is False
    assert strict["community_config"]["use_breaker"] is False
    assert strict["bars"] == default["bars"]
    assert strict["engine"] == default["engine"]  # the engine side is unaffected by community switches


def test_compare_with_explicit_community_config(candles):
    cfg = CommunityConfig(min_confidence=0.0, min_rr=0.1, enabled_strategies=("ifvg",))
    report = compare_with_engine(candles, community=cfg)
    assert report["community"]["count"] == sum(report["community"]["by_strategy"].values())
    assert report["community"]["by_strategy"]["smc"] == 0
    assert report["community"]["by_strategy"]["ote"] == 0
    assert report["community"]["by_strategy"]["pb"] == 0
    assert report["community_config"]["enabled_strategies"] == ["ifvg"]
