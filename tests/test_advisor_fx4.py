"""Round-4 fixes FX4-advisor: CR6-advisor, R4-S01, R4-S04, R4-S11, R4-S13 (advisor parts)."""

import json
from datetime import date
from pathlib import Path

import pytest

from poe2mcp import config, server
from poe2mcp.advisor import advise, fight, model, score
from poe2mcp.advisor import stats as st

FIX = Path(__file__).parent / "fixtures" / "advisor"
SCEN = FIX / "scenario"
TODAY = date(2026, 12, 8)
LIVE_05 = model.PatchInfo("0.5", "0.5", "2026-05-29", 193, True, "fixture")
# R4-S11: HC SSF Monk, T10, 2.5k life + 1k ES, lightning 60, 150k DPS.
S11 = {"level": 78, "life": 2500, "es": 1000, "dps": "150k",
       "res": {"fire": 75, "cold": 75, "lightning": 60, "chaos": -10}}


@pytest.fixture(scope="module")
def real() -> model.Catalog:
    return model.load_catalog(config.CONTENT_DIR)


@pytest.fixture(scope="module")
def scen() -> model.Catalog:
    return model.load_catalog(SCEN)


def _need(real, boss_id: str) -> model.Entry:
    e = real.find(boss_id)
    if e is None:
        pytest.skip(f"{boss_id} not in data/content")
    return e


def _ids(items: list[dict]) -> list[str]:
    return [x["id"] for x in items]


# --- 1. HC dead end for bosses that can never be 'ready' (CR6-1, R4-S11) ------------------------

def test_hc_no_bar_boss_passing_floors_gets_a_go_not_wait_for_ready(real):
    _need(real, "boss-campaign-count-geonor")
    ok = st.from_user({"level": 16, "life": 400, "dps": "5k", "res": {"fire": 30, "cold": 30, "lightning": 30}})
    out = advise.boss_readiness(real, ok, LIVE_05, "Count Geonor", hardcore=True)
    assert out["verdict"] == "unknown" and out["floor"]["verdict_with_floor"] == "ready"
    text = " | ".join(out["hardcore_warnings"])
    assert "until it is 'ready'" not in text
    assert "'ready' is never given" in text and "you may attempt it" in text


def test_hc_no_bar_boss_failing_floor_names_the_floor(real):
    _need(real, "boss-tul-esh-vruun")
    weak = st.from_user({**S11, "life": 1000, "es": 0, "res": 75})
    out = advise.boss_readiness(real, weak, LIVE_05, "tul esh vruun", hardcore=True)
    go = next(w for w in out["hardcore_warnings"] if "no curated bar" in w)
    # 1000 < 1836 x1.5: the failing floor is named with its numbers, not 'wait until ready'.
    assert "do not attempt yet" in go and "pool_floor (life+ES 1000 vs" in go


def test_hc_peer_bar_boss_names_failing_checks_and_takes_the_stricter_verdict(real):
    _need(real, "boss-the-bodach")
    out = advise.boss_readiness(real, st.from_user(S11), LIVE_05, "the bodach", hardcore=True)
    peer = out["vs_other_pinnacles"]
    assert peer["verdict_with_peer_bar"] == "not_ready"
    assert out["verdict"] == "not_ready"                   # was 'stretch' (lightning res only)
    # CR6-7: the bar shown is the HC one the checks used.
    assert peer["bar"]["min_life"] == 6000 and "hardcore" in peer["bar"]
    go = next(w for w in out["hardcore_warnings"] if "no curated bar" in w)
    assert "failing" in go and "dps (150k vs 500k" in go


def test_build_gaps_hardcore_uses_the_farm_advice_margin(real):
    s = st.from_user(S11)
    sc = advise.build_gaps(real, s, LIVE_05, None, "T10 maps", today=TODAY)
    hc = advise.build_gaps(real, s, LIVE_05, None, "T10 maps", today=TODAY, hardcore=True, ssf=True)
    assert not any(d["stat"] == "ehp" for d in sc["next_stage"]["deficits"])       # 3500 >= 3000
    ehp = next(d for d in hc["next_stage"]["deficits"] if d["stat"] == "ehp")
    assert ehp["need"] == 4500 and hc["next_stage"]["bar"]["min_ehp"] == 4500
    assert hc["mode"] == {"hardcore": True, "ssf": True}
    farm = advise.farm_advice(real, s, LIVE_05, atlas_progress="T10 maps", today=TODAY, hardcore=True)
    assert farm["next_stage_bar"]["min_ehp"] == 4500                              # same number in both


