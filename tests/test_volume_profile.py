"""Tests for the OHLCV volume profile and cumulative-delta approximations."""

from __future__ import annotations

import numpy as np
import pytest

from axiom_perp.analysis.engine import SMCEngine
from axiom_perp.analysis.models import Signal
from axiom_perp.analysis.volume_profile import (
    DeltaDivergenceTracker,
    VolumeProfileCalculator,
    bar_delta,
    cumulative_delta,
)
from axiom_perp.api.serializers import dashboard_payload, merge_forming_bar
from axiom_perp.backtest.engine import BacktestEngine, BacktestRequest
from axiom_perp.backtest.validation import significance_report
from axiom_perp.config import StrategyConfig


# ------------------------------------------------------------------ bar delta
def test_bar_delta_sign_rules():
    high = np.array([10.0, 10.0, 10.0])
    low = np.array([0.0, 0.0, 0.0])
    close = np.array([10.0, 0.0, 5.0])
    volume = np.array([100.0, 100.0, 100.0])
    out = bar_delta(high, low, close, volume)
    assert out[0] == pytest.approx(100.0)  # close == high -> all buying
    assert out[1] == pytest.approx(-100.0)  # close == low -> all selling
    assert out[2] == pytest.approx(0.0)  # close == midpoint -> neutral


def test_bar_delta_zero_range_bars_contribute_zero():
    out = bar_delta(
        np.array([5.0, 5.0]), np.array([5.0, 5.0]), np.array([5.0, 5.0]), np.array([50.0, 50.0])
    )
    assert out == pytest.approx([0.0, 0.0])


def test_bar_delta_is_bounded_by_volume():
    out = bar_delta(np.array([10.0]), np.array([0.0]), np.array([7.5]), np.array([40.0]))
    assert abs(out[0]) <= 40.0
    assert out[0] > 0


def test_cumulative_delta_is_running_sum():
    deltas = np.array([3.0, -1.0, 4.0])
    out = cumulative_delta(deltas)
    assert out == pytest.approx([3.0, 2.0, 6.0])


def test_bar_delta_ignores_non_finite_bars():
    out = bar_delta(
        np.array([10.0, 10.0, np.nan, 10.0]),
        np.array([0.0, 0.0, 0.0, np.inf]),
        np.array([10.0, 0.0, 5.0, 5.0]),
        np.array([100.0, np.nan, 100.0, 100.0]),
    )
    assert out[0] == pytest.approx(100.0)
    assert out[1] == pytest.approx(0.0)
    assert out[2] == pytest.approx(0.0)
    assert out[3] == pytest.approx(0.0)
    assert np.all(np.isfinite(cumulative_delta(out)))


def test_delta_divergence_tracker_rejects_non_finite_strength():
    cvd = np.array([0.0, 5.0, np.nan, np.nan])
    tracker = DeltaDivergenceTracker(min_strength=0.05)
    assert tracker.add_swing(kind="high", pivot_index=1, confirmed_index=3, price=10.0, ts=2, cvd=cvd) is None
    assert tracker.add_swing(kind="high", pivot_index=3, confirmed_index=4, price=11.0, ts=3, cvd=cvd) is None
    assert tracker.divergences == []


def test_engine_vp_survives_nan_volume_bar():
    import pandas as pd

    data = _linear_frame()
    volume = data["volume"].copy()
    volume[60] = np.nan
    frame = pd.DataFrame({**data, "open": data["close"], "volume": volume})
    engine = SMCEngine(StrategyConfig(enabled_strategies=["vp"]))
    result = engine.run(frame)
    assert np.all(np.isfinite(result.cumulative_delta))
    assert all(d.strength > 0 and np.isfinite(d.strength) for d in result.delta_divergences)


# ------------------------------------------------------------- volume profile
def _linear_frame(count: int = 120) -> dict[str, np.ndarray]:
    """Rising then falling prices with rising volume, fully deterministic."""
    half = count // 2
    close = np.concatenate(
        [
            np.linspace(100.0, 150.0, half, endpoint=False),
            np.linspace(150.0, 100.0, count - half),
        ]
    )
    high = close + 1.0
    low = close - 1.0
    volume = np.linspace(10.0, 30.0, count)
    ts = (np.arange(count) + 1) * 60_000
    return {"ts": ts, "high": high, "low": low, "close": close, "volume": volume}


