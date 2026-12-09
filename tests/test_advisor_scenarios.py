"""Regressions from the black-box scenario runs (docs/scenarios S1, S2, S6, S7)."""

import dataclasses
import json
from datetime import date
from pathlib import Path

import pytest

from poe2mcp import config, server
from poe2mcp.advisor import advise, gaps, model
from poe2mcp.advisor import stats as st
from poe2mcp.advisor.score import check_requirements

FIX = Path(__file__).parent / "fixtures" / "advisor"
SCEN = FIX / "scenario"
TODAY = date(2026, 12, 8)                    # 0.5 leagues ended, 1.0 launches 2026-12-11
LIVE_05 = model.PatchInfo("0.5", "0.5", "2026-05-29", 193, True, "fixture")
S2 = st.from_pob_summary(json.loads((FIX / "pob_summary_s2.json").read_text(encoding="utf-8")))


@pytest.fixture(scope="module")
def cat() -> model.Catalog:
    return model.load_catalog(SCEN)


def _ids(items: list[dict]) -> list[str]:
    return [x["id"] for x in items]


def _farm(cat, stats=S2, patch=LIVE_05, **kw):
    return advise.farm_advice(cat, stats, patch, atlas_progress=kw.pop("atlas_progress", "T15"),
                              today=TODAY, **kw)


# --- 1. noise in farm_now ----------------------------------------------------------------------

def test_rule_changes_are_caveats_not_strategies(cat):
    assert "sc-yt-city-four-tablets-removed" not in _ids([{"id": e.id} for e in cat.strategies])
    assert {"sc-yt-city-four-tablets-removed", "sc-p10-pinnacle-atlas-points"} <= {e.id for e in cat.changes}
    assert cat.league_end == {"0.5": "2026-12-08"}


def test_farm_lists_skip_closed_leagues_and_pre_release(cat):
    strong = st.from_user({"dps": "3M", "life": 6000, "res": 75, "level": 92})
    for stats, prog in ((S2, "T15"), (strong, "T15"), (strong, "first maps")):
        out = _farm(cat, stats, atlas_progress=prog)
        shown = _ids(out["farm_now"] + out["almost_ready"] + out["next_tier"])
        assert not {"sc-runes-of-aldur", "sc-forbidden-rites-wisps", "sc-1-0-commanders",
                    "sc-yt-city-four-tablets-removed"} & set(shown), shown
        assert "sc-1-0-commanders" in _ids(out["preview"])
    out = _farm(cat, strong)
    assert "sc-forbidden-rites-wisps" in out["excluded_closed_league"]
    # An explicit patch="0.5" still shows the 0.5 league mechanic, flagged.
    asked = model.PatchInfo("0.5", "0.5", "2026-05-29", 193, True, "fixture", requested=True)
    out = _farm(cat, strong, patch=asked, limit=10)
    item = next(x for x in out["farm_now"] if x["id"] == "sc-forbidden-rites-wisps")
    assert any("league ended 2026-12-08" in f for f in item["flags"])


# --- 2. next tier --------------------------------------------------------------------------------

def test_next_tier_shows_mid_endgame_money_farms_with_deficits(cat):
    out = _farm(cat, limit=10)
    tier = {x["id"]: x for x in out["next_tier"]}
    assert {"sc-abyss-omens", "sc-delirium-fog", "sc-breach-lavish", "sc-ritual-omens"} <= set(tier)
    dps = next(d for d in out["improve"] if d["action"].startswith("raise DPS 39k -> 200k"))
    assert {"sc-abyss-omens", "sc-ritual-omens"} <= set(dps["unlocks"])
    # 200k farms before the 1M late-endgame rush: closest first.
    assert _ids(out["next_tier"]).index("sc-ritual-omens") < _ids(out["next_tier"]).index("sc-pinnacle-rush")


