"""Offline tests for footprint bars (taker-signed trades + OHLCV approximation)."""

from __future__ import annotations

import pandas as pd
import pytest

from axiom_perp.analysis.footprint import (
    DEFAULT_BUCKET_MS,
    DEFAULT_IMBALANCE_RATIO,
    FOOTPRINT_DISCLAIMER,
    footprint_from_candles,
    footprint_from_trades,
)


def _trades() -> list[dict]:
    return [
        {"id": 1, "ts_ms": 1_000, "price": 100.0, "size": 10},   # taker buy
        {"id": 2, "ts_ms": 1_500, "price": 100.0, "size": -2},   # taker sell
        {"id": 3, "ts_ms": 1_900, "price": 101.0, "size": 5},
        {"id": 4, "ts_ms": 2_500, "price": 99.0, "size": -4},
        {"id": 5, "ts_ms": 2_600, "price": 99.0, "size": 1},
    ]


# ------------------------------------------------------------ footprint_from_trades
def test_footprint_from_trades_aggregates_signed_volume():
    result = footprint_from_trades(_trades(), multiplier=1.0, bucket_ms=1_000)
    assert result["available"] is True
    assert result["mode"] == "trades"
    assert result["bucket_ms"] == 1_000
    assert result["trades_used"] == 5
    assert result["trades_skipped"] == 0
    assert result["first_ts"] == 1_000
    assert result["last_ts"] == 2_600
    assert result["buy_volume"] == pytest.approx(16.0)
    assert result["sell_volume"] == pytest.approx(6.0)
    assert result["delta"] == pytest.approx(10.0)
    assert result["disclaimer"] == FOOTPRINT_DISCLAIMER
    assert result["reason"] is None

    first, second = result["bars"]
    assert first["start"] == 1_000
    assert first["open"] == pytest.approx(100.0)
    assert first["high"] == pytest.approx(101.0)
    assert first["low"] == pytest.approx(100.0)
    assert first["close"] == pytest.approx(101.0)
    assert first["buy_volume"] == pytest.approx(15.0)
    assert first["sell_volume"] == pytest.approx(2.0)
    assert first["volume"] == pytest.approx(17.0)
    assert first["delta"] == pytest.approx(13.0)
    assert first["trades"] == 3
    # POC = price level with the most volume (100.0 has 12 > 101.0's 5).
    assert first["poc"] == pytest.approx(100.0)
    assert first["levels"][0]["price"] == pytest.approx(101.0)  # descending
    assert first["levels"][1]["poc"] is True

    assert second["start"] == 2_000
    assert second["delta"] == pytest.approx(-3.0)
    assert second["cumulative_delta"] == pytest.approx(10.0)
    assert first["cumulative_delta"] == pytest.approx(13.0)
    assert second["poc"] == pytest.approx(99.0)


def test_footprint_levels_split_buy_and_sell():
    result = footprint_from_trades(_trades(), bucket_ms=1_000)
    levels = {level["price"]: level for level in result["bars"][0]["levels"]}
    assert levels[100.0]["buy"] == pytest.approx(10.0)
    assert levels[100.0]["sell"] == pytest.approx(2.0)
    assert levels[100.0]["total"] == pytest.approx(12.0)
    assert levels[100.0]["delta"] == pytest.approx(8.0)
    assert levels[101.0]["buy"] == pytest.approx(5.0)
    assert levels[101.0]["sell"] == pytest.approx(0.0)


def test_imbalance_flags_follow_ratio_rule():
    rows = [
        {"ts_ms": 1_000, "price": 100.0, "size": 10},
        {"ts_ms": 1_000, "price": 100.0, "size": -1},   # 10 >= 3*1 -> buy imbalance
        {"ts_ms": 1_000, "price": 101.0, "size": 1},
        {"ts_ms": 1_000, "price": 101.0, "size": -10},  # 10 >= 3*1 -> sell imbalance
        {"ts_ms": 1_000, "price": 102.0, "size": 2},
        {"ts_ms": 1_000, "price": 102.0, "size": -2},   # balanced -> no flag
    ]
    bar = footprint_from_trades(rows, bucket_ms=1_000, imbalance_ratio=3.0)["bars"][0]
    assert bar["buy_imbalances"] == 1
    assert bar["sell_imbalances"] == 1
    assert bar["imbalance_count"] == 2
    flags = {level["price"]: level["imbalance"] for level in bar["levels"]}
    assert flags == {100.0: "buy", 101.0: "sell", 102.0: None}
    # POC: 101.0 (11) vs 100.0 (11) -> first in descending order wins.
    assert bar["poc"] == pytest.approx(101.0)


def test_imbalance_ratio_floor_is_applied():
    rows = [{"ts_ms": 1_000, "price": 100.0, "size": 2}, {"ts_ms": 1_000, "price": 100.0, "size": -1}]
    bar = footprint_from_trades(rows, bucket_ms=1_000, imbalance_ratio=1.0)["bars"][0]
    assert bar["imbalance_count"] == 1  # 2 >= 1.01*1
    ratio = footprint_from_trades(rows, bucket_ms=1_000, imbalance_ratio=5.0)["bars"][0]
    assert ratio["imbalance_count"] == 0


