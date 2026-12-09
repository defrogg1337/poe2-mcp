"""kb.db: one `chunks` table + FTS5 index over curated YAML, wiki, patch notes and reddit.

The index is fully derived from files (data/content, data/raw), so a reindex simply rebuilds it.
Ranking = bm25 (title and tags weighted up) x boosts for source authority, patch freshness,
confidence, and — for mechanics questions — curated "PoE1 trap" entries, because a confident
PoE1 answer is the failure this knowledge base exists to prevent.
"""

from __future__ import annotations

import json
import math
import re
import time
from datetime import UTC, datetime
from pathlib import Path

from poe2mcp import config, db
from poe2mcp.kb import content, glossary, patchnotes, reddit_import, state, wiki
from poe2mcp.kb.model import (Chunk, PatchCalendar, fts_query, major_minor, parse_iso, query_terms,
                              query_version, version_matches, version_tuple)

_SCHEMA_VERSION = 3                    # 2: release-step freshness (patch_order); 3: official-notes links
_INDEX_REV = 3                         # derived-field revision (2: superseded_by_newer, 3: name-only links); see ensure_fresh
_DDL = """
DROP TABLE IF EXISTS chunks_fts;
DROP TABLE IF EXISTS chunks;
DROP TABLE IF EXISTS kb_meta;
CREATE TABLE chunks (
  n INTEGER PRIMARY KEY,
  id TEXT UNIQUE NOT NULL,
  source_kind TEXT NOT NULL,
  authority_rank INTEGER NOT NULL,
  title TEXT, section TEXT, text TEXT, url TEXT,
  patch TEXT, patch_order REAL,
  confidence TEXT, rev_timestamp TEXT, category TEXT,
  tags TEXT, entities TEXT, doc TEXT, extra TEXT
);
CREATE INDEX chunks_kind ON chunks(source_kind);
CREATE INDEX chunks_cat ON chunks(category);
CREATE VIRTUAL TABLE chunks_fts USING fts5(
  title, section, text, tags, entities,
  content='chunks', content_rowid='n', tokenize='porter unicode61'
);
CREATE TABLE kb_meta (key TEXT PRIMARY KEY, value TEXT);
"""
# bm25 column weights: title, section, text, tags, entities.
_BM25 = "bm25(chunks_fts, 10.0, 2.0, 1.0, 5.0, 3.0)"
_W_AUTH, _W_FRESH, _W_TRAP = 0.12, 0.35, 0.6
_CONF = {"verified": 0.1, "likely": 0.0, "unverified": -0.1}
# Freshness: each older release (major.minor) halves; hotfixes move within 10% of a step.
# "any" (evergreen curated rules) ranks like the previous release; unknown patch is the minimum.
_FRESH_DECAY, _FRESH_INNER = 0.5, 0.1
_FRESH_ANY, _FRESH_UNKNOWN = 0.5, 0.0
# A version named in the query ("… in 1.0") boosts chunks of that patch (score x (1 + w)).
_W_VERSION = 1.0
# kb_search (not a mechanic question, no PoE1 wording): "this PoE1 recipe does not exist" traps
# are context, not the answer to "vendor recipe for diamond jewel".
_W_TRAP_OFFTOPIC = 0.6
_W_BUILD_OFFTOPIC = 0.6
_BUILD_WORDING = re.compile(r"\b(build|builds|archetype|league ?start\w*|tier ?list)\b|билд|сборк|"
                            r"архетип|лигастарт", re.I)
_POE1_WORDING = re.compile(r"poe ?1|path of exile 1|пое ?1|по[ея] ?1|перв(?:ой|ая|ом) (?:част|пое)|"
                           r"как в пое|like in poe|from poe", re.I)
# A release with official notes indexed: its official chunks x (1 + _W_OFFICIAL) when the
# question names it; curated entries whose only patch source was the unofficial mirror x
# _W_MIRROR_STALE (the mirror was machine-translated and sometimes wrong).
_W_OFFICIAL, _W_MIRROR_STALE = 0.8, 0.5
# "What changed / was nerfed / is new in 1.0" (EN/RU). With a version in the question these words
# are not a topic: see search().
# "new" alone is not a change word ("new players", "new character"): only "what's new", "new in
# 1.0" or "new skills/supports/…". Russian stems: glossary.CHANGE_RU (no "отличный"/"поменять").
_CHANGE_Q = re.compile(r"\b(?:chang\w*|nerf(?:s|ed)?|buff(?:s|ed)?|rework\w*|differen\w*|updated?|updates|"
                       r"removed|added|patch ?notes?|patched)\b|\bwhat'?s new\b|\bnew (?:in|for|since) |"
                       r"\bnew (?:skill|support|gem|unique|item|ascendanc|class|keystone|notable|mechanic|"
                       r"base|league)\w*|" + glossary.CHANGE_RU, re.I)
# Change words that carry no topic once a version is named ("what changed in 1.0": every note
# is a change). "removed"/"added"/"nerfed" stay: "removed support gems" is about removals.
_CHANGE_GENERIC = re.compile(r"chang\w*|updat\w*|differen\w*|patch\w*|notes?", re.I)


def is_change_question(q: str) -> bool:
    """A question about what a named patch changed ("what changed for poison in 1.0")."""
    return bool(query_version(q)) and bool(_CHANGE_Q.search((q or "").lower().replace("ё", "е")))


# "How does X work" / "what is X": the rule entry answers it, not a gem or build that uses X.
_HOW_WORKS = re.compile(r"\bhow (?:does|do|is|are)\b.*\bwork|\bhow\b.*\bworks?\b|\bwhat (?:is|are|does)\b|"
                        r"как работа|что так(?:ое|ая)|что делает|как устроен|механик", re.I)
_W_HOW_RULE, _W_HOW_BUILD = 1.25, 0.8
# "best build for new players in 1.0": build entries answer it, not a notable named "Whoever
# Pays Best" in the patch notes.
_W_BUILD_Q = 1.3


_STALE_CHECK_S = 20.0
_last_stale_check = 0.0


def connect(path: Path | None = None):
    conn = db.connect(path or config.KB_DB)
    db.ensure_schema(conn, "kb_index", _SCHEMA_VERSION, _DDL)
    return conn


# --- build ----------------------------------------------------------------------------------

def _signature() -> list:
    """Cheap fingerprint of every input file (count, newest mtime, total size per folder)."""
    sig = []
    for d, pats in ((config.CONTENT_DIR, ("*.yaml", "*.yml")), (config.RAW_DIR / "wiki", ("*.wikitext",)),
                    (config.RAW_DIR / "patchnotes", ("*.md",)), (config.RAW_DIR / "reddit", ("*.json",))):
        files = [p for pat in pats for p in d.rglob(pat)] if d.exists() else []
        stats = [p.stat() for p in files]
        sig.append([len(files), max((s.st_mtime_ns for s in stats), default=0), sum(s.st_size for s in stats)])
    return sig


def _calendar() -> PatchCalendar:
    releases = patchnotes.release_dates()
    for row in state.get("wiki_versions", []) or []:
        d = parse_iso(str(row.get("release_date", ""))[:19])
        v = str(row.get("version", ""))
        if d and version_tuple(v) and v not in releases:
            releases[v] = d
    return PatchCalendar(releases)