def test_small_res_gap_is_a_quick_fix_not_a_stretch(cat):
    # S2: 6 missing res points kept every farm at "stretch". Now: ready after the quick fix,
    # and the fix is listed first.
    out = _farm(cat, limit=10)
    now = {x["id"]: x for x in out["farm_now"]}
    assert now["sc-ravines"]["verdict"] == "ready_after_quick_fix"
    assert list(out)[list(out).index("quick_fixes") - 1] in ("missing_stats", "active_patch", "dps_basis")
    assert out["quick_fixes"] == ["cap cold res: 71% -> 75% (+4)", "cap lightning res: 73% -> 75% (+2)"]
    assert not any(d["stat"].endswith("_res") for d in out["improve"])
    # A big gap is not a quick fix.
    far = st.from_user({"dps": "39k", "life": 1887, "es": 1738, "res": {"fire": 75, "cold": 60, "lightning": 73}})
    assert "quick_fixes" not in _farm(cat, far)


def test_limit_is_total_and_output_is_capped(cat):
    small = _farm(cat, limit=2)
    assert len(small["farm_now"] + small["almost_ready"] + small["next_tier"]) == 2
    assert small["farm_now"] and small["next_tier"]          # every non-empty list is represented
    big = _farm(cat, limit=15, detail=True)
    assert advise.size(big) <= advise.OUTPUT_BUDGET
    items = big["farm_now"] + big["almost_ready"] + big["next_tier"]
    assert sum("loop" in x for x in items) <= advise.DETAIL_ITEMS
    real = model.load_catalog(config.CONTENT_DIR)
    if real.strategies:
        r = advise.farm_advice(real, S2, LIVE_05, atlas_progress="T15", detail=True, limit=10, today=TODAY)
        assert advise.size(r) <= advise.OUTPUT_BUDGET
        assert r["farm_now"] and "tips" not in r and r["see_also"].startswith("build_gaps")


def test_pinnacle_gated_strategy_is_not_almost_ready(cat):
    # Atlas rush needs Arbiter of Ash + Divinity kills: at 39k DPS it is not ready, whatever
    # its own (resist-only) requirements say.
    out = _farm(cat, atlas_progress="first maps", limit=15)
    shown = {x["id"]: x for x in out["farm_now"] + out["almost_ready"] + out["next_tier"]}
    rush = shown["sc-atlas-rush"]
    assert rush["verdict"] == "not_ready" and rush in out["next_tier"]
    gates = [c for c in rush["checks"] if c.startswith("boss_gate")]
    assert len(gates) == 2 and all("not_ready" in g for g in gates)
    assert {"boss-arbiter-of-ash", "boss-arbiter-of-divinity"} == {
        b.id for b in advise.gate_bosses(cat, cat.find("sc-atlas-rush"))}
    strong = st.from_user({"dps": "3M", "life": 6000, "res": 75})
    ok = _farm(cat, strong, atlas_progress="first maps", limit=15)
    assert "sc-atlas-rush" in _ids(ok["farm_now"])
    # A boss named without a kill (a key as loot) is no gate; strategies without names have none.
    assert advise.gate_bosses(cat, cat.find("sc-ravines")) == []

    def loop(text: str) -> list[str]:
        e = model.Entry("x", "X", "farming", "0.5", "likely", (), "", "mid_endgame", None, None, None,
                        model.Requirements(), (), {"loop": text})
        return [b.id for b in advise.gate_bosses(cat, e)]
    assert loop("Place tiles -> path to Xesht -> kill -> rebuild") == ["boss-xesht-we-that-are-one"]
    assert loop("Farm splinters -> sell the Xesht key") == []


# --- 3. EHP units ---------------------------------------------------------------------------------

def test_defence_block_says_what_is_compared(cat):
    # The full block lives in build_gaps; farm_advice carries a one-line digest and points there.
    full = advise.build_gaps(cat, S2, LIVE_05, atlas_progress="T15")["defence"]
    assert full["life_plus_es"] == 3625 and full["pob_total_ehp"] == 32072
    assert full["weakest_max_hit"] == {"type": "physical", "value": 3995} and "life+ES" in full["compared"]
    out = _farm(cat, limit=10)
    assert out["defence"] == "life+ES 3625 (life 1887 + ES 1738); weakest max hit physical 3995"
    assert "ehp ok" in out["next_tier"][0]["checks"]
    ehp = next(c for c in check_requirements(cat.find("sc-abyss-omens").requirements, S2) if c.name == "ehp")
    assert ehp.detail == "life+ES 3625 vs guide pool 3000"


