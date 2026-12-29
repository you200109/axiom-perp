"""Live perpetual-futures execution through ccxt.

This module is deliberately *hard gated*.  Real orders are only possible when
**all three** of the following hold:

1. ``execution.live_trading_enabled`` is true in the persisted settings;
2. the environment variable ``AXIOM_ENABLE_LIVE`` is truthy;
3. ``execution.mode`` is ``"live"`` and API credentials are present.

If any of them is missing the broker refuses to build a client at all, so a
misconfiguration can never reach the exchange.

Reference implementations consulted for the order-lifecycle design:
* ``https://github.com/beydah/tradingview-webhook-tool`` - idempotent
  ``event_id`` -> ``clientOrderId`` mapping and a pre-trade risk engine.
* ``https://github.com/alexguo19/cryptocurrency_trading_service`` - perpetual
  specifics (``swap`` / ``reduceOnly`` / position reconciliation).
* ``https://github.com/ccxt/ccxt`` - the unified exchange adapter (MIT).
"""

from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass, field
from typing import Any

from ..config import Settings, live_trading_allowed
from ..data.models import InstrumentSpec
from ..utils import utc_now_ms

LOGGER = logging.getLogger(__name__)


class LiveTradingDisabled(RuntimeError):
    """Raised when live execution is requested but not authorised."""


@dataclass(slots=True)
class LiveOrderRequest:
    """A single live order instruction."""

    symbol: str
    side: str  # "buy" | "sell"
    quantity: float
    order_type: str = "market"
    price: float | None = None
    take_profit: float | None = None
    stop_loss: float | None = None
    reduce_only: bool = False
    strategy: str = "manual"
    client_order_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "side": self.side,
            "quantity": self.quantity,
            "order_type": self.order_type,
            "price": self.price,
            "take_profit": self.take_profit,
            "stop_loss": self.stop_loss,
            "reduce_only": self.reduce_only,
            "strategy": self.strategy,
            "client_order_id": self.client_order_id,
        }


@dataclass(slots=True)
class LiveOrderResult:
    """Outcome of a live order submission."""

    ok: bool
    order_id: str = ""
    status: str = "rejected"
    filled_price: float | None = None
    quantity: float = 0.0
    fee: float = 0.0
    reason: str = ""
    client_order_id: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "order_id": self.order_id,
            "status": self.status,
            "filled_price": self.filled_price,
            "quantity": self.quantity,
            "fee": round(self.fee, 8),
            "reason": self.reason,
            "client_order_id": self.client_order_id,
            "raw": self.raw,
        }


