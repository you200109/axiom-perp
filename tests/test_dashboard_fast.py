"""Tests for fresh-compute quote/dashboard endpoints, concurrent micro cards and settings consistency."""

from __future__ import annotations

import json
import threading
import time

import pytest

import axiom_perp.config as config_module


# ------------------------------------------------------------------- /api/quote
def test_quote_endpoint_computes_fresh_on_every_call(app_client, monkeypatch):
    runtime = app_client.app.state.runtime
    calls: dict[str, list[str]] = {"ticker": [], "forming_bar": []}
    real_ticker = runtime.data.ticker
    real_forming = runtime.data.forming_bar

    def counting_ticker(symbol):
        calls["ticker"].append(threading.current_thread().name)
        return real_ticker(symbol)

    def counting_forming(symbol, timeframe):
        calls["forming_bar"].append(threading.current_thread().name)
        return real_forming(symbol, timeframe)

    monkeypatch.setattr(runtime.data, "ticker", counting_ticker)
    monkeypatch.setattr(runtime.data, "forming_bar", counting_forming)

    params = {"symbol": "BTC/USDT:USDT", "timeframe": "15m"}
    required = {
        "price",
        "mark_price",
        "change_pct",
        "high_24h",
        "low_24h",
        "volume_24h",
        "funding_rate",
        "forming_bar",
        "last_closed_bar",
        "candles",
        "ts",
        "stale",
        "source",
    }
    for expected in (1, 2):
        response = app_client.get("/api/quote", params=params)
        assert response.status_code == 200
        body = response.json()
        assert required <= set(body)
        assert body["symbol"] == "BTC/USDT:USDT"
        assert body["timeframe"] == "15m"
        assert body["price"] > 0
        assert isinstance(body["ts"], int)
        assert body["source"] == "synthetic"
        assert body["stale"] is False
        # No response cache: every call really asks the data layer for a fresh
        # ticker and forming bar (submitted concurrently on the I/O pool).
        assert len(calls["ticker"]) == expected
        assert len(calls["forming_bar"]) == expected
    assert all(name.startswith("axiom-io") for name in calls["ticker"] + calls["forming_bar"])


def test_quote_endpoint_uses_forming_bar_without_smc_engine(app_client, monkeypatch):
    runtime = app_client.app.state.runtime

    import axiom_perp.api.state as state_module

    def _boom(*args, **kwargs):  # pragma: no cover - must never be called by /api/quote
        raise AssertionError("SMCEngine must not run inside /api/quote")

    monkeypatch.setattr(state_module, "SMCEngine", _boom)
    monkeypatch.setattr(
        runtime.data,
        "forming_bar",
        lambda symbol, timeframe: [1_700_000_000_000, 100.0, 105.0, 99.0, 104.0, 12.5],
    )
    monkeypatch.setattr(
        runtime.data,
        "ticker",
        lambda symbol: {
            "last": 104.0,
            "mark_price": 103.9,
            "change_percentage": 1.25,
            "high_24h": 110.0,
            "low_24h": 95.0,
            "volume_24h": 123_456.0,
            "funding_rate": 0.0001,
        },
    )
    body = app_client.get("/api/quote", params={"symbol": "BTC/USDT:USDT", "timeframe": "15m"}).json()
    assert body["price"] == 104.0
    assert body["mark_price"] == 103.9
    assert body["change_pct"] == pytest.approx(1.25)
    assert body["forming_bar"] == [1_700_000_000_000, 100.0, 105.0, 99.0, 104.0, 12.5]
    assert body["stale"] is False


