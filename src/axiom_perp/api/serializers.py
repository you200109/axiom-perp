"""Convert engine domain objects into the exact JSON shapes the UI expects."""

from __future__ import annotations

import math
from typing import Any

from ..analysis.engine import Analysis
from ..data.models import candles_to_records


TREND_MAP = {
    "up": "bullish",
    "up_weak": "bullish",
    "down": "bearish",
    "down_weak": "bearish",
    "range": "range",
    "ranging": "range",
    "bullish": "bullish",
    "bearish": "bearish",
}

REGIME_MAP = {
    "trending": "trend",
    "ranging": "range",
    "up": "trend",
    "down": "trend",
    "range": "range",
}

LIQUIDITY_BIAS_MAP = {
    "above": "上方流动性偏多",
    "below": "下方流动性偏多",
    "balanced": "流动性均衡",
    "unknown": "流动性未知",
}

FVG_STATUS_MAP = {
    "open": "open",
    "filled": "partial",
    "invalidated": "filled",
    "inverted": "inverted",
}


def _fvg_status(gap: Any, index: int) -> str:
    """Engine lifecycle -> UI lifecycle vocabulary."""
    return FVG_STATUS_MAP.get(gap.status_at(index), "open")



STRATEGY_NAMES = {
    "pb": "回踩突破 PB",
    "ifvg": "IFVG 反转",
    "smc": "SMC 结构反转",
    "ote": "OTE 黄金回调",
    "vp": "量价分布 VP",
}


def _signal_lifecycle(signal: Any, candles: Any, last_index: int, max_hold_bars: int) -> dict[str, Any]:
    """Compute signal outcome causally from bars *after* the signal bar (API layer only).

    ``Signal.to_dict()`` stays untouched so engine prefix-causality invariants hold.
    Statuses: active (未入场/最新信号), triggered (持仓跟踪中), tp (已止盈), sl (已止损), closed_time (到期平仓).
    """
    payload = signal.to_dict()
    stop = float(signal.stop)
    target = float(signal.take_profit)
    direction = 1.0 if signal.side == "long" else -1.0
    total_bars = len(candles)
    signal_index = int(signal.index)
    payload["bars_held"] = 0
    payload["exit_time"] = None
    payload["close_price"] = None
    payload["pnl_r"] = None

    if signal_index >= total_bars - 1 or stop <= 0 or target <= 0:
        payload["status"] = "active"
        return payload

    start_bar = signal_index + 1
    entry_price = float(candles["open"].iloc[start_bar])
    risk = abs(entry_price - stop)
    timestamps = candles["ts"].to_numpy(dtype="int64")
    highs = candles["high"].to_numpy(dtype="float64")
    lows = candles["low"].to_numpy(dtype="float64")
    closes = candles["close"].to_numpy(dtype="float64")

    for bar in range(start_bar, total_bars):
        held = bar - start_bar
        payload["bars_held"] = held
        bar_high = float(highs[bar])
        bar_low = float(lows[bar])
        stop_hit = bar_low <= stop if direction > 0 else bar_high >= stop
        target_hit = bar_high >= target if direction > 0 else bar_low <= target
        if stop_hit:
            payload["status"] = "sl"
            payload["exit_time"] = int(timestamps[bar])
            payload["close_price"] = round(stop, 8)
            payload["pnl_r"] = round(-abs(entry_price - stop) / risk, 3) if risk > 0 else -1.0
            return payload
        if target_hit:
            payload["status"] = "tp"
            payload["exit_time"] = int(timestamps[bar])
            payload["close_price"] = round(target, 8)
            payload["pnl_r"] = round(abs(target - entry_price) / risk, 3) if risk > 0 else 0.0
            return payload
        if held >= max(1, int(max_hold_bars)):
            close_price = float(closes[bar])
            payload["status"] = "closed_time"
            payload["exit_time"] = int(timestamps[bar])
            payload["close_price"] = round(close_price, 8)
            payload["pnl_r"] = round((close_price - entry_price) * direction / risk, 3) if risk > 0 else 0.0
            return payload

    last_close = float(closes[last_index])
    payload["status"] = "triggered"
    payload["close_price"] = round(last_close, 8)
    payload["pnl_r"] = round((last_close - entry_price) * direction / risk, 3) if risk > 0 else 0.0
    return payload


