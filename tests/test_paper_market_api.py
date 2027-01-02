"""API tests for user-selectable, persisted paper trading market."""

from __future__ import annotations

import json
from pathlib import Path

import axiom_perp.config as config_module
from axiom_perp.config import load_settings
from axiom_perp.execution.desk import PaperDesk


def _saved_paper() -> dict:
    path: Path = config_module.USER_CONFIG_PATH
    assert path.exists(), "expected paper.market endpoint to persist settings.json"
    return json.loads(path.read_text(encoding="utf-8"))["paper"]


def test_paper_market_switch_persists_and_survives_desk_rebuild(app_client, tmp_path):
    runtime = app_client.app.state.runtime
    try:
        resp = app_client.post(
            "/api/paper/market",
            params={"symbol": "SOL/USDT:USDT", "timeframe": "30m"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["symbol"] == "SOL/USDT:USDT"
        assert body["timeframe"] == "30m"
        assert _saved_paper()["symbol"] == "SOL/USDT:USDT"
        assert _saved_paper()["timeframe"] == "30m"

        settings_body = app_client.get("/api/settings").json()
        assert settings_body["paper"]["symbol"] == "SOL/USDT:USDT"
        assert settings_body["paper"]["timeframe"] == "30m"
        # System trading.* stays independent of paper.*.
        assert settings_body["trading"]["default_symbol"] != "" or settings_body["trading"]["symbols"]

        # Plain GET reflects the chosen market, never overrides it.
        snap = app_client.get(
            "/api/paper", params={"symbol": "ETH/USDT:USDT", "timeframe": "1h"}
        ).json()
        assert (snap["symbol"], snap["timeframe"]) == ("SOL/USDT:USDT", "30m")

        # Simulate restart: reload settings from disk and rebuild PaperDesk on the same state file.
        state_file = tmp_path / "restart_paper_state.json"
        runtime.desk._state_path = state_file
        runtime.desk._save_state()
        reloaded = load_settings()
        reloaded.data.provider = "synthetic"
        reloaded.data.fallback_synthetic = True
        rebuilt = PaperDesk(reloaded, runtime.data, state_path=state_file)
        rebuilt_snap = rebuilt.snapshot()
        assert (rebuilt_snap["symbol"], rebuilt_snap["timeframe"]) == ("SOL/USDT:USDT", "30m")

        # Switch back and confirm persistence of ETH 1h.
        back = app_client.post(
            "/api/paper/market",
            params={"symbol": "ETH/USDT:USDT", "timeframe": "1h"},
        )
        assert back.status_code == 200
        assert (back.json()["symbol"], back.json()["timeframe"]) == ("ETH/USDT:USDT", "1h")
        assert _saved_paper()["symbol"] == "ETH/USDT:USDT"
        assert _saved_paper()["timeframe"] == "1h"
    finally:
        app_client.post(
            "/api/paper/market",
            params={"symbol": "BTC/USDT:USDT", "timeframe": "15m"},
        )


def test_paper_market_rejects_invalid_timeframe_and_empty_params(app_client):
    assert app_client.post("/api/paper/market").status_code == 422
    assert app_client.post("/api/paper/market", params={"timeframe": "bogus"}).status_code == 422


def test_paper_market_position_protection_persists_effective_timeframe(app_client):
    runtime = app_client.app.state.runtime
    desk = runtime.desk
    try:
        app_client.post("/api/paper/market", params={"symbol": "ETH/USDT:USDT", "timeframe": "1h"})
        desk._ledger.open_position(
            symbol="ETH/USDT:USDT",
            side="long",
            quantity=0.01,
            entry_price=3000.0,
            stop_price=2900.0,
            take_profit=3300.0,
            strategy="ifvg",
            ts=1_767_225_600_000,
            leverage=10.0,
        )
        resp = app_client.post(
            "/api/paper/market",
            params={"symbol": "ETH/USDT:USDT", "timeframe": "4h"},
        )
        assert resp.status_code == 200
        body = resp.json()
        # Position and timeframe protected; returned market is the effective one.
        assert body["timeframe"] == "1h"
        assert len(body["positions"]) == 1
        assert _saved_paper()["timeframe"] == "1h"
    finally:
        for pos_id in list(desk._ledger.positions):
            desk._ledger.close_position(pos_id, 3000.0, 1_767_225_600_000 + 3_600_000, "test", bars_held=1)
        app_client.post(
            "/api/paper/market",
            params={"symbol": "BTC/USDT:USDT", "timeframe": "15m"},
        )


def test_paper_start_with_market_also_persists(app_client):
    try:
        started = app_client.post(
            "/api/paper/start",
            params={"symbol": "ETH/USDT:USDT", "timeframe": "4h"},
        )
        assert started.status_code == 200
        assert started.json()["running"] is True
        assert (started.json()["symbol"], started.json()["timeframe"]) == ("ETH/USDT:USDT", "4h")
        assert _saved_paper()["timeframe"] == "4h"
    finally:
        app_client.post("/api/paper/stop")
        app_client.post(
            "/api/paper/market",
            params={"symbol": "BTC/USDT:USDT", "timeframe": "15m"},
        )
