"""Craft engine against hand calculations on a tiny pool (tests/fixtures/craft/tiny_pool.yaml).

Prefix weights (ilvl 80): LifeT1 100 (lvl 60), LifeT2 300 (lvl 20), Mana 600, Phys 400 (lvl 40).
Suffix weights: FireT1 200 (lvl 50), FireT2 800 (lvl 10), Cold 1000, Str 500 (lvl 20).
"""

from __future__ import annotations

import math
import random
from pathlib import Path

import pytest

from poe2mcp.craft import engine as E
from poe2mcp.craft.model import ItemState, load_rules
from poe2mcp.craft.pool import make_context
from poe2mcp.craft.source import FixtureSource

FIX = Path(__file__).parent / "fixtures" / "craft" / "tiny_pool.yaml"


@pytest.fixture(scope="module")
def src():
    return FixtureSource.from_file(FIX)


@pytest.fixture(scope="module")
def rules():
    return load_rules("0.5")


@pytest.fixture(scope="module")
def ring(src):
    b = src.base("Test Ring")
    return b, src.pool(b)


def p_of(rules, base, pool, item, currency, target, omens=(), guaranteed=None):
    act = E.resolve_action(rules, currency, list(omens), base, pool, guaranteed)
    return E.odds(rules, base, pool, item, act, E.parse_target(target)).probability


def item_of(pool, ilvl, mods, rarity=None):
    return E.build_item(pool, ilvl, mods, rarity)


LIFE1 = [{"group": "IncreasedLife", "max_tier": 1}]
LIFE_ANY = [{"group": "IncreasedLife"}]
FIRE_ANY = [{"group": "FireResistance"}]


def test_transmute_single_pick(rules, ring):
    b, pool = ring
    p = p_of(rules, b, pool, ItemState("normal", 80), "Orb of Transmutation", LIFE1)
    assert p == pytest.approx(100 / 3900)


def test_ilvl_filters_mod_level(rules, ring):
    b, pool = ring
    item = ItemState("normal", 30)
    assert p_of(rules, b, pool, item, "Orb of Transmutation", LIFE1) == 0
    assert p_of(rules, b, pool, item, "Orb of Transmutation", [{"group": "IncreasedLife"}]) == \
        pytest.approx(300 / 3200)


def test_greater_currency_min_mod_level(rules, ring):
    b, pool = ring
    # Greater Transmutation: min mod level 44 -> only LifeT1 (60) and FireT1 (50) remain
    p = p_of(rules, b, pool, ItemState("normal", 80), "Greater Orb of Transmutation", LIFE1)
    assert p == pytest.approx(100 / 300)


def test_magic_slots_augment_only_open_affix(rules, ring):
    b, pool = ring
    item = item_of(pool, 80, ["ManaT1"], "magic")
    p = p_of(rules, b, pool, item, "Orb of Augmentation", [{"mod_id": "FireResT1"}])
    assert p == pytest.approx(200 / 2500)
    full = item_of(pool, 80, ["ManaT1", "ColdResT1"], "magic")
    with pytest.raises(E.CraftError, match="open affix"):
        p_of(rules, b, pool, full, "Orb of Augmentation", LIFE1)


def test_sinistral_exaltation_prefix_only(rules, ring):
    b, pool = ring
    item = item_of(pool, 80, ["ManaT1", "ColdResT1", "StrT1"], "rare")
    p = p_of(rules, b, pool, item, "Exalted Orb", LIFE1, ["Omen of Sinistral Exaltation"])
    assert p == pytest.approx(100 / 800)
    # plain exalt: prefixes 800 + suffixes 1000
    assert p_of(rules, b, pool, item, "Exalted Orb", LIFE1) == pytest.approx(100 / 1800)
    no_prefix = item_of(pool, 80, ["ManaT1", "LifeT2", "PhysT1"], "rare")
    with pytest.raises(E.CraftError):
        p_of(rules, b, pool, no_prefix, "Exalted Orb", LIFE1, ["Omen of Sinistral Exaltation"])


def test_greater_exaltation_two_picks_without_replacement(rules, ring):
    b, pool = ring
    item = item_of(pool, 80, ["ManaT1", "ColdResT1"], "rare")
    p = p_of(rules, b, pool, item, "Exalted Orb", LIFE_ANY + FIRE_ANY,
             ["Omen of Greater Exaltation"])
    expected = 400 / 2300 * 1000 / 1900 + 1000 / 2300 * 400 / 1300
    assert p == pytest.approx(expected)


def test_omen_must_modify_currency(rules, ring):
    b, pool = ring
    item = item_of(pool, 80, ["ManaT1", "ColdResT1"], "rare")
    with pytest.raises(E.NotSimulatable, match="does not modify"):
        p_of(rules, b, pool, item, "Chaos Orb", LIFE1, ["Omen of Greater Exaltation"])