def _fresh_orders(chunks: list[Chunk]) -> dict[str, float]:
    """Patch string -> freshness 0..1.

    Releases (major.minor) are the steps: the newest is 1 and each older one halves it, so 1.0
    is a real step above 0.5 however many 0.5.x hotfixes exist (ranking every distinct letter
    patch spread 0.5.0..0.5.5h over 94% of the scale and left 1.0 only 0.02 ahead of 0.5.5h).
    Inside a release, later patches add at most _FRESH_INNER of the step. A bare "0.5" (curated
    entries) means "verified for 0.5 as it is now" and ranks at the top of its release — never
    below wiki text revised in 0.5.5h. Unknown patch ("") is the minimum.
    """
    tuples = {c.patch: version_tuple(c.patch) for c in chunks}
    releases = sorted({t[:2] for t in tuples.values() if t}, reverse=True)
    step = {r: _FRESH_DECAY ** i for i, r in enumerate(releases)}
    inner: dict[tuple, set] = {}
    for t in tuples.values():
        if t:
            inner.setdefault(t[:2], set()).add(t[2:])
    inner_pos = {r: {k: i / len(ks) for i, k in enumerate(sorted(ks))} for r, ks in inner.items()}
    out = {}
    for p, t in tuples.items():
        if not t:
            out[p] = _FRESH_ANY if p == "any" else _FRESH_UNKNOWN
            continue
        pos = 1.0 if re.fullmatch(r"\d+\.\d+", p.strip()) else inner_pos[t[:2]][t[2:]]
        out[p] = round(step[t[:2]] * (1 - _FRESH_INNER + _FRESH_INNER * pos), 4)
    return out


def reindex(path: Path | None = None) -> dict:
    """Rebuild kb.db from data/content and data/raw. Returns counts and validation problems."""
    t0 = time.time()
    loaded = content.load_content()
    chunks = [content.entry_to_chunk(e) for e in loaded.entries]
    cal = _calendar()
    load_errors: list[dict] = []
    for mod in (patchnotes, wiki, reddit_import):
        cs, errs = mod.load_chunks(calendar=cal)
        chunks += cs
        load_errors += errs
    orders = _fresh_orders(chunks)
    official = link_official(chunks)
    link_newer(chunks)
    seen: set[str] = set()
    rows = []
    for c in chunks:
        if c.id in seen:
            continue
        seen.add(c.id)
        rows.append((c.id, c.source_kind, c.authority_rank, c.title, c.section, c.text, c.url, c.patch,
                     orders[c.patch], c.confidence, c.rev_timestamp, c.category, " ".join(c.tags),
                     "; ".join(c.entities), c.doc, json.dumps(c.extra, ensure_ascii=False)))
    report = {"ok": not loaded.errors, "files": loaded.files, "entries": len(loaded.entries),
              "errors": [i.as_dict() for i in loaded.errors],
              "warnings": [i.as_dict() for i in loaded.warnings], "load_errors": load_errors}
    conn = connect(path)
    try:
        with conn:
            conn.execute("DELETE FROM chunks")
            conn.executemany(
                "INSERT INTO chunks(id, source_kind, authority_rank, title, section, text, url, patch,"
                " patch_order, confidence, rev_timestamp, category, tags, entities, doc, extra)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
            meta = {"indexed_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "signature": _signature(), "validation": report, "official_releases": official,
                    "index_rev": _INDEX_REV}
            for k, v in meta.items():
                conn.execute("INSERT OR REPLACE INTO kb_meta(key, value) VALUES(?, ?)", (k, json.dumps(v)))
    finally:
        conn.close()
    return {"chunks": len(rows), "content_entries": len(loaded.entries),
            "validation_errors": len(loaded.errors), "validation_warnings": len(loaded.warnings),
            "load_errors": len(load_errors), "seconds": round(time.time() - t0, 2), **counts(path)}


def is_official_note(r: dict) -> bool:
    """A chunk of GGG's own patch notes (not a mirror, not a curated summary of them)."""
    return r["source_kind"] == "patchnotes" and bool(r["extra"].get("official")) \
        and not r["id"].startswith("content:")


def _norm_words(s: str) -> set[str]:
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in re.findall(r"[a-z]+", (s or "").lower())}


_BUGFIX = re.compile(r"\bbug ?fix", re.I)
_HEADING_STOP = {"changes", "change", "bug", "fixe", "fixes", "update", "updated", "patch", "note",
                 "new", "clas", "the"}


def _heading_names(hw: set[str], nw: set[str]) -> bool:
    """A subsystem heading is the entity: equal words, or one contains the other with at least
    two words ("Gemling Legionnaire" in "Gemling Legionnaire Advanced Thaumaturgy"); a single word
    is not enough ("Martial" weapon mods are not the "Martial Artist" ascendancy)."""
    return bool(hw) and (hw == nw or (len(hw) >= 2 and hw <= nw) or (len(nw) >= 2 and nw <= hw))


def _line_names(head: str, name: str) -> bool:
    """The subject of a patch line is `name`. A one-word name must lead the subject or end it
    ("Poison now …", "costs of skills used by Totems now …") and not start a proper name
    ("The Price of Power …" is a notable, not prices); modifier lines change where a mod rolls."""
    if not _mentions(head, name) or (_MOD_SUBJECT.search(head) and not _MOD_SUBJECT.search(name)):
        return False
    if " " in name.strip():
        return True
    words = re.findall(r"[\w'’-]+", head)
    key = name.lower().rstrip("s")
    idx = [i for i, w in enumerate(words) if w.lower().rstrip("s") == key]
    if not idx:
        return False
    i = idx[0]
    if not words[i][:1].isupper():           # GGG capitalises mechanics: "Totems", not "the campaign"
        return False
    if i + 2 < len(words) and words[i + 1].lower() == "of" and words[i + 2][:1].isupper():
        return False
    return i < 3 or i == len(words) - 1


def _official_match(c: Chunk, notes: list[Chunk]) -> dict | None:
    """The official patch-note chunk that changes what curated entry `c` is named after: its
    subsystem heading is that name ("Gemling Legionnaire"), or its lines' grammatical subject
    names it ("Fracturing Orbs can now only be used …", "Poison now has a base duration …").
    The chunk with the most such lines wins (heading match counts 3); None if nothing names it."""
    names = content.entity_names(c.title, c.extra.get("aliases"))
    if not names:
        return None
    name_words = [_norm_words(n) for n in names]
    best: tuple[int, Chunk, str] | None = None
    for p in notes:
        if _BUGFIX.search(p.section or ""):    # "Bug Fixes — Campaign" does not change the campaign
            continue
        hw = _norm_words((p.section or "").split(">")[-1]) - _HEADING_STOP
        score, line = 0, ""
        if any(_heading_names(hw, nw) for nw in name_words):
            score = 3
        for ln in (p.text or "").splitlines():
            head = _line_head(ln)[1] if ln.strip() else ""
            if head and any(_line_names(head, n) for n in names):
                score += 1
                line = line or ln.strip().lstrip("-* ").strip()
        if score and (best is None or score > best[0]):
            best = (score, p, line)
    if not best:
        return None
    _, p, line = best
    return {"id": p.id, "patch": p.patch, "section": p.section, "url": p.url, "line": line}


def link_official(chunks: list[Chunk]) -> list[str]:
    """Annotate, in place, curated entries whose only patch source is an unofficial mirror with
    the release's official notes (`official_notes`) and, when one names the same entity, the
    official chunk that supersedes them (`superseded_by_official`). The mirror was a stop-gap
    (machine-translated, sometimes wrong: "Poison 3s" where GGG wrote 4s). Returns the releases
    (major.minor) that have official notes, which search() uses to rank them first."""
    notes: dict[str, list[Chunk]] = {}
    for c in chunks:
        if c.source_kind == "patchnotes" and c.extra.get("official") and not c.id.startswith("content:"):
            rel = major_minor(c.patch)
            if version_tuple(rel):
                notes.setdefault(rel, []).append(c)
    for c in chunks:
        cands = notes.get(major_minor(c.patch)) if c.extra.get("mirror_only") else None
        if not cands:
            continue
        c.extra["official_notes"] = max((n.patch for n in cands), key=lambda v: version_tuple(v) or (0,))
        link = _official_match(c, cands)
        if link:
            c.extra["superseded_by_official"] = link
    return sorted(notes, key=version_tuple)


