"""Signal-level parity: Axiom SMCEngine vs the community-fused SMC PRO engine.

This script is the real-data companion of
``src/axiom_perp/analysis/community_pine_parity.py`` (the Python twin of
``integrations/tradingview/axiom_smc_pro.pine``).  It is read-only with
respect to every shared project file.

What it does:

1. Fetches closed candles for BTC / ETH on 15m / 1h.
   - ``--source gate``      : Gate.io USDT perpetual public REST through the
                              project's ``GateFuturesProvider`` (no key).
   - ``--source okx``       : OKX perpetual public REST through ``OkxClient``
                              (``BTC-USDT-SWAP``; public candles, no key).
   - ``--source synthetic`` : seeded synthetic candles (fully offline).
   Candles are cached under ``var/community_pine_parity/`` and the cache is
   reused when the network is unavailable.
2. Runs ``SMCEngine`` and ``CommunitySMCEngine`` on identical candles for a few
   parameter variants and reports, per series and variant:
   - signal counts by strategy / side,
   - same-bar same-side overlap and the Jaccard index of the (bar, side) sets,
   - a simple outcome check (+1 target hit / -1 stop hit / 0 timeout) with the
     project convention (fill at the next bar, stop wins ties).
3. Writes ``docs/tradingview-community-parity.json`` and a markdown table
   ``docs/tradingview-community-parity.md`` (both generated files; the
   hand-written analysis lives in ``docs/tradingview-community-report.md``).

Usage (project ``.venv`` python)::

    python scripts/community_signal_parity.py fetch
    python scripts/community_signal_parity.py fetch --source okx
    python scripts/community_signal_parity.py run
    python scripts/community_signal_parity.py run --source synthetic --bars 720
    python scripts/community_signal_parity.py table
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from axiom_perp.analysis.community_pine_parity import (  # noqa: E402
    _summarise,
    compare_with_engine,
)
from axiom_perp.analysis.engine import SMCEngine  # noqa: E402
from axiom_perp.config import StrategyConfig  # noqa: E402
from axiom_perp.data.models import normalize_candles  # noqa: E402

# --------------------------------------------------------------------------- config
SERIES: tuple[tuple[str, str], ...] = (
    ("BTC/USDT:USDT", "15m"),
    ("BTC/USDT:USDT", "1h"),
    ("ETH/USDT:USDT", "15m"),
    ("ETH/USDT:USDT", "1h"),
)
BARS = 1500
MAX_HOLD_BARS = 96
SYNTHETIC_SEED = 1234

#: Parameter variants of the community engine (keys = CommunityConfig fields).
VARIANTS: dict[str, dict[str, Any]] = {
    # PRO script defaults: body OB, wick mitigation, breaker flip, loose FVG.
    "pro_default": {},
    # Aligned to SMCEngine where the two designs allow it (full-candle OB,
    # no breaker, no strict filters) — isolates the *structural* differences
    # (pivot handling, sweep/IFVG/OTE confluence, cooldown) from the switches.
    "engine_parity": {
        "ob_use_body": False,
        "ob_mit_mode": "wick",
        "use_breaker": False,
        "fvg_strict": False,
        "sweep_require_open": False,
        "sweep_penetration_atr": 0.0,
        "ifvg_body_ratio": 0.0,
        "pb_credit_trend": False,
    },
    # Stricter community mix: CE mitigation, VOB strict FVG, full sweep,
    # displacement body-ratio filter on IFVG.
    "community_strict": {
        "ob_use_body": True,
        "ob_mit_mode": "ce",
        "use_breaker": True,
        "fvg_strict": True,
        "sweep_require_open": True,
        "sweep_penetration_atr": 0.1,
        "ifvg_body_ratio": 0.5,
        "pb_credit_trend": False,
    },
}

DATA_DIR = PROJECT_ROOT / "var" / "community_pine_parity"
RESULT_JSON = PROJECT_ROOT / "docs" / "tradingview-community-parity.json"
RESULT_MD = PROJECT_ROOT / "docs" / "tradingview-community-parity.md"


# --------------------------------------------------------------------------- data
def series_key(symbol: str, timeframe: str) -> str:
    return f"{symbol.split('/')[0].lower()}_{timeframe}"


def csv_path(symbol: str, timeframe: str, source: str) -> Path:
    return DATA_DIR / f"{series_key(symbol, timeframe)}_{source}.csv"


def _fetch_gate(symbol: str, timeframe: str, bars: int) -> pd.DataFrame:
    from axiom_perp.data.provider import GateFuturesProvider

    provider = GateFuturesProvider(timeout=20.0)
    frame = provider.fetch_candles(symbol, timeframe, bars + 2)
    return normalize_candles(frame).tail(bars).reset_index(drop=True)


#: OKX bar strings differ from the backend timeframe strings for hours/days.
OKX_BARS = {"1m": "1m", "3m": "3m", "5m": "5m", "15m": "15m", "30m": "30m", "1h": "1H", "2h": "2H", "4h": "4H", "1d": "1D", "1w": "1W"}


def _fetch_okx(symbol: str, timeframe: str, bars: int) -> pd.DataFrame:
    """OKX public candles via the project client, paging backwards."""
    from axiom_perp.data.okx import OkxClient, perp_inst_id

    bar = OKX_BARS.get(timeframe)
    if bar is None:
        raise ValueError(f"unsupported timeframe for okx: {timeframe}")
    client = OkxClient(enabled=True, timeout=20.0)
    try:
        inst_id = perp_inst_id(symbol)
        rows: list[dict[str, Any]] = []
        after: str | None = None
        while len(rows) < bars:
            page_limit = 300 if after is None else 100
            batch = client.candles(
                inst_id,
                bar=bar,
                limit=page_limit,
                after=after,
                history=after is not None,
            )
            if not batch:
                break
            rows = batch + rows
            oldest = min(int(row["ts"]) for row in batch)
            if after is not None and oldest >= int(after):
                break
            after = str(oldest)
        if not rows:
            raise RuntimeError("okx returned an empty candle payload")
        frame = pd.DataFrame(
            {
                "ts": [int(r["ts"]) for r in rows],
                "open": [float(r["o"]) for r in rows],
                "high": [float(r["h"]) for r in rows],
                "low": [float(r["l"]) for r in rows],
                "close": [float(r["c"]) for r in rows],
                "volume": [float(r["vol"] or 0.0) for r in rows],
                "confirm": [int(r.get("confirm", 0)) for r in rows],
            }
        )
        frame = frame[frame["confirm"] == 1].drop(columns=["confirm"])
        frame = normalize_candles(frame)
        return frame.tail(bars).reset_index(drop=True)
    finally:
        client.close()


def _fetch_synthetic(symbol: str, timeframe: str, bars: int) -> pd.DataFrame:
    from axiom_perp.data.synthetic import generate_synthetic_candles

    return generate_synthetic_candles(
        symbol=symbol, timeframe=timeframe, limit=max(120, bars), seed=SYNTHETIC_SEED
    )


def fetch_series(
    symbol: str,
    timeframe: str,
    bars: int = BARS,
    source: str = "gate",
    refresh: bool = False,
) -> pd.DataFrame:
    """Fetch (or reuse the cached copy of) one candle series."""
    if source == "synthetic":
        return _fetch_synthetic(symbol, timeframe, bars)
    path = csv_path(symbol, timeframe, source)
    if path.exists() and not refresh:
        cached = pd.read_csv(path)
        if len(cached) >= min(bars, 500):
            return normalize_candles(cached).tail(bars).reset_index(drop=True)
    fetcher = _fetch_gate if source == "gate" else _fetch_okx
    try:
        frame = fetcher(symbol, timeframe, bars)
        if len(frame) < 50:
            raise RuntimeError(f"only {len(frame)} bars returned")
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        frame.to_csv(path, index=False)
        return frame
    except Exception as exc:  # network down -> cached copy, if any
        if path.exists():
            print(f"[warn] {source} fetch failed for {symbol} {timeframe}: {exc}; using cache")
            return normalize_candles(pd.read_csv(path)).tail(bars).reset_index(drop=True)
        raise RuntimeError(f"cannot fetch {symbol} {timeframe} from {source}: {exc}") from exc


# --------------------------------------------------------------------------- run
def _variant_report(
    candles: pd.DataFrame,
    symbol: str,
    timeframe: str,
    variant: str,
    overrides: dict[str, Any],
) -> dict[str, Any]:
    report = compare_with_engine(
        candles,
        symbol=symbol,
        timeframe=timeframe,
        strategy=StrategyConfig(),
        community_overrides=dict(overrides),
        max_hold_bars=MAX_HOLD_BARS,
        include_signals=True,
    )
    report["variant"] = variant
    report["series"] = series_key(symbol, timeframe)
    return report


def _engine_report(candles: pd.DataFrame, symbol: str, timeframe: str) -> dict[str, Any]:
    analysis = SMCEngine(StrategyConfig()).run(candles, symbol, timeframe)
    sigs = analysis.signals
    summary = _summarise(sigs, candles, MAX_HOLD_BARS)  # same outcome convention
    summary["series"] = series_key(symbol, timeframe)
    summary["stats"] = {
        "structure_events": len(analysis.structure),
        "fvgs": len(analysis.fvgs),
        "order_blocks": len(analysis.order_blocks),
        "liquidity": len(analysis.liquidity),
        "sweeps": len(analysis.sweeps),
        "swings": len(analysis.swings),
    }
    return summary


def _row(report: dict[str, Any]) -> dict[str, Any]:
    eng = report["engine"]
    com = report["community"]
    ov = report["overlap"]
    cst = report["community_stats"]
    return {
        "variant": report["variant"],
        "series": report["series"],
        "bars": report["bars"],
        "engine_signals": eng["count"],
        "community_signals": com["count"],
        "same_bar_side": ov["same_bar_same_side"],
        "same_bar_strategy_side": ov["same_bar_same_strategy_side"],
        "jaccard": ov["jaccard_bar_side"],
        "engine_win_rate": eng["win_rate"],
        "community_win_rate": com["win_rate"],
        "community_by_strategy": com["by_strategy"],
        "engine_by_strategy": eng["by_strategy"],
        "bos": cst.get("bos", 0),
        "choch": cst.get("choch", 0),
        "sweeps": cst.get("sweeps", 0),
        "gaps": cst.get("gaps", 0),
        "ifvg": cst.get("ifvg", 0),
        "blocks": cst.get("blocks", 0),
        "breakers": cst.get("breakers", 0),
    }


def format_table(rows: list[dict[str, Any]]) -> str:
    header = (
        f"{'variant':<18}{'series':<10}{'bars':>5}{'eng':>5}{'com':>5}"
        f"{'sameBar':>8}{'sameStrat':>10}{'jac':>7}{'engWR':>7}{'comWR':>7}"
        f"  com[smc/ifvg/ote/pb]"
    )
    lines = [header]
    for row in rows:
        by = row["community_by_strategy"]
        mix = "/".join(str(by.get(name, 0)) for name in ("smc", "ifvg", "ote", "pb"))
        lines.append(
            f"{row['variant']:<18}{row['series']:<10}{row['bars']:>5}{row['engine_signals']:>5}"
            f"{row['community_signals']:>5}{row['same_bar_side']:>8}{row['same_bar_strategy_side']:>10}"
            f"{row['jaccard']:>7.3f}{row['engine_win_rate']:>7.3f}{row['community_win_rate']:>7.3f}"
            f"  {mix}"
        )
    return "\n".join(lines)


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


def _render_markdown(payload: dict[str, Any]) -> str:
    meta = payload["meta"]
    rows = payload["rows"]
    out: list[str] = []
    out.append("# AXIOM SMC PRO 信号对齐对比（自动生成）")
    out.append("")
    out.append(
        f"生成时间 {meta['generated_at']} · 数据源 {meta['source']} · 每序列 {meta['bars']} 根 K 线 · "
        f"持仓上限 {meta['max_hold_bars']} 根 · 由 `scripts/community_signal_parity.py` 生成。"
    )
    out.append("")
    out.append(
        "口径：`SMCEngine`（engine.py 默认参数）对 `CommunitySMCEngine`（axiom_smc_pro.pine 的 Python 孪生体）。"
        "同 K 同向 = 两者在同一根 K 线上给出同一方向；同 K 同策略同向 = 连策略标签也一致；"
        "Jac = (bar, side) 集合的 Jaccard。胜负按「下一根开盘成交、先止损后目标、超时记 0」粗略统计，仅作信号质量参考，"
        "不是带成本的正式回测。"
    )
    out.append("")
    out.append("| variant | series | bars | engine | community | 同K同向 | 同K同策略同向 | Jaccard | engine 胜率 | community 胜率 | community 分策略 smc/ifvg/ote/pb |")
    out.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for row in rows:
        by = row["community_by_strategy"]
        mix = "/".join(str(by.get(name, 0)) for name in ("smc", "ifvg", "ote", "pb"))
        out.append(
            f"| {row['variant']} | {row['series']} | {row['bars']} | {row['engine_signals']} | "
            f"{row['community_signals']} | {row['same_bar_side']} | {row['same_bar_strategy_side']} | "
            f"{row['jaccard']:.3f} | {row['engine_win_rate']:.3f} | {row['community_win_rate']:.3f} | {mix} |"
        )
    out.append("")
    out.append("## 事件统计（community 引擎）")
    out.append("")
    out.append("| variant | series | BOS | CHoCH | 扫损 | FVG | IFVG | OB | Breaker |")
    out.append("|---|---|---:|---:|---:|---:|---:|---:|---:|")
    for row in rows:
        out.append(
            f"| {row['variant']} | {row['series']} | {row['bos']} | {row['choch']} | {row['sweeps']} | "
            f"{row['gaps']} | {row['ifvg']} | {row['blocks']} | {row['breakers']} |"
        )
    out.append("")
    return "\n".join(out)


# --------------------------------------------------------------------------- main
def main() -> int:
    _force_utf8_stdout()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["fetch", "run", "table"])
    parser.add_argument("--source", choices=["gate", "okx", "synthetic"], default="gate")
    parser.add_argument("--bars", type=int, default=BARS)
    parser.add_argument("--only", default="", help="comma separated series keys, e.g. btc_15m,eth_1h")
    parser.add_argument("--variants", default="", help="comma separated variant names (default: all)")
    parser.add_argument("--refresh", action="store_true", help="re-fetch candles even if cached")
    args = parser.parse_args()

    only = {name.strip() for name in args.only.split(",") if name.strip()}
    selected_series = [pair for pair in SERIES if not only or series_key(*pair) in only]
    variant_names = [name.strip() for name in args.variants.split(",") if name.strip()] or list(VARIANTS)
    for name in variant_names:
        if name not in VARIANTS:
            print(f"unknown variant: {name} (choose from {', '.join(VARIANTS)})")
            return 2

    if args.command == "fetch":
        for symbol, timeframe in selected_series:
            frame = fetch_series(symbol, timeframe, args.bars, source=args.source, refresh=args.refresh)
            print(
                f"{series_key(symbol, timeframe)}: {len(frame)} bars, "
                f"{int(frame['ts'].iloc[0])} -> {int(frame['ts'].iloc[-1])}"
            )
        return 0

    if args.command == "table":
        if not RESULT_JSON.exists():
            print("no results yet; run `python scripts/community_signal_parity.py run` first")
            return 1
        payload = json.loads(RESULT_JSON.read_text(encoding="utf-8"))
        print(format_table(payload["rows"]))
        return 0

    started = time.time()
    payload: dict[str, Any] = {
        "meta": {
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "source": args.source,
            "bars": args.bars,
            "max_hold_bars": MAX_HOLD_BARS,
            "variants": variant_names,
            "data": {
                "gate": "Gate USDT perpetual public REST via axiom_perp.data.provider.GateFuturesProvider",
                "okx": "OKX perpetual public REST via axiom_perp.data.okx.OkxClient (BTC-USDT-SWAP)",
                "synthetic": f"axiom_perp.data.synthetic.generate_synthetic_candles seed={SYNTHETIC_SEED}",
            }[args.source],
        },
        "rows": [],
        "reports": [],
    }

    for symbol, timeframe in selected_series:
        candles = fetch_series(symbol, timeframe, args.bars, source=args.source, refresh=args.refresh)
        key = series_key(symbol, timeframe)
        engine_summary = _engine_report(candles, symbol, timeframe)
        payload.setdefault("engine", []).append(engine_summary)
        print(
            f"[engine] {key}: {len(candles)} bars, signals={engine_summary['count']} "
            f"win_rate={engine_summary['win_rate']:.3f} mix={engine_summary['by_strategy']}",
            flush=True,
        )
        for name in variant_names:
            report = _variant_report(candles, symbol, timeframe, name, VARIANTS[name])
            row = _row(report)
            payload["rows"].append(row)
            payload["reports"].append(
                {
                    "variant": name,
                    "series": key,
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "overlap": report["overlap"],
                    "engine": report["engine"],
                    "community": report["community"],
                    "community_config": report["community_config"],
                    "community_stats": report["community_stats"],
                    "community_signals": report["community_signals"],
                    "engine_signals": report["engine_signals"],
                }
            )
            print(
                f"[{name}] {key}: eng={row['engine_signals']} com={row['community_signals']} "
                f"sameBar={row['same_bar_side']} jac={row['jaccard']:.3f} "
                f"win(eng/com)={row['engine_win_rate']:.3f}/{row['community_win_rate']:.3f}",
                flush=True,
            )

    payload["meta"]["elapsed_s"] = round(time.time() - started, 1)
    RESULT_JSON.parent.mkdir(parents=True, exist_ok=True)
    RESULT_JSON.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default), encoding="utf-8"
    )
    RESULT_MD.write_text(_render_markdown(payload), encoding="utf-8")
    print()
    print(format_table(payload["rows"]))
    print(f"\nwritten: {RESULT_JSON}\nwritten: {RESULT_MD}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
