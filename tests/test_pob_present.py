"""Host-side presentation of PoB results (no PoB runtime: the worker reply is faked)."""

from __future__ import annotations

import json

import pytest

from poe2mcp.pob import engine as engine_mod
from poe2mcp.pob.engine import PobEngine
from poe2mcp.pob.runtime import PobError

BASE = 1000.0


def _support(name, delta, **extra):
    return {"name": name, "id": name, "delta": delta, "level": 1, **extra}


RANK_REPLY = {
    "metric": "FullDPS", "group": 3, "skill": "Ice Shot", "base": BASE, "mode": "replace",
    "supports": 5, "maxSupports": 5, "tried": 40,
    "current": [{"index": 2, "name": "Ricochet II", "value": 0.0},
                {"index": 3, "name": "Rapid Attacks II", "value": 120.0}],
    "results": [
        _support("Rakiata's Flow", 500.0, lineage=True, replace={"index": 2, "name": "Ricochet II"},
                 bySlot=[{"index": 2, "name": "Ricochet II", "delta": 500.0},
                         {"index": 3, "name": "Rapid Attacks II", "delta": 380.0}]),
        _support("Hit and Run", 280.0, usage="has a usage condition PoB does not model: moved",
                 replace={"index": 2, "name": "Ricochet II"}),
        _support("Cheap Lineage", 200.0, lineage=True, replace={"index": 2, "name": "Ricochet II"}),
        _support("Cold Penetration", 160.0, replace={"index": 2, "name": "Ricochet II"},
                 conditions=[{"condition": "enemy:Chilled", "config": "conditionEnemyChilled", "value": False}]),
        _support("Unknown Lineage", 150.0, lineage=True, replace={"index": 2, "name": "Ricochet II"}),
        _support("Shocking Focus", 120.0, replace={"index": 3, "name": "Rapid Attacks II"},
                 conditions=[{"condition": "enemy:Shocked", "config": "conditionEnemyShocked", "value": True,
                              "active": True}]),
        _support("Minion Pact II", 100.0, needsMinion="Living Lightning", replace={"index": 2, "name": "Ricochet II"}),
        _support("Pierce II", 90.0, replace={"index": 2, "name": "Ricochet II"}),
    ],
    "droppedNonPositive": 7,
    "droppedNotApplicable": [{"name": "Minion Pact I", "reason": "only works with a Minion; the build has none"}],
}

PRICES = {"Rakiata's Flow": 302.8, "Cheap Lineage": 0.4}


@pytest.fixture
def eng(tmp_path, monkeypatch):
    e = PobEngine(db_path=tmp_path / "state.db")
    replies: dict[str, dict] = {}

    async def fake_on_build(build_id, cmd, args=None, timeout=90.0):
        e.last_args = args
        e.calls.append(cmd)
        return replies[cmd]

    async def fake_cached(build_id, cmd, args, timeout=90.0, keep=None):
        return await fake_on_build(build_id, cmd, args, timeout)

    async def fake_price(name):
        return PRICES.get(name)

    monkeypatch.setattr(e, "_on_build", fake_on_build)
    monkeypatch.setattr(e, "_analysis_cached", fake_cached)
    monkeypatch.setattr(engine_mod, "_price_divine", fake_price)
    e.replies = replies
    e.calls = []
    return e


