"""Causal port of the community SMC library's detectors.

The upstream ``smartmoneyconcepts`` package is a full-history implementation:
its rows are computed with forward windows, so it cannot be replayed bar by
bar.  This module re-implements the *same definitions* in one causal pass over
the candles, so every object is stamped with the bar at which it became
knowable (``confirmed_index``) and can be fed to a backtest or a paper desk
without look-ahead.

Ported definitions (all from ``smartmoneyconcepts.smc.smc`` 0.0.27, MIT):

* swings - pivot high/low over ``[p - n + 1, p + n]`` with strict alternation
  (earlier pivot wins ties).  A pivot at ``p`` is known at ``p + n``.
* structure - the 4-swing BOS/CHoCH pattern.  The library flags the pattern at
  the second swing of the four and reports the first close beyond its level;
  causally the pattern is only known when the fourth swing is confirmed, so
  the break is searched from that confirmation bar onwards.
* FVG - three-candle gap whose middle candle closes in the gap's direction
  (the library's body-direction filter; Axiom's engine has no such filter).
* order blocks - the candle with the extreme low (high) between a swing and
  the bar that closes beyond it, plus the library's volume strength score
  (``min(vol[t] + vol[t-1], vol[t-2]) / max(...) * 100``); after price trades
  through the block it becomes a "breaker" and is dropped once price closes
  back beyond the opposite edge.
* liquidity - equal highs/lows clustered within ``range_percent`` of the
  dealing range.  The library measures the range on the whole history, which
  leaks the future; here a trailing window of ``range_lookback`` bars is used.
  A pool is swept when price trades ``pip_range`` beyond it.
* retracement - pullback depth of the current leg in percent (0 = at the
  extreme, 100 = full retrace), the basis of the OTE band.
* previous day high/low - the previous UTC calendar day's high and low, with
  intraday "broken" flags.

The port also emits candidate signals (``cm_ifvg``, ``cm_smc``, ``cm_pb``) in
the same :class:`axiom_perp.analysis.models.Signal` shape as the main engine so
they can be scored with the same significance gate.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from ..utils import safe_div
from .indicators import wilder_atr
from .models import Signal

COMMUNITY_SIGNAL_LABELS = {
    "cm_ifvg": "社区口径 IFVG 回踩",
    "cm_smc": "社区口径 扫流动性 + CHoCH",
    "cm_pb": "社区口径 订单块回踩",
}


@dataclass(slots=True)
class CommunityConfig:
    """Parameters of the causal community detector (mirrors the library's knobs)."""

    swing_length: int = 3
    range_percent: float = 0.01
    range_lookback: int = 200
    stop_buffer_atr: float = 0.18
    target_rr: float = 2.5
    sweep_lookback: int = 6
    signal_cooldown_bars: int = 6
    min_ob_strength_pct: float = 0.0
    ob_max_age_bars: int = 48
    enabled_signals: tuple[str, ...] = ("cm_ifvg", "cm_smc", "cm_pb")
    warmup_bars: int = 20


@dataclass(slots=True)
class CommunitySwing:
    """A pivot confirmed ``swing_length`` bars after the pivot itself."""

    index: int
    confirmed_index: int
    kind: str  # "high" | "low"
    price: float
    ts: int


@dataclass(slots=True)
class CommunityStructureEvent:
    """A BOS/CHoCH of the 4-swing pattern, stamped with its causal confirmation."""

    index: int  # flagged swing bar (second of the four)
    confirmed_index: int  # first bar at which the break is knowable
    kind: str  # "BOS" | "CHoCH"
    side: str  # "bullish" | "bearish"
    price: float  # the broken level
    ts: int
    broken_index: int


@dataclass(slots=True)
class CommunityFVG:
    """Fair value gap with the library's body-direction filter."""

    id: str
    side: str
    top: float
    bottom: float
    index: int  # the impulse (middle) bar
    confirmed_index: int  # the first bar at which the gap exists
    ts: int
    filled_index: int | None = None
    invalidated_index: int | None = None
    inverted_index: int | None = None

    def status_at(self, index: int) -> str:
        if self.inverted_index is not None and index >= self.inverted_index:
            return "inverted"
        if self.invalidated_index is not None and index >= self.invalidated_index:
            return "invalidated"
        if self.filled_index is not None and index >= self.filled_index:
            return "filled"
        return "open"

    def effective_side_at(self, index: int) -> str:
        if self.inverted_index is not None and index >= self.inverted_index:
            return "bearish" if self.side == "bullish" else "bullish"
        return self.side


@dataclass(slots=True)
class CommunityOrderBlock:
    """Order block built from the extreme candle between a swing and its break."""

    id: str
    side: str
    top: float
    bottom: float
    index: int  # the order-block candle
    confirmed_index: int  # the bar whose close broke the swing
    ts: int
    swing_index: int
    strength_pct: float
    volume: float
    mitigated_index: int | None = None  # price traded through the far edge
    invalidated_index: int | None = None  # breaker failed: price closed back beyond

    def status_at(self, index: int) -> str:
        if self.invalidated_index is not None and index >= self.invalidated_index:
            return "invalidated"
        if self.mitigated_index is not None and index >= self.mitigated_index:
            return "mitigated"
        return "active"


@dataclass(slots=True)
class CommunityLiquidityPool:
    """Equal highs/lows clustered within the dealing-range tolerance."""

    id: str
    side: str  # "buy_side" | "sell_side"
    level: float
    touches: int
    first_index: int
    last_index: int
    confirmed_index: int
    ts: int
    pip_range: float
    swept_index: int | None = None

    @property
    def equal(self) -> bool:
        return self.touches > 1


@dataclass(slots=True)
class CommunityAnalysis:
    """Everything the causal community detector knows about one candle series."""

    symbol: str
    timeframe: str
    candles: pd.DataFrame
    swings: list[CommunitySwing] = field(default_factory=list)
    structure: list[CommunityStructureEvent] = field(default_factory=list)
    fvgs: list[CommunityFVG] = field(default_factory=list)
    order_blocks: list[CommunityOrderBlock] = field(default_factory=list)
    liquidity: list[CommunityLiquidityPool] = field(default_factory=list)
    retracement: np.ndarray = field(default_factory=lambda: np.zeros(0))
    deepest_retracement: np.ndarray = field(default_factory=lambda: np.zeros(0))
    leg_direction: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype="int8"))
    previous_high: np.ndarray = field(default_factory=lambda: np.zeros(0))
    previous_low: np.ndarray = field(default_factory=lambda: np.zeros(0))
    broken_high: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=bool))
    broken_low: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=bool))
    atr: np.ndarray = field(default_factory=lambda: np.zeros(0))
    signals: list[Signal] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)

    @property
    def last_index(self) -> int:
        return max(0, len(self.candles) - 1)

    def in_ote_band(self, index: int, start: float = 0.618, end: float = 0.79) -> bool:
        """True when the pullback depth at ``index`` sits inside the OTE band."""
        if index < 0 or index >= len(self.retracement):
            return False
        value = float(self.retracement[index])
        return bool(np.isfinite(value) and start <= value <= end)


