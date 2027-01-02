"""Offline tests for the OKX perpetual data provider wired into ResilientProvider.

No network: the provider is fed a fake client (or an ``OkxClient`` with an
``httpx.MockTransport``), exactly like ``tests/test_okx.py``.
"""

from __future__ import annotations

import httpx
import pandas as pd
import pytest

from axiom_perp.data.okx import OkxClient
from axiom_perp.data.okx_provider import OKX_BARS, OkxFuturesProvider
from axiom_perp.data.provider import ProviderError, ResilientProvider
from axiom_perp.data.synthetic import generate_synthetic_candles

NOW = 1_700_000_100.0
STEP_15M = 15 * 60 * 1000


def _ok(payload: dict) -> httpx.Response:
    return httpx.Response(200, json=payload)


def _swap_instrument() -> dict:
    return {
        "instId": "BTC-USDT-SWAP",
        "instType": "SWAP",
        "instFamily": "BTC-USD",
        "uly": "BTC-USD",
        "ctVal": "0.01",
        "ctMult": "1",
        "ctValCcy": "BTC",
        "tickSz": "0.1",
        "minSz": "0.01",
        "lotSz": "0.01",
        "state": "live",
    }


def _candle_row(ts: int, close: float, confirm: int = 1, vol: str = "10") -> list[str]:
    return [
        str(ts),
        str(close - 1),
        str(close + 2),
        str(close - 2),
        str(close),
        vol,
        "0",
        str(close * float(vol)),
        str(confirm),
    ]


def _mock_client(rows_by_after: dict[str | None, list[list[str]]], seen: list[dict] | None = None) -> OkxClient:
    """OkxClient whose candle endpoints serve ``rows_by_after`` keyed by ``after``."""

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if seen is not None:
            seen.append({"path": request.url.path, **params})
        if request.url.path == "/api/v5/public/instruments":
            return _ok({"code": "0", "msg": "", "data": [_swap_instrument()]})
        if request.url.path == "/api/v5/public/funding-rate":
            return _ok({"code": "0", "msg": "", "data": [{"instId": "BTC-USDT-SWAP", "fundingRate": "0.0001", "fundingTime": "1699999999000"}]})
        if request.url.path in {"/api/v5/market/candles", "/api/v5/market/history-candles"}:
            return _ok({"code": "0", "msg": "", "data": rows_by_after.get(params.get("after"), [])})
        return _ok({"code": "0", "msg": "", "data": []})

    return OkxClient(
        enabled=True,
        transport=httpx.MockTransport(handler),
        clock=lambda: NOW,
        candles_ttl_seconds=0.0,
        instruments_ttl_seconds=0.0,
    )


def _series(count: int, start_ts: int) -> list[list[str]]:
    """Ascending OKX candle rows (OKX returns them newest-first)."""
    rows = [_candle_row(start_ts + index * STEP_15M, 100.0 + index) for index in range(count)]
    return list(reversed(rows))


# ---------------------------------------------------------------- candles
def test_fetch_candles_pages_backwards_keeps_closed_bars_and_scales_volume():
    newest_ts = 1_000_000 * STEP_15M
    page1 = _series(300, newest_ts - 299 * STEP_15M)
    # Newest row is still forming (confirm=0) and must be dropped.
    page1.insert(0, _candle_row(newest_ts + STEP_15M, 999.0, confirm=0))
    older = _series(120, newest_ts - 299 * STEP_15M - 120 * STEP_15M)
    seen: list[dict] = []
    # OKX history pagination: ``after=<oldest ts of the previous page>``.
    client = _mock_client({None: page1, str(newest_ts - 299 * STEP_15M): older}, seen)
    provider = OkxFuturesProvider(client=client)

    frame = provider.fetch_candles("BTC/USDT:USDT", "15m", 350)

    assert list(frame.columns) == ["ts", "open", "high", "low", "close", "volume"]
    assert len(frame) == 350
    assert frame["ts"].is_monotonic_increasing
    assert frame["ts"].iloc[-1] == newest_ts  # the forming bar is gone
    assert frame["ts"].iloc[0] == newest_ts - 349 * STEP_15M
    # OKX vol is in contracts (10) -> base coin with ctVal 0.01 * ctMult 1.
    assert frame["volume"].iloc[-1] == pytest.approx(0.1)

    candle_calls = [call for call in seen if call["path"].endswith("candles")]
    assert candle_calls[0]["path"] == "/api/v5/market/candles"
    assert candle_calls[0]["bar"] == "15m"
    assert "after" not in candle_calls[0]
    assert candle_calls[1]["path"] == "/api/v5/market/history-candles"
    assert candle_calls[1]["after"] == str(newest_ts - 299 * STEP_15M)
    assert all(call["instId"] == "BTC-USDT-SWAP" for call in candle_calls)


