"""Shared runtime state for the HTTP layer."""

from __future__ import annotations

import threading
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from ..backtest.engine import BacktestEngine, BacktestRequest, BacktestResult
from ..backtest.validation import observed_metrics, significance_report
from ..config import VAR_DIR, Settings, load_settings, save_settings
from ..data.service import MarketDataService
from ..data.coinglass import CoinGlassClient
from ..execution.desk import PaperDesk
from ..execution.live import LiveBroker
from ..optimize.walker import OptimizerResult, WalkForwardOptimizer
from ..storage.db import Storage
from ..utils import utc_now_ms


def _storage_path():
    """SQLite file used for run history and the audit trail."""
    VAR_DIR.mkdir(parents=True, exist_ok=True)
    return VAR_DIR / "axiom.db"


class AppState:
    """Owns the long-lived services used by every request handler."""

    def __init__(self, settings: Settings | None = None, storage: Storage | None = None) -> None:
        self.settings = settings or load_settings()
        self.data = MarketDataService(self.settings)
        self.coinglass = CoinGlassClient()
        self.storage = storage or Storage(_storage_path())
        self.storage.init_schema()
        self.desk = PaperDesk(self.settings, self.data)
        self.backtest_engine = BacktestEngine(self.settings)
        self.optimizer = WalkForwardOptimizer(self.settings, self.backtest_engine)
        self.live = LiveBroker(self.settings)
        self._lock = threading.RLock()
        self._optimizations: dict[str, OptimizerResult] = {}
        self._futures: dict[str, Future] = {}
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="axiom-opt")
        self.webhook_events: list[dict[str, Any]] = []
        self.webhook_times: deque[int] = deque()
        self.webhook_keys: dict[str, int] = {}
        self.started_at = utc_now_ms()

    # --------------------------------------------------------------- settings
    def reload_settings(self) -> Settings:
        """Re-read the persisted settings and push them into the live services."""
        with self._lock:
            self.settings = load_settings()
            self.data.settings = self.settings
            self.desk.settings = self.settings
            self.backtest_engine.settings = self.settings
            self.optimizer.settings = self.settings
            self.live.settings = self.settings
            return self.settings

    def update_settings(self, patch: dict[str, Any]) -> Settings:
        """Persist a settings patch and refresh every dependent service."""
        with self._lock:
            save_settings(patch)
            return self.reload_settings()

    # ------------------------------------------------------------ backtesting
    def run_backtest(self, payload: dict[str, Any]) -> BacktestResult:
        """Fetch candles and execute the backtest synchronously."""
        request = self.backtest_engine.build_request(payload)
        frame = self.data.candles(request.symbol, request.timeframe, request.limit)
        result = self.backtest_engine.run(frame, request, self.data.source)
        result.significance = self._significance(frame, request, result.metrics)
        self.storage.save_backtest(result.to_dict())
        return result

    # ------------------------------------------------------------ significance
    @staticmethod
    def _significance_trials(bars: int) -> int:
        """Scale the random-control trial count with the dataset size."""
        if bars <= 1500:
            return 200
        if bars <= 3000:
            return 120
        return 60

    def _significance(
        self,
        frame: Any,
        request: BacktestRequest,
        metrics: dict[str, Any],
    ) -> dict[str, Any]:
        """Compare a backtest against the random-entry null hypothesis."""
        bars = int(len(frame)) if frame is not None else 0
        if bars < 60 or int(metrics.get("trades", 0)) <= 0:
            return {
                "result": {
                    "passed": False,
                    "verdict": "样本不足，无法进行显著性检验。",
                    "detail": "成交笔数过少，随机对照分布没有比较意义。",
                },
                "null": {},
                "baseline": "随机入场对照（同一成本模型、同一风险模型、同一出场几何）",
            }
        try:
            return significance_report(
                frame,
                request,
                observed_metrics(metrics),
                trials=self._significance_trials(bars),
                seed=20240101,
                settings=self.settings,
                spec=self.backtest_engine.spec,
            )
        except Exception as exc:  # pragma: no cover - never break the backtest
            return {
                "result": {
                    "passed": False,
                    "verdict": "显著性检验执行失败。",
                    "detail": f"{type(exc).__name__}: {exc}",
                },
                "null": {},
                "baseline": "随机入场对照（同一成本模型、同一风险模型、同一出场几何）",
            }

    def validate_significance(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Standalone random-control check for the current settings."""
        request = self.backtest_engine.build_request(payload)
        frame = self.data.candles(request.symbol, request.timeframe, request.limit)
        result = self.backtest_engine.run(frame, request, self.data.source)
        trials = int(payload.get("trials", 120) or 120)
        alpha = float(payload.get("alpha", 0.05) or 0.05)
        metric = str(payload.get("metric", "avg_r") or "avg_r")
        report = significance_report(
            frame,
            request,
            observed_metrics(result.metrics),
            trials=trials,
            seed=int(payload.get("seed", 20240101) or 20240101),
            alpha=alpha,
            metric=metric,
            settings=self.settings,
            spec=self.backtest_engine.spec,
        )
        report["metrics"] = result.metrics
        report["symbol"] = request.symbol
        report["timeframe"] = request.timeframe
        report["data_source"] = self.data.source
        return report

    # ------------------------------------------------------------ optimization
    def start_optimization(self, payload: dict[str, Any]) -> OptimizerResult:
        """Queue an optimization run in the background and return its handle."""
        request: BacktestRequest = self.backtest_engine.build_request(payload)
        trials = int(payload.get("trials", 16) or 16)
        seed = int(payload.get("seed", 20240101) or 20240101)
        train_ratio = float(payload.get("train_ratio", 0.7) or 0.7)
        run_id = f"opt-{utc_now_ms()}-{abs(hash((request.symbol, trials, seed))) % 9973:04d}"

        placeholder = OptimizerResult(id=run_id, status="queued", progress=0.0)
        with self._lock:
            self._optimizations[run_id] = placeholder
            future = self._pool.submit(
                self._optimization_job, run_id, request, trials, seed, train_ratio
            )
            self._futures[run_id] = future
        return placeholder

    def _optimization_job(
        self,
        run_id: str,
        request: BacktestRequest,
        trials: int,
        seed: int,
        train_ratio: float,
    ) -> None:
        """Background worker: pull candles, run the search, persist the report."""
        try:
            with self._lock:
                current = self._optimizations.get(run_id)
                if current is not None:
                    current.status = "running"
                    current.progress = 5.0
            frame = self.data.candles(request.symbol, request.timeframe, request.limit)

            def progress_cb(value: float) -> None:
                with self._lock:
                    current = self._optimizations.get(run_id)
                    if current is not None:
                        current.progress = max(current.progress, float(value))

            result = self.optimizer.optimize(
                frame,
                request,
                trials=trials,
                seed=seed,
                data_source=self.data.source,
                train_ratio=train_ratio,
                progress_cb=progress_cb,
            )
            result.id = run_id
            with self._lock:
                self._optimizations[run_id] = result
            self.storage.save_optimization(result.to_dict())
        except Exception as exc:  # pragma: no cover - surfaced to the UI as a failure
            with self._lock:
                current = self._optimizations.get(run_id)
                failed = current or OptimizerResult(id=run_id)
                failed.status = "failed"
                failed.error = f"{type(exc).__name__}: {exc}"
                failed.progress = 100.0
                self._optimizations[run_id] = failed

    def optimization(self, run_id: str) -> OptimizerResult | None:
        """Look up an optimization run by id."""
        with self._lock:
            return self._optimizations.get(run_id)

    # ------------------------------------------------------------------ paper
    def paper_snapshot(self) -> dict[str, Any]:
        """Current paper-trading state."""
        return self.desk.snapshot()

    def warmup(self) -> None:
        """Prefetch the default market in the background.

        The first ccxt probe can take tens of seconds when one of the
        exchanges is unreachable, so it must not block the first dashboard
        request.
        """

        if (
            self.settings.execution.mode == "paper"
            and getattr(self.settings.paper, "auto_start", False)
            and not self.desk.running
        ):
            try:
                self.desk.start()
            except Exception:  # pragma: no cover - warmup is best effort
                pass

        def _run() -> None:
            try:
                self.data.candles(
                    self.settings.trading.default_symbol,
                    self.settings.trading.timeframe,
                    300,
                )
            except Exception:  # pragma: no cover - warmup is best effort
                return

        threading.Thread(target=_run, name="axiom-warmup", daemon=True).start()

    # -------------------------------------------------------------- webhooks
    def allow_webhook(self, now_ms: int, limit: int = 15, window_ms: int = 180_000) -> bool:
        """Mirror TradingView's own 15-alerts-per-3-minutes ceiling."""
        with self._lock:
            while self.webhook_times and now_ms - self.webhook_times[0] > window_ms:
                self.webhook_times.popleft()
            if len(self.webhook_times) >= limit:
                return False
            self.webhook_times.append(now_ms)
            return True

    def seen_webhook(self, key: str, now_ms: int, ttl_ms: int = 600_000) -> bool:
        """Return True when ``key`` was already delivered recently (idempotency)."""
        with self._lock:
            cutoff = now_ms - ttl_ms
            for stale in [item for item, ts in self.webhook_keys.items() if ts < cutoff]:
                self.webhook_keys.pop(stale, None)
            if key in self.webhook_keys:
                return True
            self.webhook_keys[key] = now_ms
            return False

    # ---------------------------------------------------------------- cleanup
    def shutdown(self) -> None:
        """Release the thread pool and the SQLite handle."""
        try:
            self.desk.stop()
        except Exception:  # pragma: no cover - shutdown must never raise
            pass
        try:
            self._pool.shutdown(wait=False, cancel_futures=True)
        except Exception:  # pragma: no cover
            pass
        try:
            self.storage.close()
        except Exception:  # pragma: no cover
            pass
