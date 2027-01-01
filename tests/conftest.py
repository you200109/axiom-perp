"""Shared fixtures for the Axiom Perpetual test suite.

All tests are deterministic and offline: market data comes from the seeded
synthetic generator, and no network call is made unless a test explicitly
stubs the transport.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

os.environ.setdefault("AXIOM_ENABLE_LIVE", "")

from axiom_perp.config import Settings, default_settings, load_settings  # noqa: E402
from axiom_perp.data.synthetic import generate_synthetic_candles  # noqa: E402
from axiom_perp.storage.db import Storage  # noqa: E402

# A developer's local .env (loaded by axiom_perp.config through python-dotenv at
# import time) must never leak real credentials or overrides into the offline
# test suite, otherwise results depend on the machine the tests run on.
for _name in (
    "AXIOM_TESTNET",
    "AXIOM_EXCHANGE",
    "AXIOM_API_KEY",
    "AXIOM_API_SECRET",
    "AXIOM_TV_WEBHOOK_SECRET",
    "AXIOM_TV_ALLOWED_IPS",
    "COINGLASS_API_KEY",
    "AXIOM_OKX",
    "OKX_API_KEY",
    "OKX_API_SECRET",
    "OKX_PASSPHRASE",
    "OKX_SIMULATED",
    "OKX_BASE_URL",
    "AXIOM_MICROSTRUCTURE",
    "AXIOM_CORS_ORIGINS",
):
    os.environ.pop(_name, None)
os.environ["AXIOM_MICROSTRUCTURE"] = "off"
os.environ["AXIOM_OKX"] = "off"


@pytest.fixture(scope="session")
def candles():
    """Deterministic synthetic 15m candles (400 bars)."""
    return generate_synthetic_candles(
        symbol="BTC/USDT:USDT", timeframe="15m", limit=400, seed=1234
    )


@pytest.fixture(scope="session")
def candles_720():
    return generate_synthetic_candles(
        symbol="BTC/USDT:USDT", timeframe="15m", limit=720, seed=1234
    )


@pytest.fixture
def tmp_storage(tmp_path):
    storage = Storage(tmp_path / "test.db")
    try:
        yield storage
    finally:
        storage.close()


@pytest.fixture
def synthetic_settings():
    # Use default settings rather than load_settings() so a developer's local
    # config/settings.json overrides do not change expected risk parameters.
    settings = default_settings()
    settings.data.provider = "synthetic"
    settings.data.fallback_synthetic = True
    settings.execution.mode = "paper"
    settings.execution.live_trading_enabled = False
    return settings


@pytest.fixture
def app_client(tmp_path, monkeypatch):
    """FastAPI TestClient wired to synthetic data and a temporary SQLite DB."""
    from fastapi.testclient import TestClient

    import axiom_perp.api.app as app_module
    import axiom_perp.config as config_module
    from axiom_perp.api.state import AppState

    monkeypatch.setenv("AXIOM_ENABLE_LIVE", "")
    for name in (
        "AXIOM_API_KEY",
        "AXIOM_API_SECRET",
        "AXIOM_TV_WEBHOOK_SECRET",
        "AXIOM_TV_ALLOWED_IPS",
        "COINGLASS_API_KEY",
        "AXIOM_EXCHANGE",
        "AXIOM_TESTNET",
        "AXIOM_OKX",
        "OKX_API_KEY",
        "OKX_API_SECRET",
        "OKX_PASSPHRASE",
        "OKX_SIMULATED",
        "OKX_BASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    # The API test suite must stay offline: Gate/OKX data cards degrade to
    # ``available = False`` instead of hitting the network.
    monkeypatch.setenv("AXIOM_MICROSTRUCTURE", "off")
    monkeypatch.setenv("AXIOM_OKX", "off")
    monkeypatch.setattr(config_module, "USER_CONFIG_PATH", tmp_path / "settings.json")

    app_settings = load_settings()
    app_settings.data.provider = "synthetic"
    app_settings.data.fallback_synthetic = True
    app_settings.execution.mode = "paper"
    app_settings.execution.live_trading_enabled = False

    storage = Storage(tmp_path / "api.db")

    def _state_factory():
        runtime = AppState(settings=app_settings, storage=storage)
        runtime.warmup = lambda: None
        return runtime

    monkeypatch.setattr(app_module, "AppState", _state_factory)
    app = app_module.create_app()
    with TestClient(app) as client:
        yield client
    storage.close()


@pytest.fixture()
def settings() -> Settings:
    """Isolated settings that never touch the network."""
    cfg = default_settings()
    cfg.data.provider = "synthetic"
    cfg.data.fallback_synthetic = True
    return cfg


@pytest.fixture(scope="session")
def small_candles():
    """Short seeded series for fast engine tests."""
    return generate_synthetic_candles(
        "ETH/USDT:USDT", "15m", limit=260, seed=7
    )
