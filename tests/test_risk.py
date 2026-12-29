"""Tests for position sizing, account limits and the risk kill-switch."""

from __future__ import annotations

import pytest

from axiom_perp.config import Settings
from axiom_perp.data.models import InstrumentSpec
from axiom_perp.risk.manager import AccountState, RiskManager, RiskDecision


@pytest.fixture
def settings():
    return Settings()


@pytest.fixture
def manager(settings):
    return RiskManager(settings)


def test_risk_amount_for_is_percentage_of_equity(manager):
    assert manager.risk_amount_for(10_000.0) == pytest.approx(100.0)
    assert manager.risk_amount_for(0.0) == 0.0
    assert manager.risk_amount_for(-500.0) == 0.0


def test_evaluate_approves_and_sizes_within_risk_budget(manager):
    decision = manager.evaluate(equity=10_000.0, entry=100.0, stop=98.0, side="long")
    assert decision.approved is True
    assert decision.reasons
    assert decision.risk_amount == pytest.approx(100.0)
    assert decision.quantity == pytest.approx(50.0)
    assert decision.notional == pytest.approx(5_000.0)
    assert decision.margin == pytest.approx(5_000.0 / 3.0)
    assert decision.projected_loss <= decision.risk_amount + 1e-9
    assert decision.projected_loss == pytest.approx(
        decision.quantity * decision.stop_distance
    )


def test_evaluate_sizing_with_spec_never_exceeds_risk(settings):
    spec = InstrumentSpec(symbol="BTC/USDT:USDT", step_size=0.01, min_qty=0.001)
    manager = RiskManager(settings, spec)
    decision = manager.evaluate(equity=10_000.0, entry=100.0, stop=99.3, side="long")
    assert decision.approved is True
    assert decision.projected_loss <= decision.risk_amount + 1e-9
    assert decision.quantity == pytest.approx(round(decision.quantity, 2))


def test_evaluate_rejects_non_positive_equity(manager):
    decision = manager.evaluate(equity=0.0, entry=100.0, stop=98.0, side="long")
    assert decision.approved is False
    assert any("权益" in reason for reason in decision.reasons)


def test_evaluate_rejects_invalid_stop_distance(manager):
    decision = manager.evaluate(equity=10_000.0, entry=100.0, stop=100.0, side="long")
    assert decision.approved is False
    assert any("止损距离" in reason for reason in decision.reasons)


def test_evaluate_rejects_when_max_positions_reached(manager):
    decision = manager.evaluate(
        equity=10_000.0,
        entry=100.0,
        stop=98.0,
        side="long",
        open_positions=1,
    )
    assert decision.approved is False
    assert any("最大持仓数" in reason for reason in decision.reasons)


def test_evaluate_rejects_when_kill_switch_armed(manager):
    decision = manager.evaluate(
        equity=10_000.0,
        entry=100.0,
        stop=98.0,
        side="long",
        kill_switch=True,
        kill_reason="日亏超限",
    )
    assert decision.approved is False
    assert "熔断" in decision.reasons[0]
    assert "日亏超限" in decision.reasons[0]


def test_evaluate_rejects_notional_above_max_leverage(manager):
    decision = manager.evaluate(equity=10_000.0, entry=100.0, stop=99.99, side="long")
    assert decision.approved is False
    assert any("名义价值" in reason for reason in decision.reasons)


def test_evaluate_rejects_combined_exposure_over_limit(manager):
    decision = manager.evaluate(
        equity=10_000.0,
        entry=100.0,
        stop=90.0,
        side="long",
        exposure=29_500.0,
    )
    assert decision.approved is False
    assert any("总杠杆" in reason for reason in decision.reasons)


def test_evaluate_caps_leverage_to_configured_maximum(manager):
    decision = manager.evaluate(
        equity=10_000.0, entry=100.0, stop=98.0, side="long", leverage=50.0
    )
    assert decision.approved is True
    assert decision.leverage == pytest.approx(3.0)


def test_evaluate_quantizes_quantity_with_spec(settings):
    spec = InstrumentSpec(symbol="BTC/USDT:USDT", step_size=0.01)
    manager = RiskManager(settings, spec)
    decision = manager.evaluate(equity=10_000.0, entry=100.0, stop=97.0, side="long")
    assert decision.approved is True
    assert decision.quantity == pytest.approx(33.33)


