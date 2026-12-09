"""Regressions from scenario R2-C (docs/scenarios/R2-C-craft.md): group names, ES essences,
time budget, honest cost output, base prices, catalyst names, rules diff."""

from __future__ import annotations

import json
import math
import time
from pathlib import Path

import pytest

from poe2mcp import config, server
from poe2mcp.craft import engine as E
from poe2mcp.craft.model import ItemState, load_rules
from poe2mcp.craft.prices import reset_price_provider, set_price_provider
from poe2mcp.craft.source import FixtureSource, set_default_source

FIX = Path(__file__).parent / "fixtures" / "craft" / "tiny_pool.yaml"
REAL = pytest.mark.skipif(not config.GAME_DB.exists(), reason="game.db not ingested")


class Prices:
    """poe.ninja stand-in (exalted); names not in the table are unlisted."""

    def __init__(self, table: dict[str, float]):
        self.table = table
        self.calls: list[tuple[str, str | None]] = []

    async def price_of(self, name: str, category: str | None = None):
        self.calls.append((name, category))
        if name == "Divine Orb":
            return {"name": name, "exalted": 400.0, "divine": 1.0, "match": "exact"}
        v = self.table.get(name)
        return {"name": name, "exalted": v, "divine": v / 400, "match": "exact"} if v else None


async def call(name: str, args: dict) -> tuple[dict, str]:
    res = await server.mcp.call_tool(name, args)
    text = res.content[0].text
    return json.loads(text), text


@pytest.fixture
def fixture_pool():
    set_default_source(FixtureSource.from_file(FIX))
    set_price_provider(None)
    server.load_modules()
    yield
    set_default_source(None)
    reset_price_provider()


@pytest.fixture
def real_db():
    set_default_source(None)
    set_price_provider(None)
    server.load_modules()
    yield
    reset_price_provider()


# ---- 1. one group vocabulary: mods_for_base names work in craft tools ------------------------


@REAL
@pytest.mark.parametrize("base", ["Sacramental Robe", "Gemini Bow"])
async def test_every_mods_for_base_group_is_a_valid_target(real_db, base):
    """R2-C #28/#29: 'unknown mod group LocalEnergyShieldPercent' although mods_for_base listed
    it. Cause: mods_for_base groups by mods_by_base.mod_group (RePoE 'type' = tier ladder), the
    engine by RePoE 'groups' (exclusivity: DefencesPercent / BaseLocalDefences)."""
    from poe2mcp.craft import resolve as R
    from poe2mcp.craft.source import get_default_source

    listed, _ = await call("mods_for_base", {"base": base, "limit": 200})
    names = [g["group"] for g in listed["groups"]]
    assert names
    src = get_default_source()
    pool = src.pool(src.base(base))
    for name in names:
        tr = R.resolve_targets(pool, [{"group": name}])
        assert not E.unmatched_clauses(E.Target(tuple(tr.clauses)), pool, 100), name


@REAL
async def test_es_body_ladder_and_engine_group_names_agree(real_db):
    common = {"base": "Sacramental Robe", "ilvl": 82, "currency": "Orb of Transmutation"}
    by_ladder, _ = await call("craft_odds", {**common, "target": [
        {"group": "LocalEnergyShieldPercent", "max_tier": 2}]})
    by_engine, _ = await call("craft_odds", {**common, "target": [
        {"group": "DefencesPercent", "max_tier": 2}]})
    assert "error" not in by_ladder, by_ladder
    assert by_ladder["probability"]["nominal"] == by_engine["probability"]["nominal"] > 0
    flat, _ = await call("craft_odds", {**common, "target": ["LocalEnergyShield"]})
    assert "error" not in flat and flat["recognized"]["target"][0]["how"] == "group name"
    # responses use the mods_for_base names
    assert flat["recognized"]["target"][0]["groups"] == ["LocalEnergyShield"]
    # an exact tier line means that tier (or better), not the whole group (R2-C minor)
    t2, _ = await call("craft_odds", {**common, "target": ["(92-100)% increased Energy Shield"]})
    assert t2["probability"]["nominal"] == pytest.approx(by_ladder["probability"]["nominal"])


@REAL
async def test_weapon_plan_with_mods_for_base_groups(real_db):
    out, text = await call("craft_plan", {
        "base": "Gemini Bow", "ilvl": 82, "mc_runs": 30, "max_seconds": 10,
        "target_mods": [{"group": "LocalPhysicalDamagePercent", "max_tier": 2},
                        {"group": "LocalIncreasedAttackSpeed", "max_tier": 3}]})
    assert "error" not in out, out
    assert out["feasible"] and out["first_action"]["use"]
    assert "NaN" not in text


