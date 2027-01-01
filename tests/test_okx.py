"""Offline tests for the OKX REST client (public + read-only private).

Every test injects an ``httpx.MockTransport`` and a fake clock, so nothing here
touches the network.
"""

from __future__ import annotations

import base64
import hashlib
import hmac

import httpx
import pytest

from axiom_perp.data.okx import (
    OkxClient,
    OkxError,
    okx_enabled,
    option_family,
    parse_okx_option_name,
    perp_inst_id,
    spot_inst_id,
)

NOW = 1_700_000_100.0


def _client(handler, *, clock=NOW, **kwargs) -> OkxClient:
    return OkxClient(
        enabled=True,
        transport=httpx.MockTransport(handler),
        clock=lambda: clock,
        **kwargs,
    )


def _ok_response(payload: dict) -> httpx.Response:
    return httpx.Response(200, json=payload)


def _book_payload(seq=5, ts=1_700_000_000_000) -> dict:
    return {
        "code": "0",
        "msg": "",
        "data": [
            {
                "asks": [["20020.0", "3.0", "1"], ["20010.0", "1.0", "1"]],
                "bids": [["20000.0", "4.0", "2"], ["20010.0", "2.0", "1"]],
                "ts": str(ts),
                "seqId": seq,
            }
        ],
    }


def _instruments_payload(rows: list[dict]) -> dict:
    return {"code": "0", "msg": "", "data": rows}


# ------------------------------------------------------------------ helpers
def test_symbol_helpers():
    assert perp_inst_id("BTC/USDT:USDT") == "BTC-USDT-SWAP"
    assert spot_inst_id("BTC/USDT:USDT") == "BTC-USDT"
    assert option_family("BTC/USDT:USDT") == "BTC-USD"
    assert option_family("ETH/USDT:USDT") == "ETH-USD"


def test_parse_okx_option_name():
    parsed = parse_okx_option_name("BTC-USD-220309-33000-C")
    assert parsed == {"strike": 33000.0, "is_call": True, "expiry": "220309"}
    assert parse_okx_option_name("BTC-USD-220309-55000-P")["is_call"] is False
    assert parse_okx_option_name("BTC-USD-220309-33000") is None
    assert parse_okx_option_name("BTC-USD-22030-33000-C") is None
    assert parse_okx_option_name("no-name-here") is None


def test_okx_enabled_switch(monkeypatch):
    monkeypatch.delenv("AXIOM_OKX", raising=False)
    assert okx_enabled() is True
    for value in ("off", "0", "false", "no"):
        monkeypatch.setenv("AXIOM_OKX", value)
        assert okx_enabled() is False


def test_disabled_client_raises_and_reports_reason(monkeypatch):
    monkeypatch.setenv("AXIOM_OKX", "off")
    client = OkxClient()
    assert client.available is False
    assert client.reason() == "OKX 数据已通过 AXIOM_OKX 关闭。"
    with pytest.raises(OkxError, match="AXIOM_OKX"):
        client.order_book("BTC-USDT-SWAP")
    with pytest.raises(OkxError, match="AXIOM_OKX"):
        client.bills()


def test_order_book_parses_levels_and_sorts():
    client = _client(lambda request: _ok_response(_book_payload(seq=7)))
    book = client.order_book("BTC-USDT-SWAP", sz=50)
    assert book["inst_id"] == "BTC-USDT-SWAP"
    assert book["book_id"] == 7
    assert book["updated_at"] == 1_700_000_000_000
    assert book["bids"] == [(20010.0, 2.0), (20000.0, 4.0)]
    assert book["asks"] == [(20010.0, 1.0), (20020.0, 3.0)]


def test_order_book_drops_invalid_levels_and_raises_when_empty():
    payload = {"code": "0", "msg": "", "data": [{"asks": [["20010.0", "0"]], "bids": [], "ts": "1", "seqId": 1}]}
    client = _client(lambda request: _ok_response(payload))
    with pytest.raises(OkxError, match="订单簿为空"):
        client.order_book("BTC-USDT-SWAP")


def test_order_book_mixed_invalid_levels_and_sz_clamp_params():
    payload = {
        "code": "0",
        "msg": "",
        "data": [
            {
                "asks": [
                    ["20010.0", "1.0", "1"],
                    ["20020.0", "0"],  # too short
                    "not-a-level",  # not a list
                    ["bad", "2.0"],  # non-numeric price
                    ["20030.0", "abc"],  # non-numeric size
                    ["-5", "1.0"],  # negative price
                    ["20040.0", "0"],  # zero size
                    ["20050.0", "-1"],  # negative size
                ],
                "bids": [
                    ["20000.0", "4.0", "2"],
                    ["0", "1.0"],  # zero price
                    ["19990.0", "0"],  # zero size
                ],
                "ts": "1700000000000",
                "seqId": "9",
            }
        ],
    }
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return _ok_response(payload)

    client = _client(handler)
    book = client.order_book("BTC-USDT-SWAP", sz=999)
    assert book["bids"] == [(20000.0, 4.0)]
    assert book["asks"] == [(20010.0, 1.0)]
    assert book["book_id"] == 9
    assert seen[0].url.path == "/api/v5/market/books"
    assert dict(seen[0].url.params) == {"instId": "BTC-USDT-SWAP", "sz": "400"}

    client.order_book("BTC-USDT-SWAP", sz=0)
    assert dict(seen[1].url.params)["sz"] == "1"


