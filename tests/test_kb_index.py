"""Index, ranking, supersession, MCP tools and patch watch — all on fixtures, no network."""

import json
import shutil
from pathlib import Path

import httpx
import pytest
import respx

from poe2mcp import config, http, ratelimit
from poe2mcp.kb import index, watch
from poe2mcp.ratelimit import Limiter
from poe2mcp.sources import SOURCES

FIX = Path(__file__).parent / "fixtures" / "kb"


@pytest.fixture
def kb_env(tmp_path, monkeypatch):
    """Point every KB path at a temp copy of the fixtures and switch off the startup patch check."""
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


async def _call(mcp, name, args):
    res = await mcp.call_tool(name, args)
    assert not res.is_error, res.content
    sc = res.structured_content
    if sc is None:                                  # plain `dict` return: JSON text content
        return json.loads(res.content[0].text)
    return sc["result"] if set(sc) == {"result"} else sc


def _pos(results, cid):
    return [r["id"] for r in results].index(cid)


def test_reindex_counts_all_sources(kb_env):
    st = index.counts()
    assert st["by_source"]["wiki"] >= 3
    assert st["by_source"]["patchnotes"] == 3          # 2 official sections + 1 mirror section
    assert st["by_source"]["reddit"] == 2               # thread + removed post (deduped)
    assert st["by_category"]["trap"] == 1
    assert st["documents"] == {"content": 3, "wiki": 1, "patchnotes": 2, "reddit": 2}


def test_trap_ranks_above_guide_for_mechanic_question(kb_env):
    res = index.search("how does damage conversion work", limit=20)
    assert _pos(res, "content:trap-conversion-order") < _pos(res, "content:build-conversion-guide")
    # Same query without the mechanic boost: the trap loses its bonus (sanity check of the boost).
    plain = index.search("damage conversion", mechanic=False, limit=20)
    trap = next(r for r in plain if r["id"] == "content:trap-conversion-order")
    boosted = next(r for r in res if r["id"] == "content:trap-conversion-order")
    assert boosted["score"] > trap["score"]


def test_newer_patch_ranks_first_and_supersedes(kb_env):
    res = index.search("fracturing orb requirement", limit=5)
    ids = [r["id"] for r in res]
    assert ids.index("content:fracturing-orb-rule-10") < ids.index("content:fracturing-orb-rule-05")
    index.mark_supersession(res)
    old = next(r for r in res if r["id"] == "content:fracturing-orb-rule-05")
    assert old["superseded_by"] == ["content:fracturing-orb-rule-10"]


def test_patch_notes_supersede_older_wiki():
    wiki_hit = {"id": "wiki:Damage conversion:1.0", "source_kind": "wiki", "title": "Damage conversion",
                "text": "...", "patch": "0.5.2", "rev_timestamp": "2026-06-18T18:25:51Z", "tags": [], "entities": []}
    note = {"id": "patch:0.5.5.md:Player Changes:1", "source_kind": "patchnotes", "title": "Patch 0.5.5",
            "text": "- Damage conversion from support gems now applies after skill conversion.",
            "patch": "0.5.5", "rev_timestamp": "2026-09-03T01:36:00Z", "tags": [], "entities": []}
    older_note = dict(note, id="patch:0.4.md:x:1", rev_timestamp="2026-01-01T00:00:00Z", patch="0.4.0")
    unrelated = dict(note, id="patch:0.5.5.md:Bug Fixes:1", text="- Fixed a bug with Fracturing Orb.")
    pool = [wiki_hit, note, older_note, unrelated]
    index.mark_supersession(pool)
    assert note["supersedes"] == [wiki_hit["id"]]
    assert wiki_hit["superseded_by"] == [note["id"]]
    assert "supersedes" not in older_note and "supersedes" not in unrelated