def test_progression_next_hardcore_gear_check(real):
    s = st.from_user(S11)
    hc = advise.progression_next(real, s, LIVE_05, None, "T10 maps", today=TODAY, hardcore=True)
    assert hc["gear_check"]["next_stage"]["min_ehp"] == 4500 and hc["mode"]["hardcore"]


async def call(name: str, args: dict) -> dict:
    res = await server.mcp.call_tool(name, args)
    assert not res.is_error, res.content
    sc = res.structured_content
    if sc is None:
        return json.loads(res.content[0].text)
    return sc.get("result", sc) if set(sc) == {"result"} else sc


async def test_build_gaps_tool_takes_hardcore_and_ssf(monkeypatch):
    import poe2mcp.tools.advisor as tools_mod

    monkeypatch.setattr(config, "CONTENT_DIR", SCEN)
    monkeypatch.setattr(tools_mod, "active_patch", lambda: LIVE_05)
    monkeypatch.setattr(tools_mod, "_today", lambda: TODAY)
    server.load_modules()
    args = {"stats": {"dps": "300k", "life": 3500, "res": 75}, "atlas_progress": "T10"}
    sc = await call("build_gaps", args)
    hc = await call("build_gaps", {**args, "hardcore": True, "ssf": True})
    assert "mode" not in sc and hc["mode"] == {"hardcore": True, "ssf": True}
    assert hc["next_stage"]["bar"]["min_ehp"] == 1.5 * sc["next_stage"]["bar"]["min_ehp"]
    prog = await call("progression_next", {**args, "hardcore": True})
    assert prog["mode"]["hardcore"]


# --- 2. Acts 5/6 are campaign, not pinnacle (CR6-2) ----------------------------------------------

def test_act5_6_entry_is_judged_on_campaign_floors(real):
    e = _need(real, "boss-1-0-conquerors-of-wraeclast")
    assert e.tier != "pinnacle" and fight.is_campaign(e)
    s = st.from_user({"level": 58, "life": 1800, "dps": "40k", "res": 75})
    for q in ("Act 5 boss", "Act 6 boss"):
        out = advise.boss_readiness(real, s, LIVE_05, q)
        assert out["boss"]["id"] == e.id and out["boss"]["stage"] == "campaign"
        assert "vs_other_pinnacles" not in out and not any("500k" in c for c in out["checks"])
        assert out["floor"]["boss_level"] == 60


def _act_boss(tags: list[str]) -> model.Entry:
    return model._entry({"id": "boss-x", "title": "X", "category": "boss", "patch": "1.0", "confidence": "likely",
                         "sources": [{"url": "https://example.com", "kind": "guide"}], "summary": "s",
                         "tier": "map_boss", "tags": tags, "requirements": {}})


def test_act_level_table_covers_acts_5_and_6():
    assert fight.boss_level(_act_boss(["act-5"]))[0] == 60
    lvl, how, lower = fight.boss_level(_act_boss(["act-6"]))
    assert lvl == 60 and lower and "not published" in how
    # the latest act of an entry tagged with several decides
    assert fight.boss_level(_act_boss(["act-1", "act-5"]))[0] == 60


# --- 3. 'campaign done' and number parsing (CR6-3, CR6-4) ----------------------------------------

@pytest.mark.parametrize("text", ["campaign done", "кампания пройдена", "кампанию прошёл", "done with acts",
                                  "after acts", "interludes done", "прошёл все акты", "campaign is finished"])
def test_campaign_done_is_early_endgame(text):
    assert score.infer_stage(text, 66)[0] == "early_endgame"


@pytest.mark.parametrize("text", ["campaign not done", "кампания не пройдена", "campaign act 3"])
def test_campaign_still_running_is_campaign(text):
    assert score.infer_stage(text, 66)[0] == "campaign"


def test_farm_advice_campaign_done_offers_farms(real):
    out = advise.farm_advice(real, st.from_user({"level": 66, "dps": "150k", "life": 3000, "res": 75}), LIVE_05,
                             atlas_progress="campaign done", today=TODAY)
    assert out["stage"]["value"] == "early_endgame" and out["farm_now"]


