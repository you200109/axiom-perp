"""Typed application settings with layered loading (defaults -> user file -> env)."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

from .utils import deep_merge

PACKAGE_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_ROOT.parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "default.json"
USER_CONFIG_PATH = PROJECT_ROOT / "config" / "settings.json"
VAR_DIR = PROJECT_ROOT / "var"

try:  # optional dependency: python-dotenv is listed in requirements.txt
    from dotenv import load_dotenv

    load_dotenv(PROJECT_ROOT / ".env", override=False)
except Exception:  # pragma: no cover - missing dotenv simply means env vars come from the shell
    pass


class TradingConfig(BaseModel):
    """Universe, sizing and portfolio-level limits."""

    symbols: list[str] = Field(default_factory=lambda: ["BTC/USDT:USDT"])
    default_symbol: str = "BTC/USDT:USDT"
    timeframe: str = "15m"
    risk_per_trade_pct: float = 1.0
    # 全仓永续（cross margin）。用户口径：杠杆范围 10x–100x。
    #   * max_leverage 是风险上限：名义价值 ≤ 权益 × max_leverage
    #     （等价于 止损距离% ≥ 单笔风险% / max_leverage）。
    #   * leverage_min / leverage_max 是允许使用的杠杆档位区间。
    # 仓位仍由单笔风险预算 ÷ 止损距离决定，所以 1% 风险下每笔实际亏损仍被止损
    # 锁死在 1% 权益。
    max_leverage: float = 100.0
    leverage_min: float = 10.0
    leverage_max: float = 100.0
    margin_mode: str = "cross"
    max_drawdown_pct: float = 15.0
    daily_loss_limit_pct: float = 3.0
    max_open_positions: int = 1

    @field_validator("risk_per_trade_pct")
    @classmethod
    def _check_risk(cls, value: float) -> float:
        if not 0 < value <= 100:
            raise ValueError("risk_per_trade_pct must be in (0, 100]")
        return value

    @field_validator("leverage_min")
    @classmethod
    def _check_leverage_min(cls, value: float) -> float:
        value = 10.0 if value is None else float(value)
        if not 10.0 <= value <= 100.0:
            raise ValueError("leverage_min must be within [10, 100]")
        return value

    @field_validator("leverage_max")
    @classmethod
    def _check_leverage_max(cls, value: float) -> float:
        value = 100.0 if value is None else float(value)
        if not 10.0 <= value <= 100.0:
            raise ValueError("leverage_max must be within [10, 100]")
        return value

    @field_validator("margin_mode")
    @classmethod
    def _check_margin_mode(cls, value: str) -> str:
        value = (value or "cross").strip().lower()
        if value not in {"cross", "isolated"}:
            raise ValueError("margin_mode must be one of: cross, isolated")
        return value

    @field_validator("max_leverage")
    @classmethod
    def _check_leverage(cls, value: float) -> float:
        # 严格拒绝 [10, 100] 之外的值（不再把旧值静默 clamp 成 10，否则
        # 「保存越界杠杆」会被悄悄改写成另一个数而不是报错）。
        value = float(value)
        if not 10.0 <= value <= 100.0:
            raise ValueError("max_leverage must be within [10, 100]")
        return value

    @model_validator(mode="after")
    def _check_leverage_band(self) -> "TradingConfig":
        if self.leverage_min > self.leverage_max:
            raise ValueError("leverage_min must be <= leverage_max")
        if not (self.leverage_min <= self.max_leverage <= self.leverage_max):
            raise ValueError("max_leverage must be within [leverage_min, leverage_max]")
        return self


class StrategyConfig(BaseModel):
    """SMC strategy detection thresholds and filters."""

    min_confidence: float = 68.0
    min_rr: float = 1.8
    target_rr: float = 2.5
    swing_length: int = 3
    equal_level_tolerance_atr: float = 0.15
    order_block_lookback: int = 12
    ote_start: float = 0.618
    ote_end: float = 0.79
    max_hold_bars: int = 96
    stop_buffer_atr: float = 0.18
    break_even_after_r: float = 1.0
    # ATR 移动止盈止损：>0 时在每根 K 线用「入场时 ATR × 倍数」从最优价回撤追踪止损。
    trailing_stop_atr: float = 3.0
    sweep_lookback: int = 6
    signal_cooldown_bars: int = 6
    ote_max_age_bars: int = 72
    # Candidate fix (default OFF, opt-in): credit the EMA trend alignment that
    # the PB setup already requires as a confidence factor.  With the legacy
    # scoring PB tops out at 68 (24 base + 14 order_block + 12 structure_bos +
    # 6 volume + 12 FVG), so it can never reach ``min_confidence = 70``.
    # Enable only after the candidate passes the random-entry gate; see
    # docs/strategy-improvement-report.md and config/candidates/.
    pb_credit_trend_alignment: bool = False
    vp_lookback: int = 96
    vp_bins: int = 32
    vp_value_area_pct: float = 0.70
    vp_divergence_min_strength: float = 0.05
    vp_structure_lookback: int = 6
    enabled_strategies: list[str] = Field(
        default_factory=lambda: ["pb", "ifvg", "smc", "ote"]
    )

    @field_validator("min_confidence")
    @classmethod
    def _check_confidence(cls, value: float) -> float:
        if not 0 <= value <= 100:
            raise ValueError("min_confidence must be within [0, 100]")
        return value

    @field_validator("swing_length")
    @classmethod
    def _check_swing(cls, value: int) -> int:
        if value < 1:
            raise ValueError("swing_length must be >= 1")
        return value

    @field_validator("vp_lookback")
    @classmethod
    def _check_vp_lookback(cls, value: int) -> int:
        if value < 4:
            raise ValueError("vp_lookback must be >= 4")
        return value

    @field_validator("vp_bins")
    @classmethod
    def _check_vp_bins(cls, value: int) -> int:
        if not 4 <= value <= 256:
            raise ValueError("vp_bins must be within [4, 256]")
        return value

    @field_validator("vp_value_area_pct")
    @classmethod
    def _check_vp_value_area(cls, value: float) -> float:
        if not 0.2 <= value <= 0.95:
            raise ValueError("vp_value_area_pct must be within [0.2, 0.95]")
        return value

    @field_validator("vp_divergence_min_strength")
    @classmethod
    def _check_vp_divergence(cls, value: float) -> float:
        if not 0.0 <= value <= 1.0:
            raise ValueError("vp_divergence_min_strength must be within [0, 1]")
        return value

    @field_validator("vp_structure_lookback")
    @classmethod
    def _check_vp_structure(cls, value: int) -> int:
        if value < 0:
            raise ValueError("vp_structure_lookback must be >= 0")
        return value


class ExecutionConfig(BaseModel):
    """Broker behaviour and cost model."""

    mode: str = "paper"
    starting_equity: float = 10000.0
    fee_bps: float = 4.0
    slippage_bps: float = 1.5
    funding_rate_bps: float = 1.0
    funding_interval_bars: int = 32
    live_trading_enabled: bool = False
    # 默认交易所：欧易 OKX（永续 = SWAP；实盘走 ccxt okx，需 passphrase，
    # 模拟盘用 x-simulated-trading）。AXIOM_EXCHANGE 环境变量仍可覆盖。
    exchange: str = "okx"

    @field_validator("mode")
    @classmethod
    def _check_mode(cls, value: str) -> str:
        allowed = {"paper", "live"}
        if value not in allowed:
            raise ValueError(f"mode must be one of {sorted(allowed)}")
        return value

    @field_validator("starting_equity")
    @classmethod
    def _check_equity(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("starting_equity must be positive")
        return value


DATA_PROVIDER_PRESETS = ("auto", "okx", "gate", "binance", "bybit", "synthetic")
CCXT_EXCHANGE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,63}$")


def validate_data_provider(value: Any) -> str:
    """Validate and normalise ``data.provider``.

    Accepted values are ``auto`` / ``okx`` / ``gate`` / ``binance`` / ``bybit`` /
    ``synthetic`` and ``ccxt:<exchange_id>`` where ``<exchange_id>`` is a non-empty
    ccxt exchange identifier (for example ``ccxt:okx``, ``ccxt:binanceusdm``,
    ``ccxt:bitget`` or ``ccxt:bingx``).  Invalid strings raise ``ValueError``
    with a Chinese explanation.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            "数据源 provider 不能为空；可选 auto、okx、gate、binance、bybit、synthetic "
            "或 ccxt:<交易所名>（如 ccxt:okx）"
        )
    text = value.strip().lower()
    if text in DATA_PROVIDER_PRESETS:
        return text
    if text.startswith("ccxt:"):
        exchange_id = text.split(":", 1)[1].strip()
        if CCXT_EXCHANGE_ID_RE.fullmatch(exchange_id):
            return f"ccxt:{exchange_id}"
        raise ValueError(
            f"数据源 {value!r} 格式不正确：ccxt 数据源必须写成 ccxt:<交易所名>，"
            "例如 ccxt:okx、ccxt:binanceusdm、ccxt:bitget、ccxt:bingx"
        )
    raise ValueError(
        f"不支持的数据源 provider={value!r}；可选 auto（自动）、okx（欧易）、gate（Gate.io）、"
        "binance（币安永续）、bybit（Bybit 永续）、synthetic（离线合成）或 "
        "ccxt:<交易所名>（如 ccxt:okx、ccxt:bitget、ccxt:bingx）"
    )


