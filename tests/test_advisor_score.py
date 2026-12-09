from datetime import UTC, datetime
from pathlib import Path

import pytest

from poe2mcp.advisor import gaps, model, score
from poe2mcp.advisor import stats as st

CONTENT = Path(__file__).parent / "fixtures" / "advisor" / "content"


@pytest.fixture(scope="module")
def cat() -> model.Catalog:
    return model.load_catalog(CONTENT)


def _stats(dps=None, ehp=None, res=None, chaos=None, life=None, es=None, **kw) -> st.BuildStats:
    d = {"dps": dps, "ehp": ehp, "life": life, "es": es, **kw}
    if res is not None:
        d["res"] = res
    if chaos is not None:
        d["chaos_res"] = chaos
    return st.from_user({k: v for k, v in d.items() if v is not None})


def test_catalog_categories(cat):
    assert {e.id for e in cat.strategies} == {"fx-easy-clear", "fx-hard-boss", "fx-new-patch-farm",
                                               "fx-early-no-numbers"}   # patch-change entry ignored
    assert {e.id for e in cat.bosses} == {"boss-fixture-arbiter", "boss-fixture-no-numbers"}
    assert len(cat.progression) == 2
    assert all(m.id.startswith("bmist-") for m in cat.mistakes) and len(cat.mistakes) == 6


def test_normalize_requirements_parses_text_and_strings():
    r = model.normalize_requirements({"min_dps": "500k", "resists_capped": "true",
                                      "other": ["community: 6000+ life or ~12000 ES"]})
    assert (r.min_dps, r.resists_capped, r.min_life, r.min_es) == (500_000, True, 6000, 12000)
    assert model.normalize_requirements(None) == model.Requirements()
    assert model.normalize_requirements(["just a note"]).other == ("just a note",)


def test_verdicts_ready_stretch_not_ready_unknown(cat):
    easy = cat.find("fx-easy-clear")
    ready = score.score_entry(easy, _stats(300_000, 4000, 75))
    assert ready.verdict == "ready" and all(c.status == "pass" for c in ready.checks)
    stretch = score.score_entry(easy, _stats(120_000, 4000, 75))      # 0.6x DPS = close
    assert stretch.verdict == "stretch"
    not_ready = score.score_entry(easy, _stats(50_000, 4000, 75))     # 0.25x DPS = far
    assert not_ready.verdict == "not_ready"
    res_far = score.score_entry(easy, _stats(300_000, 4000, 60))      # 45 res points missing
    assert res_far.verdict == "not_ready"
    res_close = score.score_entry(easy, _stats(300_000, 4000, {"fire": 68, "cold": 75, "lightning": 70}))
    assert res_close.verdict == "stretch"                              # 12 points: close
    res_quick = score.score_entry(easy, _stats(300_000, 4000, {"fire": 70, "cold": 75, "lightning": 70}))
    assert res_quick.verdict == "ready_after_quick_fix"                # 10 points: quick fix
    assert "(quick fix)" in next(c.text() for c in res_quick.checks if c.name == "resists")
    # A quick fix does not count as one of the stretch fails, nor rescue a far one.
    both = score.score_entry(easy, _stats(120_000, 4000, {"fire": 70, "cold": 75, "lightning": 70}))
    assert both.verdict == "stretch"
    far = score.score_entry(easy, _stats(50_000, 4000, {"fire": 70, "cold": 75, "lightning": 70}))
    assert far.verdict == "not_ready"
    unknown = score.score_entry(easy, st.empty())
    assert unknown.verdict == "unknown" and {c.status for c in unknown.checks} == {"unknown"}
    partial = score.score_entry(easy, _stats(300_000))                # dps known only
    assert partial.verdict == "ready" and any(c.status == "unknown" for c in partial.checks)


