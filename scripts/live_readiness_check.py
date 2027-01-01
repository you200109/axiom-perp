"""实盘就绪检查（live readiness check）——只读演练脚本，默认 dry-run。

检查顺序（与 ``docs/live-readiness-report.md`` 的检查单一致）::

    1. 硬锁状态      四道开关当前各是什么状态（只读取，不修改）
    2. 密钥是否配置  只报告“已配置/未配置”，绝不打印任何密钥值
    3. 连通性        公开行情接口（不需要密钥）
    4. 时间同步      交易所时钟与本机时钟的偏差（OKX 容差 30 秒）
    5. 合约规格      tickSz / lotSz / minSz / 最小名义 / 最大杠杆
    6. 私有只读      余额 / 持仓（需要密钥）
    7. 权限核验      OKX perm / 币安 API 限制：只读 Key 不具备交易权限，下单会被拒
    8. 风控预演      用真实账户权益跑一遍开仓风控（只算不下单）
    9. 测试网演练    --rehearse 时：最小限价单 → 查挂单 → 撤单 → 查单 → 对账

安全约定（本脚本**不会**做的事）::

    * 不修改 config/settings.json，不设置 execution.live_trading_enabled，
      不设置 AXIOM_ENABLE_LIVE，不切换 execution.mode；
    * 默认 dry-run：不下任何订单，也不撤任何订单；
    * ``--rehearse`` 只在 ``AXIOM_TESTNET=true`` 时允许，且订单只发往测试网/模拟盘；
    * 不读取、不打印 .env 中的密钥值（只判断环境变量是否存在）。

用法（项目 .venv 的 python）::

    python scripts/live_readiness_check.py                 # 只读检查（默认）
    python scripts/live_readiness_check.py --json out.json # 同时写出 JSON 检查单
    python scripts/live_readiness_check.py --rehearse      # 测试网最小单→撤单→对账
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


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


@dataclass
class Check:
    """One checklist item."""

    name: str
    status: str  # pass | warn | fail | skip
    detail: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "status": self.status, "detail": self.detail, "data": self.data}


STATUS_LABEL = {"pass": "通过", "warn": "警告", "fail": "失败", "skip": "跳过"}


def _short(value: Any, limit: int = 300) -> str:
    text = str(value)
    return text if len(text) <= limit else text[:limit] + "…"


def _env_flag(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in {"1", "true", "yes"}


def _env_present(name: str) -> bool:
    return bool((os.getenv(name) or "").strip())


# --------------------------------------------------------------------- checks
def check_hard_locks(broker: Any) -> Check:
    """Report the four independent live switches without touching them."""
    status = broker.status()
    enabled = bool(status.get("enabled"))
    detail = (
        "实盘通道已解锁（四道开关全部打开）。本脚本不会修改这些开关。"
        if enabled
        else "实盘通道处于锁定状态（这是本线程的预期状态）。阻塞原因："
        + "；".join(status.get("reasons") or [status.get("reason") or ""])
    )
    return Check(
        name="1. 硬锁状态",
        status="pass" if not enabled else "warn",
        detail=detail,
        data={
            "enabled": enabled,
            "setting_enabled": status.get("setting_enabled"),
            "env_enabled": status.get("env_enabled"),
            "mode": status.get("mode"),
            "exchange": status.get("exchange"),
            "testnet": status.get("testnet"),
            "reasons": status.get("reasons"),
        },
    )


def check_credentials(broker: Any) -> Check:
    """Presence of credentials only - values are never read into this report."""
    exchange_id = broker.exchange_id
    needs_passphrase = exchange_id in {"okx", "okex", "bitget", "kucoin"}
    key = _env_present("AXIOM_API_KEY")
    secret = _env_present("AXIOM_API_SECRET")
    passphrase = _env_present("AXIOM_API_PASSPHRASE")
    missing = []
    if not key:
        missing.append("AXIOM_API_KEY")
    if not secret:
        missing.append("AXIOM_API_SECRET")
    if needs_passphrase and not passphrase:
        missing.append("AXIOM_API_PASSPHRASE")
    if missing:
        return Check(
            name="2. 密钥是否配置",
            status="skip",
            detail="未配置（私有接口检查将跳过）：" + "、".join(missing)
            + "。把密钥写入项目根目录 .env 或当前 shell 环境后重跑本脚本即可。",
            data={
                "key_present": key,
                "secret_present": secret,
                "passphrase_present": passphrase,
                "passphrase_required": needs_passphrase,
            },
        )
    return Check(
        name="2. 密钥是否配置",
        status="pass",
        detail=f"已配置 {exchange_id} 所需的三项凭据（只检查是否存在，未读取其值）。",
        data={
            "key_present": key,
            "secret_present": secret,
            "passphrase_present": passphrase,
            "passphrase_required": needs_passphrase,
        },
    )


def check_connectivity(broker: Any, client: Any, symbol: str) -> Check:
    """Public market data reachable (no credentials needed)."""
    try:
        client.load_markets()
        ticker = client.fetch_ticker(symbol) or {}
        price = 0.0
        for key in ("last", "close", "mark", "bid"):
            try:
                price = float(ticker.get(key) or 0.0)
            except (TypeError, ValueError):
                price = 0.0
            if price > 0:
                break
        if price <= 0:
            return Check("3. 连通性", "fail", f"公开行情返回了 {symbol} 但没有有效价格。")
        return Check(
            "3. 连通性",
            "pass",
            f"{broker.exchange_id} 公开行情可达：{symbol} 最新价 {price:.4f}。",
            {"symbol": symbol, "last_price": price, "testnet": broker.testnet},
        )
    except Exception as exc:  # noqa: BLE001 - a check must never crash the script
        return Check("3. 连通性", "fail", f"公开行情接口失败：{_short(exc)}")


def check_time_sync(broker: Any, client: Any) -> Check:
    """Exchange clock vs local clock (signed requests fail on large drift)."""
    tolerance = 30_000 if broker.is_okx else 1_000
    try:
        server = int(client.fetch_time())
        local = int(time.time() * 1000)
        drift = server - local
        ok = abs(drift) <= tolerance
        detail = (
            f"交易所时间与本机偏差 {drift} ms（容差 {tolerance} ms）"
            + ("，同步正常。" if ok else "，超过容差：请校准本机时间（NTP）。")
        )
        return Check("4. 时间同步", "pass" if ok else "fail", detail, {"drift_ms": drift, "tolerance_ms": tolerance})
    except Exception as exc:  # noqa: BLE001
        return Check("4. 时间同步", "fail", f"读取交易所时间失败：{_short(exc)}")


def check_market_spec(broker: Any, client: Any, symbol: str) -> Check:
    """Exchange filters: tick / lot / min size / min notional / max leverage."""
    try:
        if not getattr(client, "markets", None):
            client.load_markets()
        market = client.market(symbol)
        precision = market.get("precision") or {}
        limits = market.get("limits") or {}
        info = market.get("info") if isinstance(market.get("info"), dict) else {}
        contract_size = 1.0
        for key in ("ctVal", "contractSize"):
            try:
                value = float(info.get(key) or 0.0)
            except (TypeError, ValueError):
                value = 0.0
            if value > 0:
                contract_size = value
                break
        data = {
            "tick_size": precision.get("price"),
            "step_size": precision.get("amount"),
            "min_qty": (limits.get("amount") or {}).get("min"),
            "min_notional": (limits.get("cost") or {}).get("min"),
            "max_leverage": (limits.get("leverage") or {}).get("max"),
            "contract_size": contract_size,
            "contract_size_note": "OKX 为 1 张 = ctVal × ctMult（BTC-USDT-SWAP 约 0.01 BTC）"
            if broker.is_okx
            else "币安 USDT 永续 1 单位 = 1 个币（contract_size 通常为 1）",
        }
        return Check(
            "5. 合约规格",
            "pass",
            f"{symbol}：tick={data['tick_size']}，步长={data['step_size']}，"
            f"最小量={data['min_qty']}，最小名义={data['min_notional']}，"
            f"最大杠杆={data['max_leverage']}，合约乘数={contract_size}。",
            data,
        )
    except Exception as exc:  # noqa: BLE001
        return Check("5. 合约规格", "fail", f"读取合约规格失败：{_short(exc)}")


def check_private_read(broker: Any, client: Any) -> Check:
    """Balance / positions via the read-only client (credentials required)."""
    try:
        balance = client.fetch_balance() or {}
        positions = client.fetch_positions(params={"instType": "SWAP"} if broker.is_okx else {}) or []
    except Exception as exc:  # noqa: BLE001
        return Check(
            "6. 私有只读",
            "fail",
            f"私有只读接口失败（密钥无效 / 权限不足 / IP 未加白名单？）：{_short(exc)}",
        )
    quote = (os.getenv("AXIOM_QUOTE_CURRENCY") or "USDT").strip().upper()
    total = 0.0
    for source in (balance.get(quote), balance.get("total")):
        try:
            if isinstance(source, dict):
                total = float(source.get("total") or 0.0)
            elif source is not None:
                total = float(source)
        except (TypeError, ValueError):
            total = 0.0
        if total > 0:
            break
    open_positions = [
        item
        for item in positions
        if isinstance(item, dict) and abs(float(item.get("contracts") or 0.0)) > 0
    ]
    return Check(
        "6. 私有只读",
        "pass",
        f"账户余额可读：{quote} 总额约 {total:.2f}；当前持仓 {len(open_positions)} 个。",
        {"balance_total": total, "open_positions": len(open_positions), "quote": quote},
    )


def check_permissions(broker: Any, client: Any) -> Check:
    """Read the key's permission set and say whether it may trade.

    A read-only key must *not* have trade permission - that is exactly what we
    want for the first live runs, and it means any order attempt would be
    rejected by the venue.  No order is sent here; only the permission endpoint
    is read.
    """
    if broker.is_okx:
        try:
            accounts = client.fetch_accounts() or []
            perm = ""
            pos_mode = ""
            acct_lv = ""
            for account in accounts:
                info = account.get("info") if isinstance(account, dict) else None
                if isinstance(info, dict):
                    perm = str(info.get("perm") or "")
                    pos_mode = str(info.get("posMode") or "")
                    acct_lv = str(info.get("acctLv") or "")
                    break
            tokens = {item.strip().lower() for item in perm.replace("|", ",").split(",") if item.strip()}
            can_trade = "trade" in tokens
            detail = (
                f"OKX 账户权限：{perm or '（未返回）'}；持仓模式：{pos_mode or '未知'}；账户等级：{acct_lv or '未知'}。"
                + (
                    "该 Key 具备交易权限。"
                    if can_trade
                    else "该 Key 没有交易权限（只读）：任何下单请求都会被交易所拒绝，符合只读 Key 的预期。"
                )
            )
            return Check(
                "7. 权限核验",
                "pass",
                detail,
                {"perm": perm, "pos_mode": pos_mode, "acct_lv": acct_lv, "can_trade": can_trade},
            )
        except Exception as exc:  # noqa: BLE001
            return Check("7. 权限核验", "warn", f"OKX 权限读取失败：{_short(exc)}")
    # binanceusdm and other ccxt venues
    try:
        probe = getattr(client, "sapiGetAccountApiRestrictions", None)
        if not callable(probe):
            return Check("7. 权限核验", "skip", "该交易所没有可读的 API 权限接口，跳过（下单演练会验证）。")
        payload = probe() or {}
        enable_futures = bool(payload.get("enableFutures"))
        enable_reading = bool(payload.get("enableReading"))
        detail = (
            f"币安 API 限制：enableReading={enable_reading}，enableFutures={enable_futures}。"
            + (
                "该 Key 具备合约交易权限。"
                if enable_futures
                else "该 Key 没有合约交易权限：下单会被交易所拒绝，符合只读 Key 的预期。"
            )
        )
        return Check(
            "7. 权限核验",
            "pass",
            detail,
            {"enableReading": enable_reading, "enableFutures": enable_futures},
        )
    except Exception as exc:  # noqa: BLE001
        return Check("7. 权限核验", "warn", f"读取 API 限制失败：{_short(exc)}")


def check_risk_preview(broker: Any, client: Any, symbol: str, last_price: float) -> Check:
    """Run the live risk gate against the real account without sending anything."""
    try:
        from axiom_perp.execution.live import LiveOrderRequest

        broker._exchange = client  # read-only client, used only for reads below
        spec = broker.market_spec(symbol)
        entry = spec.quantize_price(max(last_price, spec.tick_size))
        stop = spec.quantize_price(max(entry * 0.99, spec.tick_size))
        request = LiveOrderRequest(
            symbol=symbol,
            side="buy",
            quantity=1.0,
            order_type="limit",
            price=entry,
            stop_loss=stop,
            strategy="readiness-preview",
        )
        verdict = broker.account_gate(request, spec=spec, entry=entry)
        reasons = "；".join(verdict.reasons) or "无"
        state = broker.risk_state()
        text = str(reasons)
        halted = any(token in text for token in ("熔断", "回撤", "日内亏损", "kill"))
        detail = (
            "开仓风控预演（只读取账户并计算，不下单）："
            + ("通过。" if verdict.approved else "拒绝。")
            + f" 说明：{reasons}"
            + f" 当前权益 {state.equity:.2f}，回撤 {state.drawdown_pct:.2f}%，"
            f"日内亏损 {state.daily_loss_pct:.2f}%，熔断：{'是' if state.kill_switch else '否'}。"
        )
        return Check(
            "8. 风控预演",
            "warn" if halted else "pass",
            detail,
            {**verdict.to_dict(), "risk_state": state.to_dict()},
        )
    except Exception as exc:  # noqa: BLE001
        return Check("8. 风控预演", "warn", f"风控预演失败：{_short(exc)}")


def check_rehearsal(broker: Any, client: Any, symbol: str, last_price: float, *, rehearse: bool) -> Check:
    """Testnet rehearsal: minimal limit order -> open order -> cancel -> reconcile."""
    if not rehearse:
        return Check(
            "9. 测试网演练",
            "skip",
            "dry-run 模式：未下单。加 --rehearse 且设置 AXIOM_TESTNET=true 后，"
            "会在测试网/模拟盘发一笔远离市价的限价单再撤销并核对。",
        )
    if not broker.testnet:
        return Check(
            "9. 测试网演练",
            "fail",
            "拒绝演练：AXIOM_TESTNET 未开启。演练订单只允许发往测试网/模拟盘，"
            "本脚本不会向真实交易所提交订单。",
        )
    try:
        from axiom_perp.execution.live import LiveOrderRequest

        broker._exchange = client
        spec = broker.market_spec(symbol)
        price = spec.quantize_price(max(last_price * 0.5, spec.tick_size))
        # Smallest quantity that satisfies BOTH min_qty and min_notional.
        contract_size = float((spec.extra or {}).get("contract_size") or 1.0) or 1.0
        min_by_notional = (
            spec.min_notional / (price * contract_size) if (spec.min_notional > 0 and price > 0) else 0.0
        )
        quantity = spec.quantize_qty(max(spec.min_qty, min_by_notional))
        if quantity <= 0:
            quantity = spec.min_qty if spec.min_qty > 0 else 1.0
        request = LiveOrderRequest(
            symbol=symbol,
            side="buy",
            quantity=quantity,
            order_type="limit",
            price=price,
            strategy="readiness-rehearsal",
        )
        result = broker.rehearse_order(request, use_risk_gate=False)
        if not result.ok or not result.order_id:
            return Check(
                "9. 测试网演练",
                "fail",
                f"测试网下单失败：{result.reason or result.status}",
                result.to_dict(),
            )
        steps: dict[str, Any] = {"order": result.to_dict()}
        # 1) the resting order must be visible
        try:
            open_orders = client.fetch_open_orders(symbol) or []
        except Exception as exc:  # noqa: BLE001
            open_orders = []
            steps["open_orders_error"] = _short(exc)
        seen = any(str(item.get("id")) == result.order_id for item in open_orders if isinstance(item, dict))
        steps["visible_in_open_orders"] = seen
        # 2) cancel it
        try:
            broker.cancel_order(result.order_id, symbol)
            cancelled = True
            steps["cancel_error"] = ""
        except Exception as exc:  # noqa: BLE001
            cancelled = False
            steps["cancel_error"] = _short(exc)
        # 3) reconcile: the order must be canceled and no longer open
        status = ""
        try:
            latest = client.fetch_order(result.order_id, symbol) or {}
            status = str(latest.get("status") or "")
            steps["order_status_after_cancel"] = status
        except Exception as exc:  # noqa: BLE001
            steps["reconcile_error"] = _short(exc)
        try:
            open_after = client.fetch_open_orders(symbol) or []
            still_open = any(
                str(item.get("id")) == result.order_id for item in open_after if isinstance(item, dict)
            )
        except Exception:  # noqa: BLE001
            still_open = True
        steps["still_open"] = still_open
        ok = seen and cancelled and status in {"canceled", "cancelled", "closed", "expired"} and not still_open
        return Check(
            "9. 测试网演练",
            "pass" if ok else "fail",
            (
                f"测试网最小限价单已提交（id={result.order_id}，{quantity} @ {price}）→ "
                + ("挂单可见 → " if seen else "挂单不可见 → ")
                + ("撤单成功 → " if cancelled else "撤单失败 → ")
                + f"查单状态 {status or '未知'}，撤单后仍在挂单：{'是' if still_open else '否'}。"
            ),
            steps,
        )
    except Exception as exc:  # noqa: BLE001
        return Check("9. 测试网演练", "fail", f"测试网演练异常：{_short(exc)}")


# ----------------------------------------------------------------------- main
def run_checks(symbol: str, *, rehearse: bool, exchange: str | None) -> dict[str, Any]:
    """Run every check and return the JSON-ready checklist."""
    from axiom_perp.config import load_settings
    from axiom_perp.execution.live import LiveBroker, LiveTradingDisabled

    settings = load_settings()
    if exchange:
        # Only affects this in-memory Settings instance, never the persisted file.
        settings.execution.exchange = exchange
        os.environ.pop("AXIOM_EXCHANGE", None)
    broker = LiveBroker(settings)
    checks: list[Check] = []

    checks.append(check_hard_locks(broker))
    checks.append(check_credentials(broker))

    client = None
    client_error = ""
    try:
        # Sandbox pinned explicitly so a rehearsal never touches the real venue.
        client = broker.build_readonly_client(sandbox=broker.testnet)
    except LiveTradingDisabled as exc:
        client_error = str(exc)
    except Exception as exc:  # noqa: BLE001
        client_error = _short(exc)

    if client is None:
        for name in (
            "3. 连通性",
            "4. 时间同步",
            "5. 合约规格",
            "6. 私有只读",
            "7. 权限核验",
            "8. 风控预演",
            "9. 测试网演练",
        ):
            checks.append(Check(name, "skip", f"无法创建交易所客户端：{client_error}"))
        return _finish(broker, checks)

    checks.append(check_connectivity(broker, client, symbol))
    checks.append(check_time_sync(broker, client))
    checks.append(check_market_spec(broker, client, symbol))

    last_price = 0.0
    for item in checks:
        if item.name == "3. 连通性":
            last_price = float(item.data.get("last_price") or 0.0)

    if not (_env_present("AXIOM_API_KEY") and _env_present("AXIOM_API_SECRET")) or (
        broker.exchange_id in {"okx", "okex", "bitget", "kucoin"} and not _env_present("AXIOM_API_PASSPHRASE")
    ):
        for name in ("6. 私有只读", "7. 权限核验", "8. 风控预演"):
            checks.append(Check(name, "skip", "未配置交易所密钥，跳过私有接口检查。"))
        checks.append(
            Check(
                "9. 测试网演练",
                "skip",
                "未配置交易所密钥，跳过测试网演练。需要："
                + ("AXIOM_API_KEY、AXIOM_API_SECRET、AXIOM_API_PASSPHRASE（OKX）" if broker.is_okx else "AXIOM_API_KEY、AXIOM_API_SECRET"),
            )
        )
        return _finish(broker, checks)

    checks.append(check_private_read(broker, client))
    checks.append(check_permissions(broker, client))
    checks.append(check_risk_preview(broker, client, symbol, last_price or 1.0))
    checks.append(check_rehearsal(broker, client, symbol, last_price or 1.0, rehearse=rehearse))
    return _finish(broker, checks)


def _finish(broker: Any, checks: list[Check]) -> dict[str, Any]:
    counts = {"pass": 0, "warn": 0, "fail": 0, "skip": 0}
    for item in checks:
        counts[item.status] = counts.get(item.status, 0) + 1
    return {
        "exchange": broker.exchange_id,
        "testnet": broker.testnet,
        "live_enabled": bool(broker.status().get("enabled")),
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "counts": counts,
        "ok": counts["fail"] == 0,
        "checks": [item.to_dict() for item in checks],
    }


def render(report: dict[str, Any]) -> str:
    lines = [
        "",
        "=" * 72,
        " 实盘就绪检查单（只读；不修改任何实盘开关）",
        f" 交易所：{report['exchange']}    测试网/模拟盘：{report['testnet']}    实盘开关已解锁：{report['live_enabled']}",
        f" 生成时间：{report['generated_at']}",
        "=" * 72,
    ]
    for item in report["checks"]:
        label = STATUS_LABEL.get(item["status"], item["status"])
        lines.append(f"[{label}] {item['name']}")
        if item["detail"]:
            lines.append(f"        {item['detail']}")
    counts = report["counts"]
    lines.append("-" * 72)
    lines.append(
        f"汇总：通过 {counts['pass']}，警告 {counts['warn']}，失败 {counts['fail']}，跳过 {counts['skip']}"
    )
    if report["ok"]:
        lines.append("结论：未发现阻塞项。")
    else:
        lines.append("结论：存在失败项，请按上面的说明处理后再进入实盘。")
    lines.append("提示：本脚本不会解锁实盘；解锁的四道开关由你本人在确认检查单全部通过后手动打开。")
    lines.append("=" * 72)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    _enable_utf8_console()
    parser = argparse.ArgumentParser(
        prog="live_readiness_check",
        description="实盘就绪检查：连通性 → 时间同步 → 权限核验 → 测试网最小单 → 撤单 → 对账（默认 dry-run）",
    )
    parser.add_argument("--symbol", default="BTC/USDT:USDT", help="合约交易对")
    parser.add_argument("--exchange", default=None, help="覆盖 AXIOM_EXCHANGE（只影响本次进程）")
    parser.add_argument("--rehearse", action="store_true", help="在测试网/模拟盘发一笔最小限价单并撤销")
    parser.add_argument("--json", dest="json_path", default=None, help="把检查单写入 JSON 文件")
    args = parser.parse_args(argv)

    report = run_checks(args.symbol, rehearse=bool(args.rehearse), exchange=args.exchange)
    print(render(report))
    if args.json_path:
        target = Path(args.json_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"检查单已写入：{target}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
