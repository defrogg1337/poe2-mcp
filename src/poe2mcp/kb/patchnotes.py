"""Official patch notes: forum discovery, thread parsing, raw .md files, chunking.

Patch notes are the highest-authority source after dev posts, and the only one that is current
on patch day, so they are a first-class, self-updating source (see kb.watch).

Forum markup (checked 2026-12-08 on pathofexile.com):
  * thread list: table.viewForumTable > tr > td.thread: div.title > a[href=/forum/view-thread/ID]
    (title), div.postBy span.post_date (", Nov 6, 2026, 4:32:07 AM"); pages at /page/N.
  * thread: h1.layoutBoxTitle = title; table.forumPostListTable > tr (tr.staff for GGG posts);
    first post body in td.content-container > div.content (h3/ul/li/strong/br, spoilers);
    td.post_info: div.post_anchor#p<postid>, span.post_date.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from bs4 import BeautifulSoup, NavigableString, Tag

from poe2mcp import config
from poe2mcp.http import client
from poe2mcp.kb.model import Chunk, PatchCalendar, est_tokens, version_tuple

SITE = "https://www.pathofexile.com"
SOURCE, POLICY = "ggg-site", "forum"

# Forums scanned for patch-note threads. Extend here when GGG opens new (non-Early-Access)
# sections for 1.0. `poe2_only` forums are shared with PoE1, so their threads must be
# recognisably PoE2 (version < 3 or "Path of Exile 2" in the title) to be ingested.
# `list_ttl`: how long a forum's thread list is reused from the HTTP cache. The forum budget is
# 1 request / 3 s, so listing all four forums cold costs ~10 s; GGG posts PoE2 patch notes in
# the patch-notes forums, while the two announcement forums (shared with PoE1, mostly news) only
# matter as a fallback and are re-listed at most every 6 hours (the auto-check interval).
FORUMS: tuple[dict, ...] = (
    {"id": "2212", "name": "Early Access Patch Notes", "poe2_only": False, "list_ttl": 600},
    {"id": "patch-notes", "name": "Patch Notes", "poe2_only": True, "list_ttl": 600},
    {"id": "2211", "name": "Early Access Announcements", "poe2_only": False, "list_ttl": 6 * 3600},
    {"id": "news", "name": "Announcements", "poe2_only": True, "list_ttl": 6 * 3600},
)

# pathofexile2.com: GGG's PoE2 site; patch notes are posted there since 1.0 (see the poe2site
# section below). The forum thread for 1.0.0 is only a pointer to it.
SITE2 = "https://pathofexile2.com"
SOURCE2 = "poe2site"
_POE2_URL = re.compile(r"^https?://(?:www\.)?pathofexile2\.com/", re.I)
_POE2_URL_ANY = re.compile(r"https?://(?:www\.)?pathofexile2\.com/[^\s)\]\"'<>]*", re.I)
_SITE_POST = re.compile(r"/community/post/(\d+)", re.I)

_PATCH_TITLE = re.compile(r"patch notes|content update|hotfix|\brestart\b|\d+\.\d+\.\d+", re.I)
_VER = r"(\d+\.\d+\.\d+[a-z]?)"


@dataclass
class ThreadRef:
    id: str
    title: str
    forum: str
    posted: str = ""           # ISO when parseable
    version: str | None = None

    @property
    def url(self) -> str:
        return f"{SITE}/forum/view-thread/{self.id}"


# --- titles & versions ----------------------------------------------------------------------

def is_patch_title(title: str) -> bool:
    return bool(_PATCH_TITLE.search(title or ""))


def parse_version(title: str, body: str | None = None) -> str | None:
    """Version key from a thread title, falling back to the post body.

    "0.5.5f Patch Notes" -> "0.5.5f";  "0.5.5 Hotfix 10" -> "0.5.5-hotfix10";
    "0.5.5f Hotfix" -> "0.5.5f-hotfix";  "0.5.5h Restart" -> "0.5.5h-restart";
    "Path of Exile 2: 1.0.0 Content Update Patch Notes" -> "1.0.0";  "1.0 Patch Notes" -> "1.0.0";
    "Hotfix 3" -> None (no version anywhere) or "<body version>-hotfix3".
    Names match the files researchers already saved in data/raw/patchnotes/.
    """
    t = title or ""
    m = re.search(r"(?<![\d.])" + _VER + r"(?![\d.])", t)
    ver = m.group(1).lower() if m else None
    if ver is None:
        m2 = re.search(r"(?<![\d.])(\d+\.\d+)(?![\d.])", t)
        if m2 and re.search(r"patch notes|content update|hotfix", t, re.I):
            ver = m2.group(1) + ".0"
    if ver is None and body:
        m3 = (re.search(r"content update\s+" + _VER, body, re.I)
              or re.search(r"patch\s+" + _VER, body, re.I))
        if m3:
            ver = m3.group(1).lower()
    if ver is None or (version_tuple(ver) or (9,))[0] >= 3:     # 3.x = PoE1
        return None
    hf = re.search(r"\bhotfix\s*#?\s*(\d*)", t, re.I)
    if hf:
        return f"{ver}-hotfix{hf.group(1)}"
    if re.search(r"\brestart\b", t, re.I):
        return f"{ver}-restart"
    if re.search(r"\bmaintenance\b", t, re.I):
        return f"{ver}-maintenance"
    return ver


def parse_forum_date(s: str) -> str:
    s = re.sub(r"^[\s,]+", "", s or "").strip()
    for fmt in ("%b %d, %Y, %I:%M:%S %p", "%b %d, %Y, %I:%M %p", "%b %d, %Y"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue
    m = re.search(r"\d{4}-\d{2}-\d{2}", s)
    return f"{m.group(0)}T00:00:00Z" if m else ""


# --- forum HTML -----------------------------------------------------------------------------

def _soup(html: str | bytes) -> BeautifulSoup:
    if isinstance(html, bytes):
        try:
            html = html.decode("utf-8")
        except UnicodeDecodeError:
            html = html.decode("cp1252", errors="replace")
    return BeautifulSoup(html, "html.parser")


def parse_forum_list(html: str | bytes, forum: dict | None = None) -> list[ThreadRef]:
    """Patch-relevant threads of one forum page (sticky and normal rows alike)."""
    forum = forum or FORUMS[0]
    out: list[ThreadRef] = []
    for td in _soup(html).select("table.viewForumTable td.thread"):
        a = td.select_one("div.title a[href]")
        if not a:
            continue
        m = re.search(r"/forum/view-thread/(\d+)", a["href"])
        title = a.get_text(" ", strip=True)
        if not m or not is_patch_title(title):
            continue
        ver = parse_version(title)
        if forum.get("poe2_only") and ver is None and not re.search(r"path of exile 2|poe ?2", title, re.I):
            continue
        dt = td.select_one("div.postBy span.post_date")
        out.append(ThreadRef(m.group(1), title, forum["id"], parse_forum_date(dt.get_text() if dt else ""), ver))
    return out


def _md(node, depth: int = 0) -> str:
    """Forum post HTML -> markdown that keeps headings, bullet nesting and bold item names."""
    if isinstance(node, NavigableString):
        return re.sub(r"\s+", " ", str(node))
    if not isinstance(node, Tag):
        return ""
    name = node.name
    if name in ("script", "style", "img", "iframe", "video"):
        return ""
    if name == "br":
        return "\n"
    inner = "".join(_md(c, depth) for c in node.children)
    if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
        # Keep the level: chunking nests "### Oracle" under "## Ascendancy Changes".
        return f"\n\n{'#' * int(name[1])} {inner.strip()}\n\n"
    if name == "a" and _POE2_URL.match(node.get("href") or ""):
        # Links to the new PoE2 site are kept: a forum post that only points there is detected
        # by them (see pointer_target), and the saved file records where the notes moved.
        return f"[{inner.strip()}]({node['href']})"
    if name in ("strong", "b"):
        s = inner.strip()
        return f"**{s}**" if s else ""
    if name in ("ul", "ol"):
        items = []
        for li in node.find_all("li", recursive=False):
            parts = []
            for c in li.children:
                if isinstance(c, Tag) and c.name in ("ul", "ol"):
                    parts.append("\n" + _md(c, depth + 1).rstrip())
                else:
                    parts.append(_md(c, depth + 1))
            text = re.sub(r"[ \t]+", " ", "".join(parts)).strip()
            if text:
                items.append("  " * depth + "- " + text)
        return "\n" + "\n".join(items) + "\n"
    if name == "tr":
        return " | ".join(c.get_text(" ", strip=True) for c in node.find_all(["td", "th"])) + "\n"
    if name in ("p", "div", "table", "blockquote"):
        return f"\n{inner}\n"
    return inner


def parse_thread(html: str | bytes) -> dict:
    """First post of a thread -> {title, posted, post_id, markdown}."""
    s = _soup(html)
    h1 = s.select_one("h1.layoutBoxTitle") or s.find("h1")
    title = h1.get_text(" ", strip=True) if h1 else ""
    table = s.select_one("table.forumPostListTable")
    row = None
    if table:
        row = table.select_one("tr.staff") or table.find("tr")
    if row is None:
        raise ValueError("no post found (forum markup changed?)")
    content = row.select_one("div.content")
    md = _md(content) if content else ""
    md = re.sub(r"[ \t]+\n", "\n", md)
    md = re.sub(r"\n{3,}", "\n\n", md).strip()
    anchor = row.select_one("div.post_anchor[id]")
    date = row.select_one("td.post_info span.post_date") or row.select_one("span.post_date")
    raw_date = date.get_text(" ", strip=True) if date else ""
    links = [a["href"] for a in content.select("a[href]")] if content else []
    return {"title": title, "posted_raw": raw_date, "posted": parse_forum_date(raw_date),
            "post_id": anchor["id"] if anchor else "", "markdown": md, "links": links}


# --- network --------------------------------------------------------------------------------

async def list_threads(pages: int = 1, forums: tuple[dict, ...] = FORUMS) -> list[ThreadRef]:
    """Patch-note threads from the first `pages` pages of each forum (1 request per page)."""
    out: list[ThreadRef] = []
    seen: set[str] = set()
    for f in forums:
        for n in range(1, pages + 1):
            url = f"{SITE}/forum/view-forum/{f['id']}" + (f"/page/{n}" if n > 1 else "")
            res = await client().get(SOURCE, url, policy=POLICY, cache_ttl=f.get("list_ttl", 600),
                                     raise_for_status=False)
            if res.status >= 400:
                break                    # forum id does not exist (yet) — not an error
            for t in parse_forum_list(res.content, f):
                if t.id not in seen:
                    seen.add(t.id)
                    out.append(t)
    return out


def raw_dir() -> Path:
    return config.RAW_DIR / "patchnotes"


def render_md(key: str, thread_id: str, parsed: dict, forum_name: str = "") -> str:
    url = f"{SITE}/forum/view-thread/{thread_id}" + (f"#{parsed['post_id']}" if parsed.get("post_id") else "")
    return (f"# Path of Exile 2 patch notes {key}\n\n- Version: {key}\n- Source URL: {url}\n"
            f"- Source: official pathofexile.com forum ({forum_name or 'forum'}), parsed by poe2mcp\n"
            f"- Retrieved: {datetime.now(UTC).date().isoformat()}\n"
            f"Thread title: {parsed['title']}\nPost date (as shown): {parsed['posted_raw']}\n"
            f"Post date (ISO): {parsed['posted']}\n\n---\n\n{parsed['markdown']}\n")


def _bullets(text: str) -> set[str]:
    out = set()
    for ln in text.splitlines():
        s = re.sub(r"[*_`#>\s-]+", " ", ln).strip().lower()
        if len(s) > 15:
            out.add(s)
    return out


def is_substantial(markdown: str) -> bool:
    """>= 3 bullets or >= 1500 chars. Not a gate for saving notes any more (a one-bullet hotfix is
    notes: see has_change_content); kept for callers that size a post."""
    body = markdown or ""
    bullets = sum(1 for ln in body.splitlines() if re.match(r"\s*[-*•]\s+\S", ln))
    return bullets >= 3 or len(body.strip()) >= 1500


_LINK = re.compile(r"\[[^\]]*\]\([^)]*\)|https?://\S+|\b(?:www\.)?pathofexile2?\.com/\S*", re.I)


def has_change_content(markdown: str) -> bool:
    """Patch-note content, however short: one bullet with words besides a link ("- Fixed an
    instance crash." is a whole 0.5.5 hotfix), or a long body. A pointer post ("We've posted the
    notes on the new forum!" + link) has neither."""
    body = markdown or ""
    for ln in body.splitlines():
        m = re.match(r"\s*[-*•]\s+(.*\S)", ln)
        if m and re.search(r"[A-Za-z]{3,}", _LINK.sub(" ", m.group(1))):
            return True
    return len(body.strip()) >= 1500


def pointer_target(markdown: str, links: list[str] | None = None) -> str | None:
    """URL of the real notes when a post only points to them ("We've just posted the 1.0.0
    patch notes on the new Path of Exile 2 Patch Notes Forum!" + a pathofexile2.com link).
    Such a post must never be saved/indexed as the notes themselves."""
    if has_change_content(markdown):
        return None
    urls = [u for u in (links or []) if _POE2_URL.match(u)]
    urls += [m.group(0) for m in _POE2_URL_ANY.finditer(markdown or "")]
    urls = list(dict.fromkeys(u.rstrip(".,)") for u in urls))
    if not urls:
        return None
    return next((u for u in urls if _SITE_POST.search(u)), urls[0])


def save_thread_md(key: str, md: str, directory: Path | None = None, alt_suffix: str = "forum") -> dict:
    """Write without clobbering researcher files: an existing `<key>.md` with the same facts is
    left alone; if it differs, our copy goes to `<key>.<alt_suffix>.md` (the index prefers it:
    `.official.md` = pathofexile2.com post, `.forum.md` = pathofexile.com forum thread)."""
    d = directory or raw_dir()
    d.mkdir(parents=True, exist_ok=True)
    body = md.split("\n---\n", 1)[-1]
    main = d / f"{key}.md"
    alt = d / f"{key}.{alt_suffix}.md"
    if not main.exists():
        main.write_text(md, encoding="utf-8", newline="\n")
        return {"path": main.name, "written": True, "reason": "new"}
    existing = main.read_text(encoding="utf-8-sig", errors="replace")
    ours = _bullets(body)
    if ours and ours <= _bullets(existing) and "UNOFFICIAL" not in existing.split("\n---\n", 1)[0]:
        return {"path": main.name, "written": False, "reason": "same content already saved"}
    if alt.exists() and _bullets(alt.read_text(encoding="utf-8", errors="replace").split("\n---\n", 1)[-1]) == ours:
        return {"path": alt.name, "written": False, "reason": "same content already saved"}
    alt.write_text(md, encoding="utf-8", newline="\n")
    return {"path": alt.name, "written": True, "reason": "differs from existing file"}


async def fetch_thread(thread_id: str, title_hint: str = "", forum_name: str = "",
                       directory: Path | None = None, key: str | None = None) -> dict:
    """Fetch, parse and save one thread. Returns {version, path, written, title, posted, official}.

    `key` names the file when the caller knows it (kb bootstrap re-fetching a listed thread whose
    title carries no version, e.g. the 0.5.5 "Forbidden Rites" announcement, which must not land on
    the 0.5.5 notes' file name); otherwise it comes from the title/body.
    A thread that only points to pathofexile2.com (GGG's new PoE2 patch-notes forum, used since
    1.0) is not saved: the result carries `pointer` = the URL of the real notes, which the caller
    fetches with fetch_site_post."""
    res = await client().get(SOURCE, f"{SITE}/forum/view-thread/{thread_id}", policy=POLICY, cache_ttl=0)
    parsed = parse_thread(res.content)
    title = parsed["title"] or title_hint
    key = key or parse_version(title, parsed["markdown"][:3000]) or f"thread-{thread_id}"
    base = {"version": key, "thread_id": thread_id, "title": title, "posted": parsed["posted"]}
    target = pointer_target(parsed["markdown"], parsed.get("links"))
    if target:
        return {**base, "path": None, "written": False, "pointer": target,
                "reason": f"pointer post: the notes are at {target}"}
    saved = save_thread_md(key, render_md(key, thread_id, parsed, forum_name), directory)
    return {**base, **saved}


# --- pathofexile2.com ("poe2site") ----------------------------------------------------------
#
# Checked 2026-12-08. The site is a client-rendered Vue app: every HTML page (also
# /community/post/{id}) is the same JS shell. The app reads plain JSON:
#   GET /internal-api/community/posts/{id}
#       {"data": {id, title, type ("patch_notes" | "text" …), createTime (ISO +00:00), locale,
#                 author {name, staff}, tags [{id: "patch-notes", title}], commentCount,
#                 content: ProseMirror/TipTap doc {type: "doc", content: [heading{attrs.level},
#                 paragraph, bulletList > listItem > paragraph, spoiler, image, hardBreak …];
#                 text nodes carry marks bold/italic/link}}}
#   GET /internal-api/community/posts?tags[]=patch-notes&sort=new
#       {"data": [<same post objects, content included>], "meta": {"pagination": {count, total,
#        currentPage, perPage (20), totalPages}}}  — `tag=` is ignored (returns every post).
#   GET /internal-api/content/community: tag/category config ("patch-notes", "announcement" …).
# Human URLs: /community/post/{id}, feeds /community/{tag}/{top|new}.
SITE2_API = f"{SITE2}/internal-api/community/posts"
SITE2_TAG = "patch-notes"
SITE2_LIST_TTL = 600


class SiteUnsupported(RuntimeError):
    """A pathofexile2.com URL that is not a community post, or a response that is not post JSON."""


class SitePointer(SiteUnsupported):
    """A pathofexile2.com post with no change content that links to another post (the notes)."""

    def __init__(self, post_id: str, target: str):
        super().__init__(f"pathofexile2.com post {post_id} only points to {target}")
        self.target = target


def site_post_id(url: str) -> str:
    m = _SITE_POST.search(url or "") if _POE2_URL.match(url or "") else None
    return m.group(1) if m else ""


def site_post_url(post_id: str | int) -> str:
    return f"{SITE2}/community/post/{post_id}"


def _pm_inline(nodes: list) -> str:
    out = []
    for n in nodes or []:
        t = n.get("type")
        if t == "text":
            s = n.get("text", "")
            marks = {m.get("type") for m in n.get("marks") or []}
            core = s.strip()
            if core and "bold" in marks:
                s = s.replace(core, f"**{core}**", 1)
            elif core and "italic" in marks:
                s = s.replace(core, f"*{core}*", 1)
            out.append(s)
        elif t == "hardBreak":
            out.append("\n")
        elif t == "image":
            continue
        else:
            out.append(_pm_inline(n.get("content")))
    return "".join(out)


def _pm_blocks(nodes: list, depth: int = 0) -> list[str]:
    """ProseMirror doc nodes -> markdown lines (headings keep their level, lists nest)."""
    lines: list[str] = []
    for n in nodes or []:
        t = n.get("type")
        if t == "heading":
            level = int((n.get("attrs") or {}).get("level") or 2)
            text = re.sub(r"\*\*", "", _pm_inline(n.get("content"))).strip()
            if text:
                lines += ["", f"{'#' * level} {text}", ""]
        elif t == "paragraph":
            text = re.sub(r"[ \t]+", " ", _pm_inline(n.get("content"))).strip()
            if text:
                lines += [text, ""]
        elif t in ("bulletList", "orderedList"):
            for li in n.get("content") or []:
                head, rest = [], []
                for c in li.get("content") or []:
                    if c.get("type") in ("bulletList", "orderedList"):
                        rest += _pm_blocks([c], depth + 1)
                    else:
                        head.append(" ".join(x for x in _pm_blocks([c], depth + 1) if x.strip()))
                text = re.sub(r"\s+", " ", " ".join(head)).strip()
                if text:
                    lines.append("  " * depth + "- " + text)
                lines += [x for x in rest if x.strip()]
            if depth == 0:
                lines.append("")
        elif t == "image":
            continue
        else:                                   # doc, spoiler, blockquote, unknown wrappers
            lines += _pm_blocks(n.get("content"), depth)
    return lines


def parse_site_json(data: dict) -> dict:
    """One post object (the `data` of /internal-api/community/posts/{id}, or a listing item)
    -> {id, title, type, posted, posted_raw, markdown, tags, staff}."""
    if not isinstance(data, dict) or "content" not in data or "id" not in data:
        raise SiteUnsupported("not a pathofexile2.com community post object")
    md = "\n".join(_pm_blocks([data.get("content") or {}]))
    md = re.sub(r"\n{3,}", "\n\n", md).strip()
    raw = str(data.get("createTime") or "")
    posted = re.sub(r"\.\d+", "", raw).replace("+00:00", "Z") if raw else ""
    return {"id": str(data["id"]), "title": str(data.get("title") or ""), "type": data.get("type"),
            "posted": posted, "posted_raw": raw, "markdown": md,
            "tags": [t.get("id") for t in data.get("tags") or []],
            "staff": bool((data.get("author") or {}).get("staff")),
            "links": _pm_links(data.get("content") or {})}


def _pm_links(node) -> list[str]:
    """hrefs of link marks anywhere in a ProseMirror doc (the markdown keeps only link text)."""
    out: list[str] = []
    if isinstance(node, dict):
        for m in node.get("marks") or []:
            href = (m.get("attrs") or {}).get("href") if m.get("type") == "link" else None
            if href and href not in out:
                out.append(href)
        for c in node.get("content") or []:
            out += [h for h in _pm_links(c) if h not in out]
    return out


def is_site_patch_post(p: dict) -> bool:
    """A staff post tagged patch notes (the listing filter is server-side; never trust it alone)."""
    return p["staff"] and (p["type"] == "patch_notes" or SITE2_TAG in p["tags"])


def render_site_md(key: str, parsed: dict) -> str:
    return (f"# Path of Exile 2 patch notes {key}\n\n- Version: {key}\n"
            f"- Source URL: {site_post_url(parsed['id'])}\n"
            f"- Source: official pathofexile2.com patch notes forum (post {parsed['id']}, "
            f"{SITE2_API}/{parsed['id']}), parsed by poe2mcp\n"
            f"- Retrieved: {datetime.now(UTC).date().isoformat()}\n"
            f"Thread title: {parsed['title']}\nPost date (as shown): {parsed['posted_raw']}\n"
            f"Post date (ISO): {parsed['posted']}\n\n---\n\n{parsed['markdown']}\n")


def site_pointer_target(parsed: dict) -> str | None:
    """Another post (pathofexile2.com post or forum thread) a post points to while carrying no
    change content itself ("the notes are here"); None for real notes, however short."""
    if has_change_content(parsed["markdown"]):
        return None
    own = site_post_url(parsed["id"])
    urls = [u for u in [*(parsed.get("links") or []), *_POE2_URL_ANY.findall(parsed["markdown"] or "")]
            if (_SITE_POST.search(u) and _POE2_URL.match(u) and site_post_id(u) != parsed["id"])
            or re.search(r"pathofexile\.com/forum/view-thread/\d+", u)]
    return next((u.rstrip(".,)") for u in urls if u.rstrip(".,)") != own), None)


def _file_post_id(path: Path) -> str:
    """pathofexile2.com post id recorded in a saved file's header ("" if none)."""
    try:
        with path.open(encoding="utf-8-sig", errors="replace") as f:
            head = f.read(1500).split("\n---\n", 1)[0]
    except OSError:
        return ""
    m = re.search(r"^- Source URL:\s*(\S+)", head, re.M)
    return site_post_id(m.group(1)) if m else ""


def _site_file(d: Path, key: str, post_id: str) -> Path:
    """The file of one post. Its own earlier file wins (whatever its name); else
    `<key>.official.md`; if that belongs to another post (two posts can carry the same version:
    "1.0.0 Patch Notes" and "1.0.0 Patch Notes Update"), `<key>.p<id>.official.md`. A file of
    another post is never overwritten."""
    for p in sorted(d.glob(f"{key}*.md")) + sorted(d.glob("*.md")):
        if _file_post_id(p) == post_id:
            return p
    main = d / f"{key}.official.md"
    return main if not main.exists() else d / f"{key}.p{post_id}.official.md"


# An edit that leaves less than this share of the saved text is not taken (a truncated response
# or a cut-down repost must not replace the full notes; the bigger copy stays).
_MIN_EDIT_SHARE = 0.5


def save_site_post(parsed: dict, directory: Path | None = None) -> dict:
    """Save a parsed post as `<version>.official.md` (`<version>.p<id>.official.md` when another
    post already owns that name; a researcher/mirror `<version>.md` is never touched — the index
    prefers ours). Short hotfix posts (one bullet) are notes too. An edited post rewrites its own
    file when its bullets changed, unless the new text is much smaller than the saved one.
    Raises SitePointer for a post that only links to other notes, SiteUnsupported for an empty one."""
    md = parsed["markdown"] or ""
    target = site_pointer_target(parsed)
    if target:
        raise SitePointer(parsed["id"], target)
    if not re.search(r"[A-Za-z]{3,}", md):
        raise SiteUnsupported(f"pathofexile2.com post {parsed['id']} has no text")
    key = parse_version(parsed["title"], md[:3000]) or f"post-{parsed['id']}"
    d = directory or raw_dir()
    d.mkdir(parents=True, exist_ok=True)
    path = _site_file(d, key, parsed["id"])
    base = {"version": key, "title": parsed["title"], "posted": parsed["posted"],
            "url": site_post_url(parsed["id"]), "post_id": parsed["id"], "path": path.name}
    existed = path.exists()
    if existed:
        old = path.read_text(encoding="utf-8-sig", errors="replace").split("\n---\n", 1)[-1]
        if _bullets(old) == _bullets(md):
            return {**base, "written": False, "reason": "same content already saved"}
        if len(md.strip()) < _MIN_EDIT_SHARE * len(old.strip()):
            return {**base, "written": False,
                    "reason": f"kept the saved copy: the post is now much smaller ({len(md)} vs {len(old)} chars)"}
    path.write_text(render_site_md(key, parsed), encoding="utf-8", newline="\n")
    return {**base, "written": True, "reason": "updated" if existed else "new"}


# Listing pages read per check when every patch post on a page is new (missed checks, launch
# week): stop at the first page holding a post we already have.
SITE2_MAX_PAGES = 5


async def list_site_posts(pages: int = 1, known: set[str] | None = None) -> list[dict]:
    """Staff patch-note posts on pathofexile2.com, newest first, parsed (the listing carries
    the full post content, so no request per post). 1 request per page, cached 10 min. Reads at
    least `pages` pages and, given the ids already saved (`known`, "p2:<id>"), keeps going while
    a page holds only unknown patch posts (up to SITE2_MAX_PAGES)."""
    out: list[dict] = []
    n = 0
    while True:
        n += 1
        url = f"{SITE2_API}?tags[]={SITE2_TAG}&sort=new" + (f"&page={n}" if n > 1 else "")
        res = await client().get(SOURCE2, url, policy=POLICY, cache_ttl=SITE2_LIST_TTL)
        body = res.json() if hasattr(res, "json") else None
        items = (body or {}).get("data")
        if not isinstance(items, list):
            raise SiteUnsupported("pathofexile2.com post listing: unexpected JSON shape")
        page = [p for p in (parse_site_json(x) for x in items) if is_site_patch_post(p)]
        out += page
        pag = ((body or {}).get("meta") or {}).get("pagination") or {}
        if n >= int(pag.get("totalPages") or 1) or not items:
            break
        if n >= pages and (known is None or not page or any(f"p2:{p['id']}" in known for p in page)
                           or n >= max(pages, SITE2_MAX_PAGES)):
            break
    return out


async def fetch_site_post(url: str, title_hint: str = "", directory: Path | None = None) -> dict:
    """Fetch one pathofexile2.com post (human URL /community/post/{id}) through its JSON API and
    save it (see save_site_post). Raises SiteUnsupported for other pathofexile2.com URLs."""
    pid = site_post_id(url)
    if not pid:
        raise SiteUnsupported(f"not a pathofexile2.com community post URL: {url}")
    res = await client().get(SOURCE2, f"{SITE2_API}/{pid}", policy=POLICY, cache_ttl=0)
    parsed = parse_site_json((res.json() or {}).get("data"))
    if not parsed["title"]:
        parsed["title"] = title_hint
    return save_site_post(parsed, directory)


# --- raw files -> chunks --------------------------------------------------------------------

def read_md(path: Path) -> dict:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    head, sep, body = text.partition("\n---\n")
    if not sep:
        head, body = "", text
    meta = {"file": path.name, "body": body, "unofficial": bool(
        re.search(r"UNOFFICIAL|mirror", head, re.I)
        and not re.search(r"official pathofexile2?\.com", head))}
    m = re.search(r"^- Version:\s*(\S+)", head, re.M)
    meta["version"] = m.group(1) if m else re.sub(r"\.(forum|official)$", "", path.stem)
    m = re.search(r"^- Source URL:\s*(\S+)", head, re.M)
    meta["url"] = m.group(1) if m else ""
    m = re.search(r"view-thread/(\d+)", meta["url"])
    meta["thread_id"] = m.group(1) if m else ""
    m = _SITE_POST.search(meta["url"]) if _POE2_URL.match(meta["url"]) else None
    meta["site_post_id"] = m.group(1) if m else ""
    # A saved pointer post ("the notes are on the new forum" + link) is not patch notes.
    meta["pointer"] = not has_change_content(body) and bool(
        _POE2_URL_ANY.search(body) or re.search(r"patch notes forum|posted .{0,80} on the new", body, re.I))
    m = re.search(r"^- Date[^:\n]*:.*\blaunch\s+(\d{4}-\d{2}-\d{2})", head, re.M | re.I)
    meta["launch"] = f"{m.group(1)}T00:00:00Z" if m else ""
    m = re.search(r"^Thread title:\s*(.+)$", head, re.M)
    meta["thread_title"] = m.group(1).strip() if m else ""
    posted = ""
    for pat in (r"^Post date \(ISO\):\s*(\S+)", r"^Post date \(as shown\):\s*(.+)$", r"^- Date[^:]*:\s*(.+)$"):
        m = re.search(pat, head, re.M)
        if m:
            posted = parse_forum_date(m.group(1)) if "ISO" not in pat else m.group(1)
            if posted:
                break
    meta["posted"] = posted
    return meta


def release_dates(directory: Path | None = None) -> dict[str, datetime]:
    """Version -> first post date, for the patch calendar (wiki revisions -> patch).

    An unofficial mirror's date is the mirror's, not GGG's (the 1.0 mirror says 2026-12-07 while
    0.5.5h was still live), so a mirror only counts with an explicit launch date in its header
    ("- Date (per mirror): …; launch 2026-12-11"); pointer posts never count."""
    out: dict[str, datetime] = {}
    d = directory or raw_dir()
    for p in sorted(d.glob("*.md")) if d.exists() else []:
        meta = read_md(p)
        if meta["pointer"]:
            continue
        when = meta["launch"] if meta["unofficial"] else meta["posted"]
        if when and version_tuple(meta["version"]):
            dt = datetime.fromisoformat(when.replace("Z", "+00:00"))
            v = meta["version"]
            out[v] = min(out.get(v, dt), dt)
    return out


# Forum chrome and inline CSS that researcher dumps of the thread page contain.
_NOISE = re.compile(
    r"^(?:forum index|view staff posts|post reply|last edited by|last bumped on|report forum post|"
    r"quote this post|thanks very much for your support|[\d…. ]+(?:next|prev)?$|"
    r"\.?[\w-]+(?:\s+[\w.-]+)*\s*\{$|[\w-]+\s*:\s*[^:]*;$|\}$)",
    re.I)

# Ascendancy class names (0.1-1.0) — a heading naming one ("### Oracle", "Gemling Legionnaire —
# Advanced Thaumaturgy") is about that ascendancy even without the word "ascendancy".
ASCENDANCIES = ("titan", "warbringer", "smith of kitava", "deadeye", "pathfinder", "infernalist",
                "blood ?mage", "lich", "stormweaver", "chronomancer", "disciple of varashta",
                "witch ?hunter", "gemling legionnaire", "gemling", "tactician", "invoker",
                "acolyte of chayula", "martial artist", "amazon", "ritualist", "oracle", "shaman",
                "spirit ?walker",
                # 1.0 (Duelist, Shadow)
                "knight", "master at arms", "assassin", "infiltrator")

# Heading keywords -> canonical subsystem (used by patch_changes(subsystem=...)). Order matters:
# the first match wins, so specific names come before the generic words they contain
# ("Passive Skill Tree" is passives, not skills; "Gemling" is not a gem; "Ritualist" not Ritual).
SUBSYSTEMS: tuple[tuple[str, str], ...] = (
    ("bugfix", r"bug ?fix"), ("league", r"\bleagues?\b"),
    ("ascendancy", r"ascendan|\b(?:" + "|".join(ASCENDANCIES) + r")\b"),
    ("passives", r"passive|atlas tree"), ("supports", r"\bsupports?\b"),
    ("crafting", r"craft|currency|omen|essence|\brunes?\b|socket|reforg|solvent"),
    ("skills", r"\bskills?\b|\bgems?\b|\bspells?\b"), ("uniques", r"unique"),
    ("items", r"\bitems?\b|equipment|base type|weapon|armour|flask|charm|jewel"),
    ("endgame", r"endgame|atlas|\bmaps?\b|waystone|pinnacle|tablet|precursor|fortress"),
    ("league", r"\bevent|breach|delirium|ritual|expedition|abyss|\btrials?\b|sanctum|vaal"),
    ("monsters", r"monster|boss"), ("campaign", r"campaign|\bacts?\b|quest"),
    ("player", r"player|\bclass|character"),
    ("ui", r"user interface|\bui\b|filter"), ("mtx", r"microtransaction|supporter|mtx"),
)


def subsystem_of(heading: str) -> str:
    h = (heading or "").lower()
    for name, pat in SUBSYSTEMS:
        if re.search(pat, h):
            return name
    return "general"


def _is_title_heading(h: str, title_norm: str) -> bool:
    """The post/document title repeated as a heading ("0.5.5 Patch Notes", "Content Update 1.0.0 —
    Full Launch"): not a section, so it must not become every section's parent."""
    hn = re.sub(r"\W+", "", h.lower())
    if not hn:
        return True
    if (hn == title_norm or (len(hn) >= 12 and hn in title_norm)
            or re.match(r"^(?:[\d.]+[a-z]?(?:hotfix\d*)?)?patchnotes$", hn)):
        return True
    return bool(re.search(r"\d+\.\d+", h)
                and re.search(r"content update|patch notes|full (?:release|launch)", h, re.I))


def chunk_patchnote(meta: dict, calendar: PatchCalendar | None = None, doc: str = "") -> list[Chunk]:
    """Group bullet items under their heading path into ~600-token chunks.

    Headings nest by level ("## Ascendancy Changes" > "### Oracle"), so a sub-heading keeps its
    parent: the section is "Ascendancy Changes > Oracle", not a bare "Oracle" filed as general."""
    version = meta["version"]
    lines = meta["body"].splitlines()
    groups: list[tuple[list[str], str, list[str]]] = []    # (heading path, bold subheading, lines)
    stack: list[tuple[int, str]] = []                      # (level, heading) of the open sections
    sub, cur = "", []
    skip = False
    last_heading = ""
    title_norm = re.sub(r"\W+", "", (meta.get("thread_title") or "").lower())

    def flush():
        nonlocal cur
        if any(x.strip() for x in cur):
            groups.append(([h for _, h in stack], sub, cur))
        cur = []

    for ln in lines:
        s = ln.strip()
        if not s:
            if cur:
                cur.append("")
            continue
        if _NOISE.match(s) or (ln.startswith("    ") and not s.startswith(("-", "*", "|"))):
            continue
        hm = re.match(r"^(#{1,6})\s+(.*)$", s)
        if hm:
            level, h = len(hm.group(1)), hm.group(2).strip().strip("*").strip()
            if h == last_heading:
                continue                                   # forum dumps repeat the post title
            last_heading = h
            flush()
            skip = h.lower().startswith("table of contents")
            while stack and stack[-1][0] >= level:
                stack.pop()
            if re.match(r"updated? patch notes|patch notes updates?", h, re.I):
                stack.clear()                              # appended changes, not under "Bug Fixes"
            if not skip and not _is_title_heading(h, title_norm):
                stack.append((level, h))
            sub = ""
            continue
        if skip:
            continue
        bm = re.match(r"^\*\*([^*]{2,80})\*\*:?$", s)
        if bm:                                             # bold-only line = sub-heading
            flush()
            sub = bm.group(1).strip()
            continue
        cur.append(ln.rstrip())
        if est_tokens("\n".join(cur)) >= 600:
            flush()
    flush()

    official = not meta["unofficial"]
    patch = version if version_tuple(version) else (calendar.patch_at(meta["posted"]) if calendar else "")
    chunks: list[Chunk] = []
    counts: dict[str, int] = {}
    for path, sb, body in groups:
        text = re.sub(r"\n{3,}", "\n\n", "\n".join(body)).strip()
        if len(text) < 15:
            continue
        # The outermost heading that says something decides ("Item Changes > Currency" is items,
        # "Ascendancy Changes > Oracle" is ascendancy); deeper levels and a bold sub-heading
        # classify chunks whose parents say nothing (hotfix posts, "General"). Every level's
        # subsystem goes into the tags, so "Skill Changes > Gemling Legionnaire — …" is found
        # under skills and ascendancy alike.
        levels = [*path, sb] if sb else list(path)
        subs = [x for x in (subsystem_of(lv) for lv in levels) if x != "general"]
        subsystem = subs[0] if subs else "general"
        section = " > ".join(path or ["General"]) + (f" > {sb}" if sb else "")
        n = counts[section] = counts.get(section, 0) + 1
        bold = list(dict.fromkeys(re.findall(r"\*\*([^*]{2,60})\*\*", text)))
        chunks.append(Chunk(
            id=f"patch:{meta['file']}:{section}:{n}", source_kind="patchnotes",
            authority_rank=5 if official else 3, title=f"Patch {version}", section=section,
            text=text, url=meta["url"], patch=patch, confidence="verified" if official else "likely",
            rev_timestamp=meta["posted"], category="patch",
            tags=[*dict.fromkeys([subsystem, *subs]), "patchnotes"],
            entities=[version, *bold[:20]], doc=doc,
            extra={"subsystem": subsystem, "official": official, "version": version,
                   "thread_title": meta.get("thread_title", "")},
        ))
    return chunks


# An official file replaces a version's mirror only if it carries at least this share of the
# mirror's text: a stub (announcement, pointer, truncated parse) must never wipe a 66-chunk mirror.
_MIN_SHARE_OF_MIRROR = 0.2


def _body_size(m: dict) -> int:
    return len(re.sub(r"\s+", " ", m["body"]).strip())


def _select(metas: list[dict]) -> list[dict]:
    """Files to index, per version: pathofexile2.com post (`.official.md`) > our own forum parse
    (`.forum.md`) > researcher's official dump > unofficial mirror. Pointer posts are never
    indexed; an official file much smaller than the mirror is indexed next to it, not instead."""
    by_ver: dict[str, list[dict]] = {}
    for m in metas:
        if not m["pointer"]:
            by_ver.setdefault(m["version"], []).append(m)
    out: list[dict] = []
    for ms in by_ver.values():
        official = [m for m in ms if not m["unofficial"]]
        for suffix in (".official.md", ".forum.md"):
            if any(m["file"].endswith(suffix) for m in official):
                official = [m for m in official if m["file"].endswith(suffix)]
                break
        mirrors = [m for m in ms if m["unofficial"]]
        biggest_mirror = max((_body_size(m) for m in mirrors), default=0)
        if official and sum(_body_size(m) for m in official) >= _MIN_SHARE_OF_MIRROR * biggest_mirror:
            mirrors = []
        out += official + mirrors
    return out


def _metas(d: Path) -> tuple[list[dict], list[dict]]:
    metas, errors = [], []
    for p in sorted(d.glob("*.md")) if d.exists() else []:
        try:
            metas.append(read_md(p))
        except OSError as e:
            errors.append({"file": f"raw/patchnotes/{p.name}", "id": None, "reason": str(e)})
    return metas, errors


def load_chunks(directory: Path | None = None, calendar: PatchCalendar | None = None) -> tuple[list[Chunk], list[dict]]:
    """Index the .md files chosen by _select (official beats mirror, our clean parse beats a
    researcher's dump of the same notes, pointer posts are skipped)."""
    d = directory or raw_dir()
    if not d.exists():
        return [], []
    metas, errors = _metas(d)
    chunks: list[Chunk] = []
    for m in _select(metas):
        chunks.extend(chunk_patchnote(m, calendar, doc=f"raw/patchnotes/{m['file']}"))
    return chunks, errors


def official_versions(directory: Path | None = None) -> list[str]:
    """Versions whose indexed notes are official (pointer posts do not count, nor a stub that
    is indexed next to the mirror because it is much smaller)."""
    metas, _ = _metas(directory or raw_dir())
    sel = _select(metas)
    mirrored = {m["version"] for m in sel if m["unofficial"]}
    vs = {m["version"] for m in sel if not m["unofficial"] and m["version"] not in mirrored}
    return sorted((v for v in vs if version_tuple(v)), key=version_tuple)


def pointer_files(directory: Path | None = None) -> list[dict]:
    """Saved pointer posts (forum threads that only link to pathofexile2.com)."""
    metas, _ = _metas(directory or raw_dir())
    return [{"file": m["file"], "version": m["version"], "url": m["url"]} for m in metas if m["pointer"]]