def test_ehp_proxy_and_life_or_es(cat):
    easy = cat.find("fx-easy-clear")
    s = score.score_entry(easy, _stats(300_000, res=75, life=2500, es=1000))
    ehp = next(c for c in s.checks if c.name == "ehp")
    assert ehp.status == "pass" and "life+ES" in ehp.detail
    boss = cat.find("boss-fixture-arbiter")
    es_build = score.score_entry(boss, _stats(2_000_000, res=75, life=1, es=11000))
    assert next(c for c in es_build.checks if c.name == "life_or_es").status == "pass"
    assert es_build.verdict == "ready"


def test_min_ehp_is_compared_with_life_plus_es_not_pob_total_ehp(cat):
    # S2: guide min_ehp (~3000) is a life+ES pool; PoB TotalEHP (32k) is another scale.
    pob = st.from_pob_summary({"Life": 1500, "EnergyShield": 500, "TotalEHP": 32072, "FullDPS": 300_000,
                               "FireResist": 75, "ColdResist": 75, "LightningResist": 75})
    ehp = next(c for c in score.score_entry(cat.find("fx-easy-clear"), pob).checks if c.name == "ehp")
    assert ehp.status == "fail" and ehp.have == 2000 and "life+ES" in ehp.detail
    # A user who only typed ehp is still judged on it.
    only = next(c for c in score.score_entry(cat.find("fx-easy-clear"), _stats(300_000, 4000, 75)).checks
                if c.name == "ehp")
    assert only.status == "pass" and "as given" in only.detail


def test_life_or_es_judges_hybrid_pool(cat):
    boss = cat.find("boss-fixture-arbiter")          # 5000+ life or ~10000 ES
    hybrid = score.score_entry(boss, _stats(2_000_000, res=75, life=4000, es=6000))
    c = next(c for c in hybrid.checks if c.name == "life_or_es")
    assert c.status == "pass" and "hybrid" in c.detail      # 4000/5000 + 6000/10000 = 1.4
    s2 = score.score_entry(boss, _stats(2_000_000, res=75, life=1887, es=1738))
    c = next(c for c in s2.checks if c.name == "life_or_es")
    assert c.status == "fail" and round(c.ratio, 2) == 0.55 and c.have == 3625


def test_chaos_requirement(cat):
    hard = cat.find("fx-hard-boss")
    s = score.score_entry(hard, _stats(2_000_000, 5000, 75, chaos=0))
    c = next(c for c in s.checks if c.name == "chaos_res")
    assert c.status == "fail" and c.near and s.verdict == "stretch"


def test_threshold_source_names_matching_site(cat):
    ts = cat.find("fx-easy-clear").threshold_source()
    assert ts["url"] == "https://timesaver.gg/blog/fixture-t15" and ts["confidence"] == "likely"
    assert "timesaver" in ts["note"] and "url_is_named_source" not in ts
    boss_ts = cat.find("boss-fixture-arbiter").threshold_source()
    assert "switchbladegaming" in boss_ts["url"]
    assert cat.find("fx-early-no-numbers").threshold_source() is None


def test_infer_stage():
    assert score.infer_stage("T15", None)[0] == "mid_endgame"
    assert score.infer_stage("tier 16 corrupted", None)[0] == "late_endgame"
    assert score.infer_stage("first maps, white waystones", None)[0] == "early_endgame"
    assert score.infer_stage("pinnacle bosses", None)[0] == "pinnacle"
    assert score.infer_stage("act 3", None)[0] == "campaign"
    assert score.infer_stage("ранний эндгейм", None)[0] == "early_endgame"
    stage, how = score.infer_stage(None, 70)
    assert stage == "early_endgame" and "heuristic" in how
    assert score.infer_stage(None, None)[0] is None
    assert score.next_stage("late_endgame") == "pinnacle" and score.next_stage("pinnacle") is None