def test_volume_profile_snapshot_levels_are_sane():
    data = _linear_frame()
    calc = VolumeProfileCalculator(lookback=60, bins=16, value_area_pct=0.70)
    profile = calc.snapshot(len(data["close"]) - 1, **data)
    assert profile is not None
    assert profile.low == pytest.approx(float(data["low"].min()))
    assert profile.high == pytest.approx(float(data["high"].max()))
    assert profile.val <= profile.poc <= profile.vah
    assert profile.val >= profile.low
    assert profile.vah <= profile.high
    assert profile.total_volume == pytest.approx(float(data["volume"][-60:].sum()))
    assert profile.value_area_share >= calc.value_area_pct
    assert profile.value_area_share <= 1.0 + 1e-9
    assert len(profile.rows) == 16
    assert sum(row.volume for row in profile.rows) == pytest.approx(profile.total_volume, rel=1e-6)
    assert sum(row.share for row in profile.rows) == pytest.approx(1.0, abs=1e-6)
    assert sum(1 for row in profile.rows if row.poc) == 1
    assert all(row.in_value_area for row in profile.rows if row.poc)


def test_volume_profile_snapshot_without_rows_has_empty_rows():
    data = _linear_frame()
    calc = VolumeProfileCalculator(lookback=60, bins=16)
    profile = calc.snapshot(len(data["close"]) - 1, **data, with_rows=False)
    assert profile is not None
    assert profile.rows == []


def test_volume_profile_is_causal_under_prefix_truncation():
    data = _linear_frame(200)
    calc = VolumeProfileCalculator(lookback=50, bins=16)
    full = calc.snapshot(150, **data)
    prefix_low = data["low"][:151]
    prefix = {key: value[:151] for key, value in data.items()}
    partial = calc.snapshot(150, **prefix)
    assert full is not None and partial is not None
    assert partial.poc == pytest.approx(full.poc)
    assert partial.vah == pytest.approx(full.vah)
    assert partial.val == pytest.approx(full.val)
    assert partial.total_volume == pytest.approx(full.total_volume)
    # The rolling window must not read bars after end_index.
    beyond = calc.snapshot(150, **{**data, "low": np.append(prefix_low, [0.0])})
    assert beyond is not None
    assert beyond.poc == pytest.approx(full.poc)


def test_volume_profile_rejects_short_or_degenerate_windows():
    data = _linear_frame()
    calc = VolumeProfileCalculator(lookback=60, bins=16, min_bars=5)
    assert calc.snapshot(3, **data) is None  # fewer than min_bars bars
    assert calc.snapshot(-1, **data) is None
    flat = {key: np.full(30, 50.0) for key in ("high", "low", "close", "volume")}
    flat["ts"] = np.arange(30) * 60_000
    profile = calc.snapshot(29, **flat)
    assert profile is not None
    assert profile.poc == pytest.approx(50.0)
    assert profile.vah == pytest.approx(50.0)
    assert profile.val == pytest.approx(50.0)
    assert profile.value_area_share == pytest.approx(1.0)


def test_volume_profile_single_bin_window_hits_poc_bin():
    data = _linear_frame()
    calc = VolumeProfileCalculator(lookback=40, bins=4)
    profile = calc.snapshot(39, **data)
    assert profile is not None
    mid = (profile.low + profile.high) / 2
    assert abs(profile.poc - mid) <= (profile.high - profile.low) / 2 + 1e-9


# ----------------------------------------------------------- delta divergence
def _cvd_frame() -> dict[str, np.ndarray]:
    """Two lower lows in price while cumulative delta makes higher lows."""
    count = 12
    high = np.full(count, 10.0)
    low = np.full(count, 0.0)
    close = np.full(count, 9.0)  # every bar closes near its high: positive delta
    volume = np.linspace(10.0, 20.0, count)
    return {
        "ts": np.arange(count) * 60_000,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    }


def test_delta_divergence_bullish_detected_on_confirmation():
    data = _cvd_frame()
    cvd = cumulative_delta(bar_delta(data["high"], data["low"], data["close"], data["volume"]))
    tracker = DeltaDivergenceTracker(min_strength=0.05)
    first = tracker.add_swing(
        kind="low", pivot_index=2, confirmed_index=3, price=100.0, ts=180_000, cvd=cvd
    )
    assert first is None  # no previous pivot yet
    second = tracker.add_swing(
        kind="low", pivot_index=10, confirmed_index=11, price=95.0, ts=660_000, cvd=cvd
    )
    assert second is not None
    assert second.side == "bullish"
    assert second.price == pytest.approx(95.0)
    assert second.prev_price == pytest.approx(100.0)
    assert second.pivot_index == 10
    assert second.prev_pivot_index == 2
    assert second.index == 11
    assert second.strength > 0
    assert second.strength <= 1.0
    assert tracker.divergences == [second]