# "Replaces 0.5 rules in: mech-poison ("over 2 s"), trap-…. See also …" — the ids up to the
# end of that sentence (quoted values and parenthesised notes skipped).
_REPLACES = re.compile(r"\breplaces\b[^:\n]{0,40}\bin:\s*([^\n]*)", re.I)
_RULE_CATS = ("mechanic", "hidden")


def _replaced_ids(text: str) -> list[str]:
    out: list[str] = []
    for m in _REPLACES.finditer(text or ""):
        s = re.sub(r"\([^)]*\)|\"[^\"]*\"|“[^”]*”", " ", m.group(1))
        s = re.split(r"\.(?:\s|$)", s, maxsplit=1)[0]
        out += [i for i in _ID_REF.findall(s.lower()) if i not in out]
    return out


def link_newer(chunks: list[Chunk]) -> None:
    """Annotate, in place, curated entries a newer release replaces (`superseded_by_newer`):
    either the newer entry names them ("Replaces 0.5 rule in: mech-combo") or, for mechanic
    rules, the older entry's name is all in the newer entry's title/aliases and they share a tag
    ("Combo" -> "Combo in 1.0: falls off after 6 s"). mechanics_explain then shows the 1.0 rule
    next to the 0.5 one and flags the 0.5 values as outdated."""
    cur = {c.id: c for c in chunks if c.id.startswith("content:")}
    as_dict = {cid: {"title": c.title, "tags": c.tags, "extra": c.extra, "patch": c.patch, "id": cid,
                     "category": c.category} for cid, c in cur.items()}
    links: dict[str, list[tuple[int, str]]] = {}

    def add(old: str, new: str, strength: int) -> None:
        lst = links.setdefault(old, [])
        if all(n != new for _, n in lst):
            lst.append((strength, new))

    for a in cur.values():
        for rid in _replaced_ids(a.text):
            b = as_dict.get("content:" + rid)
            if b is not None and _newer(as_dict[a.id], b):
                add(b["id"], a.id, 0 if a.confidence == "verified" else 1)
    rules = [d for d in as_dict.values() if d["category"] in _RULE_CATS and version_tuple(major_minor(d["patch"]))]
    names = {d["id"]: set(_named_after(d)) for d in rules}
    names = {k: v | {w.rstrip("s") for w in v} for k, v in names.items()}
    heads = {d["id"]: _entity_head(d) for d in rules}
    tag5 = {d["id"]: {t[:5] for t in d["tags"] if len(t) >= 4} | {t for t in d["tags"] if len(t) < 4}
            for d in rules}
    for b in rules:
        hb = heads[b["id"]]
        if not hb:
            continue
        for a in rules:
            if (a is b or not tag5[a["id"]] & tag5[b["id"]] or not _newer(a, b)
                    or not all(h in names[a["id"]] or h.rstrip("s") in names[a["id"]] for h in hb)):
                continue
            add(b["id"], a["id"], 2 if cur[a["id"]].confidence == "verified" else 3)
    for old, lst in links.items():
        cur[old].extra["superseded_by_newer"] = [n for _, n in sorted(lst)][:3]


def _meta(conn, key: str, default=None):
    row = conn.execute("SELECT value FROM kb_meta WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def ensure_fresh(path: Path | None = None, force_check: bool = False) -> bool:
    """Reindex when inputs changed (researchers edit files while the server runs). True if rebuilt."""
    global _last_stale_check
    now = time.monotonic()
    if not force_check and now - _last_stale_check < _STALE_CHECK_S:
        return False
    _last_stale_check = now
    conn = connect(path)
    try:
        n = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        sig = _meta(conn, "signature")
        rev = _meta(conn, "index_rev", 0) or 0
    finally:
        conn.close()
    # index_rev: derived fields added by newer code (superseded_by_newer) need a rebuild once;
    # only upward, so an older process never rebuilds over a newer one's index.
    if n and sig == _signature() and rev >= _INDEX_REV:
        return False
    reindex(path)
    return True


def counts(path: Path | None = None) -> dict:
    conn = connect(path)
    try:
        by_src = {r[0]: r[1] for r in conn.execute("SELECT source_kind, COUNT(*) FROM chunks GROUP BY 1 ORDER BY 2 DESC")}
        by_cat = {r[0] or "-": r[1] for r in conn.execute("SELECT category, COUNT(*) FROM chunks GROUP BY 1 ORDER BY 2 DESC")}
        docs = {r[0]: r[1] for r in conn.execute(
            "SELECT CASE WHEN doc LIKE 'content/%' THEN 'content' WHEN doc LIKE 'raw/wiki/%' THEN 'wiki'"
            " WHEN doc LIKE 'raw/patchnotes/%' THEN 'patchnotes' ELSE 'reddit' END, COUNT(DISTINCT doc)"
            " FROM chunks GROUP BY 1")}
    finally:
        conn.close()
    return {"by_source": by_src, "by_category": by_cat, "documents": docs}


# --- search ---------------------------------------------------------------------------------

def _row(r) -> dict:
    d = dict(r)
    d["extra"] = json.loads(d.get("extra") or "{}")
    d["tags"] = (d.get("tags") or "").split()
    d["entities"] = [e for e in (d.get("entities") or "").split("; ") if e]
    return d


_RU_MECHANIC = re.compile(r"(?<![а-я])(как|работа|стака|стэка|стека|механик|формул|счита|влия|"
                         r"конверт|конверси|можно ли|что будет|почему|правил|применя|складыва|"
                         r"суммир|масштаб|взаимодейств)", re.I)


def is_mechanic_question(q: str) -> bool:
    ql = (q or "").lower().replace("ё", "е")
    return bool(re.search(r"\b(how|does|do|work|works|mechanic|formula|calculat|stack|scale|interact|"
                          r"apply|applies|convert|conversion|can i|is it|what happens|rule)\b", ql)
                or _RU_MECHANIC.search(ql))


# Lines about cosmetics, hideouts and bug fixes match gameplay words ("Totem Pole" decoration)
# but almost never answer a gameplay question; they are demoted unless the query asks for them.
_NOISE = re.compile(r"hideout|decoration|cosmetic|microtransaction|\bmtx\b|supporter pack|"
                    r"armour skin|weapon skin|\bportrait|\bemote|\bbug fix|fixed (?:an? )?(?:bug|issue|crash)",
                    re.I)
_W_NOISE, _W_TITLE = 0.4, 1.0
# Name fields (title, aliases, tags) matching the query's rarest words: "Xesht" in the boss
# entry's alias beats "Breach -> Xesht" in a progression summary. A rare word (a skill, boss or
# item name) that a chunk mentions only inside a list/table line is incidental ("Fireballs shot
# by turrets" in a monster-changes list is not about the Fireball skill).
_W_NAME, _W_ENTITY, _W_LIST_ONLY = 1.5, 1.8, 0.6
_RARE_DF = 0.015                   # document share at or below which a term counts as a name
_LIST_LINE = re.compile(r"^\s*(?:[-*•|!]|\d+[.)])")


_SUFFIXES = ("s", "es", "ing", "ed", "er", "ers")


def _stem_eq(a: str, b: str) -> bool:
    """Crude stem equality: 'spirit'/'spirits', 'conversion'/'converted' (5-char prefix),
    'farm'/'farming', 'boss'/'bosses' (a 4-letter word plus an inflection; not 'fire'/'fireball')."""
    if a == b or (len(a) >= 4 and len(b) >= 4 and a[:5] == b[:5]):
        return True
    short, long_ = sorted((a, b), key=len)
    return len(short) == 4 and long_.startswith(short) and long_[4:] in _SUFFIXES


def term_stats(terms: list[str], conn) -> dict[str, tuple[float, float]]:
    """term -> (idf, document share). Terms that match nothing get idf 0 (they carry no signal)."""
    n = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] or 1
    out = {}
    for t in terms:
        df = conn.execute("SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH ?",
                          ('"' + t.replace('"', " ") + '"',)).fetchone()[0]
        out[t] = (math.log(n / df) if df else 0.0, df / n)
    return out


