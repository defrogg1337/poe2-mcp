"""Fetch the raw texts a fresh clone lacks: official patch notes and poe2wiki pages.

data/raw/patchnotes (GGG's texts) and data/raw/wiki (poe2wiki, CC BY-NC-SA) are not in the
repository. The lists of what the knowledge base indexes are: data/patchnotes_sources.txt and
data/wiki_pages.txt. Bootstrap fetches what is missing through the normal code paths and request
budgets (forum and pathofexile2.com 1 request / 3 s, wiki 50 pages per request), then asks the
patch watcher for anything newer than the list and rebuilds the index.

Resumable and idempotent: a thread/post/page whose file exists is skipped, so an interrupted run
continues where it stopped and a repeated run fetches nothing but the (cached) listings.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from poe2mcp import config
from poe2mcp.kb import index, patchnotes, watch, wiki

PATCHNOTES_LIST = config.REPO_ROOT / "data" / "patchnotes_sources.txt"
WIKI_LIST = config.REPO_ROOT / "data" / "wiki_pages.txt"


def read_patchnote_sources(path: Path | None = None) -> tuple[list[tuple[str, str]], list[str]]:
    """([(forum thread id, file key)], [pathofexile2.com post id]) from the list file."""
    forum, site = [], []
    for ln in (path or PATCHNOTES_LIST).read_text(encoding="utf-8").splitlines():
        parts = ln.split("#", 1)[0].split()
        if not parts:
            continue
        if parts[0] == "forum" and len(parts) == 3:
            forum.append((parts[1], parts[2]))
        elif parts[0] == "site" and len(parts) == 2:
            site.append(parts[1])
        else:
            raise ValueError(f"{(path or PATCHNOTES_LIST).name}: bad line {ln!r}")
    return forum, site


def read_wiki_pages(path: Path | None = None) -> dict[str, list[str]]:
    """{category ("" = none): [page titles]} from the list file ("[Category:X]" starts a group)."""
    out: dict[str, list[str]] = {}
    cat = ""
    for ln in (path or WIKI_LIST).read_text(encoding="utf-8").splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("[") and s.endswith("]"):
            cat = s[1:-1].strip()
            out.setdefault(cat, [])
        else:
            out.setdefault(cat, []).append(s)
    return out


async def fetch_patchnotes(say: Callable[[str], None] = print) -> dict:
    forum, site = read_patchnote_sources()
    known = watch._known_ids()
    todo_f = [(t, k) for t, k in forum if t not in known]
    todo_s = [p for p in site if f"p2:{p}" not in known]
    say(f"patch notes: {len(forum) + len(site)} listed, {len(todo_f) + len(todo_s)} to fetch")
    done, errors = [], []
    n = len(todo_f) + len(todo_s)
    for i, (tid, key) in enumerate(todo_f, 1):
        try:
            r = await patchnotes.fetch_thread(tid, forum_name="Early Access Patch Notes", key=key)
        except Exception as e:  # noqa: BLE001 — one failed thread must not stop the rest; rerun resumes
            errors.append(f"thread {tid} ({key}): {type(e).__name__}: {e}"[:300])
            say(f"  [{i}/{n}] thread {tid} -> FAILED: {e}")
            continue
        done.append(r.get("path") or r.get("pointer"))
        say(f"  [{i}/{n}] thread {tid} -> {r.get('path') or 'pointer ' + str(r.get('pointer'))}")
    for j, pid in enumerate(todo_s, len(todo_f) + 1):
        try:
            r = await patchnotes.fetch_site_post(patchnotes.site_post_url(pid))
        except Exception as e:  # noqa: BLE001
            errors.append(f"pathofexile2.com post {pid}: {type(e).__name__}: {e}"[:300])
            say(f"  [{j}/{n}] post {pid} -> FAILED: {e}")
            continue
        done.append(r["path"])
        say(f"  [{j}/{n}] post {pid} -> {r['path']}")
    return {"listed": len(forum) + len(site), "fetched": len(done), "errors": errors}


async def fetch_wiki(say: Callable[[str], None] = print) -> dict:
    groups = read_wiki_pages()
    d = wiki.raw_dir()
    todo = {c: [t for t in ts if not (d / wiki.page_filename(t)).exists()] for c, ts in groups.items()}
    total, left = sum(map(len, groups.values())), sum(map(len, todo.values()))
    say(f"wiki: {total} listed, {left} to fetch")
    written, missing, errors = 0, [], []
    got = 0
    for cat, titles in todo.items():
        for i in range(0, len(titles), wiki._BATCH):
            batch = titles[i:i + wiki._BATCH]
            try:
                r = await wiki.fetch_pages(batch, d, cat)
            except Exception as e:  # noqa: BLE001
                errors.append(f"wiki {cat or '(no category)'} batch {i // wiki._BATCH + 1}: {type(e).__name__}: {e}"[:300])
                say(f"  {cat or '(no category)'}: FAILED: {e}")
                continue
            written += len(r["written"]) + len(r["unchanged"])
            missing += r["missing"]
            got += len(batch)
            say(f"  [{got}/{left}] {cat or '(no category)'}: {len(r['written'])} written"
                + (f", missing on the wiki: {', '.join(r['missing'])}" if r["missing"] else ""))
    return {"listed": total, "fetched": written, "missing_on_wiki": missing, "errors": errors}


async def bootstrap(say: Callable[[str], None] = print) -> dict:
    """Patch notes from the list, wiki pages from the list, a patch check for newer notes, reindex."""
    notes = await fetch_patchnotes(say)
    pages = await fetch_wiki(say)
    say("checking for patch notes newer than the list (pathofexile.com forum + pathofexile2.com feed)")
    check = await watch.check_new_patches()
    say("reindexing the knowledge base")
    idx = index.reindex()
    errors = notes["errors"] + pages["errors"] + list(check.get("errors") or [])
    return {"ok": not errors, "patchnotes": notes, "wiki": pages,
            "newer_patchnotes": check.get("new_versions", []), "index_chunks": idx.get("chunks"),
            "errors": errors,
            **({"note": "rerun `python -m poe2mcp.kb bootstrap` to retry the failed items"} if errors else {})}
