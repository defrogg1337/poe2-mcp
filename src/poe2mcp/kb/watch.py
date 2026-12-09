"""Patch watch: find new official patch notes, save them, reindex.

Sources: GGG's PoE2 patch-notes feed on pathofexile2.com (JSON, posts carry their full text;
where PoE2 notes are posted since 1.0) and the pathofexile.com forums (Early Access era; since
1.0 a thread there may only point to pathofexile2.com — the pointer is followed, never saved as
notes). Feed posts are re-saved on every check, so an edited post updates our file.

When it runs: on demand (kb_check_patches), and from the MCP server at most every 6 hours — on
a KB tool call when the last completed check is older than that, plus one timer per server
process set to the next due time (no polling loop). One-shot CLI processes never auto-check:
they exit before a check could finish. Cost per check: one request per listing (cached
10 min-6 h) plus one per new thread/post, at 1 request / 3 s per site.

State (STATE_DB):
  patch_last_check   {at, ok, epoch, failures, …}: written only when a check FINISHES. A failed
                     check keeps its epoch and counts failures, so retries back off (30 min,
                     1 h, 2 h … capped at 6 h) instead of re-running on every start.
  patch_check_attempt {epoch}: a check in progress (or killed with its process); blocks
                     auto-checks from other processes for ATTEMPT_TTL_S.
"""

from __future__ import annotations

import asyncio
import sys
import time
import weakref
from datetime import UTC, datetime

from poe2mcp.kb import content, index, patchnotes, state
from poe2mcp.kb.model import version_matches

MIN_INTERVAL_S = 6 * 3600
RETRY_BASE_S = 1800
ATTEMPT_TTL_S = 900
REVERIFY_LIST_MAX = 60      # kb_check_patches output stays small; the count is always complete
AUTO_CHECK = True           # tests switch this off
_startup_task: asyncio.Task | None = None
_startup_done = False       # legacy name kept for callers/tests that reset it; unused
_next_eval = 0.0            # wall time before which maybe_start_check does nothing (no state read)
_timer: asyncio.TimerHandle | None = None
_locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _lock() -> asyncio.Lock:
    """One check at a time per event loop (kb_check_patches racing the auto-check would fetch
    the same new threads twice)."""
    loop = asyncio.get_running_loop()
    lk = _locks.get(loop)
    if lk is None:
        lk = _locks[loop] = asyncio.Lock()
    return lk


def _known_ids() -> set[str]:
    """Forum thread ids and pathofexile2.com post ids ("p2:<id>") already handled."""
    ids = set(state.get("patch_seen_threads", []) or [])
    d = patchnotes.raw_dir()
    if d.exists():
        for p in d.glob("*.md"):
            meta = patchnotes.read_md(p)
            if meta["thread_id"]:
                ids.add(meta["thread_id"])
            if meta["site_post_id"]:
                ids.add(f"p2:{meta['site_post_id']}")
    return ids


_known_thread_ids = _known_ids          # old name


def reverify_list(version: str = "1.0") -> list[dict]:
    """Curated entries for `version` that are not 'verified' — to re-check against official notes."""
    loaded = content.load_content()
    return [{"id": e["id"], "file": e["_file"], "confidence": e["confidence"]}
            for e in loaded.entries
            if e["confidence"] != "verified" and version_matches(e["patch"], version)]


def reverify_report(version: str = "1.0") -> dict | None:
    """While official notes for `version` are indexed: the curated entries still to re-check."""
    official = [v for v in patchnotes.official_versions() if version_matches(v, version)]
    if not official:
        return None
    todo = reverify_list(version)
    return {"official_versions": official, "count": len(todo), "entries": todo[:REVERIFY_LIST_MAX],
            "message": (f"official {version} notes found ({', '.join(official)}) — {len(todo)} curated "
                        f"entries tagged patch {version} with confidence likely/unverified need "
                        "re-verification against them"
                        + (f" (first {REVERIFY_LIST_MAX} listed)" if len(todo) > REVERIFY_LIST_MAX else ""))}


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


POINTER_RETRY_S = 24 * 3600   # an unparseable pathofexile2.com target is re-tried once a day


async def _ingest_site_post(url: str, known: set[str], fetched: list[dict], errors: list[str],
                            via: str = "", ref: dict | None = None) -> str:
    """Fetch a pathofexile2.com post a forum thread points to. Returns "ok", "known",
    "unresolved" (not a community post URL / not post JSON / no patch-note content: remembered in
    state `patch_pointers`, re-tried daily, not an error) or "error" (network etc.: reported,
    re-tried on the next check)."""
    pid = patchnotes.site_post_id(url)
    key = f"p2:{pid}" if pid else url
    if key in known:
        return "known"
    pointers = state.get("patch_pointers", {}) or {}
    try:
        r = await patchnotes.fetch_site_post(url, (ref or {}).get("title", ""))
    except patchnotes.SiteUnsupported as e:
        pointers[url] = {**pointers.get(url, {}), **(ref or {}), "via": via or pointers.get(url, {}).get("via", ""),
                         "last_try": time.time(), "at": _now_iso(), "reason": str(e)[:300]}
        state.put("patch_pointers", pointers)
        return "unresolved"
    except Exception as e:  # noqa: BLE001
        errors.append(f"pathofexile2.com post {url}{f' (linked from {via})' if via else ''}: {e}"[:400])
        return "error"
    _drop_pointer(url)
    known.add(key)
    fetched.append({**r, "thread_id": key, **({"via": via} if via else {})})
    return "ok"


