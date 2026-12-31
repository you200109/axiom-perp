"""Offline tests for order-book depth analytics and add/cancel monitoring."""

from __future__ import annotations

import pytest

from axiom_perp.analysis.order_book import (
    BIAS_THRESHOLD,
    DEFAULT_BANDS_BPS,
    BookEvent,
    OrderBookMonitor,
    analyze_order_book,
)


def _book(book_id: int, bids, asks) -> dict:
    return {"book_id": book_id, "bids": bids, "asks": asks}


# ------------------------------------------------------------- analyze_order_book
def test_analyze_order_book_basic_fields():
    result = analyze_order_book([(20_000, 10), (19_990, 5)], [(20_010, 8), (20_020, 2)], multiplier=1.0)
    assert result["available"] is True
    assert result["reason"] is None
    assert result["best_bid"] == pytest.approx(20_000.0)
    assert result["best_ask"] == pytest.approx(20_010.0)
    assert result["mid"] == pytest.approx(20_005.0)
    assert result["spread"] == pytest.approx(10.0)
    assert result["spread_bps"] == pytest.approx(10.0 / 20_005.0 * 1e4, rel=1e-3)
    assert result["levels"] == {"bid": 2, "ask": 2}
    assert result["bid_notional_total"] == pytest.approx(10 * 20_000 + 5 * 19_990)
    assert result["ask_notional_total"] == pytest.approx(8 * 20_010 + 2 * 20_020)
    assert result["total_imbalance"] == pytest.approx(
        (result["bid_notional_total"] - result["ask_notional_total"])
        / (result["bid_notional_total"] + result["ask_notional_total"]),
        abs=1e-4,
    )


def test_analyze_order_book_imbalance_and_bias():
    heavy = analyze_order_book([(20_000, 10)], [(20_010, 6)])
    assert heavy["imbalance"] == pytest.approx((200_000 - 120_060) / (200_000 + 120_060), abs=1e-4)
    assert heavy["imbalance"] > BIAS_THRESHOLD
    assert heavy["bias"] == "bid_heavy"
    assert heavy["bid_share"] == pytest.approx(200_000 / 320_060, abs=1e-4)

    ask_heavy = analyze_order_book([(20_000, 10)], [(20_010, 100)])
    assert ask_heavy["imbalance"] < 0
    assert ask_heavy["bias"] == "ask_heavy"

    balanced = analyze_order_book([(20_000, 10)], [(20_010, 10)])
    assert abs(balanced["imbalance"]) < BIAS_THRESHOLD
    assert balanced["bias"] == "balanced"


def test_bias_threshold_is_inclusive():
    # (B - A) / (B + A) == BIAS_THRESHOLD  <=>  B = A * (1 + t) / (1 - t).
    # Levels sit ~2.5 bps from the mid so they fall inside the 10 bps band.
    ask_notional = 10_000.0
    bid_notional = ask_notional * (1.0 + BIAS_THRESHOLD) / (1.0 - BIAS_THRESHOLD)
    result = analyze_order_book([(100.0, bid_notional / 100.0)], [(100.05, ask_notional / 100.05)])
    assert result["imbalance"] == pytest.approx(BIAS_THRESHOLD, abs=1e-4)
    assert result["bias"] == "bid_heavy"


def test_bands_use_distance_from_mid_and_include_primary():
    bids = [(10_000, 100), (9_990, 50)]
    asks = [(10_010, 50), (10_020, 100)]
    result = analyze_order_book(bids, asks, bands_bps=(5.0,), primary_band_bps=5.0)
    assert [band["band_bps"] for band in result["bands"]] == [5.0]
    # Only levels within 5 bps of the mid (10005): 10000 and 10010 (both ~5 bps).
    band = result["bands"][0]
    assert band["bid_levels"] == 1
    assert band["ask_levels"] == 1
    assert result["primary_band_bps"] == 5.0
    assert result["imbalance"] == pytest.approx(band["imbalance"])

    wider = analyze_order_book(bids, asks, bands_bps=(5.0, 25.0), primary_band_bps=25.0)
    assert [band["band_bps"] for band in wider["bands"]] == [5.0, 25.0]
    assert wider["imbalance"] == pytest.approx(wider["bands"][1]["imbalance"])
    assert wider["bands"][1]["bid_levels"] == 2
    assert wider["bands"][1]["ask_levels"] == 2


def test_default_bands_are_present_in_order():
    result = analyze_order_book([(20_000, 1)], [(20_010, 1)])
    assert [band["band_bps"] for band in result["bands"]] == sorted(set(DEFAULT_BANDS_BPS) | {10.0})


