"""Tests for fast quote/dashboard endpoints, micro caches and settings consistency."""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import axiom_perp.config as config_module
from axiom_perp.data.gate_micro import GateMicroError


# ------------------------------------------------------------------- /api/quote
def test_quote_endpoint_fields_and_cache_speed(app_client):
    t0 = time.perf_counter()
    first = app_client.get("/api/quote", params={"symbol": "BTC/USDT:USDT", "timeframe": "15m"})
    cold_ms = (time.perf_counter() - t0) * 1000.0
    assert first.status_code == 200
    body = first.json()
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
        "source",
    }
    assert required <= set(body)
    assert body["symbol"] == "BTC/USDT:USDT"
    assert body["timeframe"] == "15m"
    assert body["price"] > 0
    assert isinstance(body["ts"], int)
    assert body["source"] == "synthetic"

    t1 = time.perf_counter()
    second = app_client.get("/api/quote", params={"symbol": "BTC/USDT:USDT", "timeframe": "15m"})
    warm_ms = (time.perf_counter() - t1) * 1000.0
    assert second.status_code == 200
    assert warm_ms < 100.0, f"cached /api/quote took {warm_ms:.1f}ms (cold {cold_ms:.1f}ms)"


def test_quote_endpoint_uses_forming_bar_without_smc_engine(app_client, monkeypatch):
    runtime = app_client.app.state.runtime
    runtime.clear_response_caches()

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


# ----------------------------------------------------------------- /api/dashboard
def test_dashboard_caches_smc_structure_and_returns_fast(app_client, monkeypatch):
    import axiom_perp.api.state as state_module

    runtime = app_client.app.state.runtime
    runtime.invalidate_dashboard_cache()
    real_engine = state_module.SMCEngine
    calls = {"n": 0}

    class _CountingEngine(real_engine):
        def run(self, *args, **kwargs):
            calls["n"] += 1
            return super().run(*args, **kwargs)

    monkeypatch.setattr(state_module, "SMCEngine", _CountingEngine)
    first = app_client.get("/api/dashboard", params={"symbol": "BTC/USDT:USDT", "timeframe": "15m"})
    assert first.status_code == 200

    times = []
    for _ in range(5):
        t0 = time.perf_counter()
        resp = app_client.get("/api/dashboard", params={"symbol": "BTC/USDT:USDT", "timeframe": "15m"})
        times.append((time.perf_counter() - t0) * 1000.0)
        assert resp.status_code == 200
        body = resp.json()
        assert body["candles"][-1][4] > 0
        assert body["orderbook"] is not None
        assert body["footprint"] is not None
        assert body["gex"] is not None
        assert "micro_source" in body

    assert calls["n"] == 1, f"SMC engine ran {calls['n']} times inside the 4s dashboard TTL"
    assert max(times) < 200.0, f"warm dashboard latencies: {times}"


def test_micro_cards_background_prefetch_never_blocks_request(app_client, monkeypatch):
    runtime = app_client.app.state.runtime
    release = __import__("threading").Event()
    calls = {"n": 0}

    def _slow_card(kind, symbol, timeframe, exchange):
        calls["n"] += 1
        release.wait(timeout=5.0)
        return {
            "available": True,
            "source": "fake-gate",
            "micro_source": "fake-gate",
            "kind": kind,
            "symbol": symbol,
        }

    monkeypatch.setattr(runtime, "_fetch_micro_card", _slow_card)
    with runtime._cache_lock:
        runtime._micro_cache.clear()
        runtime._micro_inflight.clear()

    # Cold cache: placeholders are returned within the 1.2s budget while
    # background threads keep running; request thread never waits 5s.
    t0 = time.perf_counter()
    cards = runtime.micro_cards_snapshot("BTC/USDT:USDT", "15m")
    cold_ms = (time.perf_counter() - t0) * 1000.0
    assert cold_ms < 1_800.0, f"cold micro_cards_snapshot blocked {cold_ms:.0f}ms"
    assert set(cards) == {"orderbook", "gex", "footprint", "derivatives"}

    # Let the background fetch finish and populate cache.
    release.set()
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        cards = runtime.micro_cards_snapshot("BTC/USDT:USDT", "15m")
        if all(card.get("available") for card in cards.values()):
            break
        time.sleep(0.05)
    assert all(card.get("available") for card in cards.values())

    # Expire all TTLs -> stale cached values return immediately while refreshing in background.
    monkeypatch.setattr("axiom_perp.api.state.MICRO_TTLS", {k: 0.0 for k in ("orderbook", "footprint", "gex", "derivatives")})
    release.clear()
    t1 = time.perf_counter()
    stale = runtime.micro_cards_snapshot("BTC/USDT:USDT", "15m")
    stale_ms = (time.perf_counter() - t1) * 1000.0
    release.set()
    assert stale_ms < 100.0, f"stale micro_cards_snapshot took {stale_ms:.1f}ms"
    assert all(card.get("stale") is True and card.get("available") for card in stale.values())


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
def test_reload_settings_calls_data_reconfigure_and_clears_caches(app_client, monkeypatch):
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
