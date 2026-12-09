"""Search-body construction (no network)."""

import json
from pathlib import Path

import pytest

from poe2mcp.items import parse_item_text
from poe2mcp.trade.query import build_query, relaxation_plan, resolve_stats, similar_query
from poe2mcp.trade.stats import StatIndex

FX = Path(__file__).parent / "fixtures"

# The scenario-test body armour (S5) that used to give 0 results: six AND-ed filters incl.
# Dexterity, per-element resistances and rarity=nonunique.
S5_CHEST = """Item Class: Body Armours
Rarity: Rare
Gloom Shroud
Torment Jacket
--------
Quality: +20% (augmented)
Evasion Rating: 812 (augmented)
Energy Shield: 268 (augmented)
--------
Requires: Level 65, 70 Dex, 70 Int
--------
Sockets: S S
--------
Item Level: 82
--------
+98 to maximum Life
84% increased Evasion and Energy Shield
+42 to Spirit
+38% to Fire Resistance
+35% to Lightning Resistance
+22 to Dexterity
"""


@pytest.fixture(scope="module")
def idx():
    return StatIndex(json.loads((FX / "trade" / "data_stats.json").read_text(encoding="utf-8")))


def _item(name):
    return parse_item_text((FX / "items" / name).read_text(encoding="utf-8"))


def _stats(body):
    return {f["id"]: f.get("value", {}) for f in body["query"]["stats"][0]["filters"]}


def test_build_query_shape_matches_trade_site():
    body = build_query(stats=[{"id": "explicit.stat_1", "min": 80}], category="armour.chest",
                       max_price=5, currency="divine", ilvl_min=75, corrupted=False)
    q = body["query"]
    assert q["status"] == {"option": "online"}
    assert q["stats"] == [{"type": "and", "filters": [{"id": "explicit.stat_1", "value": {"min": 80}}]}]
    assert q["filters"]["type_filters"]["filters"] == {"category": {"option": "armour.chest"},
                                                       "ilvl": {"min": 75}}
    assert q["filters"]["trade_filters"]["filters"]["price"] == {"max": 5, "option": "divine"}
    assert q["filters"]["misc_filters"]["filters"]["corrupted"] == {"option": "false"}
    assert body["sort"] == {"price": "asc"}


def test_build_query_min_price_and_sort():
    body = build_query(min_price=2, max_price=5, currency="divine", sort="price_desc")
    assert body["query"]["filters"]["trade_filters"]["filters"]["price"] == {
        "min": 2, "max": 5, "option": "divine"}
    assert body["sort"] == {"price": "desc"}
    with pytest.raises(ValueError):
        build_query(sort="cheapest")


def test_build_query_price_without_currency_uses_site_default():
    body = build_query(max_price=50, currency=None)
    assert body["query"]["filters"]["trade_filters"]["filters"]["price"] == {"max": 50}


def test_build_query_rejects_unknown_status():
    with pytest.raises(ValueError):
        build_query(status="whenever")


def test_similar_s5_chest_keeps_price_mods_only(idx):
    body, used = similar_query(parse_item_text(S5_CHEST), idx)
    s = _stats(body)
    # fire 38 + lightning 35 = 73 total elemental res, * 0.85 -> 62
    assert s["pseudo.pseudo_total_elemental_resistance"] == {"min": 62}
    assert s["explicit.stat_3299347043"] == {"min": 83}            # explicit life, not pseudo
    assert s["explicit.stat_3981240776"] == {"min": 35}            # spirit
    assert "explicit.stat_1999113824" in s                         # % evasion and ES
    assert not any("dexterity" in k or "fire_resistance" in k for k in s)
    assert "pseudo.pseudo_total_life" not in s
    assert len(used) == 4
    tf = body["query"]["filters"]["type_filters"]["filters"]
    assert tf == {"category": {"option": "armour.chest"}}          # no rarity filter
    # most valuable first, so dropping the last filter loosens the cheapest way
    assert used[0]["id"] in ("explicit.stat_3299347043", "explicit.stat_3981240776")


