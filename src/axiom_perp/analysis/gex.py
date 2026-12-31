"""Dealer gamma exposure (GEX) from an option chain - a **risk context**, not alpha.

Input is a list of option rows with the fields Gate's public option chain
provides (see :mod:`axiom_perp.data.gate_micro`): ``strike``, ``is_call``,
``expiration_time`` (unix seconds), ``gamma``, ``position_size`` (market-wide
one-sided open interest in contracts), ``multiplier`` (underlying per
contract), ``mark_iv`` and ``underlying_price``.

Units (verified numerically against Black-Scholes with r = 0 on 2026-12-31)
----------------------------------------------------------------------------
Gate's ``gamma`` is the raw BS gamma per **1 unit of underlying**
(``d2V/dS2``); the ratio of reported to recomputed gamma has a median of 0.97.
It is not ``S * d2V/dS2``, so it must not be divided by spot.

- ``gex_per_dollar = sign * gamma * OI_contracts * multiplier * S``
  (USD of delta change per 1 USD move of the underlying)
- ``gex_per_1pct   = gex_per_dollar * S * 0.01``
  (USD of delta change per 1 % move - the magnitude dealers quote)

``sign = +1`` for calls and ``-1`` for puts: the standard "dealers are short
customer calls / long customer puts" heuristic.  It is an assumption, not the
real market-maker book, and GEX only describes the volatility structure
(positive gamma dampens, negative gamma amplifies moves).  It is **never** a
directional long/short signal.

Two gamma-flip definitions are reported because they disagree by design:

- ``ladder``: walk strikes ascending, accumulate the net GEX, linearly
  interpolate the zero crossing nearest to spot (simple and deterministic).
- ``repriced``: re-price the whole chain on a grid ``S * (1 + step * k)``
  with sticky-strike IV (gammagrid-style), using the BS gamma at each grid
  price, and take the sign change nearest to spot.

``None`` is returned whenever no sign change exists within the grid.
"""

from __future__ import annotations

import math
from typing import Any, Iterable

import numpy as np

from ..utils import round_or_none, safe_div

SQRT_2PI = math.sqrt(2.0 * math.pi)
DEFAULT_NEAR_DAYS = 30.0
GRID_STEP = 0.0005
GRID_SPAN = 0.25
GRID_STEPS = int(round(GRID_SPAN / GRID_STEP))  # 500 -> +/-25 %
CROSSING_EPS = 1e-4  # sign changes must clear 0.01 % of the curve's peak magnitude

GAMMA_DISCLAIMER = (
    "正 Gamma 只影响波动率结构（做市商对冲抑制波动），负 Gamma 放大波动；"
    "它不产生方向性 alpha，仅作为仓位与止盈节奏的风控上下文。"
)
DEALER_ASSUMPTION_NOTE = (
    "做市商方向采用通用启发式（客户买入 call / 卖出 put，做市商反向持有），"
    "并非交易所真实做市商持仓。"
)


def _as_float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(result):
        return None
    return result


