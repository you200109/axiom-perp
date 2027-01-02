"""In-process automatic trading scheduler (paper supervision + gated live loop).

Design & safety invariants
--------------------------
1. ``AXIOM_AUTOTRADE`` (default ``"1"``) starts one daemon scheduler thread from
   ``AppState.warmup()`` and stops it in ``AppState.shutdown()``.
2. Paper mode (``execution.mode != "live"`` **or** live hard locks closed):
   - AutoTrader **never** calls ``live.place_order`` and never injects synthetic
     orders into ``PaperDesk`` (PaperDesk's own ``_run`` thread owns paper fills,
     position management and risk limits).
   - AutoTrader supervises PaperDesk: when ``paper.auto_start`` is true and the
     desk thread is not running, it calls ``desk.start()`` automatically (with a
     short grace window after a manual ``/api/paper/stop`` so an explicit stop is
     honoured briefly before supervision resumes).  It also records paper desk
     diagnostics (last bar, signals, positions, kill-switch) so ``/api/autotrade``
     explains what the automation is doing and why no order fired.
3. Live signal loop runs **only** when *every* gate is simultaneously true:
   ``settings.execution.mode == "live"`` AND ``settings.execution.live_trading_enabled``
   AND env ``AXIOM_ENABLE_LIVE=true`` AND ``live.blocking_reason()`` returns ``""``
   (which additionally verifies API key/secret/passphrase).
   On each **new closed bar** only, it runs ``SMCEngine``, filters signals by
   ``min_confidence``, ``min_rr`` and ``enabled_strategies``, sizes through
   ``RiskManager`` + ``live.account_gate(order, storage=...)``, attaches TP/SL on a
   ``market`` order with a deterministic ``client_order_id``, and never processes
   the same ``(bar_ts, signal.id)`` twice.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import threading
from collections import deque
from typing import Any

from ..analysis.engine import SMCEngine
from ..config import live_trading_allowed
from ..risk.manager import RiskManager
from ..utils import ms_to_iso, timeframe_to_ms, utc_now_ms
from .live import LiveOrderRequest

LOGGER = logging.getLogger("axiom.auto_trader")

DEFAULT_POLL_SECONDS = 5.0
MANUAL_STOP_GRACE_SECONDS = 60.0
MAX_PROCESSED_KEYS = 4_000


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _clean_symbol(symbol: str) -> str:
    """``BTC/USDT:USDT`` -> ``BTCUSDT`` for readable order client ids."""
    base = (symbol or "BTC").split(":", 1)[0]
    return "".join(ch for ch in base if ch.isalnum()).upper() or "BTC"


def make_client_order_id(
    symbol: str,
    timeframe: str,
    bar_ts: int,
    side: str,
    *,
    okx: bool = False,
) -> str:
    """Deterministic, venue-valid clientOrderId for one (bar, side) decision.

    General venues: ``auto-<SYM>-<tf>-<bar_ts>-<side>`` (<=64 chars).
    OKX restricts clientOrderId to alphanumeric <=32 chars, so a stable hash of
    the exact same string is used (``auto`` + 24 hex chars = 28 chars).
    """
    raw = f"auto-{_clean_symbol(symbol)}-{timeframe}-{int(bar_ts)}-{side}"
    if okx:
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]
        return f"auto{digest}"
    return raw[:64]


class AutoTrader:
    """Resident scheduler owned by ``AppState``."""

    def __init__(self, runtime: Any, *, poll_seconds: float | None = None) -> None:
        self.runtime = runtime
        if poll_seconds is None:
            try:
                poll_seconds = float(os.getenv("AXIOM_AUTOTRADE_INTERVAL", DEFAULT_POLL_SECONDS))
            except (TypeError, ValueError):
                poll_seconds = DEFAULT_POLL_SECONDS
        self.poll_seconds = max(1.0, min(float(poll_seconds), 300.0))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._processed: set[tuple[int, str]] = set()
        self._processed_order: deque[tuple[int, str]] = deque()

        self.started_at: int | None = None
        self.last_cycle_at: int | None = None
        self.last_bar_ts: int | None = None
        self.last_signal: dict[str, Any] | None = None
        self.last_order: dict[str, Any] | None = None
        self.last_action: str = "初始化完成，等待首次调度。"
        self.last_no_trade_reason: str = ""
        self._bar_outcome_note: str = ""
        self.last_error: str | None = None
        self.signals_evaluated: int = 0
        self.orders_placed: int = 0
        self.orders_rejected: int = 0
        self.desk_restarts: int = 0
        self.last_manual_stop_at: int = 0
        self._paper_known_order_ids: set[str] = set()
        self._paper_initialized_orders = False
        self.recent_fills: deque[dict[str, Any]] = deque(maxlen=20)
        self.webhook_events: deque[dict[str, Any]] = deque(maxlen=50)
        self.last_webhook: dict[str, Any] | None = None
        self._live_positions_note: str = ""

    # ------------------------------------------------------------- env gates
    @staticmethod
    def enabled_by_env() -> bool:
        """``AXIOM_AUTOTRADE`` defaults to enabled (``"1"``)."""
        raw = os.getenv("AXIOM_AUTOTRADE", "1")
        return str(raw).strip().lower() not in {"0", "false", "no", "off"}

    @property
    def enabled(self) -> bool:
        return self.enabled_by_env()

    def _settings(self) -> Any:
        return getattr(self.runtime, "settings", None)

    def _live_broker(self) -> Any:
        return getattr(self.runtime, "live", None)

    def live_blocking_reason(self) -> str:
        """Full hard-gate reason (non-empty when live auto execution is forbidden)."""
        settings = self._settings()
        live = self._live_broker()
        if settings is None or live is None:
            return "运行时尚未初始化 settings / live。"
        mode = str(getattr(settings.execution, "mode", "paper")).lower()
        if mode != "live":
            return f"当前执行模式为 {mode}（非 live），仅运行模拟盘。"
        if not bool(getattr(settings.execution, "live_trading_enabled", False)):
            return "设置项 execution.live_trading_enabled 未开启。"
        if not _truthy(os.getenv("AXIOM_ENABLE_LIVE")):
            return "环境变量 AXIOM_ENABLE_LIVE 未开启（需要 1/true/yes）。"
        if not live_trading_allowed(settings):
            return "实盘硬开关未同时满足（live_trading_enabled + AXIOM_ENABLE_LIVE）。"
        try:
            reason = live.blocking_reason()
        except Exception as exc:  # noqa: BLE001
            return f"实盘通道状态检查失败：{exc}"
        if reason:
            return str(reason)
        return ""

    def live_active(self) -> bool:
        return not self.live_blocking_reason()

    # ------------------------------------------------------------- lifecycle
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def start(self) -> bool:
        """Start the background scheduler thread (no-op when disabled via env)."""
        if not self.enabled:
            with self._lock:
                self.last_action = "AXIOM_AUTOTRADE 已关闭，自动交易调度器未启动。"
            return False
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return True
            self._stop.clear()
            self.started_at = utc_now_ms()
            self._thread = threading.Thread(
                target=self._run, name="axiom-auto-trader", daemon=True
            )
            self._thread.start()
        LOGGER.info("AutoTrader 调度器已启动（poll=%.1fs）", self.poll_seconds)
        return True

    def stop(self) -> None:
        """Stop the scheduler thread (idempotent, never raises)."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3.0)
        self._thread = None

    def notify_manual_paper_stop(self) -> None:
        """Record an explicit user stop of PaperDesk so supervision pauses briefly."""
        with self._lock:
            self.last_manual_stop_at = utc_now_ms()
            self.last_action = "用户手动停止模拟盘，自动拉起将在短暂宽限期后恢复（或保持 paper.auto_start 策略）。"

    def _run(self) -> None:
        # Do an immediate first pass so paper desk supervision starts at once.
        while not self._stop.is_set():
            try:
                self.tick_once()
            except Exception as exc:  # noqa: BLE001 - scheduler must survive
                LOGGER.exception("AutoTrader tick failed")
                with self._lock:
                    self.last_error = f"{type(exc).__name__}: {exc}"
            self._stop.wait(self.poll_seconds)

    # ------------------------------------------------------------- main cycle
    def tick_once(self) -> dict[str, Any]:
        """Run one scheduler pass (synchronous; also used by tests)."""
        settings = self._settings()
        if settings is None:
            return self.status()
        if not self.enabled:
            with self._lock:
                self.last_cycle_at = utc_now_ms()
                self.last_no_trade_reason = "AXIOM_AUTOTRADE 未启用。"
            return self.status()

        blocking = self.live_blocking_reason()
        if blocking:
            # Paper / locked-live supervision path.  Never touches live orders.
            self._supervise_paper(settings, blocking)
        else:
            self._evaluate_live(settings)
        with self._lock:
            self.last_cycle_at = utc_now_ms()
            self.last_error = None
        return self.status()

    # ------------------------------------------------------------- paper mode
    def _paper_market(self, settings: Any) -> tuple[str, str]:
        symbol = (
            getattr(settings.paper, "symbol", "")
            or getattr(settings.trading, "default_symbol", "BTC/USDT:USDT")
        )
        timeframe = (
            getattr(settings.paper, "timeframe", "")
            or getattr(settings.trading, "timeframe", "15m")
        )
        return symbol, timeframe

    def _supervise_paper(self, settings: Any, blocking: str) -> None:
        desk = getattr(self.runtime, "desk", None)
        if desk is None:
            with self._lock:
                self.last_no_trade_reason = "PaperDesk 未初始化。"
            return
        running = bool(getattr(desk, "running", False))
        auto_start = bool(getattr(settings.paper, "auto_start", True))
        now = utc_now_ms()
        restarted = False
        if auto_start and not running:
            since_manual_stop = (now - self.last_manual_stop_at) / 1000.0 if self.last_manual_stop_at else 1e9
            if since_manual_stop >= MANUAL_STOP_GRACE_SECONDS or self.last_manual_stop_at == 0:
                try:
                    desk.start()
                    restarted = True
                    running = bool(getattr(desk, "running", True))
                    with self._lock:
                        self.desk_restarts += 1
                        self.last_action = "检测到模拟盘未运行，已自动启动 PaperDesk。"
                        LOGGER.info("AutoTrader 自动拉起 PaperDesk")
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("AutoTrader 启动 PaperDesk 失败: %s", exc)
                    with self._lock:
                        self.last_no_trade_reason = f"自动启动模拟盘失败：{exc}"

        try:
            snap = desk.snapshot()
        except Exception:  # noqa: BLE001
            snap = {}

        with self._lock:
            if isinstance(snap, dict):
                self.last_bar_ts = snap.get("last_bar_ts") or self.last_bar_ts
                last_bar = snap.get("last_bar")
                if isinstance(last_bar, dict):
                    self.last_signal = {
                        "mode": "paper",
                        "source": "paper_desk",
                        "bar_ts": last_bar.get("ts") or snap.get("last_bar_ts"),
                        "signals": last_bar.get("signals"),
                        "passed": last_bar.get("passed"),
                        "best": last_bar.get("best"),
                    }
                risk = snap.get("risk") or {}
                warnings = list(snap.get("warnings") or [])
                if warnings:
                    self.last_no_trade_reason = str(warnings[0])
                elif risk.get("kill_switch"):
                    self.last_no_trade_reason = f"模拟盘风控熔断中：{risk.get('kill_reason') or '已触发熔断'}"
                elif not running:
                    self.last_no_trade_reason = (
                        "模拟盘处于停止状态（paper.auto_start=false 或刚手动停止），AutoTrader 仅监控不代下单。"
                    )
                elif len(snap.get("pending_signals") or []) > 0:
                    pending_count = len(snap.get("pending_signals") or [])
                    self.last_no_trade_reason = f"已有 {pending_count} 笔挂单等待下一根 K 线开盘成交。"
                else:
                    self.last_no_trade_reason = (
                        f"模拟盘自动运行中（由 PaperDesk 按新收盘 K 线执行，最新处理 bar={snap.get('last_bar_time') or '预热中'}）。"
                    )
                if not restarted and running:
                    self.last_action = "模拟盘自动运行正常（PaperDesk 自主执行信号，AutoTrader 持续监控守护）。"

            # Track new paper fills without consuming desk events (WebSocket uses drain_events).
            trades = snap.get("trades") if isinstance(snap, dict) else None
            if isinstance(trades, list):
                known: list[dict[str, Any]] = []
                for trade in trades[-20:]:
                    tid = str(trade.get("id") or trade.get("trade_id") or "")
                    if not tid:
                        continue
                    if not self._paper_initialized_orders:
                        self._paper_known_order_ids.add(tid)
                        continue
                    if tid not in self._paper_known_order_ids:
                        self._paper_known_order_ids.add(tid)
                        entry = {
                            "ts": trade.get("exit_time") or trade.get("entry_time") or utc_now_ms(),
                            "symbol": trade.get("symbol"),
                            "side": trade.get("side"),
                            "pnl": trade.get("pnl"),
                            "strategy": trade.get("strategy"),
                        }
                        self.recent_fills.appendleft(entry)
                        known.append(entry)
                self._paper_initialized_orders = True

    # ------------------------------------------------------------- live mode
    def _evaluate_live(self, settings: Any) -> None:
        live = self._live_broker()
        symbol, timeframe = self._paper_market(settings)
        try:
            frame = self.runtime.data.candles(symbol, timeframe, limit=720, force=True)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self.last_no_trade_reason = f"读取已收盘 K 线失败：{exc}"
            return
        if frame is None or getattr(frame, "empty", True):
            with self._lock:
                self.last_no_trade_reason = "行情数据为空，本周期不评估实盘信号。"
            return

        bar_ts = int(frame["ts"].iloc[-1])
        with self._lock:
            already_seen_bar = self.last_bar_ts == bar_ts
            self.last_bar_ts = bar_ts
        if already_seen_bar:
            with self._lock:
                note = self._bar_outcome_note
                self.last_no_trade_reason = (
                    f"{note}（bar {ms_to_iso(bar_ts)} 已处理，等待下一根 {timeframe} K 线收盘）。"
                    if note
                    else f"实盘已处理至最新收盘 bar {ms_to_iso(bar_ts)}，等待下一根 {timeframe} K 线收盘。"
                )
            return

        # Best-effort position guard: never pyramid blindly into an existing
        # position on the same symbol (no stop-amend API is exposed).
        held_symbols = self._live_open_symbols(live)

        engine = SMCEngine(settings.strategy)
        try:
            analysis = engine.run(frame, symbol, timeframe)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("实盘 SMC 计算失败")
            with self._lock:
                self.last_no_trade_reason = f"SMC 引擎计算失败：{exc}"
                self._bar_outcome_note = self.last_no_trade_reason
            return

        strategy_cfg = settings.strategy
        min_conf = float(strategy_cfg.min_confidence)
        min_rr = float(strategy_cfg.min_rr)
        enabled_strategies = {str(s).lower() for s in strategy_cfg.enabled_strategies}

        bar_signals = [
            sig
            for sig in analysis.signals
            if int(getattr(sig, "ts", 0)) == bar_ts
        ]
        bar_signals.sort(key=lambda s: float(getattr(s, "confidence", 0.0)), reverse=True)
        self.signals_evaluated += len(bar_signals)

        candidates: list[Any] = []
        drop_reasons: list[str] = []
        for sig in bar_signals:
            with self._lock:
                dedupe_key = (bar_ts, str(sig.id))
                if dedupe_key in self._processed:
                    continue
            reason = None
            if float(sig.confidence) < min_conf:
                reason = f"置信度 {sig.confidence:.1f} < min_confidence {min_conf:g}"
            elif float(sig.rr) + 1e-9 < min_rr:
                reason = f"盈亏比 {sig.rr:.2f} < min_rr {min_rr:g}"
            elif str(sig.strategy).lower() not in enabled_strategies:
                reason = f"策略 {sig.strategy} 未在 enabled_strategies 中启用"
            elif str(sig.side).lower() not in {"long", "short"}:
                reason = f"未知方向 {sig.side}"
            if reason:
                drop_reasons.append(reason)
                self._mark_processed(bar_ts, str(sig.id))
                continue
            candidates.append(sig)

        with self._lock:
            if bar_signals:
                best = bar_signals[0]
                self.last_signal = {
                    "mode": "live",
                    "id": best.id,
                    "bar_ts": bar_ts,
                    "strategy": best.strategy,
                    "side": best.side,
                    "entry": best.entry,
                    "stop": best.stop,
                    "take_profit": best.take_profit,
                    "confidence": round(float(best.confidence), 2),
                    "rr": round(float(best.rr), 3),
                    "candidates": len(candidates),
                    "total_on_bar": len(bar_signals),
                }

        if not bar_signals:
            with self._lock:
                self.last_no_trade_reason = f"新收盘 bar {ms_to_iso(bar_ts)} 无信号通过引擎内部门槛。"
                self._bar_outcome_note = "新收盘 bar 无信号通过引擎内部门槛"
            return
        if not candidates:
            with self._lock:
                self.last_no_trade_reason = "；".join(drop_reasons[:3]) or "信号未通过二次过滤。"
                self._bar_outcome_note = f"过滤掉 {len(bar_signals)} 条候选（未达置信度/盈亏比/启用策略要求）"
            return

        placed_any = False
        last_block_note = ""
        for sig in candidates:
            side_label = "long" if sig.side == "long" else "short"
            key_note = str(sig.id)
            if symbol in held_symbols:
                self._mark_processed(bar_ts, key_note)
                last_block_note = f"{symbol} 已有实盘持仓，保守不重复加仓（已有 TP/SL 保护，移动止损未改单）"
                with self._lock:
                    self.last_no_trade_reason = last_block_note
                    self._bar_outcome_note = last_block_note
                continue
            order, reject_reason = self._build_live_order(
                settings,
                live,
                symbol=symbol,
                timeframe=timeframe,
                side=side_label,
                entry=float(sig.entry),
                stop=float(sig.stop),
                take_profit=float(sig.take_profit),
                strategy=str(sig.strategy),
                bar_ts=bar_ts,
            )
            self._mark_processed(bar_ts, key_note)
            if order is None:
                last_block_note = reject_reason
                with self._lock:
                    self.last_no_trade_reason = reject_reason
                    self._bar_outcome_note = reject_reason
                    self.orders_rejected += 1
                    self.last_order = {
                        "ts": utc_now_ms(),
                        "ok": False,
                        "status": "risk_rejected",
                        "reason": reject_reason,
                        "symbol": symbol,
                        "side": "buy" if side_label == "long" else "sell",
                    }
                continue
            result = self._submit_live(live, order)
            if result.get("ok"):
                placed_any = True
                held_symbols.add(symbol)
                with self._lock:
                    self.last_no_trade_reason = ""
                    self._bar_outcome_note = f"已提交 {order.side} 实盘单（{order.strategy}）"
                    self.last_action = (
                        f"已自动提交实盘 {order.side} 单（{order.strategy}，数量 {order.quantity:g}，已带 TP/SL）。"
                    )
                break
            last_block_note = self.last_no_trade_reason
        if not placed_any and not self.last_no_trade_reason:
            last_block_note = "候选信号经风控/交易所检查后未成交，详见最近订单摘要。"
            with self._lock:
                self.last_no_trade_reason = last_block_note
                self._bar_outcome_note = last_block_note

    def _live_open_symbols(self, live: Any) -> set[str]:
        symbols: set[str] = set()
        fetch = getattr(live, "fetch_positions", None)
        if not callable(fetch):
            return symbols
        try:
            rows = fetch()
        except Exception as exc:  # noqa: BLE001 - cannot read positions => conservative
            LOGGER.warning("AutoTrader 读取实盘持仓失败（保守跳过加仓判断）: %s", exc)
            self._live_positions_note = f"读取持仓失败：{exc}"
            return symbols
        if not isinstance(rows, list):
            return symbols
        for row in rows:
            if not isinstance(row, dict):
                continue
            contracts = row.get("contracts")
            if contracts is None:
                contracts = row.get("positionAmt", row.get("amount", 0))
            try:
                size = abs(float(contracts or 0))
            except (TypeError, ValueError):
                size = 0.0
            if size <= 0:
                continue
            raw_sym = str(row.get("symbol") or row.get("instId") or "").upper()
            clean = raw_sym.replace("/", "").replace("-", "").replace("_", "").split(":")[0]
            for quote in ("USDT", "USDC", "USD"):
                if clean.endswith(quote) and len(clean) > len(quote):
                    clean = clean[: -len(quote)]
                    break
            if clean:
                symbols.add(f"{clean}/USDT:USDT")
        return symbols

    def _account_snapshot(self, live: Any, settings: Any) -> tuple[float, int, float]:
        """Best-effort (equity, open_positions, exposure); returns 0 equity on failure."""
        fetch = getattr(live, "fetch_account", None)
        if callable(fetch):
            try:
                acct = fetch()
                equity = float(getattr(acct, "equity", 0.0) or 0.0)
                if equity > 0 and math.isfinite(equity):
                    return (
                        equity,
                        int(getattr(acct, "open_positions", 0) or 0),
                        float(getattr(acct, "exposure", 0.0) or 0.0),
                    )
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("AutoTrader 读取实盘账户失败: %s", exc)
        risk_state_fn = getattr(live, "risk_state", None)
        if callable(risk_state_fn):
            try:
                state = risk_state_fn()
                equity = float(getattr(state, "equity", 0.0) or 0.0)
                if equity > 0 and math.isfinite(equity):
                    return (
                        equity,
                        int(getattr(state, "open_positions", 0) or 0),
                        float(getattr(state, "exposure", 0.0) or 0.0),
                    )
            except Exception:  # noqa: BLE001
                pass
        # Never size on guessed equity when account fetch failed: refuse to open.
        return 0.0, 0, 0.0

    def _build_live_order(
        self,
        settings: Any,
        live: Any,
        *,
        symbol: str,
        timeframe: str,
        side: str,
        entry: float,
        stop: float,
        take_profit: float,
        strategy: str,
        bar_ts: int,
    ) -> tuple[LiveOrderRequest | None, str]:
        equity, open_positions, exposure = self._account_snapshot(live, settings)
        if equity <= 0:
            return None, "无法读取实盘账户有效权益，风控拒绝开仓。"

        spec = None
        spec_fn = getattr(live, "spec_for", None)
        if callable(spec_fn):
            try:
                spec = spec_fn(symbol)
            except Exception:  # noqa: BLE001
                spec = None
        risk_state_fn = getattr(live, "risk_state", None)
        kill_switch = False
        kill_reason = ""
        if callable(risk_state_fn):
            try:
                st = risk_state_fn()
                kill_switch = bool(getattr(st, "kill_switch", False))
                kill_reason = str(getattr(st, "kill_reason", "") or "")
            except Exception:  # noqa: BLE001
                pass

        risk = RiskManager(settings, spec if not self._spec_uses_contracts(spec) else None)
        decision = risk.evaluate(
            equity=equity,
            entry=entry,
            stop=stop,
            side=side,
            leverage=float(settings.trading.max_leverage),
            open_positions=open_positions,
            exposure=exposure,
            kill_switch=kill_switch,
            kill_reason=kill_reason,
            reward_risk=abs(take_profit - entry) / max(1e-12, abs(entry - stop)),
        )
        if not decision.approved or decision.quantity <= 0:
            return None, "风控拒绝：" + "；".join(decision.reasons or ["未通过 RiskManager 检查"])

        quantity = self._to_order_quantity(spec, live, float(decision.quantity))
        if quantity <= 0:
            return None, "风控计算出的下单量低于交易所最小下单步长。"

        client_order_id = make_client_order_id(
            symbol,
            timeframe,
            bar_ts,
            side,
            okx=bool(getattr(live, "is_okx", False)),
        )
        order = LiveOrderRequest(
            symbol=symbol,
            side="buy" if side == "long" else "sell",
            quantity=quantity,
            order_type="market",
            price=float(entry),
            take_profit=float(take_profit),
            stop_loss=float(stop),
            reduce_only=False,
            strategy=str(strategy),
            client_order_id=client_order_id,
        )

        gate = getattr(live, "account_gate", None)
        if callable(gate):
            try:
                verdict = gate(order, storage=getattr(self.runtime, "storage", None))
            except Exception as exc:  # noqa: BLE001
                return None, f"实盘风控检查异常，拒绝开仓：{exc}"
            if not getattr(verdict, "approved", False):
                reasons = list(getattr(verdict, "reasons", []) or ["未通过 account_gate"])
                return None, "风控拒绝：" + "；".join(str(r) for r in reasons)
            allowed_qty = getattr(verdict, "allowed_quantity", None)
            cs = self._contract_size(spec)
            if isinstance(allowed_qty, (int, float)) and allowed_qty > 0 and cs != 1.0:
                max_order_qty = float(allowed_qty) / cs
                if quantity > max_order_qty > 0:
                    order.quantity = self._to_order_quantity(spec, live, float(allowed_qty))
        return order, ""

    @staticmethod
    def _spec_uses_contracts(spec: Any) -> bool:
        extra = getattr(spec, "extra", None)
        if isinstance(extra, dict) and float(extra.get("contract_size") or 0.0) > 0:
            return True
        return False

    @staticmethod
    def _contract_size(spec: Any) -> float:
        extra = getattr(spec, "extra", None)
        if isinstance(extra, dict):
            try:
                cs = float(extra.get("contract_size") or 0.0)
                if cs > 0:
                    return cs
            except (TypeError, ValueError):
                pass
        return 1.0

    def _to_order_quantity(self, spec: Any, live: Any, base_qty: float) -> float:
        """Convert RiskManager base-currency quantity to venue order units."""
        cs = self._contract_size(spec)
        if cs <= 0:
            cs = 1.0
        qty = base_qty / cs
        step = float(getattr(spec, "step_size", 0.0) or 0.0) if spec is not None else 0.0
        if step > 0:
            steps = math.floor(qty / step + 1e-9)
            qty = round(steps * step, 12)
        if qty <= 0 and base_qty > 0:
            # Fall back to LiveBroker's own spec quantizer when available.
            quantize = getattr(spec, "quantize_qty", None) if spec is not None else None
            if callable(quantize):
                try:
                    return max(0.0, float(quantize(base_qty if cs == 1.0 else base_qty / cs)))
                except Exception:  # noqa: BLE001
                    pass
        return round(max(0.0, qty), 12)

    def _submit_live(self, live: Any, order: LiveOrderRequest) -> dict[str, Any]:
        # Re-verify hard locks immediately before sending anything.
        if self.live_blocking_reason():
            summary = {
                "ts": utc_now_ms(),
                "ok": False,
                "status": "blocked",
                "reason": self.live_blocking_reason(),
                "client_order_id": order.client_order_id,
            }
            with self._lock:
                self.last_order = summary
            return summary
        try:
            raw = live.place_order(order)
        except Exception as exc:  # noqa: BLE001
            summary = {
                "ts": utc_now_ms(),
                "ok": False,
                "status": "error",
                "reason": f"{type(exc).__name__}: {exc}",
                "client_order_id": order.client_order_id,
            }
            with self._lock:
                self.last_order = summary
                self.orders_rejected += 1
            return summary

        summary = raw.to_dict() if hasattr(raw, "to_dict") else dict(raw) if isinstance(raw, dict) else {"ok": bool(raw), "status": str(raw)}
        summary["ts"] = utc_now_ms()
        summary["client_order_id"] = summary.get("client_order_id") or order.client_order_id
        with self._lock:
            self.last_order = summary
            if summary.get("ok"):
                self.orders_placed += 1
            else:
                self.orders_rejected += 1
                self.last_no_trade_reason = f"交易所未成交：{summary.get('reason') or summary.get('status')}"
        storage = getattr(self.runtime, "storage", None)
        if storage is not None:
            try:
                storage.audit(
                    "auto_live_order",
                    str({"request": order.to_dict(), "result": summary}),
                    utc_now_ms(),
                )
            except Exception:  # pragma: no cover
                pass
        return summary

    def _mark_processed(self, bar_ts: int, signal_id: str) -> None:
        key = (int(bar_ts), str(signal_id))
        with self._lock:
            if key in self._processed:
                return
            self._processed.add(key)
            self._processed_order.append(key)
            while len(self._processed_order) > MAX_PROCESSED_KEYS:
                stale = self._processed_order.popleft()
                self._processed.discard(stale)

    # ------------------------------------------------------------- webhooks
    def handle_webhook(self, event: dict[str, Any]) -> dict[str, Any]:
        """Route an accepted TradingView alert into the automation layer.

        - Paper / locked-live: records the signal in AutoTrader's live status and
          audit trail.  ``PaperDesk`` has no external order-injection API and
          ``desk.py`` must not be modified, so it clearly reports
          ``paper_executed=False`` (no fake simulated fill is invented).
        - Fully unlocked live mode: sizes with ATR-based SL / ``target_rr`` TP and
          routes through ``_submit_live`` (risk gate + hard locks still apply).
        """
        side_raw = str(event.get("side") or "").strip().lower()
        if side_raw in {"long", "buy", "1", "up"}:
            side = "long"
        elif side_raw in {"short", "sell", "-1", "down"}:
            side = "short"
        else:
            side = ""

        record = {
            "id": event.get("id"),
            "received_at": utc_now_ms(),
            "symbol": event.get("symbol"),
            "timeframe": event.get("timeframe"),
            "side": event.get("side"),
            "price": event.get("price"),
            "strategy": event.get("strategy") or "webhook",
            "confidence": event.get("confidence"),
            "mode": "live" if self.live_active() else "paper",
            "paper_executed": False,
            "live_executed": False,
            "action": "",
        }

        if not side:
            record["action"] = "ignored_unknown_side"
            with self._lock:
                self.last_webhook = record
                self.webhook_events.appendleft(record)
            return record

        if not self.live_active():
            record["action"] = "recorded_only_paper"
            record["detail"] = (
                "当前为模拟盘/未解锁实盘模式：TradingView 信号已接入 AutoTrader 监控并记录；"
                "PaperDesk 仅按本地 SMC 新收盘 K 线信号自动开平仓（不支持外部告警直接注入模拟仓位），"
                "本次告警未产生额外模拟成交，实盘通道保持锁定未下单。"
            )
            with self._lock:
                self.last_webhook = record
                self.webhook_events.appendleft(record)
                self.last_action = f"收到 TradingView {side_raw} 告警（{event.get('symbol') or '默认标的'}），已记录（模拟盘由本地信号驱动）。"
            return record

        # Live unlocked path: compute ATR bracket from recent closed candles.
        settings = self._settings()
        symbol = event.get("symbol") or self._paper_market(settings)[0]
        timeframe = event.get("timeframe") or self._paper_market(settings)[1]
        try:
            frame = self.runtime.data.candles(symbol, timeframe, limit=200, force=False)
        except Exception as exc:  # noqa: BLE001
            record["action"] = "rejected_no_market_data"
            record["detail"] = f"无法读取行情计算止损：{exc}"
            with self._lock:
                self.last_webhook = record
                self.webhook_events.appendleft(record)
            return record
        if frame is None or len(frame) < 20:
            record["action"] = "rejected_insufficient_candles"
            with self._lock:
                self.last_webhook = record
                self.webhook_events.appendleft(record)
            return record

        highs = frame["high"].astype(float).tail(15).tolist()
        lows = frame["low"].astype(float).tail(15).tolist()
        closes = frame["close"].astype(float).tail(15).tolist()
        trs = []
        for i in range(1, len(closes)):
            trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
        atr = sum(trs) / len(trs) if trs else 0.0
        entry = float(event.get("price") or closes[-1] or 0.0)
        if entry <= 0 or atr <= 0:
            record["action"] = "rejected_invalid_price"
            with self._lock:
                self.last_webhook = record
                self.webhook_events.appendleft(record)
            return record
        stop_dist = atr * 1.5
        target_rr = max(float(settings.strategy.target_rr), float(settings.strategy.min_rr), 1.0)
        stop = entry - stop_dist if side == "long" else entry + stop_dist
        tp = entry + stop_dist * target_rr if side == "long" else entry - stop_dist * target_rr
        bar_ts = int(frame["ts"].iloc[-1])
        # Use webhook event id as idempotency anchor (deduped in _mark_processed).
        client_seed = int(hashlib.sha1(str(event.get("id")).encode("utf-8")).hexdigest()[:12], 16)
        order, reject_reason = self._build_live_order(
            settings,
            self._live_broker(),
            symbol=symbol,
            timeframe=str(timeframe),
            side=side,
            entry=entry,
            stop=stop,
            take_profit=tp,
            strategy=f"tv-{record['strategy']}"[:32],
            bar_ts=bar_ts,
        )
        if order is not None:
            order.client_order_id = make_client_order_id(
                symbol, str(timeframe), client_seed, side, okx=bool(getattr(self._live_broker(), "is_okx", False))
            )
        if order is None:
            record["action"] = "live_risk_rejected"
            record["detail"] = reject_reason
        else:
            res = self._submit_live(self._live_broker(), order)
            record["live_executed"] = bool(res.get("ok"))
            record["action"] = "live_order_submitted" if res.get("ok") else "live_order_failed"
            record["detail"] = res.get("reason") or res.get("status")
            record["order"] = res
        with self._lock:
            self.last_webhook = record
            self.webhook_events.appendleft(record)
        return record

    # ------------------------------------------------------------- reporting
    def status(self) -> dict[str, Any]:
        """Full status payload for ``GET /api/autotrade`` (never raises)."""
        settings = self._settings()
        mode = str(getattr(getattr(settings, "execution", None), "mode", "paper"))
        blocking = self.live_blocking_reason()
        live_active = not blocking
        enabled = self.enabled
        symbol, timeframe = (
            self._paper_market(settings)
            if settings is not None
            else ("BTC/USDT:USDT", "15m")
        )
        desk = getattr(self.runtime, "desk", None)
        paper_running = bool(getattr(desk, "running", False))
        with self._lock:
            return {
                "enabled": enabled,
                "running": self.running,
                "mode": mode,
                "current_mode": "live" if live_active else "paper",
                "live_active": live_active,
                "blocking_reason": blocking,
                "symbol": symbol,
                "timeframe": timeframe,
                "poll_seconds": self.poll_seconds,
                "started_at": ms_to_iso(self.started_at) if self.started_at else None,
                "last_cycle_at": ms_to_iso(self.last_cycle_at) if self.last_cycle_at else None,
                "last_bar_ts": self.last_bar_ts,
                "last_bar_time": ms_to_iso(self.last_bar_ts) if self.last_bar_ts else None,
                "last_signal": self.last_signal,
                "last_order": self.last_order,
                "last_action": self.last_action,
                "last_no_trade_reason": self.last_no_trade_reason,
                "last_error": self.last_error,
                "paper_running": paper_running,
                "paper_auto_start": bool(getattr(getattr(settings, "paper", None), "auto_start", True)),
                "desk_restarts": self.desk_restarts,
                "signals_evaluated": self.signals_evaluated,
                "orders_placed": self.orders_placed,
                "orders_rejected": self.orders_rejected,
                "recent_paper_fills": list(self.recent_fills),
                "last_webhook": self.last_webhook,
                "recent_webhooks": list(self.webhook_events)[:10],
                "webhook_note": (
                    "模拟盘模式下 TradingView 告警由 AutoTrader 记录与展示，实际自动开平仓由 PaperDesk 按本地 SMC 新收盘信号执行；"
                    "仅当全部实盘硬锁解锁后才直接路由 webhook 到实盘下单。"
                    if not live_active
                    else "实盘已解锁：TradingView 告警在满足风控时自动下单。"
                ),
            }
