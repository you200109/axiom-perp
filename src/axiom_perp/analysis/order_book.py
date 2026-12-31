"""Order-book depth analytics: spread, band imbalance, liquidity walls and add/cancel monitoring.

The module is pure and deterministic: it never fetches data.  Callers hand in
raw levels (Gate reports ``size`` in contracts, so ``multiplier`` - the base
coin per contract - converts everything to base units and USD notional).

All outputs are derived from the snapshot alone; :class:`OrderBookMonitor`
compares consecutive snapshots only, so the analytics are causal by
construction (a snapshot never looks at future books).
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from ..utils import round_or_none, safe_div

DEFAULT_BANDS_BPS = (5.0, 10.0, 25.0, 50.0)
BIAS_THRESHOLD = 0.15


def _median(values: Sequence[float]) -> float:
    ordered = sorted(values)
    count = len(ordered)
    if count == 0:
        return 0.0
    middle = count // 2
    if count % 2:
        return float(ordered[middle])
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def _as_price_size(item: Any) -> tuple[float, float] | None:
    """Accept ``(price, size)`` pairs or Gate-style ``{"p": .., "s": ..}`` dicts."""
    if isinstance(item, dict):
        price = item.get("price", item.get("p"))
        size = item.get("size", item.get("s"))
    elif isinstance(item, (tuple, list)) and len(item) >= 2:
        price, size = item[0], item[1]
    else:
        return None
    try:
        return float(price), float(size)
    except (TypeError, ValueError):
        return None


def _levels(raw: Iterable[Any] | None, multiplier: float, *, descending: bool) -> list[dict[str, float]]:
    parsed: list[dict[str, float]] = []
    for item in raw or []:
        pair = _as_price_size(item)
        if pair is None:
            continue
        price, size = pair
        if not math.isfinite(price) or not math.isfinite(size) or price <= 0 or size <= 0:
            continue
        base = size * multiplier
        parsed.append(
            {
                "price": price,
                "contracts": size,
                "size": base,
                "notional": base * price,
            }
        )
    parsed.sort(key=lambda level: level["price"], reverse=descending)
    return parsed


def _curve(levels: list[dict[str, float]], mid: float, max_points: int) -> list[dict[str, float]]:
    if not levels:
        return []
    max_points = max(2, int(max_points))
    step = max(1, math.ceil(len(levels) / max_points))
    picked = list(range(0, len(levels), step))
    if picked[-1] != len(levels) - 1:
        picked.append(len(levels) - 1)
    cumulative_base = 0.0
    cumulative_notional = 0.0
    by_index: dict[int, dict[str, float]] = {}
    for index, level in enumerate(levels):
        cumulative_base += level["size"]
        cumulative_notional += level["notional"]
        if index in picked:
            by_index[index] = {
                "price": round(level["price"], 8),
                "distance_bps": round(safe_div(abs(level["price"] - mid), mid) * 1e4, 4),
                "cumulative_base": round(cumulative_base, 6),
                "cumulative_notional": round(cumulative_notional, 2),
            }
    return [by_index[index] for index in picked]


def _walls(
    levels: list[dict[str, float]],
    side: str,
    mid: float,
    *,
    wall_multiplier: float,
    wall_min_notional: float,
    top_walls: int,
) -> list[dict[str, Any]]:
    """Levels at least ``wall_multiplier`` x the side's mean level size.

    The mean (not the median) is used as the reference: Gate books contain
    many 1-contract levels, which makes a median-based ratio explode.
    """
    if not levels:
        return []
    mean_size = sum(level["size"] for level in levels) / len(levels)
    total_notional = sum(level["notional"] for level in levels)
    if mean_size <= 0:
        return []
    walls: list[dict[str, Any]] = []
    for level in levels:
        multiple = level["size"] / mean_size
        if multiple < wall_multiplier or level["notional"] < wall_min_notional:
            continue
        walls.append(
            {
                "side": side,
                "price": round(level["price"], 8),
                "size": round(level["size"], 6),
                "notional": round(level["notional"], 2),
                "distance_bps": round(safe_div(abs(level["price"] - mid), mid) * 1e4, 4),
                "multiple": round(multiple, 3),
                "share": round(safe_div(level["notional"], total_notional), 5),
            }
        )
    walls.sort(key=lambda wall: wall["notional"], reverse=True)
    return walls[: max(1, int(top_walls))]


def analyze_order_book(
    bids: Iterable[Any] | None,
    asks: Iterable[Any] | None,
    *,
    multiplier: float = 1.0,
    bands_bps: Sequence[float] = DEFAULT_BANDS_BPS,
    primary_band_bps: float = 10.0,
    wall_multiplier: float = 4.0,
    wall_min_notional: float = 0.0,
    top_walls: int = 6,
    curve_points: int = 60,
) -> dict[str, Any]:
    """Summarise one order-book snapshot (bids descending, asks ascending)."""
    multiplier = float(multiplier) if multiplier and multiplier > 0 else 1.0
    bid_levels = _levels(bids, multiplier, descending=True)
    ask_levels = _levels(asks, multiplier, descending=False)
    if not bid_levels or not ask_levels:
        return {
            "available": False,
            "reason": "订单簿单边为空，无法计算价差与失衡。",
            "levels": {"bid": len(bid_levels), "ask": len(ask_levels)},
        }
    best_bid = bid_levels[0]["price"]
    best_ask = ask_levels[0]["price"]
    mid = (best_bid + best_ask) / 2.0
    spread = best_ask - best_bid
    spread_bps = safe_div(spread, mid) * 1e4

    band_values = sorted({float(band) for band in bands_bps if float(band) > 0} | {float(primary_band_bps)})
    bands: list[dict[str, Any]] = []
    primary: dict[str, Any] | None = None
    for band in band_values:
        bid_depth = [level for level in bid_levels if safe_div(mid - level["price"], mid) * 1e4 <= band]
        ask_depth = [level for level in ask_levels if safe_div(level["price"] - mid, mid) * 1e4 <= band]
        bid_notional = sum(level["notional"] for level in bid_depth)
        ask_notional = sum(level["notional"] for level in ask_depth)
        total = bid_notional + ask_notional
        imbalance = safe_div(bid_notional - ask_notional, total)
        entry = {
            "band_bps": band,
            "bid_base": round(sum(level["size"] for level in bid_depth), 6),
            "ask_base": round(sum(level["size"] for level in ask_depth), 6),
            "bid_notional": round(bid_notional, 2),
            "ask_notional": round(ask_notional, 2),
            "imbalance": round(imbalance, 5),
            "bid_share": round(safe_div(bid_notional, total), 5),
            "bid_levels": len(bid_depth),
            "ask_levels": len(ask_depth),
        }
        bands.append(entry)
        if band == float(primary_band_bps):
            primary = entry
    if primary is None:  # pragma: no cover - primary band is always part of band_values
        primary = bands[-1]

    imbalance = float(primary["imbalance"])
    if imbalance >= BIAS_THRESHOLD:
        bias = "bid_heavy"
    elif imbalance <= -BIAS_THRESHOLD:
        bias = "ask_heavy"
    else:
        bias = "balanced"

    bid_walls = _walls(
        bid_levels,
        "bid",
        mid,
        wall_multiplier=wall_multiplier,
        wall_min_notional=wall_min_notional,
        top_walls=top_walls,
    )
    ask_walls = _walls(
        ask_levels,
        "ask",
        mid,
        wall_multiplier=wall_multiplier,
        wall_min_notional=wall_min_notional,
        top_walls=top_walls,
    )
    walls = sorted(bid_walls + ask_walls, key=lambda wall: wall["notional"], reverse=True)[: max(1, int(top_walls))]
    bid_notional_total = sum(level["notional"] for level in bid_levels)
    ask_notional_total = sum(level["notional"] for level in ask_levels)

    return {
        "available": True,
        "reason": None,
        "multiplier": multiplier,
        "best_bid": round(best_bid, 8),
        "best_ask": round(best_ask, 8),
        "mid": round(mid, 8),
        "spread": round(spread, 8),
        "spread_bps": round(spread_bps, 4),
        "primary_band_bps": float(primary_band_bps),
        "imbalance": round(imbalance, 5),
        "bid_share": round(float(primary["bid_share"]), 5),
        "bias": bias,
        "bid_notional": round(float(primary["bid_notional"]), 2),
        "ask_notional": round(float(primary["ask_notional"]), 2),
        "bid_notional_total": round(bid_notional_total, 2),
        "ask_notional_total": round(ask_notional_total, 2),
        "total_imbalance": round(
            safe_div(bid_notional_total - ask_notional_total, bid_notional_total + ask_notional_total), 5
        ),
        "levels": {"bid": len(bid_levels), "ask": len(ask_levels)},
        "bands": bands,
        "walls": walls,
        "bid_walls": bid_walls,
        "ask_walls": ask_walls,
        "bid_wall": bid_walls[0] if bid_walls else None,
        "ask_wall": ask_walls[0] if ask_walls else None,
        "bid_curve": _curve(bid_levels, mid, curve_points),
        "ask_curve": _curve(ask_levels, mid, curve_points),
        "wall_config": {
            "multiplier": float(wall_multiplier),
            "min_notional": float(wall_min_notional),
        },
    }


@dataclass(slots=True)
class BookEvent:
    """One large add / cancel detected between two consecutive snapshots."""

    kind: str  # "add" | "cancel"
    side: str  # "bid" | "ask"
    price: float
    delta_size: float  # base coin
    delta_notional: float  # USD
    level_size: float  # base coin remaining at the level after the change
    distance_bps: float
    ts_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "side": self.side,
            "price": round_or_none(self.price, 8),
            "delta_size": round_or_none(self.delta_size, 6),
            "delta_notional": round_or_none(self.delta_notional, 2),
            "level_size": round_or_none(self.level_size, 6),
            "distance_bps": round_or_none(self.distance_bps, 4),
            "ts_ms": int(self.ts_ms),
        }


class OrderBookMonitor:
    """Detect large order adds / cancels by diffing consecutive book snapshots.

    The monitor keeps only the previous snapshot and a bounded event deque,
    so memory use is constant.  A repeated ``book_id`` means the book did not
    change and produces no events.  Events smaller than
    ``max(min_event_notional, big_multiplier * mean level notional)`` are
    ignored to filter the normal churn of small limit orders.
    """

    def __init__(
        self,
        *,
        big_multiplier: float = 5.0,
        min_event_notional: float = 10_000.0,
        max_events: int = 200,
    ) -> None:
        self.big_multiplier = float(big_multiplier)
        self.min_event_notional = float(min_event_notional)
        self._previous: dict[str, Any] | None = None
        self._events: deque[BookEvent] = deque(maxlen=max(1, int(max_events)))
        self._adds = 0
        self._cancels = 0
        self._snapshots = 0
        self._last_threshold = 0.0

    # ------------------------------------------------------------------ observe
    def observe(self, book: dict[str, Any], *, multiplier: float = 1.0, now_ms: int | None = None) -> list[BookEvent]:
        """Compare ``book`` with the previous snapshot and return the new events."""
        multiplier = float(multiplier) if multiplier and multiplier > 0 else 1.0
        book_id = book.get("book_id")
        bids = book.get("bids") or []
        asks = book.get("asks") or []
        if not bids and not asks:
            return []
        if self._previous is not None and book_id is not None and book_id == self._previous.get("book_id"):
            return []

        current: dict[tuple[str, float], tuple[float, float]] = {}
        for side, raw in (("bid", bids), ("ask", asks)):
            for item in raw:
                pair = _as_price_size(item)
                if pair is None:
                    continue
                price, size = pair
                if not math.isfinite(price) or not math.isfinite(size) or price <= 0 or size <= 0:
                    continue
                current[(side, round(price, 10))] = (price, size)

        best_bid = max((price for (side, _), (price, _size) in current.items() if side == "bid"), default=0.0)
        best_ask = min((price for (side, _), (price, _size) in current.items() if side == "ask"), default=0.0)
        mid = (best_bid + best_ask) / 2.0 if best_bid > 0 and best_ask > 0 else 0.0

        events: list[BookEvent] = []
        threshold = 0.0
        previous = self._previous
        if previous is not None:
            prev_levels: dict[tuple[str, float], tuple[float, float]] = previous["levels"]
            notionals = [size * multiplier * price for price, size in prev_levels.values()]
            mean_notional = sum(notionals) / len(notionals) if notionals else 0.0
            threshold = max(self.min_event_notional, self.big_multiplier * mean_notional)
            stamp = int(now_ms) if now_ms is not None else 0

            def _distance(price: float) -> float:
                return safe_div(abs(price - mid), mid) * 1e4 if mid > 0 else 0.0

            for key, (price, size) in current.items():
                prev_size = prev_levels.get(key, (price, 0.0))[1]
                delta = size - prev_size
                delta_notional = delta * multiplier * price
                if delta == 0 or abs(delta_notional) < threshold:
                    continue
                events.append(
                    BookEvent(
                        kind="add" if delta > 0 else "cancel",
                        side=key[0],
                        price=price,
                        delta_size=delta * multiplier,
                        delta_notional=delta_notional,
                        level_size=size * multiplier,
                        distance_bps=_distance(price),
                        ts_ms=stamp,
                    )
                )
            for key, (price, size) in prev_levels.items():
                if key in current:
                    continue
                delta_notional = -size * multiplier * price
                if abs(delta_notional) < threshold:
                    continue
                events.append(
                    BookEvent(
                        kind="cancel",
                        side=key[0],
                        price=price,
                        delta_size=-size * multiplier,
                        delta_notional=delta_notional,
                        level_size=0.0,
                        distance_bps=_distance(price),
                        ts_ms=stamp,
                    )
                )
            events.sort(key=lambda event: abs(event.delta_notional), reverse=True)
            for event in events:
                self._events.append(event)
                if event.kind == "add":
                    self._adds += 1
                else:
                    self._cancels += 1

        self._previous = {"book_id": book_id, "levels": current}
        self._snapshots += 1
        self._last_threshold = threshold
        return events

    # ------------------------------------------------------------------ views
    def recent(self, limit: int = 10) -> list[BookEvent]:
        items = list(self._events)
        return items[-max(1, int(limit)) :]

    def summary(self) -> dict[str, Any]:
        return {
            "snapshots": self._snapshots,
            "adds": self._adds,
            "cancels": self._cancels,
            "events": len(self._events),
            "threshold_notional": round(self._last_threshold, 2),
            "big_multiplier": self.big_multiplier,
            "min_event_notional": self.min_event_notional,
        }
