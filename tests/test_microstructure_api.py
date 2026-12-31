"""HTTP-level tests for the microstructure cards (order book, GEX, footprint).

The shared ``app_client`` fixture disables Gate requests through
``AXIOM_MICROSTRUCTURE=off``, so these tests inject a fake client into the
runtime to exercise the happy paths offline.
"""

from __future__ import annotations

import time

import pytest

from axiom_perp.data.gate_micro import GateMicroError

NOW_MS = 1_700_000_000_000
NOW_S = NOW_MS // 1000
# ``gex_snapshot`` stamps ``as_of`` with the real clock, so the fake chain must
# carry expiries in the future relative to *now* (not the fixed NOW_S above).
REAL_NOW_S = int(time.time())


class _FakeMicro:
    """Minimal stand-in for ``GateMicrostructureClient`` (no network)."""

    def __init__(self, *, fail: str | None = None, partial: bool = False) -> None:
        self.enabled = True
        self._fail = fail
        self._partial = partial
        self.book_id = 100
        self.order_book_calls = 0

    def reason(self):
        return None

    def _check(self, family: str) -> None:
        if self._fail == family:
            raise GateMicroError(f"Gate {family} 接口冷却中，稍后自动重试（模拟失败）")

    def contract_info(self, symbol: str) -> dict:
        self._check("contract")
        return {
            "contract": "BTC_USDT",
            "quanto_multiplier": 0.0001,
            "order_price_round": 0.1,
            "order_size_min": 1.0,
            "mark_price": 50_000.0,
            "index_price": 49_990.0,
            "funding_rate": 0.0001,
            "funding_interval": 28800,
        }

    def order_book(self, symbol: str, limit: int = 300) -> dict:
        self._check("order_book")
        self.order_book_calls += 1
        self.book_id += 1
        return {
            "contract": "BTC_USDT",
            "book_id": self.book_id,
            "updated_at": NOW_MS,
            "bids": [(50_000.0, 1_000), (49_990.0, 2_000)],
            "asks": [(50_010.0, 800), (50_020.0, 500)],
        }

    def trades(self, symbol: str, *, minutes: int = 5, max_pages: int | None = None) -> dict:
        self._check("trades")
        rows = [
            {"id": 1, "ts_ms": NOW_MS - 50_000, "price": 50_000.0, "size": 100},
            {"id": 2, "ts_ms": NOW_MS - 40_000, "price": 50_005.0, "size": -40},
            {"id": 3, "ts_ms": NOW_MS - 20_000, "price": 50_010.0, "size": 60},
        ]
        return {
            "contract": "BTC_USDT",
            "trades": rows,
            "pages": 1,
            "partial": self._partial,
            "requested_start": NOW_MS - minutes * 60_000,
            "requested_end": NOW_MS,
            "first_ts": rows[0]["ts_ms"],
            "last_ts": rows[-1]["ts_ms"],
        }

    def option_chain(self, underlying: str) -> dict:
        self._check("options")
        expiry = REAL_NOW_S + 10 * 86_400
        return {
            "underlying": underlying,
            "index_price": 50_000.0,
            "fetched_at": NOW_MS,
            "rows": [
                {
                    "name": "BTC_USDT-20270103-55000-C",
                    "strike": 55_000.0,
                    "is_call": True,
                    "expiration_time": expiry,
                    "gamma": 4.0e-5,
                    "delta": 0.4,
                    "mark_iv": 0.6,
                    "position_size": 100,
                    "multiplier": 0.01,
                    "mark_price": 3000.0,
                    "underlying_price": 50_000.0,
                },
                {
                    "name": "BTC_USDT-20270103-45000-P",
                    "strike": 45_000.0,
                    "is_call": False,
                    "expiration_time": expiry,
                    "gamma": 4.0e-5,
                    "delta": -0.3,
                    "mark_iv": 0.6,
                    "position_size": 100,
                    "multiplier": 0.01,
                    "mark_price": 900.0,
                    "underlying_price": 50_000.0,
                },
            ],
        }

    def close(self) -> None:  # pragma: no cover - no resources to release
        return None


def _install(runtime, fake: _FakeMicro) -> None:
    runtime.micro = fake


