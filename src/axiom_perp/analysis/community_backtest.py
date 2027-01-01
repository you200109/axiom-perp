"""Backtest runner for the community-port candidate signals (``cm_*``).

``BacktestEngine.run`` in :mod:`axiom_perp.backtest.engine` hard-codes
``SMCEngine(strategy).run(...)`` as the signal source.  The community port
(:mod:`axiom_perp.analysis.community_detector`) emits signals in the same
``Signal`` shape but is *not* wired into the shared engine/validation files
(they are edited by other threads of the project, so this module stays a
separate, additive file).

This runner therefore does two things without touching any shared module:

1. :class:`CommunityBacktestEngine` - a drop-in subclass of ``BacktestEngine``
   whose :meth:`run` swaps only the signal source: it builds the community
   detector's signals for ``request`` (subset chosen by ``enabled_strategies``),
   then lets the *shared* ``BacktestEngine.run`` machinery do the rest by
   temporarily serving those signals through a tiny shim engine object that
   exposes ``.run(candles, symbol, timeframe) -> object with .signals``.

   Because the shared engine is still the one doing costing, risk, exits and
   metrics, the community results are directly comparable with the built-in
   strategies on the same data and request.

2. :func:`community_significance_report` - the same random-entry null gate that
   :func:`axiom_perp.backtest.validation.significance_report` runs, except the
   random trials are calibrated on the *community* signals' stop widths and
   long share instead of the SMC engine's.

Both helpers are used by ``scripts/compare_community_smc.py`` and by the tests
in ``tests/test_community_detector.py``.
"""

from __future__ import annotations

import random
import threading
from dataclasses import replace
from typing import Any, Sequence

import numpy as np
import pandas as pd

from ..backtest import engine as _shared_engine
from ..backtest.engine import BacktestEngine, BacktestRequest, BacktestResult
from ..backtest import validation as _validation
from ..backtest.validation import (
    DEFAULT_METRICS,
    NullDistribution,
    compare_to_null,
)
from ..config import Settings
from ..data.models import InstrumentSpec
from ..risk.manager import RiskManager
from ..utils import safe_div, timeframe_to_ms
from .community_detector import (
    COMMUNITY_SIGNAL_LABELS,
    CommunityAnalysis,
    CommunityConfig,
    CommunityDetector,
)
from .indicators import wilder_atr

__all__ = [
    "COMMUNITY_STRATEGIES",
    "CommunityBacktestEngine",
    "community_config_from_request",
    "community_signals",
    "community_signal_geometry",
    "community_backtest",
    "community_significance_report",
]

#: Strategy codes understood by the community detector.
COMMUNITY_STRATEGIES: tuple[str, ...] = tuple(COMMUNITY_SIGNAL_LABELS)

#: Confidence the community port assigns to its candidate signals.  The values
#: are deliberately below the production ``min_confidence`` gate (68) because a
#: candidate has to *earn* promotion through the significance gate first: the
#: default request for a community backtest sets ``min_confidence=0`` so every
#: candidate is measured, and the adoption decision is made on the gate.
COMMUNITY_CONFIDENCE_NOTE = (
    "Community signals carry a synthetic confidence in [45, 80]; run them with "
    "min_confidence=0 so the significance gate, not the confidence filter, decides."
)


def community_config_from_request(request: BacktestRequest) -> CommunityConfig:
    """Map a :class:`BacktestRequest` onto the detector configuration."""
    return CommunityConfig(
        swing_length=int(request.swing_length),
        stop_buffer_atr=float(request.stop_buffer_atr),
        target_rr=float(request.target_rr),
        sweep_lookback=int(request.sweep_lookback),
        signal_cooldown_bars=int(request.signal_cooldown_bars),
        enabled_signals=tuple(
            name for name in request.enabled_strategies if name in COMMUNITY_SIGNAL_LABELS
        )
        or tuple(COMMUNITY_SIGNAL_LABELS),
    )


def community_signals(
    candles: pd.DataFrame,
    request: BacktestRequest,
    config: CommunityConfig | None = None,
) -> CommunityAnalysis:
    """Run the detector for ``request`` (no confidence gate applied)."""
    cfg = config or community_config_from_request(request)
    return CommunityDetector(cfg).run(candles, request.symbol, request.timeframe)


class _SignalShim:
    """Minimal stand-in for ``SMCEngine`` that serves pre-computed signals."""

    def __init__(self, signals: Sequence[Any]) -> None:
        self._signals = list(signals)
        self.signals = list(signals)

    def run(self, candles: pd.DataFrame, symbol: str, timeframe: str) -> "_SignalShim":  # noqa: ARG002
        return self


# ``BacktestEngine.run`` resolves ``SMCEngine`` in its own module globals, so the
# only way to swap the signal source from a separate file is to rebind that
# symbol for the duration of the call.  A lock keeps concurrent runs sane.
_ENGINE_PATCH_LOCK = threading.Lock()


