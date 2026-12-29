"""Position sizing and account-level risk controls.

The manager is deliberately pure: it never touches the network or the broker, so the
backtester, the paper desk and the live gateway all enforce exactly the same limits.
"""

from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any

from ..config import Settings
from ..data.models import InstrumentSpec
from ..utils import clamp, safe_div


@dataclass(slots=True)
class RiskDecision:
    """Outcome of a pre-trade risk check."""

    approved: bool
    reasons: list[str] = field(default_factory=list)
    equity: float = 0.0
    risk_amount: float = 0.0
    quantity: float = 0.0
    notional: float = 0.0
    margin: float = 0.0
    leverage: float = 1.0
    stop_distance: float = 0.0
    projected_loss: float = 0.0
    liquidation_price: float | None = None
    r_multiple: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "approved": self.approved,
            "reasons": list(self.reasons),
            "equity": round(self.equity, 2),
            "risk_amount": round(self.risk_amount, 2),
            "quantity": self.quantity,
            "notional": round(self.notional, 2),
            "margin": round(self.margin, 2),
            "leverage": round(self.leverage, 2),
            "stop_distance": round(self.stop_distance, 8),
            "projected_loss": round(self.projected_loss, 2),
            "liquidation_price": (
                round(self.liquidation_price, 8)
                if self.liquidation_price is not None
                else None
            ),
            "r_multiple": round(self.r_multiple, 3),
        }


@dataclass(slots=True)
class AccountState:
    """Mutable account snapshot shared by the desk and the risk manager."""

    balance: float = 0.0
    equity: float = 0.0
    realized_pnl: float = 0.0
    unrealized_pnl: float = 0.0
    peak_equity: float = 0.0
    day_start_equity: float = 0.0
    daily_pnl: float = 0.0
    kill_switch: bool = False
    kill_reason: str = ""
    open_positions: int = 0
    exposure: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "balance": round(self.balance, 2),
            "equity": round(self.equity, 2),
            "realized_pnl": round(self.realized_pnl, 2),
            "unrealized_pnl": round(self.unrealized_pnl, 2),
            "peak_equity": round(self.peak_equity, 2),
            "daily_pnl": round(self.daily_pnl, 2),
            "kill_switch": self.kill_switch,
            "kill_reason": self.kill_reason,
            "open_positions": self.open_positions,
            "exposure": round(self.exposure, 2),
        }


