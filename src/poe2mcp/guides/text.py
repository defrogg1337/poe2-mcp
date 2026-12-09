"""Heuristic guide parser for text the player copied from a guide page (or a saved page with no
structured data we know). Names are matched against game data (catalog), so only real gems,
uniques and passives are reported; supports are attached to the active skill named before them."""

from __future__ import annotations

import html as _html
import re
from collections import Counter

from poe2mcp.guides.catalog import ASCENDANCY_CLASS, CLASSES, Catalog

_BLOCK_TAGS = r"(?:p|div|br|li|ul|ol|h[1-6]|tr|td|th|section|article|header|footer|table|dd|dt)"
_LEVELING_HEAD = re.compile(r"\b(level(?:l)?ing|campaign|acts?\s*[1-6]\b|early game)\b", re.I)
_PATCH_RE = re.compile(r"(?:\[|\bpatch\s*|\bpoe\s*2\s*|\bv)(\d\.\d{1,2}(?:\.\d+)?)\]?", re.I)


def html_to_text(html: str) -> str:
    """Visible text of an HTML page, one block per line."""
    s = re.sub(r"(?is)<(script|style|noscript|svg|template)\b.*?</\1>", " ", html)
    s = re.sub(r"(?is)<!--.*?-->", " ", s)
    s = re.sub(rf"(?i)</?{_BLOCK_TAGS}\b[^>]*>", "\n", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = _html.unescape(s)
    lines = [re.sub(r"[ \t ]+", " ", ln).strip() for ln in s.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def html_title(html: str) -> str | None:
    for pat in (r'(?is)<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)',
                r"(?is)<h1\b[^>]*>(.*?)</h1>", r"(?is)<title[^>]*>(.*?)</title>"):
        m = re.search(pat, html)
        if m:
            t = re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))).strip()
            if t:
                return t[:150]
    return None


def _name_regex(names) -> re.Pattern | None:
    names = sorted({n for n in names if n and len(n) >= 3}, key=len, reverse=True)
    if not names:
        return None
    alt = "|".join(re.escape(n) for n in names)
    return re.compile(rf"(?<![\w'])(?:{alt})(?![\w'])")


def guess_patch(*texts: str) -> str | None:
    for t in texts:
        if t:
            m = _PATCH_RE.search(t)
            if m:
                return m.group(1)
    return None


def class_and_ascendancy(text: str, catalog: Catalog) -> tuple[str | None, str | None]:
    asc_re = _name_regex(catalog.ascendancies)
    counts = Counter(m.group(0) for m in asc_re.finditer(text)) if asc_re else Counter()
    asc = counts.most_common(1)[0][0] if counts else None
    cls = ASCENDANCY_CLASS.get(asc) if asc else None
    if cls is None:
        cc = Counter(m.group(0) for m in re.finditer(rf"\b({'|'.join(CLASSES)})\b", text))
        cls = cc.most_common(1)[0][0] if cc else None
    return cls, asc


def leveling_notes(text: str, limit: int = 450) -> str | None:
    """The paragraph under the first leveling/campaign heading (a short line, not a sentence),
    else the sentences that talk about leveling."""
    raw = [ln.strip() for ln in text.splitlines()]
    for i, ln in enumerate(raw):
        if ln and len(ln) <= 60 and not ln.endswith((".", ":", ",")) and _LEVELING_HEAD.search(ln):
            body: list[str] = []
            for nxt in raw[i + 1:]:
                if not nxt:
                    if body:
                        break                     # end of the paragraph
                    continue
                body.append(nxt)
                if sum(len(b) for b in body) >= limit:
                    break
            if body:
                return " ".join(body)[:limit]
    hits = [ln for ln in raw if re.search(r"\blevel(?:l)?ing\b", ln, re.I) and len(ln) > 40]
    return " ".join(hits)[:limit] or None


def parse_text(text: str, catalog: Catalog) -> dict:
    """Skills with supports, uniques, keystones/notables, class/ascendancy and notes."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    out: dict = {"skills": [], "uniques": [], "keystones": [], "notables": [], "ascendancy_nodes": []}
    out["class"], out["ascendancy"] = class_and_ascendancy(text, catalog)
    out["leveling_notes"] = leveling_notes(text)
    if catalog.empty:
        return out
    gem_re = _name_regex(catalog.gems)
    uniq_names = catalog.uniques - set(catalog.gems)
    uniq_re = _name_regex(uniq_names)
    # Two passes over the same lines: gem *lists* (a line that is exactly one gem name, how
    # guides lay out a skill and its supports) are trusted; supports met in prose only count
    # for skills that have no list. Prose also mentions leveling setups and alternatives.
    listed: dict[str, list[str]] = {}
    prose: dict[str, list[str]] = {}
    mentions: Counter = Counter()
    order: list[str] = []
    loose: list[str] = []
    cur_list: str | None = None
    cur_prose: str | None = None
    for ln in lines:
        found = [m.group(0) for m in gem_re.finditer(ln)] if gem_re else []
        whole = len(found) == 1 and ln.strip(" -*•\t0123456789.)") == found[0]
        if not whole:
            cur_list = None if found or len(ln) > 40 else cur_list
        if not found and len(ln) > 120:
            cur_prose = None                  # a paragraph without gems ends a prose setup
        for name in found:
            support = catalog.gems.get(name)
            if not support:
                mentions[name] += 1
                if name not in order:
                    order.append(name)
                if whole:
                    cur_list = name
                    listed.setdefault(name, [])
                cur_prose = name
                continue
            if whole and cur_list:
                if name not in listed[cur_list]:
                    listed[cur_list].append(name)
            elif cur_prose:
                bucket = prose.setdefault(cur_prose, [])
                if name not in bucket:
                    bucket.append(name)
            elif name not in loose:
                loose.append(name)
    skills = [{"name": n, "supports": listed[n] if listed.get(n) else prose.get(n, [])} for n in order]
    # Main skill first: most talked about, then most supported, then first mentioned.
    skills.sort(key=lambda s: (-mentions[s["name"]], -len(s["supports"]), order.index(s["name"])))
    out["skills"] = skills
    assigned = {x for s in skills for x in s["supports"]}
    loose = [x for x in loose if x not in assigned]
    if loose:
        out["unassigned_supports"] = loose
    if uniq_re:
        out["uniques"] = list(dict.fromkeys(m.group(0) for m in uniq_re.finditer(text)))
    taken = set(catalog.gems) | catalog.uniques     # "Ingenuity" is a unique and a notable
    for key, names in (("keystones", catalog.keystones), ("notables", catalog.notables)):
        rx = _name_regex(names - taken)
        if rx:
            out[key] = list(dict.fromkeys(m.group(0) for m in rx.finditer(text)))
    return out
