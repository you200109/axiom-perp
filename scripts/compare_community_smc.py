"""Real-data comparison: Axiom's SMC engine vs the community library + candidate signals.

What this script does (all read-only with respect to shared project files):

1. Fetches real Gate.io USDT-perpetual candles through the project's own
   ``GateFuturesProvider`` (public REST, no key) for BTC and ETH on 15m and 1h,
   caches them under ``var/community_smc/`` (git-ignored) and reuses the cache
   when the network is unavailable.
2. Runs Axiom's ``SMCEngine`` and the upstream ``smartmoneyconcepts`` library
   (PyPI 0.0.27, MIT) on the same candles and writes an object-by-object
   agreement report (``compare_with_library``).
3. Runs the causal community port (``CommunityDetector``) and checks it against
   the library: exact swing / FVG parity, structure events that are a superset
   of the library's *non-lookahead* events, live order-block parity, equal-level
   liquidity pools.
4. Backtests the candidate signals ``cm_ifvg`` / ``cm_smc`` / ``cm_pb`` on the
   real data with the project's own engine (``CommunityBacktestEngine`` - same
   costs, leverage, cross-liquidation, exits and metrics as ``BacktestEngine``)
   and applies the project's random-entry significance gate, full sample and
   out-of-sample (last 30%, 200-bar warm-up).  Built-in strategies are run on
   the same candles for context.

Usage (project ``.venv`` python)::

    python scripts/compare_community_smc.py fetch
    python scripts/compare_community_smc.py run --workers 8
    python scripts/compare_community_smc.py run --trials 50 --bars 1500   # quick
    python scripts/compare_community_smc.py table                          # re-print from JSON
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from axiom_perp.analysis.community_backtest import (  # noqa: E402
    COMMUNITY_STRATEGIES,
    CommunityBacktestEngine,
    community_signals,
    community_significance_report,
)
from axiom_perp.analysis.community_detector import (  # noqa: E402
    CommunityConfig,
    CommunityDetector,
)
from axiom_perp.analysis.community_smc import (  # noqa: E402
    compare_with_library,
    library_fvgs,
    library_liquidity,
    library_order_blocks,
    library_structure,
    library_swings,
    run_library,
)
from axiom_perp.analysis.engine import SMCEngine  # noqa: E402
from axiom_perp.backtest import validation as bt_validation  # noqa: E402
from axiom_perp.backtest.engine import BacktestEngine, BacktestRequest  # noqa: E402
from axiom_perp.backtest.metrics import compute_metrics  # noqa: E402
from axiom_perp.config import default_settings  # noqa: E402
from axiom_perp.execution.models import TradeRecord  # noqa: E402
from axiom_perp.utils import timeframe_to_ms  # noqa: E402

# --------------------------------------------------------------------------- config
SERIES: tuple[tuple[str, str], ...] = (
    ("BTC/USDT:USDT", "15m"),
    ("BTC/USDT:USDT", "1h"),
    ("ETH/USDT:USDT", "15m"),
    ("ETH/USDT:USDT", "1h"),
)
BARS = 3000
TRIALS = 200
SEED = 20240101
ALPHA = 0.05
MIN_TRADES = 20
OOS_TRAIN_RATIO = 0.70
OOS_MIN_TRADES = 8
OOS_MIN_SHARPE = 0.0
OOS_MIN_RETURN_PCT = -2.0
OOS_WARMUP = 200

FEE_BPS = 4.0
SLIPPAGE_BPS = 1.5
FUNDING_BPS = 1.0
FUNDING_INTERVAL_BARS = 32

DATA_DIR = PROJECT_ROOT / "var" / "community_smc"
RESULT_JSON = PROJECT_ROOT / "docs" / "community-smc-comparison.json"
RESULT_MD = PROJECT_ROOT / "docs" / "community-smc-comparison.md"

#: Candidate configs: the three community-port strategies and the merged set.
#: ``*_def`` variants add the project's default confidence/RR filters on top.
CANDIDATE_CONFIGS: dict[str, dict[str, Any]] = {
    "cm_ifvg": {"enabled": ["cm_ifvg"]},
    "cm_smc": {"enabled": ["cm_smc"]},
    "cm_pb": {"enabled": ["cm_pb"]},
    "cm_all": {"enabled": list(COMMUNITY_STRATEGIES)},
    "cm_ifvg_def": {"enabled": ["cm_ifvg"], "min_confidence": 68.0, "min_rr": 1.8},
    "cm_pb_def": {"enabled": ["cm_pb"], "min_confidence": 68.0, "min_rr": 1.8},
}
#: Built-in reference runs on the same candles (context only, not gated here).
REFERENCE_CONFIGS: dict[str, dict[str, Any]] = {
    "builtin_ifvg": {"enabled_strategies": ["ifvg"], "min_confidence": 68.0, "min_rr": 1.8},
    "builtin_all": {
        "enabled_strategies": ["pb", "ifvg", "smc", "ote"],
        "min_confidence": 68.0,
        "min_rr": 1.8,
    },
}


# --------------------------------------------------------------------------- data
def series_key(symbol: str, timeframe: str) -> str:
    return f"{symbol.split('/')[0].lower()}_{timeframe}"


def csv_path(symbol: str, timeframe: str) -> Path:
    return DATA_DIR / f"{series_key(symbol, timeframe)}.csv"


def fetch_series(symbol: str, timeframe: str, bars: int = BARS, refresh: bool = False) -> pd.DataFrame:
    """Gate public REST via the project provider; falls back to the local cache."""
    path = csv_path(symbol, timeframe)
    if path.exists() and not refresh:
        cached = pd.read_csv(path)
        if len(cached) >= min(bars, 500):
            return cached.tail(bars).reset_index(drop=True)
    try:
        from axiom_perp.data.provider import GateFuturesProvider

        provider = GateFuturesProvider(timeout=20.0)
        frame = provider.fetch_candles(symbol, timeframe, bars + 2)
        frame = frame.tail(bars).reset_index(drop=True)
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        frame.to_csv(path, index=False)
        return frame
    except Exception as exc:  # network down -> cached copy, if any
        if path.exists():
            return pd.read_csv(path).tail(bars).reset_index(drop=True)
        raise RuntimeError(f"cannot fetch {symbol} {timeframe}: {exc}") from exc


# --------------------------------------------------------------------------- parity
def detector_parity(candles: pd.DataFrame, detector: CommunityDetector, library: Any) -> dict[str, Any]:
    """CommunityDetector vs the library's final output (the causal-vs-full check)."""
    cfg = detector.config
    analysis = detector.run(candles)
    total = len(candles)
    report: dict[str, Any] = {"bars": total}

    # ---- swings: the detector's final alternating list vs the library's genuine pivots
    # The library stores levels as float32, so compare with a relative tolerance.
    det_swings = [(s.index, s.kind, float(s.price)) for s in analysis.swings]
    lib_swings = [(r["index"], r["kind"], float(r["price"])) for r in library_swings(library)]
    same = len(det_swings) == len(lib_swings) and all(
        d_index == l_index
        and d_kind == l_kind
        and abs(d_price - l_price) <= 1e-5 * max(1.0, abs(l_price))
        for (d_index, d_kind, d_price), (l_index, l_kind, l_price) in zip(det_swings, lib_swings)
    )
    report["swings"] = {
        "detector_final": len(det_swings),
        "library_genuine": len(lib_swings),
        "exact": bool(same),
    }

    # ---- FVG: exact geometry + mitigation agreement
    det_fvg = {(g.index, g.side): g for g in analysis.fvgs}
    lib_fvg = library_fvgs(library)
    geometry_ok = 0
    mitigation_ok = 0
    for row in lib_fvg:
        gap = det_fvg.get((row["library_index"], row["side"]))
        if gap is None:
            continue
        if abs(gap.top - row["top"]) <= 1e-6 * max(1.0, abs(row["top"])) and abs(
            gap.bottom - row["bottom"]
        ) <= 1e-6 * max(1.0, abs(row["top"])):
            geometry_ok += 1
        filled = gap.filled_index
        if (row["mitigated_index"] is None and filled is None) or (
            row["mitigated_index"] is not None and filled == row["mitigated_index"]
        ):
            mitigation_ok += 1
    report["fvg"] = {
        "detector": len(analysis.fvgs),
        "library": len(lib_fvg),
        "geometry_exact": geometry_ok,
        "mitigation_agreement": mitigation_ok,
        "mitigation_rate": round(mitigation_ok / len(lib_fvg), 4) if lib_fvg else 0.0,
    }

    # ---- structure: every library event that is not a lookahead must be emitted
    lib_structure = library_structure(library)
    swing_positions = [row["index"] for row in library_swings(library, genuine_only=False)]
    lookahead = 0
    non_lookahead_missing = 0
    for row in lib_structure:
        broken = row["broken_index"]
        if broken is None:
            continue
        later = [position for position in swing_positions if position > row["index"]]
        # The flag sits on the second swing of the four-swing window; the fourth
        # (two swings after the flag) is what has to be confirmed.
        confirm_bar = later[1] + library.swing_length if len(later) >= 2 else broken + library.swing_length
        is_lookahead = broken < confirm_bar
        lookahead += 1 if is_lookahead else 0
        hit = any(
            event.side == row["side"] and abs(event.confirmed_index - broken) <= library.swing_length
            for event in analysis.structure
        )
        if not hit and not is_lookahead:
            non_lookahead_missing += 1
    report["structure"] = {
        "detector": len(analysis.structure),
        "library": len(lib_structure),
        "library_lookahead_events": lookahead,
        "library_non_lookahead_missing": non_lookahead_missing,
        "kinds": {kind: sum(1 for e in analysis.structure if e.kind == kind) for kind in ("BOS", "CHoCH")},
    }

    # ---- order blocks: live detector blocks vs the library's un-invalidated blocks
    lib_ob = library_order_blocks(library)
    live = [b for b in analysis.order_blocks if b.status_at(total - 1) != "invalidated"]

    def _same(block: Any, row: dict[str, Any]) -> bool:
        scale = max(1.0, abs(row["top"]))
        return (
            block.side == row["side"]
            and abs(block.top - row["top"]) <= 1e-4 * scale
            and abs(block.bottom - row["bottom"]) <= 1e-4 * scale
        )

    matched = sum(1 for row in lib_ob if any(_same(b, row) for b in live))
    report["order_blocks"] = {
        "detector_all": len(analysis.order_blocks),
        "detector_live": len(live),
        "library_live": len(lib_ob),
        "library_live_matched": matched,
        "detector_only_live": len(live) - matched,
    }

    # ---- liquidity: equal-level pools (detector's range is the trailing window)
    lib_pools = [row for row in library_liquidity(library)]
    det_pools = [p for p in analysis.liquidity if p.touches > 1]
    report["liquidity"] = {
        "detector_equal_level_pools": len(det_pools),
        "library_groups": len(lib_pools),
        "detector_all_pools": len(analysis.liquidity),
        "detector_swept_pools": sum(1 for p in analysis.liquidity if p.swept_index is not None),
    }

    report["signals"] = {
        "total": len(analysis.signals),
        "by_strategy": {
            name: sum(1 for s in analysis.signals if s.strategy == name) for name in COMMUNITY_STRATEGIES
        },
    }
    return report


