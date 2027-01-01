"""Tests for ledger accounting, costs, funding, liquidation and the live guard."""

from __future__ import annotations

import pytest

from axiom_perp.config import Settings
from axiom_perp.execution.ledger import ExecutionCosts, Ledger, PaperBroker
from axiom_perp.execution.models import Position
from axiom_perp.execution.live import (
    LiveBroker,
    LiveOrderRequest,
    LiveOrderResult,
    LiveTradingDisabled,
)


def _open(
    ledger: Ledger,
    *,
    side: str = "long",
    quantity: float = 1.0,
    entry: float = 100.0,
    stop: float | None = None,
    take_profit: float = 120.0,
    leverage: float = 1.0,
    ts: int = 1_000,
):
    if stop is None:
        stop = 95.0 if side == "long" else 105.0
    return ledger.open_position(
        symbol="BTC/USDT:USDT",
        side=side,
        quantity=quantity,
        entry_price=entry,
        stop_price=stop,
        take_profit=take_profit,
        strategy="smc",
        ts=ts,
        leverage=leverage,
    )


def test_execution_costs_fee_and_slippage():
    costs = ExecutionCosts(fee_bps=4.0, slippage_bps=2.0)
    assert costs.fee_for(10_000.0) == pytest.approx(4.0)
    assert costs.fee_for(-10_000.0) == pytest.approx(4.0)
    assert costs.slippage_for(10_000.0) == pytest.approx(2.0)


def test_ledger_open_position_charges_entry_fee():
    costs = ExecutionCosts(fee_bps=5.0)
    ledger = Ledger(10_000.0, costs)
    position = _open(ledger, quantity=2.0, entry=100.0, leverage=2.0)
    assert position.id == "pos-1"
    assert ledger.open_positions == 1
    assert ledger.fees_paid == pytest.approx(0.1)
    assert ledger.balance == pytest.approx(9_999.9)
    assert len(ledger.orders) == 1
    assert ledger.orders[0].status == "filled"
    assert ledger.orders[0].fee == pytest.approx(0.1)
    assert position.mark_price == 100.0


def test_ledger_close_long_computes_net_pnl_and_fees():
    costs = ExecutionCosts(fee_bps=5.0)
    ledger = Ledger(10_000.0, costs)
    position = _open(ledger, quantity=2.0, entry=100.0, stop=95.0, take_profit=110.0)
    trade = ledger.close_position(position.id, 110.0, 2_000, "target", bars_held=4)
    assert trade is not None
    entry_fee = 200.0 * 5.0 / 10_000.0
    exit_fee = 220.0 * 5.0 / 10_000.0
    net = 20.0 - exit_fee
    assert trade.pnl == pytest.approx(net)
    assert trade.fees == pytest.approx(entry_fee + exit_fee)
    assert trade.exit_reason == "target"
    assert trade.duration_bars == 4
    assert ledger.realized_pnl == pytest.approx(net)
    assert ledger.balance == pytest.approx(10_000.0 - entry_fee + net)
    assert ledger.open_positions == 0
    assert len(ledger.trades) == 1
    assert len(ledger.orders) == 2
    assert ledger.orders[-1].reduce_only is True


def test_ledger_close_short_computes_pnl():
    costs = ExecutionCosts(fee_bps=5.0)
    ledger = Ledger(10_000.0, costs)
    position = _open(ledger, side="short", quantity=1.0, entry=100.0, take_profit=80.0)
    trade = ledger.close_position(position.id, 90.0, 2_000, "target")
    assert trade is not None
    exit_fee = 90.0 * 5.0 / 10_000.0
    assert trade.pnl == pytest.approx(10.0 - exit_fee)
    assert trade.side == "short"
    assert trade.entry == 100.0
    assert trade.exit == 90.0


def test_ledger_close_unknown_position_returns_none():
    ledger = Ledger(10_000.0)
    assert ledger.close_position("pos-404", 100.0, 1, "stop") is None
    assert ledger.trades == []


