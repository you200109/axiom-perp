"""Tests for shared helpers in ``axiom_perp.utils``."""

from __future__ import annotations

import json
import math
import time

import pytest

from axiom_perp import utils
from axiom_perp.utils import (
    atomic_write_json,
    clamp,
    deep_merge,
    iso_to_ms,
    ms_to_iso,
    round_or_none,
    safe_div,
    seeded_random,
    stable_hash,
    timeframe_to_ms,
    utc_now_ms,
)


def test_timeframe_to_ms_common_units():
    assert timeframe_to_ms("1m") == 60_000
    assert timeframe_to_ms("5m") == 300_000
    assert timeframe_to_ms("15m") == 900_000
    assert timeframe_to_ms("1h") == 3_600_000
    assert timeframe_to_ms("4h") == 14_400_000
    assert timeframe_to_ms("1d") == 86_400_000
    assert timeframe_to_ms("1w") == 604_800_000


def test_timeframe_to_ms_is_case_and_whitespace_insensitive():
    assert timeframe_to_ms(" 15M ") == 900_000
    assert timeframe_to_ms("2H") == 7_200_000


def test_timeframe_to_ms_rejects_empty_string():
    with pytest.raises(ValueError):
        timeframe_to_ms("")
    with pytest.raises(ValueError):
        timeframe_to_ms("   ")


def test_timeframe_to_ms_rejects_unknown_unit():
    with pytest.raises(ValueError):
        timeframe_to_ms("15s")


def test_timeframe_to_ms_rejects_garbage():
    with pytest.raises(ValueError):
        timeframe_to_ms("abc")


def test_clamp_bounds_and_interior():
    assert clamp(5.0, 0.0, 10.0) == 5.0
    assert clamp(-1.0, 0.0, 10.0) == 0.0
    assert clamp(11.0, 0.0, 10.0) == 10.0
    assert clamp(0.0, 0.0, 0.0) == 0.0


def test_safe_div_regular_and_edge_cases():
    assert safe_div(10, 4) == 2.5
    assert safe_div(1, 0, default=-1.0) == -1.0
    assert safe_div(1, float("nan"), default=7.0) == 7.0
    assert safe_div(float("inf"), 1, default=3.0) == 3.0
    assert safe_div(0, 0) == 0.0


def test_round_or_none_handles_non_finite_values():
    assert round_or_none(None) is None
    assert round_or_none(float("nan")) is None
    assert round_or_none(float("inf")) is None
    assert round_or_none(float("-inf")) is None
    assert round_or_none(1.23456) == 1.2346
    assert round_or_none(1.23456, 2) == 1.23


def test_ms_iso_roundtrip():
    ms = 1_700_000_000_000
    iso = ms_to_iso(ms)
    assert iso.endswith("Z")
    assert iso_to_ms(iso) == ms
    assert iso_to_ms(str(ms)) == ms


def test_utc_now_ms_is_close_to_wall_clock():
    now = utc_now_ms()
    assert abs(now - int(time.time() * 1000)) < 5_000


def test_deep_merge_is_recursive_and_does_not_mutate_base():
    base = {"a": {"x": 1, "y": 2}, "b": 3}
    override = {"a": {"y": 20, "z": 30}, "c": 4}
    merged = deep_merge(base, override)
    assert merged == {"a": {"x": 1, "y": 20, "z": 30}, "b": 3, "c": 4}
    assert base == {"a": {"x": 1, "y": 2}, "b": 3}


def test_deep_merge_handles_none_override():
    assert deep_merge({"a": 1}, None) == {"a": 1}


def test_seeded_random_is_reproducible():
    first = [seeded_random(42).random() for _ in range(3)]
    second = [seeded_random(42).random() for _ in range(3)]
    assert first == second
    assert seeded_random(42).random() != seeded_random(43).random()


def test_stable_hash_is_deterministic_and_distinguishes_text():
    assert stable_hash("BTC/USDT:USDT") == stable_hash("BTC/USDT:USDT")
    assert stable_hash("BTC/USDT:USDT") != stable_hash("ETH/USDT:USDT")
    assert isinstance(stable_hash(""), int)
    assert stable_hash("") >= 0


def test_atomic_write_json_writes_payload_without_patch(tmp_path):
    target = tmp_path / "config.json"
    atomic_write_json(target, {"trading": {"risk_per_trade_pct": 2.0}})
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "trading": {"risk_per_trade_pct": 2.0}
    }


def test_atomic_write_json_writes_payload_when_json_injected(tmp_path, monkeypatch):
    monkeypatch.setattr(utils, "json", json, raising=False)
    target = tmp_path / "nested" / "config.json"
    payload = {"a": 1, "b": {"c": "中文"}}
    atomic_write_json(target, payload)
    assert json.loads(target.read_text(encoding="utf-8")) == payload
    leftovers = [p.name for p in target.parent.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_atomic_write_json_overwrites_existing_file(tmp_path, monkeypatch):
    monkeypatch.setattr(utils, "json", json, raising=False)
    target = tmp_path / "state.json"
    atomic_write_json(target, {"version": 1})
    atomic_write_json(target, {"version": 2})
    assert json.loads(target.read_text(encoding="utf-8")) == {"version": 2}
