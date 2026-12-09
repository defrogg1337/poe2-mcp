"""Regressions from the black-box scenario runs (S4 mechanics, S6 league start, S8 cold start):
Russian queries, false `superseded_by`, output size, ranking noise, source labels, patch-check cost."""

import json
import shutil
import time
from pathlib import Path

import httpx
import pytest
import respx

from poe2mcp import config, http, ratelimit
from poe2mcp.kb import content, glossary, index, patchnotes, watch
from poe2mcp.kb.model import AUTHORITY, query_terms
from poe2mcp.ratelimit import Limiter
from poe2mcp.sources import SOURCES

FIX = Path(__file__).parent / "fixtures" / "kb"


@pytest.fixture
def kb_env(tmp_path, monkeypatch):
    shutil.copytree(FIX / "content_good", tmp_path / "content")
    shutil.copytree(FIX / "raw", tmp_path / "raw")
    monkeypatch.setattr(config, "CONTENT_DIR", tmp_path / "content")
    monkeypatch.setattr(config, "RAW_DIR", tmp_path / "raw")
    monkeypatch.setattr(config, "KB_DB", tmp_path / "kb.db")
    monkeypatch.setattr(config, "STATE_DB", tmp_path / "state.db")
    monkeypatch.setattr(config, "CACHE_DB", tmp_path / "cache.db")
    monkeypatch.setattr(index, "_last_stale_check", 0.0)
    monkeypatch.setattr(watch, "AUTO_CHECK", False)
    index.reindex()
    return tmp_path


def _mcp():
    from mcp.server.mcpserver import MCPServer

    from poe2mcp.tools import kb as kb_tools
    mcp = MCPServer(name="t")
    kb_tools.register(mcp)
    return mcp


async def _call(mcp, name, args):
    res = await mcp.call_tool(name, args)
    assert not res.is_error, res.content
    sc = res.structured_content
    if sc is None:
        return json.loads(res.content[0].text)
    return sc["result"] if set(sc) == {"result"} else sc


# --- 1. Russian queries ------------------------------------------------------------------------

def test_glossary_covers_poe2_terms_and_slang():
    assert glossary.size() >= 150
    t = glossary.translate
    assert t("как работает конверсия урона") == ["conversion", "damage"]
    assert t("энергощит") == ["energy", "shield"] and t("энергетический щит") == ["energy", "shield"]
    assert t("ЕС") == ["energy", "shield"]
    assert t("ядро души") == ["soul", "core"]          # longest match: not "яд" (poison)
    assert t("яд стакается") == ["poison", "stack", "stacks"]
    assert t("поджог") == ["ignite"] and t("игнайт") == ["ignite"] and t("блид") == ["bleeding", "bleed"]
    assert t("экзы и дивы") == ["exalted", "orb", "divine"]
    assert t("алхимка на магический предмет") == ["orb", "alchemy", "magic"]
    assert t("оружейный набор") == ["weapon", "set"] and t("свап") == ["weapon", "set", "swap"]
    assert "critical" in t("крит") and "spirit" in t("дух") and "armour" in t("броня")
    assert t("how does it work") == []                  # Latin words are left to the English path
    # Mixed query: English terms and Russian terms together.
    assert set(query_terms("ES и хаос урон")) >= {"energy", "shield", "chaos", "damage"}


def test_russian_question_finds_same_top_as_english(kb_env):
    ru = index.search("как работает конверсия урона", limit=5)
    en = index.search("how does damage conversion work", limit=5)
    assert ru and ru[0]["id"] == en[0]["id"]
    assert index.is_mechanic_question("как работает конверсия урона")
    assert index.is_mechanic_question("стакается ли яд")


