"""Offline tests for the dealer gamma exposure (GEX) module.

All chains are synthetic and deterministic; ``now_s`` is always passed in.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from axiom_perp.analysis.gex import (
    CROSSING_EPS,
    DEALER_ASSUMPTION_NOTE,
    GAMMA_DISCLAIMER,
    bs_gamma,
    compute_gex,
    compute_gex_from_payload,
    flip_from_curve,
    flip_from_ladder,
    norm_cdf,
    repriced_curve,
)

T0 = 1_700_000_000.0
SPOT = 50_000.0
MULT = 0.01


def _row(
    strike: float,
    is_call: bool,
    oi: float,
    days: float,
    *,
    iv: float = 0.6,
    multiplier: float = MULT,
    gamma: float | None = None,
    expiry: float | None = None,
    underlying_price: float = SPOT,
    name: str | None = None,
) -> dict:
    return {
        "name": name or f"BTC_USDT-{int(T0 + days * 86_400)}-{int(strike)}-{'C' if is_call else 'P'}",
        "strike": strike,
        "is_call": is_call,
        "expiration_time": expiry if expiry is not None else T0 + days * 86_400,
        "gamma": bs_gamma(underlying_price, strike, iv, max(days, 1e-6) / 365.0) if gamma is None else gamma,
        "delta": 0.5 if is_call else -0.5,
        "mark_iv": iv,
        "position_size": oi,
        "multiplier": multiplier,
        "mark_price": 1.0,
        "underlying_price": underlying_price,
    }


# ------------------------------------------------------------------ BS gamma
def test_bs_gamma_matches_numeric_second_derivative():
    iv, t_years = 0.6, 30.0 / 365.0

    def price(spot: float) -> float:
        vol_sqrt_t = iv * math.sqrt(t_years)
        d1 = (math.log(spot / SPOT) + 0.5 * iv * iv * t_years) / vol_sqrt_t
        d2 = d1 - vol_sqrt_t
        return spot * norm_cdf(d1) - SPOT * norm_cdf(d2)

    h = SPOT * 1e-4
    numeric = (price(SPOT + h) - 2.0 * price(SPOT) + price(SPOT - h)) / (h * h)
    analytic = bs_gamma(SPOT, SPOT, iv, t_years)
    assert analytic > 0
    assert numeric / analytic == pytest.approx(1.0, abs=1e-5)


def test_bs_gamma_is_raw_gamma_not_dollar_gamma():
    # Raw gamma scales like 1/S: at S = 2K the gamma is ~1/2 of the at-the-money one.
    iv, t = 0.6, 0.1
    atm = bs_gamma(SPOT, SPOT, iv, t)
    double = bs_gamma(2 * SPOT, 2 * SPOT, iv, t)
    assert double == pytest.approx(atm / 2.0, rel=1e-9)


def test_bs_gamma_rejects_degenerate_inputs():
    assert bs_gamma(0.0, SPOT, 0.6, 0.1) == 0.0
    assert bs_gamma(SPOT, SPOT, 0.0, 0.1) == 0.0
    assert bs_gamma(SPOT, SPOT, 0.6, 0.0) == 0.0
    assert bs_gamma(SPOT, 0.0, 0.6, 0.1) == 0.0


# --------------------------------------------------------------- unit formula
def test_gex_units_are_dollar_gamma_per_dollar_and_per_one_percent():
    gamma = 4.0e-5
    oi = 100.0
    rows = [_row(55_000.0, True, oi, 10.0, gamma=gamma)]
    result = compute_gex(rows, spot=SPOT, now_s=T0)
    assert result["available"] is True
    per_dollar = gamma * oi * MULT * SPOT  # sign(+1) * gamma * OI * multiplier * S
    assert result["net_gex_per_dollar"] == pytest.approx(per_dollar, rel=1e-6)
    assert result["net_gex"] == pytest.approx(per_dollar * SPOT * 0.01, rel=1e-6)
    assert result["call_gex"] == pytest.approx(result["net_gex"])
    assert result["put_gex"] == 0.0
    assert result["gamma_sign"] == "positive"


def test_put_gex_is_negative():
    rows = [_row(45_000.0, False, 100.0, 10.0, gamma=4.0e-5)]
    result = compute_gex(rows, spot=SPOT, now_s=T0)
    assert result["net_gex"] < 0
    assert result["put_gex"] == pytest.approx(result["net_gex"])
    assert result["call_gex"] == 0.0
    assert result["gamma_sign"] == "negative"


def test_net_gex_is_call_plus_put_and_scales_with_open_interest():
    rows = [_row(55_000.0, True, 100.0, 10.0, gamma=4.0e-5), _row(45_000.0, False, 100.0, 10.0, gamma=4.0e-5)]
    base = compute_gex(rows, spot=SPOT, now_s=T0)
    assert base["net_gex"] == pytest.approx(base["call_gex"] + base["put_gex"])
    doubled = compute_gex(
        [_row(55_000.0, True, 200.0, 10.0, gamma=4.0e-5), _row(45_000.0, False, 200.0, 10.0, gamma=4.0e-5)],
        spot=SPOT,
        now_s=T0,
    )
    assert doubled["net_gex"] == pytest.approx(2.0 * base["net_gex"])


# ------------------------------------------------------------------- spot
def test_spot_defaults_to_median_underlying_price():
    rows = [
        _row(55_000.0, True, 10.0, 10.0, underlying_price=49_900.0),
        _row(54_000.0, True, 10.0, 10.0, underlying_price=50_100.0),
        _row(45_000.0, False, 10.0, 10.0, underlying_price=50_000.0),
    ]
    result = compute_gex(rows, now_s=T0)
    assert result["spot"] == pytest.approx(50_000.0)
    explicit = compute_gex(rows, spot=51_000.0, now_s=T0)
    assert explicit["spot"] == pytest.approx(51_000.0)


# ------------------------------------------------------------------- ladder
def test_flip_from_ladder_interpolates_nearest_crossing():
    # Cumulative: 45000 -> -250, 55000 -> -250 + 2250 = 2000
    # -> crossing at 45000 + 10000 * 250 / 2250.
    profile = {45_000.0: -250.0, 55_000.0: 2_250.0}
    expected = 45_000.0 + 10_000.0 * (250.0 / 2_250.0)
    assert flip_from_ladder(profile, 50_000.0) == pytest.approx(expected)
    assert flip_from_ladder(profile, 60_000.0) == pytest.approx(expected)


def test_flip_from_ladder_picks_crossing_nearest_spot():
    # Crossings at 11_000 (near 12_000) and 31_200 (near 30_000).
    profile = {10_000.0: -1.0, 12_000.0: 2.0, 30_000.0: 2.0, 32_000.0: -5.0}
    assert flip_from_ladder(profile, 12_000.0) == pytest.approx(11_000.0)
    assert flip_from_ladder(profile, 30_000.0) == pytest.approx(31_200.0)


def test_flip_from_ladder_returns_none_without_sign_change():
    assert flip_from_ladder({45_000.0: 10.0, 55_000.0: 20.0}, 50_000.0) is None
    assert flip_from_ladder({45_000.0: 10.0}, 50_000.0) is None
    assert flip_from_ladder({}, 50_000.0) is None
    assert flip_from_ladder({45_000.0: 0.0, 55_000.0: 0.0}, 50_000.0) is None


def test_flip_from_ladder_ignores_tiny_crossings():
    # The crossing value at 55_000 is below the CROSSING_EPS * scale threshold.
    assert flip_from_ladder({45_000.0: -1.0, 55_000.0: 1.00005}, 50_000.0) is None
    assert flip_from_ladder({45_000.0: -1.0, 55_000.0: 1.001}, 50_000.0) is not None


# ------------------------------------------------------------- repriced curve
def test_repriced_curve_grid_and_positive_gamma_peak():
    rows = [_row(50_000.0, True, 100.0, 10.0, iv=0.6)]
    contracts = [
        {
            "strike": 50_000.0,
            "is_call": True,
            "sign": 1.0,
            "gamma": 0.0,
            "iv": 0.6,
            "oi": 100.0,
            "multiplier": MULT,
            "t_years": 10.0 / 365.0,
            "expiration_time": T0 + 10 * 86_400,
            "dte_days": 10.0,
        }
    ]
    grid, curve = repriced_curve(contracts, SPOT, step=0.0005, steps=10)
    assert len(grid) == 21
    assert grid[0] == pytest.approx(SPOT * 0.995)
    assert grid[-1] == pytest.approx(SPOT * 1.005)
    assert np.all(curve > 0)

    # On the full grid the positive-gamma bell peaks near the money
    # (K * exp(0.5 * sigma^2 * T), a few tenths of a percent above spot).
    wide_grid, wide_curve = repriced_curve(contracts, SPOT, step=0.0005, steps=500)
    peak = wide_grid[int(np.argmax(wide_curve))]
    expected_peak = 50_000.0 * math.exp(0.5 * 0.6**2 * 10.0 / 365.0)
    assert peak == pytest.approx(expected_peak, rel=0.002)
    assert wide_curve[int(np.argmax(wide_curve))] == pytest.approx(wide_curve.max())


def test_repriced_curve_skips_contracts_without_iv():
    contracts = [
        {
            "strike": 50_000.0,
            "is_call": True,
            "sign": 1.0,
            "iv": None,
            "oi": 100.0,
            "multiplier": MULT,
            "t_years": 0.1,
        }
    ]
    _grid, curve = repriced_curve(contracts, SPOT, steps=5)
    assert np.all(curve == 0.0)


def test_flip_from_curve_interpolates_and_handles_edge_cases():
    grid = np.array([1.0, 2.0, 3.0, 4.0])
    assert flip_from_curve(grid, np.array([1.0, 1.0, -1.0, -1.0]), 3.0) == pytest.approx(2.5)
    assert flip_from_curve(grid, np.array([1.0, 1.0, -1.0, -1.0]), 1.0) == pytest.approx(2.5)
    assert flip_from_curve(grid, np.array([1.0, 1.0, 1.0, 1.0]), 2.5) is None
    assert flip_from_curve(grid, np.zeros(4), 2.5) is None
    assert flip_from_curve(np.array([1.0]), np.array([1.0]), 1.0) is None
    # Crossing where one side is below the epsilon threshold is ignored.
    assert flip_from_curve(grid, np.array([1.0, 1e-6, -1.0, -1.0]), 3.0) is None


# -------------------------------------------------------------- compute_gex
def test_compute_gex_available_shape_and_disclaimer():
    rows = [_row(55_000.0, True, 100.0, 10.0), _row(45_000.0, False, 100.0, 10.0)]
    result = compute_gex(rows, spot=SPOT, now_s=T0)
    assert result["available"] is True
    assert result["source"] == "gate_options"
    assert result["disclaimer"] == GAMMA_DISCLAIMER
    assert result["dealer_assumption"] == DEALER_ASSUMPTION_NOTE
    assert DEALER_ASSUMPTION_NOTE in result["notes"]
    assert any("GEX" in note for note in result["notes"])
    assert result["stats"]["contracts_total"] == 2
    assert result["stats"]["contracts_used"] == 2
    assert result["stats"]["oi_contracts"] == pytest.approx(200.0)
    assert result["stats"]["strikes"] == 2
    assert result["profile"] and len(result["profile"]) == 2
    assert result["top_strikes"]
    assert result["expiries"]
    assert result["units"].startswith("USD gamma")


def test_compute_gex_is_deterministic():
    rows = [_row(55_000.0, True, 100.0, 10.0), _row(45_000.0, False, 100.0, 10.0)]
    first = compute_gex(rows, spot=SPOT, now_s=T0)
    second = compute_gex(rows, spot=SPOT, now_s=T0)
    assert first == second


def test_profile_groups_contracts_by_strike_with_near_column():
    rows = [
        _row(55_000.0, True, 100.0, 10.0, gamma=4.0e-5),
        _row(55_000.0, True, 50.0, 60.0, gamma=4.0e-5),
        _row(55_000.0, False, 25.0, 10.0, gamma=4.0e-5),
        _row(45_000.0, False, 10.0, 10.0, gamma=4.0e-5),
    ]
    result = compute_gex(rows, spot=SPOT, now_s=T0)
    profile = {row["strike"]: row for row in result["profile"]}
    assert sorted(profile) == [45_000.0, 55_000.0]
    high = profile[55_000.0]
    assert high["call_oi"] == pytest.approx(150.0)
    assert high["put_oi"] == pytest.approx(25.0)
    assert high["net_gex"] == pytest.approx(high["call_gex"] + high["put_gex"])
    # The 60-day contract is outside the near-term window (only the 10-day one
    # is inside, so the two-nearest fallback kicks in and pulls it back in).
    assert high["near_net"] <= high["net_gex"]
    assert profile[45_000.0]["near_net"] == pytest.approx(profile[45_000.0]["net_gex"])


def test_near_column_excludes_far_contracts_when_window_is_full():
    rows = [
        _row(55_000.0, True, 100.0, 5.0, gamma=4.0e-5),
        _row(55_000.0, True, 100.0, 10.0, gamma=4.0e-5),
        _row(55_000.0, True, 50.0, 60.0, gamma=4.0e-5),
        _row(45_000.0, False, 10.0, 5.0, gamma=4.0e-5),
    ]
    result = compute_gex(rows, spot=SPOT, now_s=T0)
    assert result["near_term"]["fallback"] is False
    profile = {row["strike"]: row for row in result["profile"]}
    high = profile[55_000.0]
    assert high["near_net"] < high["net_gex"]


def test_near_term_filter_uses_expiry_window_and_falls_back():
    rows = [
        _row(55_000.0, True, 100.0, 10.0),
        _row(45_000.0, False, 100.0, 10.0),
        _row(55_000.0, True, 50.0, 60.0),
        _row(45_000.0, False, 50.0, 60.0),
    ]
    result = compute_gex(rows, spot=SPOT, now_s=T0)
    near = result["near_term"]
    # Only one expiry (10 days) is inside 30 days -> fall back to the two nearest.
    assert near["fallback"] is True
    assert near["expiries"] == 2
    assert result["stats"]["contracts_near"] == 4
    assert result["net_gex_near"] == pytest.approx(result["net_gex"])

    far_rows = [_row(55_000.0, True, 100.0, 60.0), _row(45_000.0, False, 100.0, 90.0)]
    far = compute_gex(far_rows, spot=SPOT, now_s=T0)
    assert far["near_term"]["fallback"] is True
    assert far["near_term"]["expiries"] == 2
    assert far["near_term"]["expiration_times"] == [
        int(T0 + 60 * 86_400),
        int(T0 + 90 * 86_400),
    ]


def test_gamma_flip_regime_and_primary_method():
    rows = [_row(55_000.0, True, 100.0, 10.0), _row(45_000.0, False, 100.0, 10.0)]
    result = compute_gex(rows, spot=SPOT, now_s=T0)
    flip = result["flip"]
    assert flip["ladder"] is not None
    assert flip["repriced"] is not None
    assert flip["primary"] == flip["repriced"]
    assert flip["method"] == "repriced"
    expected_regime = "positive" if SPOT > flip["primary"] else "negative" if SPOT < flip["primary"] else "at_flip"
    assert flip["regime"] == expected_regime


def test_primary_falls_back_to_ladder_when_repriced_has_no_crossing():
    rows = [
        _row(55_000.0, True, 100.0, 60.0),
        _row(45_000.0, False, 100.0, 90.0),
    ]
    result = compute_gex(rows, spot=SPOT, now_s=T0)
    assert result["flip"]["repriced"] is None
    assert result["flip"]["ladder"] is not None
    assert result["flip"]["primary"] == result["flip"]["ladder"]
    assert result["flip"]["method"] == "ladder"


def test_flip_unknown_when_no_crossing_anywhere():
    rows = [_row(55_000.0, True, 100.0, 10.0, gamma=4.0e-5)]
    result = compute_gex(rows, spot=SPOT, now_s=T0)
    assert result["flip"]["primary"] is None
    assert result["flip"]["regime"] == "unknown"
    assert result["flip"]["method"] == "none"
    assert any("未找到" in note for note in result["notes"])


def test_gamma_pin_is_largest_near_term_strike():
    rows = [
        _row(55_000.0, True, 10.0, 10.0, gamma=4.0e-5),
        _row(52_000.0, True, 500.0, 10.0, gamma=4.0e-5),
        _row(45_000.0, False, 100.0, 10.0, gamma=4.0e-5),
    ]
    result = compute_gex(rows, spot=SPOT, now_s=T0)
    assert result["gamma_pin"] == 52_000.0


def test_top_strikes_sorted_by_absolute_net_gex():
    rows = [
        _row(55_000.0, True, 10.0, 10.0, gamma=4.0e-5),
        _row(52_000.0, True, 500.0, 10.0, gamma=4.0e-5),
        _row(45_000.0, False, 200.0, 10.0, gamma=4.0e-5),
    ]
    result = compute_gex(rows, spot=SPOT, now_s=T0)
    nets = [abs(row["net_gex"]) for row in result["top_strikes"]]
    assert nets == sorted(nets, reverse=True)
    assert result["top_strikes"][0]["strike"] == 52_000.0
    assert len(result["top_strikes"]) == 3


def test_flip_by_depth_reports_one_two_three_expiries():
    rows = [
        _row(55_000.0, True, 100.0, 10.0),
        _row(45_000.0, False, 100.0, 10.0),
        _row(55_000.0, True, 50.0, 20.0),
        _row(45_000.0, False, 50.0, 20.0),
        _row(55_000.0, True, 25.0, 30.0),
        _row(45_000.0, False, 25.0, 30.0),
    ]
    result = compute_gex(rows, spot=SPOT, now_s=T0)
    depths = [row["expiries"] for row in result["flip_by_depth"]]
    assert depths == [1, 2, 3]
    assert result["flip_by_depth"][0]["dte_days"] == pytest.approx(10.0)
    assert result["flip_by_depth"][-1]["dte_days"] == pytest.approx(30.0)


def test_zero_oi_expired_and_invalid_rows_are_skipped():
    rows = [
        _row(55_000.0, True, 0.0, 10.0),
        _row(55_000.0, True, 10.0, 10.0, expiry=T0 - 100.0),
        _row(55_000.0, True, 10.0, 10.0, multiplier=0.0),
        _row(55_000.0, True, 10.0, 10.0, gamma=-0.1),
        {"strike": None, "is_call": True, "expiration_time": T0 + 10, "gamma": 0.1, "position_size": 1, "multiplier": 0.01},
        _row(45_000.0, False, 10.0, 10.0, gamma=4.0e-5),
    ]
    result = compute_gex(rows, spot=SPOT, now_s=T0)
    assert result["available"] is True
    assert result["stats"]["skipped"] == {
        "zero_oi": 1,
        "invalid": 2,
        "expired": 1,
        "missing_multiplier": 1,
    }
    assert result["stats"]["contracts_total"] == 6
    assert result["stats"]["contracts_used"] == 1


def test_empty_chain_is_unavailable_with_reason():
    result = compute_gex([], now_s=T0)
    assert result["available"] is False
    assert result["reason"]
    assert result["gamma_sign"] == "unknown"
    assert result["flip"]["regime"] == "unknown"
    assert result["profile"] == []


def test_missing_spot_makes_chain_unavailable():
    rows = [_row(55_000.0, True, 10.0, 10.0, underlying_price=0.0)]
    result = compute_gex(rows, now_s=T0)
    assert result["available"] is False


def test_compute_gex_from_payload_uses_index_price_and_underlying():
    payload = {
        "underlying": "BTC_USDT",
        "index_price": 50_000.0,
        "rows": [_row(55_000.0, True, 100.0, 10.0), _row(45_000.0, False, 100.0, 10.0)],
    }
    result = compute_gex_from_payload(payload, now_s=T0)
    assert result["available"] is True
    assert result["underlying"] == "BTC_USDT"
    assert result["spot"] == pytest.approx(50_000.0)


def test_compute_gex_from_payload_handles_empty_payload():
    result = compute_gex_from_payload({}, now_s=T0)
    assert result["available"] is False
    assert result["underlying"] is None