def test_chaos_removes_one_and_adds_one(rules, ring):
    b, pool = ring
    item = item_of(pool, 80, ["LifeT2", "ManaT1", "ColdResT1", "StrT1"], "rare")
    # only removing LifeT2 (1/4) frees the Life group; then LifeT1 is 100 of 800+1000
    assert p_of(rules, b, pool, item, "Chaos Orb", LIFE1) == pytest.approx(0.25 * 100 / 1800)
    ctx = make_context(rules, b, pool)
    dist = E.apply(ctx, item, E.resolve_action(rules, "Chaos Orb"))
    assert sum(dist.values()) == pytest.approx(1)
    assert all(len(s.mods) == 4 for s in dist)          # remove 1 + add 1, never a full reroll


def test_whittling_removes_lowest_level(rules, ring):
    b, pool = ring
    item = item_of(pool, 80, ["LifeT2", "ManaT1", "ColdResT1", "StrT1"], "rare")
    ctx = make_context(rules, b, pool)
    dist = E.apply(ctx, item, E.resolve_action(rules, "Chaos Orb", ["Omen of Whittling"]))
    for s in dist:
        ids = {im.mod.id for im in s.mods}
        assert {"LifeT2", "StrT1"} <= ids          # level-20 mods survive; a level-1 mod goes


def test_erasure_removes_only_prefix(rules, ring):
    b, pool = ring
    item = item_of(pool, 80, ["LifeT2", "ManaT1", "ColdResT1", "StrT1"], "rare")
    ctx = make_context(rules, b, pool)
    dist = E.apply(ctx, item, E.resolve_action(rules, "Chaos Orb", ["Omen of Sinistral Erasure"]))
    for s in dist:
        assert {"ColdResT1", "StrT1"} <= {im.mod.id for im in s.mods}


def test_annul_never_removes_fractured(rules, ring):
    b, pool = ring
    item = E.build_item(pool, 80, [{"id": "LifeT2", "fractured": True}, "ColdResT1"], "magic")
    ctx = make_context(rules, b, pool)
    dist = E.apply(ctx, item, E.resolve_action(rules, "Orb of Annulment"))
    assert len(dist) == 1
    (s,) = dist
    assert [im.mod.id for im in s.mods] == ["LifeT2"] and s.mods[0].fractured


def test_fracturing_preconditions_by_patch(ring):
    b, pool = ring
    three = item_of(pool, 80, ["LifeT2", "ManaT1", "ColdResT1"], "rare")
    four_des = E.build_item(pool, 80, ["LifeT2", "ManaT1", "ColdResT1",
                                       {"id": "StrT1", "desecrated": True}], "rare")
    r05, r10 = load_rules("0.5"), load_rules("1.0")
    for r in (r05, r10):
        with pytest.raises(E.CraftError, match="at least 4"):
            E.apply(make_context(r, b, pool), three, E.resolve_action(r, "Fracturing Orb"))
    # 0.5: any 4 mods; 1.0: desecrated mods are not fracturable
    dist = E.apply(make_context(r05, b, pool), four_des, E.resolve_action(r05, "Fracturing Orb"))
    assert len(dist) == 4 and all(sum(im.fractured for im in s.mods) == 1 for s in dist)
    with pytest.raises(E.CraftError, match="fracturable"):
        E.apply(make_context(r10, b, pool), four_des, E.resolve_action(r10, "Fracturing Orb"))


def test_fractured_item_cannot_be_fractured_again_unless_rule_off(ring):
    b, pool = ring
    item = E.build_item(pool, 80, [{"id": "LifeT2", "fractured": True}, "ManaT1", "ColdResT1",
                                   "StrT1"], "rare")
    r = load_rules("0.5")
    with pytest.raises(E.CraftError, match="fractured"):
        E.apply(make_context(r, b, pool), item, E.resolve_action(r, "Fracturing Orb"))
    r_off = load_rules("0.5", disabled={"fractured_mods_max"})
    dist = E.apply(make_context(r_off, b, pool), item, E.resolve_action(r_off, "Fracturing Orb"))
    assert sum(dist.values()) == pytest.approx(1)


def test_jewel_affix_limit_contested_toggle(src):
    b = src.base("Test Ruby")
    pool = src.pool(b)
    item = item_of(pool, 80, ["LifeT2", "ManaT1", "ColdResT1"], "rare")
    r = load_rules("0.5")
    with pytest.raises(E.CraftError):
        E.odds(r, b, pool, item, E.resolve_action(r, "Exalted Orb", ["Omen of Sinistral Exaltation"]),
               E.parse_target(LIFE1))
    r_off = load_rules("0.5", disabled={"class_limit:jewel"})
    act = E.resolve_action(r_off, "Exalted Orb", ["Omen of Sinistral Exaltation"])
    # 3/3 again: Phys 400 only (Life and Mana groups taken)
    assert E.odds(r_off, b, pool, item, act, E.parse_target([{"mod_id": "PhysT1"}])).probability == 1