def test_levels_cap_truncates_and_counts_only_returned_levels():
    rows = [
        {"ts_ms": 1_000, "price": 100.0, "size": 10},
        {"ts_ms": 1_000, "price": 100.0, "size": -1},   # buy imbalance at 100
        {"ts_ms": 1_000, "price": 101.0, "size": 1},
        {"ts_ms": 1_000, "price": 101.0, "size": -10},  # sell imbalance at 101
    ]
    full = footprint_from_trades(rows, bucket_ms=1_000)["bars"][0]
    assert full["levels_truncated"] == 0
    assert len(full["levels"]) == 2
    assert full["imbalance_count"] == 2

    capped = footprint_from_trades(rows, bucket_ms=1_000, max_levels=1)["bars"][0]
    assert capped["levels_truncated"] == 1
    assert len(capped["levels"]) == 1
    assert capped["levels"][0]["price"] == pytest.approx(101.0)  # highest price kept
    # Counters cover only the returned level (101 -> sell imbalance).
    assert capped["imbalance_count"] == 1
    assert capped["buy_imbalances"] == 0
    assert capped["sell_imbalances"] == 1


def test_multiplier_converts_contracts_to_base_coin():
    result = footprint_from_trades(_trades(), multiplier=0.01, bucket_ms=1_000)
    assert result["delta"] == pytest.approx(0.1)
    assert result["buy_volume"] == pytest.approx(0.16)
    assert result["bars"][0]["levels"][0]["buy"] == pytest.approx(0.05)
    # A missing/zero multiplier falls back to 1.0.
    assert footprint_from_trades(_trades(), multiplier=0.0)["delta"] == pytest.approx(10.0)


def test_buckets_are_aligned_and_sorted():
    rows = [
        {"ts_ms": 2_999, "price": 10.0, "size": 1},
        {"ts_ms": 1_001, "price": 10.0, "size": 1},
        {"ts_ms": 3_000, "price": 10.0, "size": 1},
        {"ts_ms": 1_999, "price": 10.0, "size": 1},
    ]
    bars = footprint_from_trades(rows, bucket_ms=2_000)["bars"]
    assert [bar["start"] for bar in bars] == [0, 2_000]
    assert [bar["trades"] for bar in bars] == [2, 2]


def test_invalid_trades_are_skipped():
    rows = [
        {"ts_ms": None, "price": 100.0, "size": 1},
        {"ts_ms": 1_000, "price": 0.0, "size": 1},
        {"ts_ms": 1_000, "price": 100.0, "size": 0},
        "not-a-dict",
        {"ts_ms": 1_000, "price": 100.0, "size": "bad"},
        {"ts_ms": 1_000, "price": 100.0, "size": 2},
    ]
    result = footprint_from_trades(rows, bucket_ms=1_000)
    assert result["trades_used"] == 1
    assert result["trades_skipped"] == 5
    assert result["delta"] == pytest.approx(2.0)


def test_empty_trades_are_unavailable_with_reason():
    result = footprint_from_trades([], bucket_ms=1_000)
    assert result["available"] is False
    assert result["bars"] == []
    assert result["reason"]
    assert result["mode"] == "trades"
    assert result["first_ts"] is None and result["last_ts"] is None
    # All-invalid trades behave the same.
    bad = footprint_from_trades([{"ts_ms": None}], bucket_ms=1_000)
    assert bad["available"] is False


def test_max_bars_keeps_the_most_recent_bars():
    rows = [{"ts_ms": index * 1_000, "price": 100.0, "size": 1} for index in range(1, 6)]
    result = footprint_from_trades(rows, bucket_ms=1_000, max_bars=2)
    assert [bar["start"] for bar in result["bars"]] == [4_000, 5_000]
    # Cumulative delta is computed over the returned bars only.
    assert result["bars"][0]["cumulative_delta"] == pytest.approx(1.0)
    assert result["bars"][1]["cumulative_delta"] == pytest.approx(2.0)
    # Totals still cover every trade that was used.
    assert result["trades_used"] == 5
    assert result["delta"] == pytest.approx(5.0)


def test_bucket_ms_is_floored_at_one_second():
    result = footprint_from_trades(_trades(), bucket_ms=1)
    assert result["bucket_ms"] == 1_000


def test_defaults_are_exposed():
    result = footprint_from_trades(_trades())
    assert result["bucket_ms"] == DEFAULT_BUCKET_MS
    assert result["imbalance_ratio"] == DEFAULT_IMBALANCE_RATIO


