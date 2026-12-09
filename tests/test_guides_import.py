"""guide_import: Mobalytics-shaped saved page, copied guide text, PoB codes/links,
and the no-fetch answer for guide sites whose terms forbid automated access.

Fixtures (tests/fixtures/guides):
- example_ice_shot_deadeye.html: SYNTHETIC page in the exact shape of a saved
  mobalytics.gg/poe-2/builds/* page (window.__PRELOADED_STATE__ build document: tags, variants,
  skillGems, equipment, passiveTree, content widgets). Guide text, title and author are invented;
  gem/unique/passive names and node ids are game data. Mobalytics' terms forbid redistributing
  their pages, so no real page is kept.
- example_ice_shot_deadeye.txt: the same synthetic guide laid out the way a Ctrl+A copy of such a
  page reads (sections + endgame gem list).
- maxroll_style_copied.txt: hand-written in the layout of a Maxroll guide (maxroll.gg forbids
  automated retrieval, so no real page was fetched); every name in it is real game data.
- catalog.json: gem/unique/passive names from game.db, so tests do not need game data.
"""

import json
from pathlib import Path

import pytest

from poe2mcp import config, http, server
from poe2mcp.guides import catalog, core, sites
from poe2mcp.sources import SOURCES

FIX = Path(__file__).parent / "fixtures" / "guides"
POB_FIX = Path(__file__).parent / "fixtures" / "pob"
CAT = catalog.Catalog.from_dict(json.loads((FIX / "catalog.json").read_text(encoding="utf-8")))


class FakeEngine:
    def __init__(self):
        self.loaded: list[str] = []

    async def load(self, source, name=None):
        self.loaded.append(source)
        return {"build_id": "gb1", "character": {"class": "Mercenary", "ascendancy": "Witchhunter", "level": 90},
                "stats": {"FullDPS": 123456, "Life": 4000, "Armour": 1}}

    async def skills(self, build_id):
        return {"groups": [
            {"index": 1, "enabled": True, "gems": [
                {"name": "Fragmentation Rounds", "support": False, "enabled": True},
                {"name": "Fork", "support": True, "enabled": True}]},
            {"index": 2, "enabled": True, "gems": [{"name": "ThornsPlayer", "support": False}]}]}

    async def items(self, build_id):
        return {"items": [{"slot": "Belt", "rarity": "UNIQUE", "name": "Headhunter"},
                          {"slot": "Ring 1", "rarity": "RARE", "name": "Gale Loop"}]}

    async def tree(self, build_id):
        return {"class": "Mercenary", "ascendancy": "Witchhunter", "keystones": ["123:Resonance"],
                "notables": ["5:Blur (weapon set 1)"], "ascendancy_nodes": ["9:Pitiless Killer"]}


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "STATE_DB", tmp_path / "state.db")
    monkeypatch.setattr(catalog, "load", lambda: CAT)

    def no_network():
        raise AssertionError("guide_import must not use the network")
    monkeypatch.setattr(http, "client", no_network)
    eng = FakeEngine()
    monkeypatch.setattr(core, "_engine", lambda: eng)
    return eng


def size(out: dict) -> int:
    return len(json.dumps(out, ensure_ascii=False))