async def test_mechanics_explain_answers_russian(kb_env):
    mcp = _mcp()
    out = await _call(mcp, "mechanics_explain", {"question": "как работает конверсия урона"})
    en = await _call(mcp, "mechanics_explain", {"question": "how does damage conversion work"})
    assert out["results"] and out["results"][0]["id"] == en["results"][0]["id"]
    assert out["poe1_traps"][0]["id"] == "content:trap-conversion-order"
    assert out["search_terms"] == ["conversion", "damage"]
    miss = await _call(mcp, "mechanics_explain", {"question": "абракадабра мурзилка"})
    assert not miss["results"] and "Retry in English" in miss["note"]
    traps = await _call(mcp, "poe1_traps", {"topic": "конверсия"})
    assert traps["count"] == 1


# --- 2. false superseded_by -------------------------------------------------------------------

def _wiki(title, **kw):
    return {"id": f"wiki:{title}:0.0", "source_kind": "wiki", "title": title, "section": "Overview",
            "text": "...", "patch": "0.5.5", "rev_timestamp": "2026-09-25T00:00:00Z", "tags": [],
            "entities": [], **kw}


def _note(text, section="Item Changes", n=1):
    return {"id": f"patch:1.0.0.md:{section}:{n}", "source_kind": "patchnotes", "title": "Patch 1.0.0",
            "section": section, "text": text, "patch": "1.0.0", "rev_timestamp": "2026-12-07T00:00:00Z",
            "tags": [], "entities": []}


def test_crit_rule_not_superseded_by_notable_or_rune():
    wiki = _wiki("Critical hit")
    curated = {"id": "content:mech-crit-check", "source_kind": "wiki", "title": "Critical hit roll",
               "section": "mechanic", "text": "...", "patch": "0.5", "rev_timestamp": "2026-09-25",
               "tags": ["crit", "critical hit", "projectile"], "entities": []}
    notable = _note("- **Inevitable Critical Hits** granted by the **Forced Outcome** Notable now causes 50% "
                    "less Critical Damage Bonus per failed Critical Hit roll (previously 30%).", "Oracle")
    rune = _note("- **Legacy of Bristleback** *(棘体猪肤之遗产 Rune)*: No longer grants 10 Rage when you take "
                 "a Critical Hit. Now also regenerates 1 Life per second per point of **Rage**.")
    pool = [wiki, curated, notable, rune]
    index.mark_supersession(pool)
    assert "superseded_by" not in wiki and "superseded_by" not in curated
    # Control: a line whose subject IS the crit rule still supersedes both.
    real = _note("- Critical Hits are now rolled separately for each Projectile.", "Player Changes")
    index.mark_supersession([wiki, curated, real])
    assert wiki["superseded_by"] == [real["id"]] and curated["superseded_by"] == [real["id"]]


def test_poison_not_superseded_by_impale_or_soul_core_lines():
    wiki = _wiki("Poison")
    unrelated = _note("- Extracting **Impale** from a Poisoned target now triggers an explosion.\n"
                      "- **Envenom / Poison I, II, III**: No longer obtainable.\n"
                      "- The **Passive Skill Tree**, Corrupted Implicit modifiers, and Jewels no longer grant "
                      "**Chance to Poison**.\n- **Poison Trap**: now deals more damage.", "Player Changes")
    index.mark_supersession([wiki, unrelated])
    assert "superseded_by" not in wiki
    real = _note("- **Poison** now has a base duration of 3 seconds (previously 2 seconds).", "Player Changes", 2)
    index.mark_supersession([wiki, real])
    assert wiki["superseded_by"] == [real["id"]]
    assert real["changed_line"].startswith("- **Poison** now has")


def test_weapon_set_not_superseded_by_idle_hands():
    wiki = _wiki("Weapon set")
    gloves = _note("- **Idle Hands** *(光阴虚度, Unique Gloves)*: Now grants 12% increased Skill Speed and grants "
                   "the **Idle Hands** skill that casts one of your Spells from your first valid Weapon Set.")
    index.mark_supersession([wiki, gloves])
    assert "superseded_by" not in wiki


