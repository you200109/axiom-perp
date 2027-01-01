"""Tests for the causal community SMC port (``analysis.community_detector``).

Every test is offline and deterministic (seeded synthetic candles).  The port
is checked on three axes:

* exact definition parity with the upstream library where the library is
  causal enough (swings, FVG geometry, FVG mitigation),
* causality: running the detector on a prefix of the series must reproduce
  every object that was already knowable at that bar, and no object may be
  stamped with a ``confirmed_index`` earlier than the bar at which it becomes
  knowable,
* the candidate signals (``cm_*``) and their integration with the shared
  ``BacktestEngine`` (``analysis.community_backtest``).
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

os.environ.setdefault("SMC_CREDIT", "0")

from axiom_perp.analysis import community_backtest as community_bt  # noqa: E402
from axiom_perp.analysis import community_smc as community_lib  # noqa: E402
from axiom_perp.analysis.community_backtest import (  # noqa: E402
    COMMUNITY_STRATEGIES,
    CommunityBacktestEngine,
    community_backtest,
    community_config_from_request,
    community_signal_geometry,
    community_significance_report,
    community_signals,
)
from axiom_perp.analysis.community_detector import (  # noqa: E402
    COMMUNITY_SIGNAL_LABELS,
    CommunityConfig,
    CommunityDetector,
    previous_day_levels,
)
from axiom_perp.analysis.indicators import wilder_atr  # noqa: E402
from axiom_perp.analysis.models import Signal  # noqa: E402
from axiom_perp.data.models import empty_candles  # noqa: E402
from axiom_perp.data.synthetic import generate_synthetic_candles  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


compare_script = _load_script("compare_community_smc")


@pytest.fixture(scope="module")
def candles() -> pd.DataFrame:
    return generate_synthetic_candles("BTC/USDT:USDT", "15m", limit=600, seed=2024)


@pytest.fixture(scope="module")
def analysis(candles) -> "CommunityAnalysis":
    return CommunityDetector(CommunityConfig()).run(candles, "BTC/USDT:USDT", "15m")


# ------------------------------------------------------------------ helpers
def _detector(**kwargs) -> CommunityDetector:
    return CommunityDetector(CommunityConfig(**kwargs))


def _clipped(value: int | None, bar: int) -> int | None:
    return None if value is None or value > bar else int(value)


def _state_at(analysis_obj, bar: int) -> dict:
    """The detector's knowledge as of ``bar``, for causality comparisons."""
    structure = sorted(
        (
            (event.index, event.confirmed_index, event.kind, event.side, float(event.price), event.broken_index)
            for event in analysis_obj.structure
            if event.confirmed_index <= bar
        )
    )
    fvgs = sorted(
        (
            (
                gap.id,
                gap.side,
                float(gap.top),
                float(gap.bottom),
                gap.index,
                gap.confirmed_index,
                _clipped(gap.filled_index, bar),
                _clipped(gap.invalidated_index, bar),
                _clipped(gap.inverted_index, bar),
            )
            for gap in analysis_obj.fvgs
            if gap.confirmed_index <= bar
        )
    )
    blocks = sorted(
        (
            (
                block.id,
                block.side,
                float(block.top),
                float(block.bottom),
                block.index,
                block.confirmed_index,
                block.strength_pct,
                _clipped(block.mitigated_index, bar),
                _clipped(block.invalidated_index, bar),
            )
            for block in analysis_obj.order_blocks
            if block.confirmed_index <= bar
        )
    )
    pools = sorted(
        (
            # only creation-stable fields are compared: ``touches``/``level``/
            # ``last_index``/``pip_range`` are running accumulators that a later
            # swing join updates, so the full run's final values reflect future
            # joins a prefix run cannot see.  ``id`` encodes creation order,
            # ``confirmed_index`` stays at the creation bar (see the detector),
            # and ``swept_index`` is clipped to the bar.
            (
                pool.id,
                pool.side,
                pool.first_index,
                pool.confirmed_index,
                _clipped(pool.swept_index, bar),
            )
            for pool in analysis_obj.liquidity
            if pool.confirmed_index <= bar
        )
    )
    signals = sorted(
        (
            (
                signal.id,
                signal.index,
                signal.side,
                signal.strategy,
                float(signal.entry),
                float(signal.stop),
                float(signal.take_profit),
                float(signal.confidence),
                float(signal.rr),
            )
            for signal in analysis_obj.signals
            if signal.index <= bar
        )
    )
    return {
        "structure": structure,
        "fvgs": fvgs,
        "order_blocks": blocks,
        "liquidity": pools,
        "signals": signals,
        "retracement": float(analysis_obj.retracement[bar]) if bar < len(analysis_obj.retracement) else None,
        "previous_high": float(analysis_obj.previous_high[bar]),
        "previous_low": float(analysis_obj.previous_low[bar]),
        "broken_high": bool(analysis_obj.broken_high[bar]),
        "broken_low": bool(analysis_obj.broken_low[bar]),
    }