@pytest.mark.parametrize("text,want", [
    ("Прошёл половину атласа, T15, пиннаклов не убивал", "mid_endgame"),
    ("половина атласа", "mid_endgame"),
    ("пиннаклов не убивал, половина атласа", "mid_endgame"),
    ("half the atlas, no pinnacles yet", "mid_endgame"),
    ("just started atlas", "early_endgame"),
    ("started atlas", "early_endgame"),
    ("атлас только начал", "early_endgame"),
    ("tier 10", "early_endgame"),
    ("T15", "mid_endgame"),
    ("full atlas done", "late_endgame"),
    ("killing pinnacles", "pinnacle"),
])
def test_infer_stage_free_text(text, want):
    stage, how = score.infer_stage(text, 92)
    assert stage == want and how.startswith("atlas_progress"), how


def test_infer_stage_unrecognised_text_is_reported():
    stage, how = score.infer_stage("пиннаклов не убивал", 92)        # says what is NOT done only
    assert stage == "late_endgame" and "not recognised" in how and "level 92" in how
    stage, how = score.infer_stage("blah", None)
    assert stage is None and "not recognised" in how and "T1-T16" in how


def test_active_patch_from_release_dates():
    rel = {"0.5.5h": datetime(2026, 11, 18, tzinfo=UTC), "1.0.0": datetime(2026, 12, 7, tzinfo=UTC),
           "1.0.0-hotfix1": datetime(2026, 12, 8, tzinfo=UTC)}
    before = model.active_patch(now=datetime(2026, 12, 1, tzinfo=UTC), releases=rel, official=[])
    assert before.patch == "0.5" and before.version == "0.5.5h" and not before.official_notes
    after = model.active_patch(now=datetime(2026, 12, 10, tzinfo=UTC), releases=rel, official=["1.0.0"])
    assert (after.patch, after.since, after.days_live) == ("1.0", "2026-12-07", 3)
    assert after.league_start and after.official_notes
    later = model.active_patch(now=datetime(2027, 2, 1, tzinfo=UTC), releases=rel, official=[])
    assert not later.league_start
    assert model.active_patch(now=datetime(2020, 1, 1, tzinfo=UTC), releases=rel, official=[]).patch is None


def test_rank_prefers_live_patch_and_playstyle(cat):
    s = _stats(300_000, 4000, 75)
    ranked = score.rank(cat.strategies, s, stage="mid_endgame", playstyle="clear", active="1.0")
    ids = [r.entry.id for r in ranked]
    assert ids.index("fx-new-patch-farm") < ids.index("fx-easy-clear")
    old = next(r for r in ranked if r.entry.id == "fx-easy-clear")
    assert old.patch_relation == "older" and any("written for 0.5" in f for f in old.flags)
    same_patch = score.rank(cat.strategies, s, stage="mid_endgame", active="0.5")
    assert same_patch[0].entry.id == "fx-easy-clear"
    boss_pen = score.score_entry(cat.find("fx-hard-boss"), _stats(3_000_000, 5000, 75, chaos=30),
                                 stage="pinnacle", playstyle="clear", active="0.5")
    no_pen = score.score_entry(cat.find("fx-hard-boss"), _stats(3_000_000, 5000, 75, chaos=30),
                               stage="pinnacle", playstyle="bossing", active="0.5")
    assert boss_pen.score < no_pen.score


