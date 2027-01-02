"""Tests for free data-source selection, live ticker/forming-bar coverage and validation."""

from __future__ import annotations

import time

import pytest
from pydantic import ValidationError

from axiom_perp.api.schemas import SettingsPatch
from axiom_perp.config import DataConfig, Settings, save_settings, validate_data_provider
from axiom_perp.data.models import InstrumentSpec
from axiom_perp.data.provider import (
    BinanceFuturesProvider,
    BybitFuturesProvider,
    CcxtProvider,
    GateFuturesProvider,
    ProviderError,
    ResilientProvider,
)
from axiom_perp.data.service import MarketDataService
from axiom_perp.data.synthetic import generate_synthetic_candles

SYMBOL = "BTC/USDT:USDT"
TICKER_KEYS = {
    "last",
    "mark_price",
    "change_percentage",
    "high_24h",
    "low_24h",
    "volume_24h",
}


def _fake_live(name: str, ticker_price: float = 50000.0, fail: bool = False):
    class _Fake:
        def __init__(self) -> None:
            self.name = name
            self.candle_calls = 0
            self.ticker_calls = 0

        def fetch_candles(self, symbol, timeframe, limit):
            self.candle_calls += 1
            if fail:
                raise ProviderError(f"{name} candles down")
            return generate_synthetic_candles(symbol=symbol, timeframe=timeframe, limit=limit, seed=7)

        def fetch_spec(self, symbol):
            return InstrumentSpec(symbol=symbol, tick_size=0.1)

        def fetch_ticker(self, symbol):
            self.ticker_calls += 1
            if fail:
                raise ProviderError(f"{name} ticker down")
            return {
                "last": ticker_price,
                "mark_price": ticker_price,
                "change_percentage": 1.0,
                "high_24h": ticker_price + 100,
                "low_24h": ticker_price - 100,
                "volume_24h": 123456.0,
            }

        def fetch_forming_bar(self, symbol, timeframe):
            if fail:
                raise ProviderError(f"{name} forming bar down")
            return [1700000000000, ticker_price - 10, ticker_price + 10, ticker_price - 20, ticker_price, 12.5]

    return _Fake()


def _mock_response(payload):
    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return payload

    return _Resp()


class _MockClient:
    """Minimal httpx.Client stand-in (context manager + get)."""

    def __init__(self, routes, calls, timeout=8.0):
        self._routes = routes
        self._calls = calls
        self._timeout = timeout
        self.timeouts = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, params=None, timeout=None):
        self._calls.append((url, dict(params or {})))
        self.timeouts.append(timeout)
        for suffix, payload in self._routes.items():
            if suffix in url:
                return _mock_response(payload(params) if callable(payload) else payload)
        raise AssertionError(f"unexpected url: {url}")


# --------------------------------------------------------------- chain order
@pytest.mark.parametrize("venue", ["gate", "okx", "binance", "bybit"])
def test_explicit_single_venue_candles_only_use_that_venue(venue):
    p = ResilientProvider(provider=venue, fallback_synthetic=False)
    ordered = p._ordered()
    assert len(ordered) == 1
    assert ordered[0] is p._live[venue]

    # Even with a _preferred cached from an earlier auto run, explicit choice is sticky.
    other_key = "binance" if venue != "binance" else "bybit"
    p._preferred = p._live[other_key]
    assert p._ordered()[0] is p._live[venue]
    assert all(item is p._live[venue] for item in p._ordered())


