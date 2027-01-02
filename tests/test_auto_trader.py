"""Tests for the resident AutoTrader scheduler and /api/autotrade.

All tests are offline and never touch real exchange clients or credentials.
"""

from __future__ import annotations

import types
from unittest.mock import MagicMock

import pandas as pd
import pytest

from axiom_perp.analysis.engine import Analysis
from axiom_perp.analysis.models import Signal
from axiom_perp.config import Settings
from axiom_perp.execution.auto_trader import AutoTrader, make_client_order_id
from axiom_perp.execution.desk import PaperDesk
from axiom_perp.execution.live import LiveOrderResult, LiveRiskVerdict
from axiom_perp.utils import utc_now_ms


def _bar_frame(bar_ts: int, close: float = 50_000.0) -> pd.DataFrame:
    rows = []
    for i in range(200):
        ts = bar_ts - (199 - i) * 900_000
        rows.append(
            {
                "ts": ts,
                "open": close - 20.0,
                "high": close + 120.0,
                "low": close - 120.0,
                "close": close,
                "volume": 100.0,
            }
        )
    return pd.DataFrame(rows)


def _signal(bar_ts: int, *, side: str = "long", strategy: str = "ifvg", confidence: float = 80.0, rr: float = 2.5) -> Signal:
    return Signal(
        id=f"sig-test-{bar_ts}-{strategy}",
        index=199,
        ts=bar_ts,
        side=side,
        strategy=strategy,
        entry=50_000.0,
        stop=49_000.0 if side == "long" else 51_000.0,
        take_profit=52_500.0 if side == "long" else 47_500.0,
        confidence=confidence,
        rr=rr,
        reasons=["test"],
    )


def _make_live_mock(*, blocking: str = "", approved: bool = True, place_ok: bool = True) -> MagicMock:
    live = MagicMock()
    live.blocking_reason.return_value = blocking
    live.is_okx = False
    live.risk_state.return_value = types.SimpleNamespace(kill_switch=False, kill_reason="")
    live.fetch_account.return_value = types.SimpleNamespace(equity=20_000.0, open_positions=0, exposure=0.0)
    live.fetch_positions.return_value = []
    live.spec_for.return_value = None
    live.account_gate.return_value = LiveRiskVerdict(
        approved=approved,
        reasons=[] if approved else ["测试风控拒绝：日亏上限"],
        allowed_quantity=0.4 if approved else 0.0,
    )
    live.place_order.return_value = LiveOrderResult(
        ok=place_ok,
        order_id="ord-1" if place_ok else "",
        status="filled" if place_ok else "rejected",
        filled_price=50_000.0,
        quantity=0.4 if place_ok else 0.0,
        reason="ok" if place_ok else "交易所拒绝",
    )
    return live


