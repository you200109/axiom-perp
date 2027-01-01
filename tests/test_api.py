"""HTTP API tests backed by synthetic market data and a temporary database."""

from __future__ import annotations

import json
import time

import pytest

from axiom_perp.optimize.walker import OptimizerResult


def test_health_endpoint(app_client):
    response = app_client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["version"]
    assert body["live_trading_enabled"] is False
    assert body["data_source"] == "synthetic"
    assert body["paper_running"] is False
    assert body["updated_at"].endswith("Z")


def test_settings_get_returns_defaults(app_client):
    response = app_client.get("/api/settings")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {
        "trading",
        "strategy",
        "execution",
        "data",
        "paper",
        "evolution",
    }
    assert body["trading"]["default_symbol"] == "BTC/USDT:USDT"
    assert body["trading"]["risk_per_trade_pct"] == 1.0
    assert body["execution"]["mode"] == "paper"
    assert body["execution"]["live_trading_enabled"] is False
    assert body["data"]["provider"] == "synthetic"


def test_settings_put_persists_partial_update(app_client):
    response = app_client.put(
        "/api/settings", json={"trading": {"risk_per_trade_pct": 2.5}}
    )
    assert response.status_code == 200
    assert response.json()["trading"]["risk_per_trade_pct"] == 2.5