def _direction_summary(
    analysis: Analysis,
    signals: list[dict[str, Any]],
    stats: dict[str, Any],
    max_hold_bars: int,
) -> dict[str, Any]:
    """Actionable long / short / watch verdict with transparent Chinese reasons."""
    index = analysis.last_index
    candles = analysis.candles
    if candles is None or len(candles) == 0:
        # No bars at all: there is nothing to score.  ``last_index`` is 0 in that
        # case, so reading ``iloc[0]`` below would raise IndexError.
        return {
            "action": "watch",
            "label": "观望",
            "side": "",
            "confidence": 0.0,
            "strategy": "",
            "reference_entry": 0.0,
            "reference_stop": 0.0,
            "reference_target": 0.0,
            "signal_id": None,
            "reasons": ["暂无行情数据，无法给出方向判断。"],
        }
    step_ms = max(1, int(candles["ts"].iloc[min(1, index)]) - int(candles["ts"].iloc[0])) if len(candles) > 1 else 60_000
    last_ts = int(candles["ts"].iloc[index])
    latest = None
    for item in signals:
        age_bars = max(0, (last_ts - int(item["time"])) // step_ms)
        if item["status"] == "active" and age_bars <= 2:
            latest = item
            break

    trend = str(analysis.stats.get("trend", "range"))
    bias = float(analysis.stats.get("bias_score", 50.0))
    structure_trend = str(analysis.stats.get("structure_trend", "range"))
    reasons: list[str] = []
    action = "watch"
    label = "观望"
    ref_entry = ref_stop = ref_target = confidence = 0.0
    strategy = ""
    side = ""

    if latest is not None and latest["status"] == "active":
        # A fresh setup that has not yet hit TP/SL is directly actionable.
        action = "long" if latest["side"] == "long" else "short"
        label = "做多" if action == "long" else "做空"
        ref_entry = float(latest["entry"])
        ref_stop = float(latest["stop"])
        ref_target = float(latest["take_profit"])
        confidence = float(latest["confidence"])
        strategy = str(latest["strategy"])
        side = latest["side"]
        reasons.append(f"{STRATEGY_NAMES.get(strategy, strategy)}触发{label}信号，置信度 {confidence:.0f}/100")
        for reason in latest.get("reasons", [])[:3]:
            reasons.append(str(reason))
    else:
        # Directional bias from structure + EMA trend when no fresh unexecuted setup is pending.
        score = 0.0
        if trend in {"up", "up_weak"}:
            score += 30 if trend == "up" else 15
            reasons.append(f"均线趋势{'偏多' if trend == 'up' else '弱多'}")
        elif trend in {"down", "down_weak"}:
            score -= 30 if trend == "down" else 15
            reasons.append(f"均线趋势{'偏空' if trend == 'down' else '弱空'}")
        if structure_trend in {"bullish", "up"}:
            score += 25
            reasons.append("市场结构高点低点上移（偏多）")
        elif structure_trend in {"bearish", "down"}:
            score -= 25
            reasons.append("市场结构高点低点下移（偏空）")
        score += (bias - 50.0) * 0.6
        price = float(stats.get("price", 0.0))
        eq = float(analysis.premium_discount.get("equilibrium", 0.0))
        if eq and price:
            if price < eq and score > 0:
                reasons.append("价格位于均衡线下方（折价区，利于低吸）")
            elif price > eq and score < 0:
                reasons.append("价格位于均衡线上方（溢价区，利于高空）")

        open_triggered = next((item for item in signals if item["status"] == "triggered"), None)
        if abs(score) >= 22:
            action = "long" if score > 0 else "short"
            label = "做多" if action == "long" else "做空"
            confidence = round(min(92.0, 50.0 + abs(score) * 0.45), 1)
            side = action
            atr = max(1e-8, float(analysis.stats.get("atr", price * 0.005) or price * 0.005))
            if price > 0:
                # Use structure-aware reference bracket around live price.
                atr_stop = max(atr * 1.2, price * 0.003)
                ref_entry = round(price, 8)
                ref_stop = round(price - atr_stop if action == "long" else price + atr_stop, 8)
                ref_target = round(price + atr_stop * 2.5 if action == "long" else price - atr_stop * 2.5, 8)
            reasons.insert(0, f"当前结构偏向{'多头' if action == 'long' else '空头'}（强度 {abs(score):.0f}）")
            if open_triggered is not None:
                reasons.append(f"最近{('多单' if open_triggered['side'] == 'long' else '空单')}信号仍在持仓跟踪中")
        else:
            action = "watch"
            label = "观望"
            confidence = round(min(85.0, 45.0 + abs(score)), 1)
            reasons.insert(0, "多空结构分歧，暂未形成优势方向")
            if open_triggered is not None:
                reasons.append("上一笔信号尚未触发止盈/止损，等待其出场后再开新仓")
            else:
                reasons.append("等待价格触及关键流动性/订单块并出现确认信号")

    return {
        "action": action,
        "label": label,
        "side": side or ("long" if action == "long" else "short" if action == "short" else ""),
        "confidence": confidence,
        "strategy": strategy,
        "reference_entry": ref_entry,
        "reference_stop": ref_stop,
        "reference_target": ref_target,
        "signal_id": (latest or {}).get("id") if action != "watch" else None,
        "reasons": reasons[:5],
    }


def merge_forming_bar(
    records: list[list[float]], forming_bar: list[float] | None
) -> list[list[float]]:
    """Return chart candles with the still-forming bar as the last row.

    ``forming_bar`` is ``[ts, o, h, l, c, v]``. When its open time equals the
    last closed record's timestamp it replaces that record (the exchange has
    sealed the bar), when it is newer it is appended as the live last candle.
    Anything else (missing, malformed, older) leaves ``records`` untouched.
    """
    if not records or not forming_bar or len(forming_bar) < 6:
        return records
    try:
        ts = int(forming_bar[0])
        values = [float(value) for value in forming_bar[1:6]]
    except (TypeError, ValueError):
        return records
    if ts <= 0 or not all(math.isfinite(value) for value in values) or values[3] <= 0:
        return records
    row: list[float] = [ts, *values]
    last_ts = int(records[-1][0])
    if ts == last_ts:
        return [*records[:-1], row]
    if ts > last_ts:
        return [*records, row]
    return records


def dashboard_payload(
    analysis: Analysis,
    *,
    source: str,
    symbol: str,
    timeframe: str,
    generated_at: str,
    strategy_config: Any = None,
    ticker: dict[str, Any] | None = None,
    forming_bar: list[float] | None = None,
) -> dict[str, Any]:
    """Build the ``/api/dashboard`` response body."""
    index = analysis.last_index
    timestamps = (
        analysis.candles["ts"].to_numpy(dtype="int64").tolist()
        if analysis.candles is not None and len(analysis.candles)
        else []
    )
    stats = dict(analysis.stats or {})
    live_price = 0.0
    if ticker and float(ticker.get("last", 0.0) or 0.0) > 0:
        live_price = float(ticker["last"])
        stats["price"] = live_price
        stats["mark_price"] = float(ticker.get("mark_price", live_price) or live_price)
        stats["funding_rate"] = float(ticker.get("funding_rate", 0.0) or 0.0)
        if ticker.get("change_percentage") is not None:
            stats["change_pct"] = float(ticker["change_percentage"])
        if float(ticker.get("high_24h", 0.0) or 0.0) > 0:
            stats["high_24h"] = float(ticker["high_24h"])
        if float(ticker.get("low_24h", 0.0) or 0.0) > 0:
            stats["low_24h"] = float(ticker["low_24h"])
        if float(ticker.get("volume_24h", 0.0) or 0.0) > 0:
            stats["volume_24h"] = float(ticker["volume_24h"])
        stats["live_price_source"] = "exchange_ticker"
    stats["forming_bar"] = forming_bar
    stats["trend"] = TREND_MAP.get(str(stats.get("trend", "")), str(stats.get("trend", "range")))
    stats["regime"] = REGIME_MAP.get(
        str(stats.get("regime", "")), str(stats.get("regime", "range"))
    )
    stats["liquidity_bias"] = LIQUIDITY_BIAS_MAP.get(
        str(stats.get("liquidity_bias", "")), str(stats.get("liquidity_bias", "未知"))
    )
    stats["timeframe"] = timeframe
    stats.setdefault("bias_score", 0.0)
    stats.setdefault("equilibrium", 0.0)

    premium = analysis.premium_discount or {}
    ote = _active_ote(analysis)

    max_hold = int(getattr(strategy_config, "max_hold_bars", 72) or 72)
    ordered_raw = list(analysis.signals[-60:])[::-1]
    signal_items = [
        _signal_lifecycle(sig, analysis.candles, index, max_hold) for sig in ordered_raw
    ]
    direction = _direction_summary(analysis, signal_items, stats, max_hold)
    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "generated_at": generated_at,
        "source": source,
        "stats": stats,
        "candles": merge_forming_bar(candles_to_records(analysis.candles), forming_bar),
        "overlays": {
            "swings": [
                {"time": swing.ts, "price": swing.price, "kind": swing.kind}
                for swing in analysis.swings
            ],
            "structure": [
                {
                    "time": event.ts,
                    "price": event.price,
                    "kind": event.kind,
                    "side": event.side,
                }
                for event in analysis.structure
            ],
            "fvgs": [
                {
                    "id": gap.id,
                    "side": gap.effective_side_at(index),
                    "status": _fvg_status(gap, index),
                    "top": round(gap.top, 8),
                    "bottom": round(gap.bottom, 8),
                    "start_time": gap.ts,
                    "end_time": int(
                        timestamps[min(index, gap.filled_index if gap.filled_index is not None else index)]
                    )
                    if timestamps
                    else int(gap.ts),
                    "label": gap.label,
                    "volume_ratio": round(gap.volume_ratio, 3),
                }
                for gap in analysis.fvgs
            ],
            "order_blocks": [
                {
                    "id": block.id,
                    "side": block.side,
                    "top": round(block.top, 8),
                    "bottom": round(block.bottom, 8),
                    "start_time": block.ts,
                    "confirmed_time": block.ts,
                    "status": block.status_at(index),
                }
                for block in analysis.order_blocks
            ],
            "liquidity": [
                {
                    "price": round(level.price, 8),
                    "side": "buy" if level.side == "buy_side" else "sell",
                    "kind": level.kind,
                    "swept": level.swept,
                    "time": level.ts,
                    "touches": level.touches,
                }
                for level in analysis.liquidity
            ],
            "ote": ote,
            "premium_discount": {
                "equilibrium": round(float(premium.get("equilibrium", 0.0)), 8),
                "range_high": round(float(premium.get("range_high", 0.0)), 8),
                "range_low": round(float(premium.get("range_low", 0.0)), 8),
                "zone": premium.get("zone", "unknown"),
            },
            "volume_profile": _volume_profile_overlay(
                analysis, float(stats.get("price", 0.0) or 0.0)
            ),
            "delta": _delta_overlay(analysis),
        },
        "signals": signal_items,
        "direction": direction,
        "live_candle": forming_bar,
        "market_notes": list(analysis.notes),
    }