class DataConfig(BaseModel):
    """Market data sourcing and fallback policy."""

    provider: str = "auto"
    fallback_synthetic: bool = True
    request_timeout_seconds: float = 8.0
    cache_ttl_seconds: float = 8.0

    @field_validator("provider")
    @classmethod
    def _check_provider(cls, value: str) -> str:
        return validate_data_provider(value)


class PaperConfig(BaseModel):
    """Live paper-trading desk behaviour."""

    tick_seconds: float = 15.0
    confidence_buffer: float = 0.0
    symbol: str = "BTC/USDT:USDT"
    timeframe: str = "15m"
    auto_start: bool = True


class EvolutionConfig(BaseModel):
    """Self-iteration loop configuration."""

    enabled: bool = False
    interval_minutes: int = 240
    trials: int = 24
    limit: int = 1400
    timeframe: str = "1h"
    symbol: str = "BTC/USDT:USDT"
    min_oos_trades: int = 8
    min_oos_sharpe: float = 0.0
    min_oos_return_pct: float = -2.0

    @field_validator("trials")
    @classmethod
    def _check_trials(cls, value: int) -> int:
        if value < 1:
            raise ValueError("evolution.trials must be >= 1")
        return value

    @field_validator("limit")
    @classmethod
    def _check_limit(cls, value: int) -> int:
        if value < 120:
            raise ValueError("evolution.limit must be >= 120")
        return value

    @field_validator("interval_minutes")
    @classmethod
    def _check_interval(cls, value: int) -> int:
        if value < 1:
            raise ValueError("evolution.interval_minutes must be >= 1")
        return value

    @field_validator("min_oos_trades")
    @classmethod
    def _check_trades(cls, value: int) -> int:
        if value < 0:
            raise ValueError("evolution.min_oos_trades must be >= 0")
        return value


