"""Regressions for audit findings A16-advisor, A25-scn-leveling, A26-scn-english (advisor parts)."""

import dataclasses
import json
from datetime import date
from pathlib import Path

import pytest

from poe2mcp import config, server
from poe2mcp.advisor import advise, fight, gaps, model, score
from poe2mcp.advisor import stats as st

FIX = Path(__file__).parent / "fixtures" / "advisor"
SCEN = FIX / "scenario"
TODAY = date(2026, 12, 8)
LIVE_05 = model.PatchInfo("0.5", "0.5", "2026-05-29", 193, True, "fixture")
# 1.0 live for 35 days: past the 14-day league-start window, not requested.
LIVE_10_LATE = model.PatchInfo("1.0", "1.0", "2026-12-11", 35, True, "fixture")
S2 = st.from_pob_summary(json.loads((FIX / "pob_summary_s2.json").read_text(encoding="utf-8")))


@pytest.fixture(scope="module")
def cat() -> model.Catalog:
    return model.load_catalog(SCEN)


@pytest.fixture(scope="module")
def real() -> model.Catalog:
    return model.load_catalog(config.CONTENT_DIR)


def _ids(items: list[dict]) -> list[str]:
    return [x["id"] for x in items]


def _real_boss(real, boss_id: str):
    if not real.find(boss_id):
        pytest.skip(f"{boss_id} not in data/content")


# --- (1) bosses without curated thresholds are never ready -----------------------------------------

def test_count_geonor_level_3_is_not_ready(real):
    _real_boss(real, "boss-campaign-count-geonor")
    tiny = st.from_user({"level": 3, "life": 60, "es": 0, "dps": 1,
                         "res": {"fire": -30, "cold": -30, "lightning": -30, "chaos": -30}})
    out = advise.boss_readiness(real, tiny, LIVE_05, "Count Geonor")
    assert out["boss"]["id"] == "boss-campaign-count-geonor" and out["boss"]["stage"] == "campaign"
    assert out["verdict"] == "not_ready"
    assert "level" in out["verdict_reason"] and "pool_floor" in out["verdict_reason"]
    assert out["floor"]["boss_level"] == 15 and "HEURISTIC" in out["floor"]["basis"]
    # A25-8: no endgame chaos-res advice for a campaign boss.
    assert not any(m["stat"] == "chaos_res" for m in out.get("missing", []))
    # No stats at all: unknown with a reason, never 'ready'.
    none = advise.boss_readiness(real, st.empty(), LIVE_05, "Count Geonor")
    assert none["verdict"] == "unknown" and "not computable" in none["verdict_reason"]


@pytest.mark.parametrize("boss", ["count geonor", "jamanra", "doryani", "viper napuatzi",
                                  "boss-crisis-citadel-bosses", "boss-tul-esh-vruun", "queen in the mists",
                                  "boss-fortress-phya-phyx", "olroth"])
def test_no_bar_boss_is_never_ready_at_any_tier(real, boss):
    if advise.find_boss(real, boss)[0] is None:
        pytest.skip(f"{boss} not in data/content")
    god = st.from_user({"level": 100, "life": 9000, "es": 9000, "dps": "50M", "res": 80, "chaos_res": 75,
                        "max_hit": {t: 50000 for t in st.HIT_TYPES}})
    out = advise.boss_readiness(real, god, LIVE_05, boss)
    e = real.find(out["boss"]["id"])
    if advise.missing_bars(e):
        assert out["verdict"] == "unknown", out
        assert "never judged 'ready'" in out["verdict_reason"] or "never judged ready" in out["verdict_reason"]


