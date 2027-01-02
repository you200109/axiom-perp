"""Swing sequencing and market-structure events (BOS / CHoCH)."""

from __future__ import annotations

from dataclasses import dataclass, field

from .models import StructureEvent, Swing


def alternate_swings(raw: list[Swing]) -> list[Swing]:
    """Force a strict high/low alternation, keeping the most extreme of same-kind pivots."""
    ordered = sorted(raw, key=lambda item: item.index)
    result: list[Swing] = []
    for swing in ordered:
        if not result:
            result.append(swing)
            continue
        last = result[-1]
        if last.kind == swing.kind:
            better = (swing.kind == "high" and swing.price > last.price) or (
                swing.kind == "low" and swing.price < last.price
            )
            if better:
                result[-1] = swing
        else:
            result.append(swing)
    return result


@dataclass
class StructureTracker:
    """Maintains confirmed swings and emits structure breaks."""

    swings: list[Swing] = field(default_factory=list)
    events: list[StructureEvent] = field(default_factory=list)
    last_swing_high: Swing | None = None
    last_swing_low: Swing | None = None
    recent_swing_high: Swing | None = None
    recent_swing_low: Swing | None = None
    trend: str = "neutral"  # "bullish" | "bearish" | "neutral"
    bos_count: int = 0

    def add_swing(self, swing: Swing) -> None:
        """Register a newly confirmed swing."""
        swings = self.swings
        if swings and swing.index < swings[-1].index:
            # Out-of-order input keeps the reference ordering semantics.
            self.swings = alternate_swings(swings + [swing])
        elif swings and swings[-1].kind == swing.kind:
            last = swings[-1]
            better = (swing.kind == "high" and swing.price > last.price) or (
                swing.kind == "low" and swing.price < last.price
            )
            if better:
                swings[-1] = swing
        else:
            swings.append(swing)
        if swing.kind == "high":
            self.last_swing_high = swing
            self.recent_swing_high = swing
        else:
            self.last_swing_low = swing
            self.recent_swing_low = swing

    def update(self, index: int, ts: int, close: float) -> StructureEvent | None:
        """Check for a break of structure on a bar close."""
        event: StructureEvent | None = None
        if self.last_swing_high is not None and close > self.last_swing_high.price:
            if self.last_swing_high.index >= index:
                return None
            kind = "CHoCH" if self.trend == "bearish" else "BOS"
            event = StructureEvent(
                index=index,
                confirmed_index=index,
                kind=kind,
                side="bullish",
                price=self.last_swing_high.price,
                ts=ts,
                broken_index=self.last_swing_high.index,
            )
            self.trend = "bullish"
            self.bos_count += 1
            self.events.append(event)
        elif self.last_swing_low is not None and close < self.last_swing_low.price:
            if self.last_swing_low.index >= index:
                return None
            kind = "CHoCH" if self.trend == "bullish" else "BOS"
            event = StructureEvent(
                index=index,
                confirmed_index=index,
                kind=kind,
                side="bearish",
                price=self.last_swing_low.price,
                ts=ts,
                broken_index=self.last_swing_low.index,
            )
            self.trend = "bearish"
            self.bos_count += 1
            self.events.append(event)
        if event is not None:
            # A break invalidates the broken swing as a future reference level.
            if event.side == "bullish":
                self.last_swing_high = None
            else:
                self.last_swing_low = None
        return event

