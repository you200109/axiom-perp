"""The paper trading desk.

The desk consumes the same candle stream, the same analysis engine and the same risk
manager as the backtester. It only differs in where the candles come from: a live poll
instead of a historical frame.
"""

from __future__ import annotations
import bisect
import logging
import threading
import time
from typing import Any

import pandas as pd

from ..analysis.engine import SMCEngine
from ..analysis.indicators import wilder_atr
from ..config import Settings
from ..data.models import InstrumentSpec
from ..data.service import MarketDataService
from ..risk.manager import AccountState, RiskManager
from ..utils import ms_to_iso, safe_div, timeframe_to_ms, utc_now_ms
from .ledger import ExecutionCosts, Ledger

MS_PER_DAY = 86_400_000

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
        # Cursor of the last bar already processed, kept as a timestamp because
        # the candle window is a rolling tail whose indices shift every bar.
        self._last_ts: int | None = None
        # UTC day (ts // 86_400_000) of the last processed bar; used to re-arm
        # the daily loss limit at the day boundary (mirrors BacktestEngine).
        self._current_day: int | None = None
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
                    self._last_ts = None
                    self._current_day = None
                    self._pending.clear()
                # Positions keep the symbol they were opened on: relabelling
                # them to the new market would falsify the trade history.
                # Switching markets with open positions is still unsafe (the
                # new market's prices would manage the old position) - callers
                # should flatten first.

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
            self._last_ts = None
            self._current_day = None
            self._analysis_cache = None
            self._updated_at = utc_now_ms()
        self._emit("engine", {"status": "reset"})

    def apply_settings(self, settings: Settings) -> None:
        """Adopt reloaded settings without discarding the paper account state.

        ``RiskManager`` and the ledger's cost model keep references created at
        construction time, so simply swapping ``desk.settings`` left them on
        the old configuration (stale risk limits, fees and funding rate).
        """
        with self._lock:
            self.settings = settings
            self.risk.settings = settings
            self._analysis_cache = None
            execution = settings.execution
            costs = self._ledger.costs
            costs.fee_bps = execution.fee_bps
            costs.slippage_bps = execution.slippage_bps
            costs.funding_rate_bps = execution.funding_rate_bps
            costs.funding_interval_bars = max(1, int(execution.funding_interval_bars))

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
            self._process(frame, analysis, timeframe)
            self._updated_at = utc_now_ms()

    def _analysis(self, frame: pd.DataFrame, symbol: str, timeframe: str) -> Any:
        key = (len(frame), int(frame["ts"].iloc[-1]), symbol, timeframe)
        if self._analysis_cache is not None and self._analysis_cache[0] == key:
            return self._analysis_cache[1]
        engine = SMCEngine(self.settings.strategy)
        result = engine.run(frame, symbol, timeframe)
        self._analysis_cache = (key, result)
        return result

    def _process(
        self, frame: pd.DataFrame, analysis: Any, timeframe: str | None = None
    ) -> None:
        total = len(frame)
        if total == 0:
            return
        opens = frame["open"].to_numpy(dtype="float64")
        highs = frame["high"].to_numpy(dtype="float64")
        lows = frame["low"].to_numpy(dtype="float64")
        closes = frame["close"].to_numpy(dtype="float64")
        timestamps = frame["ts"].to_numpy(dtype="int64")
        ts_list = [int(value) for value in timestamps]

        if self._last_ts is None:
            # First tick: adopt the history without trading it.
            self._last_ts = ts_list[-1]
            self._current_day = self._last_ts // MS_PER_DAY
            self._ledger.mark_to_market(float(closes[-1]))
            self._sync_state()
            return

        # ``candles(limit=720)`` returns a rolling tail: once the window is
        # full its length never changes, only its timestamps shift.  Locating
        # the next bar by frame index (the old ``_last_index`` cursor) stopped
        # at ``range(720, 720)`` and the desk silently never traded again, so
        # new bars are found by timestamp instead.
        start = bisect.bisect_right(ts_list, self._last_ts)
        if start >= total:
            return

        trailing_multiple = float(getattr(self.settings.strategy, "trailing_stop_atr", 0.0) or 0.0)
        atr_series = wilder_atr(highs, lows, closes, 14) if trailing_multiple > 0 else None
        signals_by_index: dict[int, list[Any]] = {}
        for signal in analysis.signals:
            signals_by_index.setdefault(signal.index, []).append(signal)
        if timeframe is None:
            timeframe = (
                self._timeframe_override
                or self.settings.paper.timeframe
                or self.settings.trading.timeframe
            )
        try:
            bar_ms = timeframe_to_ms(timeframe)
        except ValueError:  # pragma: no cover - defensive, timeframe comes from settings
            bar_ms = 0
        funding_interval = max(1, int(self.settings.execution.funding_interval_bars))

        for index in range(start, total):
            ts = int(timestamps[index])
            day_id = ts // MS_PER_DAY
            if day_id != self._current_day:
                self._current_day = day_id
                # Mirror BacktestEngine: a new UTC day re-arms the *daily* loss
                # limit against the equity at the day boundary, while the
                # max-drawdown breaker stays latched for the rest of the
                # account's life.  Without this the "daily" limit behaved as a
                # permanent cumulative-loss halt: one -3% day stopped the desk
                # for good.
                self._state.day_start_equity = self._ledger.equity
                if self._state.kill_switch and self._state.halt_kind == "daily":
                    self._state.kill_switch = False
                    self._state.kill_reason = ""
                    self._state.halt_kind = ""
            bar_open = float(opens[index])
            bar_high = float(highs[index])
            bar_low = float(lows[index])
            bar_close = float(closes[index])

            # 1) Fill the orders queued on the previous bar.
            for signal in self._pending:
                if self._ledger.open_positions >= self.settings.trading.max_open_positions:
                    continue
                # Size against the slipped fill price, exactly like
                # BacktestEngine (entry=fill): the stop distance that drives
                # the position size is measured from the price we pay.
                slip = self.settings.execution.slippage_bps / 10_000.0
                fill = (
                    bar_open * (1.0 + slip)
                    if signal.side == "long"
                    else bar_open * (1.0 - slip)
                )
                decision = self.risk.evaluate(
                    equity=self._ledger.equity,
                    entry=fill,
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
                    trailing_atr=float(atr_series[index]) if atr_series is not None and index < len(atr_series) else 0.0,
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
                held = self._bars_held(position, index, ts_list)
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
                    self._ledger.costs.maintenance_margin_rate,
                    cross=getattr(self.settings.trading, "margin_mode", "cross") == "cross",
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
                    self._close(position.id, liq_ref, ts, "liquidation", held)
                elif stop_hit:
                    closed = True
                    stop_ref = min(bar_open, position.current_stop) if direction > 0 else max(bar_open, position.current_stop)
                    stop_fill = stop_ref * (1.0 - exit_slip) if direction > 0 else stop_ref * (1.0 + exit_slip)
                    self._close(position.id, stop_fill, ts, "stop", held)
                elif target_hit:
                    closed = True
                    self._close(position.id, position.take_profit, ts, "target", held)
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
                if trailing_multiple > 0 and position.trailing_atr > 0:
                    best = position.max_favorable
                    if best <= 0 or (bar_high > best if direction > 0 else bar_low < best):
                        best = bar_high if direction > 0 else bar_low
                    position.max_favorable = best
                    position.advance_trailing(best, position.trailing_atr, trailing_multiple)
                if (
                    self.settings.strategy.max_hold_bars > 0
                    and held >= self.settings.strategy.max_hold_bars
                ):
                    time_fill = (
                        bar_close * (1.0 - exit_slip)
                        if direction > 0
                        else bar_close * (1.0 + exit_slip)
                    )
                    self._close(position.id, time_fill, ts, "time_stop", held)

            # 2b) Funding settlement on the exchange's 8h-style UTC cadence.
            # The old test ``(index + 1) % interval == 0`` used the frame index
            # of a rolling window: once the tail was full every new bar sat at
            # the same index (719 -> 720 % 32 != 0) and funding was never
            # charged again.  Align on absolute bar time instead so the
            # settlement lands on 00:00 / 08:00 / 16:00 UTC for 15m bars.
            if bar_ms > 0 and (ts // bar_ms) % funding_interval == 0:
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

        self._last_ts = ts_list[-1]

    @staticmethod
    def _bars_held(position: Any, index: int, timestamps: list[int]) -> int:
        """Bars between a position's entry bar and ``index`` in this window.

        ``entry_index`` was stored as an index into the frame at entry time,
        which no longer matches after the rolling window advances, so the
        entry bar is located by its timestamp (``entry_ts``) instead.
        """
        entry_ts = int(position.entry_ts)
        entry_index = bisect.bisect_left(timestamps, entry_ts)
        if entry_index >= len(timestamps) or timestamps[entry_index] != entry_ts:
            # Position predates the visible window: older than every bar on
            # screen, so counting from the window start is a lower bound.
            entry_index = 0
        return max(0, index - entry_index)

    def _close(
        self,
        position_id: str,
        price: float,
        ts: int,
        reason: str,
        bars_held: int,
    ) -> None:
        trade = self._ledger.close_position(
            position_id,
            price,
            ts,
            reason,
            bars_held=bars_held,
        )
        if trade is not None:
            # Ledger.booked ``pnl`` is gross minus the exit fee only; the entry
            # fee was debited from cash at open and funding at each settlement.
            # Fold both in (the same reconciliation BacktestEngine performs at
            # the end of a run) so that sum(trade.pnl) == equity change and the
            # reported R multiple is the net one.
            extra = trade.entry_fee + trade.funding
            if extra:
                trade.pnl -= extra
                trade.pnl_pct = (
                    safe_div(trade.pnl, max(trade.margin, 1e-9), 0.0) * 100.0
                )
                if trade.risk_amount > 0:
                    trade.r_multiple = trade.pnl / trade.risk_amount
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
                    "halt_kind": self._state.halt_kind,
                    "day_start_equity": round(self._state.day_start_equity, 4),
                    "risk_per_trade_pct": self.settings.trading.risk_per_trade_pct,
                    "max_leverage": self.settings.trading.max_leverage,
                },
                "updated_at": ms_to_iso(self._updated_at),
            }

