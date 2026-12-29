"""Shared helpers: time, math and small numeric utilities."""

from __future__ import annotations

import json
import math
import os
import random
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now_ms() -> int:
    """Current UTC time in milliseconds since epoch."""
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def ms_to_iso(ms: int) -> str:
    """Format epoch milliseconds as an ISO-8601 UTC string."""
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def iso_to_ms(value: str) -> int:
    """Parse an ISO-8601 string (or epoch millis string) into epoch milliseconds."""
    value = value.strip()
    if value.isdigit():
        return int(value)
    normalized = value.replace("Z", "+00:00")
    return int(datetime.fromisoformat(normalized).astimezone(timezone.utc).timestamp() * 1000)


def timeframe_to_ms(timeframe: str) -> int:
    """Convert an OHLCV timeframe string (``5m``, ``4h``, ``1d``) to milliseconds."""
    tf = timeframe.strip().lower()
    if not tf:
        raise ValueError("timeframe must not be empty")
    unit = tf[-1]
    try:
        amount = int(tf[:-1])
    except ValueError as exc:  # pragma: no cover - defensive
        raise ValueError(f"unsupported timeframe: {timeframe}") from exc
    factors = {"m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000}
    if unit not in factors:
        raise ValueError(f"unsupported timeframe unit: {timeframe}")
    return amount * factors[unit]


def clamp(value: float, low: float, high: float) -> float:
    """Clamp ``value`` into ``[low, high]``."""
    return max(low, min(high, value))


def safe_div(numerator: float, denominator: float, default: float = 0.0) -> float:
    """Division that never raises; returns ``default`` for a zero denominator."""
    if denominator == 0 or not math.isfinite(denominator):
        return default
    value = numerator / denominator
    return value if math.isfinite(value) else default


def round_or_none(value: float | None, digits: int = 4) -> float | None:
    """Round a float, mapping NaN/inf to ``None`` for JSON safety."""
    if value is None:
        return None
    if not math.isfinite(value):
        return None
    return round(float(value), digits)


def atomic_write_json(path: Path, payload: Any) -> None:
    """Write JSON atomically so a crash never leaves a half-written config."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, ensure_ascii=False)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge ``override`` into a copy of ``base``."""
    result = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def seeded_random(seed: int) -> random.Random:
    """Deterministic RNG (reproducible synthetic data and optimizations)."""
    return random.Random(seed)


def stable_hash(text: str) -> int:
    """Deterministic hash that is stable across processes (unlike ``hash``)."""
    import hashlib

    return int.from_bytes(hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest(), "big")