# ------------------------------------------------------------------ orderbook
def test_orderbook_endpoint_with_fake_client(app_client):
    runtime = app_client.app.state.runtime
    fake = _FakeMicro()
    _install(runtime, fake)

    response = app_client.get("/api/orderbook", params={"symbol": "BTC/USDT:USDT"})
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is True
    assert body["source"] == "gate"
    assert body["symbol"] == "BTC/USDT:USDT"
    assert body["contract"] == "BTC_USDT"
    assert body["book_id"] == 101
    assert body["updated_at"] == NOW_MS
    assert body["multiplier"] == pytest.approx(0.0001)
    assert body["best_bid"] == pytest.approx(50_000.0)
    assert body["best_ask"] == pytest.approx(50_010.0)
    assert body["price_round"] == pytest.approx(0.1)
    assert body["mark_price"] == pytest.approx(50_000.0)
    assert body["events"] == []  # first snapshot has nothing to compare with
    assert body["monitor"]["snapshots"] == 1
    assert isinstance(body["bid_curve"], list) and body["bid_curve"]
    assert isinstance(body["bands"], list) and body["bands"]
    # The endpoint must not leave a reason on a successful response.
    assert body["reason"] is None


def test_orderbook_monitor_accumulates_events_between_calls(app_client):
    runtime = app_client.app.state.runtime
    fake = _FakeMicro()
    _install(runtime, fake)

    first = app_client.get("/api/orderbook").json()
    second = app_client.get("/api/orderbook").json()
    assert first["monitor"]["snapshots"] == 1
    assert second["monitor"]["snapshots"] == 2
    # The fake returns the same book with a new id -> no size change -> no events.
    assert second["events"] == []
    assert second["recent_events"] == []


def test_orderbook_endpoint_degrades_on_gate_error(app_client):
    runtime = app_client.app.state.runtime
    _install(runtime, _FakeMicro(fail="order_book"))

    response = app_client.get("/api/orderbook")
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is False
    assert "冷却" in body["reason"]
    assert body["events"] == []
    assert body["monitor"] == {}


def test_orderbook_endpoint_is_off_by_default_in_tests(app_client):
    response = app_client.get("/api/orderbook")
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is False
    assert "AXIOM_MICROSTRUCTURE" in body["reason"]


def test_orderbook_endpoint_rejects_out_of_range_limit(app_client):
    assert app_client.get("/api/orderbook", params={"limit": 0}).status_code == 422
    assert app_client.get("/api/orderbook", params={"limit": 301}).status_code == 422


# ------------------------------------------------------------------------ gex
def test_gex_endpoint_with_fake_chain(app_client):
    runtime = app_client.app.state.runtime
    _install(runtime, _FakeMicro())

    response = app_client.get("/api/gex", params={"symbol": "BTC/USDT:USDT"})
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is True
    assert body["source"] == "gate_options"
    assert body["underlying"] == "BTC_USDT"
    assert body["symbol"] == "BTC/USDT:USDT"
    assert body["spot"] == pytest.approx(50_000.0)
    assert body["stats"]["contracts_used"] == 2
    assert body["net_gex"] == pytest.approx(body["call_gex"] + body["put_gex"])
    assert "flip" in body and "regime" in body["flip"]
    assert body["disclaimer"]
    assert any("做市商" in note for note in body["notes"])


def test_gex_endpoint_degrades_on_gate_error(app_client):
    runtime = app_client.app.state.runtime
    _install(runtime, _FakeMicro(fail="options"))

    body = app_client.get("/api/gex").json()
    assert body["available"] is False
    assert "冷却" in body["reason"]
    assert body["underlying"] == "BTC_USDT"


def test_gex_endpoint_off_by_default_in_tests(app_client):
    body = app_client.get("/api/gex").json()
    assert body["available"] is False
    assert "AXIOM_MICROSTRUCTURE" in body["reason"]


# ------------------------------------------------------------------ footprint
def test_footprint_endpoint_uses_signed_trades(app_client):
    runtime = app_client.app.state.runtime
    _install(runtime, _FakeMicro())

    response = app_client.get("/api/footprint", params={"symbol": "BTC/USDT:USDT", "bucket_ms": 120_000})
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is True
    assert body["mode"] == "trades"
    assert body["source"] == "gate"
    assert body["symbol"] == "BTC/USDT:USDT"
    assert body["contract"] == "BTC_USDT"
    assert body["multiplier"] == pytest.approx(0.0001)
    assert body["trades_used"] == 3
    assert body["pages"] == 1
    assert body["partial"] is False
    assert 0.0 <= body["coverage_pct"] <= 100.0
    # 100 buys - 40 sells + 60 buys = 120 contracts * 0.0001 = 0.012 base coin.
    assert body["delta"] == pytest.approx(0.012)
    assert len(body["bars"]) == 1
    assert body["bars"][0]["trades"] == 3
    assert body["bars"][0]["poc"] == pytest.approx(50_000.0)


