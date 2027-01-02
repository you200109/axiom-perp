"""Equivalence and golden tests for the fast analysis / backtest paths.

The slow reference is the scalar ``VolumeProfileCalculator.snapshot`` loop and
the golden digests were captured from the pre-optimisation implementation on a
deterministic synthetic fixture.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import struct

import numpy as np
import pytest

from axiom_perp.analysis.engine import SMCEngine
from axiom_perp.analysis.volume_profile import VolumeProfileCalculator
from axiom_perp.backtest.engine import BacktestEngine
from axiom_perp.config import load_settings
from axiom_perp.data.synthetic import generate_synthetic_candles

GOLDEN = json.loads(r"""{"digests": {"current": "608a251d1dba409d29aa76eb48f86814efc910573818063a794213d03d3b1578", "four_vp": "a96ea44a28990a74af477b4ff5edf3f461d42f48501f6470ab34f4e5ecb7f79a"}, "signals": {"current": [[110, 1798794900000, "long", "ote", 52438.67613219479, 52370.492079546806, 52609.136263814755, 72.0, 2.4999999999999467, ["价格进入 OTE 回调区 52469.20-52527.64", "0.618-0.79 斐波那契最优入场带", "成交量放大", "均线方向一致（多头）", "市场结构偏多（高点低点上移）", "位于交易区间折价区，利于低吸"], {"zone_low": 52469.19765191357, "zone_high": 52527.63829301137}], [161, 1798840800000, "long", "ote", 52137.39883647228, 52041.63335289297, 52376.81254542057, 72.0, 2.500000000000038, ["价格进入 OTE 回调区 52150.13-52212.82", "0.618-0.79 斐波那契最优入场带", "成交量放大", "均线方向一致（多头）", "市场结构偏多（高点低点上移）", "位于交易区间折价区，利于低吸"], {"zone_low": 52150.134338498865, "zone_high": 52212.82272710945}], [172, 1798850700000, "long", "ote", 52154.25951896652, 52044.16052959786, 52429.50699238818, 72.0, 2.5, ["价格进入 OTE 回调区 52140.14-52194.15", "0.618-0.79 斐波那契最优入场带", "成交量放大", "均线方向一致（多头）", "市场结构偏多（高点低点上移）", "位于交易区间折价区，利于低吸"], {"zone_low": 52140.13720744123, "zone_high": 52194.14629954941}]], "four_vp": [[110, 1798794900000, "long", "ote", 52438.67613219479, 52370.492079546806, 52609.136263814755, 72.0, 2.4999999999999467, ["价格进入 OTE 回调区 52469.20-52527.64", "0.618-0.79 斐波那契最优入场带", "成交量放大", "均线方向一致（多头）", "市场结构偏多（高点低点上移）", "位于交易区间折价区，利于低吸"], {"zone_low": 52469.19765191357, "zone_high": 52527.63829301137}], [141, 1798822800000, "long", "vp", 51904.81704290183, 51375.90307894767, 53227.10195278723, 74.0, 2.4999999999999933, ["收盘重新站上成交量分布 POC 51466.11（前收 51415.36）", "当根 K 线 Delta 为正，买方夺回控制权", "均线趋势偏多，POC 上方价值区（POC-VAH）内回补", "放量确认"], {"poc": 51466.10754992, "vah": 52737.61687556, "val": 50800.07885554, "setup": "poc_reclaim"}], [161, 1798840800000, "long", "ote", 52137.39883647228, 52041.63335289297, 52376.81254542057, 72.0, 2.500000000000038, ["价格进入 OTE 回调区 52150.13-52212.82", "0.618-0.79 斐波那契最优入场带", "成交量放大", "均线方向一致（多头）", "市场结构偏多（高点低点上移）", "位于交易区间折价区，利于低吸"], {"zone_low": 52150.134338498865, "zone_high": 52212.82272710945}], [172, 1798850700000, "long", "ote", 52154.25951896652, 52044.16052959786, 52429.50699238818, 72.0, 2.5, ["价格进入 OTE 回调区 52140.14-52194.15", "0.618-0.79 斐波那契最优入场带", "成交量放大", "均线方向一致（多头）", "市场结构偏多（高点低点上移）", "位于交易区间折价区，利于低吸"], {"zone_low": 52140.13720744123, "zone_high": 52194.14629954941}], [183, 1798860600000, "long", "vp", 52233.42848206668, 51912.921110698764, 53034.69691048647, 74.0, 2.5, ["收盘重新站上成交量分布 POC 52217.79（前收 52090.85）", "当根 K 线 Delta 为正，买方夺回控制权", "均线趋势偏多，POC 上方价值区（POC-VAH）内回补", "放量确认"], {"poc": 52217.79091708, "vah": 52688.10964142, "val": 51846.48666102, "setup": "poc_reclaim"}]]}, "counts": [3, 22, 8, 43, 8, 24, 15, 1], "vp_last": [52212.971141696544, 52494.085730726954, 51585.869366167164, 178198.79747967704], "series_last": [219, 1798893000000, 52212.971141696544, 52494.085730726954, 51585.869366167164, 178198.79747967704], "backtest_digest": "50fb2332d1fb9600dc4fe5a6eabb1241150a2e052c59b6f320254f3f2c73e670", "backtest_trades": [["long", "ote", 1798795800000, 1798796700000, 52447.025749425826, 52358.07299104873, -7.1807, "stop", "sig-110-ote", 72.0], ["long", "ote", 1798841700000, 1798842600000, 52089.39896092433, 52088.35717294511, -2.2736, "stop", "sig-161-ote", 72.0], ["long", "ote", 1798851600000, 1798851600000, 52238.788791921776, 52043.11964638727, -5.51, "stop", "sig-172-ote", 72.0]], "backtest_signals_generated": 3, "backtest_final_equity": {"time": 1798893000000, "equity": 985.0357, "balance": 985.0357, "drawdown": 1.5537, "benchmark": 1082.4889}}""")


def _bits(value: float) -> bytes:
    return struct.pack("<d", float(value))


def _same_profile(a, b) -> bool:
    if (a is None) != (b is None):
        return False
    if a is None:
        return True
    if (a.index, a.ts, a.start_ts, a.lookback, a.bins) != (
        b.index, b.ts, b.start_ts, b.lookback, b.bins
    ):
        return False
    for field in (
        "poc", "vah", "val", "total_volume", "value_area_volume",
        "value_area_share", "low", "high",
    ):
        if _bits(getattr(a, field)) != _bits(getattr(b, field)):
            return False
    return True


def _feed(h, obj) -> None:
    if obj is None:
        h.update(b"N;")
        return
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        h.update(type(obj).__name__.encode() + b"{")
        for f in dataclasses.fields(obj):
            h.update(f.name.encode() + b"=")
            _feed(h, getattr(obj, f.name))
        h.update(b"}")
        return
    if isinstance(obj, dict):
        h.update(b"D%d;" % len(obj))
        for k, v in obj.items():
            _feed(h, k)
            _feed(h, v)
        return
    if isinstance(obj, (list, tuple)):
        h.update(b"L%d;" % len(obj))
        for v in obj:
            _feed(h, v)
        return
    if isinstance(obj, np.ndarray):
        h.update(("A" + str(obj.dtype) + str(obj.shape) + ";").encode())
        h.update(obj.tobytes())
        return
    if isinstance(obj, bool):
        h.update(b"T;" if obj else b"F;")
        return
    if isinstance(obj, int):
        h.update(b"I" + str(obj).encode() + b";")
        return
    if isinstance(obj, float):
        h.update(b"d" + struct.pack(">d", obj))
        return
    if isinstance(obj, str):
        encoded = obj.encode("utf-8")
        h.update(b"S" + str(len(encoded)).encode() + b";" + encoded)
        return
    raise TypeError(type(obj))


def _analysis_digest(a) -> str:
    h = hashlib.sha256()
    for name in (
        "signals", "swings", "structure", "fvgs", "order_blocks", "liquidity",
        "sweeps", "stats", "premium_discount", "volume_profile",
        "volume_profile_series", "delta_series", "cumulative_delta",
        "delta_divergences", "notes", "ote_bullish", "ote_bearish",
        "atr_series", "ema_fast", "ema_slow",
    ):
        h.update(name.encode() + b":")
        _feed(h, getattr(a, name))
    return h.hexdigest()


def _backtest_digest(r) -> str:
    h = hashlib.sha256()
    for name in (
        "metrics", "trades", "equity_curve", "drawdown_curve",
        "signals_generated", "warnings",
    ):
        h.update(name.encode() + b":")
        _feed(h, getattr(r, name))
    return h.hexdigest()


@pytest.fixture(scope="module")
def synthetic_frame():
    frame = generate_synthetic_candles("BTC/USDT:USDT", "15m", limit=220, seed=17)
    # The generator anchors its last bar to the wall clock; pin the timestamps
    # to the golden capture (last bar ts = GOLDEN["series_last"][1]) so the
    # golden digest does not change whenever a 15-minute bucket rolls over.
    shift = int(GOLDEN["series_last"][1]) - int(frame["ts"].iloc[-1])
    if shift:
        frame = frame.copy()
        frame["ts"] = frame["ts"] + shift
    return frame


@pytest.fixture(scope="module")
def synthetic_params(synthetic_frame):
    frame = synthetic_frame
    return (
        frame["ts"].to_numpy(dtype="int64"),
        frame["high"].to_numpy(dtype="float64"),
        frame["low"].to_numpy(dtype="float64"),
        frame["close"].to_numpy(dtype="float64"),
        frame["volume"].to_numpy(dtype="float64"),
    )


def test_volume_profile_series_matches_scalar_snapshot_bitwise(synthetic_params):
    ts, high, low, close, volume = synthetic_params
    calc = VolumeProfileCalculator(lookback=40, bins=16, value_area_pct=0.70, min_bars=5)
    reference = [
        calc.snapshot(i, ts, high, low, close, volume, with_rows=False)
        for i in range(len(close))
    ]
    fast = calc.series(ts, high, low, close, volume, chunk=13)
    assert len(fast) == len(reference)
    for left, right in zip(reference, fast):
        assert _same_profile(left, right)


def test_volume_profile_series_fallback_matches_scalar_with_bad_bars():
    frame = generate_synthetic_candles("BTC/USDT:USDT", "15m", limit=160, seed=5)
    data = {key: frame[key].to_numpy(dtype="float64") for key in ("high", "low", "close", "volume")}
    data["volume"] = data["volume"].copy()
    data["volume"][40] = 0.0
    data["high"][90] = data["low"][90] = data["close"][90]  # zero-range bar
    data["close"] = data["close"].copy()
    data["close"][120] = np.nan
    ts = frame["ts"].to_numpy(dtype="int64")
    calc = VolumeProfileCalculator(lookback=32, bins=8, value_area_pct=0.70, min_bars=5)
    reference = [
        calc.snapshot(i, ts, data["high"], data["low"], data["close"], data["volume"], with_rows=False)
        for i in range(len(ts))
    ]
    fast = calc.series(ts, data["high"], data["low"], data["close"], data["volume"], chunk=7)
    for left, right in zip(reference, fast):
        assert _same_profile(left, right)


def test_engine_profile_series_equals_scalar_snapshots(synthetic_frame, synthetic_params):
    ts, high, low, close, volume = synthetic_params
    settings = load_settings()
    result = SMCEngine(settings.strategy).run(synthetic_frame, "BTC/USDT:USDT", "15m")
    calc = VolumeProfileCalculator(
        lookback=settings.strategy.vp_lookback,
        bins=settings.strategy.vp_bins,
        value_area_pct=settings.strategy.vp_value_area_pct,
    )
    expected = []
    for i in range(len(close)):
        profile = calc.snapshot(i, ts, high, low, close, volume, with_rows=False)
        if profile is not None:
            expected.append(
                (i, profile.ts, _bits(profile.poc), _bits(profile.vah),
                 _bits(profile.val), _bits(profile.total_volume))
            )
    got = [
        (point.index, point.ts, _bits(point.poc), _bits(point.vah),
         _bits(point.val), _bits(point.total_volume))
        for point in result.volume_profile_series
    ]
    assert got == expected


def test_engine_and_backtest_match_pre_optimisation_golden(synthetic_frame):
    settings = load_settings()
    for label, strategies in (
        ("current", list(settings.strategy.enabled_strategies)),
        ("four_vp", ["pb", "ifvg", "smc", "ote", "vp"]),
    ):
        config = settings.strategy.model_copy(deep=True, update={"enabled_strategies": strategies})
        analysis = SMCEngine(config).run(synthetic_frame, "BTC/USDT:USDT", "15m")
        assert _analysis_digest(analysis) == GOLDEN["digests"][label]
        compact = [
            [
                signal.index, signal.ts, signal.side, signal.strategy, signal.entry,
                signal.stop, signal.take_profit, signal.confidence, signal.rr,
                list(signal.reasons), dict(signal.meta),
            ]
            for signal in analysis.signals
        ]
        assert compact == GOLDEN["signals"][label]
        if label == "current":
            assert [
                len(analysis.signals), len(analysis.swings), len(analysis.structure),
                len(analysis.fvgs), len(analysis.order_blocks), len(analysis.liquidity),
                len(analysis.sweeps), len(analysis.delta_divergences),
            ] == GOLDEN["counts"]
            profile = analysis.volume_profile
            assert [_bits(profile.poc), _bits(profile.vah), _bits(profile.val), _bits(profile.total_volume)] == [
                _bits(value) for value in GOLDEN["vp_last"]
            ]
            point = analysis.volume_profile_series[-1]
            assert [point.index, point.ts] == GOLDEN["series_last"][:2]
            assert [_bits(point.poc), _bits(point.vah), _bits(point.val), _bits(point.total_volume)] == [
                _bits(value) for value in GOLDEN["series_last"][2:]
            ]

    engine = BacktestEngine(settings)
    request = engine.build_request(
        {"symbol": "BTC/USDT:USDT", "timeframe": "15m", "limit": len(synthetic_frame)}
    )
    backtest = engine.run(synthetic_frame, request)
    assert _backtest_digest(backtest) == GOLDEN["backtest_digest"]
    assert backtest.signals_generated == GOLDEN["backtest_signals_generated"]
    assert backtest.equity_curve[-1] == GOLDEN["backtest_final_equity"]
    compact_trades = [
        [
            trade["side"], trade["strategy"], trade["entry_time"], trade["exit_time"],
            trade["entry"], trade["exit"], trade["pnl"], trade["exit_reason"],
            trade["signal_id"], trade["confidence"],
        ]
        for trade in backtest.trades
    ]
    assert compact_trades == GOLDEN["backtest_trades"]
