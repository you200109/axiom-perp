"""Causal technical indicators (every value at index ``i`` only uses data ``<= i``)."""

from __future__ import annotations

import numpy as np


def ema(values: np.ndarray, period: int) -> np.ndarray:
    """Exponential moving average seeded with the SMA of the first ``period`` values."""
    values = np.asarray(values, dtype="float64")
    if values.size == 0:
        return values.copy()
    period = max(1, int(period))
    out = np.empty(values.size, dtype="float64")
    if values.size < period:
        out[:] = np.nan
        out[-1] = float(np.mean(values))
        return out
    out[: period - 1] = np.nan
    out[period - 1] = float(np.mean(values[:period]))
    alpha = 2.0 / (period + 1.0)
    smoothed = out[period - 1]
    for index in range(period, values.size):
        smoothed = alpha * values[index] + (1.0 - alpha) * smoothed
        out[index] = smoothed
    return out


def sma(values: np.ndarray, period: int) -> np.ndarray:
    """Rolling simple moving average (causal)."""
    values = np.asarray(values, dtype="float64")
    period = max(1, int(period))
    out = np.full(values.size, np.nan, dtype="float64")
    if values.size < period:
        return out
    cumulative = np.cumsum(np.insert(values, 0, 0.0))
    out[period - 1 :] = (cumulative[period:] - cumulative[:-period]) / period
    return out


def true_range(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    """Wilder true range series."""
    high = np.asarray(high, dtype="float64")
    low = np.asarray(low, dtype="float64")
    close = np.asarray(close, dtype="float64")
    prev_close = np.concatenate(([close[0]], close[:-1]))
    return np.maximum.reduce(
        [high - low, np.abs(high - prev_close), np.abs(low - prev_close)]
    )


def wilder_atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    """Wilder's ATR (causal, RMA smoothed)."""
    tr = true_range(high, low, close)
    period = max(1, int(period))
    out = np.empty(tr.size, dtype="float64")
    if tr.size == 0:
        return out
    if tr.size < period:
        out[:] = float(np.mean(tr)) if tr.size else 0.0
        return out
    smoothed = float(np.mean(tr[:period]))
    out[:period] = smoothed
    for index in range(period, tr.size):
        smoothed = (smoothed * (period - 1) + tr[index]) / period
        out[index] = smoothed
    return out


def pivot_candidates(
    high: np.ndarray, low: np.ndarray, left: int, right: int
) -> tuple[list[int], list[int]]:
    """Return pivot high/low indices.

    A pivot at index ``i`` is only *known* at index ``i + right``; the engine stores the
    confirmation index so backtests never see an unconfirmed pivot.
    """
    high = np.asarray(high, dtype="float64")
    low = np.asarray(low, dtype="float64")
    size = high.size
    pivot_highs: list[int] = []
    pivot_lows: list[int] = []
    if size < left + right + 1:
        return pivot_highs, pivot_lows
    for index in range(left, size - right):
        window_high = high[index - left : index + right + 1]
        window_low = low[index - left : index + right + 1]
        if high[index] >= np.max(window_high) and np.count_nonzero(window_high == high[index]) == 1:
            pivot_highs.append(index)
        if low[index] <= np.min(window_low) and np.count_nonzero(window_low == low[index]) == 1:
            pivot_lows.append(index)
    return pivot_highs, pivot_lows

