"""Statistical significance gate: is the strategy better than random entries?

Why this module exists
----------------------
Independent studies of Smart Money Concepts rules (for example
``FibAlgo/smart-money-concepts-backtest``) measured rule hit rates against
random-market controls and found them hard to separate from chance.  A system
that only reports "return %" will happily present noise as edge.

The gate therefore builds a *null hypothesis*: the very same candles, the
very same fee/slippage/funding model, the very same risk sizing and the very
same exit geometry, but with entries placed at random.  A strategy may only
be promoted when its out-of-sample metric sits above the 95th percentile of
that null distribution with a one-sided p-value below ``alpha``.

References
----------
* ``https://github.com/FibAlgo/smart-money-concepts-backtest`` - random
  control methodology for SMC rules.
* ``https://github.com/casoon/pine-scripts`` - notes that a Pine signal
  cannot demonstrate superiority over chance without such a control.
* ``https://github.com/joshyattridge/smart-money-concepts`` - community SMC
  reference implementation used for differential testing.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from scipy.stats import norm

import numpy as np
import pandas as pd

from ..analysis.engine import SMCEngine
from ..analysis.indicators import wilder_atr
from ..config import Settings
from ..data.models import InstrumentSpec
from ..execution.ledger import ExecutionCosts, Ledger
from ..execution.models import TradeRecord
from ..risk.manager import AccountState, RiskManager
from ..utils import safe_div, timeframe_to_ms
from .metrics import compute_metrics

DEFAULT_METRICS: tuple[str, ...] = (
    "avg_r",
    "expectancy",
    "win_rate_pct",
    "sharpe",
    "total_return_pct",
    "profit_factor",
)


@dataclass(slots=True)
class NullDistribution:
    """Sampling distribution of a metric under random entries."""

    trials: int
    avg_r: list[float] = field(default_factory=list)
    expectancy: list[float] = field(default_factory=list)
    win_rate_pct: list[float] = field(default_factory=list)
    sharpe: list[float] = field(default_factory=list)
    total_return_pct: list[float] = field(default_factory=list)
    profit_factor: list[float] = field(default_factory=list)

    def values(self, metric: str) -> list[float]:
        """Raw samples for ``metric``."""
        if not hasattr(self, metric):
            raise KeyError(f"未知的对照指标：{metric}")
        return list(getattr(self, metric))

    def mean(self, metric: str) -> float:
        """Sample mean of ``metric``."""
        values = self.values(metric)
        return sum(values) / len(values) if values else 0.0

    def stdev(self, metric: str) -> float:
        """Sample standard deviation of ``metric``."""
        values = self.values(metric)
        if len(values) < 2:
            return 0.0
        mean = sum(values) / len(values)
        variance = sum((value - mean) ** 2 for value in values) / (len(values) - 1)
        return math.sqrt(variance)

    def percentile(self, metric: str, value: float) -> float:
        """Percentage of samples at or below ``value`` (0..100)."""
        values = self.values(metric)
        if not values:
            return 0.0
        below = sum(1 for sample in values if sample <= value)
        return below / len(values) * 100.0

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready summary (mean/std per metric, no raw samples)."""
        return {
            "trials": self.trials,
            "metrics": {
                metric: {
                    "mean": round(self.mean(metric), 6),
                    "stdev": round(self.stdev(metric), 6),
                    "min": round(min(self.values(metric)), 6) if self.values(metric) else 0.0,
                    "max": round(max(self.values(metric)), 6) if self.values(metric) else 0.0,
                }
                for metric in DEFAULT_METRICS
            },
        }