def _drop_pointer(url: str) -> None:
    pointers = state.get("patch_pointers", {}) or {}
    if url in pointers:
        pointers.pop(url)
        state.put("patch_pointers", pointers)


def unresolved_pointers() -> list[dict]:
    """Official notes GGG points to on pathofexile2.com that could not be fetched/parsed."""
    return [{"url": u, **{k: v for k, v in p.items() if k in ("version", "title", "via", "at", "reason")}}
            for u, p in (state.get("patch_pointers", {}) or {}).items()]


async def check_new_patches(pages: int = 1) -> dict:
    """List both sources, ingest unseen patch notes, reindex if anything was written."""
    async with _lock():
        state.put("patch_check_attempt", {"epoch": time.time(), "at": _now_iso()})
        try:
            return await _check(pages)
        except Exception as e:  # noqa: BLE001 — a bug must back off like a network failure
            err = f"check failed: {type(e).__name__}: {e}"[:400]
            return _finish(_now_iso(), ok=False, result={"ok": False, "error": err, "errors": [err],
                                                         "new_versions": []})
        finally:
            # Also on cancellation (process exit): no epoch was stamped, so the next process may
            # check right away — only a finished check moves the 6 h timer.
            state.put("patch_check_attempt", {"epoch": 0})


async def _check(pages: int) -> dict:
    started = _now_iso()
    errors: list[str] = []
    listed = 0
    threads: list[patchnotes.ThreadRef] = []
    posts: list[dict] = []
    try:
        threads = await patchnotes.list_threads(pages=pages)
    except Exception as e:  # noqa: BLE001 — network/markup failure is reported, not raised
        errors.append(f"cannot list pathofexile.com forum threads: {e}"[:400])
    else:
        listed += 1
    known = _known_ids()
    try:
        posts = await patchnotes.list_site_posts(pages=pages, known=known)
    except Exception as e:  # noqa: BLE001
        errors.append(f"cannot list pathofexile2.com patch notes: {e}"[:400])
    else:
        listed += 1
    if not listed:
        return _finish(started, ok=False, result={"ok": False, "error": "; ".join(errors),
                                                  "errors": errors, "new_versions": []})
    fetched: list[dict] = []
    pointers: list[dict] = []
    skipped: list[dict] = []
    for p in posts:                       # the canonical PoE2 source first; content is in the list
        try:                              # saved every time: an edited post rewrites our file
            r = patchnotes.save_site_post(p)
        except patchnotes.SitePointer as e:
            # "The notes are in post N": not notes itself, not an error — follow the link.
            known.add(f"p2:{p['id']}")
            status = "known"
            if patchnotes.site_post_id(e.target):
                status = await _ingest_site_post(e.target, known, fetched, errors, via=f"post {p['id']}",
                                                 ref={"version": patchnotes.parse_version(p["title"]),
                                                      "title": p["title"]})
            pointers.append({"post_id": p["id"], "title": p["title"], "url": e.target, "status": status})
            continue
        except patchnotes.SiteUnsupported as e:
            # One unusable post (empty, image-only) is reported, never fails the whole check:
            # a failure would back off and the post is listed again on every check.
            known.add(f"p2:{p['id']}")
            skipped.append({"post_id": p["id"], "title": p["title"], "reason": str(e)[:200]})
            continue
        except Exception as e:  # noqa: BLE001
            errors.append(f"pathofexile2.com post {p['id']} ({p['title']}): {e}"[:400])
            continue
        known.add(f"p2:{p['id']}")
        _drop_pointer(r["url"])
        if r["written"]:
            fetched.append({**r, "thread_id": f"p2:{p['id']}"})
    now = time.time()
    for url, p in list((state.get("patch_pointers", {}) or {}).items()):
        if now - float(p.get("last_try", 0)) >= POINTER_RETRY_S:
            await _ingest_site_post(url, known, fetched, errors, via=p.get("via", ""), ref=p)
    forum_names = {f["id"]: f["name"] for f in patchnotes.FORUMS}
    for t in (t for t in threads if t.id not in known):
        try:
            r = await patchnotes.fetch_thread(t.id, t.title, forum_names.get(t.forum, ""))
        except Exception as e:  # noqa: BLE001
            errors.append(f"thread {t.id} ({t.title}): {e}"[:400])
            continue
        if r.get("pointer"):
            status = await _ingest_site_post(r["pointer"], known, fetched, errors, via=f"thread {t.id}",
                                             ref={"version": r["version"], "title": r["title"]})
            pointers.append({"thread_id": t.id, "title": r["title"], "url": r["pointer"], "status": status})
            if status == "error":
                continue                  # target failed: retry the pointer thread next time
        else:
            fetched.append(r)
        known.add(t.id)
    state.put("patch_seen_threads", sorted(k for k in known if not k.startswith("http")))
    written = [r for r in fetched if r["written"]]
    reindexed = await asyncio.to_thread(index.reindex) if written else None
    result = {
        "ok": not errors, "checked_at": started, "threads_listed": len(threads), "site_posts_listed": len(posts),
        "new_threads": [{"id": r["thread_id"], "title": r["title"], "version": r["version"],
                         "file": r["path"], "written": r["written"], "note": r["reason"],
                         **({"via": r["via"]} if r.get("via") else {})} for r in fetched],
        "new_versions": [r["version"] for r in written],
        "reindexed_chunks": reindexed["chunks"] if reindexed else None,
        "errors": errors,
    }
    if pointers:
        result["pointer_threads"] = pointers
    if skipped:
        result["skipped_posts"] = skipped
    pending = unresolved_pointers()
    if pending:
        result["unresolved_official_notes"] = pending
        result["note"] = ("GGG points to official notes on pathofexile2.com that could not be fetched/parsed "
                          "automatically (see reason). Open the URL(s); until they are saved to "
                          "data/raw/patchnotes/<version>.official.md the index keeps the mirror/curated data.")
    rep = reverify_report("1.0")
    if rep:
        result["official_1_0"] = rep["message"]
        result["reverify_count"] = rep["count"]
        result["reverify_entries"] = rep["entries"]
    return _finish(started, ok=not errors, result=result)


