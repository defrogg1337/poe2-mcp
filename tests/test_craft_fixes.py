"""Regressions for audit fix wave F7 (A27 desecration, A09 rules, A08 planner maths, A30 patch,
A26 magic items / SSF, A21/A27 price and base warnings). Fixture pools only, no network."""

from __future__ import annotations

import json
import random
from pathlib import Path
from types import SimpleNamespace

import pytest

from poe2mcp import server
from poe2mcp.craft import engine as E
from poe2mcp.craft.model import ItemState, load_rules
from poe2mcp.craft.pool import expected_remaining
from poe2mcp.craft.prices import PriceTable, fetch_prices, reset_price_provider, set_price_provider
from poe2mcp.craft.source import FixtureSource, set_default_source

FIX = Path(__file__).parent / "fixtures" / "craft"
DES = FIX / "desecration_pool.yaml"
TINY = FIX / "tiny_pool.yaml"

# rare staff, 2 prefixes + 2 suffixes: one open slot on each side
STAFF = {"base": "Test Staff", "ilvl": 82, "current_mods": ["FlatPhys", "ElemDmg", "AtkSpd", "Crit"],
         "patch": "0.5"}
ULAMAN_PEN = [{"group": "LightningResistancePenetration"}]


async def call(name: str, args: dict) -> dict:
    res = await server.mcp.call_tool(name, args)
    return json.loads(res.content[0].text)


@pytest.fixture
def des_pool():
    set_default_source(FixtureSource.from_file(DES))
    set_price_provider(None)
    server.load_modules()
    yield
    set_default_source(None)
    reset_price_provider()


@pytest.fixture
def tiny_pool():
    set_default_source(FixtureSource.from_file(TINY))
    set_price_provider(None)
    server.load_modules()
    yield
    set_default_source(None)
    reset_price_provider()


def best_of_3(p: float, draws: int = 3) -> float:
    return 1 - (1 - p) ** draws


# ---- A27-1/2/3/6: desecration is modelled -------------------------------------------------------


async def test_bone_reveal_gives_lord_mod_odds(des_pool):
    """A27-1: any desecrated target was 0.0 'exact'. Prefix side (1/2): pool 100+900+3x500 lord,
    target 500/2500 per offered option, best of 3."""
    out = await call("craft_odds", {**STAFF, "currency": "Preserved Jawbone", "target": ULAMAN_PEN})
    assert out["probability"]["method"] == "exact"
    assert out["probability"]["nominal"] == pytest.approx(0.5 * best_of_3(500 / 2500), abs=1e-5)
    assert out["probability"]["low"] < out["probability"]["nominal"] < out["probability"]["high"]
    assert any("1-(1-p)^3" in n for n in out["model_notes"])


@pytest.mark.parametrize("omens,expected", [
    (["Omen of the Sovereign"], 0.5),                          # Ulaman only: certain on prefix
    (["Omen of Sinistral Necromancy", "Omen of the Sovereign"], 1.0),
    (["Omen of Sinistral Necromancy"], best_of_3(0.2)),
    (["Omen of Sinistral Necromancy", "Omen of Abyssal Echoes"], best_of_3(0.2, 6)),
    (["Omen of the Liege"], 0.0),                              # Amanamu: never an Ulaman mod
])
async def test_lord_side_and_reroll_omens_change_the_odds(des_pool, omens, expected):
    """A27-3: lord omens had no effect; A27-6: Abyssal Echoes was rejected with a bone."""
    out = await call("craft_odds", {**STAFF, "currency": "Preserved Jawbone", "omens": omens,
                                    "target": ULAMAN_PEN})
    assert "error" not in out, out
    assert out["probability"]["nominal"] == pytest.approx(expected, abs=1e-5)


async def test_lord_only_reveal_pool_toggle(des_pool):
    out = await call("craft_odds", {**STAFF, "currency": "Preserved Jawbone", "target": ULAMAN_PEN,
                                    "rules_off": ["desecrated_reveal_normal_pool"]})
    assert out["probability"]["nominal"] == pytest.approx(0.5 * best_of_3(1 / 3), abs=1e-5)


