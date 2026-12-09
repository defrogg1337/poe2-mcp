import json
from pathlib import Path

import pytest

from poe2mcp import config, server
from poe2mcp.advisor import advise, model, score
from poe2mcp.advisor import stats as st

FIX = Path(__file__).parent / "fixtures" / "advisor"
PATCH_05 = model.PatchInfo("0.5", "0.5.5h", "2026-06-01", 180, True, "fixture")


async def call(name: str, args: dict) -> dict:
    res = await server.mcp.call_tool(name, args)
    assert not res.is_error, res.content
    sc = res.structured_content
    if sc is None:
        return json.loads(res.content[0].text)
    return sc.get("result", sc) if set(sc) == {"result"} else sc


@pytest.fixture
def fixture_content(monkeypatch):
    import poe2mcp.tools.advisor as tools_mod

    monkeypatch.setattr(config, "CONTENT_DIR", FIX / "content")
    monkeypatch.setattr(tools_mod, "active_patch", lambda: PATCH_05)
    server.load_modules()
    assert "poe2mcp.tools.advisor" in server.LOADED, server.FAILED.get("poe2mcp.tools.advisor")


async def test_tools_registered():
    server.load_modules()
    names = {t.name for t in await server.mcp.list_tools()}
    assert {"farm_advice", "boss_readiness", "progression_next", "build_gaps"} <= names


async def test_farm_advice_with_user_stats(fixture_content):
    out = await call("farm_advice", {"stats": {"dps": "300k", "ehp": 4000, "res": 75, "chaos_res": 0},
                                     "atlas_progress": "T16", "playstyle": "clear"})
    assert out["stage"]["value"] == "late_endgame" and out["active_patch"]["patch"] == "0.5"
    now = {x["id"]: x for x in out["farm_now"]}
    assert "fx-easy-clear" in now and now["fx-easy-clear"]["verdict"] == "ready"
    item = now["fx-easy-clear"]
    assert {"id", "patch", "confidence", "url", "checks", "threshold_source"} <= set(item)
    assert item["threshold_source"]["url"] == "https://timesaver.gg/blog/fixture-t15"
    nxt = {x["id"]: x for x in out["next_tier"]}
    assert nxt["fx-hard-boss"]["verdict"] == "not_ready"
    dps = next(d for d in out["improve"] if d["stat"] == "dps")
    assert "raise DPS" in dps["action"] and dps["unlocks"] == ["fx-hard-boss"]
    assert any(d["stat"] == "chaos_res" for d in out["improve"])
    # Tips live in build_gaps (one owner per block); farm_advice points there.
    assert "tips" not in out and out["see_also"].startswith("build_gaps")
    g = await call("build_gaps", {"stats": {"dps": "300k", "ehp": 4000, "res": 75, "chaos_res": 0},
                                  "atlas_progress": "T16"})
    assert any(t["id"] == "bmist-chaos-res-ignored" for t in g["tips"])
    # A 1.0 entry is pre-release while 0.5 is live: preview, never farm_now.
    assert [x["id"] for x in out["preview"]] == ["fx-new-patch-farm"] and "fx-new-patch-farm" not in now


async def test_farm_advice_without_stats_is_unknown_with_hint(fixture_content):
    out = await call("farm_advice", {})
    assert "hint" in out and out["stats_source"] == "none"
    assert out["next_tier"] and all(x["verdict"] == "unknown" for x in out["next_tier"])
    assert {"dps", "fire_res"} <= set(out["missing_stats"])


async def test_farm_advice_with_build_id(fixture_content, monkeypatch):
    import poe2mcp.pob.engine as engine_mod

    summary = json.loads((FIX / "pob_summary.json").read_text(encoding="utf-8"))

    class FakeEngine:
        async def summary(self, build_id, detail=False):
            if build_id != "abc123":
                raise KeyError(f"unknown build_id {build_id!r}; load it with build_load first")
            return summary

    monkeypatch.setattr(engine_mod, "engine", lambda: FakeEngine())
    out = await call("farm_advice", {"build_id": "abc123", "stats": {"atlas_progress": "T15"}})
    assert out["stats_source"] == "PoB build abc123 + user stats"
    assert out["build"]["dps"] == 612346 and out["build"]["res"]["lightning"] == 68
    assert out["quick_fixes"] == ["cap lightning res: 68% -> 75% (+7)"]
    assert any("spirit over-reserved by 15" in f for f in out["build_flags"])
    bad = await call("build_gaps", {"build_id": "nope"})
    assert "unknown build_id" in bad["error"]