async def test_rank_supports_sections_flags_and_prices(eng):
    eng.replies["rank_supports"] = RANK_REPLY
    r = await eng.rank_supports("b", limit=10)
    assert eng.last_args["mode"] == "auto" and eng.last_args["index"] is None
    assert eng.last_args["metric"] == "auto" and eng.last_args["max_seconds"] > 0
    assert r["mode"] == "replace" and r["supports"].startswith("5/5")
    # unconditional gains first, in their own section; flagged ones never outrank them
    assert [x["name"] for x in r["ranked"]] == ["Cheap Lineage", "Cold Penetration", "Pierce II"]
    cond = {x["name"]: x for x in r["conditional"]}
    assert list(cond) == ["Rakiata's Flow", "Hit and Run", "Unknown Lineage", "Shocking Focus", "Minion Pact II"]
    rak = cond["Rakiata's Flow"]
    assert rak["replace"] == "2:Ricochet II" and rak["pct"] == 50.0
    assert rak["pct_by_replaced"] == {"Ricochet II": 50.0, "Rapid Attacks II": 38.0}
    assert rak["lineage"] and rak["price_divine"] == 302.8 and rak["expensive"]
    assert rak["conditional"] == ["expensive: 302.8 div"]
    assert "expensive" not in r["ranked"][0]                       # 0.4 div lineage is cheap
    assert "usage condition" in cond["Hit and Run"]["conditional"][0]
    assert cond["Unknown Lineage"]["conditional"][0].startswith("price unknown")
    assert cond["Shocking Focus"]["conditional"] == [
        "assumes enemy:Shocked (config conditionEnemyShocked=True)"]
    assert "Living Lightning" in cond["Minion Pact II"]["conditional"][0]
    # a condition that is switched off is not part of the gain: informational only
    cold = r["ranked"][1]
    assert "conditional" not in cold
    assert cold["depends_on"] == ["enemy:Chilled (config conditionEnemyChilled=False: not counted)"]
    assert r["current"][0] == {"index": 2, "name": "Ricochet II", "worth_pct": 0.0}
    assert r["dropped"]["non_positive"] == 7
    assert r["dropped"]["not_applicable"][0].startswith("Minion Pact I")
    assert "budget" not in r


async def test_rank_supports_limits_sections(eng):
    eng.replies["rank_supports"] = RANK_REPLY
    r = await eng.rank_supports("b", limit=2)
    assert len(r["ranked"]) == 2 and len(r["conditional"]) == 3     # conditional: max(3, limit // 2)


async def test_rank_supports_max_price_drops_expensive(eng):
    eng.replies["rank_supports"] = RANK_REPLY
    r = await eng.rank_supports("b", limit=2, max_price_divine=5, index=2)
    assert eng.last_args["index"] == 2
    assert [x["name"] for x in r["ranked"]] == ["Cheap Lineage", "Cold Penetration"]
    assert r["dropped"]["over_max_price"] == ["Rakiata's Flow (302.8 div)"]
    # an unknown price is not "over budget": it stays, flagged
    assert any(x["name"] == "Unknown Lineage" for x in r["conditional"])


async def test_rank_supports_budget_and_metric_reason(eng):
    eng.replies["rank_supports"] = {**RANK_REPLY, "metric": "MinionCombinedDPS", "skipped": 12,
                                    "metricReason": "minion skill: its minions' CombinedDPS"}
    r = await eng.rank_supports("b", group=9, max_seconds=3)
    assert r["metric"] == "MinionCombinedDPS" and "minion" in r["metric_reason"]
    assert r["budget"]["calcs_skipped"] == 12 and r["budget"]["max_seconds"] == 3
    eng.replies["rank_supports"] = {**RANK_REPLY, "base": 0.0, "results": []}
    r = await eng.rank_supports("b", group=9)
    assert "MinionCombinedDPS" in r["note"]


async def test_rank_supports_rejects_bad_mode(eng):
    with pytest.raises(ValueError, match="mode must be"):
        await eng.rank_supports("b", mode="swap")


async def test_price_divine_needs_exact_match(monkeypatch):
    from poe2mcp.prices import api

    async def fake_price_of(name, league=None, category=None):
        return {"Rakiata's Flow": {"divine": 302.84, "match": "exact"},
                "Fuzzy": {"divine": 3.0, "match": "fuzzy"}}.get(name)

    async def failing(name, league=None, category=None):
        raise RuntimeError("network down")

    monkeypatch.setattr(api, "price_of", fake_price_of)
    assert await engine_mod._price_divine("Rakiata's Flow") == 302.84
    assert await engine_mod._price_divine("Fuzzy") is None
    assert await engine_mod._price_divine("Unknown") is None
    monkeypatch.setattr(api, "price_of", failing)
    assert await engine_mod._price_divine("Rakiata's Flow") is None