def test_delta_divergence_ignores_higher_low():
    data = _cvd_frame()
    cvd = cumulative_delta(bar_delta(data["high"], data["low"], data["close"], data["volume"]))
    tracker = DeltaDivergenceTracker()
    tracker.add_swing(kind="low", pivot_index=2, confirmed_index=3, price=100.0, ts=180_000, cvd=cvd)
    assert (
        tracker.add_swing(kind="low", pivot_index=10, confirmed_index=11, price=105.0, ts=660_000, cvd=cvd)
        is None
    )
    assert tracker.divergences == []


def test_delta_divergence_min_strength_gates_weak_gaps():
    # Mixed deltas: cvd ends well below its earlier peak, so the bearish gap is
    # ~0.94 of the leg - real, but below a 0.99 threshold.
    count = 12
    high = np.full(count, 10.0)
    low = np.zeros(count)
    close = np.concatenate([np.full(3, 10.0), np.full(7, 0.0), np.full(2, 10.0)])
    volume = np.linspace(10.0, 20.0, count)
    cvd = cumulative_delta(bar_delta(high, low, close, volume))
    tracker = DeltaDivergenceTracker(min_strength=0.99)
    tracker.add_swing(kind="high", pivot_index=2, confirmed_index=3, price=100.0, ts=180_000, cvd=cvd)
    assert (
        tracker.add_swing(kind="high", pivot_index=10, confirmed_index=11, price=105.0, ts=660_000, cvd=cvd)
        is None
    )
    assert tracker.divergences == []
    # The same geometry passes a looser threshold.
    loose = DeltaDivergenceTracker(min_strength=0.05)
    loose.add_swing(kind="high", pivot_index=2, confirmed_index=3, price=100.0, ts=180_000, cvd=cvd)
    divergence = loose.add_swing(
        kind="high", pivot_index=10, confirmed_index=11, price=105.0, ts=660_000, cvd=cvd
    )
    assert divergence is not None
    assert divergence.side == "bearish"


def test_delta_divergence_bearish_mirror():
    count = 12
    high = np.full(count, 10.0)
    low = np.zeros(count)
    close = np.full(count, 1.0)  # closes near the low: negative delta
    volume = np.linspace(10.0, 20.0, count)
    cvd = cumulative_delta(bar_delta(high, low, close, volume))
    tracker = DeltaDivergenceTracker()
    tracker.add_swing(kind="high", pivot_index=2, confirmed_index=3, price=100.0, ts=180_000, cvd=cvd)
    divergence = tracker.add_swing(
        kind="high", pivot_index=10, confirmed_index=11, price=105.0, ts=660_000, cvd=cvd
    )
    assert divergence is not None
    assert divergence.side == "bearish"
    assert divergence.strength > 0


def test_delta_divergence_requires_strictly_later_pivot():
    data = _cvd_frame()
    cvd = cumulative_delta(bar_delta(data["high"], data["low"], data["close"], data["volume"]))
    tracker = DeltaDivergenceTracker()
    tracker.add_swing(kind="low", pivot_index=4, confirmed_index=5, price=100.0, ts=300_000, cvd=cvd)
    assert (
        tracker.add_swing(kind="low", pivot_index=4, confirmed_index=5, price=90.0, ts=300_000, cvd=cvd)
        is None
    )
    assert tracker.divergences == []


# -------------------------------------------------------------------- engine
def test_engine_vp_strategy_emits_only_vp_signals(candles):
    engine = SMCEngine(StrategyConfig(enabled_strategies=["vp"]))
    result = engine.run(candles)
    assert result.signals
    assert {signal.strategy for signal in result.signals} == {"vp"}
    for signal in result.signals:
        assert signal.strategy == "vp"
        assert isinstance(signal, Signal)
        meta = signal.to_dict()
        assert meta["entry_type"] == "market"


def test_engine_vp_disabled_by_default(candles):
    result = SMCEngine().run(candles)
    assert {signal.strategy for signal in result.signals}.isdisjoint({"vp"})