# --- 4/5. boss matching and entry cost --------------------------------------------------------------

@pytest.mark.parametrize("query,want", [("Xesht", "boss-xesht-we-that-are-one"),
                                        ("King in the Mists", "boss-king-in-the-mists"),
                                        ("the king in the mists", "boss-king-in-the-mists"),
                                        ("Tul", "boss-tul-esh-vruun"),
                                        ("boss-arbiter-of-divinity", "boss-arbiter-of-divinity")])
def test_find_boss_prefers_exact_name(cat, query, want):
    e, _, _ = advise.find_boss(cat, query)
    assert e.id == want


def test_find_boss_ambiguous_ranks_pinnacle_and_lists_alternatives(cat):
    out = advise.boss_readiness(cat, S2, LIVE_05, "Arbiter")
    assert out["boss"]["id"] == "boss-arbiter-of-ash" and out["boss"]["tier"] == "pinnacle"
    assert "ambiguous" in out and "boss-arbiter-of-divinity" in _ids(out["other_matches"])
    x = advise.boss_readiness(cat, S2, LIVE_05, "Xesht")
    assert x["boss"]["tier"] == "pinnacle" and x["verdict"] == "not_ready"


def test_real_content_xesht_is_the_pinnacle():
    real = model.load_catalog(config.CONTENT_DIR)
    if not real.find("boss-xesht-we-that-are-one"):
        pytest.skip("Xesht not in data/content")
    for q, want in (("Xesht", "boss-xesht-we-that-are-one"), ("King in the Mists", "boss-king-in-the-mists")):
        assert advise.find_boss(real, q)[0].id == want
    assert advise.find_boss(real, "Arbiter")[0].tier == "pinnacle"


def test_entry_items_list_every_fragment_with_quantities(cat):
    assert [i["item"] for i in gaps.entry_items(cat.find("boss-arbiter-of-ash"))] == [
        "Ancient Crisis Fragment", "Faded Crisis Fragment", "Weathered Crisis Fragment"]
    assert gaps.entry_items(cat.find("boss-king-in-the-mists")) == [{"item": "Call of the Shadows", "qty": 5}]
    assert {"item": "Breach Splinter", "qty": 300, "route": "older"} in gaps.entry_items(
        cat.find("boss-xesht-we-that-are-one"))


def test_xesht_entry_cost_is_never_a_free_complete_attempt(cat):
    xesht = cat.find("boss-xesht-we-that-are-one")
    rows = [{"item": "Breach Splinter", "qty": 300, "route": "older", "divine": 0.002}]
    cost = gaps.cost_total(rows, gaps.current_route_note(xesht))
    assert cost["total_divine"] is None and not cost["complete"]
    assert cost["older_route"] == ["Breach Splinter 0.002 div each, x300"]
    assert "key from defeating Tul and Esh" in cost["note"]
    # A splinter count the text does not state is unknown, not 1: incomplete, not 0 div.
    real_shape = model.Entry("b", "B", "boss", "0.5", "likely", (), "", None, "pinnacle", None, None,
                             model.Requirements(), (), {"entry": "Combine Breach Splinters into a Breachstone"})
    items = gaps.entry_items(real_shape)
    assert items == [{"item": "Breach Splinter", "qty": None, "qty_unknown": True}]
    cost = gaps.cost_total([{**items[0], "divine": 0.002}])
    assert not cost["complete"] and cost["total_divine"] is None and "count per attempt" in cost["unpriced"][0]


# --- tool level: patch param, prices, validation ------------------------------------------------------

async def call(name: str, args: dict) -> dict:
    res = await server.mcp.call_tool(name, args)
    assert not res.is_error, res.content
    sc = res.structured_content
    if sc is None:
        return json.loads(res.content[0].text)
    return sc.get("result", sc) if set(sc) == {"result"} else sc


@pytest.fixture
def scen_tools(monkeypatch):
    import poe2mcp.tools.advisor as tools_mod

    monkeypatch.setattr(config, "CONTENT_DIR", SCEN)
    monkeypatch.setattr(tools_mod, "active_patch", lambda: LIVE_05)
    # A22: league_start=true picked the newest launch by the real clock, so the assertions below
    # broke 14 days after 1.0 launched. The tools' date is frozen at the fixture's TODAY.
    monkeypatch.setattr(tools_mod, "_today", lambda: TODAY)
    server.load_modules()


