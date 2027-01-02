"""Zone trackers: fair value gaps, order blocks, liquidity pools and OTE."""

from __future__ import annotations

from dataclasses import dataclass, field

from .models import FVG, LiquidityLevel, OTEZone, OrderBlock, Swing


@dataclass
class FVGTracker:
    """Tracks fair value gaps and their fill / invalidation / inversion lifecycle."""

    gaps: list[FVG] = field(default_factory=list)
    _counter: int = 0
    _live: list[FVG] = field(default_factory=list, repr=False)

    def add(
        self,
        side: str,
        bottom: float,
        top: float,
        index: int,
        ts: int,
        volume_ratio: float = 1.0,
    ) -> FVG:
        """Register a newly confirmed gap."""
        self._counter += 1
        gap = FVG(
            id=f"fvg-{self._counter}",
            side=side,
            top=top,
            bottom=bottom,
            start_index=index,
            confirmed_index=index,
            ts=ts,
            label="FVG",
            volume_ratio=volume_ratio,
        )
        self.gaps.append(gap)
        self._live.append(gap)
        return gap

    def update(self, index: int, high: float, low: float, close: float) -> None:
        """Advance every gap's lifecycle state with the current bar."""
        live = self._live
        i = 0
        n = len(live)
        while i < n:
            gap = live[i]
            if gap.confirmed_index < index:
                if gap.side == "bullish":
                    if gap.filled_index is None and low <= gap.top:
                        gap.filled_index = index
                    if gap.invalidated_index is None and low <= gap.bottom:
                        gap.invalidated_index = index
                    if (
                        gap.invalidated_index is not None
                        and gap.inverted_index is None
                        and close > gap.top
                    ):
                        gap.inverted_index = index
                        gap.label = "IFVG"
                else:
                    if gap.filled_index is None and high >= gap.bottom:
                        gap.filled_index = index
                    if gap.invalidated_index is None and high >= gap.top:
                        gap.invalidated_index = index
                    if (
                        gap.invalidated_index is not None
                        and gap.inverted_index is None
                        and close < gap.bottom
                    ):
                        gap.inverted_index = index
                        gap.label = "IFVG"
            if gap.inverted_index is not None:
                live[i] = live[-1]
                live.pop()
                n -= 1
            else:
                i += 1

    def active_at(self, index: int, side: str | None = None) -> list[FVG]:
        """Gaps that are tradable at ``index`` (optionally filtered by effective side)."""
        result = []
        for gap in self.gaps:
            if gap.confirmed_index > index:
                continue
            status = gap.status_at(index)
            if status not in {"open", "filled", "inverted"}:
                continue
            if side is not None and gap.effective_side_at(index) != side:
                continue
            result.append(gap)
        return result


@dataclass
class OrderBlockTracker:
    """Tracks order blocks created by confirmed structure breaks."""

    blocks: list[OrderBlock] = field(default_factory=list)
    _counter: int = 0
    _live: list[OrderBlock] = field(default_factory=list, repr=False)

    def add(
        self,
        side: str,
        top: float,
        bottom: float,
        index: int,
        ts: int,
        displacement_atr: float = 0.0,
    ) -> OrderBlock:
        """Register a confirmed order block."""
        self._counter += 1
        block = OrderBlock(
            id=f"ob-{self._counter}",
            side=side,
            top=top,
            bottom=bottom,
            start_index=index,
            confirmed_index=index,
            ts=ts,
            displacement_atr=displacement_atr,
            status_label="confirmed",
        )
        self.blocks.append(block)
        self._live.append(block)
        return block

    def update(self, index: int, high: float, low: float) -> None:
        """Mark blocks as mitigated once price trades back into them."""
        live = self._live
        i = 0
        n = len(live)
        while i < n:
            block = live[i]
            if block.confirmed_index < index:
                if block.side == "bullish" and low <= block.top:
                    block.mitigated_index = index
                    block.status_label = "mitigated"
                elif block.side == "bearish" and high >= block.bottom:
                    block.mitigated_index = index
                    block.status_label = "mitigated"
            if block.mitigated_index is not None:
                live[i] = live[-1]
                live.pop()
                n -= 1
            else:
                i += 1

    def active_at(self, index: int, side: str | None = None) -> list[OrderBlock]:
        """Order blocks still tradable at ``index``."""
        result = []
        for block in self.blocks:
            if block.confirmed_index > index:
                continue
            if block.status_at(index) != "active":
                continue
            if side is not None and block.side != side:
                continue
            result.append(block)
        return result