class LiveBroker:
    """ccxt-backed live broker guarded by three independent switches."""

    def __init__(self, settings: Settings | None = None, spec: InstrumentSpec | None = None) -> None:
        self.settings = settings or Settings()
        self.spec = spec
        self._exchange = None
        self._seen_client_ids: set[str] = set()

    # ------------------------------------------------------------- guards
    def blocking_reason(self) -> str:
        """Return why live trading is unavailable (empty string when it is)."""
        if not self.settings.execution.live_trading_enabled:
            return "设置项 execution.live_trading_enabled 未开启。"
        if os.getenv("AXIOM_ENABLE_LIVE", "").lower() not in {"1", "true", "yes"}:
            return "环境变量 AXIOM_ENABLE_LIVE 未开启（需要 1/true/yes）。"
        if str(self.settings.execution.mode).lower() != "live":
            return "执行模式不是 live，当前为 " + str(self.settings.execution.mode) + "。"
        if not (os.getenv("AXIOM_API_KEY") or "").strip():
            return "未配置交易所 API 密钥 AXIOM_API_KEY。"
        if not (os.getenv("AXIOM_API_SECRET") or "").strip():
            return "未配置交易所 API 密钥 AXIOM_API_SECRET。"
        return ""

    def enabled(self) -> bool:
        """True when every switch allows real orders."""
        return not self.blocking_reason()

    def status(self) -> dict[str, Any]:
        """Safe-to-expose live trading status for the UI."""
        reason = self.blocking_reason()
        return {
            "enabled": not reason,
            "reason": reason or "实盘通道已解锁。",
            "setting_enabled": bool(self.settings.execution.live_trading_enabled),
            "env_enabled": os.getenv("AXIOM_ENABLE_LIVE", "").lower() in {"1", "true", "yes"},
            "mode": self.settings.execution.mode,
            "exchange": self.exchange_id,
            "testnet": self.testnet,
            "credentials_present": bool(
                (os.getenv("AXIOM_API_KEY") or "").strip()
                and (os.getenv("AXIOM_API_SECRET") or "").strip()
            ),
        }

    def _guard(self) -> None:
        reason = self.blocking_reason()
        if reason:
            raise LiveTradingDisabled(reason)

    # ----------------------------------------------------------- exchange
    @property
    def exchange_id(self) -> str:
        """ccxt exchange id used for live orders."""
        return (os.getenv("AXIOM_EXCHANGE") or self.settings.execution.exchange or "binanceusdm").strip()

    @property
    def testnet(self) -> bool:
        """True when the broker talks to a sandbox."""
        return (os.getenv("AXIOM_TESTNET") or "").lower() in {"1", "true", "yes"}

    def _client(self):
        """Build (and cache) the authenticated ccxt client."""
        if self._exchange is not None:
            return self._exchange
        self._guard()
        try:
            import ccxt
        except ImportError as exc:  # pragma: no cover - ccxt is a hard dependency
            raise LiveTradingDisabled("未安装 ccxt，无法执行实盘下单。") from exc
        exchange_id = self.exchange_id
        if exchange_id not in getattr(ccxt, "exchanges", []):
            raise LiveTradingDisabled(f"ccxt 不支持交易所 {exchange_id}。")
        factory = getattr(ccxt, exchange_id)
        options: dict[str, Any] = {"defaultType": "swap"}
        if self.testnet and hasattr(factory, "set_sandbox_mode"):
            factory.set_sandbox_mode(True)
        self._exchange = factory(
            {
                "apiKey": os.getenv("AXIOM_API_KEY", "").strip(),
                "secret": os.getenv("AXIOM_API_SECRET", "").strip(),
                "enableRateLimit": True,
                "timeout": int(self.settings.data.request_timeout_seconds * 1000),
                "options": options,
            }
        )
        return self._exchange

    # -------------------------------------------------------------- orders
    def place_order(self, request: LiveOrderRequest) -> LiveOrderResult:
        """Submit a live order.  Raises :class:`LiveTradingDisabled` when gated."""
        self._guard()
        if request.quantity <= 0:
            return LiveOrderResult(
                ok=False, reason="下单数量必须大于 0。", client_order_id=request.client_order_id
            )
        side = request.side.lower()
        if side not in {"buy", "sell"}:
            return LiveOrderResult(
                ok=False, reason="下单方向必须是 buy 或 sell。", client_order_id=request.client_order_id
            )

        client_order_id = request.client_order_id or f"axiom-{uuid.uuid4().hex[:20]}"
        if client_order_id in self._seen_client_ids:
            return LiveOrderResult(
                ok=False,
                reason="该 clientOrderId 已提交过，幂等拦截（不会重复下单）。",
                client_order_id=client_order_id,
                status="duplicate",
            )

        exchange = self._client()
        params: dict[str, Any] = {"clientOrderId": client_order_id}
        if request.reduce_only:
            params["reduceOnly"] = True
        if request.take_profit:
            params["takeProfit"] = {"triggerPrice": request.take_profit}
        if request.stop_loss:
            params["stopLoss"] = {"triggerPrice": request.stop_loss}

        try:
            order = exchange.create_order(
                request.symbol,
                request.order_type,
                side,
                float(request.quantity),
                request.price,
                params,
            )
        except Exception as exc:
            LOGGER.error("live order failed: %s", exc)
            return LiveOrderResult(
                ok=False,
                reason=f"交易所下单失败：{exc}",
                client_order_id=client_order_id,
                status="error",
            )

        self._seen_client_ids.add(client_order_id)
        return LiveOrderResult(
            ok=True,
            order_id=str(order.get("id") or ""),
            status=str(order.get("status") or "submitted"),
            filled_price=order.get("average") or order.get("price"),
            quantity=float(order.get("amount") or request.quantity),
            fee=_fee_of(order),
            reason="下单已提交。",
            client_order_id=client_order_id,
            raw=_serialisable(order),
        )

    def close_position(
        self,
        symbol: str,
        quantity: float,
        side: str = "buy",
        client_order_id: str = "",
    ) -> LiveOrderResult:
        """Close (reduce) an existing perpetual position."""
        return self.place_order(
            LiveOrderRequest(
                symbol=symbol,
                side=side,
                quantity=quantity,
                reduce_only=True,
                order_type="market",
                strategy="close",
                client_order_id=client_order_id,
            )
        )

    # ------------------------------------------------------------ account
    def fetch_balance(self) -> dict[str, Any]:
        """Raw exchange balance."""
        exchange = self._client()
        try:
            return _serialisable(exchange.fetch_balance())
        except Exception as exc:
            raise LiveTradingDisabled(f"读取账户余额失败：{exc}") from exc

    def fetch_positions(self) -> list[dict[str, Any]]:
        """Raw exchange positions."""
        exchange = self._client()
        try:
            positions = exchange.fetch_positions()
        except Exception as exc:
            raise LiveTradingDisabled(f"读取持仓失败：{exc}") from exc
        return [_serialisable(item) for item in positions or []]

    def fetch_open_orders(self, symbol: str = "") -> list[dict[str, Any]]:
        """Raw exchange open orders."""
        exchange = self._client()
        try:
            orders = exchange.fetch_open_orders(symbol or None)
        except Exception as exc:
            raise LiveTradingDisabled(f"读取挂单失败：{exc}") from exc
        return [_serialisable(item) for item in orders or []]

    def stamp(self) -> int:
        """Current wall-clock timestamp in milliseconds."""
        return utc_now_ms()


def _serialisable(payload: Any) -> Any:
    """Best-effort conversion of an exchange payload into JSON friendly data."""
    if isinstance(payload, dict):
        return {str(key): _serialisable(value) for key, value in payload.items()}
    if isinstance(payload, (list, tuple)):
        return [_serialisable(item) for item in payload]
    if isinstance(payload, (str, int, float, bool)) or payload is None:
        return payload
    return str(payload)


def _fee_of(order: dict[str, Any]) -> float:
    """Extract the fee cost from a ccxt order payload."""
    fee = order.get("fee")
    if isinstance(fee, dict):
        return float(fee.get("cost") or 0.0)
    try:
        return float(fee or 0.0)
    except (TypeError, ValueError):
        return 0.0


__all__ = [
    "LiveBroker",
    "LiveOrderRequest",
    "LiveOrderResult",
    "LiveTradingDisabled",
]
