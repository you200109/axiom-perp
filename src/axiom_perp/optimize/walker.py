"""Walk-forward optimisation with Optuna and a statistical significance gate.

Design rules that keep the optimiser honest:

- Search happens on a training slice only; the strongest candidates are then
  re-scored on a strictly later out-of-sample window.
- Every candidate must also beat a *random-entry* null hypothesis
  (:mod:`axiom_perp.backtest.validation`) before it may be promoted.  A
  parameter set that merely looks good in-sample is never promoted.
- The promoted set is probed on a parameter plateau; a lone profitable spike
  surrounded by losing neighbours is flagged as suspected overfitting.

References
----------
* ``https://github.com/optuna/optuna`` - TPE sampler (MIT).
* ``https://github.com/FibAlgo/smart-money-concepts-backtest`` - random
  control methodology for SMC rules.
"""

from __future__ import annotations
import random
import uuid
from dataclasses import dataclass, field, replace
from typing import Any

import optuna
import pandas as pd

from ..backtest.engine import BacktestEngine, BacktestRequest
from ..backtest.validation import compare_to_null, observed_metrics, random_signal_baseline
from ..config import Settings
from ..utils import clamp

optuna.logging.set_verbosity(optuna.logging.WARNING)


DEFAULT_SPACE = {
    "min_confidence": (45.0, 90.0),
    "min_rr": (1.0, 3.0),
    "target_rr": (1.5, 4.0),
    "swing_length": (2, 6),
    "order_block_lookback": (6, 20),
    "stop_buffer_atr": (0.05, 0.6),
    "signal_cooldown_bars": (2, 16),
    "ote_start": (0.55, 0.68),
    "ote_end": (0.72, 0.86),
    "risk_per_trade_pct": (0.5, 2.0),
}

INTEGER_PARAMS = {"swing_length", "order_block_lookback", "signal_cooldown_bars"}


@dataclass(slots=True)
class ParameterSpace:
    """Bounds for the tunables."""

    bounds: dict[str, tuple[float, float]] = field(
        default_factory=lambda: dict(DEFAULT_SPACE)
    )
    integer_params: set[str] = field(default_factory=lambda: set(INTEGER_PARAMS))

    def sample(self, rng: random.Random) -> dict[str, float]:
        """Draw one random parameter set."""
        params: dict[str, float] = {}
        for name, (low, high) in self.bounds.items():
            if name in self.integer_params:
                params[name] = float(rng.randint(int(low), int(high)))
            else:
                params[name] = round(rng.uniform(low, high), 4)
        return params

    def clip(self, params: dict[str, float]) -> dict[str, float]:
        """Clamp a parameter set back into the valid box."""
        out: dict[str, float] = {}
        for name, (low, high) in self.bounds.items():
            value = float(params.get(name, low))
            if name in self.integer_params:
                out[name] = float(int(round(clamp(value, low, high))))
            else:
                out[name] = round(clamp(value, low, high), 4)
        return out

    def neighbourhood(self, params: dict[str, float], rng: random.Random) -> dict[str, float]:
        """A small perturbation of ``params`` - used to check parameter smoothness."""
        out = dict(params)
        for name, (low, high) in self.bounds.items():
            if rng.random() > 0.4:
                continue
            span = (high - low) * 0.15
            value = float(params.get(name, low)) + rng.uniform(-span, span)
            if name in self.integer_params:
                out[name] = float(int(round(clamp(value, low, high))))
            else:
                out[name] = round(clamp(value, low, high), 4)
        return out

    def suggest(self, trial: optuna.Trial) -> dict[str, float]:
        """Ask Optuna for one parameter set using the configured bounds."""
        params: dict[str, float] = {}
        for name, (low, high) in self.bounds.items():
            if name in self.integer_params:
                params[name] = float(trial.suggest_int(name, int(low), int(high)))
            else:
                params[name] = round(trial.suggest_float(name, float(low), float(high)), 4)
        return params