def test_curated_entries_need_two_shared_tags_to_supersede():
    old = {"id": "content:mech-poison", "source_kind": "wiki", "title": "Poison", "patch": "0.5",
           "tags": ["poison", "chaos", "dot"], "text": "", "rev_timestamp": ""}
    other = {"id": "content:p10-plague-bearer", "source_kind": "other", "title": "Plague Bearer rework",
             "patch": "1.0", "tags": ["plague bearer", "poison", "skills"], "text": "", "rev_timestamp": ""}
    index.mark_supersession([old, other])
    assert "superseded_by" not in old


# --- 3. compact output -------------------------------------------------------------------------

async def test_mechanics_explain_default_is_compact(kb_env):
    mcp = _mcp()
    out = await _call(mcp, "mechanics_explain", {"question": "how does damage conversion work"})
    assert len(out["results"]) <= 3
    assert len(json.dumps(out, ensure_ascii=False, indent=2)) <= 2500
    assert all(len(r.get("excerpt", "")) <= 350 for r in out["results"])
    assert all({"patch", "source", "confidence", "url"} <= set(r) for r in out["results"])
    for n in out.get("newer_patch_notes", []):
        assert set(n) <= {"id", "patch", "source", "line", "note"} and len(n["line"]) <= 165
    full = await _call(mcp, "mechanics_explain", {"question": "how does damage conversion work", "detail": True})
    assert any("text" in r for r in full["results"]) and len(full["results"]) >= len(out["results"])


# --- 4. ranking --------------------------------------------------------------------------------

async def test_patch_changes_demotes_hideout_decorations(kb_env):
    (kb_env / "raw" / "patchnotes" / "0.5.6.md").write_text(
        "# Path of Exile 2 patch notes 0.5.6\n\n- Version: 0.5.6\n- Source URL: https://www.pathofexile.com/"
        "forum/view-thread/1\n- Source: official pathofexile.com forum\nPost date (ISO): 2026-10-01T00:00:00Z\n"
        "\n---\n\n## The Totem League\n\n- Added the Totem Pole hideout decoration.\n\n"
        "## Skill Changes\n\n- Whenever a Totem uses a skill, the skill's cost must now be paid by the player.\n"
        "- Spark now has more projectiles and deals more damage to enemies in an area.\n", encoding="utf-8")
    index.reindex()
    out = await _call(_mcp(), "patch_changes", {"version": "0.5.6", "query": "totem"})
    assert out["changes"][0]["section"] == "Skill Changes"


def test_title_match_outranks_incidental_mentions(kb_env):
    (kb_env / "content" / "mechanics" / "spirit.yaml").write_text(
        "- id: mech-spirit\n  title: Spirit\n  category: mechanic\n  patch: \"0.5\"\n  confidence: verified\n"
        "  sources: [{url: 'https://www.poe2wiki.net/wiki/Spirit', kind: wiki}]\n"
        "  summary: Spirit is reserved by persistent buffs and minions; more Spirit from quests and gear.\n"
        "  tags: [spirit, reservation]\n"
        "- id: hid-minion-more\n  title: Minions get more damage\n  category: hidden\n  patch: \"0.5\"\n"
        "  confidence: verified\n  sources: [{url: 'https://www.poe2wiki.net/wiki/Minion', kind: wiki}]\n"
        "  summary: Minions get up to 50% more damage and more life; more more more; spirit of the pack.\n"
        "  tags: [minion]\n", encoding="utf-8")
    index.reindex()
    res = index.search("what is Spirit and how to get more spirit", limit=3)
    assert res[0]["id"] == "content:mech-spirit"


# --- 5. source labels / unofficial mirror ----------------------------------------------------

def test_curated_entry_is_labelled_by_its_weakest_source():
    e = {"id": "farm-1-0-commanders", "title": "Commanders", "category": "farming", "patch": "1.0",
         "confidence": "unverified", "summary": "poe2db says they get troops.", "details": "", "tags": [],
         "_file": "farming/x.yaml",
         "sources": [{"url": "https://www.pathofexile.com/forum/view-thread/4013917", "kind": "dev_post", "date": ""},
                     {"url": "https://poe2db.tw/Conquerors_of_Wraeclast_league", "kind": "poe2db", "date": ""}]}
    c = content.entry_to_chunk(e)
    assert c.source_kind == "poe2db" and c.authority_rank == AUTHORITY["poe2db"]
    assert c.url.startswith("https://poe2db.tw")
    assert [s["kind"] for s in c.extra["sources"]] == ["dev_post", "poe2db"]
    e["sources"].append({"url": "https://github.com/jackietieu/path-of-exile-2-1.0-patch-notes-en",
                         "kind": "other", "date": ""})
    assert content.entry_to_chunk(e).extra["unofficial_mirror"] is True