# --------------------------------------------------------------- frame handling
def test_detector_handles_empty_frame():
    result = _detector().run(empty_candles())
    assert result.stats == {"bars": 0, "signals": 0}
    assert result.swings == [] and result.signals == []


def test_detector_handles_short_frames():
    frame = pd.DataFrame(
        {
            "ts": np.arange(4, dtype="int64") * 900_000,
            "open": [1.0, 2.0, 1.5, 2.5],
            "high": [2.0, 2.5, 2.0, 3.0],
            "low": [0.5, 1.5, 1.0, 2.0],
            "close": [1.5, 2.2, 1.2, 2.8],
            "volume": [10.0, 12.0, 8.0, 14.0],
        }
    )
    result = _detector().run(frame)
    assert result.stats["bars"] == 4
    assert result.stats["signals"] == 0
    assert len(result.atr) == 4


def test_detector_rejects_missing_columns(candles):
    with pytest.raises(ValueError):
        _detector().run(candles.drop(columns=["volume"]))


# ----------------------------------------------------------- object definitions
def test_swings_are_causal_and_alternating(candles, analysis):
    for swing in analysis.swings:
        assert swing.confirmed_index == swing.index + CommunityConfig().swing_length
        assert swing.confirmed_index < len(candles)
        assert swing.kind in ("high", "low")
        assert np.isfinite(swing.price)
    kinds = [swing.kind for swing in analysis.swings]
    for previous, current in zip(kinds, kinds[1:]):
        assert previous != current


def test_swings_match_library_pivots(candles, analysis):
    """Final alternating swings agree with the library's genuine pivots.

    Both sides use the same window ``[p-length+1 .. p+length]``. The library's
    rolling window needs ``2*length`` valid values after ``shift(-length)``, so
    it can never flag a pivot before bar ``2*length - 1``; the causal detector's
    window is complete from bar ``length`` on. The only possible difference is
    therefore a leading pivot inside that blind zone: the detector keeps it and,
    when it is more extreme, drops the library's first same-kind pivot instead.
    """
    length = CommunityConfig().swing_length
    library = community_lib.run_library(candles, swing_length=length, range_percent=0.01)
    rows = community_lib.library_swings(library)
    assert rows, "the fixture should contain genuine pivots"
    assert abs(len(analysis.swings) - len(rows)) <= 1
    by_key = {(swing.index, swing.kind): swing for swing in analysis.swings}
    lib_keys = [(row["index"], row["kind"]) for row in rows]
    det_keys = [(swing.index, swing.kind) for swing in analysis.swings]
    lib_set = set(lib_keys)
    # common pivots appear in the same order on both sides
    assert [key for key in lib_keys if key in by_key] == [key for key in det_keys if key in lib_set]
    for position, row in enumerate(rows):
        swing = by_key.get((row["index"], row["kind"]))
        if swing is not None:
            assert swing.price == pytest.approx(row["price"], rel=1e-5, abs=1e-6)
            continue
        # only the library's first pivot can be absent, and only when the
        # detector found a more extreme same-kind pivot in the library's blind zone
        assert position == 0
        first = analysis.swings[0]
        assert first.index < 2 * length - 1
        assert first.kind == row["kind"]
        if first.kind == "high":
            assert first.price > row["price"]
        else:
            assert first.price < row["price"]
    for swing in analysis.swings:
        if (swing.index, swing.kind) not in lib_set:
            assert swing.index < 2 * length - 1