async def test_mechanics_explain_tool(kb_env):
    from mcp.server.mcpserver import MCPServer

    from poe2mcp.tools import kb as kb_tools
    mcp = MCPServer(name="t")
    kb_tools.register(mcp)
    out = await _call(mcp, "mechanics_explain", {"question": "how does damage conversion work"})
    assert out["results"], out
    top_sources = {r["source"] for r in out["results"]}
    assert "wiki" in top_sources
    assert out["poe1_traps"][0]["id"] == "content:trap-conversion-order"
    assert out["poe1_traps"][0]["poe2_rule"].startswith("Converted damage only")
    every = out["results"] + out.get("newer_patch_notes", [])
    note = next(r for r in every if r["source"] == "patchnotes" and r.get("supersedes"))
    assert note["patch"] == "0.5.5" and note["confidence"] == "verified"
    assert any(i.startswith("wiki:Damage conversion") for i in note["supersedes"])
    assert all({"patch", "source", "confidence", "url"} <= set(r) for r in every)

    st = await _call(mcp, "kb_status", {})
    assert st["by_source"]["wiki"] >= 3 and st["content"]["entries_loaded"] == 4
    assert st["latest_patch_indexed"] == "1.0.0" and st["latest_official_patch"] == "0.5.5"
    assert st["official_1_0_notes"] is False

    pc = await _call(mcp, "patch_changes", {"version": "1.0"})
    assert pc["official_notes"] is False and "unofficial" in pc["note"]
    assert {c["id"] for c in pc["changes"]} >= {"content:fracturing-orb-rule-10"}
    bugs = await _call(mcp, "patch_changes", {"version": "0.5.5", "subsystem": "bugfix"})
    assert [c["section"] for c in bugs["changes"]] == ["Bug Fixes"]

    traps = await _call(mcp, "poe1_traps", {})
    assert traps["count"] == 1
    s = await _call(mcp, "kb_search", {"query": "fracturing orb", "patch": "1.0"})
    assert {r["patch"] for r in s["results"]} <= {"1.0", "1.0.0", "any"}


def test_index_refreshes_when_files_change(kb_env):
    (kb_env / "content" / "mechanics" / "more.yaml").write_text(
        "- id: new-entry\n  title: Brand new armour fact\n  category: mechanic\n  patch: \"0.5\"\n"
        "  confidence: likely\n  sources: [{url: 'https://x.y', kind: wiki}]\n  summary: New armour fact.\n"
        "  tags: [armour]\n", encoding="utf-8")
    assert index.ensure_fresh(force_check=True)
    assert any(r["id"] == "content:new-entry" for r in index.search("brand new armour fact"))
    assert not index.ensure_fresh(force_check=True)


_FORUM = ('<table class="forumTable viewForumTable">'
          '<tr><td class="thread"><div class="title"><a href="/forum/view-thread/4000864">0.5.5 Patch Notes</a></div>'
          '<div class="postBy"><span class="post_date">, Sep 3, 2026, 1:36:00 AM</span></div></td></tr>'
          '<tr><td class="thread"><div class="title"><a href="/forum/view-thread/4999999">1.0.0 Patch Notes</a></div>'
          '<div class="postBy"><span class="post_date">, Dec 11, 2026, 7:00:00 PM</span></div></td></tr></table>')


async def test_check_new_patches_ingests_official_1_0(kb_env, monkeypatch):
    t = [0.0]

    async def fake_sleep(s):
        t[0] += s

    lim = Limiter("ggg-site", SOURCES["ggg-site"].policies["forum"], clock=lambda: t[0], sleep=fake_sleep)
    monkeypatch.setitem(ratelimit._LIMITERS, ("ggg-site", "forum"), lim)
    monkeypatch.setattr(http, "_CLIENT", http.HttpClient(use_cache=False))
    thread = (FIX / "thread_4006357.html").read_text(encoding="utf-8", errors="replace")
    thread = thread.replace("0.5.5c Patch Notes", "1.0.0 Patch Notes")
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://www.pathofexile.com/forum/view-forum/2212").mock(return_value=httpx.Response(200, text=_FORUM))
        mock.get(url__regex=r".*/view-forum/(2211|news|patch-notes)$").mock(return_value=httpx.Response(404))
        th = mock.get("https://www.pathofexile.com/forum/view-thread/4999999").mock(
            return_value=httpx.Response(200, text=thread))
        res = await watch.check_new_patches()
    assert th.call_count == 1                    # 4000864 is already saved -> not refetched
    assert res["new_versions"] == ["1.0.0"]
    assert res["new_threads"][0]["file"] == "1.0.0.forum.md"     # mirror file 1.0.0.md untouched
    assert "official 1.0 notes found" in res["official_1_0"]
    assert res["reverify_entries"] == [{"id": "fracturing-orb-rule-10", "file": "patch/changes.yaml",
                                        "confidence": "likely"}]
    assert (kb_env / "raw" / "patchnotes" / "1.0.0.md").read_text(encoding="utf-8").count("UNOFFICIAL") == 1
    # The official parse replaces the mirror in the index.
    notes = index.get_chunks("source_kind='patchnotes' AND patch='1.0.0'")
    assert notes and all(n["doc"].endswith("1.0.0.forum.md") and n["authority_rank"] == 5 for n in notes)
    assert not watch.check_due()


def test_startup_check_runs_at_most_once(kb_env, monkeypatch):
    calls = []
    monkeypatch.setattr(watch, "AUTO_CHECK", True)
    monkeypatch.setattr(watch, "_startup_done", False)
    monkeypatch.setattr(watch, "check_due", lambda: calls.append(1) or False)
    watch.maybe_start_check()
    watch.maybe_start_check()
    assert calls == [1]