@dataclass(slots=True)
class TrialResult:
    """One evaluated parameter set."""

    params: dict[str, float]
    score: float
    metrics: dict[str, Any]
    train_metrics: dict[str, Any] = field(default_factory=dict)
    oos_metrics: dict[str, Any] = field(default_factory=dict)
    oos_score: float = 0.0
    oos_trades: int = 0
    rank: int = 0
    significance: dict[str, Any] = field(default_factory=dict)
    plateau: dict[str, Any] = field(default_factory=dict)
    oos_gates: dict[str, Any] = field(default_factory=dict)
    eligible: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "params": self.params,
            "score": round(self.score, 4),
            "metrics": self.metrics,
            "train_metrics": self.train_metrics,
            "oos_metrics": self.oos_metrics,
            "oos_score": round(self.oos_score, 4),
            "oos_trades": self.oos_trades,
            "rank": self.rank,
            "significance": self.significance,
            "plateau": self.plateau,
            "oos_gates": self.oos_gates,
            "eligible": self.eligible,
        }


@dataclass(slots=True)
class OptimizerResult:
    """Serialisable optimiser output."""

    id: str
    status: str = "done"
    progress: float = 100.0
    best: dict[str, Any] | None = None
    results: list[dict[str, Any]] = field(default_factory=list)
    data_source: str = "unknown"
    error: str | None = None
    train_ratio: float = 0.7
    warmup_bars: int = 200
    note: str = ""
    sampler: str = "optuna-tpe"
    significance_enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status,
            "progress": round(self.progress, 2),
            "best": self.best,
            "results": self.results,
            "data_source": self.data_source,
            "error": self.error,
            "train_ratio": self.train_ratio,
            "warmup_bars": self.warmup_bars,
            "note": self.note,
            "sampler": self.sampler,
            "significance_enabled": self.significance_enabled,
        }


@dataclass(slots=True)
class OOSGates:
    """Minimum out-of-sample quality a candidate must clear before promotion."""

    min_trades: int = 8
    min_sharpe: float = 0.0
    min_return_pct: float = -2.0

    def reasons(self, oos_metrics: dict[str, Any]) -> list[str]:
        """Human-readable list of failed gates (empty when everything passes)."""
        failed: list[str] = []
        trades = int(oos_metrics.get("trades", 0) or 0)
        if trades < self.min_trades:
            failed.append(f"样本外成交 {trades} 笔 < 最低 {self.min_trades} 笔")
        sharpe = float(oos_metrics.get("sharpe", 0.0) or 0.0)
        if sharpe < self.min_sharpe:
            failed.append(f"样本外夏普 {sharpe:.3f} < 最低 {self.min_sharpe:.3f}")
        total_return = float(oos_metrics.get("total_return_pct", 0.0) or 0.0)
        if total_return < self.min_return_pct:
            failed.append(f"样本外收益 {total_return:.2f}% < 最低 {self.min_return_pct:.2f}%")
        return failed

    def passed(self, oos_metrics: dict[str, Any]) -> bool:
        return not self.reasons(oos_metrics)

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_trades": self.min_trades,
            "min_sharpe": self.min_sharpe,
            "min_return_pct": self.min_return_pct,
        }


def score_metrics(metrics: dict[str, Any], min_trades: int = 4) -> float:
    """Composite objective: risk-adjusted return with an explicit sample-size gate."""
    trades = int(metrics.get("trades", 0))
    if trades < min_trades:
        return -999.0 + trades
    sharpe = clamp(float(metrics.get("sharpe", 0.0)), -5.0, 10.0)
    profit_factor = clamp(float(metrics.get("profit_factor", 0.0)), 0.0, 10.0)
    total_return = float(metrics.get("total_return_pct", 0.0))
    drawdown = float(metrics.get("max_drawdown_pct", 0.0))
    win_rate = float(metrics.get("win_rate_pct", 0.0))
    score = (
        0.55 * sharpe
        + 0.30 * (profit_factor - 1.0)
        + 0.02 * total_return
        - 0.04 * drawdown
        + 0.10 * (win_rate - 50.0) / 50.0
    )
    return round(score, 6)


