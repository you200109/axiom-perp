"""The paper trading desk.

The desk consumes the same candle stream, the same analysis engine and the same risk
manager as the backtester. It only differs in where the candles come from: a live poll
instead of a historical frame.
"""

from __future__ import annotations
import bisect
import itertools
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

import pandas as pd

from ..analysis.engine import SMCEngine
from ..analysis.indicators import wilder_atr
from ..config import PROJECT_ROOT, Settings
from ..data.models import InstrumentSpec
from ..data.service import MarketDataService
from ..risk.manager import AccountState, RiskManager
from ..utils import ms_to_iso, safe_div, timeframe_to_ms, utc_now_ms
from .ledger import ExecutionCosts, Ledger
from .models import OrderRecord, Position, TradeRecord

MS_PER_DAY = 86_400_000
DIAG_WINDOW_BARS = 12  # "recent bars" covered by ``desk.last_bar_diag``

LOGGER = logging.getLogger(__name__)

STATE_VERSION = 1
STATE_PATH_ENV = "AXIOM_PAPER_STATE_PATH"
DEFAULT_STATE_PATH = PROJECT_ROOT / "var" / "paper_desk_state.json"
# Bounded slices persisted so the state file cannot grow without limit.
STATE_MAX_ORDERS = 1000
STATE_MAX_TRADES = 1000
STATE_MAX_EQUITY = 5000
# Re-fetch the instrument spec when the cached symbol changes, or every N ticks.
SPEC_REFRESH_TICKS = 3600
# Default listing filters used only when the provider cannot be reached (same
# values as ``InstrumentSpec``'s own defaults: BTC-like linear USDT contract).
DEFAULT_SPECS = {
    "BTC/USDT:USDT": InstrumentSpec(symbol="BTC/USDT:USDT", tick_size=0.1, step_size=0.001, min_qty=0.001, min_notional=5.0),
    "ETH/USDT:USDT": InstrumentSpec(symbol="ETH/USDT:USDT", tick_size=0.01, step_size=0.001, min_qty=0.001, min_notional=5.0),
}


def default_state_path() -> Path:
    """Where the desk persists its state when no explicit path is given."""
    override = os.getenv(STATE_PATH_ENV, "").strip()
    if override:
        return Path(override)
    return DEFAULT_STATE_PATH


def _is_test_process() -> bool:
    """True inside a pytest run (so unit tests never touch the real var/ file)."""
    return bool(os.getenv("PYTEST_CURRENT_TEST"))


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number == number and abs(number) != float("inf") else default


class _PendingSignal:
    """A signal queued on a closed bar, waiting for the next bar's open.

    Mirrors the attributes the desk reads from engine ``Signal`` objects so a
    restored pending order behaves exactly like a freshly queued one.
    """

    def __init__(self, data: dict[str, Any]) -> None:
        self.id = str(data.get("id", ""))
        self.index = int(data.get("index", 0) or 0)
        self.ts = int(data.get("ts", 0) or 0)
        self.side = str(data.get("side", "long"))
        self.strategy = str(data.get("strategy", ""))
        self.entry = _finite(data.get("entry"))
        self.stop = _finite(data.get("stop"))
        self.take_profit = _finite(data.get("take_profit"))
        self.confidence = _finite(data.get("confidence"))
        self.rr = _finite(data.get("rr"))
        self.reasons = [str(item) for item in (data.get("reasons") or [])]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "index": self.index,
            "ts": self.ts,
            "side": self.side,
            "strategy": self.strategy,
            "entry": self.entry,
            "stop": self.stop,
            "take_profit": self.take_profit,
            "confidence": self.confidence,
            "rr": self.rr,
            "reasons": list(self.reasons),
        }


def _signal_to_state(signal: Any) -> dict[str, Any]:
    """Serialise a pending signal (engine ``Signal`` or ``_PendingSignal``)."""
    if isinstance(signal, _PendingSignal):
        return signal.to_dict()
    return {
        "id": str(getattr(signal, "id", "")),
        "index": int(getattr(signal, "index", 0) or 0),
        "ts": int(getattr(signal, "ts", 0) or 0),
        "side": str(getattr(signal, "side", "long")),
        "strategy": str(getattr(signal, "strategy", "")),
        "entry": _finite(getattr(signal, "entry", 0.0)),
        "stop": _finite(getattr(signal, "stop", 0.0)),
        "take_profit": _finite(getattr(signal, "take_profit", 0.0)),
        "confidence": _finite(getattr(signal, "confidence", 0.0)),
        "rr": _finite(getattr(signal, "rr", 0.0)),
        "reasons": [str(item) for item in (getattr(signal, "reasons", None) or [])],
    }


