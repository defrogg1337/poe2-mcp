"""Regressions from the R2 scenario runs (R2-D knowledge, R2-B boss): numbers as search terms,
formulas in compact answers, unverified crit exception, duplicate supports, Shadow ascendancy
names, patch_changes versions_found, kb_status help, noisy "Fireball supports", boss aliases,
the 0.5 desecrated-fracture trick vs 1.0."""

import json
import shutil
from pathlib import Path

import pytest

from poe2mcp import config
from poe2mcp.kb import content, glossary, index, watch
from poe2mcp.kb.model import query_terms

FIX = Path(__file__).parent / "fixtures" / "kb"
ARMOUR_Q = "Как работает броня — формула? Сколько брони нужно, чтобы резать 50% от удара в 5000?"
SUPPORT_Q = "Сколько саппортов можно вставить в скилл и можно ли два одинаковых саппорта на разные скиллы?"


def _point(tmp_path, monkeypatch, content_dir: Path, raw_dir: Path) -> None:
    monkeypatch.setattr(config, "CONTENT_DIR", content_dir)
    monkeypatch.setattr(config, "RAW_DIR", raw_dir)
    monkeypatch.setattr(config, "KB_DB", tmp_path / "kb.db")
    monkeypatch.setattr(config, "STATE_DB", tmp_path / "state.db")
    monkeypatch.setattr(config, "CACHE_DB", tmp_path / "cache.db")
    monkeypatch.setattr(index, "_last_stale_check", 0.0)
    monkeypatch.setattr(watch, "AUTO_CHECK", False)
    index.reindex()


@pytest.fixture
def kb_env(tmp_path, monkeypatch):
    shutil.copytree(FIX / "content_good", tmp_path / "content")
    shutil.copytree(FIX / "raw", tmp_path / "raw")
    _point(tmp_path, monkeypatch, tmp_path / "content", tmp_path / "raw")
    return tmp_path


@pytest.fixture
def real_kb(tmp_path, monkeypatch):
    """The real curated content (data/content), no raw dumps: checks the shipped YAML ranks."""
    (tmp_path / "raw").mkdir()
    _point(tmp_path, monkeypatch, config.CONTENT_DIR, tmp_path / "raw")
    return tmp_path


def _filler(n: int) -> str:
    """Generic entries, so a boss/skill name is a rare word as in the real ~1600-chunk index."""
    return "".join(
        f"- id: filler-{i}\n  title: Generic note {i} about hits and damage types\n  category: mechanic\n"
        f"  patch: \"0.5\"\n  confidence: likely\n"
        f"  sources: [{{url: 'https://www.poe2wiki.net/wiki/Hit', kind: wiki}}]\n"
        f"  summary: Hits deal damage of several types; maximum hit and armour matter {i}.\n"
        f"  details: Damage types are physical, fire, cold, lightning and chaos.\n  tags: [damage, hit]\n"
        for i in range(n))


def _patch_md(version: str, body: str) -> str:
    return (f"# Path of Exile 2 patch notes {version}\n\n- Version: {version}\n- Source URL: "
            "https://www.pathofexile.com/forum/view-thread/1\n- Source: official pathofexile.com forum\n"
            f"Post date (ISO): 2026-10-01T00:00:00Z\n\n---\n\n{body}")


def _mcp():
    from mcp.server.mcpserver import MCPServer

    from poe2mcp.tools import kb as kb_tools
    mcp = MCPServer(name="t")
    kb_tools.register(mcp)
    return mcp


async def _call(name, args):
    res = await _mcp().call_tool(name, args)
    assert not res.is_error, res.content
    sc = res.structured_content
    if sc is None:
        return json.loads(res.content[0].text)
    return sc["result"] if set(sc) == {"result"} else sc


def _size(out) -> int:
    return len(json.dumps(out, ensure_ascii=False, indent=2))


# --- 1. numbers are not search terms; formulas in the compact answer --------------------------

def test_bare_numbers_are_not_search_terms():
    assert query_terms(ARMOUR_Q) == ["armour", "formula", "hit"]
    assert query_terms("5000") == ["5000"]                  # nothing else to search for