def test_no_ready_note_only_points_at_non_empty_lists(scen):
    out = advise.farm_advice(scen, st.from_user({"dps": "1k", "life": 100, "res": 0}), LIVE_05,
                             atlas_progress="T15", today=TODAY, limit=15)
    note = next(n for n in out["notes"] if n.startswith("No curated strategy"))
    assert ("almost_ready" in note) == bool(out["almost_ready"])


@pytest.mark.parametrize("v, want", [("6.000", 6000.0), ("600.000", 600000.0), ("1.000.000", 1e6),
                                     ("0,600кк", 600000.0), ("0,750кк", 750000.0), ("−5", -5.0),
                                     ("1.250M", 1.25e6), ("0.600", 0.6), ("6,000", 6000.0), ("1,5к", 1500.0),
                                     ("1.5", 1.5)])
def test_parse_number_separators(v, want):
    assert st.parse_number(v) == want


def test_ci_from_pob_keys_survives_chaos_res_in_the_same_dict():
    s = st.from_user({"Life": 1, "EnergyShield": 9000, "ChaosResist": -60, "FullDPS": 2e6})
    assert s["chaos_immune"] and s["res"]["chaos"] == st.CHAOS_IMMUNE_RES          # CR6-6
    merged = st.merge(st.from_pob_summary({"Life": 1, "EnergyShield": 9000}), st.from_user({"chaos_res": -60}))
    assert merged["res"]["chaos"] == st.CHAOS_IMMUNE_RES


# --- 4. SSF keeps the Ritual omen farm (CR6-5) ---------------------------------------------------

def _strat(i: str, loop: str) -> model.Entry:
    return model._entry({"id": i, "title": i, "category": "farming", "patch": "0.5", "confidence": "likely",
                         "sources": [{"url": "https://example.com/" + i, "kind": "guide"}], "summary": "s",
                         "stage": "mid_endgame", "tags": [], "requirements": {"resists_capped": True},
                         "loop": loop})


def test_ssf_buy_means_trade_only_with_trade_markers():
    assert advise.trade_need(_strat("a", "Run all altars -> buy/defer omens -> spend all Tribute -> leave.")) != "buy"
    assert advise.trade_need(_strat("b", "Buy omens on trade -> run altars")) == "buy"
    assert advise.trade_need(_strat("c", "Buy splinters -> craft Breachstone -> kill Xesht")) == "buy"


def test_ssf_farm_advice_keeps_the_real_ritual_omen_farm(real):
    _need(real, "farm-ritual-omens-standard")
    out = advise.farm_advice(real, st.from_user({"dps": "800k", "life": 5000, "res": 75}), LIVE_05,
                             atlas_progress="T15", today=TODAY, ssf=True, limit=15)
    assert "farm-ritual-omens-standard" not in (out.get("excluded_ssf") or [])
    assert "farm-ritual-omens-standard" in _ids(out["farm_now"] + out["almost_ready"] + out["next_tier"])


# --- 5. strategies with no DPS threshold are not 'ready' far below the stage bar (R4-S13) --------

def test_no_threshold_strategy_is_not_ready_for_a_3k_dps_build(real):
    for sid in ("farm-abyssal-ravines", "farm-trial-of-chaos-0-5-5"):
        _need(real, sid)
    amazon = st.from_user({"dps": 3400, "life": 2500, "es": 388, "res": 75, "level": 95})
    out = advise.farm_advice(real, amazon, LIVE_05, atlas_progress="half atlas", today=TODAY, limit=15)
    shown = {x["id"]: x for x in out["farm_now"] + out["almost_ready"] + out["next_tier"]}
    assert not {"farm-abyssal-ravines", "farm-trial-of-chaos-0-5-5"} & set(_ids(out["farm_now"]))
    rav = shown["farm-abyssal-ravines"]
    assert rav["verdict"] == "not_ready" and any(c.startswith("dps_floor:") and "FAIL" in c for c in rav["checks"])
    # A build that clears the floor keeps them ready (no change for real farmers).
    strong = st.from_user({"dps": "400k", "life": 4000, "res": 75})
    floors = advise.strategy_floors(real, strong)
    assert "farm-abyssal-ravines" not in floors and "farm-trial-of-chaos-0-5-5" not in floors
    assert score.score_entry(real.find("farm-abyssal-ravines"), strong, gates=floors).verdict == "ready"