async def test_rank_passives_path_points_and_notes(eng):
    eng.replies["rank_nodes"] = {
        "metric": "FullDPS", "base": BASE, "candidates": 50, "calcs": 60, "skippedAscendancy": 3,
        "points": {"used": 113, "available": 113, "free": 0, "ascendancyUsed": 6, "ascendancyFree": 2},
        "results": [{"id": 9, "name": "Chaos Inoculation", "type": "Keystone", "distance": 2, "delta": 10.0,
                     "pathDelta": 40.0, "perPoint": 20.0,
                     "path": [{"id": 8, "name": "Attribute"}, {"id": 9, "name": "Chaos Inoculation"}]}],
    }
    r = await eng.rank_passives("b")
    n = r["results"][0]
    assert n["path"] == ["8:Attribute", "9:Chaos Inoculation"] and n["points"] == 2
    assert n["per_point"] == 20.0 and n["pct_per_point"] == 2.0
    assert "keystone" in n["note"]
    assert r["points"]["free"] == 0 and r["points"]["ascendancy_free"] == 2
    assert r["skipped_ascendancy"] == 3 and "respec" in r["note"]
    assert "respec" not in r and "ascendancy_note" not in r


async def test_rank_passives_respec_and_ascendancy_note(eng):
    reply = {
        "metric": "FullDPS", "base": BASE, "candidates": 0, "calcs": 0, "skippedAscendancy": 0,
        "points": {"used": 113, "available": 112, "free": -1, "ascendancyUsed": 8, "ascendancyFree": 0,
                   "ascendancyMax": 8},
        "results": [],
        "respec": {"candidates": 28, "skipped": 0, "freeTotal": 1, "checkTotal": 2,
                   "free": [{"id": 1, "name": "Energy Shield", "type": "Normal", "loss": 0.0}],
                   "check": [{"id": 19722, "name": "Thin Ice", "type": "Notable", "loss": 0.0,
                              "why": ["depends on enemy:Frozen, off in config (conditionEnemyFrozen=nil): "
                                      "set it to measure the node"]},
                             {"id": 42078, "name": "The Hollowkeeper", "type": "Notable", "loss": 0.0,
                              "why": ["PoB does not model: 35% reduced Effect of Non-Damaging Ailments on you"]}],
                   "least": [{"id": 2, "name": "Deadly Force", "type": "Notable", "loss": 0.025,
                              "worstStat": "FullDPS"},
                             {"id": 3, "name": "Dexterity", "type": "Normal", "loss": 0.0,
                              "breaks": "Dex requirement 120 no longer met (115 left)"}]},
    }
    eng.replies["rank_nodes"] = reply
    r = await eng.rank_passives("b", kinds=["Ascendancy"])
    assert eng.last_args["kinds"] == ["Ascendancy"]
    rs = r["respec"]
    # only refunds that cost nothing on any stat are offered as free
    assert rs["drop_first"] == [{"id": 1, "name": "Energy Shield", "type": "Normal", "loss_pct": 0.0}]
    # zero loss as configured, but condition-gated or unmodelled: listed apart with the reason
    check = {n["name"]: n for n in rs["check_before_dropping"]}
    assert "conditionEnemyFrozen" in check["Thin Ice"]["why"][0]
    assert "does not model" in check["The Hollowkeeper"]["why"][0]
    assert rs["least_loss"][0] == {"id": 2, "name": "Deadly Force", "type": "Notable", "loss_pct": 2.5,
                                   "worst_stat": "FullDPS"}
    assert "requirement" in rs["least_loss"][1]["breaks"]
    assert "28" in rs["method"] and "not_checked" not in rs
    assert "no free ascendancy points (8/8" in r["ascendancy_note"]
    eng.replies["rank_nodes"] = {**reply, "points": {**reply["points"], "ascendancyUsed": 6, "ascendancyFree": 2},
                                 "skippedAscendancy": 4}
    r = await eng.rank_passives("b", kinds=["ascendancy", "Notable"])
    assert "more than the 2 free" in r["ascendancy_note"]