def _words(fields: list[str]) -> list[str]:
    return re.findall(r"[a-z0-9]+", " ".join(fields).lower())


def _entity_words(r: dict) -> list[str]:
    """Words of what a chunk is *named*: title and aliases (a boss entry's "Xesht"). Patch-note
    titles ("Patch 1.0.0") and subsystem headings ("Support Changes") name nothing."""
    if r["source_kind"] == "patchnotes":
        return []
    return _words([r["title"] or "", *(r["extra"].get("aliases") or [])])


def _name_words(r: dict) -> list[str]:
    """Entity words plus tags. Patch-note tags are just the subsystem; their bold names (the
    skills/items each line changes, kept in `entities`) are what they are about."""
    if r["source_kind"] == "patchnotes":
        return _words(r["entities"][1:])
    # A curated entry's category names what kind of thing it is: "King in the Mists boss" is the
    # boss entry, "breach farming strategy" a farming entry (not a boss-rush list or tier list).
    cat = [r.get("category") or ""] if r["id"].startswith("content:") else []
    return _entity_words(r) + _words(r["tags"] + cat)


def _title_words(r: dict) -> list[str]:
    # Patch-note chunks are all titled "Patch x.y.z"; their subsystem heading is the real title.
    # Curated entries whose weakest source is patch notes keep their own title (C5 finding):
    # otherwise every p10-*/m10-* entry would be titled "mechanic" and lose the title boost.
    raw_chunk = r["source_kind"] == "patchnotes" and not str(r["id"]).startswith("content:")
    t = (r["section"] or "").split(">")[-1] if raw_chunk else r["title"]
    return [w for w in re.findall(r"[a-z0-9]+", (t or "").lower())
            if len(w) > 2 and not w.isdigit() and w not in _STOP_TITLE]


_STOP_TITLE = {"the", "and", "for", "with", "changes", "change", "patch", "notes", "general", "list",
               "version", "history", "guide", "rules", "rule", "basics", "overview", "explained"}


def _matches(words: list[str], terms: list[str]) -> list[str]:
    return [t for t in terms if any(_stem_eq(x, t) for x in words)]


def _rare(terms: list[str], stats: dict[str, tuple[float, float]]) -> set[str]:
    return {t for t in terms if 0 < stats.get(t, (0, 1.0))[1] <= _RARE_DF}


def _named(r: dict, terms: list[str], rare: set[str]) -> dict[str, float]:
    """Query term -> how much r is *about* it (0..1), from its name fields.

    Curated/wiki: 1 for a term in title, aliases or tags. A reddit thread title is a claim,
    not a name: no credit. Patch notes are lists of
    unrelated lines: a bold name counts only for a rare term ("Fireball", not the "Support" in
    "… Support"); otherwise a term counts by the share of lines whose grammatical subject names
    it — "Damage conversion from supports now …" in a 2-line chunk is half about conversion, one
    "Support Gems no longer …" line in a 10-line list is not a chunk about supports."""
    if r["id"].startswith("reddit:"):
        return {}
    if r["source_kind"] != "patchnotes":
        return {t: 1.0 for t in _matches(_name_words(r), terms)}
    out = {t: 1.0 for t in _matches(_name_words(r), terms) if t in rare}
    heads = [_words(list(_line_head(ln))) for ln in (r["text"] or "").splitlines() if ln.strip()]
    for t in terms:
        if t not in out and heads:
            # A name must match exactly: "Fireballs shot by turrets" is not the Fireball skill.
            share = sum(1 for h in heads if (t in h if t in rare else _matches(h, [t]))) / len(heads)
            if share:
                out[t] = share
    return out


def _relevance_factor(r: dict, terms: list[str], noise_ok: bool,
                      stats: dict[str, tuple[float, float]] | None = None,
                      nameable: set[str] | None = None) -> float:
    """Title coverage x name-field boost x entity boost x incidental-list demotion x noise
    demotion (see _NOISE). Term weights are idf, so a rare name outweighs "damage"/"skill".

    Name-field boost: share of the query's weight found in the chunk's title/aliases/tags,
    counted over `nameable` terms only (terms some candidate is named by) — a word no entry is
    named after ("Fireball" when there is no Fireball entry) must not dilute the others.
    Entity boost: a rare query word (a name) in the title or aliases.
    A noise chunk gets no boost: "The Totem League" heading over a lone hideout-decoration line
    is still a decoration."""
    if not noise_ok and _is_noise(r, terms):
        return _W_NOISE
    stats = stats or {}
    w = {t: stats.get(t, (1.0, 0.0))[0] for t in terms}
    total = sum(w.values()) or 1.0
    f = 1.0
    tw = _title_words(r)
    if tw and terms:
        covered = sum(1 for x in tw if any(_stem_eq(x, t) for t in terms))
        used = sum(w[t] for t in _matches(tw, terms))
        f *= 1 + _W_TITLE * (covered / len(tw)) * (used / total)
    rare = _rare(terms, stats)
    named = _named(r, terms, rare)
    name_total = sum(w[t] for t in terms if nameable is None or t in nameable) or 1.0
    f *= 1 + _W_NAME * sum(w[t] * c for t, c in named.items()) / name_total
    if rare & set(_matches(_entity_words(r), terms)):
        f *= _W_ENTITY
    if _names_exactly(r, terms, rare):
        f *= _W_ALIAS
    incidental = [t[:5] for t in rare if t not in named]
    if incidental:
        lines = [ln for ln in (r["text"] or "").lower().splitlines() if any(k in ln for k in incidental)]
        if lines and all(_LIST_LINE.match(ln) for ln in lines):
            f *= _W_LIST_ONLY
    if r["source_kind"] == "wiki" and (r["section"] or "").lower().startswith("version history") \
            and not any(t in ("version", "history", "changed", "change", "patch") for t in terms):
        f *= 0.6                   # changelog lines rarely explain how a mechanic works now
    return f


_W_ALIAS = 1.3
_ALIAS_STOP = {"the", "of", "in", "a", "an", "and", "vs", "versus"}


def _names_exactly(r: dict, terms: list[str], rare: set[str]) -> bool:
    """The query names this curated entry: every word of one of its aliases (or of its title
    before '(' / ':' / ',') is a query term — "King in the Mists boss" names the boss entry, not
    the "Boss rush: Breachlords, King in the Mists, …" list that merely contains the name.
    A one-word name must be a rare term ("Atziri", not "Charms")."""
    if not r["id"].startswith("content:"):
        return False
    tset = set(terms)
    head = re.split(r"[(:,;]", r["title"] or "", maxsplit=1)[0]
    for name in [head, *(r["extra"].get("aliases") or [])]:
        ws = [w for w in re.findall(r"[a-z0-9]+", name.lower()) if w not in _ALIAS_STOP]
        if ws and all(w in tset for w in ws) and (len(ws) >= 2 or ws[0] in rare):
            return True
    return False