def test_a26_fragile_build_is_not_ready_for_citadels_and_breachlords(real):
    weak = st.from_pob_summary({"Life": 800, "EnergyShield": 0, "FireResist": 75, "ColdResist": 75,
                                "LightningResist": 75, "ChaosResist": -60, "CombinedDPS": 5000})
    for boss in ("boss-crisis-citadel-bosses", "boss-tul-esh-vruun"):
        _real_boss(real, boss)
        out = advise.boss_readiness(real, weak, LIVE_05, boss, hardcore=True)
        assert out["verdict"] == "not_ready", (boss, out["checks"])
        assert any("do not attempt" in w for w in out["hardcore_warnings"])
        assert not any("null" in c for c in out.get("unchecked_conditions", []))     # A26-12


def test_a25_doryani_with_negative_res_is_not_ready(real):
    _real_boss(real, "boss-campaign-doryani")
    s = st.from_user({"res": {"fire": -10, "cold": 0, "lightning": 5}})
    out = advise.boss_readiness(real, s, model.PatchInfo("1.0", "1.0", "2026-12-11", -3, False, "f"), "doryani")
    assert out["verdict"] not in ("ready", "ready_after_quick_fix")
    assert any(c.startswith("res_floor") and "FAIL" in c for c in out["checks"])


def test_floor_uses_curated_life_and_hits():
    raw = {"id": "boss-x", "title": "X (citadel)", "category": "boss", "patch": "0.5", "confidence": "likely",
           "sources": [{"url": "https://poe2db.tw/us/X", "kind": "poe2db"}], "summary": "s", "tier": "citadel",
           "tags": ["x"], "requirements": {"resists_capped": True},
           "life": [{"monster": "X", "variant": "area", "level": 65, "value": 1_155_778}],
           "notable_hits": [{"name": "GSGeneticsScientistFemaleGravitySlamImpact", "damage_type": "physical",
                             "approx_damage": 4002, "level": 65}]}
    e = model._entry(raw)
    c = model.Catalog(strategies=[], bosses=[e], progression=[], mistakes=[])
    slow = st.from_user({"level": 70, "life": 3000, "res": 75, "dps": "2k", "max_hit": {"physical": 3000}})
    out = advise.boss_readiness(c, slow, LIVE_05, "boss-x")
    assert out["verdict"] == "not_ready" and out["floor"]["boss_level"] == 65
    assert any(x.startswith("ttk") and "FAIL" in x for x in out["checks"])
    assert any(x.startswith("max_hit") and "FAIL" in x for x in out["checks"])
    ok = st.from_user({"level": 70, "life": 2500, "res": 75, "dps": "1M", "max_hit": {"physical": 9000}})
    good = advise.boss_readiness(c, ok, LIVE_05, "boss-x")
    assert good["verdict"] == "unknown" and good["floor"]["verdict_with_floor"] == "ready"
    # Hardcore: the same build misses the x1.5 floor margin -> not judged as passing.
    hc = advise.boss_readiness(c, ok, LIVE_05, "boss-x", hardcore=True)
    assert hc["floor"]["verdict_with_floor"] != "ready" and hc["mode"]["hardcore"]
    # A16-13: hits get readable names, the id is kept.
    hit = good["time_to_kill"]["unavoidable_hits"][0]
    assert hit["hit"] == "Genetics Scientist Female Gravity Slam Impact" and hit["skill_id"].startswith("GS")
    assert fight.hit_name("GSDemonClawBossFlameSeedDonutNuke") == "Flame Seed Donut Nuke"
    assert "heuristic" in good["time_to_kill"]["band_basis"]                     # A16-8


def test_pinnacle_bosses_with_bars_unchanged(cat):
    strong = st.from_user({"dps": "3M", "life": 6000, "res": 75, "level": 92})
    out = advise.boss_readiness(cat, strong, LIVE_05, "Xesht")
    assert out["verdict"] == "ready" and "verdict_reason" not in out


# --- (2) decimal comma -------------------------------------------------------------------------------

