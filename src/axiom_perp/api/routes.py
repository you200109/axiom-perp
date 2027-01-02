"""HTTP endpoints consumed by the AXIOM PERP front-end."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, WebSocket, WebSocketDisconnect

from ..config import live_trading_allowed
from ..utils import ms_to_iso, utc_now_ms
from .schemas import (
    BacktestPayload,
    EvolutionPayload,
    HealthResponse,
    LiveOrderPayload,
    OptimizePayload,
    SettingsPatch,
    ValidatePayload,
    WebhookPayload,
    WebhookResponse,
)

LOGGER = logging.getLogger("axiom.api.routes")
router = APIRouter(prefix="/api")


def _state(request: Request):
    """Pull the shared runtime state off the app."""
    return request.app.state.runtime


@router.get("/health", response_model=HealthResponse)
def health(request: Request) -> HealthResponse:
    """Liveness probe plus the flags the UI needs to render its safety banner."""
    runtime = _state(request)
    from .. import __version__

    return HealthResponse(
        status="ok",
        version=__version__,
        live_trading_enabled=live_trading_allowed(runtime.settings),
        data_source=runtime.data.source,
        paper_running=runtime.desk.running,
        updated_at=ms_to_iso(utc_now_ms()),
    )


@router.get("/quote")
def quote(
    request: Request,
    symbol: str = Query(default="", max_length=32),
    timeframe: str = Query(default="", max_length=8),
) -> dict[str, Any]:
    """Lightweight real-time quote (ticker + forming bar + 2-bar tail, no SMC/micro).

    Computed fresh on every call: ticker, forming bar and candle tail are
    fetched concurrently (no response cache, no background warmer).  Poll this
    every ~1.5s for a live header price and the forming candle on the chart;
    poll ``/api/dashboard`` every ~6s for SMC overlays.
    """
    runtime = _state(request)
    symbol = symbol or runtime.settings.trading.default_symbol
    timeframe = (timeframe or runtime.settings.trading.timeframe).strip().lower()
    if timeframe not in _PAPER_TIMEFRAMES:
        raise HTTPException(status_code=422, detail=f"不支持的周期：{timeframe}")
    return runtime.quote_snapshot(symbol, timeframe)


@router.get("/dashboard")
def dashboard(
    request: Request,
    symbol: str = Query(default="", max_length=32),
    timeframe: str = Query(default="", max_length=8),
) -> dict[str, Any]:
    """Market workbench payload: candles, SMC overlays and the latest signals.

    Computed fresh on every call: closed candles (force refresh), live ticker,
    forming bar and the four microstructure cards are fetched concurrently on
    the shared I/O pool; the SMC engine then runs on the closed-bar frame.
    There is no response cache, TTL or background prefetch — wall time is the
    slowest exchange call plus the engine run.
    """
    runtime = _state(request)
    symbol = symbol or runtime.settings.trading.default_symbol
    timeframe = (timeframe or runtime.settings.trading.timeframe).strip().lower()
    if timeframe not in _PAPER_TIMEFRAMES:
        raise HTTPException(status_code=422, detail=f"不支持的周期：{timeframe}")
    try:
        return runtime.dashboard_snapshot(symbol, timeframe)
    except HTTPException:
        raise
    except Exception as exc:
        from .state import MarketDataUnavailableError

        if isinstance(exc, MarketDataUnavailableError):
            raise HTTPException(
                status_code=503, detail="行情数据不可用，且未启用合成数据回退。"
            ) from exc
        LOGGER.exception("dashboard 构建失败 (%s %s)", symbol, timeframe)
        raise HTTPException(status_code=503, detail=f"行情数据不可用：{exc}") from exc


@router.get("/orderbook")
def orderbook(
    request: Request,
    symbol: str = Query(default="", max_length=32),
    limit: int = Query(default=300, ge=1, le=300),
) -> dict[str, Any]:
    """Order-book depth: spread, band imbalance, liquidity walls, add/cancel events.

    Public Gate futures order book (no key).  Returns ``available = false``
    plus a Chinese reason when the exchange is unreachable or the feature is
    disabled through ``AXIOM_MICROSTRUCTURE=off``.
    """
    runtime = _state(request)
    symbol = symbol or runtime.settings.trading.default_symbol
    return runtime.order_book_snapshot(symbol, limit=limit)


@router.get("/gex")
def gex(
    request: Request,
    symbol: str = Query(default="", max_length=32),
) -> dict[str, Any]:
    """Dealer gamma exposure (GEX) and gamma-flip levels from Gate's option chain.

    Risk context only: GEX describes the volatility structure, not a
    directional edge (see ``disclaimer`` in the response).
    """
    runtime = _state(request)
    symbol = symbol or runtime.settings.trading.default_symbol
    return runtime.gex_snapshot(symbol)


@router.get("/footprint")
def footprint(
    request: Request,
    symbol: str = Query(default="", max_length=32),
    timeframe: str = Query(default="", max_length=8),
    minutes: int = Query(default=5, ge=1, le=60),
    bucket_ms: int | None = Query(default=None, ge=1_000, le=3_600_000),
    max_pages: int = Query(default=4, ge=1, le=10),
) -> dict[str, Any]:
    """Footprint bars from Gate taker-signed trades (OHLCV approximation fallback)."""
    runtime = _state(request)
    symbol = symbol or runtime.settings.trading.default_symbol
    return runtime.footprint_snapshot(
        symbol,
        minutes=minutes,
        bucket_ms=bucket_ms,
        max_pages=max_pages,
        timeframe=timeframe or None,
    )


# ------------------------------------------------------------------- okx data
_OKX_INST_TYPES = {"SPOT", "MARGIN", "SWAP", "FUTURES", "OPTION"}


def _okx_inst_type(value: str) -> str:
    """Validate ``inst_type`` so only plain OKX instrument types reach the signer."""
    normalised = (value or "SWAP").strip().upper()
    if normalised not in _OKX_INST_TYPES:
        raise HTTPException(
            status_code=422,
            detail="inst_type 仅支持 SPOT / MARGIN / SWAP / FUTURES / OPTION",
        )
    return normalised
@router.get("/okx/instruments")
def okx_instruments(
    request: Request,
    symbol: str = Query(default="", max_length=32),
) -> dict[str, Any]:
    """OKX instruments (perpetual + option family) for a symbol - never raises.

    ``AXIOM_OKX=off`` disables the requests; the response then carries
    ``available = false`` and a Chinese reason.
    """
    runtime = _state(request)
    symbol = symbol or runtime.settings.trading.default_symbol
    return runtime.okx_instruments_snapshot(symbol)


@router.get("/okx/candles")
def okx_candles(
    request: Request,
    symbol: str = Query(default="", max_length=32),
    timeframe: str = Query(default="", max_length=8),
    limit: int = Query(default=120, ge=1, le=300),
) -> dict[str, Any]:
    """OKX confirmed candles for a timeframe (bar notation follows OKX, e.g. 1H)."""
    runtime = _state(request)
    symbol = symbol or runtime.settings.trading.default_symbol
    bar = (timeframe or runtime.settings.trading.timeframe or "1m").strip()
    if bar and bar[-1] in "hdw":
        bar = bar[:-1] + bar[-1].upper()
    return runtime.okx_candles_snapshot(symbol, timeframe=bar, limit=limit)


@router.get("/okx/orderbook")
def okx_orderbook(
    request: Request,
    symbol: str = Query(default="", max_length=32),
    sz: int = Query(default=400, ge=1, le=400),
) -> dict[str, Any]:
    """OKX order book snapshot: spread, band imbalance, walls (never raises)."""
    runtime = _state(request)
    symbol = symbol or runtime.settings.trading.default_symbol
    return runtime.okx_order_book_snapshot(symbol, sz=sz)


@router.get("/okx/trades")
def okx_trades(
    request: Request,
    symbol: str = Query(default="", max_length=32),
    minutes: int = Query(default=5, ge=1, le=60),
    max_pages: int = Query(default=4, ge=1, le=10),
) -> dict[str, Any]:
    """OKX signed-trade footprint with OHLCV approximation fallback."""
    runtime = _state(request)
    symbol = symbol or runtime.settings.trading.default_symbol
    return runtime.okx_trades_snapshot(symbol, minutes=minutes, max_pages=max_pages)


@router.get("/okx/funding")
def okx_funding(
    request: Request,
    symbol: str = Query(default="", max_length=32),
) -> dict[str, Any]:
    """OKX funding rate for the perpetual contract."""
    runtime = _state(request)
    symbol = symbol or runtime.settings.trading.default_symbol
    return runtime.okx_funding_snapshot(symbol)


@router.get("/okx/gex")
def okx_gex(
    request: Request,
    symbol: str = Query(default="", max_length=32),
) -> dict[str, Any]:
    """Dealer GEX from OKX's option chain (opt-summary + open interest).

    Risk context only: GEX describes the volatility structure, not a
    directional edge (see ``disclaimer`` in the response).
    """
    runtime = _state(request)
    symbol = symbol or runtime.settings.trading.default_symbol
    return runtime.okx_gex_snapshot(symbol)


@router.get("/okx/orders-pending")
def okx_orders_pending(
    request: Request,
    inst_type: str = Query(default="SWAP", max_length=8),
) -> dict[str, Any]:
    """Read-only OKX live / partially filled orders (orders-pending, limit 100)."""
    runtime = _state(request)
    return runtime.okx_orders_pending_snapshot(_okx_inst_type(inst_type))


@router.get("/okx/orders")
def okx_orders(
    request: Request,
    inst_type: str = Query(default="SWAP", max_length=8),
    archive: bool = Query(default=False),
) -> dict[str, Any]:
    """Read-only OKX order history (7 days, or 3-month archive with ``archive=true``)."""
    runtime = _state(request)
    return runtime.okx_orders_snapshot(_okx_inst_type(inst_type), archive=archive)


@router.get("/okx/fills")
def okx_fills(
    request: Request,
    inst_type: str = Query(default="SWAP", max_length=8),
    archive: bool = Query(default=False),
) -> dict[str, Any]:
    """Read-only OKX fill details (3-day / 3-month archive)."""
    runtime = _state(request)
    return runtime.okx_fills_snapshot(_okx_inst_type(inst_type), archive=archive)


@router.get("/okx/bills")
def okx_bills(
    request: Request,
    archive: bool = Query(default=False),
) -> dict[str, Any]:
    """Read-only OKX account ledger entries (7-day / 3-month archive)."""
    runtime = _state(request)
    return runtime.okx_bills_snapshot(archive=archive)


@router.get("/derivatives")
def derivatives(
    request: Request,
    symbol: str = Query(default="", max_length=32),
    exchange: str = Query(default="", max_length=32),
) -> dict[str, Any]:
    """CoinGlass derivatives snapshot: open interest, funding, liquidations.

    Requires ``COINGLASS_API_KEY``; without it the response carries
    ``available = false`` plus a Chinese reason instead of failing.
    """
    runtime = _state(request)
    symbol = symbol or runtime.settings.trading.default_symbol
    exchange = exchange or runtime.settings.execution.exchange
    return runtime.coinglass.snapshot(symbol, exchange)


@router.post("/backtest")
def backtest(request: Request, payload: BacktestPayload) -> dict[str, Any]:
    """Run the strategy over historical candles and return the full report."""
    runtime = _state(request)
    body: dict[str, Any] = {
        "symbol": payload.symbol,
        "timeframe": payload.timeframe,
        "limit": payload.limit,
    }
    if payload.config:
        body["config"] = payload.config
    try:
        result = runtime.run_backtest(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return result.to_dict()


@router.post("/validate")
def validate(request: Request, payload: ValidatePayload) -> dict[str, Any]:
    """Random-control significance check for the current strategy configuration.

    The null hypothesis is "entering at random bars with the same stop/target
    geometry and the same cost model".  A strategy only earns the label
    "edge" when its per-trade R beats that null distribution (one-sided
    p-value below ``alpha`` and above the 95th percentile).
    """
    runtime = _state(request)
    body: dict[str, Any] = {
        "symbol": payload.symbol,
        "timeframe": payload.timeframe,
        "limit": payload.limit,
        "trials": payload.trials,
        "seed": payload.seed,
        "alpha": payload.alpha,
        "metric": payload.metric,
    }
    if payload.config:
        body["config"] = payload.config
    try:
        return runtime.validate_significance(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/optimize")
def optimize(request: Request, payload: OptimizePayload) -> dict[str, Any]:
    """Queue a walk-forward optimization run; poll ``/api/optimize/{id}`` for progress."""
    runtime = _state(request)
    body: dict[str, Any] = {
        "symbol": payload.symbol,
        "timeframe": payload.timeframe,
        "limit": payload.limit,
        "trials": payload.trials,
        "seed": payload.seed,
        "train_ratio": payload.train_ratio,
    }
    result = runtime.start_optimization(body)
    return result.to_dict()


@router.get("/optimize/{run_id}")
def optimization_status(request: Request, run_id: str) -> dict[str, Any]:
    """Progress and final report of a queued optimization run."""
    runtime = _state(request)
    result = runtime.optimization(run_id)
    if result is None:
        raise HTTPException(status_code=404, detail="未找到该优化任务。")
    return result.to_dict()


_PAPER_TIMEFRAMES = {"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d", "1w"}


def _paper_market(
    request: Request,
    symbol: str = "",
    timeframe: str = "",
    *,
    switch: bool = False,
    persist: bool = False,
) -> dict[str, Any]:
    """Return the paper desk snapshot; switch market only on explicit ``switch=True``.

    Plain ``GET /api/paper`` (polled by the UI) never changes the market the desk
    is trading, so switching the dashboard chart to 4h to read price action does
    not drag the live paper positions over to 4h.  Only ``POST /api/paper/start``
    or ``POST /api/paper/market`` applies an explicit market change (and the desk
    itself still refuses a timeframe change while positions/pending orders exist).
    When ``persist=True`` the applied ``paper.symbol``/``paper.timeframe`` are
    saved to ``settings.json`` so the user's choice survives a restart.
    """
    runtime = _state(request)
    symbol = (symbol or "").strip()
    timeframe = (timeframe or "").strip().lower()
    if timeframe and timeframe not in _PAPER_TIMEFRAMES:
        raise HTTPException(status_code=422, detail=f"不支持的周期：{timeframe}")
    if switch and (symbol or timeframe):
        current_symbol = (
            getattr(runtime.desk, "_symbol_override", None)
            or runtime.settings.paper.symbol
            or runtime.settings.trading.default_symbol
        )
        current_timeframe = (
            getattr(runtime.desk, "_timeframe_override", None)
            or runtime.settings.paper.timeframe
            or runtime.settings.trading.timeframe
        )
        target_symbol = symbol or current_symbol
        target_timeframe = timeframe or current_timeframe
        # Positions/pending signals lock the timeframe (never relabel or drop them).
        applied_tf = runtime.desk.set_market(target_symbol, target_timeframe)
        snap = runtime.paper_snapshot()
        effective_symbol = str(snap.get("symbol") or target_symbol)
        effective_tf = str(applied_tf or snap.get("timeframe") or target_timeframe)
        if persist and hasattr(runtime, "update_settings"):
            try:
                runtime.update_settings(
                    {"paper": {"symbol": effective_symbol, "timeframe": effective_tf}}
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"模拟盘市场配置保存失败：{exc}") from exc
            snap = runtime.paper_snapshot()
        return snap
    return runtime.paper_snapshot()


@router.get("/paper")
def paper_state(
    request: Request,
    symbol: str = Query(default="", max_length=32),
    timeframe: str = Query(default="", max_length=8),
) -> dict[str, Any]:
    """Current paper-trading snapshot (query params never switch the desk's market)."""
    return _paper_market(request, symbol, timeframe, switch=False)


@router.post("/paper/market")
def paper_set_market(
    request: Request,
    symbol: str = Query(default="", max_length=32),
    timeframe: str = Query(default="", max_length=8),
) -> dict[str, Any]:
    """Explicitly switch and persist the market watched by the paper desk."""
    if not symbol and not timeframe:
        raise HTTPException(status_code=422, detail="请提供要切换的 symbol 或 timeframe。")
    return _paper_market(request, symbol, timeframe, switch=True, persist=True)


@router.get("/autotrade")
def autotrade_status(request: Request) -> dict[str, Any]:
    """AutoTrader scheduler status: mode, live gates, paper supervision and last actions."""
    runtime = _state(request)
    trader = getattr(runtime, "auto_trader", None)
    if trader is None:
        from ..execution.auto_trader import AutoTrader

        trader = AutoTrader(runtime)
    return trader.status()


# ------------------------------------------------------------------ evolution
@router.get("/evolution")
def evolution_status(
    request: Request, limit: int = Query(default=10, ge=1, le=50)
) -> dict[str, Any]:
    """Self-iteration configuration plus the most recent runs."""
    runtime = _state(request)
    config = runtime.settings.evolution.model_dump(mode="json")
    return {
        "config": config,
        "runs": runtime.evolution_history(limit=limit),
    }


@router.post("/evolution/run")
def evolution_run(request: Request, payload: EvolutionPayload) -> dict[str, Any]:
    """Run one walk-forward self-iteration now and return its report.

    The loop only adopts parameters when every gate passes (significance,
    out-of-sample trades / Sharpe / return and the parameter plateau).
    """
    runtime = _state(request)
    report = runtime.run_evolution(
        {"seed": payload.seed, "trials": payload.trials}
    )
    return report.to_dict()


@router.post("/paper/start")
def paper_start(
    request: Request,
    symbol: str = Query(default="", max_length=32),
    timeframe: str = Query(default="", max_length=8),
) -> dict[str, Any]:
    """Start the paper trading loop (explicitly switches to symbol/timeframe if given)."""
    runtime = _state(request)
    if symbol or timeframe:
        _paper_market(request, symbol, timeframe, switch=True, persist=True)
    runtime.desk.start()
    return runtime.paper_snapshot()


@router.post("/paper/stop")
def paper_stop(request: Request) -> dict[str, Any]:
    """Stop the paper trading loop without closing open positions."""
    runtime = _state(request)
    runtime.desk.stop()
    trader = getattr(runtime, "auto_trader", None)
    if trader is not None and hasattr(trader, "notify_manual_paper_stop"):
        trader.notify_manual_paper_stop()
    return runtime.paper_snapshot()


@router.post("/paper/reset")
def paper_reset(request: Request) -> dict[str, Any]:
    """Reset the paper account back to the configured starting equity."""
    runtime = _state(request)
    runtime.desk.reset()
    return runtime.paper_snapshot()


@router.get("/settings")
def read_settings(request: Request) -> dict[str, Any]:
    """Current settings document."""
    runtime = _state(request)
    return runtime.settings.to_dict()


@router.put("/settings")
def write_settings(request: Request, payload: SettingsPatch) -> dict[str, Any]:
    """Merge a partial settings document and persist it."""
    runtime = _state(request)
    patch = payload.to_patch()
    if not patch:
        return runtime.settings.to_dict()
    try:
        updated = runtime.update_settings(patch)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"设置校验失败：{exc}") from exc
    runtime.storage.log_settings(patch)
    for warning in getattr(runtime, "last_settings_warnings", None) or []:
        LOGGER.warning("PUT /api/settings 自洽修正: %s", warning)
    return updated.to_dict()