def test_fetch_candles_maps_timeframes_to_okx_bar_names():
    assert OKX_BARS["15m"] == "15m"
    assert OKX_BARS["1h"] == "1H"
    assert OKX_BARS["4h"] == "4H"
    assert OKX_BARS["1d"] == "1D"
    seen: list[dict] = []
    client = _mock_client({None: _series(5, 1000 * STEP_15M)}, seen)
    provider = OkxFuturesProvider(client=client)
    provider.fetch_candles("BTC/USDT:USDT", "1h", 3)
    candle_calls = [call for call in seen if call["path"].endswith("candles")]
    assert candle_calls[0]["bar"] == "1H"
    with pytest.raises(ProviderError, match="unsupported timeframe"):
        provider.fetch_candles("BTC/USDT:USDT", "7m", 3)


def test_fetch_candles_empty_payload_raises_provider_error():
    provider = OkxFuturesProvider(client=_mock_client({None: []}))
    with pytest.raises(ProviderError, match="empty kline payload"):
        provider.fetch_candles("BTC/USDT:USDT", "15m", 10)


# ------------------------------------------------------------------- spec
def test_fetch_spec_converts_contract_sizes_to_base_coin():
    client = _mock_client({None: [_candle_row(1000 * STEP_15M, 20000.0)]})
    spec = OkxFuturesProvider(client=client).fetch_spec("BTC/USDT:USDT")
    assert spec.symbol == "BTC/USDT:USDT"
    assert spec.tick_size == pytest.approx(0.1)
    assert spec.step_size == pytest.approx(0.0001)  # 0.01 contract * 0.01 BTC
    assert spec.min_qty == pytest.approx(0.0001)
    assert spec.min_notional == pytest.approx(0.0001 * 20000.0)
    assert spec.max_leverage == pytest.approx(20.0)
    assert spec.contract_type == "linear"
    assert spec.extra["contract"] == "BTC-USDT-SWAP"
    assert spec.extra["quanto_multiplier"] == pytest.approx(0.01)


# ------------------------------------------------------------ ticker / bar
def test_fetch_ticker_composes_24h_fields_from_hourly_candles():
    hourly = _series(30, 1000 * STEP_15M)
    hourly[0] = _candle_row(2000 * STEP_15M, 123.0, confirm=0)  # forming, ignored
    client = _mock_client({None: hourly})
    ticker = OkxFuturesProvider(client=client).fetch_ticker("BTC/USDT:USDT")
    assert ticker["last"] > 0
    assert ticker["high_24h"] >= ticker["low_24h"]
    assert ticker["volume_24h_base"] > 0
    assert ticker["funding_rate"] == pytest.approx(0.0001)


