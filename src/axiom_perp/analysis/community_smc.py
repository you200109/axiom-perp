"""Community Smart Money Concepts reference adapter.

The upstream package ``smartmoneyconcepts`` (PyPI 0.0.27, MIT,
https://github.com/joshyattridge/smart-money-concepts) is the most popular
open-source SMC implementation.  This module wraps it as an *independent
reference* for Axiom's own causal engine: both implementations are run on the
same candles and their swings, BOS/CHoCH, FVG, order blocks and liquidity
pools are compared object by object.

Important caveat: the library is a full-history (vectorised) implementation.
It uses ``shift(-1)`` and forward windows, so a row it labels at bar ``j`` is
only knowable at bar ``j + 1`` (FVG) or later (swings need ``swing_length``
more bars, order blocks reference unconfirmed swings).  It is therefore used
for cross-checking only and never to emit trade signals; the causal port of
its algorithms lives in :mod:`axiom_perp.analysis.community_detector`.
"""

from __future__ import annotations

import contextlib
import io
import os
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from .engine import Analysis

LIBRARY_REPO = "https://github.com/joshyattridge/smart-money-concepts"
LIBRARY_LICENSE = "MIT"
_REQUIRED_COLUMNS = ("open", "high", "low", "close", "volume")


class CommunityLibraryUnavailable(RuntimeError):
    """Raised when the optional ``smartmoneyconcepts`` package is not installed."""


def load_library():
    """Import the upstream ``smc`` class without printing its credit banner.

    The package prints a star emoji banner on import unless ``SMC_CREDIT=0``;
    on a GBK console that banner raises ``UnicodeEncodeError``.  The banner is
    suppressed here so importing Axiom never fails because of the console
    encoding.
    """
    os.environ.setdefault("SMC_CREDIT", "0")
    buffer = io.StringIO()
    try:
        with contextlib.redirect_stdout(buffer):
            from smartmoneyconcepts.smc import smc  # type: ignore
    except Exception as exc:  # pragma: no cover - depends on the environment
        raise CommunityLibraryUnavailable(
            "smartmoneyconcepts 未安装：pip install -r requirements-research.txt"
        ) from exc
    return smc


def to_library_frame(candles: pd.DataFrame) -> pd.DataFrame:
    """Convert Axiom's candle frame (``ts`` in ms) into the library's input shape."""
    if candles is None or len(candles) == 0:
        raise ValueError("candles must not be empty")
    missing = [name for name in (*_REQUIRED_COLUMNS, "ts") if name not in candles.columns]
    if missing:
        raise ValueError(f"candle frame missing columns: {missing}")
    frame = candles.loc[:, list(_REQUIRED_COLUMNS)].astype("float64").copy()
    stamps = pd.to_datetime(candles["ts"].astype("int64").to_numpy(), unit="ms", utc=True)
    frame.index = pd.DatetimeIndex(stamps, name="ts")
    return frame


@dataclass(slots=True)
class LibraryResult:
    """Raw frames returned by the upstream library for one candle series."""

    version: str
    swing_length: int
    range_percent: float
    fvg: pd.DataFrame
    swings: pd.DataFrame
    structure: pd.DataFrame
    order_blocks: pd.DataFrame
    liquidity: pd.DataFrame
    retracements: pd.DataFrame | None = None
    previous_high_low: pd.DataFrame | None = None


def run_library(
    candles: pd.DataFrame,
    *,
    swing_length: int = 3,
    range_percent: float = 0.01,
    join_consecutive: bool = False,
    include_retracements: bool = True,
    include_previous_high_low: bool = True,
) -> LibraryResult:
    """Run every detector of the upstream library on ``candles`` (full history)."""
    smc = load_library()
    frame = to_library_frame(candles)
    swing_length = max(1, int(swing_length))
    if len(frame) < 2 * swing_length + 4:
        raise ValueError(
            f"至少需要 {2 * swing_length + 4} 根 K 线才能运行社区库（当前 {len(frame)} 根）"
        )
    swings = smc.swing_highs_lows(frame, swing_length=swing_length)
    return LibraryResult(
        version=str(getattr(smc, "__version__", "unknown")),
        swing_length=swing_length,
        range_percent=float(range_percent),
        fvg=smc.fvg(frame, join_consecutive=join_consecutive),
        swings=swings,
        structure=smc.bos_choch(frame, swings),
        order_blocks=smc.ob(frame, swings),
        liquidity=smc.liquidity(frame, swings, range_percent=range_percent),
        retracements=smc.retracements(frame, swings) if include_retracements else None,
        previous_high_low=smc.previous_high_low(frame) if include_previous_high_low else None,
    )