@pytest.fixture
def runtime_factory(monkeypatch, tmp_path):
    monkeypatch.setenv("AXIOM_AUTOTRADE", "1")
    monkeypatch.setenv("AXIOM_ENABLE_LIVE", "")
    monkeypatch.delenv("AXIOM_API_KEY", raising=False)
    monkeypatch.delenv("AXIOM_API_SECRET", raising=False)
    monkeypatch.delenv("AXIOM_API_PASSPHRASE", raising=False)

    created: list[AutoTrader] = []

    def _make(*, settings: Settings | None = None, live: MagicMock | None = None) -> tuple[types.SimpleNamespace, AutoTrader]:
        cfg = settings or Settings()
        cfg.execution.mode = "paper"
        cfg.execution.live_trading_enabled = False
        cfg.paper.auto_start = True
        cfg.paper.symbol = "BTC/USDT:USDT"
        cfg.paper.timeframe = "15m"
        bar_ts = (utc_now_ms() // 900_000) * 900_000 - 900_000
        frame = _bar_frame(bar_ts)

        desk = MagicMock(spec=PaperDesk)
        desk.running = False
        desk.snapshot.return_value = {
            "running": desk.running,
            "last_bar_ts": bar_ts,
            "last_bar_time": None,
            "last_bar": {"ts": bar_ts, "signals": 0, "passed": 0, "best": None},
            "pending_signals": [],
            "trades": [],
            "risk": {"kill_switch": False, "kill_reason": ""},
            "warnings": [],
        }
        desk.start.side_effect = lambda: setattr(desk, "running", True)

        rt = types.SimpleNamespace(
            settings=cfg,
            live=live or _make_live_mock(blocking="实盘未解锁"),
            desk=desk,
            data=types.SimpleNamespace(candles=MagicMock(return_value=frame)),
            storage=MagicMock(),
        )
        trader = AutoTrader(rt)
        created.append(trader)
        return rt, trader

    yield _make
    for trader in created:
        trader.stop()


def _install_engine(monkeypatch, signals_by_bar: dict[int, list[Signal]]):
    class _FakeEngine:
        def __init__(self, config):
            self.config = config

        def run(self, frame, symbol, timeframe):
            bar_ts = int(frame["ts"].iloc[-1])
            return Analysis(
                symbol=symbol,
                timeframe=timeframe,
                candles=frame,
                signals=list(signals_by_bar.get(bar_ts, [])),
            )

    monkeypatch.setattr("axiom_perp.execution.auto_trader.SMCEngine", _FakeEngine)


# --------------------------------------------------------------------- paper
def test_paper_mode_never_places_live_orders_and_starts_desk(runtime_factory, monkeypatch):
    rt, trader = runtime_factory()
    bar_ts = int(rt.data.candles().iloc[-1]["ts"])
    _install_engine(monkeypatch, {bar_ts: [_signal(bar_ts)]})

    for _ in range(5):
        status = trader.tick_once()
        assert status["mode"] == "paper"
        assert status["live_active"] is False
        assert status["paper_running"] is True
    rt.live.place_order.assert_not_called()
    rt.desk.start.assert_called_once()  # first pass starts desk; next passes see it running
    assert status["last_signal"]["source"] == "paper_desk"


def test_paper_mode_with_even_live_flag_but_non_live_mode_never_places_orders(runtime_factory, monkeypatch):
    monkeypatch.setenv("AXIOM_ENABLE_LIVE", "true")
    rt, trader = runtime_factory()
    rt.settings.execution.live_trading_enabled = True
    rt.settings.execution.mode = "paper"
    rt.live.blocking_reason.return_value = ""  # even if a stub forgets mode, mode gate wins
    bar_ts = int(rt.data.candles().iloc[-1]["ts"])
    _install_engine(monkeypatch, {bar_ts: [_signal(bar_ts)]})

    for _ in range(3):
        trader.tick_once()
    rt.live.place_order.assert_not_called()
    assert trader.status()["current_mode"] == "paper"


# --------------------------------------------------------- locked live gates
def test_live_mode_but_live_trading_enabled_false_never_places_orders(runtime_factory, monkeypatch):
    rt, trader = runtime_factory()
    rt.settings.execution.mode = "live"
    rt.settings.execution.live_trading_enabled = False
    monkeypatch.setenv("AXIOM_ENABLE_LIVE", "true")
    rt.live.blocking_reason.return_value = "设置项 execution.live_trading_enabled 未开启。"
    bar_ts = int(rt.data.candles().iloc[-1]["ts"])
    _install_engine(monkeypatch, {bar_ts: [_signal(bar_ts)]})

    trader.tick_once()
    rt.live.place_order.assert_not_called()


def test_live_mode_and_flag_true_but_env_missing_never_places_orders(runtime_factory, monkeypatch):
    rt, trader = runtime_factory()
    rt.settings.execution.mode = "live"
    rt.settings.execution.live_trading_enabled = True
    monkeypatch.setenv("AXIOM_ENABLE_LIVE", "")
    rt.live.blocking_reason.return_value = "环境变量 AXIOM_ENABLE_LIVE 未开启（需要 1/true/yes）。"
    bar_ts = int(rt.data.candles().iloc[-1]["ts"])
    _install_engine(monkeypatch, {bar_ts: [_signal(bar_ts)]})

    trader.tick_once()
    rt.live.place_order.assert_not_called()


def test_live_blocking_reason_from_broker_blocks_orders(runtime_factory, monkeypatch):
    live = _make_live_mock(blocking="未配置交易所 API 密钥 AXIOM_API_KEY。")
    rt, trader = runtime_factory(live=live)
    rt.settings.execution.mode = "live"
    rt.settings.execution.live_trading_enabled = True
    monkeypatch.setenv("AXIOM_ENABLE_LIVE", "true")
    bar_ts = int(rt.data.candles().iloc[-1]["ts"])
    _install_engine(monkeypatch, {bar_ts: [_signal(bar_ts)]})

    trader.tick_once()
    live.place_order.assert_not_called()


# ---------------------------------------------------------- unlocked live loop
def _unlock_live(rt, monkeypatch, live: MagicMock | None = None) -> MagicMock:
    monkeypatch.setenv("AXIOM_ENABLE_LIVE", "true")
    rt.settings.execution.mode = "live"
    rt.settings.execution.live_trading_enabled = True
    broker = live or _make_live_mock(blocking="")
    broker.blocking_reason.return_value = ""
    rt.live = broker
    return broker


def test_unlocked_live_places_signal_once_with_idempotent_client_order_id(runtime_factory, monkeypatch):
    rt, trader = runtime_factory()
    broker = _unlock_live(rt, monkeypatch)
    bar_ts = int(rt.data.candles().iloc[-1]["ts"])
    sig = _signal(bar_ts)
    _install_engine(monkeypatch, {bar_ts: [sig]})

    # Many polls on the same closed bar -> exactly one order.
    for _ in range(5):
        trader.tick_once()
    assert broker.place_order.call_count == 1
    order = broker.place_order.call_args[0][0]
    assert order.side == "buy"
    assert order.order_type == "market"
    assert order.stop_loss == sig.stop
    assert order.take_profit == sig.take_profit
    assert order.strategy == sig.strategy
    assert order.quantity > 0
    assert order.client_order_id == f"auto-BTCUSDT-15m-{bar_ts}-long"
    assert order.client_order_id.startswith("auto-")
    assert broker.account_gate.call_count >= 1
    assert trader.status()["orders_placed"] == 1

    # A *new* bar with a new signal triggers a new order with a different client id.
    new_bar_ts = bar_ts + 900_000
    rt.data.candles.return_value = _bar_frame(new_bar_ts)
    monkeypatch_signals = {bar_ts: [sig], new_bar_ts: [_signal(new_bar_ts, side="short", strategy="pb")]}
    _install_engine(monkeypatch, monkeypatch_signals)
    trader.tick_once()
    trader.tick_once()
    assert broker.place_order.call_count == 2
    order2 = broker.place_order.call_args_list[-1][0][0]
    assert order2.side == "sell"
    assert order2.client_order_id != order.client_order_id


def test_unlocked_live_okx_client_order_id_is_alphanumeric_and_short():
    cid = make_client_order_id("BTC/USDT:USDT", "15m", 1_700_000_000_000, "long", okx=True)
    assert cid.isalnum()
    assert len(cid) <= 32
    # Deterministic across calls, distinct across bars.
    assert cid == make_client_order_id("BTC/USDT:USDT", "15m", 1_700_000_000_000, "long", okx=True)
    assert cid != make_client_order_id("BTC/USDT:USDT", "15m", 1_700_000_000_100, "long", okx=True)


def test_unlocked_live_risk_gate_rejection_prevents_order(runtime_factory, monkeypatch):
    live = _make_live_mock(blocking="", approved=False)
    rt, trader = runtime_factory(live=live)
    _unlock_live(rt, monkeypatch, live)
    bar_ts = int(rt.data.candles().iloc[-1]["ts"])
    _install_engine(monkeypatch, {bar_ts: [_signal(bar_ts)]})

    for _ in range(3):
        trader.tick_once()
    live.place_order.assert_not_called()
    assert trader.status()["orders_rejected"] >= 1
    assert "风控" in trader.status()["last_no_trade_reason"]


def test_unlocked_live_min_rr_and_enabled_strategies_filtered(runtime_factory, monkeypatch):
    rt, trader = runtime_factory()
    broker = _unlock_live(rt, monkeypatch)
    bar_ts = int(rt.data.candles().iloc[-1]["ts"])
    low_conf = _signal(bar_ts, confidence=10.0)
    low_rr = _signal(bar_ts, rr=0.5, strategy="pb")
    disabled = _signal(bar_ts, strategy="orb_break")
    _install_engine(monkeypatch, {bar_ts: [low_conf, low_rr, disabled]})

    trader.tick_once()
    broker.place_order.assert_not_called()


def test_unlocked_live_existing_position_blocks_pyramiding(runtime_factory, monkeypatch):
    live = _make_live_mock(blocking="")
    live.fetch_positions.return_value = [{"symbol": "BTC/USDT:USDT", "contracts": 1.0}]
    rt, trader = runtime_factory(live=live)
    _unlock_live(rt, monkeypatch, live)
    bar_ts = int(rt.data.candles().iloc[-1]["ts"])
    _install_engine(monkeypatch, {bar_ts: [_signal(bar_ts)]})

    trader.tick_once()
    live.place_order.assert_not_called()


# ---------------------------------------------------------- paper desk end-to-end
def test_paper_auto_start_runs_real_paper_desk_without_touching_live(tmp_path, monkeypatch):
    from axiom_perp.config import default_settings
    from axiom_perp.data.service import MarketDataService
    from axiom_perp.execution.desk import PaperDesk as RealDesk

    monkeypatch.setenv("AXIOM_AUTOTRADE", "1")  # enabled, driven synchronously via tick_once()
    monkeypatch.setenv("AXIOM_ENABLE_LIVE", "")

    cfg = default_settings()
    cfg.data.provider = "synthetic"
    cfg.data.fallback_synthetic = True
    cfg.execution.mode = "paper"
    cfg.execution.live_trading_enabled = False
    cfg.paper.auto_start = True
    cfg.paper.tick_seconds = 1.0
    cfg.paper.symbol = "BTC/USDT:USDT"
    cfg.paper.timeframe = "15m"

    data = MarketDataService(cfg)
    desk = RealDesk(cfg, data)
    live = _make_live_mock(blocking="实盘未解锁")
    rt = types.SimpleNamespace(settings=cfg, live=live, desk=desk, data=data, storage=MagicMock())
    trader = AutoTrader(rt)
    try:
        trader.tick_once()
        assert desk.running is True
        for _ in range(3):
            trader.tick_once()
        live.place_order.assert_not_called()
        status = trader.status()
        assert status["current_mode"] == "paper"
        assert status["paper_running"] is True
        assert status["live_active"] is False
    finally:
        trader.stop()
        desk.stop()
    assert desk.running is False


# ------------------------------------------------------------------ webhooks
def test_webhook_in_paper_mode_is_recorded_without_live_or_fake_paper_fills(runtime_factory):
    rt, trader = runtime_factory()
    out = trader.handle_webhook(
        {"id": "tv-1", "symbol": "BTC/USDT:USDT", "timeframe": "15m", "side": "long", "price": 50_000.0, "strategy": "smc"}
    )
    assert out["paper_executed"] is False
    assert out["live_executed"] is False
    assert out["action"] == "recorded_only_paper"
    rt.live.place_order.assert_not_called()
    assert trader.status()["last_webhook"]["id"] == "tv-1"


# ---------------------------------------------------------------- API status
def test_autotrade_endpoint_and_paper_get_does_not_switch_market(app_client):
    status = app_client.get("/api/autotrade")
    assert status.status_code == 200
    body = status.json()
    assert body["mode"] == "paper"
    assert body["live_active"] is False
    assert body["blocking_reason"]
    assert body["enabled"] is True  # AXIOM_AUTOTRADE defaults to "1"

    runtime = app_client.app.state.runtime
    before_symbol = runtime.desk.snapshot()["symbol"]
    before_tf = runtime.desk.snapshot()["timeframe"]

    # Plain GET /api/paper with query params must NOT switch the desk's market.
    snap = app_client.get(
        "/api/paper", params={"symbol": "ETH/USDT:USDT", "timeframe": "4h"}
    ).json()
    assert snap["symbol"] == before_symbol
    assert snap["timeframe"] == before_tf

    # Invalid timeframe is still rejected.
    assert app_client.get("/api/paper", params={"timeframe": "bogus"}).status_code == 422
    assert app_client.get("/api/quote", params={"timeframe": "bogus"}).status_code == 422

    # Explicit market switch endpoint does switch when flat.
    switched = app_client.post(
        "/api/paper/market", params={"symbol": "ETH/USDT:USDT", "timeframe": "4h"}
    )
    assert switched.status_code == 200
    assert switched.json()["timeframe"] == "4h"
    # Restore default so other tests sharing this client are unaffected.
    app_client.post("/api/paper/market", params={"symbol": before_symbol, "timeframe": before_tf})