def _ticker_client(*, last: str = "47711.2", mark_px: str | None = "47707.6", seen: list[dict] | None = None) -> OkxClient:
    """OkxClient serving a live ticker + optional mark price (both public)."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if seen is not None:
            seen.append({"path": path, **dict(request.url.params)})
        if path == "/api/v5/market/ticker":
            return _ok(
                {
                    "code": "0",
                    "msg": "",
                    "data": [
                        {
                            "instType": "SWAP",
                            "instId": "BTC-USDT-SWAP",
                            "last": last,
                            "lastSz": "0.21",
                            "askPx": "47711.3",
                            "bidPx": "47711.2",
                            "open24h": "49573.8",
                            "high24h": "49702.8",
                            "low24h": "47367.5",
                            "volCcy24h": "95622.9825",
                            "vol24h": "9562298.25",
                            "ts": "1798841645672",
                            "sodUtc0": "49353.4",
                        }
                    ],
                }
            )
        if path == "/api/v5/public/mark-price":
            rows = [{"instType": "SWAP", "instId": "BTC-USDT-SWAP", "markPx": mark_px, "ts": "1798841645672"}] if mark_px else []
            return _ok({"code": "0", "msg": "", "data": rows})
        if path == "/api/v5/public/instruments":
            return _ok({"code": "0", "msg": "", "data": [_swap_instrument()]})
        if path == "/api/v5/public/funding-rate":
            return _ok({"code": "0", "msg": "", "data": [{"instId": "BTC-USDT-SWAP", "fundingRate": "0.0001", "fundingTime": "1699999999000"}]})
        return _ok({"code": "0", "msg": "", "data": []})

    return OkxClient(
        enabled=True,
        transport=httpx.MockTransport(handler),
        clock=lambda: NOW,
        candles_ttl_seconds=0.0,
        instruments_ttl_seconds=0.0,
    )


def test_fetch_ticker_uses_live_ticker_last_and_24h_fields():
    seen: list[dict] = []
    provider = OkxFuturesProvider(client=_ticker_client(last="47711.2", mark_px="47707.6", seen=seen))
    ticker = provider.fetch_ticker("BTC/USDT:USDT")

    assert [call["path"] for call in seen][:2] == ["/api/v5/market/ticker", "/api/v5/public/instruments"]
    assert "/api/v5/market/candles" not in [call["path"] for call in seen]  # no 1H synthesis
    assert ticker["last"] == pytest.approx(47711.2)
    assert ticker["mark_price"] == pytest.approx(47707.6)
    assert ticker["funding_rate"] == pytest.approx(0.0001)
    assert ticker["high_24h"] == pytest.approx(49702.8)
    assert ticker["low_24h"] == pytest.approx(47367.5)
    # change = last / open24h - 1
    assert ticker["change_percentage"] == pytest.approx((47711.2 / 49573.8 - 1.0) * 100.0)
    # volCcy24h is base coin; quote volume = base * last
    assert ticker["volume_24h_base"] == pytest.approx(95622.9825)
    assert ticker["volume_24h"] == pytest.approx(95622.9825 * 47711.2)
    assert ticker["volume_24h_quote"] == ticker["volume_24h"]
    assert ticker["quanto_multiplier"] == pytest.approx(0.01)


def test_fetch_ticker_falls_back_to_last_when_mark_price_unavailable():
    provider = OkxFuturesProvider(client=_ticker_client(last="47711.2", mark_px=None))
    ticker = provider.fetch_ticker("BTC/USDT:USDT")
    assert ticker["last"] == pytest.approx(47711.2)
    assert ticker["mark_price"] == pytest.approx(47711.2)


def test_fetch_ticker_falls_back_to_hourly_composition_when_ticker_is_empty():
    hourly = _series(30, 1000 * STEP_15M)
    seen: list[dict] = []
    client = _mock_client({None: hourly}, seen)
    ticker = OkxFuturesProvider(client=client).fetch_ticker("BTC/USDT:USDT")
    assert any(call["path"] == "/api/v5/market/ticker" for call in seen)
    assert any(call["path"] == "/api/v5/market/candles" for call in seen)
    assert ticker["last"] == pytest.approx(100.0 + 29)
    assert ticker["mark_price"] == pytest.approx(ticker["last"])


def test_fetch_forming_bar_returns_newest_row():
    rows = _series(3, 1000 * STEP_15M)
    rows[0] = _candle_row(2000 * STEP_15M, 555.0, confirm=0)
    client = _mock_client({None: rows})
    bar = OkxFuturesProvider(client=client).fetch_forming_bar("BTC/USDT:USDT", "15m")
    assert bar is not None
    assert bar[0] == 2000 * STEP_15M
    assert bar[4] == pytest.approx(555.0)
    assert bar[5] == pytest.approx(0.1)


# --------------------------------------------------- ResilientProvider hook
def test_resilient_provider_explicit_okx_uses_okx_source():
    class _Good:
        name = "okx"

        def fetch_candles(self, symbol, timeframe, limit):
            return generate_synthetic_candles(limit=limit, seed=5)

    provider = ResilientProvider(provider="okx", fallback_synthetic=False)
    provider._live["okx"] = _Good()
    frame = provider.fetch_candles("BTC/USDT:USDT", "15m", 50)
    assert isinstance(frame, pd.DataFrame) and len(frame) >= 50
    assert provider.last_source == "okx"
    assert provider.last_error is None


def test_resilient_provider_auto_prefers_okx_when_venue_is_okx():
    provider = ResilientProvider(provider="auto", exchange_id="okx", fallback_synthetic=False)
    assert provider._ordered()[0] is provider._live["okx"]

    # A non-OKX venue keeps the original chain (Gate first, OKX not consulted).
    other = ResilientProvider(provider="auto", exchange_id="gate", fallback_synthetic=False)
    assert other._ordered()[0] is other._live["gate"]
    assert other._live["okx"] not in other._ordered()


def test_resilient_provider_okx_failure_falls_back_to_next_provider():
    class _Broken:
        name = "okx"

        def fetch_candles(self, symbol, timeframe, limit):
            raise ProviderError("down")

    class _Good:
        name = "gate"

        def fetch_candles(self, symbol, timeframe, limit):
            return generate_synthetic_candles(limit=limit, seed=9)

    provider = ResilientProvider(provider="auto", exchange_id="okx", fallback_synthetic=False)
    provider._live["okx"] = _Broken()
    provider._live["gate"] = _Good()
    frame = provider.fetch_candles("BTC/USDT:USDT", "15m", 40)
    assert isinstance(frame, pd.DataFrame) and len(frame) >= 40
    assert provider.last_source == "gate"


def test_resilient_provider_fetch_spec_moves_okx_to_front_when_okx_answers():
    class _OkxSpec:
        name = "okx"

        def fetch_spec(self, symbol):
            from axiom_perp.data.models import InstrumentSpec

            return InstrumentSpec(symbol=symbol, tick_size=0.1, extra={"exchange": "okx"})

        def fetch_candles(self, symbol, timeframe, limit):  # pragma: no cover - unused
            raise ProviderError("unused")

    provider = ResilientProvider(provider="auto", exchange_id="okx", fallback_synthetic=False)
    provider._live["okx"] = _OkxSpec()
    spec = provider.fetch_spec("BTC/USDT:USDT")
    assert spec.extra == {"exchange": "okx"}
    assert provider._preferred is provider._live["okx"]