def test_engine_vp_outputs_attached_to_analysis(candles):
    result = SMCEngine().run(candles)
    assert len(result.delta_series) == len(candles)
    assert len(result.cumulative_delta) == len(candles)
    assert result.volume_profile is not None
    assert result.volume_profile.index == len(candles) - 1
    assert len(result.volume_profile_series) == len(candles) - 4  # min_bars = 5
    assert result.volume_profile_series[-1].ts == result.volume_profile.ts
    assert result.volume_profile.val <= result.volume_profile.poc <= result.volume_profile.vah


def test_engine_vp_stats_include_profile_and_delta(candles):
    result = SMCEngine().run(candles)
    stats = result.stats
    assert stats["poc"] > 0
    assert stats["val"] <= stats["poc"] <= stats["vah"]
    assert stats["value_position"] in {"above", "below", "inside"}
    assert stats["delta_last"] == pytest.approx(float(result.delta_series[-1]), rel=1e-9)
    assert stats["delta_cumulative"] == pytest.approx(float(result.cumulative_delta[-1]), rel=1e-9)


def test_engine_vp_divergences_are_recorded(candles):
    result = SMCEngine().run(candles)
    assert result.delta_divergences  # seeded fixture produced divergences
    for divergence in result.delta_divergences:
        assert 0 < divergence.pivot_index < divergence.index < len(candles)
        assert divergence.side in {"bullish", "bearish"}
        assert 0 < divergence.strength <= 1.0


def test_engine_vp_causal_under_prefix_truncation(candles):
    prefix = candles.iloc[:350].reset_index(drop=True)
    full = SMCEngine(StrategyConfig(enabled_strategies=["vp"])).run(candles)
    partial = SMCEngine(StrategyConfig(enabled_strategies=["vp"])).run(prefix)
    assert [s.to_dict() for s in partial.signals] == [
        s.to_dict() for s in full.signals if s.index < len(prefix)
    ]

    def divergence_key(div):
        return (div.index, div.ts, div.side, div.price, div.pivot_index, div.strength)

    assert [divergence_key(div) for div in partial.delta_divergences] == [
        divergence_key(div) for div in full.delta_divergences if div.index < len(prefix)
    ]
    full_series = [(p.index, p.poc, p.vah, p.val) for p in full.volume_profile_series if p.index < len(prefix)]
    partial_series = [(p.index, p.poc, p.vah, p.val) for p in partial.volume_profile_series]
    assert partial_series == full_series
    assert np.allclose(partial.delta_series, full.delta_series[: len(prefix)])
    assert np.allclose(partial.cumulative_delta, full.cumulative_delta[: len(prefix)])


def test_engine_vp_empty_and_short_candles():
    from axiom_perp.data.models import empty_candles
    from axiom_perp.data.synthetic import generate_synthetic_candles

    empty = SMCEngine(StrategyConfig(enabled_strategies=["vp"])).run(empty_candles())
    assert empty.signals == []
    assert empty.volume_profile is None
    assert empty.volume_profile_series == []
    assert empty.delta_divergences == []
    assert len(empty.delta_series) == 0
    assert empty.stats["poc"] == 0.0
    assert empty.stats["value_position"] == "unknown"

    tiny = SMCEngine(StrategyConfig(enabled_strategies=["vp"])).run(
        generate_synthetic_candles("BTC/USDT:USDT", "15m", limit=12, seed=3)
    )
    assert isinstance(tiny.signals, list)  # runs without crashing on 12 bars


def test_engine_vp_respects_vp_parameters(candles):
    tight = SMCEngine(
        StrategyConfig(enabled_strategies=["vp"], vp_lookback=32, vp_bins=8)
    ).run(candles)
    assert tight.volume_profile is not None
    assert tight.volume_profile.lookback == 32
    assert tight.volume_profile.bins == 8
    assert len(tight.volume_profile.rows) == 8


# ---------------------------------------------------------------- serializers
def test_dashboard_payload_contains_vp_and_delta_overlays(candles):
    analysis = SMCEngine().run(candles)
    payload = dashboard_payload(
        analysis, source="synthetic", symbol="BTC/USDT:USDT", timeframe="15m", generated_at="2026-01-01T00:00:00+00:00"
    )
    overlays = payload["overlays"]
    vp = overlays["volume_profile"]
    delta = overlays["delta"]
    assert vp["available"] is True
    assert vp["poc"] > 0
    assert vp["val"] <= vp["poc"] <= vp["vah"]
    assert len(vp["rows"]) == 32
    assert len(vp["series"]) == len(candles) - 4
    assert vp["position"] in {"above", "below", "inside"}
    assert delta["available"] is True
    assert len(delta["series"]) == len(candles)
    assert delta["latest_divergence"] is not None
    for point in vp["series"][:1]:
        assert set(point) == {"time", "poc", "vah", "val"}
    for divergence in delta["divergences"][:1]:
        assert set(divergence) == {
            "time",
            "side",
            "price",
            "prev_price",
            "pivot_time",
            "pivot_index",
            "strength",
        }
    assert payload["stats"]["value_position"] in {"above", "below", "inside"}
    assert payload["stats"]["delta_last"] != 0.0


