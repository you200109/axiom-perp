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
