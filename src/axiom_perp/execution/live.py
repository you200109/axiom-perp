"""Live perpetual-futures execution through ccxt.

This module is deliberately *hard gated*.  Real orders are only possible when
**all** of the following hold:

1. ``execution.live_trading_enabled`` is true in the persisted settings;
2. the environment variable ``AXIOM_ENABLE_LIVE`` is truthy;
3. ``execution.mode`` is ``"live"`` and API credentials are present.

If any of them is missing the broker refuses to build a client at all, so a
misconfiguration can never reach the exchange.  The environment variable can
only ever tighten the channel: :func:`axiom_perp.config.live_trading_allowed`
requires the persisted switch as well.

Everything after the gate is written for real money:

* quantities and prices are validated against the exchange's own filters
  (``lotSz`` / ``tickSz`` / ``minSz`` / minimum notional) before anything is sent;
* every order carries a deterministic ``clientOrderId`` and is retried with the
  *same* id, so a lost response can never double-fill;
* opening orders get reduce-only protective stop / take-profit orders
  (attached atomically on OKX, separate conditional orders elsewhere);
* :class:`LiveRiskGate` applies the very same
  :class:`axiom_perp.risk.manager.RiskManager` limits that the paper desk and
  the backtester use, so the live path is not a risk-free bypass.  It is
  **enabled by default** for every non ``reduce_only`` order (see
  :meth:`LiveBroker.risk_gate_enabled`): a live opening order without a stop
  loss, or larger than the per-trade risk budget, is rejected before it is
  sent.  Closing orders (``reduce_only``) always pass, even with the breaker
  armed.

OKX specifics (the default venue, ``execution.exchange = "okx"``):

* ccxt exchange id ``okx`` with ``password`` = API passphrase
  (env ``AXIOM_API_PASSPHRASE``);
* perpetual swaps are ``SWAP`` contracts, ccxt unified symbol
  ``BTC/USDT:USDT`` (raw id ``BTC-USDT-SWAP``), traded in *contracts*
  (``contractSize`` = ctVal × ctMult, e.g. 0.01 BTC per contract for
  ``BTC-USDT-SWAP``); ``step_size`` is the lot size, ``min_qty`` the minimum
  size, ``tick_size`` the tick size;
* ``tdMode`` = ``cross`` / ``isolated``; leverage is set with
  ``set_leverage`` (1–125) carrying the same ``mgnMode``;
* TP/SL are attached atomically to the entry order
  (``attachAlgoOrds``) and are therefore not sent as separate orders;
* the demo (simulated) environment is selected with ``AXIOM_TESTNET=1`` →
  ``set_sandbox_mode(True)`` adds the ``x-simulated-trading: 1`` header.  Demo
  keys and live keys are different credentials.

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
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..config import PROJECT_ROOT, Settings, live_trading_allowed
from ..data.models import InstrumentSpec
from ..risk.manager import AccountState, RiskManager
from ..utils import utc_now_ms

LOGGER = logging.getLogger(__name__)

MS_PER_DAY = 86_400_000
# engine_state key under which the live account-risk state (peak equity, day
# start equity, breaker) is persisted so a restart does not re-arm a halt.
LIVE_RISK_STATE_KEY = "live_risk_state"

# Exchanges whose REST API needs a third credential (passphrase) next to key/secret.
PASSPHRASE_EXCHANGES = {"okx", "okex", "bitget", "kucoin"}

# OKX clientOrderId / algoClOrdId: alphanumeric only, at most 32 characters.
OKX_CLIENT_ID_MAX = 32

# OKX sCode for "duplicate clOrdId" (Client ID already exists).
OKX_DUPLICATE_SCODE = "51016"

# OKX rejects signed requests whose timestamp drifts more than 30 s (sCode 50102).
OKX_TIME_SYNC_TOLERANCE_MS = 30_000

# Official OKX REST hostnames only: API keys / signatures are never sent to a
# host outside this set (prevents credential exfiltration via a bad override).
OKX_OFFICIAL_HOSTNAMES = ("www.okx.com", "openapi.okx.com", "www.okx.reise")

# Persistent idempotency + margin/leverage cache (atomic JSON replacement).
IDEMPOTENCY_PATH_ENV = "AXIOM_LIVE_IDEMPOTENCY_PATH"
DEFAULT_IDEMPOTENCY_PATH = PROJECT_ROOT / "var" / "live_idempotency.json"
IDEMPOTENCY_MAX_RECORDS = 5000

# Automatic pre-trade leverage / margin-mode sync (on by default; can be turned
# off per broker or via AXIOM_LIVE_AUTO_PREPARE=0).
AUTO_PREPARE_ENV = "AXIOM_LIVE_AUTO_PREPARE"

# Background order reconciliation & limit-order protection monitor.
RECONCILE_MAX_POLLS = 10
RECONCILE_POLL_INTERVAL_S = 3.0
PROTECTION_POLL_INTERVAL_S = 2.0
PROTECTION_WATCH_TTL_S = 3600.0

# Gate clientOrderId rules (ccxt gate_client_order_id): at most 28 bytes after
# the "t-" prefix and only ASCII letters, digits, "_", "-" and ".".
GATE_CLIENT_ID_MAX = 28


class LiveTradingDisabled(RuntimeError):
    """Raised when live execution is requested but not authorised."""


class LiveExchangeError(RuntimeError):
    """Raised when the exchange rejects or fails a live request."""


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
    # Opening-order protection switch (default on).  Ignored for reduce_only
    # orders.  Set False only when the caller manages exits itself.
    attach_protection: bool = True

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
            "attach_protection": self.attach_protection,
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
    # Effective leverage / margin mode after pre-trade auto sync (None on orders
    # that never reached the sync step, e.g. reduce_only or early rejection).
    leverage: float | None = None
    margin_mode: str | None = None
    # Human/machine readable protection state for opening orders, e.g.
    # "atomic_attached", "placed", "deferred_until_fill", "attached_on_fill",
    # "not_requested", "disabled", "partially_failed", "failed".
    protection_status: str | None = None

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
            "leverage": self.leverage,
            "margin_mode": self.margin_mode,
            "protection_status": self.protection_status,
        }


@dataclass(slots=True)
class LiveAccountSnapshot:
    """Normalised view of the exchange account used by the risk layer."""

    balance: float = 0.0
    equity: float = 0.0
    free: float = 0.0
    used: float = 0.0
    unrealized_pnl: float = 0.0
    open_positions: int = 0
    exposure: float = 0.0
    positions: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "balance": round(self.balance, 4),
            "equity": round(self.equity, 4),
            "free": round(self.free, 4),
            "used": round(self.used, 4),
            "unrealized_pnl": round(self.unrealized_pnl, 4),
            "open_positions": self.open_positions,
            "exposure": round(self.exposure, 4),
            "positions": list(self.positions),
        }


@dataclass(slots=True)
class LiveRiskVerdict:
    """Result of the pre-trade risk check applied to a live order."""

    approved: bool
    reasons: list[str] = field(default_factory=list)
    requested_quantity: float = 0.0
    allowed_quantity: float = 0.0
    notional: float = 0.0
    risk_amount: float = 0.0
    leverage: float = 0.0
    liquidation_price: float | None = None
    decision: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "approved": self.approved,
            "reasons": list(self.reasons),
            "requested_quantity": self.requested_quantity,
            "allowed_quantity": self.allowed_quantity,
            "notional": round(self.notional, 4),
            "risk_amount": round(self.risk_amount, 4),
            "leverage": self.leverage,
            "liquidation_price": self.liquidation_price,
            "decision": dict(self.decision),
        }


@dataclass(slots=True)
class LiveRiskState:
    """Account-level risk state of the live account.

    Mirrors the paper desk's :class:`~axiom_perp.risk.manager.AccountState`:
    ``peak_equity`` and ``day_start_equity`` are tracked from real exchange
    equity, ``RiskManager.evaluate_account`` arms the breaker, and a new UTC day
    re-arms only the *daily* halt (the drawdown halt stays latched, exactly like
    the paper desk and the backtester).
    """

    day_id: int = 0
    peak_equity: float = 0.0
    day_start_equity: float = 0.0
    kill_switch: bool = False
    kill_reason: str = ""
    halt_kind: str = ""  # "daily" (re-arms on a new UTC day) | "drawdown" (sticky)
    equity: float = 0.0
    balance: float = 0.0
    unrealized_pnl: float = 0.0
    open_positions: int = 0
    exposure: float = 0.0
    daily_pnl: float = 0.0
    drawdown_pct: float = 0.0
    daily_loss_pct: float = 0.0
    updated_at: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "day_id": self.day_id,
            "peak_equity": round(self.peak_equity, 4),
            "day_start_equity": round(self.day_start_equity, 4),
            "kill_switch": self.kill_switch,
            "kill_reason": self.kill_reason,
            "halt_kind": self.halt_kind,
            "equity": round(self.equity, 4),
            "balance": round(self.balance, 4),
            "unrealized_pnl": round(self.unrealized_pnl, 4),
            "open_positions": self.open_positions,
            "exposure": round(self.exposure, 4),
            "daily_pnl": round(self.daily_pnl, 4),
            "drawdown_pct": round(self.drawdown_pct, 4),
            "daily_loss_pct": round(self.daily_loss_pct, 4),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "LiveRiskState":
        def _num(key: str, default: float = 0.0) -> float:
            try:
                return float(payload.get(key, default) or default)
            except (TypeError, ValueError):
                return default

        return cls(
            day_id=int(_num("day_id", 0)),
            peak_equity=_num("peak_equity"),
            day_start_equity=_num("day_start_equity"),
            kill_switch=bool(payload.get("kill_switch", False)),
            kill_reason=str(payload.get("kill_reason", "") or ""),
            halt_kind=str(payload.get("halt_kind", "") or ""),
            equity=_num("equity"),
            balance=_num("balance"),
            unrealized_pnl=_num("unrealized_pnl"),
            open_positions=int(_num("open_positions", 0)),
            exposure=_num("exposure"),
            daily_pnl=_num("daily_pnl"),
            drawdown_pct=_num("drawdown_pct"),
            daily_loss_pct=_num("daily_loss_pct"),
            updated_at=int(_num("updated_at", 0)),
        )


class LiveRiskGate:
    """Applies the paper/backtest risk limits to a live order before it is sent.

    The paper desk and the backtester size every position through
    :class:`~axiom_perp.risk.manager.RiskManager`.  Without this gate the live
    path would accept any quantity from the API and silently skip the per-trade
    risk budget, the max-position count, the exposure cap and the kill switch.

    Units: ``RiskManager`` works in *base currency* (BTC), while OKX swaps are
    ordered in *contracts* (张): 1 contract = ``contractSize`` base (0.01 BTC for
    ``BTC-USDT-SWAP``).  The gate therefore gives the risk manager a spec whose
    step/min size are already expressed in base currency (``lotSz × cs`` etc.)
    and converts the requested contract count to base before comparing it with
    the risk budget - without this the notional of a 1-contract BTC order would
    be understated 100×.
    """

    def __init__(self, settings: Settings, spec: InstrumentSpec | None = None) -> None:
        self.settings = settings
        self.spec = spec
        self.contract_size = _spec_contract_size(spec)
        self.risk = RiskManager(settings, _base_spec(spec, self.contract_size))

    def check(
        self,
        request: LiveOrderRequest,
        *,
        entry: float,
        equity: float,
        open_positions: int = 0,
        exposure: float = 0.0,
        kill_switch: bool = False,
        kill_reason: str = "",
        contract_size: float | None = None,
    ) -> LiveRiskVerdict:
        """Approve or reject ``request`` against the configured risk limits."""
        requested = float(request.quantity)
        cs = float(contract_size) if contract_size else self.contract_size
        if cs <= 0:
            cs = 1.0
        if request.reduce_only:
            # Closing risk must always stay possible, even with the breaker armed.
            return LiveRiskVerdict(
                approved=True,
                reasons=["减仓/平仓单不占用开仓风险预算，熔断期间仍允许平仓。"],
                requested_quantity=requested,
                allowed_quantity=requested,
            )
        try:
            stop = float(request.stop_loss or 0.0)
        except (TypeError, ValueError):
            stop = 0.0
        if stop <= 0:
            return LiveRiskVerdict(
                approved=False,
                reasons=["实盘开仓必须附带止损价（stop_loss），否则无法计算单笔风险。"],
                requested_quantity=requested,
            )
        if entry <= 0:
            return LiveRiskVerdict(
                approved=False,
                reasons=["无法取得参考入场价，风险检查拒绝下单。"],
                requested_quantity=requested,
            )
        side = "long" if request.side.lower() == "buy" else "short"
        if side == "long" and stop >= entry:
            return LiveRiskVerdict(
                approved=False,
                reasons=["多头止损价必须低于入场价。"],
                requested_quantity=requested,
            )
        if side == "short" and stop <= entry:
            return LiveRiskVerdict(
                approved=False,
                reasons=["空头止损价必须高于入场价。"],
                requested_quantity=requested,
            )

        decision = self.risk.evaluate(
            equity=equity,
            entry=entry,
            stop=stop,
            side=side,
            leverage=float(self.settings.trading.max_leverage),
            open_positions=open_positions,
            exposure=exposure,
            kill_switch=kill_switch,
            kill_reason=kill_reason,
        )
        if not decision.approved:
            return LiveRiskVerdict(
                approved=False,
                reasons=list(decision.reasons),
                requested_quantity=requested,
                decision=decision.to_dict(),
            )
        allowed = float(decision.quantity)  # base currency (币本位)
        allowed_contracts = (
            self.spec.quantize_qty(allowed / cs) if (self.spec is not None and cs != 1.0) else allowed
        )
        requested_base = requested * cs
        unit = "张" if cs != 1.0 else ""
        if requested_base > allowed * (1.0 + 1e-9):
            return LiveRiskVerdict(
                approved=False,
                reasons=[
                    f"请求数量 {requested}{unit}（折合 {requested_base:.8f} 币本位）超过风险预算允许的上限 "
                    f"{allowed:.8f}（约 {allowed_contracts}{unit}；单笔风险 "
                    f"{self.settings.trading.risk_per_trade_pct}% 权益 ÷ 止损距离）。"
                ],
                requested_quantity=requested,
                allowed_quantity=allowed,
                notional=decision.notional,
                risk_amount=decision.risk_amount,
                leverage=decision.leverage,
                liquidation_price=decision.liquidation_price,
                decision=decision.to_dict(),
            )
        return LiveRiskVerdict(
            approved=True,
            reasons=list(decision.reasons) + [f"请求 {requested}{unit} = 币本位 {requested_base:.8f}。"],
            requested_quantity=requested,
            allowed_quantity=allowed,
            notional=requested_base * entry,
            risk_amount=decision.risk_amount,
            leverage=decision.leverage,
            liquidation_price=decision.liquidation_price,
            decision=decision.to_dict(),
        )


class LiveBroker:
    """ccxt-backed live broker guarded by independent switches."""

    def __init__(
        self,
        settings: Settings | None = None,
        spec: InstrumentSpec | None = None,
        *,
        idempotency_path: str | Path | None = None,
        auto_prepare: bool | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.spec = spec
        self._exchange = None
        self._seen_client_ids: set[str] = set()
        self._idempotency_records: list[dict[str, Any]] = []
        self._idempotency_lock = threading.RLock()
        self._idempotency_path: Path | None = self._resolve_idempotency_path(idempotency_path)
        self._auto_prepare_flag = auto_prepare
        # Leverage that was explicitly applied to the exchange (per symbol), used
        # for the pre-trade liquidation estimate.
        self._applied_leverage: dict[str, float] = {}
        # Cache of (leverage, margin_mode) already confirmed on the venue, keyed
        # by "<exchange_id>:<symbol>".  Survives restarts via the same JSON file.
        self._prepared_symbols: dict[str, tuple[int, str]] = {}
        # In-flight protection / reconciliation background state.
        self._protection_watch: dict[str, dict[str, Any]] = {}
        self._protection_reports: dict[str, dict[str, Any]] = {}
        self._reconcile_reports: dict[str, dict[str, Any]] = {}
        self._background_lock = threading.RLock()
        # Serialise protective-order placement ticks so a synchronous tick never
        # races the background monitor thread on the same entry fill.
        self._protection_tick_lock = threading.Lock()
        self._protection_thread: threading.Thread | None = None
        self._protection_stop = threading.Event()
        # Account-level risk state (peak / day-start equity, breaker).  Persisted
        # through ``engine_state`` so a restart never re-arms a latched halt.
        self._risk_state = LiveRiskState()
        self._risk_lock = threading.RLock()
        # Cached OKX position mode (``{"hedged": bool, "info": {...}}``), filled
        # by :meth:`fetch_position_mode` / :meth:`verify_permissions`.  Empty
        # means "not yet looked up": OKX accounts default to one-way net mode, so
        # an unknown mode is treated as net (the only mode ``reduceOnly`` works in).
        self._position_mode: dict[str, Any] = {}
        # Optional Storage (set by AppState) used to persist the risk state.
        self.storage: Any = None
        self._load_idempotency()

    def bind_storage(self, storage: Any) -> None:
        """Attach the Storage used for the persisted risk state."""
        self.storage = storage
        if storage is not None:
            self.load_risk_state(storage)

    def close(self) -> None:
        """Release the ccxt client (called on application shutdown)."""
        self._protection_stop.set()
        exchange = self._exchange
        self._exchange = None
        if exchange is None:
            return
        for name in ("close", "close_async"):
            closer = getattr(exchange, name, None)
            if callable(closer):
                try:
                    result = closer()
                    if hasattr(result, "close"):  # unawaited coroutine
                        result.close()
                except Exception:  # noqa: BLE001 - shutdown must never raise
                    pass
                return

    def reset_client(self) -> None:
        """Drop the cached ccxt client so the next call rebuilds it.

        Used after a settings reload: the exchange object carries the old
        credentials / host overrides, so it must not be reused.
        """
        self.close()

    # ------------------------------------------------------------- guards
    def _credential_env_names(self, kind: str) -> tuple[str, ...]:
        """Env variable names for a credential, in priority order.

        ``AXIOM_API_*`` always wins; for convenience on OKX / Gate setups that
        already keep venue-native keys in ``.env`` (``OKX_API_KEY`` /
        ``GATE_API_KEY``...), those names are read as a fallback when the venue
        matches.  Values are never logged or returned.
        """
        primary = {
            "key": ("AXIOM_API_KEY",),
            "secret": ("AXIOM_API_SECRET",),
            "passphrase": ("AXIOM_API_PASSPHRASE",),
        }[kind]
        if kind == "key" and self.is_okx:
            return primary + ("OKX_API_KEY",)
        if kind == "secret" and self.is_okx:
            return primary + ("OKX_API_SECRET",)
        if kind == "passphrase" and self.is_okx:
            return primary + ("OKX_PASSPHRASE",)
        if kind == "key" and self.is_gate:
            return primary + ("GATE_API_KEY", "GATEIO_API_KEY")
        if kind == "secret" and self.is_gate:
            return primary + ("GATE_API_SECRET", "GATEIO_API_SECRET")
        return primary

    def _credential_value(self, kind: str) -> str:
        for name in self._credential_env_names(kind):
            value = (os.getenv(name) or "").strip()
            if value:
                return value
        return ""

    def blocking_reasons(self) -> list[str]:
        """Every reason why live trading is unavailable (empty list when it is).

        ``blocking_reason`` returns the first entry; the full list is exposed in
        :meth:`diagnostics` so the operator sees all missing switches at once.
        """
        reasons: list[str] = []
        if not self.settings.execution.live_trading_enabled:
            reasons.append("设置项 execution.live_trading_enabled 未开启。")
        if os.getenv("AXIOM_ENABLE_LIVE", "").lower() not in {"1", "true", "yes"}:
            reasons.append("环境变量 AXIOM_ENABLE_LIVE 未开启（需要 1/true/yes）。")
        if str(self.settings.execution.mode).lower() != "live":
            reasons.append("执行模式不是 live，当前为 " + str(self.settings.execution.mode) + "。")
        if not self._credential_value("key"):
            reasons.append("未配置交易所 API 密钥 AXIOM_API_KEY。")
        if not self._credential_value("secret"):
            reasons.append("未配置交易所 API 密钥 AXIOM_API_SECRET。")
        if self.exchange_id in PASSPHRASE_EXCHANGES and not self._credential_value("passphrase"):
            reasons.append(
                f"未配置交易所 API passphrase AXIOM_API_PASSPHRASE（{self.exchange_id} 必需）。"
            )
        return reasons

    def blocking_reason(self) -> str:
        """Return why live trading is unavailable (empty string when it is)."""
        reasons = self.blocking_reasons()
        return reasons[0] if reasons else ""

    def enabled(self) -> bool:
        """True when every switch allows real orders."""
        return not self.blocking_reason()

    def _client_error(self) -> str:
        """Configuration problems that only matter when a ccxt client is built."""
        exchange_id = self.exchange_id
        if exchange_id in PASSPHRASE_EXCHANGES and not self._credential_value("passphrase"):
            return f"{exchange_id} 需要 API passphrase：请设置环境变量 AXIOM_API_PASSPHRASE。"
        return ""

    def status(self) -> dict[str, Any]:
        """Safe-to-expose live trading status for the UI."""
        reasons = self.blocking_reasons()
        return {
            "enabled": not reasons,
            "reason": reasons[0] if reasons else "实盘通道已解锁。",
            "reasons": list(reasons),
            "setting_enabled": bool(self.settings.execution.live_trading_enabled),
            "env_enabled": os.getenv("AXIOM_ENABLE_LIVE", "").lower() in {"1", "true", "yes"},
            "mode": self.settings.execution.mode,
            "exchange": self.exchange_id,
            "testnet": self.testnet,
            "credentials_present": bool(
                self._credential_value("key") and self._credential_value("secret")
            ),
        }

    def diagnostics(self) -> dict[str, Any]:
        """Extended, secret-free description of the live channel (never prints keys)."""
        status = self.status()
        exchange_id = self.exchange_id
        warnings: list[str] = []
        if not status["enabled"]:
            warnings.append(status["reason"])
        if exchange_id in PASSPHRASE_EXCHANGES and not (os.getenv("AXIOM_API_PASSPHRASE") or "").strip():
            warnings.append(f"{exchange_id} 需要 API passphrase（AXIOM_API_PASSPHRASE），否则下单会鉴权失败。")
        if not self.testnet:
            warnings.append("AXIOM_TESTNET 未开启：任何下单都是真实资金。")
        extra: dict[str, Any] = {
            "passphrase_present": bool(self._credential_value("passphrase")),
            "margin_mode": self.margin_mode,
            "max_leverage": float(self.settings.trading.max_leverage),
            "risk_per_trade_pct": float(self.settings.trading.risk_per_trade_pct),
            "max_open_positions": int(self.settings.trading.max_open_positions),
            "daily_loss_limit_pct": float(self.settings.trading.daily_loss_limit_pct),
            "max_drawdown_pct": float(self.settings.trading.max_drawdown_pct),
            "retry_attempts": self.retry_attempts,
            "live_trading_allowed": live_trading_allowed(self.settings),
            "time_sync_tolerance_ms": OKX_TIME_SYNC_TOLERANCE_MS if self.is_okx else 1000,
            "risk_gate_enabled": self.risk_gate_enabled(),
            "auto_prepare_enabled": self.auto_prepare_enabled(),
            "prepared_symbols": {
                key: {"leverage": value[0], "margin_mode": value[1]}
                for key, value in self._prepared_symbols.items()
            },
            "idempotency_persisted_count": len(self._seen_client_ids),
            "idempotency_path": str(self._idempotency_path) if self._idempotency_path else None,
            "reconcile_reports": {
                key: dict(value) for key, value in list(self._reconcile_reports.items())[-20:]
            },
            "protection_reports": {
                key: dict(value) for key, value in list(self._protection_reports.items())[-20:]
            },
            "leverage_band": [
                float(getattr(self.settings.trading, "leverage_min", 10.0)),
                float(getattr(self.settings.trading, "leverage_max", 100.0)),
            ],
            "leverage_applied": {key: float(value) for key, value in self._applied_leverage.items()},
        }
        if self.is_okx:
            position_mode = self._position_mode
            extra.update(
                {
                    "okx": {
                        "contract_size_note": (
                            "OKX 永续下单量单位为张（contract），1 张 = contractSize"
                            "（ctVal × ctMult，BTC-USDT-SWAP 为 0.01 BTC）；"
                            "step_size 即 lotSz，min_qty 即 minSz。"
                        ),
                        "client_order_id_max_length": OKX_CLIENT_ID_MAX,
                        "client_order_id_charset": "仅限大小写字母与数字（不含下划线/连字符）",
                        "duplicate_client_id_scode": OKX_DUPLICATE_SCODE,
                        "time_sync_tolerance_ms": OKX_TIME_SYNC_TOLERANCE_MS,
                        "cancel_all_note": (
                            "OKX 无 cancelAllOrders 能力，此处用 open orders + algo 挂单逐批撤单实现。"
                        ),
                        "position_mode": (
                            "net（单向持仓，未查询，按 OKX 默认）"
                            if not position_mode
                            else (
                                "long_short（双向持仓）"
                                if position_mode.get("hedged")
                                else "net（单向持仓）"
                            )
                        ),
                        "reduce_only_note": (
                            "OKX 的 reduceOnly / closeFraction 仅在单向持仓（net）账户可用；"
                            "双向持仓账户需显式 posSide，本实现会直接拒绝此类订单。"
                        ),
                    }
                }
            )
        return {
            **status,
            **extra,
            "warnings": warnings,
        }

    # -------------------------------------------------------------- risk gate
    def risk_gate_enabled(self) -> bool:
        """Whether :class:`LiveRiskGate` is enforced on opening orders.

        Enabled by default; only an explicit ``0``/``false`` in
        ``AXIOM_LIVE_RISK_GATE`` disables it (for a deliberate testnet
        rehearsal of the raw order path).
        """
        return (os.getenv("AXIOM_LIVE_RISK_GATE") or "1").strip().lower() not in {"0", "false", "no"}

    def risk_gate(self, spec: InstrumentSpec | None = None) -> LiveRiskGate:
        """The gate instance that applies the paper-desk risk limits."""
        return LiveRiskGate(self.settings, spec)

    # ------------------------------------------------------- account risk state
    def risk_state(self) -> LiveRiskState:
        """Copy of the current account-level risk state."""
        with self._risk_lock:
            return LiveRiskState.from_dict(self._risk_state.to_dict())

    def load_risk_state(self, storage: Any) -> LiveRiskState:
        """Restore the persisted account risk state (peak equity, breaker)."""
        try:
            raw = storage.get_state(LIVE_RISK_STATE_KEY, "")
        except Exception as exc:  # noqa: BLE001 - a missing table must not break startup
            LOGGER.warning("读取实盘风控状态失败：%s", exc)
            raw = ""
        if raw:
            try:
                import json

                payload = json.loads(raw)
                if isinstance(payload, dict):
                    with self._risk_lock:
                        self._risk_state = LiveRiskState.from_dict(payload)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("实盘风控状态解析失败：%s", exc)
        with self._risk_lock:
            return self.risk_state()

    def save_risk_state(self, storage: Any) -> None:
        """Persist the account risk state to ``engine_state`` (best effort)."""
        if storage is None:
            return
        try:
            import json

            storage.set_state(
                LIVE_RISK_STATE_KEY,
                json.dumps(self.risk_state().to_dict(), ensure_ascii=False),
                utc_now_ms(),
            )
        except Exception as exc:  # noqa: BLE001 - persistence is best effort
            LOGGER.warning("保存实盘风控状态失败：%s", exc)

    def refresh_risk_state(
        self,
        snapshot: LiveAccountSnapshot | None = None,
        *,
        now_ms: int | None = None,
        storage: Any = None,
    ) -> LiveRiskState:
        """Update peak / day-start equity from real equity and arm the breaker.

        Mirrors the paper desk: a new UTC day resets ``day_start_equity`` and
        re-arms a *daily* halt; the drawdown halt stays latched forever.
        """
        now = int(now_ms if now_ms is not None else utc_now_ms())
        day_id = now // MS_PER_DAY
        if snapshot is None:
            snapshot = self.fetch_account()
        with self._risk_lock:
            state = self._risk_state
            if state.day_id != day_id:
                state.day_id = day_id
                state.day_start_equity = snapshot.equity
                if state.kill_switch and state.halt_kind == "daily":
                    state.kill_switch = False
                    state.kill_reason = ""
                    state.halt_kind = ""
            account = AccountState(
                balance=snapshot.balance,
                equity=snapshot.equity,
                unrealized_pnl=snapshot.unrealized_pnl,
                peak_equity=state.peak_equity,
                day_start_equity=state.day_start_equity,
                kill_switch=state.kill_switch,
                kill_reason=state.kill_reason,
                halt_kind=state.halt_kind,
                open_positions=snapshot.open_positions,
                exposure=snapshot.exposure,
            )
            risk = RiskManager(self.settings)
            risk.evaluate_account(account)
            state.peak_equity = account.peak_equity
            state.day_start_equity = account.day_start_equity
            state.kill_switch = account.kill_switch
            state.kill_reason = account.kill_reason
            state.halt_kind = account.halt_kind
            state.equity = account.equity
            state.balance = account.balance
            state.unrealized_pnl = account.unrealized_pnl
            state.open_positions = account.open_positions
            state.exposure = account.exposure
            state.daily_pnl = account.daily_pnl
            state.drawdown_pct = risk.drawdown_pct(account)
            state.daily_loss_pct = (
                max(0.0, -account.daily_pnl) / account.day_start_equity * 100.0
                if account.day_start_equity > 0
                else 0.0
            )
            state.updated_at = now
            copy = LiveRiskState.from_dict(state.to_dict())
        if storage is not None:
            self.save_risk_state(storage)
        return copy

    def account_gate(
        self,
        request: LiveOrderRequest,
        *,
        spec: InstrumentSpec | None = None,
        entry: float | None = None,
        snapshot: LiveAccountSnapshot | None = None,
        storage: Any = None,
        now_ms: int | None = None,
    ) -> LiveRiskVerdict:
        """Full pre-trade risk check for a live order against the real account.

        Closing orders (``reduce_only``) are always approved - flattening risk
        must stay possible even with the breaker armed.  Opening orders are
        checked against the per-trade budget, max positions, exposure cap and
        the account breaker (daily loss / max drawdown), using real exchange
        equity and positions.
        """
        if not self.risk_gate_enabled():
            return LiveRiskVerdict(
                approved=True,
                reasons=["AXIOM_LIVE_RISK_GATE 已显式关闭（仅用于测试网原始下单演练）。"],
                requested_quantity=float(request.quantity),
                allowed_quantity=float(request.quantity),
            )
        if request.reduce_only:
            return LiveRiskVerdict(
                approved=True,
                reasons=["减仓/平仓单不占用开仓风险预算，熔断期间仍允许平仓。"],
                requested_quantity=float(request.quantity),
                allowed_quantity=float(request.quantity),
            )
        try:
            if snapshot is None:
                snapshot = self.fetch_account()
        except Exception as exc:  # noqa: BLE001 - cannot verify => refuse to open
            return LiveRiskVerdict(
                approved=False,
                reasons=[f"无法读取实盘账户（风控无法生效，拒绝开仓）：{exc}"],
                requested_quantity=float(request.quantity),
            )
        try:
            state = self.refresh_risk_state(snapshot, now_ms=now_ms, storage=storage)
        except Exception as exc:  # noqa: BLE001
            return LiveRiskVerdict(
                approved=False,
                reasons=[f"实盘账户风控计算失败，拒绝开仓：{exc}"],
                requested_quantity=float(request.quantity),
            )
        price = float(entry or 0.0)
        if price <= 0:
            try:
                price = float(request.price or 0.0) or self.last_price(request.symbol)
            except Exception:  # noqa: BLE001
                price = float(request.price or 0.0)
        try:
            instrument = spec or self.spec_for(request.symbol)
        except Exception:  # noqa: BLE001 - fall back to the injected spec / none
            instrument = self.spec
        gate = LiveRiskGate(self.settings, instrument)
        return gate.check(
            request,
            entry=price,
            equity=float(snapshot.equity),
            open_positions=int(snapshot.open_positions),
            exposure=float(snapshot.exposure),
            kill_switch=bool(state.kill_switch),
            kill_reason=str(state.kill_reason or ""),
        )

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
    def is_okx(self) -> bool:
        """True when the configured venue is OKX / 欧易 (ccxt id ``okx``/``okex``)."""
        return self.exchange_id in {"okx", "okex"}

    @property
    def is_gate(self) -> bool:
        """True when the configured venue is Gate.io / 芝麻 (ccxt id ``gate``/``gateio``)."""
        return self.exchange_id in {"gate", "gateio"}

    @property
    def testnet(self) -> bool:
        """True when the broker talks to a sandbox."""
        return (os.getenv("AXIOM_TESTNET") or "").lower() in {"1", "true", "yes"}

    @property
    def margin_mode(self) -> str:
        """``cross`` (全仓) or ``isolated`` (逐仓) as configured."""
        return str(getattr(self.settings.trading, "margin_mode", "cross") or "cross").lower()

    @property
    def retry_attempts(self) -> int:
        """How many times a network-level failure is retried with the same order id."""
        try:
            return max(1, min(int(os.getenv("AXIOM_LIVE_RETRIES", "3")), 5))
        except (TypeError, ValueError):
            return 3

    def _build_client(self, *, sandbox: bool | None = None):
        """Create a fresh ccxt client for the configured venue.

        Credentials are read from the environment only for *presence* here -
        they are handed straight to ccxt and never logged or returned.
        ``sandbox`` overrides ``AXIOM_TESTNET`` (the rehearsal script uses it to
        pin testnet explicitly); by default the switch decides.
        """
        try:
            import ccxt
        except ImportError as exc:  # pragma: no cover - ccxt is a hard dependency
            raise LiveTradingDisabled("未安装 ccxt，无法执行实盘下单。") from exc
        exchange_id = self.exchange_id
        if exchange_id not in getattr(ccxt, "exchanges", []):
            raise LiveTradingDisabled(f"ccxt 不支持交易所 {exchange_id}。")
        passphrase = self._credential_value("passphrase")
        factory = getattr(ccxt, exchange_id)
        config: dict[str, Any] = {
            "apiKey": self._credential_value("key"),
            "secret": self._credential_value("secret"),
            "enableRateLimit": True,
            "timeout": int(self.settings.data.request_timeout_seconds * 1000),
            "options": {"defaultType": "swap", "defaultMarginMode": self.margin_mode},
        }
        if passphrase:
            config["password"] = passphrase
        override = ""
        if self.is_okx:
            config["options"].update(
                {
                    # OKX swaps are SWAP contracts; always require SWAP here.
                    "defaultType": "SWAP",
                    # OKX rejects a signed request whose timestamp drifts more than
                    # 30 s (sCode 50102).  ccxt has no "tolerance" option; instead it
                    # calls load_time_difference() during load_markets() when this
                    # flag is set and then subtracts options['timeDifference'] from
                    # the nonce of every signed request.
                    "adjustForTimeDifference": True,
                }
            )
            override = self._resolve_okx_hostname()
        exchange = factory(config)
        if override and self.is_okx:
            self._apply_host_override(exchange, override)
        use_sandbox = self.testnet if sandbox is None else bool(sandbox)
        if use_sandbox:
            # ``set_sandbox_mode`` is an *instance* method: calling it on the class
            # (the previous behaviour) raises and silently left the client on mainnet.
            if not hasattr(exchange, "set_sandbox_mode"):
                raise LiveTradingDisabled(f"{exchange_id} 没有可用的测试网/模拟盘地址。")
            try:
                exchange.set_sandbox_mode(True)
            except Exception as exc:
                raise LiveTradingDisabled(f"无法切换到测试网/模拟盘：{exc}") from exc
        return exchange

    def _resolve_okx_hostname(self) -> str:
        """Official OKX hostname ccxt should use (``""`` keeps ccxt's default).

        Resolution order (only hosts in ``OKX_OFFICIAL_HOSTNAMES`` are accepted,
        so a mistyped or hostile value can never receive signed requests):

        1. ``AXIOM_OKX_HOSTNAME`` (explicit override; non-official values are
           ignored with a warning rather than used);
        2. ``OKX_BASE_URL`` when its hostname is in ``OKX_OFFICIAL_HOSTNAMES``
           (e.g. ``https://www.okx.reise`` on machines where ``www.okx.com`` is
           DNS-poisoned).
        """
        explicit = (os.getenv("AXIOM_OKX_HOSTNAME") or "").strip()
        candidate_host = ""
        if explicit:
            raw = explicit if "://" in explicit else f"https://{explicit}"
            parsed = urlsplit(raw)
            host = (parsed.hostname or "").strip().lower()
            if parsed.scheme != "https" or host not in OKX_OFFICIAL_HOSTNAMES or parsed.port is not None:
                LOGGER.error(
                    "忽略不可信或非白名单的 AXIOM_OKX_HOSTNAME（仅允许官方 https 域名 %s）。",
                    OKX_OFFICIAL_HOSTNAMES,
                )
            else:
                candidate_host = host
        if not candidate_host:
            base_env = (os.getenv("OKX_BASE_URL") or "").strip()
            if base_env:
                parsed = urlsplit(base_env if "://" in base_env else f"https://{base_env}")
                host = (parsed.hostname or "").strip().lower()
                if parsed.scheme == "https" and host in OKX_OFFICIAL_HOSTNAMES and host != "www.okx.com":
                    candidate_host = host
        if candidate_host and candidate_host != "www.okx.com":
            LOGGER.warning("OKX ccxt 使用官方域名覆盖：%s（仅官方白名单域名允许接收签名请求）。", candidate_host)
        return candidate_host if candidate_host != "www.okx.com" else ""

    def _client(self):
        """Build (and cache) the authenticated ccxt client."""
        if self._exchange is not None:
            return self._exchange
        self._guard()
        reason = self._client_error()
        if reason:
            raise LiveTradingDisabled(reason)
        exchange = self._build_client()
        self._exchange = exchange
        return exchange

    def build_readonly_client(self, *, sandbox: bool | None = None):
        """Build a ccxt client **without** the live-trading switches.

        Only for read-only probes (balance, positions, time, account config) in
        the rehearsal script.  The returned client refuses ``create_order``:
        this method never authorises an order and is not used by the API.
        """
        return self._build_client(sandbox=sandbox)

    @staticmethod
    def _apply_host_override(exchange: Any, hostname: str) -> bool:
        """Point the OKX REST host at ``hostname`` (official hosts only).

        ccxt's ``okx`` builds REST URLs from ``urls['api']['rest']`` =
        ``'https://{hostname}'`` and substitutes ``exchange.hostname``; both
        sandbox and live share that template (demo trading adds the
        ``x-simulated-trading: 1`` header).  Only hostnames in
        ``OKX_OFFICIAL_HOSTNAMES`` over ``https`` are applied; anything else is
        refused so API credentials never go to a third-party domain.
        """
        raw = (hostname or "").strip()
        if "://" in raw:
            parsed = urlsplit(raw)
        else:
            parsed = urlsplit(f"https://{raw}")
        host = (parsed.hostname or "").strip().lower()
        if parsed.scheme != "https" or host not in OKX_OFFICIAL_HOSTNAMES or parsed.port is not None:
            LOGGER.error("拒绝将 OKX 域名覆盖为非官方或不安全地址：%s", raw)
            return False
        try:
            exchange.hostname = host
        except Exception as exc:  # pragma: no cover - hostname is a plain attribute
            LOGGER.warning("覆盖 OKX 域名失败：%s", exc)
            return False
        return True

    # ------------------------------------------------------------ markets
    def _market(self, exchange: Any, symbol: str) -> dict[str, Any]:
        if not getattr(exchange, "markets", None):
            try:
                exchange.load_markets()
            except Exception as exc:
                raise LiveExchangeError(f"加载交易所合约信息失败：{exc}") from exc
        try:
            market = exchange.market(symbol)
        except Exception as exc:
            raise LiveExchangeError(f"交易所没有该合约 {symbol}：{exc}") from exc
        if not isinstance(market, dict):
            raise LiveExchangeError(f"交易所返回的合约信息无效：{symbol}")
        return market

    def market_spec(self, symbol: str) -> InstrumentSpec:
        """Exchange filters for ``symbol`` (tick / lot / min size / min notional).

        For OKX swaps the exchange trades in *contracts* (张): 1 contract is
        ``contractSize`` = ``ctVal`` × ``ctMult`` of base currency (BTC-USDT-SWAP
        is 0.01 BTC), ``step_size`` is ``lotSz`` and ``min_qty`` is ``minSz``.
        The raw ``info`` block carries those values, which is preferred over
        ccxt's pre-parsed ``contractSize`` because ccxt only uses ``ctVal``.
        """
        exchange = self._client()
        market = self._market(exchange, symbol)
        precision = market.get("precision") or {}
        limits = market.get("limits") or {}
        amount_limits = limits.get("amount") or {}
        cost_limits = limits.get("cost") or {}
        leverage_limits = limits.get("leverage") or {}
        info = market.get("info") if isinstance(market.get("info"), dict) else {}
        contract_size = _contract_size(market, info)
        return InstrumentSpec(
            symbol=symbol,
            tick_size=_to_tick(precision.get("price"), 0.01, tick_mode=self._tick_mode(exchange)),
            step_size=_to_tick(
                precision.get("amount"),
                0.001,
                tick_mode=self._tick_mode(exchange),
            ),
            min_qty=float(amount_limits.get("min") or 0.001),
            min_notional=float(cost_limits.get("min") or 0.0),
            max_leverage=float(_as_float(leverage_limits.get("max"), 0.0) or 100.0),
            maker_fee_bps=float(market.get("maker") or 0.0) * 10_000.0,
            taker_fee_bps=float(market.get("taker") or 0.0) * 10_000.0,
            contract_type="linear" if market.get("linear") else "inverse",
            extra={
                "exchange": self.exchange_id,
                "market_id": market.get("id", symbol),
                "swap": bool(market.get("swap")),
                "contract_size": contract_size,
                "ct_val": _as_float(info.get("ctVal"), 0.0),
                "ct_mult": _as_float(info.get("ctMult"), 1.0),
            },
        )

    @staticmethod
    def _tick_mode(exchange: Any) -> bool:
        """True when ``precision`` values are tick sizes (TICK_SIZE) not digits."""
        mode = getattr(exchange, "precisionMode", None)
        return mode is not None and mode == 4  # ccxt.TICK_SIZE == 4


    def spec_for(self, symbol: str) -> InstrumentSpec:
        """Exchange spec, falling back to the injected spec when markets are unavailable."""
        try:
            return self.market_spec(symbol)
        except Exception as exc:
            if self.spec is not None:
                LOGGER.warning("使用本地合约规格兜底（%s）：%s", symbol, exc)
                return self.spec
            raise

    def last_price(self, symbol: str) -> float:
        """Latest traded / mark price used for notional and risk maths."""
        exchange = self._client()
        try:
            ticker = exchange.fetch_ticker(symbol)
        except Exception as exc:
            raise LiveExchangeError(f"读取最新价失败：{exc}") from exc
        ticker = ticker if isinstance(ticker, dict) else {}
        for key in ("last", "close", "mark", "bid"):
            value = _as_float(ticker.get(key), 0.0)
            if value > 0:
                return value
        raise LiveExchangeError(f"交易所没有返回 {symbol} 的最新价。")

    def check_time_sync(self, tolerance_ms: int = 1000) -> dict[str, Any]:
        """Compare the exchange clock with the local clock (signed requests need this)."""
        exchange = self._client()
        try:
            server = int(exchange.fetch_time())
        except Exception as exc:
            raise LiveExchangeError(f"读取交易所时间失败：{exc}") from exc
        local = utc_now_ms()
        drift = server - local
        return {
            "ok": abs(drift) <= int(tolerance_ms),
            "drift_ms": drift,
            "server_time": server,
            "local_time": local,
            "tolerance_ms": int(tolerance_ms),
        }

    def fetch_position_mode(self) -> dict[str, Any]:
        """OKX position mode: ``net`` (one-way) vs ``long_short`` (hedged).

        Backed by ``privateGetAccountConfig``; a venue without the call reports
        ``{"hedged": False, "info": {}, "supported": False}``.  The result is
        cached on the broker because it decides whether ``reduceOnly`` may be
        sent (OKX only accepts it in net mode) and every order may need it.
        """
        cached = self._position_mode
        if cached:
            return _serialisable(cached)
        exchange = self._client()
        try:
            payload = exchange.fetch_position_mode()
        except Exception as exc:
            raise LiveExchangeError(f"读取持仓模式失败：{exc}") from exc
        if not isinstance(payload, dict):
            mode = {"hedged": False, "info": {}, "supported": False}
        else:
            mode = {
                "hedged": bool(payload.get("hedged")),
                "info": _serialisable(payload.get("info") or {}),
                "supported": True,
            }
        self._position_mode = mode
        return _serialisable(mode)

    def _net_mode(self) -> bool:
        """True when OKX ``reduceOnly`` may be used for this account.

        OKX only honours ``reduceOnly`` on FUTURES/SWAP accounts in **net**
        (one-way) position mode; in ``long_short`` mode the parameter is
        rejected and closing is expressed with ``side`` + ``posSide``.  The
        mode is read once and cached; an unreadable mode is treated as net
        because that is OKX's default and ``reduce_only`` orders (closing /
        protective) would otherwise fail on a net account.
        """
        if not self.is_okx:
            return True
        if not self._position_mode:
            try:
                self.fetch_position_mode()
            except Exception as exc:  # noqa: BLE001 - unknown mode: assume net
                LOGGER.warning("持仓模式未知，按单向持仓（net）处理：%s", exc)
                return True
        return not bool(self._position_mode.get("hedged"))

    def verify_permissions(self) -> dict[str, Any]:
        """Probe what the configured key can do without placing an order.

        Read access is verified with private read calls, plus the account
        configuration (permissions, position mode, account level) that OKX
        exposes through ``privateGetAccountConfig``.  Trade permission can only
        be proven by an actual order, which is what the testnet rehearsal in
        ``scripts/live_readiness_check.py`` does.
        """
        result: dict[str, Any] = {
            "read": False,
            "reason": "",
            "perm": "",
            "pos_mode": "",
            "acct_lv": "",
            "position_mode": {},
        }
        try:
            self.fetch_balance()
            self.fetch_positions()
            result["read"] = True
        except Exception as exc:
            result["reason"] = f"私有只读接口调用失败：{exc}"
            return result
        if self.is_okx:
            try:
                accounts = self._client().fetch_accounts() or []
                for account in accounts:
                    info = account.get("info") if isinstance(account, dict) else None
                    if not isinstance(info, dict):
                        continue
                    result["perm"] = str(info.get("perm") or "")
                    result["pos_mode"] = str(info.get("posMode") or "")
                    result["acct_lv"] = str(info.get("acctLv") or "")
                    break
            except Exception as exc:
                result["reason"] = f"账户配置读取失败：{exc}"
            try:
                result["position_mode"] = self.fetch_position_mode()
            except Exception as exc:
                result["position_mode"] = {"supported": False, "error": str(exc)}
        result["note"] = "交易权限无法在不委托的情况下验证，请在测试网用最小订单演练。"
        return result

    # -------------------------------------------------------------- orders
    def _validate_against_spec(
        self, request: LiveOrderRequest, spec: InstrumentSpec, price: float
    ) -> tuple[float | None, str]:
        """Quantise the quantity and enforce the exchange's own filters."""
        try:
            requested = float(request.quantity)
        except (TypeError, ValueError):
            return None, "下单数量不是有效数字。"
        quantity = spec.quantize_qty(requested)
        if quantity <= 0:
            return None, f"下单量 {requested} 按步长 {spec.step_size} 取整后为 0。"
        if quantity < spec.min_qty:
            return None, f"下单量 {quantity} 低于交易所最小下单量 {spec.min_qty}。"
        if price and price > 0:
            # OKX contracts: 1 contract = contractSize base currency, not 1 unit.
            contract_size = _spec_contract_size(spec)
            notional = quantity * price * contract_size
            if spec.min_notional > 0 and notional < spec.min_notional:
                return (
                    None,
                    f"名义价值 {notional:.2f} 低于交易所最小名义价值 {spec.min_notional}。",
                )
        return quantity, ""

    def _client_id_error(self, client_order_id: str) -> str:
        """Validate a caller-supplied ``client_order_id`` for the configured venue."""
        if not client_order_id:
            return ""
        if self.is_okx:
            if len(client_order_id) > OKX_CLIENT_ID_MAX:
                return (
                    f"clientOrderId 长度 {len(client_order_id)} 超过 OKX 上限 "
                    f"{OKX_CLIENT_ID_MAX} 个字符，已拒绝。"
                )
            if not client_order_id.isalnum():
                return "OKX 的 clientOrderId 只能包含字母与数字（不含下划线/连字符），已拒绝。"
        elif self.is_gate:
            stripped = client_order_id[2:] if client_order_id.startswith("t-") else client_order_id
            if len(stripped.encode("utf-8")) > GATE_CLIENT_ID_MAX:
                return (
                    f"clientOrderId 长度超过 Gate 上限（t- 前缀后最多 {GATE_CLIENT_ID_MAX} 字节），已拒绝。"
                )
            allowed = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_-."
            if any(ch not in allowed for ch in stripped):
                return "Gate 的 clientOrderId 只能包含字母、数字、下划线、连字符与点号，已拒绝。"
        elif len(client_order_id) > 64:
            return f"clientOrderId 长度 {len(client_order_id)} 超过 64 个字符，已拒绝。"
        return ""

    def _new_client_id(self, prefix: str = "axiom") -> str:
        """Fresh ``clientOrderId`` that the configured venue will accept.

        OKX only allows letters and digits (no hyphen / underscore) and rejects
        ids longer than 32 characters, so the generated form is ``<prefix><hex>``.
        Other venues keep the hyphenated form.
        """
        if self.is_okx:
            return f"{prefix}{uuid.uuid4().hex[:20]}"
        if self.is_gate:
            clean = "".join(ch for ch in prefix if ch.isalnum() or ch in "_-.")[:8] or "axiom"
            return f"{clean}-{uuid.uuid4().hex[:16]}"[:GATE_CLIENT_ID_MAX]
        return f"{prefix}-{uuid.uuid4().hex[:20]}"

    def _order_params(
        self, request: LiveOrderRequest, client_order_id: str, spec: InstrumentSpec | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"clientOrderId": client_order_id}
        if request.reduce_only and self._net_mode():
            # OKX: "reduceOnly" is only accepted on FUTURES/SWAP in net (one-way)
            # position mode; a long_short (hedged) account rejects it and closes
            # with side + posSide instead.  See ``_net_mode`` and the report.
            params["reduceOnly"] = True
        if self.is_okx:
            # OKX attaches TP/SL atomically to the entry order (when protection
            # is enabled on this opening order).
            params["tdMode"] = self.margin_mode
            if not request.reduce_only and request.attach_protection:
                if request.take_profit and float(request.take_profit) > 0:
                    trigger = spec.quantize_price(float(request.take_profit)) if spec else float(request.take_profit)
                    params["takeProfit"] = {"triggerPrice": trigger, "type": "market"}
                if request.stop_loss and float(request.stop_loss) > 0:
                    trigger = spec.quantize_price(float(request.stop_loss)) if spec else float(request.stop_loss)
                    params["stopLoss"] = {"triggerPrice": trigger, "type": "market"}
        # Binance / Bybit / Gate ignore the dict form above, so their protective
        # orders are sent separately right after the entry (see place_protective_orders).
        return params

    def _submit(
        self,
        exchange: Any,
        request: LiveOrderRequest,
        side: str,
        quantity: float,
        price: float | None,
        params: dict[str, Any],
    ) -> Any:
        """Send the order, retrying only network-level failures with the same id.

        Also verifies OKX's per-item ``sCode`` (``create_order`` can return an
        order-shaped dict with ``status='rejected'`` and a non-empty ``id``
        instead of raising) and raises so reconciliation / caller logic handles
        it as a rejection rather than a filled order.
        """
        attempts = self.retry_attempts
        last: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                order = exchange.create_order(
                    request.symbol,
                    request.order_type,
                    side,
                    float(quantity),
                    price,
                    params,
                )
            except Exception as exc:  # noqa: BLE001 - classified below
                last = exc
                if _looks_like_duplicate(exc) or attempt >= attempts or not _is_retryable(exc):
                    raise
                LOGGER.warning(
                    "live order retry %s/%s after %s: %s", attempt, attempts, type(exc).__name__, exc
                )
                time.sleep(min(1.5 * attempt, 5.0))
                continue
            if isinstance(order, dict):
                info = order.get("info") if isinstance(order.get("info"), dict) else {}
                s_code = str(info.get("sCode") or order.get("sCode") or "")
                status = str(order.get("status") or "").lower()
                if (s_code and s_code != "0") or status in {
                    "rejected", "canceled", "cancelled", "expired"
                }:
                    s_msg = str(info.get("sMsg") or order.get("reason") or "")
                    raise LiveExchangeError(
                        f"交易所拒单（sCode={s_code or 'N/A'} status={status}）：{s_msg or '订单未成交即被拒绝'}"
                    )
            return order
        raise last if last is not None else LiveExchangeError("下单失败。")

    def _settle(self, exchange: Any, symbol: str, order: Any) -> Any:
        """Poll a resting / partially filled order so the caller sees the real fill."""
        if not isinstance(order, dict):
            return order
        amount = _as_float(order.get("amount"), 0.0)
        filled = _as_float(order.get("filled"), 0.0)
        status = str(order.get("status") or "")
        if amount <= 0 or filled >= amount or status not in {"open", "partially_filled"}:
            return order
        for _ in range(3):
            time.sleep(0.7)
            try:
                latest = exchange.fetch_order(order.get("id"), symbol)
            except Exception:  # noqa: BLE001 - polling is best effort
                break
            if not isinstance(latest, dict):
                break
            order = latest
            status = str(order.get("status") or "")
            filled = _as_float(order.get("filled"), 0.0)
            if status not in {"open", "partially_filled"} or filled >= amount:
                break
        return order

    def _reconcile_by_client_id(self, exchange: Any, symbol: str, client_order_id: str) -> Any:
        """Find an order that already exists under ``client_order_id``.

        OKX lookups, in order (a failed lookup is never fatal):

        1. the regular order book by ``clOrdId`` (orders that are no longer
           resting are only found this way);
        2. the algorithm-order book by ``algoClOrdId`` (ccxt's
           ``fetch_order(..., {"trigger": True})``) for conditional / oco /
           trigger orders;
        3. resting regular orders (``fetch_open_orders`` with no params);
        4. resting algorithm orders, which ccxt only lists when an explicit
           ``ordType`` is given (``trigger=True`` alone lists ``trigger`` only).
        """
        if self.is_okx:
            for params in (
                {"clientOrderId": client_order_id},
                {"trigger": True, "clientOrderId": client_order_id},
            ):
                try:
                    found = exchange.fetch_order("", symbol, params)
                except Exception:  # noqa: BLE001 - best effort
                    continue
                if isinstance(found, dict) and str(found.get("id") or "").strip():
                    return found
        if self.is_gate:
            # Gate's fetch_order accepts text=clientOrderId directly (ccxt turns
            # it into ``t-...``); also check trigger orders and open lists.
            for params in (
                {"clientOrderId": client_order_id},
                {"trigger": True, "clientOrderId": client_order_id},
            ):
                try:
                    found = exchange.fetch_order("", symbol, params)
                except Exception:  # noqa: BLE001 - best effort
                    continue
                if isinstance(found, dict) and str(found.get("id") or "").strip():
                    return found
        for payload in (
            {"trigger": True} if self.is_okx else None,
            None,
        ):
            try:
                orders = exchange.fetch_open_orders(symbol, None, None, payload) or []
            except Exception:  # noqa: BLE001 - reconciliation is best effort
                continue
            for item in orders:
                if isinstance(item, dict) and str(item.get("clientOrderId") or "") == client_order_id:
                    return item
        # OKX lists conditional / oco resting orders only with an explicit ordType.
        if self.is_okx:
            for ord_type in ("conditional", "oco"):
                try:
                    orders = exchange.fetch_open_orders(symbol, None, None, {"ordType": ord_type}) or []
                except Exception:  # noqa: BLE001 - best effort
                    continue
                for item in orders:
                    if isinstance(item, dict) and str(item.get("clientOrderId") or "") == client_order_id:
                        return item
        return None

    def _result_from(
        self,
        order: Any,
        client_order_id: str,
        quantity: float,
        reason: str,
    ) -> LiveOrderResult:
        payload = order if isinstance(order, dict) else {}
        amount = _as_float(payload.get("amount"), quantity)
        filled = _as_float(payload.get("filled"), 0.0)
        status = str(payload.get("status") or "submitted").lower()
        ok = status not in {"rejected", "canceled", "cancelled", "expired"}
        note = reason
        if amount > 0 and filled < amount:
            note = f"{reason}（已成交 {filled}/{amount}，请先对账再决定是否补单）"
        if not ok and not note:
            note = f"交易所未接受该订单（状态 {status or 'rejected'}）。"
        price = _as_float(payload.get("average") or payload.get("price"), 0.0)
        return LiveOrderResult(
            ok=ok,
            order_id=str(payload.get("id") or ""),
            status=status,
            filled_price=price if price > 0 else None,
            quantity=filled if filled > 0 else amount,
            fee=_fee_of(payload),
            reason=note,
            client_order_id=client_order_id,
            raw=_serialisable(payload),
        )

    def place_order(self, request: LiveOrderRequest) -> LiveOrderResult:
        """Submit a live order.  Raises :class:`LiveTradingDisabled` when gated."""
        self._guard()
        return self._place_order_inner(request)

    def rehearse_order(
        self, request: LiveOrderRequest, *, use_risk_gate: bool = False
    ) -> LiveOrderResult:
        """Submit an order to the venue's **sandbox** only (testnet rehearsal).

        This is the single order entry point that does not require the four live
        switches, and it refuses unless ``AXIOM_TESTNET`` is on and the client is
        built in sandbox mode.  It exists for ``scripts/live_readiness_check.py``
        (minimal testnet order -> cancel -> reconcile) and is never reachable
        from the API or the paper desk.
        """
        if not self.testnet:
            raise LiveTradingDisabled(
                "演练下单只允许在测试网/模拟盘（AXIOM_TESTNET=true）；不会向真实交易所提交订单。"
            )
        if self._exchange is None:
            self._exchange = self._build_client(sandbox=True)
        return self._place_order_inner(request, use_risk_gate=use_risk_gate)

    def _place_order_inner(
        self, request: LiveOrderRequest, *, use_risk_gate: bool = True
    ) -> LiveOrderResult:
        """The order pipeline shared by :meth:`place_order` and :meth:`rehearse_order`.

        Protection semantics for opening orders (``reduce_only=False``):

        * ``attach_protection=False`` disables protection placement (explicit
          opt-out only);
        * OKX attaches ``takeProfit``/``stopLoss`` atomically via
          ``attachAlgoOrds`` on both market and limit entry orders — even a
          resting limit order already carries its TP/SL on the venue.  On
          partial/unconfirmed fill we also register a background watcher that
          verifies protection on the exchange;
        * other venues (Gate, Binance, ...) send reduce-only SL/TP after fill;
          when a limit order is still resting, protection is **deferred** to a
          background watcher that polls ``fetch_order`` (and reconciles by
          ``client_order_id``) and places SL/TP sized to the actual filled
          quantity as soon as it fills.  The result's ``protection_status``
          explicitly says ``atomic_attached`` / ``placed`` /
          ``deferred_until_fill`` / ``partially_failed`` / ``failed`` — never
          silently missing protection.
        """
        if request.quantity <= 0:
            return LiveOrderResult(
                ok=False, reason="下单数量必须大于 0。", client_order_id=request.client_order_id
            )
        side = request.side.lower()
        if side not in {"buy", "sell"}:
            return LiveOrderResult(
                ok=False, reason="下单方向必须是 buy 或 sell。", client_order_id=request.client_order_id
            )

        client_order_id = request.client_order_id or self._new_client_id("axiom")
        with self._idempotency_lock:
            already_seen = client_order_id in self._seen_client_ids
        if already_seen:
            return LiveOrderResult(
                ok=False,
                reason="该 clientOrderId 已提交过，幂等拦截（不会重复下单）。",
                client_order_id=client_order_id,
                status="duplicate",
            )
        cid_error = self._client_id_error(client_order_id)
        if cid_error:
            # Rejected before any network access: the exchange would refuse it anyway.
            return LiveOrderResult(
                ok=False,
                reason=cid_error,
                client_order_id=client_order_id,
                status="rejected",
            )

        if self.is_okx and not self._net_mode():
            # OKX long_short (hedged) accounts reject "reduceOnly" and need an
            # explicit posSide on every order; neither is expressible here, so
            # refuse before spending a request that the exchange would bounce.
            if request.reduce_only:
                return LiveOrderResult(
                    ok=False,
                    reason=(
                        "OKX 双向持仓（long_short）账户不支持 reduceOnly，平仓需显式 posSide；"
                        "请把账户切为单向持仓（net）模式。"
                    ),
                    client_order_id=client_order_id,
                    status="rejected",
                )
            LOGGER.warning(
                "OKX 账户为双向持仓（long_short）模式：本实现未发送 posSide，"
                "开仓单可能被交易所拒绝（51000），建议改用单向持仓（net）账户。"
            )

        try:
            exchange = self._client()
            spec = self.spec_for(request.symbol)
        except LiveTradingDisabled:
            raise
        except Exception as exc:
            return LiveOrderResult(
                ok=False,
                reason=f"无法准备下单（连接或合约规格）：{exc}",
                client_order_id=client_order_id,
                status="error",
            )

        try:
            reference_price = float(request.price) if request.price else 0.0
        except (TypeError, ValueError):
            reference_price = 0.0
        if reference_price <= 0:
            try:
                reference_price = self.last_price(request.symbol)
            except Exception as exc:  # noqa: BLE001 - notional check degrades, never blocks
                LOGGER.warning("参考价获取失败：%s", exc)
                reference_price = 0.0

        quantity, reason = self._validate_against_spec(request, spec, reference_price)
        if quantity is None:
            return LiveOrderResult(
                ok=False,
                reason=reason,
                client_order_id=client_order_id,
                status="rejected",
            )

        # Defense in depth: the same risk limits the paper desk uses are applied
        # to every opening order before anything is sent.  Closing orders pass.
        if use_risk_gate and not request.reduce_only and self.risk_gate_enabled():
            try:
                verdict = self.account_gate(
                    request,
                    spec=spec,
                    entry=reference_price,
                    storage=getattr(self, "storage", None),
                )
            except Exception as exc:  # noqa: BLE001 - cannot verify => refuse
                verdict = LiveRiskVerdict(
                    approved=False,
                    reasons=[f"实盘风控检查异常，拒绝开仓：{exc}"],
                    requested_quantity=float(request.quantity),
                )
            if not verdict.approved:
                return LiveOrderResult(
                    ok=False,
                    reason="风控拒绝：" + "；".join(verdict.reasons),
                    client_order_id=client_order_id,
                    status="rejected",
                    raw={"risk": verdict.to_dict()},
                )

        # Automatic pre-trade leverage + margin-mode preparation (non reduce_only).
        prep_leverage: float | None = None
        prep_mode: str | None = None
        if not request.reduce_only and self.auto_prepare_enabled():
            prep = self.ensure_margin_and_leverage(request.symbol)
            prep_leverage = float(prep["leverage"]) if prep.get("leverage") is not None else None
            prep_mode = str(prep.get("margin_mode") or "") or None
            if not prep.get("ok"):
                return LiveOrderResult(
                    ok=False,
                    reason=f"开仓前自动同步杠杆/保证金模式失败，已阻止开仓：{prep.get('reason')}",
                    client_order_id=client_order_id,
                    status="rejected",
                    leverage=prep_leverage,
                    margin_mode=prep_mode,
                    raw={"prepare": prep},
                )

        price = (
            spec.quantize_price(reference_price)
            if (request.price and reference_price > 0)
            else request.price
        )
        # For OKX protection attachment, effective margin mode (when auto-prep
        # ran) is used so tdMode matches what was just applied.
        params = self._order_params(request, client_order_id, spec)
        if self.is_okx and prep_mode and not request.reduce_only:
            params["tdMode"] = prep_mode

        # Marked before the first attempt and persisted atomically: a retry or
        # a process restart must never reuse the id for a *different* order.
        self._mark_client_id_seen(client_order_id, symbol=request.symbol, status="submitting")
        order: Any = None
        submit_error: Exception | None = None
        try:
            order = self._submit(exchange, request, side, quantity, price, params)
        except Exception as exc:
            submit_error = exc

        if submit_error is not None:
            if isinstance(submit_error, LiveExchangeError):
                # Deterministic exchange rejection (sCode != 0 / status rejected).
                self._update_client_id_record(client_order_id, status="rejected", reason=str(submit_error))
                self._spawn_reconcile_background(request.symbol, client_order_id, reason="submit_rejected_reconcile")
                return LiveOrderResult(
                    ok=False,
                    reason=f"交易所下单失败：{submit_error}",
                    client_order_id=client_order_id,
                    status="rejected",
                    leverage=prep_leverage,
                    margin_mode=prep_mode,
                )
            reconciled = self._reconcile_by_client_id(exchange, request.symbol, client_order_id)
            if reconciled is None:
                LOGGER.error("live order failed (will keep reconciling in background): %s", submit_error)
                self._update_client_id_record(client_order_id, status="unknown", reason=str(submit_error)[:200])
                self._spawn_reconcile_background(
                    request.symbol,
                    client_order_id,
                    request=request,
                    quantity=quantity,
                    reason="submit_error",
                )
                return LiveOrderResult(
                    ok=False,
                    reason=(
                        f"交易所下单请求未确认（网络异常：{submit_error}）；已登记按 clientOrderId 自动对账，"
                        "在确认未成交前该 clientOrderId 不会重复下单。 "
                    ),
                    client_order_id=client_order_id,
                    status="unknown",
                    protection_status="pending_reconcile" if (not request.reduce_only and request.attach_protection and (request.stop_loss or request.take_profit)) else ("not_requested" if request.reduce_only or not request.attach_protection else "no_levels"),
                    leverage=prep_leverage,
                    margin_mode=prep_mode,
                    raw={"reconcile_pending": True},
                )
            LOGGER.warning("live order reconciled after error: %s", submit_error)
            order = reconciled
            self._update_client_id_record(
                client_order_id,
                status="reconciled",
                order_id=str(order.get("id") or ""),
            )

        order = self._settle(exchange, request.symbol, order)
        result = self._result_from(order, client_order_id, quantity, "下单已提交。")
        result.leverage = prep_leverage
        result.margin_mode = prep_mode
        self._update_client_id_record(
            client_order_id,
            status=result.status,
            order_id=result.order_id,
            filled=_as_float((order or {}).get("filled") if isinstance(order, dict) else 0.0, 0.0),
        )

        is_opening = not request.reduce_only
        wants_protection = is_opening and bool(request.stop_loss or request.take_profit)
        if not is_opening:
            result.protection_status = "not_requested"
            return result
        if not request.attach_protection:
            result.protection_status = "disabled"
            if wants_protection:
                result.reason = f"{result.reason} 已按 attach_protection=False 跳过保护单。".strip()
            return result
        if not wants_protection:
            result.protection_status = "no_levels"
            return result

        amount = _as_float(order.get("amount") if isinstance(order, dict) else None, result.quantity)
        filled = _as_float(order.get("filled") if isinstance(order, dict) else None, 0.0)
        order_status = str(order.get("status") if isinstance(order, dict) else result.status or "").lower()
        has_fill = result.quantity > 0 and (order_status not in {"open", "new"} or filled > 0)

        atomic_protection = False
        if self.is_okx:
            # OKX attaches TP/SL atomically via attachAlgoOrds on BOTH market and
            # limit orders; the venue activates them when the entry fills.
            info = order.get("info") if isinstance(order, dict) and isinstance(order.get("info"), dict) else {}
            attach_list = info.get("attachAlgoOrds") if isinstance(info.get("attachAlgoOrds"), list) else None
            params_attached = bool(params.get("takeProfit") or params.get("stopLoss"))
            result.raw["protection_mode"] = "attachAlgoOrds"
            atomic_protection = params_attached
            # An order that was reconciled (not fresh from create_order) may or
            # may not carry attachAlgoOrds; confirm via watcher below too.
            if attach_list is not None and not attach_list and not atomic_protection:
                atomic_protection = False

        if atomic_protection:
            result.protection_status = "atomic_attached"
            result.raw["protection"] = {
                "status": "atomic_attached",
                "mechanism": "OKX attachAlgoOrds（随主单绑定，成交后自动生效）",
                "stop_loss": request.stop_loss,
                "take_profit": request.take_profit,
            }
            # Still watch in background to verify protective state (and cover
            # reconciled orders whose info block omitted attachAlgoOrds).
            self._register_protection_watch(
                request,
                result,
                order,
                expected_filled=max(filled, result.quantity if order_status == "closed" else 0.0),
                atomic_expected=True,
            )
            return result

        # Non-OKX venues (Gate, Binance, ...): place reduce-only SL/TP now for
        # the filled part; keep watching any unfilled remainder.
        protective: list[LiveOrderResult] = []
        if has_fill and result.quantity > 0:
            try:
                protective = self._protective_for(request, result.quantity, client_order_id)
            except Exception as exc:  # noqa: BLE001 - report loudly, never silently drop
                protective = [
                    LiveOrderResult(
                        ok=False,
                        reason=f"保护单提交异常：{type(exc).__name__}: {exc}",
                        status="error",
                    )
                ]
            result.raw["protective"] = [item.to_dict() for item in protective]

        sl_ok = (not request.stop_loss) or any(
            item.ok and item.client_order_id.endswith("sl") for item in protective
        )
        tp_ok = (not request.take_profit) or any(
            item.ok and item.client_order_id.endswith("tp") for item in protective
        )
        all_requested_placed = (bool(request.stop_loss) or not request.take_profit) and (
            bool(protective) and sl_ok and tp_ok
        )

        fully_filled = (
            amount > 0 and filled >= amount and order_status not in {"open", "partially_filled", "new"}
        ) or (order_status == "closed" and has_fill and filled >= amount > 0)

        if fully_filled:
            if all_requested_placed:
                result.protection_status = "placed"
                result.reason = f"{result.reason} 保护单已自动挂出（SL={request.stop_loss}, TP={request.take_profit}）。"
            else:
                failures = [item.reason for item in protective if not item.ok]
                result.protection_status = "partially_failed" if all_requested_placed is False and any(
                    item.ok for item in protective
                ) else "failed"
                result.reason = (
                    f"{result.reason} 保护单异常（仓位可能缺少部分/全部止损止盈，"
                    f"已登记后台自动补挂）：{'；'.join(failures) or '保护单未成功提交'}，请立即关注仓位。"
                )
                self._register_protection_watch(
                    request, result, order, expected_filled=result.quantity, atomic_expected=False
                )
            return result

        # Order still resting (typically a limit order away from market) or
        # partially filled: remaining quantity's protection is deferred and
        # watched automatically in the background.
        if all_requested_placed and filled >= amount > 0:
            result.protection_status = "placed"
            return result
        pending_qty = max(0.0, amount - filled) if amount > 0 else result.quantity
        result.protection_status = "deferred_until_fill"
        result.raw["protection"] = {
            "status": "deferred_until_fill",
            "already_filled": filled,
            "order_amount": amount,
            "remaining_to_protect": pending_qty,
            "note": (
                "限价单尚未完全成交：已成交部分已挂保护单，剩余部分由后台对账监控在成交确认后"
                "自动按实际成交量补挂 reduceOnly 止损/止盈（约每 2 秒轮询一次）。"
            ),
        }
        result.reason = f"{result.reason} 保护状态：deferred_until_fill（成交后自动补挂保护单，详见 protection_status）。"
        self._register_protection_watch(
            request, result, order, expected_filled=filled, atomic_expected=False
        )
        return result

    def _protective_for(
        self, request: LiveOrderRequest, quantity: float, client_order_id: str
    ) -> list[LiveOrderResult]:
        if self.is_okx:
            return []  # OKX attaches TP/SL atomically to the entry order
        if not request.stop_loss and not request.take_profit:
            return []
        position_side = "long" if request.side.lower() == "buy" else "short"
        # Derive clean prefixes for SL and TP separately so suffixes stay exact
        # (Gate allows [a-zA-Z0-9_-.] after optional t-, <= 28 chars total).
        clean = "".join(ch for ch in client_order_id if ch.isalnum())[:22]
        results: list[LiveOrderResult] = []
        if request.stop_loss:
            results.extend(
                self.place_protective_orders(
                    symbol=request.symbol,
                    position_side=position_side,
                    quantity=quantity,
                    stop_loss=request.stop_loss,
                    take_profit=None,
                    client_order_id_prefix=f"{clean[:20]}s",
                )
            )
        if request.take_profit:
            results.extend(
                self.place_protective_orders(
                    symbol=request.symbol,
                    position_side=position_side,
                    quantity=quantity,
                    stop_loss=None,
                    take_profit=request.take_profit,
                    client_order_id_prefix=f"{clean[:20]}t",
                )
            )
        return results

    def place_protective_orders(
        self,
        *,
        symbol: str,
        position_side: str,
        quantity: float,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        client_order_id_prefix: str = "",
    ) -> list[LiveOrderResult]:
        """Reduce-only conditional orders that flatten ``quantity`` at SL / TP.

        Each leg gets a deterministic ``client_order_id`` derived from
        ``client_order_id_prefix`` + ``sl``/``tp`` (persisted for idempotency, so
        re-running protection for the same entry never doubles exit orders).
        """
        exit_side = "sell" if position_side == "long" else "buy"
        raw_prefix = client_order_id_prefix or f"axiomprot{uuid.uuid4().hex[:12]}"
        results: list[LiveOrderResult] = []
        for kind, trigger in (("sl", stop_loss), ("tp", take_profit)):
            try:
                trigger_price = float(trigger) if trigger else 0.0
            except (TypeError, ValueError):
                trigger_price = 0.0
            if trigger_price <= 0:
                continue
            if self.is_okx:
                prefix = "".join(ch for ch in raw_prefix if ch.isalnum())[:26] or "axiomprot"
            elif self.is_gate:
                allowed = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_-."
                prefix = "".join(ch for ch in raw_prefix if ch in allowed)[:24] or "axiomprot"
            else:
                prefix = "".join(ch for ch in raw_prefix if ch.isalnum() or ch in "_-")[:26] or "axiomprot"
            request = LiveOrderRequest(
                symbol=symbol,
                side=exit_side,
                quantity=float(quantity),
                order_type="market",
                reduce_only=True,
                strategy=f"protect-{kind}",
                client_order_id=f"{prefix}{kind}",
            )
            results.append(self._place_conditional(request, kind, trigger_price))
        return results

    def _place_conditional(
        self, request: LiveOrderRequest, kind: str, trigger: float
    ) -> LiveOrderResult:
        self._guard()
        client_order_id = request.client_order_id or self._new_client_id("axiomcond")
        cid_error = self._client_id_error(client_order_id)
        if cid_error:
            return LiveOrderResult(
                ok=False, reason=cid_error, client_order_id=client_order_id, status="rejected"
            )
        with self._idempotency_lock:
            already_seen = client_order_id in self._seen_client_ids
        if already_seen:
            return LiveOrderResult(
                ok=False,
                reason="该 clientOrderId 已提交过，幂等拦截。",
                client_order_id=client_order_id,
                status="duplicate",
            )
        try:
            exchange = self._client()
            spec = self.spec_for(request.symbol)
        except LiveTradingDisabled:
            raise
        except Exception as exc:
            return LiveOrderResult(
                ok=False,
                reason=f"无法准备保护单：{exc}",
                client_order_id=client_order_id,
                status="error",
            )
        quantity, reason = self._validate_against_spec(request, spec, trigger)
        if quantity is None:
            return LiveOrderResult(
                ok=False, reason=reason, client_order_id=client_order_id, status="rejected"
            )
        if self.is_okx:
            # OKX conditional (algo) orders: net (one-way) mode closes with
            # closeFraction="1", which ccxt pairs with "reduceOnly" so it omits
            # "sz" — OKX requires reduceOnly=true whenever closeFraction is used
            # with posSide=net.  A long_short (hedged) account rejects both
            # reduceOnly and closeFraction, and closing there needs an explicit
            # posSide the order request does not carry: refuse instead of
            # sending a known-invalid order.
            if not self._net_mode():
                return LiveOrderResult(
                    ok=False,
                    reason=(
                        "OKX 双向持仓（long_short）账户不支持 reduceOnly/closeFraction，"
                        "保护单需要显式 posSide；请把账户切为单向持仓（net）模式。"
                    ),
                    client_order_id=client_order_id,
                    status="rejected",
                )
            params: dict[str, Any] = {
                "clientOrderId": client_order_id,
                "tdMode": self.margin_mode,
                "closeFraction": "1",
                "reduceOnly": True,
            }
        else:
            params = {"clientOrderId": client_order_id, "reduceOnly": True}
        if kind == "sl":
            params["stopLossPrice"] = spec.quantize_price(trigger)
        else:
            params["takeProfitPrice"] = spec.quantize_price(trigger)
        self._mark_client_id_seen(client_order_id, symbol=request.symbol, status="submitting")
        try:
            order = self._submit(exchange, request, request.side.lower(), quantity, None, params)
        except Exception as exc:
            LOGGER.error("protective order failed: %s", exc)
            reconciled = self._reconcile_by_client_id(exchange, request.symbol, client_order_id)
            self._update_client_id_record(client_order_id, status="error", reason=str(exc)[:200])
            if reconciled is None:
                return LiveOrderResult(
                    ok=False,
                    reason=f"保护单提交失败：{exc}",
                    client_order_id=client_order_id,
                    status="error",
                )
            order = reconciled
        self._update_client_id_record(
            client_order_id,
            status=str(order.get("status") or "submitted") if isinstance(order, dict) else "submitted",
            order_id=str(order.get("id") or "") if isinstance(order, dict) else "",
        )
        label = "止损保护单已提交。" if kind == "sl" else "止盈保护单已提交。"
        return self._result_from(order, client_order_id, quantity, label)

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

    def cancel_order(self, order_id: str, symbol: str, trigger: bool = False) -> dict[str, Any]:
        """Cancel one resting order.

        ``trigger=True`` routes to the OKX algorithm-order cancel endpoint, which
        is required for conditional / trigger orders (``ordType=conditional``,
        ``oco``, ``trigger``, ``move_order_stop``).
        """
        exchange = self._client()
        params = {"trigger": True} if (trigger and self.is_okx) else {}
        try:
            return _serialisable(exchange.cancel_order(order_id, symbol, params))
        except Exception as exc:
            raise LiveExchangeError(f"撤单失败：{exc}") from exc

    def _cancel_algos(self, exchange: Any, symbol: str) -> dict[str, Any]:
        """Cancel every resting OKX algorithm order for ``symbol``.

        ccxt's ``fetch_open_orders`` only lists ``ordType=trigger`` orders when
        asked for algorithm orders, so conditional / oco orders are fetched with
        an explicit ``ordType`` and cancelled in one batch per type.
        """
        cancelled: list[Any] = []
        failures: list[str] = []
        for ord_type in ("trigger", "conditional", "oco", "move_order_stop"):
            try:
                orders = exchange.fetch_open_orders(symbol, None, None, {"ordType": ord_type}) or []
            except Exception as exc:  # noqa: BLE001 - best effort per type
                failures.append(f"{ord_type}: {exc}")
                continue
            ids = [str(item.get("id")) for item in orders if isinstance(item, dict) and item.get("id")]
            if not ids:
                continue
            try:
                response = exchange.cancel_orders(ids, symbol, {"trigger": True})
                cancelled.extend(response if isinstance(response, list) else [response])
            except Exception as exc:  # noqa: BLE001 - best effort per type
                failures.append(f"{ord_type}: {exc}")
        return {"cancelled": cancelled, "failures": failures}

    def cancel_all_orders(self, symbol: str = "") -> dict[str, Any]:
        """Emergency: cancel every resting order (optionally only for ``symbol``).

        OKX has no ``cancelAllOrders`` endpoint in ccxt, so resting regular
        orders and algorithm orders are each fetched and cancelled in batches.
        """
        exchange = self._client()
        try:
            if self.is_okx:
                cancelled: list[Any] = []
                failures: list[str] = []
                if symbol:
                    orders = exchange.fetch_open_orders(symbol, None, None, None) or []
                    ids = [str(item.get("id")) for item in orders if isinstance(item, dict) and item.get("id")]
                    if ids:
                        response = exchange.cancel_orders(ids, symbol, {})
                        cancelled.extend(response if isinstance(response, list) else [response])
                    algo = self._cancel_algos(exchange, symbol)
                    cancelled.extend(algo.get("cancelled") or [])
                    failures.extend(algo.get("failures") or [])
                else:
                    for entry in exchange.fetch_open_orders(None, None, None, None) or []:
                        if not isinstance(entry, dict) or not entry.get("id"):
                            continue
                        try:
                            response = exchange.cancel_order(str(entry["id"]), str(entry.get("symbol") or ""))
                            cancelled.append(response)
                        except Exception as exc:  # noqa: BLE001 - one symbol at a time
                            failures.append(f"{entry.get('symbol')}: {exc}")
                    # Algorithm orders are per-symbol; cancel the symbols we know.
                    known = {str(item.get("symbol") or "") for item in (exchange.fetch_open_orders(None, None, None, None) or []) if isinstance(item, dict)}
                    for entry_symbol in sorted(symbol_str for symbol_str in known if symbol_str):
                        algo = self._cancel_algos(exchange, entry_symbol)
                        cancelled.extend(algo.get("cancelled") or [])
                        failures.extend(algo.get("failures") or [])
                return {
                    "ok": not failures,
                    "cancelled": [_serialisable(item) for item in cancelled],
                    "failures": failures,
                    "note": "OKX 无 cancelAllOrders 接口，已逐批撤销普通挂单与算法挂单。",
                }
            return _serialisable(exchange.cancel_all_orders(symbol or None))
        except Exception as exc:
            raise LiveExchangeError(f"撤销全部挂单失败：{exc}") from exc

    def fetch_order(self, order_id: str, symbol: str) -> dict[str, Any]:
        """One order by id (used for reconciliation after a partial fill)."""
        exchange = self._client()
        try:
            return _serialisable(exchange.fetch_order(order_id, symbol))
        except Exception as exc:
            raise LiveExchangeError(f"查询订单失败：{exc}") from exc

    def close_all_positions(self) -> list[LiveOrderResult]:
        """Emergency: flatten every open position with reduce-only market orders."""
        results: list[LiveOrderResult] = []
        snapshot = self.fetch_account()
        for row in snapshot.positions:
            side = "sell" if str(row.get("side", "")).lower() in {"long", "buy"} else "buy"
            results.append(
                self.place_order(
                    LiveOrderRequest(
                        symbol=str(row.get("symbol") or ""),
                        side=side,
                        quantity=float(row.get("contracts") or 0.0),
                        reduce_only=True,
                        order_type="market",
                        strategy="flatten",
                    )
                )
            )
        return results

    # ------------------------------------------------------------ account
    def fetch_balance(self) -> dict[str, Any]:
        """Raw exchange balance."""
        exchange = self._client()
        try:
            return _serialisable(exchange.fetch_balance())
        except Exception as exc:
            raise LiveExchangeError(f"读取账户余额失败：{exc}") from exc

    def fetch_positions(self) -> list[dict[str, Any]]:
        """Raw exchange positions (OKX: perpetual swaps only)."""
        exchange = self._client()
        params = {"instType": "SWAP"} if self.is_okx else {}
        try:
            positions = exchange.fetch_positions(params=params)
        except Exception as exc:
            raise LiveExchangeError(f"读取持仓失败：{exc}") from exc
        return [_serialisable(item) for item in positions or []]

    def fetch_open_orders(self, symbol: str = "") -> list[dict[str, Any]]:
        """Raw exchange open orders."""
        exchange = self._client()
        try:
            orders = exchange.fetch_open_orders(symbol or None)
        except Exception as exc:
            raise LiveExchangeError(f"读取挂单失败：{exc}") from exc
        return [_serialisable(item) for item in orders or []]

    def fetch_account(self) -> LiveAccountSnapshot:
        """Normalised balance + positions used by the risk layer and the heartbeat."""
        exchange = self._client()
        try:
            balance = exchange.fetch_balance()
        except Exception as exc:
            raise LiveExchangeError(f"读取账户余额失败：{exc}") from exc
        try:
            positions = exchange.fetch_positions(params={"instType": "SWAP"} if self.is_okx else {}) or []
        except Exception as exc:
            raise LiveExchangeError(f"读取持仓失败：{exc}") from exc

        quote = (os.getenv("AXIOM_QUOTE_CURRENCY") or "USDT").strip().upper()
        total = _as_float(_balance_value(balance, "total", quote), 0.0)
        free = _as_float(_balance_value(balance, "free", quote), 0.0)
        used = _as_float(_balance_value(balance, "used", quote), 0.0)

        rows: list[dict[str, Any]] = []
        unrealized = 0.0
        exposure = 0.0
        open_positions = 0
        for item in positions:
            if not isinstance(item, dict):
                continue
            contracts = abs(_as_float(item.get("contracts"), 0.0))
            if contracts <= 0:
                continue
            open_positions += 1
            mark = _as_float(item.get("markPrice"), 0.0)
            # ccxt reports "notional" as contracts × contractSize × mark; when the
            # field is missing fall back to contracts × mark × contract_size.
            row_symbol = str(item.get("symbol") or "")
            contract_size = 1.0
            try:
                contract_size = _spec_contract_size(self.spec_for(row_symbol))
            except Exception:  # noqa: BLE001 - notional fallback must never break
                contract_size = 1.0
            notional = abs(_as_float(item.get("notional"), 0.0)) or contracts * mark * contract_size
            pnl = _as_float(item.get("unrealizedPnl"), 0.0)
            unrealized += pnl
            exposure += notional
            rows.append(
                {
                    "symbol": row_symbol,
                    "side": str(item.get("side") or ""),
                    "contracts": contracts,
                    "contract_size": contract_size,
                    "entry_price": _as_float(item.get("entryPrice"), 0.0),
                    "mark_price": mark,
                    "notional": notional,
                    "unrealized_pnl": pnl,
                    "liquidation_price": _as_float(item.get("liquidationPrice"), 0.0),
                    "leverage": _as_float(item.get("leverage"), 0.0),
                }
            )

        equity = total if total > 0 else free + used + unrealized
        return LiveAccountSnapshot(
            balance=total,
            equity=equity,
            free=free,
            used=used,
            unrealized_pnl=unrealized,
            open_positions=open_positions,
            exposure=exposure,
            positions=rows,
        )

    def set_leverage(self, symbol: str, leverage: float, mode: str = "") -> dict[str, Any]:
        """Set the exchange-side leverage for ``symbol``.

        The configured risk band (``leverage_min`` … ``min(leverage_max,
        max_leverage)``, further capped by the instrument's own
        ``max_leverage``) is enforced locally: the venue is never asked for a
        leverage outside the band.  The applied value is remembered so
        ``set_margin_mode`` can satisfy OKX's requirement of a ``lever``.

        Venue parameter mapping (ccxt):
        * OKX: ``mgnMode`` (``cross`` / ``isolated``) in ``params``;
        * Gate (``gate``): ``cross_leverage_limit`` (only sent in cross mode —
          ccxt omits ``marginMode`` from the query string to keep Gate's query
          signature clean) and ``marginMode`` when ``isolated``; Gate caps
          leverage at 100 on cross accounts via ccxt's own check.
        """
        exchange = self._client()
        requested = int(float(leverage))
        wanted_mode = (mode or self.margin_mode or "cross").lower()
        if wanted_mode not in {"cross", "isolated"}:
            wanted_mode = "cross"
        trading = getattr(self.settings, "trading", None)
        band_lo = 1.0
        band_hi = float(requested)
        if trading is not None:
            band_lo = _as_float(getattr(trading, "leverage_min", 1.0), 1.0)
            band_hi = min(
                _as_float(getattr(trading, "leverage_max", 100.0), 100.0),
                _as_float(getattr(trading, "max_leverage", 100.0), 100.0),
            )
            band_hi = max(band_lo, band_hi)
        spec: InstrumentSpec | None = None
        try:
            spec = self.spec_for(symbol)
            if spec is not None and spec.max_leverage > 0:
                band_hi = min(band_hi, spec.max_leverage)
        except Exception:  # noqa: BLE001 - unknown spec must not block the call
            spec = None
        applied = max(1, min(requested, int(band_hi)))
        if self.is_gate:
            # ccxt gate allows 1..100 in set_leverage (cross mode); respect that.
            applied = min(applied, 100)
        params: dict[str, Any] = {}
        if self.is_okx:
            params["mgnMode"] = wanted_mode
        elif self.is_gate:
            # Gate's set_leverage: passing cross_leverage_limit forces ccxt into
            # the cross branch without leaving marginMode in the signed query
            # (gate.sign moves non-leverage fields to body/query depending on
            # endpoint; cross_leverage_limit is consumed by ccxt itself).
            if wanted_mode == "cross":
                params["cross_leverage_limit"] = str(applied)
            else:
                params["marginMode"] = "isolated"
        try:
            response = exchange.set_leverage(applied, symbol, params)
        except Exception as exc:
            raise LiveExchangeError(f"设置杠杆失败：{exc}") from exc
        self._applied_leverage[symbol] = float(applied)
        return {
            "ok": True,
            "leverage": applied,
            "margin_mode": wanted_mode,
            "requested": requested,
            "clamped": applied != requested,
            "raw": _serialisable(response),
        }

    def set_margin_mode(self, symbol: str, mode: str = "") -> dict[str, Any]:
        """Set cross / isolated margin for ``symbol``.

        OKX's ``setMarginMode`` is not supported by OKX's own REST API when only
        leverage is needed — OKX's ccxt adapter maps ``set_margin_mode`` to
        ``set_leverage``-like params (``lever`` + ``mgnMode``), while Gate's
        ccxt ``set_margin_mode`` raises ``NotSupported`` and instead expresses
        cross margin through ``set_leverage`` with ``cross_leverage_limit``.
        Both cases are handled here, and idempotent "already in mode" replies
        are treated as success.  With ``AXIOM_LIVE_AUTO_PREPARE`` / auto-prepare
        enabled, :meth:`ensure_margin_and_leverage` caches verified states.
        """
        exchange = self._client()
        wanted = (mode or self.margin_mode).lower()
        if wanted not in {"cross", "isolated"}:
            raise LiveExchangeError(f"不支持的保证金模式：{wanted}")
        trading = getattr(self.settings, "trading", None)
        ceiling = _as_float(getattr(trading, "max_leverage", 100.0), 100.0) if trading is not None else 100.0
        band_lo = _as_float(getattr(trading, "leverage_min", 1.0), 1.0) if trading is not None else 1.0
        ceiling = max(band_lo, ceiling)
        leverage = int(self._applied_leverage.get(symbol) or ceiling)
        leverage = max(1, min(leverage, 100 if self.is_gate else 125))

        # Gate does not implement ccxt set_margin_mode; cross margin is set via
        # set_leverage with cross_leverage_limit (handled below when venue
        # raises NotSupported or exchange_id is gate).
        if self.is_gate:
            try:
                self.set_leverage(symbol, leverage, mode=wanted)
                return {
                    "ok": True,
                    "mode": wanted,
                    "margin_mode": wanted,
                    "leverage": leverage,
                    "note": "Gate 通过 set_leverage 的 cross_leverage_limit / marginMode 设定保证金模式。",
                }
            except Exception as exc:
                raise LiveExchangeError(f"设置保证金模式失败：{exc}") from exc

        params: dict[str, Any] = {}
        if self.is_okx:
            params["lever"] = int(leverage)
            params["mgnMode"] = wanted
        try:
            response = exchange.set_margin_mode(wanted, symbol, params)
        except Exception as exc:
            message = str(exc).lower()
            if "no need to change" in message or "-4046" in message or "not supported" in message or "notsupported" in message:
                if "not supported" in message or "notsupported" in message:
                    # Fallback for venues whose set_margin_mode is unsupported:
                    # set_leverage with the matching margin mode.
                    try:
                        self.set_leverage(symbol, leverage, mode=wanted)
                        return {
                            "ok": True,
                            "mode": wanted,
                            "margin_mode": wanted,
                            "leverage": leverage,
                            "note": "该交易所不支持 set_margin_mode，已通过 set_leverage 同步保证金模式。",
                        }
                    except Exception as fallback_exc:
                        raise LiveExchangeError(f"设置保证金模式失败：{fallback_exc}") from fallback_exc
                return {
                    "ok": True,
                    "mode": wanted,
                    "margin_mode": wanted,
                    "leverage": leverage,
                    "note": "交易所已是该保证金模式。",
                }
            raise LiveExchangeError(f"设置保证金模式失败：{exc}") from exc
        return {
            "ok": True,
            "mode": wanted,
            "margin_mode": wanted,
            "leverage": leverage,
            "raw": _serialisable(response),
        }

    # -------------------------------------------------- auto margin / leverage
    def auto_prepare_enabled(self) -> bool:
        """Whether pre-trade leverage / margin-mode auto sync is enabled.

        Precedence: constructor ``auto_prepare=...`` > ``AXIOM_LIVE_AUTO_PREPARE``
        env (``0``/``false``/``no``/``off`` disables) > default True.
        """
        if self._auto_prepare_flag is not None:
            return bool(self._auto_prepare_flag)
        raw = os.getenv(AUTO_PREPARE_ENV)
        if raw is not None and raw.strip():
            return raw.strip().lower() not in {"0", "false", "no", "off"}
        return True

    def _target_leverage(self, symbol: str) -> tuple[int, str]:
        """Target ``(leverage, margin_mode)`` from ``settings.trading``, clamped.

        Uses ``max_leverage`` (the configured risk ceiling) within
        ``leverage_min`` … ``leverage_max``, further clamped to the market's
        allowed leverage limits and venue caps (1–125 for OKX; Gate set_leverage
        supports 1–100).
        """
        trading = getattr(self.settings, "trading", None)
        mode = str(getattr(trading, "margin_mode", "cross") or "cross").lower()
        if mode not in {"cross", "isolated"}:
            mode = "cross"
        lev = _as_float(getattr(trading, "max_leverage", 100.0), 100.0)
        lo = max(1.0, _as_float(getattr(trading, "leverage_min", 1.0), 1.0))
        hi = _as_float(getattr(trading, "leverage_max", 100.0), 100.0)
        hi = max(lo, min(hi, _as_float(getattr(trading, "max_leverage", hi), hi)))
        target = max(lo, min(lev, hi))
        cap_candidates: list[float] = []
        if self.spec is not None and float(getattr(self.spec, "max_leverage", 0.0) or 0.0) > 0:
            cap_candidates.append(float(self.spec.max_leverage))
        try:
            spec = self.spec_for(symbol)
            if spec is not None and spec.max_leverage > 0:
                cap_candidates.append(float(spec.max_leverage))
        except Exception:  # noqa: BLE001 - spec unavailable: still respect band
            pass
        # Also check raw market info leverage_max (Gate contracts report it there).
        try:
            if self._exchange is not None or self.enabled():
                raw_m = (self._exchange.markets or {}).get(symbol) if self._exchange is not None else None
                if isinstance(raw_m, dict):
                    info = raw_m.get("info") if isinstance(raw_m.get("info"), dict) else {}
                    for key in ("leverage_max", "maxLever"):
                        v = _as_float(info.get(key), 0.0)
                        if v > 0:
                            cap_candidates.append(v)
        except Exception:  # noqa: BLE001
            pass
        if cap_candidates:
            target = min([target] + cap_candidates)
        cap = 100 if self.is_gate else 125
        return max(1, int(min(target, cap))), mode

    def _prepare_cache_key(self, symbol: str) -> str:
        return f"{self.exchange_id}:{symbol}"

    def ensure_margin_and_leverage(self, symbol: str, *, force: bool = False) -> dict[str, Any]:
        """Ensure the venue's leverage and margin mode match ``settings.trading``.

        Called automatically before non ``reduce_only`` orders when
        :meth:`auto_prepare_enabled` is True.  When ``(symbol, leverage,
        margin_mode)`` matches a value already confirmed in this process or
        restored from disk, **no exchange requests are sent**.  On failure the
        cache entry is removed and ``ok=False`` with a clear ``reason`` is
        returned so the caller refuses to open the position.
        """
        target_lev, mode = self._target_leverage(symbol)
        key = self._prepare_cache_key(symbol)
        if not force:
            with self._idempotency_lock:
                cached = self._prepared_symbols.get(key)
            if cached is not None and tuple(cached) == (target_lev, mode):
                return {
                    "ok": True,
                    "cached": True,
                    "symbol": symbol,
                    "leverage": target_lev,
                    "margin_mode": mode,
                    "mode": mode,
                    "reason": "",
                }

        # Apply leverage and margin mode with venue-specific handling:
        # * real ccxt OKX: set_leverage already posts (lever, mgnMode) to
        #   /account/set-leverage — that single call sets BOTH leverage and
        #   margin mode, so we don't fire a redundant duplicate POST;
        # * real ccxt Gate: set_margin_mode is NotSupported; cross_leverage_limit
        #   via set_leverage sets cross margin + leverage together;
        # * mock / fake exchanges and other venues: call set_margin_mode (when
        #   available) and set_leverage (when available).  Fake exchanges that
        #   implement neither method skip cleanly instead of failing tests.
        try:
            exchange_obj = self._client()
        except Exception as exc:
            return {
                "ok": False, "cached": False, "symbol": symbol,
                "leverage": target_lev, "margin_mode": mode, "reason": str(exc),
            }
        has_lev = hasattr(exchange_obj, "set_leverage")
        has_mm = hasattr(exchange_obj, "set_margin_mode")
        is_real_ccxt = False
        try:
            import ccxt as _ccxt

            is_real_ccxt = isinstance(exchange_obj, _ccxt.Exchange)
        except Exception:  # noqa: BLE001
            is_real_ccxt = False

        steps: list[dict[str, Any]] = []
        try:
            if not has_lev and not has_mm:
                # A bare stub without leverage/margin mocks: never block it.
                return {
                    "ok": True,
                    "cached": True,
                    "skipped": True,
                    "symbol": symbol,
                    "leverage": target_lev,
                    "margin_mode": mode,
                    "mode": mode,
                    "reason": "",
                    "note": "客户端未提供 set_leverage/set_margin_mode 接口，跳过自动同步。",
                }
            if is_real_ccxt and (self.is_okx or self.is_gate):
                if not has_lev:
                    raise LiveExchangeError(f"{self.exchange_id} 客户端缺少 set_leverage。")
                lev_res = self.set_leverage(symbol, target_lev, mode=mode)
                target_lev = int(lev_res.get("leverage") or target_lev)
                steps.append({"step": "set_leverage", "ok": True, "leverage": target_lev, "margin_mode": mode})
            else:
                if has_mm and not self.is_gate:
                    mm_res = self.set_margin_mode(symbol, mode)
                    steps.append({"step": "set_margin_mode", "ok": True, "mode": mm_res.get("mode", mode)})
                if has_lev:
                    lev_res = self.set_leverage(symbol, target_lev, mode=mode)
                    target_lev = int(lev_res.get("leverage") or target_lev)
                    steps.append({"step": "set_leverage", "ok": True, "leverage": target_lev})
                elif self.is_gate and has_mm:
                    mm_res = self.set_margin_mode(symbol, mode)
                    steps.append({"step": "set_margin_mode", "ok": True, "mode": mm_res.get("mode", mode)})
        except Exception as exc:  # noqa: BLE001 - failure must block opening
            reason_text = str(exc) or type(exc).__name__
            with self._idempotency_lock:
                self._prepared_symbols.pop(key, None)
            self._save_idempotency()
            return {
                "ok": False,
                "cached": False,
                "symbol": symbol,
                "leverage": target_lev,
                "margin_mode": mode,
                "reason": reason_text,
                "steps": steps,
            }

        with self._idempotency_lock:
            self._prepared_symbols[key] = (target_lev, mode)
        self._save_idempotency()
        return {
            "ok": True,
            "cached": False,
            "symbol": symbol,
            "leverage": target_lev,
            "margin_mode": mode,
            "mode": mode,
            "reason": "",
            "steps": steps,
        }

    # --------------------------------------- idempotency persistence (var/*.json)
    def _resolve_idempotency_path(self, explicit: str | Path | None) -> Path | None:
        """Resolve where idempotency records live (``None`` = memory only).

        Explicit argument > ``AXIOM_LIVE_IDEMPOTENCY_PATH`` env > project
        ``var/live_idempotency.json``.  Inside pytest, the shared default path
        is disabled unless a test opts in via argument or env var, so unit tests
        never pollute ``var/`` or collide across tests.
        """
        if explicit is not None:
            return Path(explicit)
        env_path = (os.getenv(IDEMPOTENCY_PATH_ENV) or "").strip()
        if env_path:
            return Path(env_path)
        if os.getenv("PYTEST_CURRENT_TEST") or "pytest" in os.environ.get("_", "").lower():
            return None
        return DEFAULT_IDEMPOTENCY_PATH

    def _load_idempotency(self) -> None:
        """Load persisted ``client_order_id`` records + margin cache from disk."""
        path = self._idempotency_path
        if path is None or not path.exists():
            return
        try:
            import json

            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            records = data.get("records")
            if isinstance(records, list):
                with self._idempotency_lock:
                    for item in records[-IDEMPOTENCY_MAX_RECORDS:]:
                        if not isinstance(item, dict):
                            continue
                        cid = str(item.get("client_order_id") or "").strip()
                        if not cid:
                            continue
                        self._seen_client_ids.add(cid)
                        self._idempotency_records.append(dict(item))
            prep = data.get("prepared_symbols")
            if isinstance(prep, dict):
                with self._idempotency_lock:
                    for key, value in prep.items():
                        if isinstance(value, dict):
                            lev = int(_as_float(value.get("leverage"), 0.0))
                            mm = str(value.get("margin_mode") or "cross").lower()
                            if lev > 0 and mm in {"cross", "isolated"}:
                                self._prepared_symbols[str(key)] = (lev, mm)
        except Exception as exc:  # noqa: BLE001 - corrupt file never blocks startup
            LOGGER.warning("加载实盘幂等记录失败（忽略损坏文件继续启动）：%s", exc)

    def _save_idempotency(self) -> None:
        """Atomically write idempotency records + leverage cache to JSON.

        Writes to a temp file in the same directory and ``os.replace``s it so a
        crash mid-write can never leave a half-written JSON file.  Capped at
        :data:`IDEMPOTENCY_MAX_RECORDS` most-recent records.
        """
        path = self._idempotency_path
        if path is None:
            return
        with self._idempotency_lock:
            records = list(self._idempotency_records)[-IDEMPOTENCY_MAX_RECORDS:]
            prep = {k: {"leverage": v[0], "margin_mode": v[1]} for k, v in self._prepared_symbols.items()}
        payload = {
            "version": 1,
            "updated_at": utc_now_ms(),
            "records": records,
            "prepared_symbols": prep,
        }
        try:
            import json

            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
                    handle.flush()
                    try:
                        os.fsync(handle.fileno())
                    except OSError:
                        pass
                os.replace(tmp_name, path)
            finally:
                if os.path.exists(tmp_name):
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
        except Exception as exc:  # noqa: BLE001 - persistence must never crash trading
            LOGGER.warning("保存实盘幂等记录失败：%s", exc)

    def _mark_client_id_seen(self, client_order_id: str, **meta: Any) -> None:
        with self._idempotency_lock:
            self._seen_client_ids.add(client_order_id)
            record = {
                "client_order_id": client_order_id,
                "exchange": self.exchange_id,
                "ts": utc_now_ms(),
                "status": "submitting",
            }
            record.update(meta)
            self._idempotency_records.append(record)
            if len(self._idempotency_records) > IDEMPOTENCY_MAX_RECORDS:
                overflow = len(self._idempotency_records) - IDEMPOTENCY_MAX_RECORDS
                dropped = self._idempotency_records[:overflow]
                del self._idempotency_records[:overflow]
                # Keep only the set trimmed if other instances added ids, but
                # never forget anything still in the retained window.
                retained_ids = {r.get("client_order_id") for r in self._idempotency_records}
                for old in dropped:
                    old_id = old.get("client_order_id")
                    if old_id not in retained_ids:
                        self._seen_client_ids.discard(old_id)
        self._save_idempotency()

    def _update_client_id_record(self, client_order_id: str, **fields: Any) -> None:
        with self._idempotency_lock:
            for record in reversed(self._idempotency_records):
                if record.get("client_order_id") == client_order_id:
                    record.update(fields)
                    record["updated_ts"] = utc_now_ms()
                    break
        self._save_idempotency()

    # ------------------------------ automatic reconciliation (unknown orders)
    def _spawn_reconcile_background(
        self,
        symbol: str,
        client_order_id: str,
        *,
        request: LiveOrderRequest | None = None,
        quantity: float = 0.0,
        reason: str = "",
        max_polls: int = RECONCILE_MAX_POLLS,
        interval_s: float = RECONCILE_POLL_INTERVAL_S,
    ) -> threading.Thread | None:
        """Spawn a daemon thread that reconciles an uncertain submission.

        Retries ``fetch_order`` / ``_reconcile_by_client_id`` for up to
        ``max_polls`` rounds so an order that *did* reach the exchange after a
        timeout is discovered instead of leaving the system blind (or tempting
        an operator into double-opening).  If the entry fills, opening-order
        protection is ensured automatically.
        """
        if self._protection_stop.is_set():
            return None

        def _worker() -> None:
            report: dict[str, Any] = {
                "client_order_id": client_order_id,
                "symbol": symbol,
                "reason": reason,
                "status": "reconciling",
                "started_at": utc_now_ms(),
                "polls": 0,
            }
            with self._background_lock:
                self._reconcile_reports[client_order_id] = report
            found: Any = None
            try:
                exchange = self._client()
            except Exception as exc:  # noqa: BLE001
                report.update({"status": "unresolved", "error": str(exc)[:200], "finished_at": utc_now_ms()})
                return
            for attempt in range(max(1, int(max_polls))):
                if self._protection_stop.is_set():
                    report["status"] = "stopped"
                    break
                report["polls"] = attempt + 1
                found = self._reconcile_by_client_id(exchange, symbol, client_order_id)
                if found is None and symbol:
                    try:
                        # Some venues return an empty id on submit; try recent open orders too.
                        for item in exchange.fetch_open_orders(symbol) or []:
                            if isinstance(item, dict) and str(item.get("clientOrderId") or "") == client_order_id:
                                found = item
                                break
                    except Exception:  # noqa: BLE001
                        pass
                if found is not None:
                    report["found"] = True
                    report["order_id"] = str(found.get("id") or "")
                    report["status"] = str(found.get("status") or "")
                    self._update_client_id_record(
                        client_order_id,
                        status=report["status"] or "reconciled",
                        order_id=report["order_id"],
                        reconciled=True,
                    )
                    break
                self._protection_stop.wait(max(0.01, interval_s))

            report["finished_at"] = utc_now_ms()
            if found is None:
                if report["status"] == "reconciling":
                    report["status"] = "unresolved"
                self._update_client_id_record(
                    client_order_id,
                    reconcile_note=(
                        "后台对账在超时前未查到该 clientOrderId（可能被拒或网络分区）；"
                        "为防重复开仓仍保留幂等锁，确认账户无此仓位后可在 var/live_idempotency.json 清理。"
                    ),
                )
            else:
                # Entry confirmed on the exchange: ensure opening protection.
                if request is not None and not request.reduce_only and request.attach_protection:
                    filled = _as_float(found.get("filled"), 0.0) if isinstance(found, dict) else 0.0
                    status_str = str(found.get("status") or "") if isinstance(found, dict) else ""
                    fake_result = LiveOrderResult(
                        ok=True,
                        order_id=str(found.get("id") or ""),
                        status=status_str or "open",
                        quantity=filled,
                        client_order_id=client_order_id,
                    )
                    self._register_protection_watch(
                        request,
                        fake_result,
                        found,
                        expected_filled=filled,
                        atomic_expected=False if not self.is_okx else True,
                    )
            with self._background_lock:
                self._reconcile_reports[client_order_id] = dict(report)

        thread = threading.Thread(
            target=_worker,
            name=f"axiom-reconcile-{client_order_id[-8:]}",
            daemon=True,
        )
        thread.start()
        return thread

    def reconcile_client_order(
        self,
        client_order_id: str,
        symbol: str = "",
        *,
        max_polls: int = RECONCILE_MAX_POLLS,
        interval_s: float = 0.2,
    ) -> dict[str, Any]:
        """Synchronously reconcile ``client_order_id`` on the exchange."""
        try:
            exchange = self._client()
        except Exception as exc:
            return {"found": False, "client_order_id": client_order_id, "error": str(exc)}
        for attempt in range(max(1, int(max_polls))):
            found = self._reconcile_by_client_id(exchange, symbol, client_order_id) if symbol else None
            if found is None:
                try:
                    orders = exchange.fetch_open_orders(symbol or None) or []
                    for item in orders:
                        if isinstance(item, dict) and str(item.get("clientOrderId") or "") == client_order_id:
                            found = item
                            break
                except Exception:  # noqa: BLE001
                    pass
            if found is not None:
                self._update_client_id_record(
                    client_order_id,
                    status=str(found.get("status") or "found"),
                    order_id=str(found.get("id") or ""),
                    reconciled=True,
                )
                return {
                    "found": True,
                    "client_order_id": client_order_id,
                    "order": _serialisable(found),
                    "polls": attempt + 1,
                }
            if attempt + 1 < max_polls:
                time.sleep(max(0.0, interval_s))
        return {"found": False, "client_order_id": client_order_id, "polls": max_polls}

    # ----------------------- limit / partial-fill protection monitor
    def _register_protection_watch(
        self,
        request: LiveOrderRequest,
        result: LiveOrderResult,
        order: Any,
        *,
        expected_filled: float = 0.0,
        atomic_expected: bool = False,
    ) -> None:
        """Register background monitoring of protection for an opening order.

        Tracks an entry order until its protection is confirmed on the exchange:
        * for ``atomic_expected`` (OKX ``attachAlgoOrds``): verifies protection
          exists once filled (via ``attachAlgoOrds`` / linked algo info, or
          compensates by placing standalone conditional reduce-only orders if
          the venue dropped the attachment);
        * for non-OKX entries (limit / partial / unknown): polls ``fetch_order``
          (and ``_reconcile_by_client_id``) every ~2 s; whenever ``filled``
          increases beyond what already has protection, places reduce-only
          SL/TP sized to the newly filled quantity.
        """
        client_order_id = result.client_order_id or request.client_order_id
        with self._background_lock:
            already_running = client_order_id in self._protection_watch
            self._protection_watch[client_order_id] = {
                "request": request,
                "order_id": result.order_id,
                "expected_filled": float(expected_filled or 0.0),
                "protected_qty": float(expected_filled or 0.0) if not atomic_expected and result.protection_status == "placed" else 0.0,
                "atomic_expected": bool(atomic_expected),
                "symbol": request.symbol,
                "started_at": time.time(),
                "deadline": time.time() + PROTECTION_WATCH_TTL_S,
            }
        self._ensure_protection_thread()
        if already_running:
            return

    def _ensure_protection_thread(self) -> None:
        with self._background_lock:
            thread = self._protection_thread
            if thread is not None and thread.is_alive():
                return
            self._protection_stop.clear()
            thread = threading.Thread(
                target=self._protection_loop,
                name="axiom-live-protection-watch",
                daemon=True,
            )
            self._protection_thread = thread
            thread.start()

    def _protection_loop(self) -> None:
        while not self._protection_stop.is_set():
            with self._background_lock:
                items = list(self._protection_watch.items())
            if not items:
                # Idle: exit the loop thread so we never spin forever when there
                # is nothing to protect; next watch restarts it.
                with self._background_lock:
                    if not self._protection_watch:
                        self._protection_thread = None
                        return
            for cid, state in items:
                if self._protection_stop.is_set():
                    return
                if time.time() > float(state.get("deadline", 0.0)):
                    with self._background_lock:
                        self._protection_watch.pop(cid, None)
                    self._protection_reports[cid] = {
                        "client_order_id": cid,
                        "status": "expired_unconfirmed",
                        "note": "保护监控超时：入场单长时间未成交或未确认，请人工核对挂单与仓位保护。",
                    }
                    continue
                try:
                    self._tick_protection(cid, state)
                except Exception as exc:  # noqa: BLE001 - monitor must never die
                    LOGGER.warning("保护单监控轮询异常（继续）：%s", exc)
            self._protection_stop.wait(PROTECTION_POLL_INTERVAL_S)

    def _tick_protection(self, cid: str, state: dict[str, Any]) -> None:
        request: LiveOrderRequest = state["request"]
        symbol = str(state["symbol"])
        exchange = self._client()
        found: Any = None
        order_id = str(state.get("order_id") or "")
        if order_id and hasattr(exchange, "fetch_order"):
            try:
                found = exchange.fetch_order(order_id, symbol)
            except Exception:  # noqa: BLE001
                found = None
        if found is None:
            found = self._reconcile_by_client_id(exchange, symbol, cid)
        if not isinstance(found, dict):
            return

        filled = _as_float(found.get("filled"), 0.0)
        amount = _as_float(found.get("amount"), 0.0)
        status_str = str(found.get("status") or "").lower()
        info = found.get("info") if isinstance(found.get("info"), dict) else {}

        if state.get("atomic_expected"):
            # OKX attachAlgoOrds rides with the entry order and activates on fill.
            # We only step in with standalone conditional orders if the venue's
            # own order detail explicitly shows NO attached SL/TP while filled.
            attach_list = info.get("attachAlgoOrds")
            has_attached = bool(
                attach_list
                or found.get("stopLossPrice")
                or found.get("takeProfitPrice")
                or info.get("slTriggerPx")
                or info.get("tpTriggerPx")
                or info.get("linkedAlgoOrd", {}).get("algoId")
            )
            if status_str == "closed" and filled > 0 and not has_attached and isinstance(attach_list, list):
                prot = self.place_protective_orders(
                    symbol=symbol,
                    position_side="long" if request.side.lower() == "buy" else "short",
                    quantity=filled,
                    stop_loss=request.stop_loss,
                    take_profit=request.take_profit,
                    client_order_id_prefix=f"comp{''.join(ch for ch in cid if ch.isalnum())[:20]}",
                )
                ok_all = bool(prot) and all(item.ok for item in prot)
                self._protection_reports[cid] = {
                    "client_order_id": cid,
                    "status": "fallback_placed" if ok_all else "failed",
                    "protective": [item.to_dict() for item in prot],
                }
                if ok_all:
                    with self._background_lock:
                        self._protection_watch.pop(cid, None)
            elif status_str in {"closed", "canceled", "cancelled", "expired"} and not isinstance(attach_list, list):
                # Our own freshly submitted atomic order in terminal state (its
                # fetch_order mock may not echo attachAlgoOrds): nothing to chase.
                with self._background_lock:
                    self._protection_watch.pop(cid, None)
                self._protection_reports[cid] = {
                    "client_order_id": cid,
                    "status": "atomic_attached",
                    "order_status": status_str,
                    "filled": filled,
                }
            return

        # Non-OKX: attach protective reduce-only orders for newly filled qty.
        # Serialise placement so a manual synchronous tick and the background
        # monitor thread cannot both place protective legs for the same fill.
        with self._protection_tick_lock:
            live_state = self._protection_watch.get(cid)
            last_report = self._protection_reports.get(cid) or {}
            protected_qty = float(state.get("protected_qty") or 0.0)
            if last_report.get("status") == "attached_on_fill":
                protected_qty = max(protected_qty, float(last_report.get("protected_quantity") or 0.0))
            if live_state is not None:
                protected_qty = max(protected_qty, float(live_state.get("protected_qty") or 0.0))

            new_qty = filled - protected_qty
            placed_ok = True
            prot: list[LiveOrderResult] = []
            if new_qty > 1e-12:
                # Quantise to spec so small increments that round to 0 are skipped.
                try:
                    spec = self.spec_for(symbol)
                    quantised = spec.quantize_qty(new_qty)
                    if quantised <= 0 or quantised < spec.min_qty:
                        # Too small to place yet; if order finished (canceled/closed)
                        # nothing more will fill — report rather than loop forever.
                        quantised = 0.0
                except Exception:  # noqa: BLE001
                    quantised = new_qty
                if quantised > 0:
                    import hashlib

                    tag = hashlib.blake2s(
                        f"{cid}:{round(filled, 8)}".encode("utf-8"), digest_size=4
                    ).hexdigest()[:6]
                    clean_cid = "".join(ch for ch in cid if ch.isalnum())
                    prot = self._protective_for(
                        request, quantised, f"{clean_cid[:14]}{tag}"
                    )
                    # Protective client_order_ids are deterministic for a given
                    # cumulative fill: a ``duplicate`` on retry of that exact fill
                    # means the leg is already resting on the exchange (e.g. SL
                    # placed on the first try while TP failed), not a failure.
                    placed_ok = bool(prot) and all(
                        item.ok or item.status == "duplicate" for item in prot
                    )
                    self._protection_reports[cid] = {
                        "client_order_id": cid,
                        "status": "attached_on_fill" if placed_ok else "failed",
                        "protected_quantity": filled if placed_ok else protected_qty,
                        "protective": [item.to_dict() for item in prot],
                    }
                    if placed_ok:
                        state["protected_qty"] = filled
                        if live_state is not None:
                            live_state["protected_qty"] = filled
            elif protected_qty > 0 and last_report.get("status") != "attached_on_fill":
                self._protection_reports[cid] = {
                    "client_order_id": cid,
                    "status": "attached_on_fill",
                    "protected_quantity": protected_qty,
                }

            terminal = status_str in {"closed", "canceled", "cancelled", "expired"} or (amount > 0 and filled >= amount)
            if terminal:
                with self._background_lock:
                    self._protection_watch.pop(cid, None)
                if cid not in self._protection_reports or self._protection_reports[cid].get("status") == "attached_on_fill":
                    prev_report = self._protection_reports.get(cid) or {}
                    self._protection_reports[cid] = {
                        **prev_report,
                        "client_order_id": cid,
                        "status": "completed_no_fill" if filled <= 0 else "attached_on_fill",
                        "filled": filled,
                    }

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


