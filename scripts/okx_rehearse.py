"""OKX 私有接口诊断与（严格安全条件下的）模拟盘演练脚本。

默认（不加 ``--rehearse``）只做**只读**探针：
  1. 报告 ``OkxClient`` 的 base_url、是否在官方白名单、模拟盘头开关、凭据是否齐备（只报布尔值，绝不输出 Key/Secret/Passphrase）；
  2. 依次调用 ``/api/v5/account/config``、``orders-pending``、``orders-history``、``fills``、``bills``（串行低频率，避免触发 50011 限流），打印 HTTP 状态码 / OKX code / msg / 错误分类 / 是否冷却重放。

``--rehearse`` 额外要求：
  * 环境显式开启模拟盘标识（``OKX_SIMULATED=1`` 或 ``AXIOM_TESTNET=true``）；
  * 带 ``x-simulated-trading: 1`` 调 ``account/config`` 返回 ``code=0``；
  * **同一 Key 不带 ``x-simulated-trading: 1``** 调 ``account/config`` 返回 401 / ``50101``（证明这确实是模拟盘 Key，绝不是主网 Key）；
  满足全部条件后，才在模拟盘挂一笔远离市价 50% 的最小限价单（buy limit @ 0.5*last），确认挂单可见后立即撤单并复核为 canceled。全程绝不向主网下单。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _load_dotenv_if_present() -> None:
    """Load .env into os.environ (override=False) without ever printing values."""
    try:
        from dotenv import load_dotenv

        load_dotenv(PROJECT_ROOT / ".env", override=False)
    except Exception:  # noqa: BLE001 - dotenv optional here
        pass


def _safe_json_print(payload: Any) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
    print(text)


def _redacted_config_probe(client: Any, *, simulated_header: bool) -> dict[str, Any]:
    """GET /api/v5/account/config with or without the simulated header (read-only)."""
    import httpx

    path = "/api/v5/account/config"
    timestamp = client._iso_timestamp()
    sign = client._sign(timestamp, "GET", path, "")
    headers = {
        "OK-ACCESS-KEY": client.api_key or "",
        "OK-ACCESS-SIGN": sign,
        "OK-ACCESS-TIMESTAMP": timestamp,
        "OK-ACCESS-PASSPHRASE": client.passphrase or "",
    }
    if simulated_header:
        headers["x-simulated-trading"] = "1"
    try:
        resp = httpx.get(f"{client.base_url}{path}", headers=headers, timeout=10.0)
    except Exception as exc:  # noqa: BLE001
        return {"transport_error": type(exc).__name__, "ok": False}
    body: dict[str, Any] = {}
    try:
        parsed = resp.json()
        if isinstance(parsed, dict):
            body = parsed
    except Exception:  # noqa: BLE001
        pass
    data = body.get("data") if isinstance(body.get("data"), list) and body.get("data") else [{}]
    row = data[0] if isinstance(data[0], dict) else {}
    label = str(row.get("label") or "")
    # label is user-chosen Chinese text like "模拟账户"; never print uid values.
    return {
        "ok": resp.status_code == 200 and str(body.get("code")) == "0",
        "http_status": resp.status_code,
        "code": str(body.get("code") or "") or None,
        "msg": str(body.get("msg") or ""),
        "sent_simulated_header": simulated_header,
        "acctLv": str(row.get("acctLv") or ""),
        "posMode": str(row.get("posMode") or ""),
        "perm": str(row.get("perm") or ""),
        "label_is_demo_hint": ("模拟" in label) if label else None,
    }


def _private_signed_request(
    client: Any, method: str, path: str, *, params: dict[str, Any] | None = None, body_obj: dict[str, Any] | None = None
) -> dict[str, Any]:
    """One-off signed request for OKX demo rehearsal (never touches mainnet)."""
    import httpx

    body = json.dumps(body_obj, separators=(",", ":")) if body_obj is not None else ""
    query = urlencode(sorted((str(k), str(v)) for k, v in (params or {}).items())) if method.upper() == "GET" else ""
    path_with_q = f"{path}?{query}" if query else path
    timestamp = client._iso_timestamp()
    message = f"{timestamp}{method.upper()}{path_with_q}{body}"
    sign = base64.b64encode(hmac.new((client.api_secret or "").encode(), message.encode(), hashlib.sha256).digest()).decode()
    headers = {
        "OK-ACCESS-KEY": client.api_key or "",
        "OK-ACCESS-SIGN": sign,
        "OK-ACCESS-TIMESTAMP": timestamp,
        "OK-ACCESS-PASSPHRASE": client.passphrase or "",
        "Content-Type": "application/json",
    }
    if client.simulated:
        headers["x-simulated-trading"] = "1"
    url = f"{client.base_url}{path_with_q}"
    with httpx.Client(timeout=10.0) as http:
        if method.upper() == "GET":
            resp = http.get(url, headers=headers)
        else:
            resp = http.post(url, headers=headers, content=body)
    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001
        payload = {"code": str(resp.status_code), "msg": resp.text[:200]}
    return {"http_status": resp.status_code, "payload": payload if isinstance(payload, dict) else {}}


def run_diagnostics(*, rehearse: bool = False, inst_id: str = "BTC-USDT-SWAP") -> dict[str, Any]:
    _load_dotenv_if_present()
    from axiom_perp.data.okx import OFFICIAL_BASES, OkxClient, OkxError

    client = OkxClient(timeout=8.0)
    report: dict[str, Any] = {
        "base_url": client.base_url,
        "base_is_official": client.base_url in OFFICIAL_BASES,
        "simulated_header_enabled": client.simulated,
        "env_flags": {
            "OKX_SIMULATED": os.getenv("OKX_SIMULATED", "") != "",
            "AXIOM_TESTNET": (os.getenv("AXIOM_TESTNET") or "").lower() in {"1", "true", "yes"},
        },
        "credentials_present": {
            "api_key": bool(client.api_key),
            "api_secret": bool(client.api_secret),
            "passphrase": bool(client.passphrase),
        },
        "private_available": client.private_available,
        "private_reason": client.private_reason(),
        "endpoints": {},
    }

    if not client.private_available:
        report["conclusion"] = "未配置完整 OKX 凭据，仅完成公开配置检查。"
        return report

    # Environment identity check (read-only).
    sim_cfg = _redacted_config_probe(client, simulated_header=True)
    main_cfg = _redacted_config_probe(client, simulated_header=False)
    report["environment_identity"] = {
        "with_simulated_header": sim_cfg,
        "without_simulated_header": main_cfg,
    }

    checks = [
        ("account_config", lambda: [client.account_config()]),
        ("orders_pending", lambda: client.orders_pending("SWAP", limit=20)),
        ("orders_history", lambda: client.orders_history("SWAP", limit=20)),
        ("fills", lambda: client.fills("SWAP", limit=20)),
        ("bills", lambda: client.bills(limit=20)),
    ]
    for name, fn in checks:
        t0 = time.time()
        try:
            rows = fn()
            report["endpoints"][name] = {
                "ok": True,
                "rows": len(rows),
                "latency_ms": round((time.time() - t0) * 1000, 1),
            }
        except OkxError as exc:
            report["endpoints"][name] = {"ok": False, "latency_ms": round((time.time() - t0) * 1000, 1), **exc.to_dict()}
        time.sleep(0.15)  # stay well below OKX 5 req / 2 s private limits

    demo_proven = (
        sim_cfg.get("ok") is True
        and main_cfg.get("http_status") == 401
        and main_cfg.get("code") == "50101"
    )
    report["demo_key_proven"] = demo_proven

    if not rehearse:
        report["rehearsal"] = {
            "performed": False,
            "reason": "未加 --rehearse，仅执行只读检查，未下任何订单。",
        }
        return report

    # Gate conditions for any order placement — all mandatory.
    env_sim = client.simulated or (os.getenv("AXIOM_TESTNET") or "").lower() in {"1", "true", "yes"}
    if not demo_proven or not env_sim:
        why = []
        if not sim_cfg.get("ok"):
            why.append("带模拟盘头请求 account/config 未返回 code=0")
        if not (main_cfg.get("http_status") == 401 and main_cfg.get("code") == "50101"):
            why.append("未确认主网环境拒绝该 Key（无法排除主网 Key 风险）")
        if not env_sim:
            why.append("环境未开启 OKX_SIMULATED=1 或 AXIOM_TESTNET=true")
        report["rehearsal"] = {
            "performed": False,
            "reason": "未做下单演练，因为无法确认 Key 属于模拟盘：" + "；".join(why),
        }
        return report

    # Confirmed demo key -> place far-from-market limit order and cancel it.
    report["rehearsal"] = _run_demo_rehearsal(client, inst_id, sim_cfg)
    return report


def _run_demo_rehearsal(client: Any, inst_id: str, sim_cfg: dict[str, Any]) -> dict[str, Any]:
    tkr = client._request("/api/v5/market/ticker", {"instId": inst_id}, "ticker")
    rows = tkr.get("data") or []
    last_px = float(rows[0]["last"])
    inst = client.instruments("SWAP", inst_id=inst_id)
    tick_sz = float(inst[0]["tickSz"] or 0.1) if inst else 0.1
    min_sz = float(inst[0]["minSz"] or 0.1) if inst else 0.1

    # Buy limit 50% below last price: practically impossible to fill.
    px = round(last_px * 0.5 / tick_sz) * tick_sz
    px_str = f"{px:.8f}".rstrip("0").rstrip(".")
    sz_str = f"{min_sz:g}"
    pos_mode = str(sim_cfg.get("posMode") or "")
    order_body: dict[str, Any] = {
        "instId": inst_id,
        "tdMode": "cross",
        "side": "buy",
        "ordType": "limit",
        "sz": sz_str,
        "px": px_str,
        "clOrdId": f"axrd{int(time.time() * 1000)}"[:30],
    }
    if pos_mode == "long_short_mode":
        order_body["posSide"] = "long"

    placed = _private_signed_request(client, "POST", "/api/v5/trade/order", body_obj=order_body)
    p_data = (placed["payload"].get("data") or [{}])[0]
    s_code = str(p_data.get("sCode") or "")
    ord_id = str(p_data.get("ordId") or "")
    result: dict[str, Any] = {
        "performed": True,
        "environment": "OKX demo (x-simulated-trading: 1)",
        "order_request": {k: v for k, v in order_body.items()},
        "last_price": last_px,
        "place_http_status": placed["http_status"],
        "place_sCode": s_code or placed["payload"].get("code"),
        "place_sMsg": p_data.get("sMsg") or placed["payload"].get("msg"),
        "ordId": ord_id,
    }
    if not ord_id or s_code not in {"", "0"}:
        result["ok"] = False
        result["note"] = "模拟盘下单被交易所拒绝，未产生挂单。"
        return result

    time.sleep(0.4)
    fetched = _private_signed_request(client, "GET", "/api/v5/trade/order", params={"instId": inst_id, "ordId": ord_id})
    f_data = (fetched["payload"].get("data") or [{}])[0]
    result["state_before_cancel"] = f_data.get("state")

    cancel = _private_signed_request(client, "POST", "/api/v5/trade/cancel-order", body_obj={"instId": inst_id, "ordId": ord_id})
    c_data = (cancel["payload"].get("data") or [{}])[0]
    result["cancel_sCode"] = str(c_data.get("sCode") or cancel["payload"].get("code") or "")

    time.sleep(0.4)
    after = _private_signed_request(client, "GET", "/api/v5/trade/order", params={"instId": inst_id, "ordId": ord_id})
    a_data = (after["payload"].get("data") or [{}])[0]
    result["state_after_cancel"] = a_data.get("state")
    result["ok"] = (
        result["state_before_cancel"] in {"live", "partially_filled"}
        and result["cancel_sCode"] == "0"
        and result["state_after_cancel"] in {"canceled", "cancelled"}
    )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OKX 私有接口只读诊断与模拟盘安全演练")
    parser.add_argument("--rehearse", action="store_true", help="严格证明为模拟盘 Key 后执行远离市价限价单→撤单演练")
    parser.add_argument("--inst-id", default="BTC-USDT-SWAP")
    parser.add_argument("--json", dest="json_path", default="", help="可选：把报告写入 JSON 文件")
    args = parser.parse_args(argv)
    report = run_diagnostics(rehearse=bool(args.rehearse), inst_id=args.inst_id)
    _safe_json_print(report)
    if args.json_path:
        Path(args.json_path).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    endpoints_ok = all(v.get("ok") for v in report.get("endpoints", {}).values()) if report.get("endpoints") else False
    rehearsal = report.get("rehearsal") or {}
    if args.rehearse and rehearsal.get("performed"):
        return 0 if rehearsal.get("ok") else 1
    return 0 if (report.get("private_available") and endpoints_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