@REAL
async def test_bow_item_text_shows_mods_for_base_group_names(real_db):
    text = """Item Class: Bows
Rarity: Rare
Grim Thirst
Gemini Bow
--------
Item Level: 82
--------
175% increased Physical Damage
18% increased Attack Speed
"""
    out, _ = await call("craft_apply_preview", {"item_text": text, "currency": "Exalted Orb",
                                                "top": 1})
    assert "error" not in out, out
    groups = {r["group"] for r in out["recognized"]["item"]}
    assert groups == {"LocalPhysicalDamagePercent", "LocalIncreasedAttackSpeed"}


def test_unknown_target_keys_are_rejected(fixture_pool):
    from poe2mcp.craft import resolve as R
    src = FixtureSource.from_file(FIX)
    pool = src.pool(src.base("Test Ring"))
    with pytest.raises(R.ResolveError, match="fractured"):
        R.resolve_targets(pool, [{"group": "IncreasedLife", "fractured": True}])
    with pytest.raises(R.ResolveError, match="IncreasedLife"):
        R.resolve_targets(pool, [{"group": "NoSuchGroup"}])


# ---- 2. hybrid-defence essences on armour subtypes, guaranteed_mods, skip not abort ----------


@REAL
@pytest.mark.parametrize("base,mod_id", [
    ("Sacramental Robe", "LocalIncreasedEnergyShieldPercent5"),           # int
    ("Steel Plate", "LocalIncreasedPhysicalDamageReductionRatingPercent5"),  # str
    ("Leather Vest", "LocalIncreasedEvasionRatingPercent5"),               # dex
    ("Chain Mail", "LocalIncreasedArmourAndEvasion5"),                     # str/dex
    ("Plate Vest", "LocalIncreasedArmourAndEnergyShield5"),                # str/int
])
def test_essence_of_enhancement_maps_to_the_base_defence(base, mod_id):
    from poe2mcp.craft.source import GameRepoSource
    src = GameRepoSource.open()
    b = src.base(base)
    rules = load_rules("0.5")
    act = E.resolve_action(rules, "Greater Essence of Enhancement", [], b, src.pool(b), None,
                           src.essence_mods())
    E.compile_steps(rules, b, act)
    assert act.guaranteed is not None and act.guaranteed.id == mod_id


@REAL
async def test_explain_enhancement_on_es_body_is_usable(real_db):
    out, _ = await call("craft_explain", {"name": "Greater Essence of Enhancement",
                                          "base": "Sacramental Robe"})
    assert out["on_base"]["usable"] is True
    assert out["on_base"]["adds"]["group"] == "LocalEnergyShieldPercent"


async def test_unresolvable_essence_is_skipped_and_guaranteed_mods_overrides(fixture_pool):
    """R2-C #30: one essence whose mod could not be resolved aborted the whole plan ('pass the
    mod id') and craft_plan had no argument for it."""
    base = {"base": "Test Gloves", "ilvl": 80, "mc_runs": 20, "target_mods": ["life"],
            "currencies": ["Orb of Transmutation", "Orb of Augmentation",
                           "Greater Essence of Enhancement"]}
    out, _ = await call("craft_plan", base)
    assert out["feasible"], out
    sk = out["skipped_currencies"]
    assert sk[0]["currency"] == "Greater Essence of Enhancement"
    assert "guaranteed_mods" in sk[0]["why"]
    assert any("Greater Essence of Enhancement" in w for w in out["warnings"])
    over, _ = await call("craft_plan", {**base, "guaranteed_mods": {
        "Greater Essence of Enhancement": "LifeT2"}})
    assert "skipped_currencies" not in over, over
    assert over["actions_considered"] == 3
    bad, _ = await call("craft_plan", {**base, "guaranteed_mods": {"Essence of the Body": "x"}})
    assert "not listed" in bad["error"]


async def test_inapplicable_essence_is_skipped_not_fatal(fixture_pool):
    out, _ = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "mc_runs": 20,
                                       "target_mods": ["life"],
                                       "currencies": ["Orb of Transmutation",
                                                      "Greater Essence of the Body"]})
    assert out["feasible"], out
    assert "cannot be used on Ring" in out["skipped_currencies"][0]["why"]


# ---- 3. hard time budget -----------------------------------------------------------------------