def library_extra_comparison(candles: pd.DataFrame, library: Any) -> dict[str, Any]:
    """What the library offers beyond Axiom's engine: retracement/OTE + daily high-low.

    Both are computed by the library on the *full* history; the detector's
    equivalents are causal (confirmed swings only / completed UTC day only), so
    the report measures distributional agreement rather than exact equality.
    """
    analysis = CommunityDetector(CommunityConfig(swing_length=3, range_percent=0.01)).run(candles)
    # The library computes retracements on the *full-history* swing list and
    # then rolls the arrays forward one bar (``np.roll(..., 1)``), so its value
    # at bar i is the raw value at bar i-1.  It also stores percentages as
    # 0-100 with 1 decimal, and zeroes the first few swings.
    lib_raw = np.asarray(library.retracements["CurrentRetracement%"].to_numpy(dtype="float64"))
    lib_ret = np.full(lib_raw.shape, np.nan)
    lib_ret[:-1] = lib_raw[1:]
    det_ret = np.asarray(analysis.retracement, dtype="float64")
    mask = np.isfinite(lib_ret) & np.isfinite(det_ret) & (lib_ret != 0.0)
    diff = np.abs(lib_ret[mask] - det_ret[mask])
    lib_ote = mask & (lib_ret >= 61.8) & (lib_ret <= 79.0)
    det_ote = mask & (det_ret >= 61.8) & (det_ret <= 79.0)
    union = int(np.sum(lib_ote | det_ote))
    report: dict[str, Any] = {
        "bars": int(len(candles)),
        "retracement": {
            "compared": int(mask.sum()),
            "median_abs_diff_pct": float(np.median(diff)) if diff.size else 0.0,
            "within_5pct_points": int(np.sum(diff <= 5.0)),
            "within_5pct_rate": round(float(np.mean(diff <= 5.0)) if diff.size else 0.0, 4),
            "within_1pct_points": int(np.sum(diff <= 1.0)),
            "within_1pct_rate": round(float(np.mean(diff <= 1.0)) if diff.size else 0.0, 4),
            "ote_library": int(lib_ote.sum()),
            "ote_detector": int(det_ote.sum()),
            "ote_overlap": int(np.sum(lib_ote & det_ote)),
            "ote_jaccard": round(float(np.sum(lib_ote & det_ote)) / union if union else 0.0, 4),
        },
    }
    if library.previous_high_low is not None:
        lib_ph = np.asarray(library.previous_high_low["PreviousHigh"].to_numpy(dtype="float64"))
        lib_pl = np.asarray(library.previous_high_low["PreviousLow"].to_numpy(dtype="float64"))
        det_ph = np.asarray(analysis.previous_high, dtype="float64")
        det_pl = np.asarray(analysis.previous_low, dtype="float64")
        # Library quirk: ``searchsorted(..., side="left") - 2`` is off by one day
        # on the first bar of each UTC day (the period start equals the candle
        # time), so those bars are reported separately; the detector uses the
        # last completed UTC day, which is what a live system knows.
        stamps = candles["ts"].to_numpy(dtype="int64")
        days = stamps // 86_400_000
        day_start = np.r_[True, days[1:] != days[:-1]]
        first_day = days[0]
        prev_day_partial = (days - 1) <= first_day
        boundary = day_start | prev_day_partial

        def _rate(a: np.ndarray, b: np.ndarray, exclude: np.ndarray) -> tuple[float, int, int]:
            both = np.isfinite(a) & np.isfinite(b)
            keep = both & ~exclude
            if not keep.any():
                return 0.0, 0, int(both.sum())
            scale = np.maximum(1.0, np.abs(a[keep]))
            same = np.abs(a[keep] - b[keep]) <= 1e-6 * scale
            return round(float(np.mean(same)), 4), int(same.sum()), int(keep.sum())

        high_rate, high_same, high_compared = _rate(lib_ph, det_ph, boundary)
        low_rate, low_same, low_compared = _rate(lib_pl, det_pl, boundary)
        report["previous_high_low"] = {
            "library_rows": int(np.isfinite(lib_ph).sum()),
            "detector_rows": int(np.isfinite(det_ph).sum()),
            "high_same_rate": high_rate,
            "low_same_rate": low_rate,
            "compared_high": high_compared,
            "compared_low": low_compared,
            "excluded_boundary_bars": int(boundary.sum()),
            "library_boundary_rows": int((boundary & np.isfinite(lib_ph)).sum()),
        }
    return report


