"""Pydantic request/response models for the public HTTP API."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator

from ..config import validate_data_provider


class BacktestPayload(BaseModel):
    """Body of ``POST /api/backtest``."""

    symbol: str = Field(default="BTC/USDT:USDT", max_length=32)
    timeframe: str = Field(default="15m", max_length=8)
    limit: int = Field(default=720, ge=120, le=5000)
    config: dict[str, Any] = Field(default_factory=dict)


class OptimizePayload(BaseModel):
    """Body of ``POST /api/optimize``."""

    symbol: str = Field(default="BTC/USDT:USDT", max_length=32)
    timeframe: str = Field(default="15m", max_length=8)
    limit: int = Field(default=720, ge=120, le=5000)
    trials: int = Field(default=16, ge=1, le=200)
    seed: int = Field(default=20240101, ge=0)
    train_ratio: float = Field(default=0.7, gt=0.1, lt=0.95)


class ValidatePayload(BaseModel):
    """Body of ``POST /api/validate`` - random-control significance check."""

    symbol: str = Field(default="BTC/USDT:USDT", max_length=32)
    timeframe: str = Field(default="15m", max_length=8)
    limit: int = Field(default=720, ge=120, le=5000)
    trials: int = Field(default=120, ge=20, le=1000)
    seed: int = Field(default=20240101, ge=0)
    alpha: float = Field(default=0.05, gt=0.0, lt=0.5)
    metric: str = Field(default="avg_r", max_length=32)
    config: dict[str, Any] = Field(default_factory=dict)


class LiveOrderPayload(BaseModel):
    """Body of ``POST /api/live/order`` - rejected unless every switch is on."""

    symbol: str = Field(default="BTC/USDT:USDT", max_length=32)
    side: str = Field(default="buy", max_length=8)
    quantity: float = Field(default=0.0, gt=0)
    order_type: str = Field(default="market", max_length=16)
    price: float | None = None
    take_profit: float | None = None
    stop_loss: float | None = None
    reduce_only: bool = False
    strategy: str = Field(default="manual", max_length=32)
    client_order_id: str = Field(default="", max_length=64)


class SettingsPatch(BaseModel):
    """Body of ``PUT /api/settings`` - every section is optional."""

    trading: dict[str, Any] | None = None
    strategy: dict[str, Any] | None = None
    execution: dict[str, Any] | None = None
    data: dict[str, Any] | None = None
    paper: dict[str, Any] | None = None
    evolution: dict[str, Any] | None = None

    @field_validator("data")
    @classmethod
    def _check_data(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None or "provider" not in value or value["provider"] is None:
            return value
        cleaned = dict(value)
        cleaned["provider"] = validate_data_provider(value["provider"])
        return cleaned

    def to_patch(self) -> dict[str, Any]:
        """Drop empty sections so a partial update never wipes unrelated config."""
        return {
            key: value
            for key, value in self.model_dump(exclude_none=True).items()
            if value
        }


class EvolutionPayload(BaseModel):
    """Body of ``POST /api/evolution/run`` - one manual self-iteration."""

    seed: int = Field(default=20240101, ge=0)
    trials: int | None = Field(default=None, ge=1, le=200)


class WebhookPayload(BaseModel):
    """TradingView alert body - free-form fields are preserved."""

    secret: str | None = Field(default=None, max_length=128)
    symbol: str | None = Field(default=None, max_length=32)
    timeframe: str | None = Field(default=None, max_length=8)
    side: str | None = Field(default=None, max_length=16)
    price: float | None = None
    strategy: str | None = Field(default=None, max_length=16)
    confidence: float | None = Field(default=None, ge=0, le=100)
    message: str | None = Field(default=None, max_length=2000)

    @classmethod
    def from_text(cls, text: str) -> "WebhookPayload":
        """Parse a TradingView alert body.

        TradingView posts the alert message as the request body: a valid JSON
        document when ``Content-Type`` is ``application/json``, otherwise a
        plain-text payload.  Both shapes must be accepted, and the endpoint
        has to answer within three seconds (TradingView's own timeout).
        """
        import json

        text = (text or "").strip()
        if not text:
            return cls()
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            data = None
        if isinstance(data, dict):
            def _num(value):
                try:
                    return float(value)
                except (TypeError, ValueError):
                    return None

            def _str(value):
                return None if value is None else str(value)[:2000]

            return cls(
                secret=_str(data.get("secret")),
                symbol=_str(data.get("symbol") or data.get("ticker")),
                timeframe=_str(data.get("timeframe") or data.get("interval")),
                side=_str(data.get("side") or data.get("action")),
                price=_num(data.get("price") or data.get("close")),
                strategy=_str(data.get("strategy")),
                confidence=_num(data.get("confidence")),
                message=_str(data.get("message") or data.get("text")),
            )

        # Loose ``key: value`` fallback for plain-text alerts.
        fields: dict[str, str] = {}
        for line in text.replace(";", "\n").replace(",", "\n").splitlines():
            if ":" not in line:
                continue
            key, _, value = line.partition(":")
            key = key.strip().lower().replace(" ", "_")
            value = value.strip().strip('"').strip("'")
            if key and value:
                fields[key] = value
        try:
            confidence = float(fields.get("confidence")) if fields.get("confidence") else None
        except ValueError:
            confidence = None
        try:
            price = float(fields.get("price")) if fields.get("price") else None
        except ValueError:
            price = None
        return cls(
            secret=fields.get("secret"),
            symbol=fields.get("symbol") or fields.get("ticker"),
            timeframe=fields.get("timeframe") or fields.get("interval"),
            side=fields.get("side") or fields.get("action"),
            price=price,
            strategy=fields.get("strategy"),
            confidence=confidence,
            message=fields.get("message") or text[:2000],
        )

    def event_key(self) -> str:
        """Stable key used to drop duplicated TradingView deliveries."""
        return "|".join(
            [
                str(self.symbol or ""),
                str(self.timeframe or ""),
                str(self.side or ""),
                str(self.price or ""),
                str(self.strategy or ""),
            ]
        )


class HealthResponse(BaseModel):
    """Body of ``GET /api/health``."""

    status: str
    version: str
    live_trading_enabled: bool
    data_source: str
    paper_running: bool
    updated_at: str


class WebhookResponse(BaseModel):
    """Body of ``POST /api/tv/webhook``."""

    status: str
    received_at: str
    signal_id: str | None = None
    accepted: bool = True
    detail: str | None = None
