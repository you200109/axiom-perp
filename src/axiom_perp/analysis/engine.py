"""The Smart Money Concepts engine: one causal pass over a candle series.

Every object the engine emits is indexed by the bar at which it became *known*, so the
backtester can replay history bar-by-bar without leaking future information.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from ..config import StrategyConfig
from ..utils import safe_div, timeframe_to_ms
from .indicators import ema, pivot_candidates, wilder_atr
from .models import FVG, LiquidityLevel, OTEZone, OrderBlock, Signal, StructureEvent, Swing
from .structure import StructureTracker
from .zones import FVGTracker, LiquidityTracker, OTECalculator, OrderBlockTracker

CONFIDENCE_WEIGHTS = {
    "liquidity_sweep": 20.0,
    "structure_choch": 20.0,
    "order_block": 14.0,
    "fvg": 12.0,
    "ote": 12.0,
    "structure_bos": 12.0,
    "trend_alignment": 10.0,
    "volume": 6.0,
    "premium_discount": 6.0,
    "rr": 4.0,
}

STRATEGY_BASE_CONFIDENCE = {
    "smc": 34.0,
    "ifvg": 28.0,
    "ote": 26.0,
    "pb": 24.0,
}

STRATEGY_LABELS = {
    "smc": "SMC 反转",
    "ifvg": "IFVG 反转",
    "ote": "OTE 回调",
    "pb": "PB 回踩突破",
}


@dataclass(slots=True)
class Analysis:
    """Full analysis result for one symbol / timeframe."""

    symbol: str
    timeframe: str
    candles: pd.DataFrame
    swings: list[Swing] = field(default_factory=list)
    structure: list[StructureEvent] = field(default_factory=list)
    fvgs: list[FVG] = field(default_factory=list)
    order_blocks: list[OrderBlock] = field(default_factory=list)
    liquidity: list[LiquidityLevel] = field(default_factory=list)
    sweeps: list[dict] = field(default_factory=list)
    ote_bullish: OTEZone | None = None
    ote_bearish: OTEZone | None = None
    signals: list[Signal] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    premium_discount: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    atr_series: np.ndarray = field(default_factory=lambda: np.zeros(0))
    ema_fast: np.ndarray = field(default_factory=lambda: np.zeros(0))
    ema_slow: np.ndarray = field(default_factory=lambda: np.zeros(0))

    @property
    def last_index(self) -> int:
        return max(0, len(self.candles) - 1)

    def signals_as_dicts(self, limit: int = 40) -> list[dict[str, Any]]:
        """Most recent signals as API-ready dictionaries."""
        return [signal.to_dict() for signal in self.signals[-limit:]][::-1]


class SMCEngine:
    """Detects structure, liquidity, imbalance and value zones and emits trade setups."""

    def __init__(self, strategy: StrategyConfig | None = None) -> None:
        self.config = strategy or StrategyConfig()

    # ------------------------------------------------------------------ helpers
    def _build_signal(
        self,
        *,
        index: int,
        ts: int,
        side: str,
        strategy: str,
        entry: float,
        stop: float,
        reasons: list[str],
        factors: list[str],
        meta: dict[str, Any] | None = None,
    ) -> Signal | None:
        """Assemble a signal when it passes the configured quality gates."""
        risk = abs(entry - stop)
        if risk <= 0 or not np.isfinite(risk) or not np.isfinite(entry):
            return None
        direction = 1.0 if side == "long" else -1.0
        target = entry + direction * risk * self.config.target_rr
        confidence = STRATEGY_BASE_CONFIDENCE.get(strategy, 20.0) + sum(
            CONFIDENCE_WEIGHTS.get(key, 0.0) for key in factors
        )
        confidence = float(min(99.0, max(0.0, confidence)))
        rr = safe_div(abs(target - entry), risk, 0.0)
        if rr < self.config.min_rr or confidence < self.config.min_confidence:
            return None
        return Signal(
            id=f"sig-{index}-{strategy}",
            index=index,
            ts=ts,
            side=side,
            strategy=strategy,
            entry=entry,
            stop=stop,
            take_profit=target,
            confidence=confidence,
            rr=rr,
            reasons=reasons,
            meta=meta or {},
        )

    def _order_block_for_break(
        self,
        candles: pd.DataFrame,
        break_index: int,
        side: str,
    ) -> tuple[int, float, float] | None:
        """Locate the last opposite-coloured candle before a structural break."""
        open_ = candles["open"].to_numpy()
        close_ = candles["close"].to_numpy()
        high = candles["high"].to_numpy()
        low = candles["low"].to_numpy()
        start = max(0, break_index - max(1, int(self.config.order_block_lookback)))
        for index in range(break_index - 1, start - 1, -1):
            is_down = close_[index] < open_[index]
            if side == "bullish" and is_down:
                return index, float(low[index]), float(high[index])
            if side == "bearish" and not is_down:
                return index, float(low[index]), float(high[index])
        return None

    @staticmethod
    def _last_swing_of_kind(swings: list[Swing], kind: str) -> Swing | None:
        for swing in reversed(swings):
            if swing.kind == kind:
                return swing
        return None

    @staticmethod
    def _nearest_block(blocks: OrderBlockTracker, index: int, side: str) -> OrderBlock | None:
        best: OrderBlock | None = None
        for block in blocks.blocks:
            if block.confirmed_index > index or block.side != side:
                continue
            if best is None or block.confirmed_index > best.confirmed_index:
                best = block
        return best

    @staticmethod
    def _confluent_gap(
        fvgs: FVGTracker, index: int, side: str, block: OrderBlock
    ) -> FVG | None:
        for gap in fvgs.gaps:
            if gap.confirmed_index > index:
                continue
            if gap.effective_side_at(index) != side:
                continue
            if gap.status_at(index) not in {"open", "filled", "inverted"}:
                continue
            if gap.bottom <= block.top and gap.top >= block.bottom:
                return gap
        return None

    # --------------------------------------------------------------------- main
    def run(
        self,
        candles: pd.DataFrame,
        symbol: str = "BTC/USDT:USDT",
        timeframe: str = "15m",
    ) -> Analysis:
        """Run the full analysis over ``candles``."""
        analysis = Analysis(symbol=symbol, timeframe=timeframe, candles=candles)
        if candles is None or candles.empty:
            analysis.stats = self._empty_stats()
            analysis.notes = ["暂无行情数据，无法生成分析。"]
            return analysis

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

        left = max(1, int(self.config.swing_length))
        right = left
        pivot_highs, pivot_lows = pivot_candidates(high, low, left, right)
        pivot_by_confirm: dict[int, tuple[str, int]] = {}
        for pivot in pivot_highs:
            pivot_by_confirm[pivot + right] = ("high", pivot)
        for pivot in pivot_lows:
            pivot_by_confirm.setdefault(pivot + right, ("low", pivot))

        structure = StructureTracker()
        fvg_tracker = FVGTracker()
        ob_tracker = OrderBlockTracker()
        liquidity = LiquidityTracker()
        ote = OTECalculator()
        ote.set_ratios(self.config.ote_start, self.config.ote_end)

        signals: list[Signal] = []
        last_event: StructureEvent | None = None
        last_signal_index: dict[str, int] = {}
        used_gaps: dict[str, int] = {}

        for index in range(total):
            bar_ts = int(ts[index])
            bar_high = float(high[index])
            bar_low = float(low[index])
            bar_close = float(close[index])
            bar_open = float(open_[index])
            atr_value = float(atr[index]) if np.isfinite(atr[index]) else 0.0
            buffer = self.config.stop_buffer_atr * atr_value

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
                structure.add_swing(swing)
                liquidity.set_tolerance(self.config.equal_level_tolerance_atr)
                liquidity.add_swing(swing, atr_value)

                if kind == "high":
                    prior_low = self._last_swing_of_kind(structure.swings[:-1], "low")
                    if prior_low is not None:
                        ote.add_bullish(
                            prior_low.price, swing.price, index, bar_ts, prior_low.index
                        )
                else:
                    prior_high = self._last_swing_of_kind(structure.swings[:-1], "high")
                    if prior_high is not None:
                        ote.add_bearish(
                            prior_high.price, swing.price, index, bar_ts, prior_high.index
                        )

            event = structure.update(index, bar_ts, bar_close)
            if event is not None:
                last_event = event
                found = self._order_block_for_break(candles, index, event.side)
                if found is not None:
                    ob_index, ob_bottom, ob_top = found
                    displacement = abs(bar_close - bar_open) / max(atr_value, 1e-9)
                    block = ob_tracker.add(
                        side=event.side,
                        top=ob_top,
                        bottom=ob_bottom,
                        index=index,
                        ts=bar_ts,
                        displacement_atr=displacement,
                    )
                    block.start_index = ob_index

            if index >= 2:
                if bar_low > float(high[index - 2]):
                    ratio = safe_div(float(volume[index]), float(avg_volume[index]), 1.0)
                    fvg_tracker.add(
                        "bullish",
                        float(high[index - 2]),
                        bar_low,
                        index,
                        bar_ts,
                        ratio,
                    )
                elif bar_high < float(low[index - 2]):
                    ratio = safe_div(float(volume[index]), float(avg_volume[index]), 1.0)
                    fvg_tracker.add(
                        "bearish",
                        bar_high,
                        float(low[index - 2]),
                        index,
                        bar_ts,
                        ratio,
                    )

            fvg_tracker.update(index, bar_high, bar_low, bar_close)
            ob_tracker.update(index, bar_high, bar_low)
            liquidity.update(index, bar_ts, bar_high, bar_low, bar_close)

            signal = self._evaluate_setups(
                index=index,
                ts=bar_ts,
                high=bar_high,
                low=bar_low,
                close=bar_close,
                open_=bar_open,
                atr=atr_value,
                buffer=buffer,
                volume_ratio=safe_div(float(volume[index]), float(avg_volume[index]), 1.0),
                ema_fast=float(ema_fast[index]),
                ema_slow=float(ema_slow[index]),
                structure=structure,
                last_event=last_event,
                fvgs=fvg_tracker,
                blocks=ob_tracker,
                liquidity=liquidity,
                ote=ote,
            )
            cooldown = max(0, int(self.config.signal_cooldown_bars))
            if signal is not None:
                key = f"{signal.strategy}:{signal.side}"
                previous = last_signal_index.get(key)
                if previous is not None and index - previous < cooldown:
                    signal = None
            if signal is not None:
                gap_id = str(signal.meta.get("gap_id", ""))
                if gap_id:
                    previous_gap = used_gaps.get(gap_id)
                    if previous_gap is not None and index - previous_gap < cooldown:
                        signal = None
                    else:
                        used_gaps[gap_id] = index
            if signal is not None:
                last_signal_index[f"{signal.strategy}:{signal.side}"] = index
                signals.append(signal)

        analysis.swings = structure.swings
        analysis.structure = structure.events
        analysis.fvgs = fvg_tracker.gaps
        analysis.order_blocks = ob_tracker.blocks
        analysis.liquidity = liquidity.levels
        analysis.sweeps = liquidity.sweeps
        analysis.ote_bullish = ote.latest("bullish")
        analysis.ote_bearish = ote.latest("bearish")
        analysis.signals = signals
        analysis.atr_series = atr
        analysis.ema_fast = ema_fast
        analysis.ema_slow = ema_slow
        analysis.premium_discount = self._premium_discount(structure, close)
        analysis.stats = self._compute_stats(
            analysis, close, high, low, volume, atr, ema_fast, ema_slow, structure
        )
        analysis.notes = self._build_notes(analysis, structure)
        return analysis

    # -------------------------------------------------------------- setup logic
    def _evaluate_setups(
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
        structure: StructureTracker,
        last_event: StructureEvent | None,
        fvgs: FVGTracker,
        blocks: OrderBlockTracker,
        liquidity: LiquidityTracker,
        ote: OTECalculator,
    ) -> Signal | None:
        """Score every strategy family for the current bar and return the best setup."""
        candidates: list[Signal] = []
        enabled = {str(name).lower() for name in self.config.enabled_strategies}
        bullish_bias = bool(
            np.isfinite(ema_fast) and np.isfinite(ema_slow) and ema_fast > ema_slow
        )
        bearish_bias = bool(
            np.isfinite(ema_fast) and np.isfinite(ema_slow) and ema_fast < ema_slow
        )

        if "smc" in enabled:
            candidates.extend(
                self._smc_setup(
                    index=index,
                    ts=ts,
                    close=close,
                    atr=atr,
                    buffer=buffer,
                    structure=structure,
                    liquidity=liquidity,
                    blocks=blocks,
                    volume_ratio=volume_ratio,
                    bullish_bias=bullish_bias,
                    bearish_bias=bearish_bias,
                )
            )
        if "ifvg" in enabled:
            candidates.extend(
                self._ifvg_setup(
                    index=index,
                    ts=ts,
                    high=high,
                    low=low,
                    close=close,
                    atr=atr,
                    buffer=buffer,
                    fvgs=fvgs,
                    volume_ratio=volume_ratio,
                    bullish_bias=bullish_bias,
                    bearish_bias=bearish_bias,
                )
            )
        if "ote" in enabled:
            candidates.extend(
                self._ote_setup(
                    index=index,
                    ts=ts,
                    high=high,
                    low=low,
                    close=close,
                    atr=atr,
                    buffer=buffer,
                    ote=ote,
                    structure=structure,
                    volume_ratio=volume_ratio,
                )
            )
        if "pb" in enabled:
            candidates.extend(
                self._pb_setup(
                    index=index,
                    ts=ts,
                    high=high,
                    low=low,
                    close=close,
                    atr=atr,
                    buffer=buffer,
                    blocks=blocks,
                    fvgs=fvgs,
                    structure=structure,
                    bullish_bias=bullish_bias,
                    bearish_bias=bearish_bias,
                    volume_ratio=volume_ratio,
                )
            )
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item.confidence, item.rr), reverse=True)
        return candidates[0]

    def _smc_setup(
        self,
        *,
        index: int,
        ts: int,
        close: float,
        atr: float,
        buffer: float,
        structure: StructureTracker,
        liquidity: LiquidityTracker,
        blocks: OrderBlockTracker,
        volume_ratio: float,
        bullish_bias: bool,
        bearish_bias: bool,
    ) -> list[Signal]:
        """Liquidity sweep plus market-structure-shift reversal."""
        out: list[Signal] = []
        event = structure.events[-1] if structure.events else None
        if event is None or event.index != index or event.kind != "CHoCH":
            return out
        window = max(1, int(self.config.sweep_lookback))
        expected_raid = "bullish" if event.side == "bullish" else "bearish"
        sweep = None
        for candidate in reversed(liquidity.sweeps):
            if candidate["index"] <= index and index - candidate["index"] <= window:
                if candidate["side"] == expected_raid:
                    sweep = candidate
                    break
        if sweep is None:
            return out

        side = "long" if event.side == "bullish" else "short"
        reasons = [
            f"扫除{'下方' if expected_raid == 'bullish' else '上方'}流动性池"
            f"（{sweep['touches']} 次触达）",
            f"{event.kind} 结构确认",
        ]
        factors = ["liquidity_sweep", "structure_choch"]

        block = self._nearest_block(blocks, index, event.side)
        stop_price: float | None = None
        if block is not None:
            reasons.append("订单块共振（位移确认）")
            factors.append("order_block")
            stop_price = block.bottom if side == "long" else block.top
        if stop_price is None:
            stop_price = float(sweep["price"])
        stop = stop_price - buffer if side == "long" else stop_price + buffer
        if volume_ratio > 1.2:
            reasons.append("成交量放大确认位移")
            factors.append("volume")
        if (side == "long" and bullish_bias) or (side == "short" and bearish_bias):
            reasons.append("均线方向一致")
            factors.append("trend_alignment")
        signal = self._build_signal(
            index=index,
            ts=ts,
            side=side,
            strategy="smc",
            entry=close,
            stop=stop,
            reasons=reasons,
            factors=factors,
            meta={"event": event.kind, "sweep_price": float(sweep["price"])},
        )
        if signal is not None:
            out.append(signal)
        return out

    def _ifvg_setup(
        self,
        *,
        index: int,
        ts: int,
        high: float,
        low: float,
        close: float,
        atr: float,
        buffer: float,
        fvgs: FVGTracker,
        volume_ratio: float,
        bullish_bias: bool,
        bearish_bias: bool,
    ) -> list[Signal]:
        """Retest of an inverted fair value gap acting as support or resistance."""
        out: list[Signal] = []
        for gap in fvgs.gaps:
            if gap.confirmed_index > index:
                continue
            if gap.status_at(index) != "inverted":
                continue
            effective = gap.effective_side_at(index)
            if not (low <= gap.top and high >= gap.bottom):
                continue
            if effective == "bullish" and close > gap.top:
                side = "long"
                stop = gap.bottom - buffer
                reasons = [
                    "回踩 IFVG 缺口获得支撑（缺口反向确认）",
                    "收盘重新站上缺口上沿",
                ]
                factors = ["fvg"]
                if bullish_bias:
                    reasons.append("均线方向一致（多头）")
                    factors.append("trend_alignment")
                if volume_ratio > 1.15:
                    factors.append("volume")
                    reasons.append("成交量放大")
            elif effective == "bearish" and close < gap.bottom:
                side = "short"
                stop = gap.top + buffer
                reasons = [
                    "回踩 IFVG 缺口受阻（缺口反向确认）",
                    "收盘重新跌破缺口下沿",
                ]
                factors = ["fvg"]
                if bearish_bias:
                    reasons.append("均线方向一致（空头）")
                    factors.append("trend_alignment")
                if volume_ratio > 1.15:
                    factors.append("volume")
                    reasons.append("成交量放大")
            else:
                continue
            signal = self._build_signal(
                index=index,
                ts=ts,
                side=side,
                strategy="ifvg",
                entry=close,
                stop=stop,
                reasons=reasons,
                factors=factors,
                meta={"gap_id": gap.id, "gap_top": gap.top, "gap_bottom": gap.bottom},
            )
            if signal is not None:
                out.append(signal)
        return out

    def _ote_setup(
        self,
        *,
        index: int,
        ts: int,
        high: float,
        low: float,
        close: float,
        atr: float,
        buffer: float,
        ote: OTECalculator,
        structure: StructureTracker,
        volume_ratio: float,
    ) -> list[Signal]:
        """Pullback into the 0.618-0.79 optimal-trade-entry band."""
        out: list[Signal] = []
        zone = ote.latest("bullish")
        max_age = max(1, int(self.config.ote_max_age_bars))
        if zone is not None and zone.end_index <= index and index - zone.end_index <= max_age:
            leg = zone.impulse_high - zone.impulse_low
            if leg > atr * 1.5 and low <= zone.high and high >= zone.low:
                if structure.trend in {"bullish", "neutral"}:
                    stop = min(zone.low, zone.impulse_low) - buffer
                    reasons = [
                        f"价格进入 OTE 回调区 {zone.low:.2f}-{zone.high:.2f}",
                        "0.618-0.79 斐波那契最优入场带",
                    ]
                    factors = ["ote"]
                    if volume_ratio > 1.15:
                        factors.append("volume")
                        reasons.append("成交量放大")
                    signal = self._build_signal(
                        index=index,
                        ts=ts,
                        side="long",
                        strategy="ote",
                        entry=close,
                        stop=stop,
                        reasons=reasons,
                        factors=factors,
                        meta={"zone_low": zone.low, "zone_high": zone.high},
                    )
                    if signal is not None:
                        out.append(signal)
        zone = ote.latest("bearish")
        if zone is not None and zone.end_index <= index and index - zone.end_index <= max_age:
            leg = zone.impulse_high - zone.impulse_low
            if leg > atr * 1.5 and high >= zone.low and low <= zone.high:
                if structure.trend in {"bearish", "neutral"}:
                    stop = max(zone.high, zone.impulse_high) + buffer
                    reasons = [
                        f"价格进入 OTE 回调区 {zone.low:.2f}-{zone.high:.2f}",
                        "0.618-0.79 斐波那契最优入场带（做空镜像）",
                    ]
                    factors = ["ote"]
                    if volume_ratio > 1.15:
                        factors.append("volume")
                        reasons.append("成交量放大")
                    signal = self._build_signal(
                        index=index,
                        ts=ts,
                        side="short",
                        strategy="ote",
                        entry=close,
                        stop=stop,
                        reasons=reasons,
                        factors=factors,
                        meta={"zone_low": zone.low, "zone_high": zone.high},
                    )
                    if signal is not None:
                        out.append(signal)
        return out

    def _pb_setup(
        self,
        *,
        index: int,
        ts: int,
        high: float,
        low: float,
        close: float,
        atr: float,
        buffer: float,
        blocks: OrderBlockTracker,
        fvgs: FVGTracker,
        structure: StructureTracker,
        bullish_bias: bool,
        bearish_bias: bool,
        volume_ratio: float,
    ) -> list[Signal]:
        """PB (pullback breakout): trend-aligned pullback into value, then micro break."""
        out: list[Signal] = []
        for block in blocks.blocks:
            if block.confirmed_index > index or block.side != "bullish":
                continue
            if not bullish_bias or structure.trend != "bullish":
                continue
            if block.mitigated_index is None or block.mitigated_index > index:
                continue
            if index - block.mitigated_index > 16:
                continue
            if close <= block.top:
                continue
            reasons = [
                "PB 回踩订单块后突破区块高点",
                f"订单块 {block.bottom:.2f}-{block.top:.2f} 回踩确认",
            ]
            factors = ["order_block", "structure_bos"]
            if volume_ratio > 1.15:
                factors.append("volume")
                reasons.append("突破时成交量放大")
            gap = self._confluent_gap(fvgs, index, "bullish", block)
            if gap is not None:
                factors.append("fvg")
                reasons.append("FVG 缺口叠加共振")
            stop = block.bottom - buffer
            signal = self._build_signal(
                index=index,
                ts=ts,
                side="long",
                strategy="pb",
                entry=close,
                stop=stop,
                reasons=reasons,
                factors=factors,
                meta={"block_id": block.id},
            )
            if signal is not None:
                out.append(signal)

        for block in blocks.blocks:
            if block.confirmed_index > index or block.side != "bearish":
                continue
            if not bearish_bias or structure.trend != "bearish":
                continue
            if block.mitigated_index is None or block.mitigated_index > index:
                continue
            if index - block.mitigated_index > 16:
                continue
            if close >= block.bottom:
                continue
            reasons = [
                "PB 回踩订单块后跌破区块低点",
                f"订单块 {block.bottom:.2f}-{block.top:.2f} 回踩确认（做空）",
            ]
            factors = ["order_block", "structure_bos"]
            if volume_ratio > 1.15:
                factors.append("volume")
                reasons.append("跌破时成交量放大")
            gap = self._confluent_gap(fvgs, index, "bearish", block)
            if gap is not None:
                factors.append("fvg")
                reasons.append("FVG 缺口叠加共振")
            stop = block.top + buffer
            signal = self._build_signal(
                index=index,
                ts=ts,
                side="short",
                strategy="pb",
                entry=close,
                stop=stop,
                reasons=reasons,
                factors=factors,
                meta={"block_id": block.id},
            )
            if signal is not None:
                out.append(signal)
        return out

    # ------------------------------------------------------------------ context
    def _premium_discount(
        self, structure: StructureTracker, close: np.ndarray
    ) -> dict[str, Any]:
        """Dealing range, equilibrium and the current premium/discount state."""
        high = structure.recent_swing_high.price if structure.recent_swing_high else 0.0
        low = structure.recent_swing_low.price if structure.recent_swing_low else 0.0
        if high <= 0 or low <= 0 or high <= low:
            return {
                "equilibrium": 0.0,
                "range_high": 0.0,
                "range_low": 0.0,
                "zone": "unknown",
            }
        equilibrium = (high + low) / 2.0
        price = float(close[-1]) if len(close) else equilibrium
        zone = "premium" if price > equilibrium else "discount"
        return {
            "equilibrium": equilibrium,
            "range_high": high,
            "range_low": low,
            "zone": zone,
        }

    def _empty_stats(self) -> dict[str, Any]:
        return {
            "price": 0.0,
            "change_pct": 0.0,
            "high_24h": 0.0,
            "low_24h": 0.0,
            "volume_24h": 0.0,
            "atr": 0.0,
            "trend": "unknown",
            "bias_score": 0.0,
            "regime": "unknown",
            "equilibrium": 0.0,
            "liquidity_bias": "unknown",
        }

    def _compute_stats(
        self,
        analysis: Analysis,
        close: np.ndarray,
        high: np.ndarray,
        low: np.ndarray,
        volume: np.ndarray,
        atr: np.ndarray,
        ema_fast: np.ndarray,
        ema_slow: np.ndarray,
        structure: StructureTracker,
    ) -> dict[str, Any]:
        """Aggregate market context used by the dashboard and risk sizing."""
        total = len(close)
        try:
            bar_ms = max(1, timeframe_to_ms(analysis.timeframe))
        except ValueError:
            bar_ms = 15 * 60_000
        bars_24h = max(1, int(round(86_400_000 / bar_ms)))
        window = min(bars_24h, total)
        price = float(close[-1])
        reference = float(close[-window]) if window else price
        change_pct = safe_div(price - reference, reference, 0.0) * 100.0
        atr_value = float(atr[-1]) if total and np.isfinite(atr[-1]) else 0.0
        fast = float(ema_fast[-1]) if total and np.isfinite(ema_fast[-1]) else price
        slow = float(ema_slow[-1]) if total and np.isfinite(ema_slow[-1]) else price
        spread = abs(fast - slow)

        if structure.trend == "bullish" and fast > slow:
            trend = "up"
        elif structure.trend == "bearish" and fast < slow:
            trend = "down"
        elif fast > slow:
            trend = "up_weak"
        elif fast < slow:
            trend = "down_weak"
        else:
            trend = "range"

        regime = "trending" if (atr_value > 0 and spread > atr_value * 1.2) else "ranging"

        bias = 0.0
        bias += 25.0 if fast > slow else -25.0
        if structure.trend == "bullish":
            bias += 25.0
        elif structure.trend == "bearish":
            bias -= 25.0
        premium = analysis.premium_discount
        if premium.get("zone") == "discount":
            bias += 12.0
        elif premium.get("zone") == "premium":
            bias -= 12.0
        recent = [s for s in analysis.sweeps if s["index"] >= total - 24]
        if any(s["side"] == "bullish" for s in recent):
            bias += 10.0
        if any(s["side"] == "bearish" for s in recent):
            bias -= 10.0
        bias = float(max(0.0, min(100.0, 50.0 + bias * 0.5)))

        buy_side = [
            level
            for level in analysis.liquidity
            if level.side == "buy_side" and level.swept_index is None and level.price > price
        ]
        sell_side = [
            level
            for level in analysis.liquidity
            if level.side == "sell_side" and level.swept_index is None and level.price < price
        ]
        if len(buy_side) > len(sell_side) * 1.4:
            liquidity_bias = "above"
        elif len(sell_side) > len(buy_side) * 1.4:
            liquidity_bias = "below"
        else:
            liquidity_bias = "balanced"

        return {
            "price": price,
            "change_pct": change_pct,
            "high_24h": float(np.max(high[-window:])) if window else price,
            "low_24h": float(np.min(low[-window:])) if window else price,
            "volume_24h": float(np.sum(volume[-window:])) if window else 0.0,
            "atr": atr_value,
            "trend": trend,
            "bias_score": bias,
            "regime": regime,
            "equilibrium": float(premium.get("equilibrium", 0.0)),
            "liquidity_bias": liquidity_bias,
            "ema_fast": fast,
            "ema_slow": slow,
            "structure_trend": structure.trend,
        }

    def _build_notes(self, analysis: Analysis, structure: StructureTracker) -> list[str]:
        """Human readable market commentary derived only from measured state."""
        stats = analysis.stats
        notes: list[str] = []
        trend_text = {
            "up": "多头",
            "down": "空头",
            "up_weak": "弱多",
            "down_weak": "弱空",
            "range": "震荡",
            "unknown": "未知",
        }.get(str(stats.get("trend")), "震荡")
        notes.append(
            f"当前结构判定为{trend_text}，ATR(14)={stats.get('atr', 0):.2f}，"
            f"24h 涨跌 {stats.get('change_pct', 0):+.2f}%。"
        )
        premium = analysis.premium_discount
        if premium.get("equilibrium"):
            zone_text = "溢价区" if premium.get("zone") == "premium" else "折价区"
            notes.append(
                f"交易区间 {premium['range_low']:.2f} - {premium['range_high']:.2f}，"
                f"均衡线 {premium['equilibrium']:.2f}，现价处于{zone_text}。"
            )
        bias = float(stats.get("bias_score", 0.0))
        notes.append(
            f"综合偏向评分 {bias:.0f}/100"
            f"（{'偏多' if bias >= 60 else '偏空' if bias <= 40 else '中性'}），"
            f"市场状态：{'趋势' if stats.get('regime') == 'trending' else '震荡'}。"
        )
        if analysis.sweeps:
            last = analysis.sweeps[-1]
            direction = "扫除上方流动性" if last["side"] == "bearish" else "扫除下方流动性"
            notes.append(f"最近一次{direction}（{last['kind']}，{last['touches']} 次触达）。")
        if structure.events:
            from datetime import datetime, timezone, timedelta
            last_event = structure.events[-1]
            when = datetime.fromtimestamp(last_event.ts / 1000, tz=timezone(timedelta(hours=8))).strftime("%m-%d %H:%M")
            kind_cn = {"BOS": "顺势突破 BOS", "CHoCH": "结构反转 CHoCH"}.get(last_event.kind, last_event.kind)
            notes.append(
                f"最近结构事件：{kind_cn}"
                f"（{'向上' if last_event.side == 'bullish' else '向下'}），发生在 {when}。"
            )
        last_ts = int(analysis.candles["ts"].iloc[-1]) if len(analysis.candles) else 0
        step_ms = int(analysis.candles["ts"].iloc[1]) - int(analysis.candles["ts"].iloc[0]) if len(analysis.candles) > 1 else 900_000
        recent_cutoff = last_ts - max(2, int(self.config.signal_cooldown_bars) + 4) * max(step_ms, 1)
        active = [s for s in analysis.signals if s.ts >= recent_cutoff]
        if active:
            best = max(active, key=lambda item: (item.ts, item.confidence))
            notes.append(
                f"当前最佳机会：{STRATEGY_LABELS.get(best.strategy, best.strategy)} "
                f"{'做多' if best.side == 'long' else '做空'}，"
                f"置信度 {best.confidence:.0f}，盈亏比 {best.rr:.2f}。"
            )
        else:
            notes.append("当前无满足阈值的高质量入场信号，等待结构进一步确认。")
        return notes

