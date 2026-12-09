"""build_patch_impact and the official-line matcher behind it (poe2mcp.tools.impact)."""

import json
from pathlib import Path

import pytest

from poe2mcp import config, server
from poe2mcp.kb import index, watch
from poe2mcp.tools import impact

# Shape of GGG's 1.0.0 notes (pathofexile2.com post 683): label lines with sub-bullets, a generic
# Gemling line with per-skill sub-bullets, look-alike names (Sniper's Mark, Skeletal Snipers,
# Rapid Attacks III) and the 8 Dec "Updated Patch Notes" block with bold subsections.
NOTES = """# Path of Exile 2 patch notes 1.0.0

- Version: 1.0.0
- Source URL: https://pathofexile2.com/community/post/683
- Source: official pathofexile2.com patch notes forum (post 683), parsed by poe2mcp
Thread title: Content Update 1.0.0
Post date (ISO): 2026-12-08T01:14:23Z

---

# Content Update 1.0.0

## New Class: The Duelist

- New Ascendancy: The Knight
- New Skill: Cyclone.

## Unique Items

- New Unique item: Requiem.
- Rebalanced Unique item: Headhunter.
  - Now has +10-20 Strength (previously +20-40), and +10-20 Dexterity (previously 20-40). Existing items can be made worse with a Divine Orb.
- Rebalanced Unique item: The Last Lament
  - Requiem no longer has a mana cost.

## Ascendancy Changes

### Gemling Legionnaire

- The additional Quality effects granted by the Advanced Thaumaturgy Ascendancy Passive Skill have been updated for the following skills (values listed at 20 quality):
  - Arc: Projectiles deal 3% more Damage with Hits for each remaining Chain (previously 5%).
  - Ice Shot: Now has 20% Reduced Movement Speed Penalty (previously 40%).
  - Wind Dancer: Now has 40% more damage per Stage (previously 50%).
- The Implanted Gems Ascendancy Passive Skill now grants 1 additional Skill Slot.

## Skill Changes

### Bow Skill Changes

- Ice Shot: Now offered as a Tier 5 Skill Gem. The Shards Projectile count is no longer able to be modified. Shards now fire 7 Projectiles at all levels (previously 8-11 at gem levels 9-20).
- Snipe: Now has Does not break Stealth until released. Icy Blast Explosions now deal 484-2337% Attack Damage at gem levels 3-20 (previously 764-3067%).
- Sniper's Mark: Now grants 1 Frenzy Charge when the Mark is consumed on a Normal or Magic monster.
- Skeletal Snipers now grant 25% chance to Pierce (previously 15% increased Projectile Speed).

### Spirit Skill Changes

- Wind Dancer: the Gale Force triggered attack no longer deals melee damage, regardless of the type of weapon you have equipped.
- Mirage Archer: Has been renamed to Projected Mirage. Now has 20% Increased Reservation Efficiency (previously 40%).

## Support Gem Changes

- New Support: Elemental Penetration.
- Fire Penetration: Can no longer be obtained, existing items have been converted into the new Elemental Penetration Support.
- Rapid Attacks II: Now grants 20% increased Attack Speed (previously 25%).
- Rapid Attacks III: Can no longer be obtained.
- Ricochet II: Now grants Projectiles from Supported Skills have 100% chance to Chain an additional time from terrain (previously 50%), and now has a Cost Multiplier of 120% (previously 100%).

## Bug Fixes

### Bug Fixes — Skill Gems

- Fixed a bug where Ice Shot could fire no shards.

### Updated Patch Notes:

Updates for 8th December:

**Gemling Legionnaire**

- *(NEW)* Arc: Projectiles deal 2% more Damage with Hits for each remaining Chain (previously 3%).
"""

