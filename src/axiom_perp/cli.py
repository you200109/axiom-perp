"""Command line entry point for the AXIOM PERP desk.

Examples
--------
``axiom serve --port 8000``
    Start the API + UI server.
``axiom analyze --symbol BTC/USDT:USDT --timeframe 15m``
    Print the SMC analysis summary for one market.
``axiom backtest --limit 720 --out var/backtest.json``
    Run a backtest and persist the report.
``axiom optimize --trials 24``
    Run the walk-forward optimizer and print the best parameters.
``axiom evolve``
    Run one self-iteration (walk-forward + gates) and adopt the result only
    when every gate passes.
``axiom selftest``
    End-to-end smoke test of data, analysis, backtest, optimizer and the API.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from .config import load_settings, save_settings
from .logging_conf import setup_logging
from .utils import atomic_write_json, ms_to_iso, utc_now_ms


def _emit(payload: Any) -> None:
    """Print a JSON document to stdout."""
    _enable_utf8_console()
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _enable_utf8_console() -> None:
    """Make Chinese output readable on a Windows console without crashing it."""
    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:  # pragma: no cover - best effort only
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # pragma: no cover - redirected streams have no reconfigure
            pass


def _market(settings, symbol: str, timeframe: str, limit: int):
    """Fetch candles through the resilient provider stack."""
    from .data.service import MarketDataService

    service = MarketDataService(settings)
    frame = service.candles(symbol, timeframe, limit=limit)
    return service, frame


def cmd_serve(args: argparse.Namespace) -> int:
    """Run the FastAPI application with uvicorn."""
    import uvicorn

    host = args.host or os.getenv("AXIOM_HOST", "127.0.0.1")
    port = int(args.port or os.getenv("AXIOM_PORT", "8000"))
    uvicorn.run(
        "axiom_perp.api.app:app",
        host=host,
        port=port,
        reload=bool(args.reload),
        log_level=os.getenv("AXIOM_LOG_LEVEL", "info").lower(),
    )
    return 0


def cmd_analyze(args: argparse.Namespace) -> int:
    """Print the SMC analysis of a single market."""
    from .analysis.engine import SMCEngine

    settings = load_settings()
    service, frame = _market(settings, args.symbol, args.timeframe, args.limit)
    analysis = SMCEngine(settings.strategy).run(frame, args.symbol, args.timeframe)
    payload = {
        "symbol": args.symbol,
        "timeframe": args.timeframe,
        "data_source": service.source,
        "bars": int(len(frame)),
        "stats": analysis.stats,
        "premium_discount": analysis.premium_discount,
        "counts": {
            "swings": len(analysis.swings),
            "structure_events": len(analysis.structure),
            "fvgs": len(analysis.fvgs),
            "order_blocks": len(analysis.order_blocks),
            "liquidity_levels": len(analysis.liquidity),
            "signals": len(analysis.signals),
        },
        "signals": analysis.signals_as_dicts(10),
        "market_notes": analysis.notes,
        "last_error": service.last_error,
    }
    _emit(payload)
    return 0


def cmd_backtest(args: argparse.Namespace) -> int:
    """Run a backtest and optionally persist the report."""
    from .backtest.engine import BacktestEngine

    settings = load_settings()
    service, frame = _market(settings, args.symbol, args.timeframe, args.limit)
    engine = BacktestEngine(settings)
    request = engine.build_request(
        {"symbol": args.symbol, "timeframe": args.timeframe, "limit": args.limit}
    )
    result = engine.run(frame, request, service.source)
    payload = result.to_dict()
    if args.out:
        target = Path(args.out)
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(target, payload)
    _emit(
        {
            "id": result.id,
            "symbol": result.symbol,
            "timeframe": result.timeframe,
            "data_source": result.data_source,
            "metrics": result.metrics,
            "trades": len(result.trades),
            "written_to": str(Path(args.out).resolve()) if args.out else None,
        }
    )
    return 0


def cmd_optimize(args: argparse.Namespace) -> int:
    """Run the walk-forward optimizer and print the best parameter set."""
    from .backtest.engine import BacktestEngine
    from .optimize.walker import WalkForwardOptimizer

    settings = load_settings()
    service, frame = _market(settings, args.symbol, args.timeframe, args.limit)
    engine = BacktestEngine(settings)
    request = engine.build_request(
        {"symbol": args.symbol, "timeframe": args.timeframe, "limit": args.limit}
    )
    optimizer = WalkForwardOptimizer(settings, engine)
    result = optimizer.optimize(
        frame,
        request,
        trials=args.trials,
        seed=args.seed,
        data_source=service.source,
        train_ratio=args.train_ratio,
    )
    _emit(
        {
            "id": result.id,
            "status": result.status,
            "error": result.error,
            "data_source": result.data_source,
            "best": result.best,
            "top5": result.results[:5],
        }
    )
    return 0 if result.status == "done" else 1


def cmd_evolve(args: argparse.Namespace) -> int:
    """Run one self-iteration and print whether the candidate was adopted."""
    from .optimize.evolution import EvolutionLoop

    settings = load_settings()
    if args.trials is not None:
        settings.evolution.trials = int(args.trials)
    if args.symbol:
        settings.evolution.symbol = args.symbol
    if args.timeframe:
        settings.evolution.timeframe = args.timeframe
    if args.limit is not None:
        settings.evolution.limit = int(args.limit)
    loop = EvolutionLoop(settings)
    report = loop.run_once(seed=args.seed)
    _emit(report.to_dict())
    return 0 if report.status == "done" else 1


def cmd_paper(args: argparse.Namespace) -> int:
    """Run the paper trading desk in the foreground."""
    from .execution.desk import PaperDesk

    settings = load_settings()
    service, _frame = _market(settings, args.symbol, args.timeframe, 200)
    desk = PaperDesk(settings, service)
    desk.start()
    print(f"模拟盘已启动：{args.symbol} {args.timeframe}，Ctrl+C 结束。", flush=True)
    try:
        while True:
            time.sleep(max(1.0, args.interval))
            snapshot = desk.snapshot()
            print(
                f"[{snapshot['updated_at']}] 权益 {snapshot['equity']:.2f} "
                f"| 持仓 {len(snapshot['positions'])} | 成交 {len(snapshot['trades'])} "
                f"| 回撤 {snapshot['risk']['drawdown_pct']:.2f}%",
                flush=True,
            )
    except KeyboardInterrupt:
        pass
    finally:
        desk.stop()
        print("模拟盘已停止。", flush=True)
    return 0


def cmd_settings(args: argparse.Namespace) -> int:
    """Show or update the persisted settings."""
    if args.action == "show":
        _emit(load_settings().to_dict())
        return 0

    patch: dict[str, Any] = {}
    for item in args.set or []:
        if "=" not in item:
            print(f"忽略无效参数：{item}（应为 section.key=value）", file=sys.stderr)
            continue
        dotted, raw = item.split("=", 1)
        parts = dotted.split(".")
        if len(parts) != 2:
            print(f"忽略无效参数：{item}（应为 section.key=value）", file=sys.stderr)
            continue
        section, key = parts
        try:
            value: Any = json.loads(raw)
        except json.JSONDecodeError:
            value = raw
        patch.setdefault(section, {})[key] = value
    if not patch:
        print("没有可用的设置变更。", file=sys.stderr)
        return 1
    updated = save_settings(patch)
    _emit({"updated": patch, "settings": updated.to_dict()})
    return 0


def cmd_selftest(args: argparse.Namespace) -> int:
    """Run an end-to-end smoke test across every layer of the system."""
    from .analysis.engine import SMCEngine
    from .backtest.engine import BacktestEngine
    from .optimize.walker import WalkForwardOptimizer

    settings = load_settings()
    report: dict[str, Any] = {"started_at": ms_to_iso(utc_now_ms())}
    failures: list[str] = []

    try:
        service, frame = _market(settings, "BTC/USDT:USDT", "15m", 400)
        report["data"] = {
            "source": service.source,
            "bars": int(len(frame)),
            "last_error": service.last_error,
        }
        if len(frame) < 120:
            failures.append("行情数据不足 120 根 K 线。")
    except Exception as exc:
        failures.append(f"行情获取失败：{exc}")
        _emit({"ok": False, "failures": failures, **report})
        return 1

    try:
        analysis = SMCEngine(settings.strategy).run(frame, "BTC/USDT:USDT", "15m")
        report["analysis"] = {
            "signals": len(analysis.signals),
            "fvgs": len(analysis.fvgs),
            "order_blocks": len(analysis.order_blocks),
            "notes": len(analysis.notes),
        }
        if not analysis.notes:
            failures.append("分析引擎未输出市场点评。")
    except Exception as exc:
        failures.append(f"分析引擎异常：{exc}")

    try:
        engine = BacktestEngine(settings)
        request = engine.build_request({"limit": 400})
        result = engine.run(frame, request, service.source)
        report["backtest"] = result.metrics
    except Exception as exc:
        failures.append(f"回测异常：{exc}")

    try:
        engine = BacktestEngine(settings)
        optimizer = WalkForwardOptimizer(settings, engine)
        request = engine.build_request({"limit": 400})
        opt = optimizer.optimize(frame, request, trials=2, seed=7, data_source=service.source)
        report["optimizer"] = {
            "status": opt.status,
            "trials": len(opt.results),
            "error": opt.error,
        }
        if opt.status != "done":
            failures.append(f"优化器状态异常：{opt.error}")
    except Exception as exc:
        failures.append(f"优化器异常：{exc}")

    try:
        from fastapi.testclient import TestClient

        from .api.app import create_app

        with TestClient(create_app()) as client:
            health = client.get("/api/health")
            dashboard = client.get("/api/dashboard?symbol=BTC/USDT:USDT&timeframe=15m")
            paper = client.get("/api/paper")
            report["api"] = {
                "health": health.status_code,
                "dashboard": dashboard.status_code,
                "paper": paper.status_code,
            }
            for name, code in report["api"].items():
                if code != 200:
                    failures.append(f"接口 {name} 返回 {code}。")
    except Exception as exc:
        failures.append(f"接口自检异常：{exc}")

    report["finished_at"] = ms_to_iso(utc_now_ms())
    report["ok"] = not failures
    report["failures"] = failures
    _emit(report)
    return 0 if not failures else 1


def build_parser() -> argparse.ArgumentParser:
    """Assemble the argument parser."""
    parser = argparse.ArgumentParser(
        prog="axiom",
        description="AXIOM PERP · 永续合约 SMC 量化交易终端",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="启动 API 与前端服务")
    serve.add_argument("--host", default=None)
    serve.add_argument("--port", type=int, default=None)
    serve.add_argument("--reload", action="store_true")
    serve.set_defaults(func=cmd_serve)

    analyze = sub.add_parser("analyze", help="输出单个市场的 SMC 分析")
    analyze.add_argument("--symbol", default="BTC/USDT:USDT")
    analyze.add_argument("--timeframe", default="15m")
    analyze.add_argument("--limit", type=int, default=500)
    analyze.set_defaults(func=cmd_analyze)

    backtest = sub.add_parser("backtest", help="运行回测")
    backtest.add_argument("--symbol", default="BTC/USDT:USDT")
    backtest.add_argument("--timeframe", default="15m")
    backtest.add_argument("--limit", type=int, default=720)
    backtest.add_argument("--out", default=None, help="把完整报告写入 JSON 文件")
    backtest.set_defaults(func=cmd_backtest)

    optimize = sub.add_parser("optimize", help="运行 walk-forward 参数优化")
    optimize.add_argument("--symbol", default="BTC/USDT:USDT")
    optimize.add_argument("--timeframe", default="15m")
    optimize.add_argument("--limit", type=int, default=720)
    optimize.add_argument("--trials", type=int, default=16)
    optimize.add_argument("--seed", type=int, default=20240101)
    optimize.add_argument("--train-ratio", dest="train_ratio", type=float, default=0.7)
    optimize.set_defaults(func=cmd_optimize)

    evolve = sub.add_parser("evolve", help="运行一次自迭代（walk-forward + 闸门）")
    evolve.add_argument("--symbol", default=None)
    evolve.add_argument("--timeframe", default=None)
    evolve.add_argument("--limit", type=int, default=None)
    evolve.add_argument("--trials", type=int, default=None)
    evolve.add_argument("--seed", type=int, default=20240101)
    evolve.set_defaults(func=cmd_evolve)

    paper = sub.add_parser("paper", help="前台运行模拟盘")
    paper.add_argument("--symbol", default="BTC/USDT:USDT")
    paper.add_argument("--timeframe", default="15m")
    paper.add_argument("--interval", type=float, default=15.0)
    paper.set_defaults(func=cmd_paper)

    settings = sub.add_parser("settings", help="查看或修改设置")
    settings.add_argument("action", choices=["show", "set"], nargs="?", default="show")
    settings.add_argument("--set", action="append", help="section.key=value")
    settings.set_defaults(func=cmd_settings)

    selftest = sub.add_parser("selftest", help="端到端自检")
    selftest.set_defaults(func=cmd_selftest)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    _enable_utf8_console()
    setup_logging()
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = getattr(args, "func", None)
    if handler is None:
        parser.print_help()
        return 1
    try:
        return int(handler(args) or 0)
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