def test_multiplier_converts_contracts_to_base_and_notional():
    result = analyze_order_book([(50_000, 10)], [(50_010, 10)], multiplier=0.0001)
    assert result["multiplier"] == pytest.approx(0.0001)
    assert result["bid_notional"] == pytest.approx(10 * 0.0001 * 50_000)
    assert result["bid_curve"][0]["cumulative_base"] == pytest.approx(0.001)
    # A missing/zero multiplier falls back to 1.0.
    fallback = analyze_order_book([(50_000, 10)], [(50_010, 10)], multiplier=0.0)
    assert fallback["multiplier"] == 1.0


def test_unavailable_when_either_side_is_empty():
    only_asks = analyze_order_book([], [(20_010, 1)])
    assert only_asks["available"] is False
    assert only_asks["reason"]
    assert only_asks["levels"] == {"bid": 0, "ask": 1}
    only_bids = analyze_order_book([(20_000, 1)], None)
    assert only_bids["available"] is False
    assert only_bids["levels"] == {"bid": 1, "ask": 0}
    assert analyze_order_book(None, None)["available"] is False


def test_invalid_levels_are_ignored_and_sorted():
    result = analyze_order_book(
        [(19_990, 5), (20_000, 10), (20_010, 0), ("bad", 1), (0, 1), (19_980, -2)],
        [(20_020, 2), (20_010, 8)],
    )
    assert result["levels"] == {"bid": 2, "ask": 2}
    assert result["best_bid"] == pytest.approx(20_000.0)
    assert result["best_ask"] == pytest.approx(20_010.0)
    assert result["bid_curve"][0]["price"] == pytest.approx(20_000.0)


def test_gate_style_dict_levels_are_accepted():
    result = analyze_order_book(
        [{"p": "20000", "s": 10}], [{"p": "20010", "s": 8}], multiplier=1.0
    )
    assert result["available"] is True
    assert result["best_bid"] == pytest.approx(20_000.0)


def test_walls_use_side_mean_as_reference():
    bids = [(20_000, 1), (19_999, 1), (19_998, 1), (19_997, 1), (19_990, 20)]
    asks = [(20_010, 1), (20_011, 1), (20_012, 1), (20_013, 1), (20_020, 20)]
    result = analyze_order_book(bids, asks, multiplier=1.0)
    assert len(result["bid_walls"]) == 1
    assert len(result["ask_walls"]) == 1
    bid_wall = result["bid_wall"]
    ask_wall = result["ask_wall"]
    # mean size = (1+1+1+1+20)/5 = 4.8 -> 20/4.8 = 4.167
    assert bid_wall["price"] == pytest.approx(19_990.0)
    assert bid_wall["side"] == "bid"
    assert bid_wall["size"] == pytest.approx(20.0)
    assert bid_wall["multiple"] == pytest.approx(20.0 / 4.8, rel=1e-2)
    assert bid_wall["notional"] == pytest.approx(20 * 19_990.0)
    assert bid_wall["share"] == pytest.approx(20 * 19_990.0 / (20 * 19_990.0 + 4 * 19_998.5), rel=1e-3)
    assert bid_wall["distance_bps"] > 0
    assert ask_wall["price"] == pytest.approx(20_020.0)
    assert ask_wall["side"] == "ask"
    # Combined walls are sorted by notional descending and capped by top_walls.
    notionals = [wall["notional"] for wall in result["walls"]]
    assert notionals == sorted(notionals, reverse=True)
    assert len(result["walls"]) == 2


def test_wall_min_notional_filters_small_walls():
    bids = [(20_000, 1), (19_999, 1), (19_998, 1), (19_997, 1), (19_990, 20)]
    asks = [(20_010, 1), (20_011, 1), (20_012, 1), (20_013, 1), (20_020, 20)]
    filtered = analyze_order_book(bids, asks, wall_min_notional=1e9)
    assert filtered["walls"] == []
    assert filtered["bid_wall"] is None
    assert filtered["ask_wall"] is None
    assert filtered["wall_config"] == {"multiplier": 4.0, "min_notional": 1e9}


def test_wall_multiplier_and_top_walls_are_honoured():
    # A uniform book has no walls at the default 4x multiplier.
    flat = analyze_order_book([(20_000 - i, 1) for i in range(10)], [(20_010 + i, 1) for i in range(10)])
    assert flat["walls"] == []
    # With a 0.5x multiplier every level is a wall; top_walls caps the list.
    many = analyze_order_book(
        [(20_000 - i, 10) for i in range(10)], [(20_010 + i, 10) for i in range(10)], wall_multiplier=0.5, top_walls=3
    )
    assert len(many["walls"]) == 3
    assert len(many["bid_walls"]) == 3
    assert len(many["ask_walls"]) == 3