def _is_noise(r: dict, terms: list[str]) -> bool:
    """Noise section, or every line that matches the query is a noise line."""
    if _NOISE.search(r["section"] or ""):
        return True
    keys = [t[:5] for t in terms if len(t) > 2]
    hit_lines = [ln for ln in (r["text"] or "").lower().splitlines() if any(k in ln for k in keys)]
    return bool(hit_lines) and all(_NOISE.search(ln) for ln in hit_lines)


def search(query: str, *, category: str | None = None, patch: str | None = None,
           source_kinds: tuple[str, ...] | None = None, mechanic: bool | None = None,
           limit: int = 8, path: Path | None = None, match: str | None = None,
           demote_builds: bool = False) -> list[dict]:
    """Ranked chunks for a free-text query. Every hit carries patch, source and confidence.
    `match` overrides the generated FTS5 expression (e.g. an exact phrase). `demote_builds`
    (mechanics_explain): build archetypes rank below rules unless the query asks for a build —
    "What is combo for monk skills?" is about Combo, not three Monk tier-list blurbs."""
    terms = query_terms(query)
    change_q = not match and is_change_question(query)
    if change_q:
        # "What changed for poison in 1.0": every patch note is a change, so "changed" carries no
        # topic — it only matched curated ids/titles like "p10-quiver-changes".
        topic = [t for t in terms if not _CHANGE_GENERIC.fullmatch(t)]
        if topic:
            terms = topic
    # Russian words the glossary does not know ("Циклон", "Вихрь клинков") still search the
    # Russian aliases of curated entries, as prefix stems.
    cyr = [] if match else glossary.untranslated(query)
    q = match or " OR ".join([*(f'"{t}"' for t in terms), *(f'"{s}"*' for s in cyr)])
    if not q:
        return []
    mechanic = is_mechanic_question(query) if mechanic is None else mechanic
    # "… in 1.0" in the question: a soft boost for that patch (an explicit `patch` filters).
    asked = None if (patch or match) else query_version(query)
    sql = (f"SELECT c.*, {_BM25} AS bm FROM chunks_fts JOIN chunks c ON c.n = chunks_fts.rowid "
           "WHERE chunks_fts MATCH ?")
    args: list = [q]
    if category:
        sql += " AND c.category = ?"
        args.append(category)
    if source_kinds:
        sql += f" AND c.source_kind IN ({','.join('?' * len(source_kinds))})"
        args += list(source_kinds)
    conn = connect(path)
    try:
        official = set(_meta(conn, "official_releases", []) or [])
        rows = [_row(r) for r in conn.execute(sql + " ORDER BY bm LIMIT 300", args)]
        wanted = patch or asked
        if wanted:
            # The 300 best bm25 rows of a common term can hold no chunk of the wanted patch.
            have = {r["id"] for r in rows}
            rows += [x for x in (_row(r) for r in conn.execute(
                sql + " AND (c.patch = 'any' OR c.patch LIKE ?) ORDER BY bm LIMIT 300",
                [*args, wanted.strip() + "%"])) if x["id"] not in have]
        stats = term_stats(terms, conn) if rows else {}
    finally:
        conn.close()
    if patch:
        rows = [r for r in rows if r["patch"] == "any" or version_matches(r["patch"], patch)]
    if not rows:
        return []
    best = max(-r["bm"] for r in rows) or 1.0
    noise_ok = bool(_NOISE.search(query))
    rare = _rare(terms, stats)
    nameable = {t for r in rows for t in _named(r, terms, rare)}
    trap_offtopic = not mechanic and category != "trap" and not _POE1_WORDING.search(query or "")
    builds_off = demote_builds and category != "build" and not _BUILD_WORDING.search(query or "")
    build_q = not category and bool(_BUILD_WORDING.search(query or ""))
    how_works = not category and bool(_HOW_WORKS.search(query or "")) and not build_q
    # Official notes of the release the question names outrank every summary of that release —
    # for change questions only: "best way to farm divines in 1.0" is not asking for patch notes.
    official_wanted = bool(wanted) and major_minor(wanted) in official
    for r in rows:
        rel = max(-r["bm"], 0.0) / best
        boost = (1 + _W_AUTH * r["authority_rank"] + _W_FRESH * (r["patch_order"] or 0)
                 + _CONF.get(r["confidence"], 0) - (0.1 if r["extra"].get("needs_update") else 0)
                 + (_W_TRAP if mechanic and r["category"] == "trap" else 0))
        if asked and version_matches(r["patch"], asked):
            boost *= 1 + _W_VERSION
        if change_q and official_wanted and is_official_note(r) and version_matches(r["patch"], wanted):
            boost *= 1 + _W_OFFICIAL
        if how_works and r["id"].startswith("content:"):
            if r["category"] in ("mechanic", "hidden"):
                boost *= _W_HOW_RULE
            elif r["category"] == "build":          # a gem/build named after the mechanic
                boost *= _W_HOW_BUILD
        if build_q and r["category"] == "build":
            boost *= _W_BUILD_Q
        if cyr:
            boost *= _cyr_alias_factor(r, cyr)
        if r["extra"].get("mirror_only") and major_minor(r["patch"]) in official:
            boost *= _W_MIRROR_STALE
        if trap_offtopic and r["category"] == "trap":
            boost *= _W_TRAP_OFFTOPIC
        if builds_off and r["category"] == "build":
            boost *= _W_BUILD_OFFTOPIC
        r["score"] = round(rel * boost * _relevance_factor(r, terms, noise_ok, stats, nameable), 4)
    inherit_from_superseded(rows)
    _verified_over_unverified(rows)
    _newer_over_replaced(rows, asked)
    if change_q and official_wanted:
        _official_first(rows, wanted, terms, rare)
    rows.sort(key=lambda r: -r["score"])
    return rows[:limit]


_CYR_WORD = re.compile(r"[а-яё0-9]+", re.I)


def _cyr_alias_factor(r: dict, stems: list[str]) -> float:
    """A curated entry whose Russian alias is fully spelled by the query's untranslated Russian
    words ("Вихрь клинков") is named by the question: the same weight an English name gets."""
    aliases = [a for a in (r["extra"].get("aliases") or []) if glossary.has_cyrillic(a)]
    for a in aliases:
        ws = [w for w in _CYR_WORD.findall(a.lower().replace("ё", "е")) if len(w) > 3]
        if ws and all(any(w.startswith(s) for s in stems) for w in ws):
            return _W_ENTITY * _W_ALIAS
    return 1.0


def _verified_over_unverified(rows: list[dict]) -> None:
    """An unverified curated entry (pre-release preview, poe2db guess) never outranks a verified
    entry about the same entity: "what is Infiltrator" must lead with the official-notes entry,
    not the preview archetype (C1: arch-infiltrator above p10c-infiltrator)."""
    cur = [r for r in rows if r["id"].startswith("content:")]
    verified = [r for r in cur if r["confidence"] == "verified"]
    for u in (r for r in cur if r["confidence"] == "unverified"):
        hu = _entity_head(u)
        if not hu:
            continue
        # Same entity = one entry's name words contain the other's ("Infiltrator" /
        # "Infiltrator ascendancy"), plus a shared tag; a class overview naming it in passing is not.
        cap = [v["score"] for v in verified if v["score"] < u["score"]
               and (hv := _entity_head(v)) and (hu <= hv or hv <= hu) and _same_entity(u, v)]
        if cap:
            u["score"] = round(0.99 * min(cap), 4)