class WalkForwardOptimizer:
    """Random search on a training slice, validated on a later out-of-sample slice."""

    def __init__(self, settings: Settings | None = None, engine: BacktestEngine | None = None) -> None:
        self.settings = settings or Settings()
        self.engine = engine or BacktestEngine(self.settings)
        self.space = ParameterSpace()

    # ------------------------------------------------------------- utilities
    @staticmethod
    def _split_index(total: int, ratio: float) -> int:
        return max(60, min(total - 60, int(total * ratio)))

    def _apply(self, request: BacktestRequest, params: dict[str, float]) -> BacktestRequest:
        for key, value in params.items():
            if hasattr(request, key):
                current = getattr(request, key)
                if isinstance(current, bool):
                    continue
                setattr(request, key, type(current)(value))
        return request

    def _window(
        self, candles: pd.DataFrame, start: int, end: int, warmup: int
    ) -> pd.DataFrame:
        left = max(0, start - warmup)
        return candles.iloc[left:end].reset_index(drop=True)

    # ----------------------------------------------------------------- gates
    def _significance(
        self,
        candles: pd.DataFrame,
        request: BacktestRequest,
        metrics: dict[str, Any],
        *,
        trials: int,
        seed: int,
        alpha: float,
    ) -> dict[str, Any]:
        """Compare an out-of-sample result against the random-entry null."""
        null = random_signal_baseline(
            candles,
            request,
            trials=trials,
            seed=seed,
            settings=self.settings,
            spec=self.engine.spec,
        )
        result = compare_to_null(observed_metrics(metrics), null, metric="avg_r", alpha=alpha)
        return {"result": result.to_dict(), "null": null.to_dict()}

    def _plateau(
        self,
        candles: pd.DataFrame,
        request: BacktestRequest,
        params: dict[str, float],
        *,
        samples: int,
        seed: int,
    ) -> dict[str, Any]:
        """Probe the neighbourhood of ``params`` for a smooth profit plateau."""
        if samples <= 0:
            return {
                "samples": 0,
                "profitable_ratio": 1.0,
                "flat": True,
                "note": "未执行参数平原检测。",
            }
        rng = random.Random(seed)
        profitable = 0
        scored = 0
        for _ in range(samples):
            neighbour = self.space.neighbourhood(params, rng)
            request_n = self._apply(self._clone(request), neighbour)
            try:
                result = self.engine.run(candles, request_n, "plateau")
            except Exception:  # pragma: no cover - a broken neighbour must not abort the run
                continue
            scored += 1
            if float(result.metrics.get("avg_r", 0.0)) > 0.0:
                profitable += 1
        ratio = (profitable / scored) if scored else 0.0
        flat = ratio >= 0.6
        return {
            "samples": scored,
            "profitable_ratio": round(ratio, 4),
            "flat": flat,
            "note": (
                "参数邻域盈利比例正常，未见明显过拟合尖峰。"
                if flat
                else "参数尖峰（疑似过拟合）：邻域参数多数亏损。"
            ),
        }

    # ---------------------------------------------------------------- search
    def optimize(
        self,
        candles: pd.DataFrame,
        request: BacktestRequest,
        trials: int = 24,
        seed: int = 20240101,
        data_source: str = "unknown",
        train_ratio: float = 0.7,
        top_k: int = 3,
        progress_cb: Any = None,
        significance_trials: int = 60,
        alpha: float = 0.05,
        enable_significance: bool = True,
        plateau_samples: int = 20,
        min_oos_trades: int | None = None,
        min_oos_sharpe: float | None = None,
        min_oos_return_pct: float | None = None,
    ) -> OptimizerResult:
        """Run the search and return the walk-forward report.

        Candidates are promoted only when they clear **all** of:

        * the random-entry significance gate (when enabled),
        * the out-of-sample quality gates (``min_oos_trades`` /
          ``min_oos_sharpe`` / ``min_oos_return_pct``; defaults taken from the
          persisted ``evolution`` settings), and
        * the parameter-plateau check (a lone spike in a losing neighbourhood
          is treated as overfitting).

        ``None`` for a gate argument means "use the configured default"; pass
        ``0`` / ``-inf`` to disable that individual gate.
        """
        evolution = getattr(self.settings, "evolution", None)
        gates = OOSGates(
            min_trades=int(
                min_oos_trades
                if min_oos_trades is not None
                else getattr(evolution, "min_oos_trades", 8)
            ),
            min_sharpe=float(
                min_oos_sharpe
                if min_oos_sharpe is not None
                else getattr(evolution, "min_oos_sharpe", 0.0)
            ),
            min_return_pct=float(
                min_oos_return_pct
                if min_oos_return_pct is not None
                else getattr(evolution, "min_oos_return_pct", -2.0)
            ),
        )
        run_id = f"opt-{uuid.uuid4().hex[:12]}"
        result = OptimizerResult(
            id=run_id,
            data_source=data_source,
            train_ratio=train_ratio,
            significance_enabled=enable_significance,
        )
        total = len(candles)
        if total < 120:
            result.status = "failed"
            result.error = "数据量不足，至少需要 120 根 K 线才能进行样本外验证。"
            return result

        split = self._split_index(total, train_ratio)
        warmup = min(200, max(30, split // 3))
        train_frame = self._window(candles, 0, split, 0)
        test_frame = self._window(candles, split, total, warmup)
        test_start_ts = int(candles["ts"].iloc[split])

        candidates: list[TrialResult] = []
        study = optuna.create_study(
            direction="maximize",
            sampler=optuna.samplers.TPESampler(seed=seed),
        )

        def objective(trial: optuna.Trial) -> float:
            params = self.space.suggest(trial)
            request_i = self._apply(self._clone(request), params)
            train_result = self.engine.run(train_frame, request_i, data_source)
            train_score = score_metrics(train_result.metrics)
            candidates.append(
                TrialResult(
                    params=params,
                    score=train_score,
                    metrics=dict(train_result.metrics),
                    train_metrics=dict(train_result.metrics),
                )
            )
            if progress_cb:
                progress_cb(len(candidates) / max(1, trials) * 80.0)
            return train_score

        study.optimize(objective, n_trials=max(1, trials), catch=())

        candidates.sort(key=lambda item: item.score, reverse=True)
        for rank, candidate in enumerate(candidates, start=1):
            candidate.rank = rank

        # Validate the strongest training candidates on the untouched OOS window.
        for candidate in candidates[: max(1, top_k)]:
            request_o = self._apply(self._clone(request), candidate.params)
            oos_result = self.engine.run(test_frame, request_o, data_source)
            oos_metrics = self._window_metrics(
                oos_result, test_start_ts, request_o.timeframe
            )
            candidate.oos_metrics = oos_metrics
            candidate.oos_score = score_metrics(oos_metrics)
            candidate.oos_trades = int(oos_metrics.get("trades", 0))

        validated = [item for item in candidates if item.oos_metrics]
        pool = validated or candidates

        # Out-of-sample quality gates: a candidate must have enough trades,
        # a non-negative Sharpe and a bounded return before it can be promoted,
        # regardless of how good the in-sample score looked.
        for candidate in pool:
            reasons = (
                gates.reasons(candidate.oos_metrics)
                if candidate.oos_metrics
                else ["缺少样本外验证结果"]
            )
            candidate.oos_gates = {
                "gates": gates.to_dict(),
                "passed": not reasons,
                "reasons": reasons,
            }

        if enable_significance:
            for candidate in pool:
                if not candidate.oos_metrics:
                    candidate.eligible = False
                    continue
                request_s = self._apply(self._clone(request), candidate.params)
                candidate.significance = self._significance(
                    test_frame,
                    request_s,
                    candidate.oos_metrics,
                    trials=significance_trials,
                    seed=seed + candidate.rank,
                    alpha=alpha,
                )
                random_passed = bool(
                    candidate.significance.get("result", {}).get("passed", False)
                )
                candidate.eligible = random_passed and candidate.oos_gates["passed"]
            eligible = [item for item in pool if item.eligible]
        else:
            for candidate in pool:
                candidate.eligible = bool(candidate.oos_gates["passed"])
            eligible = [item for item in pool if item.eligible]

        if eligible:
            best = max(
                eligible, key=lambda item: (item.oos_score if item.oos_metrics else item.score)
            )
            best.plateau = self._plateau(
                test_frame,
                self._apply(self._clone(request), best.params),
                best.params,
                samples=plateau_samples,
                seed=seed + 991,
            )
            promoted = bool(best.plateau.get("flat", True))
            if not promoted:
                # A lone profitable spike surrounded by losing neighbours is
                # the signature of overfitting - refuse to promote it.
                best.eligible = False
            result.best = (
                {
                    "params": best.params,
                    "score": best.oos_score if best.oos_metrics else best.score,
                    "metrics": best.oos_metrics or best.metrics,
                    "train_score": best.score,
                    "train_metrics": best.train_metrics,
                    "significance": best.significance,
                    "plateau": best.plateau,
                    "oos_gates": best.oos_gates,
                }
                if promoted
                else None
            )
            if not promoted:
                result.note = (
                    "候选参数通过了显著性与样本外门槛，但参数邻域多数亏损（疑似过拟合尖峰），"
                    "因此未产出可上线参数。"
                )
        else:
            result.best = None
            any_oos_pass = any(item.oos_gates["passed"] for item in pool)
            if enable_significance and any_oos_pass:
                result.note = (
                    "所有参数集均未通过随机对照显著性检验，未产出可上线的参数；"
                    "这属于有效结论，请勿把样本内收益当作可交易优势。"
                )
            else:
                result.note = (
                    "所有参数集均未通过样本外质量门槛（成交数 / 夏普 / 收益）"
                    "或随机对照显著性检验，未产出可上线参数。"
                )

        result.results = [item.to_dict() for item in candidates]
        result.progress = 100.0
        result.status = "done"
        return result

    @staticmethod
    def _clone(request: BacktestRequest) -> BacktestRequest:
        return replace(request)

    @staticmethod
    def _bars_per_year(timeframe: str) -> float:
        """Annualisation factor for the Sharpe/Sortino ratios of one timeframe."""
        from ..utils import timeframe_to_ms

        try:
            step_ms = int(timeframe_to_ms(timeframe))
        except Exception:
            step_ms = 0
        if step_ms <= 0:
            step_ms = 900_000
        return 365.0 * 86_400_000.0 / step_ms

    @staticmethod
    def _window_metrics(
        result: Any, start_ts: int, timeframe: str = "15m"
    ) -> dict[str, Any]:
        """Recompute metrics for the out-of-sample slice of a backtest result."""
        from ..backtest.metrics import compute_metrics

        curve = [point for point in result.equity_curve if int(point.get("time", 0)) >= start_ts]
        trades = [trade for trade in result.trades if int(trade.get("entry_time", 0)) >= start_ts]
        if not curve:
            return dict(result.metrics)
        starting = float(curve[0].get("equity", result.metrics.get("starting_equity", 0.0)))
        from ..execution.models import TradeRecord

        records = [
            TradeRecord(
                id=trade.get("id", ""),
                symbol=trade.get("symbol", ""),
                side=trade.get("side", "long"),
                strategy=trade.get("strategy", ""),
                entry_time=int(trade.get("entry_time", 0)),
                exit_time=int(trade.get("exit_time", 0)),
                entry=float(trade.get("entry", 0.0)),
                exit=float(trade.get("exit", 0.0)),
                quantity=float(trade.get("quantity", 0.0)),
                pnl=float(trade.get("pnl", 0.0)),
                pnl_pct=float(trade.get("pnl_pct", 0.0)),
                r_multiple=float(trade.get("r_multiple", 0.0)),
                exit_reason=trade.get("exit_reason", ""),
                fees=float(trade.get("fees", 0.0)),
                funding=float(trade.get("funding", 0.0)),
                duration_bars=int(trade.get("duration_bars", 0)),
            )
            for trade in trades
        ]
        return compute_metrics(
            curve, records, starting, WalkForwardOptimizer._bars_per_year(timeframe)
        )

