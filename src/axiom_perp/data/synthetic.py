"""Deterministic synthetic market data.

The system must stay demonstrable and testable while exchanges are unreachable, so the
generator produces a regime-switching random walk with trends, ranges and impulse
legs - enough structure for the SMC engine to find real swings, imbalances and blocks.
"""

from __future__ import annotations

import math
import random

import numpy as np
import pandas as pd

from ..utils import stable_hash, timeframe_to_ms
from .models import normalize_candles


def _regime_schedule(rng: random.Random, total_bars: int) -> list[tuple[str, int]]:
    """Build a list of (regime, length) segments covering the whole series."""
    segments: list[tuple[str, int]] = []
    remaining = total_bars
    regimes = ("trend_up", "trend_down", "range", "trend_up", "range", "trend_down")
    index = 0
    while remaining > 0:
        regime = regimes[index % len(regimes)]
        if regime == "range":
            length = int(rng.gauss(110, 35))
        else:
            length = int(rng.gauss(75, 25))
        length = min(max(30, length), remaining)
        segments.append((regime, length))
        remaining -= length
        index += 1
    return segments


def generate_synthetic_candles(
    symbol: str = "BTC/USDT:USDT",
    timeframe: str = "15m",
    limit: int = 720,
    seed: int | None = None,
    start_price: float | None = None,
) -> pd.DataFrame:
    """Generate a reproducible OHLCV frame for ``symbol``/``timeframe``."""
    limit = max(120, int(limit))
    resolved_seed = seed if seed is not None else (stable_hash(symbol + timeframe) % (2**31))
    rng = random.Random(resolved_seed)
    np_rng = np.random.default_rng(resolved_seed)

    base = start_price if start_price is not None else rng.uniform(400.0, 90000.0)
    step_ms = timeframe_to_ms(timeframe)
    end_ts = int(pd.Timestamp.utcnow().value // 1_000_000)
    end_ts -= end_ts % step_ms
    start_ts = end_ts - (limit - 1) * step_ms

    segments = _regime_schedule(rng, limit)
    log_returns: list[float] = []
    volatility: list[float] = []
    for regime, length in segments:
        if regime == "trend_up":
            drift, vol = rng.uniform(0.0006, 0.0018), rng.uniform(0.0016, 0.0032)
        elif regime == "trend_down":
            drift, vol = -rng.uniform(0.0006, 0.0018), rng.uniform(0.0016, 0.0032)
        else:
            drift, vol = rng.uniform(-0.0002, 0.0002), rng.uniform(0.0010, 0.0022)
        for _ in range(length):
            shock = float(np_rng.normal(0.0, 1.0))
            if abs(shock) > 2.6:
                shock *= 1.9
            log_returns.append(drift + vol * shock)
            volatility.append(vol)

    closes = [base]
    for step in log_returns:
        closes.append(closes[-1] * math.exp(step))
    closes = closes[1:]

    opens: list[float] = []
    highs: list[float] = []
    lows: list[float] = []
    closes_out: list[float] = []
    volumes: list[float] = []
    previous_close = base
    for index, close in enumerate(closes):
        gap = float(np_rng.normal(0.0, volatility[index] * 0.35))
        open_price = previous_close * math.exp(gap)
        body_hi = max(open_price, close)
        body_lo = min(open_price, close)
        wick_hi = abs(float(np_rng.normal(0.0, volatility[index] * 0.55)))
        wick_lo = abs(float(np_rng.normal(0.0, volatility[index] * 0.55)))
        high = body_hi * (1.0 + wick_hi)
        low = body_lo * (1.0 - wick_lo)
        opens.append(open_price)
        highs.append(high)
        lows.append(low)
        closes_out.append(close)
        impulse = 1.0 + abs(log_returns[index]) / max(volatility[index], 1e-9) * 0.55
        volumes.append(float(abs(np_rng.normal(1200.0, 320.0)) * impulse))
        previous_close = close

    frame = pd.DataFrame(
        {
            "ts": [start_ts + index * step_ms for index in range(limit)],
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes_out,
            "volume": volumes,
        }
    )
    return normalize_candles(frame)