async def test_boss_entry_cost_sums_all_fragments(scen_tools, monkeypatch):
    from poe2mcp.prices import api

    prices = {"Ancient Crisis Fragment": 4.63, "Faded Crisis Fragment": 12.56, "Weathered Crisis Fragment": 6.16}

    async def fake_price_of(name, league=None, category=None):
        return {"name": name, "divine": prices[name], "exalted": 1, "match": "exact"} if name in prices else None

    monkeypatch.setattr(api, "price_of", fake_price_of)
    out = await call("boss_readiness", {"boss": "arbiter of ash", "stats": {"life": 1887, "es": 1738},
                                        "price_entry": True})
    cost = out["entry_cost"]
    assert cost["total_divine"] == 23.35 and cost["complete"] and len(cost["items"]) == 3
    assert cost["breakdown"].startswith("Ancient Crisis Fragment 4.63 + Faded")


async def test_patch_param_targets_1_0(scen_tools):
    out = await call("farm_advice", {"patch": "1.0", "stats": {"dps": "3M", "life": 6000, "res": 75},
                                     "atlas_progress": "first maps"})
    assert out["active_patch"]["patch"] == "1.0" and out["active_patch"]["requested"]
    assert "sc-1-0-commanders" in _ids(out["preview"])
    assert {"sc-yt-city-four-tablets-removed", "sc-p10-pinnacle-atlas-points"} <= set(_ids(out["patch_caveats"]))
    assert "sc-runes-of-aldur" not in _ids(out["farm_now"])
    old = next(x for x in out["farm_now"] if x["id"] == "sc-expedition-tablets")
    assert any("written for 0.5" in f for f in old["flags"])
    ls = await call("farm_advice", {"league_start": True})
    assert ls["active_patch"]["patch"] == "1.0" and ls["stage"]["value"] == "early_endgame"


async def test_progression_next_1_0_caveats_come_from_content(scen_tools):
    out = await call("progression_next", {"patch": "1.0", "atlas_progress": "first maps"})
    cav = _ids(out["patch_caveats"])
    assert "sc-p10-campaign-acts-5-6" in cav and "sc-yt-atlas-70-points" in cav
    assert out["current"][0]["id"] == "sc-yt-atlas-70-points"
    assert any("written for 0.5" in x.get("flag", "") for x in out["current"])
    live = await call("progression_next", {"atlas_progress": "first maps"})
    assert "patch_caveats" not in live


def test_target_patch_selection():
    pre = model.target_patch(LIVE_05, "1.0", today=TODAY)
    assert (pre.patch, pre.days_live, pre.pre_release, pre.requested) == ("1.0", -3, True, True)
    assert model.target_patch(LIVE_05, league_start=True, today=TODAY).patch == "1.0"
    assert model.target_patch(LIVE_05) is LIVE_05
    with pytest.raises(ValueError, match="unknown patch '2.0'"):
        model.target_patch(LIVE_05, "2.0", today=TODAY)


async def test_short_validation_errors(scen_tools):
    miss = await call("boss_readiness", {})
    assert miss["error"].startswith("boss is required") and len(miss["error"]) < 80
    bad = await call("farm_advice", {"patch": "2.0"})
    assert bad["error"].startswith("unknown patch '2.0'") and len(bad["error"]) < 80
    lvl = await call("progression_next", {"level": 70})
    assert lvl["stage"]["value"] == "early_endgame"


# --- S1: build_gaps on the fragile build -------------------------------------------------------------

def test_build_gaps_flags_lopsided_max_hit_and_labels_median_bar(cat):
    out = advise.build_gaps(cat, S2, LIVE_05, {"source": "PoB"})
    assert out["stage"]["value"] == "late_endgame"
    flags = {f["stat"]: f for f in out["flags"]}
    assert "physical_max_hit" in flags and "heuristic" in flags["physical_max_hit"]["basis"]
    assert "3.1x below" in flags["physical_max_hit"]["action"]
    assert "chaos_max_hit" in flags and "fire_max_hit" not in flags
    dps = next(d for key in ("current_stage", "next_stage") for d in out.get(key, {}).get("deficits", [])
               if d["stat"] == "dps")
    # The bar is tied to the stage the build is judged at.
    assert dps["against"] == "late_endgame bar (median of farm thresholds, not a target)"
    assert "not a target" in out["current_stage"]["bar"]["label"]
    assert out["current_stage"]["bar"]["stage"] == out["stage"]["value"] == "late_endgame"
    assert out["defence"]["life_plus_es"] == 3625
    assert advise.size(out) <= advise.OUTPUT_BUDGET


