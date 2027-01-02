"""Shared runtime state for the HTTP layer."""

from __future__ import annotations

import copy
import hashlib
import logging
import os
import threading
import time
from collections import deque
from datetime import datetime, timezone
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from ..backtest.engine import BacktestEngine, BacktestRequest, BacktestResult
from ..backtest.validation import observed_metrics, significance_report
from ..analysis.engine import SMCEngine
from ..analysis.footprint import (
    DEFAULT_BUCKET_MS,
    DEFAULT_IMBALANCE_RATIO,
    DEFAULT_MAX_BARS,
    footprint_from_candles,
    footprint_from_trades,
)
from ..analysis.gex import compute_gex_from_payload
from ..analysis.order_book import OrderBookMonitor, analyze_order_book
from ..config import VAR_DIR, Settings, load_settings, save_settings
from ..data.gate_micro import GateMicroError, GateMicrostructureClient, option_underlying
from ..data.okx import OkxClient, OkxError, option_family, perp_inst_id
from ..data.service import MarketDataService
from ..data.coinglass import CoinGlassClient
from ..execution.auto_trader import AutoTrader
from ..execution.desk import PaperDesk
from ..execution.live import LiveBroker
from ..optimize.evolution import EvolutionLoop, EvolutionReport
from ..optimize.walker import OptimizerResult, WalkForwardOptimizer
from ..storage.db import Storage
from ..utils import ms_to_iso, safe_div, timeframe_to_ms, utc_now_ms
from .serializers import dashboard_payload, merge_forming_bar

LOGGER = logging.getLogger("axiom.state")


class MarketDataUnavailableError(RuntimeError):
    """Raised when no candle frame can be obtained for the dashboard."""

MICRO_TTLS = {
    "orderbook": 3.0,
    "footprint": 10.0,
    "gex": 60.0,
    "derivatives": 20.0,
}
QUOTE_TTL_SECONDS = 1.5
DASHBOARD_TTL_SECONDS = 4.0


def _storage_path():
    """SQLite file used for run history and the audit trail."""
    VAR_DIR.mkdir(parents=True, exist_ok=True)
    return VAR_DIR / "axiom.db"


def _micro_prefers_okx(settings: Settings) -> bool:
    """True when microstructure cards should read OKX instead of Gate.

    Follows the user's selected data source / venue: an explicit ``okx`` data
    provider or OKX execution venue prefers OKX public endpoints; ``gate`` (or
    the default Gate-first chain) uses Gate directly.  ``auto`` follows OKX only
    when ``execution.exchange`` is OKX and ``data.provider`` is not pinned to
    another venue.
    """
    provider = str(getattr(settings.data, "provider", "auto") or "auto").strip().lower()
    exchange = str(getattr(settings.execution, "exchange", "") or "").strip().lower()
    if provider == "okx":
        return True
    if provider in {"gate", "binance", "bybit", "synthetic"} or provider.startswith("ccxt"):
        return False
    return exchange in {"okx", "okex"} and provider == "okx"