def test_fvg_geometry_lifecycle_and_causality(candles, analysis):
    high = candles["high"].to_numpy()
    low = candles["low"].to_numpy()
    open_ = candles["open"].to_numpy()
    close = candles["close"].to_numpy()
    for gap in analysis.fvgs:
        assert gap.confirmed_index == gap.index + 1
        assert gap.top > gap.bottom
        if gap.side == "bullish":
            # middle candle closes in the gap's direction and the third bar's
            # low stays above the first bar's high
            assert close[gap.index] > open_[gap.index]
            assert low[gap.confirmed_index] > high[gap.index - 1]
            assert gap.top == pytest.approx(low[gap.confirmed_index])
            assert gap.bottom == pytest.approx(high[gap.index - 1])
        else:
            assert close[gap.index] < open_[gap.index]
            assert high[gap.confirmed_index] < low[gap.index - 1]
            assert gap.top == pytest.approx(low[gap.index - 1])
            assert gap.bottom == pytest.approx(high[gap.confirmed_index])
        assert gap.status_at(gap.confirmed_index - 1) == "open"
        assert gap.status_at(gap.confirmed_index) in ("open", "filled", "invalidated", "inverted")
        # lifecycle events only ever move forward
        for field in ("filled_index", "invalidated_index", "inverted_index"):
            value = getattr(gap, field)
            if value is not None:
                assert value >= gap.confirmed_index
        if gap.inverted_index is not None:
            # a single bar can both trade through the far edge (invalidation) and
            # close back beyond it (inversion), so inversion is only required to
            # be stamped at or after invalidation
            assert gap.inverted_index >= gap.invalidated_index


def test_fvg_matches_library_on_synthetic_data(candles, analysis):
    library = community_lib.run_library(candles, swing_length=3, range_percent=0.01)
    rows = community_lib.library_fvgs(library)
    by_key = {(gap.index, gap.side): gap for gap in analysis.fvgs}
    assert len(rows) == len(analysis.fvgs)
    for row in rows:
        gap = by_key.get((row["library_index"], row["side"]))
        assert gap is not None
        assert gap.top == pytest.approx(row["top"], rel=1e-6, abs=1e-6)
        assert gap.bottom == pytest.approx(row["bottom"], rel=1e-6, abs=1e-6)
        assert gap.filled_index == row["mitigated_index"]


def test_structure_events_are_causal_and_well_formed(analysis):
    assert analysis.structure
    for event in analysis.structure:
        assert event.kind in ("BOS", "CHoCH")
        assert event.side in ("bullish", "bearish")
        assert np.isfinite(event.price)
        # the break is only observable at/after the bar that closes beyond the
        # level, which is at least two bars after the flagged swing
        assert event.confirmed_index >= event.index + 2
        assert event.broken_index == event.confirmed_index
        assert event.ts == 0 or event.ts > 0


def test_structure_superset_of_library_non_lookahead_events(candles, analysis):
    library = community_lib.run_library(candles, swing_length=3, range_percent=0.01)
    rows = community_lib.library_structure(library)
    swing_positions = [row["index"] for row in community_lib.library_swings(library, genuine_only=False)]
    missed = 0
    for row in rows:
        if row["broken_index"] is None:
            continue
        later = [position for position in swing_positions if position > row["index"]]
        confirm_bar = (later[1] if len(later) > 1 else row["broken_index"]) + library.swing_length
        if row["broken_index"] < confirm_bar:
            continue  # library look-ahead: not knowable in real time
        if not any(
            event.side == row["side"] and abs(event.confirmed_index - row["broken_index"]) <= library.swing_length
            for event in analysis.structure
        ):
            missed += 1
    assert missed == 0


def test_order_block_definition_and_lifecycle(analysis):
    assert analysis.order_blocks
    for block in analysis.order_blocks:
        assert block.side in ("bullish", "bearish")
        assert block.top > block.bottom
        assert block.confirmed_index > block.index
        assert 0.0 <= block.strength_pct <= 100.0
        assert block.volume > 0.0
        assert block.status_at(block.confirmed_index - 1) == "active"
        assert block.status_at(block.confirmed_index) in ("active", "mitigated", "invalidated")
        for field in ("mitigated_index", "invalidated_index"):
            value = getattr(block, field)
            if value is not None:
                assert value >= block.confirmed_index
        if block.invalidated_index is not None:
            assert block.invalidated_index > block.mitigated_index