async def test_boss_readiness(fixture_content):
    out = await call("boss_readiness", {"boss": "arbiter", "stats": {"dps": "700k", "life": 5200,
                                                                    "res": 75}})
    assert out["boss"]["id"] == "boss-fixture-arbiter" and out["verdict"] == "stretch"
    assert out["dangerous_mechanics"] and out["threshold_source"]["note"].startswith("min_dps")
    assert any("raise DPS" in d["action"] for d in out["missing"])
    miss = await call("boss_readiness", {"boss": "zzz nonexistent"})
    assert "error" in miss and "boss-fixture-arbiter" in miss["known_bosses"]
    # A16-3: a boss with no curated numbers was 'ready' with resists only. Now never ready:
    # unknown with a reason when the floors cannot be computed, not_ready when they fail.
    nonum = await call("boss_readiness", {"boss": "boss-fixture-no-numbers", "stats": {"res": 75}})
    assert nonum["verdict"] == "unknown" and "never judged 'ready'" in nonum["verdict_reason"]
    assert "note" not in nonum and nonum["floor"]["boss_level"] == 65
    weak = await call("boss_readiness", {"boss": "boss-fixture-no-numbers",
                                         "stats": {"res": 75, "life": 800, "dps": "5k", "level": 80}})
    assert weak["verdict"] == "not_ready" and "pool_floor" in weak["verdict_reason"]
    strong = await call("boss_readiness", {"boss": "boss-fixture-no-numbers",
                                           "stats": {"res": 75, "life": 5000, "dps": "1M", "level": 90}})
    assert strong["verdict"] == "unknown" and strong["floor"]["verdict_with_floor"] == "ready"


async def test_tools_accept_hardcore_ssf_and_build_gaps_args(fixture_content):
    hc = await call("boss_readiness", {"boss": "arbiter", "hardcore": True,
                                       "stats": {"dps": "2M", "life": 5200, "res": 75}})
    # 5200 life passes the 5000 bar in softcore; x1.5 in hardcore -> 7500 fails.
    assert hc["verdict"] != "ready" and hc["mode"]["hardcore"] and hc["hardcore_warnings"]
    sc = await call("boss_readiness", {"boss": "arbiter", "stats": {"dps": "2M", "life": 5200, "res": 75}})
    assert sc["verdict"] == "ready"
    ssf = await call("boss_readiness", {"boss": "arbiter", "ssf": True, "price_entry": True,
                                        "stats": {"dps": "2M", "life": 5200, "res": 75}})
    assert ssf["entry_costs_note"].startswith("ssf") and "entry_cost" not in ssf and "entry_items" not in ssf
    # A16-9: build_gaps takes level / patch / league_start like its siblings.
    g = await call("build_gaps", {"level": 70, "patch": "0.5", "stats": {"dps": "100k", "life": 3000}})
    assert g["stage"]["value"] == "early_endgame" and g["active_patch"]["requested"]


async def test_progression_next_and_build_gaps(fixture_content):
    p = await call("progression_next", {"stats": {"dps": "100k", "ehp": 3500, "res": 60},
                                        "atlas_progress": "white maps"})
    assert p["stage"]["value"] == "early_endgame" and p["current"][0]["id"] == "prog-fixture-early"
    assert p["next_stage"] == "mid_endgame" and p["next"][0]["id"] == "prog-fixture-mid"
    assert p["gear_check"]["next_stage"]["verdict"] == "not_ready"
    nostage = await call("progression_next", {})
    assert "error" in nostage
    g = await call("build_gaps", {"stats": {"dps": "100k", "ehp": 3500, "res": 60, "level": 70}})
    assert g["stage"]["value"] == "early_endgame"
    actions = [d["action"] for d in g["next_stage"]["deficits"]]
    assert "cap fire res: 60% -> 75% (+15)" in actions and any("x2.0" in a for a in actions)


# --- real content: three typical profiles -----------------------------------------------------

PROFILES = {
    "fresh": {"dps": 100_000, "ehp": 3000, "res": 60, "level": 70},
    "mid": {"dps": 600_000, "ehp": 6000, "res": {"fire": 75, "cold": 75, "lightning": 75, "chaos": 0},
            "level": 88},
    "late": {"dps": 3_000_000, "ehp": 10_000, "res": {"fire": 75, "cold": 75, "lightning": 75, "chaos": 40},
             "level": 94, "atlas_progress": "T16"},
}


def test_real_content_profiles_give_different_advice():
    cat = model.load_catalog(config.CONTENT_DIR)
    if not cat.strategies:
        pytest.skip("no curated strategies in data/content")
    patch = model.active_patch()
    outs = {k: advise.farm_advice(cat, st.from_user(v), patch) for k, v in PROFILES.items()}
    fresh, mid, late = outs["fresh"], outs["mid"], outs["late"]
    assert fresh["stage"]["value"] == "early_endgame" and late["stage"]["value"] == "late_endgame"
    assert any(d["stat"].endswith("_res") for d in fresh["improve"])       # cap resists first
    for o in outs.values():                                                # every item is sourced
        for x in o["farm_now"] + o["almost_ready"] + o["next_tier"]:
            assert x["url"] and x["patch"] and x["confidence"]
            assert x["verdict"] in score.VERDICTS
        assert advise.size(o) <= advise.OUTPUT_BUDGET
    tops = [tuple(x["id"] for x in o["farm_now"][:3]) for o in outs.values()]
    assert len(set(tops)) == 3
    assert all(x["verdict"] == "ready" for x in mid["farm_now"])
    assert not any(d["stat"].endswith("_res") and d["stat"] != "chaos_res" for d in late["improve"])
    assert "quick_fixes" not in late
