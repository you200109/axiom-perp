"""Tests for candle models, synthetic data, providers and the data service."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from axiom_perp.data.models import (
    CANDLE_COLUMNS,
    InstrumentSpec,
    candles_to_records,
    drop_unclosed_bars,
    empty_candles,
    normalize_candles,
    rolling_atr,
)
from axiom_perp.data.provider import (
    ProviderError,
    ResilientProvider,
    SyntheticProvider,
    base_symbol,
    split_symbol,
)
from axiom_perp.data.service import MarketDataService
from axiom_perp.data.synthetic import generate_synthetic_candles

STEP_15M = 15 * 60 * 1000


def _frame(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def _bars(ts_values: list[int]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ts": ts_values,
            "open": [100.0] * len(ts_values),
            "high": [101.0] * len(ts_values),
            "low": [99.0] * len(ts_values),
            "close": [100.5] * len(ts_values),
            "volume": [10.0] * len(ts_values),
        }
    )


# ----------------------------------------------------------------- synthetic
def test_synthetic_same_seed_is_identical():
    first = generate_synthetic_candles(limit=200, seed=77)
    second = generate_synthetic_candles(limit=200, seed=77)
    pd.testing.assert_frame_equal(first, second)


def test_synthetic_default_seed_is_deterministic():
    first = generate_synthetic_candles(symbol="ETH/USDT:USDT", limit=150)
    second = generate_synthetic_candles(symbol="ETH/USDT:USDT", limit=150)
    pd.testing.assert_frame_equal(first, second)


def test_synthetic_has_canonical_columns_and_length():
    frame = generate_synthetic_candles(limit=400, seed=1234)
    assert list(frame.columns) == CANDLE_COLUMNS
    assert len(frame) == 400


def test_synthetic_limit_is_clamped_to_minimum():
    frame = generate_synthetic_candles(limit=10, seed=1)
    assert len(frame) == 120


def test_synthetic_ohlc_invariants():
    frame = generate_synthetic_candles(limit=300, seed=99)
    assert (frame["high"] >= frame["low"]).all()
    assert (frame["high"] >= frame[["open", "close"]].max(axis=1)).all()
    assert (frame["low"] <= frame[["open", "close"]].min(axis=1)).all()
    assert (frame["volume"] > 0).all()
    assert frame["ts"].is_monotonic_increasing


def test_synthetic_timestamps_are_aligned_to_timeframe():
    frame = generate_synthetic_candles(timeframe="15m", limit=130, seed=5)
    diffs = frame["ts"].diff().dropna().unique()
    assert list(diffs) == [STEP_15M]
    assert (frame["ts"] % STEP_15M == 0).all()


def test_synthetic_honours_start_price():
    frame = generate_synthetic_candles(limit=120, seed=3, start_price=50_000.0)
    assert 45_000.0 < frame["close"].iloc[0] < 55_000.0


def test_synthetic_different_seeds_differ():
    first = generate_synthetic_candles(limit=150, seed=1)
    second = generate_synthetic_candles(limit=150, seed=2)
    assert not first["close"].equals(second["close"])


# ---------------------------------------------------------------- normalize
def test_normalize_sorts_dedupes_and_casts():
    raw = _frame(
        [
            {"ts": 2000, "open": "101", "high": "102", "low": "100", "close": "101.5", "volume": "5", "extra": 1},
            {"ts": 1000, "open": "100", "high": "101", "low": "99", "close": "100.5", "volume": "4", "extra": 2},
            {"ts": 2000, "open": "101", "high": "103", "low": "100", "close": "102", "volume": "6", "extra": 3},
        ]
    )
    out = normalize_candles(raw)
    assert list(out.columns) == CANDLE_COLUMNS
    assert list(out["ts"]) == [1000, 2000]
    assert out["ts"].dtype == np.int64
    assert out["close"].dtype == np.float64
    # Duplicate timestamps keep the last occurrence.
    assert out.loc[out["ts"] == 2000, "high"].iloc[0] == pytest.approx(103.0)


def test_normalize_rejects_missing_columns():
    raw = pd.DataFrame({"ts": [1], "open": [1.0], "close": [1.0]})
    with pytest.raises(ValueError, match="missing columns"):
        normalize_candles(raw)


def test_normalize_drops_nan_and_invalid_rows():
    raw = _frame(
        [
            {"ts": 1, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 1.0},
            {"ts": 2, "open": np.nan, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 1.0},
            {"ts": 3, "open": 100.0, "high": 98.0, "low": 99.0, "close": 100.5, "volume": 1.0},
            {"ts": 4, "open": 100.0, "high": 0.0, "low": 0.0, "close": 100.5, "volume": 1.0},
            {"ts": 5, "open": 100.0, "high": 102.0, "low": 98.0, "close": 101.0, "volume": 1.0},
        ]
    )
    out = normalize_candles(raw)
    assert list(out["ts"]) == [1, 5]


def test_normalize_empty_and_none_return_canonical_empty_frame():
    assert normalize_candles(None).empty
    out = normalize_candles(empty_candles())
    assert out.empty
    assert list(out.columns) == CANDLE_COLUMNS
    assert out["ts"].dtype == np.int64


def test_empty_candles_dtypes():
    frame = empty_candles()
    assert list(frame.columns) == CANDLE_COLUMNS
    assert frame["ts"].dtype == np.int64
    for name in ("open", "high", "low", "close", "volume"):
        assert frame[name].dtype == np.float64


def test_candles_to_records_uses_compact_wire_format():
    frame = _bars([1000, 2000])
    records = candles_to_records(frame)
    assert len(records) == 2
    assert records[0][0] == 1000
    assert isinstance(records[0][0], int)
    assert len(records[0]) == 6
    assert records[0][1:] == pytest.approx([100.0, 101.0, 99.0, 100.5, 10.0])
    assert candles_to_records(empty_candles()) == []


# ---------------------------------------------------------- drop_unclosed
def test_drop_unclosed_bars_removes_forming_last_bar():
    frame = _bars([0, STEP_15M, 2 * STEP_15M, 3 * STEP_15M])
    now_ms = 3 * STEP_15M
    out = drop_unclosed_bars(frame, "15m", now_ms=now_ms)
    assert len(out) == 3
    assert list(out["ts"]) == [0, STEP_15M, 2 * STEP_15M]
    assert out.index.tolist() == [0, 1, 2]


def test_drop_unclosed_bars_keeps_all_when_everything_closed():
    frame = _bars([0, STEP_15M, 2 * STEP_15M])
    now_ms = 10 * STEP_15M
    out = drop_unclosed_bars(frame, "15m", now_ms=now_ms)
    assert len(out) == 3
    assert list(out["ts"]) == [0, STEP_15M, 2 * STEP_15M]


def test_drop_unclosed_bars_returns_original_when_fewer_than_two_remain():
    frame = _bars([0, STEP_15M])
    # Only the first bar is closed; dropping the forming bar would leave one row.
    out = drop_unclosed_bars(frame, "15m", now_ms=STEP_15M)
    assert len(out) == 2
    assert list(out["ts"]) == [0, STEP_15M]


def test_drop_unclosed_bars_empty_frame_is_returned_unchanged():
    empty = empty_candles()
    out = drop_unclosed_bars(empty, "15m", now_ms=123456789)
    assert out is empty
    assert drop_unclosed_bars(None, "15m", now_ms=0) is None


def test_drop_unclosed_bars_uses_current_time_when_now_ms_omitted():
    now_ms = int(pd.Timestamp.utcnow().value // 1_000_000)
    aligned = now_ms - (now_ms % STEP_15M)
    frame = _bars([aligned - 2 * STEP_15M, aligned - STEP_15M, aligned])
    out = drop_unclosed_bars(frame, "15m")
    assert list(out["ts"]) == [aligned - 2 * STEP_15M, aligned - STEP_15M]


# -------------------------------------------------------------------- atr
def test_rolling_atr_constant_range_is_one():
    frame = pd.DataFrame(
        {
            "ts": list(range(10)),
            "open": [9.5] * 10,
            "high": [10.0] * 10,
            "low": [9.0] * 10,
            "close": [9.5] * 10,
            "volume": [1.0] * 10,
        }
    )
    atr = rolling_atr(frame, period=3)
    assert len(atr) == 10
    assert np.allclose(atr, 1.0)


def test_rolling_atr_short_frame_returns_mean():
    frame = pd.DataFrame(
        {
            "ts": [0, 1],
            "open": [100.0, 101.0],
            "high": [101.0, 103.0],
            "low": [99.0, 100.0],
            "close": [100.0, 102.0],
            "volume": [1.0, 1.0],
        }
    )
    atr = rolling_atr(frame, period=14)
    assert len(atr) == 2
    # bar0 tr = 2; bar1 tr = max(3, 3, 0) = 3 -> mean 2.5
    assert atr == pytest.approx([2.5, 2.5])


def test_rolling_atr_empty_frame_returns_empty_array():
    assert len(rolling_atr(empty_candles())) == 0


# ----------------------------------------------------------------- symbols
def test_split_symbol_perpetual():
    assert split_symbol("BTC/USDT:USDT") == ("BTC", "USDT")


def test_split_symbol_spot_pair():
    assert split_symbol("BTC/USDT") == ("BTC", "USDT")


def test_split_symbol_compact_pair():
    assert split_symbol("BTCUSDT") == ("BTC", "USDT")


def test_base_symbol_perpetual():
    assert base_symbol("BTC/USDT:USDT") == "BTCUSDT"


def test_base_symbol_spot_pair():
    assert base_symbol("BTC/USDT") == "BTCUSDT"


def test_base_symbol_compact_pair():
    assert base_symbol("BTCUSDT") == "BTCUSDT"


# ---------------------------------------------------------------- specs
def test_instrument_spec_quantize_qty_floors_to_step():
    spec = InstrumentSpec(symbol="BTC/USDT:USDT", step_size=0.001)
    assert spec.quantize_qty(0.0129) == pytest.approx(0.012)


def test_instrument_spec_quantize_price_rounds_to_tick():
    spec = InstrumentSpec(symbol="BTC/USDT:USDT", tick_size=0.1)
    assert spec.quantize_price(101.26) == pytest.approx(101.3)
    assert spec.quantize_price(101.24) == pytest.approx(101.2)


def test_instrument_spec_non_positive_steps_are_noops():
    spec = InstrumentSpec(symbol="X", tick_size=0.0, step_size=0.0)
    assert spec.quantize_qty(1.23456) == 1.23456
    assert spec.quantize_price(1.23456) == 1.23456


# --------------------------------------------------------------- providers
def test_synthetic_provider_returns_deterministic_frame():
    provider = SyntheticProvider()
    first = provider.fetch_candles("BTC/USDT:USDT", "15m", 130)
    second = provider.fetch_candles("BTC/USDT:USDT", "15m", 130)
    assert len(first) == 130
    pd.testing.assert_frame_equal(first, second)


def test_synthetic_provider_spec_uses_symbol_base():
    spec = SyntheticProvider().fetch_spec("BTC/USDT:USDT")
    assert spec.symbol == "BTC/USDT:USDT"
    assert spec.tick_size == 0.01


def test_resilient_provider_synthetic_mode_skips_live_providers():
    provider = ResilientProvider(provider="synthetic")
    frame = provider.fetch_candles("BTC/USDT:USDT", "15m", 125)
    assert len(frame) == 125
    assert provider.last_source == "synthetic"
    assert not provider.last_error
    assert provider.name == "synthetic"


def test_resilient_provider_falls_back_to_synthetic_when_live_fails():
    class _Broken:
        name = "broken"

        def fetch_candles(self, symbol, timeframe, limit):
            raise ProviderError("down")

    provider = ResilientProvider(provider="binance", fallback_synthetic=True)
    provider._live["binance"] = _Broken()
    frame = provider.fetch_candles("BTC/USDT:USDT", "15m", 120)
    assert len(frame) == 120
    assert provider.last_source == "synthetic"
    assert provider.last_error is not None
    assert "broken" in provider.last_error


def test_resilient_provider_without_fallback_raises_provider_error():
    class _Broken:
        name = "broken"

        def fetch_candles(self, symbol, timeframe, limit):
            raise ProviderError("down")

    provider = ResilientProvider(provider="binance", fallback_synthetic=False)
    provider._live["binance"] = _Broken()
    with pytest.raises(ProviderError, match="broken"):
        provider.fetch_candles("BTC/USDT:USDT", "15m", 120)


def test_resilient_provider_remembers_working_live_provider():
    class _Good:
        name = "good"

        def fetch_candles(self, symbol, timeframe, limit):
            return generate_synthetic_candles(limit=limit, seed=11)

    provider = ResilientProvider(provider="binance", fallback_synthetic=True)
    provider._live["binance"] = _Good()
    provider.fetch_candles("BTC/USDT:USDT", "15m", 120)
    assert provider.last_source == "good"
    assert provider._preferred is provider._live["binance"]


# ------------------------------------------------------------ data service
def test_market_data_service_fetches_synthetic_candles(synthetic_settings):
    service = MarketDataService(synthetic_settings)
    frame = service.candles("BTC/USDT:USDT", "15m", limit=150)
    assert len(frame) == 150
    assert service.source == "synthetic"
    assert list(frame.columns) == CANDLE_COLUMNS


def test_market_data_service_caches_repeated_requests(synthetic_settings):
    service = MarketDataService(synthetic_settings)
    calls = {"count": 0}
    original = service.provider.fetch_candles

    def counting(*args, **kwargs):
        calls["count"] += 1
        return original(*args, **kwargs)

    service.provider.fetch_candles = counting
    first = service.candles("BTC/USDT:USDT", "15m", limit=200)
    second = service.candles("BTC/USDT:USDT", "15m", limit=200)
    assert calls["count"] == 1
    pd.testing.assert_frame_equal(first, second)
    service.candles("BTC/USDT:USDT", "15m", limit=200, force=True)
    assert calls["count"] == 2


def test_market_data_service_tail_respects_smaller_limit(synthetic_settings):
    service = MarketDataService(synthetic_settings)
    full = service.candles("BTC/USDT:USDT", "15m", limit=300)
    tail = service.candles("BTC/USDT:USDT", "15m", limit=50)
    assert len(tail) == 50
    assert tail["ts"].iloc[-1] == full["ts"].iloc[-1]
    assert tail["ts"].iloc[0] == full["ts"].iloc[-50]


def test_market_data_service_caches_spec(synthetic_settings):
    service = MarketDataService(synthetic_settings)
    calls = {"count": 0}
    original = service.provider.fetch_spec

    def counting(symbol):
        calls["count"] += 1
        return original(symbol)

    service.provider.fetch_spec = counting
    first = service.spec("BTC/USDT:USDT")
    second = service.spec("BTC/USDT:USDT")
    assert calls["count"] == 1
    assert first is second
