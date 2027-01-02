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


def _default_execution_costs() -> tuple[float, float]:
    """(fee_bps, slippage_bps) from loaded settings (read fresh so settings changes apply)."""
    try:
        from ..config import load_settings

        ex = load_settings().execution
        return float(ex.fee_bps), float(ex.slippage_bps)
    except Exception:  # pragma: no cover - settings unavailable fallback
        return 0.0, 0.0


def _signal_lifecycle(
    signal: Any,
    candles: Any,
    last_index: int,
    max_hold_bars: int,
    *,
    break_even_after_r: float = 1.0,
    trailing_stop_atr: float = 3.0,
    fee_bps: float = 0.0,
    slippage_bps: float = 0.0,
    atr_series: Any = None,
) -> dict[str, Any]:
    """Replay one signal's position outcome causally using BacktestEngine's exact rules.

    Aligned with ``backtest/engine.py``:
    - Market signals (``entry_type == "market"``, all current SMC families) fill at the
      **next bar's open plus adverse slippage**; the entry bar's high/low is evaluated
      for exit on that same bar.
    - Exit priority inside a bar: stop (initial / break-even / trailing, whichever is
      active ``current_stop``) first — conservative when TP and SL touch on the same bar,
      then limit target (filled at exact ``take_profit`` without exit slippage), then
      break-even move (``break_even_after_r``), then ATR trailing (anchored on best price
      seen since entry, using ATR(14) at the entry bar), then ``max_hold_bars`` timeout.
      Break-even and trailing updates therefore only affect *subsequent* bars, matching
      BacktestEngine step 2 ordering.
    - Gap through stop fills at ``bar_open`` (worse than stop) with exit slippage.
    - ``pnl_r`` is net of fee/slippage per unit divided by the **fixed initial** risk
      distance ``abs(fill_price - initial_stop)`` (never the moved stop). ``gross_r``
      is reported alongside for reference.

    Statuses:
      ``active`` (signal bar is the latest closed bar, not yet filled -> 待入场),
      ``pending`` (limit order placed but entry price not yet touched -> 待入场),
      ``triggered`` (filled and still open -> 持仓中),
      ``tp`` (target reached), ``sl`` (initial stop hit before break-even/trailing),
      ``closed_time`` (break-even / trailing / max-hold exit; see ``exit_reason``),
      ``expired`` (unfilled limit expired or invalid bracket).
    ``entry`` remains ``Signal.entry`` (signal-bar reference price); ``fill_price``
    and ``entry_price`` hold the actual fill price once entered (``None`` before).
    """
    from ..analysis.indicators import wilder_atr

    payload = signal.to_dict()
    stop = float(signal.stop)
    target = float(signal.take_profit)
    ref_entry = float(signal.entry)
    direction = 1.0 if signal.side == "long" else -1.0
    total_bars = len(candles)
    signal_index = int(signal.index)
    end_index = max(0, min(int(last_index), total_bars - 1))
    max_hold = int(max_hold_bars)
    be_after_r = float(break_even_after_r or 0.0)
    trail_mult = float(trailing_stop_atr or 0.0)
    fee_rate = max(0.0, float(fee_bps or 0.0)) / 10_000.0
    slip_rate = max(0.0, float(slippage_bps or 0.0)) / 10_000.0

    payload["signal_entry"] = round(ref_entry, 8)
    payload["initial_stop"] = round(stop, 8)
    payload["current_stop"] = round(stop, 8)
    payload["fill_price"] = None
    payload["entry_price"] = None
    payload["bars_held"] = 0
    payload["exit_time"] = None
    payload["close_price"] = None
    payload["exit_reason"] = None
    payload["pnl_r"] = None
    payload["gross_r"] = None
    payload["risk_distance"] = None

    if total_bars == 0 or signal_index < 0 or signal_index > end_index:
        payload["status"] = "active" if signal_index >= end_index else "expired"
        return payload

    timestamps = candles["ts"].to_numpy(dtype="int64")
    opens = candles["open"].to_numpy(dtype="float64")
    highs = candles["high"].to_numpy(dtype="float64")
    lows = candles["low"].to_numpy(dtype="float64")
    closes = candles["close"].to_numpy(dtype="float64")
    entry_type = str(getattr(signal, "entry_type", "market") or "market")

    if stop <= 0 or target <= 0:
        payload["status"] = "expired"
        payload["exit_reason"] = "invalid"
        return payload

    if atr_series is None and trail_mult > 0 and total_bars > 0:
        atr_series = wilder_atr(highs, lows, closes, 14)

    # Locate fill bar (mirrors BacktestEngine: queued on signal bar, market fill next open).
    start_bar = signal_index + 1
    entry_bar = -1
    entry_price = ref_entry
    if entry_type == "market":
        if start_bar <= end_index:
            entry_bar = start_bar
            raw_open = float(opens[entry_bar])
            entry_price = raw_open * (1.0 + slip_rate) if direction > 0 else raw_open * (1.0 - slip_rate)
    else:
        # Limit-order entry (defensive support): fills only when price touches signal.entry
        # within the entry-validity window, otherwise stays pending / expires.
        limit_window = max(2, min(max_hold if max_hold > 0 else 12, 24))
        limit_end = min(end_index, signal_index + limit_window)
        for bar in range(start_bar, limit_end + 1):
            touched = float(lows[bar]) <= ref_entry if direction > 0 else float(highs[bar]) >= ref_entry
            if touched:
                entry_bar = bar
                entry_price = ref_entry
                break
        if entry_bar < 0:
            payload["bars_held"] = max(0, end_index - signal_index)
            if end_index >= signal_index + limit_window:
                payload["status"] = "expired"
                payload["exit_reason"] = "unfilled"
            else:
                payload["status"] = "pending"
            return payload

    if entry_bar < 0:
        payload["status"] = "active"
        return payload

    risk = abs(entry_price - stop)
    risk_safe = max(risk, abs(stop) * 1e-8, 1e-12)
    payload["risk_distance"] = round(risk, 8) if risk > 0 else 0.0
    payload["fill_price"] = round(entry_price, 8)
    payload["entry_price"] = round(entry_price, 8)

    def _exit_fill(reference_price: float) -> float:
        return reference_price * (1.0 - slip_rate) if direction > 0 else reference_price * (1.0 + slip_rate)

    def _finish(bar: int, fill_px: float, status: str, reason: str) -> dict[str, Any]:
        gross_per_unit = (fill_px - entry_price) * direction
        fee_per_unit = (entry_price + fill_px) * fee_rate
        net_per_unit = gross_per_unit - fee_per_unit
        payload["status"] = status
        payload["exit_time"] = int(timestamps[bar])
        payload["close_price"] = round(fill_px, 8)
        payload["exit_reason"] = reason
        payload["bars_held"] = bar - entry_bar
        payload["current_stop"] = round(current_stop, 8)
        payload["pnl_r"] = round(net_per_unit / risk_safe, 3)
        payload["gross_r"] = round(gross_per_unit / risk_safe, 3)
        return payload

    current_stop = stop
    max_favorable = 0.0
    trailing_atr_val = 0.0
    if trail_mult > 0 and atr_series is not None and entry_bar < len(atr_series):
        candidate_atr = float(atr_series[entry_bar])
        if candidate_atr == candidate_atr and candidate_atr > 0:  # NaN check
            trailing_atr_val = candidate_atr

    last_bar = end_index
    if max_hold > 0:
        last_bar = min(end_index, entry_bar + max_hold)

    for bar in range(entry_bar, last_bar + 1):
        bar_open = float(opens[bar])
        bar_high = float(highs[bar])
        bar_low = float(lows[bar])
        bar_close = float(closes[bar])

        # 1) Exits evaluated with the stop active coming into this bar (TP/SL same bar -> SL wins).
        stop_hit = bar_low <= current_stop if direction > 0 else bar_high >= current_stop
        target_hit = bar_high >= target if direction > 0 else bar_low <= target
        if stop_hit:
            ref_stop = min(bar_open, current_stop) if direction > 0 else max(bar_open, current_stop)
            exit_px = _exit_fill(ref_stop)
            eps = abs(entry_price) * 1e-9
            if abs(current_stop - stop) <= max(1e-12, abs(stop) * 1e-12):
                status, reason = "sl", "stop"
            elif abs(current_stop - entry_price) <= eps:
                status, reason = "closed_time", "breakeven"
            elif (direction > 0 and current_stop > entry_price) or (
                direction < 0 and current_stop < entry_price
            ):
                status, reason = "closed_time", "trailing"
            else:
                # Tightened from initial stop by trailing but still below break-even.
                status, reason = "sl", "trailing"
            return _finish(bar, exit_px, status, reason)
        if target_hit:
            return _finish(bar, target, "tp", "target")

        # 2) Break-even then ATR trailing — applies to subsequent bars, exactly as backtest.
        if risk > 0 and be_after_r > 0:
            move = be_after_r * risk
            favorable = (bar_high - entry_price) if direction > 0 else (entry_price - bar_low)
            if favorable >= move:
                if direction > 0:
                    current_stop = max(current_stop, entry_price)
                else:
                    current_stop = min(current_stop, entry_price)

        if trail_mult > 0 and trailing_atr_val > 0:
            best = max_favorable if max_favorable > 0 else entry_price
            if (direction > 0 and bar_high > best) or (direction < 0 and bar_low < best):
                best = bar_high if direction > 0 else bar_low
            max_favorable = best
            if direction > 0:
                candidate = best - trail_mult * trailing_atr_val
                if candidate > current_stop and (target <= 0 or candidate < target):
                    current_stop = candidate
            else:
                candidate = best + trail_mult * trailing_atr_val
                if candidate < current_stop and (target <= 0 or candidate > target):
                    current_stop = candidate

        # 3) Time stop (BacktestEngine closes when held >= max_hold_bars).
        held = bar - entry_bar
        payload["bars_held"] = held
        payload["current_stop"] = round(current_stop, 8)
        if max_hold > 0 and held >= max_hold:
            return _finish(bar, _exit_fill(bar_close), "closed_time", "time_stop")

    # Still open at the last evaluated bar.
    last_close = float(closes[end_index])
    gross_per_unit = (last_close - entry_price) * direction
    fee_per_unit = (entry_price + last_close) * fee_rate
    payload["status"] = "triggered"
    payload["exit_time"] = None
    payload["close_price"] = round(last_close, 8)
    payload["exit_reason"] = None
    payload["bars_held"] = end_index - entry_bar
    payload["current_stop"] = round(current_stop, 8)
    payload["pnl_r"] = round((gross_per_unit - fee_per_unit) / risk_safe, 3)
    payload["gross_r"] = round(gross_per_unit / risk_safe, 3)
    return payload


