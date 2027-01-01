"""Portfolio accounting: cash, positions, fees, funding and realised PnL.

The ledger is the single source of truth for money. The backtester, the paper desk
and the live gateway all mutate the same primitives so that a simulated fill and a
real fill are accounted for identically.
"""

from __future__ import annotations
import itertools
from dataclasses import dataclass, field
from typing import Any

from ..utils import safe_div
from .models import OrderRecord, Position, TradeRecord


@dataclass(slots=True)
class ExecutionCosts:
    """Static cost model shared by every venue."""

    fee_bps: float = 5.0
    slippage_bps: float = 2.0
    funding_rate_bps: float = 1.0
    funding_interval_bars: int = 32
    maintenance_margin_rate: float = 0.005

    def fee_for(self, notional: float) -> float:
        return abs(notional) * self.fee_bps / 10_000.0

    def slippage_for(self, notional: float) -> float:
        return abs(notional) * self.slippage_bps / 10_000.0


class Ledger:
    """Cash + positions + realised/unrealised PnL with a full trade history."""

    def __init__(
        self,
        starting_equity: float,
        costs: ExecutionCosts | None = None,
    ) -> None:
        self.starting_equity = float(starting_equity)
        self.costs = costs or ExecutionCosts()
        self.balance = float(starting_equity)
        self.realized_pnl = 0.0
        self.fees_paid = 0.0
        self.funding_paid = 0.0
        self.positions: dict[str, Position] = {}
        self.orders: list[OrderRecord] = []
        self.trades: list[TradeRecord] = []
        self.equity_curve: list[dict[str, Any]] = []
        self._ids = itertools.count(1)
        self._last_snapshot_ts: int | None = None
        self._last_snapshot_benchmark: float | None = None

    # ------------------------------------------------------------- identifiers
    def next_id(self, prefix: str) -> str:
        return f"{prefix}-{next(self._ids)}"

    # ------------------------------------------------------------------ state
    @property
    def unrealized_pnl(self) -> float:
        return sum(position.unrealized_pnl() for position in self.positions.values())

    @property
    def equity(self) -> float:
        return self.balance + self.unrealized_pnl

    @property
    def exposure(self) -> float:
        return sum(position.notional for position in self.positions.values())

    @property
    def open_positions(self) -> int:
        return len(self.positions)

    def open_list(self) -> list[Position]:
        return list(self.positions.values())

    # ---------------------------------------------------------------- actions
    def open_position(
        self,
        *,
        symbol: str,
        side: str,
        quantity: float,
        entry_price: float,
        stop_price: float,
        take_profit: float,
        strategy: str,
        ts: int,
        leverage: float = 1.0,
        margin: float = 0.0,
        risk_amount: float = 0.0,
        entry_index: int = -1,
        signal_id: str = "",
        confidence: float = 0.0,
        reasons: list[str] | None = None,
        trailing_atr: float = 0.0,
    ) -> Position:
        """Register a filled entry, charging the entry fee immediately."""
        position_id = self.next_id("pos")
        notional = quantity * entry_price
        fee = self.costs.fee_for(notional)
        self.balance -= fee
        self.fees_paid += fee
        position = Position(
            id=position_id,
            symbol=symbol,
            side=side,
            strategy=strategy,
            quantity=quantity,
            entry_price=entry_price,
            stop_price=stop_price,
            take_profit=take_profit,
            leverage=leverage,
            margin=margin or safe_div(notional, max(leverage, 1.0), 0.0),
            risk_amount=risk_amount,
            entry_ts=ts,
            entry_index=entry_index,
            fees_paid=fee,
            mark_price=entry_price,
            trailing_atr=float(trailing_atr or 0.0),
            # Cross-margin liquidation needs the account equity snapshot; refresh
            # it after the entry fee has been debited (self.equity includes it).
            account_equity=self.equity,
            signal_id=signal_id,
            confidence=confidence,
            reasons=list(reasons or []),
        )
        self.positions[position_id] = position
        self.orders.append(
            OrderRecord(
                id=self.next_id("ord"),
                symbol=symbol,
                side=side,
                order_type="market",
                quantity=quantity,
                price=entry_price,
                status="filled",
                created_ts=ts,
                filled_ts=ts,
                filled_price=entry_price,
                fee=fee,
                position_id=position_id,
                reason=strategy,
            )
        )
        return position

    def close_position(
        self,
        position_id: str,
        price: float,
        ts: int,
        reason: str,
        bars_held: int = 0,
    ) -> TradeRecord | None:
        """Close a position at ``price`` and book the realised PnL."""
        position = self.positions.get(position_id)
        if position is None:
            return None
        direction = position.direction
        gross = (price - position.entry_price) * position.quantity * direction
        fee = self.costs.fee_for(position.quantity * price)
        funding = position.funding_paid
        net = gross - fee
        # Entry fee was debited from ``balance`` at open and funding at each
        # settlement; the cash flow here is therefore ``net``. ``trade.pnl``
        # keeps its long-standing definition (gross minus exit fee) while the
        # aggregate reconciliation happens in the backtest metrics layer.
        self.balance += net
        self.realized_pnl += net
        self.fees_paid += fee

        position.mark_price = price
        position.close_price = price
        position.exit_ts = ts
        position.exit_reason = reason
        position.status = "closed"
        position.realized_pnl = net
        risk_distance = position.risk_distance
        position.r_multiple = safe_div(net, risk_distance * position.quantity, 0.0)

        self.positions.pop(position_id, None)
        trade = TradeRecord(
            id=position.id,
            symbol=position.symbol,
            side=position.side,
            strategy=position.strategy,
            entry_time=position.entry_ts,
            exit_time=ts,
            entry=position.entry_price,
            exit=price,
            quantity=position.quantity,
            pnl=net,
            pnl_pct=safe_div(net, max(position.margin, 1e-9), 0.0) * 100.0,
            r_multiple=position.r_multiple,
            exit_reason=reason,
            fees=position.fees_paid + fee,
            funding=funding,
            entry_fee=position.fees_paid,
            margin=position.margin,
            risk_amount=position.risk_amount,
            duration_bars=bars_held,
            signal_id=position.signal_id,
            confidence=position.confidence,
        )
        self.trades.append(trade)
        self.orders.append(
            OrderRecord(
                id=self.next_id("ord"),
                symbol=position.symbol,
                side="close" if position.side == "long" else "close",
                order_type="market",
                quantity=position.quantity,
                price=price,
                status="filled",
                created_ts=ts,
                filled_ts=ts,
                filled_price=price,
                fee=fee,
                reduce_only=True,
                position_id=position_id,
                reason=reason,
            )
        )
        return trade

    def apply_funding(self, ts: int) -> float:
        """Charge funding on every open position (8h-style settlement)."""
        rate = self.costs.funding_rate_bps / 10_000.0
        charged = 0.0
        for position in list(self.positions.values()):
            notional = position.quantity * position.mark_price
            amount = notional * rate * position.direction
            position.funding_paid += amount
            self.balance -= amount
            self.funding_paid += amount
            self.realized_pnl -= amount
            charged += amount
        return charged

    def mark_to_market(self, price: float) -> None:
        """Update the mark price (and cross-margin equity snapshot) of every open position.

        ``account_equity`` is the equity that backs the position in cross mode:
        total equity *excluding the position's own unrealized PnL* (including it
        would double-count the loss the liquidation price is solving for).
        """
        for position in self.positions.values():
            position.mark_price = price
        equity = self.equity
        for position in self.positions.values():
            position.account_equity = equity - position.unrealized_pnl()

    def snapshot(self, ts: int, benchmark: float | None = None) -> dict[str, Any]:
        """Append a point to the equity curve and return it."""
        self._last_snapshot_ts = ts
        self._last_snapshot_benchmark = benchmark
        point = {
            "time": ts,
            "equity": round(self.equity, 4),
            "balance": round(self.balance, 4),
            "drawdown": round(self.drawdown_pct, 4),
        }
        if benchmark is not None:
            point["benchmark"] = round(benchmark, 4)
        self.equity_curve.append(point)
        return point

    def reconcile_last_snapshot(self) -> None:
        """Refresh the final equity point after end-of-data liquidation.

        The last curve point is recorded before residual positions are flattened;
        rewriting it keeps ``final_equity - starting_equity`` equal to the sum of
        realised trade PnL (including fees and funding).
        """
        if not self.equity_curve:
            return
        ts = self._last_snapshot_ts if self._last_snapshot_ts is not None else self.equity_curve[-1]["time"]
        benchmark = self._last_snapshot_benchmark
        point = {
            "time": ts,
            "equity": round(self.equity, 4),
            "balance": round(self.balance, 4),
            "drawdown": round(self.drawdown_pct, 4),
        }
        if benchmark is not None:
            point["benchmark"] = round(benchmark, 4)
        self.equity_curve[-1] = point

    @property
    def drawdown_pct(self) -> float:
        peak = max((point["equity"] for point in self.equity_curve), default=self.starting_equity)
        peak = max(peak, self.starting_equity, self.equity)
        return safe_div(peak - self.equity, peak, 0.0) * 100.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "balance": round(self.balance, 4),
            "equity": round(self.equity, 4),
            "realized_pnl": round(self.realized_pnl, 4),
            "unrealized_pnl": round(self.unrealized_pnl, 4),
            "fees_paid": round(self.fees_paid, 4),
            "funding_paid": round(self.funding_paid, 4),
            "positions": [position.to_dict() for position in self.positions.values()],
            "orders": [order.to_dict() for order in self.orders[-200:]],
            "trades": [trade.to_dict() for trade in self.trades[-200:]],
            "equity_curve": self.equity_curve[-5000:],
        }


@dataclass(slots=True)
class PaperBroker:
    """A broker that only simulates fills against a live price feed."""

    ledger: Ledger
    name: str = "paper"
    events: list[dict[str, Any]] = field(default_factory=list)

    def emit(self, kind: str, ts: int, symbol: str, **payload: Any) -> None:
        self.events.append({"kind": kind, "ts": ts, "symbol": symbol, **payload})

    def drain_events(self) -> list[dict[str, Any]]:
        events, self.events = self.events, []
        return events