def norm_cdf(x: float) -> float:
    """Standard normal CDF."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_gamma(spot: float, strike: float, iv: float, t_years: float) -> float:
    """Raw Black-Scholes gamma per 1 unit of underlying (r = 0, q = 0)."""
    if spot <= 0 or strike <= 0 or iv <= 0 or t_years <= 0:
        return 0.0
    vol_sqrt_t = iv * math.sqrt(t_years)
    d1 = (math.log(spot / strike) + 0.5 * iv * iv * t_years) / vol_sqrt_t
    return math.exp(-0.5 * d1 * d1) / (spot * vol_sqrt_t * SQRT_2PI)


def _prepare_contracts(
    rows: Iterable[dict[str, Any]],
    *,
    now_s: float,
    near_days: float,
    spot: float | None,
) -> tuple[list[dict[str, Any]], dict[str, int], float]:
    """Filter and normalise option rows; returns (contracts, skip counters, spot)."""
    contracts: list[dict[str, Any]] = []
    skipped = {"zero_oi": 0, "invalid": 0, "expired": 0, "missing_multiplier": 0}
    underlying_prices: list[float] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        price = _as_float(row.get("underlying_price"))
        if price and price > 0:
            underlying_prices.append(price)
        strike = _as_float(row.get("strike"))
        gamma = _as_float(row.get("gamma"))
        iv = _as_float(row.get("mark_iv"))
        multiplier = _as_float(row.get("multiplier"))
        expiry = _as_float(row.get("expiration_time"))
        try:
            oi = float(row.get("position_size", 0) or 0)
        except (TypeError, ValueError):
            oi = 0.0
        is_call = row.get("is_call")
        if strike is None or strike <= 0 or gamma is None or expiry is None or not isinstance(is_call, bool):
            skipped["invalid"] += 1
            continue
        if not math.isfinite(oi) or oi <= 0:
            skipped["zero_oi"] += 1
            continue
        if multiplier is None or multiplier <= 0:
            skipped["missing_multiplier"] += 1
            continue
        dte = (expiry - now_s) / 86_400.0
        if dte <= 0:
            skipped["expired"] += 1
            continue
        if gamma <= 0:
            skipped["invalid"] += 1
            continue
        contracts.append(
            {
                "name": row.get("name"),
                "strike": strike,
                "is_call": is_call,
                "sign": 1.0 if is_call else -1.0,
                "expiration_time": expiry,
                "dte_days": dte,
                "gamma": gamma,
                "iv": iv if iv is not None and iv > 0 else None,
                "oi": oi,
                "multiplier": multiplier,
                "t_years": dte / 365.0,
            }
        )
    if spot is None or spot <= 0:
        spot = float(np.median(underlying_prices)) if underlying_prices else 0.0
    return contracts, skipped, float(spot or 0.0)


def _static_gex(contracts: list[dict[str, Any]], spot: float) -> list[dict[str, Any]]:
    """Per-contract dollar gamma per $1 and per 1 % move at the current spot."""
    result: list[dict[str, Any]] = []
    for contract in contracts:
        per_dollar = contract["sign"] * contract["gamma"] * contract["oi"] * contract["multiplier"] * spot
        result.append(
            {
                **contract,
                "gex_per_dollar": per_dollar,
                "gex_per_1pct": per_dollar * spot * 0.01,
            }
        )
    return result


def flip_from_ladder(profile: dict[float, float], spot: float) -> float | None:
    """Zero crossing of the cumulative-by-strike GEX ladder nearest to ``spot``."""
    strikes = sorted(profile)
    if len(strikes) < 2:
        return None
    cumulative = 0.0
    values: list[tuple[float, float]] = []
    for strike in strikes:
        cumulative += profile[strike]
        values.append((strike, cumulative))
    # ``values`` is the running sum: the cumulative ladder is monotone while
    # strikes are all above or below spot, so its largest swing is a natural
    # scale for the "tiny crossing" guard.
    scale = max((abs(value) for _strike, value in values), default=0.0)
    if scale <= 0:
        return None
    eps = CROSSING_EPS * scale

    crossings: list[float] = []
    previous_strike, previous_value = values[0]
    for strike, value in values[1:]:
        if previous_value * value < 0 and min(abs(previous_value), abs(value)) > eps:
            ratio = -previous_value / (value - previous_value)
            crossings.append(previous_strike + (strike - previous_strike) * ratio)
        previous_strike, previous_value = strike, value
    if not crossings:
        return None
    return min(crossings, key=lambda level: abs(level - spot))


def repriced_curve(
    contracts: list[dict[str, Any]],
    spot: float,
    *,
    step: float = GRID_STEP,
    steps: int = GRID_STEPS,
) -> tuple[np.ndarray, np.ndarray]:
    """Total GEX (USD per 1 % move) on a sticky-strike grid around ``spot``.

    Each contract keeps its strike, open interest, multiplier and implied
    volatility; only the underlying price moves, so the BS gamma is
    recomputed at every grid point.  Contracts without a valid IV are left
    out of the curve (they still count in the static profile).
    """
    grid = spot * (1.0 + step * np.arange(-steps, steps + 1, dtype="float64"))
    curve = np.zeros_like(grid)
    for contract in contracts:
        iv = contract["iv"]
        t_years = contract["t_years"]
        if iv is None or t_years <= 0 or iv <= 0:
            continue
        vol_sqrt_t = iv * math.sqrt(t_years)
        d1 = (np.log(grid / contract["strike"]) + 0.5 * iv * iv * t_years) / vol_sqrt_t
        gamma = np.exp(-0.5 * d1 * d1) / (grid * vol_sqrt_t * SQRT_2PI)
        # Dollar gamma per 1 % move: ``sign * gamma(S) * OI * multiplier * S^2 * 0.01``.
        # With sticky-strike IV the BS gamma peaks at K*exp(0.5*sigma^2*T) (just
        # above the strike for an OTM-ish IV), so the call-only curve is a bell
        # around the money; sign changes come from call/put mixes.
        per_dollar = contract["sign"] * gamma * contract["oi"] * contract["multiplier"] * grid
        curve += per_dollar * grid * 0.01
    return grid, curve


def flip_from_curve(grid: np.ndarray, curve: np.ndarray, spot: float) -> float | None:
    """Sign change of ``curve`` nearest to ``spot`` (linear interpolation)."""
    if len(grid) < 2 or len(curve) < 2:
        return None
    scale = float(np.max(np.abs(curve)))
    if not math.isfinite(scale) or scale <= 0:
        return None
    eps = CROSSING_EPS * scale
    crossings: list[float] = []
    for index in range(len(grid) - 1):
        a = float(curve[index])
        b = float(curve[index + 1])
        if a * b < 0 and min(abs(a), abs(b)) > eps:
            ratio = -a / (b - a)
            crossings.append(float(grid[index] + (grid[index + 1] - grid[index]) * ratio))
    if not crossings:
        return None
    return min(crossings, key=lambda level: abs(level - spot))


def _strike_profile(
    enriched: list[dict[str, Any]],
    near_contracts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Aggregate GEX by strike, ascending (all expiries + near-term columns)."""
    buckets: dict[float, dict[str, Any]] = {}
    for contract in enriched:
        bucket = buckets.setdefault(
            contract["strike"],
            {
                "strike": contract["strike"],
                "net_gex": 0.0,
                "call_gex": 0.0,
                "put_gex": 0.0,
                "near_net": 0.0,
                "call_oi": 0.0,
                "put_oi": 0.0,
            },
        )
        bucket["net_gex"] += contract["gex_per_1pct"]
        if contract["is_call"]:
            bucket["call_gex"] += contract["gex_per_1pct"]
            bucket["call_oi"] += contract["oi"]
        else:
            bucket["put_gex"] += contract["gex_per_1pct"]
            bucket["put_oi"] += contract["oi"]
    for contract in near_contracts:
        bucket = buckets.get(contract["strike"])
        if bucket is not None:
            bucket["near_net"] += contract["gex_per_1pct"]
    return [
        {
            "strike": round(row["strike"], 6),
            "net_gex": round(row["net_gex"], 2),
            "call_gex": round(row["call_gex"], 2),
            "put_gex": round(row["put_gex"], 2),
            "near_net": round(row["near_net"], 2),
            "call_oi": round(row["call_oi"], 2),
            "put_oi": round(row["put_oi"], 2),
        }
        for row in sorted(buckets.values(), key=lambda item: item["strike"])
    ]


