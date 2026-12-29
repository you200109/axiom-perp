"""Performance metrics for a closed equity curve and trade list."""

from __future__ import annotations
import math
from typing import Any, Iterable

from ..execution.models import TradeRecord
from ..utils import safe_div


def _returns(equity: list[float]) -> list[float]:
    out: list[float] = []
    for previous, current in zip(equity, equity[1:]):
        base = previous if previous else 0.0
        out.append(safe_div(current - previous, base, 0.0))
    return out


def max_drawdown_pct(equity: Iterable[float]) -> float:
    """Peak-to-trough drawdown in percent (positive number)."""
    peak = None
    worst = 0.0
    for value in equity:
        if peak is None or value > peak:
            peak = value
        if peak:
            worst = max(worst, (peak - value) / peak * 100.0)
    return worst


def compute_metrics(
    equity_curve: list[dict[str, Any]],
    trades: list[TradeRecord],
    starting_equity: float,
    bars_per_year: float = 35_040.0,
) -> dict[str, Any]:
    """Compute the metric suite exposed by the API and the UI."""
    equity_values = [float(point.get("equity", starting_equity)) for point in equity_curve]
    if not equity_values:
        equity_values = [float(starting_equity)]
    final_equity = equity_values[-1]
    total_return_pct = safe_div(final_equity - starting_equity, starting_equity, 0.0) * 100.0

    step_returns = _returns(equity_values)
    count = len(step_returns)
    if count >= 2:
        mean = sum(step_returns) / count
        variance = sum((value - mean) ** 2 for value in step_returns) / (count - 1)
        std = math.sqrt(variance)
        sharpe = safe_div(mean, std, 0.0) * math.sqrt(bars_per_year) if std > 0 else 0.0
        downside = [min(value, 0.0) for value in step_returns]
        down_variance = sum(value**2 for value in downside) / count
        down_std = math.sqrt(down_variance)
        sortino = safe_div(mean, down_std, 0.0) * math.sqrt(bars_per_year) if down_std > 0 else 0.0
    else:
        sharpe = 0.0
        sortino = 0.0

    drawdown = max_drawdown_pct(equity_values)
    gross_profit = sum(trade.pnl for trade in trades if trade.pnl > 0)
    gross_loss = abs(sum(trade.pnl for trade in trades if trade.pnl < 0))
    if gross_loss > 0:
        profit_factor = gross_profit / gross_loss
    else:
        profit_factor = 999.0 if gross_profit > 0 else 0.0
    wins = [trade for trade in trades if trade.pnl > 0]
    losses = [trade for trade in trades if trade.pnl < 0]
    win_rate_pct = safe_div(len(wins), len(trades), 0.0) * 100.0
    avg_r = sum(trade.r_multiple for trade in trades) / len(trades) if trades else 0.0
    expectancy = sum(trade.pnl for trade in trades) / len(trades) if trades else 0.0
    total_fees = sum(trade.fees for trade in trades)
    total_funding = sum(trade.funding for trade in trades)
    avg_bars = (
        sum(trade.duration_bars for trade in trades) / len(trades) if trades else 0.0
    )
    # Avoid extrapolating a few days of returns into absurd annualized numbers (e.g. Calmar 65).
    span_years = len(equity_values) / max(bars_per_year, 1.0)
    if len(equity_values) >= 500 and span_years >= 30.0 / 365.0 and final_equity > 0 and starting_equity > 0:
        annualized_pct = ((final_equity / starting_equity) ** (1.0 / span_years) - 1.0) * 100.0
    else:
        annualized_pct = total_return_pct
    calmar = safe_div(annualized_pct, drawdown, 0.0) if drawdown > 0 else 0.0
    best = max((trade.pnl for trade in trades), default=0.0)
    worst = min((trade.pnl for trade in trades), default=0.0)

    return {
        "total_return_pct": round(total_return_pct, 4),
        "max_drawdown_pct": round(drawdown, 4),
        "sharpe": round(sharpe, 4),
        "sortino": round(sortino, 4),
        "profit_factor": round(profit_factor, 4),
        "win_rate_pct": round(win_rate_pct, 4),
        "trades": len(trades),
        "avg_r": round(avg_r, 4),
        "expectancy": round(expectancy, 4),
        "calmar": round(calmar, 4),
        "final_equity": round(final_equity, 4),
        "starting_equity": round(starting_equity, 4),
        "total_fees": round(total_fees, 4),
        "total_funding": round(total_funding, 4),
        "avg_bars_held": round(avg_bars, 2),
        "wins": len(wins),
        "losses": len(losses),
        "best_trade": round(best, 4),
        "worst_trade": round(worst, 4),
        "annualized_pct": round(annualized_pct, 4),
    }