CONTENT = """- id: g10-skill-cyclone
  title: "Cyclone (new 1.0 Duelist skill gem; notes give name only)"
  category: build
  patch: "1.0"
  confidence: verified
  sources: [{url: "https://pathofexile2.com/community/post/683", kind: patchnotes, date: "2026-12-08"}]
  summary: "Cyclone is a NEW skill in PoE2 1.0; the official notes give only its name."
  details: "- Names only."
  aliases: ["Cyclone", "Циклон"]
  tags: [cyclone, duelist, new-skill, gem]
- id: p10c-knight
  title: "Knight ascendancy (Duelist, new in 1.0)"
  category: build
  patch: "1.0"
  confidence: verified
  sources: [{url: "https://pathofexile2.com/community/post/683", kind: patchnotes, date: "2026-12-08"}]
  summary: "Official 1.0.0: 'New Ascendancy: The Knight', one of the two Duelist Ascendancies."
  details: "- Nodes come with the 1.0 passive tree data."
  tags: [knight, duelist, ascendancy, new-ascendancy, "1.0", nodes]
- id: p10u-new-uniques-names-only
  title: "New 1.0 unique items (3): official notes give only their names"
  category: build
  patch: "1.0"
  confidence: verified
  sources: [{url: "https://pathofexile2.com/community/post/683", kind: patchnotes, date: "2026-12-08"}]
  summary: "New uniques Requiem, Abyssus and Agnar: names only."
  details: "- Requiem is also the skill of The Last Lament."
  aliases: ["Requiem", "Abyssus", "Agnar", "Aegis Aurora", "Kaom's Roots"]
  tags: [unique, new-unique]
"""


def build_kb(tmp_path: Path, monkeypatch, notes: str = NOTES, content: str = CONTENT) -> Path:
    """Point config at a tmp KB built from the given official notes and curated 1.0 entries."""
    c, raw = tmp_path / "content", tmp_path / "raw"
    (c / "patch").mkdir(parents=True)
    (c / "patch" / "1.0_test.yaml").write_text(content, encoding="utf-8")
    (raw / "patchnotes").mkdir(parents=True)
    if notes:
        (raw / "patchnotes" / "1.0.0.official.md").write_text(notes, encoding="utf-8")
    monkeypatch.setattr(config, "CONTENT_DIR", c)
    monkeypatch.setattr(config, "RAW_DIR", raw)
    monkeypatch.setattr(config, "KB_DB", tmp_path / "kb.db")
    monkeypatch.setattr(config, "STATE_DB", tmp_path / "state.db")
    monkeypatch.setattr(config, "CACHE_DB", tmp_path / "cache.db")
    monkeypatch.setattr(index, "_last_stale_check", 0.0)
    monkeypatch.setattr(watch, "AUTO_CHECK", False)
    index.reindex()
    return tmp_path


@pytest.fixture
def notes_env(tmp_path, monkeypatch):
    return build_kb(tmp_path, monkeypatch)


ENTITIES = [
    {"name": "Gemling Legionnaire", "kind": "ascendancy"},
    {"name": "Ice Shot", "kind": "skill"}, {"name": "Snipe", "kind": "skill"},
    {"name": "Wind Dancer", "kind": "skill"}, {"name": "Herald of Ice", "kind": "skill"},
    {"name": "Rapid Attacks II", "kind": "support"}, {"name": "Ricochet II", "kind": "support"},
    {"name": "Heft", "kind": "support"},
    {"name": "Headhunter", "kind": "unique"},
    {"name": "Advanced Thaumaturgy", "kind": "ascendancy_node"},
    {"name": "Heavy Frost", "kind": "notable"},
]


def _texts(got: dict, name: str) -> list[str]:
    return [ln.text for ln in got[name]]