def test_explicit_gate_candles_and_quotes_stay_on_gate_when_healthy():
    p = ResilientProvider(provider="gate", exchange_id="gate", fallback_synthetic=False)
    # Give Gate a distinct last price and mark the others broken.
    gate = _fake_live("gate", ticker_price=47000.0)
    p._live["gate"] = gate
    for key in ("binance", "bybit", "okx"):
        if key in p._live:
            p._live[key] = _fake_live(key, fail=True)

    frame = p.fetch_candles(SYMBOL, "15m", 120)
    assert len(frame) > 0 and p.last_source == "gate"
    assert gate.candle_calls == 1
    for key in ("binance", "bybit", "okx"):
        if key in p._live:
            assert p._live[key].candle_calls == 0

    ticker = p.fetch_ticker(SYMBOL)
    assert ticker is not None and ticker["last"] == 47000.0
    bar = p.fetch_forming_bar(SYMBOL, "15m")
    assert bar is not None and bar[4] == 47000.0 and len(bar) == 6


def test_auto_gate_venue_puts_gate_first_and_never_waits_okx_or_binance_first():
    p = ResilientProvider(provider="auto", exchange_id="gate", fallback_synthetic=False)
    chain = p._ordered()
    assert chain[0] is p._live["gate"]
    # Non-OKX auto chain keeps Gate first and does not probe OKX before Gate.
    assert p._live["gate"] in chain[:2]
    # No slow ccxt probe placed ahead of Gate.
    names = [getattr(item, "name", "") for item in chain]
    assert names[0] == "gate"


def test_auto_okx_venue_puts_okx_first_then_gate():
    p = ResilientProvider(provider="auto", exchange_id="okx", fallback_synthetic=False)
    chain = p._ordered()
    assert chain[0] is p._live["okx"]
    assert chain[1] is p._live["gate"]


def test_explicit_ccxt_venue_uses_only_ccxt_for_that_exchange(monkeypatch):
    built: list[tuple[str, list[str] | None, bool]] = []

    class _FakeCcxt:
        name = "ccxt"

        def __init__(self, exchange_id="binanceusdm", exchange_ids=None, timeout=8.0, testnet=False, strict=False):
            built.append((exchange_id, exchange_ids, strict))
            self.exchange_id = exchange_id
            self.strict = strict

        def fetch_candles(self, symbol, timeframe, limit):
            return generate_synthetic_candles(symbol=symbol, timeframe=timeframe, limit=limit, seed=3)

        def fetch_spec(self, symbol):
            return InstrumentSpec(symbol=symbol, tick_size=0.01)

        def fetch_ticker(self, symbol):
            return {"last": 43210.0, "mark_price": 43200.0, "change_percentage": 2.0}

        def fetch_forming_bar(self, symbol, timeframe):
            return [1700000000000, 1.0, 2.0, 0.5, 1.5, 10.0]

    monkeypatch.setattr("axiom_perp.data.provider.CcxtProvider", _FakeCcxt)
    p = ResilientProvider(provider="ccxt:bitget", exchange_id="gate", fallback_synthetic=False)
    chain = p._ordered()
    assert len(chain) == 1
    assert built == [("bitget", ["bitget"], True)]
    assert p.fetch_candles(SYMBOL, "15m", 50) is not None
    assert p.fetch_ticker(SYMBOL)["last"] == 43210.0
    assert p.fetch_forming_bar(SYMBOL, "15m")[4] == 1.5
    # Execution venue exchange_id stays untouched.
    assert p.exchange_id == "gate"


def test_bare_ccxt_keeps_legacy_candidate_probing(monkeypatch):
    seen: list[tuple[str, list[str] | None]] = []

    class _FakeCcxt:
        name = "ccxt"

        def __init__(self, exchange_id="binanceusdm", exchange_ids=None, timeout=8.0, testnet=False, strict=False):
            seen.append((exchange_id, exchange_ids))

        def fetch_candles(self, symbol, timeframe, limit):
            return generate_synthetic_candles(symbol=symbol, timeframe=timeframe, limit=limit, seed=1)

    monkeypatch.setattr("axiom_perp.data.provider.CcxtProvider", _FakeCcxt)
    p = ResilientProvider(provider="ccxt", exchange_id="gate", fallback_synthetic=False)
    chain = p._ordered()
    assert len(chain) == 1
    assert seen and seen[0][1] is not None and len(seen[0][1]) > 1