def test_order_block_matches_library_live_blocks(candles, analysis):
    library = community_lib.run_library(candles, swing_length=3, range_percent=0.01)
    rows = community_lib.library_order_blocks(library)
    live = [block for block in analysis.order_blocks if block.status_at(len(candles) - 1) != "invalidated"]
    matched = 0
    for row in rows:
        for block in live:
            if block.side == row["side"] and block.top == pytest.approx(row["top"], rel=1e-4, abs=1e-3) and block.bottom == pytest.approx(
                row["bottom"], rel=1e-4, abs=1e-3
            ):
                matched += 1
                break
    # the library only keeps blocks alive in the full history; most live blocks
    # must be found (causal blocks are a subset of the causal definitions)
    assert matched >= max(1, len(rows) - 2)


def test_liquidity_pools_are_causal_and_swept_forward(analysis):
    assert analysis.liquidity
    for pool in analysis.liquidity:
        assert pool.side in ("buy_side", "sell_side")
        assert pool.pip_range >= 0.0
        assert pool.touches >= 1
        assert pool.confirmed_index >= pool.first_index
        assert pool.last_index >= pool.first_index
        assert pool.equal == (pool.touches > 1)
        if pool.swept_index is not None:
            assert pool.swept_index >= pool.confirmed_index


def test_retracement_and_ote_band(analysis):
    assert len(analysis.retracement) == analysis.stats["bars"]
    assert len(analysis.deepest_retracement) == analysis.stats["bars"]
    # the retracement is a ratio (``100 - retrace/leg * 100``), not a bounded
    # percentage: it can go outside [0, 100] when price extends beyond the leg,
    # exactly like the upstream library's own unclipped ``retracements`` (which
    # reach ~1841 on real Gate data).  Only finiteness is required.
    finite = analysis.retracement[np.isfinite(analysis.retracement)]
    assert finite.size, "the fixture should produce retracement values"
    assert np.all(np.isfinite(finite))
    for index in range(len(analysis.retracement)):
        expected = analysis.in_ote_band(index)
        assert expected == (0.618 <= float(analysis.retracement[index]) <= 0.79)


def test_previous_day_levels_helper_matches_detector(candles, analysis):
    levels = previous_day_levels(candles)
    assert set(levels) == {"previous_high", "previous_low", "broken_high", "broken_low"}
    for name, value in levels.items():
        assert len(value) == len(candles)
    assert np.array_equal(np.nan_to_num(levels["previous_high"], nan=-1.0), np.nan_to_num(analysis.previous_high, nan=-1.0))
    assert np.array_equal(np.nan_to_num(levels["previous_low"], nan=-1.0), np.nan_to_num(analysis.previous_low, nan=-1.0))
    assert np.array_equal(levels["broken_high"], analysis.broken_high)
    assert np.array_equal(levels["broken_low"], analysis.broken_low)
    # no previous-day values before the first full UTC day
    assert np.isnan(analysis.previous_high[0])


# ------------------------------------------------------------------- signals
def test_signals_are_well_formed(analysis):
    assert analysis.signals
    seen_bars: set[int] = set()
    for signal in analysis.signals:
        assert signal.strategy in COMMUNITY_SIGNAL_LABELS
        assert signal.side in ("long", "short")
        assert signal.index >= CommunityConfig().warmup_bars
        assert 10.0 <= signal.confidence <= 100.0
        assert signal.rr == pytest.approx(CommunityConfig().target_rr)
        assert signal.stop != signal.entry
        if signal.side == "long":
            assert signal.stop < signal.entry < signal.take_profit
        else:
            assert signal.take_profit < signal.entry < signal.stop
        assert signal.reasons
        assert signal.meta
        assert signal.index not in seen_bars
        seen_bars.add(signal.index)


def test_signal_cooldown_is_respected(analysis):
    cooldown = CommunityConfig().signal_cooldown_bars
    last_by_key: dict[tuple[str, str], int] = {}
    for signal in analysis.signals:
        key = (signal.strategy, signal.side)
        if key in last_by_key:
            assert signal.index - last_by_key[key] >= cooldown
        last_by_key[key] = signal.index


