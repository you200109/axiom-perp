"""HTTP-level tests for the OKX endpoints (``/api/okx/*``).

The shared ``app_client`` fixture disables OKX requests through
``AXIOM_OKX=off``, so these tests inject a fake client into the runtime to
exercise the happy paths offline.
"""

from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from axiom_perp.data.okx import OkxClient, OkxError

# Fixed unix seconds: every fake payload below is expressed relative to this
# instant, so nothing in this module depends on the wall clock.
FIXED_NOW_S = 1_700_000_100


class _FakeOkx:
    """Minimal stand-in for :class:`OkxClient` (no network)."""

    def __init__(self, *, fail: str | None = None, keys: bool = True) -> None:
        self.enabled = True
        self._fail = fail
        self.private_available = bool(keys)
        self.calls: list[tuple] = []

    def reason(self):
        return None

    def private_reason(self):
        return None if self.private_available else "未配置 OKX API Key / Secret Key / Passphrase，私有数据不可用。"

    def _check(self, family: str) -> None:
        if self._fail == family:
            raise OkxError(f"OKX {family} 接口冷却中（模拟失败）")

    def contract_info(self, symbol: str) -> dict:
        self._check("instruments")
        return {
            "contract": "BTC-USDT-SWAP",
            "quanto_multiplier": 0.01,
            "order_price_round": 0.1,
            "order_size_min": 0.00001,
        }

    def instruments(self, inst_type: str, *, inst_family: str | None = None, inst_id: str | None = None) -> list[dict]:
        self._check("instruments")
        self.calls.append(("instruments", inst_type, inst_family, inst_id))
        rows = []
        if inst_type == "SWAP" and inst_id == "BTC-USDT-SWAP":
            rows.append({"instId": "BTC-USDT-SWAP", "ctVal": 0.01, "ctMult": 1.0, "tickSz": 0.1, "minSz": 0.00001, "state": "live"})
        if inst_type == "OPTION":
            rows.append({"instId": "BTC-USD-260101-33000-C", "stk": 33000.0, "optType": "C", "ctVal": 0.01, "ctMult": 1.0, "expTime": FAR_FUTURE_MS})
            rows.append({"instId": "BTC-USD-260101-55000-P", "stk": 55000.0, "optType": "P", "ctVal": 0.01, "ctMult": 1.0, "expTime": FAR_FUTURE_MS})
        return rows

    def order_book(self, inst_id: str, *, sz: int = 400) -> dict:
        self._check("book")
        return {
            "inst_id": inst_id,
            "book_id": 77,
            "updated_at": 1_700_000_000_000,
            "bids": [(20_000.0, 1_000.0), (19_990.0, 2_000.0)],
            "asks": [(20_010.0, 800.0), (20_020.0, 500.0)],
        }

    def trades(self, inst_id: str, *, minutes: int = 5, max_pages: int | None = None) -> dict:
        self._check("trades")
        rows = [
            {"id": "1", "ts_ms": 1_700_000_000_000, "price": 20_000.0, "size": 100.0},
            {"id": "2", "ts_ms": 1_700_000_010_000, "price": 20_010.0, "size": -40.0},
            {"id": "3", "ts_ms": 1_700_000_020_000, "price": 20_020.0, "size": 60.0},
        ]
        return {
            "inst_id": inst_id,
            "trades": rows,
            "pages": 1,
            "partial": False,
            "requested_start": 1_700_000_000_000,
            "requested_end": 1_700_000_030_000,
            "first_ts": rows[0]["ts_ms"],
            "last_ts": rows[-1]["ts_ms"],
        }

    def candles(self, inst_id: str, *, bar: str, limit: int, **kwargs) -> list[dict]:
        self._check("candles")
        self.calls.append(("candles", inst_id, bar, limit))
        return [
            {"ts": 1_700_000_000_000, "o": 20_000.0, "h": 20_100.0, "l": 19_900.0, "c": 20_050.0, "vol": 100.0, "confirm": 1},
            {"ts": 1_700_000_360_000, "o": 20_050.0, "h": 20_200.0, "l": 20_000.0, "c": 20_150.0, "vol": 200.0, "confirm": 0},
        ]

    def funding_rate(self, inst_id: str) -> dict:
        self._check("funding")
        return {
            "inst_id": inst_id,
            "funding_rate": 0.0001,
            "funding_time_ms": 1_700_000_000_000,
            "next_funding_time_ms": 1_700_028_800_000,
            "sett_funding_rate": 0.0002,
            "sett_state": "settled",
            "ts": 1_700_000_000_000,
        }

    def opt_summary(self, inst_family: str) -> dict:
        self._check("options")
        return {
            "underlying": inst_family,
            "rows": [
                {
                    "inst_id": "BTC-USD-260101-33000-C",
                    "is_call": True,
                    "strike": 33_000.0,
                    "expiry": "260101",
                    "gamma": 0.0002,
                    "gamma_bs": 0.0002,
                    "delta": 0.8,
                    "mark_iv": 0.6,
                    "fwd_px": 33_000.0,
                    "uly": "BTC-USD",
                },
                {
                    "inst_id": "BTC-USD-260101-55000-P",
                    "is_call": False,
                    "strike": 55_000.0,
                    "expiry": "260101",
                    "gamma": 0.0002,
                    "gamma_bs": 0.0002,
                    "delta": -0.2,
                    "mark_iv": 0.6,
                    "fwd_px": 33_000.0,
                    "uly": "BTC-USD",
                },
            ],
            "fetched_at": 1_700_000_000_000,
        }

    def option_open_interest(self, inst_type: str, *, inst_family: str | None = None) -> dict:
        self._check("open_interest")
        return {
            "inst_type": inst_type,
            "rows": [
                {"inst_id": "BTC-USD-260101-33000-C", "oi": 1_000.0, "oi_ccy": 10.0, "oi_usd": 330_000.0, "ts": 1_700_000_000_000},
                {"inst_id": "BTC-USD-260101-55000-P", "oi": 900.0, "oi_ccy": 9.0, "oi_usd": 297_000.0, "ts": 1_700_000_000_000},
            ],
            "fetched_at": 1_700_000_000_000,
        }

    def orders_history(self, inst_type: str, **kwargs) -> list[dict]:
        self._check("orders")
        return [{"ordId": "1", "instId": "BTC-USDT-SWAP", "state": "filled"}]

    def orders_pending(self, inst_type: str | None = None, **kwargs) -> list[dict]:
        self._check("orders_pending")
        self.calls.append(("orders_pending", inst_type))
        return [{"ordId": "p1", "instId": "BTC-USDT-SWAP", "state": "live"}]

    def fills(self, inst_type: str, **kwargs) -> list[dict]:
        self._check("fills")
        return [{"tradeId": "9", "fillPx": "20000", "fillSz": "1", "side": "buy"}]

    def bills(self, **kwargs) -> list[dict]:
        self._check("bills")
        return [{"billId": "b1", "type": "fee", "bal": "-1"}]

    def close(self) -> None:  # pragma: no cover - no resources to release
        return None


