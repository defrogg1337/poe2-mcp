"""poe2mcp.trade.robust: listing screening, exchange bait filter, lot filling (pure functions)."""

from datetime import datetime, timezone

import pytest

from poe2mcp.trade import robust

NOW = datetime(2026, 12, 8, tzinfo=timezone.utc)
FRESH = "2026-12-01T00:00:00Z"
OLD = "2025-01-01T00:00:00Z"


def _pts(*vals, seller=None, indexed=FRESH):
    return [{"value": v, "seller": seller or f"S{i}", "indexed": indexed} for i, v in enumerate(vals)]


def test_quantile_and_age():
    assert robust.quantile([1, 1, 8, 100, 1250], 0.25) == 1
    assert robust.quantile([0.0375, 0.05, 0.125, 1, 1], 0.75) == 1
    assert robust.quantile([1, 3], 0.5) == 2
    assert robust.age_days("2026-12-01T00:00:00+00:00", NOW) == 7
    assert robust.age_days("garbage", NOW) is None and robust.age_days(None, NOW) is None


def test_r2e_chest_raw_median_was_100_now_1():
    """Without dedupe the three 1250s held the median up; with it, 100 and 1250 are outliers."""
    pts = _pts(1, 1, 8, 100) + [{"value": 1250, "seller": "P", "indexed": FRESH}] * 3
    scr = robust.screen_listings(pts, NOW)
    assert scr["excluded"] == {"duplicate": 2, "outlier_high": 2}
    kept = [pts[i]["value"] for i in scr["kept"]]
    assert robust.estimate(kept) == {"low": 1, "low_quartile": 1, "typical": 1, "based_on": 3}


def test_equal_prices_do_not_make_a_double_ask_an_outlier():
    scr = robust.screen_listings(_pts(1, 1, 1, 1, 2), NOW)
    assert scr["excluded"] == {} and len(scr["kept"]) == 5


def test_stale_dropped_only_with_enough_fresh():
    pts = _pts(1, 2, 3) + _pts(5, 6, indexed=OLD)
    pts[3]["seller"], pts[4]["seller"] = "X", "Y"
    scr = robust.screen_listings(pts, NOW)
    assert scr["excluded"] == {"stale": 2} and scr["kept"] == [0, 1, 2]
    few = robust.screen_listings(_pts(1, 2, indexed=FRESH) + [
        {"value": 3, "seller": "Z", "indexed": OLD}], NOW)
    assert few["excluded"] == {} and few["stale_kept"] == 1


def test_same_seller_different_price_is_not_a_duplicate():
    pts = [{"value": 1, "seller": "A"}, {"value": 2, "seller": "A"}, {"value": 1, "seller": "A"}]
    assert robust.screen_listings(pts, NOW)["excluded"] == {"duplicate": 1}


def test_screen_offers_against_reference():
    ref = 1 / 400                                       # divine per exalted
    offers = [{"rate": 1.0}, {"rate": 1 / 2000}, {"rate": 1 / 390}, {"rate": 1 / 300}]
    scr = robust.screen_offers(offers, ref)
    assert [o["rate"] for o in scr["credible"]] == [1 / 390, 1 / 300]
    assert sorted(o["excluded"] for o in scr["excluded"]) == ["bait", "overpriced"]
    # reverse direction: higher is better for the buyer
    rev = robust.screen_offers([{"rate": 0.5}, {"rate": 1 / 410}], ref, lower_is_better=False)
    assert rev["excluded"][0]["excluded"] == "bait" and len(rev["credible"]) == 1


def test_screen_offers_without_reference_weights_by_stock():
    offers = [{"rate": 1 / 390, "stock": 4000}, {"rate": 1 / 400, "stock": 4000},
              {"rate": 1 / 410, "stock": 4000}, {"rate": 1.0, "stock": 55}]
    scr = robust.screen_offers(offers, None)
    assert scr["centre"] == pytest.approx(1 / 400)
    assert [o["excluded"] for o in scr["excluded"]] == ["overpriced"]


def test_fill_whole_lots_respects_stock():
    offers = [{"pay": 1, "get": 380, "stock": 10000}, {"pay": 1, "get": 390, "stock": 780}]
    f = robust.fill(offers, 10)
    assert f == {"spent": 10, "received": 2 * 390 + 8 * 380, "per_have": 3820 / 10,
                 "unspent": 0, "offers_used": 2}
    lots = robust.fill([{"pay": 3, "get": 1200, "stock": None}], 10)
    assert lots["spent"] == 9 and lots["unspent"] == 1


def test_two_cheap_baits_do_not_turn_real_asks_into_outliers():
    """CR4-3: [1 ex, 1.2 ex, 5, 6, 7 div] (1 div = 400 ex) — the cap anchored on the low
    quartile (= a bait) cut all three real asks; the estimate came out ~1 ex instead of ~6 div."""
    pts = _pts(1 / 400, 1.2 / 400, 5, 6, 7)
    scr = robust.screen_listings(pts, NOW)
    assert scr["kept"] == [2, 3, 4]
    assert scr["excluded"] == {"outlier_low": 2}
    est = robust.estimate([pts[i]["value"] for i in scr["kept"]])
    assert est["typical"] == 6 and est["low"] == 5


def test_low_fence_from_three_points_and_zero_price():
    """CR4-3: with 3 asks the low fence was 0 (bait kept), and one 0-priced listing switched
    the screening off entirely."""
    scr = robust.screen_listings(_pts(1 / 400, 5, 6), NOW)
    assert scr["kept"] == [1, 2] and scr["excluded"] == {"outlier_low": 1}
    scr = robust.screen_listings(_pts(0, 1, 1.2, 1.5, 900), NOW)
    assert scr["reasons"] == {0: "outlier_low", 4: "outlier_high"}
