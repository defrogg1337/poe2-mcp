"""Official patch notes vs curated entries written from the unofficial 1.0 mirror.

Once GGG's own notes for a release are indexed they must lead "what changed in X" answers,
and a curated entry whose only patch source was the (machine-translated, sometimes wrong)
mirror must point at the official line that supersedes it and rank below it."""

import json
from pathlib import Path

import pytest

from poe2mcp import config
from poe2mcp.kb import content, index, watch

MIRROR = "https://github.com/jackietieu/path-of-exile-2-1.0-patch-notes-en"
OFFICIAL_ID = "patch:1.0.0.official.md:Player Changes:1"
POISON = "content:p10-poison-changes"

_OFFICIAL_MD = """# Path of Exile 2 patch notes 1.0.0

- Version: 1.0.0
- Source URL: https://pathofexile2.com/community/post/683
- Source: official pathofexile2.com patch notes forum (post 683), parsed by poe2mcp
Thread title: Content Update 1.0.0
Post date (ISO): 2026-12-08T01:14:23Z

---

## Player Changes

- Adjusted the experience gained throughout the campaign.
- Poison now has a base duration of 4 seconds (previously 2).
- Introduced Necrotic Poison, a special kind of Poison that does not count towards the maximum number of Poisons.
- Freeze and Pin can now be Consumed on enemies multiple times before the immobilisation is removed.
- Exposure now applies -30% to Elemental Resistances if not otherwise specified (previously -20%).

## Skill Changes

- The costs of skills used by Totems now must be spent by the player each time they are used.
- The Price of Power Ascendancy Passive Skill now specifies that it cannot be used with Totems.

## Item Changes

- Fracturing Orbs can now only be used on a Rare item with at least 4 Fracturable Modifiers (previously 4 Modifiers).
"""

_CONTENT = f"""- id: p10-poison-changes
  title: "Poison base duration 3s (was 2s); tree loses chance to Poison"
  category: mechanic
  patch: "1.0"
  confidence: likely
  sources: [{{url: '{MIRROR}', kind: other, date: '2026-12-07'}}]
  summary: "1.0 changes to poison: base duration 3 seconds (previously 2), poison chance removed from the tree."
  details: "Per the mirror of the 1.0 patch notes, poison changes in 1.0."
  tags: [poison, ailment, patch-1-0]
- id: p10-totems-pay-cost
  title: "Totems: player pays skill cost"
  category: mechanic
  patch: "1.0"
  confidence: likely
  sources: [{{url: '{MIRROR}', kind: other, date: '2026-12-07'}}]
  summary: "Totem skill costs are paid by the player in 1.0."
  details: "Totems no longer pay their own costs."
  tags: [totem, cost]
- id: price-of-power-note
  title: "Price trap: Standard prices are not league prices"
  category: economy
  patch: "1.0"
  confidence: likely
  sources: [{{url: '{MIRROR}', kind: other, date: '2026-12-07'}}]
  summary: "Standard league prices differ from the challenge league."
  details: "Check the league selector."
  tags: [price, economy]
- id: mech-poison
  title: Poison
  category: mechanic
  patch: "0.5"
  confidence: verified
  sources: [{{url: 'https://www.poe2wiki.net/wiki/Poison', kind: wiki}}]
  summary: "Poison deals chaos damage over time; base duration 2 seconds; stacks up to a limit."
  details: "Poison magnitude is based on the hit's physical and chaos damage."
  tags: [poison, ailment, chaos]
"""


def _filler(n: int) -> str:
    """Generic entries, so 'poison' is a rare word as in the real ~1600-chunk index."""
    return "".join(
        f"- id: filler-{i}\n  title: Generic note {i} about hits and damage types\n  category: mechanic\n"
        f"  patch: \"0.5\"\n  confidence: likely\n"
        f"  sources: [{{url: 'https://www.poe2wiki.net/wiki/Hit', kind: wiki}}]\n"
        f"  summary: Hits deal damage of several types; maximum hit and armour matter {i}.\n"
        f"  details: Damage types are physical, fire, cold, lightning and chaos.\n  tags: [damage, hit]\n"
        for i in range(n))


def _build(tmp_path: Path, monkeypatch, official: bool = True) -> None:
    c, raw = tmp_path / "content", tmp_path / "raw"
    (c / "patch").mkdir(parents=True)
    (c / "patch" / "1.0_changes.yaml").write_text(_CONTENT, encoding="utf-8")
    (c / "filler.yaml").write_text(_filler(80), encoding="utf-8")
    (raw / "patchnotes").mkdir(parents=True)
    if official:
        (raw / "patchnotes" / "1.0.0.official.md").write_text(_OFFICIAL_MD, encoding="utf-8")
    monkeypatch.setattr(config, "CONTENT_DIR", c)
    monkeypatch.setattr(config, "RAW_DIR", raw)
    monkeypatch.setattr(config, "KB_DB", tmp_path / "kb.db")
    monkeypatch.setattr(config, "STATE_DB", tmp_path / "state.db")
    monkeypatch.setattr(config, "CACHE_DB", tmp_path / "cache.db")
    monkeypatch.setattr(index, "_last_stale_check", 0.0)
    monkeypatch.setattr(watch, "AUTO_CHECK", False)
    index.reindex()


@pytest.fixture
def kb_official(tmp_path, monkeypatch):
    _build(tmp_path, monkeypatch)
    return tmp_path