def test_strategy_pool_floor_uses_hardcore_margin(scen):
    # 2500 passes the level-75 floor (2306) in softcore, fails it x1.5 (3459) in hardcore.
    pool_2500 = st.from_user({"dps": "5M", "life": 2500, "res": 75})
    e = next(e for e in scen.strategies if e.stage == "mid_endgame" and not e.requirements.min_ehp
             and not e.requirements.min_life and not e.requirements.min_es)
    assert e.id not in advise.strategy_floors(scen, pool_2500)
    hc = advise.strategy_floors(scen, pool_2500, hc=True)[e.id]
    assert [(c.name, c.need) for c in hc] == [("pool_floor", fight.pool_floor(75) * 1.5)]


# --- 6. S04: realistic DPS honours user-set config; one-shot; TTK vs DPS bar; phase heal ---------

def _pob(user_keys: list[str]) -> st.BuildStats:
    return st.from_pob_summary({
        "stats": {"FullDPS": 1465541, "Life": 1665, "EnergyShield": 5939, "FireResist": 76, "ColdResist": 76,
                  "LightningResist": 76, "ChaosResist": 20},
        "config": {"multiplierWitheredStackCount": 4, "demonFormStacks": 100},
        "config_assumptions": {
            "optimistic_config": True, "user_set_keys": user_keys,
            "assumptions": [{"key": "demonFormStacks", "value": 100, "default": 10, "dps_delta_pct": -40.0},
                            {"key": "multiplierWitheredStackCount", "value": 4, "default": 0, "dps_delta_pct": -16.7}],
            "dps_at_defaults": {"keys": ["demonFormStacks", "multiplierWitheredStackCount"], "FullDPS": 765705}}})


def test_dps_basis_keeps_options_the_player_set():
    none, info = st.dps_basis(_pob([]))
    assert round(none["dps"]) == 765705
    kept, info = st.dps_basis(_pob(["multiplierWitheredStackCount"]))
    # the all-defaults number reset the user's option too: the per-option estimate without it
    assert round(kept["dps"]) == round(1465541 / (1 + 40 / 60))
    assert info["dps_all_defaults"] == 765705 and info["kept_as_set_by_you"][0].startswith("multiplierWithered")
    full, info = st.dps_basis(_pob(["multiplierWitheredStackCount", "demonFormStacks"]))
    assert full["dps"] == 1465541 and "optimistic_config" not in info


def test_dps_basis_reads_the_pob_module_shape_of_user_set_options():
    # pob.engine.config_assumptions_block: user-set options are flagged user_set, not optimistic.
    s = st.from_pob_summary({
        "stats": {"FullDPS": 1465541},
        "config_assumptions": {"optimistic_config": False, "user_set_keys": ["multiplierWitheredStackCount"],
                               "assumptions": [{"key": "multiplierWitheredStackCount", "value": 4, "default": 0,
                                                "dps_delta_pct": -16.7, "user_set": True}]}})
    out, info = st.dps_basis(s, for_boss=True)
    assert out["dps"] == 1465541 and info["kept_as_set_by_you"][0].startswith("multiplierWitheredStackCount=4")
    line = advise.dps_config_line(out, info, "PoB build b1")
    assert "kept as set by you" in line


def test_one_shot_lists_unquantified_heavy_hits_vs_physical_max_hit(real):
    _need(real, "boss-xesht-we-that-are-one")
    s = st.from_user({"dps": "800k", "life": 1665, "es": 5939, "res": 75,
                      "max_hit": {"physical": 8809, "fire": 31000, "cold": 30000, "lightning": 30000, "chaos": 20600}})
    out = advise.boss_readiness(real, s, LIVE_05, "Ксешт")
    shot = out["one_shot"]
    assert "Physical Barrage (physical)" in shot["unquantified_heavy_hits"]
    assert "unknown" in shot["answer"] and "max physical hit is 8809" in shot["answer"]


def test_one_shot_quantifies_avoidable_hits_and_estimates_max_hit_from_pool():
    hits = [{"name": "Big Slam", "damage_type": "physical", "approx_damage": 12000, "unavoidable": False},
            {"name": "Nuke", "damage_type": "fire", "approx_damage": 20000, "unavoidable": True}]
    e = model._entry({"id": "boss-t", "title": "T", "category": "boss", "patch": "0.5", "confidence": "likely",
                      "sources": [{"url": "https://example.com", "kind": "guide"}], "summary": "s", "tier": "pinnacle",
                      "tags": [], "requirements": {}, "notable_hits": hits,
                      "dangerous_mechanics": ["Big Slam: heavy physical", "Crushing Fists: slams in sequence"]})
    s = st.from_user({"life": 3500, "res": 75})
    shot = fight.one_shot(e, s)
    assert shot["avoidable_hits"][0]["hit"] == "Big Slam" and shot["avoidable_hits"][0]["result"].startswith("kills")
    assert shot["unquantified_heavy_hits"] == ["Crushing Fists"]              # Big Slam has a number
    # S11: no PoB max hit -> estimated from the pool and res, labelled
    nuke = next(r for r in fight.hit_checks(e, s) if r["hit"] == "Nuke")
    assert nuke["result"].startswith("kills you") and "estimated" in nuke["max_hit_basis"]