async def test_armour_question_finds_formula_not_stash(tmp_path, monkeypatch):
    c = tmp_path / "content"
    c.mkdir()
    (c / "mech.yaml").write_text(_filler(120) + (
        "- id: mech-armour-formula\n  title: Armour damage reduction formula\n  category: mechanic\n"
        "  patch: \"0.5\"\n  confidence: likely\n"
        "  sources: [{url: 'https://www.poe2wiki.net/wiki/Armour', kind: wiki}]\n"
        "  summary: \"DR = A / (A + 10*D) vs the physical damage of a hit; cap 90%.\"\n"
        "  details: |\n    - DR(A, D) = A / (A + 10 * D), A = armour, D = raw physical hit damage.\n"
        "    - Required armour: A = DR * 10 * D / (1 - DR).\n  tags: [armour, formula]\n"
        "- id: econ-stash\n  title: Currency stash tab\n  category: economy\n  patch: \"0.5\"\n"
        "  confidence: likely\n  sources: [{url: 'https://www.poe2wiki.net/wiki/Stash', kind: wiki}]\n"
        "  summary: Each slot holds up to 5000 of a currency; 50 tabs; 5000 5000 50.\n  tags: [stash]\n"),
        encoding="utf-8")
    (tmp_path / "raw").mkdir()
    _point(tmp_path, monkeypatch, c, tmp_path / "raw")
    out = await _call("mechanics_explain", {"question": ARMOUR_Q})
    top = out["results"][0]
    assert top["id"] == "content:mech-armour-formula"
    assert "Required armour: A = DR * 10 * D / (1 - DR)" in top["formula"]
    assert "content:econ-stash" not in [r["id"] for r in out["results"]]
    assert _size(out) <= 2500


# --- 2-4. curated facts ------------------------------------------------------------------------

def _entries():
    return {e["id"]: e for e in content.load_content().entries}


def test_crit_projectile_exception_is_marked_unverified_with_source():
    from poe2mcp.tools.kb import _trap
    by_id = _entries()
    for eid in ("trap-crit-multiplier", "mech-crit-check"):
        conf = by_id[eid]["conflicts"]
        assert "UNVERIFIED" in conf and "x.com/empyriangaming" in conf
    c = content.entry_to_chunk(by_id["trap-crit-multiplier"])
    r = {"id": c.id, "title": c.title, "extra": c.extra, "patch": c.patch, "confidence": c.confidence,
         "source_kind": c.source_kind, "url": c.url}
    assert _trap(r, compact=True)["conflicts"].startswith("Multi-projectile exception UNVERIFIED")


def test_shadow_second_ascendancy_conflict_is_on_every_1_0_entry():
    by_id = _entries()
    assert "Infiltrator" in by_id["p10-duelist-shadow-classes"]["conflicts"]
    assert "Master-at-Arms" in by_id["p10-duelist-shadow-classes"]["conflicts"]
    for eid in ("arch-infiltrator", "yt-shadow-ascendancy-names"):
        assert "Stalker" in by_id[eid]["conflicts"] and "stalker" in by_id[eid]["tags"]


async def test_duplicate_support_rule_answers_russian_question(real_kb):
    assert {"same", "duplicate"} <= set(glossary.translate("два одинаковых саппорта"))
    out = await _call("mechanics_explain", {"question": SUPPORT_Q})
    top = out["results"][0]
    assert top["id"] == "content:mech-support-rules" and top["patch"] == "0.5"
    assert "different skills" in top["summary"] and top["url"].startswith("https://www.poe2wiki.net")
    assert "content:trap-duplicate-supports" in [t["id"] for t in out["poe1_traps"]]
    assert _size(out) <= 2500


# --- 5-6. patch_changes versions_found / kb_status help --------------------------------------

async def test_patch_changes_subsystem_reports_versions(kb_env):
    from poe2mcp.tools.kb import _in_subsystem
    out = await _call("patch_changes", {"version": "1.0", "subsystem": "crafting"})
    assert out["changes"] and "1.0" in out["versions_found"]
    assert _in_subsystem({"extra": {"subsystem": "items"}, "tags": [], "section": "Item Changes > Currency"},
                         "crafting")


async def test_kb_status_explains_its_fields(kb_env):
    st = await _call("kb_status", {})
    assert {"content.warnings", "official_1_0_notes", "if stale"} <= set(st["help"])
    assert "kb_reindex" in st["help"]["if stale"]
    assert isinstance(st["content"]["warnings_by_reason"], dict)


# --- 7. "Fireball supports": incidental list mentions demoted, names in titles/tags up -------

