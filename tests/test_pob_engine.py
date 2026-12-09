"""Real Path of Building runs on fixture PoE2 builds (run with `uv run pytest -m pob`).

Golden numbers were recorded with PoB-PoE2 v0.23.1; on another PoB version only sanity checks
run, so a PoB update shows up as a skipped golden test rather than a silent drift.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from poe2mcp.pob import codec, setup
from poe2mcp.pob.engine import PobEngine

pytestmark = [pytest.mark.pob]

FIXTURES = Path(__file__).parent / "fixtures" / "pob"
GOLDEN_TAG = "v0.23.1"
# mercenary_gemling_t05 (pobb.in/Nqt6FK5lIc6F): level 90 Gemling Legionnaire, Ice Shot
GOLDEN = {"FullDPS": 39265, "CombinedDPS": 27739, "Life": 1887, "EnergyShield": 1738, "TotalEHP": 32072,
          "FireResist": 75, "ColdResist": 71, "LightningResist": 73, "ChaosResist": 30, "Spirit": 115}

RING_GAME_TEXT = """Item Class: Rings
Rarity: Rare
Golden Loop
Sapphire Ring
--------
Requirements:
Level: 40
--------
Item Level: 80
--------
+25% to Cold Resistance (implicit)
--------
+120 to maximum Life
+45% to Fire Resistance
+45% to Lightning Resistance
"""


@pytest.fixture(scope="module")
def pob_ready():
    if setup.active() is None:
        pytest.skip("PoB not installed: run poe2mcp.pob.setup.update_pob()")
    return setup.active()


@pytest.fixture
async def eng(tmp_path, pob_ready):
    e = PobEngine(db_path=tmp_path / "state.db")
    yield e
    await e.close()


def _code(name: str) -> str:
    return (FIXTURES / f"{name}.code.txt").read_text().strip()


async def test_load_summary_golden(eng, pob_ready):
    s = await eng.load(_code("mercenary_gemling_t05"), name="gemling")
    st = s["stats"]
    assert s["main_skill"]["name"] == "Ice Shot"
    assert s["character"]["ascendancy"] == "Gemling Legionnaire"
    for k in ("FullDPS", "Life", "EnergyShield", "TotalEHP", "FireResist", "ColdResist", "LightningResist"):
        assert st[k] > 0, k
    assert s["unsupported_mods"] > 0 and any("not supported" in w for w in s["warnings"])
    assert any("Cold resistance" in w for w in s["warnings"])       # 71% < 75% cap
    if pob_ready["tag"] != GOLDEN_TAG:
        pytest.skip(f"golden values are for {GOLDEN_TAG}, active PoB is {pob_ready['tag']}")
    for k, v in GOLDEN.items():
        assert st[k] == pytest.approx(v, rel=2e-3), k


async def test_second_build_and_switching(eng):
    a = await eng.load(_code("mercenary_witchhunter_t03"))
    b = await eng.load(_code("mercenary_gemling_t05"))
    assert a["character"]["ascendancy"] == "Witchhunter"
    assert a["stats"]["CombinedDPS"] > 0 and a["stats"]["Life"] > 0
    assert "note" in a                                     # FullDPS 0: no group in Full DPS
    # switching back reloads the stored XML transparently
    again = await eng.summary(a["build_id"])
    assert again["stats"]["Life"] == a["stats"]["Life"]
    assert (await eng.summary(b["build_id"]))["stats"]["Life"] == b["stats"]["Life"]


async def test_what_if_item_and_passives(eng):
    s = await eng.load(_code("mercenary_gemling_t05"))
    bid = s["build_id"]
    r = await eng.what_if_item(bid, "Ring 2", RING_GAME_TEXT)
    assert r["changes"]["Life"]["delta"] > 0
    assert r["changes"]["FireResistOverCap"]["delta"] > 0 or r["changes"]["LightningResist"]["delta"] > 0
    r = await eng.what_if_passives(bid, add=["Beastial Skin"])
    assert r["points"] >= 1 and r["changes"]["TotalEHP"]["delta"] > 0
    with pytest.raises(Exception, match="unknown passive"):
        await eng.what_if_passives(bid, add=["No Such Notable Anywhere"])
    # what-if never mutates the build
    assert (await eng.summary(bid))["stats"] == s["stats"]


async def test_rank_passives_and_supports(eng, monkeypatch):
    from poe2mcp.pob import engine as engine_mod

    async def no_price(name):          # keep the PoB test off the network
        return None

    monkeypatch.setattr(engine_mod, "_price_divine", no_price)
    bid = (await eng.load(_code("mercenary_gemling_t05")))["build_id"]
    r = await eng.rank_passives(bid, metric="FullDPS", limit=5, max_distance=5)
    assert len(r["results"]) == 5 and r["results"][0]["per_point"] > 0
    assert r["results"][0]["per_point"] >= r["results"][-1]["per_point"]
    top = r["results"][0]
    assert len(top["path"]) == top["points"] and top["path"][-1] == f"{top['id']}:{top['name']}"
    # 6 of 8 ascendancy points spent: nothing needing more than 2 is offered
    assert r["points"]["ascendancy_free"] == 2 and r["skipped_ascendancy"] > 0
    r = await eng.rank_passives(bid, metric="TotalEHP", limit=3, kinds=["Notable"])
    assert all(n["type"] == "Notable" for n in r["results"])
    r = await eng.rank_passives(bid, metric="PhysicalMaximumHitTaken", limit=3)   # summary stat as metric
    assert r["metric"] == "PhysicalMaximumHitTaken"
    asc = await eng.rank_passives(bid, metric="FullDPS", limit=30, max_distance=8, kinds=["Notable"])
    assert all(n.get("ascendancy") in (None, "Gemling Legionnaire") for n in asc["results"])

    # Ice Shot holds 5 supports: auto = replace, each result names the support it replaces
    r = await eng.rank_supports(bid, limit=6)
    assert r["skill"] == "Ice Shot" and r["mode"] == "replace" and r["tried"] > 10
    assert r["metric"] == "FullDPS" and "budget" not in r
    assert [c["name"] for c in r["current"]][:2] == ["Elemental Armament II", "Cold Attunement"]
    assert all(x["delta"] > 0 and x["replace"] for x in r["ranked"] + r["conditional"])
    cold = next(x for x in r["ranked"] if x["name"] == "Cold Penetration")
    assert cold["pct_by_replaced"]["Ricochet II"] > 10 > cold["pct_by_replaced"]["Rapid Attacks II"]
    # flagged supports have their own section and never top the unconditional ranking
    cond = {x["name"]: x for x in r["conditional"]}
    assert "usage condition" in cond["Hit and Run"]["conditional"][0]
    assert cond["Rakiata's Flow"]["lineage"] and cond["Rakiata's Flow"]["expensive"]   # unpriced lineage
    assert not {"Hit and Run", "Rakiata's Flow"} & {x["name"] for x in r["ranked"]}
    # only gem 5 (Rapid Attacks II) may be replaced
    r5 = await eng.rank_supports(bid, limit=3, index=5)
    assert all(x["replace"] == "5:Rapid Attacks II" for x in r5["ranked"] + r5["conditional"])
    add = await eng.rank_supports(bid, limit=3, mode="add", max_price_divine=10)
    assert add["mode"] == "add" and "Rakiata's Flow" not in [x["name"] for x in add["ranked"]]
    assert add["dropped"]["non_positive"] > 0
    # kinds=Ascendancy: 2 free ascendancy points, so Gemling nodes are offered
    asc = await eng.rank_passives(bid, metric="FullDPS", limit=5, kinds=["Ascendancy"])
    assert asc["results"] and all(n["ascendancy"] == "Gemling Legionnaire" for n in asc["results"])
    assert "ascendancy_note" not in asc


async def test_rank_supports_drops_minion_supports_without_minions(eng, monkeypatch):
    from poe2mcp.pob import engine as engine_mod

    async def no_price(name):
        return None

    monkeypatch.setattr(engine_mod, "_price_divine", no_price)
    bid = (await eng.load(_code("mercenary_witchhunter_t03")))["build_id"]
    r = await eng.rank_supports(bid, limit=30)
    assert r["mode"] == "add"                                     # group has free sockets
    assert not any(x["name"].startswith("Minion Pact") for x in r["ranked"] + r["conditional"])
    assert any(d.startswith("Minion Pact") for d in r["dropped"]["not_applicable"])


# witch_infernalist_despair (pobb.in/6Kj3TGA33WH8): level 92 Witch Infernalist, Despair triggering
# Dark Consequences in Demon Form (config: 100 Demonflame, Critical Weakness), Wolf Pack minions
# (group 9) as Cast on Minion Death fodder, Pyromantic Pact (unsupported by PoB).
INFERNALIST = "witch_infernalist_despair"
WOLF_GROUP = 9


@pytest.fixture
def no_price(monkeypatch):
    from poe2mcp.pob import engine as engine_mod

    async def none(name):              # keep the PoB tests off the network
        return None

    monkeypatch.setattr(engine_mod, "_price_divine", none)


async def test_minion_group_ranking_and_minion_metric(eng, no_price):
    bid = (await eng.load(_code(INFERNALIST)))["build_id"]
    # Wolf Pack is not the main skill and not in Full DPS: auto ranks by its wolves' damage
    r = await eng.rank_supports(bid, group=WOLF_GROUP, limit=5)
    assert r["skill"] == "Wolf Pack" and r["metric"] == "MinionCombinedDPS" and "minion" in r["metric_reason"]
    assert r["base"] > 0 and r["ranked"] and all(x["pct"] > 0 for x in r["ranked"])
    assert any(c["worth_pct"] != 0 for c in r["current"])
    # supports of a minion skill are not flagged "needs a Minion"
    assert not any("needs a Minion" in c for x in r["conditional"] for c in x["conditional"])
    # the same through the metric name and its aliases
    named = await eng.rank_supports(bid, group=WOLF_GROUP, limit=3, metric="Minion.CombinedDPS")
    assert named["metric"] == "MinionCombinedDPS" and named["base"] == r["base"]
    assert (await eng.rank_passives(bid, metric="MinionDPS", limit=1))["metric"] == "MinionCombinedDPS"
    # ranking a non-main group leaves the build's main skill alone
    s = await eng.summary(bid)
    assert s["main_skill"]["groupLabel"] == "Despair"
    wolves = next(m for m in s["minion_dps"] if m["group"] == WOLF_GROUP)
    assert wolves["skill"] == "Wolf Pack" and wolves["CombinedDPS"] == pytest.approx(r["base"], rel=1e-3)


async def test_summary_flags_optimistic_config_and_resource_caveat(eng):
    loaded = await eng.load(_code(INFERNALIST))
    s = await eng.summary(loaded["build_id"])
    assert s["stats"]["FullDPS"] == loaded["stats"]["FullDPS"]          # the probes do not stick
    ca = s["config_assumptions"]
    assert ca["optimistic_config"] is True
    by_key = {a["key"]: a for a in ca["assumptions"]}
    assert set(by_key["demonFormStacks"]) >= {"key", "value", "default", "dps_delta_pct"}
    assert by_key["demonFormStacks"]["value"] == 100 and by_key["demonFormStacks"]["default"] == 10
    assert by_key["demonFormStacks"]["dps_delta_pct"] < -50
    assert by_key["conditionEnemyCriticalWeakness"]["dps_delta_pct"] < -10
    assert ca["dps_at_defaults"]["FullDPS"] < loaded["stats"]["FullDPS"] / 3
    assert any("optimistic config" in w and "demonFormStacks" in w for w in s["warnings"])
    # PoB's mana warning is caveated: Pyromantic Pact (unsupported) pays costs with Infernal Flame
    assert any("Despair" in w and "Infernal Flame" in w for w in s["warnings"])
    # the Gemling build's config is plain: nothing flagged
    plain = await eng.summary((await eng.load(_code("mercenary_gemling_t05")))["build_id"])
    assert plain["config_assumptions"]["optimistic_config"] is False


async def test_set_config_zero_and_false_are_explicit(eng):
    s = await eng.load(_code(INFERNALIST))
    bid, dps10 = s["build_id"], s["stats"]["FullDPS"]                  # 10 Critical Weakness stacks
    zero = await eng.set_config(bid, "enemyCriticalWeaknessStacks", 0)
    assert zero["config_change"]["after"] == 0 and zero["config"]["enemyCriticalWeaknessStacks"] == 0
    one = await eng.set_config(bid, "enemyCriticalWeaknessStacks", 1)
    assert zero["stats"]["FullDPS"] < one["stats"]["FullDPS"] < dps10
    # an explicit 0 survives export and re-import
    await eng.undo(bid)
    again = await eng.load((await eng.export(bid))["code"])
    assert again["config"]["enemyCriticalWeaknessStacks"] == 0
    assert again["stats"]["FullDPS"] == pytest.approx(zero["stats"]["FullDPS"], rel=1e-6)
    # null resets to PoB's default (20 stacks)
    reset = await eng.set_config(bid, "enemyCriticalWeaknessStacks", None)
    assert reset["config_change"]["after"] == 20 and reset["config_change"]["default"] == 20
    assert reset["stats"]["FullDPS"] > dps10 and "enemyCriticalWeaknessStacks" not in reset["config"]
    # false is explicit too, and null restores a check whose default is true
    off = await eng.set_config(bid, "inDemonForm", False)
    assert off["config_change"]["after"] is False and off["stats"]["FullDPS"] < reset["stats"]["FullDPS"]
    on = await eng.set_config(bid, "inDemonForm", None)
    assert on["config_change"]["after"] is True
    assert on["stats"]["FullDPS"] == pytest.approx(reset["stats"]["FullDPS"], rel=1e-6)


async def test_rank_supports_budget_and_cache(eng, no_price):
    bid = (await eng.load(_code(INFERNALIST)))["build_id"]
    t0 = time.perf_counter()
    r = await eng.rank_supports(bid, limit=5, mode="replace", max_price_divine=5)
    took = time.perf_counter() - t0
    assert took < 12, took
    assert r["skill"] == "Despair" and r["metric"] == "FullDPS" and "budget" not in r
    assert r["ranked"][0]["name"] == "Chaos Attunement" and r["ranked"][0]["replace"] == "5:Spell Cascade"
    t0 = time.perf_counter()
    assert (await eng.rank_supports(bid, limit=5, mode="replace", max_price_divine=5))["ranked"] == r["ranked"]
    assert time.perf_counter() - t0 < 0.5                                # memoised per build state
    cut = await eng.rank_supports(bid, limit=5, mode="replace", max_seconds=0.01)
    assert cut["budget"]["calcs_skipped"] > 0


# Stats whose drop makes a refund not free (the bridge's RESPEC_STATS that build_what_if reports).
RESPEC_CHECKED = ("FullDPS", "CombinedDPS", "TotalDPS", "TotalDotDPS", "Life", "EnergyShield", "Mana", "Spirit",
                  "TotalEHP", "PhysicalMaximumHitTaken", "FireMaximumHitTaken", "ColdMaximumHitTaken",
                  "LightningMaximumHitTaken", "ChaosMaximumHitTaken", "FireResist", "ColdResist",
                  "LightningResist", "ChaosResist", "Armour", "Evasion", "DeflectionRating", "EffectiveBlockChance",
                  "EffectiveSpellBlockChance", "EffectiveMovementSpeedMod")


async def _assert_free_to_drop(eng, bid, nodes):
    for n in nodes:
        w = await eng.what_if_passives(bid, remove=[n["id"]])
        lost = {k: c["pct"] for k, c in w["changes"].items() if k in RESPEC_CHECKED and c["pct"] is not None
                and c["pct"] < -0.1}
        assert not lost, (n, lost)


async def test_rank_passives_respec_suggestions(eng):
    bid = (await eng.load(_code(INFERNALIST)))["build_id"]
    r = await eng.rank_passives(bid, limit=3)
    assert r["points"]["free"] <= 0
    rs = r["respec"]
    assert len(rs["drop_first"]) <= 3 and len(rs["least_loss"]) <= 3
    # every node offered as free really costs nothing on any stat (checked like the user would)
    await _assert_free_to_drop(eng, bid, rs["drop_first"])
    # least_loss reports the real cost of its first entry
    if rs["least_loss"]:
        n = rs["least_loss"][0]
        w = await eng.what_if_passives(bid, remove=[n["id"]])
        if "worst_stat" in n and n["worst_stat"] in w["changes"]:
            assert -w["changes"][n["worst_stat"]]["pct"] == pytest.approx(n["loss_pct"], abs=0.05)
    asc = await eng.rank_passives(bid, limit=3, kinds=["Ascendancy"])
    assert "no free ascendancy points" in asc["ascendancy_note"]
    with pytest.raises(Exception, match="unknown node kind"):
        await eng.rank_passives(bid, kinds=["ascendant"])


async def test_respec_never_offers_condition_gated_or_unmodelled_nodes(eng):
    """A24-scn-tree-1: Thin Ice / Heavy Frost (need a Frozen enemy) and The Hollowkeeper (PoB does not
    model it) cost 0 FullDPS as configured but are worth ~27% DPS on frozen bosses."""
    bid = (await eng.load(_code("mercenary_gemling_t05")))["build_id"]
    rs = (await eng.rank_passives(bid, limit=30))["respec"]
    free = {n["id"] for n in rs["drop_first"]}
    assert not free & {19722, 4959, 42078}
    check = {n["id"]: n["why"] for n in rs["check_before_dropping"]}
    assert "conditionEnemyFrozen" in check[19722][0] and "does not model" in check[42078][0]
    await _assert_free_to_drop(eng, bid, rs["drop_first"])
    # the caveat is real: with the condition on, the two notables carry DPS
    await eng.set_config(bid, "conditionEnemyFrozen", True)
    w = await eng.what_if_passives(bid, remove=[19722, 4959])
    assert w["changes"]["FullDPS"]["pct"] < -10


async def test_rank_sockets_tree_and_time_budget(eng):
    """A24-scn-tree-2/3, A18-goals-4: socket filter, build_tree; A21-perf-2: bounded ranking."""
    bid = (await eng.load(_code("mercenary_gemling_t05")))["build_id"]
    s = await eng.rank_passives(bid, kinds=["Socket"], max_distance=10, limit=3)
    assert s["candidates"] > 0 and s["results"][0]["id"] == 60735 and s["results"][0]["points"] == 2
    assert all(n["socket"] for n in s["results"])
    assert [n["points"] for n in s["results"]] == sorted(n["points"] for n in s["results"])
    t = await eng.tree(bid)
    filled = {x["jewel"] for x in t["jewel_sockets"] if x["status"] == "filled"}
    assert {"From Nothing", "Heart of the Well"} <= filled
    assert t["nearest_empty_socket"]["id"] == 60735 and t["nearest_empty_socket"]["distance"] == 2
    assert "19722:Thin Ice" in t["notables"] and t["ascendancy_nodes"]
    assert any(u.startswith("42078:The Hollowkeeper") for u in t["unmodelled"])
    t0 = time.perf_counter()
    cut = await eng.rank_passives(bid, max_distance=50, max_seconds=1)
    assert time.perf_counter() - t0 < 8
    assert cut["budget"]["nodes_not_evaluated"] > 0 and "max_distance 10" in cut["method"]


async def test_cancelled_call_does_not_mix_builds(eng):
    """A07-pob-1 with the real worker: cancel a call on B, then A must report A's numbers."""
    import asyncio

    a = await eng.load(_code("mercenary_gemling_t05"))
    b = await eng.load(_code("mercenary_witchhunter_t03"))
    await eng.summary(a["build_id"])
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(eng.summary(b["build_id"]), 0.05)
    for _ in range(2):
        assert (await eng.summary(a["build_id"]))["stats"]["Life"] == a["stats"]["Life"]
    assert (await eng.summary(b["build_id"]))["stats"]["Life"] == b["stats"]["Life"]


