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
from .gate_micro import (
    GateMicroError,
    GateMicrostructureClient,
    gate_contract,
    microstructure_enabled,
    option_underlying,
    parse_option_name,
)
from .okx import (
    OkxClient,
    OkxError,
    okx_enabled,
    option_family,
    parse_okx_option_name,
    perp_inst_id,
    spot_inst_id,
)
from .okx_provider import OkxFuturesProvider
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
    "GateMicroError",
    "GateMicrostructureClient",
    "InstrumentSpec",
    "MarketDataService",
    "OkxClient",
    "OkxError",
    "OkxFuturesProvider",
    "ProviderError",
    "ResilientProvider",
    "SyntheticProvider",
    "candles_to_records",
    "drop_unclosed_bars",
    "empty_candles",
    "gate_contract",
    "generate_synthetic_candles",
    "microstructure_enabled",
    "normalize_candles",
    "okx_enabled",
    "option_family",
    "option_underlying",
    "parse_option_name",
    "parse_okx_option_name",
    "perp_inst_id",
    "rolling_atr",
    "spot_inst_id",
]

