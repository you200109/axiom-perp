"""Domain objects produced by the SMC engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class Swing:
    """A confirmed pivot high/low."""

    index: int
    confirmed_index: int
    kind: str  # "high" | "low"
    price: float
    ts: int


@dataclass(slots=True)
class StructureEvent:
    """A break of structure event (BOS or CHoCH)."""

    index: int
    confirmed_index: int
    kind: str  # "BOS" | "CHoCH"
    side: str  # "bullish" | "bearish"
    price: float
    ts: int
    broken_index: int = -1


@dataclass(slots=True)
class FVG:
    """A fair value gap (which may later invert into an IFVG)."""

    id: str
    side: str  # "bullish" | "bearish" (original polarity)
    top: float
    bottom: float
    start_index: int
    confirmed_index: int
    ts: int
    filled_index: int | None = None
    invalidated_index: int | None = None
    inverted_index: int | None = None
    label: str = ""
    volume_ratio: float = 1.0

    def status_at(self, index: int) -> str:
        """State of the gap as known at bar ``index`` (causal)."""
        if self.inverted_index is not None and index >= self.inverted_index:
            return "inverted"
        if self.invalidated_index is not None and index >= self.invalidated_index:
            return "invalidated"
        if self.filled_index is not None and index >= self.filled_index:
            return "filled"
        return "open"

    def effective_side_at(self, index: int) -> str:
        """Polarity of the gap as a tradable level at bar ``index``."""
        if self.inverted_index is not None and index >= self.inverted_index:
            return "bearish" if self.side == "bullish" else "bullish"
        return self.side


@dataclass(slots=True)
class OrderBlock:
    """An order block zone."""

    id: str
    side: str  # "bullish" | "bearish"
    top: float
    bottom: float
    start_index: int
    confirmed_index: int
    ts: int
    mitigated_index: int | None = None
    status_label: str = ""
    displacement_atr: float = 0.0

    def status_at(self, index: int) -> str:
        if self.mitigated_index is not None and index >= self.mitigated_index:
            return "mitigated"
        return "active"


@dataclass(slots=True)
class LiquidityLevel:
    """An equal-high/equal-low pool or single swing liquidity."""

    id: str
    price: float
    side: str  # "buy_side" | "sell_side"
    kind: str  # "equal_high" | "equal_low" | "swing_high" | "swing_low"
    touches: int = 1
    confirmed_index: int = 0
    created_index: int = 0
    ts: int = 0
    swept_index: int | None = None

    @property
    def swept(self) -> bool:
        return self.swept_index is not None


@dataclass(slots=True)
class OTEZone:
    """Optimal trade entry retracement zone of the last impulse leg."""

    side: str  # "bullish" | "bearish"
    low: float
    high: float
    start_index: int
    end_index: int
    start_ts: int = 0
    end_ts: int = 0
    impulse_low: float = 0.0
    impulse_high: float = 0.0
    equilibrium: float = 0.0
    active: bool = False


@dataclass(slots=True)
class VolumeProfileRow:
    """One price bin of a volume profile."""

    low: float
    high: float
    mid: float
    volume: float
    share: float = 0.0
    in_value_area: bool = False
    poc: bool = False


@dataclass(slots=True)
class VolumeProfile:
    """Rolling volume-at-price snapshot known at bar ``index`` (causal).

    ``poc`` is the centre of the highest-volume bin; ``vah``/``val`` bound the
    value area (the contiguous set of bins around the POC that holds
    ``value_area_pct`` of the window volume).
    """

    index: int
    ts: int
    lookback: int
    bins: int
    start_ts: int
    low: float
    high: float
    poc: float
    vah: float
    val: float
    total_volume: float
    value_area_volume: float
    value_area_pct: float
    value_area_share: float = 0.0
    rows: list[VolumeProfileRow] = field(default_factory=list)


@dataclass(slots=True)
class VolumeProfilePoint:
    """Light per-bar history of the rolling profile (chart series)."""

    index: int
    ts: int
    poc: float
    vah: float
    val: float
    total_volume: float = 0.0


@dataclass(slots=True)
class DeltaDivergence:
    """Regular divergence between price pivots and cumulative delta.

    ``index``/``ts`` are the bar at which the pivot was confirmed - the divergence
    only becomes knowable once the swing is confirmed, never at the pivot itself.
    """

    index: int
    ts: int
    side: str  # "bullish" (price LL, delta HL) | "bearish" (price HH, delta LH)
    price: float
    prev_price: float
    pivot_index: int
    prev_pivot_index: int
    cvd: float
    prev_cvd: float
    strength: float = 0.0


@dataclass(slots=True)
class Signal:
    """A trade setup emitted by the engine."""

    id: str
    index: int
    ts: int
    side: str  # "long" | "short"
    strategy: str  # "pb" | "ifvg" | "smc" | "ote"
    entry: float
    stop: float
    take_profit: float
    confidence: float
    rr: float
    reasons: list[str] = field(default_factory=list)
    status: str = "active"
    risk_amount: float = 0.0
    quantity: float = 0.0
    invalidate_index: int | None = None
    entry_type: str = "market"
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "time": self.ts,
            "side": self.side,
            "strategy": self.strategy,
            "entry": round(self.entry, 8),
            "stop": round(self.stop, 8),
            "take_profit": round(self.take_profit, 8),
            "confidence": round(self.confidence, 2),
            "rr": round(self.rr, 3),
            "status": self.status,
            "reasons": list(self.reasons),
            "entry_type": self.entry_type,
        }