def test_deficits_stage_bar_and_tips(cat):
    s = _stats(100_000, 3000, {"fire": 60, "cold": 75, "lightning": 70}, chaos=-20, spirit_unreserved=-10)
    sc = score.score_entry(cat.find("fx-easy-clear"), s)
    defs = gaps.deficits(sc.checks, s)
    actions = [d["action"] for d in defs]
    assert "cap fire res: 60% -> 75% (+15)" in actions and "cap lightning res: 70% -> 75% (+5)" in actions
    assert any(a.startswith("raise DPS 100k -> 200k (x2.0)") for a in actions)
    assert not any("cold" in a for a in actions)
    flags = gaps.flags(s)
    assert {f["kind"] for f in flags} == {"spirit", "chaos_res"}
    bar = gaps.stage_bar(cat, "mid_endgame")
    assert bar["requirements"].min_dps == 200_000 and bar["requirements"].resists_capped is True
    assert set(bar["basis"]["ids"]) == {"fx-easy-clear", "fx-new-patch-farm"}
    assert gaps.stage_bar(cat, "campaign") is None
    tip_ids = [t["id"] for t in gaps.tips(cat, gaps.tip_kinds(defs + flags) + ["outdated"], "1.0", limit=10)]
    assert {"bmist-uncapped-elemental-res", "bmist-gem-level-neglect", "bmist-spirit-overbudget",
            "bmist-chaos-res-ignored", "bmist-following-0-5-guide-in-1-0"} <= set(tip_ids)
    # A 1.0 tip is not shown while 0.5 is live.
    assert "bmist-following-0-5-guide-in-1-0" not in [t["id"] for t in gaps.tips(cat, ["outdated"], "0.5")]


def test_tips_match_the_builds_defence_style(cat):
    # R2-F: an Ice Shot Deadeye evasion tip was shown to an ES Infernalist for a max-hit flag.
    es_build = st.from_pob_summary({"Life": 1665, "EnergyShield": 5939, "Evasion": 532, "Armour": 973})
    eva_build = st.from_pob_summary({"Life": 1887, "EnergyShield": 1738, "Evasion": 19583})
    ids = lambda s: [t["id"] for t in gaps.tips(cat, ["max_hit"], "0.5", stats=s)]  # noqa: E731
    assert "bmist-evasion-vs-dot" not in ids(es_build)
    assert "bmist-evasion-vs-dot" in ids(eva_build)
    assert "bmist-evasion-vs-dot" in ids(None)                     # nothing known: not filtered
    assert gaps.defence_styles(es_build) == {"energy-shield": True, "evasion": False, "armour": False}


def test_unspent_ascendancy_points_are_flagged():
    s = st.from_pob_summary({"character": {"level": 90, "ascendancyFree": 2}, "stats": {"Life": 100}})
    assert any(f["stat"] == "ascendancy_points" and "2 ascendancy points" in f["action"] for f in gaps.flags(s))


def test_entry_items(cat):
    assert gaps.entry_items(cat.find("fx-easy-clear")) == [{"item": "Abyss tablet", "qty": 3}]
    # "Ancient + Weathered Crisis Fragment": both fragments, not only the last one (S2).
    assert gaps.entry_items(cat.find("boss-fixture-arbiter")) == [
        {"item": "Ancient Crisis Fragment", "qty": None}, {"item": "Weathered Crisis Fragment", "qty": None}]


async def test_price_items_uses_prices_api(monkeypatch):
    from poe2mcp.prices import api

    async def fake_price_of(name, league=None, category=None):
        if name == "Weathered Crisis Fragment":
            return {"name": name, "divine": 0.123456, "exalted": 12.3456, "match": "exact",
                    "league": "Fixture", "fetched_at": "2026-12-08T00:00:00Z"}
        if name == "Abyss tablet":
            return {"name": "Abyss Something", "divine": 1, "exalted": 1, "match": "fuzzy"}
        return None

    monkeypatch.setattr(api, "price_of", fake_price_of)
    out = await gaps.price_items(["Weathered Crisis Fragment", "Abyss tablet", "Nothing"])
    assert out[0]["divine"] == 0.1235 and out[0]["source"] == "poe.ninja"
    assert out[1]["price"] is None and out[2]["price"] is None
    counted = await gaps.price_items([{"item": "Weathered Crisis Fragment", "qty": 3}])
    assert counted[0]["subtotal_divine"] == 0.3704
    total = gaps.cost_total(out)
    assert total["total_divine"] == 0.12 and not total["complete"] and "Abyss tablet" in total["unpriced"]