@dataclass(slots=True)
class SignificanceResult:
    """Outcome of comparing an observed metric against the null distribution."""

    passed: bool
    metric: str
    observed: float
    null_mean: float
    null_std: float
    z_score: float
    p_value: float
    percentile: float
    alpha: float
    trials: int
    verdict: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready representation consumed by the API and the UI."""
        return {
            "passed": self.passed,
            "metric": self.metric,
            "observed": round(self.observed, 6),
            "null_mean": round(self.null_mean, 6),
            "null_std": round(self.null_std, 6),
            "z_score": round(self.z_score, 6),
            "p_value": round(self.p_value, 6),
            "percentile": round(self.percentile, 4),
            "alpha": self.alpha,
            "trials": self.trials,
            "verdict": self.verdict,
            "detail": self.detail,
        }


def _shadow_settings(request: Any, settings: Settings | None) -> Settings:
    """Build the risk settings that mirror a backtest request."""
    base = (settings or Settings()).model_copy(deep=True)
    base.trading.risk_per_trade_pct = request.risk_per_trade_pct
    base.trading.max_leverage = request.max_leverage
    base.trading.max_open_positions = request.max_open_positions
    base.trading.max_drawdown_pct = request.max_drawdown_pct
    base.trading.daily_loss_limit_pct = request.daily_loss_limit_pct
    return base


def _strategy_geometry(
    candles: pd.DataFrame,
    request: Any,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    atr: np.ndarray,
) -> tuple[list[float], float]:
    """Stop widths (in ATR) and long share observed in the strategy's own signals."""
    try:
        analysis = SMCEngine(request.to_strategy_config()).run(
            candles, request.symbol, request.timeframe
        )
    except Exception:  # pragma: no cover - the engine must never break the gate
        return [], 0.5

    widths: list[float] = []
    longs = 0
    for signal in analysis.signals:
        index = max(0, min(int(signal.index), len(atr) - 1))
        atr_value = float(atr[index]) if len(atr) else 0.0
        if atr_value <= 0:
            continue
        widths.append(abs(float(signal.entry) - float(signal.stop)) / atr_value)
        longs += 1 if signal.side == "long" else 0
    long_share = longs / len(analysis.signals) if analysis.signals else 0.5
    return widths, long_share