# --------------------------------------------------------------------- helpers
def _finite(value: Any) -> bool:
    try:
        return bool(np.isfinite(float(value)))
    except (TypeError, ValueError):
        return False


def _ratio(numerator: float, denominator: float) -> float:
    if not denominator:
        return 0.0
    return float(numerator) / float(denominator)


def _close_enough(left: float, right: float, rel: float = 1e-6, abs_tol: float = 1e-9) -> bool:
    return abs(left - right) <= max(abs_tol, rel * max(abs(left), abs(right), 1.0))


def _iou(a_low: float, a_high: float, b_low: float, b_high: float) -> float:
    inter = max(0.0, min(a_high, b_high) - max(a_low, b_low))
    union = max(a_high, b_high) - min(a_low, b_low)
    return inter / union if union > 0 else 0.0


def library_swings(result: LibraryResult, *, genuine_only: bool = True) -> list[dict[str, Any]]:
    """Library swing rows as ``{index, kind, price, genuine}`` dictionaries.

    ``genuine`` is False for the two phantom pivots the library always pins on
    the first and last bar of the series (it flips the label there by design).
    Only genuine pivots are real swing candidates and are matched by default.
    """
    values = result.swings["HighLow"].to_numpy(dtype="float64")
    levels = result.swings["Level"].to_numpy(dtype="float64")
    total = len(values)
    rows: list[dict[str, Any]] = []
    for position in np.flatnonzero(np.isfinite(values)):
        genuine = bool(_finite(levels[position])) and 0 < int(position) < total - 1
        if genuine_only and not genuine:
            continue
        rows.append(
            {
                "index": int(position),
                "kind": "high" if values[position] == 1 else "low",
                "price": float(levels[position]),
                "genuine": genuine,
            }
        )
    return rows


def library_structure(result: LibraryResult) -> list[dict[str, Any]]:
    """Library BOS/CHoCH rows as dictionaries (index = the flagged swing bar)."""
    bos = result.structure["BOS"].to_numpy(dtype="float64")
    choch = result.structure["CHOCH"].to_numpy(dtype="float64")
    level = result.structure["Level"].to_numpy(dtype="float64")
    broken = result.structure["BrokenIndex"].to_numpy(dtype="float64")
    out: list[dict[str, Any]] = []
    for position in np.flatnonzero(np.isfinite(bos) | np.isfinite(choch)):
        if _finite(bos[position]):
            kind, value = "BOS", bos[position]
        else:
            kind, value = "CHoCH", choch[position]
        out.append(
            {
                "index": int(position),
                "kind": kind,
                "side": "bullish" if value > 0 else "bearish",
                "level": float(level[position]),
                "broken_index": int(broken[position]) if _finite(broken[position]) else None,
            }
        )
    return out


def library_fvgs(result: LibraryResult) -> list[dict[str, Any]]:
    """Library FVG rows mapped to the bar at which the gap is confirmed (``j + 1``)."""
    values = result.fvg["FVG"].to_numpy(dtype="float64")
    top = result.fvg["Top"].to_numpy(dtype="float64")
    bottom = result.fvg["Bottom"].to_numpy(dtype="float64")
    mitigated = result.fvg["MitigatedIndex"].to_numpy(dtype="float64")
    out: list[dict[str, Any]] = []
    for position in np.flatnonzero(np.isfinite(values)):
        # The library writes 0 for "never mitigated" (its own docstring says
        # MitigatedIndex, but the value is 0, not NaN); 0 can never be a real
        # mitigation bar because the scan starts at i + 2.
        mitigated_index = int(mitigated[position]) if _finite(mitigated[position]) else 0
        out.append(
            {
                "library_index": int(position),
                "confirmed_index": int(position) + 1,
                "side": "bullish" if values[position] > 0 else "bearish",
                "top": float(top[position]),
                "bottom": float(bottom[position]),
                "mitigated_index": mitigated_index if mitigated_index > 0 else None,
            }
        )
    return out


