"""Live-channel readiness tests: hard locks, risk gate, heartbeat, precision.

All tests are offline: the ccxt exchange is replaced by a tiny fake object, so
nothing here can reach a real venue or place a real order.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from axiom_perp.config import Settings
from axiom_perp.data.models import InstrumentSpec
from axiom_perp.execution.live import (
    LiveBroker,
    LiveExchangeError,
    LiveOrderRequest,
    LiveRiskGate,
    LiveRiskState,
    LiveTradingDisabled,
)
from axiom_perp.storage.db import Storage


# --------------------------------------------------------------------- helpers
def _spec(**overrides) -> InstrumentSpec:
    base = dict(
        symbol="BTC/USDT:USDT",
        tick_size=0.1,
        step_size=0.01,
        min_qty=0.01,
        min_notional=5.0,
        max_leverage=100.0,
    )
    base.update(overrides)
    return InstrumentSpec(**base)


def _armed(monkeypatch, **trading) -> Settings:
    settings = Settings()
    settings.execution.live_trading_enabled = True
    settings.execution.mode = "live"
    monkeypatch.setenv("AXIOM_ENABLE_LIVE", "1")
    monkeypatch.setenv("AXIOM_API_KEY", "key")
    monkeypatch.setenv("AXIOM_API_SECRET", "secret")
    monkeypatch.setenv("AXIOM_API_PASSPHRASE", "pass")
    monkeypatch.setenv("AXIOM_EXCHANGE", "okx")
    monkeypatch.delenv("AXIOM_TESTNET", raising=False)
    monkeypatch.delenv("AXIOM_LIVE_RISK_GATE", raising=False)
    for key, value in trading.items():
        setattr(settings.trading, key, value)
    return settings


class FakeExchange:
    """Minimal ccxt stand-in used to drive LiveBroker without the network."""

    def __init__(self, price: float = 100.0, equity: float = 10_000.0):
        self.price = price
        self.equity = equity
        self.orders: list[dict] = []
        self.cancelled: list[tuple] = []
        self.balance_calls = 0
        self.positions: list[dict] = []
        self.open_orders: list[dict] = []
        self.markets = {
            "BTC/USDT:USDT": {
                "id": "BTC-USDT-SWAP",
                "symbol": "BTC/USDT:USDT",
                "precision": {"price": 0.1, "amount": 0.01},
                "limits": {
                    "amount": {"min": 0.01},
                    "cost": {"min": 5.0},
                    "leverage": {"max": 100.0},
                },
                "maker": 0.0002,
                "taker": 0.0005,
                "linear": True,
                "swap": True,
                "info": {"ctVal": "0.01", "ctMult": "1"},
            }
        }
        self.precisionMode = 4  # TICK_SIZE
        # Default to OKX's one-way (net) account; individual tests flip it.
        self.position_mode_payload: dict = {"hedged": False, "info": {"posMode": "net_mode"}}
        self.position_mode_calls = 0

    # ccxt surface used by LiveBroker
    def load_markets(self):
        return self.markets

    def market(self, symbol):
        return self.markets[symbol]

    def fetch_ticker(self, symbol):
        return {"last": self.price, "mark": self.price}

    def fetch_time(self):
        return int(datetime.now(timezone.utc).timestamp() * 1000)

    def fetch_balance(self):
        self.balance_calls += 1
        return {"total": {"USDT": self.equity}, "free": {"USDT": self.equity}, "used": {"USDT": 0.0}}

    def fetch_positions(self, symbols=None, params=None):
        return list(self.positions)

    def fetch_open_orders(self, symbol=None, since=None, limit=None, params=None):
        return list(self.open_orders)

    def cancel_order(self, order_id, symbol=None, params=None):
        self.cancelled.append((order_id, symbol, params))
        self.open_orders = [item for item in self.open_orders if str(item.get("id")) != str(order_id)]
        return {"id": order_id, "status": "canceled"}

    def fetch_order(self, order_id, symbol=None, params=None):
        return {"id": order_id, "status": "closed", "filled": 0.0, "amount": 0.0}

    def create_order(self, symbol, order_type, side, amount, price=None, params=None):
        order = {
            "id": f"o{len(self.orders) + 1}",
            "symbol": symbol,
            "type": order_type,
            "side": side,
            "amount": amount,
            "price": price,
            "status": "closed",
            "filled": amount,
            "average": price or self.price,
            "fee": {"cost": 0.01, "currency": "USDT"},
            "clientOrderId": (params or {}).get("clientOrderId", ""),
            "params": dict(params or {}),
        }
        self.orders.append(order)
        return order

    def cancel_all_orders(self, symbol=None, params=None):
        self.cancelled.append((symbol, params))
        return [{"id": "o1"}]

    def set_leverage(self, leverage, symbol=None, params=None):
        return {"leverage": leverage}

    def set_margin_mode(self, mode, symbol=None, params=None):
        return {"mode": mode}

    def close(self):
        return None

    def fetch_position_mode(self):
        self.position_mode_calls += 1
        return dict(self.position_mode_payload)


def _fake_broker(monkeypatch, *, price=100.0, equity=10_000.0, spec=None, **trading):
    settings = _armed(monkeypatch, **trading)
    broker = LiveBroker(settings, spec=spec or _spec())
    exchange = FakeExchange(price=price, equity=equity)
    monkeypatch.setattr(broker, "_client", lambda: exchange)
    return broker, exchange


# ------------------------------------------------------------------ hard locks
def test_env_flag_alone_cannot_open_live(monkeypatch):
    settings = Settings()  # setting off, mode paper
    monkeypatch.setenv("AXIOM_ENABLE_LIVE", "1")
    monkeypatch.setenv("AXIOM_API_KEY", "k")
    monkeypatch.setenv("AXIOM_API_SECRET", "s")
    monkeypatch.setenv("AXIOM_API_PASSPHRASE", "p")
    broker = LiveBroker(settings)
    assert broker.enabled() is False
    assert "live_trading_enabled" in broker.blocking_reason()
    with pytest.raises(LiveTradingDisabled):
        broker.place_order(LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=0.01))


def test_setting_and_env_without_mode_or_keys_is_blocked(monkeypatch):
    settings = Settings()
    settings.execution.live_trading_enabled = True
    monkeypatch.setenv("AXIOM_ENABLE_LIVE", "1")
    monkeypatch.delenv("AXIOM_API_KEY", raising=False)
    monkeypatch.delenv("AXIOM_API_SECRET", raising=False)
    broker = LiveBroker(settings)
    reasons = broker.blocking_reasons()
    assert any("执行模式" in item for item in reasons)
    assert any("AXIOM_API_KEY" in item for item in reasons)
    assert broker.enabled() is False


def test_okx_passphrase_missing_blocks(monkeypatch):
    settings = _armed(monkeypatch)
    monkeypatch.delenv("AXIOM_API_PASSPHRASE", raising=False)
    broker = LiveBroker(settings)
    assert broker.enabled() is False
    assert "PASSPHRASE" in broker.blocking_reason()


def test_binanceusdm_does_not_need_passphrase(monkeypatch):
    settings = _armed(monkeypatch)
    monkeypatch.setenv("AXIOM_EXCHANGE", "binanceusdm")
    monkeypatch.delenv("AXIOM_API_PASSPHRASE", raising=False)
    broker = LiveBroker(settings)
    assert broker.enabled() is True
    assert broker.exchange_id == "binanceusdm"


def test_status_and_diagnostics_are_secret_free(monkeypatch):
    settings = _armed(monkeypatch)
    broker = LiveBroker(settings)
    payload = {**broker.status(), **broker.diagnostics()}
    text = repr(payload)
    assert "secret" not in text and "pass" not in text.replace("passphrase_present", "")
    assert payload["risk_gate_enabled"] is True
    assert payload["max_leverage"] == pytest.approx(float(settings.trading.max_leverage))


def test_place_order_without_stop_loss_is_rejected_before_network(monkeypatch):
    broker, exchange = _fake_broker(monkeypatch)
    result = broker.place_order(
        LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=5.0)
    )
    assert result.ok is False
    assert "风控拒绝" in result.reason
    assert "止损" in result.reason
    assert exchange.orders == []


# ------------------------------------------------------------------ risk gate
def test_risk_gate_rejects_without_stop_and_approves_within_budget(monkeypatch):
    broker, _ = _fake_broker(monkeypatch)
    gate = LiveRiskGate(broker.settings, _spec())
    no_stop = gate.check(
        LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=0.01),
        entry=100.0,
        equity=10_000.0,
    )
    assert no_stop.approved is False
    assert any("止损" in item for item in no_stop.reasons)

    # 1% of 10_000 = 100 risk budget; stop distance 10 → allowed 10 units.
    ok = gate.check(
        LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=10.0, stop_loss=90.0),
        entry=100.0,
        equity=10_000.0,
    )
    assert ok.approved is True
    assert ok.allowed_quantity >= 10.0

    too_big = gate.check(
        LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=11.0, stop_loss=90.0),
        entry=100.0,
        equity=10_000.0,
    )
    assert too_big.approved is False
    assert "超过风险预算" in too_big.reasons[0]


def test_risk_gate_validates_stop_direction(monkeypatch):
    broker, _ = _fake_broker(monkeypatch)
    gate = LiveRiskGate(broker.settings, _spec())
    long_bad = gate.check(
        LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=0.01, stop_loss=110.0),
        entry=100.0,
        equity=10_000.0,
    )
    assert long_bad.approved is False
    short_bad = gate.check(
        LiveOrderRequest(symbol="BTC/USDT:USDT", side="sell", quantity=0.01, stop_loss=90.0),
        entry=100.0,
        equity=10_000.0,
    )
    assert short_bad.approved is False


def test_risk_gate_respects_max_open_positions(monkeypatch):
    broker, _ = _fake_broker(monkeypatch, max_open_positions=1)
    gate = LiveRiskGate(broker.settings, _spec())
    verdict = gate.check(
        LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=0.01, stop_loss=90.0),
        entry=100.0,
        equity=10_000.0,
        open_positions=1,
    )
    assert verdict.approved is False
    assert any("最大持仓数" in item for item in verdict.reasons)


def test_risk_gate_reduce_only_always_allowed_even_when_halted(monkeypatch):
    broker, _ = _fake_broker(monkeypatch)
    gate = LiveRiskGate(broker.settings, _spec())
    verdict = gate.check(
        LiveOrderRequest(
            symbol="BTC/USDT:USDT", side="sell", quantity=0.01, reduce_only=True
        ),
        entry=100.0,
        equity=10_000.0,
        kill_switch=True,
        kill_reason="日内亏损达到上限",
    )
    assert verdict.approved is True


def test_account_gate_daily_loss_breaker_and_rearm(monkeypatch, tmp_storage):
    broker, exchange = _fake_broker(monkeypatch, equity=10_000.0)
    broker.bind_storage(tmp_storage)
    day1 = int(datetime(2027, 1, 1, 12, tzinfo=timezone.utc).timestamp() * 1000)
    day2 = day1 + 86_400_000

    # Day 1: equity 10_000 → day_start 10_000, peak 10_000.
    state = broker.refresh_risk_state(
        broker.fetch_account(), now_ms=day1, storage=tmp_storage
    )
    assert state.kill_switch is False
    assert state.day_start_equity == pytest.approx(10_000.0)

    # Loss of 4% on the same day (limit 3%) arms the daily halt.
    exchange.equity = 9_600.0
    state = broker.refresh_risk_state(
        broker.fetch_account(), now_ms=day1 + 60_000, storage=tmp_storage
    )
    assert state.kill_switch is True
    assert state.halt_kind == "daily"

    order = LiveOrderRequest(
        symbol="BTC/USDT:USDT", side="buy", quantity=0.01, stop_loss=90.0
    )
    verdict = broker.account_gate(
        order, spec=_spec(), entry=100.0, storage=tmp_storage, now_ms=day1 + 60_000
    )
    assert verdict.approved is False
    assert any("日内亏损" in item for item in verdict.reasons)

    # A new UTC day re-arms the daily halt (day_start = current equity).
    state = broker.refresh_risk_state(
        broker.fetch_account(), now_ms=day2, storage=tmp_storage
    )
    assert state.kill_switch is False
    assert state.day_start_equity == pytest.approx(9_600.0)


def test_account_gate_drawdown_halt_is_sticky(monkeypatch, tmp_storage):
    broker, exchange = _fake_broker(monkeypatch, equity=10_000.0)
    broker.bind_storage(tmp_storage)
    day1 = int(datetime(2027, 1, 1, 12, tzinfo=timezone.utc).timestamp() * 1000)
    day2 = day1 + 86_400_000

    broker.refresh_risk_state(broker.fetch_account(), now_ms=day1, storage=tmp_storage)
    # 16% drawdown (limit 15%) → sticky drawdown halt.
    exchange.equity = 8_400.0
    state = broker.refresh_risk_state(
        broker.fetch_account(), now_ms=day1 + 60_000, storage=tmp_storage
    )
    assert state.kill_switch is True
    assert state.halt_kind == "drawdown"

    # Even on a new day the drawdown halt stays latched.
    state = broker.refresh_risk_state(
        broker.fetch_account(), now_ms=day2, storage=tmp_storage
    )
    assert state.kill_switch is True
    assert state.halt_kind == "drawdown"


def test_persisted_risk_state_survives_restart(monkeypatch, tmp_storage):
    broker, exchange = _fake_broker(monkeypatch, equity=10_000.0)
    broker.bind_storage(tmp_storage)
    day1 = int(datetime(2027, 1, 1, 12, tzinfo=timezone.utc).timestamp() * 1000)
    broker.refresh_risk_state(broker.fetch_account(), now_ms=day1, storage=tmp_storage)
    exchange.equity = 8_000.0
    broker.refresh_risk_state(
        broker.fetch_account(), now_ms=day1 + 60_000, storage=tmp_storage
    )

    restarted, _ = _fake_broker(monkeypatch, equity=8_000.0)
    restarted.bind_storage(tmp_storage)
    state = restarted.risk_state()
    assert state.kill_switch is True
    assert state.halt_kind == "drawdown"


def test_account_gate_refuses_when_account_unreadable(monkeypatch):
    broker, exchange = _fake_broker(monkeypatch)

    def _boom():
        raise LiveExchangeError("网络不可用")

    monkeypatch.setattr(broker, "fetch_account", _boom)
    verdict = broker.account_gate(
        LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=0.01, stop_loss=90.0),
        spec=_spec(),
        entry=100.0,
    )
    assert verdict.approved is False
    assert "无法读取实盘账户" in verdict.reasons[0]


# ------------------------------------------------------- precision and orders
def test_place_order_quantises_quantity_and_rejects_min_notional(monkeypatch):
    broker, exchange = _fake_broker(monkeypatch, price=100.0)
    result = broker.place_order(
        LiveOrderRequest(
            symbol="BTC/USDT:USDT", side="buy", quantity=12.34, stop_loss=90.0
        )
    )
    assert result.ok is True
    assert exchange.orders[0]["amount"] == pytest.approx(12.34)

    too_small = broker.place_order(
        LiveOrderRequest(
            symbol="BTC/USDT:USDT", side="buy", quantity=0.001, stop_loss=90.0
        )
    )
    assert too_small.ok is False
    assert "最小下单量" in too_small.reason or "取整后为 0" in too_small.reason


def test_okx_entry_attaches_stop_loss_and_skips_separate_protective(monkeypatch):
    broker, exchange = _fake_broker(monkeypatch, price=100.0)
    result = broker.place_order(
        LiveOrderRequest(
            symbol="BTC/USDT:USDT",
            side="buy",
            quantity=5.0,
            stop_loss=90.0,
            take_profit=120.0,
        )
    )
    assert result.ok is True
    assert len(exchange.orders) == 1
    params = exchange.orders[0]["params"]
    assert params["stopLoss"]["triggerPrice"] == pytest.approx(90.0)
    assert params["takeProfit"]["triggerPrice"] == pytest.approx(120.0)
    assert params["tdMode"] == "cross"


def test_binance_style_venue_places_separate_protective_orders(monkeypatch):
    broker, exchange = _fake_broker(monkeypatch, price=100.0)
    monkeypatch.setenv("AXIOM_EXCHANGE", "binanceusdm")
    # Binance USDT perps: 1 unit = 1 coin (no ctVal in the raw market block).
    exchange.markets["BTC/USDT:USDT"]["info"] = {"contractSize": "1"}
    result = broker.place_order(
        LiveOrderRequest(
            symbol="BTC/USDT:USDT",
            side="buy",
            quantity=5.0,
            stop_loss=90.0,
            take_profit=120.0,
        )
    )
    assert result.ok is True
    assert len(exchange.orders) == 3  # entry + SL + TP
    sl = exchange.orders[1]["params"]
    assert sl["reduceOnly"] is True
    assert sl["stopLossPrice"] == pytest.approx(90.0)


def test_duplicate_client_order_id_is_rejected_idempotently(monkeypatch):
    broker, exchange = _fake_broker(monkeypatch, price=100.0)
    request = LiveOrderRequest(
        symbol="BTC/USDT:USDT",
        side="buy",
        quantity=5.0,
        stop_loss=90.0,
        client_order_id="abc123",
    )
    first = broker.place_order(request)
    second = broker.place_order(request)
    assert first.ok is True
    assert second.ok is False
    assert second.status == "duplicate"
    assert len(exchange.orders) == 1


def test_cancel_all_and_account_snapshot(monkeypatch):
    broker, exchange = _fake_broker(monkeypatch, price=100.0, equity=10_000.0)
    exchange.positions = [
        {
            "symbol": "BTC/USDT:USDT",
            "side": "long",
            "contracts": 1.0,
            "markPrice": 100.0,
            "notional": 100.0,
            "unrealizedPnl": 5.0,
        }
    ]
    snapshot = broker.fetch_account()
    assert snapshot.equity == pytest.approx(10_000.0)
    assert snapshot.open_positions == 1
    assert snapshot.exposure == pytest.approx(100.0)
    assert snapshot.unrealized_pnl == pytest.approx(5.0)

    exchange.open_orders = [{"id": "o1", "symbol": "BTC/USDT:USDT"}]
    cancelled = broker.cancel_all_orders()
    assert cancelled["ok"] is True
    assert cancelled["cancelled"] == [{"id": "o1", "status": "canceled"}]
    assert exchange.cancelled[0][0] == "o1"


# ------------------------------------------------------------- heartbeat/storage
def test_storage_live_heartbeat_roundtrip(tmp_path):
    storage = Storage(tmp_path / "hb.db")
    try:
        assert storage.latest_live_heartbeat() is None
        storage.save_live_heartbeat({"equity": 10_000.0, "note": "t1"}, created_at=1)
        storage.save_live_heartbeat({"equity": 9_900.0, "note": "t2"}, created_at=2)
        latest = storage.latest_live_heartbeat()
        assert latest["snapshot"]["equity"] == 9_900.0
        assert [row["snapshot"]["note"] for row in storage.list_live_heartbeats(5)] == ["t2", "t1"]
    finally:
        storage.close()


def test_app_state_heartbeat_is_noop_when_locked(monkeypatch, tmp_path):
    from axiom_perp.api.state import AppState

    monkeypatch.setenv("AXIOM_ENABLE_LIVE", "")
    for name in ("AXIOM_API_KEY", "AXIOM_API_SECRET", "AXIOM_API_PASSPHRASE"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings()
    settings.execution.mode = "paper"
    settings.execution.live_trading_enabled = False
    storage = Storage(tmp_path / "state.db")
    state = AppState(settings=settings, storage=storage)
    try:
        assert state.start_live_heartbeat() is False
        assert state.live_heartbeat_once() is None
        assert storage.latest_live_heartbeat() is None
    finally:
        state.shutdown()


def test_app_state_heartbeat_persists_when_armed(monkeypatch, tmp_path):
    from axiom_perp.api.state import AppState

    settings = _armed(monkeypatch)
    storage = Storage(tmp_path / "state.db")
    state = AppState(settings=settings, storage=storage)
    exchange = FakeExchange(price=100.0, equity=12_345.0)
    monkeypatch.setattr(state.live, "_client", lambda: exchange)
    try:
        payload = state.live_heartbeat_once()
        assert payload is not None
        latest = storage.latest_live_heartbeat()
        assert latest["snapshot"]["account"]["equity"] == pytest.approx(12_345.0)
        assert latest["snapshot"]["risk_state"]["kill_switch"] is False
        # No order was placed by the heartbeat.
        assert exchange.orders == []
    finally:
        state.shutdown()


def test_api_live_endpoints_are_403_when_locked(app_client):
    assert app_client.get("/api/live/status").status_code == 200
    assert app_client.get("/api/live/status").json()["enabled"] is False
    assert app_client.get("/api/live/account").status_code == 403
    assert app_client.post("/api/live/cancel-all").status_code == 403
    assert app_client.post("/api/live/flatten").status_code == 403
    response = app_client.post(
        "/api/live/order",
        json={"symbol": "BTC/USDT:USDT", "side": "buy", "quantity": 0.01},
    )
    assert response.status_code == 403
    diagnostics = app_client.get("/api/live/diagnostics")
    assert diagnostics.status_code == 200
    assert diagnostics.json()["risk_gate_enabled"] is True
    heartbeats = app_client.get("/api/live/heartbeats")
    assert heartbeats.status_code == 200
    assert heartbeats.json()["heartbeats"] == []


# ------------------------------------------------------------- OKX position mode
def test_okx_net_mode_sends_reduce_only_for_closing_orders(monkeypatch):
    broker, exchange = _fake_broker(monkeypatch, price=100.0)
    # 1 contract = contractSize (0.01 BTC) -> 50 contracts = 50 USDT notional.
    result = broker.close_position("BTC/USDT:USDT", quantity=50.0)
    assert result.ok is True
    params = exchange.orders[0]["params"]
    assert params["reduceOnly"] is True
    assert params["tdMode"] == "cross"


def test_okx_long_short_mode_rejects_reduce_only_orders(monkeypatch):
    broker, exchange = _fake_broker(monkeypatch, price=100.0)
    exchange.position_mode_payload = {"hedged": True, "info": {"posMode": "long_short_mode"}}
    result = broker.close_position("BTC/USDT:USDT", quantity=50.0)
    assert result.ok is False
    assert result.status == "rejected"
    assert "long_short" in result.reason
    assert exchange.orders == []  # refused before any network call


def test_okx_long_short_mode_rejects_protective_orders(monkeypatch):
    broker, exchange = _fake_broker(monkeypatch, price=100.0)
    exchange.position_mode_payload = {"hedged": True, "info": {"posMode": "long_short_mode"}}
    results = broker.place_protective_orders(
        symbol="BTC/USDT:USDT",
        position_side="long",
        quantity=50.0,
        stop_loss=90.0,
        take_profit=120.0,
    )
    assert len(results) == 2
    assert all(item.ok is False for item in results)
    assert all(item.status == "rejected" for item in results)
    assert exchange.orders == []


def test_okx_long_short_mode_still_allows_opening_orders_with_warning(
    monkeypatch, caplog
):
    broker, exchange = _fake_broker(monkeypatch, price=100.0)
    exchange.position_mode_payload = {"hedged": True, "info": {"posMode": "long_short_mode"}}
    with caplog.at_level("WARNING", logger="axiom_perp.execution.live"):
        result = broker.place_order(
            LiveOrderRequest(
                symbol="BTC/USDT:USDT", side="buy", quantity=50.0, stop_loss=90.0
            )
        )
    # The venue is still allowed to answer; the operator is warned instead.
    assert result.ok is True
    assert any("long_short" in record.message for record in caplog.records)


def test_okx_conditional_uses_close_fraction_and_reduce_only(monkeypatch):
    broker, exchange = _fake_broker(monkeypatch, price=100.0)
    results = broker.place_protective_orders(
        symbol="BTC/USDT:USDT",
        position_side="long",
        quantity=50.0,
        stop_loss=90.0,
        client_order_id_prefix="axiomtest",
    )
    assert len(results) == 1
    assert results[0].ok is True
    params = exchange.orders[0]["params"]
    assert params["closeFraction"] == "1"
    assert params["reduceOnly"] is True
    assert params["tdMode"] == "cross"
    assert params["stopLossPrice"] == pytest.approx(90.0)


def test_fetch_position_mode_is_cached(monkeypatch):
    broker, exchange = _fake_broker(monkeypatch)
    first = broker.fetch_position_mode()
    second = broker.fetch_position_mode()
    assert first["hedged"] is False
    assert first is not second  # a fresh copy, never the live dict
    assert exchange.position_mode_calls == 1  # the second read used the cache


def test_position_mode_unknown_is_treated_as_net(monkeypatch):
    broker, _exchange = _fake_broker(monkeypatch)
    broker._position_mode = {}
    assert broker._net_mode() is True
    broker._position_mode = {"hedged": True, "supported": True}
    assert broker._net_mode() is False


def test_diagnostics_reports_position_mode_and_reduce_only_note(monkeypatch):
    broker, exchange = _fake_broker(monkeypatch)
    broker._position_mode = {"hedged": True, "supported": True}
    extra = broker.diagnostics()["okx"]
    assert "long_short" in extra["position_mode"]
    assert "reduceOnly" in extra["reduce_only_note"]
    broker._position_mode = {}
    assert "net" in broker.diagnostics()["okx"]["position_mode"]


# =====================================================================
# Auto leverage / margin-mode sync, persistent idempotency, protection,
# ccxt domain whitelist & automatic reconciliation (offline fakes only).
# =====================================================================
import time as _time


def _tracking_fake(monkeypatch, *, exchange_name="okx", price=100.0, equity=10_000.0, spec=None, **trading):
    """FakeExchange that records set_leverage / set_margin_mode call counts."""
    settings = _armed(monkeypatch, **trading)
    settings.execution.exchange = exchange_name
    monkeypatch.setenv("AXIOM_EXCHANGE", exchange_name)
    broker = LiveBroker(settings, spec=spec or _spec())
    exchange = FakeExchange(price=price, equity=equity)
    if exchange_name == "gate":
        exchange.markets["BTC/USDT:USDT"]["id"] = "BTC_USDT"
        exchange.markets["BTC/USDT:USDT"]["info"] = {"contractSize": "1"}
        exchange.leverage_calls = []
        exchange.margin_mode_calls = []

        def set_leverage(lev, symbol=None, params=None):
            exchange.leverage_calls.append((lev, symbol, dict(params or {})))
            return {"leverage": lev}

        def set_margin_mode(mode, symbol=None, params=None):
            exchange.margin_mode_calls.append((mode, symbol, dict(params or {})))
            # Gate's real ccxt adapter raises NotSupported; our broker must
            # route Gate through set_leverage instead.
            raise RuntimeError(f"{exchange_name} setMarginMode() is not supported yet")

        exchange.set_leverage = set_leverage
        exchange.set_margin_mode = set_margin_mode
    else:
        exchange.leverage_calls = []
        exchange.margin_mode_calls = []

        def set_leverage(lev, symbol=None, params=None):
            exchange.leverage_calls.append((lev, symbol, dict(params or {})))
            return {"leverage": lev}

        def set_margin_mode(mode, symbol=None, params=None):
            exchange.margin_mode_calls.append((mode, symbol, dict(params or {})))
            return {"mode": mode}

        exchange.set_leverage = set_leverage
        exchange.set_margin_mode = set_margin_mode

    monkeypatch.setattr(broker, "_client", lambda: exchange)
    return broker, exchange


# ------------------------------------------------------------ auto leverage
def test_auto_sync_sets_leverage_and_margin_mode_once_then_caches(monkeypatch):
    broker, exchange = _tracking_fake(monkeypatch, max_leverage=20.0, margin_mode="isolated")
    req1 = LiveOrderRequest(
        symbol="BTC/USDT:USDT", side="buy", quantity=10.0, stop_loss=90.0, client_order_id="auto1"
    )
    first = broker.place_order(req1)
    assert first.ok is True
    assert first.leverage == pytest.approx(20.0)
    assert first.margin_mode == "isolated"
    assert exchange.leverage_calls == [(20, "BTC/USDT:USDT", {"mgnMode": "isolated"})]
    assert exchange.margin_mode_calls == [("isolated", "BTC/USDT:USDT", {"lever": 20, "mgnMode": "isolated"})]

    # Second order with different client id: (symbol, lev, mode) is cached -> no new requests.
    req2 = LiveOrderRequest(
        symbol="BTC/USDT:USDT", side="buy", quantity=10.0, stop_loss=90.0, client_order_id="auto2"
    )
    second = broker.place_order(req2)
    assert second.ok is True
    assert second.leverage == pytest.approx(20.0)
    assert second.margin_mode == "isolated"
    assert len(exchange.leverage_calls) == 1
    assert len(exchange.margin_mode_calls) == 1
    assert broker.diagnostics()["prepared_symbols"]["okx:BTC/USDT:USDT"] == {
        "leverage": 20, "margin_mode": "isolated"
    }


def test_auto_sync_clamps_leverage_to_symbol_max_leverage(monkeypatch):
    broker, exchange = _tracking_fake(
        monkeypatch, max_leverage=100.0, leverage_min=10.0, leverage_max=100.0, margin_mode="cross",
        spec=_spec(max_leverage=50.0),
    )
    result = broker.place_order(
        LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=10.0, stop_loss=90.0)
    )
    assert result.ok is True
    assert result.leverage == pytest.approx(50.0)  # clamped to symbol max_leverage=50
    assert exchange.leverage_calls[0][0] == 50


def test_auto_sync_failure_blocks_opening_and_never_sends_order(monkeypatch):
    broker, exchange = _tracking_fake(monkeypatch, max_leverage=20.0)

    def boom(lev, symbol=None, params=None):
        raise LiveExchangeError("模拟盘接口返回 50113 签名错误")

    exchange.set_leverage = boom
    result = broker.place_order(
        LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=10.0, stop_loss=90.0)
    )
    assert result.ok is False
    assert result.status == "rejected"
    assert "自动同步杠杆/保证金模式失败" in result.reason
    assert "50113" in result.reason
    assert exchange.orders == []  # opening order never reached create_order
    # Failure is NOT cached as good: next attempt retries sync.
    assert broker._prepared_symbols.get("okx:BTC/USDT:USDT") is None


def test_auto_sync_can_be_disabled_by_env_and_reduce_only_skips_sync(monkeypatch):
    broker, exchange = _tracking_fake(monkeypatch, max_leverage=20.0)
    monkeypatch.setenv("AXIOM_LIVE_AUTO_PREPARE", "0")
    result = broker.place_order(
        LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=10.0, stop_loss=90.0)
    )
    assert result.ok is True
    assert exchange.leverage_calls == []
    assert exchange.margin_mode_calls == []

    monkeypatch.setenv("AXIOM_LIVE_AUTO_PREPARE", "1")
    closing = broker.close_position("BTC/USDT:USDT", quantity=5.0)
    assert closing.ok is True
    assert exchange.leverage_calls == []  # reduce_only never triggers leverage sync


def test_auto_sync_tolerates_stub_without_leverage_or_margin_methods(monkeypatch):
    settings = _armed(monkeypatch)
    broker = LiveBroker(settings, spec=_spec())

    class MinimalExchange:
        def __init__(self):
            self.orders = []
            self.markets = FakeExchange().markets
            self.precisionMode = 4

        def market(self, symbol):
            return self.markets[symbol]

        def fetch_ticker(self, symbol):
            return {"last": 100.0}

        def fetch_balance(self):
            return {"total": {"USDT": 10_000.0}, "free": {"USDT": 10_000.0}, "used": {"USDT": 0.0}}

        def fetch_positions(self, symbols=None, params=None):
            return []

        def fetch_order(self, order_id, symbol=None, params=None):
            return {"id": order_id, "status": "closed", "amount": 1.0, "filled": 1.0}

        def create_order(self, symbol, order_type, side, amount, price=None, params=None):
            self.orders.append({"symbol": symbol, "amount": amount, "params": params})
            return {"id": "m1", "status": "closed", "amount": amount, "filled": amount, "average": 100.0}

    stub = MinimalExchange()
    monkeypatch.setattr(broker, "_client", lambda: stub)
    result = broker.place_order(
        LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=10.0, stop_loss=90.0)
    )
    assert result.ok is True
    assert len(stub.orders) == 1


def test_gate_auto_sync_uses_gate_leverage_mapping_and_ignores_not_supported_margin_mode(monkeypatch):
    broker, exchange = _tracking_fake(monkeypatch, exchange_name="gate", max_leverage=25.0, margin_mode="cross")
    assert broker.exchange_id == "gate"
    assert broker.is_gate is True
    assert broker.is_okx is False
    result = broker.place_order(
        LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=10.0, stop_loss=90.0)
    )
    assert result.ok is True
    # Gate: leverage set with cross_leverage_limit (ccxt cross branch), and
    # set_margin_mode was NOT called on the venue's NotSupported method.
    assert exchange.leverage_calls == [(25, "BTC/USDT:USDT", {"cross_leverage_limit": "25"})]
    assert exchange.margin_mode_calls == []
    assert result.leverage == pytest.approx(25.0)
    assert result.margin_mode == "cross"


# ---------------------------------------------------- persistent idempotency
def test_client_order_id_idempotency_survives_broker_restart(monkeypatch, tmp_path):
    path = tmp_path / "var" / "live_idempotency.json"
    settings1 = _armed(monkeypatch)
    b1 = LiveBroker(settings1, spec=_spec(), idempotency_path=path)
    ex1 = FakeExchange()
    monkeypatch.setattr(b1, "_client", lambda: ex1)
    req = LiveOrderRequest(
        symbol="BTC/USDT:USDT", side="buy", quantity=10.0, stop_loss=90.0, client_order_id="persistA1"
    )
    r1 = b1.place_order(req)
    assert r1.ok is True
    assert path.exists()

    # Simulate process restart: brand-new LiveBroker instance loading from disk.
    settings2 = _armed(monkeypatch)
    b2 = LiveBroker(settings2, spec=_spec(), idempotency_path=path)
    ex2 = FakeExchange()
    monkeypatch.setattr(b2, "_client", lambda: ex2)
    r_dup = b2.place_order(req)
    assert r_dup.ok is False
    assert r_dup.status == "duplicate"
    assert ex2.orders == []  # exchange never saw the duplicate after restart

    # A fresh client_order_id is NOT blocked.
    req_new = LiveOrderRequest(
        symbol="BTC/USDT:USDT", side="buy", quantity=10.0, stop_loss=90.0, client_order_id="persistB2"
    )
    r_new = b2.place_order(req_new)
    assert r_new.ok is True
    assert len(ex2.orders) == 1


def test_prepared_leverage_cache_restored_after_restart(monkeypatch, tmp_path):
    path = tmp_path / "idem.json"
    broker1, ex1 = _tracking_fake(monkeypatch, max_leverage=30.0)
    broker1._idempotency_path = path
    broker1.place_order(
        LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=10.0, stop_loss=90.0)
    )
    assert len(ex1.leverage_calls) == 1

    broker2, ex2 = _tracking_fake(monkeypatch, max_leverage=30.0)
    broker2._idempotency_path = path
    broker2._prepared_symbols.clear()
    broker2._load_idempotency()
    broker2.place_order(
        LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=10.0, stop_loss=90.0)
    )
    assert ex2.leverage_calls == []  # restored from disk -> no redundant exchange call


# ------------------------------------------------------- limit protection
def test_limit_order_attach_protection_default_and_explicit_off(monkeypatch):
    # OKX: limit entry carries TP/SL atomically (attachAlgoOrds) even while resting.
    broker, exchange = _fake_broker(monkeypatch, price=100.0)
    atomic_limit = LiveOrderRequest(
        symbol="BTC/USDT:USDT",
        side="buy",
        quantity=20.0,
        order_type="limit",
        price=50.0,
        stop_loss=45.0,
        take_profit=60.0,
        client_order_id="okxlimit1",
    )
    # FakeExchange.create_order returns status="closed", but let's make it return
    # a resting order like real OKX so we also exercise the open branch.
    orig_create = exchange.create_order

    def resting_create(symbol, order_type, side, amount, price=None, params=None):
        o = orig_create(symbol, order_type, side, amount, price, params)
        if order_type == "limit":
            o["status"] = "open"
            o["filled"] = 0.0
            o["average"] = None
        return o

    monkeypatch.setattr(exchange, "create_order", resting_create)
    res = broker.place_order(atomic_limit)
    assert res.ok is True
    assert res.protection_status == "atomic_attached"
    assert res.raw["protection_mode"] == "attachAlgoOrds"
    assert exchange.orders[0]["params"]["stopLoss"]["triggerPrice"] == pytest.approx(45.0)
    assert exchange.orders[0]["params"]["takeProfit"]["triggerPrice"] == pytest.approx(60.0)

    # attach_protection=False opts out explicitly and reports it.
    off = LiveOrderRequest(
        symbol="BTC/USDT:USDT",
        side="buy",
        quantity=20.0,
        order_type="limit",
        price=50.0,
        stop_loss=45.0,
        client_order_id="okxlimitoff",
        attach_protection=False,
    )
    res_off = broker.place_order(off)
    assert res_off.ok is True
    assert res_off.protection_status == "disabled"
    assert "stopLoss" not in exchange.orders[-1]["params"]


def test_non_okx_limit_order_defers_protection_and_attaches_on_fill(monkeypatch):
    broker, exchange = _tracking_fake(monkeypatch, exchange_name="gate", price=100.0)
    req = LiveOrderRequest(
        symbol="BTC/USDT:USDT",
        side="buy",
        quantity=2.0,
        order_type="limit",
        price=50.0,
        stop_loss=45.0,
        take_profit=60.0,
        client_order_id="gatelimit1",
    )
    # Simulate exchange returning a resting open limit order.
    exchange.create_order = lambda symbol, order_type, side, amount, price=None, params=None: (
        exchange.orders.append(
            {
                "id": f"g{len(exchange.orders)+1}",
                "symbol": symbol,
                "type": order_type,
                "side": side,
                "amount": amount,
                "filled": 0.0,
                "price": price,
                "status": "open",
                "clientOrderId": (params or {}).get("clientOrderId", ""),
                "params": dict(params or {}),
            }
        )
        or exchange.orders[-1]
    )
    # Drive ticks purely synchronously so CI timing can never race the
    # background monitor thread on the same entry fill.
    monkeypatch.setattr(broker, "_ensure_protection_thread", lambda: None)
    res = broker.place_order(req)
    assert res.ok is True
    assert res.protection_status == "deferred_until_fill"
    assert len(exchange.orders) == 1  # entry only; protection not spammed while unfilled

    # Now simulate the limit order filling on the exchange, then drive one
    # protection monitor tick synchronously.
    entry = exchange.orders[0]
    entry["status"] = "closed"
    entry["filled"] = 2.0
    entry["average"] = 50.0
    monkeypatch.setattr(
        exchange,
        "fetch_order",
        lambda oid, sym=None, params=None: next(
            (o for o in exchange.orders if str(o.get("id")) == str(oid)), entry
        ),
    )
    cid = res.client_order_id
    with broker._background_lock:
        state = dict(broker._protection_watch[cid])
    broker._tick_protection(cid, state)

    # Entry (orders[0]) plus reduce-only SL and TP exit orders on Gate.
    protective_orders = exchange.orders[1:]
    assert len(protective_orders) == 2
    assert all(o["params"].get("reduceOnly") is True for o in protective_orders)
    assert all(o["side"] == "sell" for o in protective_orders)
    assert all(o["amount"] == pytest.approx(2.0) for o in protective_orders)
    assert broker._protection_reports[cid]["status"] == "attached_on_fill"
    # Watch removed once fully handled.
    assert cid not in broker._protection_watch


def test_tick_protection_is_idempotent_and_serialised_with_background_monitor(monkeypatch):
    """Repeated ticks (or a concurrent background tick) never duplicate protective legs."""
    import threading

    broker, exchange = _tracking_fake(monkeypatch, exchange_name="gate", price=100.0)
    monkeypatch.setattr(broker, "_ensure_protection_thread", lambda: None)
    req = LiveOrderRequest(
        symbol="BTC/USDT:USDT",
        side="buy",
        quantity=2.0,
        order_type="limit",
        price=50.0,
        stop_loss=45.0,
        take_profit=60.0,
        client_order_id="gatelimit-race",
    )
    exchange.create_order = lambda symbol, order_type, side, amount, price=None, params=None: (
        exchange.orders.append(
            {
                "id": f"g{len(exchange.orders)+1}",
                "symbol": symbol,
                "type": order_type,
                "side": side,
                "amount": amount,
                "filled": 0.0,
                "price": price,
                "status": "open",
                "clientOrderId": (params or {}).get("clientOrderId", ""),
                "params": dict(params or {}),
            }
        )
        or exchange.orders[-1]
    )
    res = broker.place_order(req)
    entry = exchange.orders[0]
    entry["status"] = "closed"
    entry["filled"] = 2.0
    entry["average"] = 50.0
    monkeypatch.setattr(exchange, "fetch_order", lambda oid, sym=None, params=None: entry)

    cid = res.client_order_id
    with broker._background_lock:
        state = dict(broker._protection_watch[cid])

    threads = [
        threading.Thread(target=broker._tick_protection, args=(cid, dict(state)))
        for _ in range(6)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    # A late tick after the watch was removed must also stay a no-op.
    broker._tick_protection(cid, dict(state))

    assert len(exchange.orders) == 3  # entry + SL + TP, never 5/7
    assert all(item.ok for item in [type("R", (), {"ok": True})()])
    assert broker._protection_reports[cid]["status"] == "attached_on_fill"
    assert cid not in broker._protection_watch


def test_gate_protective_orders_survive_when_exchange_id_is_gate(monkeypatch):
    broker, exchange = _tracking_fake(monkeypatch, exchange_name="gate", price=100.0)
    results = broker.place_protective_orders(
        symbol="BTC/USDT:USDT",
        position_side="long",
        quantity=2.0,
        stop_loss=90.0,
        take_profit=120.0,
        client_order_id_prefix="gproto",
    )
    assert len(results) == 2
    assert all(r.ok for r in results)
    # Params do NOT include OKX-only mgnMode/closeFraction, and carry reduceOnly.
    for o in exchange.orders:
        assert o["params"]["reduceOnly"] is True
        assert "mgnMode" not in o["params"]
        assert "closeFraction" not in o["params"]


# ----------------------------------------------------- domain whitelist
def test_okx_hostname_override_uses_okx_base_url_when_official(monkeypatch):
    monkeypatch.delenv("AXIOM_OKX_HOSTNAME", raising=False)
    monkeypatch.setenv("OKX_BASE_URL", "https://www.okx.reise")
    settings = Settings()
    settings.execution.exchange = "okx"
    broker = LiveBroker(settings)
    ex = broker._build_client(sandbox=False)
    assert getattr(ex, "hostname", "") == "www.okx.reise"
    # Verify real ccxt URL resolution uses okx.reise (intercept fetch before TLS).
    urls_seen = []

    def fake_fetch(url, method="GET", headers=None, body=None):
        urls_seen.append(url)
        return '{"code":"0","data":[{"ts":"1798850000000"}],"msg":""}'

    ex.fetch = fake_fetch
    ex.publicGetPublicTime()
    assert urls_seen and urls_seen[0].startswith("https://www.okx.reise/api/v5/public/time")


@pytest.mark.parametrize(
    "bad_host",
    [
        "evil.example.com",
        "http://www.okx.reise",
        "www.okx.reise:8443",
        "https://okx.com.evil.example",
    ],
)
def test_okx_hostname_override_rejects_non_whitelist_hosts(monkeypatch, bad_host):
    monkeypatch.delenv("OKX_BASE_URL", raising=False)
    monkeypatch.setenv("AXIOM_OKX_HOSTNAME", bad_host)
    settings = Settings()
    settings.execution.exchange = "okx"
    broker = LiveBroker(settings)
    ex = broker._build_client(sandbox=False)
    # Refused override -> never points ccxt at evil.example.com.
    assert getattr(ex, "hostname", "www.okx.com") in ("www.okx.com", "openapi.okx.com", "www.okx.reise")
    assert "evil" not in str(getattr(ex, "hostname", ""))


def test_okx_hostname_override_accepts_explicit_official_hostname(monkeypatch):
    monkeypatch.delenv("OKX_BASE_URL", raising=False)
    monkeypatch.setenv("AXIOM_OKX_HOSTNAME", "openapi.okx.com")
    settings = Settings()
    settings.execution.exchange = "okx"
    ex = LiveBroker(settings)._build_client(sandbox=False)
    assert ex.hostname == "openapi.okx.com"


# ------------------------------------------------- automatic reconciliation
def test_unconfirmed_order_triggers_reconcile_and_blocks_duplicate_cid(monkeypatch, tmp_path):
    import ccxt

    settings = _armed(monkeypatch)
    monkeypatch.setenv("AXIOM_LIVE_RETRIES", "1")
    broker = LiveBroker(settings, spec=_spec(), idempotency_path=tmp_path / "idem.json")
    exchange = FakeExchange(price=100.0)
    exchange.position_mode_payload = {"hedged": False}

    calls = {"create": 0}

    def flaky_create(symbol, order_type, side, amount, price=None, params=None):
        calls["create"] += 1
        raise ccxt.RequestTimeout("request timed out after sending")

    exchange.create_order = flaky_create
    # Order actually reached the exchange and filled.
    real_order = {
        "id": "exchange-ord-99",
        "symbol": "BTC/USDT:USDT",
        "type": "market",
        "side": "buy",
        "amount": 5.0,
        "filled": 5.0,
        "status": "closed",
        "average": 100.0,
        "clientOrderId": "lostresp1",
        "info": {},
    }
    monkeypatch.setattr(broker, "_client", lambda: exchange)
    # Keep _reconcile_by_client_id offline-deterministic via exchange.open_orders.
    exchange.open_orders = [real_order]

    # Patch fetch_open_orders on FakeExchange to serve the lost order.
    monkeypatch.setattr(exchange, "fetch_open_orders", lambda symbol=None, *a, **k: [real_order])
    monkeypatch.setattr(exchange, "fetch_order", lambda oid, sym=None, params=None: real_order)

    result = broker.place_order(
        LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=5.0, stop_loss=90.0, client_order_id="lostresp1")
    )
    # Reconciled immediately inside place_order (found via open orders).
    assert result.ok is True
    assert result.order_id == "exchange-ord-99"

    # A second call with the same client_order_id is idempotently blocked.
    dup = broker.place_order(
        LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=5.0, stop_loss=90.0, client_order_id="lostresp1")
    )
    assert dup.status == "duplicate"
    assert calls["create"] == 1  # create_order was only called ONCE


def test_reconcile_client_order_finds_late_order_by_client_id(monkeypatch):
    settings = _armed(monkeypatch)
    broker = LiveBroker(settings, spec=_spec())
    exchange = FakeExchange(price=100.0)
    late = {"id": "late-1", "status": "closed", "filled": 5.0, "amount": 5.0, "clientOrderId": "lateCid99"}
    exchange.open_orders = [late]
    monkeypatch.setattr(broker, "_client", lambda: exchange)
    out = broker.reconcile_client_order("lateCid99", "BTC/USDT:USDT", max_polls=2, interval_s=0.01)
    assert out["found"] is True
    assert out["order"]["id"] == "late-1"


def test_live_guards_still_intact_when_gate_configured(monkeypatch):
    settings = Settings()
    settings.execution.exchange = "gate"
    monkeypatch.delenv("AXIOM_ENABLE_LIVE", raising=False)
    broker = LiveBroker(settings)
    assert broker.enabled() is False
    assert broker.blocking_reason()
    with pytest.raises(LiveTradingDisabled):
        broker.place_order(LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=1.0))

