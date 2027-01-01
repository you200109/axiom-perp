"""Exchange data providers (ccxt first, hand-written REST as fallback, synthetic last).

The primary provider is `ccxt <https://github.com/ccxt/ccxt>`_ (MIT, 45k+ stars),
which speaks a single unified API across Binance / Bybit / Gate perpetual
futures.  The hand-written REST clients stay in place as a second level of
fallback, and the deterministic synthetic provider is the last resort so the
system keeps working when the network is unavailable.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeout
from typing import Protocol

import httpx
import pandas as pd

from ..utils import timeframe_to_ms
from .models import InstrumentSpec, drop_unclosed_bars, normalize_candles
from .synthetic import generate_synthetic_candles

LOGGER = logging.getLogger(__name__)

BINANCE_INTERVALS = {
    "1m": "1m",
    "3m": "3m",
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1h",
    "2h": "2h",
    "4h": "4h",
    "6h": "6h",
    "12h": "12h",
    "1d": "1d",
}


class ProviderError(RuntimeError):
    """Raised when a data provider cannot serve the request."""


def split_symbol(symbol: str) -> tuple[str, str]:
    """Split ``BTC/USDT:USDT`` into ``("BTC", "USDT")``."""
    # The ``:QUOTE`` suffix only marks the contract asset of a perpetual
    # (``BTC/USDT:USDT`` -> contract settled in USDT) and is not part of the
    # base ticker.
    text = symbol.split(":", 1)[0]
    # Gate-style contract ids use an underscore separator: ``BTC_USDT``.
    # Normalise it to the pair form so the compact branch below does not
    # treat the underscore as part of the base ticker.
    if "/" not in text and "_" in text:
        text = text.replace("_", "/", 1)
    if "/" in text:
        base, quote = text.split("/", 1)
    else:
        compact = text.strip().upper()
        quote = "USDT"
        base = compact
        for candidate in ("FDUSD", "USDT", "USDC", "BUSD", "TUSD", "DAI", "USD", "EUR", "BTC", "ETH", "BNB"):
            if compact.endswith(candidate) and len(compact) > len(candidate):
                base = compact[: -len(candidate)]
                quote = candidate
                break
    return base.strip().upper(), quote.strip().upper()


def base_symbol(symbol: str) -> str:
    """``BTC/USDT:USDT`` -> ``BTCUSDT``."""
    base, quote = split_symbol(symbol)
    return f"{base}{quote}"


class DataProvider(Protocol):
    """Contract every market data source must satisfy."""

    name: str

    def fetch_candles(self, symbol: str, timeframe: str, limit: int) -> pd.DataFrame:
        """Return a normalised candle frame."""

    def fetch_spec(self, symbol: str) -> InstrumentSpec:
        """Return exchange filters for ``symbol``."""


class BinanceFuturesProvider:
    """Binance USD-M public futures REST provider (no API key required)."""

    name = "binance"
    BASE_URL = "https://fapi.binance.com"

    def __init__(self, timeout: float = 8.0) -> None:
        self.timeout = timeout

    def fetch_candles(self, symbol: str, timeframe: str, limit: int) -> pd.DataFrame:
        interval = BINANCE_INTERVALS.get(timeframe)
        if interval is None:
            raise ProviderError(f"unsupported timeframe for binance: {timeframe}")
        url = f"{self.BASE_URL}/fapi/v1/klines"
        params = {
            "symbol": base_symbol(symbol),
            "interval": interval,
            "limit": int(min(max(limit, 10), 1500)),
        }
        try:
            with httpx.Client(timeout=self.timeout) as client:
                response = client.get(url, params=params)
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:  # network, HTTP or payload errors
            raise ProviderError(f"binance request failed: {exc}") from exc
        if not isinstance(payload, list) or not payload:
            raise ProviderError("binance returned an empty kline payload")
        frame = pd.DataFrame(
            payload,
            columns=[
                "ts",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "close_ts",
                "quote_volume",
                "trades",
                "taker_base",
                "taker_quote",
                "ignore",
            ],
        )
        frame["ts"] = pd.to_numeric(frame["ts"], errors="coerce").astype("int64")
        return drop_unclosed_bars(normalize_candles(frame), timeframe)

    def fetch_spec(self, symbol: str) -> InstrumentSpec:
        url = f"{self.BASE_URL}/fapi/v1/exchangeInfo"
        try:
            with httpx.Client(timeout=self.timeout) as client:
                response = client.get(url)
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:
            raise ProviderError(f"binance exchangeInfo failed: {exc}") from exc
        target = base_symbol(symbol)
        for entry in payload.get("symbols", []):
            if entry.get("symbol") != target:
                continue
            filters = {item["filterType"]: item for item in entry.get("filters", [])}
            price_filter = filters.get("PRICE_FILTER", {})
            lot_size = filters.get("LOT_SIZE", {})
            return InstrumentSpec(
                symbol=symbol,
                tick_size=float(price_filter.get("tickSize", 0.01)),
                step_size=float(lot_size.get("stepSize", 0.001)),
                min_qty=float(lot_size.get("minQty", 0.001)),
                min_notional=float(
                    filters.get("MIN_NOTIONAL", filters.get("NOTIONAL", {})).get("notional", 5.0)
                ),
                max_leverage=float(filters.get("MAX_LEVERAGE", {}).get("maxLeverage", 20)),
            )
        raise ProviderError(f"instrument not found on binance: {symbol}")


class BybitFuturesProvider:
    """Bybit linear perpetual public REST provider."""

    name = "bybit"
    BASE_URL = "https://api.bybit.com"
    INTERVALS = {
        "1m": "1",
        "3m": "3",
        "5m": "5",
        "15m": "15",
        "30m": "30",
        "1h": "60",
        "2h": "120",
        "4h": "240",
        "6h": "360",
        "12h": "720",
        "1d": "D",
    }

    def __init__(self, timeout: float = 8.0) -> None:
        self.timeout = timeout

    def fetch_candles(self, symbol: str, timeframe: str, limit: int) -> pd.DataFrame:
        interval = self.INTERVALS.get(timeframe)
        if interval is None:
            raise ProviderError(f"unsupported timeframe for bybit: {timeframe}")
        url = f"{self.BASE_URL}/v5/market/kline"
        params = {
            "category": "linear",
            "symbol": base_symbol(symbol),
            "interval": interval,
            "limit": int(min(max(limit, 10), 1000)),
        }
        try:
            with httpx.Client(timeout=self.timeout) as client:
                response = client.get(url, params=params)
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:
            raise ProviderError(f"bybit request failed: {exc}") from exc
        rows = (payload or {}).get("result", {}).get("list", [])
        if not rows:
            raise ProviderError("bybit returned an empty kline payload")
        frame = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume", "turnover"])
        frame["ts"] = pd.to_numeric(frame["ts"], errors="coerce").astype("int64")
        frame = frame.sort_values("ts")
        return drop_unclosed_bars(normalize_candles(frame), timeframe)

    def fetch_spec(self, symbol: str) -> InstrumentSpec:
        url = f"{self.BASE_URL}/v5/market/instruments-info"
        params = {"category": "linear", "symbol": base_symbol(symbol)}
        try:
            with httpx.Client(timeout=self.timeout) as client:
                response = client.get(url, params=params)
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:
            raise ProviderError(f"bybit instruments-info failed: {exc}") from exc
        result = (payload or {}).get("result", {}).get("list", [])
        if not result:
            raise ProviderError(f"instrument not found on bybit: {symbol}")
        entry = result[0]
        return InstrumentSpec(
            symbol=symbol,
            tick_size=float(entry.get("priceFilter", {}).get("tickSize", 0.01)),
            step_size=float(entry.get("lotSizeFilter", {}).get("qtyStep", 0.001)),
            min_qty=float(entry.get("lotSizeFilter", {}).get("minOrderQty", 0.001)),
            min_notional=float(entry.get("lotSizeFilter", {}).get("minOrderValue", 5.0)),
            max_leverage=float(entry.get("leverageFilter", {}).get("maxLeverage", 20)),
        )


class GateFuturesProvider:
    """Gate.io USDT perpetual futures public REST provider.

    Endpoints (public, no key required):
    - ``/api/v4/futures/usdt/candlesticks``  -> OHLCV, ``t`` in unix seconds
    - ``/api/v4/futures/usdt/contracts/{c}``  -> contract filters
    - ``/api/v4/futures/usdt/tickers?contract=`` -> mark/index price, funding
    - ``/api/v4/futures/usdt/funding_rate`` -> funding history
    """

    name = "gate"
    BASE_URL = "https://api.gateio.ws"
    INTERVALS = {
        "1m": "1m",
        "5m": "5m",
        "15m": "15m",
        "30m": "30m",
        "1h": "1h",
        "4h": "4h",
        "8h": "8h",
        "1d": "1d",
    }
    MAX_PAGE = 2000

    def __init__(self, timeout: float = 8.0) -> None:
        self.timeout = timeout
        self._contract_cache: dict[str, dict] = {}

    @staticmethod
    def contract_name(symbol: str) -> str:
        """``BTC/USDT:USDT`` -> ``BTC_USDT``."""
        base, quote = split_symbol(symbol)
        return f"{base}_{quote}"

    def _contract_info(self, symbol: str) -> dict:
        """Fetch and cache the public contract metadata (quanto multiplier, tick, sizes)."""
        import time

        contract = self.contract_name(symbol)
        cached = self._contract_cache.get(contract)
        now = time.monotonic()
        if cached is not None and now - cached.get("_fetched_at", 0.0) < 3600.0:
            return cached
        try:
            with httpx.Client(timeout=self.timeout) as client:
                response = client.get(f"{self.BASE_URL}/api/v4/futures/usdt/contracts/{contract}")
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:
            raise ProviderError(f"gate contract info failed: {exc}") from exc
        if not isinstance(payload, dict) or not payload:
            raise ProviderError(f"instrument not found on gate: {symbol}")
        payload["_fetched_at"] = now
        self._contract_cache[contract] = payload
        return payload

    def fetch_candles(self, symbol: str, timeframe: str, limit: int) -> pd.DataFrame:
        """Fetch candles, paginating backwards when more than one page is needed."""
        interval = self.INTERVALS.get(timeframe)
        if interval is None:
            raise ProviderError(f"unsupported timeframe for gate: {timeframe}")
        contract = self.contract_name(symbol)
        info = self._contract_info(symbol)
        multiplier = float(info.get("quanto_multiplier", 1.0)) or 1.0
        step = timeframe_to_ms(timeframe) // 1000
        wanted = max(1, int(limit))
        rows: list[dict] = []
        with httpx.Client(timeout=self.timeout) as client:
            to_ts = int(pd.Timestamp.utcnow().timestamp())
            while len(rows) < wanted:
                params: dict[str, object] = {
                    "contract": contract,
                    "interval": interval,
                    "limit": min(self.MAX_PAGE, wanted - len(rows) + 10),
                }
                if rows:
                    params["to"] = to_ts
                try:
                    response = client.get(
                        f"{self.BASE_URL}/api/v4/futures/usdt/candlesticks", params=params
                    )
                    response.raise_for_status()
                    payload = response.json()
                except Exception as exc:
                    raise ProviderError(f"gate request failed: {exc}") from exc
                if not isinstance(payload, list) or not payload:
                    break
                for item in payload:
                    rows.append(
                        {
                            "ts": int(item["t"]) * 1000,
                            "open": float(item["o"]),
                            "high": float(item["h"]),
                            "low": float(item["l"]),
                            "close": float(item["c"]),
                            "volume": float(item["v"]) * multiplier,
                        }
                    )
                oldest = min(int(item["t"]) for item in payload)
                if oldest - step <= 0 or len(payload) < min(self.MAX_PAGE, wanted):
                    break
                to_ts = oldest - step
        if not rows:
            raise ProviderError("gate returned an empty kline payload")
        frame = pd.DataFrame(rows)
        frame = frame.drop_duplicates(subset="ts", keep="last").sort_values("ts")
        return drop_unclosed_bars(
            normalize_candles(frame.tail(wanted).reset_index(drop=True)), timeframe
        )

    def fetch_spec(self, symbol: str) -> InstrumentSpec:
        contract = self.contract_name(symbol)
        try:
            with httpx.Client(timeout=self.timeout) as client:
                response = client.get(f"{self.BASE_URL}/api/v4/futures/usdt/contracts/{contract}")
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:
            raise ProviderError(f"gate contract info failed: {exc}") from exc
        if not isinstance(payload, dict) or not payload:
            raise ProviderError(f"instrument not found on gate: {symbol}")
        multiplier = float(payload.get("quanto_multiplier", 1.0)) or 1.0
        mark_price = float(payload.get("mark_price", 0.0) or payload.get("index_price", 0.0))
        raw_min_contracts = float(payload.get("order_size_min", 0) or 0)
        min_contracts = max(raw_min_contracts, 1.0)
        raw_step_contracts = float(payload.get("order_size_step", 0) or 0) or min_contracts
        min_qty = min_contracts * multiplier
        step_size = raw_step_contracts * multiplier
        min_notional = min_qty * mark_price if mark_price > 0 else 5.0
        return InstrumentSpec(
            symbol=symbol,
            tick_size=float(payload.get("order_price_round", 0.01)),
            step_size=step_size,
            min_qty=min_qty,
            min_notional=max(1.0, min_notional),
            max_leverage=float(payload.get("leverage_max", 20)),
            maker_fee_bps=1.0,
            taker_fee_bps=5.0,
            maintenance_margin_rate=float(payload.get("maintenance_rate", 0.005)),
            contract_type="linear",
            extra={
                "contract": contract,
                "quanto_multiplier": multiplier,
                "funding_rate_indicative": float(payload.get("funding_rate_indicative", 0.0)),
                "index_price": float(payload.get("index_price", 0.0)),
                "mark_price": float(payload.get("mark_price", 0.0)),
                "trade_size": float(payload.get("trade_size", 1.0)),
            },
        )

    def fetch_ticker(self, symbol: str) -> dict[str, float]:
        """Latest ticker fields including mark/index price and funding rate."""
        contract = self.contract_name(symbol)
        try:
            with httpx.Client(timeout=self.timeout) as client:
                response = client.get(
                    f"{self.BASE_URL}/api/v4/futures/usdt/tickers", params={"contract": contract}
                )
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:
            raise ProviderError(f"gate ticker failed: {exc}") from exc
        if not isinstance(payload, list) or not payload:
            raise ProviderError(f"ticker not found on gate: {symbol}")
        entry = payload[0]
        multiplier = float(entry.get("quanto_multiplier", 0.0) or 0.0)
        quote_vol = float(entry.get("volume_24h_quote", 0.0) or 0.0)
        contracts_24h = float(entry.get("volume_24h", 0.0) or 0.0)
        base_vol = float(entry.get("volume_24h_base", 0.0) or 0.0) or contracts_24h * multiplier
        if quote_vol <= 0 and base_vol > 0:
            quote_vol = base_vol * float(entry.get("last", 0.0) or 0.0)
        return {
            "last": float(entry.get("last", 0.0)),
            "mark_price": float(entry.get("mark_price", 0.0)),
            "index_price": float(entry.get("index_price", 0.0)),
            "funding_rate": float(entry.get("funding_rate", 0.0)),
            "change_percentage": float(entry.get("change_percentage", 0.0)),
            "volume_24h": quote_vol if quote_vol > 0 else contracts_24h * multiplier,
            "volume_24h_base": base_vol,
            "volume_24h_quote": quote_vol,
            "quanto_multiplier": multiplier,
            "high_24h": float(entry.get("high_24h", 0.0)),
            "low_24h": float(entry.get("low_24h", 0.0)),
        }

    def fetch_forming_bar(self, symbol: str, timeframe: str) -> list[float] | None:
        """Return the currently forming [ts, o, h, l, c, v_base] bar (never fed into signal logic)."""
        interval = self.INTERVALS.get(timeframe)
        if interval is None:
            return None
        multiplier = float(self._contract_info(symbol).get("quanto_multiplier", 1.0)) or 1.0
        try:
            with httpx.Client(timeout=min(self.timeout, 4.0)) as client:
                response = client.get(
                    f"{self.BASE_URL}/api/v4/futures/usdt/candlesticks",
                    params={"contract": self.contract_name(symbol), "interval": interval, "limit": 1},
                )
                response.raise_for_status()
                payload = response.json()
        except Exception:
            return None
        if not isinstance(payload, list) or not payload:
            return None
        item = payload[-1]
        return [
            int(item["t"]) * 1000,
            float(item["o"]),
            float(item["h"]),
            float(item["l"]),
            float(item["c"]),
            float(item["v"]) * multiplier,
        ]

    def fetch_funding_history(self, symbol: str, limit: int = 100) -> list[dict[str, float]]:
        """Funding rate history as ``[{"ts": ms, "rate": fraction}, ...]``."""
        contract = self.contract_name(symbol)
        try:
            with httpx.Client(timeout=self.timeout) as client:
                response = client.get(
                    f"{self.BASE_URL}/api/v4/futures/usdt/funding_rate",
                    params={"contract": contract, "limit": int(min(max(limit, 1), 1000))},
                )
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:
            raise ProviderError(f"gate funding history failed: {exc}") from exc
        if not isinstance(payload, list):
            return []
        return [
            {"ts": float(item.get("t", 0)) * 1000.0, "rate": float(item.get("r", 0.0))}
            for item in payload
        ]


class CcxtProvider:
    """Primary provider backed by the ccxt unified exchange adapter.

    ``ccxt`` (MIT, 45k+ GitHub stars) removes the need for one hand-written
    REST client per exchange.  Perpetual linear contracts use the unified
    symbol format ``BASE/QUOTE:QUOTE`` (``BTC/USDT:USDT``), which is exactly
    the format this project already uses.

    Note on causality: ccxt returns the *currently forming* candle as the last
    element of every kline payload.  That bar is dropped here (and in every
    other provider) so the analysis engine never sees an unfinished bar.
    """

    name = "ccxt"

    def __init__(
        self,
        exchange_id: str = "binanceusdm",
        exchange_ids: list[str] | None = None,
        timeout: float = 8.0,
        testnet: bool = False,
    ) -> None:
        try:
            import ccxt
        except ImportError as exc:  # pragma: no cover - ccxt is a hard dependency
            raise ProviderError(
                "未安装 ccxt，请执行 `uv pip install ccxt` 后重试。"
            ) from exc
        exchanges = list(getattr(ccxt, "exchanges", []))
        candidates = list(exchange_ids) if exchange_ids else [exchange_id]
        self.exchange_ids = [item for item in candidates if item in exchanges]
        if not self.exchange_ids:
            raise ProviderError(
                f"ccxt 不支持交易所 {candidates}，可用示例：{exchanges[:8]}"
            )
        self.exchange_id = self.exchange_ids[0]
        self.active_exchange_id = ""
        self.timeout = float(timeout)
        self.testnet = bool(testnet)
        self._ccxt = ccxt
        self._exchange = None
        self._markets: dict | None = None

    # ------------------------------------------------------------- internals
    def _probe(self, exchange_id: str):
        """Create a client for ``exchange_id`` and load its market catalogue."""
        factory = getattr(self._ccxt, exchange_id)
        client = factory(
            {
                "enableRateLimit": True,
                "timeout": int(self.timeout * 1000),
            }
        )
        markets = client.load_markets()
        return client, markets

    def _get_exchange(self):
        """Instantiate (and cache) the first ccxt exchange that answers.

        Candidates are probed in parallel: an unreachable exchange would
        otherwise burn its whole timeout before the next one is tried, which
        turns the first request of a fresh process into a minute-long stall.
        """
        if self._exchange is None:
            errors: list[str] = []
            executor = ThreadPoolExecutor(max_workers=len(self.exchange_ids))
            try:
                futures = {
                    executor.submit(self._probe, exchange_id): exchange_id
                    for exchange_id in self.exchange_ids
                }
                for future in as_completed(futures, timeout=self.timeout * 3):
                    exchange_id = futures[future]
                    try:
                        client, markets = future.result()
                    except Exception as exc:
                        errors.append(f"{exchange_id}: {exc}")
                        continue
                    self._exchange = client
                    self._markets = markets
                    self.active_exchange_id = exchange_id
                    break
            except FuturesTimeout:
                errors.append("ccxt 交易所探测超时")
            finally:
                executor.shutdown(wait=False, cancel_futures=True)
            if self._exchange is None:
                raise ProviderError("ccxt 交易所初始化失败：" + "; ".join(errors))
        return self._exchange

    def _load_markets(self) -> dict:
        """Load and cache the market catalogue (slow - call once)."""
        if self._markets is None:
            exchange = self._get_exchange()
            try:
                self._markets = exchange.load_markets()
            except Exception as exc:
                raise ProviderError(f"ccxt load_markets 失败：{exc}") from exc
        return self._markets

    def _resolve_symbol(self, symbol: str) -> str:
        """Map the project symbol onto a ccxt unified market id."""
        markets = self._load_markets()
        if symbol in markets:
            return symbol
        base, quote = split_symbol(symbol)
        for market_id, market in markets.items():
            if not market.get("swap") or not market.get("linear"):
                continue
            if str(market.get("base", "")).upper() != base:
                continue
            if str(market.get("quote", "")).upper() != quote:
                continue
            return market_id
        raise ProviderError(
            f"ccxt {self.active_exchange_id or self.exchange_id} 上找不到永续合约：{symbol}"
        )

    @staticmethod
    def _to_tick(value, default: float) -> float:
        """ccxt reports precision either as a tick size or as decimal places."""
        if value is None:
            return default
        try:
            number = float(value)
        except (TypeError, ValueError):
            return default
        if number <= 0:
            return default
        if number >= 1 and float(number).is_integer():
            return 10.0 ** (-int(number))
        return number

    # -------------------------------------------------------------- protocol
    def fetch_candles(self, symbol: str, timeframe: str, limit: int) -> pd.DataFrame:
        """Fetch closed candles through ccxt."""
        exchange = self._get_exchange()
        resolved = self._resolve_symbol(symbol)
        wanted = int(min(max(limit, 10), 1500))
        try:
            rows = exchange.fetch_ohlcv(
                resolved, timeframe=timeframe, limit=wanted + 1
            )
        except Exception as exc:
            raise ProviderError(f"ccxt fetch_ohlcv 失败：{exc}") from exc
        if not rows:
            raise ProviderError(f"ccxt {self.exchange_id} 返回空 K 线：{symbol}")
        frame = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
        frame["ts"] = pd.to_numeric(frame["ts"], errors="coerce").astype("int64")
        frame = normalize_candles(frame)
        frame = drop_unclosed_bars(frame, timeframe)
        return frame.tail(wanted).reset_index(drop=True)

    def fetch_spec(self, symbol: str) -> InstrumentSpec:
        """Exchange filters for ``symbol`` (falls back to sane defaults)."""
        market = None
        try:
            market = self._load_markets().get(self._resolve_symbol(symbol))
        except ProviderError:
            market = None
        except Exception:  # pragma: no cover - defensive
            market = None
        if not market:
            return SyntheticProvider().fetch_spec(symbol)

        precision = market.get("precision") or {}
        limits = market.get("limits") or {}
        amount_limits = limits.get("amount") or {}
        cost_limits = limits.get("cost") or {}
        leverage_limits = limits.get("leverage") or {}
        return InstrumentSpec(
            symbol=symbol,
            tick_size=self._to_tick(precision.get("price"), 0.01),
            step_size=self._to_tick(precision.get("amount"), 0.001),
            min_qty=float(amount_limits.get("min") or 0.001),
            min_notional=float(cost_limits.get("min") or 5.0),
            max_leverage=float(leverage_limits.get("max") or 20.0),
            maker_fee_bps=float(market.get("maker") or 2.0) * 10_000.0,
            taker_fee_bps=float(market.get("taker") or 5.0) * 10_000.0,
            contract_type="linear" if market.get("linear") else "inverse",
            extra={
                "exchange": self.active_exchange_id or self.exchange_id,
                "market_id": market.get("id", symbol),
                "swap": bool(market.get("swap")),
            },
        )


class SyntheticProvider:
    """Offline provider used when exchanges cannot be reached."""

    name = "synthetic"

    def fetch_candles(self, symbol: str, timeframe: str, limit: int) -> pd.DataFrame:
        return generate_synthetic_candles(symbol=symbol, timeframe=timeframe, limit=limit)

    def fetch_spec(self, symbol: str) -> InstrumentSpec:
        base, _quote = split_symbol(symbol)
        tick = 0.01 if base in {"BTC", "ETH"} else 0.001
        return InstrumentSpec(symbol=symbol, tick_size=tick, step_size=0.001, min_qty=0.001)


class ResilientProvider:
    """Tries live providers in order and degrades to synthetic data."""

    def __init__(
        self,
        provider: str = "auto",
        timeout: float = 8.0,
        fallback_synthetic: bool = True,
        exchange_id: str = "binanceusdm",
    ) -> None:
        self.requested = provider
        self.timeout = timeout
        self.fallback_synthetic = fallback_synthetic
        self.exchange_id = exchange_id
        self._live = {
            "gate": GateFuturesProvider(timeout=timeout),
            "binance": BinanceFuturesProvider(timeout=timeout),
            "bybit": BybitFuturesProvider(timeout=timeout),
        }
        # OKX (欧易) public REST provider.  Imported lazily: ``okx.py`` imports
        # ``split_symbol`` from this module, so a top-level import would be a
        # circular import.
        try:
            from .okx_provider import OkxFuturesProvider

            self._live["okx"] = OkxFuturesProvider(timeout=timeout)
        except Exception as exc:  # pragma: no cover - defensive
            LOGGER.warning("okx provider unavailable: %s", exc)
        self._ccxt_provider: CcxtProvider | None = None
        self._ccxt_failed = False
        self._preferred: DataProvider | None = None
        self._synthetic = SyntheticProvider()
        self.last_source = "synthetic"
        self.last_error: str | None = None

    @property
    def name(self) -> str:
        return self.last_source

    def _ordered(self) -> list[DataProvider]:
        fallback: list[DataProvider] = [self._synthetic] if self.fallback_synthetic else []
        if self.requested.startswith("ccxt"):
            if ":" in self.requested:
                self.exchange_id = self.requested.split(":", 1)[1]
                self._ccxt_provider = None
                self._ccxt_failed = False
            provider = self._ccxt()
            if provider is not None:
                return [provider, *fallback]
            return fallback
        if self.requested in self._live:
            return [self._live[self.requested], *fallback]
        if self.requested == "synthetic":
            return [self._synthetic]
        chain: list[DataProvider] = []
        if self._preferred is not None:
            chain.append(self._preferred)
        # When the configured venue is OKX (execution.exchange = "okx"), OKX
        # public candles lead the chain so the strategies / backtests / paper
        # desk are fed by OKX itself, not only the read-only /api/okx/* layer.
        okx_provider = self._live.get("okx")
        if okx_provider is not None and self._okx_venue() and okx_provider not in chain:
            chain.append(okx_provider)
        if self._live["gate"] not in chain:
            chain.append(self._live["gate"])
        ccxt_provider = self._ccxt()
        if ccxt_provider is not None and ccxt_provider not in chain:
            chain.append(ccxt_provider)
        chain.append(self._live["binance"])
        chain.append(self._live["bybit"])
        chain.extend(fallback)
        return chain

    def _okx_venue(self) -> bool:
        """True when the configured exchange is OKX / 欧易 (``okx`` / ``okex``)."""
        return str(self.exchange_id or "").strip().lower() in {"okx", "okex"}

    def _ccxt(self) -> CcxtProvider | None:
        """Build (and cache) the ccxt provider; ``None`` when ccxt is unusable."""
        if self._ccxt_provider is None and not self._ccxt_failed:
            try:
                self._ccxt_provider = CcxtProvider(
                    exchange_id=self.exchange_id,
                    exchange_ids=[self.exchange_id, "bybit", "gate"],
                    timeout=self.timeout,
                )
            except ProviderError as exc:
                self._ccxt_failed = True
                LOGGER.warning("ccxt provider unavailable: %s", exc)
        return self._ccxt_provider

    def fetch_candles(self, symbol: str, timeframe: str, limit: int) -> pd.DataFrame:
        errors: list[str] = []
        for provider in self._ordered():
            try:
                frame = provider.fetch_candles(symbol, timeframe, limit)
                if frame is None or frame.empty:
                    raise ProviderError("empty frame")
                self.last_source = provider.name
                # Keep the failure trail when we degraded to synthetic data -
                # the UI must be able to explain *why* live data was skipped.
                self.last_error = "; ".join(errors) if provider is self._synthetic else None
                if provider is not self._synthetic:
                    # Remember the provider that answered so the next request
                    # does not pay the timeout of the unreachable ones.
                    self._preferred = provider
                return frame
            except ProviderError as exc:
                errors.append(f"{provider.name}: {exc}")
            except Exception as exc:  # pragma: no cover - defensive
                errors.append(f"{provider.name}: {exc}")
        if not self.fallback_synthetic:
            raise ProviderError("; ".join(errors) or "没有可用的行情数据提供者。")
        LOGGER.warning("all live providers failed, using synthetic data: %s", errors)
        self.last_source = "synthetic"
        self.last_error = "; ".join(errors)
        return self._synthetic.fetch_candles(symbol, timeframe, limit)

    def fetch_ticker(self, symbol: str) -> dict | None:
        """Best-effort live ticker from a real venue (``None`` when only synthetic is available)."""
        for provider in self._ordered():
            method = getattr(provider, "fetch_ticker", None)
            if method is None:
                continue
            try:
                value = method(symbol)
            except Exception:
                continue
            if value is not None:
                return value
        return None

    def fetch_forming_bar(self, symbol: str, timeframe: str) -> list[float] | None:
        """Best-effort currently forming bar from the live REST provider."""
        for provider in self._ordered():
            method = getattr(provider, "fetch_forming_bar", None)
            if method is None:
                continue
            try:
                value = method(symbol, timeframe)
            except Exception:
                continue
            if value is not None:
                return value
        return None

    def fetch_spec(self, symbol: str) -> InstrumentSpec:
        providers = self._ordered()
        if self._preferred is not None and self._preferred in providers:
            providers.remove(self._preferred)
            providers.insert(0, self._preferred)
        for provider in providers:
            try:
                spec = provider.fetch_spec(symbol)
                if provider is not self._synthetic:
                    self._preferred = provider
                return spec
            except ProviderError:
                continue
            except Exception:  # pragma: no cover - defensive
                continue
        return self._synthetic.fetch_spec(symbol)


__all__ = [
    "BinanceFuturesProvider",
    "BybitFuturesProvider",
    "CcxtProvider",
    "DataProvider",
    "GateFuturesProvider",
    "ProviderError",
    "ResilientProvider",
    "SyntheticProvider",
    "base_symbol",
    "split_symbol",
    "timeframe_to_ms",
]