@dataclass
class _Flag:
    index: int
    level: float
    side: str
    kind: str
    alive: bool = True
    first_cross: int | None = None


def _alternate(alt: list[CommunitySwing], swing: CommunitySwing) -> None:
    """Append ``swing`` keeping strict alternation; the earlier pivot wins ties."""
    if alt and alt[-1].kind == swing.kind:
        better = (swing.kind == "high" and swing.price > alt[-1].price) or (
            swing.kind == "low" and swing.price < alt[-1].price
        )
        if better:
            alt[-1] = swing
        return
    alt.append(swing)


def _strength(volume: np.ndarray, bar: int, bullish: bool) -> tuple[float, float]:
    """The library's OB strength: three-bar volume balance around the break."""
    vol_cur = float(volume[bar])
    vol_prev1 = float(volume[bar - 1]) if bar >= 1 else 0.0
    vol_prev2 = float(volume[bar - 2]) if bar >= 2 else 0.0
    if bullish:
        low_volume, high_volume = vol_prev2, vol_cur + vol_prev1
    else:
        low_volume, high_volume = vol_cur + vol_prev1, vol_prev2
    top = max(low_volume, high_volume)
    strength = (min(low_volume, high_volume) / top * 100.0) if top != 0 else 100.0
    return strength, vol_cur + vol_prev1 + vol_prev2


def _pivot_candidates(high: np.ndarray, low: np.ndarray, length: int) -> list[tuple[int, str, float]]:
    """Raw pivots in bar order (the library's rolling-max definition, no uniqueness)."""
    out: list[tuple[int, str, float]] = []
    total = high.size
    for position in range(length, total - length):
        window_high = high[position - length + 1 : position + length + 1]
        if high[position] == window_high.max():
            out.append((position, "high", float(high[position])))
            continue
        window_low = low[position - length + 1 : position + length + 1]
        if low[position] == window_low.min():
            out.append((position, "low", float(low[position])))
    return out


