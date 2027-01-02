"""Bar-by-bar backtester.

Design rules that keep results honest:
- A signal produced on bar ``i`` can only be filled on bar ``i+1`` (market on next open).
- Stops and targets are evaluated with the bar's high/low; when both are touched the
  stop wins (conservative assumption) and the run records a warning.
- Every cost (fee, slippage, funding) is booked in the ledger, never ignored.
"""

from __future__ import annotations
import itertools
import uuid
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from ..analysis.engine import SMCEngine
from ..analysis.indicators import wilder_atr
from ..config import Settings, StrategyConfig
from ..data.models import InstrumentSpec
from ..execution.ledger import ExecutionCosts, Ledger
from ..execution.models import TradeRecord
from ..risk.manager import AccountState, RiskManager
from ..utils import safe_div, timeframe_to_ms
from .metrics import compute_metrics


@dataclass(slots=True)
class BacktestRequest:
    """Everything the backtester needs; mirrors the API payload."""

    symbol: str = "BTC/USDT:USDT"
    timeframe: str = "15m"
    limit: int = 720
    starting_equity: float = 10_000.0
    fee_bps: float = 4.0
    slippage_bps: float = 1.5
    funding_rate_bps: float = 1.0
    funding_interval_bars: int = 32
    risk_per_trade_pct: float = 1.0
    max_leverage: float = 100.0
    margin_mode: str = "cross"
    max_open_positions: int = 1
    max_drawdown_pct: float = 15.0
    daily_loss_limit_pct: float = 3.0
    min_confidence: float = 68.0
    min_rr: float = 1.8
    target_rr: float = 2.5
    swing_length: int = 3
    equal_level_tolerance_atr: float = 0.15
    order_block_lookback: int = 12
    ote_start: float = 0.618
    ote_end: float = 0.79
    max_hold_bars: int = 96
    stop_buffer_atr: float = 0.18
    break_even_after_r: float = 1.0
    trailing_stop_atr: float = 3.0
    sweep_lookback: int = 6
    signal_cooldown_bars: int = 6
    ote_max_age_bars: int = 72
    pb_credit_trend_alignment: bool = False
    vp_lookback: int = 96
    vp_bins: int = 32
    vp_value_area_pct: float = 0.70
    vp_divergence_min_strength: float = 0.05
    vp_structure_lookback: int = 6
    enabled_strategies: list[str] = field(
        default_factory=lambda: ["pb", "ifvg", "smc", "ote"]
    )
    allow_long: bool = True
    allow_short: bool = True
    benchmark: bool = True

    def to_strategy_config(self) -> StrategyConfig:
        """Project the request onto the SMC strategy configuration."""
        return StrategyConfig(
            min_confidence=self.min_confidence,
            min_rr=self.min_rr,
            target_rr=self.target_rr,
            swing_length=self.swing_length,
            equal_level_tolerance_atr=self.equal_level_tolerance_atr,
            order_block_lookback=self.order_block_lookback,
            ote_start=self.ote_start,
            ote_end=self.ote_end,
            max_hold_bars=self.max_hold_bars,
            stop_buffer_atr=self.stop_buffer_atr,
            break_even_after_r=self.break_even_after_r,
            trailing_stop_atr=self.trailing_stop_atr,
            sweep_lookback=self.sweep_lookback,
            signal_cooldown_bars=self.signal_cooldown_bars,
            ote_max_age_bars=self.ote_max_age_bars,
            pb_credit_trend_alignment=self.pb_credit_trend_alignment,
            vp_lookback=self.vp_lookback,
            vp_bins=self.vp_bins,
            vp_value_area_pct=self.vp_value_area_pct,
            vp_divergence_min_strength=self.vp_divergence_min_strength,
            vp_structure_lookback=self.vp_structure_lookback,
            enabled_strategies=list(self.enabled_strategies),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "limit": self.limit,
            "starting_equity": self.starting_equity,
            "fee_bps": self.fee_bps,
            "slippage_bps": self.slippage_bps,
            "funding_rate_bps": self.funding_rate_bps,
            "risk_per_trade_pct": self.risk_per_trade_pct,
            "max_leverage": self.max_leverage,
            "max_open_positions": self.max_open_positions,
            "max_hold_bars": self.max_hold_bars,
            "min_confidence": self.min_confidence,
            "min_rr": self.min_rr,
            "swing_length": self.swing_length,
        }