async def test_desecrated_targets_are_matchable(des_pool):
    """A27-2: the exact desecrated text / its group were 'no mod matches' / 'unknown group'."""
    for target in (["(25-40)% chance to build an additional Combo on Hit"],
                   [{"group": "AdditionalComboChance"}]):
        out = await call("craft_odds", {**STAFF, "currency": "Preserved Jawbone",
                                        "target": target})
        assert "error" not in out, out
        assert out["probability"]["nominal"] == pytest.approx(0.5 * best_of_3(500 / 3000),
                                                              abs=1e-5)
    # ordinary currency never rolls a lord mod
    ex = await call("craft_odds", {**STAFF, "currency": "Exalted Orb", "target": ULAMAN_PEN})
    assert ex["probability"]["nominal"] == 0.0


async def test_bone_tiers(des_pool):
    """Gnawed: item level <= 64; Ancient: minimum mod level 40 (PhysPctT2, level 1, is never
    offered)."""
    gnawed = await call("craft_odds", {**STAFF, "currency": "Gnawed Jawbone", "target": ULAMAN_PEN})
    assert "64" in gnawed["error"]
    phys = [{"group": "LocalPhysicalDamagePercent"}]
    args = {**STAFF, "omens": ["Omen of Sinistral Necromancy"], "target": phys}
    pres = await call("craft_odds", {**args, "currency": "Preserved Jawbone"})
    anc = await call("craft_odds", {**args, "currency": "Ancient Jawbone"})
    assert pres["probability"]["nominal"] == pytest.approx(best_of_3(1000 / 2500), abs=1e-5)
    assert anc["probability"]["nominal"] == pytest.approx(best_of_3(100 / 1600), abs=1e-5)
    ex = await call("craft_explain", {"name": "Ancient Jawbone", "patch": "0.5"})
    assert ex["tiers"][0]["min_mod_level"] == 40                     # A27-12


async def test_one_desecrated_limit_and_omen_of_light(des_pool):
    item = {**STAFF, "current_mods": ["FlatPhys", {"id": "UlamanLightPen", "desecrated": True},
                                      "AtkSpd", "Crit"]}
    again = await call("craft_odds", {**item, "currency": "Preserved Jawbone",
                                      "target": [{"group": "AdditionalComboChance"}]})
    assert "desecrated mod" in again["error"]
    light = await call("craft_apply_preview", {**item, "currency": "Orb of Annulment",
                                               "omens": ["Omen of Light"]})
    assert len(light["outcomes"]) == 1 and light["outcomes"][0]["p"] == 1.0
    assert "Ulaman" in light["outcomes"][0]["removed"][0]


async def test_lord_omen_without_lord_mods_is_refused(des_pool):
    low = await call("craft_odds", {**STAFF, "ilvl": 60, "currency": "Preserved Jawbone",
                                    "omens": ["Omen of the Sovereign"],
                                    "target": [{"group": "LocalPhysicalDamagePercent"}]})
    assert "Ulaman" in low["error"] and "item level 60" in low["error"]


async def test_bone_plan_matches_monte_carlo(des_pool):
    out = await call("craft_plan", {**STAFF, "target_mods": ULAMAN_PEN, "allow_restart": False,
                                    "mc_runs": 400, "currencies": [
                                        "Preserved Jawbone", "Orb of Annulment + Omen of Light"]})
    assert out["feasible"], out
    jaw = out["expected_uses"]["Preserved Jawbone"]
    assert jaw == pytest.approx(1 / (0.5 * best_of_3(0.2)), rel=0.15)
    assert out["reliability"]["model_vs_monte_carlo"] == "agree"


# ---- A09: rules data ---------------------------------------------------------------------------


async def test_flasks_cannot_become_rare(des_pool):
    """A09-1: Alchemy turned a flask into a 4-mod rare."""
    alch = await call("craft_apply_preview", {"base": "Test Flask", "ilvl": 80, "rarity": "normal",
                                              "currency": "Orb of Alchemy"})
    assert "at most magic" in alch["error"]
    regal = await call("craft_apply_preview", {"base": "Test Flask", "ilvl": 80,
                                               "current_mods": ["FlaskLife"],
                                               "currency": "Regal Orb"})
    assert "at most magic" in regal["error"]
    ok = await call("craft_apply_preview", {"base": "Test Flask", "ilvl": 80, "rarity": "normal",
                                            "currency": "Orb of Transmutation"})
    assert "error" not in ok and ok["outcomes"][0]["rarity"] == "magic"