def test_similar_rare_ring_drops_filler_and_folds_res(idx):
    body, used = similar_query(_item("ee2_rare_ring_adv.txt"), idx)
    s = _stats(body)
    # A11-1: the site's pseudo total counts the implicit +8% all-res (24) too, so the min is
    # (24 + 15) * 0.85 = 33 — at 12 any Prismatic Ring without a res affix passed.
    assert s == {"pseudo.pseudo_total_elemental_resistance": {"min": 33},
                 "explicit.stat_2144192055": {"min": 121}}      # +143 Evasion * 0.85
    # Strength, mana regeneration and light radius are not price-relevant
    tf = body["query"]["filters"]["type_filters"]["filters"]
    assert tf == {"category": {"option": "accessory.ring"}}
    assert "type" not in body["query"]


def test_similar_factor_and_implicits_configurable(idx):
    body, _ = similar_query(_item("ee2_rare_ring_adv.txt"), idx, factor=1.0, include_implicits=True)
    # 15 cold + 8 all-elemental implicit counted three times
    assert _stats(body)["pseudo.pseudo_total_elemental_resistance"] == {"min": 39}


def test_relaxation_plan():
    assert relaxation_plan(0.85, 4) == [(0.85, 4), (0.7, 4), (0.7, 3)]
    assert relaxation_plan(0.6, 4) == [(0.6, 4), (0.6, 3), (0.6, 2)]
    assert relaxation_plan(0.85, 1) == [(0.85, 1), (0.7, 1)]
    assert relaxation_plan(0.85, 0) == [(0.85, 0)]


def test_relaxed_query_drops_least_valuable_filter(idx):
    item = parse_item_text(S5_CHEST)
    _, full = similar_query(item, idx, factor=0.7)
    _, fewer = similar_query(item, idx, factor=0.7, max_stats=len(full) - 1)
    assert fewer == full[:-1]


def test_similar_negated_mod_gets_max_and_desecrated_searched_as_explicit(idx):
    body, used = similar_query(_item("ee2_chest_desecrated_adv.txt"), idx, max_stats=10)
    s = _stats(body)
    assert s["explicit.stat_1692879867"] == {"max": -40}          # 48% reduced bleed duration
    # A11-2: desecrated +256 and explicit +70 Armour are ONE filter on the explicit id, summed
    # ((256 + 70) * 0.85 = 277); 103% + 41% increased Armour -> 144 * 0.85 = 122.
    ids = [f["id"] for f in body["query"]["stats"][0]["filters"]]
    assert len(ids) == len(set(ids))
    assert s["explicit.stat_3484657501"] == {"min": 277}
    assert s["explicit.stat_1062208444"] == {"min": 122}
    assert not any(f["id"].startswith("rune.") for f in used)
    assert not any("strength" in f["id"] for f in used)


def test_build_query_groups_and_open_slots():
    body = build_query(stats=[{"id": "explicit.stat_1", "min": 60}], open_prefix=1,
                       groups=[{"type": "count", "min": 2, "max": None,
                                "filters": [{"id": "pseudo.a", "min": 30}, {"id": "pseudo.b"}]}])
    assert body["query"]["stats"] == [
        {"type": "and", "filters": [{"id": "explicit.stat_1", "value": {"min": 60}},
                                    {"id": "pseudo.pseudo_number_of_empty_prefix_mods",
                                     "value": {"min": 1}}]},
        {"type": "count", "value": {"min": 2},
         "filters": [{"id": "pseudo.a", "value": {"min": 30}}, {"id": "pseudo.b"}]}]


def test_resolve_stats_rejects_unknown_keys(idx):
    with pytest.raises(ValueError, match="expected"):
        resolve_stats([{"text": "maximum Life", "min": 60}], idx)


def test_price_check_plan_instant_first():
    from poe2mcp.trade.query import price_check_plan
    assert price_check_plan(0.85, 4, "securable") == [
        ("securable", 0.85, 4), ("available", 0.85, 4), ("available", 0.7, 4)]
    assert price_check_plan(0.85, 4, "online") == [
        ("online", 0.85, 4), ("online", 0.7, 4), ("online", 0.7, 3)]


def test_similar_unique_searches_by_name_and_rolled_mods_only(idx):
    body, used = similar_query(_item("ee2_unique_focus_adv.txt"), idx, max_price=3)
    q = body["query"]
    assert q["name"] == "The Eternal Spark" and q["type"] == "Crystal Focus"
    ids = {f["id"] for f in used}
    assert "explicit.stat_4015621042" in ids                      # 56(50-70)% ES is rolled
    assert "explicit.stat_1011760251" not in ids                  # fixed +5% max lightning res
    assert "type_filters" not in q["filters"]
    assert q["filters"]["trade_filters"]["filters"]["price"]["max"] == 3


