"""Tests for the five new candidate strategy families (``analysis.strategies_new``).

All tests are deterministic and offline: candles come from a seeded synthetic
generator and funding rows are synthetic as well.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from axiom_perp.analysis.models import Signal, StructureEvent, Swing, VolumeProfile
from axiom_perp.analysis.strategies_new import (
    NEW_STRATEGY_LABELS,
    NEW_STRATEGY_NAMES,
    SUITE_BASE_CONFIDENCE,
    SUITE_CONFIDENCE_WEIGHTS,
    NewStrategyAdapter,
    NewStrategyConfig,
    NewStrategyEngine,
    _make_signal,
    _normalise_funding,
    _price_zone,
    _prior_extremes,
)
from axiom_perp.analysis.structure import StructureTracker
from axiom_perp.config import StrategyConfig

ROOT = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------ helpers
def make_candles(n: int = 1500, seed: int = 7) -> pd.DataFrame:
    """Random-walk candles with wicks (same generator as the smoke script)."""
    rng = np.random.default_rng(seed)
    ts = np.arange(n, dtype="int64") * 900_000
    close = 20000.0 * np.exp(np.cumsum(rng.normal(-0.00015, 0.004, n)))
    open_ = np.empty(n)
    open_[0] = close[0]
    open_[1:] = close[:-1]
    span = np.abs(rng.normal(0.0, 0.0018, n)) * close
    high = np.maximum(open_, close) + span * rng.uniform(0.2, 1.0, n)
    low = np.minimum(open_, close) - span * rng.uniform(0.2, 1.0, n)
    volume = np.abs(rng.normal(1.0, 0.45, n)) + 0.1
    return pd.DataFrame(
        {"ts": ts, "open": open_, "high": high, "low": low, "close": close, "volume": volume}
    )


def make_funding(n: int = 300, seed: int = 11) -> list[dict]:
    rng = np.random.default_rng(seed)
    rate = rng.normal(0.00002, 0.00025, n)
    return [{"ts": int(i * 8 * 3_600_000), "rate": float(rate[i])} for i in range(n)]


@pytest.fixture(scope="module")
def candles_1500() -> pd.DataFrame:
    return make_candles(1500, seed=7)


@pytest.fixture(scope="module")
def funding_rows() -> list[dict]:
    return make_funding(300, seed=11)


@pytest.fixture(scope="module")
def all_families_analysis(candles_1500, funding_rows):
    engine = NewStrategyEngine(NewStrategyConfig(enabled=NEW_STRATEGY_NAMES))
    return engine.run(candles_1500, "BTC/USDT:USDT", "15m", funding=funding_rows)


# ------------------------------------------------------------------ config
def test_new_strategy_names_are_stable_and_labelled():
    assert NEW_STRATEGY_NAMES == ("sweep_rev", "va_rev", "cvd_res", "orb_break", "funding")
    assert set(NEW_STRATEGY_LABELS) == set(NEW_STRATEGY_NAMES)
    assert set(SUITE_BASE_CONFIDENCE) == set(NEW_STRATEGY_NAMES)
    # every factor a family emits must have a weight (otherwise confidence silently drops)
    for key in ("liquidity_sweep", "sweep_rejection", "confirm_displacement", "value_edge",
                "range_breakout", "funding_extreme", "momentum_confirm", "delta_confirmation"):
        assert key in SUITE_CONFIDENCE_WEIGHTS


def test_from_strategy_config_copies_shared_fields():
    strategy = StrategyConfig(
        min_confidence=70.0,
        min_rr=2.0,
        target_rr=3.0,
        stop_buffer_atr=0.25,
        signal_cooldown_bars=9,
        swing_length=4,
        vp_lookback=120,
        vp_bins=40,
        vp_value_area_pct=0.8,
        enabled_strategies=["ifvg", "Sweep_Rev", "unknown"],
    )
    cfg = NewStrategyConfig.from_strategy_config(strategy)
    assert cfg.min_confidence == 70.0
    assert cfg.min_rr == 2.0
    assert cfg.target_rr == 3.0
    assert cfg.stop_buffer_atr == 0.25
    assert cfg.signal_cooldown_bars == 9
    assert cfg.swing_length == 4
    assert cfg.vp_lookback == 120
    assert cfg.vp_bins == 40
    assert cfg.vp_value_area_pct == 0.8
    # enabled is lower-cased and kept verbatim; the engine filters to known names
    assert cfg.enabled == ("ifvg", "sweep_rev", "unknown")


def test_engine_ignores_unknown_enabled_names(candles_1500):
    analysis = NewStrategyEngine(NewStrategyConfig(enabled=("nope",))).run(candles_1500)
    assert analysis.signals == []
    assert analysis.stats["families"] == {}


# ------------------------------------------------------------------ helpers
def test_prior_extremes_exclude_current_bar_and_respect_window():
    values = np.array([1.0, 5.0, 3.0, 2.0, 4.0, 6.0])
    hi, lo = _prior_extremes(values, 3)
    assert np.isnan(hi[0]) and np.isnan(hi[2])  # not enough history
    # i=3: window is [0,1,2] -> max 5, min 1
    assert hi[3] == 5.0 and lo[3] == 1.0
    # i=4: window is [1,2,3] -> max 5, min 2 (value 4 at i=4 excluded)
    assert hi[4] == 5.0 and lo[4] == 2.0
    # i=5: window is [2,3,4] -> max 4, min 2 (value 6 at i=5 excluded)
    assert hi[5] == 4.0 and lo[5] == 2.0


def test_price_zone_uses_recent_swing_midpoint():
    tracker = StructureTracker()
    assert _price_zone(tracker, 100.0) == "unknown"
    tracker.add_swing(Swing(index=1, confirmed_index=4, kind="high", price=120.0, ts=1))
    tracker.add_swing(Swing(index=5, confirmed_index=8, kind="low", price=80.0, ts=5))
    assert _price_zone(tracker, 110.0) == "premium"
    assert _price_zone(tracker, 90.0) == "discount"
    assert _price_zone(tracker, 100.0) == "discount"  # exactly at the midpoint is not premium


def test_normalise_funding_sorts_and_accepts_dicts_and_objects():
    class Row:
        def __init__(self, ts, rate):
            self.ts = ts
            self.rate = rate

    rows = [
        {"ts": 2000, "rate": 0.0002},
        Row(1000, -0.0001),
        {"ts": "bad", "rate": 0.1},
        {"ts": 3000},
    ]
    ts, rate = _normalise_funding(rows)
    assert list(ts) == [1000, 2000]
    assert rate == pytest.approx([-0.0001, 0.0002])
    empty_ts, empty_rate = _normalise_funding(None)
    assert empty_ts.size == 0 and empty_rate.size == 0


def test_make_signal_geometry_and_gates():
    cfg = NewStrategyConfig(min_confidence=68.0, min_rr=1.8, target_rr=2.5)
    factors = ["liquidity_sweep", "sweep_rejection", "confirm_displacement"]
    signal = _make_signal(
        index=10, ts=123, side="long", strategy="sweep_rev", entry=100.0, stop=98.0,
        cfg=cfg, reasons=["r"], factors=factors, meta={"setup": "x"},
    )
    assert isinstance(signal, Signal)
    assert signal.take_profit == pytest.approx(105.0)
    assert signal.rr == pytest.approx(2.5)
    assert signal.confidence == pytest.approx(30 + 20 + 10 + 8)
    assert signal.id == "sig-10-sweep_rev"

    short = _make_signal(
        index=11, ts=124, side="short", strategy="sweep_rev", entry=100.0, stop=102.0,
        cfg=cfg, reasons=["r"], factors=factors,
    )
    assert short is not None and short.take_profit == pytest.approx(95.0)

    # confidence below the floor -> rejected
    assert _make_signal(
        index=10, ts=123, side="long", strategy="sweep_rev", entry=100.0, stop=98.0,
        cfg=cfg, reasons=[], factors=["liquidity_sweep"],
    ) is None
    # min_rr is a floor: with min_rr=3 above target_rr=2.5 the take-profit is
    # placed at max(target_rr, min_rr)=3R and the signal is produced (it used
    # to be rejected on every bar because rr was identically target_rr).
    floor = NewStrategyConfig(min_rr=3.0, target_rr=2.5, min_confidence=0.0)
    floored = _make_signal(
        index=10, ts=123, side="long", strategy="sweep_rev", entry=100.0, stop=98.0,
        cfg=floor, reasons=[], factors=factors,
    )
    assert floored is not None
    assert floored.take_profit == pytest.approx(106.0)
    assert floored.rr == pytest.approx(3.0)
    # A min_rr below target_rr leaves the take-profit at target_rr (2.5R).
    relaxed = NewStrategyConfig(min_rr=2.0, target_rr=2.5, min_confidence=0.0)
    relaxed_signal = _make_signal(
        index=10, ts=123, side="long", strategy="sweep_rev", entry=100.0, stop=98.0,
        cfg=relaxed, reasons=[], factors=factors,
    )
    assert relaxed_signal is not None
    assert relaxed_signal.take_profit == pytest.approx(105.0)
    assert relaxed_signal.rr == pytest.approx(2.5)
    # degenerate risk -> rejected
    assert _make_signal(
        index=10, ts=123, side="long", strategy="sweep_rev", entry=100.0, stop=100.0,
        cfg=cfg, reasons=[], factors=factors,
    ) is None


# ------------------------------------------------------------------ engine: every family
@pytest.mark.parametrize("family", NEW_STRATEGY_NAMES)
def test_each_family_emits_valid_signals(family, candles_1500, funding_rows):
    cfg = NewStrategyConfig(enabled=(family,))
    funding = funding_rows if family == "funding" else None
    analysis = NewStrategyEngine(cfg).run(candles_1500, "BTC/USDT:USDT", "15m", funding=funding)
    assert analysis.signals, f"{family} produced no signals on the synthetic sample"
    assert analysis.stats["families"] == {family: len(analysis.signals)}
    assert analysis.stats["triggers"].get(family, 0) >= len(analysis.signals)
    for signal in analysis.signals:
        assert signal.strategy == family
        assert signal.side in {"long", "short"}
        risk = abs(signal.entry - signal.stop)
        assert risk > 0
        assert signal.confidence >= cfg.min_confidence
        assert signal.confidence <= 99.0
        assert signal.rr >= cfg.min_rr
        if signal.side == "long":
            assert signal.stop < signal.entry < signal.take_profit
        else:
            assert signal.stop > signal.entry > signal.take_profit
        assert signal.reasons and isinstance(signal.meta, dict)


def test_funding_family_requires_funding_rows(candles_1500):
    analysis = NewStrategyEngine(NewStrategyConfig(enabled=("funding",))).run(candles_1500)
    assert analysis.signals == []


def test_all_families_together_emit_and_report(all_families_analysis):
    analysis = all_families_analysis
    assert analysis.signals
    assert set(analysis.stats["families"]) == set(NEW_STRATEGY_NAMES)
    # every enabled family shows up at least once in the combined run
    assert all(count > 0 for count in analysis.stats["families"].values())
    assert analysis.swings and analysis.structure
    assert len(analysis.delta_series) == len(analysis.candles)
    assert analysis.volume_profile is not None
    assert analysis.premium_discount["bars"] == len(analysis.candles)
    assert analysis.notes and "新策略族" in analysis.notes[0]


def test_per_bar_competition_and_cooldown(all_families_analysis, candles_1500):
    signals = all_families_analysis.signals
    cfg = NewStrategyConfig()
    indexes = [signal.index for signal in signals]
    # at most one signal per bar (families compete, highest confidence wins)
    assert len(indexes) == len(set(indexes))
    # same strategy+side never fires twice inside the cooldown window
    last: dict[str, int] = {}
    for signal in signals:
        key = f"{signal.strategy}:{signal.side}"
        if key in last:
            assert signal.index - last[key] >= cfg.signal_cooldown_bars
        last[key] = signal.index
    # every emitted signal carries a confidence inside the common 0-99 scale
    for signal in signals:
        assert cfg.min_confidence <= signal.confidence <= 99.0


def test_signal_timestamps_are_candle_timestamps(all_families_analysis, candles_1500):
    ts_values = set(int(value) for value in candles_1500["ts"])
    for signal in all_families_analysis.signals:
        assert signal.ts in ts_values
        assert signal.ts == int(candles_1500["ts"].iloc[signal.index])


def test_causality_prefix_invariance(candles_1500, funding_rows):
    """Signals on the prefix must not depend on future candles (no look-ahead)."""
    cfg = NewStrategyConfig(enabled=NEW_STRATEGY_NAMES)
    full = NewStrategyEngine(cfg).run(candles_1500, "BTC/USDT:USDT", "15m", funding=funding_rows)
    cut = len(candles_1500) - 20
    prefix = candles_1500.iloc[:cut].reset_index(drop=True)
    part = NewStrategyEngine(cfg).run(prefix, "BTC/USDT:USDT", "15m", funding=funding_rows)
    margin = cfg.swing_length  # pivots need `swing_length` bars of confirmation
    full_sig = {s.index: s for s in full.signals if s.index < cut - margin}
    part_sig = {s.index: s for s in part.signals if s.index < cut - margin}
    assert full_sig.keys() == part_sig.keys()
    for index, signal in full_sig.items():
        other = part_sig[index]
        assert signal.strategy == other.strategy
        assert signal.side == other.side
        assert signal.entry == pytest.approx(other.entry)
        assert signal.stop == pytest.approx(other.stop)
        assert signal.confidence == pytest.approx(other.confidence)


# ------------------------------------------------------------------ family specifics
def test_sweep_rev_both_sides_and_meta(candles_1500):
    analysis = NewStrategyEngine(NewStrategyConfig(enabled=("sweep_rev",))).run(candles_1500)
    sides = {signal.side for signal in analysis.signals}
    assert sides == {"long", "short"}
    for signal in analysis.signals:
        assert signal.meta["setup"] == "sweep_reversal"
        assert signal.index - signal.meta["sweep_index"] <= NewStrategyConfig().sweep_confirm_window
        assert signal.index > signal.meta["sweep_index"]


def test_va_rev_signal_has_poc_on_target_side(candles_1500):
    analysis = NewStrategyEngine(NewStrategyConfig(enabled=("va_rev",))).run(candles_1500)
    for signal in analysis.signals:
        meta = signal.meta
        assert meta["setup"] == "value_reversion"
        assert meta["val"] <= meta["poc"] <= meta["vah"]
        if signal.side == "long":
            assert meta["poc"] > signal.entry
        else:
            assert meta["poc"] < signal.entry


def test_cvd_res_meta_links_divergence_and_structure(all_families_analysis):
    cvd = [s for s in all_families_analysis.signals if s.strategy == "cvd_res"]
    assert cvd
    for signal in cvd:
        assert signal.meta["setup"] == "cvd_structure_resonance"
        assert signal.meta["divergence"] in {"bullish", "bearish"}
        assert signal.meta["strength"] >= NewStrategyConfig().cvd_min_strength


def test_orb_break_one_per_day_and_side(candles_1500):
    analysis = NewStrategyEngine(NewStrategyConfig(enabled=("orb_break",))).run(candles_1500)
    assert analysis.signals
    seen: set[tuple[int, str]] = set()
    for signal in analysis.signals:
        assert signal.meta["setup"] == "range_breakout"
        key = (signal.meta["day_utc"], signal.side)
        assert key not in seen, "orb_break fired twice for the same UTC day and side"
        seen.add(key)
        # breakout closes beyond the range edge
        if signal.side == "long":
            assert signal.entry > signal.meta["range_high"]
        else:
            assert signal.entry < signal.meta["range_low"]


def test_orb_break_respects_utc_window(candles_1500):
    """The range is collected inside [start, start+hours) UTC; the first signal of a
    day can only appear on a bar at or after the window end."""
    cfg = NewStrategyConfig(enabled=("orb_break",), orb_start_hour=0, orb_range_hours=8)
    analysis = NewStrategyEngine(cfg).run(candles_1500)
    for signal in analysis.signals:
        hour = int(signal.ts // 3_600_000) % 24
        assert hour >= 8


def test_funding_family_uses_extreme_rates(candles_1500, funding_rows):
    cfg = NewStrategyConfig(enabled=("funding",))
    analysis = NewStrategyEngine(cfg).run(candles_1500, "BTC/USDT:USDT", "15m", funding=funding_rows)
    assert analysis.signals
    for signal in analysis.signals:
        assert signal.meta["setup"] == "funding_tilt"
        rate = signal.meta["funding_rate"]
        assert abs(rate) >= cfg.funding_extreme
        # crowded longs (positive rate) -> short; crowded shorts -> long
        if rate > 0:
            assert signal.side == "short"
        else:
            assert signal.side == "long"


def test_funding_filter_blocks_conflicting_direction(candles_1500):
    """With funding_filter=True no long may fire while the latest rate is above the
    tilt limit, and no short while it is below the negative limit."""
    cfg = NewStrategyConfig(enabled=NEW_STRATEGY_NAMES, funding_filter=True)
    # a constant, strongly positive rate: longs are blocked
    rows = [{"ts": int(i * 8 * 3_600_000), "rate": 0.001} for i in range(400)]
    analysis = NewStrategyEngine(cfg).run(candles_1500, "BTC/USDT:USDT", "15m", funding=rows)
    for signal in analysis.signals:
        assert signal.side == "short"
    # a constant, strongly negative rate: shorts are blocked
    rows = [{"ts": int(i * 8 * 3_600_000), "rate": -0.001} for i in range(400)]
    analysis = NewStrategyEngine(cfg).run(candles_1500, "BTC/USDT:USDT", "15m", funding=rows)
    for signal in analysis.signals:
        assert signal.side == "long"


def test_empty_candles_is_safe():
    empty = pd.DataFrame(columns=["ts", "open", "high", "low", "close", "volume"])
    analysis = NewStrategyEngine(NewStrategyConfig(enabled=NEW_STRATEGY_NAMES)).run(empty)
    assert analysis.signals == []
    assert analysis.stats["signals"] == 0
    assert analysis.notes


# ------------------------------------------------------------------ adapter / backtest path
def test_adapter_matches_engine_output(candles_1500, funding_rows):
    strategy = StrategyConfig(min_confidence=70.0, min_rr=2.0, enabled_strategies=["sweep_rev"])
    adapter = NewStrategyAdapter(strategy, funding_by_symbol={"BTC/USDT:USDT": funding_rows})
    analysis = adapter.run(candles_1500, "BTC/USDT:USDT", "15m")
    direct = NewStrategyEngine(
        NewStrategyConfig.from_strategy_config(strategy)
    ).run(candles_1500, "BTC/USDT:USDT", "15m", funding=funding_rows)
    assert [s.id for s in analysis.signals] == [s.id for s in direct.signals]
    assert [s.confidence for s in analysis.signals] == [s.confidence for s in direct.signals]


def test_adapter_drives_backtest_engine_through_monkeypatch(candles_1500, monkeypatch):
    """Patching the module-level SMCEngine name is all the validation script does;
    the backtester then runs the new family through its normal path."""
    import axiom_perp.backtest.engine as bt_engine
    from axiom_perp.backtest.engine import BacktestEngine, BacktestRequest

    monkeypatch.setattr(bt_engine, "SMCEngine", NewStrategyAdapter)
    request = BacktestRequest(
        symbol="BTC/USDT:USDT",
        timeframe="15m",
        limit=len(candles_1500),
        max_leverage=3.0,
        max_open_positions=2,
        min_confidence=70.0,
        min_rr=2.0,
        enabled_strategies=["sweep_rev", "orb_break"],
    )
    result = BacktestEngine().run(candles_1500, request, data_source="synthetic")
    assert result.signals_generated > 0
    assert result.metrics["trades"] > 0
    assert all(trade["strategy"] in {"sweep_rev", "orb_break"} for trade in result.trades)


def test_validation_geometry_reads_new_family_signals(candles_1500, monkeypatch):
    import axiom_perp.backtest.validation as bt_validation
    from axiom_perp.analysis.indicators import wilder_atr
    from axiom_perp.backtest.engine import BacktestRequest

    monkeypatch.setattr(bt_validation, "SMCEngine", NewStrategyAdapter)
    request = BacktestRequest(
        symbol="BTC/USDT:USDT", timeframe="15m", limit=len(candles_1500),
        min_confidence=70.0, min_rr=2.0, enabled_strategies=["sweep_rev"],
    )
    highs = candles_1500["high"].to_numpy("float64")
    lows = candles_1500["low"].to_numpy("float64")
    closes = candles_1500["close"].to_numpy("float64")
    atr = wilder_atr(highs, lows, closes, 14)
    widths, long_share = bt_validation._strategy_geometry(
        candles_1500, request, highs, lows, closes, atr
    )
    assert widths and all(width > 0 for width in widths)
    assert 0.0 <= long_share <= 1.0


# ------------------------------------------------------------------ validation script helpers
def _load_validation_script():
    path = ROOT / "scripts" / "validate_new_strategies.py"
    if not path.exists():
        pytest.skip("validation script not present")
    spec = importlib.util.spec_from_file_location("validate_new_strategies", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["validate_new_strategies"] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_validation_script_split_and_window_match_walker():
    script = _load_validation_script()
    # walker: max(60, min(total-60, int(total*0.7)))
    assert script._split_index(5999) == 4199
    assert script._split_index(100) == 60
    assert script._split_index(150) == 90  # min(150-60, 105) = 90
    assert script._split_index(120) == 60  # int(120*0.7)=84 > 120-60=60
    frame = pd.DataFrame({"ts": np.arange(5999, dtype="int64")})
    warmup = min(200, max(30, 4199 // 3))
    assert warmup == 200
    window = script._window(frame, 4199, 5999, warmup)
    assert len(window) == 2000
    assert int(window["ts"].iloc[0]) == 3999
    assert int(window["ts"].iloc[-1]) == 5998


def test_validation_script_reference_settings_ignore_user_file(monkeypatch):
    script = _load_validation_script()
    settings = script.reference_settings()
    assert settings.trading.max_leverage == 3.0
    assert settings.strategy.swing_length == 4
    assert settings.strategy.min_confidence == 70.0
    assert settings.strategy.min_rr == 2.0
    assert settings.execution.fee_bps == 4.0
    assert settings.execution.slippage_bps == 1.5
    assert settings.execution.funding_rate_bps == 0.01
    # the reference must never depend on the mutable user settings file
    import axiom_perp.config as config_module

    assert config_module.USER_CONFIG_PATH.name == "settings.json"


def test_validation_script_configs_cover_existing_and_new_families():
    script = _load_validation_script()
    assert set(script.EXISTING_FAMILIES) == {"pb", "ifvg", "smc", "ote"}
    for family in NEW_STRATEGY_NAMES:
        assert script.CONFIGS[family] == (family,)
    assert script.CONFIGS["new_all"] == NEW_STRATEGY_NAMES
    assert script.CONFIGS["deploy_all"] == script.EXISTING_FAMILIES + NEW_STRATEGY_NAMES
    assert script.TRIALS == 200 and script.SEED == 20240101 and script.ALPHA == 0.05
    assert script.MIN_TRADES == 20
    assert script.OOS_MIN_TRADES == 8 and script.OOS_MIN_SHARPE == 0.0
    assert script.OOS_MIN_RETURN_PCT == -2.0


def test_install_adapter_routes_legacy_new_and_mixed(candles_1500, funding_rows, monkeypatch):
    """Legacy-only configs must hit the original SMCEngine untouched; new-only go
    to the adapter; mixed (deploy_all) merges both."""
    import axiom_perp.backtest.engine as bt_engine
    import axiom_perp.backtest.validation as bt_validation
    from axiom_perp.analysis.engine import SMCEngine as OriginalSMCEngine

    script = _load_validation_script()
    monkeypatch.setattr(bt_engine, "SMCEngine", OriginalSMCEngine)
    monkeypatch.setattr(bt_validation, "SMCEngine", OriginalSMCEngine)
    script.install_adapter({"BTC/USDT:USDT": funding_rows})
    factory = bt_engine.SMCEngine
    assert bt_validation.SMCEngine is factory

    legacy_cfg = StrategyConfig(min_confidence=70.0, min_rr=2.0, enabled_strategies=["ifvg", "pb", "smc", "ote"])
    legacy = factory(legacy_cfg).run(candles_1500, "BTC/USDT:USDT", "15m")
    reference = OriginalSMCEngine(legacy_cfg).run(candles_1500, "BTC/USDT:USDT", "15m")
    assert [s.id for s in legacy.signals] == [s.id for s in reference.signals]
    assert [s.confidence for s in legacy.signals] == [s.confidence for s in reference.signals]

    new_cfg = StrategyConfig(min_confidence=70.0, min_rr=2.0, enabled_strategies=["sweep_rev"])
    new = factory(new_cfg).run(candles_1500, "BTC/USDT:USDT", "15m")
    assert new.signals and all(s.strategy == "sweep_rev" for s in new.signals)

    mixed_cfg = StrategyConfig(min_confidence=70.0, min_rr=2.0, enabled_strategies=["ifvg", "sweep_rev"])
    mixed = factory(mixed_cfg).run(candles_1500, "BTC/USDT:USDT", "15m")
    families = {s.strategy for s in mixed.signals}
    assert families <= {"ifvg", "pb", "smc", "ote", "sweep_rev"}
    assert [s.index for s in mixed.signals] == sorted(s.index for s in mixed.signals)
    assert mixed.stats["new_families"] == {"sweep_rev": sum(1 for s in new.signals)}


def test_adapter_ignores_legacy_names_in_enabled():
    cfg = StrategyConfig(enabled_strategies=["ifvg", "sweep_rev"])
    adapter = NewStrategyAdapter(cfg)
    assert adapter.config.enabled == ("sweep_rev",)


# ------------------------------------------------------------------ registered SMCEngine path
def test_strategy_config_accepts_orb_break_and_keeps_default_unchanged():
    assert StrategyConfig().enabled_strategies == ["pb", "ifvg", "smc", "ote"]
    cfg = StrategyConfig(enabled_strategies=["orb_break"])
    assert cfg.enabled_strategies == ["orb_break"]


def test_smce_engine_registers_orb_break(candles_1500):
    from axiom_perp.analysis.engine import SMCEngine

    cfg = StrategyConfig(min_confidence=70.0, min_rr=2.0, enabled_strategies=["orb_break"])
    analysis = SMCEngine(cfg).run(candles_1500, "BTC/USDT:USDT", "15m")
    direct = NewStrategyEngine(NewStrategyConfig.from_strategy_config(cfg)).run(
        candles_1500, "BTC/USDT:USDT", "15m"
    )
    assert analysis.signals, "orb_break should fire on the synthetic 15m series"
    assert all(signal.strategy == "orb_break" for signal in analysis.signals)
    assert [s.id for s in analysis.signals] == [s.id for s in direct.signals]
    assert analysis.stats["new_families"] == {"orb_break": len(direct.signals)}


def test_smce_engine_default_config_has_no_new_family_hook(candles_1500):
    from axiom_perp.analysis.engine import SMCEngine

    analysis = SMCEngine(StrategyConfig(min_confidence=70.0, min_rr=2.0)).run(candles_1500)
    assert "new_families" not in analysis.stats
    assert all(signal.strategy in {"pb", "ifvg", "smc", "ote"} for signal in analysis.signals)


def test_smce_engine_mixed_legacy_and_orb_break(candles_1500):
    from axiom_perp.analysis.engine import SMCEngine

    cfg = StrategyConfig(min_confidence=70.0, min_rr=2.0, enabled_strategies=["ifvg", "orb_break"])
    analysis = SMCEngine(cfg).run(candles_1500, "BTC/USDT:USDT", "15m")
    families = {signal.strategy for signal in analysis.signals}
    assert "orb_break" in families
    assert families <= {"ifvg", "pb", "smc", "ote", "orb_break"}
    assert [s.index for s in analysis.signals] == sorted(s.index for s in analysis.signals)


def test_backtest_engine_uses_registered_orb_break_without_monkeypatch(candles_1500):
    from axiom_perp.backtest.engine import BacktestEngine, BacktestRequest

    request = BacktestRequest(
        symbol="BTC/USDT:USDT",
        timeframe="15m",
        limit=len(candles_1500),
        max_leverage=100.0,
        max_open_positions=2,
        min_confidence=70.0,
        min_rr=2.0,
        enabled_strategies=["orb_break"],
    )
    result = BacktestEngine().run(candles_1500, request, data_source="synthetic")
    assert result.signals_generated > 0
    assert result.metrics["trades"] > 0
    assert all(trade["strategy"] == "orb_break" for trade in result.trades)


def test_validation_format_table_marks_pass_and_fail():
    script = _load_validation_script()
    row = {
        "config": "sweep_rev", "series": "btc_15m", "signals": 30, "trades": 25,
        "win_rate_pct": 30.0, "total_return_pct": 1.5, "sharpe": 0.5, "avg_r": 0.1,
        "null_mean": -0.2, "null_std": 0.1, "p_value": 0.01, "percentile": 99.0,
        "full_passed": True, "oos_trades": 10, "oos_avg_r": 0.2, "oos_p_value": 0.02,
        "oos_quality_passed": True, "oos_passed": True, "passed": True,
    }
    table = script.format_table([row], configs=["sweep_rev"])
    lines = [line for line in table.splitlines() if line.startswith("| btc_15m")]
    assert len(lines) == 1
    assert lines[0].rstrip(" |").endswith("✓")