def test_order_book_caches_within_ttl_and_refreshes_after():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return _ok_response(_book_payload(seq=calls["n"]))

    client = _client(handler)
    assert client.order_book("BTC-USDT-SWAP")["book_id"] == 1
    assert client.order_book("BTC-USDT-SWAP")["book_id"] == 1
    assert calls["n"] == 1
    # Book TTL is 1 s; the fake clock stays put, so the cached value is reused.
    client2 = _client(handler, book_ttl_seconds=0.0)
    client2.order_book("BTC-USDT-SWAP")
    client2.order_book("BTC-USDT-SWAP")
    assert calls["n"] == 3


def test_order_book_ttl_expires_with_mutable_clock_and_size_misses_cache():
    now = [NOW]
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return _ok_response(_book_payload(seq=calls["n"]))

    client = OkxClient(
        enabled=True,
        transport=httpx.MockTransport(handler),
        clock=lambda: now[0],
        book_ttl_seconds=1.0,
    )
    assert client.order_book("BTC-USDT-SWAP")["book_id"] == 1
    now[0] += 0.5
    assert client.order_book("BTC-USDT-SWAP")["book_id"] == 1  # still inside the TTL
    assert calls["n"] == 1
    # A different depth is a different cache key and goes to the transport.
    assert client.order_book("BTC-USDT-SWAP", sz=50)["book_id"] == 2
    assert calls["n"] == 2
    now[0] += 0.6  # 1.1 s since the first fetch: the 400-level book expired
    assert client.order_book("BTC-USDT-SWAP")["book_id"] == 3
    assert calls["n"] == 3
    # The sz=50 entry was cached at t+0.5, so at t+1.1 it is still fresh.
    assert client.order_book("BTC-USDT-SWAP", sz=50)["book_id"] == 2
    assert calls["n"] == 3


def test_instruments_normalisation_and_contract_info():
    rows = [
        {
            "instId": "BTC-USDT-SWAP",
            "instType": "SWAP",
            "instFamily": "BTC-USD",
            "uly": "BTC-USD",
            "ctVal": "0.01",
            "ctMult": "1",
            "ctValCcy": "BTC",
            "tickSz": "0.1",
            "minSz": "0.00001",
            "state": "live",
        },
        {
            "instId": "BTC-USD-220309-33000-C",
            "instType": "OPTION",
            "instFamily": "BTC-USD",
            "uly": "BTC-USD",
            "stk": "33000",
            "optType": "C",
            "ctVal": "0.01",
            "ctMult": "1",
            "ctValCcy": "BTC",
            "tickSz": "0.1",
            "expTime": "1682297600000",
        },
    ]
    client = _client(lambda request: _ok_response(_instruments_payload(rows)))
    instruments = client.instruments("OPTION", inst_family="BTC-USD")
    assert len(instruments) == 2
    assert instruments[0]["tickSz"] == pytest.approx(0.1)
    assert instruments[0]["ctVal"] == pytest.approx(0.01)
    info = client.contract_info("BTC/USDT:USDT")
    assert info["contract"] == "BTC-USDT-SWAP"
    assert info["quanto_multiplier"] == pytest.approx(0.01)
    assert info["order_price_round"] == pytest.approx(0.1)


def test_contract_info_missing_contract_raises():
    client = _client(lambda request: _ok_response(_instruments_payload([])))
    with pytest.raises(OkxError, match="合约元数据不存在"):
        client.contract_info("BTC/USDT:USDT")


def test_candles_parsed_sorted_and_capped():
    rows = [
        {"code": "0", "msg": "", "data": [["100", "1", "2", "0.5", "1.5", "10", "100", "100", "1"],
                                           ["200", "1", "2", "0.5", "1.5", "20", "200", "200", "0"]]},
    ]
    client = _client(lambda request: _ok_response(rows[0]))
    bars = client.candles("BTC-USDT-SWAP", bar="1H", limit=5)
    assert [bar["ts"] for bar in bars] == [100, 200]
    assert bars[0]["confirm"] == 1
    assert bars[1]["confirm"] == 0


def test_candles_descending_rows_defaults_drop_short_rows_and_params():
    payload = {
        "code": "0",
        "msg": "",
        "data": [
            ["300", "3", "4", "2.5", "3.5", "30", "300", "900", "1"],
            ["100", "1", "2", "0.5", "1.5"],  # 5 fields -> dropped
            ["200", "2", "3", "1.5", "2.5", "20", "200", "600", "1"],
            ["250", "2.5", "3.5", "2", "3", "25", "250", "750"],  # 8 fields: confirm defaults to 0
            "garbage",
        ],
    }
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return _ok_response(payload)

    client = _client(handler)
    bars = client.candles("BTC-USDT-SWAP", bar="1H", limit=500, after="1000", before="2000")
    # Ascending by opening time, the 5-field row dropped.
    assert [bar["ts"] for bar in bars] == [200, 250, 300]
    assert bars[0]["confirm"] == 1
    assert bars[1]["confirm"] == 0
    assert bars[1]["volCcy"] == pytest.approx(250.0)
    assert bars[1]["volCcyQuote"] == pytest.approx(750.0)
    assert bars[0]["volCcyQuote"] == pytest.approx(600.0)

    request = seen[0]
    assert request.url.path == "/api/v5/market/candles"
    assert dict(request.url.params) == {
        "instId": "BTC-USDT-SWAP",
        "bar": "1H",
        "limit": "300",  # clamped to MAX_CANDLE_ROWS
        "before": "2000",
        "after": "1000",
    }
    client.candles("BTC-USDT-SWAP", limit=0)
    assert dict(seen[1].url.params)["limit"] == "1"