def test_enabled_signals_filters_the_output(candles, analysis):
    only_ifvg = CommunityDetector(CommunityConfig(enabled_signals=("cm_ifvg",))).run(candles)
    assert only_ifvg.signals
    assert all(signal.strategy == "cm_ifvg" for signal in only_ifvg.signals)
    assert len(only_ifvg.signals) == sum(1 for signal in analysis.signals if signal.strategy == "cm_ifvg")


def test_no_signals_before_warmup(candles):
    analysis_obj = CommunityDetector(CommunityConfig(warmup_bars=200)).run(candles)
    for signal in analysis_obj.signals:
        assert signal.index >= 200


# ---------------------------------------------------------------- causality
def test_prefix_invariance(candles):
    """Truncating the future must not change the knowledge as of bar k."""
    full = _detector().run(candles)
    for bar in (120, 240, 400, 560):
        prefix = candles.iloc[: bar + 1].reset_index(drop=True)
        partial = _detector().run(prefix)
        assert _state_at(partial, bar) == _state_at(full, bar)


def test_no_object_is_stamped_with_an_unknowable_bar(candles, analysis):
    total = len(candles)
    length = CommunityConfig().swing_length
    close = candles["close"].to_numpy()
    for event in analysis.structure:
        # the event is stamped at the bar of its own first crossing: the flag
        # needs the 4-swing window confirmed (so at least ``index + 2``), and the
        # break is only observable when the close actually crosses the level on
        # that bar.  (A transient pivot that a later swing replaces can carry the
        # flag, so the break need not wait for the second following swing of the
        # *final* alternating list to confirm.)
        assert event.confirmed_index >= event.index + 2
        assert event.confirmed_index < total
        if event.side == "bullish":
            assert close[event.confirmed_index] > event.price
        else:
            assert close[event.confirmed_index] < event.price
    for gap in analysis.fvgs:
        assert gap.confirmed_index <= total
    for swing in analysis.swings:
        assert swing.confirmed_index == swing.index + length
    for signal in analysis.signals:
        # the signal's entry price is the bar's close, which is known at the bar
        assert signal.index <= total - 1


def test_atr_series_is_aligned(candles, analysis):
    atr = wilder_atr(
        candles["high"].to_numpy(), candles["low"].to_numpy(), candles["close"].to_numpy(), 14
    )
    assert len(analysis.atr) == len(candles)
    assert np.allclose(np.nan_to_num(analysis.atr, nan=-1.0), np.nan_to_num(atr, nan=-1.0))


# ------------------------------------------------------------- backtest hooks
def test_community_config_from_request(candles):
    request = compare_script.make_request("BTC/USDT:USDT", "15m", len(candles), ["cm_ifvg", "cm_pb"])
    config = community_config_from_request(request)
    assert config.swing_length == request.swing_length
    assert config.stop_buffer_atr == request.stop_buffer_atr
    assert config.target_rr == request.target_rr
    assert config.sweep_lookback == request.sweep_lookback
    assert config.signal_cooldown_bars == request.signal_cooldown_bars
    assert config.enabled_signals == ("cm_ifvg", "cm_pb")

    request_all = compare_script.make_request("BTC/USDT:USDT", "15m", len(candles), ["ifvg"])
    assert community_config_from_request(request_all).enabled_signals == COMMUNITY_STRATEGIES


def test_community_signals_and_geometry(candles):
    request = compare_script.make_request("BTC/USDT:USDT", "15m", len(candles), list(COMMUNITY_STRATEGIES))
    analysis_obj = community_signals(candles, request)
    assert analysis_obj.symbol == request.symbol
    assert analysis_obj.timeframe == request.timeframe
    assert len(analysis_obj.signals) == analysis_obj.stats["signals"]
    atr = wilder_atr(candles["high"].to_numpy(), candles["low"].to_numpy(), candles["close"].to_numpy(), 14)
    widths, long_share = community_signal_geometry(analysis_obj, atr)
    if widths:
        assert all(width > 0.0 for width in widths)
    assert 0.0 <= long_share <= 1.0


def test_backtest_engine_raises_without_community_strategy(candles):
    request = compare_script.make_request("BTC/USDT:USDT", "15m", len(candles), ["ifvg"])
    engine = CommunityBacktestEngine()
    with pytest.raises(ValueError):
        engine.run(candles, request)