def test_similar_unidentified_base_search(idx):
    body, _ = similar_query(_item("ee2_unid_magic_ring.txt"), idx)
    q = body["query"]
    assert q["filters"]["misc_filters"]["filters"]["identified"] == {"option": "false"}


def test_resolve_stats_text_prefers_explicit_ids(idx):
    filters, unresolved = resolve_stats(
        [{"stat": "maximum Life", "min": 80}, {"stat": "explicit.stat_4220027924", "min": 30},
         {"stat": "qwerty zzz"}], idx)
    # "maximum Life" = has a life modifier; the pseudo total would also count Strength
    assert filters[0]["id"] == "explicit.stat_3299347043" and filters[0]["min"] == 80
    assert any("pseudo_total_life" in a for a in filters[0]["alternatives"])
    assert filters[1]["id"] == "explicit.stat_4220027924"
    assert unresolved == [{"stat": "qwerty zzz"}]


def test_resolve_stats_pseudo_only_when_asked(idx):
    filters, _ = resolve_stats([{"stat": "total maximum Life", "min": 80},
                                {"stat": "+#% total Elemental Resistance", "min": 60},
                                {"stat": "elemental resistance", "min": 60}], idx)
    assert [f["id"] for f in filters] == ["pseudo.pseudo_total_life",
                                          "pseudo.pseudo_total_elemental_resistance",
                                          "pseudo.pseudo_total_elemental_resistance"]
    assert "Strength" in filters[0]["note"]


def test_resolve_stats_local_es_on_armour(idx):
    boots, _ = resolve_stats([{"stat": "maximum Energy Shield", "min": 40}], idx,
                             category="armour.boots")
    ring, _ = resolve_stats([{"stat": "maximum Energy Shield", "min": 40}], idx,
                            category="accessory.ring")
    assert boots[0]["id"] == "explicit.stat_4052037485"           # "(Local)" flat ES on the item
    assert ring[0]["id"] == "explicit.stat_3489782002"            # global flat ES


def test_resolve_stats_gloves_attack_speed_is_global(idx):
    """CR4-2: trade_search / trade_find_value with category gloves and 'attack speed' resolved
    to the weapon-only (Local) id and returned 0 listings."""
    for cat in ("armour.gloves", "armour.quiver", "armour"):
        f, _ = resolve_stats([{"stat": "#% increased Attack Speed", "min": 10},
                              {"stat": "# to Accuracy Rating", "min": 100}], idx, category=cat)
        assert [x["id"] for x in f] == ["explicit.stat_681332047", "explicit.stat_803737631"], cat
    bow, _ = resolve_stats([{"stat": "#% increased Attack Speed", "min": 10}], idx,
                           category="weapon.bow")
    assert bow[0]["id"] == "explicit.stat_210067635"
    # a base without a category: trade_search passes the data/items group as the locality
    f, _ = resolve_stats([{"stat": "#% increased Attack Speed", "min": 10},
                          {"stat": "# to Evasion Rating", "min": 50}], idx, local="armour")
    assert [x["id"] for x in f] == ["explicit.stat_681332047", "explicit.stat_53045048"]


def test_resolve_stats_coerces_numbers_and_weight_only_in_weight_groups(idx):
    """CR4 minors: string mins reached the search body (then crashed the value scoring), and
    'weight' was sent inside and/count filters."""
    f, _ = resolve_stats([{"stat": "maximum Life", "min": "80", "weight": "2"}], idx)
    assert f[0]["min"] == 80 and f[0]["weight"] == 2
    with pytest.raises(ValueError, match=r"stats\[0\].min must be a number"):
        resolve_stats([{"stat": "maximum Life", "min": "eighty"}], idx)
    body = build_query(stats=f, groups=[{"type": "count", "min": 1, "filters": f},
                                        {"type": "weight", "min": 100, "filters": f}])
    and_, count, weight = body["query"]["stats"]
    assert and_["filters"][0]["value"] == {"min": 80}
    assert count["filters"][0]["value"] == {"min": 80}
    assert weight["filters"][0]["value"] == {"min": 80, "weight": 2}