async def test_account_character_import(eng, monkeypatch):
    """A12-prices-account-3 / A18-goals-1: an account character goes through PoB's own importer."""
    import json

    from poe2mcp.account import api as account_api

    char = json.loads((FIXTURES / "character_minimal.json").read_text())

    async def fake_get_character(name):
        return {"pob_character": char}

    monkeypatch.setattr(account_api, "get_character", fake_get_character)
    r = await eng.load("account:FixtureWitch")
    assert r["character"]["class"] == "Witch" and r["character"]["level"] == 20
    assert r["main_skill"]["name"] == "Fireball"           # Ice Shot (group 1) does nothing without a bow
    assert r["main_skill_choice"]["groups"][0]["skill"] == "Fireball"
    again = await eng.summary(r["build_id"])
    assert again["stats"]["CombinedDPS"] == pytest.approx(r["stats"]["CombinedDPS"], rel=1e-6)
    assert again["main_skill"]["name"] == "Fireball"


async def test_items_round_trip_and_trade_text(eng):
    bid = (await eng.load(_code("mercenary_gemling_t05")))["build_id"]
    allitems = await eng.items(bid)
    slots = {i["slot"] for i in allitems["items"]}
    assert {"Ring 1", "Ring 2", "Body Armour", "Belt"} <= slots
    assert all("item_text" not in i for i in allitems["items"])
    ring = (await eng.items(bid, "Ring 2", with_text=True))["items"][0]
    assert ring["name"] == "Spirit Grasp" and ring["base"] == "Sapphire Ring" and ring["ilvl"] == 81
    assert "+82 to maximum Mana" in ring["explicit"]
    # the item's own text re-equipped changes nothing
    same = await eng.what_if_item(bid, "Ring 2", ring["item_text"])
    assert same["changes"] == {} and same["parsed_as"]["name"] == "Spirit Grasp"
    with pytest.raises(Exception, match="unknown slot"):
        await eng.items(bid, "Ring 9")
    # trade listing: name and base on one line, no Rarity / Item Class header
    trade = await eng.what_if_item(bid, "Ring 2", "Oblivion Spiral Sapphire Ring\n"
                                   "+25% to Cold Resistance (implicit)\n+120 to maximum Life\n")
    assert trade["parsed_as"] == {"rarity": "RARE", "name": "Oblivion Spiral", "base": "Sapphire Ring"}
    assert trade["changes"]["Life"]["delta"] > 0 and "note" in trade
    with pytest.raises(Exception, match="Expected item text"):
        await eng.what_if_item(bid, "Ring 2", "Shiny Thing of Wonder\n+10 to maximum Life")


