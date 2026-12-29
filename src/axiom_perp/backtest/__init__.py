"""Backtesting engine and performance metrics."""

from .engine import BacktestEngine, BacktestRequest, BacktestResult
from .metrics import compute_metrics
from .validation import (
    NullDistribution,
    SignificanceResult,
    compare_to_null,
    observed_metrics,
    random_signal_baseline,
    significance_report,
)

__all__ = [
    "BacktestEngine",
    "BacktestRequest",
    "BacktestResult",
    "NullDistribution",
    "SignificanceResult",
    "compute_metrics",
    "compare_to_null",
    "observed_metrics",
    "random_signal_baseline",
    "significance_report",
]

