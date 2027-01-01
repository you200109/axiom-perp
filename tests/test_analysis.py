"""Tests for indicators, structure, zone trackers and the SMC engine."""

from __future__ import annotations

import numpy as np
import pytest

from axiom_perp.analysis.engine import Analysis, SMCEngine, STRATEGY_LABELS
from axiom_perp.analysis.indicators import (
    ema,
    pivot_candidates,
    sma,
    true_range,
    wilder_atr,
)
from axiom_perp.analysis.models import Signal, Swing
from axiom_perp.analysis.structure import StructureTracker, alternate_swings
from axiom_perp.analysis.zones import (
    FVGTracker,
    LiquidityTracker,
    OTECalculator,
    OrderBlockTracker,
)
from axiom_perp.config import StrategyConfig
from axiom_perp.data.models import empty_candles


# --------------------------------------------------------------- indicators
def test_sma_known_values():
    out = sma(np.array([1.0, 2.0, 3.0, 4.0]), 2)
    assert np.isnan(out[0])
    assert out[1:] == pytest.approx([1.5, 2.5, 3.5])


def test_sma_period_longer_than_series_is_all_nan():
    out = sma(np.array([1.0, 2.0]), 5)
    assert np.isnan(out).all()


def test_ema_is_seeded_with_sma_and_then_recursive():
    out = ema(np.array([1.0, 2.0, 3.0, 4.0, 5.0]), 3)
    assert np.isnan(out[:2]).all()
    assert out[2:] == pytest.approx([2.0, 3.0, 4.0])


def test_ema_short_series_returns_mean_in_last_slot():
    out = ema(np.array([2.0, 4.0]), 5)
    assert np.isnan(out[0])
    assert out[1] == pytest.approx(3.0)


def test_true_range_matches_manual_values():
    high = np.array([10.0, 12.0, 11.0])
    low = np.array([9.0, 10.0, 9.0])
    close = np.array([9.5, 11.0, 10.0])
    out = true_range(high, low, close)
    assert out == pytest.approx([1.0, 2.5, 2.0])


def test_wilder_atr_constant_range_is_constant():
    high = np.full(20, 10.0)
    low = np.full(20, 9.0)
    close = np.full(20, 9.5)
    out = wilder_atr(high, low, close, period=5)
    assert len(out) == 20
    assert out == pytest.approx(np.ones(20))


def test_wilder_atr_short_series_returns_mean():
    out = wilder_atr(np.array([10.0, 12.0]), np.array([9.0, 10.0]), np.array([9.5, 11.0]), period=14)
    assert out == pytest.approx([1.75, 1.75])


def test_pivot_candidates_find_local_extreme():
    high = np.array([1.0, 2.0, 5.0, 2.0, 1.0, 3.0, 4.0, 3.0, 1.0])
    low = np.array([0.0, 1.0, 2.0, 1.0, 0.0, 1.0, 2.0, 1.0, 0.0])
    highs, lows = pivot_candidates(high, low, left=1, right=1)
    assert 2 in highs
    assert 6 in highs
    assert 4 in lows
    assert 2 not in lows


def test_pivot_candidates_confirm_inside_series():
    high = np.array([1.0, 2.0, 5.0, 2.0, 1.0, 3.0, 4.0, 3.0, 1.0])
    low = np.array([0.0, 1.0, 2.0, 1.0, 0.0, 1.0, 2.0, 1.0, 0.0])
    highs, lows = pivot_candidates(high, low, left=1, right=2)
    assert all(0 <= index <= len(high) - 1 - 2 for index in highs + lows)


def test_pivot_candidates_short_series_is_empty():
    highs, lows = pivot_candidates(np.array([1.0, 2.0]), np.array([0.0, 1.0]), 2, 2)
    assert highs == []
    assert lows == []


# ---------------------------------------------------------------- structure
def _swing(index: int, kind: str, price: float) -> Swing:
    return Swing(index=index, confirmed_index=index + 1, kind=kind, price=price, ts=index * 1000)