async def test_config_values_and_set_config_change(eng):
    bid = (await eng.load(_code("mercenary_gemling_t05")))["build_id"]
    opts = (await eng.config_options(bid, "boss"))["options"]
    boss = next(o for o in opts if o["key"] == "enemyIsBoss")
    assert boss["value"] == "Pinnacle" and boss["default"] == "Pinnacle"
    preset = next(o for o in opts if o["key"] == "presetBossSkills")
    assert "PoE1" in preset["note"]
    r = await eng.set_config(bid, "enemyIsBoss", "Boss")
    assert r["config_change"] == {"key": "enemyIsBoss", "before": "Pinnacle", "after": "Boss", "default": "Pinnacle"}
    assert r["changes"]["FullDPS"]["delta"] > 0
    again = await eng.set_config(bid, "enemyIsBoss", "Boss")
    assert again["changes"] == {} and "unchanged" in again and "unchanged" in again["config_change"]
    reset = await eng.set_config(bid, "enemyIsBoss", None)
    assert reset["config_change"]["after"] == "Pinnacle" and reset["config"]["enemyIsBoss"] == "Pinnacle"
    assert reset["changes"]["FullDPS"]["new"] == pytest.approx(r["changes"]["FullDPS"]["base"])


async def test_mutations_undo_export(eng):
    s = await eng.load(_code("mercenary_gemling_t05"))
    bid, life = s["build_id"], s["stats"]["Life"]
    eq = await eng.equip_item(bid, "Ring 2", RING_GAME_TEXT)
    assert eq["stats"]["Life"] > life
    assert eq["changes"]["Life"]["delta"] > 0                  # mutations report their own delta
    cfg = await eng.set_config(bid, "enemyIsBoss", "Boss")    # PoB default is Pinnacle
    assert cfg["config"].get("enemyIsBoss") == "Boss"
    with pytest.raises(Exception, match="must be one of"):
        await eng.set_config(bid, "enemyIsBoss", "Maybe")
    al = await eng.alloc_passives(bid, ["Beastial Skin"])
    assert al["allocated"] and al["stats"]["TotalEHP"] > cfg["stats"]["TotalEHP"]
    ms = await eng.set_main_skill(bid, 9)
    assert ms["main_skill"]["name"] == "Snipe"
    # export carries the mutated state
    xml = codec.decode_code((await eng.export(bid))["code"])
    assert "Golden Loop" in xml and "<PathOfBuilding2>" in xml
    for _ in range(4):
        last = await eng.undo(bid)
    assert last["stats"]["Life"] == life and last["main_skill"]["name"] == "Ice Shot"
    with pytest.raises(ValueError):
        await eng.undo(bid)


