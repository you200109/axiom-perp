"""Regression tests for ``break_even_after_r=0`` meaning "break-even disabled"."""

from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest

from axiom_perp.analysis.engine import SMCEngine
from axiom_perp.analysis.models import Signal
from axiom_perp.api.serializers import _signal_lifecycle
from axiom_perp.backtest.engine import BacktestEngine, BacktestRequest
from axiom_perp.config import default_settings
from axiom_perp.data.service import MarketDataService
from axiom_perp.execution.desk import PaperDesk

STEP = 900_000
T0 = 1_767_225_600_000  # 2026-01-01 00:00:00 UTC (aligned to 15m bars)


def _frame(rows: list[tuple[float, float, float, float]]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"ts": T0 + i * STEP, "open": o, "high": h, "low": l, "close": c, "volume": 100.0}
            for i, (o, h, l, c) in enumerate(rows)
        ]
    )


def _long_signal(index: int = 0) -> Signal:
    return Signal(
        id=f"be-sig-{index}",
        index=index,
        ts=T0 + index * STEP,
        side="long",
        strategy="ifvg",
        entry=100.0,
        stop=95.0,
        take_profit=115.0,  # 3R away so the rally to 106 never touches TP
        confidence=85.0,
        rr=3.0,
        reasons=["test"],
    )


# Signal bar 0, entry bar 1 (fills at open 100), rally bar 2 reaches +1.2R (high 106),
# pullback bar 3 dips to 97 (below break-even 100, above initial stop 95),
# bar 4 rallies to 111 (below TP 115), bar 5 dips to 94.5 (below original stop 95).
CRAFTED_ROWS = [
    (100.0, 100.5, 99.5, 100.0),
    (100.0, 101.0, 99.0, 100.5),
    (100.0, 106.0, 99.8, 105.5),
    (105.0, 105.5, 97.0, 98.0),
    (98.0, 112.0, 97.5, 111.0),
    (111.0, 111.5, 94.5, 95.5),
]


def _run_backtest(be_after_r: float, monkeypatch: pytest.MonkeyPatch, last_bar: int = 4):
    monkeypatch.setattr(
        SMCEngine, "run", lambda self, candles, symbol, tf: SimpleNamespace(signals=[_long_signal(0)])
    )
    settings = default_settings()
    settings.trading.margin_mode = "isolated"
    settings.trading.max_leverage = 10.0
    settings.trading.leverage_min = 10.0
    settings.trading.leverage_max = 10.0
    req = BacktestRequest(
        symbol="BTC/USDT:USDT",
        timeframe="15m",
        starting_equity=10_000.0,
        risk_per_trade_pct=1.0,
        max_leverage=10.0,
        margin_mode="isolated",
        fee_bps=0.0,
        slippage_bps=0.0,
        funding_interval_bars=100_000,
        min_confidence=0.0,
        min_rr=0.0,
        max_hold_bars=96,
        break_even_after_r=be_after_r,
        trailing_stop_atr=0.0,
        enabled_strategies=["ifvg"],
        max_open_positions=1,
        max_drawdown_pct=90.0,
        daily_loss_limit_pct=90.0,
    )
    candles = _frame(CRAFTED_ROWS[: last_bar + 1])
    return BacktestEngine(settings).run(candles, req)


def test_backtest_break_even_after_r_zero_disables_break_even(monkeypatch):
    res_zero = _run_backtest(0.0, monkeypatch, last_bar=4)
    assert len(res_zero.trades) == 1
    t0 = res_zero.trades[0]
    # Stop stayed at initial 95 (bar 3 low 97 > 95), so bar 4 rallies and end_of_data closes at 111.
    assert t0["exit_reason"] == "end_of_data"
    assert t0["entry"] == pytest.approx(100.0)
    assert t0["exit"] == pytest.approx(111.0)
    assert t0["r_multiple"] == pytest.approx(11.0 / 5.0, abs=1e-6)

    # Equivalent to an unreachable break-even threshold: pure SL/TP behaviour.
    res_unreachable = _run_backtest(50.0, monkeypatch, last_bar=4)
    tu = res_unreachable.trades[0]
    assert (tu["exit_reason"], tu["entry"], tu["exit"]) == (t0["exit_reason"], t0["entry"], t0["exit"])

    # With break_even_after_r=1 the +1.2R rally pushes stop to entry (100),
    # and bar 3's dip to 97 stops the position out at break-even (100).
    res_one = _run_backtest(1.0, monkeypatch, last_bar=4)
    assert len(res_one.trades) == 1
    t1 = res_one.trades[0]
    assert t1["exit_reason"] == "stop"
    assert t1["exit"] == pytest.approx(100.0)
    assert t1["r_multiple"] == pytest.approx(0.0, abs=1e-9)
    assert t1["exit_time"] == T0 + 3 * STEP