def test_candles_history_path_and_limit_cap():
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["query"] = dict(request.url.params)
        return _ok_response({"code": "0", "msg": "", "data": []})

    client = _client(handler)
    assert client.candles("BTC-USDT-SWAP", bar="1D", limit=999, history=True) == []
    assert seen["path"] == "/api/v5/market/history-candles"
    assert seen["query"]["limit"] == "300"
    assert seen["query"]["bar"] == "1D"


def test_trades_walk_pages_backwards_with_window_and_signed_sizes():
    ts_newest = int(NOW * 1000)
    # Page 1: 100 rows, newest first, oldest still inside the 5 minute window.
    page1 = [
        {"instId": "BTC-USDT-SWAP", "tradeId": str(100 + index), "side": "buy", "sz": "1", "px": "20000", "ts": str(ts_newest - index * 1000)}
        for index in range(100)
    ]
    # Page 2: 100 in-window rows plus one row older than the window start,
    # which only drives the stop condition (and is excluded from the trades).
    page2 = [
        {
            "instId": "BTC-USDT-SWAP",
            "tradeId": str(200 + index),
            "side": "buy" if index < 50 else "sell",
            "sz": "2",
            "px": "20000",
            "ts": str(ts_newest - 100_000 - index * 1000),
        }
        for index in range(100)
    ] + [
        {"instId": "BTC-USDT-SWAP", "tradeId": "999", "side": "buy", "sz": "5", "px": "19000", "ts": str(ts_newest - 400_000)},
    ]
    pages = [page1, page2, []]
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        params = dict(request.url.params)
        page = 1 if "after" not in params else 2
        rows = pages[page - 1] if page <= len(pages) else []
        return _ok_response({"code": "0", "msg": "", "data": rows})

    client = _client(handler)
    payload = client.trades("BTC-USDT-SWAP", minutes=5, max_pages=4)
    trades = payload["trades"]
    assert len(trades) == 200
    # The walk pages backwards by trade id of the oldest record of each page.
    assert dict(seen[1].url.params)["after"] == "199"
    assert trades[0]["id"] == "299"
    assert trades[49]["id"] == "250"
    assert trades[49]["size"] == pytest.approx(-2.0)
    assert trades[99]["id"] == "200"
    assert trades[100]["id"] == "199"
    assert trades[-1]["id"] == "100"
    assert payload["partial"] is False
    assert payload["pages"] == 2
    assert payload["requested_start"] == int((NOW - 300) * 1000)
    assert payload["first_ts"] == ts_newest - 199_000
    assert payload["last_ts"] == ts_newest
    # Every returned trade is inside [requested_start, requested_end].
    assert all(trade["ts_ms"] >= payload["requested_start"] for trade in trades)
    assert "999" not in {trade["id"] for trade in trades}
    # Every page is the history-trades endpoint with type=1 (paged by tradeId).
    assert len(seen) == 2
    for request in seen:
        assert request.url.path == "/api/v5/market/history-trades"
        params = dict(request.url.params)
        assert params["type"] == "1"
        assert params["instId"] == "BTC-USDT-SWAP"
        assert params["limit"] == "100"
    assert "after" not in dict(seen[0].url.params)


def test_trades_stops_on_short_second_page_and_dedupes_ids_across_pages():
    ts_newest = int(NOW * 1000)
    page1 = [
        {"instId": "BTC-USDT-SWAP", "tradeId": str(100 + index), "side": "buy", "sz": "1", "px": "20000", "ts": str(ts_newest - index * 1000)}
        for index in range(100)
    ]
    # Second page is short (< 100 rows) so the walk stops after it; it repeats
    # ids 190..199 from page 1 plus 5 genuinely older ids, and includes a sell.
    page2 = [
        {"instId": "BTC-USDT-SWAP", "tradeId": str(190 + index), "side": "sell", "sz": "2", "px": "19990", "ts": str(ts_newest - 90_000 - index * 1000)}
        for index in range(10)
    ] + [
        {"instId": "BTC-USDT-SWAP", "tradeId": str(50 + index), "side": "sell", "sz": "3", "px": "19980", "ts": str(ts_newest - 100_000 - index * 1000)}
        for index in range(5)
    ]
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        if "after" not in request.url.params:
            return _ok_response({"code": "0", "msg": "", "data": page1})
        return _ok_response({"code": "0", "msg": "", "data": page2})

    client = _client(handler)
    payload = client.trades("BTC-USDT-SWAP", minutes=5, max_pages=5)
    ids = [row["id"] for row in payload["trades"]]
    assert len(seen) == 2
    assert payload["pages"] == 2
    assert payload["partial"] is False
    assert len(ids) == 105
    assert len(set(ids)) == 105
    # The duplicate ids keep the first-seen (page 1, buy) version.
    assert payload["trades"][ids.index("195")]["size"] == pytest.approx(1.0)
    # New page-2 ids are signed from the taker side.
    assert payload["trades"][ids.index("50")]["size"] == pytest.approx(-3.0)
    assert dict(seen[1].url.params)["after"] == "199"
    for request in seen:
        assert request.url.path == "/api/v5/market/history-trades"
        assert dict(request.url.params)["type"] == "1"