async def _call(name, args):
    from mcp.server.mcpserver import MCPServer

    from poe2mcp.tools import kb as kb_tools
    mcp = MCPServer(name="t")
    kb_tools.register(mcp)
    res = await mcp.call_tool(name, args)
    assert not res.is_error, res.content
    sc = res.structured_content
    if sc is None:
        return json.loads(res.content[0].text)
    return sc["result"] if set(sc) == {"result"} else sc


def _ids(rows):
    return [r["id"] for r in rows]


def test_mirror_only_flag():
    base = {"id": "x", "title": "X", "category": "mechanic", "patch": "1.0", "confidence": "likely",
            "summary": "s", "details": "", "tags": [], "_file": "f.yaml"}
    only = content.entry_to_chunk({**base, "sources": [{"url": MIRROR, "kind": "other", "date": ""},
                                                       {"url": "https://x.com/press", "kind": "dev_post",
                                                        "date": ""}]})
    assert only.extra["mirror_only"] is True          # a press release is not the patch notes
    both = content.entry_to_chunk({**base, "sources": [
        {"url": MIRROR, "kind": "other", "date": ""},
        {"url": "https://pathofexile2.com/community/post/683", "kind": "patchnotes", "date": ""}]})
    assert "mirror_only" not in both.extra


def test_entity_names():
    assert content.entity_names("Fracturing Orb requires 4 fracturable modifiers") == ["Fracturing Orb"]
    assert content.entity_names("Totems: player pays skill cost") == ["Totems"]
    assert content.entity_names("Gemling Legionnaire Advanced Thaumaturgy quality bonuses") == [
        "Gemling Legionnaire Advanced Thaumaturgy", "Gemling Legionnaire"]
    assert content.entity_names("Passive tree: % increased crit chance mostly removed") == []
    assert content.entity_names("Fire/Cold/Lightning Penetration supports merged") == []


def test_line_names_needs_the_subject():
    assert index._line_names("Poison", "Poison")
    assert index._line_names("costs of skills used by Totems", "Totems")
    assert not index._line_names("Price of Power Ascendancy Passive Skill", "Price")
    assert not index._line_names("Martial Weapons and Flasks found in the campaign", "Campaign")


def test_reindex_links_mirror_entry_to_official_line(kb_official):
    poison = index.get_chunks("id = ?", (POISON,))[0]
    link = poison["extra"]["superseded_by_official"]
    assert link["id"] == OFFICIAL_ID
    assert link["line"].startswith("Poison now has a base duration of 4 seconds")
    assert poison["extra"]["official_notes"] == "1.0.0"
    totems = index.get_chunks("id = ?", ("content:p10-totems-pay-cost",))[0]
    assert totems["extra"]["superseded_by_official"]["line"].startswith("The costs of skills used by Totems")
    # "The Price of Power" is a notable, not prices: no link, only the release note.
    price = index.get_chunks("id = ?", ("content:price-of-power-note",))[0]
    assert "superseded_by_official" not in price["extra"]
    assert price["extra"]["official_notes"] == "1.0.0"
    wiki_rule = index.get_chunks("id = ?", ("content:mech-poison",))[0]
    assert "official_notes" not in wiki_rule["extra"]


@pytest.mark.parametrize("q", ["what changed for poison in 1.0", "что изменили в яде в 1.0"])
def test_change_question_ranks_official_chunk_first(kb_official, q):
    res = index.search(q, mechanic=True, limit=8, demote_builds=True)
    ids = _ids(res)
    assert ids[0] == OFFICIAL_ID, ids
    assert ids.index(OFFICIAL_ID) < ids.index(POISON)


def test_mirror_entry_demoted_once_official_notes_exist(tmp_path, monkeypatch):
    _build(tmp_path / "with", monkeypatch)
    with_off = {r["id"]: r["score"] for r in index.search("poison base duration", limit=10)}
    _build(tmp_path / "without", monkeypatch, official=False)
    without = {r["id"]: r["score"] for r in index.search("poison base duration", limit=10)}
    assert with_off[POISON] < without[POISON]
    assert with_off[OFFICIAL_ID] > with_off[POISON]


async def test_kb_search_shows_superseded_by_official(kb_official):
    out = await _call("kb_search", {"query": "poison base duration 3s", "limit": 5})
    hit = next(r for r in out["results"] if r["id"] == POISON)
    assert hit["superseded_by_official"]["id"] == OFFICIAL_ID
    assert hit["note"].startswith("SUPERSEDED by official 1.0.0")
    assert OFFICIAL_ID in hit["superseded_by"]
    assert _ids(out["results"]).index(OFFICIAL_ID) < _ids(out["results"]).index(POISON)


async def test_mechanics_explain_change_question_official_first(kb_official):
    for q in ("what changed for poison in 1.0", "что изменили в яде в 1.0"):
        out = await _call("mechanics_explain", {"question": q})
        assert out["results"][0]["id"] == OFFICIAL_ID, _ids(out["results"])
        assert out["results"][0]["confidence"] == "verified"


async def test_patch_changes_uses_official_file_first(kb_official):
    out = await _call("patch_changes", {"version": "1.0", "query": "poison"})
    ids = _ids(out["changes"])
    assert out["official_notes"] is True
    assert ids[0] == OFFICIAL_ID
    assert ids.index(OFFICIAL_ID) < ids.index(POISON)
    cur = next(r for r in out["changes"] if r["id"] == POISON)
    assert cur["superseded_by_official"]["id"] == OFFICIAL_ID


async def test_patch_changes_totems_official_line_via_link(kb_official):
    out = await _call("patch_changes", {"version": "1.0", "query": "totems cost"})
    assert out["changes"][0]["id"].startswith("patch:1.0.0.official.md:Skill Changes")