async def test_mobalytics_saved_page_structured():
    out = await core.import_guide(str(FIX / "example_ice_shot_deadeye.html"))
    assert out["title"] == "Example Ice Shot Deadeye" and out["author"] == "Example Author"
    assert (out["class"], out["ascendancy"], out["patch"]) == ("Ranger", "Deadeye", "1.0")
    assert out["site"] == "mobalytics.gg" and out["source"] == "file:example_ice_shot_deadeye.html"
    assert out["fetched_at"].endswith("Z") and out["updated_at"] == "2026-12-08T07:57:37Z"
    assert out["variants"] == ["Early", "Non-crit Midgame", "Hybrid Swap", "Crit Hybrid",
                               "Uber Endgame", "Live Gear"]
    assert out["variant"] == "Uber Endgame"                       # endgame by default
    assert out["main_skills"][0] == "Ice Shot"
    ice = out["skills"][0]
    # Slugs without a display name on the page resolve through game data (apostrophes).
    assert ice["supports"] == ["Elemental Armament II", "Ice Bite II", "Garukhan's Resolve", "Fork", "Rakiata's Flow"]
    mirage = next(s for s in out["skills"] if s["name"] == "Mirage Deadeye")
    assert mirage["socketed"] == ["Ice Shot"]
    assert "Headhunter" in out["key_uniques"] and "Against the Darkness" in out["key_uniques"]
    assert out["passives"]["ascendancy"][:2] == ["Projectile Proximity Specialisation", "Endless Munitions"]
    assert out["passives"]["notables"][0] == "Step Like Mist"
    assert "150 dex" in out["passives"]["notes"]
    assert out["leveling_links"] == ["https://mobalytics.gg/poe-2/builds/example-ice-shot-deadeye-leveling-guide"]
    assert out["method"].startswith("mobalytics") and out["guide_id"].startswith("g")
    assert size(out) <= core.MAX_OUT_CHARS


async def test_mobalytics_variant_selection():
    path = str(FIX / "example_ice_shot_deadeye.html")
    early = await core.import_guide(path, variant="early")
    assert early["variant"] == "Early"
    assert "Snipe" in [s["name"] for s in early["skills"]] and "Headhunter" not in early.get("key_uniques", [])
    assert (await core.import_guide(path, variant="2"))["variant"] == "Non-crit Midgame"
    with pytest.raises(core.GuideError, match="not in this guide"):
        await core.import_guide(path, variant="league start")


@pytest.mark.parametrize("url,site", [
    ("https://mobalytics.gg/poe-2/builds/ice-shot-deadeye", "mobalytics"),
    ("mobalytics.gg/poe-2/builds/ice-shot-deadeye", "mobalytics"),
    ("https://maxroll.gg/poe2/build-guides/lightning-spear-amazon", "maxroll"),
    ("https://maxroll.gg/poe2/planner/xy12ab34", "maxroll"),
    ("https://maxroll.gg/poe2/pob/abc123", "maxroll"),
    ("https://poe.ninja/poe2/builds/standard/character/Acc-1234/MyChar", "poe.ninja"),
    ("https://poe.ninja/poe2/pob/abcd", "poe.ninja"),
])
async def test_guide_site_urls_are_not_fetched(url, site, env):
    out = await core.import_guide(url)
    assert out["status"] == "needs_input" and out["site"] == site and out["fetched"] is False
    assert out["why"] and out["how"]
    assert env.loaded == []                                       # not even via PoB's link import


async def test_unsupported_site_and_bad_input():
    with pytest.raises(core.GuideError, match="unsupported guide link"):
        await core.import_guide("https://example.com/guide")
    with pytest.raises(core.GuideError, match="file not found"):
        await core.import_guide("C:/nope/guide.html")
    with pytest.raises(core.GuideError):
        await core.import_guide("   ")


async def test_maxroll_style_text_lists_beat_prose(env):
    out = await core.import_guide((FIX / "maxroll_style_copied.txt").read_text(encoding="utf-8"), load_pob=False)
    assert out["title"] == "Lightning Spear Amazon Endgame Build Guide"
    assert (out["class"], out["ascendancy"], out["patch"]) == ("Huntress", "Amazon", "1.0")
    spear = out["skills"][0]
    assert spear["name"] == "Lightning Spear"
    # The gem list wins; "Rapid Attacks I" from the leveling paragraph is not an endgame support.
    assert spear["supports"][:3] == ["Rapid Attacks II", "Lightning Penetration", "Chain II"]
    assert "Rapid Attacks I" not in spear["supports"]
    assert out["key_uniques"] == ["Ingenuity", "Atziri's Acuity", "Morior Invictus"]
    # Ingenuity is a unique AND a notable name: it must not show up as a passive.
    assert out["passives"] == {"keystones": ["Resonance", "Giant's Blood"]}
    assert out["leveling_notes"].startswith("Use Lightning Spear from Act 1")
    assert out["pob_links"] == ["https://pobb.in/AbCdEf123"]
    assert out["planner_links"] == ["https://maxroll.gg/poe2/planner/xy12ab34"]
    assert any("maxroll.gg is not fetched" in n for n in out["notes"])
    assert out["confidence"] == "heuristic name match" and env.loaded == []