def test_curves_are_downsampled_cumulative_depth():
    bids = [(20_000 - i, 1) for i in range(100)]
    asks = [(20_010 + i, 1) for i in range(100)]
    result = analyze_order_book(bids, asks, curve_points=10)
    assert len(result["bid_curve"]) <= 11
    assert len(result["ask_curve"]) <= 11
    assert result["bid_curve"][-1]["cumulative_base"] == pytest.approx(100.0)
    assert result["ask_curve"][-1]["cumulative_base"] == pytest.approx(100.0)
    assert result["bid_curve"][0]["price"] == pytest.approx(20_000.0)
    assert result["ask_curve"][0]["price"] == pytest.approx(20_010.0)
    # Distances are measured from the mid.
    mid = (20_000 + 20_010) / 2
    assert result["bid_curve"][0]["distance_bps"] == pytest.approx(5.0 / mid * 1e4, rel=1e-3)


def test_curve_with_single_level():
    result = analyze_order_book([(20_000, 3)], [(20_010, 4)])
    assert result["bid_curve"] == [
        {"price": 20_000.0, "distance_bps": pytest.approx(5.0 / 20_005.0 * 1e4, rel=1e-3), "cumulative_base": 3.0, "cumulative_notional": 60_000.0}
    ]
    assert result["ask_curve"][0]["cumulative_base"] == pytest.approx(4.0)


# ------------------------------------------------------------- OrderBookMonitor
def test_monitor_detects_add_and_cancel():
    monitor = OrderBookMonitor(big_multiplier=1.0, min_event_notional=0.0)
    assert monitor.observe(_book(1, [(100.0, 100)], [(101.0, 100)]), now_ms=1_000) == []
    summary = monitor.summary()
    assert summary["snapshots"] == 1
    assert summary["events"] == 0

    added = monitor.observe(_book(2, [(100.0, 300)], [(101.0, 50)]), now_ms=2_000)
    assert len(added) == 1
    event = added[0]
    assert isinstance(event, BookEvent)
    assert event.kind == "add"
    assert event.side == "bid"
    assert event.price == pytest.approx(100.0)
    assert event.delta_size == pytest.approx(200.0)
    assert event.delta_notional == pytest.approx(20_000.0)
    assert event.level_size == pytest.approx(300.0)
    assert event.ts_ms == 2_000
    assert event.to_dict()["kind"] == "add"

    # Remove the bid level entirely -> cancel event.
    removed = monitor.observe(_book(3, [], [(101.0, 50)]), now_ms=3_000)
    assert len(removed) == 1
    assert removed[0].kind == "cancel"
    assert removed[0].side == "bid"
    assert removed[0].delta_size == pytest.approx(-300.0)
    assert removed[0].delta_notional == pytest.approx(-30_000.0)
    assert removed[0].level_size == pytest.approx(0.0)

    summary = monitor.summary()
    assert summary["snapshots"] == 3
    assert summary["adds"] == 1
    assert summary["cancels"] == 1
    assert summary["events"] == 2
    assert [item.to_dict()["kind"] for item in monitor.recent(10)] == ["add", "cancel"]


def test_monitor_cancel_on_size_decrease():
    monitor = OrderBookMonitor(big_multiplier=1.0, min_event_notional=0.0)
    # Previous mean level notional = (100*100 + 1000*101) / 2 = 55_500 ->
    # the 800-contract cancel (80_800) clears the threshold.
    monitor.observe(_book(1, [(100.0, 100)], [(101.0, 1_000)]), now_ms=1)
    events = monitor.observe(_book(2, [(100.0, 100)], [(101.0, 200)]), now_ms=2)
    assert len(events) == 1
    assert events[0].kind == "cancel"
    assert events[0].side == "ask"
    assert events[0].delta_size == pytest.approx(-800.0)
    assert events[0].delta_notional == pytest.approx(-800.0 * 101.0)
    assert events[0].level_size == pytest.approx(200.0)


def test_monitor_repeated_book_id_produces_no_events():
    monitor = OrderBookMonitor(big_multiplier=1.0, min_event_notional=0.0)
    monitor.observe(_book(7, [(100.0, 100)], [(101.0, 100)]), now_ms=1)
    # Same book id: the book did not change even though the payload differs.
    assert monitor.observe(_book(7, [(100.0, 999)], [(101.0, 1)]), now_ms=2) == []
    assert monitor.summary()["snapshots"] == 1


def test_monitor_unchanged_snapshot_produces_no_events():
    monitor = OrderBookMonitor(big_multiplier=1.0, min_event_notional=0.0)
    monitor.observe(_book(1, [(100.0, 100)], [(101.0, 100)]), now_ms=1)
    assert monitor.observe(_book(2, [(100.0, 100)], [(101.0, 100)]), now_ms=2) == []
    summary = monitor.summary()
    assert summary["snapshots"] == 2
    assert summary["events"] == 0