def _blocked_run(result: dict) -> bool:
    """Every error is the tests/audit "network blocked" guard: says nothing about the forum."""
    errs = [str(e) for e in (result.get("errors") or [result.get("error", "")]) if e]
    return bool(errs) and all("network blocked" in e.lower() for e in errs)


def _finish(started: str, ok: bool, result: dict) -> dict:
    if not ok and _blocked_run(result):
        # Not persisted: kb_status / readiness must not show a player an audit run's blocked
        # network as a failed patch check, and no back-off is earned by it.
        result["note"] = "network blocked in this process (tests/audit): check not recorded"
        return result
    last = state.get("patch_last_check") or {}
    failures = 0 if ok else int(last.get("failures", 0)) + 1
    rec = {"at": started, "ok": ok, "epoch": time.time(), "failures": failures,
           "new_versions": result.get("new_versions", [])}
    if not ok:
        rec["error"] = "; ".join(result.get("errors") or [result.get("error", "")])[:300]
    state.put("patch_last_check", rec)
    return result


def seconds_until_due() -> float:
    """0 when an automatic check is due. After a failure: 30 min, 1 h, 2 h … (max 6 h)."""
    last = state.get("patch_last_check") or {}
    failures = int(last.get("failures", 0) or 0)
    wait = MIN_INTERVAL_S if not failures else min(MIN_INTERVAL_S, RETRY_BASE_S * 2 ** (failures - 1))
    due = float(last.get("epoch", 0) or 0) + wait
    attempt = state.get("patch_check_attempt") or {}
    busy_until = float(attempt.get("epoch", 0) or 0) + ATTEMPT_TTL_S
    return max(0.0, due - time.time(), busy_until - time.time())


def check_due() -> bool:
    return seconds_until_due() <= 0


def _in_cli() -> bool:
    """`python -m poe2mcp.cli call …`: asyncio.run() cancels a background check when the tool
    returns, so a one-shot CLI process must not start one."""
    main = sys.modules.get("__main__")
    spec = getattr(main, "__spec__", None)
    return getattr(spec, "name", "") == "poe2mcp.cli"


def _arm_timer(loop: asyncio.AbstractEventLoop, delay: float) -> None:
    """One pending timer per process, at the next due time: the server re-checks every 6 h while
    it runs even if no KB tool is called."""
    global _timer
    if _timer is not None:
        _timer.cancel()
    _timer = loop.call_later(max(60.0, delay), _on_timer)


def _on_timer() -> None:
    global _next_eval, _timer
    _timer = None
    _next_eval = 0.0
    maybe_start_check()


def maybe_start_check() -> None:
    """Called on every KB tool call (cheap: no state read until the next due time). If a check is
    due, run it as a task on the server's event loop (not a thread) so the tool answer is not
    delayed; otherwise arm the timer for the due time."""
    global _startup_task, _next_eval
    if not AUTO_CHECK or _in_cli():
        return
    now = time.time()
    if now < _next_eval or (_startup_task is not None and not _startup_task.done()):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if not check_due():
        wait = seconds_until_due()
        _next_eval = now + min(max(wait, 60.0), MIN_INTERVAL_S)
        if loop is not None:
            _arm_timer(loop, wait)
        return
    if loop is None:
        return
    _next_eval = now + ATTEMPT_TTL_S
    _startup_task = loop.create_task(_auto_check())


async def _auto_check() -> None:
    global _next_eval
    try:
        await check_new_patches()
    except Exception:  # noqa: BLE001, S110 — never crash the server loop; check_new_patches
        pass           # already recorded the failure in state (patch_last_check)
    finally:
        _next_eval = 0.0
        if AUTO_CHECK:
            _arm_timer(asyncio.get_running_loop(), seconds_until_due())