def test_evaluate_rejects_quantity_below_min_qty(settings):
    spec = InstrumentSpec(symbol="BTC/USDT:USDT", min_qty=10.0, step_size=0.01)
    manager = RiskManager(settings, spec)
    decision = manager.evaluate(equity=10_000.0, entry=100.0, stop=0.0, side="long")
    assert decision.approved is False
    assert any("最小下单量" in reason for reason in decision.reasons)


def test_evaluate_rejects_notional_below_min_notional(settings):
    spec = InstrumentSpec(
        symbol="BTC/USDT:USDT", min_qty=0.001, min_notional=1_000.0, step_size=0.001
    )
    manager = RiskManager(settings, spec)
    decision = manager.evaluate(equity=1_000.0, entry=10.0, stop=9.0, side="long")
    assert decision.approved is False
    assert any("最小下单名义价值" in reason for reason in decision.reasons)


def test_evaluate_sets_liquidation_price_for_long_and_short(manager):
    long_decision = manager.evaluate(
        equity=10_000.0, entry=100.0, stop=98.0, side="long"
    )
    short_decision = manager.evaluate(
        equity=10_000.0, entry=100.0, stop=102.0, side="short"
    )
    assert long_decision.liquidation_price == pytest.approx(100.0 * (1.0 - 1.0 / 3.0))
    assert short_decision.liquidation_price == pytest.approx(
        100.0 * (1.0 + 1.0 / 3.0)
    )


def test_evaluate_records_reward_risk(manager):
    decision = manager.evaluate(
        equity=10_000.0,
        entry=100.0,
        stop=98.0,
        side="long",
        reward_risk=2.5,
    )
    assert decision.r_multiple == pytest.approx(2.5)


def test_evaluate_account_triggers_kill_switch_on_daily_loss(manager):
    state = AccountState(
        balance=9_700.0,
        equity=9_700.0,
        peak_equity=10_000.0,
        day_start_equity=10_000.0,
    )
    manager.evaluate_account(state)
    assert state.kill_switch is True
    assert "日内亏损" in state.kill_reason
    assert state.daily_pnl == pytest.approx(-300.0)


def test_evaluate_account_triggers_kill_switch_on_max_drawdown(manager):
    state = AccountState(
        balance=8_400.0,
        equity=8_400.0,
        peak_equity=10_000.0,
        day_start_equity=8_400.0,
    )
    manager.evaluate_account(state)
    assert state.kill_switch is True
    assert "回撤" in state.kill_reason


def test_evaluate_account_keeps_trading_within_limits(manager):
    state = AccountState(
        balance=9_900.0,
        equity=9_900.0,
        peak_equity=10_000.0,
        day_start_equity=10_000.0,
    )
    manager.evaluate_account(state)
    assert state.kill_switch is False
    assert state.kill_reason == ""
    assert state.daily_pnl == pytest.approx(-100.0)


def test_evaluate_account_tracks_peak_equity_and_unrealized(manager):
    state = AccountState(balance=10_500.0, unrealized_pnl=200.0)
    manager.evaluate_account(state, day_start_equity=10_000.0)
    assert state.equity == pytest.approx(10_700.0)
    assert state.peak_equity == pytest.approx(10_700.0)
    assert state.daily_pnl == pytest.approx(700.0)
    assert state.kill_switch is False


def test_drawdown_and_exposure_helpers(manager):
    state = AccountState(balance=9_000.0, equity=9_000.0, peak_equity=10_000.0)
    assert manager.drawdown_pct(state) == pytest.approx(10.0)
    state.exposure = 4_500.0
    assert manager.exposure_pct(state) == pytest.approx(50.0)


def test_risk_decision_to_dict_keys(manager):
    decision = manager.evaluate(equity=10_000.0, entry=100.0, stop=98.0, side="long")
    payload = decision.to_dict()
    assert set(payload) == {
        "approved",
        "reasons",
        "equity",
        "risk_amount",
        "quantity",
        "notional",
        "margin",
        "leverage",
        "stop_distance",
        "projected_loss",
        "liquidation_price",
        "r_multiple",
    }
    assert isinstance(decision, RiskDecision)


def test_account_state_to_dict_keys():
    state = AccountState(balance=100.0, equity=101.0, kill_switch=True, kill_reason="x")
    payload = state.to_dict()
    assert set(payload) == {
        "balance",
        "equity",
        "realized_pnl",
        "unrealized_pnl",
        "peak_equity",
        "daily_pnl",
        "kill_switch",
        "kill_reason",
        "open_positions",
        "exposure",
    }
    assert payload["kill_switch"] is True