@pytest.mark.parametrize("text,want", [
    ("0,6кк", 600_000), ("5,5k", 5_500), ("1.5 млн", 1_500_000), ("1,5M", 1_500_000), ("75,5", 75.5),
    ("5,2k", 5_200), ("6,000", 6_000), ("1,200,000", 1_200_000), ("300 тыс", 300_000),
    ("300 тыс.", 300_000), ("1 200 000", 1_200_000), ("2 million", 2_000_000), ("-0,5", -0.5),
    ("1,2,3", None),
])
def test_parse_number_decimal_comma(text, want):
    assert st.parse_number(text) == want


def test_decimal_comma_does_not_make_arbiter_ready(cat):
    s = st.from_user({"dps": "0,6кк", "life": "5,5k", "res": 75})
    assert s["dps"] == 600_000 and s["life"] == 5500
    out = advise.boss_readiness(cat, s, LIVE_05, "arbiter of ash")
    assert out["verdict"] == "stretch"


# --- (3) campaign characters get no map farms in farm_now -------------------------------------------

def test_campaign_character_gets_no_map_farms_now(cat):
    lvl40 = st.from_user({"dps": "20k", "life": 1500, "res": 75, "level": 40})
    out = advise.farm_advice(cat, lvl40, LIVE_05, limit=10, today=TODAY)
    assert out["stage"]["value"] == "campaign"
    assert all(x["stage"] == "campaign" for x in out["farm_now"] + out["almost_ready"]), out["farm_now"]
    assert "sc-expedition-tablets" in _ids(out["next_tier"])
    assert any("waystones" in n for n in out["notes"])
    # Endgame characters are unchanged: the next stage's ready farms are still farm_now.
    ok = advise.farm_advice(cat, st.from_user({"dps": "3M", "life": 6000, "res": 75}), LIVE_05,
                            atlas_progress="first maps", limit=15, today=TODAY)
    assert {"sc-abyss-omens"} <= set(_ids(ok["farm_now"]))


# --- (4) Chaos Inoculation ---------------------------------------------------------------------------

def test_chaos_inoculation_is_not_flagged_as_no_chaos_defence():
    pob = st.from_pob_summary({"Life": 1, "EnergyShield": 9000, "ChaosResist": -20, "FireResist": 75})
    assert pob["chaos_immune"] and not any(f["stat"] == "chaos_res" for f in gaps.flags(pob))
    flag = st.from_pob_summary({"ChaosInoculation": True, "Life": 1, "EnergyShield": 50})
    assert flag["chaos_immune"]
    typed = st.from_user({"es": 9000, "res": {"fire": 75, "cold": 75, "lightning": 75, "chaos": "immune"}})
    assert typed["chaos_immune"] and "chaos_res" not in st.missing(typed)
    assert not any(f["stat"] == "chaos_res" for f in gaps.flags(typed))
    assert st.from_user({"chaos_res": "CI"})["chaos_immune"]
    # A normal build at -20% chaos still gets the flag.
    assert any(f["stat"] == "chaos_res" for f in gaps.flags(st.from_user({"life": 3000, "chaos_res": -20})))


# --- (5) threshold source naming one site, linking another -------------------------------------------

def test_threshold_source_keeps_url_is_named_source_flag():
    raw = {"id": "x", "title": "X", "category": "farming", "patch": "0.5", "confidence": "likely",
           "sources": [{"url": "https://www.switchbladegaming.com/x/", "kind": "guide"}], "summary": "s",
           "stage": "mid_endgame", "tags": [],
           "requirements": {"min_dps": 200000, "other": ["DPS/EHP = generic T15 baseline (timesaver)"]}}
    e = model._entry(raw)
    view = advise._item_view(score.score_entry(e, st.empty()))
    assert view["threshold_source"]["url_is_named_source"] is False


# --- (6) 1.0 caveats stay while the advice is 0.5 content --------------------------------------------