@pytest.mark.parametrize("patch", ["0.5", "1.0"])
def test_drop_disabled_omens_not_in_default_plans(patch):
    """A09-2: Sinistral/Dextral Coronation and Alchemy, Greater Annulment (drop-disabled) and the
    Standard-only Homogenising omens were obtainable and planned."""
    rules = load_rules(patch)
    gone = {"omen_of_sinistral_coronation", "omen_of_dextral_coronation",
            "omen_of_sinistral_alchemy", "omen_of_dextral_alchemy", "omen_of_greater_annulment",
            "omen_of_homogenising_exaltation", "omen_of_homogenising_coronation"}
    assert all(not rules.omens[o].obtainable for o in gone)
    src = FixtureSource.from_file(TINY)
    b = src.base("Test Ring")
    acts = E.default_plan_actions(rules, b, src.pool(b), True, "thorough")
    assert acts and not {o for a in acts for o in a.omen_ids} & gone
    assert any(a.omen_ids for a in acts)                  # other omens still planned


async def test_unobtainable_omen_listed_explicitly_is_planned_with_a_warning(tiny_pool):
    out = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "mc_runs": 20,
                                    "target_mods": ["life"], "currencies": [
                                        "Orb of Transmutation", "Regal Orb + Omen of Sinistral Coronation"]})
    assert any("no longer drop" in w for w in out["warnings"])
    ex = await call("craft_explain", {"name": "Omen of Greater Annulment"})
    assert ex["obtainable"] is False and "obtainable_note" in ex


def test_rule_data_fixes():
    r = load_rules("0.5")
    blazing = r.currencies["blazing_flux"].tiers[0].ops[0]            # A09-4
    assert set(blazing["filter_any"]) == {"tag:cold_resistance", "tag:lightning_resistance"}
    assert "multi_element_resistance" in blazing["exclude"]
    void = load_rules("1.0").currencies["void_flux"].tiers[0].ops[0]
    assert "tag:chaos_resistance" not in void["filter_any"]
    vaal = r.currencies["vaal_orb"].tiers[0].ops[0]["outcome_table"]  # A09-5
    assert {"gem", "flask_charm", "waystone"} <= set(vaal)
    assert "add_quality" not in json.dumps(vaal["equipment_non_unique"])
    for j in ("lesser_jewellers_orb", "greater_jewellers_orb", "perfect_jewellers_orb"):
        assert "item_with_granted_skill" in r.currencies[j].tiers[0].applies_to["classes"]
    status = {c["rule"]: c for c in r.contested_status()}             # A09-6 / A27
    for name in ("crafted_mods_max", "desecrated_mods_max"):
        assert status[name]["confidence"] == "verified" and status[name]["contested"] is False
        assert "3932540" in status[name]["source"]
    assert status["homogenising_shared_tag"]["contested"] is True


async def test_rules_status_lists_what_is_not_simulatable(tiny_pool):
    st = await call("craft_rules_status", {"patch": "0.5"})
    names = {n for row in st["not_simulatable"] for n in row["items"]}
    assert {"Vaal Orb", "Orb of Chance", "Blazing Flux"} <= names
    assert any("Desecration" in n for n in st["modelling_notes"])


# ---- A30-3: patch argument ---------------------------------------------------------------------


async def test_patch_versions_are_normalised_or_rejected(tiny_pool):
    for given, want in (("0.5.5.10", "0.5"), ("1.0.0", "1.0"), ("0.5", "0.5")):
        st = await call("craft_rules_status", {"patch": given})
        assert st["patch"] == want and st["status"] != "builtin", st
    bad = await call("craft_rules_status", {"patch": "banana"})
    assert "patch must be one of" in bad["error"]
    odds = await call("craft_odds", {"base": "Test Ring", "ilvl": 80, "currency": "Exalted Orb",
                                     "current_mods": ["ManaT1"], "target": ["life"], "patch": "9.9"})
    assert "patch must be one of" in odds["error"]
    off = await call("craft_rules_status", {"rules_off": ["no_such_rule"]})
    assert "unknown rules_off" in off["error"]


# ---- A26-1: magic item from plain Ctrl+C -------------------------------------------------------


