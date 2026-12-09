"""User-exported reddit JSON (data/raw/reddit/*.json) -> low-authority chunks.

Reddit blocks automated clients, so we never fetch it: the user saves `top.json`, `search.json`
or a thread's `.json` from the browser. Shapes handled:
  * Listing  {"kind": "Listing", "data": {"children": [{"kind": "t3", "data": {...}}]}}
  * Thread   [Listing(t3 post), Listing(t1 comments with nested `replies` Listings)]
Community knowledge is useful for "what do players do", never as rule authority (rank 1).
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

from poe2mcp import config
from poe2mcp.kb.model import CHARS_PER_TOKEN, CHUNK_MAX_TOKENS, Chunk, PatchCalendar

_MAX_COMMENTS = 12
_MIN_COMMENT_SCORE = 3
_GONE = {"[removed]", "[deleted]", ""}


def raw_dir() -> Path:
    return config.RAW_DIR / "reddit"


def _iso(ts) -> str:
    try:
        return datetime.fromtimestamp(float(ts), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _children(listing) -> list[dict]:
    if isinstance(listing, dict) and listing.get("kind") == "Listing":
        return [c for c in listing.get("data", {}).get("children", []) if isinstance(c, dict)]
    return []


def _comments(listing, depth: int = 0) -> list[tuple[int, int, dict]]:
    """Flatten t1 comments as (score, depth, data); 'more' stubs are skipped."""
    out = []
    for c in _children(listing):
        if c.get("kind") != "t1":
            continue
        d = c.get("data", {})
        out.append((int(d.get("score") or 0), depth, d))
        out.extend(_comments(d.get("replies"), depth + 1))
    return out


def _clean(s: str) -> str:
    s = re.sub(r"&amp;", "&", s or "")
    s = re.sub(r"&lt;", "<", s)
    s = re.sub(r"&gt;", ">", s)
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1", s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def _post_chunks(post: dict, comments: list[tuple[int, int, dict]], calendar, doc: str) -> list[Chunk]:
    title = (post.get("title") or "").strip()
    if not title:
        return []
    body = _clean(post.get("selftext", ""))
    if body in _GONE:
        body = ""
    lines = [body] if body else []
    best = sorted((c for c in comments if c[0] >= _MIN_COMMENT_SCORE and _clean(c[2].get("body", "")) not in _GONE),
                  key=lambda c: -c[0])[:_MAX_COMMENTS]
    if best:
        lines.append("Top comments:")
        lines += [f"- ({sc} pts) {_clean(d.get('body', ''))[:900]}" for sc, _dep, d in best]
    if not lines and post.get("url") and "reddit.com" not in post.get("url", ""):
        lines.append(f"Link: {post['url']}")
    text = "\n".join(lines).strip() or title
    created = _iso(post.get("created_utc"))
    url = "https://www.reddit.com" + post["permalink"] if post.get("permalink", "").startswith("/") else post.get("url", "")
    sub = (post.get("subreddit") or "").lower()
    flair = (post.get("link_flair_text") or "").strip()
    limit = CHUNK_MAX_TOKENS * CHARS_PER_TOKEN
    parts = [text[i:i + limit] for i in range(0, len(text), limit)] or [text]
    pid = post.get("id") or post.get("name") or title[:40]
    return [Chunk(
        id=f"reddit:{pid}:{i}", source_kind="reddit", title=title, section=f"r/{sub}" + (f" [{flair}]" if flair else ""),
        text=part, url=url, patch=calendar.patch_at(created) if calendar else "", confidence="unverified",
        rev_timestamp=created, category="community", tags=[t for t in (sub, flair.lower()) if t],
        entities=[], doc=doc,
        extra={"score": post.get("score"), "num_comments": post.get("num_comments"), "author": post.get("author")},
    ) for i, part in enumerate(parts)]


def parse_reddit_json(data, calendar: PatchCalendar | None = None, doc: str = "") -> list[Chunk]:
    chunks: list[Chunk] = []
    if isinstance(data, list) and data and _children(data[0]):           # thread .json
        posts = [c["data"] for c in _children(data[0]) if c.get("kind") == "t3"]
        comments = _comments(data[1]) if len(data) > 1 else []
        for p in posts[:1]:
            chunks += _post_chunks(p, comments, calendar, doc)
        return chunks
    for c in _children(data):                                            # listing .json
        if c.get("kind") == "t3":
            chunks += _post_chunks(c.get("data", {}), [], calendar, doc)
    return chunks


def load_chunks(directory: Path | None = None, calendar: PatchCalendar | None = None) -> tuple[list[Chunk], list[dict]]:
    d = directory or raw_dir()
    chunks: list[Chunk] = []
    errors: list[dict] = []
    if not d.exists():
        return chunks, errors
    seen: set[str] = set()
    for p in sorted(d.rglob("*.json")):
        rel = f"raw/reddit/{p.relative_to(d).as_posix()}"
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as e:
            errors.append({"file": rel, "id": None, "reason": f"not valid JSON: {e}"})
            continue
        got = parse_reddit_json(data, calendar, rel)
        if not got:
            errors.append({"file": rel, "id": None, "reason": "no reddit posts found (expected Listing or thread JSON)"})
        for c in got:
            if c.id not in seen:            # a thread json and a listing can both contain the post
                seen.add(c.id)
                chunks.append(c)
            else:                           # prefer the version that has comments
                for i, old in enumerate(chunks):
                    if old.id == c.id and len(c.text) > len(old.text):
                        chunks[i] = c
    return chunks, errors