def test_settings_put_partial_update_merges_when_json_available(app_client, monkeypatch):
    from axiom_perp import utils

    monkeypatch.setattr(utils, "json", json, raising=False)
    response = app_client.put(
        "/api/settings", json={"trading": {"risk_per_trade_pct": 2.5}}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["trading"]["risk_per_trade_pct"] == 2.5
    assert body["trading"]["max_leverage"] == 100.0
    assert body["strategy"]["min_confidence"] == 68.0
    assert body["execution"]["live_trading_enabled"] is False
    again = app_client.get("/api/settings").json()
    assert again["trading"]["risk_per_trade_pct"] == 2.5


def test_settings_put_invalid_value_returns_400(app_client):
    response = app_client.put(
        "/api/settings", json={"trading": {"risk_per_trade_pct": 500.0}}
    )
    assert response.status_code == 400
    assert "设置校验失败" in response.json()["detail"]


def test_settings_put_empty_body_returns_current(app_client):
    response = app_client.put("/api/settings", json={})
    assert response.status_code == 200
    assert response.json()["trading"]["default_symbol"] == "BTC/USDT:USDT"


def test_dashboard_endpoint_returns_synthetic_analysis(app_client):
    response = app_client.get(
        "/api/dashboard", params={"symbol": "BTC/USDT:USDT", "timeframe": "15m"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["symbol"] == "BTC/USDT:USDT"
    assert body["timeframe"] == "15m"
    assert body["source"] == "synthetic"
    assert len(body["candles"]) == 720
    assert body["stats"]["timeframe"] == "15m"
    assert {"swings", "structure", "fvgs", "order_blocks", "liquidity", "ote"} <= set(
        body["overlays"]
    )
    assert isinstance(body["signals"], list)
    assert body["market_notes"]
    assert body["derivatives"]["available"] is False
    # Microstructure cards are always present and degrade gracefully.
    assert body["orderbook"]["available"] is False
    assert body["orderbook"]["reason"]
    assert body["gex"]["available"] is False
    assert body["gex"]["reason"]
    assert body["footprint"]["available"] is True
    assert body["footprint"]["mode"] == "ohlcv_approx"
    assert body["footprint"]["bars"]


def test_dashboard_uses_default_symbol_when_query_empty(app_client):
    response = app_client.get("/api/dashboard")
    assert response.status_code == 200
    body = response.json()
    assert body["symbol"] == "BTC/USDT:USDT"
    assert body["timeframe"] == "15m"
    assert body["generated_at"].endswith("Z")


def test_backtest_endpoint_returns_report_and_saves_history(app_client):
    response = app_client.post(
        "/api/backtest", json={"symbol": "BTC/USDT:USDT", "timeframe": "15m", "limit": 240}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["symbol"] == "BTC/USDT:USDT"
    assert body["timeframe"] == "15m"
    assert body["data_source"] == "synthetic"
    assert body["metrics"]["starting_equity"] == 10_000.0
    assert len(body["equity_curve"]) == 240
    assert isinstance(body["trades"], list)
    assert isinstance(body["significance"], dict)
    assert body["id"].startswith("bt-")

    runs = app_client.get("/api/runs").json()
    assert any(row["id"] == body["id"] for row in runs["backtests"])


def test_validate_endpoint_returns_significance_report(app_client):
    response = app_client.post(
        "/api/validate",
        json={
            "symbol": "BTC/USDT:USDT",
            "timeframe": "15m",
            "limit": 160,
            "trials": 20,
            "seed": 7,
            "alpha": 0.05,
            "metric": "avg_r",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert set(body) >= {"result", "null", "baseline", "metrics"}
    assert body["null"]["trials"] == 20
    assert body["result"]["metric"] == "avg_r"
    assert isinstance(body["result"]["passed"], bool)
    assert body["symbol"] == "BTC/USDT:USDT"
    assert body["data_source"] == "synthetic"


def test_live_status_endpoint_reports_disabled(app_client):
    response = app_client.get("/api/live/status")
    assert response.status_code == 200
    body = response.json()
    assert body["enabled"] is False
    assert body["reason"]
    assert body["setting_enabled"] is False
    assert body["env_enabled"] is False
    assert body["mode"] == "paper"
    assert body["credentials_present"] is False


def test_live_order_endpoint_returns_403_when_disabled(app_client):
    response = app_client.post(
        "/api/live/order",
        json={"symbol": "BTC/USDT:USDT", "side": "buy", "quantity": 0.01},
    )
    assert response.status_code == 403
    assert response.json()["detail"]


def test_live_order_endpoint_validates_payload(app_client):
    response = app_client.post(
        "/api/live/order",
        json={"symbol": "BTC/USDT:USDT", "side": "buy", "quantity": 0.0},
    )
    assert response.status_code == 422


def test_tv_webhook_is_idempotent_for_same_body(app_client):
    payload = {
        "symbol": "BTC/USDT:USDT",
        "timeframe": "15m",
        "side": "buy",
        "price": 50_000.0,
        "strategy": "smc",
        "confidence": 80.0,
        "message": "breakout",
    }
    first = app_client.post("/api/tv/webhook", json=payload)
    assert first.status_code == 200
    first_body = first.json()
    assert first_body["accepted"] is True
    assert first_body["signal_id"]

    second = app_client.post("/api/tv/webhook", json=payload)
    assert second.status_code == 200
    second_body = second.json()
    assert second_body["accepted"] is False
    assert second_body["signal_id"] is None
    assert "重复" in second_body["detail"]


def test_tv_webhook_rejects_wrong_secret_with_401(app_client, monkeypatch):
    monkeypatch.setenv("AXIOM_TV_WEBHOOK_SECRET", "top-secret")
    bad = app_client.post(
        "/api/tv/webhook",
        json={"secret": "wrong", "symbol": "BTC/USDT:USDT", "side": "buy", "price": 1.0},
    )
    assert bad.status_code == 401

    good = app_client.post(
        "/api/tv/webhook",
        json={
            "secret": "top-secret",
            "symbol": "BTC/USDT:USDT",
            "side": "buy",
            "price": 1.0,
        },
    )
    assert good.status_code == 200
    assert good.json()["accepted"] is True


def test_tv_webhook_accepts_plain_text_alert(app_client):
    body = (
        "symbol: ETHUSDT\n"
        "timeframe: 1h\n"
        "side: sell\n"
        "price: 2000\n"
        "strategy: ote\n"
        "confidence: 77\n"
        "message: sweep"
    )
    response = app_client.post(
        "/api/tv/webhook",
        content=body,
        headers={"content-type": "text/plain"},
    )
    assert response.status_code == 200
    assert response.json()["accepted"] is True
    runtime = app_client.app.state.runtime
    assert runtime.webhook_events[-1]["symbol"] == "ETHUSDT"
    assert runtime.webhook_events[-1]["side"] == "sell"
    assert runtime.webhook_events[-1]["confidence"] == 77.0


def test_tv_webhook_respects_allowed_ip_whitelist(app_client, monkeypatch):
    monkeypatch.setenv("AXIOM_TV_ALLOWED_IPS", "10.0.0.1")
    blocked = app_client.post(
        "/api/tv/webhook", json={"symbol": "BTC/USDT:USDT", "price": 10.0}
    )
    assert blocked.status_code == 403
    allowed = app_client.post(
        "/api/tv/webhook",
        json={"symbol": "BTC/USDT:USDT", "price": 10.0},
        headers={"x-forwarded-for": "10.0.0.1"},
    )
    assert allowed.status_code == 200
    assert allowed.json()["accepted"] is True


def test_tv_webhook_rate_limit_returns_429(app_client):
    for index in range(15):
        response = app_client.post(
            "/api/tv/webhook",
            json={"symbol": "BTC/USDT:USDT", "price": float(index + 1)},
        )
        assert response.status_code == 200
    limited = app_client.post(
        "/api/tv/webhook", json={"symbol": "BTC/USDT:USDT", "price": 999.0}
    )
    assert limited.status_code == 429


def test_paper_endpoint_snapshot_and_reset(app_client):
    snapshot = app_client.get("/api/paper")
    assert snapshot.status_code == 200
    body = snapshot.json()
    assert body["mode"] == "paper"
    assert body["running"] is False
    assert body["balance"] == 10_000.0
    assert body["equity"] == 10_000.0
    assert body["positions"] == []
    assert "risk" in body

    reset = app_client.post("/api/paper/reset")
    assert reset.status_code == 200
    assert reset.json()["balance"] == 10_000.0


def test_paper_start_and_stop_lifecycle(app_client):
    started = app_client.post("/api/paper/start")
    assert started.status_code == 200
    assert started.json()["running"] is True
    try:
        stopped = app_client.post("/api/paper/stop")
        assert stopped.status_code == 200
        assert stopped.json()["running"] is False
    finally:
        app_client.post("/api/paper/stop")


def test_runs_endpoint_empty_initially(app_client):
    response = app_client.get("/api/runs")
    assert response.status_code == 200
    assert response.json() == {"backtests": [], "optimizations": []}


def test_derivatives_endpoint_unavailable_without_key(app_client):
    response = app_client.get("/api/derivatives")
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is False
    assert body["reason"]


def test_optimize_queue_and_poll(app_client, monkeypatch):
    runtime = app_client.app.state.runtime

    def fake_optimize(candles, request, **kwargs):
        return OptimizerResult(
            id="placeholder",
            status="done",
            progress=100.0,
            best={"params": {"min_rr": 1.5}, "score": 0.5, "metrics": {"trades": 4}},
            results=[],
            data_source=kwargs.get("data_source", "synthetic"),
        )

    monkeypatch.setattr(runtime.optimizer, "optimize", fake_optimize)
    response = app_client.post(
        "/api/optimize",
        json={"symbol": "BTC/USDT:USDT", "timeframe": "15m", "limit": 120, "trials": 1},
    )
    assert response.status_code == 200
    queued = response.json()
    assert queued["status"] in {"queued", "running", "done"}
    run_id = queued["id"]

    final = None
    for _ in range(100):
        polled = app_client.get(f"/api/optimize/{run_id}")
        assert polled.status_code == 200
        final = polled.json()
        if final["status"] in {"done", "failed"}:
            break
        time.sleep(0.05)
    assert final is not None
    assert final["status"] == "done"
    assert final["progress"] == 100.0
    assert final["best"]["params"] == {"min_rr": 1.5}
    assert final["data_source"] == "synthetic"


def test_optimize_status_unknown_returns_404(app_client):
    response = app_client.get("/api/optimize/does-not-exist")
    assert response.status_code == 404


def test_openapi_schema_is_available(app_client):
    response = app_client.get("/openapi.json")
    assert response.status_code == 200
    schema = response.json()
    assert "/api/health" in schema["paths"]
    assert "/api/tv/webhook" in schema["paths"]