@dataclass(slots=True)
class BacktestResult:
    """Serialisable backtest output."""

    id: str
    symbol: str
    timeframe: str
    metrics: dict[str, Any]
    equity_curve: list[dict[str, Any]]
    drawdown_curve: list[dict[str, Any]]
    trades: list[dict[str, Any]]
    settings: dict[str, Any]
    data_source: str = "unknown"
    signals_generated: int = 0
    warnings: list[str] = field(default_factory=list)
    significance: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "metrics": self.metrics,
            "equity_curve": self.equity_curve,
            "drawdown_curve": self.drawdown_curve,
            "trades": self.trades,
            "settings": self.settings,
            "data_source": self.data_source,
            "signals_generated": self.signals_generated,
            "warnings": self.warnings,
            "significance": self.significance,
        }


class BacktestEngine:
    """Runs a bar-by-bar simulation over a candle frame."""

    def __init__(self, settings: Settings | None = None, spec: InstrumentSpec | None = None) -> None:
        self.settings = settings or Settings()
        self.spec = spec

    def build_request(self, payload: dict[str, Any] | None = None) -> BacktestRequest:
        """Merge an API payload on top of the persisted settings."""
        payload = dict(payload or {})
        base = BacktestRequest(
            symbol=self.settings.trading.default_symbol,
            timeframe=self.settings.trading.timeframe,
            starting_equity=self.settings.execution.starting_equity,
            fee_bps=self.settings.execution.fee_bps,
            slippage_bps=self.settings.execution.slippage_bps,
            funding_rate_bps=self.settings.execution.funding_rate_bps,
            risk_per_trade_pct=self.settings.trading.risk_per_trade_pct,
            max_leverage=self.settings.trading.max_leverage,
            margin_mode=getattr(self.settings.trading, "margin_mode", "cross"),
            max_open_positions=self.settings.trading.max_open_positions,
            max_drawdown_pct=self.settings.trading.max_drawdown_pct,
            daily_loss_limit_pct=self.settings.trading.daily_loss_limit_pct,
            min_confidence=self.settings.strategy.min_confidence,
            min_rr=self.settings.strategy.min_rr,
            target_rr=self.settings.strategy.target_rr,
            swing_length=self.settings.strategy.swing_length,
            equal_level_tolerance_atr=self.settings.strategy.equal_level_tolerance_atr,
            order_block_lookback=self.settings.strategy.order_block_lookback,
            ote_start=self.settings.strategy.ote_start,
            ote_end=self.settings.strategy.ote_end,
            max_hold_bars=self.settings.strategy.max_hold_bars,
            stop_buffer_atr=self.settings.strategy.stop_buffer_atr,
            break_even_after_r=self.settings.strategy.break_even_after_r,
            trailing_stop_atr=self.settings.strategy.trailing_stop_atr,
            sweep_lookback=self.settings.strategy.sweep_lookback,
            signal_cooldown_bars=self.settings.strategy.signal_cooldown_bars,
            ote_max_age_bars=self.settings.strategy.ote_max_age_bars,
            pb_credit_trend_alignment=self.settings.strategy.pb_credit_trend_alignment,
            vp_lookback=self.settings.strategy.vp_lookback,
            vp_bins=self.settings.strategy.vp_bins,
            vp_value_area_pct=self.settings.strategy.vp_value_area_pct,
            vp_divergence_min_strength=self.settings.strategy.vp_divergence_min_strength,
            vp_structure_lookback=self.settings.strategy.vp_structure_lookback,
            enabled_strategies=list(self.settings.strategy.enabled_strategies),
        )
        merged_items = list(payload.items())
        if isinstance(payload.get("config"), dict):
            merged_items.extend(payload["config"].items())
        for key, value in merged_items:
            if key == "config" or value is None or not hasattr(base, key):
                continue
            current = getattr(base, key)
            if isinstance(current, bool) or isinstance(current, (int, float)):
                setattr(base, key, type(current)(value))
            elif isinstance(current, list) and isinstance(value, list):
                setattr(base, key, list(value))
            elif isinstance(current, str):
                setattr(base, key, str(value))
        return base

    def run(
        self,
        candles: pd.DataFrame,
        request: BacktestRequest | None = None,
        data_source: str = "unknown",
    ) -> BacktestResult:
        """Simulate the strategy over ``candles``."""
        request = request or self.build_request()
        warnings: list[str] = []
        run_id = f"bt-{uuid.uuid4().hex[:12]}"

        strategy = request.to_strategy_config()
        analysis = SMCEngine(strategy).run(candles, request.symbol, request.timeframe)
        signals_by_index: dict[int, list[Any]] = {}
        for signal in analysis.signals:
            signals_by_index.setdefault(signal.index, []).append(signal)

        costs = ExecutionCosts(
            fee_bps=request.fee_bps,
            slippage_bps=request.slippage_bps,
            funding_rate_bps=request.funding_rate_bps,
            funding_interval_bars=max(1, request.funding_interval_bars),
        )
        ledger = Ledger(request.starting_equity, costs)

        # A shadow settings object drives the risk manager with the request overrides.
        shadow = self.settings.model_copy(deep=True)
        shadow.trading.risk_per_trade_pct = request.risk_per_trade_pct
        shadow.trading.max_leverage = request.max_leverage
        shadow.trading.margin_mode = request.margin_mode
        shadow.trading.max_open_positions = request.max_open_positions
        shadow.trading.max_drawdown_pct = request.max_drawdown_pct
        shadow.trading.daily_loss_limit_pct = request.daily_loss_limit_pct
        if hasattr(shadow.trading, "leverage_min"):
            shadow.trading.leverage_min = min(
                float(getattr(shadow.trading, "leverage_min", 10.0) or 10.0),
                float(request.max_leverage or 10.0),
            )
        if hasattr(shadow.trading, "leverage_max"):
            shadow.trading.leverage_max = float(request.max_leverage or 100.0)
        risk = RiskManager(shadow, self.spec)

        state = AccountState(balance=request.starting_equity, equity=request.starting_equity)
        state.peak_equity = request.starting_equity
        state.day_start_equity = request.starting_equity

        pending: list[Any] = []
        highs = candles["high"].to_numpy(dtype="float64")
        lows = candles["low"].to_numpy(dtype="float64")
        opens = candles["open"].to_numpy(dtype="float64")
        closes = candles["close"].to_numpy(dtype="float64")
        timestamps = candles["ts"].to_numpy(dtype="int64")
        atr_series = wilder_atr(highs, lows, closes, 14) if request.trailing_stop_atr > 0 else None
        highs_l = highs.tolist()
        lows_l = lows.tolist()
        opens_l = opens.tolist()
        closes_l = closes.tolist()
        timestamps_l = timestamps.tolist()
        atr_l = atr_series.tolist() if atr_series is not None else None
        benchmark_base = closes_l[0] if closes_l else 0.0
        both_hit = 0
        current_day: int | None = None
        # Running peak of appended (rounded) equity-curve points: the ledger's
        # drawdown_pct rescans the whole curve each bar (O(n^2) over a run),
        # while this keeps the exact same max() over the same values in O(1).
        curve_peak = request.starting_equity

        for index in range(len(candles)):
            ts = timestamps_l[index]
            day_id = ts // 86_400_000
            if day_id != current_day:
                current_day = day_id
                if index > 0:
                    # A new UTC day re-arms the *daily* loss limit against the
                    # equity at the day boundary.  The max-drawdown circuit
                    # breaker stays latched for the rest of the run (it is a
                    # hard stop, not a per-day limit).  Without this reset the
                    # daily limit behaved as a permanent cumulative-loss halt:
                    # one -3% day silently stopped trading for the whole test.
                    state.day_start_equity = ledger.equity
                    if state.kill_switch and state.halt_kind == "daily":
                        state.kill_switch = False
                        state.kill_reason = ""
                        state.halt_kind = ""
            bar_open = opens_l[index]
            bar_high = highs_l[index]
            bar_low = lows_l[index]
            bar_close = closes_l[index]

            # 1) Fill the orders that were queued on the previous bar.
            for signal in pending:
                if ledger.open_positions >= request.max_open_positions:
                    continue
                if signal.side == "long" and not request.allow_long:
                    continue
                if signal.side == "short" and not request.allow_short:
                    continue
                slip = request.slippage_bps / 10_000.0
                fill = bar_open * (1.0 + slip) if signal.side == "long" else bar_open * (1.0 - slip)
                decision = risk.evaluate(
                    equity=ledger.equity,
                    entry=fill,
                    stop=signal.stop,
                    side=signal.side,
                    leverage=request.max_leverage,
                    open_positions=ledger.open_positions,
                    exposure=ledger.exposure,
                    kill_switch=state.kill_switch,
                    kill_reason=state.kill_reason,
                    reward_risk=signal.rr,
                )
                if not decision.approved:
                    continue
                ledger.open_position(
                    symbol=request.symbol,
                    side=signal.side,
                    quantity=decision.quantity,
                    entry_price=fill,
                    stop_price=signal.stop,
                    take_profit=signal.take_profit,
                    strategy=signal.strategy,
                    ts=ts,
                    leverage=request.max_leverage,
                    margin=decision.margin,
                    risk_amount=decision.risk_amount,
                    entry_index=index,
                    signal_id=signal.id,
                    confidence=signal.confidence,
                    reasons=list(signal.reasons),
                    trailing_atr=float(atr_l[index]) if atr_l is not None and index < len(atr_l) else 0.0,
                )
            pending.clear()

            # 2) Manage open positions against this bar's range (gap-aware, exit slippage applied).
            exit_slip = request.slippage_bps / 10_000.0
            for position in list(ledger.positions.values()):
                direction = position.direction

                def _exit_fill(reference_price: float) -> float:
                    return reference_price * (1.0 - exit_slip) if direction > 0 else reference_price * (1.0 + exit_slip)
                stop_hit = (
                    bar_low <= position.current_stop if direction > 0 else bar_high >= position.current_stop
                )
                target_hit = (
                    bar_high >= position.take_profit
                    if direction > 0
                    else bar_low <= position.take_profit
                )
                liquidation = position.liquidation_price(
                    costs.maintenance_margin_rate,
                    cross=getattr(request, "margin_mode", "cross") == "cross",
                    # Cross equity backing this position: total equity minus the
                    # position's own unrealized PnL (see Position.liquidation_price).
                    equity=ledger.equity - position.unrealized_pnl(),
                )
                liquid_hit = (
                    bar_low <= liquidation if direction > 0 else bar_high >= liquidation
                )
                if liquid_hit:
                    ledger.close_position(
                        position.id,
                        min(bar_open, liquidation) if direction > 0 else max(bar_open, liquidation),
                        ts,
                        "liquidation",
                        bars_held=index - max(position.entry_index, 0),
                    )
                    continue
                if stop_hit and target_hit:
                    both_hit += 1
                if stop_hit:
                    # Gap through stop: fill at open (worse than stop), never at stop price.
                    ref_stop = min(bar_open, position.current_stop) if direction > 0 else max(bar_open, position.current_stop)
                    ledger.close_position(
                        position.id,
                        _exit_fill(ref_stop),
                        ts,
                        "stop",
                        bars_held=index - max(position.entry_index, 0),
                    )
                    continue
                if target_hit:
                    # Limit-style target fills at target price (no extra adverse slippage on limit).
                    ledger.close_position(
                        position.id,
                        position.take_profit,
                        ts,
                        "target",
                        bars_held=index - max(position.entry_index, 0),
                    )
                    continue
                # Break-even move once the trade has reached its first R target.
                risk_distance = position.risk_distance
                if risk_distance > 0 and float(request.break_even_after_r or 0.0) > 0:
                    move = request.break_even_after_r * risk_distance
                    favorable = (
                        position.unrealized_pnl(bar_high) if direction > 0 else position.unrealized_pnl(bar_low)
                    )
                    if favorable >= position.quantity * move:
                        if direction > 0:
                            position.current_stop = max(position.current_stop, position.entry_price)
                        else:
                            position.current_stop = min(position.current_stop, position.entry_price)
                # ATR trailing stop (after break-even): anchor on the best price
                # seen since entry and keep the stop `trailing_stop_atr * ATR`
                # away from it.  Trailing therefore wins whenever it is tighter.
                if request.trailing_stop_atr > 0 and position.trailing_atr > 0:
                    best = position.max_favorable
                    if best <= 0 or (bar_high > best if direction > 0 else bar_low < best):
                        best = bar_high if direction > 0 else bar_low
                    position.max_favorable = best
                    position.advance_trailing(best, position.trailing_atr, request.trailing_stop_atr)
                held = index - max(position.entry_index, 0)
                if request.max_hold_bars > 0 and held >= request.max_hold_bars:
                    ledger.close_position(
                        position.id,
                        _exit_fill(bar_close),
                        ts,
                        "time_stop",
                        bars_held=held,
                    )

            # 3) Funding settlement.
            if request.funding_interval_bars > 0 and (index + 1) % request.funding_interval_bars == 0:
                ledger.apply_funding(ts)

            # 4) Mark to market and snapshot the equity curve.
            ledger.mark_to_market(bar_close)
            benchmark = None
            if request.benchmark and benchmark_base > 0:
                benchmark = request.starting_equity * (bar_close / benchmark_base)
            # Inline Ledger.snapshot with an O(1) drawdown (identical values:
            # same peak over already-rounded curve points, same rounding).
            ledger._last_snapshot_ts = ts
            ledger._last_snapshot_benchmark = benchmark
            current_equity = ledger.equity
            peak = max(curve_peak, request.starting_equity, current_equity)
            drawdown = safe_div(peak - current_equity, peak, 0.0) * 100.0
            point = {
                "time": ts,
                "equity": round(current_equity, 4),
                "balance": round(ledger.balance, 4),
                "drawdown": round(drawdown, 4),
            }
            if benchmark is not None:
                point["benchmark"] = round(benchmark, 4)
            ledger.equity_curve.append(point)
            curve_peak = max(curve_peak, point["equity"])
            state.balance = ledger.balance
            state.equity = ledger.equity
            state.realized_pnl = ledger.realized_pnl
            state.unrealized_pnl = ledger.unrealized_pnl
            state.open_positions = ledger.open_positions
            state.exposure = ledger.exposure
            risk.evaluate_account(state)

            # 5) Queue the signals produced on this bar for the next bar's open.
            for signal in signals_by_index.get(index, []):
                if signal.confidence < request.min_confidence:
                    continue
                # Same tolerance as the signal engines' own gate (engine.RR_EPS):
                # float round-off on a take-profit placed at exactly min_rr stop
                # distances must not drop the signal.
                if signal.rr + 1e-9 < request.min_rr:
                    continue
                if signal.strategy not in request.enabled_strategies:
                    continue
                pending.append(signal)

        # Close whatever is still open at the last price so the curve reconciles.
        if ledger.positions and len(candles):
            final_ts = timestamps_l[-1]
            final_close = closes_l[-1]
            exit_slip_end = request.slippage_bps / 10_000.0
            for position in list(ledger.positions.values()):
                fill_close = final_close * (1.0 - exit_slip_end) if position.direction > 0 else final_close * (1.0 + exit_slip_end)
                ledger.close_position(
                    position.id,
                    fill_close,
                    final_ts,
                    "end_of_data",
                    bars_held=len(candles) - max(position.entry_index, 0),
                )
            ledger.reconcile_last_snapshot()

        if both_hit:
            warnings.append(
                f"{both_hit} 根 K 线同时触及止损与止盈，回测按保守原则判定为止损成交。"
            )
        if not ledger.trades:
            warnings.append("该参数下没有产生任何成交，可降低 min_confidence 或 min_rr 后重试。")

        # Reconcile trade PnL with the cash ledger. ``trade.pnl`` is gross minus the
        # exit fee, while the entry fee and funding were debited at open/settlement.
        # Folding both into the trade makes ``sum(trade.pnl)`` equal
        # ``final_equity - starting_equity`` to the cent.
        for trade in ledger.trades:
            extra = trade.entry_fee + trade.funding
            if extra:
                trade.pnl -= extra
                trade.pnl_pct = (
                    safe_div(trade.pnl, max(trade.margin, 1e-9), 0.0) * 100.0
                )
                if trade.risk_amount > 0:
                    trade.r_multiple = trade.pnl / trade.risk_amount

        bars_per_year = safe_div(
            365 * 24 * 3_600_000, timeframe_to_ms(request.timeframe), 35_040.0
        )
        metrics = compute_metrics(
            ledger.equity_curve, ledger.trades, request.starting_equity, bars_per_year
        )
        drawdown_curve = [
            {"time": point["time"], "drawdown": point["drawdown"]}
            for point in ledger.equity_curve
        ]
        trades: list[dict[str, Any]] = [trade.to_dict() for trade in ledger.trades]
        return BacktestResult(
            id=run_id,
            symbol=request.symbol,
            timeframe=request.timeframe,
            metrics=metrics,
            equity_curve=ledger.equity_curve,
            drawdown_curve=drawdown_curve,
            trades=trades,
            settings=request.to_dict(),
            data_source=data_source,
            signals_generated=len(analysis.signals),
            warnings=warnings,
        )


def trades_to_records(trades: list[TradeRecord]) -> list[dict[str, Any]]:
    """Convenience helper used by the persistence layer."""
    return [trade.to_dict() for trade in trades]


_counter = itertools.count(1)

