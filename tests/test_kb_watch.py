"""Patch watch (A15-patchnotes): pathofexile2.com feed, pointer threads, auto-check timing,
failure back-off, wiki watermark. No network (respx / monkeypatched listers)."""

import asyncio
import json
import shutil
import sys
import types
from pathlib import Path

import httpx
import pytest
import respx

from poe2mcp import config, http, ratelimit
from poe2mcp.kb import index, patchnotes, state, watch
from poe2mcp.ratelimit import Limiter
from poe2mcp.sources import SOURCES

FIX = Path(__file__).parent / "fixtures" / "kb"
POST_URL = "https://pathofexile2.com/community/post/683"
API = "https://pathofexile2.com/internal-api/community/posts"
_FORUM = ('<table class="forumTable viewForumTable">'
          '<tr><td class="thread"><div class="title"><a href="/forum/view-thread/4023062">'
          'Content Update 1.0.0 — Path of Exile 2: Full Release</a></div>'
          '<div class="postBy"><span class="post_date">, Dec 8, 2026, 4:49:05 AM</span></div></td></tr></table>')
_EMPTY_LIST = {"data": [], "meta": {"pagination": {"count": 0, "total": 0, "currentPage": 1, "perPage": 20,
                                                   "totalPages": 1}}}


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
    monkeypatch.setattr(watch, "_next_eval", 0.0)
    monkeypatch.setattr(watch, "_startup_task", None)
    monkeypatch.setattr(watch, "_timer", None)
    index.reindex()
    return tmp_path


def _net(monkeypatch):
    for src in ("ggg-site", "poe2site"):
        t = [0.0]

        async def fake_sleep(s, t=t):
            t[0] += s

        lim = Limiter(src, SOURCES[src].policies["forum"], clock=lambda t=t: t[0], sleep=fake_sleep)
        monkeypatch.setitem(ratelimit._LIMITERS, (src, "forum"), lim)
    monkeypatch.setattr(http, "_CLIENT", http.HttpClient(use_cache=False))


def _mock_all(mock, post_response, listing=None):
    mock.get("https://www.pathofexile.com/forum/view-forum/2212").mock(return_value=httpx.Response(200, text=_FORUM))
    mock.get(url__regex=r".*/view-forum/(2211|news|patch-notes)$").mock(return_value=httpx.Response(404))
    th = mock.get("https://www.pathofexile.com/forum/view-thread/4023062").mock(
        return_value=httpx.Response(200, content=(FIX / "thread_4023062_pointer.html").read_bytes()))
    post = mock.get(f"{API}/683").mock(return_value=post_response)
    lst = mock.get(API).mock(return_value=listing or httpx.Response(200, json=_EMPTY_LIST))
    return th, post, lst


def _notes_1_0():
    return index.get_chunks("source_kind='patchnotes' AND patch='1.0.0'")


async def test_unparseable_pointer_target_keeps_mirror_and_is_reported(kb_env, monkeypatch):
    _net(monkeypatch)
    before = _notes_1_0()
    with respx.mock(assert_all_mocked=True) as mock:
        th, post, _ = _mock_all(mock, httpx.Response(200, json={"data": None}))
        res = await watch.check_new_patches()
        again = await watch.check_new_patches()
    assert res["ok"] and res["new_versions"] == [] and "official_1_0" not in res
    assert res["pointer_threads"] == [{"thread_id": "4023062", "url": POST_URL, "status": "unresolved",
                                       "title": "Content Update 1.0.0 — Path of Exile 2: Full Release"}]
    assert res["unresolved_official_notes"][0]["url"] == POST_URL
    assert res["unresolved_official_notes"][0]["version"] == "1.0.0"
    assert sorted(p.name for p in (kb_env / "raw" / "patchnotes").iterdir()) == ["0.5.5.md", "1.0.0.md"]
    after = _notes_1_0()
    assert after and [c["id"] for c in after] == [c["id"] for c in before]
    assert all(c["doc"].endswith("/1.0.0.md") for c in after)
    # Seen: the thread is not refetched and the target is re-tried at most daily.
    assert th.call_count == 1 and post.call_count == 1
    assert again["ok"] and again["unresolved_official_notes"]
    assert not watch.check_due()