def library_order_blocks(result: LibraryResult) -> list[dict[str, Any]]:
    """Library order-block rows (only blocks still alive in the full history)."""
    values = result.order_blocks["OB"].to_numpy(dtype="float64")
    top = result.order_blocks["Top"].to_numpy(dtype="float64")
    bottom = result.order_blocks["Bottom"].to_numpy(dtype="float64")
    mitigated = result.order_blocks["MitigatedIndex"].to_numpy(dtype="float64")
    percentage = result.order_blocks["Percentage"].to_numpy(dtype="float64")
    volume = result.order_blocks["OBVolume"].to_numpy(dtype="float64")
    out: list[dict[str, Any]] = []
    for position in np.flatnonzero(np.isfinite(values)):
        mitigated_index = int(mitigated[position]) if _finite(mitigated[position]) else 0
        out.append(
            {
                "index": int(position),
                "side": "bullish" if values[position] > 0 else "bearish",
                "top": float(top[position]),
                "bottom": float(bottom[position]),
                "mitigated_index": mitigated_index if mitigated_index > 0 else None,
                "strength_pct": float(percentage[position]) if _finite(percentage[position]) else 0.0,
                "volume": float(volume[position]) if _finite(volume[position]) else 0.0,
            }
        )
    return out


def library_liquidity(result: LibraryResult) -> list[dict[str, Any]]:
    """Library equal-high/equal-low pools (only pools with more than one touch)."""
    values = result.liquidity["Liquidity"].to_numpy(dtype="float64")
    level = result.liquidity["Level"].to_numpy(dtype="float64")
    end = result.liquidity["End"].to_numpy(dtype="float64")
    swept = result.liquidity["Swept"].to_numpy(dtype="float64")
    out: list[dict[str, Any]] = []
    for position in np.flatnonzero(np.isfinite(values)):
        swept_index = int(swept[position]) if _finite(swept[position]) and swept[position] > 0 else None
        out.append(
            {
                "index": int(position),
                "side": "buy_side" if values[position] > 0 else "sell_side",
                "level": float(level[position]),
                "end_index": int(end[position]) if _finite(end[position]) else int(position),
                "swept_index": swept_index,
            }
        )
    return out


# ------------------------------------------------------------------ comparison
def _match_swings(
    analysis: Analysis, result: LibraryResult
) -> dict[str, Any]:
    axiom = {(int(s.index), s.kind): float(s.price) for s in analysis.swings}
    library = library_swings(result)
    matched = 0
    max_diff = 0.0
    unmatched_library: list[dict[str, Any]] = []
    for row in library:
        key = (row["index"], row["kind"])
        if key in axiom:
            matched += 1
            max_diff = max(max_diff, abs(axiom[key] - row["price"]))
        else:
            unmatched_library.append(row)
    return {
        "axiom": len(axiom),
        "library": len(library),
        "library_phantom_endpoints": len(library_swings(result, genuine_only=False)) - len(library),
        "matched": matched,
        "precision": round(_ratio(matched, len(library)), 4),
        "recall": round(_ratio(matched, len(axiom)), 4),
        "price_max_abs_diff": float(max_diff),
        "library_unmatched": len(unmatched_library),
        "library_unmatched_examples": unmatched_library[:5],
    }


def _match_structure(
    analysis: Analysis, result: LibraryResult, tolerance_bars: int
) -> dict[str, Any]:
    axiom = list(analysis.structure)
    library = library_structure(result)
    used: set[int] = set()
    matched = 0
    same_bar = 0
    kind_agree = 0
    level_diff_atr: list[float] = []
    atr = np.asarray(analysis.atr_series, dtype="float64") if analysis.atr_series is not None else np.zeros(0)
    for row in library:
        broken = row["broken_index"]
        if broken is None:
            continue
        best: tuple[int, int] | None = None
        for position, event in enumerate(axiom):
            if position in used or event.side != row["side"]:
                continue
            distance = abs(int(event.index) - int(broken))
            if distance <= tolerance_bars and (best is None or distance < best[0]):
                best = (distance, position)
        if best is None:
            continue
        distance, position = best
        used.add(position)
        event = axiom[position]
        matched += 1
        same_bar += 1 if distance == 0 else 0
        kind_agree += 1 if event.kind == row["kind"] else 0
        if 0 <= int(event.index) < len(atr) and atr[int(event.index)] > 0:
            level_diff_atr.append(abs(float(event.price) - row["level"]) / float(atr[int(event.index)]))

    # Look-ahead in the library: the library stamps the flag on the *second*
    # swing of the four-swing window (window[-3]), yet the pattern is only
    # knowable once the fourth swing is confirmed.  The fourth swing is the one
    # two positions after the flag, so the confirmation bar is
    # ``later[1] + swing_length``; any BrokenIndex before that is unknowable
    # in real time.
    swing_positions = [row["index"] for row in library_swings(result, genuine_only=False)]
    lookahead = 0
    for row in library:
        later = [position for position in swing_positions if position > row["index"]]
        if len(later) < 2 or row["broken_index"] is None:
            continue
        confirm_bar = later[1] + result.swing_length
        if row["broken_index"] < confirm_bar:
            lookahead += 1

    return {
        "axiom": len(axiom),
        "library": len(library),
        "matched": matched,
        "same_bar": same_bar,
        "kind_agree": kind_agree,
        "tolerance_bars": int(tolerance_bars),
        "precision": round(_ratio(matched, len(library)), 4),
        "recall": round(_ratio(matched, len(axiom)), 4),
        "level_diff_median_atr": float(np.median(level_diff_atr)) if level_diff_atr else 0.0,
        "level_diff_max_atr": float(np.max(level_diff_atr)) if level_diff_atr else 0.0,
        "library_lookahead_events": lookahead,
    }