def test_ccxt_unsupported_exchange_id_falls_back_to_synthetic_or_none(monkeypatch):
    real = CcxtProvider

    def _boom(*args, **kwargs):
        # Exercise real CcxtProvider validation for an unknown venue id.
        return real(exchange_id="__no_such_venue__", exchange_ids=["__no_such_venue__"])

    monkeypatch.setattr("axiom_perp.data.provider.CcxtProvider", _boom)
    p = ResilientProvider(provider="ccxt:__no_such_venue__", fallback_synthetic=False)
    assert p._ordered() == []
    with pytest.raises(ProviderError):
        p.fetch_candles(SYMBOL, "15m", 50)
    # Ticker / forming bar never raise even when ccxt venue is invalid.
    # (Strict ccxt order has no other venues in _quote_order besides live REST fallbacks,
    # which we disable by stubbing them broken.)
    for item in p._live.values():
        monkeypatch.setattr(item, "fetch_ticker", lambda symbol: (_ for _ in ()).throw(ProviderError("off")), raising=False)
        monkeypatch.setattr(item, "fetch_forming_bar", lambda symbol, tf: None, raising=False)
    assert p.fetch_ticker(SYMBOL) is None
    assert p.fetch_forming_bar(SYMBOL, "15m") is None


# ----------------------------------------------------- per-provider ticker/bar
def test_binance_fetch_ticker_and_forming_bar(monkeypatch):
    calls = []
    routes = {
        "/fapi/v1/ticker/24hr": {
            "symbol": "BTCUSDT",
            "lastPrice": "47123.40",
            "priceChangePercent": "2.35",
            "highPrice": "48000.0",
            "lowPrice": "45000.0",
            "volume": "1234.5",
            "quoteVolume": "58000000.0",
        },
        "/fapi/v1/klines": [
            [1700000000000, "47000", "47100", "46900", "47050", "10.5", 0, "0", 0, "0", "0", "0"],
            [1700000900000, "47050", "47150", "47010", "47123.4", "12.25", 0, "0", 0, "0", "0", "0"],
        ],
    }
    monkeypatch.setattr("axiom_perp.data.provider.httpx.Client", lambda timeout=8.0: _MockClient(routes, calls))
    prov = BinanceFuturesProvider(timeout=3.0)
    t = prov.fetch_ticker(SYMBOL)
    assert TICKER_KEYS.issubset(t.keys())
    assert t["last"] == pytest.approx(47123.4)
    assert t["change_percentage"] == pytest.approx(2.35)
    assert t["high_24h"] == pytest.approx(48000.0)
    assert t["low_24h"] == pytest.approx(45000.0)

    # Micro-cache: second call within 2s does not hit network again.
    n_calls = len(calls)
    t_cached = prov.fetch_ticker(SYMBOL)
    assert t_cached == t and len(calls) == n_calls

    bar = prov.fetch_forming_bar(SYMBOL, "15m")
    assert bar == [1700000900000, 47050.0, 47150.0, 47010.0, 47123.4, 12.25]