def test_dashboard_payload_vp_unavailable_shape():
    from axiom_perp.data.synthetic import generate_synthetic_candles

    # 3 bars < min_bars (5): the profile must be unavailable, not crash.
    short = generate_synthetic_candles("BTC/USDT:USDT", "15m", limit=120, seed=3).head(3).reset_index(drop=True)
    payload = dashboard_payload(
        SMCEngine().run(short),
        source="synthetic",
        symbol="BTC/USDT:USDT",
        timeframe="15m",
        generated_at="2026-01-01T00:00:00+00:00",
    )
    vp = payload["overlays"]["volume_profile"]
    delta = payload["overlays"]["delta"]
    assert vp == {
        "available": False,
        "poc": 0.0,
        "vah": 0.0,
        "val": 0.0,
        "position": "unknown",
        "rows": [],
        "series": [],
    }
    assert delta["available"] is True  # delta itself works from bar 1
    assert len(delta["series"]) == 3  # one point per bar, even without a profile
    assert delta["divergences"] == []
    assert delta["latest_divergence"] is None


def test_dashboard_payload_empty_candles_returns_watch_verdict():
    """Regression: an empty frame used to raise IndexError in _direction_summary."""
    import json

    from axiom_perp.data.models import empty_candles

    payload = dashboard_payload(
        SMCEngine().run(empty_candles()),
        source="synthetic",
        symbol="BTC/USDT:USDT",
        timeframe="15m",
        generated_at="2026-01-01T00:00:00+00:00",
    )
    direction = payload["direction"]
    assert direction["action"] == "watch"
    assert direction["label"] == "观望"
    assert direction["confidence"] == 0.0
    assert direction["signal_id"] is None
    assert direction["reasons"]
    assert payload["candles"] == []
    json.dumps(payload, ensure_ascii=False)


def test_dashboard_payload_short_frames_do_not_crash(candles):
    import json

    for bars in (1, 2, 3):
        frame = candles.head(bars).reset_index(drop=True)
        payload = dashboard_payload(
            SMCEngine().run(frame),
            source="synthetic",
            symbol="BTC/USDT:USDT",
            timeframe="15m",
            generated_at="2026-01-01T00:00:00+00:00",
        )
        assert payload["direction"]["action"] in {"watch", "long", "short"}
        json.dumps(payload, ensure_ascii=False)


# ------------------------------------------------------ live forming candle
def test_merge_forming_bar_appends_newer_bar_and_replaces_same_timestamp():
    records = [[1000, 1.0, 2.0, 0.5, 1.5, 10.0], [2000, 1.5, 2.5, 1.0, 2.0, 12.0]]
    # Newer forming bar -> appended as the live last candle.
    merged = merge_forming_bar(records, [3000, 2.0, 2.4, 1.8, 2.3, 5.0])
    assert len(merged) == 3
    assert merged[-1] == [3000, 2.0, 2.4, 1.8, 2.3, 5.0]
    assert merged[:2] == records
    # Same timestamp as the last closed bar -> replaced (exchange sealed the bar).
    sealed = merge_forming_bar(records, [2000, 1.5, 2.6, 1.0, 2.55, 13.0])
    assert len(sealed) == 2
    assert sealed[-1] == [2000, 1.5, 2.6, 1.0, 2.55, 13.0]
    assert sealed[0] == records[0]
    # Missing / older / malformed forming bars leave the records untouched.
    assert merge_forming_bar(records, None) == records
    assert merge_forming_bar(records, []) == records
    assert merge_forming_bar(records, [1500, 1.0, 2.0, 0.5, 1.5, 1.0]) == records
    assert merge_forming_bar(records, [3000, 1.0, "x", 0.5, 1.5, 1.0]) == records
    assert merge_forming_bar([], [3000, 2.0, 2.4, 1.8, 2.3, 5.0]) == []