def test_config_assumptions_block_flags_optimistic_config():
    reply = {"metric": "FullDPS", "base": 1000.0, "candidates": 4, "skipped": 0,
             "assumptions": [
                 {"key": "demonFormStacks", "label": "Demonflame Stacks", "type": "count", "value": 100,
                  "default": 10, "dps": 325.0},
                 {"key": "enemyCriticalWeaknessStacks", "label": "Crit weakness", "type": "count", "value": 10,
                  "default": 20, "dps": 1297.0},
                 {"key": "conditionEnemyCursed", "label": "Cursed", "type": "check", "value": True,
                  "default": False, "dps": 950.0},
                 {"key": "conditionEnemyCriticalWeakness", "label": "Crit weak", "type": "check", "value": True,
                  "default": False, "dps": 703.0}],
             "combinedDps": 200.0, "combinedKeys": ["demonFormStacks", "conditionEnemyCriticalWeakness"]}
    b = engine_mod.config_assumptions_block(reply)
    assert b["optimistic_config"] is True
    # stable keys the advisor reads; below-threshold options (-5%) are left out
    assert [(a["key"], a["value"], a["default"], a["dps_delta_pct"]) for a in b["assumptions"]] == [
        ("demonFormStacks", 100, 10, -67.5), ("conditionEnemyCriticalWeakness", True, False, -29.7),
        ("enemyCriticalWeaknessStacks", 10, 20, 29.7)]
    assert b["checked"] == 4 and b["dps_at_defaults"] == {
        "keys": ["demonFormStacks", "conditionEnemyCriticalWeakness"], "FullDPS": 200, "pct": -80.0}
    pessimistic = engine_mod.config_assumptions_block({**reply, "assumptions": reply["assumptions"][1:2]})
    assert pessimistic["optimistic_config"] is False and len(pessimistic["assumptions"]) == 1
    assert engine_mod.config_assumptions_block({"base": 0, "assumptions": reply["assumptions"]})["assumptions"] == []


def test_resource_warning_caveat_for_unsupported_cost_mods():
    unsupported = [
        {"where": "Flask 1", "line": "Effect is not removed when Unreserved Life is Filled"},
        {"where": "node Pyromantic Pact", "line": "Maximum Mana is replaced by twice as much Maximum Infernal Flame"},
        {"where": "node Pyromantic Pact", "line": "Gain Infernal Flame instead of spending Mana for Skill costs"},
    ]
    w = engine_mod.derive_warnings({}, 3, ["You do not have enough Mana to use: Despair",
                                           "Your unreserved Spirit is negative"], unsupported)
    caveats = [x for x in w if "may not hold in game" in x]
    assert len(caveats) == 1                        # nothing unsupported touches Spirit
    assert "Despair" in caveats[0] and "2 unsupported" in caveats[0]
    assert "instead of spending Mana for Skill costs" in caveats[0]
    plain = engine_mod.derive_warnings({}, 0, ["You do not have enough Mana to use: Despair"], [])
    assert not any("may not hold" in x for x in plain)


async def test_tool_schemas_expose_enums():
    from poe2mcp import server

    server.load_modules()
    tools = {t.name: t.input_schema for t in await server.mcp.list_tools()}
    sup = json.dumps(tools["build_rank_supports"])
    assert '"replace"' in sup and '"MinionCombinedDPS"' in sup and '"max_seconds"' in sup
    pas = json.dumps(tools["build_rank_passives"])
    assert '"Ascendancy"' in pas and '"Keystone"' in pas and '"PhysicalMaximumHitTaken"' in pas
    assert '"max_seconds"' in pas
    assert "build_tree" in tools and "pob_update" in tools


async def test_config_options_truncation(eng):
    eng.replies["config_options"] = {"options": [{"key": f"k{i}", "value": i, "default": 0} for i in range(40)]}
    r = await eng.config_options("b", "k", limit=30)
    assert len(r["options"]) == 30 and r["total"] == 40 and "truncated" in r
    assert "truncated" not in await eng.config_options("b", "k", limit=50)


async def test_items_drop_empty_fields(eng):
    eng.replies["items"] = {"items": [{"slot": "Ring 1", "rarity": "RARE", "name": "A", "base": "Ruby Ring",
                                       "implicit": ["+25% to Fire Resistance"], "explicit": [], "rune": []}]}
    r = await eng.items("b", "Ring 1")
    assert r["items"] == [{"slot": "Ring 1", "rarity": "RARE", "name": "A", "base": "Ruby Ring",
                           "implicit": ["+25% to Fire Resistance"]}]
    assert "with_text" in r["hint"]
    eng.replies["items"] = {"items": []}
    assert "empty" in (await eng.items("b", "Ring 2", True))["note"]