def test_caveats_outlive_the_league_start_window(cat):
    out = advise.farm_advice(cat, S2, LIVE_10_LATE, atlas_progress="T15", limit=10, today=date(2027, 1, 15))
    assert not LIVE_10_LATE.league_start
    assert any("written for 0.5" in f for x in out["farm_now"] + out["next_tier"] for f in x.get("flags", []))
    assert {"sc-yt-city-four-tablets-removed", "sc-p10-pinnacle-atlas-points"} <= set(_ids(out["patch_caveats"]))
    prog = advise.progression_next(cat, S2, LIVE_10_LATE, atlas_progress="first maps", today=date(2027, 1, 15))
    flags = [x.get("flag", "") for x in prog["current"] + prog["next"]]
    assert any("written for 0.5" in f for f in flags)
    # A flag never points at a patch_caveats block that is not there.
    assert "patch_caveats" in prog or not any("patch_caveats" in f for f in flags)
    assert "sc-p10-campaign-acts-5-6" in _ids(prog["patch_caveats"])
    # A25-10: the bar's resist requirement is not worded as a claim about the build.
    for g in prog["gear_check"].values():
        assert "resists_capped" not in g


# --- (7) progress parser RU/EN ----------------------------------------------------------------------

@pytest.mark.parametrize("text,want", [
    ("активно фармлю карты 15 тира", "mid_endgame"),
    ("карты 15 тира", "mid_endgame"),
    ("15 tier maps", "mid_endgame"),
    ("мапы 16+", "late_endgame"),
    ("жёлтые карты", "early_endgame"),
    ("желтые карты", "early_endgame"),
    ("прошёл кампанию", "early_endgame"),
    ("прошел кампанию", "early_endgame"),
    ("beat the campaign", "early_endgame"),
    ("только начал кампанию", "campaign"),
    ("started the campaign", "campaign"),
    ("в 3 акте", "campaign"),
    ("act 3", "campaign"),
])
def test_progress_parser(text, want):
    stage, how = score.infer_stage(text, 92)
    assert stage == want and how.startswith("atlas_progress"), (text, stage, how)


@pytest.mark.parametrize("text,not_want", [
    ("активно фармлю карты", "campaign"),           # '\bакт' matched 'активно'
    ("весь атлас ещё не закрыл", "late_endgame"),   # negation after the phrase
    ("не закрыл атлас", "late_endgame"),
    ("haven't completed the atlas", "late_endgame"),
])
def test_progress_parser_false_positives(text, not_want):
    assert score.infer_stage(text, 70)[0] != not_want


# --- hardcore / ssf ------------------------------------------------------------------------------------

def test_farm_advice_hardcore_is_stricter(cat):
    sc = advise.farm_advice(cat, S2, LIVE_05, atlas_progress="T15", limit=10, today=TODAY)
    hc = advise.farm_advice(cat, S2, LIVE_05, atlas_progress="T15", limit=10, today=TODAY, hardcore=True)
    assert "sc-ravines" in _ids(sc["farm_now"])                       # ready after a 6-point res fix
    assert "quick_fixes" not in hc and "sc-ravines" not in _ids(hc["farm_now"])
    assert hc["mode"]["hardcore"] and len(hc["hardcore_warnings"]) >= 2
    abyss = next(x for x in hc["farm_now"] + hc["almost_ready"] + hc["next_tier"] if x["id"] == "sc-abyss-omens")
    assert any(c.startswith("ehp:") and "FAIL" in c for c in abyss["checks"])   # 3625 < 3000 x1.5
    # 'hardcore ssf' typed as a playstyle sets the modes instead of being ignored (A26-5).
    typed = advise.farm_advice(cat, S2, LIVE_05, atlas_progress="T15", today=TODAY, playstyle="hardcore ssf")
    assert typed["mode"] == {"hardcore": True, "ssf": True}
    odd = advise.farm_advice(cat, S2, LIVE_05, atlas_progress="T15", today=TODAY, playstyle="xyzzy")
    assert any("not recognised" in n for n in odd["notes"])


