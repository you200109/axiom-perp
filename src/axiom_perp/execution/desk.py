"""The paper trading desk.

The desk consumes the same candle stream, the same analysis engine and the same risk
manager as the backtester. It only differs in where the candles come from: a live poll
instead of a historical frame.
"""

from __future__ import annotations
import logging
import threading
import time
from typing import Any

import pandas as pd

from ..analysis.engine import SMCEngine
from ..config import Settings
from ..data.models import InstrumentSpec
from ..data.service import MarketDataService
from ..risk.manager import AccountState, RiskManager
from ..utils import ms_to_iso, utc_now_ms
from .ledger import ExecutionCosts, Ledger

LOGGER = logging.getLogger(__name__)


class PaperDesk:
    """A self-contained simulated trading desk."""

    def __init__(
        self,
        settings: Settings,
        data_service: MarketDataService,
        spec: InstrumentSpec | None = None,
    ) -> None:
        self.settings = settings
        self.data = data_service
        self.spec = spec
        self.risk = RiskManager(settings, spec)
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False
        self._last_index = -1
        self._pending: list[Any] = []
        self._events: list[dict[str, Any]] = []
        self._analysis_cache: tuple[tuple[int, int], Any] | None = None
        self._ledger = self._fresh_ledger()
        self._state = AccountState(
            balance=self._ledger.balance,
            equity=self._ledger.balance,
            peak_equity=self._ledger.balance,
            day_start_equity=self._ledger.balance,
        )
        self._updated_at = utc_now_ms()
        self._symbol_override: str | None = None
        self._timeframe_override: str | None = None
        self._current_symbol: str = self.settings.paper.symbol or self.settings.trading.default_symbol

    def set_market(self, symbol: str, timeframe: str) -> None:
        """Switch the market watched by the paper desk (re-adopts history on next tick)."""
        with self._lock:
            changed = (
                (self._symbol_override or self.settings.paper.symbol) != symbol
                or (self._timeframe_override or self.settings.paper.timeframe) != timeframe
            )
            self._symbol_override = symbol or None
            self._timeframe_override = timeframe or None
            self.settings.paper.symbol = symbol or self.settings.paper.symbol
            self.settings.paper.timeframe = timeframe or self.settings.paper.timeframe
            self._current_symbol = (
                self._symbol_override
                or self.settings.paper.symbol
                or self.settings.trading.default_symbol
            )
            if changed:
                if self._ledger.open_positions == 0:
                    self._last_index = -1
                    self._pending.clear()
                for position in self._ledger.open_list():
                    position.symbol = self._current_symbol

    # ------------------------------------------------------------- lifecycle
    def _fresh_ledger(self) -> Ledger:
        execution = self.settings.execution
        costs = ExecutionCosts(
            fee_bps=execution.fee_bps,
            slippage_bps=execution.slippage_bps,
            funding_rate_bps=execution.funding_rate_bps,
            funding_interval_bars=max(1, int(execution.funding_interval_bars)),
        )
        return Ledger(execution.starting_equity, costs)

    def start(self) -> None:
        """Start the background loop (idempotent)."""
        with self._lock:
            if self._running:
                return
            self._running = True
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run, name="paper-desk", daemon=True
            )
            self._thread.start()
        self._emit("engine", {"status": "started"})

    def stop(self) -> None:
        """Stop the background loop."""
        with self._lock:
            self._running = False
            self._stop_event.set()
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)
        self._emit("engine", {"status": "stopped"})

    def reset(self) -> None:
        """Flatten the book and restore the starting equity."""
        with self._lock:
            self._ledger = self._fresh_ledger()
            self._state = AccountState(
                balance=self._ledger.balance,
                equity=self._ledger.balance,
                peak_equity=self._ledger.balance,
                day_start_equity=self._ledger.balance,
            )
            self._pending.clear()
            self._last_index = -1
            self._analysis_cache = None
            self._updated_at = utc_now_ms()
        self._emit("engine", {"status": "reset"})

    @property
    def running(self) -> bool:
        return self._running

    # ------------------------------------------------------------------ loop
    def _run(self) -> None:
        interval = max(2.0, float(self.settings.paper.tick_seconds))
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception as exc:  # pragma: no cover - defensive
                LOGGER.exception("paper desk tick failed")
                self._emit("error", {"message": str(exc)})
            self._stop_event.wait(interval)

    def tick(self) -> None:
        """Process any new bars. Safe to call manually (used by the tests)."""
        symbol = self._symbol_override or self.settings.paper.symbol or self.settings.trading.default_symbol
        timeframe = self._timeframe_override or self.settings.paper.timeframe or self.settings.trading.timeframe
        frame = self.data.candles(symbol, timeframe, limit=720)
        if frame is None or frame.empty:
            return
        analysis = self._analysis(frame, symbol, timeframe)
        with self._lock:
            self._current_symbol = symbol
            self._process(frame, analysis)
            self._updated_at = utc_now_ms()

    def _analysis(self, frame: pd.DataFrame, symbol: str, timeframe: str) -> Any:
        key = (len(frame), int(frame["ts"].iloc[-1]), symbol, timeframe)
        if self._analysis_cache is not None and self._analysis_cache[0] == key:
            return self._analysis_cache[1]
        engine = SMCEngine(self.settings.strategy)
        result = engine.run(frame, symbol, timeframe)
        self._analysis_cache = (key, result)
        return result

    def _process(self, frame: pd.DataFrame, analysis: Any) -> None:
        total = len(frame)
        if self._last_index < 0:
            # First tick: adopt the history without trading it.
            self._last_index = total - 1
            self._ledger.mark_to_market(float(frame["close"].iloc[-1]))
            self._sync_state()
            return

        opens = frame["open"].to_numpy(dtype="float64")
        highs = frame["high"].to_numpy(dtype="float64")
        lows = frame["low"].to_numpy(dtype="float64")
        closes = frame["close"].to_numpy(dtype="float64")
        timestamps = frame["ts"].to_numpy(dtype="int64")
        signals_by_index: dict[int, list[Any]] = {}
        for signal in analysis.signals:
            signals_by_index.setdefault(signal.index, []).append(signal)

        for index in range(self._last_index + 1, total):
            ts = int(timestamps[index])
            bar_open = float(opens[index])
            bar_high = float(highs[index])
            bar_low = float(lows[index])
            bar_close = float(closes[index])

            # 1) Fill the orders queued on the previous bar.
            for signal in self._pending:
                if self._ledger.open_positions >= self.settings.trading.max_open_positions:
                    continue
                decision = self.risk.evaluate(
                    equity=self._ledger.equity,
                    entry=bar_open,
                    stop=signal.stop,
                    side=signal.side,
                    leverage=self.settings.trading.max_leverage,
                    open_positions=self._ledger.open_positions,
                    exposure=self._ledger.exposure,
                    kill_switch=self._state.kill_switch,
                    kill_reason=self._state.kill_reason,
                    reward_risk=signal.rr,
                )
                if not decision.approved:
                    self._emit(
                        "risk",
                        {
                            "signal_id": signal.id,
                            "approved": False,
                            "reasons": decision.reasons,
                        },
                    )
                    continue
                slip = self.settings.execution.slippage_bps / 10_000.0
                fill = (
                    bar_open * (1.0 + slip)
                    if signal.side == "long"
                    else bar_open * (1.0 - slip)
                )
                position = self._ledger.open_position(
                    symbol=self._current_symbol,
                    side=signal.side,
                    quantity=decision.quantity,
                    entry_price=fill,
                    stop_price=signal.stop,
                    take_profit=signal.take_profit,
                    strategy=signal.strategy,
                    ts=ts,
                    leverage=self.settings.trading.max_leverage,
                    margin=decision.margin,
                    risk_amount=decision.risk_amount,
                    entry_index=index,
                    signal_id=signal.id,
                    confidence=signal.confidence,
                    reasons=list(signal.reasons),
                )
                self._emit(
                    "fill",
                    {
                        "position_id": position.id,
                        "side": position.side,
                        "quantity": position.quantity,
                        "price": position.entry_price,
                        "strategy": position.strategy,
                        "signal_id": signal.id,
                    },
                )
            self._pending.clear()

            # 2) Manage open positions with this bar's range.
            for position in list(self._ledger.positions.values()):
                direction = position.direction
                stop_hit = (
                    bar_low <= position.current_stop
                    if direction > 0
                    else bar_high >= position.current_stop
                )
                target_hit = (
                    bar_high >= position.take_profit
                    if direction > 0
                    else bar_low <= position.take_profit
                )
                liquidation = position.liquidation_price(
                    self._ledger.costs.maintenance_margin_rate
                )
                liquid_hit = (
                    bar_low <= liquidation
                    if direction > 0
                    else bar_high >= liquidation
                )
                closed = False
                exit_slip = self.settings.execution.slippage_bps / 10_000.0
                if liquid_hit:
                    closed = True
                    liq_ref = min(bar_open, liquidation) if direction > 0 else max(bar_open, liquidation)
                    self._close(position.id, liq_ref, ts, "liquidation", index)
                elif stop_hit:
                    closed = True
                    stop_ref = min(bar_open, position.current_stop) if direction > 0 else max(bar_open, position.current_stop)
                    stop_fill = stop_ref * (1.0 - exit_slip) if direction > 0 else stop_ref * (1.0 + exit_slip)
                    self._close(position.id, stop_fill, ts, "stop", index)
                elif target_hit:
                    closed = True
                    self._close(position.id, position.take_profit, ts, "target", index)
                if closed:
                    continue
                risk_distance = position.risk_distance
                if risk_distance > 0:
                    move = self.settings.strategy.break_even_after_r * risk_distance
                    favorable = (
                        position.unrealized_pnl(bar_high)
                        if direction > 0
                        else position.unrealized_pnl(bar_low)
                    )
                    if favorable >= position.quantity * move:
                        if direction > 0:
                            position.current_stop = max(
                                position.current_stop, position.entry_price
                            )
                        else:
                            position.current_stop = min(
                                position.current_stop, position.entry_price
                            )
                held = index - max(position.entry_index, 0)
                if (
                    self.settings.strategy.max_hold_bars > 0
                    and held >= self.settings.strategy.max_hold_bars
                ):
                    time_fill = (
                        bar_close * (1.0 - exit_slip)
                        if direction > 0
                        else bar_close * (1.0 + exit_slip)
                    )
                    self._close(position.id, time_fill, ts, "time_stop", index)

            # 2b) Funding settlement on a fixed bar cadence, mirroring the backtester.
            interval = max(1, int(self.settings.execution.funding_interval_bars))
            if (index + 1) % interval == 0:
                self._ledger.apply_funding(ts)

            # 3) Mark to market and snapshot the equity curve.
            self._ledger.mark_to_market(bar_close)
            self._ledger.snapshot(ts)
            self._sync_state()

            # 4) Queue the signals produced on this bar.
            for signal in signals_by_index.get(index, []):
                if signal.confidence < self.settings.strategy.min_confidence:
                    continue
                if signal.rr < self.settings.strategy.min_rr:
                    continue
                if signal.strategy not in self.settings.strategy.enabled_strategies:
                    continue
                self._pending.append(signal)
                self._emit("signal", signal.to_dict())

        self._last_index = total - 1

    def _close(
        self,
        position_id: str,
        price: float,
        ts: int,
        reason: str,
        index: int,
    ) -> None:
        trade = self._ledger.close_position(
            position_id,
            price,
            ts,
            reason,
            bars_held=index - max(self._ledger.positions[position_id].entry_index, 0),
        )
        if trade is not None:
            self._emit("close", trade.to_dict())

    def _sync_state(self) -> None:
        state = self._state
        state.balance = self._ledger.balance
        state.equity = self._ledger.equity
        state.realized_pnl = self._ledger.realized_pnl
        state.unrealized_pnl = self._ledger.unrealized_pnl
        state.open_positions = self._ledger.open_positions
        state.exposure = self._ledger.exposure
        self.risk.evaluate_account(state)

    # ------------------------------------------------------------- reporting
    def _emit(self, kind: str, payload: dict[str, Any]) -> None:
        with self._lock:
            self._events.append({"kind": kind, "ts": utc_now_ms(), **payload})
            if len(self._events) > 500:
                del self._events[: len(self._events) - 500]

    def drain_events(self) -> list[dict[str, Any]]:
        """Return and clear the buffered events (used by the WebSocket bridge)."""
        with self._lock:
            events, self._events = self._events, []
        return events

    def snapshot(self) -> dict[str, Any]:
        """The paper state payload consumed by the UI."""
        with self._lock:
            positions = [
                {
                    "id": position.id,
                    "symbol": position.symbol,
                    "side": position.side,
                    "quantity": position.quantity,
                    "entry_price": position.entry_price,
                    "mark_price": position.mark_price,
                    "unrealized_pnl": round(position.unrealized_pnl(), 4),
                    "stop_price": position.current_stop,
                    "take_profit": position.take_profit,
                    "leverage": position.leverage,
                    "strategy": position.strategy,
                    "entry_time": position.entry_ts,
                    "r_multiple": round(position.r_multiple, 3),
                }
                for position in self._ledger.open_list()
            ]
            return {
                "running": self._running,
                "mode": "paper",
                "symbol": self._symbol_override or self.settings.paper.symbol,
                "timeframe": self._timeframe_override or self.settings.paper.timeframe,
                "balance": round(self._ledger.balance, 4),
                "equity": round(self._ledger.equity, 4),
                "unrealized_pnl": round(self._ledger.unrealized_pnl, 4),
                "realized_pnl": round(self._ledger.realized_pnl, 4),
                "positions": positions,
                "orders": [order.to_dict() for order in self._ledger.orders[-100:]],
                "trades": [trade.to_dict() for trade in self._ledger.trades[-100:]],
                "risk": {
                    "daily_pnl": round(self._state.daily_pnl, 4),
                    "daily_loss_limit_pct": self.settings.trading.daily_loss_limit_pct,
                    "drawdown_pct": round(self.risk.drawdown_pct(self._state), 4),
                    "exposure_pct": round(self.risk.exposure_pct(self._state), 4),
                    "kill_switch": self._state.kill_switch,
                    "kill_reason": self._state.kill_reason,
                    "risk_per_trade_pct": self.settings.trading.risk_per_trade_pct,
                    "max_leverage": self.settings.trading.max_leverage,
                },
                "updated_at": ms_to_iso(self._updated_at),
            }