class RiskManager:
    """Enforces per-trade, per-account and per-instrument risk limits."""

    def __init__(self, settings: Settings, spec: InstrumentSpec | None = None) -> None:
        self.settings = settings
        self.spec = spec

    # ------------------------------------------------------------------ sizing
    def risk_amount_for(self, equity: float) -> float:
        """Absolute currency amount allowed to be lost on one trade."""
        pct = clamp(self.settings.trading.risk_per_trade_pct, 0.01, 100.0)
        return max(0.0, equity) * pct / 100.0

    def evaluate(
        self,
        *,
        equity: float,
        entry: float,
        stop: float,
        side: str,
        leverage: float | None = None,
        open_positions: int = 0,
        exposure: float = 0.0,
        kill_switch: bool = False,
        kill_reason: str = "",
        reward_risk: float | None = None,
    ) -> RiskDecision:
        """Size a position and validate it against every configured limit."""
        reasons: list[str] = []
        stop_distance = abs(entry - stop)
        effective_leverage = clamp(
            float(leverage or self.settings.trading.max_leverage),
            1.0,
            self.settings.trading.max_leverage,
        )
        risk_amount = self.risk_amount_for(equity)

        decision = RiskDecision(
            approved=False,
            reasons=reasons,
            equity=equity,
            risk_amount=risk_amount,
            leverage=effective_leverage,
            stop_distance=stop_distance,
        )

        if kill_switch:
            reasons.append(f"熔断已触发：{kill_reason or '未知原因'}")
            return decision
        if equity <= 0:
            reasons.append("账户权益不足，无法开仓")
            return decision
        if stop_distance <= 0:
            reasons.append("止损距离无效")
            return decision
        if open_positions >= self.settings.trading.max_open_positions:
            reasons.append(
                f"已达最大持仓数上限（{self.settings.trading.max_open_positions}）"
            )
            return decision

        quantity = safe_div(risk_amount, stop_distance, 0.0)
        if self.spec is not None:
            quantity = self.spec.quantize_qty(quantity)
        if quantity <= 0:
            reasons.append("按风险预算计算出的下单量低于合约最小步长")
            return decision

        notional = quantity * entry
        margin = safe_div(notional, effective_leverage, 0.0)

        if self.spec is not None:
            if quantity < self.spec.min_qty:
                reasons.append(
                    f"下单量 {quantity} 低于最小下单量 {self.spec.min_qty}"
                )
                return decision
            if self.spec.min_notional > 0 and notional < self.spec.min_notional:
                reasons.append(
                    f"名义价值 {notional:.2f} 低于最小下单名义价值 {self.spec.min_notional}"
                )
                return decision

        max_notional = equity * self.settings.trading.max_leverage
        if notional > max_notional:
            reasons.append(
                f"名义价值 {notional:.2f} 超过最大杠杆上限对应的 {max_notional:.2f}"
            )
            return decision
        if margin > equity:
            reasons.append(f"所需保证金 {margin:.2f} 超过账户权益 {equity:.2f}")
            return decision

        total_exposure = exposure + notional
        if equity > 0 and total_exposure / equity > self.settings.trading.max_leverage:
            reasons.append("叠加现有持仓后总杠杆超限")
            return decision

        direction = 1.0 if side == "long" else -1.0
        liquidation = entry * (1.0 - direction / effective_leverage)
        if side == "short":
            liquidation = entry * (1.0 + 1.0 / effective_leverage)

        decision.approved = True
        decision.quantity = quantity
        decision.notional = notional
        decision.margin = margin
        decision.projected_loss = quantity * stop_distance
        decision.liquidation_price = liquidation
        if reward_risk:
            decision.r_multiple = float(reward_risk)
        reasons.append(
            f"风险预算 {risk_amount:.2f}（{self.settings.trading.risk_per_trade_pct}%），"
            f"数量 {quantity}，名义价值 {notional:.2f}，杠杆 {effective_leverage:g}x"
        )
        return decision

    # ------------------------------------------------------------ kill switch
    def evaluate_account(
        self,
        state: AccountState,
        *,
        day_start_equity: float | None = None,
    ) -> AccountState:
        """Refresh the account snapshot and arm the kill-switch when limits break."""
        if day_start_equity is not None:
            state.day_start_equity = day_start_equity
        state.equity = state.balance + state.unrealized_pnl
        state.peak_equity = max(state.peak_equity, state.equity)
        if state.day_start_equity <= 0:
            state.day_start_equity = state.equity
        state.daily_pnl = state.equity - state.day_start_equity

        drawdown_pct = (
            safe_div(state.peak_equity - state.equity, state.peak_equity, 0.0) * 100.0
        )
        daily_loss_pct = (
            safe_div(-state.daily_pnl, state.day_start_equity, 0.0) * 100.0
        )
        if daily_loss_pct >= self.settings.trading.daily_loss_limit_pct:
            state.kill_switch = True
            state.kill_reason = (
                f"日内亏损 {daily_loss_pct:.2f}% 达到上限 "
                f"{self.settings.trading.daily_loss_limit_pct:.2f}%"
            )
        elif drawdown_pct >= self.settings.trading.max_drawdown_pct:
            state.kill_switch = True
            state.kill_reason = (
                f"账户回撤 {drawdown_pct:.2f}% 达到上限 "
                f"{self.settings.trading.max_drawdown_pct:.2f}%"
            )
        return state

    def drawdown_pct(self, state: AccountState) -> float:
        """Current peak-to-trough drawdown in percent."""
        return safe_div(state.peak_equity - state.equity, state.peak_equity, 0.0) * 100.0

    def exposure_pct(self, state: AccountState) -> float:
        """Open notional as a percentage of equity."""
        return safe_div(state.exposure, state.equity, 0.0) * 100.0

