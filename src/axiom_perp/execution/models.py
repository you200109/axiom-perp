"""Order, position and trade records shared by the backtester and the desk."""

from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class Position:
    """An open (or closed) position in the perpetual market."""

    id: str
    symbol: str
    side: str  # "long" | "short"
    strategy: str
    quantity: float
    entry_price: float
    stop_price: float
    take_profit: float
    leverage: float
    margin: float
    risk_amount: float
    entry_ts: int
    entry_index: int = -1
    initial_stop: float = 0.0
    current_stop: float = 0.0
    mark_price: float = 0.0
    fees_paid: float = 0.0
    funding_paid: float = 0.0
    realized_pnl: float = 0.0
    close_price: float | None = None
    exit_ts: int | None = None
    exit_reason: str = ""
    status: str = "open"
    r_multiple: float = 0.0
    signal_id: str = ""
    confidence: float = 0.0
    reasons: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.initial_stop:
            self.initial_stop = self.stop_price
        if not self.current_stop:
            self.current_stop = self.stop_price
        if not self.mark_price:
            self.mark_price = self.entry_price

    @property
    def direction(self) -> float:
        return 1.0 if self.side == "long" else -1.0

    @property
    def notional(self) -> float:
        return abs(self.quantity) * self.mark_price

    @property
    def risk_distance(self) -> float:
        return abs(self.entry_price - self.initial_stop)

    def unrealized_pnl(self, price: float | None = None) -> float:
        """Mark-to-market PnL of the position at ``price``."""
        mark = self.mark_price if price is None else price
        return (mark - self.entry_price) * self.quantity * self.direction

    def liquidation_price(self, maintenance_rate: float = 0.005) -> float:
        """Isolated-margin liquidation estimate."""
        leverage = max(self.leverage, 1.0)
        maintenance = max(maintenance_rate, 0.0)
        if self.side == "long":
            return self.entry_price * (1.0 - 1.0 / leverage + maintenance)
        return self.entry_price * (1.0 + 1.0 / leverage - maintenance)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "symbol": self.symbol,
            "side": self.side,
            "strategy": self.strategy,
            "quantity": self.quantity,
            "entry_price": self.entry_price,
            "mark_price": self.mark_price,
            "unrealized_pnl": round(self.unrealized_pnl(), 4),
            "stop_price": self.current_stop,
            "take_profit": self.take_profit,
            "leverage": self.leverage,
            "margin": round(self.margin, 4),
            "status": self.status,
            "entry_time": self.entry_ts,
            "exit_time": self.exit_ts,
            "exit_reason": self.exit_reason,
            "r_multiple": round(self.r_multiple, 3),
            "signal_id": self.signal_id,
            "confidence": round(self.confidence, 2),
            "reasons": list(self.reasons),
        }


@dataclass(slots=True)
class OrderRecord:
    """An order that was submitted to a broker."""

    id: str
    symbol: str
    side: str
    order_type: str
    quantity: float
    price: float | None
    status: str = "filled"
    created_ts: int = 0
    filled_ts: int | None = None
    filled_price: float | None = None
    fee: float = 0.0
    reduce_only: bool = False
    position_id: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "time": self.created_ts,
            "symbol": self.symbol,
            "side": self.side,
            "type": self.order_type,
            "quantity": self.quantity,
            "price": self.price,
            "status": self.status,
            "filled_price": self.filled_price,
            "fee": round(self.fee, 6),
            "reduce_only": self.reduce_only,
            "position_id": self.position_id,
            "reason": self.reason,
        }


@dataclass(slots=True)
class TradeRecord:
    """A closed round trip."""

    id: str
    symbol: str
    side: str
    strategy: str
    entry_time: int
    exit_time: int
    entry: float
    exit: float
    quantity: float
    pnl: float
    pnl_pct: float
    r_multiple: float
    exit_reason: str
    fees: float
    funding: float = 0.0
    entry_fee: float = 0.0
    margin: float = 0.0
    risk_amount: float = 0.0
    duration_bars: int = 0
    signal_id: str = ""
    confidence: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "symbol": self.symbol,
            "side": self.side,
            "strategy": self.strategy,
            "entry_time": self.entry_time,
            "exit_time": self.exit_time,
            "entry": self.entry,
            "exit": self.exit,
            "quantity": self.quantity,
            "pnl": round(self.pnl, 4),
            "pnl_pct": round(self.pnl_pct, 4),
            "r_multiple": round(self.r_multiple, 3),
            "exit_reason": self.exit_reason,
            "fees": round(self.fees, 6),
            "funding": round(self.funding, 6),
            "duration_bars": self.duration_bars,
            "signal_id": self.signal_id,
            "confidence": round(self.confidence, 2),
        }


@dataclass(slots=True)
class FillEvent:
    """Emitted whenever something happens that the UI should react to."""

    kind: str  # "signal" | "order" | "fill" | "close" | "error" | "engine"
    ts: int
    symbol: str = ""
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "ts": self.ts,
            "symbol": self.symbol,
            **self.payload,
        }

