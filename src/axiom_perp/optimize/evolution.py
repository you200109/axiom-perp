"""Self-iteration loop driven by :class:`~axiom_perp.config.EvolutionConfig`.

The loop is intentionally conservative:

* It only ever runs when ``settings.evolution.enabled`` is true; the default is
  off, so a fresh install never mutates its own settings.
* It reuses :class:`~axiom_perp.optimize.walker.WalkForwardOptimizer`, which
  already enforces the out-of-sample gates (trades / Sharpe / return), the
  random-entry significance gate and the parameter-plateau check.
* It adopts the promoted parameter set into the persisted ``strategy`` section
  **only** when every gate passed.  A rejected run leaves the settings
  untouched and records the reasons, so a bad candidate can never silently
  degrade the live configuration.
* It never touches live-trading switches - those stay behind their own four
  locks.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from ..backtest.engine import BacktestEngine, BacktestRequest
from ..config import Settings, save_settings
from ..data.service import MarketDataService
from ..utils import utc_now_ms
from .walker import OptimizerResult, WalkForwardOptimizer

ADOPTABLE_KEYS = (
    "min_confidence",
    "min_rr",
    "target_rr",
    "swing_length",
    "order_block_lookback",
    "stop_buffer_atr",
    "signal_cooldown_bars",
    "ote_start",
    "ote_end",
    "risk_per_trade_pct",
)


@dataclass(slots=True)
class EvolutionReport:
    """Outcome of one self-iteration run."""

    id: str
    status: str = "done"
    progress: float = 100.0
    symbol: str = ""
    timeframe: str = ""
    data_source: str = "unknown"
    adopted: bool = False
    params: dict[str, Any] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    significance: dict[str, Any] = field(default_factory=dict)
    plateau: dict[str, Any] = field(default_factory=dict)
    optimizer_id: str = ""
    error: str | None = None
    created_at: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status,
            "progress": round(self.progress, 2),
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "data_source": self.data_source,
            "adopted": self.adopted,
            "params": self.params,
            "reasons": self.reasons,
            "metrics": self.metrics,
            "significance": self.significance,
            "plateau": self.plateau,
            "optimizer_id": self.optimizer_id,
            "error": self.error,
            "created_at": self.created_at,
        }


class EvolutionLoop:
    """Runs one walk-forward iteration and adopts the result only if it is safe."""

    def __init__(
        self,
        settings: Settings,
        data: MarketDataService | None = None,
        optimizer: WalkForwardOptimizer | None = None,
        storage: Any = None,
    ) -> None:
        self.settings = settings
        self.data = data or MarketDataService(settings)
        self.backtest_engine = BacktestEngine(settings)
        self.optimizer = optimizer or WalkForwardOptimizer(settings, self.backtest_engine)
        self.storage = storage

    # ------------------------------------------------------------------ helpers
    def _adoption_reasons(self, result: OptimizerResult) -> list[str]:
        """Explain why a candidate may or may not be adopted."""
        reasons: list[str] = []
        if result.status != "done":
            return [result.error or f"优化器状态为 {result.status}"]
        best = result.best
        if not best:
            return [result.note or "优化器未产出候选参数"]
        params = dict(best.get("params") or {})
        if not params:
            return ["候选参数为空"]
        significance = best.get("significance") or {}
        verdict = (significance.get("result") or {}).get("passed")
        if result.significance_enabled and verdict is not True:
            reasons.append("随机对照显著性检验未通过")
        gates = best.get("oos_gates") or {}
        if gates.get("passed") is not True:
            reasons.extend(gates.get("reasons") or ["样本外质量门槛未通过"])
        plateau = best.get("plateau") or {}
        if plateau.get("flat") is not True:
            reasons.append(plateau.get("note") or "参数平原检测未通过")
        unknown = [name for name in params if name not in ADOPTABLE_KEYS]
        if unknown:
            reasons.append(f"参数不在可采纳白名单内：{', '.join(sorted(unknown))}")
        return reasons

    def _persist(self, report: EvolutionReport) -> None:
        if self.storage is None:
            return
        try:
            self.storage.start_run(
                report.id,
                "evolution",
                symbol=report.symbol,
                timeframe=report.timeframe,
                params={"symbol": report.symbol, "timeframe": report.timeframe},
                started_at=report.created_at or utc_now_ms(),
            )
            self.storage.finish_run(
                report.id,
                status=report.status,
                summary=report.to_dict(),
                error=report.error,
                finished_at=utc_now_ms(),
            )
        except Exception:  # pragma: no cover - history must never break the loop
            pass

    # --------------------------------------------------------------------- run
    def run_once(self, *, seed: int = 20240101, trials: int | None = None) -> EvolutionReport:
        """Run one iteration and return the report (never raises)."""
        config = self.settings.evolution
        report = EvolutionReport(
            id=f"evo-{utc_now_ms()}-{abs(hash(config.symbol)) % 9973:04d}",
            symbol=config.symbol,
            timeframe=config.timeframe,
            created_at=utc_now_ms(),
        )
        try:
            frame = self.data.candles(config.symbol, config.timeframe, limit=int(config.limit))
            report.data_source = self.data.source
            request: BacktestRequest = self.backtest_engine.build_request(
                {"symbol": config.symbol, "timeframe": config.timeframe, "limit": config.limit}
            )
            result = self.optimizer.optimize(
                frame,
                request,
                trials=int(trials if trials is not None else config.trials),
                seed=seed,
                data_source=self.data.source,
                min_oos_trades=config.min_oos_trades,
                min_oos_sharpe=config.min_oos_sharpe,
                min_oos_return_pct=config.min_oos_return_pct,
            )
            report.optimizer_id = result.id
            report.metrics = dict((result.best or {}).get("metrics") or {})
            report.significance = dict((result.best or {}).get("significance") or {})
            report.plateau = dict((result.best or {}).get("plateau") or {})
            reasons = self._adoption_reasons(result)
            if reasons:
                report.reasons = reasons
                report.status = "done" if result.status == "done" else result.status
                report.error = result.error
            else:
                params = {
                    name: value
                    for name, value in (result.best or {}).get("params", {}).items()
                    if name in ADOPTABLE_KEYS
                }
                report.params = dict(params)
                report.adopted = True
                patch: dict[str, Any] = {}
                strategy_patch: dict[str, Any] = {}
                for name, value in params.items():
                    if name == "risk_per_trade_pct":
                        patch.setdefault("trading", {})[name] = float(value)
                    else:
                        strategy_patch[name] = value
                if strategy_patch:
                    patch["strategy"] = strategy_patch
                if patch:
                    self.settings = save_settings(patch)
                    self.optimizer.settings = self.settings
                    self.backtest_engine.settings = self.settings
                report.reasons = ["全部闸门通过，参数已写入 settings.json"]
        except Exception as exc:  # noqa: BLE001 - the loop must survive
            report.status = "failed"
            report.error = f"{type(exc).__name__}: {exc}"
            report.reasons = [report.error]
        self._persist(report)
        return report

    # ----------------------------------------------------------------- history
    def history(self, limit: int = 20) -> list[dict[str, Any]]:
        """Most recent evolution runs, newest first."""
        if self.storage is None:
            return []
        try:
            rows = self.storage.list_runs(kind="evolution", limit=limit)
        except Exception:  # pragma: no cover
            return []
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                out.append(json.loads(row.get("summary_json") or "{}"))
            except (TypeError, ValueError):
                continue
        return out