@router.get("/runs")
def runs(request: Request, limit: int = Query(default=20, ge=1, le=100)) -> dict[str, Any]:
    """Recent backtest and optimization runs from the local history store."""
    runtime = _state(request)
    return {
        "backtests": runtime.storage.list_backtests(limit=limit),
        "optimizations": runtime.storage.list_optimizations(limit=limit),
    }


@router.get("/live/status")
def live_status(request: Request) -> dict[str, Any]:
    """Whether the live-trading channel is armed (it is off by default)."""
    runtime = _state(request)
    return runtime.live.status()


@router.get("/live/diagnostics")
def live_diagnostics(request: Request) -> dict[str, Any]:
    """Extended, secret-free live-channel diagnostics (never prints keys)."""
    runtime = _state(request)
    return runtime.live.diagnostics()


@router.get("/live/account")
def live_account(request: Request) -> dict[str, Any]:
    """Read-only account snapshot + account-level risk state (403 until armed)."""
    runtime = _state(request)
    reason = runtime.live.blocking_reason()
    if reason:
        raise HTTPException(status_code=403, detail=reason)
    snapshot = runtime.live.fetch_account()
    state = runtime.live.refresh_risk_state(snapshot, storage=runtime.storage)
    return {
        "account": snapshot.to_dict(),
        "risk_state": state.to_dict(),
        "heartbeat": runtime.storage.latest_live_heartbeat(),
    }