def _install(runtime, fake: _FakeOkx) -> None:
    runtime.okx = fake


def test_okx_instruments_endpoint_with_fake_client(app_client):
    runtime = app_client.app.state.runtime
    _install(runtime, _FakeOkx())

    response = app_client.get("/api/okx/instruments", params={"symbol": "BTC/USDT:USDT"})
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is True
    assert body["source"] == "okx"
    assert body["contract"] == "BTC-USDT-SWAP"
    assert body["swap"][0]["instId"] == "BTC-USDT-SWAP"
    assert len(body["options"]) == 2
    assert body["reason"] is None


def test_okx_orderbook_endpoint(app_client):
    runtime = app_client.app.state.runtime
    _install(runtime, _FakeOkx())

    body = app_client.get("/api/okx/orderbook").json()
    assert body["available"] is True
    assert body["source"] == "okx"
    assert body["contract"] == "BTC-USDT-SWAP"
    assert body["book_id"] == 77
    assert body["best_bid"] == pytest.approx(20_000.0)
    assert body["bias"] == "bid_heavy"
    assert body["bands"]


def test_okx_trades_endpoint_builds_footprint(app_client):
    runtime = app_client.app.state.runtime
    _install(runtime, _FakeOkx())

    body = app_client.get("/api/okx/trades").json()
    assert body["available"] is True
    assert body["source"] == "okx"
    assert body["mode"] == "trades"
    assert body["contract"] == "BTC-USDT-SWAP"
    # 100 - 40 + 60 contracts * 0.01 base = 1.2 base coin over 3 minutes.
    assert body["delta"] == pytest.approx(1.2)
    assert body["bars"]
    assert body["pages"] == 1
    assert body["partial"] is False


def test_okx_candles_endpoint_filters_confirmed_and_normalises_bar(app_client):
    runtime = app_client.app.state.runtime
    fake = _FakeOkx()
    _install(runtime, fake)

    body = app_client.get("/api/okx/candles", params={"symbol": "BTC/USDT:USDT", "timeframe": "1h", "limit": 120}).json()
    assert body["available"] is True
    assert len(body["bars"]) == 1
    assert body["bars"][0]["confirm"] == 1
    assert fake.calls[-1] == ("candles", "BTC-USDT-SWAP", "1H", 120)


def test_okx_candles_endpoint_validates_limit(app_client):
    runtime = app_client.app.state.runtime
    _install(runtime, _FakeOkx())
    assert app_client.get("/api/okx/candles", params={"limit": 0}).status_code == 422
    assert app_client.get("/api/okx/candles", params={"limit": 301}).status_code == 422


def test_okx_funding_endpoint(app_client):
    runtime = app_client.app.state.runtime
    _install(runtime, _FakeOkx())

    body = app_client.get("/api/okx/funding").json()
    assert body["available"] is True
    assert body["funding_rate"] == pytest.approx(0.0001)
    assert body["contract"] == "BTC-USDT-SWAP"


def test_okx_gex_endpoint(app_client):
    runtime = app_client.app.state.runtime
    _install(runtime, _FakeOkx())

    body = app_client.get("/api/okx/gex").json()
    assert body["available"] is True
    assert body["source"] == "okx_options"
    assert body["underlying"] == "BTC-USD"
    assert body["stats"]["contracts_used"] == 2
    assert "flip" in body and "regime" in body["flip"]
    assert body["disclaimer"]


def test_okx_private_endpoints_with_keys(app_client):
    runtime = app_client.app.state.runtime
    _install(runtime, _FakeOkx())

    orders = app_client.get("/api/okx/orders").json()
    assert orders["available"] is True
    assert orders["rows"][0]["ordId"] == "1"
    fills = app_client.get("/api/okx/fills").json()
    assert fills["rows"][0]["tradeId"] == "9"
    bills = app_client.get("/api/okx/bills").json()
    assert bills["rows"][0]["billId"] == "b1"


def test_okx_private_endpoints_degrade_without_keys(app_client):
    runtime = app_client.app.state.runtime
    _install(runtime, _FakeOkx(keys=False))

    body = app_client.get("/api/okx/orders").json()
    assert body["available"] is False
    assert "未配置 OKX API Key" in body["reason"]


def test_okx_orders_pending_endpoint_forwards_inst_type(app_client):
    runtime = app_client.app.state.runtime
    fake = _FakeOkx()
    _install(runtime, fake)

    body = app_client.get("/api/okx/orders-pending", params={"inst_type": "spot"}).json()
    assert body["available"] is True
    assert body["source"] == "okx"
    assert body["rows"][0]["ordId"] == "p1"
    assert fake.calls == [("orders_pending", "SPOT")]
    assert app_client.get("/api/okx/orders-pending", params={"inst_type": "BAD"}).status_code == 422