def test_trades_with_ms_timestamps_and_float_size():
    rows = [
        {"ts_ms": 1_000.0, "price": "100.5", "size": "-2.5"},
        {"ts_ms": 1_000.0, "price": 100.5, "size": "1.5"},
    ]
    bar = footprint_from_trades(rows, bucket_ms=1_000)["bars"][0]
    assert bar["buy_volume"] == pytest.approx(1.5)
    assert bar["sell_volume"] == pytest.approx(2.5)
    assert bar["delta"] == pytest.approx(-1.0)
    assert bar["close"] == pytest.approx(100.5)


# ------------------------------------------------------------ footprint_from_candles
def _candles(count: int = 3, step_ms: int = 60_000, start: int = 1_000_000) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ts": [start + index * step_ms for index in range(count)],
            "open": [100.0 + index for index in range(count)],
            "high": [101.0 + index for index in range(count)],
            "low": [99.0 + index for index in range(count)],
            "close": [100.5 + index for index in range(count)],
            "volume": [10.0 + index for index in range(count)],
        }
    )


def test_footprint_from_candles_one_bar_per_candle():
    frame = _candles(3)
    result = footprint_from_candles(frame, bucket_ms=60_000)
    assert result["available"] is True
    assert result["mode"] == "ohlcv_approx"
    assert result["trades_used"] == 0
    assert len(result["bars"]) == 3
    assert [bar["start"] for bar in result["bars"]] == list(frame["ts"])
    assert all(bar["levels"] == [] for bar in result["bars"])
    assert all(bar["poc"] is None for bar in result["bars"])
    assert all(bar["trades"] == 0 for bar in result["bars"])
    assert result["disclaimer"] == FOOTPRINT_DISCLAIMER
    assert result["delta"] == pytest.approx(sum(bar["delta"] for bar in result["bars"]))
    assert result["bars"][-1]["cumulative_delta"] == pytest.approx(result["delta"])


def test_footprint_from_candles_delta_sign_follows_close_location():
    # Close at the high -> all buying; close at the low -> all selling.
    frame = pd.DataFrame(
        {
            "ts": [1_000, 2_000],
            "open": [0.0, 0.0],
            "high": [10.0, 10.0],
            "low": [0.0, 0.0],
            "close": [10.0, 0.0],
            "volume": [100.0, 100.0],
        }
    )
    bars = footprint_from_candles(frame, bucket_ms=1_000)["bars"]
    assert bars[0]["delta"] == pytest.approx(100.0)
    assert bars[0]["buy_volume"] == pytest.approx(100.0)
    assert bars[0]["sell_volume"] == pytest.approx(0.0)
    assert bars[1]["delta"] == pytest.approx(-100.0)
    assert bars[1]["sell_volume"] == pytest.approx(100.0)


def test_footprint_from_candles_resamples_finer_frames():
    # Start on a 3-minute boundary so the epoch-floored bins line up.
    frame = _candles(6, step_ms=60_000, start=1_080_000)
    result = footprint_from_candles(frame, bucket_ms=180_000)
    assert len(result["bars"]) == 2
    assert [bar["start"] for bar in result["bars"]] == [frame["ts"].iloc[0], frame["ts"].iloc[3]]
    # Aggregated OHLC per bucket.
    first = result["bars"][0]
    assert first["open"] == pytest.approx(frame["open"].iloc[0])
    assert first["high"] == pytest.approx(frame["high"].iloc[:3].max())
    assert first["low"] == pytest.approx(frame["low"].iloc[:3].min())
    assert first["close"] == pytest.approx(frame["close"].iloc[2])
    assert first["volume"] == pytest.approx(frame["volume"].iloc[:3].sum())


def test_footprint_from_candles_resamples_sub_minute_bucket():
    # 30-second bucket on a 15-second frame must not be rounded up to one minute.
    frame = _candles(8, step_ms=15_000, start=0)
    result = footprint_from_candles(frame, bucket_ms=30_000)
    assert result["bucket_ms"] == 30_000
    assert len(result["bars"]) == 4
    assert [bar["start"] for bar in result["bars"]] == [0, 30_000, 60_000, 90_000]


def test_footprint_from_candles_empty_or_none():
    empty = footprint_from_candles(pd.DataFrame(), bucket_ms=60_000)
    assert empty["available"] is False
    assert empty["bars"] == []
    assert empty["mode"] == "ohlcv_approx"
    assert empty["reason"]
    assert footprint_from_candles(None)["available"] is False


def test_footprint_from_candles_max_bars():
    frame = _candles(5)
    result = footprint_from_candles(frame, bucket_ms=60_000, max_bars=2)
    assert [bar["start"] for bar in result["bars"]] == [frame["ts"].iloc[-2], frame["ts"].iloc[-1]]
    assert result["first_ts"] == frame["ts"].iloc[-2]
    assert result["last_ts"] == frame["ts"].iloc[-1]


def test_footprint_from_candles_single_row():
    result = footprint_from_candles(_candles(1), bucket_ms=60_000)
    assert result["available"] is True
    assert len(result["bars"]) == 1