async def test_unofficial_mirror_ranks_below_wiki_and_is_labelled(kb_env):
    from poe2mcp.tools.kb import MIRROR_NOTE
    mirror = index.get_chunks("source_kind='patchnotes' AND patch='1.0.0'")
    assert mirror and all(m["authority_rank"] < AUTHORITY["wiki"] for m in mirror)
    pc = await _call(_mcp(), "patch_changes", {"version": "1.0"})
    notes = [c for c in pc["changes"] if c["source"] == "patchnotes"]
    assert notes and all(c["note"] == MIRROR_NOTE for c in notes)
    assert "machine-translated" in pc["note"]


def test_cjk_annotations_are_stripped_from_mirror_output():
    from poe2mcp.tools.kb import _strip_cjk
    assert _strip_cjk("**Idle Hands** *(光阴虚度, Unique Gloves)*: Now grants") == \
        "**Idle Hands** *(Unique Gloves)*: Now grants"
    assert _strip_cjk("**Legacy of Bristleback** *(棘体猪肤之遗产 Rune)*: x") == "**Legacy of Bristleback** *(Rune)*: x"


# --- 6. curated ailment stacking -------------------------------------------------------------

def test_real_content_states_ignite_shock_chill_stacking():
    loaded = content.load_content()
    by_id = {e["id"]: e for e in loaded.entries}
    st = by_id["mech-ailment-stacking"]
    assert "ignite" in st["tags"] and "only the strongest" in st["summary"]
    assert "does not stack" in by_id["mech-shock"]["summary"]
    assert "Stacking" in by_id["mech-chill"]["details"] and "Stacking" in by_id["mech-ignite"]["details"]
    alch = by_id["craft-currency-orb-of-alchemy"]          # verified on poe2db + poe2wiki Crafting
    assert "Normal or Magic" in alch["summary"]


# --- 7. patch check cost -----------------------------------------------------------------------

async def test_patch_check_reuses_forum_lists(kb_env, monkeypatch):
    t = [0.0]

    async def fake_sleep(s):
        t[0] += s

    lim = Limiter("ggg-site", SOURCES["ggg-site"].policies["forum"], clock=lambda: t[0], sleep=fake_sleep)
    monkeypatch.setitem(ratelimit._LIMITERS, ("ggg-site", "forum"), lim)
    monkeypatch.setattr(http, "_CLIENT", http.HttpClient(use_cache=True))
    empty = '<table class="forumTable viewForumTable"></table>'
    real_time = time.time
    with respx.mock(assert_all_mocked=True) as mock:
        route = mock.get(url__regex=r".*/view-forum/.*").mock(return_value=httpx.Response(200, text=empty))
        # Official PoE2 patch notes now also come from pathofexile2.com's JSON listing.
        mock.get(url__regex=r"https://pathofexile2\.com/internal-api/community/posts.*").mock(
            return_value=httpx.Response(200, json={"data": [], "meta": {"pagination": {"totalPages": 1}}}))
        first = await watch.check_new_patches()
        assert first["ok"] and route.call_count == len(patchnotes.FORUMS)
        await watch.check_new_patches()
        assert route.call_count == len(patchnotes.FORUMS)          # immediate re-check: all cached
        monkeypatch.setattr(http.time, "time", lambda: real_time() + 1800)
        await watch.check_new_patches()
    # 30 min later only the patch-notes forums are listed again, not the announcement forums.
    assert route.call_count == len(patchnotes.FORUMS) + 2
