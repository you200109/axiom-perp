"""Footprint bars from taker-signed trades, with an OHLCV approximation fallback.

Gate's public trades endpoint returns ``size`` as a signed number of contracts
(positive = taker buy, negative = taker sell), so a real bid/ask footprint is
possible without the ``role`` field other venues provide.  This module only
aggregates: it never fetches and never looks ahead.

Two modes:

- ``trades``: per bucket (default 1 minute) the signed volume is split per
  price level into buy / sell volume, with bar delta, bar POC (the price level
  with the most volume) and simple per-level imbalance flags.  Coverage may
  be partial when the exchange rate cap cut the window short; ``partial``
  and ``coverage_pct`` make that explicit.
- ``ohlcv_approx``: the roadmap's cheap approximation - the close-location
  delta proxy from :func:`axiom_perp.analysis.volume_profile.bar_delta` on the
  supplied OHLCV bars, used when trades are unavailable.

Imbalance rule (per price level, within one bar): a level is flagged
``buy_imbalance`` when its buy volume is at least ``imbalance_ratio`` times
its sell volume (and the level is not empty), ``sell_imbalance`` symmetrically.
This is a coarse single-level rule, not the diagonal (bid-ask) footprint of
professional order-flow tools, and it is not a tradeable signal on its own.
The per-bar imbalance counters cover only the levels actually returned
(after the ``max_levels`` cap), so they always match the visible rows.
"""

from __future__ import annotations

import math
from typing import Any, Iterable

import pandas as pd

from ..utils import round_or_none, safe_div
from .volume_profile import bar_delta

DEFAULT_BUCKET_MS = 60_000
DEFAULT_IMBALANCE_RATIO = 3.0
DEFAULT_MAX_BARS = 120
DEFAULT_MAX_LEVELS = 80

FOOTPRINT_DISCLAIMER = (
    "足迹基于逐笔成交的主动买卖方向聚合，用于观察主动买/卖在价格档上的分布；"
    "单一失衡标记不是可交易信号，需经回测与随机入场显著性闸门验证。"
)


def _as_float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _signed_volume(size: Any, multiplier: float) -> tuple[float, float] | None:
    raw = _as_float(size)
    if raw is None or raw == 0:
        return None
    base = raw * multiplier
    return (base, 0.0) if base > 0 else (0.0, -base)


def _empty_bar(bucket_ms: int) -> dict[str, Any]:
    return {
        "start": bucket_ms,
        "open": None,
        "high": None,
        "low": None,
        "close": None,
        "buy_volume": 0.0,
        "sell_volume": 0.0,
        "delta": 0.0,
        "volume": 0.0,
        "trades": 0,
        "levels": {},
    }


def _finalize_levels(
    levels: dict[float, list[float]],
    *,
    imbalance_ratio: float,
    max_levels: int,
) -> tuple[list[dict[str, Any]], float | None, int, int, int, int]:
    """Return ``(rows, poc_price, imbalance_count, truncated, buy_imb, sell_imb)``.

    Rows are ordered by price descending and capped at ``max_levels`` (the
    highest prices are kept, ``truncated`` counts what was dropped).  The
    imbalance counters only cover the returned rows, so the counts always
    match the levels a client actually receives; the POC price is computed on
    the full bar even when its row was truncated away.
    """
    rows: list[dict[str, Any]] = []
    for price in sorted(levels, reverse=True):
        buy, sell = levels[price]
        total = buy + sell
        delta = buy - sell
        if total <= 0:
            continue
        if buy >= imbalance_ratio * sell and buy > 0:
            flag = "buy"
        elif sell >= imbalance_ratio * buy and sell > 0:
            flag = "sell"
        else:
            flag = None
        rows.append(
            {
                "price": round(price, 8),
                "buy": round(buy, 6),
                "sell": round(sell, 6),
                "total": round(total, 6),
                "delta": round(delta, 6),
                "imbalance": flag,
            }
        )
    poc_price = max(rows, key=lambda row: row["total"])["price"] if rows else None
    for row in rows:
        row["poc"] = row["price"] == poc_price
    truncated = 0
    if max_levels > 0 and len(rows) > max_levels:
        truncated = len(rows) - max_levels
        rows = rows[:max_levels]
    buy_imbalances = sum(1 for row in rows if row["imbalance"] == "buy")
    sell_imbalances = sum(1 for row in rows if row["imbalance"] == "sell")
    return rows, poc_price, buy_imbalances + sell_imbalances, truncated, buy_imbalances, sell_imbalances


