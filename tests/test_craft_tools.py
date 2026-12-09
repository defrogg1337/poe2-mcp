"""craft_* MCP tools on the fixture pool (no network: price provider forced off or faked)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from poe2mcp import server
from poe2mcp.craft.prices import fetch_prices, reset_price_provider, set_price_provider
from poe2mcp.craft.source import FixtureSource, set_default_source

FIX = Path(__file__).parent / "fixtures" / "craft" / "tiny_pool.yaml"

# Ctrl+Alt+C text of a ring on the fixture pool (Rotund = LifeT2, of the Drake = FireResT2).
RING_ADVANCED = """Item Class: Rings
Rarity: Rare
Doom Loop
Test Ring
--------
Item Level: 80
--------
{ Prefix Modifier "Rotund" (Tier: 2) — Life }
+52(40-60) to maximum Life
{ Prefix Modifier "Mazarine" (Tier: 1) — Mana }
+33(30-40) to maximum Mana
{ Suffix Modifier "of the Drake" (Tier: 2) — Elemental, Fire, Resistance }
+18(16-20)% to Fire Resistance
"""
RING_PLAIN = """Item Class: Rings
Rarity: Rare
Doom Loop
Test Ring
--------
Item Level: 80
--------
+52 to maximum Life
+33 to maximum Mana
+18% to Fire Resistance
"""


class FakePrices:
    """poe.ninja stand-in: exalted prices per name; records lookups (and their categories)."""

    def __init__(self, table: dict[str, float], fuzzy: dict[str, str] | None = None,
                 slow: set[str] | None = None):
        self.table, self.fuzzy, self.slow = table, fuzzy or {}, slow or set()
        self.calls: list[tuple[str, str | None]] = []

    async def price_of(self, name: str, category: str | None = None):
        self.calls.append((name, category))
        if name in self.slow:
            await asyncio.sleep(5)
        if name in self.fuzzy:
            return {"name": self.fuzzy[name], "exalted": 99.0, "divine": 0.3, "match": "fuzzy"}
        if name == "Divine Orb":
            return {"name": name, "exalted": 300.0, "divine": 1.0, "chaos": 2.0, "match": "exact",
                    "league": "Test", "fetched_at": "2026-12-08T00:00:00Z"}
        if name in self.table:
            ex = self.table[name]
            return {"name": name, "exalted": ex, "divine": ex / 300, "chaos": ex / 150,
                    "match": "exact"}
        return None


@pytest.fixture(autouse=True)
def fixture_source():
    set_default_source(FixtureSource.from_file(FIX))
    set_price_provider(None)
    server.load_modules()
    yield
    set_default_source(None)
    reset_price_provider()


async def call(name: str, args: dict) -> dict:
    res = await server.mcp.call_tool(name, args)
    return json.loads(res.content[0].text)


async def test_tools_registered():
    assert "poe2mcp.tools.craft" in server.LOADED, server.FAILED
    names = {t.name for t in await server.mcp.list_tools()}
    assert {"craft_odds", "craft_apply_preview", "craft_plan", "craft_explain",
            "craft_rules_status"} <= names


async def test_craft_odds_reports_patch_confidence_and_range():
    out = await call("craft_odds", {"base": "Test Ring", "ilvl": 80, "currency": "Exalted Orb",
                                    "omens": ["Omen of Sinistral Exaltation"],
                                    "current_mods": ["ManaT1", "ColdResT1", "StrT1"],
                                    "target": [{"group": "IncreasedLife", "max_tier": 1}],
                                    "patch": "0.5"})
    assert out["patch"] == "0.5"
    pr = out["probability"]
    assert pr["nominal"] == pytest.approx(100 / 800, abs=1e-5)
    assert pr["low"] < pr["nominal"] < pr["high"] and pr["method"] == "exact"
    assert out["weights_confidence"]["target_mods"] == "estimated"
    assert {r["item"] for r in out["rules"]} == {"Exalted Orb", "Omen of Sinistral Exaltation"}


async def test_craft_odds_errors_are_explained():
    out = await call("craft_odds", {"base": "Test Ring", "ilvl": 80, "currency": "Exalted Orbb",
                                    "target": ["life"]})
    assert "unknown currency" in out["error"] and "Exalted Orb" in out["error"]
    out = await call("craft_odds", {"base": "Test Ring", "ilvl": 80, "currency": "Vaal Orb",
                                    "target": ["life"], "current_mods": ["ManaT1"]})
    assert "corrupt" in out["error"]
    out = await call("craft_odds", {"base": "Test Ring", "ilvl": 80, "currency": "Chaos Orb",
                                    "target": ["chaos damage"], "current_mods": ["ManaT1"]})
    assert "no mod" in out["error"]


# ---- item 4: human input ---------------------------------------------------------------------


@pytest.mark.parametrize("text", [RING_ADVANCED, RING_PLAIN])
async def test_craft_odds_accepts_item_text(text):
    """S3 run 50-52: item_text was rejected, mod lines/affix names were 'not in pool'."""
    out = await call("craft_odds", {"item_text": text, "currency": "Exalted Orb",
                                    "omens": ["Omen of Dextral Exaltation"],
                                    "target": ["cold res"]})
    assert "error" not in out, out
    assert out["base"] == "Test Ring" and out["ilvl"] == 80
    got = {r["mod_id"] for r in out["recognized"]["item"]}
    assert got == {"LifeT2", "ManaT1", "FireResT2"}
    assert all(r["how"] for r in out["recognized"]["item"])
    # suffix-only exalt on a ring with one suffix: cold 1000 / (1000 + 500 str) (fire taken)
    assert out["probability"]["nominal"] == pytest.approx(1000 / 1500, abs=1e-5)
    assert out["recognized"]["target"][0]["how"] == "shorthand"


async def test_current_mods_as_lines_and_affix_names():
    out = await call("craft_apply_preview", {"base": "Test Ring", "ilvl": 80,
                                             "currency": "Chaos Orb", "top": 3,
                                             "current_mods": ["+52 to maximum Life", "Mazarine",
                                                              "of the Seal", "StrT1"]})
    assert "error" not in out, out
    rec = {r["input"]: r["mod_id"] for r in out["recognized"]["item"]}
    assert rec == {"+52 to maximum Life": "LifeT2", "Mazarine": "ManaT1",
                   "of the Seal": "ColdResT1"}


async def test_target_phrases_groups_and_ambiguity():
    base = {"base": "Test Ring", "ilvl": 80, "currency": "Orb of Transmutation"}
    by_group = await call("craft_odds", {**base, "target": ["IncreasedLife"]})   # S3 run 29
    by_alias = await call("craft_odds", {**base, "target": ["life"]})
    by_text = await call("craft_odds", {**base, "target": ["+# to maximum Life"]})
    p = by_group["probability"]["nominal"]
    assert p == by_alias["probability"]["nominal"] == by_text["probability"]["nominal"] > 0
    assert by_group["recognized"]["target"][0]["how"] == "group name"
    t1 = await call("craft_odds", {**base, "target": ["life T1"]})
    assert t1["probability"]["nominal"] == pytest.approx(100 / 3900, abs=1e-5)
    by_name = await call("craft_odds", {**base, "target": ["Fecund"]})
    assert by_name["probability"]["nominal"] == pytest.approx(100 / 3900, abs=1e-5)
    amb = await call("craft_odds", {**base, "target": ["maximum"]})
    assert "ambiguous" in amb["error"] and "IncreasedMana" in amb["error"]
    two = await call("craft_odds", {"base": "Test Ring", "ilvl": 80, "currency": "Orb of Alchemy",
                                    "target": ["2 ele res"]})
    assert two["target"][0].startswith(">=2 of")


# ---- items 1-3: craft_plan prices, reliability, first action --------------------------------


async def test_craft_plan_uses_mode_with_first_action_and_chain():
    out = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "mc_runs": 200,
                                    "target_mods": [{"group": "IncreasedLife", "max_tier": 1}]})
    assert out["feasible"] and out["cost_basis"] == "uses"
    assert out["expected_cost"]["unit"] == "uses"
    ec = out["expected_cost"]
    assert ec["low"] <= ec["nominal"] <= ec["high"]
    assert out["monte_carlo"]["succeeded"] > 0 and out["reliability"]["verdict"] == "ok"
    assert out["first_action"]["use"] and out["first_action"]["item_now"]["rarity"] == "normal"
    assert out["steps"][0]["use"] == out["first_action"]["use"]
    assert any("NOT currency" in w for w in out["warnings"])


async def test_craft_plan_with_prices_and_budget():
    prices = {"Orb of Transmutation": 0.1, "Orb of Augmentation": 0.1, "Regal Orb": 0.5,
              "Exalted Orb": 1, "Chaos Orb": 1, "Orb of Annulment": 2, "Orb of Alchemy": 0.3}
    out = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "mc_runs": 100,
                                    "currencies": list(prices), "prices": prices,
                                    "base_cost": 0.1, "budget": 20,
                                    "target_mods": ["fire resistance"]})
    assert out["cost_basis"] == "exalted" and out["feasible"]
    assert out["expected_cost"]["unit"] == "exalted" and out["cost_incomplete"] is False
    assert 0 <= out["monte_carlo"]["p_within_budget"] <= 1
    assert all(v["source"] == "user" for v in out["prices"]["used"].values())


async def test_craft_plan_partial_live_prices_are_used_not_dropped():
    """S3 runs 31/44: one unpriced item switched the whole plan to 'uses' and user prices were
    ignored. Now priced actions are planned, unpriced ones listed with the reason."""
    fake = FakePrices({"Exalted Orb": 1.0, "Chaos Orb": 150.0, "Orb of Alchemy": 1.5,
                       "Regal Orb": 0.8, "Orb of Augmentation": 0.5, "Orb of Annulment": 140.0},
                      fuzzy={"Orb of Transmutation": "Greater Orb of Transmutation"})
    set_price_provider(fake)
    out = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "mc_runs": 100,
                                    "effort": "fast", "prices": {"Fracturing Orb": 9000},
                                    "target_mods": ["life T1"]})
    assert out["feasible"] and out["cost_basis"] == "exalted"
    assert out["prices"]["used"], out
    assert "Greater Orb of Transmutation" in out["unpriced"]["Orb of Transmutation"]
    assert "Orb of Transmutation" in out["left_out_unpriced_actions"]
    assert "Orb of Transmutation" not in out["expected_uses"]
    pc = out["priced_cost"]
    assert pc["in_divine"]["nominal"] == pytest.approx(pc["nominal"] / 300, abs=1e-4)
    # lookups stay in the item's own poe.ninja category; the base is tried once, uncategorised
    cats = dict(fake.calls)
    assert cats["Chaos Orb"] == "Currency" and cats["Test Ring"] is None
    assert all(c == "Ritual" for n, c in fake.calls if n.startswith("Omen of"))
    # the base is not on poe.ninja: bases are reported, never silently free
    assert "bases not priced" in out["bases_needed"]["note"]
    if out["bases_needed"]["count"] >= 1:
        assert "Test Ring (fresh base)" in out["unpriced_counts"]


async def test_price_fetch_keeps_partial_results_on_timeout():
    """Old fetch_prices wrapped all lookups in one wait_for: a slow lookup discarded every price
    (Chaos and Exalted showed up as 'unpriced')."""
    fake = FakePrices({"Chaos Orb": 150.0, "Exalted Orb": 1.0}, slow={"Omen of Whittling"})
    table = await fetch_prices(["Chaos Orb", "Omen of Whittling", "Exalted Orb"], fake,
                               timeout=0.5)
    assert table.values == {"Chaos Orb": 150.0}
    assert "timed out" in table.missing["Omen of Whittling"]
    assert "Exalted Orb" in table.missing          # deadline passed: reported, not silent
    table = await fetch_prices(["Chaos Orb"], fake, unit="divine", user={"Chaos Orb": 0.4})
    assert table.values == {"Chaos Orb": 0.4} and table.source["Chaos Orb"] == "user"


async def test_explicit_unpriced_currency_is_flagged_incomplete():
    fake = FakePrices({"Orb of Transmutation": 0.1, "Regal Orb": 0.5, "Exalted Orb": 1.0})
    set_price_provider(fake)
    out = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "mc_runs": 50,
                                    "currencies": ["Orb of Transmutation", "Orb of Augmentation",
                                                   "Regal Orb", "Exalted Orb"],
                                    "base_cost": 0.05, "target_mods": ["life T1"]})
    assert out["feasible"], out
    if out["expected_uses"].get("Orb of Augmentation", 0) > 0:
        assert out["cost_incomplete"] is True
    assert "Orb of Augmentation" in out["unpriced"]


async def test_bare_omen_in_currencies_is_combined():
    """S3 run 45: 'unknown currency Omen of Whittling; did you mean [Omen of Whittling]'."""
    out = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "mc_runs": 0,
                                    "currencies": ["Orb of Alchemy", "Chaos Orb",
                                                   "Omen of Whittling"],
                                    "target_mods": ["life T1"]})
    assert "error" not in out, out
    assert out["actions_considered"] == 3
    bad = await call("craft_odds", {"base": "Test Ring", "ilvl": 80,
                                    "currency": "Omen of Whittling", "target": ["life"]})
    assert "is an omen" in bad["error"]


def test_reliability_rejects_plans_mc_does_not_follow():
    """S3 run 47: MC 245/300 off plan, yet feasible: true."""
    from poe2mcp.tools import craft as T

    class R:
        expected_cost = 100.0

    rej = T._reliability(R(), {"runs": 300, "left_plan": 245, "mean_cost": 90, "stderr": 5})
    assert rej["verdict"] == "rejected" and "245/300" in rej["explanation"]
    warn = T._reliability(R(), {"runs": 300, "left_plan": 40, "mean_cost": 98, "stderr": 5})
    assert warn["verdict"] == "unreliable"
    ok = T._reliability(R(), {"runs": 300, "left_plan": 0, "mean_cost": 103, "stderr": 5})
    assert ok["verdict"] == "ok"


async def test_plan_from_item_text_starts_from_that_item():
    out = await call("craft_plan", {"item_text": RING_ADVANCED, "mc_runs": 100,
                                    "allow_restart": False,
                                    "target_mods": ["life", "cold res"]})
    assert out["feasible"], out
    assert out["start"]["rarity"] == "rare" and len(out["start"]["mods"]) == 3
    assert out["first_action"]["use"] and out["first_action"]["item_now"]["rarity"] == "rare"
    assert {r["mod_id"] for r in out["recognized"]["item"]} == {"LifeT2", "ManaT1", "FireResT2"}


# ---- item 5: essences ---------------------------------------------------------------------------


async def test_essence_on_ring_and_explain_by_class():
    out = await call("craft_explain", {"name": "Perfect Essence of the Mind", "base": "Test Ring"})
    assert out["on_base"]["usable"] is True
    assert out["on_base"]["adds"]["mod_id"] == "EssManaPct"          # essence-only mod
    out = await call("craft_explain", {"name": "Greater Essence of the Body", "base": "Test Ring"})
    assert out["on_base"]["usable"] is False and "cannot be used on Ring" in out["on_base"]["why"]
    assert any(r["classes"] for r in out["guaranteed_mod_by_item_class"])
    odds = await call("craft_odds", {"base": "Test Ring", "ilvl": 80,
                                     "currency": "Perfect Essence of the Mind",
                                     "current_mods": ["LifeT2", "ColdResT1", "StrT1"],
                                     "target": ["(4-6)% increased maximum Mana"]})
    # an essence-only mod can be a target: the essence guarantees it
    assert odds["probability"]["nominal"] == pytest.approx(1.0), odds
    assert odds["guaranteed_mod"]["mod_id"] == "EssManaPct"
    odds = await call("craft_odds", {"base": "Test Ring", "ilvl": 80,
                                     "currency": "Greater Essence of the Body",
                                     "current_mods": ["ColdResT1"], "target": ["life"]})
    assert "cannot be used on Ring" in odds["error"]


async def test_explain_and_rules_status():
    out = await call("craft_explain", {"name": "Chaos Orb", "patch": "0.5"})
    assert out["kind"] == "currency" and "poe1_trap" in out and out["simulatable"] == "yes"
    assert any(p.startswith("remove_random") for p in out["pipeline"])
    out = await call("craft_explain", {"name": "Omen of Whittling"})
    assert out["kind"] == "omen" and out["modifies"] == ["chaos_orb"]
    st = await call("craft_rules_status", {"patch": "1.0"})
    assert st["patch"] == "1.0" and st["simulatable_variants"] > 0
    assert any(c["rule"] == "crafted_mods_max" for c in st["contested_rules"])