# ----------------------------------------------------------------- /api/dashboard
def test_dashboard_recomputes_every_call(app_client, monkeypatch):
    import axiom_perp.api.state as state_module

    runtime = app_client.app.state.runtime
    real_engine = state_module.SMCEngine
    engine_calls = {"run": 0}

    class _CountingEngine(real_engine):
        def run(self, *args, **kwargs):
            engine_calls["run"] += 1
            return super().run(*args, **kwargs)

    monkeypatch.setattr(state_module, "SMCEngine", _CountingEngine)

    candle_calls: list[tuple[int, bool]] = []
    real_candles = runtime.data.candles

    def counting_candles(symbol, timeframe, limit=500, force=False):
        candle_calls.append((int(limit), bool(force)))
        return real_candles(symbol, timeframe, limit, force)

    monkeypatch.setattr(runtime.data, "candles", counting_candles)

    params = {"symbol": "BTC/USDT:USDT", "timeframe": "15m"}
    for expected in (1, 2, 3):
        response = app_client.get("/api/dashboard", params=params)
        assert response.status_code == 200
        body = response.json()
        assert body["candles"][-1][4] > 0
        assert len(body["closed_candles"]) == 720
        assert {"swings", "structure", "fvgs", "order_blocks", "liquidity", "ote"} <= set(
            body["overlays"]
        )
        assert isinstance(body["signals"], list)
        assert body["stats"]["timeframe"] == "15m"
        assert "micro_source" in body and "micro_sources" in body
        for key in ("orderbook", "gex", "footprint", "derivatives"):
            card = body[key]
            assert isinstance(card, dict)
            assert "available" in card
            assert card.get("stale") is not True
            assert card.get("pending") is not True
        # No dashboard TTL cache: every call runs the engine once and forces
        # exactly one fresh 720-bar candle fetch.
        assert engine_calls["run"] == expected
        forced = [limit for limit, force in candle_calls if force]
        assert forced.count(720) == expected


def test_micro_cards_fetch_fresh_concurrently(app_client, monkeypatch):
    runtime = app_client.app.state.runtime
    calls = {"n": 0}
    threads: list[str] = []
    lock = threading.Lock()

    def _slow_card(kind, symbol, timeframe, exchange):
        with lock:
            calls["n"] += 1
            threads.append(threading.current_thread().name)
        time.sleep(0.2)
        return {
            "available": True,
            "source": "fake-gate",
            "micro_source": "fake-gate",
            "kind": kind,
            "symbol": symbol,
        }

    monkeypatch.setattr(runtime, "_fetch_micro_card", _slow_card)
    order = ["orderbook", "gex", "footprint", "derivatives"]
    for expected_round, expected_calls in ((1, 4), (2, 8)):
        t0 = time.perf_counter()
        cards = runtime.micro_cards_snapshot("BTC/USDT:USDT", "15m")
        elapsed = time.perf_counter() - t0
        assert list(cards.keys()) == order
        # No TTL cache: every call fetches all four cards again.
        assert calls["n"] == expected_calls
        # Concurrent: wall time ≈ one card (0.2s), not the sum (0.8s).
        assert elapsed < 0.65, f"micro cards ran serially: {elapsed:.2f}s"
        assert all(card["available"] for card in cards.values())
        assert all(card.get("stale") is not True and card.get("pending") is not True for card in cards.values())
    assert len(set(threads)) == 4  # four pool threads worked in parallel


# ------------------------------------------------------- update_settings consistency
def test_update_settings_aligns_target_rr_when_min_rr_exceeds_it(app_client):
    # Current defaults: min_rr=1.8, target_rr=2.5. Patch min_rr=4.5 > target_rr.
    response = app_client.put("/api/settings", json={"strategy": {"min_rr": 4.5}})
    assert response.status_code == 200
    body = response.json()
    assert body["strategy"]["min_rr"] == 4.5
    assert body["strategy"]["target_rr"] == 4.5  # auto-aligned

    # Both supplied in patch and inconsistent -> target_rr raised.
    response2 = app_client.put(
        "/api/settings", json={"strategy": {"min_rr": 6.0, "target_rr": 2.2}}
    )
    assert response2.status_code == 200
    assert response2.json()["strategy"]["target_rr"] == 6.0
    assert response2.json()["strategy"]["min_rr"] == 6.0

    # Persisted file on disk (tmp settings.json, NOT config/settings.json) is consistent.
    saved = json.loads((app_client.app.state.runtime.settings and config_module.USER_CONFIG_PATH).read_text(encoding="utf-8"))
    assert saved["strategy"]["min_rr"] == 6.0
    assert saved["strategy"]["target_rr"] == 6.0

    # Existing config/settings.json in the repo must not have been touched by tests.
    repo_settings = config_module.PROJECT_ROOT / "config" / "settings.json"
    assert config_module.USER_CONFIG_PATH != repo_settings

    # Restore sensible defaults.
    reset = app_client.put("/api/settings", json={"strategy": {"min_rr": 1.8, "target_rr": 2.5}})
    assert reset.status_code == 200
    assert reset.json()["strategy"]["target_rr"] == 2.5