async def test_pointer_followed_to_real_post_and_reverify_reported(kb_env, monkeypatch):
    _net(monkeypatch)
    real = httpx.Response(200, content=(FIX / "poe2site_post_683.json").read_bytes())
    with respx.mock(assert_all_mocked=True) as mock:
        _mock_all(mock, real)
        res = await watch.check_new_patches()
    assert res["ok"] and res["new_versions"] == ["1.0.0"]
    assert res["new_threads"][0]["file"] == "1.0.0.official.md" and res["new_threads"][0]["via"] == "thread 4023062"
    assert (kb_env / "raw" / "patchnotes" / "1.0.0.md").exists()           # mirror kept on disk
    notes = _notes_1_0()
    assert notes and all(n["doc"].endswith("1.0.0.official.md") and n["authority_rank"] == 5 for n in notes)
    assert "official 1.0 notes found" in res["official_1_0"]
    assert res["reverify_count"] == 1 and res["reverify_entries"][0]["id"] == "fracturing-orb-rule-10"
    assert "unresolved_official_notes" not in res
    # kb_check_patches keeps reporting what still needs re-verification on later checks.
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as mock:
        th, post, _ = _mock_all(mock, real)
        later = await watch.check_new_patches()
    assert th.call_count == 0 and post.call_count == 0          # both already handled
    assert later["new_versions"] == [] and later["reverify_count"] == 1


async def test_site_feed_ingested_without_forum(kb_env, monkeypatch):
    _net(monkeypatch)
    listing = httpx.Response(200, content=(FIX / "poe2site_list_patch_notes.json").read_bytes())
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as mock:
        th, post, lst = _mock_all(mock, httpx.Response(500), listing)
        res = await watch.check_new_patches()
    assert res["ok"] and res["site_posts_listed"] == 1 and res["new_versions"] == ["1.0.0"]
    assert lst.call_count == 1 and post.call_count == 0          # content came with the listing
    assert th.call_count == 1 and res["pointer_threads"][0]["status"] == "known"   # no 2nd fetch of 683
    assert {n["doc"] for n in _notes_1_0()} == {"raw/patchnotes/1.0.0.official.md"}
    # An edited post (GGG appends "Updated Patch Notes") rewrites our file on the next check.
    data = json.loads((FIX / "poe2site_list_patch_notes.json").read_text(encoding="utf-8"))
    data["data"][0]["content"]["content"].append(
        {"type": "bulletList", "content": [{"type": "listItem", "content": [{"type": "paragraph", "content": [
            {"type": "text", "text": "Fixed a bug where an appended hotfix line was not picked up."}]}]}]})
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as mock:
        _mock_all(mock, httpx.Response(500), httpx.Response(200, json=data))
        upd = await watch.check_new_patches()
    assert upd["new_versions"] == ["1.0.0"]
    assert "appended hotfix line" in (kb_env / "raw" / "patchnotes" / "1.0.0.official.md").read_text(encoding="utf-8")


async def test_cancelled_check_does_not_stamp_timer(kb_env, monkeypatch):
    started = asyncio.Event()

    async def hang(pages=1, **kw):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(patchnotes, "list_threads", hang)
    task = asyncio.create_task(watch.check_new_patches())
    await started.wait()
    assert not watch.check_due()                     # attempt in progress blocks other starters
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "epoch" not in (state.get("patch_last_check") or {})
    assert watch.check_due()                         # nothing completed: still due


def test_cli_process_never_starts_auto_check(kb_env, monkeypatch):
    monkeypatch.setattr(watch, "AUTO_CHECK", True)
    fake_main = types.ModuleType("__main__")
    fake_main.__spec__ = types.SimpleNamespace(name="poe2mcp.cli")
    monkeypatch.setitem(sys.modules, "__main__", fake_main)
    called = []
    monkeypatch.setattr(watch, "check_due", lambda: called.append(1) or True)

    async def run():
        watch.maybe_start_check()

    asyncio.run(run())
    assert called == [] and watch._startup_task is None
    assert state.get("patch_last_check") is None and state.get("patch_check_attempt") is None