async def test_plain_magic_item_text_finds_its_base(tiny_pool):
    text = ("Item Class: Rings\nRarity: Magic\nRotund Test Ring of the Drake\n--------\n"
            "Item Level: 80\n--------\n+52 to maximum Life\n+18% to Fire Resistance\n")
    out = await call("craft_apply_preview", {"item_text": text, "currency": "Regal Orb", "top": 1})
    assert "error" not in out, out
    assert out["base"] == "Test Ring" and out["item"]["rarity"] == "magic"


# ---- A08: planner maths ------------------------------------------------------------------------

SKEWED = {"bases": [{"id": "S/Ring", "name": "Skew Ring", "item_class": "Ring", "tags": ["ring"]}],
          "mods": [
              {"id": "T", "affix": "prefix", "groups": ["T"], "weights": {"ring": 100}},
              {"id": "P1", "affix": "prefix", "groups": ["P1"], "weights": {"ring": 2000}},
              {"id": "P2", "affix": "prefix", "groups": ["P2"], "weights": {"ring": 100}},
              {"id": "P3", "affix": "prefix", "groups": ["P3"], "weights": {"ring": 20}},
              {"id": "S1", "affix": "suffix", "groups": ["S1"], "weights": {"ring": 3000}},
              {"id": "S2", "affix": "suffix", "groups": ["S2"], "weights": {"ring": 50}},
              {"id": "S3", "affix": "suffix", "groups": ["S3"], "weights": {"ring": 10}}]}


def test_bucket_availability_is_weight_biased():
    """A08-1: k neutral groups on the item are probably the heavy ones."""
    assert expected_remaining((1.0, 1.0, 1.0, 1.0), 1) == pytest.approx(3.0)     # equal: exact
    ws = (20.0, 100.0, 2000.0)
    rng = random.Random(1)
    for k in (1, 2):
        sims = []
        for _ in range(20000):
            left = list(ws)
            for _ in range(k):
                i = rng.choices(range(len(left)), weights=left)[0]
                left.pop(i)
            sims.append(sum(left))
        assert expected_remaining(ws, k) == pytest.approx(sum(sims) / len(sims), rel=0.03)


def test_skewed_pool_plan_cost_matches_monte_carlo():
    """A08-1/4: on skewed neutral weights the lumped model was 8x off its own policy's cost
    (mean-group-weight bucket: 14.3 vs MC 1.6); now within ~10 % (craft_plan switches the
    headline to MC beyond that)."""
    src = FixtureSource(SKEWED)
    b = src.base("Skew Ring")
    pool = src.pool(b)
    rules = load_rules("0.5")
    tgt = E.parse_target([{"group": "T"}])
    acts = E.default_plan_actions(rules, b, pool, False)
    res = E.plan(rules, b, pool, ItemState("normal", 80), tgt, acts, [1.0] * len(acts), 1.0)
    mc = E.monte_carlo_plan(rules, b, pool, ItemState("normal", 80), tgt, res, runs=3000)
    assert res.expected_cost == pytest.approx(mc["mean_cost"], rel=0.15), (res.expected_cost, mc)


def test_whittling_plans_keep_mod_levels():
    """A08-3: lumped buckets have no levels, so Whittling transitions were wrong in plans."""
    src = FixtureSource.from_file(TINY)
    b = src.base("Test Ring")
    pool = src.pool(b)
    rules = load_rules("0.5")
    tgt = E.parse_target([{"group": "ColdResistance"}])
    whit = E.resolve_action(rules, "Chaos Orb", ["Omen of Whittling"], b, pool)
    ctx = E.plan_context(rules, b, pool, tgt, [whit])
    assert ctx.projection.mode == "group" and ctx.projection.keep_levels
    assert E.plan_context(rules, b, pool, tgt, [E.resolve_action(rules, "Chaos Orb", [], b, pool)]
                          ).projection.mode == "lumped"


def test_reliability_flags_model_cost_off_beyond_noise():
    """A08-2: a 48 % overestimate was reported as 'agrees' (25 % slack)."""
    from poe2mcp.tools import craft as T

    class R:
        expected_cost = 43.4

    off = T._reliability(R(), {"runs": 1000, "left_plan": 0, "mean_cost": 29.3, "stderr": 0.95})
    assert off["model_vs_monte_carlo"] == "disagree" and "headline uses Monte-Carlo" in \
        off["explanation"]
    near = T._reliability(R(), {"runs": 1000, "left_plan": 0, "mean_cost": 42.0, "stderr": 0.95})
    assert near["model_vs_monte_carlo"] == "agree"