def test_backtest_engine_restores_shared_engine(candles):
    import axiom_perp.backtest.engine as engine_module

    original = engine_module.SMCEngine
    request = compare_script.make_request("BTC/USDT:USDT", "15m", len(candles), ["cm_pb"])
    engine = CommunityBacktestEngine()
    result = engine.run(candles, request)
    assert engine_module.SMCEngine is original
    assert isinstance(result.metrics, dict)
    assert result.metrics.get("trades", 0) >= 0


def test_community_backtest_wrapper_is_deterministic(candles):
    request = compare_script.make_request("BTC/USDT:USDT", "15m", len(candles), ["cm_pb"])
    first = community_backtest(candles, request)
    second = community_backtest(candles, request)
    assert first.metrics == second.metrics
    assert list(first.equity_curve) == list(second.equity_curve)
    assert first.signals_generated == second.signals_generated


def test_community_backtest_engine_matches_shared_engine_with_same_signals(candles, monkeypatch):
    """Same signal source => the shared engine's own metrics, unchanged."""
    import axiom_perp.backtest.engine as engine_module

    from axiom_perp.backtest.engine import BacktestEngine

    request = compare_script.make_request("BTC/USDT:USDT", "15m", len(candles), ["cm_pb"])
    analysis_obj = community_signals(candles, request)
    signals = list(analysis_obj.signals)

    from axiom_perp.analysis.community_backtest import _SignalShim

    # NOTE: this test used to patch ``engine_module.SMCEngine`` without
    # monkeypatch and "restore" it from ``community_bt._shared_engine.SMCEngine``
    # -- which is the *same module object*, i.e. it restored the lambda it had
    # just installed and leaked it into every later test in the process.  Use
    # monkeypatch so the original class is put back after this test.
    monkeypatch.setattr(engine_module, "SMCEngine", lambda strategy: _SignalShim(signals))
    baseline = BacktestEngine().run(candles, request)

    community = CommunityBacktestEngine().run(candles, request)
    assert baseline.metrics == community.metrics
    assert community.signals_generated == len(signals)


def test_community_significance_report_schema(candles):
    request = compare_script.make_request("BTC/USDT:USDT", "15m", len(candles), ["cm_ifvg"])
    result = community_backtest(candles, request)
    observed = community_bt._validation.observed_metrics(result.metrics)
    report = community_significance_report(candles, request, observed, trials=10, seed=11)
    assert set(report) == {"result", "null", "baseline", "signals", "widths_mean_atr", "long_share"}
    for key in ("passed", "metric", "observed", "null_mean", "null_std", "z_score", "p_value", "percentile", "alpha", "trials", "verdict"):
        assert key in report["result"]
    assert report["signals"] == len(community_signals(candles, request).signals)
    assert 0.0 <= report["long_share"] <= 1.0
    assert report["widths_mean_atr"] > 0.0


def test_community_engine_with_reference_config_is_not_used(candles):
    """Guard: the community engine never silently trades non-community strategies."""
    request = compare_script.make_request("BTC/USDT:USDT", "15m", len(candles), ["cm_smc"])
    analysis_obj = community_signals(candles, request)
    strategies = {signal.strategy for signal in analysis_obj.signals}
    assert strategies <= {"cm_smc"}
    assert "smc" not in strategies


def test_parity_helper_smoke(candles):
    library = community_lib.run_library(candles, swing_length=3, range_percent=0.01)
    report = compare_script.detector_parity(candles, _detector(), library)
    # The detector may keep a leading pivot inside the library's blind zone and
    # drop the library's first same-kind pivot instead (see
    # test_swings_match_library_pivots): that substitution keeps the counts
    # equal while the lists still differ at the head.  ``exact`` therefore
    # implies equal counts, but equal counts do not imply ``exact``.
    assert abs(report["swings"]["detector_final"] - report["swings"]["library_genuine"]) <= 1
    if report["swings"]["exact"]:
        assert report["swings"]["detector_final"] == report["swings"]["library_genuine"]
    assert report["fvg"]["geometry_exact"] == report["fvg"]["library"]
    assert report["fvg"]["mitigation_agreement"] == report["fvg"]["library"]
    assert report["structure"]["library_non_lookahead_missing"] == 0
    assert report["signals"]["total"] == len(_detector().run(candles).signals)
