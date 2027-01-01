"""Shared runtime state for the HTTP layer."""

from __future__ import annotations

import logging
import os
import threading
from collections import deque
from datetime import datetime, timezone
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from ..backtest.engine import BacktestEngine, BacktestRequest, BacktestResult
from ..backtest.validation import observed_metrics, significance_report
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
from ..execution.desk import PaperDesk
from ..execution.live import LiveBroker
from ..optimize.evolution import EvolutionLoop, EvolutionReport
from ..optimize.walker import OptimizerResult, WalkForwardOptimizer
from ..storage.db import Storage
from ..utils import safe_div, timeframe_to_ms, utc_now_ms

LOGGER = logging.getLogger("axiom.state")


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
        """Re-read the persisted settings and push them into the live services."""
        with self._lock:
            self.settings = load_settings()
            self.data.settings = self.settings
            self.desk.apply_settings(self.settings)
            self.backtest_engine.settings = self.settings
            self.optimizer.settings = self.settings
            self.evolution.settings = self.settings
            self.evolution.optimizer = self.optimizer
            self.evolution.data = self.data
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
            base.update(analysis)
            base.update(
                {
                    "available": bool(analysis.get("available")),
                    "source": "okx",
                    "symbol": symbol,
                    "contract": book.get("inst_id"),
                    "book_id": book.get("book_id"),
                    "updated_at": book.get("updated_at") or base["updated_at"],
                    "events": [],
                    "monitor": {},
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

    def okx_trades_snapshot(self, symbol: str, *, minutes: int = 5, max_pages: int = 4) -> dict[str, Any]:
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
                result = footprint_from_trades(
                    payload.get("trades") or [],
                    multiplier=multiplier,
                    bucket_ms=60_000,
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
            tf = self.settings.trading.timeframe
            frame = self.data.candles(symbol, tf, limit=120)
            fallback = footprint_from_candles(
                frame,
                bucket_ms=60_000,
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
            try:
                self.data.candles(
                    self.settings.trading.default_symbol,
                    self.settings.trading.timeframe,
                    300,
                )
            except Exception:  # pragma: no cover - warmup is best effort
                return

        threading.Thread(target=_run, name="axiom-warmup", daemon=True).start()

        # Self-iteration scheduler (no-op unless ``evolution.enabled`` is on).
        self.start_evolution_scheduler()

        # Live heartbeat / equity snapshot: only when the channel is armed.
        # While any hard lock is closed this is a no-op - it never builds a
        # client or touches the exchange.
        self.start_live_heartbeat()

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
            self.storage.close()
        except Exception:  # pragma: no cover
            pass