def test_okx_orders_pending_degrades_without_keys_or_on_error(app_client):
    runtime = app_client.app.state.runtime
    _install(runtime, _FakeOkx(keys=False))
    body = app_client.get("/api/okx/orders-pending").json()
    assert body["available"] is False
    assert body["rows"] == []
    assert "未配置 OKX API Key" in body["reason"]

    _install(runtime, _FakeOkx(fail="orders_pending"))
    body = app_client.get("/api/okx/orders-pending").json()
    assert body["available"] is False
    assert "冷却" in body["reason"]


def test_okx_endpoints_off_by_default_in_tests(app_client):
    body = app_client.get("/api/okx/orderbook").json()
    assert body["available"] is False
    assert "AXIOM_OKX" in body["reason"]
    body = app_client.get("/api/okx/gex").json()
    assert body["available"] is False
    assert "AXIOM_OKX" in body["reason"]


def test_okx_endpoints_survive_a_crashing_client(app_client):
    class _Broken:
        enabled = True
        private_available = False

        def reason(self):
            return None

        def private_reason(self):
            return None

        def contract_info(self, symbol):
            raise RuntimeError("unexpected")

        def order_book(self, *args, **kwargs):
            raise RuntimeError("unexpected")

        def trades(self, *args, **kwargs):
            raise RuntimeError("unexpected")

        def candles(self, *args, **kwargs):
            raise RuntimeError("unexpected")

        def funding_rate(self, inst_id):
            raise RuntimeError("unexpected")

        def instruments(self, *args, **kwargs):
            raise RuntimeError("unexpected")

        def opt_summary(self, inst_family):
            raise RuntimeError("unexpected")

        def option_open_interest(self, inst_type, **kwargs):
            raise RuntimeError("unexpected")

        def orders_history(self, *args, **kwargs):
            raise RuntimeError("unexpected")

        def close(self):
            return None

    runtime = app_client.app.state.runtime
    _install(runtime, _Broken())

    orderbook = app_client.get("/api/okx/orderbook").json()
    assert orderbook["available"] is False
    assert "OKX 订单簿分析失败" in orderbook["reason"]

    gex = app_client.get("/api/okx/gex").json()
    assert gex["available"] is False
    assert "OKX GEX 计算失败" in gex["reason"]

    # The footprint path falls back to the OHLCV approximation.
    trades = app_client.get("/api/okx/trades").json()
    assert trades["available"] is True
    assert trades["mode"] == "ohlcv_approx"
    assert "已回退" in trades["reason"]


# ------------------------------------------------------------- route bounds
def test_okx_route_422_bounds(app_client):
    runtime = app_client.app.state.runtime
    _install(runtime, _FakeOkx())
    # orderbook sz
    assert app_client.get("/api/okx/orderbook", params={"sz": 0}).status_code == 422
    assert app_client.get("/api/okx/orderbook", params={"sz": 401}).status_code == 422
    assert app_client.get("/api/okx/orderbook", params={"sz": 400}).status_code == 200
    assert app_client.get("/api/okx/orderbook", params={"sz": 1}).status_code == 200
    # trades minutes / max_pages
    assert app_client.get("/api/okx/trades", params={"minutes": 0}).status_code == 422
    assert app_client.get("/api/okx/trades", params={"minutes": 61}).status_code == 422
    assert app_client.get("/api/okx/trades", params={"minutes": 60}).status_code == 200
    assert app_client.get("/api/okx/trades", params={"max_pages": 0}).status_code == 422
    assert app_client.get("/api/okx/trades", params={"max_pages": 11}).status_code == 422
    assert app_client.get("/api/okx/trades", params={"max_pages": 10}).status_code == 200
    # candles limit
    assert app_client.get("/api/okx/candles", params={"limit": 0}).status_code == 422
    assert app_client.get("/api/okx/candles", params={"limit": 301}).status_code == 422
    assert app_client.get("/api/okx/candles", params={"limit": 300}).status_code == 200
    # inst_type validation (case-insensitive, plain instrument types only)
    assert app_client.get("/api/okx/orders", params={"inst_type": "BAD"}).status_code == 422
    assert app_client.get("/api/okx/fills", params={"inst_type": "bad"}).status_code == 422
    assert app_client.get("/api/okx/orders", params={"inst_type": "swap"}).status_code == 200
    assert app_client.get("/api/okx/fills", params={"inst_type": "OPTION"}).status_code == 200
    body = app_client.get("/api/okx/orders", params={"inst_type": "BAD"}).json()
    assert "SPOT" in body["detail"]


def test_okx_candles_default_timeframe_and_case_normalisation(app_client):
    runtime = app_client.app.state.runtime
    fake = _FakeOkx()
    _install(runtime, fake)

    # Empty timeframe falls back to runtime.settings.trading.timeframe (15m).
    app_client.get("/api/okx/candles").json()
    assert fake.calls[-1] == ("candles", "BTC-USDT-SWAP", "15m", 120)
    # A trailing h/d/w is uppercased into OKX notation.
    for raw, expected in (("1h", "1H"), ("4h", "4H"), ("1d", "1D"), ("1w", "1W"), ("1m", "1m")):
        app_client.get("/api/okx/candles", params={"timeframe": raw}).json()
        assert fake.calls[-1] == ("candles", "BTC-USDT-SWAP", expected, 120)
    body = app_client.get("/api/okx/candles", params={"timeframe": "1h", "limit": 120}).json()
    assert body["available"] is True
    assert len(body["bars"]) == 1
    assert body["bars"][0]["confirm"] == 1