def test_binance_forming_bar_error_returns_none(monkeypatch):
    def _fail(*args, **kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr("axiom_perp.data.provider.httpx.Client", _fail)
    prov = BinanceFuturesProvider(timeout=1.0)
    assert prov.fetch_forming_bar(SYMBOL, "15m") is None
    assert prov.fetch_forming_bar(SYMBOL, "99x") is None
    with pytest.raises(ProviderError):
        prov.fetch_ticker(SYMBOL)


def test_bybit_fetch_ticker_and_forming_bar(monkeypatch):
    calls = []
    routes = {
        "/v5/market/tickers": {
            "result": {
                "list": [
                    {
                        "symbol": "BTCUSDT",
                        "lastPrice": "47100.5",
                        "markPrice": "47099.0",
                        "indexPrice": "47101.0",
                        "price24hPcnt": "0.0125",
                        "highPrice24h": "47600",
                        "lowPrice24h": "46000",
                        "volume24h": "5000",
                        "turnover24h": "235000000",
                        "fundingRate": "0.0001",
                    }
                ]
            }
        },
        "/v5/market/kline": {
            "result": {
                # Bybit returns newest-first list.
                "list": [
                    ["1700000900000", "47050", "47120", "47020", "47100.5", "8.5", "400000"],
                    ["1700000000000", "46900", "47060", "46850", "47050", "12.0", "560000"],
                ]
            }
        },
    }
    monkeypatch.setattr("axiom_perp.data.provider.httpx.Client", lambda timeout=8.0: _MockClient(routes, calls))
    prov = BybitFuturesProvider(timeout=3.0)
    t = prov.fetch_ticker(SYMBOL)
    assert TICKER_KEYS.issubset(t.keys())
    assert t["last"] == pytest.approx(47100.5)
    assert t["mark_price"] == pytest.approx(47099.0)
    assert t["change_percentage"] == pytest.approx(1.25)
    bar = prov.fetch_forming_bar(SYMBOL, "15m")
    assert bar == [1700000900000, 47050.0, 47120.0, 47020.0, 47100.5, 8.5]


def test_gate_fetch_ticker_uses_realtime_last_and_microcache(monkeypatch):
    calls = []
    state = {"last": "47100.0"}

    def _ticker_payload(params):
        return [
            {
                "contract": "BTC_USDT",
                "last": state["last"],
                "mark_price": "47095.0",
                "index_price": "47102.0",
                "change_percentage": "-4.2",
                "high_24h": "49600.0",
                "low_24h": "46300.0",
                "volume_24h": "670000000",
                "volume_24h_base": "14200",
                "volume_24h_quote": "3260000000",
                "funding_rate": "0.00001",
            }
        ]

    contract_payload = {"name": "BTC_USDT", "quanto_multiplier": "0.0001", "order_price_round": "0.1"}

    def _kline_payload(params):
        return [
            {"t": 1700000000, "o": "47000", "h": "47100", "l": "46950", "c": "47080", "v": 1000},
            {"t": 1700000900, "o": "47080", "h": "47150", "l": "47020", "c": "47090", "v": 2000},
        ]

    routes = {
        "/api/v4/futures/usdt/tickers": _ticker_payload,
        "/api/v4/futures/usdt/candlesticks": _kline_payload,
        "/api/v4/futures/usdt/contracts/BTC_USDT": contract_payload,
    }
    monkeypatch.setattr("axiom_perp.data.provider.httpx.Client", lambda timeout=8.0: _MockClient(routes, calls))
    prov = GateFuturesProvider(timeout=3.0)
    t1 = prov.fetch_ticker(SYMBOL)
    assert TICKER_KEYS.issubset(t1.keys())
    assert t1["last"] == 47100.0 and t1["mark_price"] == 47095.0 and t1["change_percentage"] == -4.2
    # Immediate repeat within <=2s hits micro-cache.
    prov.fetch_ticker(SYMBOL)
    ticker_hits = [c for c in calls if "tickers" in c[0]]
    assert len(ticker_hits) == 1

    # Force expiry of the micro-cache and verify the new last price is picked up.
    key = "BTC_USDT"
    prov._ticker_cache[key] = (prov._ticker_cache[key][0], time.monotonic() - 3.0)
    state["last"] = "47155.5"
    t2 = prov.fetch_ticker(SYMBOL)
    assert t2["last"] == 47155.5

    bar = prov.fetch_forming_bar(SYMBOL, "15m")
    assert bar is not None
    assert bar[0] == 1700000900000
    assert bar[4] == 47155.5  # pinned to live last price
    assert bar[5] == pytest.approx(2000 * 0.0001)


def test_ccxt_fetch_ticker_and_forming_bar():
    class _Exchange:
        def fetch_ticker(self, symbol):
            assert symbol == "BTC/USDT:USDT"
            return {
                "symbol": symbol,
                "last": 47150.0,
                "markPrice": 47145.0,
                "high": 48000.0,
                "low": 46000.0,
                "percentage": 1.75,
                "baseVolume": 1000.0,
                "quoteVolume": 47000000.0,
                "fundingRate": 0.0001,
            }

        def fetch_ohlcv(self, symbol, timeframe="15m", limit=2):
            return [
                [1700000000000, 47000, 47100, 46900, 47050, 5.0],
                [1700000900000, 47050, 47200, 47040, 47150.0, 6.25],
            ]

    prov = CcxtProvider.__new__(CcxtProvider)
    prov.exchange_id = "bitget"
    prov.exchange_ids = ["bitget"]
    prov.active_exchange_id = "bitget"
    prov.strict = True
    prov.timeout = 3.0
    prov.testnet = False
    prov._exchange = _Exchange()
    prov._markets = {"BTC/USDT:USDT": {"swap": True, "linear": True, "base": "BTC", "quote": "USDT"}}
    prov._ticker_cache = {}
    prov._forming_cache = {}

    t = prov.fetch_ticker(SYMBOL)
    assert TICKER_KEYS.issubset(t.keys())
    assert t["last"] == 47150.0 and t["mark_price"] == 47145.0 and t["change_percentage"] == 1.75
    bar = prov.fetch_forming_bar(SYMBOL, "15m")
    assert bar == [1700000900000, 47050.0, 47200.0, 47040.0, 47150.0, 6.25]


def test_resilient_ticker_and_forming_bar_fall_back_on_failure_and_none_on_synthetic():
    p = ResilientProvider(provider="binance", fallback_synthetic=False)
    broken_binance = _fake_live("binance", fail=True)
    good_gate = _fake_live("gate", ticker_price=48222.0)
    p._live["binance"] = broken_binance
    p._live["gate"] = good_gate

    t = p.fetch_ticker(SYMBOL)
    assert t is not None and t["last"] == 48222.0
    bar = p.fetch_forming_bar(SYMBOL, "15m")
    assert bar is not None and bar[4] == 48222.0

    # When every source fails, never raise — return None.
    for key in p._live:
        p._live[key] = _fake_live(key, fail=True)
    assert p.fetch_ticker(SYMBOL) is None
    assert p.fetch_forming_bar(SYMBOL, "15m") is None

    # Explicit synthetic never touches live tickers.
    s = ResilientProvider(provider="synthetic", fallback_synthetic=False)
    for key in s._live:
        s._live[key] = _fake_live(key, ticker_price=1.0)
    assert s.fetch_ticker(SYMBOL) is None
    assert s.fetch_forming_bar(SYMBOL, "15m") is None


def test_market_data_service_reconfigure_switches_provider_and_clears_caches():
    settings = Settings.model_validate({"data": {"provider": "synthetic", "fallback_synthetic": False}})
    svc = MarketDataService(settings)
    frame1 = svc.candles(SYMBOL, "15m", limit=50)
    assert svc.source == "synthetic"
    old_provider = svc.provider

    updated = settings.model_copy(deep=True)
    updated.data.provider = "gate"
    svc.reconfigure(updated)
    assert svc.provider is not old_provider
    assert svc.provider.requested == "gate"
    assert svc.provider._live["gate"] is svc.provider._ordered()[0]
    assert svc.provider.fallback_synthetic is False

    # Ensure old candle cache was not reused (fetch_candles invoked on new provider).
    fake = _fake_live("gate")
    svc.provider._live["gate"] = fake
    svc.candles(SYMBOL, "15m", limit=50)
    assert fake.candle_calls == 1
    assert frame1 is not None


# ----------------------------------------------------------- config validation
@pytest.mark.parametrize(
    "value,expected",
    [
        ("auto", "auto"),
        ("gate", "gate"),
        ("okx", "okx"),
        ("binance", "binance"),
        ("bybit", "bybit"),
        ("synthetic", "synthetic"),
        ("  GATE  ", "gate"),
        ("ccxt:okx", "ccxt:okx"),
        ("ccxt:binanceusdm", "ccxt:binanceusdm"),
        ("ccxt:bitget", "ccxt:bitget"),
        ("ccxt:bingx", "ccxt:bingx"),
        ("CCXT:KuCoinFutures", "ccxt:kucoinfutures"),
    ],
)
def test_validate_data_provider_accepts_supported_formats(value, expected):
    assert validate_data_provider(value) == expected
    assert DataConfig(provider=value).provider == expected


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "unknown",
        "okx_pro",
        "ccxt:",
        "ccxt: ",
        "ccxt:bad venue!",
        "ccxt:bad/name",
        "ccxt:okx:swap",
        "https://example.com",
        None,
        123,
    ],
)
def test_validate_data_provider_rejects_invalid_values_with_chinese_error(bad):
    with pytest.raises(ValueError) as exc_info:
        validate_data_provider(bad)
    msg = str(exc_info.value)
    assert any("\u4e00" <= ch <= "\u9fff" for ch in msg), msg

    with pytest.raises(ValidationError):
        DataConfig(provider=bad)  # type: ignore[arg-type]