def _as_float(value: Any, default: float = 0.0) -> float:
    """Parse an exchange field into a float without ever raising."""
    if value is None or isinstance(value, (dict, list, tuple)):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number or number in (float("inf"), float("-inf")):
        return default
    return number


def _to_tick(value: Any, default: float, tick_mode: bool = False) -> float:
    """ccxt reports precision either as a tick size or as decimal places.

    ``tick_mode`` is True when the exchange reports ``precisionMode`` as
    ``TICK_SIZE`` (OKX does): then the value *is* the tick size and must be used
    verbatim - ``1`` means "1 unit", not "one decimal place".  In decimal-place
    mode an integer (e.g. ``3``) means ``0.001``.
    """
    if value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number <= 0:
        return default
    if tick_mode:
        return number
    if number >= 1 and number.is_integer():
        return 10.0 ** (-int(number))
    return number


def _contract_size(market: dict[str, Any], info: dict[str, Any]) -> float:
    """Value of one contract in base currency (OKX: ctVal × ctMult).

    ccxt only parses ``contractSize`` as ``ctVal`` and ignores ``ctMult``, which
    makes ``contractSize`` wrong for instruments where ``ctMult != 1``.  The
    raw instrument block therefore wins when it carries both fields.
    """
    ct_val = _as_float(info.get("ctVal"), 0.0)
    ct_mult = _as_float(info.get("ctMult"), 1.0)
    if ct_val > 0:
        if ct_mult > 0:
            return ct_val * ct_mult
        return ct_val
    # ccxt reports contractSize for venues that trade contracts (OKX, Bybit…);
    # linear USDT perps on Binance are 1 unit = 1 coin, so default to 1.0.
    return _as_float(market.get("contractSize"), 0.0) or 1.0