async def test_gem_edits(eng):
    s = await eng.load(_code("mercenary_gemling_t05"))
    bid, dps = s["build_id"], s["stats"]["FullDPS"]
    skills = await eng.skills(bid)
    main = next(g for g in skills["groups"] if g.get("main"))
    added = await eng.add_gem(bid, "Cold Penetration", group=main["index"])
    assert added["stats"]["FullDPS"] > dps
    after = await eng.skills(bid)
    group = next(g for g in after["groups"] if g["index"] == main["index"])
    assert group["gems"][-1]["name"] == "Cold Penetration"
    removed = await eng.set_gem(bid, main["index"], group["gems"][-1]["index"], remove=True)
    assert removed["stats"]["FullDPS"] == pytest.approx(dps, rel=1e-6)


async def test_tools_end_to_end(tmp_path, monkeypatch, pob_ready):
    from poe2mcp import server
    from poe2mcp.pob import engine as engine_mod

    monkeypatch.setattr(engine_mod, "_ENGINE", PobEngine(db_path=tmp_path / "state.db"))
    server.load_modules()
    assert "poe2mcp.tools.build" in server.LOADED, server.FAILED
    res = await server.mcp.call_tool("build_load", {"source": _code("mercenary_gemling_t05")})
    text = str(res)
    assert "build_id" in text and "FullDPS" in text
    bad = await server.mcp.call_tool("build_summary", {"build_id": "nope"})
    assert "unknown build_id" in str(bad)
    await engine_mod._ENGINE.close()