def test_ledger_trade_r_multiple_uses_initial_stop():
    costs = ExecutionCosts(fee_bps=5.0)
    ledger = Ledger(10_000.0, costs)
    position = _open(
        ledger, quantity=1.0, entry=100.0, stop=95.0, take_profit=110.0
    )
    trade = ledger.close_position(position.id, 110.0, 2_000, "target")
    assert trade is not None
    exit_fee = 110.0 * 5.0 / 10_000.0
    expected = (10.0 - exit_fee) / 5.0
    assert trade.r_multiple == pytest.approx(expected)


def test_ledger_apply_funding_charges_long_and_pays_short():
    costs = ExecutionCosts(funding_rate_bps=1.0)
    ledger = Ledger(10_000.0, costs)
    _open(ledger, side="long", quantity=10.0, entry=100.0)
    charged = ledger.apply_funding(2_000)
    assert charged == pytest.approx(0.1)
    # Entry fee is 1000 * 5bps = 0.5, plus 0.1 funding.
    assert ledger.balance == pytest.approx(10_000.0 - 0.5 - 0.1)
    assert ledger.funding_paid == pytest.approx(0.1)
    assert ledger.open_list()[0].funding_paid == pytest.approx(0.1)

    short_ledger = Ledger(10_000.0, costs)
    _open(short_ledger, side="short", quantity=10.0, entry=100.0)
    charged_short = short_ledger.apply_funding(2_000)
    assert charged_short == pytest.approx(-0.1)
    assert short_ledger.balance == pytest.approx(10_000.0 - 0.5 + 0.1)
    assert short_ledger.funding_paid == pytest.approx(-0.1)


def test_ledger_apply_funding_without_positions_is_zero():
    ledger = Ledger(10_000.0)
    assert ledger.apply_funding(1) == 0.0
    assert ledger.balance == 10_000.0


def test_position_liquidation_price_long_and_short():
    ledger = Ledger(10_000.0)
    long_position = _open(ledger, side="long", quantity=1.0, entry=100.0, leverage=10.0)
    short_position = _open(
        ledger, side="short", quantity=1.0, entry=100.0, leverage=10.0, take_profit=80.0
    )
    assert long_position.liquidation_price(0.005) == pytest.approx(
        100.0 * (1.0 - 1.0 / 10.0 + 0.005)
    )
    assert short_position.liquidation_price(0.005) == pytest.approx(
        100.0 * (1.0 + 1.0 / 10.0 - 0.005)
    )
    assert long_position.liquidation_price(0.005) < 100.0
    assert short_position.liquidation_price(0.005) > 100.0


def test_position_liquidation_price_leverage_one():
    ledger = Ledger(10_000.0)
    position = _open(ledger, side="long", quantity=1.0, entry=100.0, leverage=1.0)
    assert position.liquidation_price(0.005) == pytest.approx(0.5)
    assert position.unrealized_pnl(position.liquidation_price(0.005)) == pytest.approx(
        -99.5
    )


def test_position_liquidation_price_cross_long_and_short():
    # 全仓：账户权益 E = 10_000，N = |qty| * entry。
    ledger = Ledger(10_000.0)
    long_position = _open(ledger, side="long", quantity=1.0, entry=100.0, leverage=10.0)
    short_position = _open(
        ledger, side="short", quantity=1.0, entry=100.0, leverage=10.0, take_profit=80.0
    )
    # 多头 N = 100 < E = 10_000 → 价格上不可被强平（0.0），区别于逐仓。
    assert long_position.liquidation_price(0.005, cross=True) == pytest.approx(0.0)
    # 空头 p = (N + E) / (|qty| * (1 + mm))；E 取 Ledger 写入的权益快照。
    expected_short = (100.0 + short_position.account_equity) / (1.0 * 1.005)
    assert short_position.liquidation_price(0.005, cross=True) == pytest.approx(
        expected_short
    )


def test_position_liquidation_price_cross_uses_leverage_for_large_notional():
    # N = 200 > E：多头 p = (N - E) / (|qty| * (1 - mm))，E 取 Ledger 写入的权益快照。
    ledger = Ledger(100.0)
    position = _open(ledger, side="long", quantity=2.0, entry=100.0, leverage=10.0)
    expected = (200.0 - position.account_equity) / (2.0 * 0.995)
    assert position.liquidation_price(0.005, cross=True) == pytest.approx(expected)