@REAL
async def test_es_body_plan_with_essences_honours_max_seconds(real_db):
    """R2-C #33: 44 s with max_seconds=15, Monte-Carlo 0 runs, NaN in the JSON."""
    set_price_provider(Prices({
        "Orb of Transmutation": 0.3, "Greater Orb of Transmutation": 1.5,
        "Orb of Augmentation": 0.3, "Regal Orb": 0.8, "Exalted Orb": 1.0,
        "Greater Exalted Orb": 20.0, "Perfect Exalted Orb": 500.0, "Chaos Orb": 160.0,
        "Greater Chaos Orb": 300.0, "Orb of Annulment": 140.0, "Greater Essence of the Body": 30,
        "Greater Essence of Insulation": 5.0, "Greater Essence of Enhancement": 41.0,
        "Omen of Sinistral Exaltation": 300.0, "Omen of Dextral Exaltation": 300.0}))
    out, text = await call("craft_plan", {
        "base": "Sacramental Robe", "ilvl": 82, "base_cost": 1,
        "target_mods": [{"group": "LocalEnergyShieldPercent", "max_tier": 2},
                        {"group": "LocalEnergyShield", "max_tier": 2},
                        {"group": "IncreasedLife", "max_tier": 3},
                        {"any_of": ["fire res", "cold res", "lightning res"]}],
        "currencies": ["Orb of Transmutation", "Greater Orb of Transmutation",
                       "Orb of Augmentation", "Regal Orb", "Exalted Orb", "Greater Exalted Orb",
                       "Perfect Exalted Orb", "Chaos Orb", "Greater Chaos Orb",
                       "Orb of Annulment", "Greater Essence of the Body",
                       "Greater Essence of Insulation", "Greater Essence of Enhancement",
                       "Omen of Sinistral Exaltation", "Omen of Dextral Exaltation"]})
    # contract, not wall clock (A02: absolute timings failed on a loaded machine)
    assert "NaN" not in text and "Infinity" not in text
    assert out["seconds"] <= 15.0 + 2.0, (out.get("seconds"), out.get("timings"))
    # a solvable case: a 'too slow' error is the regression itself, not an excuse (CR8-1)
    assert "error" not in out, (out.get("error"), out.get("tried"))
    assert out["timings"] and out["headline"] is not None and out["price_coverage"] >= 0.9


def test_planner_deadline_and_iterative_solver(monkeypatch):
    """The policy search honours its deadline, and the large-chain (iterative) solver agrees
    with the dense one."""
    src = FixtureSource.from_file(FIX)
    b = src.base("Test Ring")
    pool = src.pool(b)
    rules = load_rules("0.5")
    tgt = E.parse_target([{"group": "IncreasedLife", "max_tier": 1},
                          {"group": "FireResistance", "max_tier": 1}])
    acts = E.default_plan_actions(rules, b, pool, with_tiers_and_omens=False)
    costs = [1.0] * len(acts)
    dense = E.plan(rules, b, pool, ItemState("normal", 80), tgt, acts, costs, 1.0)
    monkeypatch.setattr(E, "DENSE_MAX", 1)
    iterative = E.plan(rules, b, pool, ItemState("normal", 80), tgt, acts, costs, 1.0)
    assert iterative.expected_cost == pytest.approx(dense.expected_cost, rel=1e-6)
    with pytest.raises(E.PlanTimeout):
        E.plan(rules, b, pool, ItemState("normal", 80), tgt, acts, costs, 1.0,
               deadline=time.monotonic() - 1)


# ---- 4. no NaN, honest headline, left-out lists match the plan ---------------------------------


def test_monte_carlo_without_runs_has_no_nan():
    src = FixtureSource.from_file(FIX)
    b = src.base("Test Ring")
    pool = src.pool(b)
    rules = load_rules("0.5")
    tgt = E.parse_target([{"group": "IncreasedLife"}])
    acts = E.default_plan_actions(rules, b, pool, with_tiers_and_omens=False)
    res = E.plan(rules, b, pool, ItemState("normal", 80), tgt, acts, [1.0] * len(acts), 1.0)
    mc = E.monte_carlo_plan(rules, b, pool, ItemState("normal", 80), tgt, res, runs=50,
                            budget=5, deadline=time.monotonic() - 1)
    assert mc["runs"] == 0 and mc["mean_cost"] is None and mc["no_statistics"]
    json.dumps(mc, allow_nan=False)
    from poe2mcp.tools import craft as T
    rel = T._reliability(res, mc)
    assert rel["verdict"] == "unchecked"
    assert T._finite({"a": [math.nan, 1.0, math.inf]}) == {"a": [None, 1.0, None]}