def test_trades_partial_flag_when_page_cap_hits():
    rows = [
        {"instId": "BTC-USDT-SWAP", "tradeId": str(100 + index), "side": "buy", "sz": "1", "px": "20000", "ts": str(int(NOW * 1000) - index * 1000)}
        for index in range(100)
    ]

    def handler(request):
        return _ok_response({"code": "0", "msg": "", "data": rows})

    client = _client(handler)
    payload = client.trades("BTC-USDT-SWAP", minutes=5, max_pages=2)
    assert payload["partial"] is True
    assert len(payload["trades"]) == 100


def test_funding_snapshots():
    current = {
        "code": "0",
        "msg": "",
        "data": [
            {
                "instId": "BTC-USDT-SWAP",
                "fundingRate": "0.0001",
                "fundingTime": "1699000000000",
                "nextFundingTime": "1699028800000",
                "settFundingRate": "0.0002",
                "settState": "settled",
                "ts": "1698999999000",
            }
        ],
    }
    history = {
        "code": "0",
        "msg": "",
        "data": [
            {"instId": "BTC-USDT-SWAP", "fundingRate": "0.0002", "realizedRate": "0.0002", "fundingTime": "1699028800000"},
            {"instId": "BTC-USDT-SWAP", "fundingRate": "0.0001", "realizedRate": "0.0001", "fundingTime": "1699000000000"},
        ],
    }

    def handler(request):
        if "funding-rate-history" in request.url.path:
            return _ok_response(history)
        return _ok_response(current)

    client = _client(handler)
    current_row = client.funding_rate("BTC-USDT-SWAP")
    assert current_row["funding_rate"] == pytest.approx(0.0001)
    assert current_row["funding_time_ms"] == 1_699_000_000_000
    assert client.funding_rate_history("BTC-USDT-SWAP")[0]["funding_time_ms"] == 1_699_000_000_000


def test_zero_funding_rate_is_kept_as_zero():
    payload = {
        "code": "0",
        "msg": "",
        "data": [
            {
                "instId": "BTC-USDT-SWAP",
                "fundingRate": "0",
                "fundingTime": "1699000000000",
                "nextFundingTime": "1699028800000",
                "settFundingRate": "0",
                "settState": "settled",
                "ts": "1698999999000",
            }
        ],
    }
    client = _client(lambda request: _ok_response(payload))
    row = client.funding_rate("BTC-USDT-SWAP")
    assert row["funding_rate"] == 0.0
    assert row["sett_funding_rate"] == 0.0
    assert row["funding_rate"] is not None


def test_funding_rate_empty_rows_raise():
    client = _client(lambda request: _ok_response({"code": "0", "msg": "", "data": []}))
    with pytest.raises(OkxError, match="资金费率数据为空"):
        client.funding_rate("BTC-USDT-SWAP")
    assert client.is_ready("funding") is True


def test_funding_rate_history_limit_capped_at_400():
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return _ok_response({"code": "0", "msg": "", "data": []})

    client = _client(handler)
    client.funding_rate_history("BTC-USDT-SWAP", limit=1000)
    assert dict(seen[0].url.params)["limit"] == "400"
    client.funding_rate_history("BTC-USDT-SWAP", limit=0)
    assert dict(seen[1].url.params)["limit"] == "1"


def test_payload_without_code_or_non_dict_raises():
    client = _client(lambda request: httpx.Response(200, json={"msg": "", "data": []}))
    with pytest.raises(OkxError, match="返回错误"):
        client.order_book("BTC-USDT-SWAP")
    assert client.is_ready("book") is True  # business/format error: no cooldown

    client2 = _client(lambda request: httpx.Response(200, json=["not", "a", "dict"]))
    with pytest.raises(OkxError, match="返回格式异常"):
        client2.order_book("BTC-USDT-SWAP")
    assert client2.is_ready("book") is True


def test_contract_info_ct_mult_defaults_to_one_and_missing_multiplier_raises():
    rows = [
        {"instId": "BTC-USDT-SWAP", "instType": "SWAP", "ctVal": "0.01", "ctMult": "", "tickSz": "0.1", "minSz": "0.00001"},
        {"instId": "ETH-USDT-SWAP", "instType": "SWAP", "ctVal": "0", "ctMult": "1", "tickSz": "0.01", "minSz": "0.01"},
    ]
    client = _client(lambda request: _ok_response(_instruments_payload(rows)))
    info = client.contract_info("BTC/USDT:USDT")
    assert info["quanto_multiplier"] == pytest.approx(0.01)  # ctVal * (ctMult or 1)
    assert info["funding_interval"] is None
    with pytest.raises(OkxError, match="合约乘数缺失"):
        client.contract_info("ETH/USDT:USDT")