async def test_pobb_link_in_text_is_loaded_through_pob(env):
    out = await core.import_guide((FIX / "maxroll_style_copied.txt").read_text(encoding="utf-8"))
    assert env.loaded == ["https://pobb.in/AbCdEf123"]            # maxroll planner link skipped
    assert out["guide_build_id"] == "gb1" and out["variant"] == "PoB"
    assert out["skills"] == [{"name": "Fragmentation Rounds", "supports": ["Fork"]}]   # no ThornsPlayer
    assert out["pob_stats"] == {"FullDPS": 123456, "Life": 4000}
    assert "guide" in out["variants"]


async def test_copied_mobalytics_text():
    out = await core.import_guide((FIX / "example_ice_shot_deadeye.txt").read_text(encoding="utf-8"),
                                  load_pob=False)
    assert out["main_skills"][0] == "Ice Shot"
    assert out["skills"][0]["supports"] == ["Elemental Armament II", "Ice Bite II", "Garukhan's Resolve",
                                            "Fork", "Rakiata's Flow"]
    assert {"Headhunter", "Cadiro's Gambit"} <= set(out["key_uniques"])
    assert out["ascendancy"] == "Deadeye" and size(out) <= core.MAX_OUT_CHARS


async def test_page_text_read_in_a_browser_keeps_its_url(env):
    """The assistant opens the guide the player asked for in its browser and passes the visible
    text with the URL first: the server parses it (it never fetches the site itself)."""
    url = "https://mobalytics.gg/poe-2/builds/ice-shot-deadeye"
    text = url + "\n" + (FIX / "example_ice_shot_deadeye.txt").read_text(encoding="utf-8")
    out = await core.import_guide(text, load_pob=False)
    assert out["site"] == "mobalytics.gg" and out["source"] == url
    assert out["skills"][0]["name"] == "Ice Shot" and env.loaded == []
    ask = await core.import_guide(url)
    assert any("open this page" in h and "URL as the first line" in h for h in ask["how"])
    assert ask["how"][0].startswith("assistant with a browser tool")


async def test_embedded_pob_code_is_detected_and_loaded(env):
    code = (POB_FIX / "mercenary_witchhunter_t03.code.txt").read_text().strip()
    text = f"My Witchhunter guide\nPoB:\n{code}\nLeveling\nUse Fragmentation Rounds until act 3."
    out = await core.import_guide(text)
    assert env.loaded == [code]
    assert out["pob_code_chars"] == len(code) and "pob_code" not in out   # too long for the summary
    assert out["variant"] == "PoB" and out["leveling_notes"] == "Use Fragmentation Rounds until act 3."
    stored = core.load_stored(out["guide_id"])
    assert stored["pob_code"] == code


async def test_bare_pob_code_and_link(env):
    code = (POB_FIX / "mercenary_witchhunter_t03.code.txt").read_text().strip()
    wrapped = "\n".join(code[i:i + 76] for i in range(0, len(code), 76))
    out = await core.import_guide(wrapped)
    assert env.loaded == [wrapped] and out["method"] == "pob"
    assert out["ascendancy"] == "Witchhunter" and out["title"].startswith("PoB build: Witchhunter")
    out = await core.import_guide("https://pobb.in/AbCdEf123")
    assert env.loaded[-1] == "https://pobb.in/AbCdEf123" and out["guide_build_id"] == "gb1"


