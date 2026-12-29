"""CoinGlass derivatives data: open interest, funding and liquidations.

Endpoint reference (verified 2026-12-29 against docs.coinglass.com):

- Open interest by exchange
  ``GET https://open-api-v4.coinglass.com/api/futures/open-interest/exchange-list?symbol=BTC``
  https://docs.coinglass.com/reference/oi-exchange-list
- Funding rate by exchange (no parameters - returns every coin, cache it)
  ``GET https://open-api-v4.coinglass.com/api/futures/funding-rate/exchange-list``
  https://docs.coinglass.com/reference/fr-exchange-list
- Liquidation by coin
  ``GET https://open-api-v4.coinglass.com/api/futures/liquidation/coin-list``
  https://docs.coinglass.com/reference/liquidation-coin-list

Authentication uses the ``CG-API-KEY`` header.  Every endpoint is available
on all CoinGlass plans, but the key is **optional** here: without
``COINGLASS_API_KEY`` the client reports ``available = False`` and the rest of
the system keeps working (the synthetic fallback is the default anyway).

Units (per the docs, do not rescale):

- ``*_change_percent_*`` fields are already percentages (``0.82`` = 0.82 %).
- ``funding_rate`` is a percentage (``0.01`` = 0.01 %).
- liquidation amounts are USD.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any

import httpx

from ..utils import utc_now_ms

COINGLASS_BASE = "https://open-api-v4.coinglass.com"
OI_PATH = "/api/futures/open-interest/exchange-list"
FUNDING_PATH = "/api/futures/funding-rate/exchange-list"
LIQUIDATION_PATH = "/api/futures/liquidation/coin-list"


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def coin_from_symbol(symbol: str) -> str:
    """``BTC/USDT:USDT`` -> ``BTC`` (CoinGlass keys everything by coin)."""
    text = (symbol or "").split(":", 1)[0]
    for separator in ("/", "-", "_"):
        if separator in text:
            return text.split(separator, 1)[0].upper()
    upper = text.upper()
    for quote in ("USDT", "USDC", "USD", "BUSD"):
        if upper.endswith(quote) and len(upper) > len(quote):
            return upper[: -len(quote)]
    return upper


class CoinGlassClient:
    """Thin, cached client for the three CoinGlass endpoints the UI needs."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        timeout: float = 6.0,
        cache_ttl_seconds: float = 60.0,
    ) -> None:
        self.api_key = (api_key if api_key is not None else os.getenv("COINGLASS_API_KEY", "")).strip()
        self.timeout = float(timeout)
        self.cache_ttl_seconds = float(cache_ttl_seconds)
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, Any]] = {}
        self.last_error: str | None = None

    # ------------------------------------------------------------------ state
    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def reason(self) -> str | None:
        if not self.api_key:
            return "未配置 COINGLASS_API_KEY，衍生品数据不可用。"
        return None

    # ------------------------------------------------------------------ fetch
    def _cached(self, key: str, loader):
        now = time.time()
        with self._lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < self.cache_ttl_seconds:
                return hit[1]
        value = loader()
        with self._lock:
            self._cache[key] = (time.time(), value)
        return value

    def _get(self, path: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        if not self.available:
            raise RuntimeError(self.reason() or "CoinGlass 不可用")
        try:
            with httpx.Client(timeout=self.timeout, headers={"CG-API-KEY": self.api_key}) as client:
                response = client.get(f"{COINGLASS_BASE}{path}", params=params or {})
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:  # noqa: BLE001 - degrade gracefully
            self.last_error = f"CoinGlass {path} 请求失败: {exc}"
            raise RuntimeError(self.last_error) from exc
        if str(payload.get("code", "0")) not in {"0", "200"}:
            self.last_error = f"CoinGlass 返回错误: {payload.get('msg') or payload.get('code')}"
            raise RuntimeError(self.last_error)
        data = payload.get("data")
        if isinstance(data, list):
            return [row for row in data if isinstance(row, dict)]
        return [data] if isinstance(data, dict) else []

    # ---------------------------------------------------------------- snapshot
    def open_interest(self, coin: str) -> dict[str, Any]:
        rows = self._cached(f"oi:{coin}", lambda: self._get(OI_PATH, {"symbol": coin}))
        total = next((row for row in rows if str(row.get("exchange", "")).lower() == "all"), None)
        exchanges = [row for row in rows if str(row.get("exchange", "")).lower() != "all"]
        exchanges.sort(key=lambda row: _as_float(row.get("open_interest_usd")) or 0.0, reverse=True)
        total_usd = _as_float((total or {}).get("open_interest_usd"))
        if total_usd is None and exchanges:
            total_usd = sum(_as_float(row.get("open_interest_usd")) or 0.0 for row in exchanges)
        top = []
        for row in exchanges[:5]:
            usd = _as_float(row.get("open_interest_usd")) or 0.0
            top.append(
                {
                    "exchange": row.get("exchange"),
                    "open_interest_usd": usd,
                    "share_pct": round(usd / total_usd * 100.0, 2) if total_usd else None,
                }
            )
        return {
            "total_usd": total_usd,
            "change_pct_1h": _as_float((total or {}).get("open_interest_change_percent_1h")),
            "change_pct_4h": _as_float((total or {}).get("open_interest_change_percent_4h")),
            "change_pct_24h": _as_float((total or {}).get("open_interest_change_percent_24h")),
            "top_exchanges": top,
        }

    def funding(self, coin: str, exchange: str | None = None) -> dict[str, Any]:
        rows = self._cached("funding", lambda: self._get(FUNDING_PATH))
        row = next((item for item in rows if str(item.get("symbol", "")).upper() == coin), None)
        if not row:
            return {"rate_pct": None, "interval_hours": None, "exchange": None, "cross_exchange_avg_pct": None}
        entries = [item for item in row.get("stablecoin_margin_list", []) if isinstance(item, dict)]
        rates = [
            (str(item.get("exchange")), _as_float(item.get("funding_rate")))
            for item in entries
            if _as_float(item.get("funding_rate")) is not None
        ]
        preferred = None
        if exchange:
            preferred = next((item for name, item in zip([r[0] for r in rates], rates) if name.lower() == exchange.lower()), None)
        chosen = preferred or (rates[0] if rates else None)
        avg = sum(rate for _, rate in rates) / len(rates) if rates else None
        return {
            "rate_pct": chosen[1] if chosen else None,
            "exchange": chosen[0] if chosen else None,
            "interval_hours": None,
            "cross_exchange_avg_pct": round(avg, 6) if avg is not None else None,
            "exchange_count": len(rates),
        }

    def liquidation(self, coin: str) -> dict[str, Any]:
        rows = self._cached("liquidation", lambda: self._get(LIQUIDATION_PATH))
        row = next((item for item in rows if str(item.get("symbol", "")).upper() == coin), None)
        if not row:
            return {}
        result: dict[str, Any] = {}
        for window in ("1h", "4h", "12h", "24h"):
            result[f"total_usd_{window}"] = _as_float(row.get(f"liquidation_usd_{window}"))
            result[f"long_usd_{window}"] = _as_float(row.get(f"long_liquidation_usd_{window}"))
            result[f"short_usd_{window}"] = _as_float(row.get(f"short_liquidation_usd_{window}"))
        total_24h = result.get("total_usd_24h") or 0.0
        if total_24h:
            result["long_share_pct_24h"] = round((result.get("long_usd_24h") or 0.0) / total_24h * 100.0, 2)
        return result

    def snapshot(self, symbol: str, exchange: str | None = None) -> dict[str, Any]:
        """One dict with everything the dashboard card needs."""
        coin = coin_from_symbol(symbol)
        base: dict[str, Any] = {
            "available": self.available,
            "source": "coinglass",
            "coin": coin,
            "updated_at": utc_now_ms(),
            "reason": self.reason(),
        }
        if not self.available:
            return base
        try:
            base["open_interest"] = self.open_interest(coin)
            base["funding"] = self.funding(coin, exchange)
            base["liquidation"] = self.liquidation(coin)
            base["notes"] = self._notes(base)
        except Exception as exc:  # noqa: BLE001 - never break the dashboard
            base["available"] = False
            base["reason"] = str(exc)
        return base

    @staticmethod
    def _notes(snapshot: dict[str, Any]) -> list[str]:
        notes: list[str] = []
        oi = snapshot.get("open_interest") or {}
        change_24h = oi.get("change_pct_24h")
        if change_24h is not None:
            direction = "扩张" if change_24h > 0 else "收缩"
            notes.append(f"全网持仓量 24h {direction} {abs(change_24h):.2f}%，当前 {oi.get('total_usd') or 0:,.0f} USD。")
        funding = snapshot.get("funding") or {}
        rate = funding.get("rate_pct")
        if rate is not None:
            side = "多头付费" if rate > 0 else "空头付费"
            notes.append(f"资金费率 {rate:.4f}%（{side}），跨交易所均值 {funding.get('cross_exchange_avg_pct') or 0:.4f}%。")
        liquidation = snapshot.get("liquidation") or {}
        total_24h = liquidation.get("total_usd_24h")
        if total_24h:
            share = liquidation.get("long_share_pct_24h")
            notes.append(
                f"24h 爆仓 {total_24h:,.0f} USD，其中多头占 {share:.1f}%。"
            )
        return notes