def test_opt_summary_and_open_interest_rows():
    summary = {
        "code": "0",
        "msg": "",
        "data": [
            {
                "instId": "BTC-USD-220309-33000-C",
                "uly": "BTC-USD",
                "gamma": "0.0002",
                "gammaBS": "0.0002",
                "delta": "0.8",
                "markVol": "1.55",
                "fwdPx": "33000",
            },
            {"instId": "BTC-USD-220309-55000-P", "uly": "BTC-USD", "gamma": "0.0001", "markVol": "1.2", "fwdPx": "33000"},
            {"instId": "BTC-USD-220309-33000", "uly": "BTC-USD", "gamma": "0.0001"},
        ],
    }
    oi = {
        "code": "0",
        "msg": "",
        "data": [
            {"instId": "BTC-USD-220309-33000-C", "oi": "1200", "oiCcy": "12", "oiUsd": "400000", "ts": "1699000000000"},
            {"instId": "BTC-USD-220309-55000-P", "oi": "800", "oiCcy": "8", "oiUsd": "260000", "ts": "1699000000000"},
        ],
    }

    def handler(request):
        if "opt-summary" in request.url.path:
            return _ok_response(summary)
        if "open-interest" in request.url.path:
            return _ok_response(oi)
        return _ok_response(_instruments_payload([]))

    client = _client(handler)
    rows = client.opt_summary("BTC-USD")["rows"]
    assert len(rows) == 2
    assert rows[0]["is_call"] is True
    assert rows[0]["strike"] == pytest.approx(33000.0)
    assert rows[0]["expiry"] == "220309"
    assert rows[0]["mark_iv"] == pytest.approx(1.55)
    oi_rows = client.option_open_interest("OPTION", inst_family="BTC-USD")["rows"]
    assert oi_rows[0]["oi"] == pytest.approx(1200.0)


def test_tick_bands():
    payload = {
        "code": "0",
        "msg": "",
        "data": [
            {"instType": "OPTION", "instFamily": "BTC-USD", "tickBand": [{"minPx": "0", "maxPx": "100", "tickSz": "0.1"}]}
        ],
    }
    client = _client(lambda request: _ok_response(payload))
    bands = client.instrument_tick_bands("OPTION", inst_family="BTC-USD")
    assert bands[0]["tick_bands"][0]["tick_sz"] == pytest.approx(0.1)