def _volume_profile_overlay(analysis: Analysis, price: float) -> dict[str, Any]:
    """Rolling OHLCV volume profile (POC / VAH / VAL) for the chart."""
    profile = analysis.volume_profile
    if profile is None or profile.poc <= 0:
        return {
            "available": False,
            "poc": 0.0,
            "vah": 0.0,
            "val": 0.0,
            "position": "unknown",
            "rows": [],
            "series": [],
        }
    if price > profile.vah:
        position = "above"
    elif price < profile.val:
        position = "below"
    else:
        position = "inside"
    return {
        "available": True,
        "poc": round(float(profile.poc), 8),
        "vah": round(float(profile.vah), 8),
        "val": round(float(profile.val), 8),
        "low": round(float(profile.low), 8),
        "high": round(float(profile.high), 8),
        "lookback": int(profile.lookback),
        "bins": int(profile.bins),
        "start_time": int(profile.start_ts),
        "end_time": int(profile.ts),
        "total_volume": round(float(profile.total_volume), 4),
        "value_area_pct": round(float(profile.value_area_pct), 4),
        "value_area_share": round(float(profile.value_area_share), 4),
        "position": position,
        "rows": [
            {
                "low": round(float(row.low), 8),
                "high": round(float(row.high), 8),
                "mid": round(float(row.mid), 8),
                "volume": round(float(row.volume), 4),
                "share": round(float(row.share), 5),
                "in_value_area": bool(row.in_value_area),
                "poc": bool(row.poc),
            }
            for row in profile.rows
        ],
        "series": [
            {
                "time": int(point.ts),
                "poc": round(float(point.poc), 8),
                "vah": round(float(point.vah), 8),
                "val": round(float(point.val), 8),
            }
            for point in analysis.volume_profile_series
        ],
    }


