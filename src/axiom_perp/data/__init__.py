"""Market data layer: providers, caching and the offline synthetic fallback."""

from .models import (
    CANDLE_COLUMNS,
    CandleStats,
    InstrumentSpec,
    candles_to_records,
    drop_unclosed_bars,
    empty_candles,
    normalize_candles,
    rolling_atr,
)
from .provider import (
    BinanceFuturesProvider,
    BybitFuturesProvider,
    CcxtProvider,
    DataProvider,
    GateFuturesProvider,
    ProviderError,
    ResilientProvider,
    SyntheticProvider,
)
from .service import MarketDataService
from .synthetic import generate_synthetic_candles

__all__ = [
    "CANDLE_COLUMNS",
    "BinanceFuturesProvider",
    "BybitFuturesProvider",
    "CandleStats",
    "CcxtProvider",
    "DataProvider",
    "GateFuturesProvider",
    "InstrumentSpec",
    "MarketDataService",
    "ProviderError",
    "ResilientProvider",
    "SyntheticProvider",
    "candles_to_records",
    "drop_unclosed_bars",
    "empty_candles",
    "generate_synthetic_candles",
    "normalize_candles",
    "rolling_atr",
]

