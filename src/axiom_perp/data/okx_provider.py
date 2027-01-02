"""OKX (欧易) USDT perpetual public data provider for the strategy data chain.

Wraps :class:`axiom_perp.data.okx.OkxClient` (public REST only, no API key
required) behind the same ``DataProvider`` contract as the Gate / Binance /
Bybit providers so that backtests, the significance gate, the paper desk and
the dashboard candles can be served by OKX instead of Gate:

- ``fetch_candles``  : ``/api/v5/market/candles`` (newest page) + pagination
  backwards through ``/api/v5/market/history-candles`` (``after=<oldest ts>``).
  Only closed bars (``confirm == 1``) are kept; ``vol`` is reported in
  contracts and is converted to base coin with ``ctVal * ctMult``.
- ``fetch_spec``     : ``/api/v5/public/instruments`` (SWAP) filters, converted
  from contracts to base coin.
- ``fetch_ticker``   : ``/api/v5/market/ticker`` last price + 24h high/low/
  open/volume, mark price from ``/api/v5/public/mark-price`` and the current
  funding rate; falls back to composing 24h fields from 1H candles when the
  ticker endpoint is unavailable.
- ``fetch_forming_bar`` : newest candle row (``confirm == 0``), display only.
- ``fetch_funding_history`` : ``/api/v5/public/funding-rate-history``.

The module lives next to ``provider.py`` (instead of inside it) because
``okx.py`` imports ``split_symbol`` from ``provider.py``; ``ResilientProvider``
imports this class lazily inside ``__init__`` to avoid a circular import.
"""

from __future__ import annotations

import logging
from typing import Any

import pandas as pd

from .models import InstrumentSpec, drop_unclosed_bars, normalize_candles
from .okx import OkxClient, OkxError, perp_inst_id
from .provider import ProviderError

LOGGER = logging.getLogger(__name__)

# Project timeframe -> OKX bar name (OKX uses upper-case H / D).
OKX_BARS = {
    "1m": "1m",
    "3m": "3m",
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1H",
    "2h": "2H",
    "4h": "4H",
    "6h": "6H",
    "12h": "12H",
    "1d": "1D",
    "1w": "1W",
}

CANDLES_PAGE = 300  # /api/v5/market/candles maximum rows per request
HISTORY_PAGE = 100  # /api/v5/market/history-candles maximum rows per request
FUNDING_HISTORY_MAX = 400  # /api/v5/public/funding-rate-history maximum