def _simulate_random_trial(
    candles: pd.DataFrame,
    request: Any,
    rng: random.Random,
    widths: Sequence[float],
    long_share: float,
    highs: np.ndarray,
    lows: np.ndarray,
    opens: np.ndarray,
    closes: np.ndarray,
    timestamps: np.ndarray,
    atr: np.ndarray,
    risk: RiskManager,
    bars_per_year: float,
) -> dict[str, float]:
    """Run one random-entry trial under the strategy's own cost and exit rules."""
    total = len(candles)
    costs = ExecutionCosts(
        fee_bps=request.fee_bps,
        slippage_bps=request.slippage_bps,
        funding_rate_bps=request.funding_rate_bps,
        funding_interval_bars=max(1, request.funding_interval_bars),
    )
    ledger = Ledger(request.starting_equity, costs)
    state = AccountState(balance=request.starting_equity, equity=request.starting_equity)
    state.peak_equity = request.starting_equity
    state.day_start_equity = request.starting_equity

    if widths:
        mean_width = sum(widths) / len(widths)
    else:
        mean_width = 1.0

    warmup = min(20, max(0, total - 2))
    index = warmup
    trade_index = 0
    exit_pnl: list[tuple[int, float]] = []

    while index < total - 1:
        side = "long" if rng.random() < long_share else "short"
        if side == "long" and not request.allow_long:
            side = "short"
        if side == "short" and not request.allow_short:
            side = "long"

        atr_value = float(atr[index]) if index < len(atr) else 0.0
        if atr_value <= 0:
            index += 1
            continue
        width = max(0.05, mean_width * (0.75 + 0.5 * rng.random()))
        stop_distance = width * atr_value
        entry_price = float(opens[index + 1])
        if entry_price <= 0:
            index += 1
            continue
        direction = 1.0 if side == "long" else -1.0
        stop_price = entry_price - direction * stop_distance
        target_price = entry_price + direction * stop_distance * request.target_rr

        decision = risk.evaluate(
            equity=ledger.equity,
            entry=entry_price,
            stop=stop_price,
            side=side,
            leverage=request.max_leverage,
            open_positions=ledger.open_positions,
            exposure=ledger.exposure,
            kill_switch=state.kill_switch,
            kill_reason=state.kill_reason,
            reward_risk=request.target_rr,
        )
        if not decision.approved:
            index += 1
            continue

        slip = request.slippage_bps / 10_000.0
        fill = entry_price * (1.0 + slip) if side == "long" else entry_price * (1.0 - slip)
        effective_stop = fill - direction * stop_distance
        effective_target = fill + direction * stop_distance * request.target_rr

        ledger.open_position(
            symbol=request.symbol,
            side=side,
            quantity=decision.quantity,
            entry_price=fill,
            stop_price=effective_stop,
            take_profit=effective_target,
            strategy="random",
            ts=int(timestamps[index + 1]),
            leverage=request.max_leverage,
            margin=decision.margin,
            risk_amount=decision.risk_amount,
            entry_index=index + 1,
            signal_id=f"rnd-{trade_index}",
        )
        position = list(ledger.positions.values())[-1]

        exit_index = index + 1
        exit_price = float(closes[exit_index])
        exit_reason = "time_stop"
        for probe in range(index + 1, min(total, index + 1 + max(1, request.max_hold_bars))):
            bar_high = float(highs[probe])
            bar_low = float(lows[probe])
            liquidation = position.liquidation_price(costs.maintenance_margin_rate)
            liquid_hit = bar_low <= liquidation if direction > 0 else bar_high >= liquidation
            stop_hit = bar_low <= position.current_stop if direction > 0 else bar_high >= position.current_stop
            target_hit = bar_high >= position.take_profit if direction > 0 else bar_low <= position.take_profit
            if liquid_hit:
                exit_index, exit_price, exit_reason = probe, liquidation, "liquidation"
                break
            if stop_hit:
                exit_index, exit_price, exit_reason = probe, position.current_stop, "stop"
                break
            if target_hit:
                exit_index, exit_price, exit_reason = probe, position.take_profit, "target"
                break
            risk_distance = position.risk_distance
            if risk_distance > 0:
                move = request.break_even_after_r * risk_distance
                favorable = (
                    position.unrealized_pnl(bar_high) if direction > 0 else position.unrealized_pnl(bar_low)
                )
                if favorable >= position.quantity * move:
                    if direction > 0:
                        position.current_stop = max(position.current_stop, position.entry_price)
                    else:
                        position.current_stop = min(position.current_stop, position.entry_price)
            if probe - (index + 1) >= max(1, request.max_hold_bars) - 1:
                exit_index, exit_price, exit_reason = probe, float(closes[probe]), "time_stop"
                break

        ledger.close_position(
            position.id,
            exit_price,
            int(timestamps[exit_index]),
            exit_reason,
            bars_held=max(0, exit_index - (index + 1)),
        )
        trade = ledger.trades[-1] if ledger.trades else None
        if trade is not None:
            exit_pnl.append((exit_index, trade.pnl))
        trade_index += 1
        index = exit_index + 1
        if state.kill_switch:
            break

    # Rebuild an equity curve on the *same bar grid* as the strategy backtest so
    # that annualised metrics stay comparable.
    curve: list[dict[str, Any]] = []
    pnl_by_index: dict[int, float] = {}
    for exit_index, pnl in exit_pnl:
        pnl_by_index[exit_index] = pnl_by_index.get(exit_index, 0.0) + pnl
    running = request.starting_equity
    for bar in range(total):
        running += pnl_by_index.get(bar, 0.0)
        curve.append(
            {
                "time": int(timestamps[bar]),
                "equity": round(running, 4),
                "balance": round(running, 4),
                "drawdown": 0.0,
            }
        )

    metrics = compute_metrics(curve, ledger.trades, request.starting_equity, bars_per_year)
    return metrics