def _normalize_strategy_patch(
    patch: dict[str, Any], current: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Keep ``strategy`` internally consistent before persisting.

    ``strategy.min_rr > strategy.target_rr`` used to be persistable from the UI
    (``target_rr`` is fixed on the engine's setups, so ``min_rr`` above it
    rejected every signal).  Align ``target_rr`` up to ``min_rr`` in ``patch``
    and report a warning instead of writing a zero-signal configuration.
    """
    cleaned = copy.deepcopy(patch or {})
    warnings: list[str] = []
    strategy_patch = cleaned.get("strategy")
    if isinstance(strategy_patch, dict):
        merged_strategy = {
            **(current.get("strategy") or {}),
            **strategy_patch,
        }
        try:
            min_rr = float(merged_strategy.get("min_rr", 0.0) or 0.0)
            target_rr = float(merged_strategy.get("target_rr", 0.0) or 0.0)
        except (TypeError, ValueError):
            min_rr = target_rr = 0.0
        if min_rr > target_rr:
            strategy_patch["target_rr"] = min_rr
            warnings.append(
                f"strategy.min_rr={min_rr:g} 高于 strategy.target_rr={target_rr:g}，"
                f"已自动将 strategy.target_rr 对齐为 {min_rr:g}。"
            )
            LOGGER.warning("%s", warnings[-1])
        confidence = strategy_patch.get("min_confidence")
        if confidence is not None:
            try:
                conf_val = float(confidence)
            except (TypeError, ValueError) as exc:
                raise ValueError("min_confidence must be within [0, 100]") from exc
            if not 0.0 <= conf_val <= 100.0:
                raise ValueError("min_confidence must be within [0, 100]")
    return cleaned, warnings


class AppState:
    """Owns the long-lived services used by every request handler."""

    def __init__(self, settings: Settings | None = None, storage: Storage | None = None) -> None:
        self.settings = settings or load_settings()
        self.data = MarketDataService(self.settings)
        self.coinglass = CoinGlassClient()
        self.micro = GateMicrostructureClient(
            timeout=self.settings.data.request_timeout_seconds
        )
        self.okx = OkxClient(timeout=self.settings.data.request_timeout_seconds)
        self.order_book_monitor = OrderBookMonitor(
            big_multiplier=5.0, min_event_notional=50_000.0
        )
        self.storage = storage or Storage(_storage_path())
        self.storage.init_schema()
        self.desk = PaperDesk(self.settings, self.data)
        self.backtest_engine = BacktestEngine(self.settings)
        self.optimizer = WalkForwardOptimizer(self.settings, self.backtest_engine)
        self.evolution = EvolutionLoop(self.settings, self.data, self.optimizer, self.storage)
        self.live = LiveBroker(self.settings)
        self.live.bind_storage(self.storage)
        self.auto_trader = AutoTrader(self)
        self.last_settings_warnings: list[str] = []
        self._cache_lock = threading.RLock()
        self._micro_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._micro_inflight: set[str] = set()
        self._micro_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="axiom-micro-bg")
        self._quote_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        self._quote_inflight: set[tuple[str, str]] = set()
        self._quote_active: dict[tuple[str, str], float] = {}
        self._quote_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="axiom-quote-bg")
        self._quote_fetch_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="axiom-quote-io")
        self._quote_warmer_stop = threading.Event()
        self._quote_warmer_thread: threading.Thread | None = None
        self._dashboard_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        self._dashboard_inflight: set[tuple[str, str]] = set()
        self._dashboard_lock = threading.RLock()
        self._okx_book_monitor = OrderBookMonitor(big_multiplier=5.0, min_event_notional=50_000.0)
        self._micro_timeout_sync(self.settings)
        self._live_heartbeat_stop = threading.Event()
        self._live_heartbeat_thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._optimizations: dict[str, OptimizerResult] = {}
        self._evolution_runs: dict[str, EvolutionReport] = {}
        self._futures: dict[str, Future] = {}
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="axiom-opt")
        self._evolution_stop = threading.Event()
        self._evolution_thread: threading.Thread | None = None
        self.webhook_events: list[dict[str, Any]] = []
        self.webhook_times: deque[int] = deque()
        self.webhook_keys: dict[str, int] = {}
        self.started_at = utc_now_ms()

    # --------------------------------------------------------------- settings
    def reload_settings(self) -> Settings:
        """Re-read the persisted settings and push them into the live services.

        ``data.reconfigure`` rebuilds the provider chain and drops cached
        candles/tickers/forming bars whenever ``data.provider`` or
        ``execution.exchange`` changes, so switching data source takes effect
        immediately instead of serving the old venue from cache.
        """
        new_settings = load_settings()
        with self._lock:
            self.settings = new_settings
        # Network-free but rebuilds the provider chain and clears caches; kept
        # outside ``self._lock`` so concurrent dashboard/quote requests never wait.
        self.data.reconfigure(new_settings)
        with self._lock:
            self.desk.apply_settings(new_settings)
            self.backtest_engine.settings = new_settings
            self.optimizer.settings = new_settings
            self.evolution.settings = new_settings
            self.evolution.optimizer = self.optimizer
            self.evolution.data = self.data
            self.live.settings = new_settings
        try:
            self.live.reset_client()
        except Exception:  # pragma: no cover - never block settings reload
            pass
        self._micro_timeout_sync(new_settings)
        self.clear_response_caches()
        return new_settings

    def _micro_timeout_sync(self, settings: Settings) -> None:
        """Keep Gate microstructure timeouts bounded (~2s) so snapshots stay quick."""
        timeout = min(max(1.0, float(settings.data.request_timeout_seconds or 8.0)), 2.5)
        micro = self.micro
        if hasattr(micro, "timeout"):
            try:
                micro.timeout = timeout
                http_client = getattr(micro, "_http", None)
                if http_client is not None:
                    http_client.timeout = timeout
            except Exception:  # pragma: no cover - fake clients in tests
                pass
        okx = self.okx
        if hasattr(okx, "timeout"):
            try:
                okx.timeout = min(max(1.0, float(settings.data.request_timeout_seconds or 8.0)), 3.0)
            except Exception:  # pragma: no cover
                pass

    def clear_response_caches(self) -> None:
        """Drop cached quote / dashboard / microstructure payloads."""
        with self._cache_lock:
            self._micro_cache.clear()
            self._quote_cache.clear()
        with self._dashboard_lock:
            self._dashboard_cache.clear()

    def update_settings(self, patch: dict[str, Any]) -> Settings:
        """Persist a settings patch and refresh every dependent service."""
        cleaned, warnings = _normalize_strategy_patch(patch, self.settings.to_dict())
        self.last_settings_warnings = warnings
        # Validate against the full merged Settings before touching disk, then
        # persist + reload without holding ``self._lock`` across network or IO.
        merged_preview = self.settings.model_dump(mode="json")
        for section, values in cleaned.items():
            if isinstance(values, dict) and isinstance(merged_preview.get(section), dict):
                merged_preview[section] = {**merged_preview[section], **values}
            else:
                merged_preview[section] = values
        Settings.model_validate(merged_preview)  # raises ValueError -> HTTP 400
        save_settings(cleaned)
        updated = self.reload_settings()
        for warning in warnings:
            LOGGER.warning("设置自洽修正: %s", warning)
        return updated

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

    # -------------------------------------------------------------- evolution
    def run_evolution(self, payload: dict[str, Any] | None = None) -> EvolutionReport:
        """Run one self-iteration synchronously (manual trigger from API/CLI)."""
        body = dict(payload or {})
        with self._lock:
            self.evolution.settings = self.settings
            self.evolution.data = self.data
            self.evolution.optimizer = self.optimizer
        report = self.evolution.run_once(
            seed=int(body.get("seed", 20240101) or 20240101),
            trials=body.get("trials"),
        )
        with self._lock:
            self._evolution_runs[report.id] = report
        if report.adopted:
            # Reload so the in-memory services pick up the adopted parameters.
            self.reload_settings()
        return report

    def evolution_history(self, limit: int = 20) -> list[dict[str, Any]]:
        """Recent self-iteration runs from storage (newest first)."""
        return self.evolution.history(limit)

    def start_evolution_scheduler(self) -> None:
        """Background loop: when ``evolution.enabled`` is on, run periodically."""
        with self._lock:
            if self._evolution_thread is not None and self._evolution_thread.is_alive():
                return
            if not getattr(self.settings.evolution, "enabled", False):
                return
            self._evolution_stop.clear()
            thread = threading.Thread(
                target=self._evolution_loop,
                name="axiom-evolution",
                daemon=True,
            )
            self._evolution_thread = thread
            thread.start()

    def _evolution_loop(self) -> None:
        """Run one iteration every ``interval_minutes`` while enabled."""
        while not self._evolution_stop.is_set():
            try:
                if getattr(self.settings.evolution, "enabled", False):
                    report = self.run_evolution()
                    LOGGER.info("evolution run %s adopted=%s", report.id, report.adopted)
            except Exception:  # pragma: no cover - the scheduler must survive
                LOGGER.exception("evolution run failed")
            interval = max(1, int(getattr(self.settings.evolution, "interval_minutes", 240)))
            self._evolution_stop.wait(interval * 60.0)

    # --------------------------------------------------------- microstructure
    def order_book_snapshot(self, symbol: str, limit: int = 300) -> dict[str, Any]:
        """Order-book depth, imbalance, walls and add/cancel events (never raises).

        Every call also feeds the :class:`OrderBookMonitor`, so the add/cancel
        events accumulate between dashboard refreshes.  The result carries
        ``available = False`` plus a Chinese reason when Gate is unreachable.
        """
        base: dict[str, Any] = {
            "available": False,
            "source": "gate",
            "symbol": symbol,
            "updated_at": utc_now_ms(),
            "reason": self.micro.reason(),
            "events": [],
            "monitor": {},
        }
        if not self.micro.enabled:
            return base
        try:
            info = self.micro.contract_info(symbol)
            multiplier = float(info.get("quanto_multiplier") or 1.0)
            book = self.micro.order_book(symbol, limit=limit)
            analysis = analyze_order_book(
                book.get("bids"),
                book.get("asks"),
                multiplier=multiplier,
                wall_min_notional=50_000.0,
            )
            with self._lock:
                events = self.order_book_monitor.observe(
                    book,
                    multiplier=multiplier,
                    now_ms=int(book.get("updated_at") or utc_now_ms()),
                )
                summary = self.order_book_monitor.summary()
            base.update(analysis)
            base.update(
                {
                    "available": bool(analysis.get("available")),
                    "source": "gate",
                    "symbol": symbol,
                    "contract": book.get("contract"),
                    "book_id": book.get("book_id"),
                    "updated_at": int(book.get("updated_at") or base["updated_at"]),
                    "multiplier": multiplier,
                    "price_round": info.get("order_price_round"),
                    "mark_price": info.get("mark_price"),
                    "events": [event.to_dict() for event in events[:10]],
                    "recent_events": [
                        event.to_dict() for event in self.order_book_monitor.recent(20)
                    ],
                    "monitor": summary,
                }
            )
            if not analysis.get("available"):
                base["reason"] = analysis.get("reason")
            return base
        except GateMicroError as exc:
            base["reason"] = str(exc)
            return base
        except Exception as exc:  # noqa: BLE001 - never break the dashboard
            base["reason"] = f"订单簿分析失败: {exc}"
            return base

    def gex_snapshot(self, symbol: str) -> dict[str, Any]:
        """Dealer gamma exposure (risk context only) from Gate's option chain."""
        base: dict[str, Any] = {
            "available": False,
            "source": "gate_options",
            "underlying": option_underlying(symbol),
            "symbol": symbol,
            "as_of": utc_now_ms() // 1000,
            "reason": self.micro.reason(),
            "notes": [],
        }
        if not self.micro.enabled:
            return base
        try:
            chain = self.micro.option_chain(option_underlying(symbol))
            result = compute_gex_from_payload(chain, now_s=float(base["as_of"]))
            result["symbol"] = symbol
            result["source"] = "gate_options"
            return result
        except GateMicroError as exc:
            base["reason"] = str(exc)
            return base
        except Exception as exc:  # noqa: BLE001 - never break the dashboard
            base["reason"] = f"GEX 计算失败: {exc}"
            return base

    def footprint_snapshot(
        self,
        symbol: str,
        *,
        minutes: int = 5,
        bucket_ms: int | None = None,
        max_pages: int | None = None,
        timeframe: str | None = None,
    ) -> dict[str, Any]:
        """Footprint bars from Gate taker-signed trades, OHLCV approximation as fallback."""
        if bucket_ms is None:
            bucket_ms = timeframe_to_ms(timeframe or "1m")
        base: dict[str, Any] = {
            "available": False,
            "source": "gate",
            "symbol": symbol,
            "mode": "trades",
            "reason": self.micro.reason(),
        }
        trades_error: str | None = None
        if self.micro.enabled:
            try:
                payload = self.micro.trades(symbol, minutes=minutes, max_pages=max_pages)
                info = self.micro.contract_info(symbol)
                multiplier = float(info.get("quanto_multiplier") or 1.0)
                result = footprint_from_trades(
                    payload.get("trades") or [],
                    multiplier=multiplier,
                    bucket_ms=bucket_ms,
                    imbalance_ratio=DEFAULT_IMBALANCE_RATIO,
                    max_bars=DEFAULT_MAX_BARS,
                )
                if result.get("available"):
                    window_ms = max(1, int(payload["requested_end"]) - int(payload["requested_start"]))
                    first_ts = payload.get("first_ts")
                    last_ts = payload.get("last_ts")
                    coverage = (
                        safe_div(max(0, int(last_ts) - int(first_ts)), window_ms) * 100.0
                        if first_ts is not None and last_ts is not None
                        else 0.0
                    )
                    result.update(
                        {
                            "source": "gate",
                            "symbol": symbol,
                            "contract": payload.get("contract"),
                            "multiplier": multiplier,
                            "requested_start": int(payload["requested_start"]),
                            "requested_end": int(payload["requested_end"]),
                            "pages": int(payload.get("pages", 0)),
                            "partial": bool(payload.get("partial")),
                            "coverage_pct": round(min(coverage, 100.0), 1),
                        }
                    )
                    return result
                trades_error = result.get("reason")
            except GateMicroError as exc:
                trades_error = str(exc)
            except Exception as exc:  # noqa: BLE001 - fall through to the approximation
                trades_error = f"足迹聚合失败: {exc}"
        else:
            trades_error = base["reason"]

        # Fallback: close-location delta proxy on OHLCV (roadmap item 5).
        try:
            tf = timeframe or self.settings.trading.timeframe
            frame = self.data.candles(symbol, tf, limit=120)
            fallback = footprint_from_candles(
                frame,
                bucket_ms=bucket_ms,
                max_bars=DEFAULT_MAX_BARS,
                imbalance_ratio=DEFAULT_IMBALANCE_RATIO,
            )
            fallback["symbol"] = symbol
            fallback["source"] = f"{self.data.source}_ohlcv"
            fallback["reason"] = (
                f"逐笔成交不可用（{trades_error}），已回退为 OHLCV 近似 Delta。"
                if trades_error
                else fallback.get("reason")
            )
            fallback["partial"] = False
            fallback["coverage_pct"] = 100.0
            fallback["requested_start"] = None
            fallback["requested_end"] = None
            fallback["pages"] = 0
            return fallback
        except Exception as exc:  # noqa: BLE001 - never break the API
            base["reason"] = f"足迹数据不可用: {trades_error or exc}"
            return base

    # --------------------------------------------------------------- okx data
    def okx_order_book_snapshot(self, symbol: str, *, sz: int = 400) -> dict[str, Any]:
        """OKX order book snapshot (bands, walls, events) - never raises."""
        base: dict[str, Any] = {
            "available": False,
            "source": "okx",
            "symbol": symbol,
            "updated_at": utc_now_ms(),
            "reason": self.okx.reason(),
            "events": [],
            "monitor": {},
        }
        if not self.okx.enabled:
            return base
        try:
            inst_id = perp_inst_id(symbol)
            multiplier = float(self.okx.contract_info(symbol).get("quanto_multiplier") or 1.0)
            book = self.okx.order_book(inst_id, sz=sz)
            analysis = analyze_order_book(
                book.get("bids"),
                book.get("asks"),
                multiplier=multiplier,
                wall_min_notional=50_000.0,
            )
            with self._lock:
                events = self._okx_book_monitor.observe(
                    book,
                    multiplier=multiplier,
                    now_ms=int(book.get("updated_at") or utc_now_ms()),
                )
                summary = self._okx_book_monitor.summary()
            base.update(analysis)
            base.update(
                {
                    "available": bool(analysis.get("available")),
                    "source": "okx",
                    "symbol": symbol,
                    "contract": book.get("inst_id"),
                    "book_id": book.get("book_id"),
                    "updated_at": book.get("updated_at") or base["updated_at"],
                    "multiplier": multiplier,
                    "events": [event.to_dict() for event in events[:10]],
                    "recent_events": [
                        event.to_dict() for event in self._okx_book_monitor.recent(20)
                    ],
                    "monitor": summary,
                }
            )
            if not analysis.get("available"):
                base["reason"] = analysis.get("reason")
            return base
        except OkxError as exc:
            base["reason"] = str(exc)
            return base
        except Exception as exc:  # noqa: BLE001 - never break the dashboard
            base["reason"] = f"OKX 订单簿分析失败: {exc}"
            return base

    def okx_trades_snapshot(
        self,
        symbol: str,
        *,
        minutes: int = 5,
        max_pages: int = 4,
        timeframe: str | None = None,
        bucket_ms: int | None = None,
    ) -> dict[str, Any]:
        """OKX signed-trade footprint over a short window (OHLCV fallback)."""
        base: dict[str, Any] = {
            "available": False,
            "source": "okx",
            "symbol": symbol,
            "mode": "trades",
            "reason": self.okx.reason(),
        }
        trades_error: str | None = None
        if self.okx.enabled:
            try:
                payload = self.okx.trades(perp_inst_id(symbol), minutes=minutes, max_pages=max_pages)
                multiplier = float(
                    self.okx.contract_info(symbol).get("quanto_multiplier") or 1.0
                )
                resolved_bucket = int(bucket_ms or 60_000)
                result = footprint_from_trades(
                    payload.get("trades") or [],
                    multiplier=multiplier,
                    bucket_ms=resolved_bucket,
                    imbalance_ratio=DEFAULT_IMBALANCE_RATIO,
                    max_bars=DEFAULT_MAX_BARS,
                )
                if result.get("available"):
                    window_ms = max(1, int(payload["requested_end"]) - int(payload["requested_start"]))
                    first_ts = payload.get("first_ts")
                    last_ts = payload.get("last_ts")
                    coverage = (
                        safe_div(max(0, int(last_ts) - int(first_ts)), window_ms) * 100.0
                        if first_ts is not None and last_ts is not None
                        else 0.0
                    )
                    result.update(
                        {
                            "source": "okx",
                            "symbol": symbol,
                            "contract": payload.get("inst_id"),
                            "multiplier": multiplier,
                            "requested_start": int(payload["requested_start"]),
                            "requested_end": int(payload["requested_end"]),
                            "pages": int(payload.get("pages", 0)),
                            "partial": bool(payload.get("partial")),
                            "coverage_pct": round(min(coverage, 100.0), 1),
                        }
                    )
                    return result
                trades_error = result.get("reason")
            except OkxError as exc:
                trades_error = str(exc)
            except Exception as exc:  # noqa: BLE001 - fall through to the approximation
                trades_error = f"OKX 足迹聚合失败: {exc}"
        else:
            trades_error = base["reason"]

        try:
            tf = timeframe or self.settings.trading.timeframe
            frame = self.data.candles(symbol, tf, limit=120)
            resolved_bucket = int(bucket_ms or 60_000)
            fallback = footprint_from_candles(
                frame,
                bucket_ms=resolved_bucket,
                max_bars=DEFAULT_MAX_BARS,
                imbalance_ratio=DEFAULT_IMBALANCE_RATIO,
            )
            fallback["symbol"] = symbol
            fallback["source"] = f"{self.data.source}_ohlcv"
            fallback["reason"] = (
                f"OKX 逐笔成交不可用（{trades_error}），已回退为 OHLCV 近似 Delta。"
                if trades_error
                else fallback.get("reason")
            )
            fallback["partial"] = False
            fallback["coverage_pct"] = 100.0
            fallback["requested_start"] = None
            fallback["requested_end"] = None
            fallback["pages"] = 0
            return fallback
        except Exception as exc:  # noqa: BLE001 - never break the API
            base["reason"] = f"OKX 足迹数据不可用: {trades_error or exc}"
            return base

    def okx_candles_snapshot(self, symbol: str, *, timeframe: str, limit: int = 120) -> dict[str, Any]:
        """OKX candles for the chart timeframe (confirmed bars only)."""
        base: dict[str, Any] = {
            "available": False,
            "source": "okx",
            "symbol": symbol,
            "contract": perp_inst_id(symbol),
            "reason": self.okx.reason(),
            "bars": [],
        }
        if not self.okx.enabled:
            return base
        try:
            rows = self.okx.candles(
                perp_inst_id(symbol), bar=timeframe, limit=limit
            )
            bars = [row for row in rows if row.get("confirm") == 1]
            base.update(
                {
                    "available": bool(bars),
                    "reason": None if bars else "OKX K 线没有已确认的记录。",
                    "bars": bars,
                    "first_ts": bars[0]["ts"] if bars else None,
                    "last_ts": bars[-1]["ts"] if bars else None,
                }
            )
            return base
        except OkxError as exc:
            base["reason"] = str(exc)
            return base
        except Exception as exc:  # noqa: BLE001 - never break the API
            base["reason"] = f"OKX K 线获取失败: {exc}"
            return base

    def okx_funding_snapshot(self, symbol: str) -> dict[str, Any]:
        """OKX funding rate for the perpetual contract."""
        base: dict[str, Any] = {
            "available": False,
            "source": "okx",
            "symbol": symbol,
            "contract": perp_inst_id(symbol),
            "reason": self.okx.reason(),
        }
        if not self.okx.enabled:
            return base
        try:
            row = self.okx.funding_rate(perp_inst_id(symbol))
            base.update({"available": True, "reason": None, **row})
            return base
        except OkxError as exc:
            base["reason"] = str(exc)
            return base
        except Exception as exc:  # noqa: BLE001 - never break the API
            base["reason"] = f"OKX 资金费率获取失败: {exc}"
            return base

    def okx_instruments_snapshot(self, symbol: str) -> dict[str, Any]:
        """OKX instruments for the perpetual + option family of ``symbol``."""
        base: dict[str, Any] = {
            "available": False,
            "source": "okx",
            "symbol": symbol,
            "reason": self.okx.reason(),
            "swap": [],
            "options": [],
        }
        if not self.okx.enabled:
            return base
        try:
            swap = self.okx.instruments("SWAP", inst_id=perp_inst_id(symbol))
            options = self.okx.instruments("OPTION", inst_family=option_family(symbol))
            available = bool(swap or options)
            base.update(
                {
                    "available": available,
                    "reason": None if available else "OKX 未返回该标的的合约列表。",
                    "contract": perp_inst_id(symbol),
                    "swap": swap,
                    "options": options,
                }
            )
            return base
        except OkxError as exc:
            base["reason"] = str(exc)
            return base
        except Exception as exc:  # noqa: BLE001 - never break the API
            base["reason"] = f"OKX 合约列表获取失败: {exc}"
            return base

    def okx_gex_snapshot(self, symbol: str) -> dict[str, Any]:
        """Dealer GEX from OKX options (opt-summary + open interest + instruments)."""
        family = option_family(symbol)
        base: dict[str, Any] = {
            "available": False,
            "source": "okx_options",
            "underlying": family,
            "symbol": symbol,
            "as_of": utc_now_ms() // 1000,
            "reason": self.okx.reason(),
            "notes": [],
        }
        if not self.okx.enabled:
            return base
        try:
            contracts = {row.get("instId"): row for row in self.okx.instruments("OPTION", inst_family=family)}
            summary = self.okx.opt_summary(family)
            open_interest = {
                row["inst_id"]: row
                for row in self.okx.option_open_interest("OPTION", inst_family=family).get("rows") or []
            }
            rows: list[dict[str, Any]] = []
            for row in summary.get("rows") or []:
                inst_id = row.get("inst_id") or ""
                oi_row = open_interest.get(inst_id) or {}
                contract = contracts.get(inst_id) or {}
                oi = oi_row.get("oi") or 0.0
                multiplier = (contract.get("ctVal") or 0.0) * (contract.get("ctMult") or 0.0)
                iv = row.get("mark_iv")
                expiration_ms = contract.get("expTime") or 0
                if expiration_ms <= 0:
                    expiry = str(row.get("expiry") or "")
                    if len(expiry) == 6 and expiry.isdigit():
                        try:
                            # OKX options expire at 08:00 UTC on the expiry day;
                            # instruments normally carry the exact expTime in ms.
                            expiration_ms = int(
                                datetime(
                                    2000 + int(expiry[:2]),
                                    int(expiry[2:4]),
                                    int(expiry[4:6]),
                                    8,
                                    0,
                                    tzinfo=timezone.utc,
                                ).timestamp()
                                * 1000
                            )
                        except ValueError:
                            expiration_ms = 0
                if oi <= 0 or multiplier <= 0 or expiration_ms <= 0:
                    continue
                rows.append(
                    {
                        "name": inst_id,
                        "strike": row.get("strike"),
                        "is_call": bool(row.get("is_call")),
                        "expiration_time": expiration_ms // 1000,
                        # gammaBS is OKX's Black-Scholes gamma (the same raw
                        # per-unit-of-underlying convention as Gate's gamma);
                        # the non-BS "gamma" field uses a different scale, so
                        # it is only a fallback when gammaBS is missing.
                        "gamma": row.get("gamma_bs") or row.get("gamma") or 0.0,
                        "delta": row.get("delta"),
                        "mark_iv": iv,
                        "position_size": oi,
                        "multiplier": multiplier,
                        "mark_price": None,
                        "underlying_price": row.get("fwd_px"),
                    }
                )
            result = compute_gex_from_payload(
                {"underlying": family, "index_price": None, "rows": rows},
                now_s=float(base["as_of"]),
            )
            result["symbol"] = symbol
            result["source"] = "okx_options"
            if not rows:
                result["available"] = False
                result["reason"] = "OKX 期权链没有可用的持仓与 Gamma 数据。"
            return result
        except OkxError as exc:
            base["reason"] = str(exc)
            return base
        except Exception as exc:  # noqa: BLE001 - never break the dashboard
            base["reason"] = f"OKX GEX 计算失败: {exc}"
            return base

    # ------------------------------------------------ fast dashboard / quote
    def _micro_use_okx(self, symbol: str) -> bool:
        return _micro_prefers_okx(self.settings) and bool(getattr(self.okx, "enabled", False))

    def _fetch_micro_card(
        self, kind: str, symbol: str, timeframe: str, exchange: str
    ) -> dict[str, Any]:
        """Compute one microstructure/derivatives card synchronously (never raises)."""
        try:
            if kind == "orderbook":
                if self._micro_use_okx(symbol):
                    result = self.okx_order_book_snapshot(symbol)
                else:
                    result = self.order_book_snapshot(symbol)
                result["micro_source"] = result.get("source") or "gate"
                return result
            if kind == "gex":
                if self._micro_use_okx(symbol):
                    result = self.okx_gex_snapshot(symbol)
                    if not result.get("available") and getattr(self.micro, "enabled", False):
                        gate_gex = self.gex_snapshot(symbol)
                        gate_gex["micro_source"] = "gate_options"
                        gate_gex.setdefault("fallback_from", "okx_options")
                        return gate_gex
                else:
                    result = self.gex_snapshot(symbol)
                result["micro_source"] = result.get("source") or "gate_options"
                return result
            if kind == "footprint":
                if self._micro_use_okx(symbol):
                    result = self.okx_trades_snapshot(
                        symbol,
                        minutes=3,
                        max_pages=2,
                        timeframe=timeframe,
                        bucket_ms=60_000,
                    )
                else:
                    result = self.footprint_snapshot(
                        symbol,
                        timeframe=timeframe,
                        minutes=3,
                        max_pages=2,
                        bucket_ms=60_000,
                    )
                result["micro_source"] = result.get("source") or "gate"
                return result
            if kind == "derivatives":
                result = dict(self.coinglass.snapshot(symbol, exchange or None) or {})
                result["micro_source"] = "coinglass"
                return result
        except Exception as exc:  # noqa: BLE001 - never break dashboard
            return {
                "available": False,
                "source": "gate" if kind != "derivatives" else "coinglass",
                "reason": f"{kind} 快照失败: {exc}",
            }
        return {"available": False, "reason": f"未知的微观卡片: {kind}"}

    @staticmethod
    def _placeholder_micro_card(kind: str, symbol: str, note: str) -> dict[str, Any]:
        base: dict[str, Any] = {
            "available": False,
            "pending": True,
            "stale": True,
            "symbol": symbol,
            "reason": note,
            "updated_at": utc_now_ms(),
        }
        if kind == "orderbook":
            base.update({"source": "gate", "micro_source": "gate", "events": [], "monitor": {}})
        elif kind == "gex":
            base.update(
                {
                    "source": "gate_options",
                    "micro_source": "gate_options",
                    "underlying": option_underlying(symbol),
                    "notes": [],
                    "as_of": utc_now_ms() // 1000,
                }
            )
        elif kind == "footprint":
            base.update({"source": "gate", "micro_source": "gate", "mode": "pending", "bars": []})
        else:
            base.update({"source": "coinglass", "micro_source": "coinglass"})
        return base

    def _schedule_micro_refresh(
        self, key: str, kind: str, symbol: str, timeframe: str, exchange: str
    ) -> None:
        with self._cache_lock:
            if key in self._micro_inflight:
                return
            self._micro_inflight.add(key)

        def _work() -> None:
            try:
                value = self._fetch_micro_card(kind, symbol, timeframe, exchange)
                with self._cache_lock:
                    self._micro_cache[key] = (time.monotonic(), value)
            except Exception:  # pragma: no cover - guarded inside _fetch_micro_card
                LOGGER.exception("micro card %s refresh failed", kind)
            finally:
                with self._cache_lock:
                    self._micro_inflight.discard(key)

        try:
            self._micro_pool.submit(_work)
        except RuntimeError:  # pool already shut down
            with self._cache_lock:
                self._micro_inflight.discard(key)

    def micro_cards_snapshot(
        self, symbol: str, timeframe: str
    ) -> dict[str, dict[str, Any]]:
        """Return cached micro cards immediately; refresh stale ones in background.

        Fresh cache entries (orderbook 3s, footprint 10s, gex 60s, derivatives 20s)
        are returned as-is.  Stale entries are returned immediately with
        ``stale=True`` while a background worker refreshes them; only a cold cache
        waits briefly (at most ~1.2s total, then returns graceful placeholders
        while the background fetch keeps going).  If no Gate/OKX micro client is
        enabled (tests / ``AXIOM_MICROSTRUCTURE=off``), orderbook and gex run inline
        because they are pure local checks (<1ms), and footprint uses the local
        OHLCV candle cache so the offline card still renders bars.
        """
        exchange = self.settings.execution.exchange
        specs = [
            ("orderbook", f"orderbook:{symbol}"),
            ("gex", f"gex:{symbol}"),
            ("footprint", f"footprint:{symbol}"),
            ("derivatives", f"derivatives:{symbol}:{exchange}"),
        ]
        now = time.monotonic()
        result: dict[str, dict[str, Any]] = {}
        missing: list[tuple[str, str]] = []
        for kind, key in specs:
            with self._cache_lock:
                entry = self._micro_cache.get(key)
            ttl = MICRO_TTLS[kind]
            if entry is not None and now - entry[0] < ttl:
                result[kind] = entry[1]
                continue
            missing.append((kind, key))
            if entry is not None:
                stale_value = dict(entry[1])
                stale_value["stale"] = True
                result[kind] = stale_value
                self._schedule_micro_refresh(key, kind, symbol, timeframe, exchange)

        if not missing:
            return result

        # Every cold miss runs on the background pool (never on the request
        # thread); we give the cold batch a shared ~1.2s budget to land real
        # results (fast/disabled clients finish in a few ms, slow network calls
        # fall back to placeholders while the worker keeps running).
        background_only: list[tuple[str, str]] = []
        for kind, key in missing:
            with self._cache_lock:
                already_cached = key in self._micro_cache
            if not already_cached:
                background_only.append((kind, key))
                self._schedule_micro_refresh(key, kind, symbol, timeframe, exchange)

        deadline = time.monotonic() + 1.2
        for kind, key in background_only:
            while True:
                with self._cache_lock:
                    entry = self._micro_cache.get(key)
                    pending = key in self._micro_inflight
                if entry is not None and not entry[1].get("pending"):
                    result[kind] = entry[1]
                    break
                if not pending:
                    # Worker already finished (even if result was marked stale).
                    if entry is not None:
                        result[kind] = entry[1]
                        break
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.02, remaining))
            if kind not in result:
                result[kind] = self._placeholder_micro_card(
                    kind, symbol, "后台正在拉取最新快照，稍后自动刷新…"
                )
        # Keep insertion order stable for the UI.
        return {kind: result[kind] for kind, _ in specs if kind in result}

    def _compute_quote(self, symbol: str, timeframe: str) -> dict[str, Any]:
        # Fetch ticker and forming bar concurrently so a cache miss costs
        # max(ticker, forming_bar) rather than the sum of two REST round-trips.
        t_ticker = self._quote_fetch_pool.submit(self.data.ticker, symbol)
        t_forming = self._quote_fetch_pool.submit(self.data.forming_bar, symbol, timeframe)
        t_candles = self._quote_fetch_pool.submit(
            self.data.candles, symbol, timeframe, 720, False
        )
        try:
            ticker = t_ticker.result(timeout=5.0)
        except Exception:  # noqa: BLE001
            ticker = None
        try:
            forming_bar = t_forming.result(timeout=5.0)
        except Exception:  # noqa: BLE001
            forming_bar = None
        try:
            frame = t_candles.result(timeout=5.0)
        except Exception:  # noqa: BLE001 - quote must not fail if candle fetch fails
            frame = None
        last_closed: list[float] | None = None
        tail_candles: list[list[float]] = []
        if frame is not None and not frame.empty:
            records = [
                [
                    int(row.ts),
                    float(row.open),
                    float(row.high),
                    float(row.low),
                    float(row.close),
                    float(row.volume),
                ]
                for row in frame.tail(2).itertuples(index=False)
            ]
            tail_candles = records
            last_closed = records[-1] if records else None

        last_price = float(last_closed[4]) if last_closed else 0.0
        change_pct: float | None = None
        high_24h = 0.0
        low_24h = 0.0
        volume_24h = 0.0
        mark_price = None
        funding_rate = None
        if ticker:
            try:
                last_price = float(ticker.get("last") or 0.0) or last_price
            except (TypeError, ValueError):
                pass
            try:
                mark_price = float(ticker.get("mark_price") or last_price) or last_price
            except (TypeError, ValueError):
                mark_price = last_price
            for key, setter in (
                ("high_24h", "high_24h"),
                ("low_24h", "low_24h"),
                ("volume_24h", "volume_24h"),
            ):
                try:
                    value = float(ticker.get(key) or 0.0)
                except (TypeError, ValueError):
                    value = 0.0
                if value > 0:
                    if setter == "high_24h":
                        high_24h = value
                    elif setter == "low_24h":
                        low_24h = value
                    else:
                        volume_24h = value
            if ticker.get("change_percentage") is not None:
                try:
                    change_pct = float(ticker["change_percentage"])
                except (TypeError, ValueError):
                    change_pct = None
            try:
                funding_rate = float(ticker.get("funding_rate")) if ticker.get("funding_rate") is not None else None
            except (TypeError, ValueError):
                funding_rate = None

        if change_pct is None and frame is not None and len(frame) > 0:
            last_price = last_price or float(frame["close"].iloc[-1])
            window = frame.tail(96)
            high_24h = high_24h or float(window["high"].max())
            low_24h = low_24h or float(window["low"].min())
            volume_24h = volume_24h or float(window["volume"].sum())
            first_open = float(window["open"].iloc[0])
            change_pct = ((last_price / first_open) - 1.0) * 100.0 if first_open > 0 else 0.0
            mark_price = mark_price or last_price

        ts = utc_now_ms()
        if forming_bar and len(forming_bar) >= 6 and ticker:
            # Prefer the forming bar's close when ticker is missing or stale, or
            # let forming_bar carry the freshest trade inside its bar.
            try:
                fb_close = float(forming_bar[4])
                if fb_close > 0 and int(forming_bar[0]) + timeframe_to_ms(timeframe) >= ts:
                    if last_price <= 0:
                        last_price = fb_close
            except (TypeError, ValueError):
                pass

        # Latest two chart candles (closed tail + live forming bar merged).
        last_closed_base = [list(row) for row in tail_candles[-2:]]
        merged_tail = list(last_closed_base)
        if forming_bar and len(forming_bar) >= 6:
            fb_row = [float(v) for v in forming_bar[:6]]
            fb_row[0] = int(fb_row[0])
            if merged_tail and merged_tail[-1][0] == fb_row[0]:
                merged_tail[-1] = fb_row
            elif not merged_tail or fb_row[0] > merged_tail[-1][0]:
                merged_tail.append(fb_row)
                merged_tail = merged_tail[-2:]
        if last_closed is None and merged_tail:
            last_closed = list(merged_tail[0])

        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "price": float(last_price),
            "mark_price": float(mark_price) if mark_price is not None else float(last_price),
            "change_pct": float(change_pct) if change_pct is not None else 0.0,
            "high_24h": float(high_24h),
            "low_24h": float(low_24h),
            "volume_24h": float(volume_24h),
            "funding_rate": funding_rate,
            "forming_bar": forming_bar,
            "last_closed_bar": last_closed,
            "candles": merged_tail,
            "ts": ts,
            "ts_iso": datetime.fromtimestamp(ts / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
            "source": self.data.source,
        }

    def _ensure_quote_warmer(self) -> None:
        with self._cache_lock:
            thread = self._quote_warmer_thread
            if thread is not None and thread.is_alive():
                return
            self._quote_warmer_stop.clear()
            self._quote_warmer_thread = threading.Thread(
                target=self._quote_warmer_loop, name="axiom-quote-warmer", daemon=True
            )
            self._quote_warmer_thread.start()

    def _quote_warmer_loop(self) -> None:
        """Keep quotes for recently requested markets fresh (~1.2s cadence).

        Because the browser polls ``/api/quote`` every 1.5s, each watched market
        is refreshed in the background continuously; ``/api/quote`` itself only
        reads memory and never blocks on an exchange request.
        """
        while not self._quote_warmer_stop.is_set():
            now = time.monotonic()
            with self._cache_lock:
                for stale_key, last_seen in list(self._quote_active.items()):
                    if now - last_seen > 30.0:
                        self._quote_active.pop(stale_key, None)
                active = list(self._quote_active.keys())
            if not active and now - self._last_quote_activity() > 120.0:
                # No consumer polled for 2 minutes: exit to release the thread.
                with self._cache_lock:
                    if self._quote_warmer_thread is threading.current_thread():
                        self._quote_warmer_thread = None
                return
            for symbol, timeframe in active:
                if self._quote_warmer_stop.is_set():
                    break
                self._refresh_quote_async(symbol, timeframe)
            self._quote_warmer_stop.wait(1.2)

    def _last_quote_activity(self) -> float:
        with self._cache_lock:
            return max(self._quote_active.values(), default=0.0)

    def _refresh_quote_async(self, symbol: str, timeframe: str) -> None:
        key = (symbol, timeframe)
        with self._cache_lock:
            if key in self._quote_inflight:
                return
            self._quote_inflight.add(key)

        def _work() -> None:
            try:
                value = self._compute_quote(symbol, timeframe)
                with self._cache_lock:
                    self._quote_cache[key] = (time.monotonic(), value)
            except Exception:  # pragma: no cover
                LOGGER.debug("background quote refresh failed", exc_info=True)
            finally:
                with self._cache_lock:
                    self._quote_inflight.discard(key)

        try:
            self._quote_pool.submit(_work)
        except RuntimeError:
            with self._cache_lock:
                self._quote_inflight.discard(key)

    def quote_snapshot(self, symbol: str, timeframe: str) -> dict[str, Any]:
        """Lightweight real-time quote (no SMC engine, no microstructure cards).

        A background warmer refreshes recently requested ``(symbol, timeframe)``
        pairs every ~1.2s so warm calls return from memory in <5ms with a live
        price; only the very first uncached call computes inline (parallel
        ticker + forming bar + cached candle tail).
        """
        key = (symbol, timeframe)
        now = time.monotonic()
        with self._cache_lock:
            self._quote_active[key] = now
            entry = self._quote_cache.get(key)
        self._ensure_quote_warmer()
        if entry is not None:
            age = now - entry[0]
            payload = dict(entry[1])
            payload["stale"] = age > max(4.0, QUOTE_TTL_SECONDS * 2)
            # If warmer has fallen behind (e.g. exchange latency), nudge it.
            if age >= QUOTE_TTL_SECONDS:
                self._refresh_quote_async(symbol, timeframe)
            return payload

        payload = self._compute_quote(symbol, timeframe)
        with self._cache_lock:
            self._quote_cache[key] = (time.monotonic(), payload)
        payload["stale"] = False
        return payload

    def invalidate_dashboard_cache(self, symbol: str | None = None) -> None:
        """Force the next ``/api/dashboard`` call to rebuild SMC structure."""
        with self._dashboard_lock:
            if symbol is None:
                self._dashboard_cache.clear()
            else:
                for key in [k for k in self._dashboard_cache if k[0] == symbol]:
                    self._dashboard_cache.pop(key, None)

    def dashboard_snapshot(self, symbol: str, timeframe: str) -> dict[str, Any]:
        """Full dashboard payload with 4s SMC result cache + non-blocking micro cards."""
        key = (symbol, timeframe)
        now = time.monotonic()
        with self._dashboard_lock:
            entry = self._dashboard_cache.get(key)
        engine_cfg_hash = hashlib.md5(
            repr(sorted(self.settings.strategy.model_dump().items())).encode("utf-8")
        ).hexdigest()[:12]

        cached_payload: dict[str, Any] | None = None
        if entry is not None and entry[1].get("_engine_hash") == engine_cfg_hash:
            age = now - entry[0]
            # SMC structure is bar-driven (only closed bars move overlays):
            # serve the cached structure immediately with fresh quote/forming bar
            # and refresh SMC in background once it is older than 30s.
            cached_payload = entry[1]["payload"]
            if age >= 30.0:
                self._refresh_dashboard_async(symbol, timeframe, engine_cfg_hash)
        if cached_payload is None:
            with self._dashboard_lock:
                # Re-check inside the lock (another thread may have just built it).
                entry = self._dashboard_cache.get(key)
                if entry is not None and entry[1].get("_engine_hash") == engine_cfg_hash:
                    cached_payload = entry[1]["payload"]
            if cached_payload is None:
                cached_payload = self._build_dashboard_structure(symbol, timeframe, engine_cfg_hash)

        # Never mutate the cached object shared with other requests.
        payload = copy.deepcopy(cached_payload)
        # Reuse the quote warmer's cached ticker/forming bar (never blocks the
        # request thread on a cold 2s micro-cache expiry); also kick a warmer
        # refresh so the quote cache stays fresh.
        quote = self.quote_snapshot(symbol, timeframe)
        ticker = None
        if float(quote.get("price") or 0.0) > 0:
            ticker = {
                "last": quote["price"],
                "mark_price": quote.get("mark_price") or quote["price"],
                "funding_rate": quote.get("funding_rate") or 0.0,
                "change_percentage": quote.get("change_pct"),
                "high_24h": quote.get("high_24h"),
                "low_24h": quote.get("low_24h"),
                "volume_24h": quote.get("volume_24h"),
            }
        forming_bar = quote.get("forming_bar")
        stats = dict(payload.get("stats") or {})
        if ticker and float(ticker.get("last", 0.0) or 0.0) > 0:
            live_price = float(ticker["last"])
            stats["price"] = live_price
            stats["mark_price"] = float(ticker.get("mark_price", live_price) or live_price)
            stats["funding_rate"] = float(ticker.get("funding_rate", 0.0) or 0.0)
            if ticker.get("change_percentage") is not None:
                stats["change_pct"] = float(ticker["change_percentage"])
            if float(ticker.get("high_24h", 0.0) or 0.0) > 0:
                stats["high_24h"] = float(ticker["high_24h"])
            if float(ticker.get("low_24h", 0.0) or 0.0) > 0:
                stats["low_24h"] = float(ticker["low_24h"])
            if float(ticker.get("volume_24h", 0.0) or 0.0) > 0:
                stats["volume_24h"] = float(ticker["volume_24h"])
            stats["live_price_source"] = "exchange_ticker"
        stats["forming_bar"] = forming_bar
        payload["stats"] = stats
        payload["live_candle"] = forming_bar
        closed_records = [list(row) for row in (payload.get("closed_candles") or payload["candles"])]
        # Strip any previously merged forming bar beyond closed_candles.
        payload["candles"] = merge_forming_bar(closed_records, forming_bar)
        payload["source"] = self.data.source
        payload["generated_at"] = ms_to_iso(utc_now_ms())

        micro = self.micro_cards_snapshot(symbol, timeframe)
        payload["orderbook"] = micro.get("orderbook")
        payload["gex"] = micro.get("gex")
        payload["footprint"] = micro.get("footprint")
        payload["derivatives"] = micro.get("derivatives")
        micro_sources = {
            key_name: (card or {}).get("micro_source")
            for key_name, card in micro.items()
            if isinstance(card, dict)
        }
        payload["micro_source"] = micro_sources.get("orderbook") or "gate"
        payload["micro_sources"] = micro_sources
        return payload

    def _build_dashboard_structure(
        self, symbol: str, timeframe: str, engine_cfg_hash: str
    ) -> dict[str, Any]:
        from ..data.models import candles_to_records

        # Reuse cached candles when fresh; otherwise force a refresh so a new
        # closed bar lands promptly, then merge forming bar via serializer.
        frame = None
        last_exc: Exception | None = None
        try:
            frame = self.data.candles(symbol, timeframe, limit=720, force=False)
        except Exception as exc:  # noqa: BLE001 - provider failure handled below
            last_exc = exc
        if frame is None or frame.empty:
            try:
                frame = self.data.candles(symbol, timeframe, limit=720, force=True)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
        if frame is None or frame.empty:
            raise MarketDataUnavailableError(str(last_exc) or "行情数据不可用，且未启用合成数据回退。")

        forming_bar = None
        try:
            forming_bar = self.data.forming_bar(symbol, timeframe)
        except Exception:  # noqa: BLE001
            forming_bar = None

        # Run SMC on closed bars only (signals/overlays must not depend on an
        # unclosed bar); ``dashboard_payload`` merges the forming bar into the
        # returned ``candles`` for chart display only.
        engine = SMCEngine(self.settings.strategy)
        analysis = engine.run(frame, symbol, timeframe)
        payload = dashboard_payload(
            analysis,
            source=self.data.source,
            symbol=symbol,
            timeframe=timeframe,
            generated_at=ms_to_iso(utc_now_ms()),
            strategy_config=self.settings.strategy,
            ticker=None,
            forming_bar=forming_bar,
        )
        payload["closed_candles"] = candles_to_records(frame)
        payload["stats"]["forming_bar"] = forming_bar
        payload["live_candle"] = forming_bar
        with self._dashboard_lock:
            self._dashboard_cache[(symbol, timeframe)] = (
                time.monotonic(),
                {"_engine_hash": engine_cfg_hash, "payload": payload},
            )
        return payload

    def _refresh_dashboard_async(self, symbol: str, timeframe: str, engine_cfg_hash: str) -> None:
        key = (symbol, timeframe)
        with self._dashboard_lock:
            if key in self._dashboard_inflight:
                return
            self._dashboard_inflight.add(key)

        def _work() -> None:
            try:
                self.data.candles(symbol, timeframe, limit=720, force=True)
                self._build_dashboard_structure(symbol, timeframe, engine_cfg_hash)
            except Exception:  # pragma: no cover
                LOGGER.debug("background dashboard refresh failed", exc_info=True)
            finally:
                with self._dashboard_lock:
                    self._dashboard_inflight.discard(key)

        try:
            self._quote_pool.submit(_work)
        except RuntimeError:
            with self._dashboard_lock:
                self._dashboard_inflight.discard(key)

    # ------------------------------------------------------------- okx private
    def okx_orders_pending_snapshot(self, inst_type: str = "SWAP") -> dict[str, Any]:
        """Read-only OKX live / partially filled orders (orders-pending)."""
        return self._okx_private_snapshot("orders_pending", inst_type, archive=False)

    def okx_orders_snapshot(self, inst_type: str = "SWAP", *, archive: bool = False) -> dict[str, Any]:
        """Read-only OKX order history (7 days, or 3-month archive) - never places orders."""
        return self._okx_private_snapshot("orders", inst_type, archive=archive)

    def okx_fills_snapshot(self, inst_type: str = "SWAP", *, archive: bool = False) -> dict[str, Any]:
        """Read-only OKX fill details (3-day / 3-month archive)."""
        return self._okx_private_snapshot("fills", inst_type, archive=archive)

    def okx_bills_snapshot(self, *, archive: bool = False) -> dict[str, Any]:
        """Read-only OKX account ledger (7-day / 3-month archive)."""
        return self._okx_private_snapshot("bills", None, archive=archive)

    def _okx_private_snapshot(
        self, kind: str, inst_type: str | None, *, archive: bool
    ) -> dict[str, Any]:
        base: dict[str, Any] = {
            "available": False,
            "source": "okx",
            "reason": self.okx.private_reason(),
            "rows": [],
        }
        if not self.okx.enabled or not self.okx.private_available:
            return base
        try:
            if kind == "orders_pending":
                rows = self.okx.orders_pending(inst_type or "SWAP")
            elif kind == "orders":
                rows = self.okx.orders_history(inst_type or "SWAP", archive=archive)
            elif kind == "fills":
                rows = self.okx.fills(inst_type or "SWAP", archive=archive)
            else:
                rows = self.okx.bills(archive=archive)
            base.update({"available": True, "reason": None, "rows": rows})
            return base
        except OkxError as exc:
            base["reason"] = str(exc)
            return base
        except Exception as exc:  # noqa: BLE001 - never break the API
            base["reason"] = f"OKX 私有数据获取失败: {str(exc).splitlines()[0]}"[:240]
            return base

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
            pairs: list[tuple[str, str]] = []
            paper_pair = (
                getattr(self.settings.paper, "symbol", None) or self.settings.trading.default_symbol,
                getattr(self.settings.paper, "timeframe", None) or self.settings.trading.timeframe,
            )
            default_pair = (self.settings.trading.default_symbol, self.settings.trading.timeframe)
            pairs.append(paper_pair)
            if default_pair not in pairs:
                pairs.append(default_pair)
            for sym, tf in pairs:
                try:
                    self.data.candles(sym, tf, 720)
                    self.data.ticker(sym)
                    self.data.forming_bar(sym, tf)
                    self.quote_snapshot(sym, tf)
                    self.dashboard_snapshot(sym, tf)
                except Exception:  # pragma: no cover - warmup is best effort
                    continue

        threading.Thread(target=_run, name="axiom-warmup", daemon=True).start()

        # Self-iteration scheduler (no-op unless ``evolution.enabled`` is on).
        self.start_evolution_scheduler()

        # Live heartbeat / equity snapshot: only when the channel is armed.
        # While any hard lock is closed this is a no-op - it never builds a
        # client or touches the exchange.
        self.start_live_heartbeat()

        # Unified auto-trading scheduler (AXIOM_AUTOTRADE=1 by default):
        # paper mode -> keeps PaperDesk running; live mode (only when every hard
        # lock is open) -> bar-driven signal loop with risk gate + idempotent orders.
        try:
            self.auto_trader.start()
        except Exception:  # pragma: no cover - never block warmup
            LOGGER.exception("启动 AutoTrader 失败")

    # --------------------------------------------------------- live heartbeat
    def start_live_heartbeat(self) -> bool:
        """Start the background heartbeat when (and only when) live is armed."""
        try:
            if not self.live.enabled():
                return False
            if self._live_heartbeat_thread is not None and self._live_heartbeat_thread.is_alive():
                return True
            self._live_heartbeat_stop.clear()
            self._live_heartbeat_thread = threading.Thread(
                target=self._live_heartbeat_loop,
                name="axiom-live-heartbeat",
                daemon=True,
            )
            self._live_heartbeat_thread.start()
            return True
        except Exception:  # pragma: no cover - heartbeat is best effort
            LOGGER.exception("启动实盘心跳失败")
            return False

    def live_heartbeat_once(self) -> dict[str, Any] | None:
        """Fetch the account, refresh the risk state and persist one snapshot."""
        try:
            snapshot = self.live.fetch_account()
            state = self.live.refresh_risk_state(snapshot, storage=self.storage)
        except Exception as exc:  # noqa: BLE001 - heartbeat must never crash the app
            LOGGER.warning("实盘心跳失败：%s", exc)
            return None
        payload = {
            "account": snapshot.to_dict(),
            "risk_state": state.to_dict(),
            "blocking_reason": self.live.blocking_reason(),
            "testnet": self.live.testnet,
            "exchange": self.live.exchange_id,
        }
        try:
            self.storage.save_live_heartbeat(payload, utc_now_ms())
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("实盘心跳落盘失败：%s", exc)
        return payload

    def _live_heartbeat_loop(self) -> None:
        try:
            interval = float(os.getenv("AXIOM_LIVE_HEARTBEAT_SECONDS", "60") or 60)
        except (TypeError, ValueError):
            interval = 60.0
        interval = max(5.0, min(interval, 3600.0))
        while not self._live_heartbeat_stop.is_set():
            try:
                self.live_heartbeat_once()
            except Exception:  # pragma: no cover
                LOGGER.exception("实盘心跳循环异常")
            self._live_heartbeat_stop.wait(interval)

    def stop_live_heartbeat(self) -> None:
        """Stop the live heartbeat thread (if it was ever started)."""
        try:
            self._live_heartbeat_stop.set()
            thread = self._live_heartbeat_thread
            if thread is not None and thread.is_alive():
                thread.join(timeout=2.0)
        except Exception:  # pragma: no cover
            pass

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
            self.auto_trader.stop()
        except Exception:  # pragma: no cover
            pass
        try:
            self._evolution_stop.set()
            thread = self._evolution_thread
            if thread is not None and thread.is_alive():
                thread.join(timeout=2.0)
        except Exception:  # pragma: no cover
            pass
        try:
            self.stop_live_heartbeat()
        except Exception:  # pragma: no cover
            pass
        try:
            self.live.close()
        except Exception:  # pragma: no cover - shutdown must never raise
            pass
        try:
            self.desk.stop()
        except Exception:  # pragma: no cover - shutdown must never raise
            pass
        try:
            self._pool.shutdown(wait=False, cancel_futures=True)
        except Exception:  # pragma: no cover
            pass
        try:
            self.micro.close()
        except Exception:  # pragma: no cover
            pass
        try:
            self.okx.close()
        except Exception:  # pragma: no cover
            pass
        try:
            self._quote_warmer_stop.set()
            warmer = self._quote_warmer_thread
            if warmer is not None and warmer.is_alive():
                warmer.join(timeout=1.5)
        except Exception:  # pragma: no cover
            pass
        try:
            self._micro_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:  # pragma: no cover
            pass
        try:
            self._quote_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:  # pragma: no cover
            pass
        try:
            self._quote_fetch_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:  # pragma: no cover
            pass
        try:
            self.storage.close()
        except Exception:  # pragma: no cover
            pass