def _newer_over_replaced(rows: list[dict], asked: str | None) -> None:
    """A curated rule replaced by a newer release's entry (link_newer: "Combo" 0.5 -> "Combo in
    1.0: falls off after 6 s") ranks below it, unless the question names the older patch."""
    by_id = {r["id"]: r for r in rows}
    for old in rows:
        if asked and version_matches(old["patch"], asked):
            continue
        for nid in old["extra"].get("superseded_by_newer") or []:
            new = by_id.get(nid)
            if new is not None and new["score"] <= old["score"]:
                new["score"] = round(old["score"] * 1.01, 4)


def inherit_from_superseded(rows: list[dict]) -> None:
    """An official chunk linked from a mirror-derived curated entry (link_official) ranks at
    least as high as that entry did before its mirror demotion: the entry's title says what the
    question is about ("Totems: player pays skill cost"), while the official line sits in a long
    "Skill Changes" list that bm25 alone ranks low."""
    by_id = {r["id"]: r for r in rows}
    for r in rows:
        t = by_id.get((r["extra"].get("superseded_by_official") or {}).get("id"))
        if t is not None:
            t["score"] = max(t["score"], round(r["score"] / _W_MIRROR_STALE, 4))


def _official_first(rows: list[dict], wanted: str, terms: list[str], rare: set[str]) -> None:
    """"What changed in X" with X's official notes indexed: the best official chunk of X that is
    about the question (a line's subject or a bold name matches a query term) outranks every
    chunk that is not official — curated summaries of X, mirror text, guides, and the older
    wiki/curated rule the change applies to. Their scores are scaled down together, so their
    own order is kept."""
    about = [r["score"] for r in rows if is_official_note(r) and version_matches(r["patch"], wanted)
             and _named(r, terms, rare)]
    others = [r for r in rows if not is_official_note(r)]
    if not about or not others:
        return
    top, worst = max(about), max(r["score"] for r in others)
    if worst >= top:
        scale = 0.99 * top / worst
        for r in others:
            r["score"] = round(r["score"] * scale, 4)


def unmatched_names(query: str, hits: list[dict], path: Path | None = None) -> list[str]:
    """Capitalised rare words of the query (skill/boss/item names: "Fireball") that no hit is
    about (title, tags, aliases). Lets the caller say "nothing on Fireball itself" instead of
    presenting generic support notes as Fireball advice."""
    caps = {w.lower() for w in re.findall(r"\b[A-Z][A-Za-z']{3,}", query or "")}
    cand = [t for t in query_terms(query) if t in caps]
    if not cand:
        return []
    conn = connect(path)
    try:
        stats = term_stats(cand, conn)
    finally:
        conn.close()
    names = {w for h in hits for w in _name_words(h)}
    return [t for t in cand if stats[t][1] <= _RARE_DF and not any(_stem_eq(w, t) for w in names)]


def get_chunks(where: str, args: tuple = (), path: Path | None = None, order: str = "n") -> list[dict]:
    conn = connect(path)
    try:
        return [_row(r) for r in conn.execute(f"SELECT * FROM chunks WHERE {where} ORDER BY {order}", args)]
    finally:
        conn.close()


# --- supersession ---------------------------------------------------------------------------

def _ts(r: dict) -> datetime | None:
    return parse_iso(r.get("rev_timestamp"))


def is_newer(a: dict, b: dict) -> bool:
    """True if `a` was written for a later state of the game than `b`.

    Timestamps first (a 0.5 guide written after 0.5.5 shipped is not 'older' than 0.5.5 notes);
    falls back to major.minor patch when a timestamp is missing.
    """
    ta, tb = _ts(a), _ts(b)
    if ta and tb:
        return ta > tb
    va, vb = version_tuple(major_minor(a.get("patch", ""))), version_tuple(major_minor(b.get("patch", "")))
    return bool(va and vb and va > vb)


def _mentions(text: str, name: str, allow: frozenset[str] = frozenset()) -> bool:
    """Does `text` talk about `name` itself (plural allowed), not a longer name containing it?

    Hyphenated words ("attribute-conversion") and capitalised neighbours ("Riven Armour",
    "Armour Break", "Inevitable Critical Hits") do not count: patch notes are full of proper
    names that embed mechanics. Neighbours in `allow` (other words of the same subject, e.g.
    "Hits" next to "Critical") are not foreign names.
    """
    name = name.strip()
    if len(name) <= 3:
        return False

    def foreign(w: str | None) -> bool:
        return bool(w) and w[0].isupper() and w.lower().rstrip("s") not in allow and w.lower() not in allow

    for m in re.finditer(r"(?<![\w-])" + re.escape(name) + r"(?:s|es)?(?![\w-])", text, re.I):
        before = re.search(r"([A-Za-z][\w']*)[ *]+$", text[max(0, m.start() - 40):m.start()])
        after = re.match(r"[ *]+([A-Za-z][\w']*)", text[m.end():m.end() + 40])
        if foreign(before and before.group(1)) or foreign(after and after.group(1)):
            continue
        return True
    return False


def _subject(r: dict) -> list[str]:
    """Names a chunk is *about*: wiki page / curated entry title — not every link it contains.
    (Curated tags are only *terms*, see _subject_terms: one shared tag is a topic, not a rule.)"""
    if r["source_kind"] == "wiki" or r["id"].startswith("content:"):
        return [r["title"]]
    return r["entities"][:3]


_STOP_SUBJ = {"the", "and", "for", "with", "from", "per", "once", "default", "only", "does", "not",
              "how", "what", "your", "you", "use", "skill", "skills", "damage", "item", "items",
              "gem", "gems"}


def _subject_terms(r: dict) -> list[str]:
    """Significant words of a curated entry (title words + first tags); two of them must head a
    patch line before that line counts as changing the entry's rule."""
    if not r["id"].startswith("content:"):
        return []
    words = [w for w in re.findall(r"[a-z]+", r["title"].lower()) if len(w) > 3 and w not in _STOP_SUBJ]
    return list(dict.fromkeys([*words, *(t for t in r["tags"][:3] if len(t) > 3 and t not in _STOP_SUBJ)]))


# The grammatical subject of a patch-note line ends where the predicate starts.
_PREDICATE = re.compile(
    r"\b(?:now|no longer|is|are|was|were|has|have|had|can|cannot|will|won't|does|do|deals?|grants?|"
    r"causes?|gains?|gives?|appl(?:y|ies)|previously|instead|also|should|could|would|renamed|"
    r"removed|added|changed|fixed|replaced|reduced|increased)\b|[:;(—–]|\s-\s", re.I)


def _line_head(line: str) -> tuple[str, str]:
    """(leading bold name or '', subject phrase) of one patch-note line."""
    s = re.sub(r"^\s*(?:[-*•]\s+)+", "", line).strip()
    bold = re.match(r"\*\*([^*]+)\*\*", s)
    plain = s.replace("*", "")
    m = _PREDICATE.search(plain)
    head = plain[:m.start()] if m and m.start() > 0 else ("" if m else plain[:80])
    return (bold.group(1).strip() if bold else ""), re.sub(r"^the\s+", "", head.strip(), flags=re.I)


_MOD_SUBJECT = re.compile(r"\b(?:modifiers?|mods?|implicits?|affixes)\b", re.I)


def changes_subject(p: dict, r: dict) -> bool:
    return subject_line(p, r) is not None