def test_settings_and_settings_patch_validate_data_provider():
    s = Settings.model_validate({"data": {"provider": "ccxt:bingx"}})
    assert s.data.provider == "ccxt:bingx"
    with pytest.raises(ValidationError):
        Settings.model_validate({"data": {"provider": "garbage"}})

    patch = SettingsPatch(data={"provider": "  CCXT:Bitget "})
    assert patch.to_patch()["data"]["provider"] == "ccxt:bitget"
    assert SettingsPatch(data={"fallback_synthetic": False}).to_patch() == {
        "data": {"fallback_synthetic": False}
    }
    with pytest.raises(ValidationError):
        SettingsPatch(data={"provider": "ccxt:"})


def test_save_settings_rejects_invalid_provider_without_touching_disk(tmp_path, monkeypatch):
    import json as _json

    from axiom_perp import utils as _utils

    monkeypatch.setattr(_utils, "json", _json, raising=False)
    path = tmp_path / "settings.json"
    save_settings({"data": {"provider": "gate"}}, path=path)
    before = path.read_text(encoding="utf-8")
    with pytest.raises(ValidationError):
        save_settings({"data": {"provider": "ccxt:"}}, path=path)
    assert path.read_text(encoding="utf-8") == before


# --------------------------------------------- persistent HTTP connection pool
def _counting_client_factory(monkeypatch, routes, calls):
    import axiom_perp.data.provider as provider_module

    created: list[object] = []

    class _PersistentMockClient(_MockClient):
        def __init__(self, timeout=8.0):
            super().__init__(routes, calls, timeout=timeout)
            self.is_closed = False
            self.closed = False
            created.append(self)

        def close(self):
            self.closed = True
            self.is_closed = True

    monkeypatch.setattr(
        provider_module.httpx, "Client", lambda timeout=8.0: _PersistentMockClient(timeout)
    )
    return created


