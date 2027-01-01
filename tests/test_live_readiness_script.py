"""Tests for scripts/live_readiness_check.py and the sandbox rehearsal path.

Everything here is offline: the exchange is a fake object, so the script's
checklist logic is exercised without touching any venue.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from axiom_perp.config import Settings
from axiom_perp.data.models import InstrumentSpec
from axiom_perp.execution.live import (
    LiveBroker,
    LiveOrderRequest,
    LiveTradingDisabled,
)

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "live_readiness_check.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("live_readiness_check", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module  # dataclass string annotations need this (py3.13)
    spec.loader.exec_module(module)
    return module


def _spec() -> InstrumentSpec:
    return InstrumentSpec(
        symbol="BTC/USDT:USDT",
        tick_size=0.1,
        step_size=0.01,
        min_qty=0.01,
        min_notional=5.0,
        max_leverage=100.0,
    )


class FakeExchange:
    """ccxt stand-in for the rehearsal script (no network)."""

    def __init__(self, price: float = 100.0, equity: float = 10_000.0):
        self.price = price
        self.equity = equity
        self.orders: list[dict] = []
        self.open_orders: list[dict] = []
        self.cancelled: list[str] = []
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
        self.permissions = {"perm": "read_only", "posMode": "net_mode", "acctLv": "2"}

    def load_markets(self):
        return self.markets

    def market(self, symbol):
        return self.markets[symbol]

    def fetch_ticker(self, symbol):
        return {"last": self.price, "mark": self.price}

    def fetch_time(self):
        return int(datetime.now(timezone.utc).timestamp() * 1000)

    def fetch_balance(self):
        return {"total": {"USDT": self.equity}, "free": {"USDT": self.equity}, "used": {"USDT": 0.0}}

    def fetch_positions(self, symbols=None, params=None):
        return []

    def fetch_open_orders(self, symbol=None, since=None, limit=None, params=None):
        return list(self.open_orders)

    def fetch_order(self, order_id, symbol=None, params=None):
        for order in self.orders:
            if order["id"] == order_id:
                return dict(order)
        return {"id": order_id, "status": "unknown"}

    def fetch_accounts(self, params=None):
        return [{"id": "1", "info": dict(self.permissions)}]

    def create_order(self, symbol, order_type, side, amount, price=None, params=None):
        order = {
            "id": f"o{len(self.orders) + 1}",
            "symbol": symbol,
            "type": order_type,
            "side": side,
            "amount": amount,
            "price": price,
            "status": "open",
            "filled": 0.0,
            "clientOrderId": (params or {}).get("clientOrderId", ""),
            "params": dict(params or {}),
        }
        self.orders.append(order)
        self.open_orders.append(order)
        return order

    def cancel_order(self, order_id, symbol=None, params=None):
        self.cancelled.append(order_id)
        for order in self.orders:
            if order["id"] == order_id:
                order["status"] = "canceled"
        self.open_orders = [item for item in self.open_orders if item["id"] != order_id]
        return {"id": order_id, "status": "canceled"}

    def close(self):
        return None


def _fake(monkeypatch):
    settings = Settings()
    settings.execution.mode = "paper"
    settings.execution.live_trading_enabled = False
    monkeypatch.setenv("AXIOM_EXCHANGE", "okx")
    monkeypatch.setenv("AXIOM_TESTNET", "1")
    monkeypatch.setenv("AXIOM_API_KEY", "k")
    monkeypatch.setenv("AXIOM_API_SECRET", "s")
    monkeypatch.setenv("AXIOM_API_PASSPHRASE", "p")
    broker = LiveBroker(settings, spec=_spec())
    exchange = FakeExchange()
    monkeypatch.setattr(broker, "build_readonly_client", lambda sandbox=None: exchange)
    return broker, exchange


# ----------------------------------------------------------- rehearsal gating
def test_rehearse_order_refuses_without_testnet(monkeypatch):
    settings = Settings()
    monkeypatch.setenv("AXIOM_TESTNET", "0")
    broker = LiveBroker(settings, spec=_spec())
    exchange = FakeExchange()
    broker._exchange = exchange
    with pytest.raises(LiveTradingDisabled):
        broker.rehearse_order(
            LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=0.01, order_type="limit", price=1.0)
        )
    assert exchange.orders == []


def test_rehearse_order_places_on_sandbox_without_live_switches(monkeypatch):
    settings = Settings()
    settings.execution.mode = "paper"
    settings.execution.live_trading_enabled = False
    monkeypatch.delenv("AXIOM_ENABLE_LIVE", raising=False)
    monkeypatch.setenv("AXIOM_TESTNET", "1")
    monkeypatch.setenv("AXIOM_EXCHANGE", "okx")
    broker = LiveBroker(settings, spec=_spec())
    exchange = FakeExchange()
    broker._exchange = exchange
    result = broker.rehearse_order(
        LiveOrderRequest(
            symbol="BTC/USDT:USDT",
            side="buy",
            quantity=1.0,
            order_type="limit",
            price=1000.0,
            strategy="test",
        ),
        use_risk_gate=False,
    )
    assert result.ok is True
    assert result.order_id == "o1"
    assert len(exchange.orders) == 1
    assert broker.enabled() is False  # the live switches were never touched


def test_build_readonly_client_does_not_need_live_switches(monkeypatch):
    settings = Settings()
    monkeypatch.delenv("AXIOM_ENABLE_LIVE", raising=False)
    monkeypatch.setenv("AXIOM_TESTNET", "1")
    monkeypatch.setenv("AXIOM_EXCHANGE", "okx")
    monkeypatch.setenv("AXIOM_API_KEY", "k")
    monkeypatch.setenv("AXIOM_API_SECRET", "s")
    monkeypatch.setenv("AXIOM_API_PASSPHRASE", "p")
    broker = LiveBroker(settings, spec=_spec())
    client = broker.build_readonly_client(sandbox=True)
    assert client is not None
    assert broker.enabled() is False


# -------------------------------------------------------------- script checks
def test_script_dry_run_without_keys_is_skipped(monkeypatch, tmp_path):
    module = _load_script()
    for name in (
        "AXIOM_API_KEY",
        "AXIOM_API_SECRET",
        "AXIOM_API_PASSPHRASE",
        "AXIOM_ENABLE_LIVE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AXIOM_TESTNET", "1")
    monkeypatch.setenv("AXIOM_EXCHANGE", "okx")
    exchange = FakeExchange()

    def fake_readonly(self, sandbox=None):
        return exchange

    monkeypatch.setattr("axiom_perp.execution.live.LiveBroker.build_readonly_client", fake_readonly)
    out = tmp_path / "checklist.json"
    code = module.main(["--json", str(out)])
    assert code == 0
    payload = module.json.loads(out.read_text(encoding="utf-8"))
    by_name = {item["name"]: item for item in payload["checks"]}
    assert by_name["1. 硬锁状态"]["data"]["enabled"] is False
    assert by_name["2. 密钥是否配置"]["status"] == "skip"
    assert by_name["3. 连通性"]["status"] == "pass"
    assert by_name["4. 时间同步"]["status"] == "pass"
    assert by_name["5. 合约规格"]["status"] == "pass"
    assert by_name["6. 私有只读"]["status"] == "skip"
    assert by_name["9. 测试网演练"]["status"] == "skip"
    assert exchange.orders == []  # dry-run never sends an order


def test_script_dry_run_with_readonly_key_reports_no_trade_permission(monkeypatch):
    module = _load_script()
    monkeypatch.setenv("AXIOM_EXCHANGE", "okx")
    monkeypatch.setenv("AXIOM_TESTNET", "1")
    monkeypatch.setenv("AXIOM_API_KEY", "k")
    monkeypatch.setenv("AXIOM_API_SECRET", "s")
    monkeypatch.setenv("AXIOM_API_PASSPHRASE", "p")
    monkeypatch.delenv("AXIOM_ENABLE_LIVE", raising=False)
    exchange = FakeExchange()
    exchange.permissions = {"perm": "read_only", "posMode": "net_mode", "acctLv": "2"}
    monkeypatch.setattr(
        "axiom_perp.execution.live.LiveBroker.build_readonly_client",
        lambda self, sandbox=None: exchange,
    )
    report = module.run_checks("BTC/USDT:USDT", rehearse=False, exchange=None)
    by_name = {item["name"]: item for item in report["checks"]}
    assert by_name["6. 私有只读"]["status"] == "pass"
    permission = by_name["7. 权限核验"]
    assert permission["status"] == "pass"
    assert permission["data"]["can_trade"] is False
    assert "只读" in permission["detail"]
    assert exchange.orders == []


def test_script_rehearsal_places_and_cancels_testnet_order(monkeypatch):
    module = _load_script()
    monkeypatch.setenv("AXIOM_EXCHANGE", "okx")
    monkeypatch.setenv("AXIOM_TESTNET", "1")
    monkeypatch.setenv("AXIOM_API_KEY", "k")
    monkeypatch.setenv("AXIOM_API_SECRET", "s")
    monkeypatch.setenv("AXIOM_API_PASSPHRASE", "p")
    monkeypatch.delenv("AXIOM_ENABLE_LIVE", raising=False)
    exchange = FakeExchange()
    monkeypatch.setattr(
        "axiom_perp.execution.live.LiveBroker.build_readonly_client",
        lambda self, sandbox=None: exchange,
    )
    report = module.run_checks("BTC/USDT:USDT", rehearse=True, exchange=None)
    by_name = {item["name"]: item for item in report["checks"]}
    rehearsal = by_name["9. 测试网演练"]
    assert rehearsal["status"] == "pass", rehearsal["detail"]
    assert rehearsal["data"]["visible_in_open_orders"] is True
    assert rehearsal["data"]["still_open"] is False
    assert len(exchange.orders) == 1
    assert exchange.orders[0]["type"] == "limit"
    assert exchange.cancelled == [exchange.orders[0]["id"]]
    assert by_name["1. 硬锁状态"]["data"]["enabled"] is False