def _direction_summary(
    analysis: Analysis,
    signals: list[dict[str, Any]],
    stats: dict[str, Any],
    max_hold_bars: int,
) -> dict[str, Any]:
    """Separate actionable strategy signals from non-actionable structure bias.

    Contract (UI & consumers rely on this distinction):
    - ``action == "long"`` / ``"short"`` (``kind == "signal"``, ``label == "做多"`` / ``"做空"``)
      is emitted **only** when a genuine strategy signal fired within the last 2 bars
      and has not yet filled (``status in {"active", "pending"}``). Its ``confidence``
      and ``signal_id`` come straight from that signal, and ``reference_entry/stop/target``
      are that signal's own levels.
    - With no fresh unexecuted signal, ``action`` is **always** ``"watch"``, ``signal_id``
      is ``None``, ``reference_*`` are ``0.0`` and ``confidence`` is ``0.0`` — never a
      fabricated order or fake confidence. Background structure leaning is reported
      separately via ``bias_hint`` / ``bias_label`` / ``market_bias`` / ``bias_text``
      (``"偏多观察"`` / ``"偏空观察"`` / ``"多空分歧观望"``) and ``structure_score``
      (0-100 structural confluence score, explicitly *not* a win probability).
    - Structure bias never mixes EMA points and SMC points additively against each other
      (the old ±30 EMA + ±25 structure + bias_score soup cancelled into noise): SMC
      structure leads, EMA confirms or flags divergence, liquidity sweeps add trigger
      evidence, and premium/discount position filters chasing extended prices.
    """
    index = analysis.last_index
    candles = analysis.candles
    raw_stats = analysis.stats or {}
    base_bias_score = round(float(raw_stats.get("bias_score", stats.get("bias_score", 50.0)) or 50.0), 1)
    if candles is None or len(candles) == 0:
        return {
            "kind": "none",
            "action": "watch",
            "label": "观望",
            "side": "",
            "confidence": 0.0,
            "strategy": "",
            "reference_entry": 0.0,
            "reference_stop": 0.0,
            "reference_target": 0.0,
            "signal_id": None,
            "bias_hint": "neutral",
            "market_bias": "neutral",
            "bias_label": "暂无数据",
            "bias_text": "暂无数据",
            "structure_score": 0.0,
            "bias_score": base_bias_score,
            "reasons": ["暂无行情数据，无法给出方向判断。"],
        }

    step_ms = (
        max(1, int(candles["ts"].iloc[1]) - int(candles["ts"].iloc[0]))
        if len(candles) > 1
        else 60_000
    )
    last_ts = int(candles["ts"].iloc[min(index, len(candles) - 1)])

    # Pick the freshest genuine, still-unfilled signal (highest confidence on ties).
    fresh_candidates: list[tuple[float, int, dict[str, Any]]] = []
    for item in signals:
        if item.get("status") not in ("active", "pending"):
            continue
        age_bars = max(0, (last_ts - int(item["time"])) // step_ms)
        if age_bars <= 2:
            fresh_candidates.append((float(item.get("confidence", 0.0)), -age_bars, item))
    latest: dict[str, Any] | None = None
    if fresh_candidates:
        latest = max(fresh_candidates, key=lambda t: (t[0], t[1]))[2]

    # Structure / EMA / position / regime context (read raw engine stats, never TREND_MAP output).
    eng_trend = str(raw_stats.get("trend", "range"))
    ema_fast = float(raw_stats.get("ema_fast", 0.0) or 0.0)
    ema_slow = float(raw_stats.get("ema_slow", 0.0) or 0.0)
    structure_trend = str(raw_stats.get("structure_trend", "neutral"))
    regime = str(raw_stats.get("regime", "ranging"))
    atr = float(raw_stats.get("atr", 0.0) or 0.0)
    last_close = float(candles["close"].iloc[min(index, len(candles) - 1)])
    price = float(stats.get("price", 0.0) or 0.0) or last_close

    premium = analysis.premium_discount or {}
    rh = float(premium.get("range_high", 0.0) or 0.0)
    rl = float(premium.get("range_low", 0.0) or 0.0)
    eq = float(premium.get("equilibrium", 0.0) or 0.0)
    pos_in_range = (price - rl) / (rh - rl) if rh > rl else 0.5
    pos_in_range = max(-0.5, min(1.5, pos_in_range))
    zone = str(premium.get("zone", "unknown")) if (rh > rl) else "unknown"

    # Confirmed swing sequence direction (HH/HL vs LH/LL) using only swings known by `index`.
    highs_seq = [s.price for s in analysis.swings if s.kind == "high" and s.confirmed_index <= index][-2:]
    lows_seq = [s.price for s in analysis.swings if s.kind == "low" and s.confirmed_index <= index][-2:]
    hh_hl = len(highs_seq) == 2 and highs_seq[1] > highs_seq[0] and len(lows_seq) == 2 and lows_seq[1] > lows_seq[0]
    lh_ll = len(highs_seq) == 2 and highs_seq[1] < highs_seq[0] and len(lows_seq) == 2 and lows_seq[1] < lows_seq[0]

    ema_dir = 1 if ema_fast > ema_slow > 0 else (-1 if ema_fast < ema_slow and ema_fast > 0 else 0)
    struct_dir = 1 if structure_trend == "bullish" else (-1 if structure_trend == "bearish" else 0)

    last_event = analysis.structure[-1] if analysis.structure else None
    ev_age = (last_ts - int(last_event.ts)) // step_ms if last_event is not None else 999
    recent_sweeps = []
    for sw in analysis.sweeps:
        sw_idx = int(sw.get("index", -1))
        if sw_idx <= index and index - sw_idx <= 12:
            recent_sweeps.append(sw)
    last_sweep = recent_sweeps[-1] if recent_sweeps else None
    sw_dir = 0
    if last_sweep is not None and index - int(last_sweep["index"]) <= 8:
        sw_dir = 1 if last_sweep["side"] == "bullish" else -1

    score = 0.0
    bias_reasons: list[str] = []
    # 1) SMC structure leads (+/-2)
    if struct_dir != 0:
        score += 2.0 * struct_dir
        bias_reasons.append("SMC 结构偏多（高点低点上移）" if struct_dir > 0 else "SMC 结构偏空（高点低点下移）")
    else:
        bias_reasons.append("SMC 结构中性（未形成明确高低点突破）")

    # 2) Confirmed swing sequence (only counted when not contradicting structure)
    if hh_hl and struct_dir >= 0:
        score += 1.0
        bias_reasons.append("摆动高低点呈 HH/HL 抬升")
    elif lh_ll and struct_dir <= 0:
        score -= 1.0
        bias_reasons.append("摆动高低点呈 LH/LL 下移")

    # 3) EMA confirmation or divergence flag (never add EMA against structure)
    aligned_ema = struct_dir != 0 and ema_dir == struct_dir
    divergent_ema = struct_dir != 0 and ema_dir == -struct_dir
    if ema_dir != 0 and struct_dir == 0:
        # EMA alone with neutral structure gets at most +/-0.5 (weak background, not a trigger).
        score += 0.5 * ema_dir
        bias_reasons.append("均线偏多但 SMC 结构未确认（弱参考）" if ema_dir > 0 else "均线偏空但 SMC 结构未确认（弱参考）")
    elif aligned_ema:
        score += 1.0 * ema_dir
        bias_reasons.append("EMA21/55 与 SMC 结构同向共振")
    elif divergent_ema:
        bias_reasons.append(
            "均线与 SMC 结构方向背离（均线偏多但结构偏空）" if ema_dir > 0 else "均线与 SMC 结构方向背离（均线偏空但结构偏多）"
        )

    # 4) Liquidity sweep trigger (+/-1), only in the sweep's direction
    if sw_dir != 0:
        if struct_dir == 0 or sw_dir == struct_dir:
            score += 1.0 * sw_dir
            bias_reasons.append("近期扫下方流动性收回（偏多触发线索）" if sw_dir > 0 else "近期扫上方流动性收回（偏空触发线索）")
        else:
            bias_reasons.append("近期出现反向流动性扫单，需防假突破/反抽")

    # 5) Premium/discount position (favors trading from the right side of equilibrium)
    if rh > rl:
        if zone == "discount":
            if score > 0:
                score += 0.5
                bias_reasons.append(f"价格位于折价区（区间位置 {pos_in_range * 100:.0f}%），回调低吸位置有利")
            elif score < 0:
                bias_reasons.append(f"偏空但价格已在折价低位（区间位置 {pos_in_range * 100:.0f}%），追空位置不利")
        elif zone == "premium":
            if score < 0:
                score -= 0.5
                bias_reasons.append(f"价格位于溢价区（区间位置 {pos_in_range * 100:.0f}%），反弹高空位置有利")
            elif score > 0:
                bias_reasons.append(f"偏多但价格已在溢价高位（区间位置 {pos_in_range * 100:.0f}%），追多位置不利")

    structure_score = round(max(0.0, min(100.0, 50.0 + score * 10.0)), 1)

    bias_hint = "neutral"
    if score >= 3.0:
        bias_hint = "long"
    elif score <= -3.0:
        bias_hint = "short"

    # Chase / divergence guardrails for the *reference bias* (still never flips `action` off watch).
    bias_caution = ""
    if bias_hint == "long" and pos_in_range > 0.85 and atr > 0 and price > ema_fast + 1.5 * atr:
        bias_caution = "（价格短线偏离均线较大且处区间高位，不宜追高，等回踩）"
    elif bias_hint == "short" and pos_in_range < 0.15 and atr > 0 and price < ema_fast - 1.5 * atr:
        bias_caution = "（价格短线偏离均线较大且处区间低位，不宜追空，等反抽）"
    if bias_caution and bias_hint in ("long", "short"):
        # Extreme chase zone downgrades directional leaning to watch-biased caution.
        pass

    if bias_hint == "long":
        bias_label = "偏多背景"
        bias_text = f"偏多观察{bias_caution}" if bias_caution else "偏多观察（结构背景，非买卖信号）"
    elif bias_hint == "short":
        bias_label = "偏空背景"
        bias_text = f"偏空观察{bias_caution}" if bias_caution else "偏空观察（结构背景，非买卖信号）"
    elif divergent_ema or abs(score) >= 1.0:
        bias_label = "多空分歧"
        bias_text = "多空分歧观望"
    else:
        bias_label = "震荡均衡"
        bias_text = "震荡观望（区间中部无位置优势）"

    regime_cn = "趋势市" if regime == "trending" else "震荡市"
    reasons: list[str]
    if latest is not None:
        action = "long" if latest["side"] == "long" else "short"
        label = "做多" if action == "long" else "做空"
        confidence = float(latest["confidence"])
        strategy = str(latest["strategy"])
        side = action
        ref_entry = float(latest["entry"])
        ref_stop = float(latest["stop"])
        ref_target = float(latest["take_profit"])
        age_bars = max(0, (last_ts - int(latest["time"])) // step_ms)
        status_note = "待下一根开盘入场" if latest.get("status") == "active" else "挂单待入场"
        reasons = [
            f"{STRATEGY_NAMES.get(strategy, strategy)}真实触发{label}信号（置信度 {confidence:.0f}/100，信号后第 {age_bars} 根，{status_note}）",
            f"背景参考：{bias_text} · {regime_cn}",
        ]
        for r in latest.get("reasons", [])[:3]:
            reasons.append(str(r))
        kind = "signal"
    else:
        action = "watch"
        if bias_hint == "long":
            label = "偏多观察"
        elif bias_hint == "short":
            label = "偏空观察"
        elif bias_label == "多空分歧":
            label = "多空分歧观望"
        else:
            label = "观望"
        confidence = 0.0
        strategy = ""
        side = ""
        ref_entry = ref_stop = ref_target = 0.0
        kind = "structure_bias"
        reasons = [f"当前无新鲜未成交策略信号，不给买卖指令。{bias_text}（结构一致度 {structure_score:.0f}/100，仅参考）"]
        reasons.extend(bias_reasons[:2])
        open_triggered = next((item for item in signals if item.get("status") == "triggered"), None)
        if open_triggered is not None:
            side_cn = "多" if open_triggered["side"] == "long" else "空"
            pr = open_triggered.get("pnl_r")
            pr_txt = f"，浮动 {pr:+.2f}R" if isinstance(pr, (int, float)) else ""
            reasons.append(f"最近一笔{side_cn}单真实信号仍在持仓跟踪中{pr_txt}，不是新开仓指令")
        reasons.append("等待价格到达关键位置并由策略触发完整共振信号后再行动")

    return {
        "kind": kind,
        "action": action,
        "label": label,
        "side": side,
        "confidence": confidence,
        "strategy": strategy,
        "reference_entry": ref_entry,
        "reference_stop": ref_stop,
        "reference_target": ref_target,
        "signal_id": str(latest["id"]) if (latest is not None and action != "watch") else None,
        "bias_hint": bias_hint,
        "market_bias": bias_hint,
        "bias_label": bias_label,
        "bias_text": bias_text,
        "structure_score": structure_score,
        "bias_score": base_bias_score,
        "pos_in_range": round(pos_in_range, 3),
        "regime": regime,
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
    be_after_r = float(getattr(strategy_config, "break_even_after_r", 1.0) or 0.0)
    trail_atr = float(getattr(strategy_config, "trailing_stop_atr", 3.0) or 0.0)
    fee_bps, slip_bps = _default_execution_costs()
    ordered_raw = list(analysis.signals[-60:])[::-1]
    signal_items = [
        _signal_lifecycle(
            sig,
            analysis.candles,
            index,
            max_hold,
            break_even_after_r=be_after_r,
            trailing_stop_atr=trail_atr,
            fee_bps=fee_bps,
            slippage_bps=slip_bps,
            atr_series=analysis.atr_series if len(analysis.atr_series) == len(analysis.candles) else None,
        )
        for sig in ordered_raw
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