def engine_comparison(candles: pd.DataFrame, request: BacktestRequest) -> dict[str, Any]:
    """Axiom's SMCEngine vs the library on the same candles."""
    analysis = SMCEngine(request.to_strategy_config()).run(candles, request.symbol, request.timeframe)
    library = run_library(candles, swing_length=request.swing_length, range_percent=0.01,
                          include_retracements=False, include_previous_high_low=False)
    return compare_with_library(candles, analysis, swing_length=request.swing_length,
                                range_percent=0.01, library=library)


# --------------------------------------------------------------------------- backtest helpers
def make_request(symbol: str, timeframe: str, bars: int, enabled: list[str], **overrides: Any) -> BacktestRequest:
    base = dict(
        symbol=symbol,
        timeframe=timeframe,
        limit=bars,
        starting_equity=10_000.0,
        fee_bps=FEE_BPS,
        slippage_bps=SLIPPAGE_BPS,
        funding_rate_bps=FUNDING_BPS,
        funding_interval_bars=FUNDING_INTERVAL_BARS,
        risk_per_trade_pct=1.0,
        max_leverage=100.0,
        margin_mode="cross",
        max_open_positions=1,
        max_drawdown_pct=15.0,
        daily_loss_limit_pct=3.0,
        min_confidence=0.0,
        min_rr=1.0,
        target_rr=2.5,
        swing_length=3,
        stop_buffer_atr=0.18,
        break_even_after_r=1.0,
        trailing_stop_atr=3.0,
        signal_cooldown_bars=6,
        max_hold_bars=96,
        enabled_strategies=list(enabled),
        allow_long=True,
        allow_short=True,
        benchmark=True,
    )
    base.update(overrides)
    return BacktestRequest(**base)


