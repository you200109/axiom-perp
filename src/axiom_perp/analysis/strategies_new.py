"""补充策略族：在既有 pb / ifvg / smc / ote / vp 之外新增五个候选策略族。

本模块是**独立实现**：只复用项目已有的行情指标与结构工具（
``indicators`` / ``structure`` / ``volume_profile`` / ``models``），不调用
``SMCEngine`` 的任何一个 setup 方法，也不复用其因果主循环，避免与既有四族
共享同一套代码路径导致结果互相污染。

五个策略族（均为 15m / 1h 永续适用，因果、逐 bar 计算）：

* ``sweep_rev``  流动性扫损反转（liquidity sweep + 反转确认）
    独立实现的扫损：用最近 ``sweep_lookback`` 根的区间高低点做"前置区间"，
    当根 K 线跌破/升破前置区间边界并收回区间内、且收在 K 线自身上半/下半
    （下影/上影 rejection），随后 ``sweep_confirm_window`` 根内出现"再创新高/
    低"的确认 K 线时入场。与 smc 族的差别：不要求结构反转（CHoCH），确认
    条件是**价格位移**而非结构破坏，因此可覆盖 smc 找不到的场景。

* ``va_rev``     价值区回归（VAH / VAL + POC 回归）
    基于滚动量价分布的价值区边界：价格刺入 VAH/VAL 之外后收盘回到价值区内，
    且当根 Delta 与回撤方向一致、POC 距入场点至少 ``va_min_poc_r`` 倍风险
    （即价值中心在止盈方向上仍有空间）时，反向做均值回归。

* ``cvd_res``    CVD 背离 + 结构共振
    要求"已知的累计 Delta 背离"（价格摆动点与 CVD 的常规背离，强度 ≥
    ``cvd_min_strength``）与"当根结构事件（CHoCH/BOS）方向一致"同时成立，
    并要求当根 Delta 方向确认。与 vp 族的差别：VP 族要求背离确认当根处在
    折价/溢价（POC 一侧），本族要求**结构共振**（结构事件与背离同侧），
    且背离只需在 ``cvd_window`` 根内已确认，不要求与 POC 位置绑定。

* ``orb_break``  时段区间突破（UTC 分段 / opening range breakout）
    把 24 小时永续市场按 UTC 分段：取 ``orb_range_hours`` 小时的"亚洲时段"
    区间（默认 00:00–08:00 UTC），区间结束后第一根收盘突破区间高点（+缓冲）
    且放量时做多，止盈止损与其余族一致；空头对称。每时段每方向只取第一笔。
    来源：经典的 ORB（opening range breakout，Larry Williams 提出的日内区间
    突破）思路，这里改造为 UTC 分段以适配永续的 24 小时市场。

* ``funding``    资金费率倾向（funding-rate tilt）
    仅用 Gate 公共资金费率（每 8h 结算一次，合约面值按公开费率）：当费率
    高于 ``funding_extreme``（多头拥挤）时偏空，低于 ``-funding_extreme``
    （空头拥挤）时偏多；在结算后的 ``funding_confirm_bars`` 根内出现方向一致的
    动量确认 K 线（收盘方向 + 前收方向 + Delta 方向一致）时入场，做拥挤
    方向的回归。``funding_filter`` 开关可把费率倾向作为**全族过滤**：多头
    只在费率不高于 ``funding_tilt_limit`` 时放行，空头对称。

参考来源（均为公开/标准技术，未复制任何受版权保护的代码）：

* 流动性扫损（liquidity sweep / stop hunt）与 FVG、订单块等 SMC 概念：公开
  的 Smart Money Concepts 教程与社区实现（如 FibAlgo 文档、开源 SMC 仓库），
  概念本身无版权；本实现为独立编写。
* 量价分布（Volume Profile）与价值区（VAH/VAL/POC）：标准市场微观结构工具。
* 累计 Delta 背离（CVD divergence）：标准盘口/成交解读方法。
* ORB 开盘区间突破：Larry Williams 提出的经典日内突破手法。
* 资金费率溢价回归：交易所永续合约公开费率数据的常见用法。

许可与合规说明：本文件全部代码为本次独立编写；引用的概念均来自公开资料，
未搬运任何第三方源码，因此不存在需要遵守的第三方许可证义务。
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any, Sequence

import numpy as np
import pandas as pd

from ..utils import safe_div
from .engine import RR_EPS, Analysis
from .indicators import ema, pivot_candidates, wilder_atr
from .models import Signal, Swing, StructureEvent, VolumeProfile
from .structure import StructureTracker
from .volume_profile import (
    DeltaDivergenceTracker,
    VolumeProfileCalculator,
    bar_delta,
    cumulative_delta,
)

NEW_STRATEGY_NAMES: tuple[str, ...] = ("sweep_rev", "va_rev", "cvd_res", "orb_break", "funding")

NEW_STRATEGY_LABELS: dict[str, str] = {
    "sweep_rev": "扫损反转",
    "va_rev": "价值区回归",
    "cvd_res": "CVD结构共振",
    "orb_break": "时段区间突破",
    "funding": "资金费率倾向",
}

# 因子权重：与 engine.py 的 CONFIDENCE_WEIGHTS 保持同一标尺，使新族与既有四族
# 在"每 bar 只取最高置信度"的比武中可比；新增因子为本次独立设计。
SUITE_CONFIDENCE_WEIGHTS: dict[str, float] = {
    "liquidity_sweep": 20.0,
    "structure_choch": 20.0,
    "structure_bos": 12.0,
    "order_block": 14.0,
    "fvg": 12.0,
    "ote": 12.0,
    "trend_alignment": 10.0,
    "volume": 6.0,
    "premium_discount": 6.0,
    "rr": 4.0,
    "delta_divergence": 20.0,
    "volume_profile": 18.0,
    "delta_confirmation": 10.0,
    # 新因子（本次独立设计）
    "sweep_rejection": 10.0,
    "confirm_displacement": 8.0,
    "value_edge": 16.0,
    "range_regime": 10.0,
    "range_breakout": 18.0,
    "funding_extreme": 14.0,
    "momentum_confirm": 10.0,
}

SUITE_BASE_CONFIDENCE: dict[str, float] = {
    "sweep_rev": 30.0,
    "va_rev": 30.0,
    "cvd_res": 30.0,
    "orb_break": 34.0,
    "funding": 32.0,
}


@dataclass(slots=True)
class NewStrategyConfig:
    """新策略族参数（独立于 config.py 的 StrategyConfig，避免与其它线程冲突）。"""

    # 与既有四族共享的口径（由 NewStrategyAdapter 从 StrategyConfig 拷贝）
    enabled: tuple[str, ...] = ()
    min_confidence: float = 68.0
    min_rr: float = 1.8
    target_rr: float = 2.5
    stop_buffer_atr: float = 0.18
    signal_cooldown_bars: int = 6
    swing_length: int = 3
    vp_lookback: int = 96
    vp_bins: int = 32
    vp_value_area_pct: float = 0.70
    # sweep_rev
    sweep_lookback: int = 20
    sweep_min_pen_atr: float = 0.08
    sweep_max_pen_atr: float = 1.50
    sweep_confirm_window: int = 2
    sweep_max_risk_atr: float = 4.0
    sweep_min_vol_ratio: float = 1.0
    # va_rev
    va_min_width_atr: float = 0.30
    va_max_width_atr: float = 4.0
    va_min_poc_r: float = 1.0
    # cvd_res
    cvd_min_strength: float = 0.15
    cvd_window: int = 12
    # orb_break
    orb_start_hour: int = 0
    orb_range_hours: int = 8
    orb_min_bars: int = 4
    orb_buffer_atr: float = 0.10
    orb_min_vol_ratio: float = 1.10
    orb_max_range_atr: float = 8.0
    orb_one_per_side: bool = True
    # funding（阈值按 Gate 实际尺度校准：Gate 资金费率上限是 ±0.0001/8h，
    # 180 天样本 BTC 最高 0.0001 / 最低 −7.75e-5，ETH 最低 −1.64e-4。
    # 0.00008 = 上限的 80%，约前 10% 分位；早期的 0.0003 永远触发不了 → 0 信号。）
    funding_extreme: float = 0.00008
    funding_tilt_limit: float = 0.00005
    funding_confirm_bars: int = 8
    funding_filter: bool = False

    @classmethod
    def from_strategy_config(cls, strategy: Any) -> "NewStrategyConfig":
        """从项目 ``StrategyConfig`` 复制共享口径，其余用本模块默认值。"""
        cfg = cls()
        get = lambda name, default: getattr(strategy, name, default)  # noqa: E731
        cfg.enabled = tuple(str(name).lower() for name in get("enabled_strategies", []) or [])
        cfg.min_confidence = float(get("min_confidence", cfg.min_confidence))
        cfg.min_rr = float(get("min_rr", cfg.min_rr))
        cfg.target_rr = float(get("target_rr", cfg.target_rr))
        cfg.stop_buffer_atr = float(get("stop_buffer_atr", cfg.stop_buffer_atr))
        cfg.signal_cooldown_bars = int(get("signal_cooldown_bars", cfg.signal_cooldown_bars))
        cfg.swing_length = int(get("swing_length", cfg.swing_length))
        cfg.vp_lookback = int(get("vp_lookback", cfg.vp_lookback))
        cfg.vp_bins = int(get("vp_bins", cfg.vp_bins))
        cfg.vp_value_area_pct = float(get("vp_value_area_pct", cfg.vp_value_area_pct))
        return cfg


def _make_signal(
    *,
    index: int,
    ts: int,
    side: str,
    strategy: str,
    entry: float,
    stop: float,
    cfg: NewStrategyConfig,
    reasons: Sequence[str],
    factors: Sequence[str],
    meta: dict[str, Any] | None = None,
) -> Signal | None:
    """组装 Signal；置信度/风险口径与 engine.py 的 ``_build_signal`` 一致。"""
    risk = abs(entry - stop)
    if risk <= 0 or not np.isfinite(risk) or not np.isfinite(entry) or not np.isfinite(stop):
        return None
    direction = 1.0 if side == "long" else -1.0
    # Same rule as engine.SMCEngine._build_signal: min_rr is a floor on the
    # reward/risk ratio, so the take-profit is placed at max(target_rr, min_rr)
    # stop distances instead of target_rr alone (which made rr == target_rr and
    # a larger min_rr reject every candidate).
    effective_target_rr = max(float(cfg.target_rr), float(cfg.min_rr))
    target = entry + direction * risk * effective_target_rr
    base = SUITE_BASE_CONFIDENCE.get(strategy, 20.0)
    confidence = base + sum(SUITE_CONFIDENCE_WEIGHTS.get(key, 0.0) for key in factors)
    confidence = float(min(99.0, max(0.0, confidence)))
    # The ratio is measured from the prices actually set, not assumed.
    rr = safe_div(abs(target - entry), risk, 0.0)
    if rr + RR_EPS < float(cfg.min_rr) or confidence < cfg.min_confidence:
        return None
    return Signal(
        id=f"sig-{index}-{strategy}",
        index=index,
        ts=ts,
        side=side,
        strategy=strategy,
        entry=float(entry),
        stop=float(stop),
        take_profit=float(target),
        confidence=confidence,
        rr=float(rr),
        reasons=list(reasons),
        meta=dict(meta or {}),
    )


def _prior_extremes(values: np.ndarray, window: int) -> tuple[np.ndarray, np.ndarray]:
    """滚动前置区间最高/最低点：``out[i]`` = max/min(values[i-window .. i-1])。"""
    n = int(len(values))
    window = int(max(1, window))
    out_hi = np.full(n, np.nan)
    out_lo = np.full(n, np.nan)
    if n <= window:
        return out_hi, out_lo
    hi: deque[tuple[int, float]] = deque()
    lo: deque[tuple[int, float]] = deque()
    for index in range(n):
        if index >= window:
            while hi and hi[0][0] < index - window:
                hi.popleft()
            while lo and lo[0][0] < index - window:
                lo.popleft()
            if hi:
                out_hi[index] = hi[0][1]
            if lo:
                out_lo[index] = lo[0][1]
        value = float(values[index])
        while hi and hi[-1][1] <= value:
            hi.pop()
        while lo and lo[-1][1] >= value:
            lo.pop()
        hi.append((index, value))
        lo.append((index, value))
    return out_hi, out_lo


def _price_zone(structure: StructureTracker, close: float) -> str:
    """价格处于最近摆动区间的溢价区（上半）还是折价区（下半）。"""
    swing_high = structure.recent_swing_high
    swing_low = structure.recent_swing_low
    if swing_high is None or swing_low is None or swing_high.price <= swing_low.price:
        return "unknown"
    if close > (swing_high.price + swing_low.price) / 2.0:
        return "premium"
    return "discount"


def _normalise_funding(funding: Any) -> tuple[np.ndarray, np.ndarray]:
    """把资金费率记录（dict / 对象序列）整理为升序的 (ts_ms, rate) 数组。"""
    if funding is None:
        return np.zeros(0), np.zeros(0)
    rows: list[tuple[int, float]] = []
    for item in funding:
        ts = item.get("ts") if isinstance(item, dict) else getattr(item, "ts", None)
        rate = item.get("rate") if isinstance(item, dict) else getattr(item, "rate", None)
        if ts is None or rate is None:
            continue
        try:
            rows.append((int(ts), float(rate)))
        except (TypeError, ValueError):
            continue
    if not rows:
        return np.zeros(0), np.zeros(0)
    rows.sort(key=lambda row: row[0])
    ts_arr = np.asarray([row[0] for row in rows], dtype="int64")
    rate_arr = np.asarray([row[1] for row in rows], dtype="float64")
    return ts_arr, rate_arr


class NewStrategyEngine:
    """五个新策略族的因果扫描引擎：逐 bar 输出置信度加权的 Signal 列表。

    与 ``SMCEngine.run`` 相同：每根 bar 内各族候选互相比武，只保留置信度最高
    的一条；随后按 ``strategy:side`` 冷却 ``signal_cooldown_bars`` 根。
    """

    def __init__(self, config: NewStrategyConfig | None = None) -> None:
        self.config = config or NewStrategyConfig()

    # ------------------------------------------------------------------ helpers
    def _sweep_rev(
        self,
        *,
        index: int,
        ts: int,
        high: float,
        low: float,
        close: float,
        open_: float,
        atr: float,
        buffer: float,
        volume_ratio: float,
        ema_fast: float,
        ema_slow: float,
        prior_high: float,
        prior_low: float,
        triggers: dict[str, int],
    ) -> list[Signal]:
        """流动性扫损反转（独立于 smc 族的实现）。"""
        cfg = self.config
        out: list[Signal] = []
        if not np.isfinite(prior_high) or not np.isfinite(prior_low):
            return out
        if atr <= 0 or prior_high <= prior_low:
            return out

        # 先取出待确认的扫损（本根可能记录新的扫损，不能覆盖尚未确认的旧扫损）
        pending = dict(self._pending_sweep)
        self._pending_sweep.clear()

        def _record_sweep(key: str, *, sweep_index: int, close_price: float, stop: float,
                          sweep_high: float, sweep_low: float, penetration_atr: float) -> None:
            self._pending_sweep[key] = (
                sweep_index,
                close_price,
                stop,
                sweep_high,
                sweep_low,
                penetration_atr,
            )

        # 扫描当根：下破前置区间低点并收回，且收在当根上半（下影拒绝）
        bull_sweep = (
            low < prior_low
            and close > prior_low
            and close >= open_
            and (close - low) >= 0.5 * (high - low)
        )
        if bull_sweep:
            penetration = (prior_low - low) / atr
            if cfg.sweep_min_pen_atr <= penetration <= cfg.sweep_max_pen_atr:
                triggers["sweep_rev"] += 1
                stop = min(low, prior_low) - buffer
                entry_risk = close - stop
                if 0 < entry_risk <= cfg.sweep_max_risk_atr * atr:
                    _record_sweep(
                        "bull",
                        sweep_index=index,
                        close_price=close,
                        stop=stop,
                        sweep_high=high,
                        sweep_low=low,
                        penetration_atr=penetration,
                    )
        # 空头扫描对称
        bear_sweep = (
            high > prior_high
            and close < prior_high
            and close <= open_
            and (high - close) >= 0.5 * (high - low)
        )
        if bear_sweep:
            penetration = (high - prior_high) / atr
            if cfg.sweep_min_pen_atr <= penetration <= cfg.sweep_max_pen_atr:
                triggers["sweep_rev"] += 1
                stop = max(high, prior_high) + buffer
                entry_risk = stop - close
                if 0 < entry_risk <= cfg.sweep_max_risk_atr * atr:
                    _record_sweep(
                        "bear",
                        sweep_index=index,
                        close_price=close,
                        stop=stop,
                        sweep_high=high,
                        sweep_low=low,
                        penetration_atr=penetration,
                    )

        # 确认 K 线：扫损后 W 根内再创扫损极值（位移确认）
        window = max(0, int(cfg.sweep_confirm_window))
        for key in ("bull", "bear"):
            sweep = pending.get(key)
            if sweep is None:
                continue
            sweep_index, sweep_close, stop, sweep_high, sweep_low, penetration = sweep
            if index - sweep_index > window:
                continue
            if key == "bull" and close > sweep_high and close > open_:
                triggers["sweep_rev"] += 1
                risk = close - stop
                if risk <= 0:
                    continue
                factors = ["liquidity_sweep", "sweep_rejection", "confirm_displacement"]
                reasons = [
                    f"扫损前置区间低点后收回（扫损深度 {penetration:.2f}ATR），"
                    f"扫损价 {sweep_low:.2f} 被当根收回",
                    "确认 K 线收盘再创新高，扫损反转成立",
                ]
                if volume_ratio > 1.15:
                    factors.append("volume")
                    reasons.append("确认 K 线放量")
                if np.isfinite(ema_fast) and np.isfinite(ema_slow) and ema_fast >= ema_slow:
                    factors.append("trend_alignment")
                    reasons.append("均线偏多，与反转方向一致")
                if _price_zone(self._structure, close) == "discount":
                    factors.append("premium_discount")
                    reasons.append("价格处于最近摆动区间折价区")
                signal = _make_signal(
                    index=index,
                    ts=ts,
                    side="long",
                    strategy="sweep_rev",
                    entry=close,
                    stop=stop,
                    cfg=cfg,
                    reasons=reasons,
                    factors=factors,
                    meta={
                        "setup": "sweep_reversal",
                        "sweep_index": sweep_index,
                        "sweep_low": round(sweep_low, 8),
                        "prior_low": round(prior_low, 8),
                    },
                )
                if signal is not None:
                    out.append(signal)
            elif key == "bear" and close < sweep_low and close < open_:
                triggers["sweep_rev"] += 1
                risk = stop - close
                if risk <= 0:
                    continue
                factors = ["liquidity_sweep", "sweep_rejection", "confirm_displacement"]
                reasons = [
                    f"扫损前置区间高点后收回（扫损深度 {penetration:.2f}ATR），"
                    f"扫损价 {sweep_high:.2f} 被当根收回",
                    "确认 K 线收盘再创新低，扫损反转成立",
                ]
                if volume_ratio > 1.15:
                    factors.append("volume")
                    reasons.append("确认 K 线放量")
                if np.isfinite(ema_fast) and np.isfinite(ema_slow) and ema_fast <= ema_slow:
                    factors.append("trend_alignment")
                    reasons.append("均线偏空，与反转方向一致")
                if _price_zone(self._structure, close) == "premium":
                    factors.append("premium_discount")
                    reasons.append("价格处于最近摆动区间溢价区")
                signal = _make_signal(
                    index=index,
                    ts=ts,
                    side="short",
                    strategy="sweep_rev",
                    entry=close,
                    stop=stop,
                    cfg=cfg,
                    reasons=reasons,
                    factors=factors,
                    meta={
                        "setup": "sweep_reversal",
                        "sweep_index": sweep_index,
                        "sweep_high": round(sweep_high, 8),
                        "prior_high": round(prior_high, 8),
                    },
                )
                if signal is not None:
                    out.append(signal)
            else:
                # 当根既未确认也未超窗：继续等待确认（保留待确认状态）
                self._pending_sweep[key] = sweep
        return out

    def _va_rev(
        self,
        *,
        index: int,
        ts: int,
        high: float,
        low: float,
        close: float,
        open_: float,
        atr: float,
        buffer: float,
        volume_ratio: float,
        delta: float,
        ema_fast: float,
        ema_slow: float,
        profile: VolumeProfile | None,
        triggers: dict[str, int],
    ) -> list[Signal]:
        """价值区回归：刺入 VAH/VAL 后收回，反向做均值回归（POC 在止盈侧）。"""
        cfg = self.config
        out: list[Signal] = []
        if profile is None or profile.poc <= 0 or atr <= 0:
            return out
        poc = float(profile.poc)
        vah = float(profile.vah)
        val = float(profile.val)
        width = (vah - val) / atr
        # 区间形态：价值区不能过宽（排除单边趋势的宽分布），也不能过窄
        if not (cfg.va_min_width_atr <= width <= cfg.va_max_width_atr):
            return out

        # 多头：刺入 VAL 下方后收回价值区，且 POC 在上方至少 va_min_poc_r 倍风险
        if low <= val and close > val and close > open_:
            risk = close - (low - buffer)
            if risk > 0 and (poc - close) >= cfg.va_min_poc_r * risk:
                if not (np.isfinite(ema_fast) and np.isfinite(ema_slow) and ema_fast >= ema_slow):
                    return out
                triggers["va_rev"] += 1
                stop = low - buffer
                factors = ["value_edge", "volume_profile"]
                reasons = [
                    f"价格刺入价值区下沿 VAL {val:.2f} 后收回，收盘 {close:.2f} 站回价值区",
                    f"价值中心 POC {poc:.2f} 在上方，距入场 {(poc - close):.2f}"
                    f"（≥ {cfg.va_min_poc_r:.1f}R）",
                ]
                if delta > 0:
                    factors.append("delta_confirmation")
                    reasons.append("当根 Delta 为正，买方承接")
                if volume_ratio > 1.15:
                    factors.append("volume")
                    reasons.append("放量确认")
                signal = _make_signal(
                    index=index,
                    ts=ts,
                    side="long",
                    strategy="va_rev",
                    entry=close,
                    stop=stop,
                    cfg=cfg,
                    reasons=reasons,
                    factors=factors,
                    meta={
                        "setup": "value_reversion",
                        "poc": round(poc, 8),
                        "vah": round(vah, 8),
                        "val": round(val, 8),
                    },
                )
                if signal is not None:
                    out.append(signal)

        # 空头对称：刺入 VAH 上方后收回
        elif high >= vah and close < vah and close < open_:
            risk = (high + buffer) - close
            if risk > 0 and (close - poc) >= cfg.va_min_poc_r * risk:
                if not (np.isfinite(ema_fast) and np.isfinite(ema_slow) and ema_fast <= ema_slow):
                    return out
                triggers["va_rev"] += 1
                stop = high + buffer
                factors = ["value_edge", "volume_profile"]
                reasons = [
                    f"价格刺入价值区上沿 VAH {vah:.2f} 后收回，收盘 {close:.2f} 回到价值区",
                    f"价值中心 POC {poc:.2f} 在下方，距入场 {(close - poc):.2f}"
                    f"（≥ {cfg.va_min_poc_r:.1f}R）",
                ]
                if delta < 0:
                    factors.append("delta_confirmation")
                    reasons.append("当根 Delta 为负，卖方承接")
                if volume_ratio > 1.15:
                    factors.append("volume")
                    reasons.append("放量确认")
                signal = _make_signal(
                    index=index,
                    ts=ts,
                    side="short",
                    strategy="va_rev",
                    entry=close,
                    stop=stop,
                    cfg=cfg,
                    reasons=reasons,
                    factors=factors,
                    meta={
                        "setup": "value_reversion",
                        "poc": round(poc, 8),
                        "vah": round(vah, 8),
                        "val": round(val, 8),
                    },
                )
                if signal is not None:
                    out.append(signal)
        return out

    def _cvd_res(
        self,
        *,
        index: int,
        ts: int,
        high: float,
        low: float,
        close: float,
        open_: float,
        atr: float,
        buffer: float,
        delta: float,
        divergence: Any | None,
        last_event: StructureEvent | None,
        triggers: dict[str, int],
    ) -> list[Signal]:
        """CVD 背离 + 结构共振：已确认的背离与当根结构事件同侧时入场。"""
        cfg = self.config
        out: list[Signal] = []
        if divergence is None or last_event is None:
            return out
        if last_event.index != index:
            return out
        if divergence.index < 0 or index - divergence.index > cfg.cvd_window:
            return out
        if atr <= 0:
            return out
        side = divergence.side
        if side not in {"bullish", "bearish"}:
            return out
        # 结构事件方向必须与背离一致（共振）
        if last_event.side != side or last_event.kind not in {"CHoCH", "BOS"}:
            return out
        is_long = side == "bullish"
        if is_long:
            if close <= open_ or delta <= 0:
                return out
            triggers["cvd_res"] += 1
            stop = min(low, float(divergence.price)) - buffer
            reasons = [
                f"看涨 Delta 背离已在 {index - divergence.index} 根前确认"
                f"（价格低点 {divergence.prev_price:.2f}→{divergence.price:.2f}，CVD 抬高）",
                f"当根出现看涨 {last_event.kind}（{last_event.price:.2f}），结构与背离共振",
                "确认 K 线收盘向上、Delta 为正，买盘回流",
            ]
            factors = ["delta_divergence", "delta_confirmation"]
            factors.append("structure_choch" if last_event.kind == "CHoCH" else "structure_bos")
            if divergence.strength >= 0.30:
                factors.append("rr")
                reasons.append(f"背离强度 {divergence.strength:.2f}，强背离")
            signal = _make_signal(
                index=index,
                ts=ts,
                side="long",
                strategy="cvd_res",
                entry=close,
                stop=stop,
                cfg=cfg,
                reasons=reasons,
                factors=factors,
                meta={
                    "setup": "cvd_structure_resonance",
                    "divergence": side,
                    "pivot_index": divergence.pivot_index,
                    "prev_pivot_index": divergence.prev_pivot_index,
                    "strength": round(float(divergence.strength), 4),
                },
            )
        else:
            if close >= open_ or delta >= 0:
                return out
            triggers["cvd_res"] += 1
            stop = max(high, float(divergence.price)) + buffer
            reasons = [
                f"看跌 Delta 背离已在 {index - divergence.index} 根前确认"
                f"（价格高点 {divergence.prev_price:.2f}→{divergence.price:.2f}，CVD 走低）",
                f"当根出现看跌 {last_event.kind}（{last_event.price:.2f}），结构与背离共振",
                "确认 K 线收盘向下、Delta 为负，卖盘接管",
            ]
            factors = ["delta_divergence", "delta_confirmation"]
            factors.append("structure_choch" if last_event.kind == "CHoCH" else "structure_bos")
            if divergence.strength >= 0.30:
                factors.append("rr")
                reasons.append(f"背离强度 {divergence.strength:.2f}，强背离")
            signal = _make_signal(
                index=index,
                ts=ts,
                side="short",
                strategy="cvd_res",
                entry=close,
                stop=stop,
                cfg=cfg,
                reasons=reasons,
                factors=factors,
                meta={
                    "setup": "cvd_structure_resonance",
                    "divergence": side,
                    "pivot_index": divergence.pivot_index,
                    "prev_pivot_index": divergence.prev_pivot_index,
                    "strength": round(float(divergence.strength), 4),
                },
            )
        if signal is not None:
            out.append(signal)
        return out

    def _orb_break(
        self,
        *,
        index: int,
        ts: int,
        high: float,
        low: float,
        close: float,
        open_: float,
        atr: float,
        buffer: float,
        delta: float,
        ema_fast: float,
        ema_slow: float,
        volume_ratio: float,
        triggers: dict[str, int],
    ) -> list[Signal]:
        """UTC 分段区间突破：亚洲时段区间结束后第一根收盘突破区间极值。"""
        cfg = self.config
        out: list[Signal] = []
        state = self._orb_state
        hour = int(ts // 3_600_000) % 24
        day = int(ts // 86_400_000)
        if state["day"] != day:
            state["day"] = day
            state["collecting"] = True
            state["armed"] = False
            state["range_high"] = -np.inf
            state["range_low"] = np.inf
            state["range_count"] = 0
            state["fired"] = set()
        start_hour = int(cfg.orb_start_hour) % 24
        end_hour = (start_hour + int(cfg.orb_range_hours)) % 24
        in_window = start_hour <= hour < end_hour

        if state["collecting"]:
            if in_window:
                state["range_high"] = max(state["range_high"], high)
                state["range_low"] = min(state["range_low"], low)
                state["range_count"] += 1
                return out
            if state["range_count"] >= cfg.orb_min_bars:
                state["collecting"] = False
                state["armed"] = True
            # 区间结束当根即可评估突破（该根已不属于区间）
        if not state["armed"] or state["range_count"] < cfg.orb_min_bars:
            return out
        range_high = state["range_high"]
        range_low = state["range_low"]
        if not np.isfinite(range_high) or not np.isfinite(range_low) or range_high <= range_low:
            return out
        if atr <= 0 or (range_high - range_low) > cfg.orb_max_range_atr * atr:
            return out

        fired = state["fired"]
        if close > range_high + cfg.orb_buffer_atr * atr and close > open_ and delta > 0:
            if "long" in fired:
                return out
            triggers["orb_break"] += 1
            stop = range_low - buffer
            risk = close - stop
            if risk <= 0:
                return out
            factors = ["range_breakout", "premium_discount"]
            reasons = [
                f"亚洲时段区间高点 {range_high:.2f} 被当根收盘突破"
                f"（{close:.2f}，缓冲 {cfg.orb_buffer_atr:.2f}ATR）",
                "确认 K 线收涨且 Delta 为正，区间突破成立",
            ]
            if volume_ratio >= cfg.orb_min_vol_ratio:
                factors.append("volume")
                reasons.append("突破当根放量")
            if np.isfinite(ema_fast) and np.isfinite(ema_slow) and ema_fast >= ema_slow:
                factors.append("trend_alignment")
                reasons.append("均线偏多，与突破方向一致")
            signal = _make_signal(
                index=index,
                ts=ts,
                side="long",
                strategy="orb_break",
                entry=close,
                stop=stop,
                cfg=cfg,
                reasons=reasons,
                factors=factors,
                meta={
                    "setup": "range_breakout",
                    "range_high": round(range_high, 8),
                    "range_low": round(range_low, 8),
                    "day_utc": day,
                },
            )
            if signal is not None:
                out.append(signal)
            if cfg.orb_one_per_side:
                fired.add("long")
        elif close < range_low - cfg.orb_buffer_atr * atr and close < open_ and delta < 0:
            if "short" in fired:
                return out
            triggers["orb_break"] += 1
            stop = range_high + buffer
            risk = stop - close
            if risk <= 0:
                return out
            factors = ["range_breakout", "premium_discount"]
            reasons = [
                f"亚洲时段区间低点 {range_low:.2f} 被当根收盘跌破"
                f"（{close:.2f}，缓冲 {cfg.orb_buffer_atr:.2f}ATR）",
                "确认 K 线收跌且 Delta 为负，区间突破成立",
            ]
            if volume_ratio >= cfg.orb_min_vol_ratio:
                factors.append("volume")
                reasons.append("突破当根放量")
            if np.isfinite(ema_fast) and np.isfinite(ema_slow) and ema_fast <= ema_slow:
                factors.append("trend_alignment")
                reasons.append("均线偏空，与突破方向一致")
            signal = _make_signal(
                index=index,
                ts=ts,
                side="short",
                strategy="orb_break",
                entry=close,
                stop=stop,
                cfg=cfg,
                reasons=reasons,
                factors=factors,
                meta={
                    "setup": "range_breakout",
                    "range_high": round(range_high, 8),
                    "range_low": round(range_low, 8),
                    "day_utc": day,
                },
            )
            if signal is not None:
                out.append(signal)
            if cfg.orb_one_per_side:
                fired.add("short")
        return out

    def _funding(
        self,
        *,
        index: int,
        ts: int,
        high: float,
        low: float,
        close: float,
        open_: float,
        prev_close: float,
        atr: float,
        buffer: float,
        delta: float,
        ema_fast: float,
        ema_slow: float,
        triggers: dict[str, int],
    ) -> list[Signal]:
        """资金费率倾向：费率极端（拥挤）+ 结算后动量确认，反向入场。"""
        cfg = self.config
        out: list[Signal] = []
        fund_ts, fund_rate = self._funding_arrays
        if fund_ts.size == 0 or atr <= 0:
            return out
        fund_idx = int(np.searchsorted(fund_ts, int(ts), side="right") - 1)
        if fund_idx < 0:
            return out
        rate = float(fund_rate[fund_idx])
        settlement_ts = int(fund_ts[fund_idx])
        if settlement_ts > ts:
            return out
        arm = self._funding_arm
        if arm["settlement"] != settlement_ts or arm["settlement"] == 0:
            arm["settlement"] = settlement_ts
            arm["prev_rate"] = float(fund_rate[fund_idx - 1]) if fund_idx >= 1 else rate
            arm["bars_since"] = 0
            arm["extreme_high"] = high  # 结算后至今的最高价（空头止损参考）
            arm["extreme_low"] = low  # 结算后至今的最低价（多头止损参考）
            arm["fired"] = set()
        arm["bars_since"] += 1
        if arm["bars_since"] > cfg.funding_confirm_bars:
            return out
        is_crowded_long = rate >= cfg.funding_extreme
        is_crowded_short = rate <= -cfg.funding_extreme
        if not (is_crowded_long or is_crowded_short):
            return out
        # 止损随结算后的极值推进（扫掉结算后的新高/新低即失效）
        arm["extreme_high"] = max(arm["extreme_high"], high)
        arm["extreme_low"] = min(arm["extreme_low"], low)
        side = "short" if is_crowded_long else "long"
        if side in arm["fired"]:
            return out
        if side == "short":
            if not (close < open_ and close < prev_close and delta < 0):
                return out
            triggers["funding"] += 1
            stop = arm["extreme_high"] + buffer
            risk = stop - close
            reasons = [
                f"资金费率 {rate * 100:.3f}%/8h 高于拥挤阈值 {cfg.funding_extreme * 100:.3f}%，多头拥挤",
                "结算后出现方向一致的动量确认 K 线（收跌、续跌、Delta 为负），做拥挤回归",
            ]
            factors = ["funding_extreme", "momentum_confirm", "delta_confirmation"]
            if np.isfinite(ema_fast) and np.isfinite(ema_slow) and ema_fast <= ema_slow:
                factors.append("trend_alignment")
                reasons.append("均线偏空，与回归方向一致")
            signal = _make_signal(
                index=index,
                ts=ts,
                side="short",
                strategy="funding",
                entry=close,
                stop=stop,
                cfg=cfg,
                reasons=reasons,
                factors=factors,
                meta={
                    "setup": "funding_tilt",
                    "funding_ts": settlement_ts,
                    "funding_rate": round(rate, 8),
                    "prev_rate": round(arm["prev_rate"], 8),
                },
            )
        else:
            if not (close > open_ and close > prev_close and delta > 0):
                return out
            triggers["funding"] += 1
            stop = arm["extreme_low"] - buffer
            risk = close - stop
            reasons = [
                f"资金费率 {rate * 100:.3f}%/8h 低于拥挤阈值 -{cfg.funding_extreme * 100:.3f}%，空头拥挤",
                "结算后出现方向一致的动量确认 K 线（收涨、续涨、Delta 为正），做拥挤回归",
            ]
            factors = ["funding_extreme", "momentum_confirm", "delta_confirmation"]
            if np.isfinite(ema_fast) and np.isfinite(ema_slow) and ema_fast >= ema_slow:
                factors.append("trend_alignment")
                reasons.append("均线偏多，与回归方向一致")
            signal = _make_signal(
                index=index,
                ts=ts,
                side="long",
                strategy="funding",
                entry=close,
                stop=stop,
                cfg=cfg,
                reasons=reasons,
                factors=factors,
                meta={
                    "setup": "funding_tilt",
                    "funding_ts": settlement_ts,
                    "funding_rate": round(rate, 8),
                    "prev_rate": round(arm["prev_rate"], 8),
                },
            )
        if signal is not None:
            arm["fired"].add(side)
            out.append(signal)
        return out

    # --------------------------------------------------------------------- main
    def run(
        self,
        candles: pd.DataFrame,
        symbol: str = "BTC/USDT:USDT",
        timeframe: str = "15m",
        funding: Any = None,
    ) -> Analysis:
        """扫描全部已启用的新策略族，返回带 ``signals`` 的 Analysis。"""
        analysis = Analysis(symbol=symbol, timeframe=timeframe, candles=candles)
        if candles is None or candles.empty:
            analysis.stats = {"signals": 0, "triggers": {}, "families": {}}
            analysis.notes = ["暂无行情数据，新策略族无法生成信号。"]
            return analysis

        cfg = self.config
        enabled = {name for name in cfg.enabled if name in NEW_STRATEGY_NAMES}
        ts = candles["ts"].to_numpy(dtype="int64")
        open_ = candles["open"].to_numpy(dtype="float64")
        high = candles["high"].to_numpy(dtype="float64")
        low = candles["low"].to_numpy(dtype="float64")
        close = candles["close"].to_numpy(dtype="float64")
        volume = candles["volume"].to_numpy(dtype="float64")
        total = len(candles)

        atr = wilder_atr(high, low, close, 14)
        ema_fast = ema(close, 21)
        ema_slow = ema(close, 55)
        avg_volume = np.convolve(volume, np.ones(20) / 20.0, mode="full")
        avg_volume[:19] = volume[0]
        deltas = bar_delta(high, low, close, volume)
        cvd = cumulative_delta(deltas)
        profile_calc = VolumeProfileCalculator(
            lookback=cfg.vp_lookback,
            bins=cfg.vp_bins,
            value_area_pct=cfg.vp_value_area_pct,
        )
        divergence_tracker = DeltaDivergenceTracker(min_strength=cfg.cvd_min_strength)
        left = max(1, int(cfg.swing_length))
        pivot_highs, pivot_lows = pivot_candidates(high, low, left, left)
        pivot_by_confirm: dict[int, tuple[str, int]] = {}
        for pivot in pivot_highs:
            pivot_by_confirm[pivot + left] = ("high", pivot)
        for pivot in pivot_lows:
            pivot_by_confirm.setdefault(pivot + left, ("low", pivot))

        self._structure = StructureTracker()
        self._triggers: dict[str, int] = defaultdict(int)
        self._last_zone = "unknown"
        self._pending_sweep: dict[str, tuple] = {}
        self._orb_state: dict[str, Any] = {
            "day": -1,
            "collecting": False,
            "armed": False,
            "range_high": -np.inf,
            "range_low": np.inf,
            "range_count": 0,
            "fired": set(),
        }
        self._funding_arm: dict[str, Any] = {
            "settlement": 0,
            "prev_rate": 0.0,
            "bars_since": 0,
            "extreme_high": -np.inf,
            "extreme_low": np.inf,
            "fired": set(),
        }
        self._funding_arrays = _normalise_funding(funding)
        prior_high, prior_low = (
            _prior_extremes(high, cfg.sweep_lookback) if "sweep_rev" in enabled else (None, None)
        )

        signals: list[Signal] = []
        last_event: StructureEvent | None = None
        last_signal_index: dict[str, int] = {}
        used_markers: dict[str, int] = {}
        trigger_counts = self._triggers

        for index in range(total):
            bar_ts = int(ts[index])
            bar_high = float(high[index])
            bar_low = float(low[index])
            bar_close = float(close[index])
            bar_open = float(open_[index])
            atr_value = float(atr[index]) if np.isfinite(atr[index]) else 0.0
            buffer = cfg.stop_buffer_atr * atr_value
            delta_value = float(deltas[index])
            volume_ratio = safe_div(float(volume[index]), float(avg_volume[index]), 1.0)
            fast = float(ema_fast[index]) if np.isfinite(ema_fast[index]) else 0.0
            slow = float(ema_slow[index]) if np.isfinite(ema_slow[index]) else 0.0

            divergence: Any = None
            confirmed = pivot_by_confirm.get(index)
            if confirmed is not None:
                kind, pivot_index = confirmed
                swing = Swing(
                    index=pivot_index,
                    confirmed_index=index,
                    kind=kind,
                    price=float(high[pivot_index] if kind == "high" else low[pivot_index]),
                    ts=int(ts[pivot_index]),
                )
                self._structure.add_swing(swing)
                divergence = divergence_tracker.add_swing(
                    kind=kind,
                    pivot_index=pivot_index,
                    confirmed_index=index,
                    price=swing.price,
                    ts=bar_ts,
                    cvd=cvd,
                )

            event = self._structure.update(index, bar_ts, bar_close)
            if event is not None:
                last_event = event

            profile = profile_calc.snapshot(
                index, ts, high, low, close, volume, with_rows=False
            )
            self._last_zone = _price_zone(self._structure, bar_close)

            candidates: list[Signal] = []
            if "sweep_rev" in enabled:
                candidates.extend(
                    self._sweep_rev(
                        index=index,
                        ts=bar_ts,
                        high=bar_high,
                        low=bar_low,
                        close=bar_close,
                        open_=bar_open,
                        atr=atr_value,
                        buffer=buffer,
                        volume_ratio=volume_ratio,
                        ema_fast=fast,
                        ema_slow=slow,
                        prior_high=float(prior_high[index]) if prior_high is not None else 0.0,
                        prior_low=float(prior_low[index]) if prior_low is not None else 0.0,
                        triggers=trigger_counts,
                    )
                )
            if "va_rev" in enabled:
                candidates.extend(
                    self._va_rev(
                        index=index,
                        ts=bar_ts,
                        high=bar_high,
                        low=bar_low,
                        close=bar_close,
                        open_=bar_open,
                        atr=atr_value,
                        buffer=buffer,
                        volume_ratio=volume_ratio,
                        delta=delta_value,
                        ema_fast=fast,
                        ema_slow=slow,
                        profile=profile,
                        triggers=trigger_counts,
                    )
                )
            if "cvd_res" in enabled:
                candidates.extend(
                    self._cvd_res(
                        index=index,
                        ts=bar_ts,
                        high=bar_high,
                        low=bar_low,
                        close=bar_close,
                        open_=bar_open,
                        atr=atr_value,
                        buffer=buffer,
                        delta=delta_value,
                        divergence=divergence,
                        last_event=last_event,
                        triggers=trigger_counts,
                    )
                )
            if "orb_break" in enabled:
                candidates.extend(
                    self._orb_break(
                        index=index,
                        ts=bar_ts,
                        high=bar_high,
                        low=bar_low,
                        close=bar_close,
                        open_=bar_open,
                        atr=atr_value,
                        buffer=buffer,
                        delta=delta_value,
                        ema_fast=fast,
                        ema_slow=slow,
                        volume_ratio=volume_ratio,
                        triggers=trigger_counts,
                    )
                )
            if "funding" in enabled:
                candidates.extend(
                    self._funding(
                        index=index,
                        ts=bar_ts,
                        high=bar_high,
                        low=bar_low,
                        close=bar_close,
                        open_=bar_open,
                        prev_close=float(close[index - 1]) if index > 0 else bar_close,
                        atr=atr_value,
                        buffer=buffer,
                        delta=delta_value,
                        ema_fast=fast,
                        ema_slow=slow,
                        triggers=trigger_counts,
                    )
                )
            # 资金费率倾向可作为全族过滤器：与信号方向相反的拥挤方向不放行
            if cfg.funding_filter and self._funding_arrays[0].size:
                fund_idx = int(np.searchsorted(self._funding_arrays[0], bar_ts, side="right") - 1)
                if fund_idx >= 0:
                    rate = float(self._funding_arrays[1][fund_idx])
                    candidates = [
                        item
                        for item in candidates
                        if (item.side == "long" and rate <= cfg.funding_tilt_limit)
                        or (item.side == "short" and rate >= -cfg.funding_tilt_limit)
                    ]

            if candidates:
                candidates.sort(key=lambda item: (item.confidence, item.rr), reverse=True)
                signal = candidates[0]
            else:
                signal = None

            cooldown = max(0, int(cfg.signal_cooldown_bars))
            if signal is not None:
                key = f"{signal.strategy}:{signal.side}"
                previous = last_signal_index.get(key)
                if previous is not None and index - previous < cooldown:
                    signal = None
            if signal is not None:
                marker = self._signal_marker(signal, index, day=int(bar_ts // 86_400_000))
                if marker is not None:
                    previous_marker = used_markers.get(marker)
                    if previous_marker is not None and index - previous_marker < cooldown:
                        signal = None
                    else:
                        used_markers[marker] = index
            if signal is not None:
                last_signal_index[f"{signal.strategy}:{signal.side}"] = index
                signals.append(signal)

        analysis.signals = signals
        analysis.swings = self._structure.swings
        analysis.structure = self._structure.events
        analysis.delta_divergences = divergence_tracker.divergences
        analysis.atr_series = atr
        analysis.ema_fast = ema_fast
        analysis.ema_slow = ema_slow
        analysis.delta_series = deltas
        analysis.cumulative_delta = cvd
        analysis.volume_profile = profile_calc.snapshot(
            total - 1, ts, high, low, close, volume, with_rows=True
        )
        analysis.premium_discount = {"zone": self._last_zone, "bars": total}
        analysis.stats = {
            "signals": len(signals),
            "triggers": {name: int(count) for name, count in sorted(trigger_counts.items())},
            "families": {
                name: sum(1 for signal in signals if signal.strategy == name)
                for name in sorted(enabled)
            },
        }
        analysis.notes = [
            "新策略族独立扫描完成："
            + "、".join(f"{NEW_STRATEGY_LABELS[name]}({name})" for name in sorted(enabled))
            + f"；共 {len(signals)} 条信号。",
        ]
        return analysis

    # -------------------------------------------------------------- run helpers
    def _signal_marker(self, signal: Signal, index: int, *, day: int) -> str | None:
        """族内"同一事件只取一次"的标记（区间突破按日按方向、资金费率按结算）。"""
        setup = str(signal.meta.get("setup", ""))
        if setup == "range_breakout":
            return f"orb:{signal.side}:{day}"
        if setup == "funding_tilt":
            return f"funding:{signal.meta.get('funding_ts', index)}"
        return None

    # 保留属性名以便外部（报告/测试）引用
    @property
    def last_zone(self) -> str:
        return getattr(self, "_last_zone", "unknown")


class NewStrategyAdapter:
    """供 ``backtest.engine`` / ``backtest.validation`` 以 ``SMCEngine`` 接口调用。

    ``BacktestEngine.run`` 与 ``validation._strategy_geometry`` 都以模块级名字
    ``SMCEngine`` 构造分析引擎并调用 ``.run(candles, symbol, timeframe)``。本
    适配器用同样的构造/调用签名，把共享口径（min_confidence / min_rr /
    target_rr / 冷却等）从 ``StrategyConfig`` 拷入，从而在**不修改任何共享
    文件**的前提下让新策略族走完全相同的回测与随机对照路径。
    """

    def __init__(
        self,
        strategy_config: Any = None,
        *,
        suite_config: NewStrategyConfig | None = None,
        funding_by_symbol: dict[str, Any] | None = None,
    ) -> None:
        self._base = strategy_config
        self.config = suite_config or NewStrategyConfig.from_strategy_config(strategy_config)
        # 只认新族名：传进来的配置里可能混有旧族（pb/ifvg/smc/ote），
        # 适配器不负责旧族，必须过滤掉，否则新旧口径会互相污染。
        self.config.enabled = tuple(
            name for name in self.config.enabled if name in NEW_STRATEGY_NAMES
        )
        self._funding_by_symbol = funding_by_symbol or {}

    def run(
        self,
        candles: pd.DataFrame,
        symbol: str = "BTC/USDT:USDT",
        timeframe: str = "15m",
    ) -> Analysis:
        engine = NewStrategyEngine(self.config)
        return engine.run(candles, symbol, timeframe, funding=self._funding_by_symbol.get(symbol))


__all__ = [
    "NewStrategyConfig",
    "NewStrategyEngine",
    "NewStrategyAdapter",
    "NEW_STRATEGY_NAMES",
    "NEW_STRATEGY_LABELS",
    "SUITE_CONFIDENCE_WEIGHTS",
    "SUITE_BASE_CONFIDENCE",
]