def test_lines_are_attributed_to_their_subject_only(notes_env):
    lines = impact.official_notes("1.0")
    got = impact.attribute(lines, ENTITIES)
    assert _texts(got, "Snipe") == [                      # not Sniper's Mark / Skeletal Snipers
        "Snipe: Now has Does not break Stealth until released. Icy Blast Explosions now deal 484-2337% "
        "Attack Damage at gem levels 3-20 (previously 764-3067%)."]
    assert _texts(got, "Rapid Attacks II") == ["Rapid Attacks II: Now grants 20% increased Attack Speed (previously 25%)."]
    ice = _texts(got, "Ice Shot")
    assert len(ice) == 2 and ice[0].startswith("Ice Shot: Now has 20% Reduced") and "7 Projectiles" in ice[1]
    assert not any("Fixed a bug" in t for t in ice)        # a bug fix's subject is the fix
    assert [ln.section for ln in got["Wind Dancer"]] == ["Ascendancy Changes > Gemling Legionnaire",
                                                        "Skill Changes > Spirit Skill Changes"]
    # A label line's sub-bullets belong to the unique; the generic Gemling line to the node it names,
    # its per-skill sub-bullets (Arc) to nobody here - and not to the ascendancy either.
    assert _texts(got, "Headhunter") == ["Rebalanced Unique item: Headhunter.",
                                         "Now has +10-20 Strength (previously +20-40), and +10-20 Dexterity "
                                         "(previously 20-40). Existing items can be made worse with a Divine Orb."]
    assert _texts(got, "Advanced Thaumaturgy")[0].startswith("The additional Quality effects granted by the Advanced")
    assert _texts(got, "Gemling Legionnaire") == [
        "The Implanted Gems Ascendancy Passive Skill now grants 1 additional Skill Slot."]
    assert got["Heft"] == [] and got["Herald of Ice"] == [] and got["Heavy Frost"] == []


def test_was_now_pairs():
    assert impact.was_now("Ice Shot: Now offered as a Tier 5 Skill Gem. Shards now fire 7 Projectiles at all "
                          "levels (previously 8-11 at gem levels 9-20).") == [
        "Shards now fire 7 Projectiles at all levels (was 8-11 at gem levels 9-20)"]
    assert impact.was_now("Now grants 80-120% increased Armour and Evasion (previously 50-70%), and 8-14% "
                          "increased Attack Speed (previously 5-10%).") == [
        "80-120% increased Armour and Evasion (was 50-70%)", "8-14% increased Attack Speed (was 5-10%)"]
    assert impact.was_now("Requiem no longer has a mana cost.") == []


def test_label_name_stops_at_the_clause():
    assert impact._subject("New Skill: Soul Rend, available on a new base item Rending Staff. Similar to "
                           "Soul Extraction.") == ("Soul Rend", True)
    assert impact._subject("New Unique item: Benevolence. *(previously Keeper's Oblation)*") == ("Benevolence", True)


def test_impact_compact_and_counts(notes_env):
    many = ENTITIES + [{"name": f"Notable Number {i}", "kind": "notable"} for i in range(50)]
    out = impact.impact(many, "1.0")
    assert len(json.dumps(out, ensure_ascii=False)) <= 5000
    by = {c["name"]: c for c in out["changed"]}
    assert set(by) == {"Gemling Legionnaire", "Ice Shot", "Snipe", "Wind Dancer", "Rapid Attacks II",
                       "Ricochet II", "Headhunter", "Advanced Thaumaturgy"}
    assert "Shards now fire 7 Projectiles at all levels (was 8-11 at gem levels 9-20)" in by["Ice Shot"]["was_now"]
    assert by["Ricochet II"]["was_now"][1] == "a Cost Multiplier of 120% (was 100%)"
    assert out["counts"]["entities"] == len(many) and out["counts"]["with_changes"] == 8
    assert out["counts"]["changed_by_kind"]["support"] == "2/3"
    nm = out["not_mentioned"]
    assert nm["skill"] == ["Herald of Ice"] and nm["support"] == ["Heft"]
    assert len(nm["notable"]) == 51 and nm["notable"][0] == "Heavy Frost"
    assert out["counts"]["changed_by_kind"]["notable"] == "0/51"
    # More lines than the budget holds: names become counts, the line text gets shorter, was_now stays.
    huge = many + [{"name": f"Long Unique Name Number {i}", "kind": "unique"} for i in range(400)]
    small = impact.impact(huge, "1.0")
    assert len(json.dumps(small, ensure_ascii=False)) <= 5000
    assert small["not_mentioned"] == {"skill": 1, "support": 1, "unique": 400, "notable": 51}
    assert "detail=true" in small["more"]
    assert any("7 Projectiles" in x for x in {c["name"]: c for c in small["changed"]}["Ice Shot"]["was_now"])
    assert out["notes"] == [{"version": "1.0.0", "url": "https://pathofexile2.com/community/post/683"}]
    full = impact.impact(many, "1.0", detail=True)
    assert "Heft" in full["not_mentioned"]["support"] and len(full["not_mentioned"]["notable"]) == 51