async def test_pob_failure_keeps_parsed_guide(env, monkeypatch):
    async def boom(source, name=None):
        raise RuntimeError("PoB is not installed")
    monkeypatch.setattr(env, "load", boom)
    out = await core.import_guide((FIX / "maxroll_style_copied.txt").read_text(encoding="utf-8"))
    assert out["skills"][0]["name"] == "Lightning Spear"
    assert any("could not load the guide's PoB" in n for n in out["notes"])


async def test_generic_saved_page_uses_text(tmp_path):
    body = (FIX / "maxroll_style_copied.txt").read_text(encoding="utf-8")
    html = ("<!doctype html><html><head><title>Lightning Spear Amazon | maxroll.gg</title>"
            "<script>var x = 'Headhunter';</script></head><body>"
            + "".join(f"<p>{ln}</p>" for ln in body.splitlines()) + "</body></html>")
    p = tmp_path / "saved.html"
    p.write_text(html, encoding="utf-8")
    out = await core.import_guide(str(p), load_pob=False)
    assert out["title"] == "Lightning Spear Amazon | maxroll.gg" and out["site"] == "saved page"
    assert out["skills"][0]["name"] == "Lightning Spear"
    assert "Headhunter" not in out["key_uniques"]                 # script text is not page text


async def test_no_game_data_note(monkeypatch):
    monkeypatch.setattr(catalog, "load", lambda: catalog.Catalog())
    out = await core.import_guide("Some build guide\nUse Ice Shot with Fork", load_pob=False)
    assert any("game data is not loaded" in n for n in out["notes"])
    # The structured page still works without game data (names come from the page).
    out = await core.import_guide(str(FIX / "example_ice_shot_deadeye.html"))
    assert out["skills"][0]["name"] == "Ice Shot"


def test_guide_sources_registered_disabled():
    for sid in ("mobalytics", "maxroll-guides", "ninja-builds"):
        assert SOURCES[sid].enabled is False and SOURCES[sid].terms


async def test_http_refuses_disabled_guide_source():
    with pytest.raises(http.SourceDisabled):
        await http.HttpClient(use_cache=False).get("mobalytics", "https://mobalytics.gg/poe-2/builds/x")


def test_find_helpers():
    text = "see pobb.in/xYz_1 and https://maxroll.gg/poe2/planner/ab12#3 and poe.ninja/poe2/pob/q1"
    assert sites.find_pob_links(text) == ["https://pobb.in/xYz_1", "https://poe.ninja/poe2/pob/q1"]
    assert sites.find_planner_links(text) == ["https://maxroll.gg/poe2/planner/ab12#3"]
    assert sites.is_fetchable_pob_link("https://pobb.in/xYz_1")
    assert not sites.is_fetchable_pob_link("https://poe.ninja/poe2/pob/q1")
    assert sites.find_pob_code("A" * 400) is None                 # long token that is not a build
    assert catalog.slugify("Garukhan's Resolve") == "garukhans-resolve"
    assert CAT.name_for_slug("unknown-gem-ii") == "Unknown Gem II"


async def call(name: str, args: dict) -> dict:
    res = await server.mcp.call_tool(name, args)
    assert not res.is_error, res.content
    sc = res.structured_content
    if sc is None:
        return json.loads(res.content[0].text)
    return sc.get("result", sc) if set(sc) == {"result"} else sc


async def test_tool_is_registered_and_compact():
    server.load_modules()
    assert "poe2mcp.tools.guides" in server.LOADED
    out = await call("guide_import", {"url_or_text": str(FIX / "example_ice_shot_deadeye.html")})
    assert out["title"] == "Example Ice Shot Deadeye"
    assert len(json.dumps(out, ensure_ascii=False)) <= core.MAX_OUT_CHARS
    out = await call("guide_import", {"url_or_text": "https://example.com/g"})
    assert "unsupported guide link" in out["error"]