def test_alternate_swings_keeps_most_extreme_same_kind():
    raw = [
        _swing(1, "high", 100.0),
        _swing(3, "high", 105.0),
        _swing(5, "low", 90.0),
        _swing(7, "low", 85.0),
        _swing(9, "high", 110.0),
    ]
    out = alternate_swings(raw)
    assert [item.kind for item in out] == ["high", "low", "high"]
    assert [item.price for item in out] == [105.0, 85.0, 110.0]
    assert [item.index for item in out] == [3, 7, 9]


def test_structure_tracker_bos_then_choch():
    tracker = StructureTracker()
    tracker.add_swing(_swing(2, "high", 110.0))
    first = tracker.update(index=4, ts=4000, close=111.0)
    assert first is not None
    assert first.kind == "BOS"
    assert first.side == "bullish"
    assert first.broken_index == 2
    assert tracker.trend == "bullish"
    assert tracker.bos_count == 1

    tracker.add_swing(_swing(6, "low", 100.0))
    second = tracker.update(index=8, ts=8000, close=99.0)
    assert second is not None
    assert second.kind == "CHoCH"
    assert second.side == "bearish"
    assert tracker.trend == "bearish"
    assert tracker.bos_count == 2


def test_structure_break_requires_swing_before_bar():
    tracker = StructureTracker()
    tracker.add_swing(_swing(5, "high", 110.0))
    assert tracker.update(index=5, ts=5000, close=120.0) is None
    assert tracker.trend == "neutral"


def test_structure_break_clears_broken_swing_reference():
    tracker = StructureTracker()
    tracker.add_swing(_swing(2, "high", 110.0))
    tracker.update(index=4, ts=4000, close=111.0)
    assert tracker.last_swing_high is None


# -------------------------------------------------------------------- zones
def test_fvg_lifecycle_fill_invalidate_invert():
    tracker = FVGTracker()
    gap = tracker.add("bullish", bottom=100.0, top=105.0, index=1, ts=1000)
    assert tracker.active_at(0) == []
    assert tracker.active_at(1) == [gap]

    tracker.update(index=2, high=106.0, low=104.0, close=105.0)
    assert gap.filled_index == 2
    assert gap.status_at(2) == "filled"
    assert gap.effective_side_at(2) == "bullish"

    tracker.update(index=3, high=104.0, low=99.0, close=99.5)
    assert gap.invalidated_index == 3
    assert gap.status_at(3) == "invalidated"

    tracker.update(index=4, high=107.0, low=101.0, close=106.0)
    assert gap.inverted_index == 4
    assert gap.status_at(4) == "inverted"
    assert gap.label == "IFVG"
    assert gap.effective_side_at(4) == "bearish"
    assert gap.effective_side_at(1) == "bullish"


def test_bearish_fvg_inverts_to_bullish():
    tracker = FVGTracker()
    gap = tracker.add("bearish", bottom=100.0, top=105.0, index=1, ts=1000)
    tracker.update(index=2, high=106.0, low=101.0, close=105.0)
    assert gap.invalidated_index == 2
    tracker.update(index=3, high=104.0, low=99.0, close=99.0)
    assert gap.inverted_index == 3
    assert gap.effective_side_at(3) == "bullish"
    assert gap.status_at(3) == "inverted"


def test_order_block_bullish_mitigation():
    tracker = OrderBlockTracker()
    block = tracker.add("bullish", top=105.0, bottom=100.0, index=1, ts=1000)
    assert tracker.active_at(1) == [block]
    tracker.update(index=2, high=106.0, low=104.0)
    assert block.mitigated_index == 2
    assert block.status_at(2) == "mitigated"
    assert tracker.active_at(2) == []


def test_order_block_bearish_mitigation():
    tracker = OrderBlockTracker()
    block = tracker.add("bearish", top=105.0, bottom=100.0, index=1, ts=1000)
    tracker.update(index=2, high=99.0, low=98.0)
    assert block.mitigated_index is None
    tracker.update(index=3, high=101.0, low=98.0)
    assert block.mitigated_index == 3
    assert tracker.active_at(3) == []