async def test_headline_needs_priced_uses(fixture_pool):
    """R2-C #31: '0.33 div' headline while the plan needed thousands of unpriced Transmutes and
    bases; left_out listed actions the steps used."""
    set_price_provider(Prices({"Orb of Augmentation": 0.5, "Regal Orb": 0.8,
                               "Exalted Orb": 1.0}))
    cur = ["Orb of Transmutation", "Orb of Augmentation", "Regal Orb", "Exalted Orb"]
    out, text = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "mc_runs": 50,
                                          "currencies": cur, "target_mods": ["life T1"]})
    assert out["feasible"], out
    assert out["headline"] is None and "priced" in out["headline_note"]
    assert "expected_cost" not in out and out["price_coverage"] < 0.9
    assert out["unpriced_counts"]["Orb of Transmutation"] > 0
    assert out["unpriced_counts"]["Test Ring (fresh base)"] == out["bases_needed"]["count"]
    # listed explicitly = planned, so never reported as left out
    assert "left_out_unpriced_actions" not in out
    assert "NaN" not in text
    # with every item priced (base included) there is one figure
    priced, _ = await call("craft_plan", {
        "base": "Test Ring", "ilvl": 80, "mc_runs": 50, "currencies": cur,
        "prices": {"Orb of Transmutation": 0.2}, "base_cost": 0.1, "target_mods": ["life T1"]})
    assert priced["headline"]["cost"] == priced["expected_cost"]["nominal"] > 0
    assert priced["price_coverage"] == 1.0 and priced["unpriced_counts"] == {}
    bases = priced["bases_needed"]
    # the starting base is bought too: headline = model cost + one base
    assert bases["includes_starting_base"] and bases["count"] >= 1


# ---- 5. base price from the price source ---------------------------------------------------------


async def test_base_price_is_looked_up(fixture_pool):
    prices = Prices({"Orb of Transmutation": 0.2, "Orb of Augmentation": 0.5, "Regal Orb": 0.8,
                     "Exalted Orb": 1.0, "Test Ring": 2.0})
    set_price_provider(prices)
    out, _ = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "mc_runs": 30,
                                       "currencies": ["Orb of Transmutation", "Regal Orb",
                                                      "Orb of Augmentation", "Exalted Orb"],
                                       "target_mods": ["life T1"]})
    assert out["bases_needed"]["price"] == 2.0
    assert out["bases_needed"]["price_source"] == "poe.ninja"
    assert ("Test Ring", None) in prices.calls


# ---- 6. catalyst names -----------------------------------------------------------------------------


def test_catalyst_names_resolve():
    from poe2mcp.tools import craft as T
    rules = load_rules("0.5")
    assert T._catalyst_kind(rules, "Tul's Catalyst") == "cold"
    assert T._catalyst_kind(rules, "Refined Esh's Catalyst") == "lightning"
    assert T._catalyst_kind(rules, "Carapace Catalyst") == "defences"
    assert T._catalyst_kind(rules, "cold") == "cold"
    with pytest.raises(T._Fail, match="Tul's Catalyst"):
        T._catalyst_kind(rules, "Banana Catalyst")


async def test_catalyst_name_in_craft_odds(fixture_pool):
    out, _ = await call("craft_odds", {"base": "Test Ring", "ilvl": 80, "quality": 20,
                                       "catalyst": "Tul's Catalyst", "currency": "Exalted Orb",
                                       "omens": ["Omen of Catalysing Exaltation"],
                                       "current_mods": ["ManaT1"], "rarity": "rare",
                                       "target": ["cold res"]})
    assert "error" not in out, out
    # the catalyst restricts the add to cold mods: the only cold mod is ColdResT1
    assert out["probability"]["nominal"] == pytest.approx(1.0)


# ---- 7. rules diff 0.5 -> 1.0 ------------------------------------------------------------------------


async def test_rules_status_diff(fixture_pool):
    out, _ = await call("craft_rules_status", {"patch": "1.0", "diff_from": "0.5"})
    d = out["diff"]
    assert d["from"] == "0.5" and d["to"] == "1.0"
    changed = {c["id"]: c for c in d["changed"]}
    # Verified against the official 1.0.0 notes (pathofexile2.com post 683): fluxes keep their
    # names ("Solvent" was a mirror mistranslation) and the Fracturing Orb change is confirmed.
    assert "fracturing_orb" in changed and changed["fracturing_orb"]["confidence"] == "verified"
    assert changed["blazing_flux"]["name"] == "Blazing Flux"
    assert not changed["blazing_flux"].get("previous_name")
    assert any(a["id"] == "reforging_forgemark" for a in d["added"])
    assert any(i["id"] == "illusion_rune" for i in d["info_only"] + d["removed"])
    assert any(lim["name"] == "desecrated_mods_fracturable" for lim in d["limits_changed"])
    assert "Fracturing Orb" not in out["unverified"]["currencies"]
    assert any("Bloodvial" in c for c in out["unverified"]["currencies"])
    assert out["patch_detail"] != "0.5.5h"
    plain, _ = await call("craft_rules_status", {"patch": "1.0"})
    assert plain["unverified"]["currencies"] and "diff_from" in plain["hint"]