def _position_to_state(position: Position) -> dict[str, Any]:
    """Every field needed to resume stop management after a restart."""
    return {
        "id": position.id,
        "symbol": position.symbol,
        "side": position.side,
        "strategy": position.strategy,
        "quantity": position.quantity,
        "entry_price": position.entry_price,
        "stop_price": position.stop_price,
        "take_profit": position.take_profit,
        "leverage": position.leverage,
        "margin": position.margin,
        "risk_amount": position.risk_amount,
        "entry_ts": position.entry_ts,
        "entry_index": position.entry_index,
        "initial_stop": position.initial_stop,
        "current_stop": position.current_stop,
        "trailing_atr": position.trailing_atr,
        "max_favorable": position.max_favorable,
        "account_equity": position.account_equity,
        "mark_price": position.mark_price,
        "fees_paid": position.fees_paid,
        "funding_paid": position.funding_paid,
        "realized_pnl": position.realized_pnl,
        "signal_id": position.signal_id,
        "confidence": position.confidence,
        "reasons": list(position.reasons),
    }


def _position_from_state(data: dict[str, Any]) -> Position:
    return Position(
        id=str(data["id"]),
        symbol=str(data.get("symbol", "")),
        side=str(data.get("side", "long")),
        strategy=str(data.get("strategy", "")),
        quantity=_finite(data.get("quantity")),
        entry_price=_finite(data.get("entry_price")),
        stop_price=_finite(data.get("stop_price")),
        take_profit=_finite(data.get("take_profit")),
        leverage=_finite(data.get("leverage"), 1.0),
        margin=_finite(data.get("margin")),
        risk_amount=_finite(data.get("risk_amount")),
        entry_ts=int(data.get("entry_ts", 0) or 0),
        entry_index=int(data.get("entry_index", -1) or -1),
        initial_stop=_finite(data.get("initial_stop")),
        current_stop=_finite(data.get("current_stop")),
        trailing_atr=_finite(data.get("trailing_atr")),
        max_favorable=_finite(data.get("max_favorable")),
        account_equity=_finite(data.get("account_equity")),
        mark_price=_finite(data.get("mark_price")),
        fees_paid=_finite(data.get("fees_paid")),
        funding_paid=_finite(data.get("funding_paid")),
        realized_pnl=_finite(data.get("realized_pnl")),
        signal_id=str(data.get("signal_id", "")),
        confidence=_finite(data.get("confidence")),
        reasons=[str(item) for item in (data.get("reasons") or [])],
    )


def _order_from_state(data: dict[str, Any]) -> OrderRecord:
    return OrderRecord(
        id=str(data.get("id", "")),
        symbol=str(data.get("symbol", "")),
        side=str(data.get("side", "")),
        order_type=str(data.get("order_type", "market")),
        quantity=_finite(data.get("quantity")),
        price=data.get("price"),
        status=str(data.get("status", "filled")),
        created_ts=int(data.get("created_ts", 0) or 0),
        filled_ts=data.get("filled_ts"),
        filled_price=data.get("filled_price"),
        fee=_finite(data.get("fee")),
        reduce_only=bool(data.get("reduce_only", False)),
        position_id=str(data.get("position_id", "")),
        reason=str(data.get("reason", "")),
    )


def _trade_from_state(data: dict[str, Any]) -> TradeRecord:
    return TradeRecord(
        id=str(data.get("id", "")),
        symbol=str(data.get("symbol", "")),
        side=str(data.get("side", "")),
        strategy=str(data.get("strategy", "")),
        entry_time=int(data.get("entry_time", 0) or 0),
        exit_time=int(data.get("exit_time", 0) or 0),
        entry=_finite(data.get("entry")),
        exit=_finite(data.get("exit")),
        quantity=_finite(data.get("quantity")),
        pnl=_finite(data.get("pnl")),
        pnl_pct=_finite(data.get("pnl_pct")),
        r_multiple=_finite(data.get("r_multiple")),
        exit_reason=str(data.get("exit_reason", "")),
        fees=_finite(data.get("fees")),
        funding=_finite(data.get("funding")),
        entry_fee=_finite(data.get("entry_fee")),
        margin=_finite(data.get("margin")),
        risk_amount=_finite(data.get("risk_amount")),
        duration_bars=int(data.get("duration_bars", 0) or 0),
        signal_id=str(data.get("signal_id", "")),
        confidence=_finite(data.get("confidence")),
    )