def test_liquidity_clusters_equal_highs():
    tracker = LiquidityTracker()
    tracker.set_tolerance(0.15)
    tracker.add_swing(_swing(1, "high", 100.0), atr=10.0)
    tracker.add_swing(_swing(3, "high", 100.1), atr=10.0)
    assert len(tracker.levels) == 1
    level = tracker.levels[0]
    assert level.side == "buy_side"
    assert level.kind == "equal_high"
    assert level.touches == 2
    assert level.price == pytest.approx(100.05)


def test_liquidity_sweep_detection_buy_side():
    tracker = LiquidityTracker()
    tracker.add_swing(_swing(1, "high", 100.0), atr=10.0)
    tracker.update(index=3, ts=3000, high=101.0, low=99.0, close=99.0)
    assert tracker.levels[0].swept is True
    assert len(tracker.sweeps) == 1
    sweep = tracker.sweeps[0]
    assert sweep["side"] == "bearish"
    assert sweep["kind"] == "swing_high"
    assert sweep["touches"] == 1
    assert tracker.active_at(3) == []


def test_liquidity_sweep_requires_close_back_inside():
    tracker = LiquidityTracker()
    tracker.add_swing(_swing(1, "high", 100.0), atr=10.0)
    tracker.update(index=3, ts=3000, high=101.0, low=99.0, close=101.0)
    assert tracker.levels[0].swept is False
    assert tracker.sweeps == []
    assert tracker.active_at(3) == tracker.levels


def test_liquidity_sweep_detection_sell_side():
    tracker = LiquidityTracker()
    tracker.add_swing(_swing(1, "low", 90.0), atr=10.0)
    tracker.update(index=3, ts=3000, high=91.0, low=89.0, close=91.0)
    assert len(tracker.sweeps) == 1
    assert tracker.sweeps[0]["side"] == "bullish"


def test_ote_bullish_zone_math():
    ote = OTECalculator()
    ote.add_bullish(100.0, 200.0, index=10, ts=1000, leg_index=2)
    zone = ote.latest("bullish")
    assert zone is not None
    assert zone.side == "bullish"
    assert zone.high == pytest.approx(200.0 - 0.618 * 100.0)
    assert zone.low == pytest.approx(200.0 - 0.79 * 100.0)
    assert zone.equilibrium == pytest.approx(200.0 - 0.705 * 100.0)
    assert zone.start_index == 2
    assert zone.end_index == 10
    assert ote.latest("bearish") is None


def test_ote_bearish_zone_math():
    ote = OTECalculator()
    ote.add_bearish(200.0, 100.0, index=20, ts=2000, leg_index=12)
    zone = ote.latest("bearish")
    assert zone is not None
    assert zone.low == pytest.approx(100.0 + 0.618 * 100.0)
    assert zone.high == pytest.approx(100.0 + 0.79 * 100.0)
    assert zone.equilibrium == pytest.approx(100.0 + 0.705 * 100.0)


def test_ote_set_ratios_normalises_bounds():
    ote = OTECalculator()
    ote.set_ratios(0.8, 0.6)
    assert ote.ote_start == pytest.approx(0.6)
    assert ote.ote_end == pytest.approx(0.8)


def test_ote_rejects_non_positive_legs():
    ote = OTECalculator()
    ote.add_bullish(200.0, 100.0, index=1, ts=1, leg_index=0)
    ote.add_bearish(100.0, 200.0, index=1, ts=1, leg_index=0)
    assert ote.zones == []


# ------------------------------------------------------------------- engine
@pytest.fixture(scope="module")
def analysis(candles):
    return SMCEngine().run(candles)


def test_engine_run_returns_analysis(analysis, candles):
    assert isinstance(analysis, Analysis)
    assert analysis.symbol == "BTC/USDT:USDT"
    assert analysis.timeframe == "15m"
    assert len(analysis.candles) == len(candles) == 400
    assert len(analysis.atr_series) == 400
    assert len(analysis.ema_fast) == 400
    assert len(analysis.ema_slow) == 400