def test_position_liquidation_price_cross_equity_override():
    ledger = Ledger(10_000.0)
    position = _open(ledger, side="long", quantity=1.0, entry=100.0, leverage=10.0)
    # 显式传入的 equity 覆盖账户快照。
    assert position.liquidation_price(0.005, cross=True, equity=5_000.0) == pytest.approx(0.0)
    assert position.liquidation_price(0.005, cross=True, equity=50.0) == pytest.approx(
        (100.0 - 50.0) / (1.0 * 0.995)
    )


def test_position_liquidation_price_cross_falls_back_to_isolated_without_equity():
    # 未提供权益快照（account_equity = 0 且未传 equity）时，cross 退回逐仓公式（保守）。
    position = Position(
        id="pos-x",
        symbol="BTC/USDT:USDT",
        side="long",
        strategy="smc",
        quantity=1.0,
        entry_price=100.0,
        stop_price=95.0,
        take_profit=120.0,
        leverage=10.0,
        margin=10.0,
        risk_amount=5.0,
        entry_ts=1,
    )
    assert position.account_equity == pytest.approx(0.0)
    assert position.liquidation_price(0.005, cross=True) == pytest.approx(
        100.0 * (1.0 - 1.0 / 10.0 + 0.005)
    )


def test_ledger_mark_to_market_updates_unrealized_and_equity():
    ledger = Ledger(10_000.0)
    _open(ledger, side="long", quantity=2.0, entry=100.0)
    ledger.mark_to_market(105.0)
    assert ledger.unrealized_pnl == pytest.approx(10.0)
    assert ledger.equity == pytest.approx(ledger.balance + 10.0)
    assert ledger.open_list()[0].notional == pytest.approx(210.0)
    assert ledger.exposure == pytest.approx(210.0)


def test_ledger_short_unrealized_pnl_direction():
    ledger = Ledger(10_000.0)
    _open(ledger, side="short", quantity=2.0, entry=100.0, take_profit=80.0)
    ledger.mark_to_market(95.0)
    assert ledger.unrealized_pnl == pytest.approx(10.0)


def test_ledger_snapshot_and_drawdown():
    ledger = Ledger(10_000.0)
    first = ledger.snapshot(1, benchmark=10_500.0)
    assert first["equity"] == pytest.approx(10_000.0)
    assert first["drawdown"] == pytest.approx(0.0)
    assert first["benchmark"] == pytest.approx(10_500.0)
    _open(ledger, quantity=100.0, entry=100.0, leverage=2.0)
    ledger.mark_to_market(90.0)
    second = ledger.snapshot(2)
    assert second["drawdown"] > 0
    assert ledger.drawdown_pct > 0
    assert len(ledger.equity_curve) == 2


def test_ledger_to_dict_keys():
    ledger = Ledger(10_000.0)
    _open(ledger)
    payload = ledger.to_dict()
    assert set(payload) == {
        "balance",
        "equity",
        "realized_pnl",
        "unrealized_pnl",
        "fees_paid",
        "funding_paid",
        "positions",
        "orders",
        "trades",
        "equity_curve",
    }
    assert len(payload["positions"]) == 1
    assert payload["positions"][0]["side"] == "long"


def test_ledger_next_id_increments():
    ledger = Ledger(100.0)
    assert ledger.next_id("pos") == "pos-1"
    assert ledger.next_id("ord") == "ord-2"
    assert ledger.next_id("pos") == "pos-3"


def test_paper_broker_emit_and_drain_events():
    broker = PaperBroker(ledger=Ledger(10_000.0))
    broker.emit("engine", 100, "BTC/USDT:USDT", status="started")
    broker.emit("signal", 200, "BTC/USDT:USDT", side="long")
    events = broker.drain_events()
    assert len(events) == 2
    assert events[0]["kind"] == "engine"
    assert events[1]["side"] == "long"
    assert broker.drain_events() == []


def test_live_broker_blocking_reason_when_disabled(monkeypatch):
    monkeypatch.delenv("AXIOM_ENABLE_LIVE", raising=False)
    broker = LiveBroker(Settings())
    reason = broker.blocking_reason()
    assert reason
    assert "live_trading_enabled" in reason
    assert broker.enabled() is False