async def test_fireball_supports_prefers_support_entries_over_incidental_lines(tmp_path, monkeypatch):
    c, raw = tmp_path / "content", tmp_path / "raw" / "patchnotes"
    c.mkdir()
    raw.mkdir(parents=True)
    (c / "mech.yaml").write_text(_filler(150) + (
        "- id: mech-support-rules\n  title: Support gem rules\n  category: mechanic\n  patch: \"0.5\"\n"
        "  confidence: verified\n  sources: [{url: 'https://www.poe2wiki.net/wiki/Gem', kind: wiki}]\n"
        "  summary: The same support can go on several skills; one category per skill.\n"
        "  tags: [support, duplicate]\n"), encoding="utf-8")
    (raw / "0.5.2.md").write_text(_patch_md("0.5.2", (
        "## Monster Changes\n\n- Fireballs shot by turrets in the Trials no longer create an invisible "
        "explosion.\n- Monsters in maps deal less damage.\n- Rare monsters have fewer modifiers.\n\n"
        "## Support Gem Changes\n\n- **Uhtred's Augury**: Now grants +2 to level of Supported Skills.\n"
        "- **Infernal Legion II**: Minions from Supported Skills take less fire damage.\n"
        "- **Culmination II**: Supported Skills lose Combo after 6 s.\n")), encoding="utf-8")
    _point(tmp_path, monkeypatch, c, tmp_path / "raw")
    out = await _call("kb_search", {"query": "Fireball supports"})
    ids = [r["id"] for r in out["results"]]
    assert ids[0] == "content:mech-support-rules"
    monster = "patch:0.5.2.md:Monster Changes:1"
    assert index.get_chunks("id = ?", (monster,))          # the incidental line is indexed
    assert monster not in ids[:2]
    assert index.search("Fireball supports", limit=3)[0]["id"] != monster
    assert "fireball" in out["note"] and "gem_info" in out["note"]
    assert _size(out) <= 2500


# --- 8. boss aliases (R2-B: mechanics_explain about Xesht lost the boss entry) ---------------

def test_aliases_are_indexed_as_entities():
    e = {"id": "boss-x", "title": "We That Are One", "category": "boss", "patch": "0.5",
         "confidence": "likely", "summary": "s", "details": "", "tags": ["breach"], "_file": "f.yaml",
         "aliases": ["Xesht", "Breach boss"],
         "sources": [{"url": "https://www.poe2wiki.net/wiki/Xesht", "kind": "wiki", "date": ""}]}
    ch = content.entry_to_chunk(e)
    assert "Xesht" in ch.entities and ch.extra["aliases"] == ["Xesht", "Breach boss"]


async def test_xesht_question_returns_the_boss_entry(real_kb):
    for q in ("Xesht damage types and how much max hit is needed",
              "Какие типы урона у Xesht и сколько нужно макс хита?"):
        out = await _call("mechanics_explain", {"question": q})
        top2 = [r["id"] for r in out["results"][:2]]
        assert "content:boss-xesht-we-that-are-one" in top2, (q, top2)
        assert all("xesht" in i for i in top2)


# --- coordinator add-on: the 0.5 desecrated-mod fracture trick vs 1.0 ------------------------

def test_reference_to_newer_entry_supersedes():
    old = {"id": "content:cm-old", "source_kind": "wiki", "title": "Old trick", "patch": "0.5",
           "tags": ["a"], "text": "Stops working in 1.0, see p10-new-rule.", "rev_timestamp": ""}
    new = {"id": "content:p10-new-rule", "source_kind": "other", "title": "New rule", "patch": "1.0",
           "tags": ["b"], "text": "", "rev_timestamp": ""}
    same = {"id": "content:yt-x", "source_kind": "youtube", "title": "Other", "patch": "1.0",
            "tags": ["c"], "text": "see p10-new-rule", "rev_timestamp": ""}
    index.mark_supersession([old, new, same])
    assert old["superseded_by"] == ["content:p10-new-rule"] and "superseded_by" not in same


async def test_fracture_trick_is_superseded_by_1_0_rule(real_kb):
    e = _entries()["cm-fracture-strategy"]
    assert e["patch"] == "0.5" and "1.0" in e["conflicts"] and "p10-fracturing-orb-fracturable" in e["conflicts"]
    out = await _call("mechanics_explain", {"question": "fracturing orb desecrated mod trick"})
    every = out["results"] + out.get("newer_patch_notes", [])
    trick = next(r for r in every if r["id"] == "content:cm-fracture-strategy")
    assert "content:p10-fracturing-orb-fracturable" in trick["superseded_by"]
    assert "content:p10-fracturing-orb-fracturable" in [r["id"] for r in every]
    pc = await _call("patch_changes", {"version": "1.0", "query": "fracturing orb desecrated", "limit": 3})
    rule = next(r for r in pc["changes"] if r["id"] == "content:p10-fracturing-orb-fracturable")
    assert "content:cm-fracture-strategy" in rule["supersedes"]