def test_engine_detects_swings_structure_fvg_ob_ote_liquidity(analysis):
    assert len(analysis.swings) > 0
    assert len(analysis.structure) > 0
    assert len(analysis.fvgs) > 0
    assert len(analysis.order_blocks) > 0
    assert len(analysis.liquidity) > 0
    assert len(analysis.sweeps) > 0
    assert analysis.ote_bullish is not None or analysis.ote_bearish is not None


def test_engine_stats_and_notes_are_populated(analysis):
    expected = {
        "price",
        "change_pct",
        "high_24h",
        "low_24h",
        "volume_24h",
        "atr",
        "trend",
        "bias_score",
        "regime",
        "equilibrium",
        "liquidity_bias",
    }
    assert expected <= set(analysis.stats)
    assert analysis.stats["price"] > 0
    assert 0 <= analysis.stats["bias_score"] <= 100
    assert analysis.stats["trend"] in {"up", "down", "up_weak", "down_weak", "range"}
    assert analysis.stats["regime"] in {"trending", "ranging"}
    assert len(analysis.notes) >= 2
    assert isinstance(analysis.premium_discount, dict)
    assert analysis.premium_discount["zone"] in {"premium", "discount", "unknown"}


def test_engine_emits_signals(analysis):
    assert len(analysis.signals) > 0


def test_engine_signals_have_complete_fields(analysis, candles):
    config = StrategyConfig()
    ts_values = set(int(value) for value in candles["ts"])
    ids = [signal.id for signal in analysis.signals]
    assert len(ids) == len(set(ids))
    for signal in analysis.signals:
        assert signal.side in {"long", "short"}
        assert signal.strategy in STRATEGY_LABELS
        assert signal.ts in ts_values
        assert 0 <= signal.confidence <= 100
        assert signal.confidence >= config.min_confidence
        assert signal.rr >= config.min_rr
        assert signal.entry > 0 and signal.stop > 0 and signal.take_profit > 0
        if signal.side == "long":
            assert signal.stop < signal.entry < signal.take_profit
        else:
            assert signal.take_profit < signal.entry < signal.stop
        assert isinstance(signal.reasons, list)


def test_signal_to_dict_contains_wire_fields():
    signal = Signal(
        id="sig-1-smc",
        index=1,
        ts=123,
        side="long",
        strategy="smc",
        entry=100.123456789,
        stop=99.0,
        take_profit=103.0,
        confidence=72.341,
        rr=2.3456,
        reasons=["bos"],
    )
    payload = signal.to_dict()
    assert payload["id"] == "sig-1-smc"
    assert payload["time"] == 123
    assert payload["side"] == "long"
    assert payload["strategy"] == "smc"
    assert payload["entry"] == pytest.approx(100.12345679)
    assert payload["confidence"] == pytest.approx(72.34)
    assert payload["rr"] == pytest.approx(2.346)
    assert payload["status"] == "active"
    assert payload["reasons"] == ["bos"]
    assert payload["entry_type"] == "market"


def test_signals_as_dicts_newest_first(analysis):
    payloads = analysis.signals_as_dicts(limit=5)
    assert len(payloads) <= 5
    times = [item["time"] for item in payloads]
    assert times == sorted(times, reverse=True)
    assert payloads[0]["id"] == analysis.signals[-1].id


def test_engine_is_causal_when_truncating_last_bars(candles):
    full = SMCEngine().run(candles)
    prefix = candles.iloc[:350].reset_index(drop=True)
    partial = SMCEngine().run(prefix)
    full_prefix = [signal.to_dict() for signal in full.signals if signal.index < len(prefix)]
    partial_signals = [signal.to_dict() for signal in partial.signals]
    assert partial_signals == full_prefix

    full_structure = [
        (event.index, event.kind, event.side, event.price)
        for event in full.structure
        if event.index < len(prefix)
    ]
    partial_structure = [
        (event.index, event.kind, event.side, event.price) for event in partial.structure
    ]
    assert partial_structure == full_structure


def test_engine_is_causal_on_short_prefix(candles):
    full = SMCEngine().run(candles)
    prefix = candles.iloc[:300].reset_index(drop=True)
    partial = SMCEngine().run(prefix)
    assert [s.to_dict() for s in partial.signals] == [
        s.to_dict() for s in full.signals if s.index < len(prefix)
    ]