def test_footprint_endpoint_flags_partial_coverage(app_client):
    runtime = app_client.app.state.runtime
    _install(runtime, _FakeMicro(partial=True))
    body = app_client.get("/api/footprint", params={"bucket_ms": 60_000}).json()
    assert body["partial"] is True
    assert body["coverage_pct"] < 100.0


def test_footprint_endpoint_defaults_bucket_to_timeframe(app_client):
    runtime = app_client.app.state.runtime
    _install(runtime, _FakeMicro())
    body = app_client.get("/api/footprint", params={"timeframe": "15m"}).json()
    assert body["bucket_ms"] == 15 * 60_000
    assert body["mode"] == "trades"


def test_footprint_endpoint_falls_back_to_ohlcv_on_gate_error(app_client):
    runtime = app_client.app.state.runtime
    _install(runtime, _FakeMicro(fail="trades"))

    body = app_client.get("/api/footprint", params={"bucket_ms": 60_000}).json()
    assert body["available"] is True
    assert body["mode"] == "ohlcv_approx"
    assert body["source"] == "synthetic_ohlcv"
    assert "已回退" in body["reason"]
    assert body["bars"]
    assert body["partial"] is False
    assert body["coverage_pct"] == 100.0
    assert body["pages"] == 0


def test_footprint_endpoint_off_by_default_falls_back_to_ohlcv(app_client):
    body = app_client.get("/api/footprint").json()
    assert body["available"] is True
    assert body["mode"] == "ohlcv_approx"
    assert body["source"] == "synthetic_ohlcv"


def test_footprint_endpoint_validates_query_bounds(app_client):
    assert app_client.get("/api/footprint", params={"minutes": 0}).status_code == 422
    assert app_client.get("/api/footprint", params={"minutes": 61}).status_code == 422
    assert app_client.get("/api/footprint", params={"bucket_ms": 999}).status_code == 422
    assert app_client.get("/api/footprint", params={"max_pages": 11}).status_code == 422


# ------------------------------------------------------------------- dashboard
def test_dashboard_embeds_microstructure_cards_with_fake_client(app_client):
    runtime = app_client.app.state.runtime
    _install(runtime, _FakeMicro())

    response = app_client.get("/api/dashboard", params={"symbol": "BTC/USDT:USDT", "timeframe": "15m"})
    assert response.status_code == 200
    body = response.json()
    assert body["orderbook"]["available"] is True
    assert body["orderbook"]["monitor"]["snapshots"] == 1
    assert body["gex"]["available"] is True
    assert body["gex"]["underlying"] == "BTC_USDT"
    assert body["footprint"]["available"] is True
    assert body["footprint"]["mode"] == "trades"
    # The dashboard footprint always reads 1-minute taker-flow buckets, so its
    # granularity does not depend on the chart timeframe.
    assert body["footprint"]["bucket_ms"] == 60_000
    assert body["footprint"]["bars"]


def test_dashboard_microstructure_cards_degrade_to_offline_values(app_client):
    body = app_client.get("/api/dashboard").json()
    assert body["orderbook"]["available"] is False
    assert body["gex"]["available"] is False
    assert body["footprint"]["available"] is True
    assert body["footprint"]["mode"] == "ohlcv_approx"


def test_dashboard_survives_a_crashing_micro_client(app_client):
    class _Broken:
        enabled = True

        def reason(self):
            return None

        def contract_info(self, symbol):
            raise RuntimeError("unexpected")

        def order_book(self, *args, **kwargs):
            raise RuntimeError("unexpected")

        def trades(self, *args, **kwargs):
            raise RuntimeError("unexpected")

        def option_chain(self, underlying):
            raise RuntimeError("unexpected")

        def close(self):
            return None

    runtime = app_client.app.state.runtime
    _install(runtime, _Broken())
    body = app_client.get("/api/dashboard").json()
    assert body["orderbook"]["available"] is False
    assert "订单簿分析失败" in body["orderbook"]["reason"]
    assert body["gex"]["available"] is False
    assert "GEX 计算失败" in body["gex"]["reason"]
    assert body["footprint"]["available"] is True
    assert body["footprint"]["mode"] == "ohlcv_approx"