def test_backtest_break_even_after_r_zero_vs_one_initial_stop_hit(monkeypatch):
    # Full 6-bar path: be=0 survives bar 3 dip to 97 and only stops at original 95 on bar 5.
    res_zero = _run_backtest(0.0, monkeypatch, last_bar=5)
    t0 = res_zero.trades[0]
    assert t0["exit_reason"] == "stop"
    assert t0["exit"] == pytest.approx(95.0)
    assert t0["exit_time"] == T0 + 5 * STEP


def test_lifecycle_break_even_after_r_zero_matches_backtest(monkeypatch):
    for last_bar in (4, 5):
        candles = _frame(CRAFTED_ROWS[: last_bar + 1])
        for be in (0.0, 1.0, 2.0):
            bt = _run_backtest(be, monkeypatch, last_bar=last_bar)
            item = _signal_lifecycle(
                _long_signal(0),
                candles,
                len(candles) - 1,
                96,
                break_even_after_r=be,
                trailing_stop_atr=0.0,
                fee_bps=0.0,
                slippage_bps=0.0,
            )
            assert item["fill_price"] == pytest.approx(bt.trades[0]["entry"])
            assert item["close_price"] == pytest.approx(bt.trades[0]["exit"])
            assert item["pnl_r"] == pytest.approx(bt.trades[0]["r_multiple"], abs=1e-3)


def _make_desk(tmp_path, be_after_r: float) -> PaperDesk:
    settings = default_settings()
    settings.data.provider = "synthetic"
    settings.data.fallback_synthetic = True
    settings.execution.mode = "paper"
    settings.execution.live_trading_enabled = False
    settings.execution.fee_bps = 0.0
    settings.execution.slippage_bps = 0.0
    settings.trading.risk_per_trade_pct = 1.0
    settings.trading.margin_mode = "isolated"
    settings.trading.max_leverage = 10.0
    settings.trading.leverage_min = 10.0
    settings.trading.leverage_max = 10.0
    settings.strategy.min_confidence = 0.0
    settings.strategy.min_rr = 0.0
    settings.strategy.enabled_strategies = ["ifvg"]
    settings.strategy.break_even_after_r = be_after_r
    settings.strategy.trailing_stop_atr = 0.0
    service = MarketDataService(settings)
    return PaperDesk(settings, service, state_path=tmp_path / f"desk-be-{be_after_r}.json")


def _drive_desk_trade(desk: PaperDesk, rows: list[tuple[float, float, float, float]]) -> None:
    full = _frame(rows)
    # bar 0..1 adopted; signal emitted on bar 1 close -> filled at bar 2 open (100).
    desk._process(full.iloc[:2].copy(), SimpleNamespace(signals=[]), "15m")
    desk._pending.append(_long_signal(1))
    desk._process(full.iloc[:3].copy(), SimpleNamespace(signals=[]), "15m")
    assert len(desk._ledger.positions) == 1
    pos = next(iter(desk._ledger.positions.values()))
    assert pos.entry_price == pytest.approx(100.0)
    # Fill bar 2 (index 2) itself also manages positions after step 1 in PaperDesk;
    # feed remaining bars 3..5 one by one.
    for end in range(4, len(rows) + 1):
        desk._process(full.iloc[:end].copy(), SimpleNamespace(signals=[]), "15m")


def test_paper_desk_break_even_after_r_zero_keeps_initial_stop(tmp_path):
    # bar 0,1 setup; bar 2 fills at open 100 (stop 95, risk 5; bar 2 high 101 < 1R);
    # bar 3 rallies to high 106 (+1.2R); bar 4 dips to 97; bar 5 dips to 94.5.
    rows = [
        (100.0, 100.5, 99.5, 100.0),
        (100.0, 100.5, 99.5, 100.0),
        (100.0, 101.0, 99.8, 100.5),
        (100.5, 106.0, 100.2, 105.5),
        (105.0, 105.5, 97.0, 98.0),
        (98.0, 99.0, 94.5, 95.5),
    ]

    # break_even_after_r = 0 -> initial stop 95 preserved, exits at 95 on bar 5
    desk0 = _make_desk(tmp_path, 0.0)
    _drive_desk_trade(desk0, rows)
    trades0 = desk0._ledger.trades
    assert len(trades0) == 1
    assert trades0[0].exit_reason == "stop"
    assert trades0[0].entry == pytest.approx(100.0)
    assert trades0[0].exit == pytest.approx(95.0)

    # break_even_after_r = 1 -> stop moves to entry 100 after rally bar, exits at 100 on dip bar
    desk1 = _make_desk(tmp_path, 1.0)
    _drive_desk_trade(desk1, rows)
    trades1 = desk1._ledger.trades
    assert len(trades1) == 1
    assert trades1[0].entry == pytest.approx(100.0)
    assert trades1[0].exit == pytest.approx(100.0)

    # break_even_after_r = 2 -> rally only reached 1.2R (<2R), so stop stays at 95 like be=0
    desk2 = _make_desk(tmp_path, 2.0)
    _drive_desk_trade(desk2, rows)
    trades2 = desk2._ledger.trades
    assert len(trades2) == 1
    assert trades2[0].exit == pytest.approx(95.0)