def subject_line(p: dict, r: dict) -> str | None:
    """The line of patch chunk `p` that changes what chunk `r` is about, i.e. whose grammatical
    subject is r's subject ("" when p's subsystem heading is that subject); None if none does.

    A passing mention is not enough: "Inevitable Critical Hits granted by Forced Outcome",
    "Legacy of Bristleback (Rune): ... take a Critical Hit" or "Idle Hands (Unique Gloves): ...
    Weapon Set" change a notable, a rune and a unique — not the crit, poison or weapon-set rule.
    Wiki pages need their exact title; curated entries their title or two significant terms.
    """
    names = [n for n in _subject(r) if n]
    terms = _subject_terms(r)
    allow = frozenset(w for t in terms for w in t.split())
    heading = (p.get("section") or "").split(">")[-1].strip()
    if heading and any(heading.lower() in (n.lower(), n.lower() + "s") for n in names):
        return ""
    for line in (p.get("text") or "").splitlines():
        if not line.strip():
            continue
        bold, head = _line_head(line)
        if bold and not any(_mentions(bold, n, allow) and len(bold) <= len(n) + 2 for n in names + terms):
            continue                       # the line changes a named skill/item/notable
        if _MOD_SUBJECT.search(head) and not any(_MOD_SUBJECT.search(n) for n in names):
            continue                       # "Chance to … Daze … modifiers can no longer appear on
            #                                Jewels" changes where a mod rolls, not what Daze does
            #                                (a subject that is itself about modifiers still counts)
        if any(_mentions(head, n) for n in names) or sum(1 for t in terms if _mentions(head, t, allow)) >= 2:
            return line.strip()
    return None


def mark_supersession(results: list[dict]) -> None:
    """Annotate in place: a newer patch-notes chunk that changes what an older wiki/guide/curated
    chunk is about `supersedes` it; both stay in the results so conflicts remain visible."""
    notes = [r for r in results if r["source_kind"] == "patchnotes" and not r["id"].startswith("content:")]
    note_ids = {id(n) for n in notes}
    by_id = {r["id"]: r for r in results}
    for r in results:
        if id(r) in note_ids:
            continue
        off = ((r.get("extra") or {}).get("superseded_by_official") or {}).get("id")
        if off in by_id:                   # mirror-derived entry -> the official line (see link_official)
            r.setdefault("superseded_by", [])
            if off not in r["superseded_by"]:
                r["superseded_by"].append(off)
            by_id[off].setdefault("supersedes", [])
            if r["id"] not in by_id[off]["supersedes"]:
                by_id[off]["supersedes"].append(r["id"])
        for p in notes:
            line = subject_line(p, r) if is_newer(p, r) else None
            if line is not None:
                if line:
                    p.setdefault("changed_line", line)
                p.setdefault("supersedes", [])
                if r["id"] not in p["supersedes"]:
                    p["supersedes"].append(r["id"])
                r.setdefault("superseded_by", [])
                if p["id"] not in r["superseded_by"]:
                    r["superseded_by"].append(p["id"])
    # Curated entries about the same subject from different patches (e.g. 0.5 vs 1.0 crafting):
    # same title, the same named entity (see _same_entity), or the older entry names the newer
    # one ("stops working in 1.0, see p10-…"). Shared tags are topics, not rules: "charm, belt"
    # on "Charms cannot be pressed manually" and "Max Charm slots 6" made a valid rule look
    # superseded. A PoE1-trap rule is superseded only by name (title or id reference).
    cur = [r for r in results if r["id"].startswith("content:")]
    for a in cur:
        for b in cur:
            if a is b or not _newer(a, b):
                continue
            linked = (a["title"].lower() == b["title"].lower() or a["id"] in _refs(b)
                      or a["id"] in ((b.get("extra") or {}).get("superseded_by_newer") or []))
            if not linked and "trap" not in (a.get("category"), b.get("category")):
                linked = _same_entity(a, b)
            if linked:
                b.setdefault("superseded_by", [])
                if a["id"] not in b["superseded_by"]:
                    b["superseded_by"].append(a["id"])


def _entity_head(r: dict) -> set[str]:
    """Significant words of what a curated entry is named after: its title up to the predicate
    or the first ':' / '(' ("Fracturing Orb", "Poison", "Infernalist", "Reforging Bench"),
    plus its aliases. Version labels and numbers are not names."""
    head = re.split(r"[:;(—–]|\s-\s|\s->\s", r.get("title") or "", maxsplit=1)[0]
    m = _PREDICATE.search(head)
    if m and m.start() > 0:
        head = head[:m.start()]
    return {w for w in re.findall(r"[a-z]+", head.lower())
            if len(w) > 3 and w not in _STOP_SUBJ and w not in _STOP_TITLE and w not in _GENERIC_HEAD}


# Title words that name a topic, not an entity ("Mod tier changes" is not about waystone tiers).
_GENERIC_HEAD = {"more", "less", "base", "tier", "tiers", "modifier", "modifiers", "rules", "rule",
                 "build", "builds", "league", "endgame", "crafting", "currency", "support", "supports",
                 "passive", "tree", "mechanic", "mechanics", "summary", "what", "when", "where", "which",
                 "works", "best", "start", "starter", "max", "maximum", "better", "fewer", "life", "mana",
                 "new", "removed", "nerfs", "buffs"}


_NAME_CUT = re.compile(r"[:;]")
_VERSION_ONLY = re.compile(r"^[\s\d.vx]*$|^\s*(?:patch|poe2?)?\s*[\d.]+\s*$", re.I)


def _named_after(r: dict) -> list[str]:
    """Words of what an entry is NAMED: its title up to the first ':' (a title that starts with a
    bare version label, "1.0: Combo...", uses the next part) plus its aliases. A word
    the title only lists after the colon is not its name: "UI: trade market filters, ... Waystone
    monster level tooltip" is a UI note, not a Waystone entry (CL-4: it superseded the waystone
    mod-danger rule)."""
    parts = _NAME_CUT.split(r.get("title") or "")
    head = next((p for p in parts if p.strip() and not _VERSION_ONLY.match(p)), "")
    names = [head, *((r.get("extra") or {}).get("aliases") or [])]
    return re.findall(r"[a-z]+", " ".join(names).lower())


def _same_entity(a: dict, b: dict) -> bool:
    """One entry's named entity (all of its head words) appears in the other's title or aliases,
    and the two share a tag (a topic check, so "Poison" the ailment and a "Poison" unique name
    from another field do not link)."""
    name_words = _named_after
    if not any(_stem_eq(s, t) for s in a.get("tags") or [] for t in b.get("tags") or []):
        return False
    def same(w: str, h: str) -> bool:      # a name, not a stem: "Fractured mods" is not the Fracturing Orb
        return w == h or w.rstrip("s") == h.rstrip("s")

    for x, y in ((a, b), (b, a)):
        head, words = _entity_head(x), name_words(y)
        if head and all(any(same(w, h) for w in words) for h in head):
            return True
    return False


_ID_REF = re.compile(r"(?<![\w-])[a-z0-9]+(?:-[a-z0-9]+)+(?![\w-])")


def _refs(r: dict) -> set[str]:
    """Chunk ids of curated entries a curated chunk names in its text (candidates only: callers
    match them against real ids)."""
    if not r["id"].startswith("content:"):
        return set()
    return {"content:" + m for m in _ID_REF.findall(r["text"] or "")}


def _newer(a: dict, b: dict) -> bool:
    va, vb = version_tuple(major_minor(a["patch"])), version_tuple(major_minor(b["patch"]))
    return bool(va and vb and va > vb)