@router.post("/live/order")
def live_order(request: Request, payload: LiveOrderPayload) -> dict[str, Any]:
    """Place a real order - only reachable when every safety switch is on.

    ``LiveBroker`` requires all of: ``execution.live_trading_enabled`` true,
    ``AXIOM_ENABLE_LIVE=true`` in the environment, ``execution.mode == "live"``
    and exchange credentials present.  Missing any one returns 403 with the
    concrete reason, so the endpoint is safe to expose.

    Opening orders (``reduce_only`` false) additionally pass the same
    ``RiskManager`` limits the paper desk uses (per-trade risk budget, max open
    positions, exposure cap, daily-loss / drawdown breaker) against the real
    exchange account; a rejected order is audited and returns HTTP 409.
    Closing orders always pass, even with the breaker armed.
    """
    runtime = _state(request)
    reason = runtime.live.blocking_reason()
    if reason:
        raise HTTPException(status_code=403, detail=reason)
    from ..execution.live import LiveOrderRequest

    order = LiveOrderRequest(
        symbol=payload.symbol,
        side=payload.side,
        quantity=payload.quantity,
        order_type=payload.order_type,
        price=payload.price,
        take_profit=payload.take_profit,
        stop_loss=payload.stop_loss,
        reduce_only=payload.reduce_only,
        strategy=payload.strategy,
        client_order_id=payload.client_order_id,
    )
    if not order.reduce_only:
        verdict = runtime.live.account_gate(order, storage=runtime.storage)
        if not verdict.approved:
            runtime.storage.audit(
                "live_order_risk_rejected",
                str({"request": order.to_dict(), "verdict": verdict.to_dict()}),
                utc_now_ms(),
            )
            raise HTTPException(
                status_code=409,
                detail={"message": "风控拒绝：" + "；".join(verdict.reasons), "verdict": verdict.to_dict()},
            )
    result = runtime.live.place_order(order)
    runtime.storage.audit("live_order", str(result.to_dict()), utc_now_ms())
    return result.to_dict()


