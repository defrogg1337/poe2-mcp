"""Craft engine on the real game.db (skipped when it has not been ingested)."""

from __future__ import annotations

import pytest

from poe2mcp import config
from poe2mcp.craft import engine as E
from poe2mcp.craft.model import ItemState, load_rules

pytestmark = pytest.mark.skipif(not config.GAME_DB.exists(), reason="game.db not ingested")


@pytest.fixture(scope="module")
def gold_ring():
    from poe2mcp.craft.source import GameRepoSource
    src = GameRepoSource.open()
    if src is None:
        pytest.skip("GameRepo unavailable")
    b = src.base("Gold Ring")
    return b, src.pool(b)


def test_presence_flags_are_not_weights(gold_ring):
    _, pool = gold_ring
    assert len(pool) > 50
    assert all(m.confidence in ("estimated", "uniform") for m in pool)
    assert not any(m.weight == 1 and m.confidence == "estimated" for m in pool)


def test_exalt_life_prefix_on_gold_ring(gold_ring, capsys):
    b, pool = gold_ring
    rules = load_rules("0.5")
    suffix = next(m for m in pool if m.affix == "suffix" and "fire resistance" in m.text.lower())
    item = E.build_item(pool, 82, [suffix.id], "rare", rules, b)
    tgt = E.parse_target([{"text": "maximum life", "affix": "prefix"}])
    res = E.odds(rules, b, pool, item, E.resolve_action(rules, "Exalted Orb", [], b, pool), tgt)
    with capsys.disabled():
        print(f"\n[real db] Gold Ring ilvl82 Exalted -> life prefix: {res.probability:.4f} "
              f"[{res.low:.4f}, {res.high:.4f}] weights={res.weights_confidence['target_mods']}")
    assert 0 < res.low <= res.probability <= res.high < 1
    # an omen restricting to prefixes can only help
    sin = E.odds(rules, b, pool, item,
                 E.resolve_action(rules, "Exalted Orb", ["Omen of Sinistral Exaltation"], b, pool),
                 tgt, sensitivity=False)
    assert sin.probability > res.probability


@pytest.mark.parametrize("essence,mod_id", [
    ("Lesser Essence of the Body", "IncreasedLife2"),        # Jewellery: +(20-29) life
    ("Essence of the Body", "IncreasedLife6"),               # Ring: +(70-84) life = T3
    ("Essence of the Mind", "IncreasedMana7"),               # Jewellery: +(80-89) mana
    ("Perfect Essence of the Mind", "EssenceIncreasedManaPercent1"),   # essence-only mod
])
def test_essence_guaranteed_mod_on_gold_ring(gold_ring, essence, mod_id):
    """S3 run 46: 'guaranteed mod for Ring could not be resolved'."""
    from poe2mcp.craft.source import GameRepoSource
    b, pool = gold_ring
    rules = load_rules("0.5")
    act = E.resolve_action(rules, essence, [], b, pool, None, GameRepoSource.open().essence_mods())
    E.compile_steps(rules, b, act)
    assert act.guaranteed is not None and act.guaranteed.id == mod_id


@pytest.mark.parametrize("essence", ["Greater Essence of the Body", "Perfect Essence of the Body"])
def test_essence_not_usable_on_ring_says_so(gold_ring, essence):
    b, pool = gold_ring
    rules = load_rules("0.5")
    act = E.resolve_action(rules, essence, [], b, pool)
    with pytest.raises(E.NotApplicable, match="cannot be used on Ring"):
        E.compile_steps(rules, b, act)


S3_RING = """Item Class: Rings
Rarity: Rare
Doom Loop
Gold Ring
--------
Requirements:
Level: 46
--------
Item Level: 82
--------
{ Implicit Modifier }
11(6-15)% increased Rarity of Items found (implicit)
--------
{ Prefix Modifier "Rotund" (Tier: 2) — Life }
+92(85-99) to maximum Life
{ Prefix Modifier "Collector's" (Tier: 2) — Drop }
13(12-15)% increased Rarity of Items found
{ Suffix Modifier "of Magma" (Tier: 2) — Elemental, Fire, Resistance }
+38(36-40)% to Fire Resistance
{ Suffix Modifier "of the Falcon" (Tier: 5) — Attribute }
+19(17-20) to Dexterity
"""