# --- R2: optimistic PoB config, boss DPS config ------------------------------------------------------

def _infernalist(**ca) -> dict:
    return {"character": {"class": "Witch", "ascendancy": "Infernalist", "level": 92},
            "main_skill": {"name": "Dark Consequences"},
            "stats": {"FullDPS": 6_650_000, "Life": 1665, "EnergyShield": 5939, "Evasion": 532, "Armour": 973,
                      "FireResist": 76, "ColdResist": 75, "LightningResist": 75, "ChaosResist": 75},
            "config": {"demonFormStacks": 100, "enemyIsBoss": "Pinnacle", "enemyCriticalWeaknessStacks": 10,
                       "questAct2Something": "x"},
            **({"config_assumptions": ca} if ca else {})}


def test_optimistic_config_is_judged_on_a_realistic_dps(cat):
    # pob.engine contract: dps_delta_pct = FullDPS change if the option were at default;
    # negative = the setting inflates DPS (R2-F: demonFormStacks 100 -> 10 gives -67.5%).
    ca = {"optimistic_config": True, "assumptions": [
        {"key": "demonFormStacks", "value": 100, "default": 10, "dps_delta_pct": -67.5},
        {"key": "conditionEnemyIsolated", "value": True, "default": False, "dps_delta_pct": -20},
        {"key": "enemyCriticalWeaknessStacks", "value": 10, "default": 20, "dps_delta_pct": 29.7}]}
    stats = st.from_pob_summary(_infernalist(**ca))
    out = _farm(cat, stats, limit=10)
    b = out["dps_basis"]
    assert b["optimistic_config"] and b["pob_dps"] == 6_650_000
    # gains over default: 67.5/32.5 and 20/80, summed (conservative for several options)
    assert b["dps_for_verdicts"] == round(6_650_000 / (1 + 67.5 / 32.5 + 20 / 80))     # ~2.0M
    assert "demonFormStacks" in b["warning"] and "conditionEnemyIsolated" in b["warning"]
    assert "enemyCriticalWeaknessStacks" not in b["warning"]          # +29.7%: not inflating
    assert b["assumptions"][0] == "demonFormStacks=100 (default 10): -68% DPS"
    assert out["build"]["dps"] == b["dps_for_verdicts"]
    # One option alone is exact: 6.65M * (1 - 0.675).
    one = st.dps_basis(st.from_pob_summary(_infernalist(optimistic_config=True,
                                                        assumptions=ca["assumptions"][:1])))[1]
    assert one["dps_for_verdicts"] == round(6_650_000 * 0.325)
    # PoB's own recalculation with every inflating option at default wins over the estimate.
    comb = st.dps_basis(st.from_pob_summary(_infernalist(
        optimistic_config=True, assumptions=ca["assumptions"],
        dps_at_defaults={"keys": ["demonFormStacks", "conditionEnemyIsolated"], "FullDPS": 1_700_000})))[1]
    assert comb["dps_for_verdicts"] == 1_700_000 and "PoB recalculated" in comb["warning"]
    # Not optimistic: nothing to correct, no block (boss_readiness still names the config).
    plain_stats = st.from_pob_summary(_infernalist())
    assert "dps_basis" not in _farm(cat, plain_stats)
    assert plain_stats["pob_config"]["demonFormStacks"] == 100 and "questAct2Something" not in plain_stats["pob_config"]
    # A typed DPS replaces PoB's number and its caveats.
    typed = st.merge(stats, st.from_user({"dps": "500k"}))
    assert "dps_basis" not in _farm(cat, typed)