@router.post("/live/cancel-all")
def live_cancel_all(request: Request, symbol: str = "") -> dict[str, Any]:
    """Emergency: cancel every resting order (403 until the channel is armed)."""
    runtime = _state(request)
    reason = runtime.live.blocking_reason()
    if reason:
        raise HTTPException(status_code=403, detail=reason)
    response = runtime.live.cancel_all_orders(symbol)
    runtime.storage.audit("live_cancel_all", str({"symbol": symbol, "response": response}), utc_now_ms())
    return {"ok": True, "symbol": symbol, "response": response}


@router.post("/live/flatten")
def live_flatten(request: Request) -> dict[str, Any]:
    """Emergency: flatten every open position (403 until the channel is armed)."""
    runtime = _state(request)
    reason = runtime.live.blocking_reason()
    if reason:
        raise HTTPException(status_code=403, detail=reason)
    results = runtime.live.close_all_positions()
    payload = [item.to_dict() for item in results]
    runtime.storage.audit("live_flatten", str(payload), utc_now_ms())
    return {"ok": all(item.ok for item in results), "results": payload}


@router.get("/live/heartbeats")
def live_heartbeats(request: Request, limit: int = 50) -> dict[str, Any]:
    """Recent persisted live heartbeat / equity snapshots (no gate needed: read-only)."""
    runtime = _state(request)
    limit = max(1, min(int(limit), 500))
    return {"heartbeats": runtime.storage.list_live_heartbeats(limit=limit)}