def _delta_overlay(analysis: Analysis) -> dict[str, Any]:
    """Per-bar delta proxy, cumulative delta and detected divergences."""
    timestamps = (
        analysis.candles["ts"].to_numpy(dtype="int64").tolist()
        if len(analysis.candles)
        else []
    )
    deltas = analysis.delta_series.tolist() if len(analysis.delta_series) else []
    cvd = analysis.cumulative_delta.tolist() if len(analysis.cumulative_delta) else []
    count = min(len(timestamps), len(deltas), len(cvd))
    series = [
        {
            "time": int(timestamps[i]),
            "delta": round(float(deltas[i]), 4),
            "cumulative": round(float(cvd[i]), 4),
        }
        for i in range(count)
    ]
    divergences = [
        {
            "time": int(divergence.ts),
            "side": divergence.side,
            "price": round(float(divergence.price), 8),
            "prev_price": round(float(divergence.prev_price), 8),
            "pivot_time": int(timestamps[divergence.pivot_index])
            if 0 <= divergence.pivot_index < len(timestamps)
            else 0,
            "pivot_index": int(divergence.pivot_index),
            "strength": round(float(divergence.strength), 4),
        }
        for divergence in analysis.delta_divergences
    ]
    return {
        "available": count > 0,
        "series": series,
        "last": round(float(deltas[-1]), 4) if deltas else 0.0,
        "cumulative": round(float(cvd[-1]), 4) if cvd else 0.0,
        "divergences": divergences,
        "latest_divergence": divergences[-1] if divergences else None,
    }


def _active_ote(analysis: Analysis) -> dict[str, Any]:
    """The UI shows a single OTE zone - prefer the active one, else the latest."""
    candidates = [zone for zone in (analysis.ote_bullish, analysis.ote_bearish) if zone]
    if not candidates:
        return {
            "active": False,
            "side": None,
            "low": 0.0,
            "high": 0.0,
            "start_time": 0,
            "end_time": 0,
        }
    active = [zone for zone in candidates if zone.active]
    zone = active[0] if active else candidates[-1]
    return {
        "active": bool(zone.active),
        "side": zone.side,
        "low": round(zone.low, 8),
        "high": round(zone.high, 8),
        "start_time": zone.start_ts,
        "end_time": zone.end_ts,
        "equilibrium": round(zone.equilibrium, 8),
    }