def newer_curated(results: list[dict], path: Path | None = None) -> list[dict]:
    """Newer-patch curated entries that the top curated hits point to by id — a 0.5 recipe whose
    note says "stops working in 1.0, see p10-…" must bring the 1.0 entry along even if the 1.0
    entry did not rank."""
    have = {r["id"] for r in results}
    want: dict[str, dict] = {}
    for r in results[:4]:
        for cid in _refs(r) - have:
            want.setdefault(cid, r)
    if not want:
        return []
    rows = get_chunks(f"id IN ({','.join('?' * len(want))})", tuple(want), path=path)
    return [c for c in rows if _newer(c, want[c["id"]])]


def newer_entries(results: list[dict], path: Path | None = None) -> list[dict]:
    """Newer-release entries that replace curated hits (link_newer), fetched even when they did
    not rank: "how does combo work" must show "Combo in 1.0: 6 s" next to the 0.5 "8 s" rule."""
    have = {r["id"] for r in results}
    want = list(dict.fromkeys(n for r in results for n in (r["extra"].get("superseded_by_newer") or [])[:1]
                              if n not in have))
    if not want:
        return []
    rows = {c["id"]: c for c in get_chunks(f"id IN ({','.join('?' * len(want))})", tuple(want), path=path)}
    return [rows[i] for i in want if i in rows]


def official_for(results: list[dict], path: Path | None = None) -> list[dict]:
    """Official patch-note chunks that supersede mirror-derived curated hits (see link_official),
    fetched even when they did not rank, each with the line that names the entry."""
    have = {r["id"] for r in results}
    want: dict[str, str] = {}
    for r in results:
        link = r["extra"].get("superseded_by_official") or {}
        if link.get("id") and link["id"] not in have:
            want.setdefault(link["id"], link.get("line") or "")
    if not want:
        return []
    rows = get_chunks(f"id IN ({','.join('?' * len(want))})", tuple(want), path=path)
    for p in rows:
        if want[p["id"]]:
            p["changed_line"] = want[p["id"]]
    return rows


def older_referencing(rows: list[dict], path: Path | None = None) -> None:
    """Annotate curated patch entries in place with the older curated entries that name them
    (`supersedes`): patch_changes then shows which 0.5 advice a 1.0 change breaks."""
    for r in rows:
        if not r["id"].startswith("content:"):
            continue
        eid = r["id"].removeprefix("content:")
        older = [o["id"] for o in get_chunks("id LIKE 'content:%' AND id != ? AND text LIKE ?",
                                             (r["id"], f"%{eid}%"), path=path)
                 if r["id"] in _refs(o) and _newer(r, o)]
        if older:
            r["supersedes"] = sorted(set(r.get("supersedes", [])) | set(older))


def newer_patch_notes(results: list[dict], limit: int = 3, path: Path | None = None) -> list[dict]:
    """Patch-note chunks newer than the top wiki/guide hits that mention their subject — fetched
    even when they did not rank, because "the wiki says X, but 0.5.5 changed it" is the answer."""
    found: dict[str, dict] = {}
    for r in [x for x in results if x["source_kind"] != "patchnotes"][:4]:
        for s in _subject(r)[:1]:
            if len(s) <= 3:
                continue
            phrase = '"' + s.replace('"', " ") + '"'
            for p in search(s, match=phrase, source_kinds=("patchnotes",), limit=6, path=path):
                if p["id"] in found or p["id"].startswith("content:") or not is_newer(p, r):
                    continue               # curated summaries are not patch notes
                line = subject_line(p, r)
                if line is not None:
                    p["changed_line"] = line
                    found[p["id"]] = p
    out = sorted(found.values(), key=lambda p: p.get("rev_timestamp") or "", reverse=True)
    return out[:limit]


_QVER_STRIP = re.compile(r"\b(?:in|for|since|patch)?\s*\d+\.\d+(?:\.\d+[a-z]?)?\b", re.I)
_HISTORY_HEAD = re.compile(r"^#+\s*version history\b", re.I)
_VERSION_LINE = re.compile(r"^version\s+\d+\.\d+[\w.]*\s*:?\s*$", re.I)
_HISTORY_Q = re.compile(r"\b(history|changed?|changes|version|patch|was|used to|before|previously)\b"
                        r"|\d\.\d|измен|раньше|было|верси|патч", re.I)


def excerpt(text: str, query: str, max_chars: int = 600) -> str:
    """Paragraph with the most query-term hits (prefix match so 'conversion' finds 'converted').

    The definition wins over the changelog: wiki "Version history" bullets ("sources of Daze
    Buildup have been replaced…") are used only when no other paragraph matches or the question
    asks what changed — and then carry their "Version x.y:" label, so a 0.1 change is not read
    as the current rule. Ties go to the earliest paragraph (the page intro). Image-gallery
    lines ("File:…") are skipped."""
    terms = [t[:6] for t in query_terms(query) if len(t) > 2]
    paras: list[tuple[str, bool]] = []         # (paragraph, is_history)
    history, version = False, ""
    for p in (p.strip() for p in re.split(r"\n\s*\n|\n(?=#|- )", text or "")):
        if not p:
            continue
        if _HISTORY_HEAD.match(p):
            history = True
            p = _HISTORY_HEAD.sub("", p).strip()
            if not p:
                continue
        elif p.startswith("#"):
            history = False
        if _VERSION_LINE.match(p):             # "Version 0.3.0:" lines exist only in changelogs
            history, version = True, p.rstrip(":").strip()
            continue
        if p.lower().startswith("file:"):
            continue
        if history and version:
            p = f"{version}: {p.lstrip('- ').strip()}"
        paras.append((p, history))
    if not paras:
        return ""
    asks_history = bool(_HISTORY_Q.search(query or ""))
    # The paragraph (bullet) that holds the query's name wins: "Ice Shot: … 7 Projectiles", not
    # the Escape Shot line above it, and "Rapid Attacks II: 20%" not the section's first bullet.
    # Order: whole phrase present > more distinct terms at word starts > raw prefix hits.
    phrase = re.sub(r"\s+", " ", _QVER_STRIP.sub(" ", query or "")).strip().lower()
    phrase_re = (re.compile(r"(?<![\w-])" + re.escape(phrase) + r"(?![\w-])")
                 if len(phrase) >= 4 and " " in phrase or len(phrase) >= 5 else None)
    starts = [re.compile(r"(?<![\w-])" + re.escape(t)) for t in terms]

    def hits(p: str) -> tuple[int, int, int]:
        pl = p.lower()
        return (1 if phrase_re and phrase_re.search(pl) else 0, sum(1 for s in starts if s.search(pl)),
                sum(pl.count(t) for t in terms))

    pool = [p for p, h in paras if not h] or [p for p, _ in paras]
    best = max(pool, key=hits) if terms else pool[0]
    if asks_history or not any(hits(best)):
        hist = [p for p, h in paras if h]
        alt = max(hist, key=hits) if hist and terms else None
        if alt and hits(alt) > hits(best):
            best = alt
    if len(best) > max_chars and terms:
        # A long bullet with nested sub-bullets ("Gemling Legionnaire: … - Ice Shot: …"): start
        # at the matching line, keeping the parent line's head for context.
        lines = best.splitlines()
        i = max(range(len(lines)), key=lambda k: hits(lines[k]))
        if i > 0 and any(hits(lines[i])):
            head = lines[0] if len(lines[0]) <= 120 else lines[0][:120].rsplit(" ", 1)[0] + " …"
            best = head + "\n" + "\n".join(lines[i:])
    return best if len(best) <= max_chars else best[:max_chars].rsplit(" ", 1)[0] + " …"