@router.post("/tv/webhook", response_model=WebhookResponse)
async def tradingview_webhook(request: Request) -> WebhookResponse:
    """Receive a TradingView alert and record it as an internal signal event.

    Hard constraints imposed by TradingView (see
    https://www.tradingview.com/support/solutions/43000529348-how-to-configure-webhook-alerts/):
    the request must complete within **three seconds**, custom headers and
    request signatures are **not** supported, only POST is used, and alerts
    are re-delivered up to three times (5 s apart) on 5xx responses.  The
    handler therefore never touches an exchange synchronously - it parses,
    de-duplicates and returns.
    """
    runtime = _state(request)
    expected = os.getenv("AXIOM_TV_WEBHOOK_SECRET", "").strip()
    received_at = utc_now_ms()

    allowed = [ip.strip() for ip in (os.getenv("AXIOM_TV_ALLOWED_IPS") or "").split(",") if ip.strip()]
    if allowed:
        forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        client_ip = forwarded or (request.client.host if request.client else "")
        if client_ip not in allowed:
            runtime.storage.audit("tv_webhook_blocked", f"ip={client_ip}", received_at)
            raise HTTPException(status_code=403, detail="来源 IP 不在白名单内。")

    raw = (await request.body()).decode("utf-8", errors="replace")
    payload = WebhookPayload.from_text(raw)

    if expected and payload.secret != expected:
        runtime.storage.audit("tv_webhook_rejected", "密钥不匹配", received_at)
        raise HTTPException(status_code=401, detail="Webhook 密钥校验失败。")

    if not runtime.allow_webhook(received_at):
        runtime.storage.audit("tv_webhook_ratelimited", "超过 15 条/3 分钟", received_at)
        raise HTTPException(status_code=429, detail="告警频率超过 15 条/3 分钟，已限流。")

    event_key = payload.event_key()
    if runtime.seen_webhook(event_key, received_at):
        return WebhookResponse(
            status="ok",
            received_at=ms_to_iso(received_at),
            signal_id=None,
            accepted=False,
            detail="重复告警已忽略（幂等去重）。",
        )

    event: dict[str, Any] = {
        "id": f"tv-{received_at}-{len(runtime.webhook_events) + 1}",
        "received_at": ms_to_iso(received_at),
        "symbol": payload.symbol or runtime.settings.trading.default_symbol,
        "timeframe": payload.timeframe or runtime.settings.trading.timeframe,
        "side": payload.side,
        "price": payload.price,
        "strategy": payload.strategy,
        "confidence": payload.confidence,
        "message": payload.message,
        "key": event_key,
    }
    runtime.webhook_events.append(event)
    del runtime.webhook_events[:-200]
    runtime.storage.audit("tv_webhook", str(event), received_at)

    # Hand the alert to AutoTrader (records it in /api/autotrade, and only places
    # a live order when every live hard-lock is open; never blocks >3s budget).
    detail = "已记录 TradingView 告警。"
    trader = getattr(runtime, "auto_trader", None)
    if trader is not None and hasattr(trader, "handle_webhook"):
        try:
            outcome = await asyncio.wait_for(
                asyncio.to_thread(trader.handle_webhook, event), timeout=2.2
            )
            if isinstance(outcome, dict) and outcome.get("detail"):
                detail = f"{detail} {outcome['detail']}"
        except Exception as exc:  # noqa: BLE001 - webhook must still respond <3s
            LOGGER.warning("AutoTrader webhook 处理未完成：%s", exc)

    return WebhookResponse(
        status="ok",
        received_at=ms_to_iso(received_at),
        signal_id=event["id"],
        accepted=True,
        detail=detail,
    )


@router.websocket("/ws/paper")
async def paper_stream(websocket: WebSocket) -> None:
    """Push paper-trading snapshots to subscribed clients."""
    runtime = websocket.app.state.runtime
    await websocket.accept()
    interval = 1.5
    try:
        while True:
            await websocket.send_json(runtime.paper_snapshot())
            await asyncio.sleep(interval)
    except WebSocketDisconnect:
        return
    except Exception:  # pragma: no cover - the socket simply closes
        return