def test_optimistic_config_without_deltas_never_passes_on_dps(cat):
    stats = st.from_pob_summary(_infernalist(optimistic_config=True,
                                             assumptions=[{"key": "demonFormStacks", "value": 100}]))
    out = _farm(cat, stats, limit=15)
    assert "no realistic estimate" in out["dps_basis"]["warning"]
    for x in out["farm_now"]:
        assert not any(c.startswith("dps") for c in x["checks"]), x
    omens = next(x for x in out["almost_ready"] if x["id"] == "sc-abyss-omens")
    assert any("not counted as passed" in c for c in omens["checks"])


def test_boss_readiness_states_dps_config_and_missing_boss_numbers(cat):
    ca = {"optimistic_config": True, "assumptions": [
        {"key": "enemyIsBoss", "value": "Pinnacle", "default": "None", "dps_delta_pct": -15}]}
    out = advise.boss_readiness(cat, st.from_pob_summary(_infernalist(**ca)), LIVE_05, "Xesht",
                                {"source": "PoB build x"})
    assert out["dps_config"].startswith("PoB DPS 6.65M computed with config: demonFormStacks=100, "
                                        "enemyIsBoss=Pinnacle")
    # enemyIsBoss is realistic against a boss: not removed from the DPS for a boss verdict.
    assert "dps_basis" not in out and "verdict uses" not in out["dps_config"]
    # ...but a ramp-stack assumption still is.
    ramp = dict(ca, assumptions=ca["assumptions"] + [
        {"key": "demonFormStacks", "value": 100, "default": 10, "dps_delta_pct": -67.5}])
    out = advise.boss_readiness(cat, st.from_pob_summary(_infernalist(**ramp)), LIVE_05, "Xesht",
                                {"source": "PoB build x"})
    assert "verdict uses 2.16M" in out["dps_config"] and out["dps_basis"]["optimistic_config"]
    assert "time-to-kill" in out["not_computed"] and "not published" in out["not_computed"]
    user = advise.boss_readiness(cat, st.from_user({"dps": "600k"}), LIVE_05, "Xesht")
    assert user["dps_config"] == "DPS 600k as given by you (config unknown)"


# --- R3: pinnacle without a published bar, trimmed labels, warning key list -------------------------

def _with_atziri(cat, reqs: dict | None = None) -> model.Catalog:
    """Fixture catalog + a resist-only pinnacle (as Atziri is in data/content) and a strategy
    that needs her kill."""
    raw = {"loop": "Run the Vaal Temple -> complete the Architect -> kill Atziri"}
    atziri = model.Entry("boss-atziri-red-queen", "Atziri, the Red Queen (Fate of the Vaal)", "boss", "0.5",
                         "unverified", ({"url": "https://maxroll.gg/x", "kind": "guide"},), "", None,
                         "pinnacle", None, None,
                         model.normalize_requirements(reqs if reqs is not None else
                                                      {"resists_capped": True, "other": ["no numbers in sources"]}),
                         ("atziri",), {})
    vaal = model.Entry("sc-vaal-temple", "Vaal Temple: Architect and Atziri", "farming", "0.5", "likely",
                       ({"url": "https://maxroll.gg/y", "kind": "guide"},), "", "late_endgame", None, None, "low",
                       model.normalize_requirements({"resists_capped": True}), (), raw)
    return dataclasses.replace(cat, bosses=[*cat.bosses, atziri], strategies=[*cat.strategies, vaal])


STRONG = st.from_user({"dps": "3M", "life": 6000, "res": 75, "level": 92})


