"""guide_compare: the player's PoB build (fake engine with PoB-shaped output) vs a guide (the
synthetic Mobalytics-shaped fixture page, see test_guides_import)."""

import json
from pathlib import Path

import pytest

from poe2mcp import config, http, server
from poe2mcp.guides import catalog, core

FIX = Path(__file__).parent / "fixtures" / "guides"
CAT = catalog.Catalog.from_dict(json.loads((FIX / "catalog.json").read_text(encoding="utf-8")))
PAGE = str(FIX / "example_ice_shot_deadeye.html")


def gem(name, support=False, enabled=True):
    return {"name": name, "support": support, "enabled": enabled, "level": 20, "quality": 0}


class PlayerEngine:
    """A Deadeye half-way to the guide's endgame setup."""

    async def skills(self, build_id):
        assert build_id == "me"
        return {"build_id": build_id, "groups": [
            {"index": 1, "enabled": True, "main": True, "gems": [
                gem("Ice Shot"), gem("Elemental Armament I", True), gem("Ice Bite II", True),
                gem("Fork", True), gem("Pierce I", True)]},
            {"index": 2, "enabled": False, "gems": [gem("Ghost Dance"), gem("Cooldown Recovery II", True)]},
            {"index": 3, "enabled": True, "gems": [gem("Herald of Ice"), gem("Magnified Area II", True),
                                                   gem("Elemental Armament II", True), gem("Longshot II", True),
                                                   gem("Cold Attunement", True), gem("Elemental Focus", True)]},
            {"index": 4, "enabled": True, "gems": [gem("Lightning Arrow")]},
            {"index": 5, "enabled": True, "gems": [gem("ThornsPlayer")]},
        ]}

    async def items(self, build_id):
        return {"items": [{"slot": "Belt", "rarity": "UNIQUE", "name": "Headhunter"},
                          {"slot": "Flask 2", "rarity": "UNIQUE", "name": "Lavianga's Spirits"},
                          {"slot": "Body Armour", "rarity": "RARE", "name": "Doom Shell"}]}

    async def tree(self, build_id):
        return {"class": "Ranger", "ascendancy": "Deadeye", "keystones": [],
                "notables": ["1:Step Like Mist", "2:Mindful Awareness (weapon set 1)"],
                "ascendancy_nodes": ["3:Endless Munitions"]}


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "STATE_DB", tmp_path / "state.db")
    monkeypatch.setattr(catalog, "load", lambda: CAT)
    monkeypatch.setattr(http, "client", lambda: (_ for _ in ()).throw(AssertionError("no network")))
    monkeypatch.setattr(core, "_engine", lambda: PlayerEngine())


async def test_compare_against_stored_mobalytics_guide():
    gid = (await core.import_guide(PAGE))["guide_id"]
    out = await core.compare("me", gid)
    assert out["guide"]["variant"] == "Uber Endgame" and out["guide"]["guide_id"] == gid
    assert out["class"] == {"guide": "Deadeye", "yours": "Deadeye"}          # no warning
    assert "Tornado Shot" in out["skills_missing"] and "Mirage Deadeye" in out["skills_missing"]
    assert "Ice Shot" not in out["skills_missing"] and "Herald of Ice" not in out["skills_missing"]
    ice = next(r for r in out["supports"] if r["skill"] == "Ice Shot")
    assert ice["missing_supports"] == ["Garukhan's Resolve", "Rakiata's Flow"]
    assert ice["different_tier"] == ["Elemental Armament I -> Elemental Armament II"]
    assert ice["you_use_instead"] == ["Pierce I"]
    ghost = next(r for r in out["supports"] if r["skill"] == "Ghost Dance")
    assert ghost["missing_supports"] == [] and "disabled" in ghost["note"]
    assert not any(r["skill"] == "Herald of Ice" for r in out["supports"])     # fully matched
    assert out["your_skills_not_in_guide"] == ["Lightning Arrow"]               # ThornsPlayer dropped
    assert "Headhunter" in out["uniques_you_have"] and "Headhunter" not in out["uniques_missing"]
    assert "Nascent Hope" in out["uniques_missing"]
    assert "Step Like Mist" not in out["notables_missing"]
    assert "Mindful Awareness" not in out["notables_missing"]                   # weapon-set suffix stripped
    assert "Endless Munitions" not in out["ascendancy_nodes_missing"]
    assert "Gathering Winds" in out["ascendancy_nodes_missing"]
    assert out["summary"].startswith(f"{len(out['skills_missing'])} skills")
    assert len(json.dumps(out, ensure_ascii=False)) <= core.MAX_OUT_CHARS


async def test_compare_variant_and_direct_input():
    out = await core.compare("me", PAGE, variant="Early")
    assert out["guide"]["variant"] == "Early"
    assert "Snipe" in out["skills_missing"]
    assert "uniques_missing" not in out                    # the early variant has no uniques


async def test_compare_class_warning(monkeypatch):
    class Witch(PlayerEngine):
        async def tree(self, build_id):
            return {"class": "Witch", "ascendancy": "Infernalist", "keystones": [], "notables": []}
    monkeypatch.setattr(core, "_engine", lambda: Witch())
    out = await core.compare("me", PAGE)
    assert "guide is for Deadeye" in out["class"]["warning"]


async def test_compare_errors():
    with pytest.raises(core.GuideError, match="not found"):
        await core.compare("me", "g0123456789")
    with pytest.raises(core.GuideError, match="no skills or uniques"):
        await core.compare("me", "just some words about nothing in particular", variant=None)
    out = await core.compare("me", "https://maxroll.gg/poe2/build-guides/x")
    assert out["status"] == "needs_input"


async def test_compare_tool_reports_errors_as_messages():
    server.load_modules()
    res = await server.mcp.call_tool("guide_compare", {"build_id": "me", "guide": "g0123456789"})
    sc = res.structured_content
    out = sc.get("result", sc) if sc and set(sc) == {"result"} else (sc or json.loads(res.content[0].text))
    assert "not found" in out["error"]