async def test_headline_follows_monte_carlo_when_model_disagrees(tiny_pool, monkeypatch):
    real = E.monte_carlo_plan

    def half(*a, **k):
        out = real(*a, **k)
        out.update(mean_cost=out["mean_cost"] / 2, stderr=0.001,
                   expected_uses={n: v / 2 for n, v in out["expected_uses"].items()})
        return out
    monkeypatch.setattr(E, "monte_carlo_plan", half)
    prices = {"Orb of Transmutation": 1.0, "Orb of Augmentation": 1.0, "Regal Orb": 1.0,
              "Exalted Orb": 1.0, "Orb of Alchemy": 1.0, "Chaos Orb": 1.0, "Orb of Annulment": 1.0}
    out = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "mc_runs": 200,
                                    "base_cost": 1.0, "prices": prices, "target_mods": ["life T1"],
                                    "currencies": list(prices)})
    assert out["headline_source"] == "monte_carlo", out
    # MC mean + the starting base (base_cost 1), which the headline always includes
    assert out["headline"]["cost"] == pytest.approx(out["monte_carlo"]["mean_cost"] + 1.0,
                                                    rel=0.02)
    assert out["model_expected_cost"]["nominal"] > out["headline"]["cost"]
    assert any("Monte-Carlo" in w for w in out["warnings"])


# ---- A21/A27-4/5: thin prices, impractical base counts; A26-10 no fetch when user-priced -------


async def test_thin_prices_are_flagged_in_steps(tiny_pool):
    class Thin:
        async def price_of(self, name, category=None):
            if name == "Divine Orb":
                return {"name": name, "exalted": 300.0, "divine": 1.0, "match": "exact",
                        "volume": 900.0, "volume_unit": "divine"}
            if name == "Orb of Transmutation":                   # ~1 unit/day traded: thin
                return {"name": name, "exalted": 0.5, "divine": 0.5 / 300, "match": "exact",
                        "volume": 0.002, "volume_unit": "divine"}
            # CR3-07: a cheap staple trading 90 units/day is under 0.5 divine/day in value
            # but NOT thin (the old value-only rule flagged it)
            return {"name": name, "exalted": 1.0, "divine": 1 / 300, "match": "exact",
                    "volume": 0.3, "volume_unit": "divine"}
    set_price_provider(Thin())
    out = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "mc_runs": 20, "base_cost": 1,
                                    "target_mods": ["life"], "currencies": [
                                        "Orb of Transmutation", "Orb of Augmentation"]})
    assert out["prices"]["used"]["Orb of Transmutation"]["thin"] is True
    assert "thin" not in out["prices"]["used"]["Orb of Augmentation"]
    assert any(s.get("thin_price") == ["Orb of Transmutation"] for s in out["steps"])
    assert out["headline"]["thin_prices"] == ["Orb of Transmutation"]


def test_impractical_base_count_is_flagged():
    from poe2mcp.tools import craft as T

    S = SimpleNamespace(parsed=None, ilvl=82, base=SimpleNamespace(name="Razor Quarterstaff"))
    out: dict = {}
    table = PriceTable(unit="exalted", values={"Orb of Transmutation": 0.1})
    T._cost_report(out, S, {"Orb of Transmutation": 3200.0, "fresh base (restart)": 3199.0},
                   ItemState("normal", 82), table, True, (0.003, "user"),
                   {"nominal": 330.0, "low": 300.0, "high": 400.0, "unit": "exalted"}, "exalted")
    assert out["bases_needed"]["practical"] is False
    assert out["headline"]["practical"] is False and "3200" in out["headline_note"]


async def test_no_price_lookup_when_everything_is_user_priced():
    class Spy:
        calls = 0

        async def price_of(self, name, category=None):
            Spy.calls += 1
            return None
    t = await fetch_prices(["Chaos Orb"], Spy(), "exalted", {"Chaos Orb": 2.0})
    assert Spy.calls == 0 and t.get("Chaos Orb") == 2.0