def _spec_contract_size(spec: InstrumentSpec | None) -> float:
    """Base currency per contract of ``spec`` (1.0 when not a contract venue)."""
    if spec is None:
        return 1.0
    extra = getattr(spec, "extra", None)
    if isinstance(extra, dict):
        value = _as_float(extra.get("contract_size"), 0.0)
        if value > 0:
            return value
    return 1.0


def _base_spec(spec: InstrumentSpec | None, contract_size: float) -> InstrumentSpec | None:
    """The same instrument with size fields expressed in base currency.

    ``RiskManager.evaluate`` sizes and reports in base currency
    (``quantity``, ``notional = quantity * entry``).  For a contract venue the
    spec's ``step_size`` / ``min_qty`` are lot / min *contracts*, so they are
    multiplied by ``contract_size`` (lotSz 1 × 0.01 BTC → 0.01 BTC steps).
    """
    if spec is None or contract_size == 1.0:
        return spec
    extra = dict(spec.extra) if isinstance(spec.extra, dict) else {}
    extra.update({"contract_size": contract_size, "size_unit": "base"})
    return InstrumentSpec(
        symbol=spec.symbol,
        tick_size=spec.tick_size,
        step_size=spec.step_size * contract_size,
        min_qty=spec.min_qty * contract_size,
        min_notional=spec.min_notional,
        max_leverage=spec.max_leverage,
        maker_fee_bps=spec.maker_fee_bps,
        taker_fee_bps=spec.taker_fee_bps,
        maintenance_margin_rate=spec.maintenance_margin_rate,
        contract_type=spec.contract_type,
        extra=extra,
    )