class CommunityDetector:
    """One causal pass producing community-definition objects and candidate signals."""

    def __init__(self, config: CommunityConfig | None = None) -> None:
        self.config = config or CommunityConfig()

    # ------------------------------------------------------------------ main
    def run(
        self,
        candles: pd.DataFrame,
        symbol: str = "BTC/USDT:USDT",
        timeframe: str = "15m",
    ) -> CommunityAnalysis:
        cfg = self.config
        analysis = CommunityAnalysis(symbol=symbol, timeframe=timeframe, candles=candles)
        if candles is None or len(candles) == 0:
            analysis.stats = {"bars": 0, "signals": 0}
            return analysis
        missing = [name for name in ("ts", "open", "high", "low", "close", "volume") if name not in candles.columns]
        if missing:
            raise ValueError(f"candle frame missing columns: {missing}")

        ts = candles["ts"].to_numpy(dtype="int64")
        open_ = candles["open"].to_numpy(dtype="float64")
        high = candles["high"].to_numpy(dtype="float64")
        low = candles["low"].to_numpy(dtype="float64")
        close = candles["close"].to_numpy(dtype="float64")
        volume = candles["volume"].to_numpy(dtype="float64")
        total = len(candles)
        atr = wilder_atr(high, low, close, 14)
        length = max(1, int(cfg.swing_length))
        analysis.atr = atr

        confirm_map: dict[int, list[tuple[int, str, float]]] = {}
        for position, kind, price in _pivot_candidates(high, low, length):
            confirm_map.setdefault(position + length, []).append((position, kind, price))

        retracement = np.full(total, np.nan, dtype="float64")
        deepest = np.full(total, np.nan, dtype="float64")
        leg_direction = np.zeros(total, dtype="int8")
        previous_high = np.full(total, np.nan, dtype="float64")
        previous_low = np.full(total, np.nan, dtype="float64")
        broken_high = np.zeros(total, dtype=bool)
        broken_low = np.zeros(total, dtype=bool)

        alt: list[CommunitySwing] = []
        swing_seq: list[CommunitySwing] = []
        flags: list[_Flag] = []
        fvgs: list[CommunityFVG] = []
        blocks: list[CommunityOrderBlock] = []
        pools: list[CommunityLiquidityPool] = []
        signals: list[Signal] = []
        events: list[CommunityStructureEvent] = []
        crossed: set[int] = set()
        used: dict[str, int] = {}
        last_signal: dict[str, int] = {}
        fvg_counter = 0
        ob_counter = 0
        pool_counter = 0
        sweep_index_by_pool: dict[str, int] = {}

        day_hl = _day_ranges(ts, high, low)
        running_high = -np.inf
        running_low = np.inf
        running_day: int | None = None
        deepest_run = float("nan")
        last_direction = 0

        for bar in range(total):
            bar_ts = int(ts[bar])
            bar_open = float(open_[bar])
            bar_high = float(high[bar])
            bar_low = float(low[bar])
            bar_close = float(close[bar])
            atr_value = float(atr[bar]) if np.isfinite(atr[bar]) else 0.0
            buffer = cfg.stop_buffer_atr * atr_value

            # ---- previous-day high/low (causal: only the completed UTC day)
            day = int(ts[bar] // 86_400_000)
            if day != running_day:
                running_day = day
                running_high = bar_high
                running_low = bar_low
            else:
                running_high = max(running_high, bar_high)
                running_low = min(running_low, bar_low)
            previous = day_hl.get(day - 1)
            if previous is not None:
                previous_high[bar] = previous[0]
                previous_low[bar] = previous[1]
                broken_high[bar] = running_high > previous[0]
                broken_low[bar] = running_low < previous[1]

            # ---- lifecycle updates of objects created on earlier bars
            for gap in fvgs:
                if gap.confirmed_index >= bar:
                    continue
                if gap.side == "bullish":
                    if gap.filled_index is None and bar_low <= gap.top:
                        gap.filled_index = bar
                    if gap.invalidated_index is None and bar_low <= gap.bottom:
                        gap.invalidated_index = bar
                    if gap.invalidated_index is not None and gap.inverted_index is None and bar_close > gap.top:
                        gap.inverted_index = bar
                else:
                    if gap.filled_index is None and bar_high >= gap.bottom:
                        gap.filled_index = bar
                    if gap.invalidated_index is None and bar_high >= gap.top:
                        gap.invalidated_index = bar
                    if gap.invalidated_index is not None and gap.inverted_index is None and bar_close < gap.bottom:
                        gap.inverted_index = bar
            for block in blocks:
                if block.confirmed_index >= bar:
                    continue
                if block.side == "bullish":
                    if block.mitigated_index is None and bar_low < block.bottom:
                        block.mitigated_index = bar
                    elif (
                        block.mitigated_index is not None
                        and block.invalidated_index is None
                        and bar_high > block.top
                    ):
                        block.invalidated_index = bar
                else:
                    if block.mitigated_index is None and bar_high > block.top:
                        block.mitigated_index = bar
                    elif (
                        block.mitigated_index is not None
                        and block.invalidated_index is None
                        and bar_low < block.bottom
                    ):
                        block.invalidated_index = bar

            # ---- liquidity sweeps: price trades pip_range beyond the pool level
            for pool in pools:
                if pool.swept_index is not None or pool.confirmed_index >= bar:
                    continue
                if pool.side == "buy_side" and bar_high >= pool.level + pool.pip_range:
                    pool.swept_index = bar
                elif pool.side == "sell_side" and bar_low <= pool.level - pool.pip_range:
                    pool.swept_index = bar
                if pool.swept_index is not None:
                    sweep_index_by_pool[pool.id] = bar

            # ---- swings confirmed on this bar
            for position, kind, price in confirm_map.get(bar, ()):
                swing = CommunitySwing(position, bar, kind, price, int(ts[position]))
                swing_seq.append(swing)
                _alternate(alt, swing)
                # equal-level pool registration (trailing dealing range)
                window_start = max(0, bar - max(2, int(cfg.range_lookback)) + 1)
                pip_range = float((high[window_start : bar + 1].max() - low[window_start : bar + 1].min()) * cfg.range_percent)
                side = "buy_side" if kind == "high" else "sell_side"
                joined = False
                for pool in pools:
                    if pool.swept_index is not None or pool.side != side:
                        continue
                    tolerance = max(pool.pip_range, pip_range, 1e-12)
                    if abs(pool.level - price) <= tolerance:
                        pool.touches += 1
                        pool.level = (pool.level * (pool.touches - 1) + price) / pool.touches
                        pool.last_index = position
                        # ``confirmed_index`` stays at the pool's creation bar: it is
                        # the first bar at which the pool is knowable, and bumping it
                        # to a later join bar would (a) break prefix-invariance (a
                        # prefix run can never see a future join) and (b) block
                        # sweeps between the original confirmation and that join.
                        # ``last_index`` already records the most recent swing.
                        pool.pip_range = tolerance
                        joined = True
                        break
                if not joined:
                    pool_counter += 1
                    pools.append(
                        CommunityLiquidityPool(
                            id=f"clq-{pool_counter}",
                            side=side,
                            level=price,
                            touches=1,
                            first_index=position,
                            last_index=position,
                            confirmed_index=bar,
                            ts=int(ts[position]),
                            pip_range=pip_range,
                        )
                    )

                # 4-swing structure pattern on the alternating swing list (the
                # library evaluates its pattern loop over that list).  The flag
                # is stamped on the second swing of the window, so a transient
                # pivot that a later swing replaces simply re-derives the
                # window; flags already crossed stay as they were.
                if len(alt) >= 4:
                    _apply_pattern(alt[-4:], flags)

            # ---- order blocks: a close beyond the latest confirmed swing
            # (the library looks at the last swing *high* and the last swing
            # *low* independently, whatever kind the newest swing is)
            last_high = next((item for item in reversed(alt) if item.kind == "high"), None)
            if last_high is not None and bar > last_high.index and last_high.index not in crossed:
                if bar_close > last_high.price:
                    crossed.add(last_high.index)
                    block = self._build_block(
                        "bullish",
                        last_high,
                        bar,
                        bar_ts,
                        high,
                        low,
                        volume,
                        ob_counter + 1,
                    )
                    if block is not None:
                        ob_counter += 1
                        block.id = f"cob-{ob_counter}"
                        blocks.append(block)
            last_low = next((item for item in reversed(alt) if item.kind == "low"), None)
            if last_low is not None and bar > last_low.index and last_low.index not in crossed:
                # Same rule as the library: a close below the pivot low
                # (``_low[last_btm_index]`` in its source).  Transient pivots
                # that a later swing replaces can make the detector trigger on
                # a different swing than the library's final list; that is the
                # documented causal-vs-non-causal difference.
                if bar_close < last_low.price:
                    crossed.add(last_low.index)
                    block = self._build_block(
                        "bearish",
                        last_low,
                        bar,
                        bar_ts,
                        high,
                        low,
                        volume,
                        ob_counter + 1,
                    )
                    if block is not None:
                        ob_counter += 1
                        block.id = f"cob-{ob_counter}"
                        blocks.append(block)

            # ---- structure: resolve flags that cross on this bar
            for flag in flags:
                if flag.alive and flag.first_cross is None and bar >= flag.index + 2:
                    beyond = (flag.side == "bullish" and bar_close > flag.level) or (
                        flag.side == "bearish" and bar_close < flag.level
                    )
                    if beyond:
                        flag.first_cross = bar
            crossed_now = [flag for flag in flags if flag.alive and flag.first_cross == bar]
            if crossed_now:
                winner = max(crossed_now, key=lambda item: item.index)
                for flag in flags:
                    if flag.alive and flag.index < winner.index and (flag.first_cross is None or flag.first_cross == bar):
                        flag.alive = False
                if winner.alive:
                    event = CommunityStructureEvent(
                        index=winner.index,
                        confirmed_index=bar,
                        kind=winner.kind,
                        side=winner.side,
                        price=winner.level,
                        ts=bar_ts,
                        broken_index=bar,
                    )
                    events.append(event)

            # ---- fair value gaps with the body-direction filter
            # The library's filter is the *middle* candle's body (close > open
            # for a bullish gap), not the confirming candle's.
            if bar >= 2:
                mid_open = float(open_[bar - 1])
                mid_close = float(close[bar - 1])
                bullish_gap = bar_low > float(high[bar - 2]) and mid_close > mid_open
                bearish_gap = bar_high < float(low[bar - 2]) and mid_close < mid_open
                if bullish_gap or bearish_gap:
                    fvg_counter += 1
                    fvgs.append(
                        CommunityFVG(
                            id=f"cfvg-{fvg_counter}",
                            side="bullish" if bullish_gap else "bearish",
                            top=bar_low if bullish_gap else float(low[bar - 2]),
                            bottom=float(high[bar - 2]) if bullish_gap else bar_high,
                            index=bar - 1,
                            confirmed_index=bar,
                            ts=bar_ts,
                        )
                    )

            # ---- retracement of the current leg (confirmed swings only)
            if alt:
                leg_high = next((s for s in reversed(alt) if s.kind == "high"), None)
                leg_low = next((s for s in reversed(alt) if s.kind == "low"), None)
                direction = 1 if alt[-1].kind == "high" else -1
                if direction != last_direction:
                    deepest_run = float("nan")
                    last_direction = direction
                leg_direction[bar] = direction
                if leg_high is not None and leg_low is not None and leg_high.price > leg_low.price:
                    leg = leg_high.price - leg_low.price
                    if direction == 1:
                        value = 100.0 - (bar_low - leg_low.price) / leg * 100.0
                    else:
                        value = 100.0 - (bar_high - leg_high.price) / (leg_low.price - leg_high.price) * 100.0
                    value = float(value)
                    retracement[bar] = value
                    deepest_run = value if not np.isfinite(deepest_run) else max(deepest_run, value)
                    deepest[bar] = deepest_run

            # ---- candidate signals (one per bar at most)
            signal = self._signal(
                bar=bar,
                bar_ts=bar_ts,
                bar_open=bar_open,
                bar_high=bar_high,
                bar_low=bar_low,
                bar_close=bar_close,
                buffer=buffer,
                atr_value=atr_value,
                alt=alt,
                fvgs=fvgs,
                blocks=blocks,
                pools=pools,
                sweep_index_by_pool=sweep_index_by_pool,
                events=events,
                used=used,
                last_signal=last_signal,
            )
            if signal is not None:
                signals.append(signal)

        analysis.swings = list(alt)
        analysis.structure = events
        analysis.fvgs = fvgs
        analysis.order_blocks = blocks
        analysis.liquidity = pools
        analysis.retracement = retracement
        analysis.deepest_retracement = deepest
        analysis.leg_direction = leg_direction
        analysis.previous_high = previous_high
        analysis.previous_low = previous_low
        analysis.broken_high = broken_high
        analysis.broken_low = broken_low
        analysis.signals = signals
        analysis.stats = {
            "bars": int(total),
            "swings": len(alt),
            "structure_events": len(events),
            "fvgs": len(fvgs),
            "order_blocks": len(blocks),
            "liquidity_pools": len(pools),
            "equal_level_pools": sum(1 for pool in pools if pool.equal),
            "swept_pools": sum(1 for pool in pools if pool.swept_index is not None),
            "signals": len(signals),
        }
        return analysis

    # ---------------------------------------------------------------- blocks
    def _build_block(
        self,
        side: str,
        swing: CommunitySwing,
        bar: int,
        bar_ts: int,
        high: np.ndarray,
        low: np.ndarray,
        volume: np.ndarray,
        counter: int,
    ) -> CommunityOrderBlock | None:
        start = swing.index + 1
        segment = low[start:bar] if side == "bullish" else high[start:bar]
        if segment.size:
            extreme = segment.min() if side == "bullish" else segment.max()
            candidates = np.flatnonzero(segment == extreme)
            index = int(start + candidates[-1])
        else:
            index = bar - 1
        if index < 0:
            return None
        strength, block_volume = _strength(volume, bar, side == "bullish")
        return CommunityOrderBlock(
            id=f"cob-{counter}",
            side=side,
            top=float(high[index]),
            bottom=float(low[index]),
            index=index,
            confirmed_index=bar,
            ts=bar_ts,
            swing_index=swing.index,
            strength_pct=strength,
            volume=block_volume,
        )

    # --------------------------------------------------------------- signals
    def _signal(
        self,
        *,
        bar: int,
        bar_ts: int,
        bar_open: float,
        bar_high: float,
        bar_low: float,
        bar_close: float,
        buffer: float,
        atr_value: float,
        alt: list[CommunitySwing],
        fvgs: list[CommunityFVG],
        blocks: list[CommunityOrderBlock],
        pools: list[CommunityLiquidityPool],
        sweep_index_by_pool: dict[str, int],
        events: list[CommunityStructureEvent],
        used: dict[str, int],
        last_signal: dict[str, int],
    ) -> Signal | None:
        cfg = self.config
        if bar < max(1, int(cfg.warmup_bars)):
            return None
        enabled = {str(name) for name in cfg.enabled_signals}
        cooldown = max(0, int(cfg.signal_cooldown_bars))
        candidates: list[tuple[int, Signal]] = []

        # (1) sweep of an equal-level pool followed by a CHoCH of the 4-swing pattern
        if "cm_smc" in enabled and events and events[-1].confirmed_index == bar and events[-1].kind == "CHoCH":
            event = events[-1]
            wanted_side = "sell_side" if event.side == "bullish" else "buy_side"
            window = max(1, int(cfg.sweep_lookback))
            pool = None
            for candidate in pools:
                swept = sweep_index_by_pool.get(candidate.id)
                if swept is None or not candidate.equal or candidate.side != wanted_side:
                    continue
                if 0 <= bar - swept <= window:
                    pool = candidate
                    break
            if pool is not None:
                swept = sweep_index_by_pool[pool.id]
                if event.side == "bullish":
                    stop = min(pool.level, float(bar_low) if swept == bar else pool.level) - buffer
                    bonus = (15.0 if pool.equal else 0.0) + (10.0 if bar - swept <= 3 else 0.0)
                    signal = self._make(
                        bar, bar_ts, "long", "cm_smc", bar_close, stop,
                        f"社区口径 CHoCH（4 段结构）+ 等高点/低点池 {pool.level:.2f}（{pool.touches} 次触达）被扫",
                        {"pool_id": pool.id, "event_kind": event.kind, "sweep_index": swept},
                        bonus,
                    )
                else:
                    stop = max(pool.level, pool.level) + buffer
                    bonus = (15.0 if pool.equal else 0.0) + (10.0 if bar - swept <= 3 else 0.0)
                    signal = self._make(
                        bar, bar_ts, "short", "cm_smc", bar_close, stop,
                        f"社区口径 CHoCH（4 段结构）+ 等高点/低点池 {pool.level:.2f}（{pool.touches} 次触达）被扫",
                        {"pool_id": pool.id, "event_kind": event.kind, "sweep_index": swept},
                        bonus,
                    )
                if signal is not None:
                    candidates.append((0, signal))

        # (2) retest of a gap that was filled through and closed back beyond (IFVG)
        if "cm_ifvg" in enabled:
            for gap in fvgs:
                if gap.confirmed_index >= bar or gap.inverted_index is None or gap.inverted_index > bar:
                    continue
                effective = gap.effective_side_at(bar)
                if not (bar_low <= gap.top and bar_high >= gap.bottom):
                    continue
                if effective == "bullish" and bar_close > gap.top:
                    bonus = 10.0 if gap.filled_index is not None else 0.0
                    signal = self._make(
                        bar, bar_ts, "long", "cm_ifvg", bar_close, gap.bottom - buffer,
                        f"社区口径 FVG（顺势过滤）被击穿后反向回踩 {gap.bottom:.2f}-{gap.top:.2f} 并收复上沿",
                        {"gap_id": gap.id},
                        bonus,
                    )
                elif effective == "bearish" and bar_close < gap.bottom:
                    bonus = 10.0 if gap.filled_index is not None else 0.0
                    signal = self._make(
                        bar, bar_ts, "short", "cm_ifvg", bar_close, gap.top + buffer,
                        f"社区口径 FVG（顺势过滤）被击穿后反向回踩 {gap.bottom:.2f}-{gap.top:.2f} 并失守下沿",
                        {"gap_id": gap.id},
                        bonus,
                    )
                else:
                    signal = None
                if signal is not None:
                    candidates.append((1, signal))

        # (3) pullback into an active order block, closing back beyond its near edge
        if "cm_pb" in enabled:
            for block in blocks:
                if block.confirmed_index >= bar or block.status_at(bar) != "active":
                    continue
                if bar - block.confirmed_index > max(1, int(cfg.ob_max_age_bars)):
                    continue
                if block.strength_pct < float(cfg.min_ob_strength_pct):
                    continue
                if block.side == "bullish":
                    if bar_low <= block.top and bar_low > block.bottom and bar_close > block.top:
                        signal = self._make(
                            bar, bar_ts, "long", "cm_pb", bar_close, block.bottom - buffer,
                            f"社区口径订单块 {block.bottom:.2f}-{block.top:.2f}（强度 {block.strength_pct:.0f}）回踩收复上沿",
                            {"block_id": block.id},
                            0.25 * block.strength_pct,
                        )
                    else:
                        signal = None
                else:
                    if bar_high >= block.bottom and bar_high < block.top and bar_close < block.bottom:
                        signal = self._make(
                            bar, bar_ts, "short", "cm_pb", bar_close, block.top + buffer,
                            f"社区口径订单块 {block.bottom:.2f}-{block.top:.2f}（强度 {block.strength_pct:.0f}）回踩失守下沿",
                            {"block_id": block.id},
                            0.25 * block.strength_pct,
                        )
                    else:
                        signal = None
                if signal is not None:
                    candidates.append((2, signal))

        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0])
        for _, signal in candidates:
            key = f"{signal.strategy}:{signal.side}"
            previous = last_signal.get(key)
            if previous is not None and bar - previous < cooldown:
                continue
            object_key = ""
            if signal.meta.get("gap_id"):
                object_key = f"gap:{signal.meta['gap_id']}"
            elif signal.meta.get("block_id"):
                object_key = f"block:{signal.meta['block_id']}"
            elif signal.meta.get("pool_id"):
                object_key = f"pool:{signal.meta['pool_id']}"
            if object_key:
                previous_use = used.get(object_key)
                if previous_use is not None and bar - previous_use < cooldown:
                    continue
                used[object_key] = bar
            last_signal[key] = bar
            return signal
        return None

    def _make(
        self,
        bar: int,
        bar_ts: int,
        side: str,
        strategy: str,
        entry: float,
        stop: float,
        reason: str,
        meta: dict[str, Any],
        bonus: float = 0.0,
    ) -> Signal | None:
        risk = abs(entry - stop)
        if not np.isfinite(risk) or risk <= 0:
            return None
        direction = 1.0 if side == "long" else -1.0
        # min_rr is a floor: never place the take-profit closer than it
        # (the detector has no rr gate of its own, the backtest applies it).
        min_rr = float(getattr(self.config, "min_rr", 0.0) or 0.0)
        rr = max(float(self.config.target_rr), min_rr)
        confidence = min(100.0, max(10.0, 45.0 + max(0.0, float(bonus))))
        return Signal(
            id=f"cm-{bar}-{strategy}-{side}",
            index=bar,
            ts=bar_ts,
            side=side,
            strategy=strategy,
            entry=float(entry),
            stop=float(stop),
            take_profit=float(entry + direction * risk * rr),
            confidence=float(confidence),
            rr=rr,
            reasons=[reason],
            meta=dict(meta),
        )