def test_sinistral_alchemy_max_prefixes(rules, ring):
    b, pool = ring
    ctx = make_context(rules, b, pool)
    dist = E.apply(ctx, ItemState("normal", 80),
                   E.resolve_action(rules, "Orb of Alchemy", ["Omen of Sinistral Alchemy"]))
    assert all(s.count("prefix") == 3 and s.count("suffix") == 1 and s.rarity == "rare"
               for s in dist)


def test_homogenising_shared_tag(ring):
    b, pool = ring
    r = load_rules("0.5")
    item = item_of(pool, 80, ["ColdResT1"], "rare")
    act = E.resolve_action(r, "Exalted Orb", ["Omen of Homogenising Exaltation"])
    # Cold res tags {elemental, cold, resistance}: only fire res shares a tag
    assert E.odds(r, b, pool, item, act, E.parse_target(FIRE_ANY)).probability == pytest.approx(1)
    r_off = load_rules("0.5", disabled={"homogenising_shared_tag"})
    with pytest.raises(E.NotSimulatable):
        E.compile_steps(r_off, b, E.resolve_action(r_off, "Exalted Orb",
                                                   ["Omen of Homogenising Exaltation"]))


def test_essence_guaranteed_mod_and_crafted_limit(rules, ring):
    b, pool = ring
    magic = item_of(pool, 80, ["ColdResT1"], "magic")
    act = E.resolve_action(rules, "Essence of the Body", [], b, pool)
    assert act.guaranteed is not None and act.guaranteed.affix == "prefix"
    ctx = make_context(rules, b, pool)
    dist = E.apply(ctx, magic, act)
    (s,) = dist
    assert s.rarity == "rare" and any(im.crafted for im in s.mods)

    # Perfect essence: remove a random mod, add a guaranteed one (make-room assumption)
    life1 = next(m for m in pool if m.id == "LifeT1")
    rare = item_of(pool, 80, ["LifeT2", "ManaT1", "PhysT1", "ColdResT1"], "rare")
    perf = E.resolve_action(rules, "Perfect Essence of the Body", [], b, pool, guaranteed=life1)
    dist = E.apply(make_context(rules, b, pool), rare, perf)
    (s,) = dist
    assert {im.mod.id for im in s.mods} == {"LifeT1", "ManaT1", "PhysT1", "ColdResT1"}
    # crafted limit (contested, on by default) blocks a second crafted mod
    crafted = E.build_item(pool, 80, [{"id": "LifeT2", "crafted": True}, "ManaT1", "ColdResT1"],
                           "rare")
    with pytest.raises(E.CraftError, match="crafted"):
        E.apply(make_context(rules, b, pool), crafted, perf)
    r_off = load_rules("0.5", disabled={"crafted_mods_max"})
    perf_off = E.resolve_action(r_off, "Perfect Essence of the Body", [], b, pool, guaranteed=life1)
    assert E.apply(make_context(r_off, b, pool), crafted, perf_off)


def test_unresolvable_guaranteed_mod_is_not_simulatable(rules, ring):
    b, pool = ring
    act = E.resolve_action(rules, "Perfect Essence of the Mind", [], b, pool)
    with pytest.raises(E.NotSimulatable, match="guaranteed"):
        E.compile_steps(rules, b, act)


def _mc(rules, b, pool, item, act, target, n, seed=11):
    ctx = make_context(rules, b, pool, target, "concrete")
    rng = random.Random(seed)
    return sum(target.satisfied(E.sample(ctx, item, act, rng), ctx.sig) for _ in range(n)) / n


@pytest.mark.parametrize("currency,omens,start,target", [
    ("Orb of Alchemy", [], [], LIFE_ANY + FIRE_ANY),
    ("Exalted Orb", ["Omen of Greater Exaltation"], ["ManaT1", "ColdResT1"], LIFE1),
    ("Chaos Orb", [], ["LifeT2", "ManaT1", "ColdResT1", "StrT1"], FIRE_ANY),
])
def test_exact_matches_monte_carlo(rules, ring, currency, omens, start, target):
    b, pool = ring
    item = E.build_item(pool, 80, start, "rare" if start else "normal")
    act = E.resolve_action(rules, currency, omens, b, pool)
    tgt = E.parse_target(target)
    exact = E.odds(rules, b, pool, item, act, tgt, sensitivity=False).probability
    n = 20000
    mc = _mc(rules, b, pool, item, act, tgt, n)
    sigma = math.sqrt(exact * (1 - exact) / n)
    assert abs(mc - exact) <= 3 * sigma + 1e-9, (mc, exact, sigma)


