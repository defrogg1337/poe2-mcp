"""poe2wiki: crawl (api.php) into data/raw/wiki/*.wikitext and chunk those files for the index.

Raw files keep the wikitext plus a header comment (title, source URL, revision timestamp), the
same format the researchers used, so crawled and hand-fetched pages are indistinguishable.
Budget: source "poe2wiki" (1 request / 3 s); pages are fetched 50 per request.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from poe2mcp import config, ratelimit
from poe2mcp.http import client
from poe2mcp.kb import state
from poe2mcp.kb.model import (CHARS_PER_TOKEN, CHUNK_MAX_TOKENS, CHUNK_MIN_TOKENS, Chunk,
                              PatchCalendar, est_tokens)
from poe2mcp.kb.wikitext import Cleaned, split_sections, wikitext_to_text

API_URL = "https://www.poe2wiki.net/api.php"
PAGE_URL = "https://www.poe2wiki.net/wiki/"
SOURCE = "poe2wiki"
_BATCH = 50
_SKIP_SECTIONS = {"references", "see also", "gallery", "external links", "navigation", "notes"}


def raw_dir() -> Path:
    return config.RAW_DIR / "wiki"


def page_filename(title: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", title.replace(" ", "_")) + ".wikitext"


# --- raw files ------------------------------------------------------------------------------

_HDR = re.compile(r"\A\s*<!--(.*?)-->", re.S)


def read_raw(path: Path) -> dict:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    meta: dict[str, str] = {}
    m = _HDR.match(text)
    if m:
        for ln in m.group(1).splitlines():
            k, sep, v = ln.strip().partition(":")
            if sep and k.strip() in ("title", "source", "revision_timestamp", "fetched", "category"):
                meta[k.strip()] = v.strip()
        text = text[m.end():]
    title = meta.get("title") or path.stem.replace("_", " ")
    return {"title": title, "url": meta.get("source") or PAGE_URL + quote(title.replace(" ", "_")),
            "rev_timestamp": meta.get("revision_timestamp", ""), "category": meta.get("category", ""),
            "fetched": meta.get("fetched", ""), "wikitext": text}


def write_raw(title: str, wikitext: str, rev_ts: str, category: str = "", directory: Path | None = None) -> Path:
    d = directory or raw_dir()
    d.mkdir(parents=True, exist_ok=True)
    head = (f"<!-- title: {title}\n     source: {PAGE_URL}{quote(title.replace(' ', '_'))}\n"
            f"     revision_timestamp: {rev_ts}\n     fetched: {datetime.now(UTC).date().isoformat()}\n"
            f"     category: {category} -->\n")
    p = d / page_filename(title)
    p.write_text(head + wikitext, encoding="utf-8")
    return p


# --- chunking -------------------------------------------------------------------------------

def _units(page: dict) -> list[dict]:
    out = []
    for sec in split_sections(page["wikitext"]):
        if sec.path and sec.path[-1].strip().lower() in _SKIP_SECTIONS:
            continue
        c = wikitext_to_text(sec.raw, Cleaned(""))
        # Empty sections, and intros of Cargo query tables ("The following skills are ...:").
        if len(c.text) < 40 or (len(c.text) < 160 and c.text.rstrip().endswith(":")):
            continue
        out.append({"path": sec.path, "text": c.text, "links": c.links, "refs": c.refs,
                    "update": c.needs_update})
    return out


def _split_long(text: str, limit_chars: int) -> list[str]:
    if len(text) <= limit_chars:
        return [text]
    parts, cur = [], ""
    for para in re.split(r"\n(?=\S)|\n\n", text):
        if cur and len(cur) + len(para) + 1 > limit_chars:
            parts.append(cur)
            cur = ""
        while len(para) > limit_chars:            # one huge paragraph/table: hard cut on lines
            cut = para.rfind("\n", 0, limit_chars)
            cut = cut if cut > limit_chars // 3 else limit_chars
            parts.append((cur + "\n" + para[:cut]).strip() if cur else para[:cut])
            cur, para = "", para[cut:].lstrip()
        cur = f"{cur}\n{para}" if cur else para
    if cur.strip():
        parts.append(cur)
    return parts


def chunk_page(page: dict, calendar: PatchCalendar | None = None, doc: str = "") -> list[Chunk]:
    """Sections -> chunks of ~300-800 tokens with breadcrumb "Page > Section > Sub".

    Small sibling subsections are merged (keeping their headings in the text) so a chunk is a
    useful answer on its own; big sections are split on paragraph boundaries.
    """
    title = page["title"]
    groups: list[dict] = []
    for u in _units(page):
        top = u["path"][:1]
        g = groups[-1] if groups else None
        if (g and est_tokens(g["text"]) < CHUNK_MIN_TOKENS
                and est_tokens(g["text"]) + est_tokens(u["text"]) <= CHUNK_MAX_TOKENS):
            sub = " > ".join(u["path"]) or "Overview"
            g["text"] += f"\n\n## {sub}\n{u['text']}"
            g["links"] += [x for x in u["links"] if x not in g["links"]]
            g["refs"] += [x for x in u["refs"] if x not in g["refs"]]
            g["update"] |= u["update"]
            if top not in g["tops"]:
                g["tops"].append(top)
            g["merged"] = True
        else:
            groups.append({"tops": [top], "path": u["path"], "text": u["text"], "links": list(u["links"]),
                           "refs": list(u["refs"]), "update": u["update"], "merged": False})
    patch = calendar.patch_at(page["rev_timestamp"]) if calendar else ""
    is_version_page = title.lower().startswith("version ")
    chunks: list[Chunk] = []
    for gi, g in enumerate(groups):
        if not g["merged"]:
            path = g["path"]
        elif len(g["tops"]) == 1:
            path = g["tops"][0]
        else:                                     # small sibling sections merged into one chunk
            path = [" + ".join(t[0] if t else "Overview" for t in g["tops"])]
        crumb = " > ".join([title, *path])
        first = g["path"] if g["path"] else []
        anchor = "#" + quote(first[-1].replace(" ", "_")) if first else ""
        for pi, part in enumerate(_split_long(g["text"], CHUNK_MAX_TOKENS * CHARS_PER_TOKEN)):
            extra = {"breadcrumb": crumb}
            if g["refs"]:
                extra["refs"] = g["refs"][:8]
                dev = [r for r in g["refs"] if "pathofexile.com/forum" in r or "_GGG" in r]
                if dev:
                    extra["dev_refs"] = dev[:5]
            if g["update"]:
                extra["needs_update"] = True
            chunks.append(Chunk(
                id=f"wiki:{title}:{gi}.{pi}", source_kind="wiki", title=title,
                section=" > ".join(path) or "Overview", text=part, url=page["url"] + anchor,
                patch=patch, confidence="unverified" if g["update"] else "likely",
                rev_timestamp=page["rev_timestamp"], category="patch" if is_version_page else "mechanic",
                tags=[t.strip().lower() for t in re.split(r"[;,]", page.get("category", "").replace("Category:", "")) if t.strip()],
                entities=[title, *g["links"][:20]], doc=doc, extra=extra,
            ))
    return chunks


def load_chunks(directory: Path | None = None, calendar: PatchCalendar | None = None) -> tuple[list[Chunk], list[dict]]:
    d = directory or raw_dir()
    chunks: list[Chunk] = []
    errors: list[dict] = []
    if not d.exists():
        return chunks, errors
    for p in sorted(d.glob("*.wikitext")):
        try:
            chunks.extend(chunk_page(read_raw(p), calendar, doc=f"raw/wiki/{p.name}"))
        except Exception as e:  # noqa: BLE001 — one odd page must not stop the index
            errors.append({"file": f"raw/wiki/{p.name}", "id": None, "reason": f"wiki parse failed: {e}"})
    return chunks, errors


# --- network --------------------------------------------------------------------------------

async def _api(params: dict, cache_ttl: float | None = -1.0,
               max_wait: float | None = ratelimit.BATCH_MAX_WAIT_S) -> dict:
    """One wiki API request. Every caller here is a crawl (page batches, category members,
    recent changes, version table), so it paces on the wiki budget (batch wait) instead of
    failing after the interactive 30 s; pass max_wait=ratelimit.DEFAULT_MAX_WAIT_S for a
    one-off interactive lookup."""
    p = {"format": "json", "formatversion": "2", **params}
    res = await client().get(SOURCE, API_URL, params=p, cache_ttl=cache_ttl, max_wait=max_wait)
    return res.json()


async def fetch_pages(titles: list[str], directory: Path | None = None,
                      category: str = "") -> dict:
    """Fetch wikitext of `titles` (50 per request) and write raw files. Skips pages whose stored
    revision is already current, so repeated crawls do not rewrite identical files."""
    d = directory or raw_dir()
    written, unchanged, missing = [], [], []
    for i in range(0, len(titles), _BATCH):
        batch = titles[i:i + _BATCH]
        data = await _api({"action": "query", "prop": "revisions", "rvprop": "content|timestamp",
                           "rvslots": "main", "titles": "|".join(batch), "redirects": "1"}, cache_ttl=0)
        for page in data.get("query", {}).get("pages", []):
            if page.get("missing") or not page.get("revisions"):
                missing.append(page.get("title"))
                continue
            rev = page["revisions"][0]
            content = rev.get("slots", {}).get("main", {}).get("content", "")
            ts = rev.get("timestamp", "")
            p = d / page_filename(page["title"])
            if p.exists() and read_raw(p)["rev_timestamp"] >= ts:
                unchanged.append(page["title"])
                continue
            write_raw(page["title"], content, ts, category, d)
            written.append(page["title"])
    return {"written": written, "unchanged": unchanged, "missing": missing}


async def category_members(category: str = "Category:Game_mechanics", limit: int = 500) -> list[str]:
    titles: list[str] = []
    cont: dict = {}
    while len(titles) < limit:
        data = await _api({"action": "query", "list": "categorymembers", "cmtitle": category,
                           "cmnamespace": "0", "cmlimit": str(min(500, limit)), **cont})
        titles += [m["title"] for m in data.get("query", {}).get("categorymembers", [])]
        cont = data.get("continue") or {}
        if not cont:
            break
    return titles[:limit]


async def crawl_category(category: str = "Category:Game_mechanics", limit: int = 500,
                         directory: Path | None = None) -> dict:
    """All articles of a category -> raw files. Cost: 1 list request + ceil(n/50) page requests."""
    titles = await category_members(category, limit)
    res = await fetch_pages(titles, directory, category)
    # Not "wiki_last_crawl": that is crawl_incremental's watermark for ALL tracked pages, and a
    # one-category crawl must not hide earlier edits to pages of other categories.
    state.put("wiki_last_category_crawl", {"category": category,
                                           "at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")})
    return {"category": category, "members": len(titles), **{k: len(v) for k, v in res.items()},
            "written_titles": res["written"][:50]}


async def crawl_incremental(directory: Path | None = None, include_new: bool = False) -> dict:
    """Refetch pages changed on the wiki since the last crawl (recentchanges).

    Only pages we already track are refetched unless include_new=True; the first run starts from
    the OLDEST fetch date among the raw files (any edit after a page was fetched is caught),
    falling back to the oldest revision timestamp.
    """
    d = directory or raw_dir()
    raws = [(p, read_raw(p)) for p in d.glob("*.wikitext")] if d.exists() else []
    tracked = {r["title"]: p for p, r in raws}
    first = min((f"{r['fetched'][:10]}T00:00:00Z" for _, r in raws if re.match(r"\d{4}-\d{2}-\d{2}", r["fetched"])),
                default="") or min((r["rev_timestamp"] for _, r in raws if r["rev_timestamp"]), default="")
    since = state.get("wiki_last_crawl") or first or "2024-12-01T00:00:00Z"
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    changed: list[str] = []
    cont: dict = {}
    while True:
        data = await _api({"action": "query", "list": "recentchanges", "rcstart": since, "rcend": now,
                           "rcdir": "newer", "rcnamespace": "0", "rctype": "edit|new",
                           "rcprop": "title|timestamp", "rclimit": "500", **cont}, cache_ttl=0)
        for rc in data.get("query", {}).get("recentchanges", []):
            if rc["title"] not in changed:
                changed.append(rc["title"])
        cont = data.get("continue") or {}
        if not cont:
            break
    wanted = [t for t in changed if include_new or t in tracked]
    res = await fetch_pages(wanted, d) if wanted else {"written": [], "unchanged": [], "missing": []}
    state.put("wiki_last_crawl", now)
    return {"since": since, "changed_on_wiki": len(changed), "refetched": len(wanted),
            "written": res["written"][:50], "missing": res["missing"][:20]}


async def fetch_versions() -> list[dict]:
    """Cargo `versions` table (version, release_date): patch release calendar from the wiki."""
    data = await _api({"action": "cargoquery", "tables": "versions", "fields": "version,release_date",
                       "limit": "500"})
    out = [{"version": r["title"].get("version"), "release_date": r["title"].get("release date")
            or r["title"].get("release_date")} for r in data.get("cargoquery", [])]
    out = [r for r in out if r["version"] and r["release_date"]]
    state.put("wiki_versions", out)
    return out
