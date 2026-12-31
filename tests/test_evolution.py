"""Tests for the self-iteration loop and its adoption gates."""

from __future__ import annotations

import json

import pytest

from axiom_perp.config import EvolutionConfig, Settings
from axiom_perp.optimize.evolution import EvolutionLoop
from axiom_perp.optimize.walker import OptimizerResult


def _report(**overrides) -> OptimizerResult:
    """A synthetic optimizer report that passes every gate by default."""
    best = {
        "params": {"min_confidence": 70.0, "min_rr": 2.0, "swing_length": 4.0},
        "score": 1.5,
        "metrics": {"trades": 20, "sharpe": 1.2, "total_return_pct": 8.0},
        "significance": {"result": {"passed": True}, "null": {}},
        "plateau": {"samples": 10, "profitable_ratio": 0.8, "flat": True},
        "oos_gates": {"gates": {}, "passed": True, "reasons": []},
    }
    best.update(overrides.pop("best", {}))
    return OptimizerResult(
        id="opt-test",
        status=overrides.pop("status", "done"),
        best=best,
        note=overrides.pop("note", ""),
        error=overrides.pop("error", None),
        significance_enabled=True,
    )


class _FakeData:
    source = "synthetic"

    def candles(self, symbol, timeframe, limit=500, force=False):
        return None


class _FakeOptimizer:
    def __init__(self, result: OptimizerResult) -> None:
        self.result = result
        self.settings = None

    def optimize(self, *args, **kwargs):
        return self.result


def _loop(settings: Settings, result: OptimizerResult) -> EvolutionLoop:
    optimizer = _FakeOptimizer(result)
    return EvolutionLoop(settings, data=_FakeData(), optimizer=optimizer)


def test_evolution_config_defaults_off_and_validates():
    config = EvolutionConfig()
    assert config.enabled is False
    assert config.trials == 24
    assert config.limit == 1400
    assert config.min_oos_trades == 8
    assert config.min_oos_sharpe == 0.0
    assert config.min_oos_return_pct == -2.0
    with pytest.raises(Exception):
        EvolutionConfig(trials=0)
    with pytest.raises(Exception):
        EvolutionConfig(limit=10)
    with pytest.raises(Exception):
        EvolutionConfig(interval_minutes=0)
    with pytest.raises(Exception):
        EvolutionConfig(min_oos_trades=-1)


def test_evolution_adopts_when_every_gate_passes(monkeypatch):
    settings = Settings()
    result = _report()
    loop = _loop(settings, result)
    adopted: list[dict] = []

    def fake_save(patch, path=None):
        adopted.append(patch)
        settings.strategy.min_confidence = patch["strategy"]["min_confidence"]
        return settings

    monkeypatch.setattr("axiom_perp.optimize.evolution.save_settings", fake_save)
    report = loop.run_once(seed=1)
    assert report.adopted is True
    assert report.status == "done"
    assert report.params["min_confidence"] == 70.0
    assert report.reasons == ["全部闸门通过，参数已写入 settings.json"]
    assert adopted and adopted[0]["strategy"]["min_confidence"] == 70.0


def test_evolution_rejects_when_significance_fails(monkeypatch):
    settings = Settings()
    result = _report(best={"significance": {"result": {"passed": False}, "null": {}}})
    loop = _loop(settings, result)
    monkeypatch.setattr("axiom_perp.optimize.evolution.save_settings", lambda *a, **k: settings)
    report = loop.run_once(seed=1)
    assert report.adopted is False
    assert "随机对照显著性检验未通过" in report.reasons
    assert report.params == {}


def test_evolution_rejects_when_oos_gates_fail(monkeypatch):
    settings = Settings()
    result = _report(
        best={"oos_gates": {"gates": {}, "passed": False, "reasons": ["样本外成交 2 笔 < 最低 8 笔"]}}
    )
    loop = _loop(settings, result)
    monkeypatch.setattr("axiom_perp.optimize.evolution.save_settings", lambda *a, **k: settings)
    report = loop.run_once(seed=1)
    assert report.adopted is False
    assert "样本外成交 2 笔 < 最低 8 笔" in report.reasons


def test_evolution_rejects_when_plateau_is_not_flat(monkeypatch):
    settings = Settings()
    result = _report(
        best={"plateau": {"samples": 10, "profitable_ratio": 0.2, "flat": False, "note": "参数尖峰（疑似过拟合）"}}
    )
    loop = _loop(settings, result)
    monkeypatch.setattr("axiom_perp.optimize.evolution.save_settings", lambda *a, **k: settings)
    report = loop.run_once(seed=1)
    assert report.adopted is False
    assert any("过拟合" in reason for reason in report.reasons)


def test_evolution_rejects_when_optimizer_failed(monkeypatch):
    settings = Settings()
    result = OptimizerResult(id="opt-x", status="failed", error="数据量不足", best=None)
    loop = _loop(settings, result)
    monkeypatch.setattr("axiom_perp.optimize.evolution.save_settings", lambda *a, **k: settings)
    report = loop.run_once(seed=1)
    assert report.adopted is False
    assert report.status == "failed"
    assert "数据量不足" in report.reasons


def test_evolution_never_adopts_unknown_params(monkeypatch):
    settings = Settings()
    result = _report(best={"params": {"min_confidence": 70.0, "evil": 1.0}})
    loop = _loop(settings, result)
    monkeypatch.setattr("axiom_perp.optimize.evolution.save_settings", lambda *a, **k: settings)
    report = loop.run_once(seed=1)
    assert report.adopted is False
    assert any("白名单" in reason for reason in report.reasons)


def test_evolution_report_is_json_serialisable():
    report = EvolutionLoop(Settings(), data=_FakeData(), optimizer=_FakeOptimizer(_report())).run_once()
    json.dumps(report.to_dict(), ensure_ascii=False)


def test_evolution_history_reads_storage(tmp_storage, monkeypatch):
    settings = Settings()
    loop = EvolutionLoop(settings, data=_FakeData(), optimizer=_FakeOptimizer(_report()), storage=tmp_storage)
    monkeypatch.setattr("axiom_perp.optimize.evolution.save_settings", lambda *a, **k: settings)
    loop.run_once(seed=1)
    history = loop.history(limit=5)
    assert len(history) == 1
    assert history[0]["symbol"] == settings.evolution.symbol
    assert history[0]["adopted"] is True


def test_evolution_api_status_and_run(app_client, monkeypatch):
    runtime = app_client.app.state.runtime
    status = app_client.get("/api/evolution")
    assert status.status_code == 200
    body = status.json()
    assert body["config"]["enabled"] is False
    assert body["config"]["min_oos_trades"] == 8
    assert body["runs"] == []

    def fake_run(payload=None):
        from axiom_perp.optimize.evolution import EvolutionReport

        return EvolutionReport(id="evo-test", symbol="BTC/USDT:USDT", timeframe="1h", adopted=False)

    monkeypatch.setattr(runtime, "run_evolution", fake_run)
    response = app_client.post("/api/evolution/run", json={"seed": 3, "trials": 2})
    assert response.status_code == 200
    report = response.json()
    assert report["id"] == "evo-test"
    assert report["adopted"] is False