def test_group_projection_equals_concrete(rules, ring):
    b, pool = ring
    tgt = E.parse_target(LIFE1 + FIRE_ANY)
    act = E.resolve_action(rules, "Orb of Alchemy")
    item = ItemState("normal", 80)
    conc = make_context(rules, b, pool, tgt, "concrete")
    grp = make_context(rules, b, pool, tgt, "group")
    p_c = sum(p for s, p in E.apply(conc, item, act).items() if tgt.satisfied(s, conc.sig))
    d_g = E.apply(grp, item, act)
    p_g = sum(p for s, p in d_g.items() if tgt.satisfied(s, grp.sig))
    assert p_g == pytest.approx(p_c)
    assert len(d_g) < len(E.apply(conc, item, act))


def test_sensitivity_range(rules, ring):
    b, pool = ring
    res = E.odds(rules, b, pool, ItemState("normal", 80),
                 E.resolve_action(rules, "Orb of Transmutation"), E.parse_target(LIFE1))
    assert res.low < res.probability < res.high
    assert res.weights_confidence["target_mods"] == "estimated"
    # all-exact target: other mods are exact too except LifeT1/LifeT2 -> scaled the other way
    res2 = E.odds(rules, b, pool, ItemState("normal", 80),
                  E.resolve_action(rules, "Orb of Transmutation"),
                  E.parse_target([{"mod_id": "ColdResT1"}]))
    assert res2.low < res2.probability < res2.high
    exact_pool = [m for m in pool if m.confidence == "exact"]
    res3 = E.odds(rules, b, exact_pool, ItemState("normal", 80),
                  E.resolve_action(rules, "Orb of Transmutation"),
                  E.parse_target([{"mod_id": "ColdResT1"}]))
    assert res3.low == res3.probability == res3.high


EQUAL_POOL = {
    "bases": [{"id": "B", "name": "Eq Ring", "item_class": "Ring", "tags": ["ring"]}],
    "mods": [{"id": "T", "affix": "prefix", "groups": ["T"], "level": 1, "weights": {"ring": 100}}]
    + [{"id": f"P{i}", "affix": "prefix", "groups": [f"P{i}"], "level": 1, "weights": {"ring": 300}}
       for i in range(3)]
    + [{"id": f"S{i}", "affix": "suffix", "groups": [f"S{i}"], "level": 1, "weights": {"ring": 300}}
       for i in range(3)],
}


def test_plan_expected_cost_matches_monte_carlo(rules):
    """Equal neutral weights make the lumped MDP exact, so MC must agree within noise."""
    src = FixtureSource(EQUAL_POOL)
    b = src.base("Eq Ring")
    pool = src.pool(b)
    tgt = E.parse_target([{"mod_id": "T"}])
    acts = [E.resolve_action(rules, n, [], b, pool) for n in
            ("Orb of Transmutation", "Orb of Augmentation", "Regal Orb", "Exalted Orb",
             "Orb of Annulment")]
    costs = [1.0, 1.0, 1.0, 1.0, 1.0]
    start = ItemState("normal", 80)
    res = E.plan(rules, b, pool, start, tgt, acts, costs, restart_cost=1.0)
    assert res.feasible and res.expected_cost > 1
    mc = E.monte_carlo_plan(rules, b, pool, start, tgt, res, runs=3000, seed=5)
    assert mc["left_plan"] == 0 and mc["runs"] == 3000
    assert abs(mc["mean_cost"] - res.expected_cost) <= 3 * mc["stderr"] + 1e-9, (mc, res.expected_cost)
    # the same policy evaluated on the same weights reproduces the optimiser's value
    assert E.evaluate_policy(rules, b, pool, tgt, res) == pytest.approx(res.expected_cost)


def test_plan_unreachable_target(rules, ring):
    b, pool = ring
    tgt = E.parse_target(LIFE1)
    acts = [E.resolve_action(rules, "Orb of Transmutation", [], b, pool)]
    res = E.plan(rules, b, pool, ItemState("normal", 30), tgt, acts, [1.0], restart_cost=None)
    assert not res.feasible


def test_build_item_validates(rules, ring):
    b, pool = ring
    with pytest.raises(E.CraftError, match="share a mod group"):
        E.build_item(pool, 80, ["LifeT1", "LifeT2"], "rare", rules, b)
    with pytest.raises(E.CraftError, match="exceed"):
        E.build_item(pool, 80, ["LifeT1", "ManaT1"], "magic", rules, b)