def test_okx_candles_endpoint_all_unconfirmed_degrades(app_client):
    runtime = app_client.app.state.runtime

    class _UnconfirmedOkx(_FakeOkx):
        def candles(self, inst_id: str, *, bar: str, limit: int, **kwargs) -> list[dict]:
            self.calls.append(("candles", inst_id, bar, limit))
            return [
                {"ts": 1_700_000_000_000, "o": 20_000.0, "h": 20_100.0, "l": 19_900.0, "c": 20_050.0, "vol": 100.0, "confirm": 0},
                {"ts": 1_700_000_360_000, "o": 20_050.0, "h": 20_200.0, "l": 20_000.0, "c": 20_150.0, "vol": 200.0, "confirm": 0},
            ]

    _install(runtime, _UnconfirmedOkx())
    body = app_client.get("/api/okx/candles").json()
    assert body["available"] is False
    assert body["reason"] == "OKX K 线没有已确认的记录。"
    assert body["bars"] == []


def test_okx_orders_endpoint_forwards_archive_and_inst_type(app_client):
    runtime = app_client.app.state.runtime

    class _RecordingOkx(_FakeOkx):
        def __init__(self):
            super().__init__()
            self.order_calls: list[dict] = []

        def orders_history(self, inst_type: str, **kwargs) -> list[dict]:
            self.order_calls.append({"inst_type": inst_type, **kwargs})
            return [{"ordId": "a1", "instId": "BTC-USDT-SWAP", "state": "filled"}]

    fake = _RecordingOkx()
    _install(runtime, fake)
    body = app_client.get("/api/okx/orders", params={"archive": "true", "inst_type": "spot"}).json()
    assert body["available"] is True
    assert body["rows"][0]["ordId"] == "a1"
    assert fake.order_calls == [{"inst_type": "SPOT", "archive": True}]


def test_okx_private_routes_return_available_false_when_client_raises(app_client):
    runtime = app_client.app.state.runtime

    class _RaisingOkx(_FakeOkx):
        def orders_history(self, inst_type: str, **kwargs) -> list[dict]:
            raise OkxError("OKX /api/v5/trade/orders-history 接口冷却中（模拟失败）")

        def orders_pending(self, inst_type: str | None = None, **kwargs) -> list[dict]:
            raise OkxError("OKX orders-pending 请求失败: boom")

        def fills(self, inst_type: str, **kwargs) -> list[dict]:
            raise OkxError("OKX fills 请求失败: boom")

        def bills(self, **kwargs) -> list[dict]:
            raise RuntimeError("exploded")

    _install(runtime, _RaisingOkx())

    orders = app_client.get("/api/okx/orders").json()
    assert orders["available"] is False
    assert orders["rows"] == []
    assert "订单簿" not in orders["reason"]

    pending = app_client.get("/api/okx/orders-pending").json()
    assert pending["available"] is False
    assert pending["rows"] == []
    assert "OKX orders-pending 请求失败" in pending["reason"]

    fills = app_client.get("/api/okx/fills").json()
    assert fills["available"] is False
    assert fills["rows"] == []
    assert "OKX fills 请求失败" in fills["reason"]

    bills = app_client.get("/api/okx/bills").json()
    assert bills["available"] is False
    assert bills["rows"] == []
    assert "OKX 私有数据获取失败" in bills["reason"]
    assert "exploded" in bills["reason"]


# --------------------------------------------------------- GEX row building
# NOTE: ``AppState.okx_gex_snapshot`` stamps ``as_of`` with the wall clock
# (utc_now_ms // 1000) and the GEX engine drops rows expiring before ``as_of``.
# Every fake expiry below therefore sits in the far future (2099-01-01) so the
# test stays deterministic regardless of when it runs.
FAR_FUTURE_MS = int(datetime(2099, 1, 1, 8, 0, tzinfo=timezone.utc).timestamp() * 1000)


class _GexFakeOkx(_FakeOkx):
    """Fake client whose option chain is configurable per test."""

    def __init__(self, *, instrument_rows, summary_rows, oi_rows):
        super().__init__()
        self._instrument_rows = instrument_rows
        self._summary_rows = summary_rows
        self._oi_rows = oi_rows

    def instruments(self, inst_type: str, *, inst_family: str | None = None, inst_id: str | None = None) -> list[dict]:
        self.calls.append(("instruments", inst_type, inst_family, inst_id))
        if inst_type == "OPTION":
            return self._instrument_rows
        return super().instruments(inst_type, inst_family=inst_family, inst_id=inst_id)

    def opt_summary(self, inst_family: str) -> dict:
        self.calls.append(("opt_summary", inst_family))
        return {"underlying": inst_family, "rows": self._summary_rows, "fetched_at": FIXED_NOW_S * 1000}

    def option_open_interest(self, inst_type: str, *, inst_family: str | None = None) -> dict:
        self.calls.append(("open_interest", inst_type, inst_family))
        return {"inst_type": inst_type, "rows": self._oi_rows, "fetched_at": FIXED_NOW_S * 1000}