def _bars_per_year(timeframe: str) -> float:
    step = int(timeframe_to_ms(timeframe))
    return 365.0 * 86_400_000.0 / step if step > 0 else 35_040.0


def _window_metrics(result: Any, start_ts: int, timeframe: str) -> dict[str, Any]:
    """Metrics restricted to trades entered at/after ``start_ts`` (OOS window)."""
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


def _per_strategy(trades: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    for trade in trades:
        name = str(trade.get("strategy", "?"))
        bucket = out.setdefault(name, {"trades": 0, "sum_r": 0.0, "wins": 0})
        bucket["trades"] += 1
        bucket["sum_r"] += float(trade.get("r_multiple", 0.0) or 0.0)
        bucket["wins"] += 1 if float(trade.get("pnl", 0.0) or 0.0) > 0 else 0
    for bucket in out.values():
        bucket["avg_r"] = bucket["sum_r"] / bucket["trades"] if bucket["trades"] else 0.0
    return out


# --------------------------------------------------------------------------- one cell
def run_cell(job: dict[str, Any]) -> dict[str, Any]:
    """Backtest + gate for one (series, config).  Top-level so it can be pickled."""
    symbol, timeframe, bars = job["symbol"], job["timeframe"], int(job["bars"])
    kind, config_name = job["kind"], job["config"]
    trials, seed, alpha = int(job["trials"]), int(job["seed"]), float(job["alpha"])
    started = time.time()
    candles = fetch_series(symbol, timeframe, bars)
    total = len(candles)
    settings = default_settings()

    if kind == "candidate":
        spec = CANDIDATE_CONFIGS[config_name]
        enabled = list(spec["enabled"])
        overrides = {key: spec[key] for key in ("min_confidence", "min_rr") if key in spec}
        request = make_request(symbol, timeframe, total, enabled, **overrides)
        engine = CommunityBacktestEngine(settings)
        result = engine.run(candles, request, data_source="gate")
        observed = bt_validation.observed_metrics(result.metrics)
        null_report = community_significance_report(
            candles, request, observed, trials=trials, seed=seed, alpha=alpha, settings=settings
        )
    else:
        spec = REFERENCE_CONFIGS[config_name]
        request = make_request(symbol, timeframe, total, spec["enabled_strategies"],
                               min_confidence=spec["min_confidence"], min_rr=spec["min_rr"])
        engine = BacktestEngine(settings)
        result = engine.run(candles, request, data_source="gate")
        observed = bt_validation.observed_metrics(result.metrics)
        null_report = bt_validation.significance_report(
            candles, request, observed, trials=trials, seed=seed, alpha=alpha, settings=settings
        )
        null_report["signals"] = int(result.signals_generated)

    significance = null_report["result"]
    trades_full = int(result.metrics.get("trades", 0))
    full_passed = bool(
        significance.get("passed") and trades_full >= MIN_TRADES and result.signals_generated >= MIN_TRADES
    )

    # ---- OOS: last 30%, cold start with a 200-bar warm-up, only entries after the split count
    split = max(60, min(total - 60, int(total * OOS_TRAIN_RATIO)))
    warmup = min(OOS_WARMUP, max(30, split // 3))
    test_frame = candles.iloc[max(0, split - warmup):total].reset_index(drop=True)
    test_start_ts = int(candles["ts"].iloc[split])
    oos_result = engine.run(test_frame, request, data_source="gate")
    oos_metrics = _window_metrics(oos_result, test_start_ts, timeframe)
    oos_observed = bt_validation.observed_metrics(oos_metrics)
    if kind == "candidate":
        oos_null = community_significance_report(
            test_frame, request, oos_observed, trials=trials, seed=seed, alpha=alpha, settings=settings
        )
    else:
        oos_null = bt_validation.significance_report(
            test_frame, request, oos_observed, trials=trials, seed=seed, alpha=alpha, settings=settings
        )
    oos_significance = oos_null["result"]
    oos_trades = int(oos_metrics.get("trades", 0))
    oos_quality = bool(
        oos_trades >= OOS_MIN_TRADES
        and float(oos_metrics.get("sharpe", 0.0)) >= OOS_MIN_SHARPE
        and float(oos_metrics.get("total_return_pct", 0.0)) >= OOS_MIN_RETURN_PCT
    )
    oos_passed = bool(oos_significance.get("passed") and oos_quality)
    passed = bool(full_passed and oos_passed)

    return {
        "kind": kind,
        "config": config_name,
        "symbol": symbol,
        "timeframe": timeframe,
        "series": series_key(symbol, timeframe),
        "bars": total,
        "start_ts": int(candles["ts"].iloc[0]),
        "end_ts": int(candles["ts"].iloc[-1]),
        "signals": int(result.signals_generated),
        "trades": trades_full,
        "win_rate_pct": float(result.metrics.get("win_rate_pct", 0.0)),
        "total_return_pct": float(result.metrics.get("total_return_pct", 0.0)),
        "sharpe": float(result.metrics.get("sharpe", 0.0)),
        "max_drawdown_pct": float(result.metrics.get("max_drawdown_pct", 0.0)),
        "avg_r": float(result.metrics.get("avg_r", 0.0)),
        "profit_factor": float(result.metrics.get("profit_factor", 0.0)),
        "null_mean": float(significance.get("null_mean", 0.0)),
        "null_std": float(significance.get("null_std", 0.0)),
        "z_score": float(significance.get("z_score", 0.0)),
        "p_value": float(significance.get("p_value", 1.0)),
        "percentile": float(significance.get("percentile", 0.0)),
        "null_passed": bool(significance.get("passed")),
        "full_passed": full_passed,
        "oos_trades": oos_trades,
        "oos_avg_r": float(oos_metrics.get("avg_r", 0.0)),
        "oos_return_pct": float(oos_metrics.get("total_return_pct", 0.0)),
        "oos_sharpe": float(oos_metrics.get("sharpe", 0.0)),
        "oos_p_value": float(oos_significance.get("p_value", 1.0)),
        "oos_percentile": float(oos_significance.get("percentile", 0.0)),
        "oos_null_passed": bool(oos_significance.get("passed")),
        "oos_quality_passed": oos_quality,
        "oos_passed": oos_passed,
        "passed": passed,
        "widths_mean_atr": float(null_report.get("widths_mean_atr", 0.0)),
        "long_share": float(null_report.get("long_share", 0.5)),
        "per_strategy_trades": _per_strategy(result.trades),
        "enabled": list(request.enabled_strategies),
        "min_confidence": float(request.min_confidence),
        "max_leverage": float(request.max_leverage),
        "warnings": list(result.warnings)[:5],
        "trials": trials,
        "elapsed_s": round(time.time() - started, 1),
    }


# --------------------------------------------------------------------------- tables
def _mark(flag: bool) -> str:
    return "✓" if flag else "✗"


def format_table(rows: list[dict[str, Any]]) -> str:
    header = (
        f"{'config':<14}{'series':<10}{'sig':>5}{'trd':>5}{'win%':>7}{'ret%':>9}{'shrp':>8}"
        f"{'avgR':>8}{'p':>7}{'pct':>6}  {'全':<2}{'oos':>5}{'oosTrd':>7}{'oosRet%':>9}{'oosP':>7}"
    )
    lines = [header]
    for row in rows:
        lines.append(
            f"{row['config']:<14}{row['series']:<10}{row['signals']:>5}{row['trades']:>5}"
            f"{row['win_rate_pct']:>7.1f}{row['total_return_pct']:>9.2f}{row['sharpe']:>8.2f}"
            f"{row['avg_r']:>8.3f}{row['p_value']:>7.3f}{row['percentile']:>6.1f}  "
            f"{_mark(row['full_passed']):<2}{_mark(row['oos_passed']):>5}{row['oos_trades']:>7}"
            f"{row['oos_return_pct']:>9.2f}{row['oos_p_value']:>7.3f}"
        )
    return "\n".join(lines)


def _render_markdown(payload: dict[str, Any]) -> str:
    out: list[str] = []
    out.append("# 社区 SMC 实现对照与候选信号验证（真实 Gate 数据）\n")
    out.append(
        "由 `scripts/compare_community_smc.py` 生成。数据：Gate 公共 REST（`api.gateio.ws`，经项目 "
        "`GateFuturesProvider` 拉取并缓存于 `var/community_smc/`）。"
        f"成本口径：fee {FEE_BPS} bps、slippage {SLIPPAGE_BPS} bps、funding {FUNDING_BPS} bps/{FUNDING_INTERVAL_BARS} bars；"
        "保证金 cross、`max_leverage=100`、单笔风险 1%、`max_open_positions=1`、日亏熔断 3%、回撤熔断 15%。"
        f"闸门口径：随机入场对照 trials={payload['meta']['trials']}、seed={payload['meta']['seed']}、α={ALPHA}；"
        f"全样本需 `compare_to_null(avg_r)` 通过且成交 ≥ {MIN_TRADES}；OOS 为末 30%（{OOS_WARMUP} 根预热，"
        "只统计切分点之后的成交），需 p<0.05 且百分位 ≥95、成交 ≥8、sharpe ≥0、收益 ≥ −2%。\n"
    )
    out.append(f"生成时间：{payload['meta']['generated_at']}\n")

    out.append("## 1. Axiom `SMCEngine` vs `smartmoneyconcepts` 库（对象级一致性）\n")
    out.append(
        "| 序列 | 根数 | swing P/R | 结构 P/R | 结构同根/同类 | 库前视事件 | FVG P/R | FVG 缓解一致 | OB P/R (IoU) | 流动性 P/R |\n"
        "|---|---|---|---|---|---|---|---|---|---|\n"
    )
    for row in payload["engine"]:
        sw, st, fg, ob, li = row["swings"], row["structure"], row["fvg"], row["order_blocks"], row["liquidity"]
        out.append(
            f"| {row['series']} | {row['bars']} | {sw['precision']}/{sw['recall']} | "
            f"{st['precision']}/{st['recall']} | {st['same_bar']}/{st['kind_agree']} | {st['library_lookahead_events']} | "
            f"{fg['precision']}/{fg['recall']} | {fg['mitigation_agreement']} | "
            f"{ob['precision']}/{ob['recall']} ({ob['mean_iou']:.2f}) | {li['precision']}/{li['recall']} |\n"
        )
    out.append(
        "\n说明：库为全历史向量化实现（含 `shift(-1)` 与未确认 swing），「库前视事件」指 4-swing 形态的确认根 "
        "晚于其 `broken_index` 的结构事件，即该事件在实时中不可能知道；OB/流动性差异主要来自 Axiom 的因果口径"
        "（ATR 容忍度、回看窗口、收盘确认）。\n"
    )

    out.append("## 2. 因果移植检测器 `CommunityDetector` vs 库\n")
    out.append(
        "| 序列 | swing 精确一致 | FVG 几何/缓解 | 结构: 检测器/库/前视/漏报 | OB live: 检测器/库/匹配 | 等价位流动性池 | 候选信号 |\n"
        "|---|---|---|---|---|---|---|\n"
    )
    for row in payload["parity"]:
        sw, fg, st, ob, li = row["swings"], row["fvg"], row["structure"], row["order_blocks"], row["liquidity"]
        sig = row["signals"]["by_strategy"]
        out.append(
            f"| {row['series']} | {sw['detector_final']}/{sw['library_genuine']} {_mark(sw['exact'])} | "
            f"{fg['geometry_exact']}/{fg['library']}, {fg['mitigation_agreement']}/{fg['library']} ({fg['mitigation_rate']:.3f}) | "
            f"{st['detector']}/{st['library']}/{st['library_lookahead_events']}/{st['library_non_lookahead_missing']} | "
            f"{ob['detector_live']}/{ob['library_live']}/{ob['library_live_matched']} | "
            f"{li['detector_equal_level_pools']} (库 {li['library_groups']}) | "
            f"ifvg {sig['cm_ifvg']} / smc {sig['cm_smc']} / pb {sig['cm_pb']} |\n"
        )
    out.append(
        "\n说明：检测器逐根因果运行；库最终输出会删除被后续 flag 覆盖的旧事件、并丢弃被替换的瞬时枢轴，"
        "所以检测器的结构事件是「库非前视事件」的超集（漏报列为 0 即满足）。流动性库用全历史区间计算 pip_range，"
        "检测器改用滚动窗口（`range_lookback`）以保持因果，池数量不同属预期。\n"
    )
    if payload.get("extras"):
        out.append("\n## 2b. 库的扩展能力：回撤/OTE 与昨高昨低（检测器因果口径对照）\n")
        out.append(
            "| 序列 | 回撤比较根数 | 中位绝对差(百分点) | ≤5 百分点占比 | ≤1 百分点占比 | OTE 库/检测器/重合 | 昨高一致率 | 昨低一致率 |\n"
            "|---|---|---|---|---|---|---|---|\n"
        )
        for row in payload["extras"]:
            ret = row["retracement"]
            phl = row.get("previous_high_low", {})
            out.append(
                f"| {row['series']} | {ret['compared']} | {ret['median_abs_diff_pct']:.2f} | "
                f"{ret['within_5pct_rate']:.3f} | {ret['within_1pct_rate']:.3f} | "
                f"{ret['ote_library']}/{ret['ote_detector']}/{ret['ote_overlap']} | "
                f"{phl.get('high_same_rate', 0.0):.3f} | {phl.get('low_same_rate', 0.0):.3f} |\n"
            )
        out.append(
            "\n说明：库的 `retracements` 用全历史 swing 列表计算（含尚未确认的枢轴），且对数组 `np.roll(…, 1)` 后移一根，"
            "本表已按后移对齐比较；检测器只用已确认 swing（因果）。两者在区间一致的根上数值几乎相同（≤1 百分点约占一半），"
            "差异集中在枢轴刚形成或被替换的那一段，因此 OTE 带（61.8%–79%，库以 0–100 记，检测器同）只有部分重合"
            "（Jaccard = 重合 / 并集，见 JSON 的 `ote_jaccard`）。昨高昨低：库按自然日切分，但 `searchsorted(…, side='left') - 2` "
            "在每天第一根 K 线（时段起点等于 K 线时间）上少算一天，属库的边界 bug；本表剔除了这些边界根，"
            "其余根上检测器（只用已收盘 UTC 日）与库 100% 一致，剔除根数见 JSON 的 `excluded_boundary_bars`。\n"
        )

    out.append("## 3. 回测与显著性闸门（真实 Gate 数据）\n")
    out.append(
        "| 配置 | 序列 | 信号 | 成交 | 胜率% | 收益% | Sharpe | avg R | 零假设均值 | p | 百分位 | 全样本 | OOS 成交 | OOS 收益% | OOS p | OOS | 结论 |\n"
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|\n"
    )
    for row in payload["backtests"]:
        out.append(
            f"| {row['config']} | {row['series']} | {row['signals']} | {row['trades']} | {row['win_rate_pct']:.1f} | "
            f"{row['total_return_pct']:.2f} | {row['sharpe']:.2f} | {row['avg_r']:.3f} | {row['null_mean']:.3f} | "
            f"{row['p_value']:.3f} | {row['percentile']:.1f} | {_mark(row['full_passed'])} | {row['oos_trades']} | "
            f"{row['oos_return_pct']:.2f} | {row['oos_p_value']:.3f} | {_mark(row['oos_passed'])} | "
            f"{_mark(row['passed'])} |\n"
        )
    out.append(
        "\n说明：候选 `cm_*` 信号携带合成置信度（45–80），回测设 `min_confidence=0`、`min_rr=1.0`，"
        "由闸门而非置信度过滤决定是否采纳；`cm_*_def` 为同一批信号再叠加项目默认过滤（`min_confidence=68`、`min_rr=1.8`）"
        "的对照，用于检验「信号本身是否有效」与「默认阈值下能否成交」；`builtin_*` 为内置引擎同数据同成本对照"
        "（`min_confidence=68`）。随机对照的止损宽度与多空比例取自各自信号。\n"
    )

    out.append("## 4. 分策略成交\n")
    for row in payload["backtests"]:
        parts = [
            f"{name}: {bucket['trades']} 笔, avgR {bucket['avg_r']:.3f}, 胜 {bucket['wins']}"
            for name, bucket in row["per_strategy_trades"].items()
        ]
        out.append(f"- {row['config']} / {row['series']} — " + ("；".join(parts) if parts else "无成交") + "\n")
    out.append("\n")
    return "".join(out)


def _json_default(value: Any) -> Any:
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.floating):
        return float(value)
    if isinstance(value, np.ndarray):
        return value.tolist()
    return str(value)


def _force_utf8_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


# --------------------------------------------------------------------------- main
def main() -> int:
    _force_utf8_stdout()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["fetch", "run", "table"])
    parser.add_argument("--bars", type=int, default=BARS)
    parser.add_argument("--trials", type=int, default=TRIALS)
    parser.add_argument("--workers", type=int, default=max(1, min(8, os.cpu_count() or 1)))
    parser.add_argument("--only", default="", help="comma separated config names")
    parser.add_argument("--refresh", action="store_true", help="re-fetch candles even if cached")
    args = parser.parse_args()

    if args.command == "fetch":
        for symbol, timeframe in SERIES:
            frame = fetch_series(symbol, timeframe, args.bars, refresh=args.refresh)
            print(f"{series_key(symbol, timeframe)}: {len(frame)} bars, {frame['ts'].iloc[0]} -> {frame['ts'].iloc[-1]}")
        return 0

    if args.command == "table":
        if not RESULT_JSON.exists():
            print("no results yet; run `python scripts/compare_community_smc.py run` first")
            return 1
        payload = json.loads(RESULT_JSON.read_text(encoding="utf-8"))
        print(format_table(payload["backtests"]))
        return 0

    # ---- run
    started = time.time()
    payload: dict[str, Any] = {
        "meta": {
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "bars": args.bars,
            "trials": args.trials,
            "seed": SEED,
            "alpha": ALPHA,
            "data": "Gate USDT perpetual public REST via axiom_perp.data.provider.GateFuturesProvider",
        },
        "engine": [],
        "parity": [],
        "extras": [],
        "backtests": [],
    }
    detector = CommunityDetector(CommunityConfig(swing_length=3, range_percent=0.01))
    for symbol, timeframe in SERIES:
        candles = fetch_series(symbol, timeframe, args.bars, refresh=args.refresh)
        key = series_key(symbol, timeframe)
        request = make_request(symbol, timeframe, len(candles), ["pb", "ifvg", "smc", "ote"])
        engine_report = engine_comparison(candles, request)
        engine_report["series"] = key
        engine_report["symbol"] = symbol
        engine_report["timeframe"] = timeframe
        payload["engine"].append(engine_report)
        library = run_library(candles, swing_length=3, range_percent=0.01,
                              include_retracements=True, include_previous_high_low=True)
        parity = detector_parity(candles, detector, library)
        parity["series"] = key
        payload["parity"].append(parity)
        extras = library_extra_comparison(candles, library)
        extras["series"] = key
        payload["extras"].append(extras)
        print(f"[parity] {key}: swings exact={parity['swings']['exact']} "
              f"fvg={parity['fvg']['mitigation_agreement']}/{parity['fvg']['library']} "
              f"structure missing_non_lookahead={parity['structure']['library_non_lookahead_missing']} "
              f"ob_live={parity['order_blocks']['detector_live']}/{parity['order_blocks']['library_live']} "
              f"retr_within5={extras['retracement']['within_5pct_rate']} "
              f"pdhl_high={extras.get('previous_high_low', {}).get('high_same_rate')}", flush=True)

    jobs: list[dict[str, Any]] = []
    only = {name.strip() for name in args.only.split(",") if name.strip()}
    for config_name in CANDIDATE_CONFIGS:
        if only and config_name not in only:
            continue
        for symbol, timeframe in SERIES:
            jobs.append({"kind": "candidate", "config": config_name, "symbol": symbol, "timeframe": timeframe,
                         "bars": args.bars, "trials": args.trials, "seed": SEED, "alpha": ALPHA})
    for config_name in REFERENCE_CONFIGS:
        if only and config_name not in only:
            continue
        for symbol, timeframe in SERIES:
            jobs.append({"kind": "reference", "config": config_name, "symbol": symbol, "timeframe": timeframe,
                         "bars": args.bars, "trials": args.trials, "seed": SEED, "alpha": ALPHA})

    rows: list[dict[str, Any]] = []
    if args.workers <= 1:
        for job in jobs:
            row = run_cell(job)
            rows.append(row)
            print(f"[cell] {row['config']} {row['series']}: trades={row['trades']} avg_r={row['avg_r']:.3f} "
                  f"p={row['p_value']:.3f} passed={row['passed']} ({row['elapsed_s']}s)", flush=True)
    else:
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            futures = {pool.submit(run_cell, job): job for job in jobs}
            for future in as_completed(futures):
                row = future.result()
                rows.append(row)
                print(f"[cell] {row['config']} {row['series']}: trades={row['trades']} avg_r={row['avg_r']:.3f} "
                      f"p={row['p_value']:.3f} passed={row['passed']} ({row['elapsed_s']}s)", flush=True)
    order = {name: i for i, name in enumerate([*CANDIDATE_CONFIGS, *REFERENCE_CONFIGS])}
    rows.sort(key=lambda row: (order.get(row["config"], 99), SERIES.index((row["symbol"], row["timeframe"]))))
    payload["backtests"] = rows
    payload["meta"]["elapsed_s"] = round(time.time() - started, 1)

    RESULT_JSON.parent.mkdir(parents=True, exist_ok=True)
    RESULT_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default), encoding="utf-8")
    RESULT_MD.write_text(_render_markdown(payload), encoding="utf-8")
    print(format_table(rows))
    print(f"\nwritten: {RESULT_JSON}\nwritten: {RESULT_MD}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