class Settings(BaseModel):
    """Root settings document."""

    trading: TradingConfig = Field(default_factory=TradingConfig)
    strategy: StrategyConfig = Field(default_factory=StrategyConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    data: DataConfig = Field(default_factory=DataConfig)
    paper: PaperConfig = Field(default_factory=PaperConfig)
    evolution: EvolutionConfig = Field(default_factory=EvolutionConfig)

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready representation."""
        return self.model_dump(mode="json")


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def default_settings() -> Settings:
    """Settings built from ``config/default.json``."""
    return Settings.model_validate(_read_json(DEFAULT_CONFIG_PATH))


def load_settings(path: Path | None = None) -> Settings:
    """Load settings: defaults merged with the user file and environment overrides."""
    merged = deep_merge(default_settings().to_dict(), _read_json(USER_CONFIG_PATH if path is None else path))
    settings = Settings.model_validate(merged)

    # Environment can only ever *tighten* live execution - it can never turn it on alone.
    if os.getenv("AXIOM_ENABLE_LIVE", "").lower() in {"1", "true", "yes"}:
        settings.execution.live_trading_enabled = settings.execution.live_trading_enabled
    return settings


def save_settings(patch: dict[str, Any], path: Path | None = None) -> Settings:
    """Merge ``patch`` into the persisted user settings file and return the result."""
    target = USER_CONFIG_PATH if path is None else path
    current = _read_json(target)
    merged = deep_merge(current, patch)
    Settings.model_validate(merged)  # validate before persisting
    from .utils import atomic_write_json

    atomic_write_json(target, merged)
    return load_settings(target)


def live_trading_allowed(settings: Settings) -> bool:
    """Live orders need both the setting and the process-level env switch."""
    env_flag = os.getenv("AXIOM_ENABLE_LIVE", "").lower() in {"1", "true", "yes"}
    return bool(settings.execution.live_trading_enabled and env_flag)