def random_signal_baseline(
    candles: pd.DataFrame,
    request: Any,
    *,
    trials: int = 200,
    seed: int = 20240101,
    settings: Settings | None = None,
    spec: InstrumentSpec | None = None,
    metric_names: Sequence[str] = DEFAULT_METRICS,
) -> NullDistribution:
    """Build the random-entry null distribution for the given candles."""
    if candles is None or candles.empty:
        raise ValueError("行情数据为空，无法建立随机对照分布。")

    highs = candles["high"].to_numpy(dtype="float64")
    lows = candles["low"].to_numpy(dtype="float64")
    opens = candles["open"].to_numpy(dtype="float64")
    closes = candles["close"].to_numpy(dtype="float64")
    timestamps = candles["ts"].to_numpy(dtype="int64")
    atr = wilder_atr(highs, lows, closes, 14)

    widths, long_share = _strategy_geometry(candles, request, highs, lows, closes, atr)
    risk = RiskManager(_shadow_settings(request, settings), spec)
    bars_per_year = safe_div(
        365 * 24 * 3_600_000, timeframe_to_ms(request.timeframe), 35_040.0
    )

    distribution = NullDistribution(trials=trials)
    for trial_index in range(max(1, trials)):
        rng = random.Random(seed + trial_index)
        metrics = _simulate_random_trial(
            candles,
            request,
            rng,
            widths,
            long_share,
            highs,
            lows,
            opens,
            closes,
            timestamps,
            atr,
            risk,
            bars_per_year,
        )
        for metric in metric_names:
            if not hasattr(distribution, metric):
                continue
            getattr(distribution, metric).append(float(metrics.get(metric, 0.0)))
    return distribution


def compare_to_null(
    observed: Mapping[str, float],
    null: NullDistribution,
    *,
    metric: str = "avg_r",
    alpha: float = 0.05,
) -> SignificanceResult:
    """Compare one observed metric against the null distribution."""
    if metric not in DEFAULT_METRICS:
        raise KeyError(f"未知的对照指标：{metric}")
    value = float(observed.get(metric, 0.0))
    null_mean = null.mean(metric)
    null_std = null.stdev(metric)
    if null_std > 0:
        z_score = (value - null_mean) / null_std
    else:
        z_score = 0.0
    p_value = float(norm.sf(z_score))
    p_value = min(1.0, max(0.0, p_value))
    percentile = null.percentile(metric, value)
    passed = bool(p_value < alpha and percentile >= 95.0)

    if passed:
        verdict = "通过显著性检验：表现显著优于随机入场"
        detail = (
            f"观测 {metric} = {value:.4f}，零假设均值 {null_mean:.4f}"
            f"（标准差 {null_std:.4f}），单侧 p = {p_value:.4f} < {alpha}，"
            f"位于随机对照分布的 {percentile:.1f} 百分位。"
        )
    else:
        verdict = "未检出统计优势：与随机入场无显著差异"
        detail = (
            f"观测 {metric} = {value:.4f}，零假设均值 {null_mean:.4f}"
            f"（标准差 {null_std:.4f}），单侧 p = {p_value:.4f}，"
            f"位于随机对照分布的 {percentile:.1f} 百分位，未达 {alpha:.2f} 显著性阈值与 95% 百分位门槛。"
        )

    return SignificanceResult(
        passed=passed,
        metric=metric,
        observed=value,
        null_mean=null_mean,
        null_std=null_std,
        z_score=z_score,
        p_value=p_value,
        percentile=percentile,
        alpha=alpha,
        trials=null.trials,
        verdict=verdict,
        detail=detail,
    )


def significance_report(
    candles: pd.DataFrame,
    request: Any,
    observed: Mapping[str, float],
    *,
    trials: int = 200,
    seed: int = 20240101,
    alpha: float = 0.05,
    metric: str = "avg_r",
    settings: Settings | None = None,
    spec: InstrumentSpec | None = None,
) -> dict[str, Any]:
    """Full significance report: observed metric vs the random-entry null."""
    null = random_signal_baseline(
        candles,
        request,
        trials=trials,
        seed=seed,
        settings=settings,
        spec=spec,
    )
    result = compare_to_null(observed, null, metric=metric, alpha=alpha)
    return {
        "result": result.to_dict(),
        "null": null.to_dict(),
        "baseline": "随机入场对照（同一成本模型、同一风险模型、同一出场几何）",
    }


def observed_metrics(metrics: Mapping[str, Any]) -> dict[str, float]:
    """Project a metrics dictionary onto the comparable subset."""
    return {name: float(metrics.get(name, 0.0) or 0.0) for name in DEFAULT_METRICS}


def trades_as_records(trades: Sequence[TradeRecord]) -> list[dict[str, Any]]:
    """Serialise trades for API payloads."""
    return [trade.to_dict() for trade in trades]