def test_dashboard_payload_chart_candles_include_live_forming_bar(candles):
    analysis = SMCEngine().run(candles)
    last_ts = int(candles["ts"].iloc[-1])
    new_ts = last_ts + 15 * 60 * 1000
    forming = [new_ts, 10.0, 11.0, 9.5, 10.5, 3.0]
    payload = dashboard_payload(
        analysis,
        source="okx",
        symbol="BTC/USDT:USDT",
        timeframe="15m",
        generated_at="2026-01-01T00:00:00+00:00",
        forming_bar=forming,
    )
    assert len(payload["candles"]) == len(candles) + 1
    assert payload["candles"][-1] == forming
    assert payload["live_candle"] == forming
    assert payload["stats"]["forming_bar"] == forming
    # Overlays stay computed from the closed analysis frame (not the live bar).
    assert len(payload["overlays"]["delta"]["series"]) == len(candles)
    assert len(payload["overlays"]["volume_profile"]["series"]) == len(candles) - 4

    # A forming bar sealed on the last closed timestamp replaces that record.
    sealed = [last_ts, 1.0, 2.0, 0.5, 1.75, 4.0]
    payload = dashboard_payload(
        analysis,
        source="okx",
        symbol="BTC/USDT:USDT",
        timeframe="15m",
        generated_at="2026-01-01T00:00:00+00:00",
        forming_bar=sealed,
    )
    assert len(payload["candles"]) == len(candles)
    assert payload["candles"][-1] == sealed


# ------------------------------------------------- config / backtest / gate
def test_vp_config_defaults_and_validation():
    config = StrategyConfig()
    assert config.vp_lookback == 96
    assert config.vp_bins == 32
    assert config.vp_value_area_pct == 0.70
    # The calculator's clamp must honour every value the config accepts.
    assert VolumeProfileCalculator(value_area_pct=0.20).value_area_pct == 0.20
    assert config.vp_divergence_min_strength == 0.05
    assert config.vp_structure_lookback == 6
    assert "vp" not in config.enabled_strategies

    with pytest.raises(Exception):
        StrategyConfig(vp_lookback=3)
    with pytest.raises(Exception):
        StrategyConfig(vp_bins=2)
    with pytest.raises(Exception):
        StrategyConfig(vp_value_area_pct=0.1)
    with pytest.raises(Exception):
        StrategyConfig(vp_value_area_pct=1.5)
    with pytest.raises(Exception):
        StrategyConfig(vp_divergence_min_strength=-0.1)
    with pytest.raises(Exception):
        StrategyConfig(vp_structure_lookback=-1)


def test_backtest_request_maps_vp_parameters():
    request = BacktestRequest(
        limit=300,
        vp_lookback=48,
        vp_bins=16,
        vp_value_area_pct=0.6,
        vp_divergence_min_strength=0.1,
        vp_structure_lookback=4,
        enabled_strategies=["vp"],
    )
    config = request.to_strategy_config()
    assert config.vp_lookback == 48
    assert config.vp_bins == 16
    assert config.vp_value_area_pct == 0.6
    assert config.vp_divergence_min_strength == 0.1
    assert config.vp_structure_lookback == 4
    assert config.enabled_strategies == ["vp"]


def test_backtest_engine_runs_vp_only(candles_720):
    settings_engine = BacktestEngine()
    request = BacktestRequest(limit=400, enabled_strategies=["vp"])
    result = settings_engine.run(candles_720, request)
    assert result.signals_generated > 0
    assert all(trade["strategy"] == "vp" for trade in result.trades)


def test_vp_significance_report_runs_and_keeps_structure(candles):
    frame = candles.iloc[:240].reset_index(drop=True)
    request = BacktestRequest(limit=240, enabled_strategies=["vp"])
    engine = BacktestEngine()
    result = engine.run(frame, request)
    observed = {
        "avg_r": float(result.metrics.get("avg_r") or 0.0),
        "trades": int(result.metrics.get("trades") or 0),
        "win_rate_pct": float(result.metrics.get("win_rate_pct") or 0.0),
        "total_return_pct": float(result.metrics.get("total_return_pct") or 0.0),
        "sharpe": float(result.metrics.get("sharpe") or 0.0),
        "profit_factor": float(result.metrics.get("profit_factor") or 0.0),
    }
    report = significance_report(frame, request, observed, trials=5, seed=7)
    assert set(report) == {"result", "null", "baseline"}
    assert report["null"]["trials"] == 5
    assert report["result"]["metric"] == "avg_r"
    assert isinstance(report["result"]["passed"], bool)
    assert isinstance(report["baseline"], str) and report["baseline"]
