"""Gate.io public microstructure data: order book, trades and options.

Every endpoint below is public (no API key) and was verified live against
``https://api.gateio.ws`` on 2026-12-31.  When the exchange is unreachable the
client raises :class:`GateMicroError`; the API layer turns that into an
``available = False`` card with a Chinese reason so the dashboard never breaks.

Endpoints and verified semantics
--------------------------------
- ``GET /api/v4/futures/usdt/order_book?contract=BTC_USDT&limit=300&with_id=true``
  returns ``{"id", "current", "asks": [{"p": "price", "s": contracts}], "bids": [...]}``
  with bids descending, asks ascending and 1..300 levels per side.
- ``GET /api/v4/futures/usdt/trades?contract=BTC_USDT&limit=1000&from=..&to=..``
  returns trades newest first.  ``from``/``to`` are integer unix seconds, the
  window may span at most 180 days and one call returns at most 1000 trades.
  ``size`` is a signed number of contracts (positive = taker buy, negative =
  taker sell) and there is **no** ``role`` field.  Passing ``to`` alone is
  unreliable, so both bounds are always sent; a page boundary at second
  granularity may repeat a few rows, which the client de-duplicates by id.
- ``GET /api/v4/futures/usdt/contracts/{contract}`` provides
  ``quanto_multiplier`` (base coin per contract) and ``order_price_round``.
- ``GET /api/v4/options/tickers?underlying=BTC_USDT`` and
  ``GET /api/v4/options/contracts?underlying=BTC_USDT`` return one row per
  option contract.  ``position_size`` is the market-wide one-sided open
  interest in contracts, and ``gamma`` is the raw Black-Scholes gamma per
  1 unit of underlying (checked numerically against BS with r = 0: the ratio
  of reported to computed gamma has a median of 0.97).  It is **not**
  ``S * d2V/dS2`` - callers must not divide by spot.

Set ``AXIOM_MICROSTRUCTURE=off`` (or ``0``/``false``/``no``) to disable every
microstructure request; the cards then report ``available = False``.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable

import httpx

from .provider import split_symbol

GATE_BASE = "https://api.gateio.ws"
ORDER_BOOK_PATH = "/api/v4/futures/usdt/order_book"
TRADES_PATH = "/api/v4/futures/usdt/trades"
CONTRACT_PATH = "/api/v4/futures/usdt/contracts/{contract}"
OPTIONS_TICKERS_PATH = "/api/v4/options/tickers"
OPTIONS_CONTRACTS_PATH = "/api/v4/options/contracts"
OPTIONS_UNDERLYINGS_PATH = "/api/v4/options/underlyings"

MAX_ORDER_BOOK_LIMIT = 300
MAX_TRADES_LIMIT = 1000
TRADES_LOOKBACK_LIMIT_S = 180 * 86_400

_DISABLED_VALUES = {"0", "off", "false", "no", "disable", "disabled"}


class GateMicroError(RuntimeError):
    """Raised when Gate microstructure data cannot be served."""


def gate_contract(symbol: str) -> str:
    """``BTC/USDT:USDT`` -> ``BTC_USDT`` (Gate's contract identifier)."""
    base, quote = split_symbol(symbol)
    return f"{base}_{quote}"


def option_underlying(symbol: str) -> str:
    """``BTC/USDT:USDT`` -> ``BTC_USDT`` (Gate's options underlying name)."""
    return gate_contract(symbol)


def _as_float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def microstructure_enabled() -> bool:
    """Global switch (``AXIOM_MICROSTRUCTURE``), enabled by default."""
    raw = os.getenv("AXIOM_MICROSTRUCTURE", "").strip().lower()
    return raw not in _DISABLED_VALUES


class GateMicrostructureClient:
    """Cached, thread-safe client for Gate's public order book / trades / options."""

    BASE_URL = GATE_BASE

    def __init__(
        self,
        *,
        enabled: bool | None = None,
        timeout: float = 8.0,
        order_book_ttl_seconds: float = 1.0,
        trades_ttl_seconds: float = 30.0,
        options_ttl_seconds: float = 60.0,
        contract_ttl_seconds: float = 3600.0,
        failure_cooldown_seconds: float = 30.0,
        max_trade_pages: int = 4,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.enabled = microstructure_enabled() if enabled is None else bool(enabled)
        self.timeout = float(timeout)
        self.order_book_ttl_seconds = float(order_book_ttl_seconds)
        self.trades_ttl_seconds = float(trades_ttl_seconds)
        self.options_ttl_seconds = float(options_ttl_seconds)
        self.contract_ttl_seconds = float(contract_ttl_seconds)
        self.failure_cooldown_seconds = float(failure_cooldown_seconds)
        self.max_trade_pages = max(1, int(max_trade_pages))
        self._transport = transport
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, Any]] = {}
        self._cooldown: dict[str, float] = {}
        self._http: httpx.Client | None = None
        self.last_error: str | None = None

    # ------------------------------------------------------------------ state
    @property
    def available(self) -> bool:
        return self.enabled

    def reason(self) -> str | None:
        if not self.enabled:
            return "微观结构数据已通过 AXIOM_MICROSTRUCTURE 关闭。"
        return None

    def is_ready(self, family: str) -> bool:
        """True when ``family`` is neither disabled nor inside a failure cooldown."""
        if not self.enabled:
            return False
        with self._lock:
            return self._clock() >= self._cooldown.get(family, 0.0)

    def close(self) -> None:
        """Release the pooled HTTP connection (best effort)."""
        with self._lock:
            client = self._http
            self._http = None
        if client is not None:
            try:
                client.close()
            except Exception:  # pragma: no cover - close must never raise
                pass

    # ------------------------------------------------------------------ fetch
    def _http_client(self) -> httpx.Client:
        with self._lock:
            if self._http is None:
                kwargs: dict[str, Any] = {"timeout": self.timeout}
                if self._transport is not None:
                    kwargs["transport"] = self._transport
                self._http = httpx.Client(**kwargs)
            return self._http

    def _request(self, path: str, params: dict[str, Any], family: str) -> Any:
        if not self.enabled:
            raise GateMicroError(self.reason() or "微观结构数据不可用")
        now = self._clock()
        with self._lock:
            until = self._cooldown.get(family, 0.0)
            last_error = self.last_error
        if now < until:
            raise GateMicroError(
                f"Gate {family} 接口冷却中，稍后自动重试（{last_error or '最近一次请求失败'}）"
            )
        try:
            response = self._http_client().get(f"{self.BASE_URL}{path}", params=params)
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:  # noqa: BLE001 - degrade gracefully
            with self._lock:
                self.last_error = f"Gate {path} 请求失败: {exc}"
                self._cooldown[family] = self._clock() + self.failure_cooldown_seconds
            raise GateMicroError(self.last_error) from exc
        if isinstance(payload, dict) and str(payload.get("label", "")).upper() in {
            "INVALID_PARAM_VALUE",
            "CONTRACT_NOT_FOUND",
            "UNDERLYING_NOT_FOUND",
            "OPTION_NOT_FOUND",
        }:
            with self._lock:
                self.last_error = f"Gate {path} 返回错误: {payload.get('message') or payload.get('label')}"
            raise GateMicroError(self.last_error)
        return payload

    def _cached(self, key: str, ttl_seconds: float, loader: Callable[[], Any]) -> Any:
        now = self._clock()
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and now - hit[0] < ttl_seconds:
                return hit[1]
        value = loader()
        with self._lock:
            self._cache[key] = (self._clock(), value)
        return value

    # -------------------------------------------------------------- order book
    def order_book(self, symbol: str, limit: int = MAX_ORDER_BOOK_LIMIT) -> dict[str, Any]:
        """Normalised order book snapshot: ``bids``/``asks`` as ``(price, contracts)`` lists."""
        contract = gate_contract(symbol)
        capped = max(1, min(int(limit), MAX_ORDER_BOOK_LIMIT))

        def _load() -> dict[str, Any]:
            payload = self._request(
                ORDER_BOOK_PATH,
                {"contract": contract, "limit": capped, "with_id": "true"},
                "order_book",
            )
            if not isinstance(payload, dict):
                raise GateMicroError("Gate 订单簿返回格式异常")
            bids = [
                (_as_float(level.get("p")), _as_int(level.get("s")))
                for level in payload.get("bids", [])
                if isinstance(level, dict)
            ]
            asks = [
                (_as_float(level.get("p")), _as_int(level.get("s")))
                for level in payload.get("asks", [])
                if isinstance(level, dict)
            ]
            bids = [(price, size) for price, size in bids if price is not None and size > 0]
            asks = [(price, size) for price, size in asks if price is not None and size > 0]
            if not bids and not asks:
                raise GateMicroError("Gate 订单簿为空")
            bids.sort(key=lambda item: item[0], reverse=True)
            asks.sort(key=lambda item: item[0])
            current = _as_float(payload.get("current"))
            return {
                "contract": contract,
                "book_id": _as_int(payload.get("id")),
                "updated_at": int(round(current * 1000)) if current is not None else None,
                "bids": bids,
                "asks": asks,
            }

        return self._cached(f"book:{contract}:{capped}", self.order_book_ttl_seconds, _load)

    # ---------------------------------------------------------------- contract
    def contract_info(self, symbol: str) -> dict[str, Any]:
        """Public contract metadata (``quanto_multiplier``, ``order_price_round`` ...)."""
        contract = gate_contract(symbol)

        def _load() -> dict[str, Any]:
            payload = self._request(
                CONTRACT_PATH.format(contract=contract), {}, "contract"
            )
            if not isinstance(payload, dict) or not payload:
                raise GateMicroError(f"Gate 合约元数据不存在: {contract}")
            multiplier = _as_float(payload.get("quanto_multiplier"))
            return {
                "contract": contract,
                "quanto_multiplier": multiplier if multiplier and multiplier > 0 else 1.0,
                "order_price_round": _as_float(payload.get("order_price_round")),
                "order_size_min": _as_float(payload.get("order_size_min")),
                "mark_price": _as_float(payload.get("mark_price")),
                "index_price": _as_float(payload.get("index_price")),
                "funding_rate": _as_float(payload.get("funding_rate")),
                "funding_interval": _as_int(payload.get("funding_interval")),
            }

        return self._cached(
            f"contract:{contract}", self.contract_ttl_seconds, _load
        )

    # ------------------------------------------------------------------ trades
    def trades(
        self,
        symbol: str,
        *,
        minutes: int = 5,
        max_pages: int | None = None,
    ) -> dict[str, Any]:
        """Recent trades in ``[now - minutes, now]``, newest window paged backwards.

        Returns ``{"contract", "trades", "pages", "partial", "requested_start",
        "requested_end", "first_ts", "last_ts"}`` where every trade is
        ``{"id", "ts_ms", "price", "size"}`` with a signed contract ``size``.
        ``partial`` is True when ``max_pages`` cut the window short.
        """
        contract = gate_contract(symbol)
        window_minutes = max(1, min(int(minutes), 60))
        pages_cap = self.max_trade_pages if max_pages is None else max(1, int(max_pages))

        def _load() -> dict[str, Any]:
            end_s = int(self._clock())
            start_s = max(end_s - window_minutes * 60, end_s - TRADES_LOOKBACK_LIMIT_S)
            rows: dict[int, dict[str, Any]] = {}
            pages = 0
            partial = False
            to_s = end_s
            while True:
                if pages >= pages_cap:
                    partial = True
                    break
                payload = self._request(
                    TRADES_PATH,
                    {
                        "contract": contract,
                        "limit": MAX_TRADES_LIMIT,
                        "from": start_s,
                        "to": to_s,
                    },
                    "trades",
                )
                pages += 1
                if not isinstance(payload, list) or not payload:
                    break
                batch = [row for row in payload if isinstance(row, dict) and row.get("id") is not None]
                if not batch:
                    break
                new_ids = 0
                oldest_s: float | None = None
                for row in batch:
                    trade_id = _as_int(row.get("id"), -1)
                    created = _as_float(row.get("create_time"))
                    price = _as_float(row.get("price"))
                    size = _as_float(row.get("size"))
                    if trade_id < 0 or created is None or price is None or size is None:
                        continue
                    if oldest_s is None or created < oldest_s:
                        oldest_s = created
                    if trade_id not in rows:
                        rows[trade_id] = {
                            "id": trade_id,
                            "ts_ms": int(round(created * 1000)),
                            "price": price,
                            "size": size,
                        }
                        new_ids += 1
                if len(batch) < MAX_TRADES_LIMIT or oldest_s is None:
                    break
                if oldest_s < start_s:
                    # The page already reaches before the window start.  A page
                    # whose oldest row is exactly at ``start_s`` may have been
                    # truncated inside that second, so only a strictly older
                    # timestamp ends the walk.
                    break
                next_to = int(oldest_s)
                if next_to >= to_s or new_ids == 0:
                    # The boundary second was fully consumed: step back one second.
                    next_to = to_s - 1
                if next_to <= start_s:
                    break
                to_s = next_to
            trades = sorted(rows.values(), key=lambda item: (item["ts_ms"], item["id"]))
            return {
                "contract": contract,
                "trades": trades,
                "pages": pages,
                "partial": partial,
                "requested_start": start_s * 1000,
                "requested_end": end_s * 1000,
                "first_ts": trades[0]["ts_ms"] if trades else None,
                "last_ts": trades[-1]["ts_ms"] if trades else None,
            }

        return self._cached(
            f"trades:{contract}:{window_minutes}:{pages_cap}",
            self.trades_ttl_seconds,
            _load,
        )

    # ----------------------------------------------------------------- options
    def option_underlyings(self) -> list[dict[str, Any]]:
        """Optionable underlyings (``BTC_USDT``, ``ETH_USDT`` ...) with index price."""

        def _load() -> list[dict[str, Any]]:
            payload = self._request(OPTIONS_UNDERLYINGS_PATH, {}, "options")
            if not isinstance(payload, list):
                raise GateMicroError("Gate 期权标的列表格式异常")
            return [
                {
                    "name": str(row.get("name", "")),
                    "index_price": _as_float(row.get("index_price")),
                }
                for row in payload
                if isinstance(row, dict) and row.get("name")
            ]

        return self._cached("options:underlyings", self.options_ttl_seconds, _load)

    def option_chain(self, underlying: str) -> dict[str, Any]:
        """Merged option chain: tickers (IV, gamma, OI) joined with contract metadata.

        Returns ``{"underlying", "index_price", "rows", "fetched_at"}`` where a
        row is ``{"name", "strike", "is_call", "expiration_time", "gamma",
        "delta", "mark_iv", "position_size", "multiplier", "mark_price",
        "underlying_price"}``.
        """
        name = underlying.upper()
        if "_" not in name and "/" not in name:
            name = option_underlying(underlying)

        def _load() -> dict[str, Any]:
            tickers = self._request(OPTIONS_TICKERS_PATH, {"underlying": name}, "options")
            contracts = self._request(OPTIONS_CONTRACTS_PATH, {"underlying": name}, "options")
            if not isinstance(tickers, list):
                raise GateMicroError("Gate 期权行情返回格式异常")
            contract_by_name = {
                str(row.get("name")): row
                for row in (contracts if isinstance(contracts, list) else [])
                if isinstance(row, dict) and row.get("name")
            }
            rows: list[dict[str, Any]] = []
            index_price: float | None = None
            for ticker in tickers:
                if not isinstance(ticker, dict):
                    continue
                row_name = str(ticker.get("name", ""))
                parsed = parse_option_name(row_name)
                meta = contract_by_name.get(row_name, {})
                if parsed is None and not meta:
                    continue
                strike = _as_float(meta.get("strike_price"))
                if strike is None and parsed is not None:
                    strike = parsed["strike"]
                is_call = meta.get("is_call") if isinstance(meta.get("is_call"), bool) else (
                    parsed["is_call"] if parsed is not None else None
                )
                if strike is None or is_call is None:
                    continue
                underlying_price = _as_float(ticker.get("underlying_price"))
                if index_price is None and underlying_price:
                    index_price = underlying_price
                rows.append(
                    {
                        "name": row_name,
                        "strike": strike,
                        "is_call": bool(is_call),
                        "expiration_time": _as_int(ticker.get("expiration_time"), 0),
                        "gamma": _as_float(ticker.get("gamma")),
                        "delta": _as_float(ticker.get("delta")),
                        "mark_iv": _as_float(ticker.get("mark_iv")),
                        "position_size": _as_int(ticker.get("position_size"), 0),
                        "multiplier": _as_float(meta.get("multiplier")) or 0.0,
                        "mark_price": _as_float(ticker.get("mark_price")),
                        "underlying_price": underlying_price,
                    }
                )
            if not rows:
                raise GateMicroError(f"Gate 期权链为空: {name}")
            return {
                "underlying": name,
                "index_price": index_price,
                "rows": rows,
                "fetched_at": int(round(self._clock() * 1000)),
            }

        return self._cached(f"options:chain:{name}", self.options_ttl_seconds, _load)


def parse_option_name(name: str) -> dict[str, Any] | None:
    """``BTC_USDT-20270103-55000-P`` -> ``{"strike": 55000.0, "is_call": False}``."""
    parts = (name or "").split("-")
    if len(parts) < 4:
        return None
    strike = _as_float(parts[-2])
    flag = parts[-1].strip().upper()
    if strike is None or strike <= 0 or flag not in {"C", "P"}:
        return None
    return {"strike": strike, "is_call": flag == "C"}