async def test_what_if_unparseable_item_adds_base_suggestions(eng, monkeypatch):
    async def failing(build_id, cmd, args=None, timeout=90.0):
        raise PobError("PoB could not parse the item text: no known base type in its first lines.")

    monkeypatch.setattr(eng, "_on_build", failing)
    monkeypatch.setattr(engine_mod, "_base_suggestions", lambda text: "Pearl Ring")
    with pytest.raises(PobError, match="close to the item's first line: Pearl Ring"):
        await eng.what_if_item("b", "Ring 1", "Oblivion Spiral Pearl Rnig\n+10 to maximum Life")


async def test_rank_passives_budget_clamp_and_sockets(eng):
    eng.replies["rank_nodes"] = {
        "metric": "FullDPS", "base": BASE, "candidates": 2, "calcs": 0, "skippedAscendancy": 0, "skipped": 40,
        "pathEstimated": 0, "points": {"free": 3},
        "results": [{"id": 60735, "name": "Jewel Socket", "type": "Socket", "distance": 2, "delta": 0.0,
                     "pathDelta": 0.0, "perPoint": 0.0, "socket": True,
                     "path": [{"id": 35901, "name": "Attribute"}, {"id": 60735, "name": "Jewel Socket"}]}],
    }
    r = await eng.rank_passives("b", kinds=["Socket"], max_distance=50, max_seconds=3)
    # max_distance is clamped and the time budget reaches PoB
    assert eng.last_args["max_distance"] == 10 and eng.last_args["max_seconds"] == 3
    assert r["results"][0]["socket"] and "jewel" in r["socket_note"]
    assert r["budget"]["nodes_not_evaluated"] == 40 and r["budget"]["max_seconds"] == 3


async def test_tree_presentation(eng):
    eng.replies["tree"] = {
        "class": "Mercenary", "ascendancy": "Gemling Legionnaire",
        "points": {"used": 113, "available": 113, "free": 0, "ascendancyUsed": 6, "ascendancyFree": 2,
                   "weaponSet1": 12, "weaponSet2": 12},
        "keystones": [{"id": 1, "name": "Chaos Inoculation"}],
        "notables": [{"id": 19722, "name": "Thin Ice"}, {"id": 5, "name": "Heavy Frost", "weaponSet": 1}],
        "ascendancyNodes": [{"id": 7, "name": "Integrated Efficiency", "ascendancy": "Gemling Legionnaire"}],
        "small": {"Attribute": 20, "Evasion": 4}, "smallTotal": 24,
        "unmodelled": [{"id": 42078, "name": "The Hollowkeeper", "line": "35% reduced Effect of ..."}],
        "sockets": [{"id": 32763, "slot": "Jewel 32763", "status": "filled", "jewel": "From Nothing",
                     "base": "Diamond", "rarity": "UNIQUE", "mods": ["Passives in Radius ..."]},
                    {"id": 46882, "slot": "Jewel 46882", "status": "empty"}],
        "nearestUnallocatedSockets": [{"id": 60735, "slot": "Jewel 60735", "status": "unallocated",
                                       "distance": 2, "path": ["35901:Attribute", "60735:Jewel Socket"]}],
        "unallocatedSockets": 11, "nearestEmptySocket": {"id": 46882, "distance": 0, "slot": "Jewel 46882"},
    }
    r = await eng.tree("b")
    assert eng.calls == ["tree"] and eng.last_args == {"sockets": 5}
    assert r["keystones"] == ["1:Chaos Inoculation"] and "5:Heavy Frost (weapon set 1)" in r["notables"]
    assert r["points"]["weapon_set_1"] == 12 and r["points"]["free"] == 0
    filled, empty = r["jewel_sockets"]
    assert filled["jewel"] == "From Nothing" and filled["mods"] and empty == {"id": 46882, "slot": "Jewel 46882",
                                                                              "status": "empty"}
    assert r["nearest_empty_socket"]["distance"] == 0
    assert r["nearest_unallocated_sockets"][0]["distance"] == 2
    assert r["unmodelled"][0].startswith("42078:The Hollowkeeper")


async def test_what_if_item_warns_on_unallocated_socket(eng):
    eng.replies["what_if_item"] = {"base": {"Life": 1}, "new": {"Life": 1}, "item": "J", "parsed": {},
                                   "replaced": None, "inactiveSocket": 60735}
    r = await eng.what_if_item("b", "Jewel 60735", "Rarity: Rare\nJ\nEmerald\n--------\n+10 to Dexterity")
    assert "60735" in r["warning"] and "not allocated" in r["warning"]