def test_monitor_threshold_filters_small_changes():
    monitor = OrderBookMonitor(big_multiplier=2.0, min_event_notional=0.0)
    monitor.observe(_book(1, [(100.0, 100)], [(101.0, 100)]), now_ms=1)
    # Previous mean level notional = (100*100 + 100*101) / 2 = 10050 -> threshold 20100.
    # The 50-contract add is worth 5000 < 20100 -> ignored.
    assert monitor.observe(_book(2, [(100.0, 150)], [(101.0, 100)]), now_ms=2) == []
    assert monitor.summary()["threshold_notional"] == pytest.approx(20_100.0)
    # A 400-contract add (40_000) clears the threshold.
    events = monitor.observe(_book(3, [(100.0, 550)], [(101.0, 100)]), now_ms=3)
    assert len(events) == 1
    assert events[0].delta_size == pytest.approx(400.0)


def test_monitor_min_event_notional_floor():
    monitor = OrderBookMonitor(big_multiplier=0.1, min_event_notional=10_000.0)
    monitor.observe(_book(1, [(100.0, 100)], [(101.0, 100)]), now_ms=1)
    # A tiny mean (1x0.1) does not lower the 10k floor.
    small = OrderBookMonitor(big_multiplier=0.1, min_event_notional=10_000.0)
    small.observe(_book(1, [(100.0, 1)], [(101.0, 1)]), now_ms=1)
    assert small.observe(_book(2, [(100.0, 50)], [(101.0, 1)]), now_ms=2) == []  # 49*100=4900 < 10000
    events = small.observe(_book(3, [(100.0, 200)], [(101.0, 1)]), now_ms=3)
    assert len(events) == 1
    assert small.summary()["threshold_notional"] == pytest.approx(10_000.0)


def test_monitor_events_sorted_by_absolute_notional():
    monitor = OrderBookMonitor(big_multiplier=1.0, min_event_notional=0.0)
    monitor.observe(_book(1, [(100.0, 100), (99.0, 100)], [(101.0, 100)]), now_ms=1)
    events = monitor.observe(_book(2, [(100.0, 1_100), (99.0, 900)], [(101.0, 100)]), now_ms=2)
    notionals = [event.delta_notional for event in events]
    assert notionals == sorted(notionals, key=abs, reverse=True)
    assert len(events) == 2


def test_monitor_multiplier_scales_events():
    monitor = OrderBookMonitor(big_multiplier=1.0, min_event_notional=0.0)
    monitor.observe(_book(1, [(50_000.0, 100)], [(50_010.0, 100)]), multiplier=0.0001, now_ms=1)
    events = monitor.observe(_book(2, [(50_000.0, 300)], [(50_010.0, 100)]), multiplier=0.0001, now_ms=2)
    assert len(events) == 1
    assert events[0].delta_size == pytest.approx(200 * 0.0001)
    assert events[0].delta_notional == pytest.approx(200 * 0.0001 * 50_000.0)
    assert events[0].level_size == pytest.approx(300 * 0.0001)


def test_monitor_ignores_empty_books_and_respects_max_events():
    # A small multiplier keeps the threshold well below the 1_000-notional adds.
    monitor = OrderBookMonitor(big_multiplier=0.01, min_event_notional=0.0, max_events=3)
    monitor.observe(_book(1, [(100.0, 100)], [(101.0, 100)]), now_ms=1)
    for index in range(2, 8):
        # Each step adds 10 contracts at 100 -> 1_000 of notional.
        monitor.observe(_book(index, [(100.0, 100 * (index - 1) + 10)], [(101.0, 100)]), now_ms=index)
    summary = monitor.summary()
    assert summary["events"] == 3  # bounded by max_events
    assert summary["adds"] == 6  # counters are cumulative
    assert len(monitor.recent(50)) == 3
    # An empty snapshot is ignored without replacing the previous book.
    assert monitor.observe({"book_id": 99, "bids": [], "asks": []}, now_ms=99) == []
    assert monitor.summary()["snapshots"] == 7


def test_monitor_recent_limit_and_empty_history():
    monitor = OrderBookMonitor()
    assert monitor.recent(5) == []
    assert monitor.recent(0) == []
    summary = monitor.summary()
    assert summary == {
        "snapshots": 0,
        "adds": 0,
        "cancels": 0,
        "events": 0,
        "threshold_notional": 0.0,
        "big_multiplier": 5.0,
        "min_event_notional": 10_000.0,
    }


def test_monitor_accepts_gate_dict_levels():
    monitor = OrderBookMonitor(big_multiplier=1.0, min_event_notional=0.0)
    monitor.observe({"book_id": 1, "bids": [{"p": "100", "s": 100}], "asks": [{"p": "101", "s": 100}]}, now_ms=1)
    events = monitor.observe(
        {"book_id": 2, "bids": [{"p": "100", "s": 300}], "asks": [{"p": "101", "s": 100}]}, now_ms=2
    )
    assert len(events) == 1
    assert events[0].delta_size == pytest.approx(200.0)