# -- round 4 (FX1) -----------------------------------------------------------------------------
# mercenary_gemling_t05: Dexterity 34201 / 58814 and Strength 41017 lead to weapon-set-1 notables
# (Forces of Nature, Giantslayer, Serrated Edges). PoB's DeallocNode drops node.depends, which
# skips other allocation modes; the weapon-set nodes are pruned on the rebuild (R4-S03).
WEAPON_SET_LINKS = (34201, 58814)


async def test_what_if_remove_drops_weapon_set_nodes_like_real_deallocation(eng):
    """R4-S03 blocker: what_if(remove) and drop_first ignored weapon-set nodes hanging off the
    removed node; the real deallocation then cost 12-19% DPS each."""
    s = await eng.load(_code("mercenary_gemling_t05"))
    bid = s["build_id"]
    w = await eng.what_if_passives(bid, remove=[34201])
    assert w["removed"] == ["34201:Dexterity"]
    assert any(n.startswith("3985:Forces of Nature") and n.endswith("(weapon set 1)") for n in w["also_removed"])
    assert w["points"] == -1 and w["weapon_set_points"] == -(len(w["also_removed"]))
    assert w["changes"]["CombinedDPS"]["pct"] < -10
    # what_if with_path=false keeps them in the calculation but says the real removal drops them
    alone = await eng.what_if_passives(bid, remove=[34201], with_path=False)
    assert alone["would_also_remove"] == w["also_removed"] and "CombinedDPS" not in alone["changes"]
    # the real deallocation removes exactly what what_if said, lists it, keeps the level
    d = await eng.dealloc_passives(bid, [34201])
    assert d["deallocated"] == ["34201:Dexterity"] and d["also_deallocated"] == w["also_removed"]
    assert "weapon set 1" in d["cascade_warning"]
    assert d["character"]["level"] == 90 and "Auto" in d["level_note"]
    assert d["changes"]["CombinedDPS"]["new"] == pytest.approx(w["changes"]["CombinedDPS"]["new"], rel=1e-6)
    # PoB's own warning names the wrong set ("Weapon set 2 passives available"); ours names set 1
    assert any(x.startswith("Weapon set 1 has") for x in d["warnings"])
    assert not any("Weapon set 2 passives available" in x for x in d["warnings"])
    back = await eng.undo(bid)
    assert back["stats"]["CombinedDPS"] == s["stats"]["CombinedDPS"] and back["character"]["level"] == 90