def _flip_block(
    contracts: list[dict[str, Any]],
    spot: float,
    *,
    step: float,
    steps: int,
) -> dict[str, float | None]:
    # Duplicate strikes across expiries: sum instead of overwrite.
    ladder_profile: dict[float, float] = {}
    for contract in contracts:
        ladder_profile[contract["strike"]] = (
            ladder_profile.get(contract["strike"], 0.0) + contract["gex_per_dollar"]
        )
    grid, curve = repriced_curve(contracts, spot, step=step, steps=steps)
    return {
        "ladder": flip_from_ladder(ladder_profile, spot),
        "repriced": flip_from_curve(grid, curve, spot),
    }


def compute_gex(
    rows: Iterable[dict[str, Any]],
    *,
    spot: float | None = None,
    now_s: float,
    near_days: float = DEFAULT_NEAR_DAYS,
    grid_step: float = GRID_STEP,
    grid_span: float = GRID_SPAN,
    top_strikes: int = 10,
) -> dict[str, Any]:
    """Compute the GEX snapshot for one option chain.

    ``now_s`` is passed in (never read from the clock) so results are
    deterministic for a given chain and timestamp.
    """
    row_list = list(rows or [])
    contracts, skipped, resolved_spot = _prepare_contracts(
        row_list, now_s=float(now_s), near_days=float(near_days), spot=spot
    )
    base: dict[str, Any] = {
        "available": False,
        "source": "gate_options",
        "spot": round_or_none(resolved_spot, 4) or 0.0,
        "as_of": int(now_s),
        "near_days": float(near_days),
        "reason": None,
        "notes": [],
        "skipped": skipped,
        "flip": {
            "ladder": None,
            "repriced": None,
            "near_ladder": None,
            "near_repriced": None,
            "primary": None,
            "regime": "unknown",
        },
        "gamma_sign": "unknown",
        "profile": [],
        "top_strikes": [],
        "expiries": [],
        "flip_by_depth": [],
        "disclaimer": GAMMA_DISCLAIMER,
        "dealer_assumption": DEALER_ASSUMPTION_NOTE,
    }
    if not contracts or resolved_spot <= 0:
        base["reason"] = "期权链没有可用的持仓与 Gamma 数据。"
        return base

    enriched = _static_gex(contracts, resolved_spot)

    # Near-term set: expiries within ``near_days``; if fewer than two distinct
    # expiries qualify, fall back to the two nearest expiries.
    distinct = sorted({contract["expiration_time"] for contract in contracts})
    near_expiries = [expiry for expiry in distinct if (expiry - float(now_s)) / 86_400.0 <= float(near_days)]
    near_fallback = False
    if len(near_expiries) < 2:
        # Too few expiries inside the window: fall back to the two nearest
        # expiries so the near-term card is never empty.
        near_expiries = distinct[:2]
        near_fallback = True
    near_set = {float(expiry) for expiry in near_expiries}
    near_contracts = [contract for contract in enriched if contract["expiration_time"] in near_set]

    steps = max(10, int(round(float(grid_span) / float(grid_step))))
    all_flips = _flip_block(enriched, resolved_spot, step=grid_step, steps=steps)
    near_flips = _flip_block(near_contracts, resolved_spot, step=grid_step, steps=steps)

    primary = near_flips["repriced"] if near_flips["repriced"] is not None else near_flips["ladder"]
    method = "repriced" if near_flips["repriced"] is not None else (
        "ladder" if near_flips["ladder"] is not None else "none"
    )
    if primary is None:
        primary = all_flips["repriced"] if all_flips["repriced"] is not None else all_flips["ladder"]
        method = "repriced_all" if all_flips["repriced"] is not None else (
            "ladder_all" if all_flips["ladder"] is not None else "none"
        )
    if primary is None:
        regime = "unknown"
    elif resolved_spot > primary:
        regime = "positive"
    elif resolved_spot < primary:
        regime = "negative"
    else:
        regime = "at_flip"

    net_gex = sum(contract["gex_per_1pct"] for contract in enriched)
    call_gex = sum(contract["gex_per_1pct"] for contract in enriched if contract["is_call"])
    put_gex = sum(contract["gex_per_1pct"] for contract in enriched if not contract["is_call"])
    net_near = sum(contract["gex_per_1pct"] for contract in near_contracts)
    call_near = sum(contract["gex_per_1pct"] for contract in near_contracts if contract["is_call"])
    put_near = sum(contract["gex_per_1pct"] for contract in near_contracts if not contract["is_call"])
    net_gex_dollar = sum(contract["gex_per_dollar"] for contract in enriched)
    net_near_dollar = sum(contract["gex_per_dollar"] for contract in near_contracts)

    gamma_sign = "positive" if net_gex > 0 else "negative" if net_gex < 0 else "neutral"
    near_gamma_sign = "positive" if net_near > 0 else "negative" if net_near < 0 else "neutral"

    # Full strike profile (ascending) for the chart; top strikes by |net| GEX.
    full_profile = _strike_profile(enriched, near_contracts)
    ranked = sorted(full_profile, key=lambda row: abs(row["net_gex"]), reverse=True)
    top_rows = [
        {
            "strike": row["strike"],
            "net_gex": row["net_gex"],
            "near_net": row["near_net"],
            "call_oi": row["call_oi"],
            "put_oi": row["put_oi"],
        }
        for row in ranked[: max(1, int(top_strikes))]
    ]

    # Gamma pin candidate: strike with the largest |net| GEX in the near-term set.
    pin_candidates = [row for row in full_profile if row["near_net"] != 0.0]
    gamma_pin = (
        max(pin_candidates, key=lambda row: abs(row["near_net"]))["strike"] if pin_candidates else None
    )

    # Per-expiry breakdown.
    expiry_rows: list[dict[str, Any]] = []
    for expiry in distinct:
        members = [contract for contract in enriched if contract["expiration_time"] == expiry]
        dte = (expiry - float(now_s)) / 86_400.0
        expiry_rows.append(
            {
                "expiration_time": int(expiry),
                "dte_days": round(dte, 3),
                "net_gex": round(sum(contract["gex_per_1pct"] for contract in members), 2),
                "net_gex_per_dollar": round(sum(contract["gex_per_dollar"] for contract in members), 2),
                "oi_contracts": round(sum(contract["oi"] for contract in members), 2),
                "contracts": len(members),
                "in_near_term": expiry in near_set,
            }
        )

    # Flip by depth: nearest 1, 2, 3 expiries.
    flip_by_depth: list[dict[str, Any]] = []
    for depth in (1, 2, 3):
        selected = distinct[:depth]
        if len(selected) < depth:
            break
        members = [contract for contract in enriched if contract["expiration_time"] in set(selected)]
        flips = _flip_block(members, resolved_spot, step=grid_step, steps=steps)
        flip_by_depth.append(
            {
                "expiries": depth,
                "dte_days": round((selected[-1] - float(now_s)) / 86_400.0, 3),
                "ladder": round_or_none(flips["ladder"], 4),
                "repriced": round_or_none(flips["repriced"], 4),
                "net_gex": round(sum(contract["gex_per_1pct"] for contract in members), 2),
            }
        )

    oi_contracts = sum(contract["oi"] for contract in enriched)
    result = {
        "available": True,
        "source": "gate_options",
        "spot": round(resolved_spot, 6),
        "as_of": int(now_s),
        "near_days": float(near_days),
        "reason": None,
        "units": "USD gamma per 1% underlying move (net_gex) and per $1 move (net_gex_per_dollar)",
        "net_gex": round(net_gex, 2),
        "net_gex_per_dollar": round(net_gex_dollar, 2),
        "call_gex": round(call_gex, 2),
        "put_gex": round(put_gex, 2),
        "net_gex_near": round(net_near, 2),
        "net_gex_per_dollar_near": round(net_near_dollar, 2),
        "call_gex_near": round(call_near, 2),
        "put_gex_near": round(put_near, 2),
        "gamma_sign": gamma_sign,
        "near_gamma_sign": near_gamma_sign,
        "near_term": {
            "days": float(near_days),
            "fallback": near_fallback,
            "expiries": len(near_expiries),
            "expiration_times": [int(expiry) for expiry in near_expiries],
            "net_gex": round(net_near, 2),
            "net_gex_per_dollar": round(net_near_dollar, 2),
            "gamma_sign": near_gamma_sign,
            "contracts": len(near_contracts),
        },
        "flip": {
            "ladder": round_or_none(all_flips["ladder"], 4),
            "repriced": round_or_none(all_flips["repriced"], 4),
            "near_ladder": round_or_none(near_flips["ladder"], 4),
            "near_repriced": round_or_none(near_flips["repriced"], 4),
            "primary": round_or_none(primary, 4),
            "regime": regime,
            "method": method,
        },
        "gamma_pin": round_or_none(gamma_pin, 4),
        "top_strikes": top_rows,
        "profile": full_profile,
        "expiries": expiry_rows,
        "flip_by_depth": flip_by_depth,
        "stats": {
            "contracts_total": len(row_list),
            "contracts_used": len(enriched),
            "contracts_near": len(near_contracts),
            "oi_contracts": round(oi_contracts, 2),
            "strikes": len(full_profile),
            "skipped": skipped,
        },
        "disclaimer": GAMMA_DISCLAIMER,
        "dealer_assumption": DEALER_ASSUMPTION_NOTE,
    }
    result["notes"] = _notes(result)
    return result


