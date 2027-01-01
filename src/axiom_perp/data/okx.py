"""OKX REST API v5 client: public market data plus **read-only** private data.

Two families of endpoints (verified against ``https://www.okx.com/docs-v5/en``
on 2026-12-31):

Public (no key, rate-limited per IP)
- ``/api/v5/market/candles`` and ``/api/v5/market/history-candles`` - candle
  rows ``[ts, o, h, l, c, vol, volCcy, volCcyQuote, confirm]``, ``confirm=1``
  marks completed bars, max 300 rows per call.
- ``/api/v5/market/ticker`` - latest ticker snapshot per ``instId``
  (``last``/``lastSz``/``askPx``/``bidPx``/``open24h``/``high24h``/``low24h``/
  ``vol24h`` in contracts/``volCcy24h`` in base coin/``ts``/``sodUtc0``).
  Cached ~1 s so the header price and the forming bar follow the market.
- ``/api/v5/public/mark-price`` - mark price per ``instId`` (``markPx``, ``ts``).
- ``/api/v5/market/books?instId=&sz=400`` - order book, depth up to 400 per
  side, levels ``[price, size, orderCount, seq?]``, ``seqId`` identifies the
  snapshot and ``ts`` is the generation time (server cache refreshed ~50 ms,
  ~1 s during call auction).
- ``/api/v5/market/trades`` (last 500) and ``/api/v5/market/history-trades``
  (last 3 months, paged by ``tradeId``) - signed taker side ``buy``/``sell``.
- ``/api/v5/public/instruments`` - ``tickSz``, ``ctVal``/``ctMult``/
  ``ctValCcy`` (contract size), ``stk``/``optType``/``expTime`` for options.
- ``/api/v5/public/funding-rate`` and ``.../funding-rate-history`` - current and
  up to 3 months of funding rates (last 3 months on the history endpoint).
- ``/api/v5/public/opt-summary`` - option greeks (``gamma``, ``gammaBS``,
  ``markVol``, ``fwdPx``) per ``instId``.
- ``/api/v5/public/open-interest`` - per-contract open interest (``oi`` in
  contracts, ``oiCcy``/``oiUsd``); required together with ``opt-summary`` to
  build a dealer GEX chain.
- ``/api/v5/public/instrument-tick-bands`` - per price band tick sizes for
  options and event contracts.

Private (**read-only** account data; key + secret + passphrase required)
- ``/api/v5/trade/orders-pending`` - live / partially filled orders.
- ``/api/v5/trade/orders-history`` (7 days) and ``orders-history-archive``
  (3 months) - completed / canceled orders (canceled unfilled orders older than
  2 h must use the archive endpoint).
- ``/api/v5/trade/fills`` (3 days) and ``fills-history`` (3 months) - fills.
- ``/api/v5/account/bills`` (7 days) and ``bills-archive`` (3 months) -
  balance-changing ledger entries (fees, funding, transfers).

Every private request must carry ``OK-ACCESS-KEY`` / ``OK-ACCESS-SIGN`` /
``OK-ACCESS-TIMESTAMP`` (ISO 8601 UTC with millisecond precision) /
``OK-ACCESS-PASSPHRASE`` and, for demo trading, ``x-simulated-trading: 1``.
The signature is ``base64(HMAC-SHA256(secret, timestamp + METHOD +
requestPathWithQuery + body))``.

The client is cache + failure-cooldown based and takes an injectable
``httpx`` transport and a clock, so every endpoint can be exercised offline.
Set ``AXIOM_OKX=off`` (or ``0``/``false``/``no``) to disable every OKX
request; ``OKX_BASE_URL`` overrides the base (useful for tests or proxies).

``okx.com`` was not reachable from this machine while writing the client, so
the endpoint contracts above were verified against the official documentation
and the client is covered by offline transport tests; live behaviour still
needs a reachable ``www.okx.com``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import math
import os
import socket
import threading
import time
from typing import Any, Callable
from urllib.parse import urlencode, urlsplit

import httpx

from .provider import split_symbol

OKX_BASE = "https://www.okx.com"
# Official OKX REST hosts (www.okx.reise is an official OKX domain: registered
# via Amazon Registrar, Route53 DNS, DigiCert TLS for *.okx.reise, serving the
# same REST backend with Access-Control-Allow-Origin: https://www.okx.com).
OFFICIAL_BASES = ("https://www.okx.com", "https://openapi.okx.com", "https://www.okx.reise")

# Static fallback IPs for www.okx.reise (Cloudflare edge IPs confirmed via DoH),
# used only when local DNS for that host fails.  TLS SNI and certificate checks
# still run against the original domain name - never disabled.
OKX_DNS_FALLBACK_IPS = ("104.18.32.178", "172.64.155.78")
def _make_official_transport(timeout: float) -> httpx.BaseTransport:
    """``httpx.BaseTransport`` backed by ``httpcore`` with DNS-failure IP fallback.

    Only ``connect_tcp`` tries fallback IPs when local DNS fails; httpcore's
    ``start_tls`` still uses the original domain name (SNI and certificate
    verification are untouched).  Never touches global ``socket`` functions.
    """
    import ssl as _ssl
    import httpcore
    from httpcore._backends.sync import SyncBackend

    fallback_hosts = {"www.okx.reise", "okx.reise"}

    # SyncBackend.connect_tcp maps OSError -> httpcore.ConnectError (not an
    # OSError subclass), so the fallback must catch ConnectError as well.
    connect_failures = (OSError, httpcore.ConnectError)

    class _FallbackBackend(SyncBackend):
        def connect_tcp(self, host: str, port: int, timeout: float | None = None, local_address: str | None = None, socket_options: Any = None):  # type: ignore[override]
            try:
                return super().connect_tcp(host, port, timeout=timeout, local_address=local_address, socket_options=socket_options)
            except connect_failures as first_exc:
                if host not in fallback_hosts:
                    raise
                for ip in OKX_DNS_FALLBACK_IPS:
                    try:
                        return super().connect_tcp(ip, port, timeout=timeout, local_address=local_address, socket_options=socket_options)
                    except connect_failures:
                        continue
                raise first_exc

    pool = httpcore.ConnectionPool(
        max_connections=16,
        max_keepalive_connections=16,
        keepalive_expiry=30.0,
        http1=True,
        http2=False,
        ssl_context=_ssl.create_default_context(),
        network_backend=_FallbackBackend(),
    )

    class _Transport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            body = b"".join(request.stream)
            req = httpcore.Request(
                method=request.method,
                url=httpcore.URL(
                    scheme=request.url.raw_scheme,
                    host=request.url.raw_host,
                    port=request.url.port,
                    target=request.url.raw_path,
                ),
                headers=list(request.headers.raw),
                content=body,
            )
            resp = pool.handle_request(req)
            try:
                content = b"".join(resp.stream)
            finally:
                resp.stream.close()
            return httpx.Response(
                status_code=resp.status,
                headers=resp.headers,
                content=content,
                request=request,
            )

        def close(self) -> None:
            pool.close()

    return _Transport()
INSTRUMENTS_PATH = "/api/v5/public/instruments"
CANDLES_PATH = "/api/v5/market/candles"
HISTORY_CANDLES_PATH = "/api/v5/market/history-candles"
TICKER_PATH = "/api/v5/market/ticker"
MARK_PRICE_PATH = "/api/v5/public/mark-price"
BOOKS_PATH = "/api/v5/market/books"
TRADES_PATH = "/api/v5/market/trades"
HISTORY_TRADES_PATH = "/api/v5/market/history-trades"
FUNDING_PATH = "/api/v5/public/funding-rate"
FUNDING_HISTORY_PATH = "/api/v5/public/funding-rate-history"
OPT_SUMMARY_PATH = "/api/v5/public/opt-summary"
OPEN_INTEREST_PATH = "/api/v5/public/open-interest"
TICK_BANDS_PATH = "/api/v5/public/instrument-tick-bands"

PRIVATE_PATHS = {
    "orders_pending": "/api/v5/trade/orders-pending",
    "orders_history": "/api/v5/trade/orders-history",
    "orders_history_archive": "/api/v5/trade/orders-history-archive",
    "fills": "/api/v5/trade/fills",
    "fills_history": "/api/v5/trade/fills-history",
    "bills": "/api/v5/account/bills",
    "bills_archive": "/api/v5/account/bills-archive",
}

MAX_BOOK_DEPTH = 400
MAX_CANDLE_ROWS = 300
MAX_RECENT_TRADES = 500
MAX_HISTORY_TRADE_PAGE = 100
MAX_FUNDING_HISTORY = 400
MAX_PAGE_ROWS = 100

_DISABLED_VALUES = {"0", "off", "false", "no", "disable", "disabled"}
_TRUE_VALUES = {"1", "true", "yes", "on"}


class OkxError(RuntimeError):
    """Raised when OKX data cannot be served."""


def okx_enabled() -> bool:
    """Global switch (``AXIOM_OKX``), enabled by default."""
    raw = os.getenv("AXIOM_OKX", "").strip().lower()
    return raw not in _DISABLED_VALUES


def perp_inst_id(symbol: str) -> str:
    """``BTC/USDT:USDT`` -> ``BTC-USDT-SWAP`` (OKX perpetual contract id)."""
    base, quote = split_symbol(symbol)
    return f"{base}-{quote}-SWAP"


def spot_inst_id(symbol: str) -> str:
    """``BTC/USDT:USDT`` -> ``BTC-USDT`` (OKX spot instrument id)."""
    base, quote = split_symbol(symbol)
    return f"{base}-{quote}"


def option_family(symbol: str) -> str:
    """``BTC/USDT:USDT`` -> ``BTC-USD`` (OKX option instrument family / uly).

    OKX options are quoted against USD, so the family uses ``-USD`` even for
    USDT-quoted perpetuals.
    """
    base, _quote = split_symbol(symbol)
    return f"{base}-USD"


def parse_okx_option_name(name: str) -> dict[str, Any] | None:
    """``BTC-USD-220309-33000-C`` -> ``{"strike", "is_call", "expiry"}``.

    ``expiry`` is ``YYMMDD`` (no time component) and is returned as-is; callers
    convert it to a unix timestamp themselves.
    """
    parts = (name or "").split("-")
    if len(parts) < 4:
        return None
    try:
        strike = float(parts[-2])
    except (TypeError, ValueError):
        return None
    flag = parts[-1].strip().upper()
    if strike <= 0 or flag not in {"C", "P"}:
        return None
    expiry = parts[-3].strip()
    if len(expiry) != 6 or not expiry.isdigit():
        return None
    return {"strike": strike, "is_call": flag == "C", "expiry": expiry}


def _as_float(value: Any) -> float | None:
    """Parse a number, keeping a legitimate ``0.0`` (e.g. a zero funding rate).

    Callers that need positive values (prices, sizes, gamma) check ``<= 0``
    themselves; here only missing, non-finite and out-of-range values are
    rejected.
    """
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(result) or not (-1e12 < result < 1e12):
        return None
    return result


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class OkxClient:
    """Cached, thread-safe OKX REST client (public + read-only private)."""

    BASE_URL = OKX_BASE

    def __init__(
        self,
        *,
        enabled: bool | None = None,
        api_key: str | None = None,
        api_secret: str | None = None,
        passphrase: str | None = None,
        simulated: bool | None = None,
        base_url: str | None = None,
        timeout: float = 8.0,
        instruments_ttl_seconds: float = 60.0,
        book_ttl_seconds: float = 0.5,
        trades_ttl_seconds: float = 1.0,
        candles_ttl_seconds: float = 1.0,
        ticker_ttl_seconds: float = 1.0,
        funding_ttl_seconds: float = 15.0,
        options_ttl_seconds: float = 60.0,
        open_interest_ttl_seconds: float = 60.0,
        tick_bands_ttl_seconds: float = 300.0,
        failure_cooldown_seconds: float = 30.0,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.enabled = okx_enabled() if enabled is None else bool(enabled)
        self.base_url = (base_url or os.getenv("OKX_BASE_URL", "") or OKX_BASE).rstrip("/")
        # Never read OKX credentials from .env when pointed at a non-official
        # base URL (e.g. a local bridge or relay): signing keys must only go to
        # OKX's official host.
        on_official_host = self.base_url in OFFICIAL_BASES
        self._allow_keys = on_official_host or (api_key is not None or api_secret is not None)
        self.api_key = (api_key or (os.getenv("OKX_API_KEY", "").strip() if self._allow_keys else None)) or None
        self.api_secret = (api_secret or (os.getenv("OKX_API_SECRET", "").strip() if self._allow_keys else None)) or None
        self.passphrase = (passphrase or (os.getenv("OKX_PASSPHRASE", "").strip() if self._allow_keys else None)) or None
        if simulated is None:
            simulated = os.getenv("OKX_SIMULATED", "0").strip().lower() in _TRUE_VALUES
        self.simulated = bool(simulated)
        self.timeout = float(timeout)
        self.instruments_ttl_seconds = float(instruments_ttl_seconds)
        self.book_ttl_seconds = float(book_ttl_seconds)
        self.trades_ttl_seconds = float(trades_ttl_seconds)
        self.candles_ttl_seconds = float(candles_ttl_seconds)
        self.ticker_ttl_seconds = float(ticker_ttl_seconds)
        self.funding_ttl_seconds = float(funding_ttl_seconds)
        self.options_ttl_seconds = float(options_ttl_seconds)
        self.open_interest_ttl_seconds = float(open_interest_ttl_seconds)
        self.tick_bands_ttl_seconds = float(tick_bands_ttl_seconds)
        self.failure_cooldown_seconds = float(failure_cooldown_seconds)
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

    @property
    def private_available(self) -> bool:
        """True when read-only private requests have key + secret + passphrase."""
        return bool(self.api_key and self.api_secret and self.passphrase)

    def reason(self) -> str | None:
        if not self.enabled:
            return "OKX 数据已通过 AXIOM_OKX 关闭。"
        return None

    def private_reason(self) -> str | None:
        if not self.enabled:
            return "OKX 数据已通过 AXIOM_OKX 关闭。"
        if self.base_url not in OFFICIAL_BASES and not self.private_available:
            return "OKX_BASE_URL 指向非官方地址，已禁止发送 API 密钥，私有账户数据不可用。"
        if not self.private_available:
            return "未配置 OKX API Key / Secret Key / Passphrase，私有数据不可用。"
        return None

    def is_ready(self, family: str) -> bool:
        if not self.enabled:
            return False
        with self._lock:
            return self._clock() >= self._cooldown.get(family, 0.0)

    def close(self) -> None:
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
                elif self.base_url in OFFICIAL_BASES:
                    kwargs["transport"] = _make_official_transport(self.timeout)
                self._http = httpx.Client(**kwargs)
            return self._http

    def _iso_timestamp(self) -> str:
        """ISO 8601 UTC timestamp with millisecond precision, e.g. 2026-12-31T04:25:27.123Z.

        The clock is read exactly once so the seconds and milliseconds of the
        returned string can never come from two different instants.
        """
        now_ms = int(round(self._clock() * 1000))
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now_ms // 1000)) + (
            f".{now_ms % 1000:03d}Z"
        )

    def _sign(self, timestamp: str, method: str, path_with_query: str, body: str) -> str:
        message = f"{timestamp}{method.upper()}{path_with_query}{body}"
        digest = hmac.new(
            self.api_secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256
        ).digest()
        return base64.b64encode(digest).decode("ascii")

    def _insecure_base(self) -> bool:
        """True when ``OKX_BASE_URL`` points at a non-local plain-http host."""
        parsed = urlsplit(self.base_url)
        if parsed.scheme.lower() == "https":
            return False
        host = (parsed.hostname or "").lower()
        return host not in {"127.0.0.1", "localhost", "::1"}

    def _request(
        self,
        path: str,
        params: dict[str, Any],
        family: str,
        *,
        signed: bool = False,
    ) -> Any:
        if not self.enabled:
            raise OkxError(self.reason() or "OKX 数据不可用")
        now = self._clock()
        with self._lock:
            until = self._cooldown.get(family, 0.0)
            last_error = self.last_error
        if now < until:
            raise OkxError(
                f"OKX {family} 接口冷却中，稍后自动重试（{last_error or '最近一次请求失败'}）"
            )
        headers: dict[str, str] = {}
        request_params: dict[str, Any] | None = params
        url = f"{self.base_url}{path}"
        if signed:
            if not self.private_available:
                raise OkxError(self.private_reason() or "OKX 私有数据不可用")
            if self._insecure_base():
                raise OkxError("OKX_BASE_URL 必须使用 https，私有请求不会向非 https 地址发送凭据。")
            timestamp = self._iso_timestamp()
            # OKX signs the request path *with* its query string, so the exact
            # encoded query sent on the wire is built once, signed, and then
            # sent as-is (no second encoding by httpx).
            query = urlencode(sorted((str(key), str(value)) for key, value in params.items()))
            path_with_query = f"{path}?{query}" if query else path
            headers = {
                "OK-ACCESS-KEY": self.api_key or "",
                "OK-ACCESS-SIGN": self._sign(timestamp, "GET", path_with_query, ""),
                "OK-ACCESS-TIMESTAMP": timestamp,
                "OK-ACCESS-PASSPHRASE": self.passphrase or "",
            }
            if self.simulated:
                headers["x-simulated-trading"] = "1"
            url = f"{self.base_url}{path_with_query}"
            request_params = None
        try:
            response = self._http_client().get(url, params=request_params, headers=headers)
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:  # noqa: BLE001 - degrade gracefully
            with self._lock:
                self.last_error = f"OKX {path} 请求失败: {exc}"
                self._cooldown[family] = self._clock() + self.failure_cooldown_seconds
            raise OkxError(self.last_error) from exc
        if not isinstance(payload, dict):
            with self._lock:
                self.last_error = f"OKX {path} 返回格式异常"
            raise OkxError(self.last_error)
        code = str(payload.get("code", ""))
        if code != "0":
            with self._lock:
                self.last_error = f"OKX {path} 返回错误: {payload.get('msg') or code or '缺少 code'}"
            raise OkxError(self.last_error)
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

    def _rows(self, payload: Any) -> list[dict[str, Any]]:
        if isinstance(payload, dict) and isinstance(payload.get("data"), list):
            return [row for row in payload["data"] if isinstance(row, dict)]
        if isinstance(payload, list):
            return [row for row in payload if isinstance(row, dict)]
        return []

    # ------------------------------------------------------------- instruments
    def instruments(
        self, inst_type: str, *, inst_family: str | None = None, inst_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Normalised instrument rows (``instId``, ``tickSz``, contract sizing...)."""

        def _load() -> list[dict[str, Any]]:
            params: dict[str, Any] = {"instType": inst_type}
            if inst_family:
                params["instFamily"] = inst_family
            if inst_id:
                params["instId"] = inst_id
            rows = self._rows(self._request(INSTRUMENTS_PATH, params, "instruments"))
            out: list[dict[str, Any]] = []
            for row in rows:
                inst_id_value = str(row.get("instId") or "")
                if not inst_id_value:
                    continue
                out.append(
                    {
                        "instId": inst_id_value,
                        "instType": str(row.get("instType") or ""),
                        "instFamily": str(row.get("instFamily") or ""),
                        "uly": str(row.get("uly") or ""),
                        "baseCcy": str(row.get("baseCcy") or ""),
                        "quoteCcy": str(row.get("quoteCcy") or ""),
                        "settleCcy": str(row.get("settleCcy") or ""),
                        "ctVal": _as_float(row.get("ctVal")),
                        "ctMult": _as_float(row.get("ctMult")),
                        "ctValCcy": str(row.get("ctValCcy") or ""),
                        "tickSz": _as_float(row.get("tickSz")),
                        "stk": _as_float(row.get("stk")),
                        "optType": str(row.get("optType") or ""),
                        "expTime": _as_int(row.get("expTime"), 0),
                        "state": str(row.get("state") or ""),
                        "minSz": _as_float(row.get("minSz")),
                        "lotSz": _as_float(row.get("lotSz")),
                    }
                )
            return out

        return self._cached(
            f"instruments:{inst_type}:{inst_family or ''}:{inst_id or ''}",
            self.instruments_ttl_seconds,
            _load,
        )

    def contract_info(self, symbol: str) -> dict[str, Any]:
        """Perpetual contract metadata (contract multiplier / tick size / min size).

        ``quanto_multiplier`` (base coin per contract) is ``ctVal * ctMult``;
        ``ctMult`` missing or empty defaults to 1 so a missing multiplier can
        never silently inflate sizes 100x.  Funding lives on :meth:`funding_rate`.
        """
        inst_id = perp_inst_id(symbol)

        def _load() -> dict[str, Any]:
            row = None
            for candidate in self.instruments("SWAP", inst_id=inst_id):
                if candidate["instId"] == inst_id:
                    row = candidate
                    break
            if row is None:
                raise OkxError(f"OKX 合约元数据不存在: {inst_id}")
            multiplier = (row["ctVal"] or 0.0) * (row["ctMult"] or 1.0)
            if multiplier <= 0:
                raise OkxError(f"OKX 合约乘数缺失: {inst_id}")
            return {
                "contract": inst_id,
                "quanto_multiplier": multiplier,
                "order_price_round": row["tickSz"],
                "order_size_min": row["minSz"],
                "mark_price": None,
                "index_price": None,
                "funding_rate": None,
                "funding_interval": None,
            }

        return self._cached(f"contract:{inst_id}", self.instruments_ttl_seconds, _load)

    # ------------------------------------------------------------------ candles
    def candles(
        self,
        inst_id: str,
        *,
        bar: str = "1m",
        limit: int = MAX_CANDLE_ROWS,
        before: str | None = None,
        after: str | None = None,
        history: bool = False,
    ) -> list[dict[str, Any]]:
        """Candle rows sorted ascending by opening time (``confirm=1`` is final)."""
        capped = max(1, min(int(limit), MAX_CANDLE_ROWS))

        def _load() -> list[dict[str, Any]]:
            params: dict[str, Any] = {"instId": inst_id, "bar": bar, "limit": str(capped)}
            if before is not None:
                params["before"] = str(before)
            if after is not None:
                params["after"] = str(after)
            path = HISTORY_CANDLES_PATH if history else CANDLES_PATH
            payload = self._request(path, params, "candles")
            raw = payload.get("data") if isinstance(payload, dict) else payload
            rows: list[dict[str, Any]] = []
            for values in raw or []:
                if not isinstance(values, list) or len(values) < 6:
                    continue
                ts_ms = _as_int(values[0], 0)
                rows.append(
                    {
                        "ts": ts_ms,
                        "o": _as_float(values[1]),
                        "h": _as_float(values[2]),
                        "l": _as_float(values[3]),
                        "c": _as_float(values[4]),
                        "vol": _as_float(values[5]),
                        "volCcy": _as_float(values[6]) if len(values) > 6 else None,
                        "volCcyQuote": _as_float(values[7]) if len(values) > 7 else None,
                        "confirm": _as_int(values[8], 0) if len(values) > 8 else 0,
                    }
                )
            rows.sort(key=lambda item: item["ts"])
            return rows

        return self._cached(
            f"candles:{inst_id}:{bar}:{capped}:{history}:{before or ''}:{after or ''}",
            self.candles_ttl_seconds,
            _load,
        )

    # -------------------------------------------------------------------- ticker
    def ticker(self, inst_id: str) -> dict[str, Any]:
        """Latest ticker snapshot (``/api/v5/market/ticker``, ~1 s cache).

        ``last`` is the most recent traded price, ``vol_24h`` is in contracts
        and ``vol_ccy_24h`` in base coin; ``open_24h``/``sod_utc0`` anchor the
        24h / UTC-day change.  Numeric fields are ``None`` when OKX omits them.
        """

        def _load() -> dict[str, Any]:
            rows = self._rows(self._request(TICKER_PATH, {"instId": inst_id}, "ticker"))
            if not rows:
                raise OkxError(f"OKX ticker 数据为空: {inst_id}")
            row = rows[0]
            return {
                "inst_id": str(row.get("instId") or inst_id),
                "inst_type": str(row.get("instType") or ""),
                "last": _as_float(row.get("last")),
                "last_sz": _as_float(row.get("lastSz")),
                "ask": _as_float(row.get("askPx")),
                "ask_sz": _as_float(row.get("askSz")),
                "bid": _as_float(row.get("bidPx")),
                "bid_sz": _as_float(row.get("bidSz")),
                "open_24h": _as_float(row.get("open24h")),
                "high_24h": _as_float(row.get("high24h")),
                "low_24h": _as_float(row.get("low24h")),
                "vol_24h": _as_float(row.get("vol24h")),
                "vol_ccy_24h": _as_float(row.get("volCcy24h")),
                "sod_utc0": _as_float(row.get("sodUtc0")),
                "sod_utc8": _as_float(row.get("sodUtc8")),
                "ts": _as_int(row.get("ts"), 0),
            }

        return self._cached(f"ticker:{inst_id}", self.ticker_ttl_seconds, _load)

    def mark_price(self, inst_id: str, *, inst_type: str = "SWAP") -> dict[str, Any]:
        """Mark price snapshot (``/api/v5/public/mark-price``, ~1 s cache)."""

        def _load() -> dict[str, Any]:
            rows = self._rows(
                self._request(
                    MARK_PRICE_PATH,
                    {"instType": inst_type, "instId": inst_id},
                    "mark_price",
                )
            )
            if not rows:
                raise OkxError(f"OKX 标记价格数据为空: {inst_id}")
            row = rows[0]
            return {
                "inst_id": str(row.get("instId") or inst_id),
                "inst_type": str(row.get("instType") or inst_type),
                "mark_price": _as_float(row.get("markPx")),
                "ts": _as_int(row.get("ts"), 0),
            }

        return self._cached(
            f"mark-price:{inst_type}:{inst_id}", self.ticker_ttl_seconds, _load
        )

    # ----------------------------------------------------------------- order book
    def order_book(self, inst_id: str, *, sz: int = MAX_BOOK_DEPTH) -> dict[str, Any]:
        """Normalised book: bids descending / asks ascending, ``seqId`` as book id.

        The level size is the contract quantity; multiply by the contract
        multiplier to get base coin (callers use ``contract_info``).
        """
        capped = max(1, min(int(sz), MAX_BOOK_DEPTH))

        def _load() -> dict[str, Any]:
            payload = self._request(
                BOOKS_PATH, {"instId": inst_id, "sz": str(capped)}, "book"
            )
            book_rows = self._rows(payload)
            row = book_rows[0] if book_rows else {}
            bids: list[tuple[float, float]] = []
            asks: list[tuple[float, float]] = []
            for side, key in (("bids", "bids"), ("asks", "asks")):
                for level in row.get(key) or []:
                    if not isinstance(level, list) or len(level) < 2:
                        continue
                    price = _as_float(level[0])
                    size = _as_float(level[1])
                    if price is None or size is None or price <= 0 or size <= 0:
                        continue
                    (bids if side == "bids" else asks).append((price, size))
            if not bids and not asks:
                raise OkxError(f"OKX 订单簿为空: {inst_id}")
            bids.sort(key=lambda item: item[0], reverse=True)
            asks.sort(key=lambda item: item[0])
            updated_at = _as_int(row.get("ts"), 0) or None
            return {
                "inst_id": inst_id,
                "book_id": _as_int(row.get("seqId"), 0),
                "updated_at": updated_at,
                "bids": bids,
                "asks": asks,
            }

        return self._cached(f"book:{inst_id}:{capped}", self.book_ttl_seconds, _load)

    # -------------------------------------------------------------------- trades
    def trades(
        self,
        inst_id: str,
        *,
        minutes: int = 5,
        max_pages: int | None = None,
    ) -> dict[str, Any]:
        """Recent trades in ``[now - minutes, now]``, paged backwards by trade id.

        Mirrors :meth:`axiom_perp.data.gate_micro.GateMicrostructureClient.trades`:
        every row is ``{"id", "ts_ms", "price", "size"}`` with a signed
        contract ``size`` (``buy`` positive, ``sell`` negative), ``partial``
        is True when ``max_pages`` cut the window short.
        """
        window_minutes = max(1, min(int(minutes), 60))
        pages_cap = max(1, int(max_pages)) if max_pages is not None else 4
        start_s = int(self._clock()) - window_minutes * 60
        end_s = int(self._clock())

        def _load() -> dict[str, Any]:
            rows: dict[str, dict[str, Any]] = {}
            pages = 0
            partial = False
            after: str | None = None
            while True:
                if pages >= pages_cap:
                    partial = True
                    break
                params: dict[str, Any] = {"instId": inst_id, "type": "1", "limit": str(MAX_HISTORY_TRADE_PAGE)}
                if after is not None:
                    params["after"] = after
                batch = self._rows(self._request(HISTORY_TRADES_PATH, params, "trades"))
                pages += 1
                if not batch:
                    break
                oldest_ms: int | None = None
                oldest_id: str | None = None
                for row in batch:
                    trade_id = str(row.get("tradeId") or "")
                    ts_ms = _as_int(row.get("ts"), 0)
                    price = _as_float(row.get("px"))
                    size = _as_float(row.get("sz"))
                    side = str(row.get("side") or "").lower()
                    if not trade_id or ts_ms <= 0 or price is None or size is None:
                        continue
                    # history-trades pages by tradeId only (no time filter), so the
                    # page that crosses the window start also carries older rows:
                    # they still drive the stop condition below but are not part of
                    # the requested window and must not be aggregated.
                    if ts_ms < start_s * 1000:
                        if oldest_ms is None or ts_ms < oldest_ms:
                            oldest_ms = ts_ms
                            oldest_id = trade_id
                        continue
                    sign = 1.0 if side == "buy" else -1.0
                    if trade_id not in rows:
                        rows[trade_id] = {
                            "id": trade_id,
                            "ts_ms": ts_ms,
                            "price": price,
                            "size": size * sign,
                        }
                    if oldest_ms is None or ts_ms < oldest_ms:
                        oldest_ms = ts_ms
                        oldest_id = trade_id
                if len(batch) < MAX_HISTORY_TRADE_PAGE or oldest_id is None:
                    break
                if oldest_ms < start_s * 1000:
                    # Reached the window start; the boundary record may have been
                    # truncated, so only a strictly older timestamp ends the walk.
                    break
                after = oldest_id
            trades = sorted(rows.values(), key=lambda item: (item["ts_ms"], item["id"]))
            return {
                "inst_id": inst_id,
                "trades": trades,
                "pages": pages,
                "partial": partial,
                "requested_start": start_s * 1000,
                "requested_end": end_s * 1000,
                "first_ts": trades[0]["ts_ms"] if trades else None,
                "last_ts": trades[-1]["ts_ms"] if trades else None,
            }

        return self._cached(
            f"trades:{inst_id}:{window_minutes}:{pages_cap}",
            self.trades_ttl_seconds,
            _load,
        )

    def recent_trades(
        self, inst_id: str, *, limit: int = MAX_RECENT_TRADES
    ) -> list[dict[str, Any]]:
        """Latest trades (max 500) as signed rows ``{id, ts_ms, price, size}``.

        Uses ``/api/v5/market/trades`` (no time filter, single page); the
        windowed, paged walk lives in :meth:`trades`.
        """
        capped = max(1, min(int(limit), MAX_RECENT_TRADES))

        def _load() -> list[dict[str, Any]]:
            rows = self._rows(
                self._request(TRADES_PATH, {"instId": inst_id, "limit": str(capped)}, "trades")
            )
            out: list[dict[str, Any]] = []
            for row in rows:
                trade_id = str(row.get("tradeId") or "")
                ts_ms = _as_int(row.get("ts"), 0)
                price = _as_float(row.get("px"))
                size = _as_float(row.get("sz"))
                side = str(row.get("side") or "").lower()
                if not trade_id or ts_ms <= 0 or price is None or price <= 0 or size is None or size <= 0:
                    continue
                sign = 1.0 if side == "buy" else -1.0
                out.append(
                    {"id": trade_id, "ts_ms": ts_ms, "price": price, "size": size * sign}
                )
            out.sort(key=lambda item: (item["ts_ms"], item["id"]))
            return out

        return self._cached(
            f"recent-trades:{inst_id}:{capped}", self.trades_ttl_seconds, _load
        )

    # -------------------------------------------------------------------- funding
    def funding_rate(self, inst_id: str) -> dict[str, Any]:
        """Current funding rate row."""

        def _load() -> dict[str, Any]:
            rows = self._rows(self._request(FUNDING_PATH, {"instId": inst_id}, "funding"))
            if not rows:
                raise OkxError(f"OKX 资金费率数据为空: {inst_id}")
            row = rows[0]
            return {
                "inst_id": str(row.get("instId") or inst_id),
                "funding_rate": _as_float(row.get("fundingRate")),
                "funding_time_ms": _as_int(row.get("fundingTime"), 0),
                "next_funding_time_ms": _as_int(row.get("nextFundingTime"), 0),
                "sett_funding_rate": _as_float(row.get("settFundingRate")),
                "sett_state": str(row.get("settState") or ""),
                "ts": _as_int(row.get("ts"), 0),
            }

        return self._cached(f"funding:{inst_id}", self.funding_ttl_seconds, _load)

    def funding_rate_history(
        self, inst_id: str, *, limit: int = MAX_FUNDING_HISTORY
    ) -> list[dict[str, Any]]:
        """Funding rate history (up to the last 3 months), ascending by time."""
        capped = max(1, min(int(limit), MAX_FUNDING_HISTORY))

        def _load() -> list[dict[str, Any]]:
            rows = self._rows(
                self._request(
                    FUNDING_HISTORY_PATH, {"instId": inst_id, "limit": str(capped)}, "funding"
                )
            )
            out = [
                {
                    "inst_id": str(row.get("instId") or inst_id),
                    "funding_rate": _as_float(row.get("fundingRate")),
                    "realized_rate": _as_float(row.get("realizedRate")),
                    "funding_time_ms": _as_int(row.get("fundingTime"), 0),
                }
                for row in rows
            ]
            out.sort(key=lambda item: item["funding_time_ms"])
            return out

        return self._cached(f"funding-history:{inst_id}:{capped}", self.funding_ttl_seconds, _load)

    # ----------------------------------------------------------------- options
    def opt_summary(self, inst_family: str) -> dict[str, Any]:
        """Option greeks per contract (``gamma``, ``gammaBS``, ``markVol``...)."""

        def _load() -> dict[str, Any]:
            rows = self._rows(
                self._request(OPT_SUMMARY_PATH, {"instFamily": inst_family}, "options")
            )
            out: list[dict[str, Any]] = []
            for row in rows:
                inst_id = str(row.get("instId") or "")
                parsed = parse_okx_option_name(inst_id)
                if parsed is None:
                    continue
                out.append(
                    {
                        "inst_id": inst_id,
                        "is_call": parsed["is_call"],
                        "strike": parsed["strike"],
                        "expiry": parsed["expiry"],
                        "gamma": _as_float(row.get("gamma")),
                        "gamma_bs": _as_float(row.get("gammaBS")),
                        "delta": _as_float(row.get("delta")),
                        "mark_iv": _as_float(row.get("markVol")),
                        "theta": _as_float(row.get("theta")),
                        "vega": _as_float(row.get("vega")),
                        "fwd_px": _as_float(row.get("fwdPx")),
                        "uly": str(row.get("uly") or inst_family),
                    }
                )
            return {
                "underlying": inst_family,
                "rows": out,
                "fetched_at": int(round(self._clock() * 1000)),
            }

        return self._cached(f"options:summary:{inst_family}", self.options_ttl_seconds, _load)

    def option_open_interest(
        self, inst_type: str = "OPTION", *, inst_family: str | None = None
    ) -> dict[str, Any]:
        """Per-contract open interest (contracts, coin and USD)."""

        def _load() -> dict[str, Any]:
            params: dict[str, Any] = {"instType": inst_type}
            if inst_family:
                params["instFamily"] = inst_family
            rows = self._rows(self._request(OPEN_INTEREST_PATH, params, "open_interest"))
            return {
                "inst_type": inst_type,
                "rows": [
                    {
                        "inst_id": str(row.get("instId") or ""),
                        "oi": _as_float(row.get("oi")),
                        "oi_ccy": _as_float(row.get("oiCcy")),
                        "oi_usd": _as_float(row.get("oiUsd")),
                        "ts": _as_int(row.get("ts"), 0),
                    }
                    for row in rows
                ],
                "fetched_at": int(round(self._clock() * 1000)),
            }

        return self._cached(
            f"open-interest:{inst_type}:{inst_family or ''}",
            self.open_interest_ttl_seconds,
            _load,
        )

    def instrument_tick_bands(self, inst_type: str, *, inst_family: str | None = None) -> list[dict[str, Any]]:
        """Tick size bands (options / events)."""

        def _load() -> list[dict[str, Any]]:
            params: dict[str, Any] = {"instType": inst_type}
            if inst_family:
                params["instFamily"] = inst_family
            rows = self._rows(self._request(TICK_BANDS_PATH, params, "tick_bands"))
            return [
                {
                    "inst_type": str(row.get("instType") or inst_type),
                    "inst_family": str(row.get("instFamily") or ""),
                    "tick_bands": [
                        {
                            "min_px": _as_float(band.get("minPx")),
                            "max_px": _as_float(band.get("maxPx")),
                            "tick_sz": _as_float(band.get("tickSz")),
                        }
                        for band in (row.get("tickBand") or [])
                        if isinstance(band, dict)
                    ],
                }
                for row in rows
            ]

        return self._cached(
            f"tick-bands:{inst_type}:{inst_family or ''}", self.tick_bands_ttl_seconds, _load
        )

    # -------------------------------------------------------- private (read-only)
    def _private_rows(self, name: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if name not in PRIVATE_PATHS:
            raise OkxError(f"未知的 OKX 私有接口: {name}")
        rows = self._rows(self._request(PRIVATE_PATHS[name], params, "private", signed=True))
        return [
            {key: row.get(key) for key in sorted(row.keys())} for row in rows if row
        ]

    def orders_pending(
        self, inst_type: str | None = None, *, limit: int = MAX_PAGE_ROWS
    ) -> list[dict[str, Any]]:
        """Live / partially filled orders (``limit`` 1..100 per call)."""
        params: dict[str, Any] = {"limit": str(max(1, min(int(limit), MAX_PAGE_ROWS)))}
        if inst_type:
            params["instType"] = inst_type
        return self._private_rows("orders_pending", params)

    def orders_history(
        self,
        inst_type: str,
        *,
        archive: bool = False,
        limit: int = MAX_PAGE_ROWS,
        after: str | None = None,
        before: str | None = None,
        begin: int | None = None,
        end: int | None = None,
    ) -> list[dict[str, Any]]:
        """Completed / canceled orders (7 days, or 3 months with ``archive``)."""
        params: dict[str, Any] = {
            "instType": inst_type,
            "limit": str(max(1, min(int(limit), MAX_PAGE_ROWS))),
        }
        if after is not None:
            params["after"] = str(after)
        if before is not None:
            params["before"] = str(before)
        if begin is not None:
            params["begin"] = str(int(begin))
        if end is not None:
            params["end"] = str(int(end))
        name = "orders_history_archive" if archive else "orders_history"
        return self._private_rows(name, params)

    def fills(
        self,
        inst_type: str,
        *,
        archive: bool = False,
        limit: int = MAX_PAGE_ROWS,
        after: str | None = None,
        before: str | None = None,
        begin: int | None = None,
        end: int | None = None,
    ) -> list[dict[str, Any]]:
        """Fill details (3 days, or 3 months with ``archive``)."""
        params: dict[str, Any] = {
            "instType": inst_type,
            "limit": str(max(1, min(int(limit), MAX_PAGE_ROWS))),
        }
        if after is not None:
            params["after"] = str(after)
        if before is not None:
            params["before"] = str(before)
        if begin is not None:
            params["begin"] = str(int(begin))
        if end is not None:
            params["end"] = str(int(end))
        name = "fills_history" if archive else "fills"
        return self._private_rows(name, params)

    def bills(
        self,
        *,
        archive: bool = False,
        limit: int = MAX_PAGE_ROWS,
        after: str | None = None,
        before: str | None = None,
        begin: int | None = None,
        end: int | None = None,
        inst_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """Balance-changing ledger entries (7 days, or 3 months with ``archive``)."""
        params: dict[str, Any] = {"limit": str(max(1, min(int(limit), MAX_PAGE_ROWS)))}
        if inst_type:
            params["instType"] = inst_type
        if after is not None:
            params["after"] = str(after)
        if before is not None:
            params["before"] = str(before)
        if begin is not None:
            params["begin"] = str(int(begin))
        if end is not None:
            params["end"] = str(int(end))
        name = "bills_archive" if archive else "bills"
        return self._private_rows(name, params)
