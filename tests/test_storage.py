"""Tests for the SQLite storage layer."""

from __future__ import annotations

import json


from axiom_perp.storage.db import Storage


def _backtest_payload(run_id: str, *, sharpe: float = 1.0) -> dict:
    return {
        "id": run_id,
        "symbol": "BTC/USDT:USDT",
        "timeframe": "15m",
        "metrics": {"trades": 4, "sharpe": sharpe, "total_return_pct": 1.5},
        "equity_curve": [{"time": 1, "equity": 10_000.0}],
        "trades": [],
    }


def test_storage_creates_expected_tables(tmp_storage):
    rows = tmp_storage._query(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    )
    names = {row["name"] for row in rows}
    assert {
        "runs",
        "backtests",
        "optimizations",
        "paper_snapshots",
        "settings_log",
        "audit_log",
        "engine_state",
    } <= names


def test_save_and_get_backtest_roundtrip(tmp_storage):
    payload = _backtest_payload("bt-1")
    returned = tmp_storage.save_backtest(payload, created_at=100)
    assert returned == "bt-1"
    assert tmp_storage.get_backtest("bt-1") == payload
    assert tmp_storage.get_backtest("missing") is None


def test_save_backtest_upserts_same_id(tmp_storage):
    tmp_storage.save_backtest(_backtest_payload("bt-1", sharpe=1.0), created_at=100)
    tmp_storage.save_backtest(_backtest_payload("bt-1", sharpe=2.5), created_at=200)
    stored = tmp_storage.get_backtest("bt-1")
    assert stored is not None
    assert stored["metrics"]["sharpe"] == 2.5
    rows = tmp_storage.list_backtests()
    assert len(rows) == 1


def test_list_backtests_orders_newest_first_and_limits(tmp_storage):
    tmp_storage.save_backtest(_backtest_payload("bt-1"), created_at=10)
    tmp_storage.save_backtest(_backtest_payload("bt-2"), created_at=20)
    tmp_storage.save_backtest(_backtest_payload("bt-3"), created_at=30)
    rows = tmp_storage.list_backtests()
    assert [row["id"] for row in rows] == ["bt-3", "bt-2", "bt-1"]
    assert rows[0]["metrics"]["sharpe"] == 1.0
    limited = tmp_storage.list_backtests(limit=2)
    assert [row["id"] for row in limited] == ["bt-3", "bt-2"]
    assert "metrics_json" not in limited[0]


def test_start_and_finish_run_records_status_and_summary(tmp_storage):
    tmp_storage.start_run(
        "run-1",
        "backtest",
        symbol="BTC/USDT:USDT",
        timeframe="15m",
        params={"limit": 400},
        started_at=10,
    )
    running = tmp_storage.list_runs("backtest")
    assert len(running) == 1
    assert running[0]["status"] == "running"
    assert json.loads(running[0]["params_json"]) == {"limit": 400}

    tmp_storage.finish_run(
        "run-1", status="done", summary={"trades": 4}, finished_at=20
    )
    finished = tmp_storage.list_runs("backtest")[0]
    assert finished["status"] == "done"
    assert json.loads(finished["summary_json"]) == {"trades": 4}
    assert finished["finished_at"] == 20
    assert tmp_storage.list_runs("optimization") == []


def test_list_runs_without_kind_returns_all_ordered(tmp_storage):
    tmp_storage.start_run("run-1", "backtest", started_at=10)
    tmp_storage.start_run("run-2", "optimization", started_at=30)
    tmp_storage.start_run("run-3", "backtest", started_at=20)
    rows = tmp_storage.list_runs()
    assert [row["id"] for row in rows] == ["run-2", "run-3", "run-1"]
    assert len(tmp_storage.list_runs(limit=2)) == 2


def test_save_get_and_list_optimizations(tmp_storage):
    payload = {
        "id": "opt-1",
        "symbol": "BTC/USDT:USDT",
        "timeframe": "15m",
        "status": "done",
        "best": {"params": {"min_rr": 1.5}, "score": 1.2},
        "results": [],
    }
    assert tmp_storage.save_optimization(payload, created_at=50) == "opt-1"
    assert tmp_storage.get_optimization("opt-1") == payload
    assert tmp_storage.get_optimization("nope") is None
    rows = tmp_storage.list_optimizations()
    assert len(rows) == 1
    assert rows[0]["id"] == "opt-1"
    assert json.loads(rows[0]["best_json"])["params"] == {"min_rr": 1.5}


def test_paper_state_saves_and_loads_latest(tmp_storage):
    assert tmp_storage.load_paper_state() is None
    tmp_storage.save_paper_state({"balance": 10_000.0}, created_at=1)
    tmp_storage.save_paper_state({"balance": 10_500.0}, created_at=2)
    assert tmp_storage.load_paper_state() == {"balance": 10_500.0}


def test_audit_log_records_action_and_detail(tmp_storage):
    tmp_storage.audit("live_order", "blocked", created_at=123)
    tmp_storage.audit("tv_webhook", "accepted", created_at=124)
    rows = tmp_storage._query("SELECT action, detail, created_at FROM audit_log ORDER BY id")
    assert len(rows) == 2
    assert rows[0] == {"action": "live_order", "detail": "blocked", "created_at": 123}
    assert rows[1]["action"] == "tv_webhook"


def test_settings_log_records_patch(tmp_storage):
    patch = {"trading": {"risk_per_trade_pct": 2.0}}
    tmp_storage.log_settings(patch, created_at=77)
    rows = tmp_storage._query("SELECT patch_json, created_at FROM settings_log")
    assert len(rows) == 1
    assert json.loads(rows[0]["patch_json"]) == patch
    assert rows[0]["created_at"] == 77


def test_engine_state_set_and_get_with_default(tmp_storage):
    assert tmp_storage.get_state("missing", "fallback") == "fallback"
    tmp_storage.set_state("cursor", "abc", updated_at=5)
    assert tmp_storage.get_state("cursor") == "abc"
    tmp_storage.set_state("cursor", "def", updated_at=6)
    assert tmp_storage.get_state("cursor") == "def"


def test_storage_persists_across_reopen(tmp_path):
    path = tmp_path / "persist.db"
    first = Storage(path)
    first.save_backtest(_backtest_payload("bt-keep"), created_at=1)
    first.audit("action", "detail", created_at=2)
    first.close()

    second = Storage(path)
    try:
        assert second.get_backtest("bt-keep")["id"] == "bt-keep"
        rows = second._query("SELECT action FROM audit_log")
        assert [row["action"] for row in rows] == ["action"]
    finally:
        second.close()