def _match_fvg(
    candles: pd.DataFrame, analysis: Analysis, result: LibraryResult
) -> dict[str, Any]:
    opens = candles["open"].to_numpy(dtype="float64")
    closes = candles["close"].to_numpy(dtype="float64")
    axiom = list(analysis.fvgs)
    library = library_fvgs(result)
    used: set[int] = set()
    matched = 0
    mitigation_agree = 0
    mitigation_compared = 0
    max_top_diff = 0.0
    max_bottom_diff = 0.0
    for row in library:
        best: int | None = None
        for position, gap in enumerate(axiom):
            if position in used:
                continue
            if int(gap.confirmed_index) != row["confirmed_index"] or gap.side != row["side"]:
                continue
            if not (_close_enough(gap.top, row["top"]) and _close_enough(gap.bottom, row["bottom"])):
                continue
            best = position
            break
        if best is None:
            continue
        used.add(best)
        matched += 1
        gap = axiom[best]
        max_top_diff = max(max_top_diff, abs(gap.top - row["top"]))
        max_bottom_diff = max(max_bottom_diff, abs(gap.bottom - row["bottom"]))
        mitigation_compared += 1
        axiom_filled = gap.filled_index
        if (row["mitigated_index"] is None and axiom_filled is None) or (
            row["mitigated_index"] is not None
            and axiom_filled is not None
            and int(row["mitigated_index"]) == int(axiom_filled)
        ):
            mitigation_agree += 1

    # Axiom gaps that the library rejects because the middle candle's body does
    # not point in the gap's direction (the library's "displacement" colour filter).
    axiom_only_no_body = 0
    axiom_only_other = 0
    for position, gap in enumerate(axiom):
        if position in used:
            continue
        middle = int(gap.confirmed_index) - 1
        body_ok = False
        if 0 <= middle < len(closes):
            body_ok = (gap.side == "bullish" and closes[middle] > opens[middle]) or (
                gap.side == "bearish" and closes[middle] < opens[middle]
            )
        if body_ok:
            axiom_only_other += 1
        else:
            axiom_only_no_body += 1
    return {
        "axiom": len(axiom),
        "library": len(library),
        "matched": matched,
        "precision": round(_ratio(matched, len(library)), 4),
        "recall": round(_ratio(matched, len(axiom)), 4),
        "library_only": len(library) - matched,
        "axiom_only_without_body_filter": axiom_only_no_body,
        "axiom_only_other": axiom_only_other,
        "mitigation_compared": mitigation_compared,
        "mitigation_agreement": round(_ratio(mitigation_agree, mitigation_compared), 4),
        "top_max_abs_diff": float(max_top_diff),
        "bottom_max_abs_diff": float(max_bottom_diff),
    }