async def test_failure_keeps_epoch_and_backs_off(kb_env, monkeypatch):
    async def boom(pages=1, **kw):
        raise RuntimeError("503 maintenance")

    async def empty(pages=1, **kw):
        return []

    monkeypatch.setattr(patchnotes, "list_threads", boom)
    monkeypatch.setattr(patchnotes, "list_site_posts", boom)
    res = await watch.check_new_patches()
    assert not res["ok"]
    last = state.get("patch_last_check")
    assert last["epoch"] > 0 and last["failures"] == 1 and "503" in last["error"]
    assert not watch.check_due() and 1700 < watch.seconds_until_due() <= watch.RETRY_BASE_S
    monkeypatch.setattr(patchnotes, "list_site_posts", empty)    # one source down is still a failure
    assert not (await watch.check_new_patches())["ok"]
    assert state.get("patch_last_check")["failures"] == 2
    assert watch.RETRY_BASE_S < watch.seconds_until_due() <= 2 * watch.RETRY_BASE_S

    monkeypatch.setattr(patchnotes, "list_threads", empty)
    ok = await watch.check_new_patches()
    assert ok["ok"] and state.get("patch_last_check")["failures"] == 0
    assert watch.seconds_until_due() > watch.MIN_INTERVAL_S - 60


async def test_server_rechecks_every_6h_and_arms_timer(kb_env, monkeypatch):
    monkeypatch.setattr(watch, "AUTO_CHECK", True)
    runs = []

    async def fake_check(pages=1):
        runs.append(1)
        return watch._finish(watch._now_iso(), ok=True, result={"ok": True, "new_versions": []})

    monkeypatch.setattr(watch, "check_new_patches", fake_check)
    watch.maybe_start_check()                        # due: no check recorded yet
    await watch._startup_task
    assert runs == [1]
    loop = asyncio.get_running_loop()
    assert watch._timer is not None and watch._timer.when() - loop.time() > watch.MIN_INTERVAL_S - 120
    watch.maybe_start_check()                        # right after: not due, no new task
    assert runs == [1]
    real = watch.time.time
    monkeypatch.setattr(watch.time, "time", lambda: real() + watch.MIN_INTERVAL_S + 5)
    monkeypatch.setattr(watch, "_next_eval", 0.0)
    watch._on_timer()                                # what the armed timer does 6 h later
    await watch._startup_task
    assert runs == [1, 1]
    watch._timer.cancel()


async def test_wiki_watermark_not_moved_by_category_crawl(kb_env, monkeypatch):
    from poe2mcp.kb import wiki

    d = kb_env / "raw" / "wiki"
    d.mkdir(parents=True, exist_ok=True)
    for name, fetched, rev in (("A", "2026-12-01", "2026-11-30T10:00:00Z"),
                               ("B", "2026-12-05", "2026-12-04T10:00:00Z")):
        (d / f"{name}.wikitext").write_text(
            f"<!--\n     title: {name}\n     source: https://www.poe2wiki.net/wiki/{name}\n"
            f"     revision_timestamp: {rev}\n     fetched: {fetched}\n-->\nText of {name}.\n", encoding="utf-8")
    calls = []

    async def fake_api(params, cache_ttl=None):
        calls.append(params)
        if params.get("list") == "categorymembers":
            return {"query": {"categorymembers": []}}
        return {"query": {"recentchanges": []}}

    monkeypatch.setattr(wiki, "_api", fake_api)
    await wiki.crawl_category("Category:Other", directory=d)
    assert state.get("wiki_last_crawl") is None
    res = await wiki.crawl_incremental(directory=d)
    assert res["since"] == "2026-12-01T00:00:00Z"            # oldest fetch, not the newest revision
    assert calls[-1]["rcstart"] == "2026-12-01T00:00:00Z"


async def test_concurrent_checks_fetch_once(kb_env, monkeypatch):
    _net(monkeypatch)
    with respx.mock(assert_all_mocked=True) as mock:
        th, post, _ = _mock_all(mock, httpx.Response(200, json={"data": None}))
        await asyncio.gather(watch.check_new_patches(), watch.check_new_patches())
    assert th.call_count == 1 and post.call_count == 1