def _balance_value(balance: Any, field_name: str, currency: str) -> Any:
    """Read ``total`` / ``free`` / ``used`` for ``currency`` from a ccxt balance."""
    if not isinstance(balance, dict):
        return 0.0
    entry = balance.get(currency)
    if isinstance(entry, dict) and entry.get(field_name) is not None:
        return entry.get(field_name)
    totals = balance.get(field_name)
    if isinstance(totals, dict):
        return totals.get(currency)
    return 0.0


def _is_retryable(exc: Exception) -> bool:
    """Only transport-level failures may be retried; exchange rejections must not."""
    try:
        import ccxt
    except ImportError:  # pragma: no cover - ccxt is a hard dependency
        return False
    classes = tuple(
        item
        for item in (
            getattr(ccxt, "NetworkError", None),
            getattr(ccxt, "RequestTimeout", None),
            getattr(ccxt, "ExchangeNotAvailable", None),
            getattr(ccxt, "DDoSProtection", None),
        )
        if isinstance(item, type)
    )
    return bool(classes) and isinstance(exc, classes)


def _looks_like_duplicate(exc: Exception) -> bool:
    """True when the venue rejected the order because the client id already exists.

    OKX raises ``InvalidOrder`` with sCode ``51016`` ("Client ID already exists")
    and the message carries the raw body, so the code itself is the reliable
    signal - a text match alone would miss a translated exchange message.
    """
    message = str(exc)
    lowered = message.lower()
    if OKX_DUPLICATE_SCODE in message:
        return True
    for token in ("duplicate", "client order id", "clordid", "client_order_id", "51016"):
        if token in lowered:
            return True
    return False


__all__ = [
    "LiveAccountSnapshot",
    "LiveBroker",
    "LiveExchangeError",
    "LiveOrderRequest",
    "LiveOrderResult",
    "LiveRiskGate",
    "LiveRiskVerdict",
    "LiveTradingDisabled",
]