def test_okx_gex_gamma_prefers_bs_and_expiry_falls_back_to_yymmdd_8am_utc(app_client):
    runtime = app_client.app.state.runtime
    # "990309" resolves via the YYMMDD fallback to 2099-03-09 08:00:00 UTC
    # (expTime is 0/missing for both contracts). It is in the future relative
    # to the wall-clock ``as_of`` the state stamps, so the engine keeps it.
    expiry_s = int(datetime(2099, 3, 9, 8, 0, tzinfo=timezone.utc).timestamp())
    fake = _GexFakeOkx(
        instrument_rows=[
            {"instId": "BTC-USD-990309-33000-C", "stk": 33000.0, "optType": "C", "ctVal": 0.01, "ctMult": 1.0, "expTime": 0},
            {"instId": "BTC-USD-990309-55000-P", "stk": 55000.0, "optType": "P", "ctVal": 0.01, "ctMult": 1.0},
        ],
        summary_rows=[
            # gamma_bs wins over the raw gamma when both are present.
            {"inst_id": "BTC-USD-990309-33000-C", "is_call": True, "strike": 33_000.0, "expiry": "990309",
             "gamma": 0.0002, "gamma_bs": 0.0003, "delta": 0.8, "mark_iv": 0.6, "fwd_px": 33_000.0},
            # gamma_bs only.
            {"inst_id": "BTC-USD-990309-55000-P", "is_call": False, "strike": 55_000.0, "expiry": "990309",
             "gamma": None, "gamma_bs": 0.0002, "delta": -0.2, "mark_iv": 0.6, "fwd_px": 33_000.0},
        ],
        oi_rows=[
            {"inst_id": "BTC-USD-990309-33000-C", "oi": 1_000.0},
            {"inst_id": "BTC-USD-990309-55000-P", "oi": 900.0},
        ],
    )
    _install(runtime, fake)

    body = app_client.get("/api/okx/gex").json()
    assert body["available"] is True
    assert body["stats"]["contracts_used"] == 2
    # The call bucket's net_gex must reflect the BS gamma (0.0003), not raw (0.0002).
    call_row, put_row = body["profile"]  # strikes sorted ascending
    assert call_row["strike"] == pytest.approx(33_000.0)
    assert put_row["strike"] == pytest.approx(55_000.0)
    # 0.0003 * 10 coin * 33000^2 * 0.01 vs 0.0002 * 9 coin * 33000^2 * 0.01.
    assert call_row["net_gex"] == pytest.approx(0.0003 * 10.0 * 33_000**2 * 0.01, rel=1e-6)
    assert put_row["net_gex"] == pytest.approx(-0.0002 * 9.0 * 33_000**2 * 0.01, rel=1e-6)
    assert body["net_gex"] == pytest.approx(body["call_gex"] + body["put_gex"])
    assert len(body["expiries"]) == 1
    expiry_row = body["expiries"][0]
    assert expiry_row["expiration_time"] == expiry_s
    assert expiry_row["contracts"] == 2
    assert expiry_row["oi_contracts"] == pytest.approx(1900.0)  # 1000 + 900 contracts


def test_okx_gex_gamma_falls_back_to_raw_when_bs_missing(app_client):
    runtime = app_client.app.state.runtime
    fake = _GexFakeOkx(
        instrument_rows=[
            {"instId": "BTC-USD-260101-33000-C", "stk": 33000.0, "optType": "C", "ctVal": 0.01, "ctMult": 1.0, "expTime": FAR_FUTURE_MS},
            {"instId": "BTC-USD-260101-55000-P", "stk": 55000.0, "optType": "P", "ctVal": 0.01, "ctMult": 1.0, "expTime": FAR_FUTURE_MS},
        ],
        summary_rows=[
            # No gamma_bs at all -> the raw gamma field is used.
            {"inst_id": "BTC-USD-260101-33000-C", "is_call": True, "strike": 33_000.0, "expiry": "260101",
             "gamma": 0.0004, "delta": 0.8, "mark_iv": 0.6, "fwd_px": 33_000.0},
            {"inst_id": "BTC-USD-260101-55000-P", "is_call": False, "strike": 55_000.0, "expiry": "260101",
             "gamma": 0.0004, "delta": -0.2, "mark_iv": 0.6, "fwd_px": 33_000.0},
        ],
        oi_rows=[
            {"inst_id": "BTC-USD-260101-33000-C", "oi": 1_000.0},
            {"inst_id": "BTC-USD-260101-55000-P", "oi": 1_000.0},
        ],
    )
    _install(runtime, fake)

    body = app_client.get("/api/okx/gex").json()
    assert body["available"] is True
    assert body["stats"]["contracts_used"] == 2
    call_row, _ = body["profile"]
    assert call_row["net_gex"] == pytest.approx(0.0004 * 10.0 * 33_000**2 * 0.01, rel=1e-6)
    assert body["net_gex"] == pytest.approx(body["call_gex"] + body["put_gex"])


def test_okx_gex_mark_iv_passes_through_unscaled(app_client):
    runtime = app_client.app.state.runtime
    expiry_ms = FAR_FUTURE_MS
    # Call 33000 (OI 1000) + put 30000 (OI 900), both IV 1.555: with the
    # pass-through IV the repriced BS curve has no zero crossing; a /100-scaled
    # IV (0.01555) would produce one, so the two outputs are distinguishable.
    fake = _GexFakeOkx(
        instrument_rows=[
            {"instId": "BTC-USD-260101-33000-C", "stk": 33000.0, "optType": "C", "ctVal": 0.01, "ctMult": 1.0, "expTime": expiry_ms},
            {"instId": "BTC-USD-260101-30000-P", "stk": 30000.0, "optType": "P", "ctVal": 0.01, "ctMult": 1.0, "expTime": expiry_ms},
        ],
        summary_rows=[
            # decimal fraction like Gate's mark_iv: must NOT become 0.01555.
            {"inst_id": "BTC-USD-260101-33000-C", "is_call": True, "strike": 33_000.0, "expiry": "260101",
             "gamma": 0.0002, "gamma_bs": 0.0002, "delta": 0.8, "mark_iv": 1.555, "fwd_px": 33_000.0},
            {"inst_id": "BTC-USD-260101-30000-P", "is_call": False, "strike": 30_000.0, "expiry": "260101",
             "gamma": 0.0002, "gamma_bs": 0.0002, "delta": -0.2, "mark_iv": 1.555, "fwd_px": 33_000.0},
        ],
        oi_rows=[
            {"inst_id": "BTC-USD-260101-33000-C", "oi": 1_000.0},
            {"inst_id": "BTC-USD-260101-30000-P", "oi": 900.0},
        ],
    )
    _install(runtime, fake)

    body = app_client.get("/api/okx/gex").json()
    assert body["available"] is True
    assert body["stats"]["contracts_used"] == 2
    # The endpoint output must equal the GEX engine fed with mark_iv 1.555
    # verbatim; had state divided by 100 the repriced flip would differ.
    from axiom_perp.analysis.gex import compute_gex_from_payload

    def _engine(iv: float) -> dict:
        return compute_gex_from_payload(
            {
                "underlying": "BTC-USD",
                "index_price": None,
                "rows": [
                    {
                        "name": "BTC-USD-260101-33000-C", "strike": 33_000.0, "is_call": True,
                        "expiration_time": expiry_ms // 1000, "gamma": 0.0002, "delta": 0.8,
                        "mark_iv": iv, "position_size": 1_000.0, "multiplier": 0.01,
                        "mark_price": None, "underlying_price": 33_000.0,
                    },
                    {
                        "name": "BTC-USD-260101-30000-P", "strike": 30_000.0, "is_call": False,
                        "expiration_time": expiry_ms // 1000, "gamma": 0.0002, "delta": -0.2,
                        "mark_iv": iv, "position_size": 900.0, "multiplier": 0.01,
                        "mark_price": None, "underlying_price": 33_000.0,
                    },
                ],
            },
            now_s=float(body["as_of"]),
        )

    expected = _engine(1.555)
    scaled = _engine(0.01555)
    assert body["net_gex"] == pytest.approx(expected["net_gex"])
    assert body["net_gex_per_dollar"] == pytest.approx(expected["net_gex_per_dollar"])
    assert body["flip"] == expected["flip"]
    assert body["net_gex"] == pytest.approx(body["call_gex"] + body["put_gex"])
    # The repriced curve consumes mark_iv directly: the two IV conventions
    # must produce different flip blocks, and the response matches 1.555.
    assert expected["flip"] != scaled["flip"]
    assert scaled["flip"]["repriced"] is not None
    assert body["flip"]["repriced"] is None
    assert body["flip"]["method"] == "ladder"
    assert body["flip"] != scaled["flip"]