async def test_lineage_prices_are_looked_up_one_at_a_time(monkeypatch):
    """Parallel lookups each miss the price cache and send the same poe.ninja request (A21-perf-1)."""
    import asyncio

    inflight, peak, seen = 0, 0, []

    async def slow_price(name):
        nonlocal inflight, peak
        inflight += 1
        peak = max(peak, inflight)
        seen.append(name)
        await asyncio.sleep(0.01)
        inflight -= 1
        return 1.0

    monkeypatch.setattr(engine_mod, "_price_divine", slow_price)
    prices = await engine_mod._lineage_prices(["A", "B", "A", "C"])
    assert prices == {"A": 1.0, "B": 1.0, "C": 1.0}
    assert peak == 1 and seen == ["A", "B", "C"]


@pytest.mark.parametrize("call, match", [
    (lambda e: e.add_gem("b", "Fireball", level=1_000_000_000), "gem level"),
    (lambda e: e.set_gem("b", 1, 1, level=-5), "gem level"),
    (lambda e: e.set_gem("b", 1, 1, quality=1_000_000), "gem quality"),
    (lambda e: e.set_config("b", "enemyLevel", float("nan")), "finite"),
    (lambda e: e.equip_item("b", "Ring 1", "Rarity: Rare\nX\nRuby Ring\n" + "+10 to maximum Life\n" * 5000),
     "too long"),
    (lambda e: e.what_if_item("b", "Ring 1", "x" * 20_000), "too long"),
])
async def test_mutators_reject_impossible_values(tmp_path, call, match):
    e = PobEngine(db_path=tmp_path / "state.db")
    with pytest.raises(ValueError, match=match):
        await call(e)


def test_clean_pob_error_strips_gui_footer():
    msg = ("Error:\n\nunclosed element 'PathOfBuilding2'\nv0.23.1\nPress Enter/Escape to dismiss, F4 to "
           "return to build selection, or F5 to restart the application.\nPress CTRL + C to copy error text.")
    out = engine_mod.clean_pob_error(msg)
    assert out == "unclosed element 'PathOfBuilding2'\nv0.23.1"


def test_base_suggestions_without_game_db(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_mod.config, "GAME_DB", tmp_path / "missing.db")
    assert engine_mod._base_suggestions("Oblivion Spiral Pearl Ring\n+1 to Strength") is None
    assert not (tmp_path / "missing.db").exists()               # never creates the DB


def test_respec_block_reports_the_jointly_free_subset():
    """CR2-03: each drop_first node is free alone; the bridge refunds the shown set together and
    the answer names the subset that stays free, instead of implying all can be stacked."""
    free = [{"id": i, "name": f"+5 Str {i}", "type": "Normal", "loss": 0} for i in (1, 2, 3)]
    rs = {"free": free, "freeTotal": 3, "check": [], "least": [], "candidates": 9, "jointlyFree": [1, 3],
          "withDependents": 4}
    out = engine_mod.respec_block(rs)
    assert out["jointly_free"] == [1, 3] and "not all together" in out["joint_note"]
    assert "4 allocated node(s)" in out["not_candidates"]
    out = engine_mod.respec_block({**rs, "jointlyFree": [1, 2, 3]})
    assert "still free" in out["jointly_free"] and "joint_note" not in out


def test_config_assumptions_keep_user_set_options():
    """FX1-7 / R4-S04: an inflating option the player set is listed but not called optimistic."""
    r = {"base": 1000, "assumptions": [
        {"key": "demonFormStacks", "value": 50, "default": 10, "dps": 500, "userSet": True},
        {"key": "conditionEnemyCriticalWeakness", "value": True, "default": False, "dps": 950}],
        "userSetKeys": ["demonFormStacks"], "combinedDps": None}
    ca = engine_mod.config_assumptions_block(r)
    assert ca["user_set_keys"] == ["demonFormStacks"] and ca["optimistic_config"] is False
    assert next(a for a in ca["assumptions"] if a["key"] == "demonFormStacks")["user_set"] is True
