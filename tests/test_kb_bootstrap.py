"""kb bootstrap: a fresh clone fetches the listed patch notes and wiki pages (mocked http),
resumes after a failure, and a second run fetches nothing. The tracked list files parse."""

import shutil
from pathlib import Path

import httpx
import pytest
import respx

from poe2mcp import config, http, ratelimit
from poe2mcp.kb import bootstrap, index, watch
from poe2mcp.kb.__main__ import main
from poe2mcp.ratelimit import Limiter
from poe2mcp.sources import SOURCES

FIX = Path(__file__).parent / "fixtures" / "kb"
API = "https://pathofexile2.com/internal-api/community/posts"
WIKI_API = "https://www.poe2wiki.net/api.php"
_EMPTY_LIST = {"data": [], "meta": {"pagination": {"count": 0, "total": 0, "currentPage": 1, "perPage": 20,
                                                   "totalPages": 1}}}


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    """A clone without data/raw: curated content only, small list files, no network budget waits."""
    shutil.copytree(FIX / "content_good", tmp_path / "content")
    monkeypatch.setattr(config, "CONTENT_DIR", tmp_path / "content")
    monkeypatch.setattr(config, "RAW_DIR", tmp_path / "raw")
    monkeypatch.setattr(config, "KB_DB", tmp_path / "kb.db")
    monkeypatch.setattr(config, "STATE_DB", tmp_path / "state.db")
    monkeypatch.setattr(config, "CACHE_DB", tmp_path / "cache.db")
    monkeypatch.setattr(index, "_last_stale_check", 0.0)
    monkeypatch.setattr(watch, "AUTO_CHECK", False)
    notes = tmp_path / "patchnotes_sources.txt"
    notes.write_text("# test list\nforum 4006357 0.5.5c\nforum 4000871 0.5.5-forbidden-rites-announcement\n"
                     "site 683\n", encoding="utf-8")
    pages = tmp_path / "wiki_pages.txt"
    pages.write_text("# test list\n[]\nFull release\n\n[Category:Game_mechanics]\nArmour\nEvasion\n", encoding="utf-8")
    monkeypatch.setattr(bootstrap, "PATCHNOTES_LIST", notes)
    monkeypatch.setattr(bootstrap, "WIKI_LIST", pages)
    for src, pol in (("ggg-site", "forum"), ("poe2site", "forum"), ("poe2wiki", "default")):
        t = [0.0]

        async def fake_sleep(s, t=t):
            t[0] += s

        lim = Limiter(src, SOURCES[src].policies[pol], clock=lambda t=t: t[0], sleep=fake_sleep)
        monkeypatch.setitem(ratelimit._LIMITERS, (src, pol), lim)
    monkeypatch.setattr(http, "_CLIENT", http.HttpClient(use_cache=False))
    return tmp_path


def _wiki_response(request: httpx.Request) -> httpx.Response:
    titles = request.url.params["titles"].split("|")
    return httpx.Response(200, json={"query": {"pages": [
        {"title": t, "revisions": [{"timestamp": "2026-12-01T00:00:00Z",
                                    "slots": {"main": {"content": f"'''{t}''' is a mechanic. " * 20}}}]}
        for t in titles]}})


def _mock(mock, announcement_status=200):
    th1 = mock.get("https://www.pathofexile.com/forum/view-thread/4006357").mock(
        return_value=httpx.Response(200, content=(FIX / "thread_4006357.html").read_bytes()))
    th2 = mock.get("https://www.pathofexile.com/forum/view-thread/4000871").mock(
        return_value=httpx.Response(announcement_status, content=(FIX / "thread_4012719.html").read_bytes()))
    post = mock.get(f"{API}/683").mock(
        return_value=httpx.Response(200, content=(FIX / "poe2site_post_683.json").read_bytes()))
    lists = mock.get(url__regex=r".*/view-forum/.*").mock(return_value=httpx.Response(404))
    feed = mock.get(API).mock(return_value=httpx.Response(200, json=_EMPTY_LIST))
    wiki = mock.get(WIKI_API).mock(side_effect=_wiki_response)
    return {"th1": th1, "th2": th2, "post": post, "lists": lists, "feed": feed, "wiki": wiki}


async def test_bootstrap_fetches_listed_sources_then_is_idempotent(fresh):
    lines: list[str] = []
    with respx.mock(assert_all_mocked=True) as mock:
        calls = _mock(mock)
        res = await bootstrap.bootstrap(lines.append)
        assert res["ok"], res
        raw = fresh / "raw"
        # The listed key names the file: a thread without a version in its title must not land
        # on another version's name.
        assert (raw / "patchnotes" / "0.5.5c.md").exists()
        assert (raw / "patchnotes" / "0.5.5-forbidden-rites-announcement.md").exists()
        assert (raw / "patchnotes" / "1.0.0.official.md").exists()
        assert sorted(p.name for p in (raw / "wiki").iterdir()) == ["Armour.wikitext", "Evasion.wikitext",
                                                                     "Full_release.wikitext"]
        assert "Category:Game_mechanics" in (raw / "wiki" / "Armour.wikitext").read_text(encoding="utf-8")
        assert res["patchnotes"] == {"listed": 3, "fetched": 3, "errors": []}
        assert res["wiki"]["fetched"] == 3 and calls["wiki"].call_count == 2     # one batch per category
        assert res["index_chunks"] > 0
        assert any("patch notes: 3 listed, 3 to fetch" in x for x in lines)
        assert any(x.startswith("  [3/3] post 683") for x in lines)

        n = {k: c.call_count for k, c in calls.items()}
        again = await bootstrap.bootstrap(lines.append)
        assert again["ok"] and again["patchnotes"]["fetched"] == 0 and again["wiki"]["fetched"] == 0
        for k in ("th1", "th2", "post", "wiki"):
            assert calls[k].call_count == n[k], k                                  # nothing refetched
    chunks = index.get_chunks("source_kind='patchnotes'")
    assert {c["patch"] for c in chunks} >= {"0.5.5c", "1.0.0"}


async def test_bootstrap_resumes_after_a_failed_item(fresh):
    with respx.mock(assert_all_mocked=True) as mock:
        calls = _mock(mock, announcement_status=503)
        res = await bootstrap.bootstrap(lambda m: None)
        assert not res["ok"] and "4000871" in res["errors"][0] and "rerun" in res["note"]
        assert res["patchnotes"]["fetched"] == 2
        calls["th2"].mock(return_value=httpx.Response(200, content=(FIX / "thread_4012719.html").read_bytes()))
        n1 = calls["th1"].call_count
        res = await bootstrap.bootstrap(lambda m: None)
        assert res["ok"] and res["patchnotes"]["fetched"] == 1
        assert calls["th1"].call_count == n1                                       # done items skipped


def test_cli_help_lists_bootstrap(capsys):
    assert main(["help"]) == 0
    assert "bootstrap" in capsys.readouterr().out


def test_tracked_lists_parse():
    forum, site = bootstrap.read_patchnote_sources()
    assert len(forum) >= 30 and ("3932540", "0.5.0") in forum and "683" in site
    assert len({k for _, k in forum}) == len(forum)                                # one file per thread
    pages = bootstrap.read_wiki_pages()
    titles = [t for ts in pages.values() for t in ts]
    assert len(titles) >= 300 and len(set(titles)) == len(titles) and "Armour" in titles
    assert all(c == "" or c.startswith("Category:") for c in pages)
