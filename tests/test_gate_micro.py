"""Offline tests for the Gate microstructure client (order book, trades, options).

Every test injects an ``httpx.MockTransport`` and a fake clock, so nothing here
touches the network.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from axiom_perp.data.gate_micro import (
    GateMicroError,
    GateMicrostructureClient,
    gate_contract,
    microstructure_enabled,
    option_underlying,
    parse_option_name,
)

NOW = 1_700_000_100.0  # unix seconds


class _FakeTransport(httpx.MockTransport):
    """Records requests and answers from a list of handler callables."""

    def __init__(self, handler):
        self.calls: list[tuple[str, dict[str, str]]] = []
        self._handler = handler
        super().__init__(self._dispatch)

    def _dispatch(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.url.path, dict(request.url.params)))
        return self._handler(request)


def _client(handler, *, clock=NOW, **kwargs) -> tuple[GateMicrostructureClient, _FakeTransport]:
    transport = _FakeTransport(handler)
    client = GateMicrostructureClient(
        enabled=kwargs.pop("enabled", True),
        transport=transport,
        clock=lambda: clock,
        **kwargs,
    )
    return client, transport


# ------------------------------------------------------------------ helpers
def test_gate_contract_and_option_underlying():
    assert gate_contract("BTC/USDT:USDT") == "BTC_USDT"
    assert gate_contract("ETH/USDT:USDT") == "ETH_USDT"
    assert option_underlying("BTC/USDT:USDT") == "BTC_USDT"


def test_parse_option_name():
    assert parse_option_name("BTC_USDT-20270103-55000-P") == {"strike": 55000.0, "is_call": False}
    assert parse_option_name("BTC_USDT-20270103-60000-C") == {"strike": 60000.0, "is_call": True}
    assert parse_option_name("BTC_USDT-20270103-abc-C") is None
    assert parse_option_name("BTC_USDT-20270103-55000-X") is None
    assert parse_option_name("garbage") is None
    assert parse_option_name("") is None


def test_microstructure_enabled_reads_env(monkeypatch):
    monkeypatch.delenv("AXIOM_MICROSTRUCTURE", raising=False)
    assert microstructure_enabled() is True
    monkeypatch.setenv("AXIOM_MICROSTRUCTURE", "off")
    assert microstructure_enabled() is False
    monkeypatch.setenv("AXIOM_MICROSTRUCTURE", "0")
    assert microstructure_enabled() is False
    monkeypatch.setenv("AXIOM_MICROSTRUCTURE", "on")
    assert microstructure_enabled() is True


# ---------------------------------------------------------------- disabled
def test_disabled_client_never_calls_the_transport():
    def handler(request):  # pragma: no cover - must not run
        raise AssertionError("transport must not be called when disabled")

    client, transport = _client(handler, enabled=False)
    assert client.available is False
    assert client.reason()
    assert client.is_ready("order_book") is False
    with pytest.raises(GateMicroError, match="关闭"):
        client.order_book("BTC/USDT:USDT")
    with pytest.raises(GateMicroError):
        client.trades("BTC/USDT:USDT")
    with pytest.raises(GateMicroError):
        client.option_chain("BTC_USDT")
    assert transport.calls == []


def test_env_switch_disables_client_by_default(monkeypatch):
    monkeypatch.setenv("AXIOM_MICROSTRUCTURE", "off")
    client = GateMicrostructureClient(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert client.enabled is False
    assert client.available is False
    assert client.reason()


# -------------------------------------------------------------- order book
def test_order_book_parses_sorts_and_filters():
    payload = {
        "id": 42,
        "current": 1_700_000_100.25,
        "bids": [
            {"p": "50000.0", "s": 10},
            {"p": "49990.0", "s": 5},
            {"p": "49980.0", "s": 0},
            {"p": "bad", "s": 3},
        ],
        "asks": [
            {"p": "50020.0", "s": 7},
            {"p": "50010.0", "s": 8},
            {"p": "50005.0", "s": -1},
        ],
    }
    client, transport = _client(lambda request: httpx.Response(200, json=payload))
    book = client.order_book("BTC/USDT:USDT", limit=9999)

    path, params = transport.calls[0]
    assert path == "/api/v4/futures/usdt/order_book"
    assert params["contract"] == "BTC_USDT"
    assert params["limit"] == "300"  # clamped to Gate's maximum
    assert params["with_id"] == "true"

    assert book["contract"] == "BTC_USDT"
    assert book["book_id"] == 42
    assert book["updated_at"] == 1_700_000_100_250
    # Bids descending, asks ascending, zero/negative/invalid levels dropped.
    assert book["bids"] == [(50000.0, 10), (49990.0, 5)]
    assert book["asks"] == [(50010.0, 8), (50020.0, 7)]


def test_order_book_accepts_dict_levels_and_rejects_empty_book():
    client, _ = _client(lambda request: httpx.Response(200, json={"id": 1, "bids": [], "asks": []}))
    with pytest.raises(GateMicroError, match="为空"):
        client.order_book("BTC/USDT:USDT")


def test_order_book_is_cached_until_ttl_expires():
    now = [NOW]
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(
            200, json={"id": calls["n"], "current": now[0], "bids": [{"p": "1", "s": 1}], "asks": [{"p": "2", "s": 1}]}
        )

    transport = _FakeTransport(handler)
    client = GateMicrostructureClient(
        enabled=True, transport=transport, clock=lambda: now[0], order_book_ttl_seconds=1.0
    )
    first = client.order_book("BTC/USDT:USDT")
    second = client.order_book("BTC/USDT:USDT")
    assert first["book_id"] == second["book_id"] == 1
    assert len(transport.calls) == 1
    now[0] += 2.0
    third = client.order_book("BTC/USDT:USDT")
    assert third["book_id"] == 2
    assert len(transport.calls) == 2
    client.close()


# ------------------------------------------------------------------ contract
def test_contract_info_reads_multiplier_and_tick():
    payload = {
        "name": "BTC_USDT",
        "quanto_multiplier": "0.0001",
        "order_price_round": "0.1",
        "order_size_min": 1,
        "mark_price": "50000.5",
        "index_price": "49999.5",
        "funding_rate": "0.0001",
        "funding_interval": 28800,
    }
    client, transport = _client(lambda request: httpx.Response(200, json=payload))
    info = client.contract_info("BTC/USDT:USDT")
    assert transport.calls[0][0] == "/api/v4/futures/usdt/contracts/BTC_USDT"
    assert info["quanto_multiplier"] == pytest.approx(0.0001)
    assert info["order_price_round"] == pytest.approx(0.1)
    assert info["order_size_min"] == pytest.approx(1.0)
    assert info["mark_price"] == pytest.approx(50000.5)
    assert info["funding_interval"] == 28800


def test_contract_info_defaults_multiplier_to_one():
    client, _ = _client(
        lambda request: httpx.Response(200, json={"quanto_multiplier": "0", "order_price_round": "0.1"})
    )
    info = client.contract_info("BTC/USDT:USDT")
    assert info["quanto_multiplier"] == 1.0


# -------------------------------------------------------------------- trades
def _trade_rows(start_id: int, count: int, *, t0: float, per_second: int = 7) -> list[dict[str, Any]]:
    """``count`` trades whose timestamps walk backwards from ``t0``."""
    rows = []
    for index in range(count):
        created = t0 - (index // per_second)
        rows.append(
            {
                "id": start_id + index,
                "create_time": created,
                "create_time_ms": int(created * 1000),
                "contract": "BTC_USDT",
                "size": 1 if index % 2 == 0 else -1,
                "price": str(50_000 + index),
            }
        )
    return rows


def test_trades_single_short_page():
    rows = _trade_rows(1, 5, t0=NOW - 1)
    client, transport = _client(lambda request: httpx.Response(200, json=rows))
    result = client.trades("BTC/USDT:USDT", minutes=5)
    path, params = transport.calls[0]
    assert path == "/api/v4/futures/usdt/trades"
    assert params["contract"] == "BTC_USDT"
    assert params["limit"] == "1000"
    assert int(params["from"]) == int(NOW) - 300
    assert int(params["to"]) == int(NOW)
    assert result["pages"] == 1
    assert result["partial"] is False
    assert [row["id"] for row in result["trades"]] == [1, 2, 3, 4, 5]
    # Sorted ascending by timestamp.
    stamps = [row["ts_ms"] for row in result["trades"]]
    assert stamps == sorted(stamps)
    assert result["first_ts"] == stamps[0]
    assert result["last_ts"] == stamps[-1]
    assert result["requested_start"] == (int(NOW) - 300) * 1000
    assert result["requested_end"] == int(NOW) * 1000
    # Signed size is preserved.
    assert {row["size"] for row in result["trades"]} == {1.0, -1.0}


def test_trades_pages_backwards_and_stops_at_window_start():
    first_page = _trade_rows(1, 1000, t0=NOW - 0.5)
    second_page = _trade_rows(1001, 3, t0=int(NOW) - 200)
    # First page is full (1000 rows) -> the client asks for an older window
    # starting at the oldest second it has already seen.
    oldest_first = min(row["create_time"] for row in first_page)

    def handler(request):
        to_s = int(request.url.params["to"])
        if to_s == int(NOW):
            return httpx.Response(200, json=first_page)
        return httpx.Response(200, json=second_page)

    client, transport = _client(handler)
    result = client.trades("BTC/USDT:USDT", minutes=5)
    assert len(transport.calls) == 2
    assert int(transport.calls[1][1]["to"]) == int(oldest_first)
    assert int(transport.calls[1][1]["from"]) == int(NOW) - 300
    assert result["pages"] == 2
    assert result["partial"] is False
    assert len(result["trades"]) == 1003
    assert len({row["id"] for row in result["trades"]}) == 1003


def test_trades_stops_when_page_reaches_the_window_start():
    # A full page whose oldest row is at/before the requested start: stop.
    first_page = _trade_rows(1, 1000, t0=NOW - 400.0)  # oldest ~ NOW-400 < start (NOW-300)

    def handler(request):
        return httpx.Response(200, json=first_page)

    client, transport = _client(handler)
    result = client.trades("BTC/USDT:USDT", minutes=5)
    assert len(transport.calls) == 1
    assert result["pages"] == 1
    assert result["partial"] is False


def test_trades_steps_back_a_second_when_page_is_all_duplicates():
    seen = _trade_rows(1, 1000, t0=NOW - 0.5)

    def handler(request):
        to_s = int(request.url.params["to"])
        if to_s == int(NOW):
            return httpx.Response(200, json=seen)
        if to_s == int(NOW) - 143:  # the boundary second repeated: no new ids
            return httpx.Response(200, json=seen)
        return httpx.Response(200, json=_trade_rows(1001, 2, t0=int(NOW) - 200))

    client, transport = _client(handler)
    result = client.trades("BTC/USDT:USDT", minutes=10)
    # page1 to=NOW, page2 to=NOW-143 (all dupes), page3 to=NOW-144
    assert [int(call[1]["to"]) for call in transport.calls] == [
        int(NOW),
        int(NOW) - 143,
        int(NOW) - 144,
    ]
    assert result["pages"] == 3
    assert {row["id"] for row in result["trades"]} == set(range(1, 1001)) | {1001, 1002}


def test_trades_partial_when_page_cap_is_hit():
    def handler(request):
        return httpx.Response(200, json=_trade_rows(1, 1000, t0=int(request.url.params["to"]) - 0.5))

    client, _ = _client(handler)
    result = client.trades("BTC/USDT:USDT", minutes=5, max_pages=2)
    assert result["pages"] == 2
    assert result["partial"] is True


def test_trades_clamps_window_to_sixty_minutes_and_stops_on_empty():
    client, transport = _client(lambda request: httpx.Response(200, json=[]))
    result = client.trades("BTC/USDT:USDT", minutes=500)
    assert int(transport.calls[0][1]["from"]) == int(NOW) - 3600
    assert result["trades"] == []
    assert result["first_ts"] is None
    assert result["last_ts"] is None
    assert result["pages"] == 1


def test_trades_is_cached():
    transport = _FakeTransport(lambda request: httpx.Response(200, json=[]))
    client = GateMicrostructureClient(
        enabled=True, transport=transport, clock=lambda: NOW, trades_ttl_seconds=10.0
    )
    client.trades("BTC/USDT:USDT", minutes=5)
    client.trades("BTC/USDT:USDT", minutes=5)
    assert len(transport.calls) == 1


# ------------------------------------------------------------------- options
def test_option_chain_joins_tickers_with_contracts():
    tickers = [
        {
            "name": "BTC_USDT-20270103-55000-C",
            "gamma": 0.0001,
            "delta": 0.5,
            "mark_iv": 0.6,
            "position_size": 10,
            "underlying_price": 50000.0,
            "expiration_time": 1790000000,
            "mark_price": 3000.0,
        },
        {
            "name": "BTC_USDT-20270103-45000-P",
            "gamma": 0.0002,
            "delta": -0.4,
            "mark_iv": 0.55,
            "position_size": 5,
            "underlying_price": 50001.0,
            "expiration_time": 1790000000,
            "mark_price": 900.0,
        },
        {"name": "unparseable", "gamma": 0.1},
    ]
    contracts = [
        {"name": "BTC_USDT-20270103-55000-C", "strike_price": "55000", "is_call": True, "multiplier": "0.01"},
        {"name": "BTC_USDT-20270103-45000-P", "strike_price": "45000", "is_call": False, "multiplier": "0.01"},
    ]

    def handler(request):
        if request.url.path.endswith("/tickers"):
            return httpx.Response(200, json=tickers)
        return httpx.Response(200, json=contracts)

    client, transport = _client(handler)
    chain = client.option_chain("BTC_USDT")
    assert [call[0] for call in transport.calls] == [
        "/api/v4/options/tickers",
        "/api/v4/options/contracts",
    ]
    assert chain["underlying"] == "BTC_USDT"
    assert chain["index_price"] == pytest.approx(50000.0)
    assert len(chain["rows"]) == 2
    call_row = chain["rows"][0]
    assert call_row["strike"] == pytest.approx(55000.0)
    assert call_row["is_call"] is True
    assert call_row["multiplier"] == pytest.approx(0.01)
    assert call_row["position_size"] == 10
    assert call_row["gamma"] == pytest.approx(0.0001)
    assert call_row["mark_iv"] == pytest.approx(0.6)
    assert call_row["expiration_time"] == 1790000000
    assert chain["rows"][1]["is_call"] is False
    assert chain["fetched_at"] == int(NOW * 1000)


def test_option_chain_falls_back_to_name_parsing():
    tickers = [
        {
            "name": "BTC_USDT-20270103-55000-P",
            "gamma": 0.0001,
            "position_size": 1,
            "underlying_price": 50000.0,
            "expiration_time": 1790000000,
        }
    ]
    client, _ = _client(lambda request: httpx.Response(200, json=tickers))
    chain = client.option_chain("BTC_USDT")
    assert chain["rows"][0]["strike"] == pytest.approx(55000.0)
    assert chain["rows"][0]["is_call"] is False
    assert chain["rows"][0]["multiplier"] == 0.0


def test_option_chain_rejects_empty_chain():
    client, _ = _client(lambda request: httpx.Response(200, json=[]))
    with pytest.raises(GateMicroError, match="期权链为空"):
        client.option_chain("BTC_USDT")


def test_option_underlyings_parses_rows():
    payload = [{"name": "BTC_USDT", "index_price": "50000"}, {"name": "ETH_USDT", "index_price": "3000"}]
    client, transport = _client(lambda request: httpx.Response(200, json=payload))
    rows = client.option_underlyings()
    assert transport.calls[0][0] == "/api/v4/options/underlyings"
    assert [row["name"] for row in rows] == ["BTC_USDT", "ETH_USDT"]
    assert rows[0]["index_price"] == pytest.approx(50000.0)


# -------------------------------------------------------------------- errors
def test_transport_failure_raises_and_cools_down():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        raise httpx.ConnectError("boom", request=request)

    client, transport = _client(handler, failure_cooldown_seconds=30.0)
    with pytest.raises(GateMicroError, match="请求失败"):
        client.order_book("BTC/USDT:USDT")
    assert client.last_error
    assert client.is_ready("order_book") is False
    # Inside the cooldown the transport is not called again.
    with pytest.raises(GateMicroError, match="冷却"):
        client.order_book("BTC/USDT:USDT")
    assert len(transport.calls) == 1
    # Another family is unaffected.
    assert client.is_ready("trades") is True


def test_http_error_status_raises():
    client, _ = _client(lambda request: httpx.Response(500, json={"label": "INTERNAL"}))
    with pytest.raises(GateMicroError, match="请求失败"):
        client.contract_info("BTC/USDT:USDT")


def test_error_label_payload_raises():
    payload = {"label": "CONTRACT_NOT_FOUND", "message": "contract not found"}
    client, _ = _client(lambda request: httpx.Response(200, json=payload))
    with pytest.raises(GateMicroError, match="contract not found"):
        client.contract_info("BTC/USDT:USDT")


def test_close_is_idempotent():
    client, _ = _client(lambda request: httpx.Response(200, json={"bids": [], "asks": []}))
    client.close()
    client.close()