def test_farm_advice_ssf_drops_trade_dependent_advice(cat):
    def strat(i: str, loop: str) -> model.Entry:
        return model._entry({"id": i, "title": i, "category": "farming", "patch": "0.5", "confidence": "likely",
                             "sources": [{"url": "https://example.com/" + i, "kind": "guide"}], "summary": "s",
                             "stage": "mid_endgame", "tags": [], "requirements": {"resists_capped": True},
                             "loop": loop, "returns": "10 div/hour"})
    extra = [strat("sc-buy-splinters", "Buy splinters -> craft Breachstone -> kill Xesht"),
             strat("sc-farm-or-buy", "Farm or buy splinters -> kill"),
             strat("sc-sell-loot", "Run maps -> bulk-sell essences")]
    c = dataclasses.replace(cat, strategies=[*cat.strategies, *extra])
    strong = st.from_user({"dps": "3M", "life": 6000, "res": 75})
    trade = advise.farm_advice(c, strong, LIVE_05, atlas_progress="T15", limit=15, today=TODAY)
    assert "sc-buy-splinters" in _ids(trade["farm_now"] + trade["almost_ready"] + trade["next_tier"])
    out = advise.farm_advice(c, strong, LIVE_05, atlas_progress="T15", limit=15, today=TODAY, ssf=True)
    shown = out["farm_now"] + out["almost_ready"] + out["next_tier"]
    assert "sc-buy-splinters" not in _ids(shown) and out["excluded_ssf"] == ["sc-buy-splinters"]
    assert "sc-farm-or-buy" in _ids(shown)
    assert not any("returns" in x for x in shown)
    sell = next(x for x in shown if x["id"] == "sc-sell-loot")
    assert any(f.startswith("ssf:") for f in sell["flags"])


# --- tools: one frozen clock (A22), hints -------------------------------------------------------------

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
    monkeypatch.setattr(tools_mod, "_today", lambda: TODAY)
    server.load_modules()
    return tools_mod


async def test_tools_use_the_frozen_clock(scen_tools, monkeypatch):
    ls = await call("farm_advice", {"league_start": True})
    assert ls["active_patch"]["patch"] == "1.0"
    # 80 days after the 1.0 launch the newest launch is no longer a league start: the tools read
    # the date from _today(), so tests that freeze it are not time bombs.
    monkeypatch.setattr(scen_tools, "_today", lambda: date(2027, 3, 1))
    late = await call("farm_advice", {"league_start": True})
    assert late["active_patch"]["patch"] == "0.5"


@pytest.mark.parametrize("kind", ["http", "httpx"])
async def test_price_entry_network_failure_degrades(scen_tools, monkeypatch, kind):
    import httpx

    from poe2mcp import http
    from poe2mcp.prices import api

    async def down(name, league=None, category=None):
        if kind == "http":
            raise http.HttpError(0, "https://poe.ninja/x", "", "transport error: connection reset")
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(api, "price_of", down)
    out = await call("boss_readiness", {"boss": "arbiter of ash", "price_entry": True,
                                        "stats": {"dps": "2M", "life": 6000, "res": 75}})
    assert out["verdict"] == "ready"
    cost = out["entry_cost"]
    assert cost["total_divine"] is None and not cost["complete"]
    assert all(r["price"] is None and r["error"].startswith("price unavailable") for r in cost["items"])
    farm = await call("farm_advice", {"price_entry": True, "atlas_progress": "T15",
                                      "stats": {"dps": "3M", "life": 6000, "res": 75}})
    assert farm["farm_now"] and "error" not in farm


async def test_progress_only_keeps_the_no_stats_hint(scen_tools):
    out = await call("farm_advice", {"atlas_progress": "T15"})
    assert "hint" in out                                                       # A16-10
    assert "hint" not in await call("farm_advice", {"stats": {"dps": "100k", "life": 3000}})