def footprint_from_trades(
    trades: Iterable[dict[str, Any]],
    *,
    multiplier: float = 1.0,
    bucket_ms: int = DEFAULT_BUCKET_MS,
    imbalance_ratio: float = DEFAULT_IMBALANCE_RATIO,
    max_bars: int = DEFAULT_MAX_BARS,
    max_levels: int = DEFAULT_MAX_LEVELS,
) -> dict[str, Any]:
    """Aggregate taker-signed trades into footprint bars (ascending time)."""
    multiplier = float(multiplier) if multiplier and multiplier > 0 else 1.0
    bucket_ms = max(1_000, int(bucket_ms))
    ratio = max(1.01, float(imbalance_ratio))
    bars: dict[int, dict[str, Any]] = {}
    used = 0
    skipped = 0
    total_buy = 0.0
    total_sell = 0.0
    first_ts: int | None = None
    last_ts: int | None = None
    for trade in trades or []:
        if not isinstance(trade, dict):
            skipped += 1
            continue
        ts = _as_float(trade.get("ts_ms"))
        price = _as_float(trade.get("price"))
        signed = _signed_volume(trade.get("size"), multiplier)
        if ts is None or price is None or price <= 0 or signed is None:
            skipped += 1
            continue
        ts_ms = int(ts)
        buy, sell = signed
        bucket = (ts_ms // bucket_ms) * bucket_ms
        bar = bars.get(bucket)
        if bar is None:
            bar = _empty_bar(bucket)
            bars[bucket] = bar
        bar["open"] = price if bar["open"] is None else bar["open"]
        bar["close"] = price
        bar["high"] = price if bar["high"] is None else max(bar["high"], price)
        bar["low"] = price if bar["low"] is None else min(bar["low"], price)
        bar["buy_volume"] += buy
        bar["sell_volume"] += sell
        bar["delta"] += buy - sell
        bar["volume"] += buy + sell
        bar["trades"] += 1
        level = bar["levels"].setdefault(round(price, 8), [0.0, 0.0])
        level[0] += buy
        level[1] += sell
        used += 1
        total_buy += buy
        total_sell += sell
        first_ts = ts_ms if first_ts is None else min(first_ts, ts_ms)
        last_ts = ts_ms if last_ts is None else max(last_ts, ts_ms)

    ordered = [bars[key] for key in sorted(bars)]
    if max_bars > 0 and len(ordered) > max_bars:
        ordered = ordered[-max_bars:]
    cumulative = 0.0
    output: list[dict[str, Any]] = []
    for bar in ordered:
        levels, poc_price, imbalance_count, truncated, buy_imb, sell_imb = _finalize_levels(
            bar["levels"], imbalance_ratio=ratio, max_levels=max_levels
        )
        cumulative += bar["delta"]
        output.append(
            {
                "start": int(bar["start"]),
                "open": round_or_none(bar["open"], 8),
                "high": round_or_none(bar["high"], 8),
                "low": round_or_none(bar["low"], 8),
                "close": round_or_none(bar["close"], 8),
                "buy_volume": round(bar["buy_volume"], 6),
                "sell_volume": round(bar["sell_volume"], 6),
                "volume": round(bar["volume"], 6),
                "delta": round(bar["delta"], 6),
                "cumulative_delta": round(cumulative, 6),
                "trades": bar["trades"],
                "poc": poc_price,
                "imbalance_count": imbalance_count,
                "buy_imbalances": buy_imb,
                "sell_imbalances": sell_imb,
                "levels_truncated": truncated,
                "levels": levels,
            }
        )
    return {
        "available": bool(output),
        "mode": "trades",
        "bucket_ms": bucket_ms,
        "imbalance_ratio": ratio,
        "trades_used": used,
        "trades_skipped": skipped,
        "first_ts": first_ts,
        "last_ts": last_ts,
        "buy_volume": round(total_buy, 6),
        "sell_volume": round(total_sell, 6),
        "delta": round(total_buy - total_sell, 6),
        "bars": output,
        "reason": None if output else "没有可聚合的成交数据。",
        "disclaimer": FOOTPRINT_DISCLAIMER,
    }


def footprint_from_candles(
    frame: pd.DataFrame | None,
    *,
    bucket_ms: int = DEFAULT_BUCKET_MS,
    max_bars: int = DEFAULT_MAX_BARS,
    imbalance_ratio: float = DEFAULT_IMBALANCE_RATIO,
) -> dict[str, Any]:
    """Cheap OHLCV approximation (close-location delta proxy) used as fallback.

    Bars are re-bucketed to ``bucket_ms`` only when the frame is finer than the
    bucket; otherwise each candle is one bucket.  There are no price levels in
    this mode - only per-bar delta / cumulative delta.
    """
    if frame is None or len(frame) == 0:
        return {
            "available": False,
            "mode": "ohlcv_approx",
            "bucket_ms": int(bucket_ms),
            "imbalance_ratio": float(imbalance_ratio),
            "trades_used": 0,
            "trades_skipped": 0,
            "first_ts": None,
            "last_ts": None,
            "buy_volume": 0.0,
            "sell_volume": 0.0,
            "delta": 0.0,
            "bars": [],
            "reason": "没有可用于近似足迹的 K 线数据。",
            "disclaimer": FOOTPRINT_DISCLAIMER,
        }
    working = frame.reset_index(drop=True)
    if len(working) > 1:
        step = int(working["ts"].iloc[1]) - int(working["ts"].iloc[0])
        if 0 < step < int(bucket_ms):
            # Millisecond offsets work for every bucket size (pandas floors the
            # bin to the epoch), unlike "Nmin" which truncates sub-minute buckets.
            resampled = (
                working.set_index(pd.to_datetime(working["ts"], unit="ms", utc=True))
                .resample(f"{int(bucket_ms)}ms")
                .agg(
                    {
                        "open": "first",
                        "high": "max",
                        "low": "min",
                        "close": "last",
                        "volume": "sum",
                    }
                )
                .dropna(subset=["close"])
                .reset_index()
            )
            # Positional rename: the reset index column is the bucket timestamp
            # (its name depends on the pandas version).
            resampled.columns = ["ts", "open", "high", "low", "close", "volume"]
            resampled["ts"] = (resampled["ts"].astype("int64") // 1_000_000).astype("int64")
            working = resampled
    timestamps = working["ts"].to_numpy(dtype="int64")
    deltas = bar_delta(
        working["high"].to_numpy(dtype="float64"),
        working["low"].to_numpy(dtype="float64"),
        working["close"].to_numpy(dtype="float64"),
        working["volume"].to_numpy(dtype="float64"),
    )
    bars: list[dict[str, Any]] = []
    cumulative = 0.0
    total_delta = 0.0
    for index in range(len(working)):
        delta = float(deltas[index]) if index < len(deltas) else 0.0
        if not math.isfinite(delta):
            delta = 0.0
        cumulative += delta
        total_delta += delta
        volume = float(working["volume"].iloc[index] or 0.0)
        ts = int(timestamps[index]) if timestamps is not None and index < len(timestamps) else 0
        bars.append(
            {
                "start": ts,
                "open": round_or_none(float(working["open"].iloc[index]), 8),
                "high": round_or_none(float(working["high"].iloc[index]), 8),
                "low": round_or_none(float(working["low"].iloc[index]), 8),
                "close": round_or_none(float(working["close"].iloc[index]), 8),
                "buy_volume": round(max(delta, 0.0), 6),
                "sell_volume": round(max(-delta, 0.0), 6),
                "volume": round(volume, 6),
                "delta": round(delta, 6),
                "cumulative_delta": round(cumulative, 6),
                "trades": 0,
                "poc": None,
                "imbalance_count": 0,
                "buy_imbalances": 0,
                "sell_imbalances": 0,
                "levels_truncated": 0,
                "levels": [],
            }
        )
    if max_bars > 0 and len(bars) > max_bars:
        bars = bars[-max_bars:]
    return {
        "available": bool(bars),
        "mode": "ohlcv_approx",
        "bucket_ms": int(bucket_ms),
        "imbalance_ratio": float(imbalance_ratio),
        "trades_used": 0,
        "trades_skipped": 0,
        "first_ts": bars[0]["start"] if bars else None,
        "last_ts": bars[-1]["start"] if bars else None,
        "buy_volume": 0.0,
        "sell_volume": 0.0,
        "delta": round(total_delta, 6),
        "bars": bars,
        "reason": None if bars else "没有可用于近似足迹的 K 线数据。",
        "disclaimer": FOOTPRINT_DISCLAIMER,
    }