@dataclass
class LiquidityTracker:
    """Clusters swing liquidity into pools and records liquidity sweeps."""

    levels: list[LiquidityLevel] = field(default_factory=list)
    sweeps: list[dict] = field(default_factory=list)
    _counter: int = 0
    _tolerance: float = 0.15
    _live: list[LiquidityLevel] = field(default_factory=list, repr=False)

    def set_tolerance(self, tolerance: float) -> None:
        """Set the equal-level clustering tolerance (in ATR units)."""
        self._tolerance = max(0.0, float(tolerance))

    def add_swing(self, swing: Swing, atr: float) -> None:
        """Register (or merge into an existing pool) the liquidity behind a swing."""
        tolerance = max(self._tolerance * max(atr, 1e-9), 1e-9)
        side = "buy_side" if swing.kind == "high" else "sell_side"
        kind = "swing_high" if swing.kind == "high" else "swing_low"
        for level in self.levels:
            if level.swept_index is not None or level.side != side:
                continue
            if abs(level.price - swing.price) <= tolerance:
                level.touches += 1
                level.price = (level.price + swing.price) / 2.0
                level.kind = "equal_high" if kind == "swing_high" else "equal_low"
                level.confirmed_index = max(level.confirmed_index, swing.confirmed_index)
                return
        self._counter += 1
        level = LiquidityLevel(
            id=f"liq-{self._counter}",
            price=swing.price,
            side=side,
            kind=kind,
            touches=1,
            confirmed_index=swing.confirmed_index,
            created_index=swing.index,
            ts=swing.ts,
        )
        self.levels.append(level)
        self._live.append(level)

    def update(self, index: int, ts: int, high: float, low: float, close: float) -> None:
        """Detect sweeps: price wicks beyond a pool but closes back inside."""
        live = self._live
        i = 0
        n = len(live)
        while i < n:
            level = live[i]
            swept = False
            if level.confirmed_index < index:
                if level.side == "buy_side":
                    if high > level.price and close < level.price:
                        level.swept_index = index
                        swept = True
                        self.sweeps.append(
                            {
                                "level": level,
                                "index": index,
                                "ts": ts,
                                "side": "bearish",
                                "price": level.price,
                                "kind": level.kind,
                                "touches": level.touches,
                            }
                        )
                else:
                    if low < level.price and close > level.price:
                        level.swept_index = index
                        swept = True
                        self.sweeps.append(
                            {
                                "level": level,
                                "index": index,
                                "ts": ts,
                                "side": "bullish",
                                "price": level.price,
                                "kind": level.kind,
                                "touches": level.touches,
                            }
                        )
            if swept:
                del live[i]
                n -= 1
            else:
                i += 1

    def active_at(self, index: int, side: str | None = None) -> list[LiquidityLevel]:
        """Unswept liquidity pools known at ``index``."""
        result = []
        for level in self.levels:
            if level.confirmed_index > index or level.swept_index is not None:
                continue
            if side is not None and level.side != side:
                continue
            result.append(level)
        return result


@dataclass
class OTECalculator:
    """Builds Optimal Trade Entry retracement zones from confirmed impulse legs."""

    zones: list[OTEZone] = field(default_factory=list)
    ote_start: float = 0.618
    ote_end: float = 0.79
    _counter: int = 0
    _latest_len: int = field(default=-1, init=False, repr=False)
    _latest_by_side: dict = field(default_factory=dict, init=False, repr=False)

    def set_ratios(self, start: float, end: float) -> None:
        """Configure the retracement band (e.g. 0.618 - 0.79)."""
        low = max(0.0, min(start, end))
        high = max(0.0, max(start, end))
        self.ote_start = low
        self.ote_end = high

    def add_bullish(self, impulse_low: float, impulse_high: float, index: int, ts: int, leg_index: int) -> None:
        """Create a bullish OTE zone from an up-leg (low -> high)."""
        leg = impulse_high - impulse_low
        if leg <= 0:
            return
        zone_high = impulse_high - self.ote_start * leg
        zone_low = impulse_high - self.ote_end * leg
        if zone_low <= 0:
            return
        self._counter += 1
        self.zones.append(
            OTEZone(
                side="bullish",
                low=zone_low,
                high=zone_high,
                start_index=leg_index,
                end_index=index,
                start_ts=ts,
                end_ts=ts,
                impulse_low=impulse_low,
                impulse_high=impulse_high,
                equilibrium=impulse_high - 0.705 * leg,
            )
        )

    def add_bearish(self, impulse_high: float, impulse_low: float, index: int, ts: int, leg_index: int) -> None:
        """Create a bearish OTE zone from a down-leg (high -> low)."""
        leg = impulse_high - impulse_low
        if leg <= 0:
            return
        zone_low = impulse_low + self.ote_start * leg
        zone_high = impulse_low + self.ote_end * leg
        self._counter += 1
        self.zones.append(
            OTEZone(
                side="bearish",
                low=zone_low,
                high=zone_high,
                start_index=leg_index,
                end_index=index,
                start_ts=ts,
                end_ts=ts,
                impulse_low=impulse_low,
                impulse_high=impulse_high,
                equilibrium=impulse_low + 0.705 * leg,
            )
        )

    def latest(self, side: str) -> OTEZone | None:
        """Most recent zone for ``side``."""
        zones = self.zones
        length = len(zones)
        if length != self._latest_len:
            self._latest_len = length
            self._latest_by_side.clear()
        cache = self._latest_by_side
        if side in cache:
            return cache[side]
        result: OTEZone | None = None
        for zone in reversed(zones):
            if zone.side == side:
                result = zone
                break
        cache[side] = result
        return result

