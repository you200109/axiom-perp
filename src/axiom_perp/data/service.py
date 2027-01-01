"""Cached access to market data used by the API, paper desk and backtester."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import pandas as pd

from ..config import Settings
from .models import InstrumentSpec
from .provider import ResilientProvider


@dataclass(slots=True)
class CacheEntry:
    """Cached payload with a monotonic expiry."""

    frame: pd.DataFrame
    expires_at: float
    requested_limit: int = 0


class MarketDataService:
    """Thread-safe candle cache on top of :class:`ResilientProvider`."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.provider = self._build_provider(settings)
        self._cache: dict[tuple[str, str], CacheEntry] = {}
        self._tickers: dict[str, tuple[dict | None, float]] = {}
        self._live_bars: dict[tuple[str, str], tuple[list[float] | None, float]] = {}
        self._lock = threading.Lock()
        self._specs: dict[str, InstrumentSpec] = {}

    @staticmethod
    def _build_provider(settings: Settings) -> ResilientProvider:
        return ResilientProvider(
            provider=settings.data.provider,
            timeout=settings.data.request_timeout_seconds,
            fallback_synthetic=settings.data.fallback_synthetic,
            exchange_id=settings.execution.exchange or "gate",
        )

    def reconfigure(self, settings: Settings) -> None:
        """Apply updated data/exchange settings by rebuilding the upstream provider."""
        old = self.settings.data
        changed = (
            old.provider != settings.data.provider
            or old.request_timeout_seconds != settings.data.request_timeout_seconds
            or old.fallback_synthetic != settings.data.fallback_synthetic
            or self.settings.execution.exchange != settings.execution.exchange
        )
        self.settings = settings
        if changed or self.provider.requested != settings.data.provider:
            self.provider = self._build_provider(settings)
            with self._lock:
                self._cache.clear()
                self._tickers.clear()
                self._live_bars.clear()
            self._specs.clear()

    def candles(self, symbol: str, timeframe: str, limit: int = 500, force: bool = False) -> pd.DataFrame:
        """Return candles for ``symbol``/``timeframe``, serving from cache when fresh."""
        key = (symbol, timeframe)
        ttl = max(self.settings.data.cache_ttl_seconds, 0.0)
        now = time.monotonic()
        if not force:
            with self._lock:
                entry = self._cache.get(key)
            if entry is not None and entry.expires_at > now:
                if len(entry.frame) >= limit or entry.requested_limit >= limit:
                    return entry.frame.tail(limit).reset_index(drop=True)
        fetch_limit = max(int(limit), 720)
        frame = self.provider.fetch_candles(symbol, timeframe, fetch_limit)
        with self._lock:
            self._cache[key] = CacheEntry(
                frame=frame, expires_at=time.monotonic() + ttl, requested_limit=fetch_limit
            )
        return frame.tail(limit).reset_index(drop=True) if len(frame) > limit else frame.reset_index(drop=True)

    LIVE_MICRO_CACHE_SECONDS = 2.0

    def ticker(self, symbol: str) -> dict | None:
        """Live ticker (<=2s micro-cache) so the header price tracks the exchange in real time."""
        now = time.monotonic()
        with self._lock:
            cached = self._tickers.get(symbol)
        if cached is not None and now - cached[1] < self.LIVE_MICRO_CACHE_SECONDS:
            return cached[0]
        value = self.provider.fetch_ticker(symbol)
        with self._lock:
            # Store the completion time so provider latency never stretches the TTL.
            self._tickers[symbol] = (value, time.monotonic())
        return value

    def forming_bar(self, symbol: str, timeframe: str) -> list[float] | None:
        """Currently forming K-line bar for chart display only (<=2s micro-cache)."""
        key = (symbol, timeframe)
        now = time.monotonic()
        with self._lock:
            cached = self._live_bars.get(key)
        if cached is not None and now - cached[1] < self.LIVE_MICRO_CACHE_SECONDS:
            return cached[0]
        value = self.provider.fetch_forming_bar(symbol, timeframe)
        with self._lock:
            self._live_bars[key] = (value, time.monotonic())
        return value

    def spec(self, symbol: str) -> InstrumentSpec:
        """Return (and cache) the instrument spec."""
        if symbol in self._specs:
            return self._specs[symbol]
        spec = self.provider.fetch_spec(symbol)
        self._specs[symbol] = spec
        return spec

    @property
    def source(self) -> str:
        """Name of the provider that served the most recent request."""
        return self.provider.last_source

    @property
    def last_error(self) -> str | None:
        return self.provider.last_error