# ------------------------------------------------------------------- signing
def _signing_client(handler, **kwargs) -> tuple[OkxClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def _handler(request):
        seen.append(request)
        return handler(request)

    client = OkxClient(
        enabled=True,
        api_key="key-1",
        api_secret="secret-1",
        passphrase="pass-1",
        transport=httpx.MockTransport(_handler),
        clock=lambda: NOW,
        **kwargs,
    )
    return client, seen


def test_private_request_signs_and_sends_headers():
    payload = {"code": "0", "msg": "", "data": [{"ordId": "1", "instId": "BTC-USDT-SWAP", "side": "buy", "state": "live"}]}
    client, seen = _signing_client(lambda request: _ok_response(payload))
    rows = client.orders_pending("SWAP")
    assert rows == [{"ordId": "1", "instId": "BTC-USDT-SWAP", "side": "buy", "state": "live"}]
    request = seen[0]
    assert request.headers["OK-ACCESS-KEY"] == "key-1"
    assert request.headers["OK-ACCESS-PASSPHRASE"] == "pass-1"
    timestamp = request.headers["OK-ACCESS-TIMESTAMP"]
    assert timestamp.endswith("Z") and timestamp.count(":") == 2
    signature = request.headers["OK-ACCESS-SIGN"]
    # Signed query is sorted: instType=SWAP&limit=100 (limit is always sent).
    message = f"{timestamp}GET/api/v5/trade/orders-pending?instType=SWAP&limit=100"
    expected = base64.b64encode(
        hmac.new(b"secret-1", message.encode("utf-8"), hashlib.sha256).digest()
    ).decode("ascii")
    assert signature == expected
    assert request.url.query == b"instType=SWAP&limit=100"


def test_private_requests_use_simulated_flag_when_enabled():
    payload = {"code": "0", "msg": "", "data": []}
    client, seen = _signing_client(lambda request: _ok_response(payload), simulated=True)
    client.orders_pending("SWAP")
    assert seen[0].headers["x-simulated-trading"] == "1"


def test_orders_pending_sends_limit_and_optional_inst_type():
    payload = {"code": "0", "msg": "", "data": []}
    client, seen = _signing_client(lambda request: _ok_response(payload))
    client.orders_pending()
    assert seen[0].url.path == "/api/v5/trade/orders-pending"
    assert seen[0].url.query == b"limit=100"
    client.orders_pending("SPOT", limit=500)
    assert seen[1].url.query == b"instType=SPOT&limit=100"  # clamped to 100
    client.orders_pending(None, limit=0)
    assert seen[2].url.query == b"limit=1"


def test_multi_param_signature_matches_wire_query_exactly():
    payload = {"code": "0", "msg": "", "data": []}
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return _ok_response(payload)

    client = OkxClient(
        enabled=True,
        api_key="key-1",
        api_secret="secret-1",
        passphrase="pass-1",
        transport=httpx.MockTransport(handler),
        clock=lambda: 1_700_000_100.123,
    )
    client.fills("SWAP", limit=5, after="9", before="1")
    request = seen[0]
    assert request.headers["OK-ACCESS-TIMESTAMP"] == "2023-11-14T22:15:00.123Z"
    expected_query = "after=9&before=1&instType=SWAP&limit=5"
    # The query on the wire is the exact signed string (no httpx re-encoding).
    assert request.url.query.decode("ascii") == expected_query
    assert request.url.path == "/api/v5/trade/fills"
    message = f"2023-11-14T22:15:00.123ZGET/api/v5/trade/fills?{expected_query}"
    expected = base64.b64encode(
        hmac.new(b"secret-1", message.encode("utf-8"), hashlib.sha256).digest()
    ).decode("ascii")
    assert request.headers["OK-ACCESS-SIGN"] == expected
    assert request.headers["OK-ACCESS-KEY"] == "key-1"
    assert request.headers["OK-ACCESS-PASSPHRASE"] == "pass-1"


def test_iso_timestamp_formats_fixed_clock():
    client = OkxClient(enabled=True, clock=lambda: 1_700_000_100.123)
    assert client._iso_timestamp() == "2023-11-14T22:15:00.123Z"
    client2 = OkxClient(enabled=True, clock=lambda: 1_700_000_100.0)
    assert client2._iso_timestamp() == "2023-11-14T22:15:00.000Z"


def test_simulated_header_absent_by_default_and_public_calls_unsigned():
    payload = {"code": "0", "msg": "", "data": []}
    def handler(request):
        if request.url.path.endswith("/books"):
            return _ok_response(_book_payload())
        return _ok_response(payload)

    client, seen = _signing_client(handler)
    client.orders_pending("SWAP")
    assert "x-simulated-trading" not in seen[0].headers

    client.order_book("BTC-USDT-SWAP")
    client.fills("SWAP")
    public_request = seen[1]
    for name in public_request.headers:
        assert not name.lower().startswith("ok-access-"), name
        assert name.lower() != "x-simulated-trading"
    assert public_request.headers.get("OK-ACCESS-SIGN") is None
    assert public_request.headers.get("x-simulated-trading") is None

    sim_client, sim_seen = _signing_client(lambda request: _ok_response(_book_payload()), simulated=True)
    sim_client.order_book("BTC-USDT-SWAP")
    assert "x-simulated-trading" not in sim_seen[0].headers
    assert "OK-ACCESS-KEY" not in sim_seen[0].headers


def test_private_requests_without_keys_raise():
    payload = {"code": "0", "msg": "", "data": []}
    client = _client(lambda request: _ok_response(payload))
    with pytest.raises(OkxError, match="未配置 OKX API Key"):
        client.bills()
    assert client.private_reason() is not None
    assert client.private_available is False


def test_private_endpoints_send_expected_parameters():
    payload = {"code": "0", "msg": "", "data": []}
    client, seen = _signing_client(lambda request: _ok_response(payload))
    client.orders_history("SWAP", archive=True, limit=10, begin=1000, end=2000)
    query = dict(seen[0].url.params)
    assert seen[0].url.path == "/api/v5/trade/orders-history-archive"
    assert query["limit"] == "10"
    assert query["begin"] == "1000"
    client.fills("SPOT", after="5")
    assert seen[1].url.path == "/api/v5/trade/fills"
    assert dict(seen[1].url.params)["after"] == "5"
    client.bills(archive=True)
    assert seen[2].url.path == "/api/v5/account/bills-archive"


def test_private_begin_end_before_and_limit_clamp():
    payload = {"code": "0", "msg": "", "data": []}
    client, seen = _signing_client(lambda request: _ok_response(payload))

    client.fills("SWAP", limit=500, after="9", before="1", begin=100, end=200)
    assert seen[0].url.path == "/api/v5/trade/fills"
    assert dict(seen[0].url.params) == {
        "instType": "SWAP",
        "limit": "100",  # clamped to MAX_PAGE_ROWS
        "after": "9",
        "before": "1",
        "begin": "100",
        "end": "200",
    }

    client.fills("SWAP", limit=0)
    assert dict(seen[1].url.params)["limit"] == "1"

    client.fills("SWAP", archive=True, limit=7)
    assert seen[2].url.path == "/api/v5/trade/fills-history"
    assert dict(seen[2].url.params) == {"instType": "SWAP", "limit": "7"}

    client.orders_history("SPOT", limit=999, after="a", before="b")
    assert seen[3].url.path == "/api/v5/trade/orders-history"
    assert dict(seen[3].url.params) == {
        "instType": "SPOT",
        "limit": "100",
        "after": "a",
        "before": "b",
    }

    client.bills(archive=True, limit=250, after="5", before="6", begin=1, end=2)
    assert seen[4].url.path == "/api/v5/account/bills-archive"
    assert dict(seen[4].url.params) == {
        "limit": "100",
        "after": "5",
        "before": "6",
        "begin": "1",
        "end": "2",
    }

    client.bills()
    assert seen[5].url.path == "/api/v5/account/bills"
    assert dict(seen[5].url.params) == {"limit": "100"}

    # Every private request was signed with a valid signature.
    for request in seen:
        timestamp = request.headers["OK-ACCESS-TIMESTAMP"]
        message = f"{timestamp}GET{request.url.raw_path.decode('ascii')}"
        expected = base64.b64encode(
            hmac.new(b"secret-1", message.encode("utf-8"), hashlib.sha256).digest()
        ).decode("ascii")
        assert request.headers["OK-ACCESS-SIGN"] == expected


def test_error_payload_raises_with_message():
    client = _client(lambda request: httpx.Response(200, json={"code": "51001", "msg": "param invalid"}))
    with pytest.raises(OkxError, match="param invalid"):
        client.order_book("BTC-USDT-SWAP")


def test_business_error_does_not_start_cooldown():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(200, json={"code": "51001", "msg": "param invalid"})

    client = _client(handler)
    with pytest.raises(OkxError, match="param invalid"):
        client.order_book("BTC-USDT-SWAP")
    assert calls["n"] == 1
    assert client.is_ready("book") is True
    # The next call still reaches the transport (no cooldown was started).
    with pytest.raises(OkxError, match="param invalid"):
        client.order_book("BTC-USDT-SWAP")
    assert calls["n"] == 2


def test_business_error_without_msg_reports_code():
    client = _client(lambda request: httpx.Response(200, json={"code": "51008", "msg": ""}))
    with pytest.raises(OkxError, match="51008"):
        client.order_book("BTC-USDT-SWAP")
    assert client.is_ready("book") is True


def test_transport_failure_sets_cooldown():
    client = _client(lambda request: httpx.Response(500, json={"code": "50001", "msg": "err"}))
    with pytest.raises(OkxError, match="请求失败"):
        client.order_book("BTC-USDT-SWAP")
    with pytest.raises(OkxError, match="冷却中"):
        client.order_book("BTC-USDT-SWAP")


def test_cooldown_recovers_after_clock_advance_and_other_family_unaffected():
    now = [NOW]
    calls = {"book": 0, "trades": 0}

    def handler(request):
        if request.url.path.endswith("/books"):
            calls["book"] += 1
            if calls["book"] == 1:
                return httpx.Response(500, json={"code": "50001", "msg": "err"})
            return _ok_response(_book_payload(seq=3))
        calls["trades"] += 1
        return _ok_response({"code": "0", "msg": "", "data": []})

    client = OkxClient(
        enabled=True,
        transport=httpx.MockTransport(handler),
        clock=lambda: now[0],
        failure_cooldown_seconds=30.0,
    )
    with pytest.raises(OkxError, match="请求失败"):
        client.order_book("BTC-USDT-SWAP")
    assert calls["book"] == 1
    assert client.is_ready("book") is False
    # Inside the cooldown the transport is not called again for that family.
    with pytest.raises(OkxError, match="冷却中"):
        client.order_book("BTC-USDT-SWAP")
    assert calls["book"] == 1
    # Another family is still usable.
    assert client.is_ready("trades") is True
    payload = client.trades("BTC-USDT-SWAP", minutes=5, max_pages=1)
    assert payload["trades"] == []
    assert calls["trades"] == 1
    # Advance past the cooldown: the book family recovers.
    now[0] += 30.0
    assert client.is_ready("book") is True
    assert client.order_book("BTC-USDT-SWAP")["book_id"] == 3
    assert calls["book"] == 2


def test_close_then_later_call_reopens_lazily():
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return _ok_response(_book_payload(seq=4))

    client = _client(handler)
    assert client.order_book("BTC-USDT-SWAP")["book_id"] == 4
    client.close()
    assert client._http is None
    # A fresh request (different cache key) re-opens the HTTP client lazily.
    assert client.order_book("ETH-USDT-SWAP")["book_id"] == 4
    assert client._http is not None
    assert len(seen) == 2
    # A cached call still serves without the HTTP client.
    client.close()
    assert client.order_book("BTC-USDT-SWAP")["book_id"] == 4
    assert client._http is None


def test_close_is_idempotent():
    client = _client(lambda request: _ok_response(_book_payload()))
    client.order_book("BTC-USDT-SWAP")
    client.close()
    client.close()


@pytest.mark.parametrize("base_url", ["http://example.com", "http://10.0.0.5:8080", "ftp://example.com"])
def test_insecure_base_rejects_private_requests(base_url):
    calls = {"n": 0}

    def handler(request):  # pragma: no cover - must never be reached
        calls["n"] += 1
        return _ok_response(_book_payload())

    client = OkxClient(
        enabled=True,
        api_key="key-1",
        api_secret="secret-1",
        passphrase="pass-1",
        base_url=base_url,
        transport=httpx.MockTransport(handler),
        clock=lambda: NOW,
    )
    with pytest.raises(OkxError, match="OKX_BASE_URL 必须使用 https"):
        client.bills()
    assert calls["n"] == 0
    # Public requests are unaffected by the insecure base.
    client.order_book("BTC-USDT-SWAP")
    assert calls["n"] == 1


@pytest.mark.parametrize("base_url", ["http://localhost:8000", "http://127.0.0.1:8000", "https://example.com"])
def test_private_requests_allowed_on_local_http_or_https(base_url):
    seen: list[httpx.Request] = []
    client = OkxClient(
        enabled=True,
        api_key="key-1",
        api_secret="secret-1",
        passphrase="pass-1",
        base_url=base_url,
        transport=httpx.MockTransport(lambda request: (seen.append(request), _ok_response({"code": "0", "msg": "", "data": []}))[1]),
        clock=lambda: NOW,
    )
    client.bills()
    assert len(seen) == 1
    assert str(seen[0].url).startswith(base_url + "/api/v5/account/bills?")


def test_recent_trades_parses_signed_rows_sorts_and_caps_limit():
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return _ok_response(
            {
                "code": "0",
                "msg": "",
                "data": [
                    {"tradeId": "11", "side": "sell", "sz": "3", "px": "20000", "ts": "1700000003000"},
                    {"tradeId": "10", "side": "buy", "sz": "0", "px": "20000", "ts": "1700000001000"},
                    {"tradeId": "12", "side": "buy", "sz": "2", "px": "20010", "ts": "1700000001000"},
                ],
            }
        )

    client = _client(handler)
    trades = client.recent_trades("BTC-USDT-SWAP", limit=999)
    assert seen[0].url.path == "/api/v5/market/trades"
    assert dict(seen[0].url.params) == {"instId": "BTC-USDT-SWAP", "limit": "500"}
    # Zero-size row dropped; rows sorted ascending by (ts_ms, id); sell is negative.
    assert [trade["id"] for trade in trades] == ["12", "11"]
    assert trades[0]["size"] == pytest.approx(2.0)
    assert trades[1]["size"] == pytest.approx(-3.0)
    assert trades[1]["ts_ms"] == 1_700_000_003_000


def test_env_keys_are_never_sent_to_a_non_official_base_url(monkeypatch):
    """Keys in .env must only be attached when base_url is an official OKX host."""
    monkeypatch.setenv("OKX_API_KEY", "env-key")
    monkeypatch.setenv("OKX_API_SECRET", "env-secret")
    monkeypatch.setenv("OKX_PASSPHRASE", "env-pass")
    sent: list[httpx.Request] = []

    def handler(request):
        sent.append(request)
        return _ok_response({"code": "0", "msg": "", "data": []})

    client = OkxClient(
        enabled=True,
        base_url="http://127.0.0.1:18085",
        transport=httpx.MockTransport(handler),
        clock=lambda: NOW,
    )
    assert client.private_available is False
    assert "非官方地址" in (client.private_reason() or "")
    # Private call raises rather than signing or calling the bridge.
    with pytest.raises(OkxError, match="非官方地址"):
        client._request("/api/v5/account/bills", {}, "private", signed=True)
    assert sent == []

    # Official OKX host still picks up the environment keys as normal.
    official = OkxClient(enabled=True, transport=httpx.MockTransport(handler), clock=lambda: NOW)
    assert official.private_available is True
    assert official.api_key == "env-key"

    # Official OKX backup domain (www.okx.reise) is also treated as an official host.
    from axiom_perp.data.okx import OFFICIAL_BASES

    assert "https://www.okx.reise" in OFFICIAL_BASES
    alt = OkxClient(base_url="https://www.okx.reise", enabled=True, transport=httpx.MockTransport(handler), clock=lambda: NOW)
    assert alt.private_available is True
    assert alt.api_key == "env-key"


# ------------------------------------------------------------------- ticker
def _ticker_payload(inst_id="BTC-USDT-SWAP", last="47711.2") -> dict:
    return {
        "code": "0",
        "msg": "",
        "data": [
            {
                "instType": "SWAP",
                "instId": inst_id,
                "last": last,
                "lastSz": "0.21",
                "askPx": "47711.3",
                "askSz": "1388.64",
                "bidPx": "47711.2",
                "bidSz": "19.68",
                "open24h": "49573.8",
                "high24h": "49702.8",
                "low24h": "47367.5",
                "volCcy24h": "95622.9825",
                "vol24h": "9562298.25",
                "ts": "1798841645672",
                "sodUtc0": "49353.4",
                "sodUtc8": "49076.2",
            }
        ],
    }


def test_ticker_parses_fields_with_short_ttl_cache():
    clock = [NOW]
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return _ok_response(_ticker_payload(last="47711.2" if len(seen) == 1 else "47720.0"))

    client = OkxClient(
        enabled=True,
        transport=httpx.MockTransport(handler),
        clock=lambda: clock[0],
    )
    first = client.ticker("BTC-USDT-SWAP")
    assert seen[0].url.path == "/api/v5/market/ticker"
    assert dict(seen[0].url.params) == {"instId": "BTC-USDT-SWAP"}
    assert first["inst_id"] == "BTC-USDT-SWAP"
    assert first["last"] == pytest.approx(47711.2)
    assert first["last_sz"] == pytest.approx(0.21)
    assert first["ask"] == pytest.approx(47711.3)
    assert first["bid"] == pytest.approx(47711.2)
    assert first["open_24h"] == pytest.approx(49573.8)
    assert first["high_24h"] == pytest.approx(49702.8)
    assert first["low_24h"] == pytest.approx(47367.5)
    assert first["vol_24h"] == pytest.approx(9562298.25)
    assert first["vol_ccy_24h"] == pytest.approx(95622.9825)
    assert first["sod_utc0"] == pytest.approx(49353.4)
    assert first["ts"] == 1798841645672

    # Served from cache within the 1 s TTL.
    clock[0] = NOW + 0.5
    assert client.ticker("BTC-USDT-SWAP")["last"] == pytest.approx(47711.2)
    assert len(seen) == 1

    # A fresh snapshot after the TTL picks up the new last price.
    clock[0] = NOW + 1.5
    assert client.ticker("BTC-USDT-SWAP")["last"] == pytest.approx(47720.0)
    assert len(seen) == 2


def test_ticker_empty_rows_raise():
    client = _client(lambda request: _ok_response({"code": "0", "msg": "", "data": []}))
    with pytest.raises(OkxError, match="ticker 数据为空"):
        client.ticker("BTC-USDT-SWAP")


def test_mark_price_parses_mark_px_and_passes_inst_type():
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return _ok_response(
            {"code": "0", "msg": "", "data": [{"instType": "SWAP", "instId": "BTC-USDT-SWAP", "markPx": "47707.6", "ts": "1798841645672"}]}
        )

    client = _client(handler)
    mark = client.mark_price("BTC-USDT-SWAP")
    assert seen[0].url.path == "/api/v5/public/mark-price"
    assert dict(seen[0].url.params) == {"instType": "SWAP", "instId": "BTC-USDT-SWAP"}
    assert mark["mark_price"] == pytest.approx(47707.6)
    assert mark["ts"] == 1798841645672
    with pytest.raises(OkxError, match="标记价格数据为空"):
        _client(lambda request: _ok_response({"code": "0", "msg": "", "data": []})).mark_price("BTC-USDT-SWAP")