async def test_drop_first_never_offers_nodes_with_dependents(eng):
    bid = (await eng.load(_code("mercenary_gemling_t05")))["build_id"]
    rs = (await eng.rank_passives(bid, metric="CombinedDPS", limit=30))["respec"]
    listed = {n["id"] for k in ("drop_first", "check_before_dropping", "least_loss") for n in rs[k]}
    assert not listed & set(WEAPON_SET_LINKS)
    assert "weapon-set" in rs["not_candidates"]
    await _assert_free_to_drop(eng, bid, rs["drop_first"])


async def test_drop_first_checks_every_output_not_only_damage_and_pools(eng):
    """CR2-02: Recoup notables (Storm Driven, Loose Flesh, Glazed Flesh, Heart Tissue) change no
    damage/pool/EHP stat, so they were offered as free to refund; they change ES/Life Recoup."""
    bid = (await eng.load(_code(INFERNALIST)))["build_id"]
    rs = (await eng.rank_passives(bid, limit=30))["respec"]
    recoup = {1603, 13542, 23939, 35966}
    assert not recoup & {n["id"] for n in rs["drop_first"]}
    why = {n["id"]: " ".join(n["why"]) for n in rs["check_before_dropping"]}
    assert recoup <= set(why) and all("Recoup" in why[i] for i in recoup)