def _apply_pattern(window: list[CommunitySwing], flags: list[_Flag]) -> None:
    """Re-evaluate the library's pattern loop for the latest four-swing window.

    The library overwrites its per-position arrays on every window, so a flag
    that a later window no longer supports is cleared.  This causal version
    does the same for flags that have not been crossed yet; flags that already
    produced an event are left alone (their event is history).
    """
    kinds = [1 if item.kind == "high" else -1 for item in window]
    levels = [item.price for item in window]
    flag = _pattern(window, kinds, levels)
    position = window[-3].index
    for index, existing in enumerate(flags):
        if existing.index != position:
            continue
        if existing.first_cross is not None or not existing.alive:
            return  # the event is already out; never rewrite history
        if flag is None:
            flags.pop(index)
        else:
            existing.level = flag.level
            existing.side = flag.side
            existing.kind = flag.kind
        return
    if flag is not None:
        flags.append(flag)


def _pattern(window: list[CommunitySwing], kinds: list[int], levels: list[float]) -> _Flag | None:
    """Classify the last four swings as a BOS/CHoCH flag (library ordering rules).

    The library stamps the flag on the *second* swing of the four
    (``last_positions[-2]`` before the fourth swing is appended) and uses that
    swing's level as the broken level.
    """
    flag_index = window[-3].index
    if kinds == [-1, 1, -1, 1]:
        if levels[0] < levels[2] < levels[1] < levels[3]:
            return _Flag(flag_index, levels[1], "bullish", "BOS")
        if levels[3] > levels[1] > levels[0] > levels[2]:
            return _Flag(flag_index, levels[1], "bullish", "CHoCH")
    elif kinds == [1, -1, 1, -1]:
        if levels[0] > levels[2] > levels[1] > levels[3]:
            return _Flag(flag_index, levels[1], "bearish", "BOS")
        if levels[3] < levels[1] < levels[0] < levels[2]:
            return _Flag(flag_index, levels[1], "bearish", "CHoCH")
    return None