def _parse_state_ids(ids: list[str]) -> tuple[int, int]:
    """Recover the ledger id counters from restored ``prefix-N`` ids."""
    highest = {"pos": 0, "ord": 0}
    for item in ids:
        match = re.match(r"^(pos|ord)-(\d+)$", str(item))
        if match:
            highest[match.group(1)] = max(highest[match.group(1)], int(match.group(2)))
    return highest["pos"], highest["ord"]


def rr_gate_reason(strategy: Any) -> str | None:
    """Return an informational note when ``min_rr`` lifts the take-profit, else ``None``.

    ``min_rr`` is a floor on the reward/risk ratio: the engines
    (``engine.SMCEngine._build_signal``, ``strategies_new._make_signal``,
    ``community_pine_parity``) place the take-profit at
    ``max(target_rr, min_rr)`` stop distances, so ``signal.rr`` is that same
    value.  A ``min_rr`` above ``target_rr`` is therefore honoured (it used to
    reject every candidate: rr was identically ``target_rr`` and the gate
    ``rr < min_rr`` returned ``None`` on every bar, so the desk silently never
    traded).  The desk still surfaces the fact that the effective target is
    not the configured ``target_rr``.
    """
    cfg = getattr(strategy, "strategy", strategy)
    min_rr = float(getattr(cfg, "min_rr", 0.0) or 0.0)
    target_rr = float(getattr(cfg, "target_rr", 0.0) or 0.0)
    if min_rr > target_rr:
        return (
            f"strategy.min_rr={min_rr:g} 高于 strategy.target_rr={target_rr:g}："
            f"止盈按 max(target_rr, min_rr)={max(min_rr, target_rr):g}R 放置，"
            "signal.rr 恒等于该值，信号仍会正常产生。"
        )
    return None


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
        # Per-tick diagnostics: what the engine produced on the last processed
        # bar and what the desk gate did with it (shown by /api/paper so an
        # idle desk explains itself instead of only saying "running").
        self._last_bar_diag: dict[str, Any] | None = None
        self._recent_bars: list[dict[str, Any]] = []

    def set_market(self, symbol: str, timeframe: str) -> None:
        """Switch the market watched by the paper desk (re-adopts history on next tick).

        Returns the timeframe now in effect.  A timeframe the running engine
        cannot honour (open positions or a pending order were produced on the
        old one) keeps the desk on the old timeframe and asks the caller to
        flatten first - the same rule the symbol switch already followed.
        """
        with self._lock:
            old_symbol = self._symbol_override or self.settings.paper.symbol
            old_timeframe = self._timeframe_override or self.settings.paper.timeframe
            if not symbol or not timeframe:
                return old_timeframe
            if (symbol, timeframe) == (old_symbol, old_timeframe):
                return old_timeframe
            if timeframe != old_timeframe and (
                self._ledger.open_positions > 0 or self._pending
            ):
                LOGGER.warning(
                    "paper desk keeps timeframe %s: %d open position(s) / %d pending order(s) were built on it",
                    old_timeframe,
                    self._ledger.open_positions,
                    len(self._pending),
                )
                return old_timeframe
            self._symbol_override = symbol
            self._timeframe_override = timeframe
            self.settings.paper.symbol = symbol
            self.settings.paper.timeframe = timeframe
            self._current_symbol = symbol
            if self._ledger.open_positions == 0:
                self._last_ts = None
                self._current_day = None
                self._pending.clear()
                self._last_bar_diag = None
                self._recent_bars.clear()
                self._analysis_cache = None
            # Positions keep the symbol they were opened on: relabelling them to
            # the new market would falsify the trade history.
            return timeframe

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
            self._last_bar_diag = None
            self._recent_bars.clear()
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
        strategy_cfg = self.settings.strategy
        min_confidence = float(strategy_cfg.min_confidence)
        min_rr = float(strategy_cfg.min_rr)
        enabled_strategies = {str(name).lower() for name in strategy_cfg.enabled_strategies}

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
            produced = signals_by_index.get(index, [])
            passed = 0
            for signal in produced:
                if signal.confidence < min_confidence:
                    continue
                if signal.rr < min_rr:
                    continue
                if str(signal.strategy).lower() not in enabled_strategies:
                    continue
                passed += 1
                self._pending.append(signal)
                self._emit("signal", signal.to_dict())
            self._record_bar_diag(
                ts=ts,
                signals=produced,
                passed=passed,
                min_confidence=min_confidence,
                min_rr=min_rr,
                enabled=enabled_strategies,
            )

        self._last_ts = ts_list[-1]

    def _record_bar_diag(
        self,
        *,
        ts: int,
        signals: list[Any],
        passed: int,
        min_confidence: float,
        min_rr: float,
        enabled: set[str],
    ) -> None:
        """Remember what the engine offered on this closed bar and what got queued."""
        dropped_confidence = sum(
            1 for s in signals if s.confidence < min_confidence
        )
        dropped_rr = sum(
            1
            for s in signals
            if s.confidence >= min_confidence and s.rr < min_rr
        )
        dropped_strategy = sum(
            1
            for s in signals
            if s.confidence >= min_confidence
            and s.rr >= min_rr
            and str(s.strategy).lower() not in enabled
        )
        best = max(signals, key=lambda s: (s.confidence, s.rr), default=None)
        diag = {
            "ts": ts,
            "time": ms_to_iso(ts),
            "signals": len(signals),
            "passed": passed,
            "dropped_confidence": dropped_confidence,
            "dropped_rr": dropped_rr,
            "dropped_strategy": dropped_strategy,
            "best": (
                {
                    "strategy": best.strategy,
                    "side": best.side,
                    "confidence": round(float(best.confidence), 1),
                    "rr": round(float(best.rr), 3),
                }
                if best is not None
                else None
            ),
            "min_confidence": min_confidence,
            "min_rr": min_rr,
        }
        self._last_bar_diag = diag
        self._recent_bars.append(diag)
        if len(self._recent_bars) > DIAG_WINDOW_BARS:
            del self._recent_bars[: len(self._recent_bars) - DIAG_WINDOW_BARS]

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
            configured_timeframe = (
                self._timeframe_override
                or self.settings.paper.timeframe
                or self.settings.trading.timeframe
            )
            warnings: list[str] = []
            rr_reason = rr_gate_reason(self.settings)
            if rr_reason:
                warnings.append(rr_reason)
            if not self.settings.strategy.enabled_strategies:
                warnings.append("strategy.enabled_strategies 为空：没有任何策略族被启用，不会产生信号。")
            if self._recent_bars and all(bar["signals"] == 0 for bar in self._recent_bars):
                warnings.append(
                    f"最近 {len(self._recent_bars)} 根已收盘 K 线（{configured_timeframe}）"
                    "引擎没有产出任何信号（置信度/盈亏比/形态门槛未满足）。"
                )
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
                "timeframe": configured_timeframe,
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
                # When the loop last completed a poll (the old ``updated_at``
                # below only moved when a *new bar* was processed, so a live
                # desk looked frozen for up to a bar between closes).
                "last_tick_at": ms_to_iso(self._updated_at),
                "last_bar_ts": self._last_ts,
                "last_bar_time": ms_to_iso(self._last_ts) if self._last_ts else None,
                "pending_signals": [
                    {
                        "id": getattr(signal, "id", ""),
                        "strategy": getattr(signal, "strategy", ""),
                        "side": getattr(signal, "side", ""),
                        "confidence": round(float(getattr(signal, "confidence", 0.0)), 1),
                        "rr": round(float(getattr(signal, "rr", 0.0)), 3),
                        "ts": getattr(signal, "ts", None),
                    }
                    for signal in self._pending
                ],
                "last_bar": dict(self._last_bar_diag) if self._last_bar_diag else None,
                "recent_bars": [dict(bar) for bar in self._recent_bars],
                "gate": {
                    "min_confidence": float(self.settings.strategy.min_confidence),
                    "min_rr": float(self.settings.strategy.min_rr),
                    "target_rr": float(self.settings.strategy.target_rr),
                    "enabled_strategies": list(self.settings.strategy.enabled_strategies),
                },
                "warnings": warnings,
                "updated_at": ms_to_iso(self._updated_at),
            }