async def test_rank_supports_conditions_on_kill_and_distance(eng, no_price):
    """R4-S03: Fiery Death (explodes on death: 0 vs a boss) and Close Combat (needs <= 1 m, PoB's
    default 2 m for a bow) were ranked as unconditional gains for Ice Shot."""
    bid = (await eng.load(_code("mercenary_gemling_t05")))["build_id"]
    r = await eng.rank_supports(bid, limit=30)
    ranked = {x["name"] for x in r["ranked"]}
    assert not {"Fiery Death", "Close Combat I", "Close Combat II", "Longshot I", "Longshot II"} & ranked
    assert r["distance_assumption"]["metres"] == 5 and "ranged" in r["distance_assumption"]["source"]
    cond = {x["name"]: " ".join(x["conditional"]) for x in r["conditional"]}
    assert "boss" in cond["Fiery Death"] and "on-death" in cond["Fiery Death"]
    assert "measured at 5 m" in cond["Longshot I"]
    assert "Snipe" in r["metric_note"]
    # a distance the player set is used as is
    await eng.set_config(bid, "enemyDistance", 10)
    near = await eng.rank_supports(bid, limit=30)
    assert near["distance_assumption"] == {"enemyDistance": 10, "metres": 1, "source": "set in config"}
    assert "Close Combat II" in {x["name"] for x in near["conditional"]}


async def test_summary_explains_what_full_dps_adds_up(eng):
    s = await eng.load(_code("mercenary_gemling_t05"))
    fd = s["full_dps"]
    assert {p["name"] for p in fd["parts"]} >= {"Ice Shot", "Snipe"}
    assert "Snipe" in fd["note"] and "channelled" in fd["note"] and "CombinedDPS" in fd["note"]
    assert any(g.startswith("9:") and "(channelled)" in g for g in s["skill_groups"])


async def test_load_switches_a_utility_main_skill_to_the_best_group(eng):
    """R4-S13: an export whose main skill is a buff/movement group (Herald of Ice, DPS ~0) makes
    every verdict use a meaningless DPS: the highest-DPS group becomes main, and it is said."""
    xml = codec.decode_code(_code("mercenary_gemling_t05")).replace('mainSocketGroup="8"', 'mainSocketGroup="2"')
    s = await eng.load(xml)
    assert s["main_skill"]["name"] == "Ice Shot" and s["stats"]["CombinedDPS"] > 20000
    choice = s["main_skill_choice"]
    assert "group 2" in choice["switched"] and "group 8" in choice["switched"]
    assert choice["groups"][0]["skill"] == "Ice Shot" and any("switched" in w for w in s["warnings"])
    # stored with the switch: a reload gives the same numbers
    assert (await eng.summary(s["build_id"]))["main_skill"]["name"] == "Ice Shot"
    # a sane export is left alone
    ok = await eng.load(_code("mercenary_gemling_t05"))
    assert "switched" not in ok["main_skill_choice"] and ok["main_skill"]["name"] == "Ice Shot"


