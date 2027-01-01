"""新策略族闸门验证（只读共享文件；不改 engine.py / validation.py / config）。

口径与 ``docs/strategy-improvement-report.md`` §3.1 完全一致：

* 数据：Gate 公共 REST，BTC/ETH × 15m/1h，各 5999 根（``var/new_strategies/*.csv`` 缓存）。
* 成本：fee 4 bps、slippage 1.5 bps、funding 0.01 bps / 32 bars。
* 主指标 avg_r；随机对照 trials=200、seed=20240101、α=0.05。
* 全样本门槛：``compare_to_null(avg_r)`` 通过且成交 ≥ 20。
* 样本外门槛：末 30% 窗口冷启动 +200 根预热，只统计 ``entry_time ≥ 切分点`` 的成交；
  随机对照在纯 OOS 1800 根上生成；要求 p<0.05 且百分位 ≥95，且 trades≥8、sharpe≥0、
  total_return ≥ −2%。

驱动方式（零侵入）：``backtest.engine`` 与 ``backtest.validation`` 都是
``SMCEngine(request.to_strategy_config()).run(candles, symbol, timeframe)``。
本脚本只在这两个**模块命名空间**里把 ``SMCEngine`` 换成
``strategies_new.NewStrategyAdapter``，再让新族名出现在 ``enabled_strategies``
里；回测、随机对照、显著性检验全部走项目原代码，口径不会漂移。

用法（项目 .venv 的 python）::

    python scripts/validate_new_strategies.py fetch                 # 只拉数据/缓存 CSV
    python scripts/validate_new_strategies.py run --workers 12      # 跑全部格子
    python scripts/validate_new_strategies.py run --only sweep_rev  # 只跑某配置
    python scripts/validate_new_strategies.py table                 # 由 JSON 重印对比表
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Iterable

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from axiom_perp.analysis.strategies_new import (  # noqa: E402
    NEW_STRATEGY_NAMES,
    NewStrategyAdapter,
    NewStrategyConfig,
)
from axiom_perp.backtest import engine as bt_engine  # noqa: E402
from axiom_perp.backtest import validation as bt_validation  # noqa: E402
from axiom_perp.backtest.engine import BacktestEngine, BacktestRequest  # noqa: E402
from axiom_perp.backtest.metrics import compute_metrics  # noqa: E402
from axiom_perp.config import Settings  # noqa: E402
from axiom_perp.data.models import InstrumentSpec  # noqa: E402
from axiom_perp.execution.models import TradeRecord  # noqa: E402
from axiom_perp.utils import timeframe_to_ms  # noqa: E402

# --------------------------------------------------------------------------- gate 口径
SERIES: tuple[tuple[str, str], ...] = (
    ("BTC/USDT:USDT", "15m"),
    ("BTC/USDT:USDT", "1h"),
    ("ETH/USDT:USDT", "15m"),
    ("ETH/USDT:USDT", "1h"),
)
BARS = 5999
TRIALS = 200
SEED = 20240101
ALPHA = 0.05
MIN_TRADES = 20
OOS_TRAIN_RATIO = 0.70
OOS_MIN_TRADES = 8
OOS_MIN_SHARPE = 0.0
OOS_MIN_RETURN_PCT = -2.0
FEE_BPS = 4.0
SLIPPAGE_BPS = 1.5
FUNDING_BPS = 0.01
FUNDING_INTERVAL_BARS = 32

DATA_DIR = PROJECT_ROOT / "var" / "new_strategies"
RESULT_JSON = DATA_DIR / "results.json"
EXISTING_JSON = DATA_DIR / "existing_reference.json"

# 参考配置（线程 1 快照：swing_length=4, max_leverage=3，其余同 settings.json）
REF_SWING_LENGTH = 4
REF_MAX_LEVERAGE = 3.0
REF_CONFIDENCE = 70.0
REF_MIN_RR = 2.0

# 配置：单族 5 个 + 现有四族（同口径复测）+ 新族合并 + 部署候选（现有四族 + 全部新族）
EXISTING_FAMILIES = ("pb", "ifvg", "smc", "ote")
CONFIGS: dict[str, tuple[str, ...]] = {
    "pb": ("pb",),
    "ifvg": ("ifvg",),
    "smc": ("smc",),
    "ote": ("ote",),
    "vp": ("vp",),
    "sweep_rev": ("sweep_rev",),
    "va_rev": ("va_rev",),
    "cvd_res": ("cvd_res",),
    "orb_break": ("orb_break",),
    "funding": ("funding",),
    "new_all": tuple(NEW_STRATEGY_NAMES),
    "deploy_all": EXISTING_FAMILIES + tuple(NEW_STRATEGY_NAMES),
}
CONFIG_LABELS: dict[str, str] = {
    "pb": "pb（现有）",
    "ifvg": "ifvg（现有）",
    "smc": "smc（现有）",
    "ote": "ote（现有）",
    "vp": "vp（现有）",
    "sweep_rev": "扫损反转",
    "va_rev": "价值区回归",
    "cvd_res": "CVD结构共振",
    "orb_break": "时段区间突破",
    "funding": "资金费率倾向",
    "new_all": "新族合并",
    "deploy_all": "部署候选(四族+新族)",
}


# --------------------------------------------------------------------------- 数据
def series_key(symbol: str, timeframe: str) -> str:
    return f"{symbol.split('/')[0].lower()}_{timeframe}"


def csv_path(symbol: str, timeframe: str) -> Path:
    return DATA_DIR / f"{series_key(symbol, timeframe)}.csv"


def funding_path(symbol: str) -> Path:
    return DATA_DIR / f"{symbol.split('/')[0].lower()}_funding.csv"


def fetch_series(symbol: str, timeframe: str, bars: int = BARS) -> pd.DataFrame:
    """通过项目自己的 GateFuturesProvider 拉 K 线（只读公共接口，无需密钥）。

    provider 会丢弃尚未收盘的最后一根，所以多要 2 根再截到 ``bars`` 根。
    """
    from axiom_perp.data.provider import GateFuturesProvider

    provider = GateFuturesProvider(timeout=20.0)
    frame = provider.fetch_candles(symbol, timeframe, bars + 2)
    return frame.tail(bars).reset_index(drop=True)


def fetch_funding(symbol: str, days: int = 180) -> list[dict[str, float]]:
    """Gate 公共资金费率历史（``from``/``to`` 分页；接口上限 180 天）。

    Gate 不带 ``from``/``to`` 时只返回最近 90 条；这里按 30 天窗口分页，
    拿满 180 天（约 540 次结算）。时间戳统一转成毫秒。
    """
    import httpx

    contract = symbol.split("/")[0] + "_USDT"
    now = int(time.time())
    start = now - days * 86_400 + 3_600
    rows: dict[int, float] = {}
    with httpx.Client(timeout=20.0) as client:
        cursor = start
        while cursor < now:
            end = min(cursor + 30 * 86_400, now)
            response = client.get(
                "https://api.gateio.ws/api/v4/futures/usdt/funding_rate",
                params={"contract": contract, "from": cursor, "to": end, "limit": 1000},
            )
            response.raise_for_status()
            for item in response.json() or []:
                rows[int(item["t"]) * 1000] = float(item["r"])
            cursor = end + 1
    return [{"ts": ts, "rate": rows[ts]} for ts in sorted(rows)]


def ensure_data(refresh: bool = False) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for symbol, timeframe in SERIES:
        path = csv_path(symbol, timeframe)
        need = refresh or not path.exists()
        if not need:
            cached = pd.read_csv(path)
            need = len(cached) < BARS or bool(cached["ts"].duplicated().any())
        if need:
            frame = fetch_series(symbol, timeframe)
            frame.to_csv(path, index=False)
            print(f"[fetch] {path.name}: {len(frame)} bars")
        else:
            print(f"[cache] {path.name}: {len(cached)} bars")
    for symbol in sorted({item[0] for item in SERIES}):
        path = funding_path(symbol)
        need = refresh or not path.exists()
        if not need:
            cached_funding = pd.read_csv(path)
            # 少于 400 条说明是旧的 90 条版本（30 天），重新拉 180 天
            need = len(cached_funding) < 400
        if need:
            rows = fetch_funding(symbol)
            with path.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=["ts", "rate"])
                writer.writeheader()
                writer.writerows(rows)
            print(f"[fetch] {path.name}: {len(rows)} rows")
        else:
            print(f"[cache] {path.name}: {len(cached_funding)} rows")


def load_series(symbol: str, timeframe: str) -> pd.DataFrame:
    frame = pd.read_csv(csv_path(symbol, timeframe))
    frame = frame.dropna(subset=["ts", "open", "high", "low", "close"]).reset_index(drop=True)
    for column in ("ts",):
        frame[column] = frame[column].astype("int64")
    for column in ("open", "high", "low", "close", "volume"):
        frame[column] = frame[column].astype("float64")
    return frame


def load_funding(symbol: str) -> list[dict[str, float]]:
    path = funding_path(symbol)
    if not path.exists():
        return []
    frame = pd.read_csv(path)
    return [
        {"ts": int(row.ts), "rate": float(row.rate)}
        for row in frame.itertuples(index=False)
    ]


# --------------------------------------------------------------------------- 驱动
def reference_settings() -> Settings:
    """参考配置快照：从 config/default.json 读默认值，不读 config/settings.json。

    ``Settings()`` 会加载 ``config/settings.json``（用户文件），而该文件被 API
    服务持续改写（max_leverage=100）。所以这里先清空用户文件路径，只读默认值，
    再套用线程 1 快照的 swing_length=4 / max_leverage=3。
    """
    import axiom_perp.config as config_module

    original = config_module.USER_CONFIG_PATH
    try:
        config_module.USER_CONFIG_PATH = PROJECT_ROOT / "config" / "__does_not_exist__.json"
        settings = Settings()
    finally:
        config_module.USER_CONFIG_PATH = original
    settings.trading.max_leverage = REF_MAX_LEVERAGE
    settings.trading.leverage_min = min(settings.trading.leverage_min, REF_MAX_LEVERAGE)
    settings.trading.leverage_max = max(settings.trading.leverage_max, REF_MAX_LEVERAGE)
    settings.trading.max_open_positions = 2
    settings.strategy.swing_length = REF_SWING_LENGTH
    settings.strategy.min_confidence = REF_CONFIDENCE
    settings.strategy.min_rr = REF_MIN_RR
    settings.strategy.enabled_strategies = list(EXISTING_FAMILIES)
    settings.execution.fee_bps = FEE_BPS
    settings.execution.slippage_bps = SLIPPAGE_BPS
    settings.execution.funding_rate_bps = FUNDING_BPS
    settings.execution.funding_interval_bars = FUNDING_INTERVAL_BARS
    return settings


def make_request(config_name: str, symbol: str, timeframe: str, bars: int) -> BacktestRequest:
    families = list(CONFIGS[config_name])
    return BacktestRequest(
        symbol=symbol,
        timeframe=timeframe,
        limit=bars,
        starting_equity=10_000.0,
        fee_bps=FEE_BPS,
        slippage_bps=SLIPPAGE_BPS,
        funding_rate_bps=FUNDING_BPS,
        funding_interval_bars=FUNDING_INTERVAL_BARS,
        risk_per_trade_pct=1.0,
        max_leverage=REF_MAX_LEVERAGE,
        margin_mode="cross",
        max_open_positions=2,
        max_drawdown_pct=15.0,
        daily_loss_limit_pct=3.0,
        min_confidence=REF_CONFIDENCE,
        min_rr=REF_MIN_RR,
        target_rr=2.5,
        swing_length=REF_SWING_LENGTH,
        stop_buffer_atr=0.18,
        break_even_after_r=1.0,
        trailing_stop_atr=3.0,
        signal_cooldown_bars=6,
        max_hold_bars=96,
        enabled_strategies=families,
        allow_long=True,
        allow_short=True,
        benchmark=True,
    )


def install_adapter(funding_by_symbol: dict[str, list[dict[str, float]]]) -> None:
    """把两个模块命名空间里的 SMCEngine 换成「按族路由」的工厂（零侵入）。

    * 配置里只有旧族（pb/ifvg/smc/ote）→ 原版 ``SMCEngine``，逐位复现线程 2 数字；
    * 只有新族 → ``NewStrategyAdapter``；
    * 新旧混合（``deploy_all``）→ ``SuiteAdapter``，两套引擎各跑一遍再合并信号。

    只改 ``backtest.engine`` / ``backtest.validation`` 的模块属性，不碰文件。
    """
    original_engine = bt_engine.SMCEngine

    class SuiteAdapter:
        """旧族走原引擎、新族走新引擎；合并两边的 Analysis。"""

        def __init__(self, strategy_config: Any = None) -> None:
            self._legacy = original_engine(strategy_config)
            suite = NewStrategyConfig.from_strategy_config(strategy_config)
            self._new = NewStrategyAdapter(
                strategy_config, suite_config=suite, funding_by_symbol=funding_by_symbol
            )
            enabled = set(getattr(strategy_config, "enabled_strategies", []) or [])
            self._use_legacy = bool(enabled & set(EXISTING_FAMILIES))
            self._use_new = bool(enabled & set(NEW_STRATEGY_NAMES))

        def run(self, candles: Any, symbol: str = "BTC/USDT:USDT", timeframe: str = "15m"):
            if self._use_legacy and not self._use_new:
                return self._legacy.run(candles, symbol, timeframe)
            if self._use_new and not self._use_legacy:
                return self._new.run(candles, symbol, timeframe)
            legacy = self._legacy.run(candles, symbol, timeframe)
            new = self._new.run(candles, symbol, timeframe)
            legacy.signals = sorted(
                list(legacy.signals) + list(new.signals),
                key=lambda item: (item.index, -item.confidence),
            )
            legacy.stats = {
                **(legacy.stats or {}),
                "new_families": (new.stats or {}).get("families", {}),
            }
            return legacy

    def factory(strategy_config: Any = None):
        return SuiteAdapter(strategy_config)

    bt_engine.SMCEngine = factory  # type: ignore[assignment]
    bt_validation.SMCEngine = factory  # type: ignore[assignment]


def _split_index(total: int, train_ratio: float = OOS_TRAIN_RATIO) -> int:
    """与 walker 相同的 70/30 切分（clamp 到 [60, total-60]）。"""
    return max(60, min(total - 60, int(total * train_ratio)))


def _window(candles: pd.DataFrame, start: int, end: int, warmup: int) -> pd.DataFrame:
    begin = max(0, start - warmup)
    return candles.iloc[begin:end].reset_index(drop=True)


def _bars_per_year(timeframe: str) -> float:
    step = int(timeframe_to_ms(timeframe))
    return 365.0 * 86_400_000.0 / step if step > 0 else 35_040.0


def _window_metrics(result: Any, start_ts: int, timeframe: str) -> dict[str, Any]:
    """与 ``WalkForwardOptimizer._window_metrics`` 逐行一致。"""
    curve = [point for point in result.equity_curve if int(point.get("time", 0)) >= start_ts]
    trades = [trade for trade in result.trades if int(trade.get("entry_time", 0)) >= start_ts]
    if not curve:
        return dict(result.metrics)
    starting = float(curve[0].get("equity", result.metrics.get("starting_equity", 0.0)))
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
    return compute_metrics(curve, records, starting, _bars_per_year(timeframe))


# --------------------------------------------------------------------------- 单格
def run_cell(job: tuple[str, str, str, int]) -> dict[str, Any]:
    """跑一个（配置 × 序列）格子的全样本 + OOS 闸门。子进程入口。"""
    config_name, symbol, timeframe, trials = job
    started = time.time()
    settings = reference_settings()
    funding_by_symbol = {symbol: load_funding(symbol)}
    install_adapter(funding_by_symbol)

    candles = load_series(symbol, timeframe)
    total = len(candles)
    request = make_request(config_name, symbol, timeframe, total)
    engine = BacktestEngine(settings)
    spec = None

    # ---- 全样本
    result = engine.run(candles, request, data_source="gate")
    observed = bt_validation.observed_metrics(result.metrics)
    null = bt_validation.random_signal_baseline(
        candles, request, trials=trials, seed=SEED, settings=settings, spec=spec
    )
    significance = bt_validation.compare_to_null(observed, null, metric="avg_r", alpha=ALPHA)
    trades_full = int(result.metrics.get("trades", 0))
    full_passed = bool(
        significance.passed and trades_full >= MIN_TRADES and result.signals_generated >= MIN_TRADES
    )

    # ---- OOS：末 30% 冷启动 + 200 根预热
    split = _split_index(total, OOS_TRAIN_RATIO)
    warmup = min(200, max(30, split // 3))
    test_frame = _window(candles, split, total, warmup)
    test_start_ts = int(candles["ts"].iloc[split])
    oos_result = engine.run(test_frame, request, data_source="gate")
    oos_metrics = _window_metrics(oos_result, test_start_ts, timeframe)
    oos_observed = bt_validation.observed_metrics(oos_metrics)
    oos_null = bt_validation.random_signal_baseline(
        test_frame, request, trials=trials, seed=SEED, settings=settings, spec=spec
    )
    oos_significance = bt_validation.compare_to_null(
        oos_observed, oos_null, metric="avg_r", alpha=ALPHA
    )
    oos_trades = int(oos_metrics.get("trades", 0))
    oos_quality = bool(
        oos_trades >= OOS_MIN_TRADES
        and float(oos_metrics.get("sharpe", 0.0)) >= OOS_MIN_SHARPE
        and float(oos_metrics.get("total_return_pct", 0.0)) >= OOS_MIN_RETURN_PCT
    )
    oos_passed = bool(oos_significance.passed and oos_quality)
    passed = bool(full_passed and oos_passed)

    # ---- 分族成交构成
    per_family: dict[str, dict[str, float]] = {}
    for trade in result.trades:
        name = str(trade.get("strategy", "?"))
        bucket = per_family.setdefault(name, {"trades": 0, "sum_r": 0.0, "wins": 0})
        bucket["trades"] += 1
        bucket["sum_r"] += float(trade.get("r_multiple", 0.0) or 0.0)
        bucket["wins"] += 1 if float(trade.get("pnl", 0.0) or 0.0) > 0 else 0
    for bucket in per_family.values():
        bucket["avg_r"] = bucket["sum_r"] / bucket["trades"] if bucket["trades"] else 0.0

    return {
        "config": config_name,
        "symbol": symbol,
        "timeframe": timeframe,
        "series": series_key(symbol, timeframe),
        "bars": total,
        "signals": int(result.signals_generated),
        "trades": trades_full,
        "win_rate_pct": float(result.metrics.get("win_rate_pct", 0.0)),
        "total_return_pct": float(result.metrics.get("total_return_pct", 0.0)),
        "sharpe": float(result.metrics.get("sharpe", 0.0)),
        "max_drawdown_pct": float(result.metrics.get("max_drawdown_pct", 0.0)),
        "avg_r": float(result.metrics.get("avg_r", 0.0)),
        "profit_factor": float(result.metrics.get("profit_factor", 0.0)),
        "null_mean": float(significance.null_mean),
        "null_std": float(significance.null_std),
        "z_score": float(significance.z_score),
        "p_value": float(significance.p_value),
        "percentile": float(significance.percentile),
        "null_passed": bool(significance.passed),
        "full_passed": full_passed,
        "oos_trades": oos_trades,
        "oos_avg_r": float(oos_metrics.get("avg_r", 0.0)),
        "oos_return_pct": float(oos_metrics.get("total_return_pct", 0.0)),
        "oos_sharpe": float(oos_metrics.get("sharpe", 0.0)),
        "oos_null_mean": float(oos_significance.null_mean),
        "oos_null_std": float(oos_significance.null_std),
        "oos_p_value": float(oos_significance.p_value),
        "oos_percentile": float(oos_significance.percentile),
        "oos_null_passed": bool(oos_significance.passed),
        "oos_quality_passed": oos_quality,
        "oos_passed": oos_passed,
        "passed": passed,
        "warnings": list(result.warnings)[:5],
        "per_family_trades": per_family,
        "enabled": list(CONFIGS[config_name]),
        "trials": trials,
        "elapsed_s": round(time.time() - started, 1),
    }


# --------------------------------------------------------------------------- 表格
def _mark(flag: bool) -> str:
    return "✓" if flag else "✗"


def format_table(rows: Iterable[dict[str, Any]], configs: Iterable[str] | None = None) -> str:
    order = list(configs) if configs is not None else list(CONFIGS)
    header = (
        "| 序列 | 配置 | 信号 | 成交 | 胜率% | 收益% | Sharpe | avg_r | 对照均值±std | p | 百分位 | 全样本 | "
        "OOS成交 | OOS avg_r | OOS p | OOS质量 | OOS | 过闸 |"
    )
    lines = [header, "|---|---|---:|---:|---:|---:|---:|---:|---|---:|---:|---|---:|---:|---:|---|---|---|"]
    indexed = {(row["config"], row["series"]): row for row in rows}
    for symbol, timeframe in SERIES:
        key = series_key(symbol, timeframe)
        for config_name in order:
            row = indexed.get((config_name, key))
            if row is None:
                continue
            lines.append(
                f"| {key} | {config_name} | {row['signals']} | {row['trades']} | "
                f"{row['win_rate_pct']:.1f} | {row['total_return_pct']:+.2f} | {row['sharpe']:+.2f} | "
                f"{row['avg_r']:+.4f} | {row['null_mean']:+.4f}±{row['null_std']:.4f} | "
                f"{row['p_value']:.4f} | {row['percentile']:.1f} | {_mark(row['full_passed'])} | "
                f"{row['oos_trades']} | {row['oos_avg_r']:+.4f} | {row['oos_p_value']:.4f} | "
                f"{_mark(row['oos_quality_passed'])} | {_mark(row['oos_passed'])} | {_mark(row['passed'])} |"
            )
    return "\n".join(lines)


def summary(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    rows = list(rows)
    out: dict[str, Any] = {}
    for config_name in CONFIGS:
        cells = [row for row in rows if row["config"] == config_name]
        if not cells:
            continue
        out[config_name] = {
            "cells": len(cells),
            "passed": [f"{row['series']}" for row in cells if row["passed"]],
            "full_passed": [f"{row['series']}" for row in cells if row["full_passed"]],
            "oos_passed": [f"{row['series']}" for row in cells if row["oos_passed"]],
            "trades": sum(row["trades"] for row in cells),
            "avg_r_mean": round(float(np.mean([row["avg_r"] for row in cells])), 4),
            "best": max(cells, key=lambda row: row["avg_r"])["series"],
        }
    return out


def write_markdown(rows: list[dict[str, Any]], path: Path) -> None:
    text = "# 新策略族闸门结果（自动生成）\n\n" + format_table(rows) + "\n"
    path.write_text(text, encoding="utf-8")


# --------------------------------------------------------------------------- main
def run_all(
    configs: list[str],
    workers: int,
    trials: int,
    out_path: Path,
    resume: bool = True,
) -> list[dict[str, Any]]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    existing: dict[tuple[str, str], dict[str, Any]] = {}
    if resume and out_path.exists():
        for row in json.loads(out_path.read_text(encoding="utf-8")).get("rows", []):
            existing[(row["config"], row["series"])] = row
    jobs = [
        (config_name, symbol, timeframe, trials)
        for config_name in configs
        for symbol, timeframe in SERIES
    ]
    pending = [job for job in jobs if (job[0], series_key(job[1], job[2])) not in existing]
    print(f"[run] jobs={len(jobs)} pending={len(pending)} workers={workers} trials={trials}")
    if pending:
        started = time.time()
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(run_cell, job): job for job in pending}
            done = 0
            for future in as_completed(futures):
                job = futures[future]
                try:
                    row = future.result()
                except Exception as exc:  # noqa: BLE001
                    print(f"[fail] {job}: {type(exc).__name__}: {exc}")
                    continue
                existing[(row["config"], row["series"])] = row
                done += 1
                print(
                    f"[{done}/{len(pending)}] {row['config']:10s} {row['series']:9s} "
                    f"signals={row['signals']} trades={row['trades']} avg_r={row['avg_r']:+.4f} "
                    f"p={row['p_value']:.4f} full={_mark(row['full_passed'])} "
                    f"oos_trades={row['oos_trades']} oos_p={row['oos_p_value']:.4f} "
                    f"oos={_mark(row['oos_passed'])} -> {'PASS' if row['passed'] else 'fail'} "
                    f"({row['elapsed_s']}s)",
                    flush=True,
                )
                payload = {
                    "meta": {
                        "bars": BARS,
                        "trials": trials,
                        "seed": SEED,
                        "alpha": ALPHA,
                        "fee_bps": FEE_BPS,
                        "slippage_bps": SLIPPAGE_BPS,
                        "funding_bps": FUNDING_BPS,
                        "swing_length": REF_SWING_LENGTH,
                        "max_leverage": REF_MAX_LEVERAGE,
                        "min_confidence": REF_CONFIDENCE,
                        "min_rr": REF_MIN_RR,
                        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
                    },
                    "rows": sorted(
                        existing.values(), key=lambda item: (item["config"], item["series"])
                    ),
                }
                out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"[run] finished in {time.time() - started:.1f}s")
    rows = sorted(existing.values(), key=lambda item: (item["config"], item["series"]))
    return rows


def _force_utf8_stdout() -> None:
    """Windows 控制台/重定向到文件时默认是 GBK，'✓'/'✗' 会抛 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):  # pragma: no cover - 非标准流
            pass


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdout()
    parser = argparse.ArgumentParser(description="新策略族闸门验证")
    sub = parser.add_subparsers(dest="command", required=True)
    fetch_parser = sub.add_parser("fetch", help="拉 Gate 数据并缓存 CSV")
    fetch_parser.add_argument("--refresh", action="store_true")
    run_parser = sub.add_parser("run", help="跑闸门")
    run_parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 4) // 2))
    run_parser.add_argument("--trials", type=int, default=TRIALS)
    run_parser.add_argument("--only", nargs="*", default=None)
    run_parser.add_argument("--fresh", action="store_true", help="忽略已有 results.json")
    table_parser = sub.add_parser("table", help="由 results.json 打印对比表")
    table_parser.add_argument("--only", nargs="*", default=None)
    args = parser.parse_args(argv)

    if args.command == "fetch":
        ensure_data(refresh=args.refresh)
        return 0
    if args.command == "table":
        payload = json.loads(RESULT_JSON.read_text(encoding="utf-8"))
        print(format_table(payload["rows"], configs=args.only or None))
        print(json.dumps(summary(payload["rows"]), ensure_ascii=False, indent=1))
        return 0

    ensure_data(refresh=False)
    configs = list(CONFIGS)
    if args.only:
        unknown = [name for name in args.only if name not in CONFIGS]
        if unknown:
            print(f"未知配置：{unknown}；可选 {list(CONFIGS)}")
            return 2
        configs = args.only
    rows = run_all(configs, args.workers, args.trials, RESULT_JSON, resume=not args.fresh)
    print(format_table(rows, configs=configs))
    print(json.dumps(summary(rows), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
