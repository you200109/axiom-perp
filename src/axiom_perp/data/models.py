"""Typed market data containers."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from ..utils import timeframe_to_ms, utc_now_ms

CANDLE_COLUMNS = ["ts", "open", "high", "low", "close", "volume"]


def empty_candles() -> pd.DataFrame:
    """An empty, correctly typed candle frame."""
    return pd.DataFrame({name: pd.Series(dtype="float64") for name in CANDLE_COLUMNS}).astype(
        {"ts": "int64"}
    )


def normalize_candles(frame: pd.DataFrame) -> pd.DataFrame:
    """Validate and normalise a raw OHLCV frame into the canonical shape."""
    if frame is None or frame.empty:
        return empty_candles()
    missing = [name for name in CANDLE_COLUMNS if name not in frame.columns]
    if missing:
        raise ValueError(f"candle frame missing columns: {missing}")
    out = frame.loc[:, CANDLE_COLUMNS].copy()
    out["ts"] = out["ts"].astype("int64")
    for name in ("open", "high", "low", "close", "volume"):
        out[name] = pd.to_numeric(out[name], errors="coerce").astype("float64")
    out = out.dropna(subset=["open", "high", "low", "close"])
    out = out[(out["high"] >= out["low"]) & (out["high"] > 0)]
    out = out.sort_values("ts").drop_duplicates(subset="ts", keep="last").reset_index(drop=True)
    return out


def drop_unclosed_bars(
    frame: pd.DataFrame,
    timeframe: str,
    *,
    now_ms: int | None = None,
) -> pd.DataFrame:
    """Remove candles whose bar has not closed yet.

    Every exchange (ccxt, Binance, Bybit, Gate) returns the *currently forming*
    candle as the last element of a kline payload.  Keeping it would feed
    incomplete data into the analysis engine and, in a backtest, would let the
    strategy "see" the future close of the final bar.

    A bar that starts at ``ts`` is closed once ``ts + timeframe`` has passed,
    so anything newer than that is still forming.
    """
    if frame is None or frame.empty:
        return frame
    step = timeframe_to_ms(timeframe)
    if step <= 0:
        return frame
    reference = int(now_ms if now_ms is not None else utc_now_ms())
    keep = frame[(frame["ts"].astype("int64") + step) <= reference]
    if len(keep) < 2:
        # Never wipe the frame because of a clock skew - keep the raw data.
        return frame
    return keep.reset_index(drop=True)


def drop_unclosed_bars(
    frame: pd.DataFrame,
    timeframe: str,
    now_ms: int | None = None,
) -> pd.DataFrame:
    """Remove candles whose period has not elapsed yet.

    Every exchange REST endpoint (Binance ``/fapi/v1/klines``, Bybit
    ``/v5/market/kline``, Gate ``/api/v4/futures/usdt/candlesticks``) and
    ccxt's ``fetch_ohlcv`` return the *currently forming* bar as the last
    element.  Keeping it would feed incomplete data into the analysis engine
    and, worse, into a backtest - a look-ahead of unknown size.

    A bar is considered closed when ``ts + timeframe_ms <= now``.
    """
    if frame is None or frame.empty:
        return frame
    step = timeframe_to_ms(timeframe)
    if step <= 0:
        return frame
    now = int(now_ms if now_ms is not None else utc_now_ms())
    keep = frame[frame["ts"].astype("int64") + step <= now]
    if len(keep) < 2:
        # Never strip the frame down to nothing - keep the original data.
        return frame
    return keep.reset_index(drop=True)


def candles_to_records(frame: pd.DataFrame) -> list[list[float]]:
    """Convert a candle frame into the compact ``[ts, o, h, l, c, v]`` wire format."""
    if frame is None or frame.empty:
        return []
    values = frame.loc[:, CANDLE_COLUMNS].to_numpy(dtype="float64")
    return [[int(row[0]), *row[1:].tolist()] for row in values]


@dataclass(slots=True)
class InstrumentSpec:
    """Exchange instrument filters used for order quantisation."""

    symbol: str
    tick_size: float = 0.01
    step_size: float = 0.001
    min_qty: float = 0.001
    min_notional: float = 5.0
    max_leverage: float = 20.0
    maker_fee_bps: float = 2.0
    taker_fee_bps: float = 5.0
    maintenance_margin_rate: float = 0.005
    contract_type: str = "linear"
    extra: dict = field(default_factory=dict)

    def quantize_qty(self, qty: float) -> float:
        """Round a quantity down to the instrument step size."""
        if self.step_size <= 0:
            return qty
        steps = int(qty / self.step_size)
        return round(steps * self.step_size, 10)

    def quantize_price(self, price: float) -> float:
        """Round a price to the instrument tick size."""
        if self.tick_size <= 0:
            return price
        ticks = round(price / self.tick_size)
        return round(ticks * self.tick_size, 10)


@dataclass(slots=True)
class CandleStats:
    """Aggregated market statistics for the dashboard header."""

    price: float = 0.0
    change_pct: float = 0.0
    high_24h: float = 0.0
    low_24h: float = 0.0
    volume_24h: float = 0.0
    atr: float = 0.0


def rolling_atr(frame: pd.DataFrame, period: int = 14) -> np.ndarray:
    """Wilder ATR computed on the canonical candle frame."""
    if frame is None or len(frame) < 2:
        return np.zeros(0, dtype="float64")
    high = frame["high"].to_numpy(dtype="float64")
    low = frame["low"].to_numpy(dtype="float64")
    close = frame["close"].to_numpy(dtype="float64")
    prev_close = np.concatenate(([close[0]], close[:-1]))
    true_range = np.maximum.reduce(
        [high - low, np.abs(high - prev_close), np.abs(low - prev_close)]
    )
    if len(true_range) < period:
        return np.full(len(true_range), float(np.mean(true_range)) if len(true_range) else 0.0)
    smoothed = float(np.mean(true_range[:period]))
    out = np.empty(len(true_range), dtype="float64")
    out[:period] = smoothed
    for index in range(period, len(true_range)):
        smoothed = (smoothed * (period - 1) + true_range[index]) / period
        out[index] = smoothed
    return out