def test_engine_empty_candles_returns_empty_analysis():
    result = SMCEngine().run(empty_candles())
    assert isinstance(result, Analysis)
    assert result.signals == []
    assert result.swings == []
    assert result.stats["trend"] == "unknown"
    assert result.notes
    assert result.last_index == 0


def test_engine_handles_very_short_candles(candles):
    result = SMCEngine().run(candles.head(20).reset_index(drop=True))
    assert isinstance(result, Analysis)
    assert len(result.candles) == 20
    assert len(result.stats) >= 10


def test_engine_respects_enabled_strategies(candles):
    result = SMCEngine(StrategyConfig(enabled_strategies=["pb"])).run(candles)
    assert result.signals
    assert {signal.strategy for signal in result.signals} == {"pb"}


def test_engine_with_no_enabled_strategies_emits_no_signals(candles):
    result = SMCEngine(StrategyConfig(enabled_strategies=[])).run(candles)
    assert result.signals == []


def test_default_strategies_can_reach_default_confidence_gate(candles_720):
    """Regression: ifvg / ote used to be mathematically unable to pass 68.

    With only the base + one factor they topped out at 56 / 44, so the two
    default-enabled families could never fire.  They must now be able to
    produce signals at the untouched default configuration.
    """
    result = SMCEngine().run(candles_720)
    strategies = {signal.strategy for signal in result.signals}
    assert {"pb", "smc", "ifvg", "ote"} <= strategies
    for signal in result.signals:
        assert signal.confidence >= StrategyConfig().min_confidence
        assert signal.strategy in {"pb", "smc", "ifvg", "ote"}


def test_pb_confidence_ceiling_and_opt_in_trend_alignment(candles_720):
    """PB tops out at 68 with the legacy scoring, so at min_confidence=70 it is silent.

    The opt-in ``pb_credit_trend_alignment`` flag credits the EMA trend the
    setup already requires; it is OFF by default (candidate only, not gated).
    """
    legacy_70 = SMCEngine(
        StrategyConfig(enabled_strategies=["pb"], min_confidence=70.0)
    ).run(candles_720)
    assert legacy_70.signals == []
    fixed_70 = SMCEngine(
        StrategyConfig(
            enabled_strategies=["pb"],
            min_confidence=70.0,
            pb_credit_trend_alignment=True,
        )
    ).run(candles_720)
    assert fixed_70.signals
    assert all(
        signal.strategy == "pb" and signal.confidence >= 70.0
        for signal in fixed_70.signals
    )
    default_cfg = SMCEngine(StrategyConfig(enabled_strategies=["pb"])).run(candles_720)
    assert default_cfg.signals  # legacy scoring still fires at the default 68 gate


def test_analysis_last_index_uses_candle_count(candles):
    result = SMCEngine().run(candles.head(10).reset_index(drop=True))
    assert result.last_index == 9


@pytest.mark.parametrize(
    ("timeframe", "expected_bars"),
    [("5m", 288), ("15m", 96), ("1h", 24), ("4h", 6)],
)
def test_engine_24h_stats_match_timeframe_window(candles, timeframe, expected_bars):
    import pandas as pd

    recent = candles.assign(
        ts=candles["ts"] + 86_400_000 * 5,
        close=candles["close"] * 2,
        high=candles["high"] * 2,
        low=candles["low"] * 2,
    )
    frame = pd.concat([candles, recent], ignore_index=True)
    result = SMCEngine().run(frame, timeframe=timeframe)
    stats = result.stats
    window = frame.tail(expected_bars)
    assert stats["high_24h"] == pytest.approx(float(window["high"].max()))
    assert stats["low_24h"] == pytest.approx(float(window["low"].min()))
    assert stats["volume_24h"] == pytest.approx(float(window["volume"].sum()))
    assert stats["low_24h"] <= stats["price"] <= stats["high_24h"]
    reference = float(frame["close"].iloc[-expected_bars])
    assert stats["change_pct"] == pytest.approx((stats["price"] - reference) / reference * 100.0)