def test_pinnacle_without_bar_is_never_ready(cat):
    c = _with_atziri(cat)
    out = advise.boss_readiness(c, S2, LIVE_05, "Atziri")
    # R3: 39k DPS was 'ready_after_quick_fix' for Atziri because only resists were checked.
    assert out["verdict"] == "unknown"
    assert out["verdict_reason"].startswith("unknown (no published threshold)")
    peer = out["vs_other_pinnacles"]
    assert "HEURISTIC" in peer["basis"] and "median of 4 other pinnacle" in peer["basis"]
    # fixture pinnacles: DPS 1M/1M/500k/1M, life 6000/5000/4000/5000, ES 12k/10k/8k/10k
    assert peer["bar"] == {"min_dps": 1_000_000, "min_life": 5000, "min_es": 10000}
    assert peer["verdict_with_peer_bar"] == "not_ready" and peer["checks"][0].startswith("dps: 39k vs 1M")
    assert list(out).index("verdict_reason") == list(out).index("verdict") + 1
    # Even a build that clears the peer bar is not 'ready' for a boss with no bar of its own.
    strong = advise.boss_readiness(c, STRONG, LIVE_05, "Atziri")
    assert strong["verdict"] == "unknown" and strong["vs_other_pinnacles"]["verdict_with_peer_bar"] == "ready"
    # No numbers at all (resists neither): unknown too, not 'ready, no numeric requirement'.
    bare = advise.boss_readiness(_with_atziri(cat, {}), STRONG, LIVE_05, "Atziri")
    assert bare["verdict"] == "unknown" and "note" not in bare
    # Bosses with their own bar are unchanged.
    assert "verdict_reason" not in advise.boss_readiness(c, STRONG, LIVE_05, "Xesht")


def test_strategy_gated_on_unbarred_pinnacle_is_not_farm_now(cat):
    c = _with_atziri(cat)
    # 150k: above the late_endgame strategy floor (FX4/R4-S13), so only the boss gate holds the
    # Vaal Temple back (S2's 39k also fails that floor and the item is trimmed off the budget).
    out = _farm(c, st.merge(S2, st.from_user({"dps": "150k"})), limit=15)
    lists = {k: _ids(out[k]) for k in ("farm_now", "almost_ready", "next_tier")}
    assert "sc-vaal-temple" not in lists["farm_now"] + lists["almost_ready"]
    vaal = next(x for x in out["next_tier"] if x["id"] == "sc-vaal-temple")
    gate = next(ch for ch in vaal["checks"] if ch.startswith("boss_gate"))
    assert "unknown (no published threshold)" in gate and "heuristic): not_ready" in gate and gate.endswith("FAIL")
    # Strong enough for the peer median: still unknown (blocking), never farm_now.
    ok = _farm(c, STRONG, limit=15)
    assert "sc-vaal-temple" not in _ids(ok["farm_now"])
    vaal = next(x for x in ok["next_tier"] if x["id"] == "sc-vaal-temple")
    assert vaal["verdict"] == "unknown" and any(ch.endswith("-> unknown") for ch in vaal["checks"])
    # The Arbiter-gated rush still clears for the strong build (gates with a bar are unchanged).
    assert "sc-atlas-rush" in _ids(_farm(c, STRONG, atlas_progress="first maps", limit=15)["farm_now"])


def test_trimmed_labels_match_what_is_left():
    out = {"farm_now": [], "preview": [{"id": f"p{i}", "summary": "x" * 900} for i in range(3)],
           "tips": [{"id": f"t{i}", "text": "y" * 900} for i in range(3)]}
    advise.fit(out, budget=2500)
    dropped = out["trimmed"]["dropped"]
    # R3: 'preview' was listed as dropped while one preview item was still shown.
    assert len(out["preview"]) == 1 and "preview beyond 1" in dropped and "preview" not in dropped
    assert len(out["tips"]) == 1 and "tips beyond 1" in dropped
    advise.fit(out, budget=2500)
    assert len(out["trimmed"]["dropped"]) == len(set(out["trimmed"]["dropped"]))


def test_optimistic_warning_names_the_same_keys_as_assumptions():
    keys = ["demonFormStacks", "conditionEnemyCriticalWeakness", "conditionEnemyCursed", "usePowerCharges",
            "conditionEnemyIsolated", "enemyShocked"]
    ca = {"optimistic_config": True,
          "assumptions": [{"key": k, "value": 1, "default": 0, "dps_delta_pct": -10 - i} for i, k in enumerate(keys)]}
    for n in (5, 6):
        b = st.dps_basis(st.from_pob_summary(_infernalist(**{**ca, "assumptions": ca["assumptions"][:n]})))[1]
        named = b["warning"].split("optimistic config (")[1].split(")")[0]
        listed = [a.split("=")[0] for a in b["assumptions"]]
        assert listed == keys[:5] and named.startswith(", ".join(listed))       # R3: warning had 4 of 5
        assert ("+1 more" in named) == (n == 6)