def test_impact_without_notes_says_so(tmp_path, monkeypatch):
    build_kb(tmp_path, monkeypatch, notes="")
    out = impact.impact(ENTITIES, "1.0")
    assert "no official patch notes" in out["error"]


async def _call(name: str, args: dict) -> dict:
    res = await server.mcp.call_tool(name, args)
    sc = getattr(res, "structured_content", None)
    if isinstance(sc, dict):
        return sc.get("result", sc) if set(sc) == {"result"} else sc
    return json.loads(res.content[0].text)


class _FakeEngine:
    async def skills(self, build_id):
        return {"build_id": build_id, "groups": [
            {"index": 1, "label": "Ice Shot", "gems": [
                {"name": "Ice Shot", "support": False}, {"name": "Rapid Attacks II", "support": True},
                {"name": "Ricochet II", "support": True}, {"name": "Heft", "support": True}]},
            {"index": 2, "label": "Snipe", "gems": [{"name": "Snipe", "support": False}]},
            {"index": 3, "label": "Wind Dancer", "gems": [{"name": "Wind Dancer", "support": False}]}]}

    async def items(self, build_id):
        return {"items": [{"name": "Headhunter", "rarity": "UNIQUE", "slot": "Belt"},
                          {"name": "New Item", "rarity": "RARE", "slot": "Amulet"}]}

    async def tree(self, build_id, sockets=5):
        return {"class": "Mercenary", "ascendancy": "Gemling Legionnaire", "keystones": [],
                "notables": ["4959:Heavy Frost", "9020:Giantslayer (weapon set 1)"],
                "ascendancy_nodes": ["14429:Advanced Thaumaturgy"], "jewel_sockets": []}


async def test_build_patch_impact_tool(notes_env, monkeypatch):
    from poe2mcp.pob import engine as engine_mod
    monkeypatch.setattr(engine_mod, "engine", lambda: _FakeEngine())
    server.load_modules()
    out = await _call("build_patch_impact", {"build_id": "abc123"})
    assert out["build_id"] == "abc123" and out["ascendancy"] == "Gemling Legionnaire"
    by = {c["name"]: c for c in out["changed"]}
    assert {"Ice Shot", "Snipe", "Wind Dancer", "Rapid Attacks II", "Ricochet II", "Headhunter"} <= set(by)
    assert any("7 Projectiles" in x for x in by["Ice Shot"]["was_now"])
    assert by["Headhunter"]["was_now"] == ["+10-20 Strength (was +20-40)", "+10-20 Dexterity (was 20-40)"]
    assert by["Ice Shot"]["lines"][1].startswith("[Bow Skill Changes] Ice Shot:")
    assert out["not_mentioned"]["support"] == ["Heft"]
    assert out["not_mentioned"]["notable"] == ["Heavy Frost", "Giantslayer"]
    assert out["confidence"] == "official"


@pytest.mark.network
@pytest.mark.pob
async def test_build_patch_impact_real_build():
    """The round-4 scenario build (Gemling Ice Shot) against the real saved 1.0.0 notes."""
    server.load_modules()
    out = await _call("build_patch_impact", {"build_id": "https://pobb.in/Nqt6FK5lIc6F"})
    by = {c["name"]: c for c in out["changed"]}
    assert {"Ice Shot", "Snipe", "Wind Dancer", "Rapid Attacks II", "Ricochet II"} <= set(by)
    assert any("7 Projectiles" in x for x in by["Ice Shot"]["was_now"])
    assert len(json.dumps(out, ensure_ascii=False)) <= 5000