def test_live_broker_place_order_raises_when_disabled(monkeypatch):
    monkeypatch.delenv("AXIOM_ENABLE_LIVE", raising=False)
    broker = LiveBroker(Settings())
    request = LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=0.01)
    with pytest.raises(LiveTradingDisabled):
        broker.place_order(request)


def _live_ready(monkeypatch) -> Settings:
    settings = Settings()
    settings.execution.live_trading_enabled = True
    settings.execution.mode = "live"
    monkeypatch.setenv("AXIOM_ENABLE_LIVE", "1")
    monkeypatch.setenv("AXIOM_API_KEY", "key")
    monkeypatch.setenv("AXIOM_API_SECRET", "secret")
    # 默认交易所是欧易 OKX（永续 SWAP）：ccxt okx 下单除 key/secret 外还必须有
    # passphrase（AXIOM_API_PASSPHRASE），因此「全部门打开」的夹具也要带上它。
    monkeypatch.setenv("AXIOM_API_PASSPHRASE", "pass")
    return settings


def test_live_broker_all_gates_open(monkeypatch):
    settings = _live_ready(monkeypatch)
    broker = LiveBroker(settings)
    assert broker.blocking_reason() == ""
    assert broker.enabled() is True
    status = broker.status()
    assert status["enabled"] is True
    assert status["setting_enabled"] is True
    assert status["env_enabled"] is True
    assert status["credentials_present"] is True
    assert status["mode"] == "live"


def test_live_broker_missing_env_switch_blocks(monkeypatch):
    settings = _live_ready(monkeypatch)
    monkeypatch.delenv("AXIOM_ENABLE_LIVE", raising=False)
    reason = LiveBroker(settings).blocking_reason()
    assert "AXIOM_ENABLE_LIVE" in reason


def test_live_broker_missing_mode_blocks(monkeypatch):
    settings = _live_ready(monkeypatch)
    settings.execution.mode = "paper"
    reason = LiveBroker(settings).blocking_reason()
    assert "live" in reason


def test_live_broker_missing_credentials_blocks(monkeypatch):
    settings = _live_ready(monkeypatch)
    monkeypatch.delenv("AXIOM_API_SECRET", raising=False)
    reason = LiveBroker(settings).blocking_reason()
    assert "AXIOM_API_SECRET" in reason


def test_live_broker_status_fields_when_disabled(monkeypatch):
    monkeypatch.delenv("AXIOM_ENABLE_LIVE", raising=False)
    status = LiveBroker(Settings()).status()
    # LiveBroker.status() (execution/live.py) also exposes the full "reasons"
    # list next to the first "reason"; assert the stable fields are present.
    assert {
        "enabled",
        "reason",
        "reasons",
        "setting_enabled",
        "env_enabled",
        "mode",
        "exchange",
        "testnet",
        "credentials_present",
    } <= set(status)
    assert isinstance(status["reasons"], list)
    assert status["enabled"] is False
    assert status["reason"]
    assert status["exchange"] == "okx"
    assert status["testnet"] is False


def test_live_broker_rejects_zero_quantity_before_network(monkeypatch):
    settings = _live_ready(monkeypatch)
    broker = LiveBroker(settings)
    result = broker.place_order(
        LiveOrderRequest(symbol="BTC/USDT:USDT", side="buy", quantity=0.0)
    )
    assert result.ok is False
    assert "数量" in result.reason
    assert broker._exchange is None


def test_live_broker_rejects_invalid_side_before_network(monkeypatch):
    settings = _live_ready(monkeypatch)
    broker = LiveBroker(settings)
    result = broker.place_order(
        LiveOrderRequest(symbol="BTC/USDT:USDT", side="hold", quantity=0.01)
    )
    assert result.ok is False
    assert "方向" in result.reason
    assert broker._exchange is None


def test_live_order_request_and_result_serialisation():
    request = LiveOrderRequest(
        symbol="BTC/USDT:USDT", side="buy", quantity=0.01, price=50_000.0
    )
    assert request.to_dict()["symbol"] == "BTC/USDT:USDT"
    assert request.to_dict()["quantity"] == 0.01
    result = LiveOrderResult(ok=True, order_id="abc", fee=0.123456789)
    payload = result.to_dict()
    assert payload["ok"] is True
    assert payload["fee"] == round(0.123456789, 8)