def _gate_routes():
    def _ticker_payload(params):
        return [
            {
                "contract": params.get("contract", "BTC_USDT"),
                "last": "47100.0",
                "mark_price": "47095.0",
                "index_price": "47102.0",
                "change_percentage": "-4.2",
                "high_24h": "49600.0",
                "low_24h": "46300.0",
                "volume_24h": "670000000",
                "volume_24h_base": "14200",
                "volume_24h_quote": "3260000000",
                "funding_rate": "0.00001",
            }
        ]

    def _kline_payload(params):
        return [
            {"t": 1700000000, "o": "47000", "h": "47100", "l": "46950", "c": "47080", "v": 1000},
            {"t": 1700000900, "o": "47080", "h": "47150", "l": "47020", "c": "47090", "v": 2000},
        ]

    return {
        "/api/v4/futures/usdt/tickers": _ticker_payload,
        "/api/v4/futures/usdt/candlesticks": _kline_payload,
        "/api/v4/futures/usdt/contracts/BTC_USDT": {
            "name": "BTC_USDT", "quanto_multiplier": "0.0001", "order_price_round": "0.1"
        },
    }


def test_gate_provider_reuses_one_persistent_http_client_and_closes_it(monkeypatch):
    calls = []
    created = _counting_client_factory(monkeypatch, _gate_routes(), calls)
    prov = GateFuturesProvider(timeout=3.0)
    assert created == []  # lazy: no connection until the first request

    prov.fetch_ticker(SYMBOL)
    prov.fetch_ticker(SYMBOL)  # micro-cache hit -> no extra request
    prov.fetch_forming_bar(SYMBOL, "15m")
    prov.fetch_candles(SYMBOL, "15m", 10)
    prov.fetch_spec(SYMBOL)

    # One client for every request instead of one per call (TCP+TLS per call).
    assert len(created) == 1
    assert created[0].closed is False
    assert sum("tickers" in url for url, _ in calls) == 1
    assert len(calls) >= 5
    # Timeout semantics preserved: normal requests use the client default,
    # forming-bar calls keep the per-request min(timeout, 4.0) override.
    assert set(created[0].timeouts) == {None, 3.0}

    prov.close()
    assert created[0].closed is True
    # After closing, the next real request lazily creates a fresh pooled client.
    prov._ticker_cache.clear()
    prov.fetch_ticker(SYMBOL)
    assert len(created) == 2