def _match_order_blocks(analysis: Analysis, result: LibraryResult) -> dict[str, Any]:
    axiom = list(analysis.order_blocks)
    library = library_order_blocks(result)
    used: set[int] = set()
    matched = 0
    ious: list[float] = []
    strength: list[float] = []
    for row in library:
        best: tuple[float, int] | None = None
        for position, block in enumerate(axiom):
            if position in used or block.side != row["side"]:
                continue
            score = _iou(block.bottom, block.top, row["bottom"], row["top"])
            if score >= 0.5 and (best is None or score > best[0]):
                best = (score, position)
        if best is None:
            continue
        used.add(best[1])
        matched += 1
        ious.append(best[0])
        strength.append(row["strength_pct"])
    return {
        "axiom": len(axiom),
        "library": len(library),
        "matched": matched,
        "precision": round(_ratio(matched, len(library)), 4),
        "recall": round(_ratio(matched, len(axiom)), 4),
        "mean_iou": float(np.mean(ious)) if ious else 0.0,
        "median_strength_pct": float(np.median(strength)) if strength else 0.0,
    }


def _match_liquidity(analysis: Analysis, result: LibraryResult, pip_range: float) -> dict[str, Any]:
    axiom = list(analysis.liquidity)
    library = library_liquidity(result)
    used: set[int] = set()
    matched = 0
    distances: list[float] = []
    tolerance = max(float(pip_range), 1e-12)
    for row in library:
        best: tuple[float, int] | None = None
        for position, level in enumerate(axiom):
            if position in used or level.side != row["side"]:
                continue
            distance = abs(float(level.price) - row["level"])
            if distance <= tolerance and (best is None or distance < best[0]):
                best = (distance, position)
        if best is None:
            continue
        used.add(best[1])
        matched += 1
        distances.append(best[0])

    axiom_sweeps = list(analysis.sweeps)
    library_sweeps = [row for row in library if row["swept_index"] is not None]
    coincident = 0
    for row in library_sweeps:
        side = "bearish" if row["side"] == "buy_side" else "bullish"
        for sweep in axiom_sweeps:
            if sweep.get("side") != side:
                continue
            if abs(int(sweep.get("index", -999)) - int(row["swept_index"])) <= 1:
                coincident += 1
                break
    return {
        "axiom": len(axiom),
        "library": len(library),
        "matched": matched,
        "precision": round(_ratio(matched, len(library)), 4),
        "recall": round(_ratio(matched, len(axiom)), 4),
        "pip_range": float(pip_range),
        "mean_abs_level_diff": float(np.mean(distances)) if distances else 0.0,
        "axiom_sweeps": len(axiom_sweeps),
        "library_sweeps": len(library_sweeps),
        "sweep_coincidence": coincident,
    }


def compare_with_library(
    candles: pd.DataFrame,
    analysis: Analysis,
    *,
    swing_length: int = 3,
    range_percent: float = 0.01,
    tolerance_bars: int | None = None,
    library: LibraryResult | None = None,
) -> dict[str, Any]:
    """Object-by-object agreement between Axiom's engine and the community library.

    ``analysis`` must come from :class:`axiom_perp.analysis.engine.SMCEngine`
    (or any object exposing the same fields) run on ``candles``.  The result is
    JSON-serialisable and contains counts plus precision/recall style rates for
    swings, structure, FVG, order blocks and liquidity.
    """
    if candles is None or len(candles) == 0:
        raise ValueError("candles must not be empty")
    if analysis is None or len(getattr(analysis, "candles", [])) != len(candles):
        raise ValueError("analysis must be produced from the same candles")
    result = library or run_library(
        candles,
        swing_length=swing_length,
        range_percent=range_percent,
        include_retracements=False,
        include_previous_high_low=False,
    )
    tolerance = int(tolerance_bars if tolerance_bars is not None else max(1, result.swing_length))
    highs = candles["high"].to_numpy(dtype="float64")
    lows = candles["low"].to_numpy(dtype="float64")
    pip_range = float((highs.max() - lows.min()) * result.range_percent)
    report: dict[str, Any] = {
        "bars": int(len(candles)),
        "start_ts": int(candles["ts"].iloc[0]),
        "end_ts": int(candles["ts"].iloc[-1]),
        "library": {
            "name": "smartmoneyconcepts",
            "version": result.version,
            "repo": LIBRARY_REPO,
            "license": LIBRARY_LICENSE,
            "swing_length": result.swing_length,
            "range_percent": result.range_percent,
            "causal": False,
        },
        "swings": _match_swings(analysis, result),
        "structure": _match_structure(analysis, result, tolerance),
        "fvg": _match_fvg(candles, analysis, result),
        "order_blocks": _match_order_blocks(analysis, result),
        "liquidity": _match_liquidity(analysis, result, pip_range),
    }
    return report
