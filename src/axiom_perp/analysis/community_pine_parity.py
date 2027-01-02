"""Community-derived SMC parity engine (single causal pass).

This module is the Python twin of ``integrations/tradingview/axiom_smc_pro.pine``
and re-implements, from their published algorithm descriptions (not by copying
source code), the ideas distilled from the open-source TradingView / Python
projects surveyed in ``docs/tradingview-community-report.md``:

* structure state machine with one-shot swing consumption      (SMC-Marking / quantumalgo)
* ATR-normalised equal-high/low pools + sweep with optional
  open-beyond and penetration filters                            (quantumalgo / smc-ict-research)
* FVG lifecycle with CE (50%) midline and strict middle-candle
  confirmation; invalidate -> invert (IFVG) on a strict close     (AlphaCoreICT/VOB, FibAlgo)
* Order blocks on body or full candle, mitigation on wick or CE,
  close-through -> breaker flip, breaker breach -> deletion      (0xSHAK1B, FibAlgo, proea)
* OTE 0.618-0.79 band with structure / EMA / premium-discount
  / in-band-FVG confluence, confidence weights mirroring
  ``axiom_perp.analysis.engine.CONFIDENCE_WEIGHTS``               (quantumalgo scoring)

Everything is indexed by the bar at which it became *known* (the Pine
equivalent of ``barstate.isconfirmed``), so the output can be compared
bar-by-bar against :class:`SMCEngine` without lookahead.

Order of work inside one bar:
pools -> FVG formation -> FVG lifecycle -> OB state machine -> sweeps ->
structure break (+ OB creation) -> OTE triggers -> setups -> cooldown ->
bounded trimming.
The Pine script evaluates the structure break before FVG formation; both only
consume state from earlier bars (new gaps / blocks are skipped until the next
bar), so the relative order of those two steps does not change any decision.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from ..config import StrategyConfig
from .engine import RR_EPS
from .indicators import ema, pivot_candidates, wilder_atr

# Same weights as engine.CONFIDENCE_WEIGHTS / STRATEGY_BASE_CONFIDENCE.
WEIGHTS = {
    "liquidity_sweep": 20.0,
    "structure_choch": 20.0,
    "structure_bos": 12.0,
    "order_block": 14.0,
    "fvg": 12.0,
    "ote": 12.0,
    "trend_alignment": 10.0,
    "volume": 6.0,
    "premium_discount": 6.0,
}
BASE = {"smc": 34.0, "ifvg": 28.0, "ote": 26.0, "pb": 24.0}
STRATEGIES = ("smc", "ifvg", "ote", "pb")

# Bounded arrays, identical to the Pine script's trimming limits.
MAX_GAPS = 24
MAX_BLOCKS = 16
MAX_POOLS = 40


@dataclass(slots=True)
class CommunityConfig:
    """Parameters of the community engine (defaults mirror StrategyConfig)."""

    swing_length: int = 3
    equal_level_tolerance_atr: float = 0.15
    order_block_lookback: int = 12
    stop_buffer_atr: float = 0.18
    sweep_lookback: int = 6
    signal_cooldown_bars: int = 6
    ote_start: float = 0.618
    ote_end: float = 0.79
    ote_max_age_bars: int = 72
    min_confidence: float = 68.0
    min_rr: float = 1.8
    target_rr: float = 2.5
    max_risk_atr: float = 0.0  # 0 = off (Pine input "单笔最大风险 (ATR)")
    # ---- community switches (group 4 of the Pine inputs) ----
    ob_use_body: bool = True
    ob_mit_mode: str = "wick"  # "wick" | "ce"
    use_breaker: bool = True
    fvg_strict: bool = False
    min_fvg_atr: float = 0.0
    min_fvg_vol: float = 0.0
    volume_confirm: float = 1.15
    sweep_require_open: bool = False
    sweep_penetration_atr: float = 0.0
    ifvg_body_ratio: float = 0.0
    pb_credit_trend: bool = False
    enabled_strategies: tuple[str, ...] = STRATEGIES

    @classmethod
    def from_strategy(cls, strategy: StrategyConfig, **overrides: Any) -> "CommunityConfig":
        base = cls(
            swing_length=strategy.swing_length,
            equal_level_tolerance_atr=strategy.equal_level_tolerance_atr,
            order_block_lookback=strategy.order_block_lookback,
            stop_buffer_atr=strategy.stop_buffer_atr,
            sweep_lookback=strategy.sweep_lookback,
            signal_cooldown_bars=strategy.signal_cooldown_bars,
            ote_start=strategy.ote_start,
            ote_end=strategy.ote_end,
            ote_max_age_bars=strategy.ote_max_age_bars,
            min_confidence=strategy.min_confidence,
            min_rr=strategy.min_rr,
            target_rr=strategy.target_rr,
            pb_credit_trend=strategy.pb_credit_trend_alignment,
            enabled_strategies=tuple(str(name).lower() for name in strategy.enabled_strategies),
        )
        for key, value in overrides.items():
            if hasattr(base, key):
                setattr(base, key, value)
        return base


@dataclass(slots=True)
class CommunitySignal:
    index: int
    ts: int
    side: str  # "long" | "short"
    strategy: str  # smc | ifvg | ote | pb
    entry: float
    stop: float
    take_profit: float
    confidence: float
    rr: float
    reasons: list[str] = field(default_factory=list)
    factors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "ts": self.ts,
            "side": self.side,
            "strategy": self.strategy,
            "entry": round(self.entry, 8),
            "stop": round(self.stop, 8),
            "take_profit": round(self.take_profit, 8),
            "confidence": round(self.confidence, 2),
            "rr": round(self.rr, 3),
            "reasons": list(self.reasons),
            "factors": list(self.factors),
        }


@dataclass(slots=True)
class _Gap:
    side: int  # +1 bullish, -1 bearish (original polarity, never changed)
    top: float
    bottom: float
    bar: int  # bar at which the gap became known (third candle)
    ce_touched: int | None = None
    invalid: int | None = None
    inverted: int | None = None
    sig_bar: int = -10**9

    def effective_side(self) -> int:
        return -self.side if self.inverted is not None else self.side


@dataclass(slots=True)
class _Block:
    side: int
    top: float
    bottom: float
    bar: int  # confirmation bar (structure break)
    start_bar: int  # candle of the opposite candle that defines the block
    mitigated: int | None = None
    breaker: bool = False
    dead: bool = False


@dataclass(slots=True)
class _Pool:
    price: float
    side: int  # +1 buy-side (swing highs), -1 sell-side (swing lows)
    touches: int
    bar: int  # bar at which the pool was last (re)formed
    swept: int | None = None


@dataclass(slots=True)
class _Ote:
    low: float
    high: float
    impulse_low: float
    impulse_high: float
    bar: int


@dataclass
class CommunityAnalysis:
    signals: list[CommunitySignal] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)


class CommunitySMCEngine:
    """One causal pass that mirrors the Pine PRO indicator logic."""

    def __init__(self, config: CommunityConfig | None = None) -> None:
        self.cfg = config or CommunityConfig()

    # ------------------------------------------------------------------ helpers
    def _score(self, base: float, factors: list[str]) -> float:
        return float(min(99.0, max(0.0, base + sum(WEIGHTS.get(f, 0.0) for f in factors))))

    def run(
        self,
        candles: pd.DataFrame,
        symbol: str = "BTC/USDT:USDT",
        timeframe: str = "15m",
    ) -> CommunityAnalysis:
        cfg = self.cfg
        enabled = {str(name).lower() for name in cfg.enabled_strategies}
        out = CommunityAnalysis()
        if candles is None or candles.empty:
            out.stats = {"bars": 0, "signals": 0}
            return out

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
        avg_volume = np.convolve(volume, np.ones(20) / 20.0, mode="full")[:total]
        avg_volume[: min(19, total)] = volume[0]

        left = max(1, int(cfg.swing_length))
        right = left
        pivot_highs, pivot_lows = pivot_candidates(high, low, left, right)
        confirms: dict[int, list[tuple[str, int]]] = {}
        for p in pivot_highs:
            confirms.setdefault(p + right, []).append(("high", p))
        for p in pivot_lows:
            confirms.setdefault(p + right, []).append(("low", p))

        gaps: list[_Gap] = []
        blocks: list[_Block] = []
        pools: list[_Pool] = []

        last_swing_high: float | None = None
        last_swing_high_bar = -1
        last_swing_low: float | None = None
        last_swing_low_bar = -1
        recent_high: float | None = None
        recent_low: float | None = None
        trend = "neutral"

        ote_bull: _Ote | None = None
        ote_bear: _Ote | None = None

        last_structure_bar = -10**9
        last_structure_side = 0
        last_structure_choch = False
        last_sweep_bar = -10**9
        last_sweep_side = 0
        last_sweep_price = float("nan")

        last_sig: dict[str, int] = {}
        signals: list[CommunitySignal] = []
        n_events = {"bos": 0, "choch": 0, "sweeps": 0, "gaps": 0, "ifvg": 0, "blocks": 0, "breakers": 0}

        for i in range(total):
            bar_high = float(high[i])
            bar_low = float(low[i])
            bar_close = float(close[i])
            bar_open = float(open_[i])
            atr_v = float(atr[i]) if np.isfinite(atr[i]) else 0.0
            buf = cfg.stop_buffer_atr * atr_v
            vol_ratio = float(volume[i]) / max(float(avg_volume[i]), 1e-9)
            body_range = max(bar_high - bar_low, 1e-9)
            body_ratio = abs(bar_close - bar_open) / body_range

            fast_ok = bool(np.isfinite(ema_fast[i]))
            slow_ok = bool(np.isfinite(ema_slow[i]))
            bull_bias = bool(fast_ok and slow_ok and ema_fast[i] > ema_slow[i])
            bear_bias = bool(fast_ok and slow_ok and ema_fast[i] < ema_slow[i])
            vol_high = vol_ratio > cfg.volume_confirm
            vol_12 = vol_ratio > 1.2

            pd_known = recent_high is not None and recent_low is not None and recent_high > recent_low
            equilibrium = (recent_high + recent_low) / 2.0 if pd_known else float("nan")
            is_premium = bool(pd_known and bar_close > equilibrium)
            is_discount = bool(pd_known and bar_close < equilibrium)

            # 1) swings -> liquidity pools + OTE zones
            #    (a high and a low may confirm on the same bar; the high is handled first,
            #     exactly like the two independent `if not na(ph)` / `if not na(pl)` blocks)
            for kind, pivot_index in confirms.get(i, []):
                price = float(high[pivot_index] if kind == "high" else low[pivot_index])
                side = 1 if kind == "high" else -1
                tol = cfg.equal_level_tolerance_atr * max(atr_v, 1e-9)
                merged = False
                for pool in pools:
                    if pool.side == side and pool.swept is None and abs(pool.price - price) <= tol:
                        pool.price = (pool.price + price) / 2.0
                        pool.touches += 1
                        pool.bar = i
                        merged = True
                        break
                if not merged:
                    pools.append(_Pool(price=price, side=side, touches=1, bar=i))
                if kind == "high":
                    last_swing_high = price
                    last_swing_high_bar = pivot_index
                    recent_high = price
                    if last_swing_low is not None and price > last_swing_low:
                        leg = price - last_swing_low
                        z_high = price - cfg.ote_start * leg
                        z_low = price - cfg.ote_end * leg
                        if z_low > 0.0:
                            ote_bull = _Ote(z_low, z_high, last_swing_low, price, i)
                else:
                    last_swing_low = price
                    last_swing_low_bar = pivot_index
                    recent_low = price
                    if last_swing_high is not None and last_swing_high > price:
                        leg = last_swing_high - price
                        z_low = price + cfg.ote_start * leg
                        z_high = price + cfg.ote_end * leg
                        ote_bear = _Ote(z_low, z_high, price, last_swing_high, i)

            # 2) FVG formation (three-candle gap; optional VOB strict middle-candle filter)
            if i >= 2:
                prev_high = float(high[i - 2])
                prev_low = float(low[i - 2])
                mid_close = float(close[i - 1])
                bull_raw = bar_low > prev_high and (not cfg.fvg_strict or mid_close > prev_high)
                bear_raw = bar_high < prev_low and (not cfg.fvg_strict or mid_close < prev_low)
                gap_size = 0.0
                if bull_raw:
                    gap_size = bar_low - prev_high
                elif bear_raw:
                    gap_size = prev_low - bar_high
                if (bull_raw or bear_raw) and gap_size >= cfg.min_fvg_atr * atr_v and vol_ratio >= cfg.min_fvg_vol:
                    if bull_raw:
                        gaps.append(_Gap(side=1, top=bar_low, bottom=prev_high, bar=i))
                    else:
                        gaps.append(_Gap(side=-1, top=prev_low, bottom=bar_high, bar=i))
                    n_events["gaps"] += 1

            # 3) FVG lifecycle: CE touch -> invalidated (full fill) -> inverted (IFVG)
            #    Inversion needs a strict *close* beyond the original far side after the
            #    gap was filled (same-bar inversion allowed, like the engine).
            for gap in gaps:
                if gap.bar >= i:
                    continue
                mid = (gap.top + gap.bottom) / 2.0
                if gap.side == 1:
                    if gap.ce_touched is None and bar_low <= mid:
                        gap.ce_touched = i
                    if gap.invalid is None and bar_low <= gap.bottom:
                        gap.invalid = i
                    if (
                        gap.inverted is None
                        and gap.invalid is not None
                        and bar_close > gap.top
                        and body_ratio >= cfg.ifvg_body_ratio
                    ):
                        gap.inverted = i
                        n_events["ifvg"] += 1
                else:
                    if gap.ce_touched is None and bar_high >= mid:
                        gap.ce_touched = i
                    if gap.invalid is None and bar_high >= gap.top:
                        gap.invalid = i
                    if (
                        gap.inverted is None
                        and gap.invalid is not None
                        and bar_close < gap.bottom
                        and body_ratio >= cfg.ifvg_body_ratio
                    ):
                        gap.inverted = i
                        n_events["ifvg"] += 1

            # 4) OB state machine: close through the far side -> breaker flip; breaker breach
            #    -> dead. Mitigation: wick touch (near edge) or CE (50% midpoint).
            for block in blocks:
                if block.bar >= i or block.dead:
                    continue
                mid = (block.top + block.bottom) / 2.0
                inv = bar_close < block.bottom if block.side == 1 else bar_close > block.top
                if inv:
                    if cfg.use_breaker and not block.breaker:
                        block.side = -block.side
                        block.breaker = True
                        block.mitigated = None
                        n_events["breakers"] += 1
                    else:
                        block.dead = True
                elif block.mitigated is None:
                    if cfg.ob_mit_mode == "wick":
                        touched = bar_low <= block.top if block.side == 1 else bar_high >= block.bottom
                    else:
                        touched = bar_low <= mid if block.side == 1 else bar_high >= mid
                    if touched:
                        block.mitigated = i

            # 5) liquidity sweeps: wick beyond the pool, close back inside
            pierce = cfg.sweep_penetration_atr * atr_v
            for pool in pools:
                if pool.bar >= i or pool.swept is not None:
                    continue
                up = (
                    pool.side == 1
                    and bar_high > pool.price + pierce
                    and bar_close < pool.price
                    and (not cfg.sweep_require_open or bar_open > pool.price)
                )
                down = (
                    pool.side == -1
                    and bar_low < pool.price - pierce
                    and bar_close > pool.price
                    and (not cfg.sweep_require_open or bar_open < pool.price)
                )
                if up or down:
                    pool.swept = i
                    last_sweep_bar = i
                    last_sweep_side = -1 if up else 1
                    last_sweep_price = pool.price
                    n_events["sweeps"] += 1

            # 6) structure break: close beyond the last confirmed swing, one-shot consumption
            event_side = 0
            event_choch = False
            if last_swing_high is not None and last_swing_high_bar < i and bar_close > last_swing_high:
                event_side = 1
                event_choch = trend == "bearish"
                trend = "bullish"
                last_swing_high = None
                last_swing_high_bar = -1
            elif last_swing_low is not None and last_swing_low_bar < i and bar_close < last_swing_low:
                event_side = -1
                event_choch = trend == "bullish"
                trend = "bearish"
                last_swing_low = None
                last_swing_low_bar = -1

            if event_side != 0:
                last_structure_bar = i
                last_structure_side = event_side
                last_structure_choch = event_choch
                n_events["choch" if event_choch else "bos"] += 1
                # order block: last opposite-colour candle within the lookback
                ob_offset = -1
                for k in range(1, cfg.order_block_lookback + 1):
                    if i - k < 0:
                        break
                    is_opposite = (event_side == 1 and close[i - k] < open_[i - k]) or (
                        event_side == -1 and close[i - k] > open_[i - k]
                    )
                    if is_opposite:
                        ob_offset = k
                        break
                if ob_offset != -1:
                    j = i - ob_offset
                    if cfg.ob_use_body:
                        top = float(max(open_[j], close[j]))
                        bottom = float(min(open_[j], close[j]))
                    else:
                        top = float(high[j])
                        bottom = float(low[j])
                    if top > bottom:
                        blocks.append(
                            _Block(side=event_side, top=top, bottom=bottom, bar=i, start_bar=j)
                        )
                        n_events["blocks"] += 1

            # 7) setups — highest confidence wins, ties broken by rr
            best: CommunitySignal | None = None

            def consider(sig: CommunitySignal | None) -> bool:
                """Keep ``sig`` when it beats the current best (strict >, first wins ties)."""
                nonlocal best
                if sig is None:
                    return False
                if best is None or (sig.confidence, sig.rr) > (best.confidence, best.rr):
                    best = sig
                    return True
                return False

            def make_signal(
                side: int,
                strategy: str,
                stop: float,
                factors: list[str],
                reasons: list[str],
            ) -> CommunitySignal | None:
                entry = bar_close
                risk = abs(entry - stop)
                if not np.isfinite(risk) or risk <= 0.0 or not np.isfinite(entry):
                    return None
                if cfg.max_risk_atr > 0.0 and risk > cfg.max_risk_atr * atr_v:
                    return None
                # Same rule as engine.SMCEngine._build_signal / the Pine script:
                # min_rr is a floor, so the take-profit is placed at
                # max(target_rr, min_rr) stop distances.
                effective_target_rr = max(float(cfg.target_rr), float(cfg.min_rr))
                target = entry + (1.0 if side == 1 else -1.0) * risk * effective_target_rr
                rr = abs(target - entry) / risk
                conf = self._score(BASE[strategy], factors)
                if rr + RR_EPS < cfg.min_rr or conf < cfg.min_confidence:
                    return None
                return CommunitySignal(
                    index=i,
                    ts=int(ts[i]),
                    side="long" if side == 1 else "short",
                    strategy=strategy,
                    entry=entry,
                    stop=stop,
                    take_profit=target,
                    confidence=conf,
                    rr=rr,
                    reasons=reasons,
                    factors=factors,
                )

            # SMC: CHoCH + nearby same-side sweep + nearest same-side block
            if (
                "smc" in enabled
                and last_structure_bar == i
                and last_structure_choch
                and 0 <= i - last_sweep_bar <= cfg.sweep_lookback
                and last_sweep_side == last_structure_side
                and not np.isnan(last_sweep_price)
            ):
                side = last_structure_side
                base_stop = last_sweep_price
                idx = -1
                for k, block in enumerate(blocks):
                    if block.side == side and block.bar <= i and not block.dead:
                        if idx == -1 or block.bar > blocks[idx].bar:
                            idx = k
                factors = ["liquidity_sweep", "structure_choch"]
                reasons = ["sweep of liquidity pool", "CHoCH confirmed"]
                if idx != -1:
                    factors.append("order_block")
                    reasons.append("order block confluence")
                    base_stop = blocks[idx].bottom if side == 1 else blocks[idx].top
                stop = base_stop - buf if side == 1 else base_stop + buf
                if vol_12:
                    factors.append("volume")
                    reasons.append("volume expansion")
                if (side == 1 and bull_bias) or (side == -1 and bear_bias):
                    factors.append("trend_alignment")
                    reasons.append("EMA alignment")
                if (side == 1 and is_discount) or (side == -1 and is_premium):
                    factors.append("premium_discount")
                    reasons.append("favourable premium/discount zone")
                consider(make_signal(side, "smc", stop, factors, reasons))

            # IFVG: touched inverted gap, close back through the effective side
            for gap in (gaps if "ifvg" in enabled else ()):
                if gap.bar >= i or gap.inverted is None or gap.inverted > i:
                    continue
                if i - gap.sig_bar < cfg.signal_cooldown_bars:
                    continue
                if not (bar_low <= gap.top and bar_high >= gap.bottom):
                    continue
                eff = gap.effective_side()
                if eff == 1 and bar_close > gap.top:
                    side = 1
                    stop = gap.bottom - buf
                    factors = ["fvg"]
                    reasons = ["IFVG retest, close above gap top"]
                elif eff == -1 and bar_close < gap.bottom:
                    side = -1
                    stop = gap.top + buf
                    factors = ["fvg"]
                    reasons = ["IFVG retest, close below gap bottom"]
                else:
                    continue
                if (side == 1 and bull_bias) or (side == -1 and bear_bias):
                    factors.append("trend_alignment")
                if (side == 1 and trend == "bullish") or (side == -1 and trend == "bearish"):
                    factors.append("structure_bos")
                if (side == 1 and is_discount) or (side == -1 and is_premium):
                    factors.append("premium_discount")
                if vol_high:
                    factors.append("volume")
                sig = make_signal(side, "ifvg", stop, factors, reasons)
                # Like the Pine script, the gap's own re-signal cooldown is only
                # stamped when this candidate actually becomes the best one.
                if sig is not None and consider(sig):
                    gap.sig_bar = i

            # OTE: pullback into the 0.618-0.79 band
            if "ote" in enabled and ote_bull is not None and ote_bull.bar <= i and i - ote_bull.bar <= cfg.ote_max_age_bars:
                leg = ote_bull.impulse_high - ote_bull.impulse_low
                if (
                    leg > atr_v * 1.5
                    and bar_low <= ote_bull.high
                    and bar_high >= ote_bull.low
                    and trend in {"bullish", "neutral"}
                ):
                    factors = ["ote"]
                    reasons = ["price inside OTE 0.618-0.79 band"]
                    if vol_high:
                        factors.append("volume")
                    if bull_bias:
                        factors.append("trend_alignment")
                    if trend == "bullish":
                        factors.append("structure_bos")
                    if is_discount:
                        factors.append("premium_discount")
                    band_fvg = any(
                        g.side == 1
                        and g.invalid is None
                        and g.inverted is None
                        and g.bar <= i
                        and g.bottom <= ote_bull.high
                        and g.top >= ote_bull.low
                        for g in gaps
                    )
                    if band_fvg:
                        factors.append("fvg")
                    stop = min(ote_bull.low, ote_bull.impulse_low) - buf
                    consider(make_signal(1, "ote", stop, factors, reasons))

            if "ote" in enabled and ote_bear is not None and ote_bear.bar <= i and i - ote_bear.bar <= cfg.ote_max_age_bars:
                leg = ote_bear.impulse_high - ote_bear.impulse_low
                if (
                    leg > atr_v * 1.5
                    and bar_high >= ote_bear.low
                    and bar_low <= ote_bear.high
                    and trend in {"bearish", "neutral"}
                ):
                    factors = ["ote"]
                    reasons = ["price inside OTE 0.618-0.79 band (short)"]
                    if vol_high:
                        factors.append("volume")
                    if bear_bias:
                        factors.append("trend_alignment")
                    if trend == "bearish":
                        factors.append("structure_bos")
                    if is_premium:
                        factors.append("premium_discount")
                    band_fvg = any(
                        g.side == -1
                        and g.invalid is None
                        and g.inverted is None
                        and g.bar <= i
                        and g.bottom <= ote_bear.high
                        and g.top >= ote_bear.low
                        for g in gaps
                    )
                    if band_fvg:
                        factors.append("fvg")
                    stop = max(ote_bear.high, ote_bear.impulse_high) + buf
                    consider(make_signal(-1, "ote", stop, factors, reasons))

            # PB: mitigated block in trend, close back beyond the block edge
            for block in (blocks if "pb" in enabled else ()):
                if block.bar > i or block.dead or block.breaker or block.mitigated is None:
                    continue
                if i - block.mitigated > 16:
                    continue
                side = block.side
                if side == 1:
                    if not (bull_bias and trend == "bullish" and bar_close > block.top):
                        continue
                    stop = block.bottom - buf
                    reasons = ["PB retest of order block, close above block top"]
                else:
                    if not (bear_bias and trend == "bearish" and bar_close < block.bottom):
                        continue
                    stop = block.top + buf
                    reasons = ["PB retest of order block, close below block bottom"]
                factors = ["order_block", "structure_bos"]
                if cfg.pb_credit_trend and ((side == 1 and bull_bias) or (side == -1 and bear_bias)):
                    factors.append("trend_alignment")
                if vol_high:
                    factors.append("volume")
                confluent = False
                for g in gaps:
                    g_eff = g.effective_side()
                    g_valid = g.inverted is not None or g.invalid is None
                    if g_valid and g.bar <= i and g_eff == side and g.bottom <= block.top and g.top >= block.bottom:
                        confluent = True
                        break
                if confluent:
                    factors.append("fvg")
                consider(make_signal(side, "pb", stop, factors, reasons))

            # 8) cooldown (per strategy:side) + emit
            if best is not None:
                key = f"{best.strategy}:{best.side}"
                previous = last_sig.get(key)
                if previous is None or i - previous >= cfg.signal_cooldown_bars:
                    last_sig[key] = i
                    signals.append(best)

            # 9) bounded arrays, same limits as the Pine script
            if len(gaps) > MAX_GAPS:
                del gaps[: len(gaps) - MAX_GAPS]
            if len(blocks) > MAX_BLOCKS:
                del blocks[: len(blocks) - MAX_BLOCKS]
            if len(pools) > MAX_POOLS:
                del pools[: len(pools) - MAX_POOLS]

        out.signals = signals
        out.stats = {
            "bars": total,
            "signals": len(signals),
            "by_strategy": {name: sum(1 for s in signals if s.strategy == name) for name in STRATEGIES},
            **n_events,
        }
        return out


def run_community(
    candles: pd.DataFrame,
    config: CommunityConfig | None = None,
    symbol: str = "BTC/USDT:USDT",
    timeframe: str = "15m",
) -> CommunityAnalysis:
    return CommunitySMCEngine(config).run(candles, symbol, timeframe)


# --------------------------------------------------------------------------- eval
def _simulate_outcome(candles: pd.DataFrame, signal: Any, max_hold_bars: int = 96) -> float:
    """Return +1 for target hit, -1 for stop hit, 0 for timeout (stop wins ties).

    Fills are assumed at the next bar (the signal is only known at the close of
    ``signal.index``), matching the project's backtest convention.
    """
    high = candles["high"].to_numpy(dtype="float64")
    low = candles["low"].to_numpy(dtype="float64")
    start = int(signal.index) + 1
    end = min(len(candles), start + max_hold_bars)
    for j in range(start, end):
        if signal.side == "long":
            if low[j] <= signal.stop:
                return -1.0
            if high[j] >= signal.take_profit:
                return 1.0
        else:
            if high[j] >= signal.stop:
                return -1.0
            if low[j] <= signal.take_profit:
                return 1.0
    return 0.0


def _summarise(signals: list[Any], candles: pd.DataFrame, max_hold: int = 96) -> dict[str, Any]:
    outcomes = [_simulate_outcome(candles, s, max_hold) for s in signals]
    wins = sum(1 for o in outcomes if o > 0)
    losses = sum(1 for o in outcomes if o < 0)
    timeouts = sum(1 for o in outcomes if o == 0)
    closed = wins + losses
    return {
        "count": len(signals),
        "wins": wins,
        "losses": losses,
        "timeouts": timeouts,
        "win_rate": round(wins / closed, 4) if closed else 0.0,
        "by_strategy": {name: sum(1 for s in signals if s.strategy == name) for name in STRATEGIES},
        "by_side": {
            "long": sum(1 for s in signals if s.side == "long"),
            "short": sum(1 for s in signals if s.side == "short"),
        },
    }


def compare_with_engine(
    candles: pd.DataFrame,
    symbol: str = "BTC/USDT:USDT",
    timeframe: str = "15m",
    strategy: StrategyConfig | None = None,
    community: CommunityConfig | None = None,
    community_overrides: dict[str, Any] | None = None,
    max_hold_bars: int = 96,
    include_signals: bool = False,
) -> dict[str, Any]:
    """Run SMCEngine and the community engine on identical candles and diff their signals.

    ``include_signals=True`` adds the two signal lists (as dicts) under
    ``engine_signals`` / ``community_signals`` for per-signal inspection.
    """
    from .engine import SMCEngine  # local import keeps module import cheap

    strategy = strategy or StrategyConfig()
    community_cfg = community or CommunityConfig.from_strategy(strategy, **(community_overrides or {}))
    engine_analysis = SMCEngine(strategy).run(candles, symbol, timeframe)
    community_analysis = run_community(candles, community_cfg, symbol, timeframe)

    engine_sigs = engine_analysis.signals
    comm_sigs = community_analysis.signals

    engine_keys = {(int(s.index), s.side) for s in engine_sigs}
    comm_keys = {(int(s.index), s.side) for s in comm_sigs}
    overlap = engine_keys & comm_keys

    engine_same_bar = {(int(s.index), s.strategy, s.side) for s in engine_sigs}
    comm_same_bar = {(int(s.index), s.strategy, s.side) for s in comm_sigs}
    strategy_overlap = engine_same_bar & comm_same_bar

    report = {
        "symbol": symbol,
        "timeframe": timeframe,
        "bars": int(len(candles)),
        "config": {
            "min_confidence": strategy.min_confidence,
            "min_rr": strategy.min_rr,
            "target_rr": strategy.target_rr,
        },
        "community_config": {
            "ob_use_body": community_cfg.ob_use_body,
            "ob_mit_mode": community_cfg.ob_mit_mode,
            "use_breaker": community_cfg.use_breaker,
            "fvg_strict": community_cfg.fvg_strict,
            "sweep_require_open": community_cfg.sweep_require_open,
            "sweep_penetration_atr": community_cfg.sweep_penetration_atr,
            "ifvg_body_ratio": community_cfg.ifvg_body_ratio,
            "pb_credit_trend": community_cfg.pb_credit_trend,
            "min_fvg_atr": community_cfg.min_fvg_atr,
            "min_fvg_vol": community_cfg.min_fvg_vol,
            "volume_confirm": community_cfg.volume_confirm,
            "enabled_strategies": list(community_cfg.enabled_strategies),
        },
        "engine": _summarise(engine_sigs, candles, max_hold_bars),
        "community": _summarise(comm_sigs, candles, max_hold_bars),
        "overlap": {
            "same_bar_same_side": len(overlap),
            "same_bar_same_strategy_side": len(strategy_overlap),
            "jaccard_bar_side": round(len(overlap) / max(1, len(engine_keys | comm_keys)), 4),
        },
        "engine_stats": {
            "structure_events": len(engine_analysis.structure),
            "fvgs": len(engine_analysis.fvgs),
            "order_blocks": len(engine_analysis.order_blocks),
            "liquidity": len(engine_analysis.liquidity),
            "sweeps": len(engine_analysis.sweeps),
            "swings": len(engine_analysis.swings),
        },
        "community_stats": community_analysis.stats,
    }
    if include_signals:
        report["engine_signals"] = [{**s.to_dict(), "index": int(s.index)} for s in engine_sigs]
        report["community_signals"] = [s.to_dict() for s in comm_sigs]
    return report
