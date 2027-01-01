"""Tests for the community SMC reference adapter (``analysis.community_smc``).

All tests are offline: candles come from the seeded synthetic generator and the
upstream ``smartmoneyconcepts`` package (PyPI, MIT) installed in the project
venv.  The tests pin down

* the adapter's schema helpers (including the library's 0-means-unmitigated
  convention for FVGs and the phantom endpoint pivots),
* exact FVG / swing parity between the library and the causal port, and
* the Axiom ``SMCEngine`` vs library agreement report.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

os.environ.setdefault("SMC_CREDIT", "0")

from axiom_perp.analysis.community_detector import CommunityConfig, CommunityDetector  # noqa: E402
from axiom_perp.analysis.community_smc import (  # noqa: E402
    LIBRARY_LICENSE,
    LIBRARY_REPO,
    CommunityLibraryUnavailable,
    LibraryResult,
    compare_with_library,
    library_fvgs,
    library_liquidity,
    library_order_blocks,
    library_structure,
    library_swings,
    load_library,
    run_library,
    to_library_frame,
)
from axiom_perp.analysis.engine import SMCEngine  # noqa: E402
from axiom_perp.config import StrategyConfig  # noqa: E402
from axiom_perp.data.models import empty_candles  # noqa: E402
from axiom_perp.data.synthetic import generate_synthetic_candles  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


compare_script = _load_script("compare_community_smc")


@pytest.fixture(scope="module")
def synthetic() -> pd.DataFrame:
    return generate_synthetic_candles("BTC/USDT:USDT", "15m", limit=400, seed=1234)


@pytest.fixture(scope="module")
def library(synthetic) -> LibraryResult:
    return run_library(synthetic, swing_length=3, range_percent=0.01)


@pytest.fixture(scope="module")
def detector_analysis(synthetic):
    return CommunityDetector(CommunityConfig(swing_length=3, range_percent=0.01)).run(synthetic)


# ------------------------------------------------------------------ adapter basics
def test_library_metadata_is_pinned():
    assert LIBRARY_LICENSE == "MIT"
    assert "joshyattridge/smart-money-concepts" in LIBRARY_REPO
    assert load_library() is not None


def test_load_library_failure_raises_dedicated_error(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name.startswith("smartmoneyconcepts"):
            raise ImportError("simulated missing package")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(CommunityLibraryUnavailable):
        load_library()


def test_to_library_frame_shape_and_index(synthetic):
    frame = to_library_frame(synthetic)
    assert list(frame.columns) == ["open", "high", "low", "close", "volume"]
    assert len(frame) == len(synthetic)
    assert isinstance(frame.index, pd.DatetimeIndex)
    assert str(frame.index.tz) == "UTC"
    expected = pd.Timestamp(int(synthetic["ts"].iloc[0]), unit="ms", tz="UTC")
    assert frame.index[0] == expected


def test_to_library_frame_rejects_empty_and_incomplete():
    with pytest.raises(ValueError):
        to_library_frame(empty_candles())
    with pytest.raises(ValueError):
        to_library_frame(pd.DataFrame({"ts": [0], "open": [1.0]}))


def test_run_library_requires_minimum_bars(synthetic):
    short = synthetic.iloc[:9].reset_index(drop=True)
    with pytest.raises(ValueError):
        run_library(short, swing_length=3)
    # 2 * swing_length + 4 bars is the minimum accepted by the adapter
    run_library(synthetic.iloc[:10].reset_index(drop=True), swing_length=3,
                include_retracements=False, include_previous_high_low=False)


# ------------------------------------------------------------------ schema helpers
def _empty_result(**frames) -> LibraryResult:
    def frame(columns: list[str]) -> pd.DataFrame:
        return pd.DataFrame({name: pd.Series(dtype="float64") for name in columns})

    return LibraryResult(
        version="test",
        swing_length=3,
        range_percent=0.01,
        fvg=frames.get("fvg", frame(["FVG", "Top", "Bottom", "MitigatedIndex"])),
        swings=frames.get("swings", frame(["HighLow", "Level"])),
        structure=frames.get("structure", frame(["BOS", "CHOCH", "Level", "BrokenIndex"])),
        order_blocks=frames.get("order_blocks", frame(["OB", "Top", "Bottom", "MitigatedIndex", "Percentage", "OBVolume"])),
        liquidity=frames.get("liquidity", frame(["Liquidity", "Level", "End", "Swept"])),
    )


def test_library_fvgs_treat_zero_as_unmitigated():
    fvg = pd.DataFrame(
        {
            "FVG": [1.0, -1.0, np.nan],
            "Top": [12.0, 20.0, np.nan],
            "Bottom": [10.0, 18.0, np.nan],
            "MitigatedIndex": [0.0, 5.0, np.nan],
        }
    )
    rows = library_fvgs(_empty_result(fvg=fvg))
    assert len(rows) == 2
    assert rows[0]["side"] == "bullish" and rows[0]["top"] == 12.0 and rows[0]["bottom"] == 10.0
    assert rows[0]["library_index"] == 0 and rows[0]["confirmed_index"] == 1
    # 0 in the library means "never mitigated" (the scan starts at i + 2)
    assert rows[0]["mitigated_index"] is None
    assert rows[1]["side"] == "bearish" and rows[1]["mitigated_index"] == 5


def test_library_swings_exclude_phantom_endpoints():
    swings = pd.DataFrame({"HighLow": [1.0, 1.0, -1.0, 1.0], "Level": [100.0, 110.0, 90.0, np.nan]})
    genuine = library_swings(_empty_result(swings=swings))
    everything = library_swings(_empty_result(swings=swings), genuine_only=False)
    assert [row["index"] for row in genuine] == [1, 2]
    assert [row["kind"] for row in genuine] == ["high", "low"]
    assert len(everything) == 4
    assert [row["genuine"] for row in everything] == [False, True, True, False]


def test_library_structure_prefers_bos_and_keeps_null_break():
    structure = pd.DataFrame(
        {
            "BOS": [1.0, np.nan, np.nan],
            "CHOCH": [1.0, -1.0, np.nan],
            "Level": [110.0, 90.0, np.nan],
            "BrokenIndex": [8.0, np.nan, np.nan],
        }
    )
    rows = library_structure(_empty_result(structure=structure))
    assert len(rows) == 2
    assert rows[0] == {"index": 0, "kind": "BOS", "side": "bullish", "level": 110.0, "broken_index": 8}
    assert rows[1]["kind"] == "CHoCH" and rows[1]["side"] == "bearish" and rows[1]["broken_index"] is None


def test_library_order_blocks_and_liquidity_zero_conventions():
    blocks = pd.DataFrame(
        {
            "OB": [1.0, -1.0],
            "Top": [12.0, 20.0],
            "Bottom": [10.0, 18.0],
            "MitigatedIndex": [0.0, 7.0],
            "Percentage": [80.0, np.nan],
            "OBVolume": [300.0, 150.0],
        }
    )
    rows = library_order_blocks(_empty_result(order_blocks=blocks))
    assert rows[0]["mitigated_index"] is None and rows[0]["strength_pct"] == 80.0
    assert rows[1]["mitigated_index"] == 7 and rows[1]["strength_pct"] == 0.0

    liquidity = pd.DataFrame(
        {"Liquidity": [1.0, -1.0], "Level": [12.0, 8.0], "End": [4.0, 6.0], "Swept": [0.0, 9.0]}
    )
    pools = library_liquidity(_empty_result(liquidity=liquidity))
    assert pools[0]["side"] == "buy_side" and pools[0]["swept_index"] is None
    assert pools[1]["side"] == "sell_side" and pools[1]["swept_index"] == 9


# ------------------------------------------------------------- real library output
def test_run_library_returns_all_frames(synthetic, library):
    for name in ("fvg", "swings", "structure", "order_blocks", "liquidity", "retracements", "previous_high_low"):
        frame = getattr(library, name)
        assert isinstance(frame, pd.DataFrame)
        assert len(frame) == len(synthetic)
    assert "MitigatedIndex" in library.fvg.columns
    assert "CurrentRetracement%" in library.retracements.columns
    assert {"PreviousHigh", "PreviousLow"} <= set(library.previous_high_low.columns)


def test_library_fvg_middle_candle_body_filter():
    """The library only accepts a gap whose middle candle closes in its direction."""
    bars = [
        # 8 flat bars so the library's minimum length is satisfied
        (10.0, 10.0, 9.5, 9.75),
        (10.0, 10.0, 9.5, 9.75),
        (10.0, 10.0, 9.5, 9.75),
        (10.0, 10.0, 9.5, 9.75),
        (10.0, 10.0, 9.5, 9.75),
        (10.0, 10.0, 9.5, 9.75),
        (10.0, 10.0, 9.5, 9.75),
        (10.0, 10.0, 9.5, 9.75),
        # bar 8: reference high = 10
        (10.0, 10.0, 9.8, 9.9),
        # bar 9: bearish middle candle whose low is above bar 8's high
        (12.0, 13.0, 11.5, 11.8),
        # bar 10: low 11.6 stays above bar 8's high (10) -> geometric gap 10..11.6
        (11.8, 12.5, 11.6, 12.2),
        (12.2, 12.5, 11.9, 12.0),
        (12.0, 12.2, 11.8, 11.9),
    ]
    frame = pd.DataFrame(bars, columns=["open", "high", "low", "close"])
    frame["volume"] = 100.0
    frame["ts"] = np.arange(len(frame), dtype="int64") * 900_000
    result = run_library(frame, swing_length=3, include_retracements=False, include_previous_high_low=False)
    # geometric gap exists, but the middle candle is bearish -> the library rejects it
    assert library_fvgs(result) == []
    analysis = CommunityDetector(CommunityConfig(warmup_bars=0)).run(frame)
    assert analysis.fvgs == []

    # make the middle candle bullish -> both accept the gap with the same geometry
    frame.loc[9, ["open", "close"]] = [11.6, 11.8]
    frame.loc[10, ["high", "low", "open", "close"]] = [12.5, 11.9, 11.8, 12.2]
    result = run_library(frame, swing_length=3, include_retracements=False, include_previous_high_low=False)
    rows = library_fvgs(result)
    assert len(rows) == 1
    assert rows[0]["side"] == "bullish" and rows[0]["library_index"] == 9
    assert rows[0]["top"] == pytest.approx(11.9) and rows[0]["bottom"] == pytest.approx(10.0)
    analysis = CommunityDetector(CommunityConfig(warmup_bars=0)).run(frame)
    assert len(analysis.fvgs) == 1
    gap = analysis.fvgs[0]
    assert gap.index == 9 and gap.confirmed_index == 10
    assert gap.top == pytest.approx(11.9) and gap.bottom == pytest.approx(10.0)


def test_detector_parity_on_synthetic_data(synthetic, library):
    report = compare_script.detector_parity(
        synthetic, CommunityDetector(CommunityConfig(swing_length=3, range_percent=0.01)), library
    )
    assert report["swings"]["exact"] is True
    assert report["swings"]["detector_final"] == report["swings"]["library_genuine"]
    assert report["fvg"]["library"] > 0
    assert report["fvg"]["geometry_exact"] == report["fvg"]["library"]
    assert report["fvg"]["mitigation_agreement"] == report["fvg"]["library"]
    # every non-lookahead library structure event must be reproduced causally
    assert report["structure"]["library_non_lookahead_missing"] == 0
    assert report["structure"]["detector"] >= report["structure"]["library"] - report["structure"]["library_lookahead_events"]
    assert report["signals"]["total"] > 0


def test_library_extra_comparison_on_synthetic_data(synthetic, library):
    report = compare_script.library_extra_comparison(synthetic, library)
    retr = report["retracement"]
    assert retr["compared"] > 100
    assert 0.0 <= retr["within_5pct_rate"] <= 1.0
    assert retr["ote_library"] >= 0 and retr["ote_detector"] >= 0
    assert retr["ote_overlap"] <= min(retr["ote_library"], retr["ote_detector"])
    assert 0.0 <= retr["ote_jaccard"] <= 1.0
    pdhl = report["previous_high_low"]
    assert pdhl["library_rows"] > 0 and pdhl["detector_rows"] > 0
    # excluding the library's day-boundary off-by-one bars the two agree
    assert pdhl["high_same_rate"] >= 0.99
    assert pdhl["low_same_rate"] >= 0.99
    assert pdhl["excluded_boundary_bars"] > 0


# ------------------------------------------------------- Axiom engine vs library
def test_compare_with_library_report_schema(synthetic, library):
    request = compare_script.make_request("BTC/USDT:USDT", "15m", len(synthetic), ["ifvg"])
    analysis = SMCEngine(request.to_strategy_config()).run(synthetic, request.symbol, request.timeframe)
    report = compare_with_library(
        synthetic, analysis, swing_length=3, range_percent=0.01, library=library
    )
    assert report["bars"] == len(synthetic)
    assert report["library"]["name"] == "smartmoneyconcepts"
    assert report["library"]["license"] == "MIT"
    assert report["library"]["causal"] is False
    for section in ("swings", "structure", "fvg", "order_blocks", "liquidity"):
        block = report[section]
        for key in ("axiom", "library", "matched"):
            assert isinstance(block[key], int) and block[key] >= 0
        assert 0.0 <= block["precision"] <= 1.0
        assert 0.0 <= block["recall"] <= 1.0
        assert block["matched"] <= min(block["axiom"], block["library"])
    # FVG definitions coincide exactly on synthetic data
    assert report["fvg"]["precision"] == pytest.approx(1.0)
    assert report["fvg"]["mitigation_agreement"] >= 0.95
    # the library's 4-swing pattern has look-ahead events
    assert report["structure"]["library_lookahead_events"] > 0
    # JSON-serialisable
    import json

    json.dumps(report)


def test_compare_with_library_rejects_mismatched_inputs(synthetic, library):
    request = compare_script.make_request("BTC/USDT:USDT", "15m", len(synthetic), ["ifvg"])
    analysis = SMCEngine(request.to_strategy_config()).run(synthetic, request.symbol, request.timeframe)
    with pytest.raises(ValueError):
        compare_with_library(empty_candles(), analysis)
    with pytest.raises(ValueError):
        compare_with_library(synthetic.iloc[:100].reset_index(drop=True), analysis, library=library)


def test_smc_engine_strategy_config_accepts_plain_defaults(synthetic, library):
    """The report helper works with the bare StrategyConfig too."""
    analysis = SMCEngine(StrategyConfig()).run(synthetic, "BTC/USDT:USDT", "15m")
    report = compare_with_library(synthetic, analysis, library=library)
    assert report["fvg"]["library"] > 0
    assert report["swings"]["library"] > 0