def test_gate_provider_pool_single_client_under_concurrent_requests(monkeypatch):
    import threading

    calls = []
    created = _counting_client_factory(monkeypatch, _gate_routes(), calls)
    prov = GateFuturesProvider(timeout=3.0)
    barrier = threading.Barrier(6)
    errors: list[BaseException] = []

    def _worker(index: int) -> None:
        try:
            barrier.wait(timeout=5)
            prov.fetch_ticker(f"COIN{index}/USDT:USDT")
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors
    # All six concurrent first requests share one lazily-created client.
    assert len(created) == 1
    assert len(calls) == 6
    prov.close()


def test_live_providers_binance_and_bybit_reuse_persistent_clients(monkeypatch):
    calls = []
    created = _counting_client_factory(
        monkeypatch,
        {
            "/fapi/v1/ticker/24hr": {
                "symbol": "BTCUSDT", "lastPrice": "47123.4", "priceChangePercent": "2.35",
                "highPrice": "48000.0", "lowPrice": "45000.0", "volume": "1234.5",
                "quoteVolume": "58000000.0",
            },
            "/v5/market/tickers": {
                "result": {"list": [{
                    "symbol": "BTCUSDT", "lastPrice": "47100.5", "markPrice": "47099.0",
                    "indexPrice": "47101.0", "price24hPcnt": "0.0125",
                    "highPrice24h": "47600", "lowPrice24h": "46000",
                    "volume24h": "5000", "turnover24h": "235000000", "fundingRate": "0.0001",
                }]}
            },
        },
        calls,
    )
    binance = BinanceFuturesProvider(timeout=3.0)
    binance.fetch_ticker(SYMBOL)
    binance._ticker_cache.clear()
    binance.fetch_ticker(SYMBOL)
    bybit = BybitFuturesProvider(timeout=3.0)
    bybit.fetch_ticker(SYMBOL)
    bybit._ticker_cache.clear()
    bybit.fetch_ticker(SYMBOL)
    # One pooled client per provider, reused by later requests.
    assert len(created) == 2
    assert len(calls) == 4
    binance.close()
    bybit.close()
    assert all(client.closed for client in created)


def test_resilient_close_closes_every_live_provider_pool():
    p = ResilientProvider(provider="gate", fallback_synthetic=False)
    for provider in p._live.values():
        assert hasattr(provider, "close")
    p.close()  # never raises even when no client was ever created