async def test_user_set_config_is_kept_in_dps_at_defaults(eng):
    """R4-S04: options the player set with build_set_config are the character's reviewed config;
    dps_at_defaults resets only the others."""
    bid = (await eng.load(_code(INFERNALIST)))["build_id"]
    before = (await eng.summary(bid))["config_assumptions"]
    assert "demonFormStacks" in before["dps_at_defaults"]["keys"] and before["user_set_keys"] == []
    await eng.set_config(bid, "demonFormStacks", 50)
    ca = (await eng.summary(bid))["config_assumptions"]
    assert ca["user_set_keys"] == ["demonFormStacks"]
    entry = next(a for a in ca["assumptions"] if a["key"] == "demonFormStacks")
    assert entry["user_set"] is True and entry["value"] == 50
    assert "demonFormStacks" not in ca["dps_at_defaults"]["keys"]
    assert ca["dps_at_defaults"]["FullDPS"] > before["dps_at_defaults"]["FullDPS"]
    # undo brings back the exported 100 stacks: no longer the value the player set
    await eng.undo(bid)
    assert (await eng.summary(bid))["config_assumptions"]["user_set_keys"] == []
    # re-confirming the exported value marks it user-set without an undo step
    same = await eng.set_config(bid, "demonFormStacks", 100)
    assert same["no_change"].startswith("no change")
    assert (await eng.summary(bid))["config_assumptions"]["user_set_keys"] == ["demonFormStacks"]


async def test_no_op_edits_say_why_and_push_no_undo(eng):
    bid = (await eng.load(_code("mercenary_gemling_t05")))["build_id"]
    same = await eng.set_config(bid, "enemyIsBoss", "Pinnacle")
    assert "already has the value Pinnacle" in same["no_change"]
    again = await eng.alloc_passives(bid, ["Thin Ice"])
    assert "already allocated: 19722:Thin Ice" in again["no_change"]
    w = await eng.what_if_passives(bid, add=["Thin Ice"])
    assert w["already_allocated"] == ["19722:Thin Ice"] and w["no_change"]
    with pytest.raises(ValueError, match="nothing to undo"):
        await eng.undo(bid)


async def test_allocate_lists_path_nodes(eng):
    bid = (await eng.load(_code("mercenary_gemling_t05")))["build_id"]
    w = await eng.what_if_passives(bid, add=["Beastial Skin"])
    al = await eng.alloc_passives(bid, ["Beastial Skin"])
    assert len(al["allocated"]) == w["points"] and sorted(x.split(" ")[0] for x in al["allocated"]) == \
        sorted(x.split(" ")[0] for x in w["added"])
    assert sum("(path)" in x for x in al["allocated"]) == w["points"] - 1


async def test_rank_passives_is_deterministic_and_paths_the_shown_nodes(tmp_path, pob_ready):
    """R4-S14: a clock budget made identical calls rank different node sets, and under a tight
    budget the shown nodes got node-only (estimated) path deltas."""
    runs = []
    for i in range(2):
        e = PobEngine(db_path=tmp_path / f"s{i}.db")              # no shared cache
        try:
            bid = (await e.load(_code(INFERNALIST)))["build_id"]
            runs.append(await e.rank_passives(bid, limit=5, max_seconds=1))
        finally:
            await e.close()
    a, b = runs
    assert a["budget"]["nodes_not_evaluated"] == b["budget"]["nodes_not_evaluated"] > 0
    assert [(n["id"], n["delta_path"]) for n in a["results"]] == [(n["id"], n["delta_path"]) for n in b["results"]]
    assert not any(n.get("path_delta_estimated") for n in a["results"])


async def test_tree_shows_a_jewel_left_in_an_unallocated_socket(eng):
    """CR2-08: refunding a socket's path leaves its jewel in place; it was shown nowhere and the
    socket could be named the nearest empty one."""
    bid = (await eng.load(_code("mercenary_gemling_t05")))["build_id"]
    t = await eng.tree(bid)
    bramble = next(x for x in t["jewel_sockets"] if x.get("jewel") == "Bramble Shard")
    await eng.dealloc_passives(bid, [bramble["id"]])
    t2 = await eng.tree(bid)
    sock = next(x for x in t2["jewel_sockets"] if x["id"] == bramble["id"])
    assert sock["status"] == "unallocated_with_jewel" and sock["jewel"] == "Bramble Shard"
    assert t2["nearest_empty_socket"]["id"] != bramble["id"]