class CommunityBacktestEngine(BacktestEngine):
    """``BacktestEngine`` whose entries come from the community detector.

    ``enabled_strategies`` on the request selects which ``cm_*`` strategies
    are traded (``cm_ifvg``, ``cm_smc``, ``cm_pb``).  Everything else - costs,
    leverage, cross/liquidation logic, exits, funding, metrics - is the shared
    engine, untouched.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        spec: InstrumentSpec | None = None,
        config: CommunityConfig | None = None,
    ) -> None:
        super().__init__(settings=settings, spec=spec)
        self.community_config = config

    def run(
        self,
        candles: pd.DataFrame,
        request: BacktestRequest | None = None,
        data_source: str = "unknown",
    ) -> BacktestResult:
        request = request or self.build_request()
        selected = [name for name in request.enabled_strategies if name in COMMUNITY_SIGNAL_LABELS]
        if not selected:
            raise ValueError(
                "CommunityBacktestEngine needs at least one of "
                f"{sorted(COMMUNITY_SIGNAL_LABELS)} in request.enabled_strategies"
            )
        config = self.community_config or community_config_from_request(request)
        # The detector only emits the strategies listed in its config; honour the
        # request as the single source of truth for which ones are traded.
        config = replace(config, enabled_signals=tuple(selected))
        analysis = CommunityDetector(config).run(candles, request.symbol, request.timeframe)
        signals = list(analysis.signals)

        with _ENGINE_PATCH_LOCK:
            original = _shared_engine.SMCEngine
            try:
                _shared_engine.SMCEngine = lambda strategy: _SignalShim(signals)  # type: ignore[assignment]
                result = BacktestEngine.run(self, candles, request, data_source)
            finally:
                _shared_engine.SMCEngine = original
        return result


def community_signal_geometry(
    analysis: CommunityAnalysis,
    atr: np.ndarray,
) -> tuple[list[float], float]:
    """Stop widths in ATR and long share of the community signals."""
    widths: list[float] = []
    longs = 0
    total = 0
    for signal in analysis.signals:
        index = max(0, min(int(signal.index), len(atr) - 1))
        atr_value = float(atr[index]) if len(atr) else 0.0
        if atr_value <= 0:
            continue
        widths.append(abs(float(signal.entry) - float(signal.stop)) / atr_value)
        longs += 1 if signal.side == "long" else 0
        total += 1
    long_share = longs / total if total else 0.5
    return widths, long_share


def community_backtest(
    candles: pd.DataFrame,
    request: BacktestRequest,
    *,
    settings: Settings | None = None,
    spec: InstrumentSpec | None = None,
    config: CommunityConfig | None = None,
    data_source: str = "unknown",
) -> BacktestResult:
    """Convenience wrapper returning the :class:`BacktestResult`."""
    engine = CommunityBacktestEngine(settings=settings, spec=spec, config=config)
    return engine.run(candles, request, data_source=data_source)


def community_significance_report(
    candles: pd.DataFrame,
    request: BacktestRequest,
    observed: dict[str, Any],
    *,
    trials: int = 200,
    seed: int = 20240101,
    alpha: float = 0.05,
    metric: str = "avg_r",
    settings: Settings | None = None,
    spec: InstrumentSpec | None = None,
    config: CommunityConfig | None = None,
    metric_names: Sequence[str] = DEFAULT_METRICS,
) -> dict[str, Any]:
    """Random-entry null gate calibrated on the community signals.

    Mirrors :func:`axiom_perp.backtest.validation.significance_report` but
    samples the random trials' stop widths and long share from the community
    detector instead of from ``SMCEngine``.
    """
    highs = candles["high"].to_numpy(dtype="float64")
    lows = candles["low"].to_numpy(dtype="float64")
    opens = candles["open"].to_numpy(dtype="float64")
    closes = candles["close"].to_numpy(dtype="float64")
    timestamps = candles["ts"].to_numpy(dtype="int64")
    atr = wilder_atr(highs, lows, closes, 14)

    analysis = community_signals(candles, request, config)
    widths, long_share = community_signal_geometry(analysis, atr)
    risk = RiskManager(_validation._shadow_settings(request, settings), spec)
    bars_per_year = safe_div(
        365 * 24 * 3_600_000, timeframe_to_ms(request.timeframe), 35_040.0
    )

    distribution = NullDistribution(trials=trials)
    for trial_index in range(max(1, trials)):
        rng = random.Random(seed + trial_index)
        metrics = _validation._simulate_random_trial(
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
        for name in metric_names:
            if not hasattr(distribution, name):
                continue
            getattr(distribution, name).append(float(metrics.get(name, 0.0)))

    result = compare_to_null(observed, distribution, metric=metric, alpha=alpha)
    return {
        "result": result.to_dict(),
        "null": distribution.to_dict(),
        "baseline": "随机入场对照（同一成本模型、同一风险模型、同一出场几何；宽度/多空比例取自社区候选信号）",
        "signals": len(analysis.signals),
        "widths_mean_atr": float(sum(widths) / len(widths)) if widths else 0.0,
        "long_share": float(long_share),
    }
