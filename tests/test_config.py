"""Tests for layered settings loading, validation and live-trading switches."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from axiom_perp import utils
from axiom_perp.config import (
    DataConfig,
    ExecutionConfig,
    Settings,
    StrategyConfig,
    TradingConfig,
    default_settings,
    live_trading_allowed,
    load_settings,
    save_settings,
)


@pytest.fixture
def json_patch(monkeypatch):
    """Inject the missing ``json`` import into utils so save_settings can run."""
    monkeypatch.setattr(utils, "json", json, raising=False)
    return monkeypatch


def test_default_settings_core_values():
    settings = default_settings()
    assert settings.trading.default_symbol == "BTC/USDT:USDT"
    assert settings.trading.timeframe == "15m"
    assert settings.trading.risk_per_trade_pct == 1.0
    assert settings.trading.max_leverage == 100.0
    assert settings.trading.leverage_min == 10.0
    assert settings.trading.leverage_max == 100.0
    assert settings.trading.margin_mode == "cross"
    assert settings.trading.max_drawdown_pct == 15.0
    assert settings.trading.daily_loss_limit_pct == 3.0
    assert settings.trading.max_open_positions == 1
    assert settings.strategy.min_confidence == 68.0
    assert settings.strategy.min_rr == 1.8
    assert settings.strategy.target_rr == 2.5
    assert settings.strategy.swing_length == 3
    assert settings.strategy.enabled_strategies == ["pb", "ifvg", "smc", "ote"]
    assert settings.execution.mode == "paper"
    assert settings.execution.starting_equity == 10_000.0
    assert settings.execution.live_trading_enabled is False
    assert settings.execution.exchange == "okx"
    assert settings.data.provider == "auto"
    assert settings.data.fallback_synthetic is True
    assert settings.paper.tick_seconds == 15.0


def test_settings_to_dict_roundtrips_through_model_validate():
    settings = default_settings()
    payload = settings.to_dict()
    assert isinstance(payload, dict)
    assert Settings.model_validate(payload) == settings


def test_save_settings_partial_update_merges_and_persists(json_patch, tmp_path):
    path = tmp_path / "settings.json"
    updated = save_settings({"trading": {"risk_per_trade_pct": 2.0}}, path=path)
    assert updated.trading.risk_per_trade_pct == 2.0
    assert updated.trading.default_symbol == "BTC/USDT:USDT"
    assert updated.strategy.min_confidence == 68.0
    assert path.exists()

    second = save_settings({"strategy": {"min_confidence": 75.0}}, path=path)
    assert second.strategy.min_confidence == 75.0
    assert second.trading.risk_per_trade_pct == 2.0

    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["trading"]["risk_per_trade_pct"] == 2.0
    assert stored["strategy"]["min_confidence"] == 75.0


def test_save_settings_creates_new_file_when_absent(json_patch, tmp_path):
    path = tmp_path / "fresh" / "settings.json"
    assert not path.exists()
    save_settings({"execution": {"starting_equity": 25000.0}}, path=path)
    assert path.exists()
    reloaded = load_settings(path)
    assert reloaded.execution.starting_equity == 25_000.0


def test_save_settings_without_patch_persists(tmp_path):
    path = tmp_path / "settings.json"
    save_settings({"trading": {"risk_per_trade_pct": 2.0}}, path=path)
    assert path.exists()


def test_save_settings_rejects_zero_risk(json_patch, tmp_path):
    path = tmp_path / "settings.json"
    with pytest.raises(ValidationError):
        save_settings({"trading": {"risk_per_trade_pct": 0}}, path=path)
    assert not path.exists()


def test_save_settings_rejects_excessive_risk(json_patch, tmp_path):
    path = tmp_path / "settings.json"
    with pytest.raises(ValidationError):
        save_settings({"trading": {"risk_per_trade_pct": 150}}, path=path)


def test_save_settings_rejects_out_of_range_leverage(json_patch, tmp_path):
    path = tmp_path / "settings.json"
    with pytest.raises(ValidationError):
        save_settings({"trading": {"max_leverage": 0.5}}, path=path)
    with pytest.raises(ValidationError):
        save_settings({"trading": {"max_leverage": 500}}, path=path)


def test_save_settings_rejects_unknown_execution_mode(json_patch, tmp_path):
    path = tmp_path / "settings.json"
    with pytest.raises(ValidationError):
        save_settings({"execution": {"mode": "dry_run"}}, path=path)


def test_save_settings_rejects_non_positive_equity(json_patch, tmp_path):
    path = tmp_path / "settings.json"
    with pytest.raises(ValidationError):
        save_settings({"execution": {"starting_equity": 0}}, path=path)


def test_save_settings_rejects_confidence_over_100(json_patch, tmp_path):
    path = tmp_path / "settings.json"
    with pytest.raises(ValidationError):
        save_settings({"strategy": {"min_confidence": 120}}, path=path)


def test_load_settings_merges_user_file_over_defaults(tmp_path):
    path = tmp_path / "user.json"
    path.write_text(
        json.dumps({"trading": {"risk_per_trade_pct": 2.5}}), encoding="utf-8"
    )
    settings = load_settings(path)
    assert settings.trading.risk_per_trade_pct == 2.5
    assert settings.trading.max_leverage == 100.0
    assert settings.strategy.target_rr == 2.5


def test_load_settings_ignores_corrupt_user_file(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text("{not valid json", encoding="utf-8")
    settings = load_settings(path)
    assert settings.trading.risk_per_trade_pct == 1.0


def test_live_trading_allowed_requires_setting_switch(monkeypatch):
    settings = default_settings()
    settings.execution.live_trading_enabled = False
    monkeypatch.setenv("AXIOM_ENABLE_LIVE", "true")
    assert live_trading_allowed(settings) is False


def test_live_trading_allowed_requires_env_switch(monkeypatch):
    settings = default_settings()
    settings.execution.live_trading_enabled = True
    monkeypatch.delenv("AXIOM_ENABLE_LIVE", raising=False)
    assert live_trading_allowed(settings) is False
    monkeypatch.setenv("AXIOM_ENABLE_LIVE", "0")
    assert live_trading_allowed(settings) is False


@pytest.mark.parametrize("env_value", ["1", "true", "TRUE", "yes", "Yes"])
def test_live_trading_allowed_with_both_switches_truthy(monkeypatch, env_value):
    settings = default_settings()
    settings.execution.live_trading_enabled = True
    monkeypatch.setenv("AXIOM_ENABLE_LIVE", env_value)
    assert live_trading_allowed(settings) is True


@pytest.mark.parametrize("env_value", ["", "0", "false", "no", "on"])
def test_live_trading_allowed_with_falsey_env_values(monkeypatch, env_value):
    settings = default_settings()
    settings.execution.live_trading_enabled = True
    monkeypatch.setenv("AXIOM_ENABLE_LIVE", env_value)
    assert live_trading_allowed(settings) is False


def test_settings_sections_construct_with_defaults():
    assert TradingConfig().max_open_positions == 1
    assert StrategyConfig().swing_length == 3
    assert ExecutionConfig().mode == "paper"
    assert DataConfig().fallback_synthetic is True


def test_trading_defaults_use_full_cross_10_to_100_leverage():
    trading = TradingConfig()
    assert trading.margin_mode == "cross"
    assert trading.max_leverage == 100.0
    assert trading.leverage_min == 10.0
    assert trading.leverage_max == 100.0


def test_strategy_defaults_trailing_stop_atr():
    assert StrategyConfig().trailing_stop_atr == 3.0


def test_trading_rejects_leverage_min_greater_than_max():
    with pytest.raises(ValidationError):
        TradingConfig(leverage_min=50.0, leverage_max=20.0)


def test_trading_rejects_max_leverage_outside_band():
    with pytest.raises(ValidationError):
        TradingConfig(leverage_min=10.0, leverage_max=50.0, max_leverage=100.0)
    with pytest.raises(ValidationError):
        TradingConfig(leverage_min=20.0, leverage_max=50.0, max_leverage=10.0)


def test_trading_rejects_leverage_min_out_of_range():
    with pytest.raises(ValidationError):
        TradingConfig(leverage_min=5.0)
    with pytest.raises(ValidationError):
        TradingConfig(leverage_max=150.0)


def test_trading_rejects_invalid_margin_mode():
    with pytest.raises(ValidationError):
        TradingConfig(margin_mode="portfolio")


def test_execution_default_exchange_is_okx():
    assert ExecutionConfig().exchange == "okx"