def _notes(result: dict[str, Any]) -> list[str]:
    notes: list[str] = []
    spot = float(result.get("spot") or 0.0)
    net = float(result.get("net_gex") or 0.0)
    near = result.get("near_term") or {}
    flip = result.get("flip") or {}
    if net:
        side = "正" if net > 0 else "负"
        notes.append(
            f"全期限净 GEX {net:,.0f} 美元/1%（{side} Gamma），call {result.get('call_gex', 0):,.0f} / put {result.get('put_gex', 0):,.0f}。"
        )
    if near.get("expiries"):
        near_net = float(near.get("net_gex") or 0.0)
        notes.append(
            f"近月（≤{near.get('days', 30):.0f} 天，{near.get('expiries')} 个到期日）净 GEX {near_net:,.0f} 美元/1%，"
            f"{'正' if near_net >= 0 else '负'} Gamma 结构。"
        )
    regime = flip.get("regime")
    primary = flip.get("primary")
    if primary is not None and spot:
        label = {"positive": "正 Gamma 区（对冲抑制波动）", "negative": "负 Gamma 区（对冲放大波动）", "at_flip": "位于翻转位附近"}.get(
            str(regime), "翻转位"
        )
        notes.append(
            f"Gamma 翻转位 {primary:,.2f}（重定价 {flip.get('repriced') if flip.get('repriced') is not None else '—'}，"
            f"阶梯近似 {flip.get('ladder') if flip.get('ladder') is not None else '—'}），现价 {spot:,.2f} 处于{label}。"
        )
    else:
        notes.append("在 ±25% 重定价网格内未找到 Gamma 翻转位（曲线未过零）。")
    pin = result.get("gamma_pin")
    if pin:
        notes.append(f"近月 |GEX| 最大行权价 {pin:,.2f}（gamma pin 候选，价格易在其附近停留）。")
    notes.append(DEALER_ASSUMPTION_NOTE)
    return notes


def compute_gex_from_payload(payload: dict[str, Any], *, now_s: float, near_days: float = DEFAULT_NEAR_DAYS) -> dict[str, Any]:
    """Convenience wrapper around a ``GateMicrostructureClient.option_chain`` payload."""
    rows = payload.get("rows") if isinstance(payload, dict) else None
    spot = _as_float(payload.get("index_price")) if isinstance(payload, dict) else None
    result = compute_gex(rows or [], spot=spot, now_s=now_s, near_days=near_days)
    result["underlying"] = payload.get("underlying") if isinstance(payload, dict) else None
    return result