def test_arbiter_ttk_includes_phase_heal_and_follows_the_dps_bar(real):
    e = _need(real, "boss-arbiter-of-ash")
    lo, hi, _ = fight.phase_heal(e)
    assert (lo, hi) == (1.5, 2.0)
    s = st.from_user({"dps": 765705, "life": 1665, "es": 5939, "res": 76})
    ttk = advise.boss_readiness(real, s, LIVE_05, "arbiter of ash")["time_to_kill"]
    assert ttk["ttk_seconds"] == 12.4 and ttk["ttk_with_phase_heal_seconds"] == "18.5-24.7"
    assert ttk["verdict"].startswith("below the curated DPS bar") and "'fast' by pure uptime only" in ttk["verdict"]


# --- 7. S01: 1.0 checklist resist penalty vs official notes --------------------------------------

@pytest.fixture
def official_1_0_notes(tmp_path, monkeypatch):
    """A minimal official 1.0.0 notes file without resistance-penalty values (the real notes live
    in the gitignored data/raw/patchnotes, absent in a fresh clone)."""
    from poe2mcp.kb import patchnotes
    (tmp_path / "1.0.0.official.md").write_text(
        "# Path of Exile 2 patch notes 1.0.0\n\n- Version: 1.0.0\n"
        "- Source URL: https://pathofexile2.com/community/post/683\n"
        "- Source: official pathofexile2.com patch notes forum (post 683), parsed by poe2mcp\n"
        "Thread title: Content Update 1.0.0\nPost date (ISO): 2026-12-08T00:00:00Z\n\n---\n\n"
        "## Player Changes\n\n- Added a new skill tree for the Duelist.\n- Monsters in Act 4 deal less damage.\n",
        encoding="utf-8")
    monkeypatch.setattr(patchnotes, "raw_dir", lambda: tmp_path)
    advise._official_notes.cache_clear()
    yield
    advise._official_notes.cache_clear()


def test_unverified_1_0_penalty_line_is_marked_unknown(real, official_1_0_notes):
    _need(real, "prog-campaign-checklist-1-0")
    p10 = model.target_patch(LIVE_05, "1.0", None, None, TODAY)
    out = advise.progression_next(real, st.from_user({"level": 1}), p10, None, "campaign act 1",
                                  league_start=True, today=TODAY)
    views = {v["id"]: v for v in out["current"] + out["next"]}
    line = next(x for x in views["prog-campaign-checklist-1-0"]["checklist"] if "penalt" in x)
    assert "UNVERIFIED for 1.0" in line and "unknown for 1.0" in line
    # A verified checklist is not touched.
    e05 = real.find("prog-campaign-checklist-0-5")
    if e05 is not None:
        assert all("UNVERIFIED" not in advise._official_check(e05, str(x)) for x in e05.get("checklist") or [])


# --- boss names: Russian stop words, digits (CR6-8 part) -----------------------------------------

def test_bare_russian_boss_word_matches_nothing_specific(real):
    assert advise.find_boss(real, "босс")[0] is None


def test_unknown_mechanics_count_as_undocumented_in_hc(real):
    _need(real, "boss-1-0-conquerors-of-wraeclast")
    out = advise.boss_readiness(real, st.from_user({"level": 62, "life": 3000, "res": 75}), LIVE_05,
                                "Act 5 boss", hardcore=True)
    assert any("not (fully) documented" in w for w in out["hardcore_warnings"])


def test_scen_catalog_unchanged_for_strong_builds(scen):
    strong = st.from_user({"dps": "3M", "life": 6000, "res": 75})
    out = advise.farm_advice(scen, strong, LIVE_05, atlas_progress="T15", today=TODAY, limit=15)
    assert not any(any(ch.startswith(("dps_floor", "pool_floor")) for ch in x["checks"])
                   for x in out["farm_now"] + out["almost_ready"] + out["next_tier"])