def test_okx_gex_skips_rows_without_oi_and_reports_empty_chain(app_client):
    runtime = app_client.app.state.runtime

    # No matching OI rows: every summary row is dropped -> unavailable.
    fake = _GexFakeOkx(
        instrument_rows=[
            {"instId": "BTC-USD-260101-33000-C", "stk": 33000.0, "optType": "C", "ctVal": 0.01, "ctMult": 1.0, "expTime": FAR_FUTURE_MS},
        ],
        summary_rows=[
            {"inst_id": "BTC-USD-260101-33000-C", "is_call": True, "strike": 33_000.0, "expiry": "260101",
             "gamma": 0.0002, "mark_iv": 0.6, "fwd_px": 33_000.0},
        ],
        oi_rows=[
            {"inst_id": "BTC-USD-99999999-99999-X", "oi": 500.0},  # different contract
            {"inst_id": "BTC-USD-260101-33000-C", "oi": 0},  # non-positive OI
        ],
    )
    _install(runtime, fake)
    body = app_client.get("/api/okx/gex").json()
    assert body["available"] is False
    assert body["reason"] == "OKX 期权链没有可用的持仓与 Gamma 数据。"
    assert body["source"] == "okx_options"


def test_okx_gex_skips_nonpositive_multiplier_and_expired_rows(app_client):
    runtime = app_client.app.state.runtime
    fake = _GexFakeOkx(
        instrument_rows=[
            # multiplier 0 -> skipped
            {"instId": "BTC-USD-260101-33000-C", "stk": 33000.0, "optType": "C", "ctVal": 0.0, "ctMult": 1.0, "expTime": FAR_FUTURE_MS},
            # expiry in the past -> skipped by the GEX engine
            {"instId": "BTC-USD-200101-55000-P", "stk": 55000.0, "optType": "P", "ctVal": 0.01, "ctMult": 1.0, "expTime": int((FIXED_NOW_S - 86_400) * 1000)},
        ],
        summary_rows=[
            {"inst_id": "BTC-USD-260101-33000-C", "is_call": True, "strike": 33_000.0, "expiry": "260101",
             "gamma": 0.0002, "mark_iv": 0.6, "fwd_px": 33_000.0},
            {"inst_id": "BTC-USD-200101-55000-P", "is_call": False, "strike": 55_000.0, "expiry": "200101",
             "gamma": 0.0002, "mark_iv": 0.6, "fwd_px": 33_000.0},
        ],
        oi_rows=[
            {"inst_id": "BTC-USD-260101-33000-C", "oi": 1_000.0},
            {"inst_id": "BTC-USD-200101-55000-P", "oi": 1_000.0},
        ],
    )
    _install(runtime, fake)
    body = app_client.get("/api/okx/gex").json()
    assert body["available"] is False
    # The multiplier-0 row is dropped by the state filter; the expired row
    # reaches the GEX engine, which drops it and returns its own reason
    # (the engine bails out before filling ``stats``).
    assert body["reason"] == "期权链没有可用的持仓与 Gamma 数据。"
    assert "stats" not in body


def test_okx_gex_skips_rows_without_expiry(app_client):
    runtime = app_client.app.state.runtime
    fake = _GexFakeOkx(
        instrument_rows=[
            # No expTime and no parseable expiry on the summary row -> skipped.
            {"instId": "BTC-USD-260101-33000-C", "stk": 33000.0, "optType": "C", "ctVal": 0.01, "ctMult": 1.0, "expTime": 0},
            # Invalid calendar date in the fallback (month 13) -> skipped.
            {"instId": "BTC-USD-261301-55000-P", "stk": 55000.0, "optType": "P", "ctVal": 0.01, "ctMult": 1.0, "expTime": 0},
        ],
        summary_rows=[
            {"inst_id": "BTC-USD-260101-33000-C", "is_call": True, "strike": 33_000.0, "expiry": "",
             "gamma": 0.0002, "mark_iv": 0.6, "fwd_px": 33_000.0},
            {"inst_id": "BTC-USD-261301-55000-P", "is_call": False, "strike": 55_000.0, "expiry": "261301",
             "gamma": 0.0002, "mark_iv": 0.6, "fwd_px": 33_000.0},
        ],
        oi_rows=[
            {"inst_id": "BTC-USD-260101-33000-C", "oi": 1_000.0},
            {"inst_id": "BTC-USD-261301-55000-P", "oi": 1_000.0},
        ],
    )
    _install(runtime, fake)
    body = app_client.get("/api/okx/gex").json()
    assert body["available"] is False
    assert body["reason"] == "OKX 期权链没有可用的持仓与 Gamma 数据。"