def _day_ranges(ts: np.ndarray, high: np.ndarray, low: np.ndarray) -> dict[int, tuple[float, float]]:
    """High/low of every UTC calendar day present in the series."""
    days = ts // 86_400_000
    out: dict[int, tuple[float, float]] = {}
    for position in range(ts.size):
        day = int(days[position])
        current = out.get(day)
        if current is None:
            out[day] = (float(high[position]), float(low[position]))
        else:
            out[day] = (max(current[0], float(high[position])), min(current[1], float(low[position])))
    return out


def previous_day_levels(candles: pd.DataFrame) -> dict[str, np.ndarray]:
    """Previous UTC day's high/low plus intraday broken flags (convenience wrapper)."""
    ts = candles["ts"].to_numpy(dtype="int64")
    high = candles["high"].to_numpy(dtype="float64")
    low = candles["low"].to_numpy(dtype="float64")
    total = len(candles)
    previous_high = np.full(total, np.nan, dtype="float64")
    previous_low = np.full(total, np.nan, dtype="float64")
    broken_high = np.zeros(total, dtype=bool)
    broken_low = np.zeros(total, dtype=bool)
    ranges = _day_ranges(ts, high, low)
    running_high = -np.inf
    running_low = np.inf
    running_day: int | None = None
    for position in range(total):
        day = int(ts[position] // 86_400_000)
        if day != running_day:
            running_day = day
            running_high = float(high[position])
            running_low = float(low[position])
        else:
            running_high = max(running_high, float(high[position]))
            running_low = min(running_low, float(low[position]))
        previous = ranges.get(day - 1)
        if previous is not None:
            previous_high[position] = previous[0]
            previous_low[position] = previous[1]
            broken_high[position] = running_high > previous[0]
            broken_low[position] = running_low < previous[1]
    return {
        "previous_high": previous_high,
        "previous_low": previous_low,
        "broken_high": broken_high,
        "broken_low": broken_low,
    }