class OkxFuturesProvider:
    """OKX USDT perpetual public REST provider (``name == "okx"``)."""

    name = "okx"

    def __init__(self, timeout: float = 8.0, client: OkxClient | None = None) -> None:
        self.timeout = float(timeout)
        self._client = client

    # ------------------------------------------------------------- internals
    def _get_client(self) -> OkxClient:
        """Create the shared OKX REST client on first use (never at import time)."""
        if self._client is None:
            self._client = OkxClient(timeout=self.timeout)
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()

    def _multiplier(self, symbol: str) -> float:
        """Base coin per contract (``ctVal * ctMult``) for a USDT swap."""
        try:
            info = self._get_client().contract_info(symbol)
        except OkxError as exc:
            raise ProviderError(f"okx contract info failed: {exc}") from exc
        multiplier = float(info.get("quanto_multiplier") or 0.0)
        if multiplier <= 0:
            raise ProviderError(f"okx contract multiplier missing: {symbol}")
        return multiplier

    @staticmethod
    def _bar(timeframe: str) -> str | None:
        return OKX_BARS.get(str(timeframe).strip().lower())

    # -------------------------------------------------------------- protocol
    def fetch_candles(self, symbol: str, timeframe: str, limit: int) -> pd.DataFrame:
        """Closed OKX candles, newest page + backwards pagination, ascending by ts."""
        bar = self._bar(timeframe)
        if bar is None:
            raise ProviderError(f"unsupported timeframe for okx: {timeframe}")
        client = self._get_client()
        inst_id = perp_inst_id(symbol)
        multiplier = self._multiplier(symbol)
        wanted = max(1, int(limit))
        # One extra bar so the still-forming newest candle can be dropped.
        target = wanted + 2
        rows: dict[int, dict[str, Any]] = {}
        after: str | None = None
        first_page = True
        while len(rows) < target:
            page_limit = min(CANDLES_PAGE, target) if first_page else min(HISTORY_PAGE, target)
            try:
                batch = client.candles(
                    inst_id,
                    bar=bar,
                    limit=page_limit,
                    after=after,
                    history=not first_page,
                )
            except OkxError as exc:
                raise ProviderError(f"okx candles failed: {exc}") from exc
            if not batch:
                break
            fresh = 0
            for row in batch:
                ts = int(row["ts"])
                if ts not in rows:
                    rows[ts] = row
                    fresh += 1
            oldest = min(int(row["ts"]) for row in batch)
            # No new rows or no progress backwards -> stop instead of looping.
            if fresh == 0 or (after is not None and oldest >= int(after)):
                break
            after = str(oldest)
            first_page = False
        if not rows:
            raise ProviderError("okx returned an empty kline payload")
        frame = pd.DataFrame(
            [
                {
                    "ts": int(row["ts"]),
                    "open": float(row["o"]),
                    "high": float(row["h"]),
                    "low": float(row["l"]),
                    "close": float(row["c"]),
                    "volume": float(row.get("vol") or 0.0) * multiplier,
                    "confirm": int(row.get("confirm", 0)),
                }
                for row in rows.values()
                if row.get("o") is not None and row.get("c") is not None
            ]
        )
        # Only final bars ever reach the strategy / backtest engine.
        frame = frame[frame["confirm"] == 1].drop(columns=["confirm"])
        frame = normalize_candles(frame)
        frame = drop_unclosed_bars(frame, timeframe)
        return frame.tail(wanted).reset_index(drop=True)

    def fetch_spec(self, symbol: str) -> InstrumentSpec:
        """OKX SWAP filters: sizes converted from contracts to base coin."""
        client = self._get_client()
        inst_id = perp_inst_id(symbol)
        try:
            info = client.contract_info(symbol)
            rows = client.instruments("SWAP", inst_id=inst_id)
        except OkxError as exc:
            raise ProviderError(f"okx instrument failed: {exc}") from exc
        row = next((item for item in rows if item.get("instId") == inst_id), None)
        if row is None:
            raise ProviderError(f"instrument not found on okx: {symbol}")
        multiplier = float(info.get("quanto_multiplier") or 0.0)
        if multiplier <= 0:
            raise ProviderError(f"okx contract multiplier missing: {symbol}")
        min_contracts = float(row.get("minSz") or 0.0) or 1.0
        step_contracts = float(row.get("lotSz") or 0.0) or min_contracts
        tick = float(row.get("tickSz") or info.get("order_price_round") or 0.01)
        min_qty = min_contracts * multiplier
        step_size = step_contracts * multiplier
        price = self._last_price(client, inst_id)
        min_notional = max(1.0, min_qty * price) if price > 0 else 5.0
        leverage = float(row.get("lever") or 0.0) or 20.0
        return InstrumentSpec(
            symbol=symbol,
            tick_size=tick,
            step_size=step_size,
            min_qty=min_qty,
            min_notional=min_notional,
            max_leverage=leverage,
            # OKX perpetual standard tier: maker 0.02%, taker 0.05%.
            maker_fee_bps=2.0,
            taker_fee_bps=5.0,
            maintenance_margin_rate=0.005,
            contract_type="linear",
            extra={
                "exchange": "okx",
                "contract": inst_id,
                "quanto_multiplier": multiplier,
                "ct_val": row.get("ctVal"),
                "ct_mult": row.get("ctMult"),
                "lot_sz": step_contracts,
                "min_sz": min_contracts,
                "state": row.get("state"),
            },
        )

    @staticmethod
    def _last_price(client: OkxClient, inst_id: str) -> float:
        try:
            rows = client.candles(inst_id, bar="1m", limit=1)
        except OkxError:
            return 0.0
        if not rows:
            return 0.0
        return float(rows[-1].get("c") or 0.0)

    @staticmethod
    def _funding_rate(client: OkxClient, inst_id: str) -> float:
        try:
            return float(client.funding_rate(inst_id).get("funding_rate") or 0.0)
        except OkxError:
            return 0.0

    @staticmethod
    def _mark_price(client: OkxClient, inst_id: str, fallback: float) -> float:
        """Mark price from ``/api/v5/public/mark-price``; last price on failure."""
        try:
            value = client.mark_price(inst_id, inst_type="SWAP").get("mark_price")
            mark = float(value) if value is not None else 0.0
        except OkxError:
            return fallback
        return mark if mark > 0 else fallback

    def fetch_ticker(self, symbol: str) -> dict[str, float]:
        """Live ticker: ``/api/v5/market/ticker`` last price + 24h stats.

        Falls back to the former 1H-candle composition when the ticker
        endpoint is unavailable or returns no usable ``last`` price.
        """
        client = self._get_client()
        inst_id = perp_inst_id(symbol)
        try:
            quote = client.ticker(inst_id)
        except OkxError:
            quote = None
        last = float(quote.get("last") or 0.0) if quote else 0.0
        if last > 0:
            multiplier = self._multiplier(symbol)
            # volCcy24h is base coin for SWAP; vol24h is contracts.
            base_vol = float(quote.get("vol_ccy_24h") or 0.0)
            if base_vol <= 0:
                base_vol = float(quote.get("vol_24h") or 0.0) * multiplier
            quote_vol = base_vol * last if base_vol > 0 else 0.0
            open_24h = float(quote.get("open_24h") or 0.0)
            high_24h = float(quote.get("high_24h") or 0.0) or last
            low_24h = float(quote.get("low_24h") or 0.0) or last
            funding = self._funding_rate(client, inst_id)
            return {
                "last": last,
                "mark_price": self._mark_price(client, inst_id, last),
                "index_price": 0.0,
                "funding_rate": funding,
                "change_percentage": (
                    (last / open_24h - 1.0) * 100.0 if open_24h > 0 else 0.0
                ),
                "volume_24h": quote_vol,
                "volume_24h_base": base_vol,
                "volume_24h_quote": quote_vol,
                "quanto_multiplier": multiplier,
                "high_24h": high_24h,
                "low_24h": low_24h,
            }
        return self._composed_ticker(client, inst_id, symbol)

    def _composed_ticker(
        self, client: OkxClient, inst_id: str, symbol: str
    ) -> dict[str, float]:
        """Fallback ticker composed from closed 1H candles + current funding."""
        try:
            hourly = client.candles(inst_id, bar="1H", limit=25)
        except OkxError as exc:
            raise ProviderError(f"okx ticker failed: {exc}") from exc
        closed = [
            row
            for row in hourly
            if int(row.get("confirm", 0)) == 1 and row.get("c") is not None
        ]
        if not closed:
            raise ProviderError(f"okx ticker has no closed candle: {symbol}")
        multiplier = self._multiplier(symbol)
        window = closed[-24:]
        last = float(window[-1]["c"])
        first_open = float(window[0].get("o") or last)
        base_vol = sum(float(row.get("vol") or 0.0) for row in window) * multiplier
        quote_vol = sum(float(row.get("volCcyQuote") or 0.0) for row in window)
        if quote_vol <= 0:
            quote_vol = base_vol * last
        return {
            "last": last,
            # Mark price needs its own endpoint; the last trade is the fallback.
            "mark_price": last,
            "index_price": 0.0,
            "funding_rate": self._funding_rate(client, inst_id),
            "change_percentage": ((last / first_open - 1.0) * 100.0) if first_open > 0 else 0.0,
            "volume_24h": quote_vol,
            "volume_24h_base": base_vol,
            "volume_24h_quote": quote_vol,
            "quanto_multiplier": multiplier,
            "high_24h": max(float(row["h"]) for row in window),
            "low_24h": min(float(row["l"]) for row in window),
        }

    def fetch_forming_bar(self, symbol: str, timeframe: str) -> list[float] | None:
        """Newest (still forming) OKX bar for chart display only."""
        bar = self._bar(timeframe)
        if bar is None:
            return None
        client = self._get_client()
        inst_id = perp_inst_id(symbol)
        try:
            rows = client.candles(inst_id, bar=bar, limit=1)
            multiplier = self._multiplier(symbol)
        except (OkxError, ProviderError):
            return None
        if not rows:
            return None
        row = rows[-1]
        try:
            return [
                int(row["ts"]),
                float(row["o"]),
                float(row["h"]),
                float(row["l"]),
                float(row["c"]),
                float(row.get("vol") or 0.0) * multiplier,
            ]
        except (TypeError, ValueError, KeyError):
            return None

    def fetch_funding_history(self, symbol: str, limit: int = 100) -> list[dict[str, float]]:
        """Funding rate history as ``[{"ts": ms, "rate": fraction}, ...]``."""
        client = self._get_client()
        inst_id = perp_inst_id(symbol)
        capped = max(1, min(int(limit), FUNDING_HISTORY_MAX))
        try:
            rows = client.funding_rate_history(inst_id, limit=capped)
        except OkxError as exc:
            raise ProviderError(f"okx funding history failed: {exc}") from exc
        out: list[dict[str, float]] = []
        for row in rows:
            ts = row.get("funding_time_ms") or 0
            if not ts:
                continue
            out.append(
                {"ts": float(ts), "rate": float(row.get("funding_rate") or 0.0)}
            )
        return out


__all__ = ["OkxFuturesProvider", "OKX_BARS"]