def test_okx_private_snapshot_missing_keys_reports_reason(app_client):
    runtime = app_client.app.state.runtime
    fake = _FakeOkx(keys=False)
    _install(runtime, fake)
    for path in ("/api/okx/orders", "/api/okx/fills", "/api/okx/bills"):
        body = app_client.get(path).json()
        assert body["available"] is False
        assert "未配置 OKX API Key" in body["reason"]
        assert body["rows"] == []


def test_okx_private_snapshot_empty_rows_is_still_available(app_client):
    runtime = app_client.app.state.runtime

    class _EmptyOkx(_FakeOkx):
        def orders_history(self, inst_type: str, **kwargs) -> list[dict]:
            return []

        def fills(self, inst_type: str, **kwargs) -> list[dict]:
            return []

        def bills(self, **kwargs) -> list[dict]:
            return []

    _install(runtime, _EmptyOkx())
    for path in ("/api/okx/orders", "/api/okx/fills", "/api/okx/bills"):
        body = app_client.get(path).json()
        assert body["available"] is True
        assert body["reason"] is None
        assert body["rows"] == []


# ------------------------------------------------- end-to-end (real client)
def test_okx_end_to_end_with_real_client_over_mock_transport(app_client):
    """Route -> AppState -> real OkxClient -> raw OKX-shaped payloads.

    Installs the genuine ``OkxClient`` (MockTransport + fixed clock) on
    ``runtime.okx`` and checks the state/client key contract.
    """
    runtime = app_client.app.state.runtime
    now = [float(FIXED_NOW_S)]
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        path = request.url.path
        if path == "/api/v5/public/instruments":
            inst_type = dict(request.url.params)["instType"]
            if inst_type == "OPTION":
                rows = [
                    {"instId": "BTC-USD-260101-33000-C", "instType": "OPTION", "instFamily": "BTC-USD", "uly": "BTC-USD", "stk": "33000", "optType": "C", "ctVal": "0.01", "ctMult": "1", "ctValCcy": "BTC", "tickSz": "0.1", "expTime": str(FAR_FUTURE_MS), "state": "live"},
                    {"instId": "BTC-USD-260101-55000-P", "instType": "OPTION", "instFamily": "BTC-USD", "uly": "BTC-USD", "stk": "55000", "optType": "P", "ctVal": "0.01", "ctMult": "1", "ctValCcy": "BTC", "tickSz": "0.1", "expTime": str(FAR_FUTURE_MS), "state": "live"},
                ]
            else:
                rows = [
                    {"instId": "BTC-USDT-SWAP", "instType": "SWAP", "instFamily": "BTC-USD", "uly": "BTC-USD", "ctVal": "0.01", "ctMult": "1", "ctValCcy": "USDT", "tickSz": "0.1", "minSz": "0.00001", "lotSz": "0.00001", "state": "live"},
                ]
            return httpx.Response(200, json={"code": "0", "msg": "", "data": rows})
        if path == "/api/v5/market/books":
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "msg": "",
                    "data": [
                        {
                            "asks": [["20020.0", "500.0", "1", "0.001"], ["20010.0", "800.0", "2", "0.001"]],
                            "bids": [["19990.0", "2000.0", "3", "0.001"], ["20000.0", "1000.0", "4", "0.001"]],
                            "ts": str(int(now[0] * 1000)),
                            "seqId": 4242,
                        }
                    ],
                },
            )
        if path == "/api/v5/market/history-trades":
            after = dict(request.url.params).get("after")
            base_ms = int(now[0] * 1000)
            if after is None:
                # A full page (100 rows) so the walk continues to page 2. The
                # 98 filler rows are in-window but carry sz=0, which the
                # footprint skips (zero size); only the last two trades count.
                rows = [
                    {"instId": "BTC-USDT-SWAP", "tradeId": str(1000 + index), "side": "buy", "sz": "0", "px": "20000", "ts": str(base_ms - 30_000 - index * 1000)}
                    for index in range(98)
                ] + [
                    {"instId": "BTC-USDT-SWAP", "tradeId": "3", "side": "buy", "sz": "60", "px": "20020", "ts": str(base_ms)},
                    {"instId": "BTC-USDT-SWAP", "tradeId": "2", "side": "sell", "sz": "40", "px": "20010", "ts": str(base_ms - 10_000)},
                ]
                return httpx.Response(200, json={"code": "0", "msg": "", "data": rows})
            # One row older than the 5-minute window start: excluded from
            # ``trades`` (it only drives the stop condition).
            rows = [
                {"instId": "BTC-USDT-SWAP", "tradeId": "1", "side": "buy", "sz": "100", "px": "20000", "ts": str(base_ms - 400_000)},
            ]
            return httpx.Response(200, json={"code": "0", "msg": "", "data": rows})
        if path == "/api/v5/market/candles":
            base_ms = int(now[0] * 1000)
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "msg": "",
                    "data": [
                        [str(base_ms), "20000", "20100", "19900", "20050", "100", "1000", "100000", "1"],
                        [str(base_ms + 60_000), "20050", "20200", "20000", "20150", "200", "2000", "200000", "0"],
                    ],
                },
            )
        if path == "/api/v5/public/opt-summary":
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "msg": "",
                    "data": [
                        {"instId": "BTC-USD-260101-33000-C", "uly": "BTC-USD", "gamma": "0.0002", "gammaBS": "0.0002", "delta": "0.8", "markVol": "0.6", "fwdPx": "33000"},
                        {"instId": "BTC-USD-260101-55000-P", "uly": "BTC-USD", "gamma": "0.0002", "gammaBS": "0.0002", "delta": "-0.2", "markVol": "0.6", "fwdPx": "33000"},
                    ],
                },
            )
        if path == "/api/v5/public/open-interest":
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "msg": "",
                    "data": [
                        {"instId": "BTC-USD-260101-33000-C", "oi": "1000", "oiCcy": "10", "oiUsd": "330000", "ts": str(int(now[0] * 1000))},
                        {"instId": "BTC-USD-260101-55000-P", "oi": "1000", "oiCcy": "10", "oiUsd": "330000", "ts": str(int(now[0] * 1000))},
                    ],
                },
            )
        return httpx.Response(200, json={"code": "0", "msg": "", "data": []})

    client = OkxClient(
        enabled=True,
        transport=httpx.MockTransport(handler),
        clock=lambda: now[0],
        trades_ttl_seconds=0.0,
    )
    runtime.okx = client

    book = app_client.get("/api/okx/orderbook").json()
    assert book["available"] is True
    assert book["source"] == "okx"
    assert book["contract"] == "BTC-USDT-SWAP"
    assert book["book_id"] == 4242
    assert book["best_bid"] == pytest.approx(20000.0)
    assert book["best_ask"] == pytest.approx(20010.0)
    assert book["bias"] == "bid_heavy"  # 20000 + 19990 vs 20010 + 20020 notional
    assert book["bands"]

    trades = app_client.get("/api/okx/trades").json()
    assert trades["available"] is True
    assert trades["mode"] == "trades"
    assert trades["contract"] == "BTC-USDT-SWAP"
    # Only the two in-window trades (60 - 40) contracts * 0.01 = 0.2 base coin;
    # the 100-contract row older than the window start is excluded.
    assert trades["delta"] == pytest.approx(0.2)
    assert trades["multiplier"] == pytest.approx(0.01)
    assert trades["requested_start"] == (FIXED_NOW_S - 300) * 1000
    assert trades["requested_end"] == FIXED_NOW_S * 1000
    assert trades["pages"] == 2
    assert trades["partial"] is False
    assert trades["trades_used"] == 2  # the 98 sz=0 filler rows are skipped
    assert trades["first_ts"] >= trades["requested_start"]
    assert trades["bars"]

    gex = app_client.get("/api/okx/gex").json()
    assert gex["available"] is True
    assert gex["source"] == "okx_options"
    assert gex["underlying"] == "BTC-USD"
    assert gex["stats"]["contracts_used"] == 2
    assert gex["stats"]["oi_contracts"] == pytest.approx(2000.0)  # 1000 + 1000 contracts
    assert gex["net_gex"] == pytest.approx(gex["call_gex"] + gex["put_gex"])
    assert gex["disclaimer"]
    # Both option contracts share one expiry (YYMMDD/expTime both fine here).
    assert [row["contracts"] for row in gex["expiries"]] == [2]
    assert "/api/v5/public/opt-summary" in seen_paths
    assert "/api/v5/public/open-interest" in seen_paths