def test_update_settings_raises_target_rr_when_only_target_rr_lowered(app_client):
    # Lower target_rr below current min_rr -> auto-raise target_rr to min_rr.
    app_client.put("/api/settings", json={"strategy": {"min_rr": 2.0, "target_rr": 3.0}})
    response = app_client.put("/api/settings", json={"strategy": {"target_rr": 1.2}})
    assert response.status_code == 200
    body = response.json()
    assert body["strategy"]["min_rr"] == 2.0
    assert body["strategy"]["target_rr"] == 2.0
    app_client.put("/api/settings", json={"strategy": {"min_rr": 1.8, "target_rr": 2.5}})


def test_min_confidence_still_validated(app_client):
    bad = app_client.put("/api/settings", json={"strategy": {"min_confidence": 140}})
    assert bad.status_code == 400
    assert "设置校验失败" in bad.json()["detail"]
    bad2 = app_client.put("/api/settings", json={"strategy": {"min_confidence": -1}})
    assert bad2.status_code == 400
    ok = app_client.put("/api/settings", json={"strategy": {"min_confidence": 60}})
    assert ok.status_code == 200
    assert ok.json()["strategy"]["min_confidence"] == 60.0


# --------------------------------------------------------------- reload_settings
def test_reload_settings_calls_data_reconfigure(app_client, monkeypatch):
    runtime = app_client.app.state.runtime
    real_load = config_module.load_settings
    calls = []

    new_settings = runtime.settings.model_copy(deep=True)
    new_settings.data.provider = "gate"
    new_settings.execution.exchange = "gate"

    monkeypatch.setattr("axiom_perp.api.state.load_settings", lambda *a, **k: new_settings)
    real_reconfigure = runtime.data.reconfigure

    def _spy_reconfigure(s):
        calls.append(s)
        real_reconfigure(s)

    monkeypatch.setattr(runtime.data, "reconfigure", _spy_reconfigure)

    returned = runtime.reload_settings()
    assert returned is new_settings
    assert calls == [new_settings]
    assert runtime.data.settings is new_settings
    _ = real_load


def test_update_settings_rebuilds_provider_chain_when_data_provider_changes(app_client):
    runtime = app_client.app.state.runtime
    old_provider = runtime.data.provider
    assert runtime.data.provider.requested == "synthetic"

    # Switch provider to "gate" via update_settings: save_settings writes tmp
    # settings.json, reload_settings -> data.reconfigure rebuilds ResilientProvider.
    updated = runtime.update_settings({"data": {"provider": "gate"}, "execution": {"exchange": "gate"}})
    assert updated.data.provider == "gate"
    assert runtime.data.provider is not old_provider
    assert runtime.data.provider.requested == "gate"
    assert runtime.data.provider.exchange_id == "gate"

    # Switch back to synthetic to leave state clean for subsequent requests.
    runtime.update_settings({"data": {"provider": "synthetic"}})
    assert runtime.data.provider.requested == "synthetic"


def test_live_safety_locks_untouched_by_settings_update(app_client, monkeypatch):
    monkeypatch.setenv("AXIOM_ENABLE_LIVE", "")
    response = app_client.put("/api/settings", json={"execution": {"live_trading_enabled": True}})
    assert response.status_code == 200
    # Even with live_trading_enabled=true in settings, AXIOM_ENABLE_LIVE="" keeps live locked.
    live_status = app_client.get("/api/live/status").json()
    assert live_status["enabled"] is False
    assert live_status["env_enabled"] is False
    app_client.put("/api/settings", json={"execution": {"live_trading_enabled": False, "mode": "paper"}})