def test_s3_ring_text_maps_to_mod_ids(gold_ring):
    from poe2mcp.craft import resolve as R
    _, pool = gold_ring
    mods, rec, bad = R.mods_from_parsed(R.parse_item(S3_RING), pool)
    assert not bad
    assert {m["mod"].id for m in mods} == {"IncreasedLife7", "ItemFoundRarityIncreasePrefix2",
                                          "FireResist7", "Dexterity4"}
    plain = "\n".join(line for line in S3_RING.splitlines() if not line.startswith("{"))
    plain = plain.replace("(85-99)", "").replace("(12-15)", "").replace("(36-40)", "") \
        .replace("(17-20)", "")
    mods, rec, bad = R.mods_from_parsed(R.parse_item(plain), pool)
    assert not bad and len(mods) == 4
    # "13% increased Rarity" fits the prefix (12-15) AND the suffix (11-14): flagged, not hidden
    assert any("ambiguous" in r for r in rec if "Rarity" in r["line"])


async def test_s3_craft_plan_is_fast_priced_and_has_first_action(gold_ring):
    """S3 runs 31/44/47/69: 20-74 s, unit 'chaos'/'uses', no start action."""
    import json

    from poe2mcp import server
    from poe2mcp.craft.prices import reset_price_provider, set_price_provider
    from poe2mcp.craft.source import set_default_source

    class Fake:
        table = {"Orb of Transmutation": 0.5, "Greater Orb of Transmutation": 1.7,
                 "Orb of Augmentation": 0.3, "Greater Orb of Augmentation": 8.3,
                 "Regal Orb": 0.8, "Greater Regal Orb": 13.8, "Orb of Alchemy": 1.6,
                 "Exalted Orb": 1.0, "Greater Exalted Orb": 19.7, "Perfect Exalted Orb": 416.0,
                 "Chaos Orb": 154.0, "Greater Chaos Orb": 300.0, "Orb of Annulment": 139.0,
                 "Fracturing Orb": 14560.0, "Omen of Dextral Exaltation": 264.0,
                 "Omen of Sinistral Exaltation": 300.0, "Omen of Greater Exaltation": 198.0}

        async def price_of(self, name, category=None):
            if name == "Divine Orb":
                return {"name": name, "exalted": 368.0, "divine": 1.0, "match": "exact"}
            v = self.table.get(name)
            return {"name": name, "exalted": v, "divine": v / 368, "match": "exact"} if v else None

    set_default_source(None)
    set_price_provider(Fake())
    server.load_modules()
    try:
        res = await server.mcp.call_tool("craft_plan", {
            "base": "Gold Ring", "ilvl": 82, "base_cost": 1,
            "target_mods": ["life T1-T2", "2 ele res T1-T2"]})
        out = json.loads(res.content[0].text)
    finally:
        reset_price_provider()
    # time-budget contract by the tool's own clock (+ wrap-up slack), not wall clock (A02)
    assert out["seconds"] <= 15 + 2.0, json.dumps([out["seconds"], out.get("timings")])
    assert out["feasible"], out
    assert out["cost_basis"] == "exalted" and "in_divine" in out["expected_cost"]
    # every item use priced (bases at base_cost): one headline figure
    assert out["headline"]["cost"] == out["expected_cost"]["nominal"]
    assert out["bases_needed"]["price_source"] == "user"
    assert out["first_action"]["use"] and out["steps"]
    assert out["reliability"]["verdict"] in ("ok", "unreliable")
    assert out["monte_carlo"]["left_plan"] <= 0.1 * out["monte_carlo"]["runs"]


def test_plan_on_real_pool(gold_ring):
    b, pool = gold_ring
    rules = load_rules("0.5")
    tgt = E.parse_target([{"text": "maximum life", "max_tier": 3}])
    acts = E.default_plan_actions(rules, b, pool, with_tiers_and_omens=False)
    res = E.plan(rules, b, pool, ItemState("normal", 82), tgt, acts, [1.0] * len(acts), 1.0)
    assert res.feasible and res.expected_cost > 1
    mc = E.monte_carlo_plan(rules, b, pool, ItemState("normal", 82), tgt, res, runs=150)
    assert mc["left_plan"] == 0
    assert abs(mc["mean_cost"] - res.expected_cost) <= 4 * mc["stderr"] + 0.15 * res.expected_cost