def test_okx_funding_endpoint_empty_rows_degrades(app_client):
    runtime = app_client.app.state.runtime

    class _EmptyFundingOkx(_FakeOkx):
        def funding_rate(self, inst_id: str) -> dict:
            raise OkxError(f"OKX 资金费率数据为空: {inst_id}")

    _install(runtime, _EmptyFundingOkx())
    body = app_client.get("/api/okx/funding").json()
    assert body["available"] is False
    assert body["reason"] == "OKX 资金费率数据为空: BTC-USDT-SWAP"


def test_okx_instruments_endpoint_empty_lists_degrades(app_client):
    runtime = app_client.app.state.runtime

    class _EmptyInstrumentsOkx(_FakeOkx):
        def instruments(self, inst_type: str, *, inst_family: str | None = None, inst_id: str | None = None) -> list[dict]:
            return []

    _install(runtime, _EmptyInstrumentsOkx())
    body = app_client.get("/api/okx/instruments", params={"symbol": "BTC/USDT:USDT"}).json()
    assert body["available"] is False
    assert body["reason"] == "OKX 未返回该标的的合约列表。"


def test_okx_instruments_endpoint_swap_only_is_available(app_client):
    runtime = app_client.app.state.runtime

    class _SwapOnlyOkx(_FakeOkx):
        def instruments(self, inst_type: str, *, inst_family: str | None = None, inst_id: str | None = None) -> list[dict]:
            if inst_type == "OPTION":
                return []
            return [{"instId": "BTC-USDT-SWAP", "ctVal": 0.01, "ctMult": 1.0}]

    _install(runtime, _SwapOnlyOkx())
    body = app_client.get("/api/okx/instruments").json()
    assert body["available"] is True
    assert body["reason"] is None
    assert body["swap"] and body["options"] == []


def test_okx_trades_endpoint_falls_back_when_okx_disabled(app_client):
    runtime = app_client.app.state.runtime

    class _DisabledOkx(_FakeOkx):
        def __init__(self):
            super().__init__()
            self.enabled = False

        def reason(self):
            return "OKX 数据已通过 AXIOM_OKX 关闭。"

    _install(runtime, _DisabledOkx())
    body = app_client.get("/api/okx/trades").json()
    assert body["available"] is True
    assert body["mode"] == "ohlcv_approx"
    assert body["source"] == "synthetic_ohlcv"
    assert "AXIOM_OKX" in body["reason"]
    assert "已回退" in body["reason"]
    assert body["requested_start"] is None
    assert body["requested_end"] is None
    assert body["partial"] is False
