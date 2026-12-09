"""Knowledge-base tools: PoE2 mechanics with sources, PoE1 traps, patch changes, KB upkeep.

Outputs are compact (summary + short excerpt); full text only with detail=True, to keep the
calling model's context small. Every fact carries patch, source kind, confidence and URL.
"""

from __future__ import annotations

import json
import re
from collections import Counter

from poe2mcp.kb import glossary, index, patchnotes, state, watch
from poe2mcp.kb.model import CONFIDENCES, query_terms, query_version, version_matches, version_tuple

_DETAIL_CHARS = 4000
# mechanics_explain default budget: ~2.5k chars of JSON for 3 results + traps.
_COMPACT_EXCERPT, _COMPACT_TEXT, _COMPACT_LINE = 300, 260, 160
_COMPACT_BUDGET = 2400                 # headroom: CRLF consoles and wrappers add ~3%
MIRROR_NOTE = "unofficial mirror (machine-translated; may contain Chinese terms)"
_CJK = re.compile(r"[　-〿㐀-䶿一-鿿＀-￯]+[,，]?\s*")


def _prepare() -> None:
    index.ensure_fresh()
    watch.maybe_start_check()


def _is_mirror(r: dict) -> bool:
    x = r["extra"]
    return bool(x.get("unofficial_mirror")) or (r["source_kind"] == "patchnotes" and not x.get("official", True))


def _strip_cjk(text: str) -> str:
    """Mirror text carries Chinese names next to the English ones ('*(光阴虚度, Unique Gloves)*')."""
    text = _CJK.sub("", text or "")
    return re.sub(r"\*?\(\s*\)\*?", "", text)


def _cut(s: str | None, n: int) -> str | None:
    if not s or len(s) <= n:
        return s
    return s[:n].rsplit(" ", 1)[0] + " …"


_FORMULA_CATEGORIES = ("mechanic", "hidden", "trap")
_WIKI_FORMULA = re.compile(r"\[formula:\s*(.+?)\]\s*(?:$|[ .,;])")
_FORMULA_LINE = re.compile(r"=.*(?:/|\*|·|×|\^|\\over)")


def _formulas(text: str, summary: str, max_chars: int = 220) -> str | None:
    """The formula lines of a mechanic passage (wiki `[formula: …]` or a curated detail line
    like "Required armour: A = DR * 10 * D / (1 - DR)"), so the compact answer carries the math
    that used to need detail=true. Lines already in the summary are skipped."""
    found: list[str] = []
    for ln in (text or "").splitlines():
        s = ln.strip().lstrip("-* ").strip()
        if not s or s in summary:
            continue
        wiki = [m.group(1).strip() for m in _WIKI_FORMULA.finditer(s)]
        if wiki:
            found += [w for w in wiki if "=" in w]
        elif _FORMULA_LINE.search(s) and len(s) <= 160:
            found.append(s)
    out = " | ".join(dict.fromkeys(found))
    return _cut(out, max_chars) if out else None


def _conf(r: dict) -> str:
    """One confidence scale in every KB output: verified | likely | unverified (anything else,
    e.g. a hand-edited row, reads as unverified rather than leaking a new vocabulary)."""
    c = (r.get("confidence") or "").strip().lower()
    return c if c in CONFIDENCES else "unverified"


def _hit(r: dict, query: str, detail: bool, compact: bool = False) -> dict:
    """One result. compact=True (mechanics_explain default) keeps every fact-bearing field but
    trims text: summary/rule <= 300 chars, excerpt <= 350, no section/category duplicates."""
    x = r["extra"]
    mirror = _is_mirror(r)
    out = {"id": r["id"], "title": r["title"], "section": r["section"], "patch": r["patch"] or None,
           "source": r["source_kind"], "confidence": _conf(r), "url": r["url"],
           "category": r["category"]}
    if compact:
        if r["section"] in (r["category"], "") or r["source_kind"] != "wiki":
            out.pop("section")
        if r["source_kind"] == "wiki":           # "wiki:<title>:n" already names the page
            out.pop("title")
        out.pop("category")
    n = _COMPACT_TEXT if compact else 10_000
    if x.get("summary"):
        out["summary"] = _cut(x["summary"], n)
    if x.get("correct_rule"):
        out["poe2_rule"] = _cut(x["correct_rule"], n)
        out["poe1_belief_wrong"] = _cut(x.get("wrong_belief"), n)
    if x.get("poe1_difference") and not compact:      # compact: the poe1_traps block covers it
        out["poe1_difference"] = x["poe1_difference"]
    if x.get("conflicts"):
        out["conflicts"] = _cut(x["conflicts"], 150 if compact else n)
    if not x.get("summary") or detail:
        if detail:
            out["text"] = r["text"][:_DETAIL_CHARS]
        else:
            out["excerpt"] = index.excerpt(r["text"], query, max_chars=_COMPACT_EXCERPT if compact else 600)
    if not detail and r["category"] in _FORMULA_CATEGORIES:
        f = _formulas(r["text"], x.get("summary") or "")
        if f and f not in (out.get("excerpt") or ""):
            out["formula"] = f
    if mirror:
        for k in ("excerpt", "text", "summary"):
            if out.get(k):
                out[k] = _strip_cjk(out[k])
        out["note"] = MIRROR_NOTE
    if x.get("needs_update"):
        out["note"] = "wiki section flagged {{update}}: may be outdated"
    if x.get("official_notes"):
        _official_note(out, x, compact)
    if x.get("superseded_by_newer"):
        out["outdated"] = _outdated(r)
    if x.get("dev_refs") and detail:
        out["dev_refs"] = x["dev_refs"]
    if detail and len(x.get("sources") or []) > 1:
        out["sources"] = x["sources"]
    for k in ("supersedes", "superseded_by"):
        if r.get(k):
            out[k] = r[k]
    if r.get("changed_line") and not compact:
        out["changed_line"] = r["changed_line"]
    if r.get("rev_timestamp") and (not compact or not r["patch"]):
        out["date"] = r["rev_timestamp"][:10]      # unknown patch: the date is the only age signal
    return out


def _outdated(r: dict) -> str:
    """A rule a newer release's entry replaces (index.link_newer): its numbers are not current."""
    new = r["extra"]["superseded_by_newer"]
    return (f"OUTDATED: patch {r['patch'] or '?'} values; replaced by newer entry {new[0].removeprefix('content:')}"
            + (f" (+{len(new) - 1} more)" if len(new) > 1 else "") + " — answer with the newer values")


def _official_note(out: dict, x: dict, compact: bool) -> None:
    """A curated entry built from the unofficial mirror, for a release whose official notes are
    now indexed: say so, and link the official line about the same thing when there is one."""
    v = x["official_notes"]
    link = x.get("superseded_by_official")
    if link:
        out["superseded_by_official"] = {"id": link["id"], "patch": link.get("patch"),
                                         "line": _cut(link.get("line"), _COMPACT_LINE if compact else 400)}
        out["note"] = (f"SUPERSEDED by official {v} notes (entry is from an unofficial mirror)" if compact else
                       f"SUPERSEDED by official {v} patch notes (superseded_by_official); this entry was "
                       "written from an unofficial mirror — where they differ, the official line wins")
    else:
        out["note"] = (f"unofficial-mirror entry; official {v} notes exist: "
                       f"patch_changes(version=\"{v}\", query=…)")


def _size(out: dict) -> int:
    # The MCP SDK sends dict results as indent=2 JSON text; measure what the model will read.
    return len(json.dumps(out, ensure_ascii=False, indent=2))


def _fit(out: dict, budget: int) -> dict:
    """Keep the default answer within `budget` chars: shorten result texts, then drop the weaker
    extra newer note / trap, then shorten again, trim id lists and titles. Only if all that is not
    enough are the lowest-ranked results dropped (never below 3), with a `trimmed` note."""
    def shrink(n: int, keys=("excerpt", "summary", "conflicts", "poe2_rule")) -> None:
        for r in out["results"] + out.get("poe1_traps", []):
            for k in keys:
                if r.get(k):
                    r[k] = _cut(r[k], n)

    shown = {r["id"] for r in out["results"]}
    if out.get("newer_patch_notes"):               # a mirror entry whose official line is shown adds nothing
        out["newer_patch_notes"] = [n for n in out["newer_patch_notes"]
                                    if (n.get("superseded_by_official") or {}).get("id") not in shown]
        if not out["newer_patch_notes"]:
            out.pop("newer_patch_notes")
    for r in out["results"]:
        link = r.get("superseded_by_official")
        if link and link["id"] in shown:           # the official chunk itself is a result
            link.pop("line", None)
    for n in (220, 180):
        if _size(out) > budget:
            shrink(n)
    for key in ("newer_patch_notes", "poe1_traps"):
        while _size(out) > budget and len(out.get(key) or []) > 1:
            out[key].pop()
    for n in (130, 100):
        if _size(out) > budget:
            shrink(n, ("excerpt", "summary", "conflicts", "poe2_rule", "poe1_belief_wrong"))
    if _size(out) > budget:              # a trap's summary restates its rule; the PoE1 belief is context
        for r in out["results"]:
            if r.get("poe2_rule"):
                r.pop("summary", None)
                r.pop("poe1_belief_wrong", None)
    if _size(out) > budget:              # one newer id is enough to say "check the newer entry"
        for r in out["results"]:
            for k in ("superseded_by", "supersedes"):
                if len(r.get(k) or []) > 1:
                    r[k] = r[k][:1] + [f"+{len(r[k]) - 1} more"]
    if _size(out) > budget:
        shrink(80, ("excerpt", "summary", "conflicts", "poe2_rule", "poe1_belief_wrong", "title"))
    if _size(out) > budget:              # the mirror caveat once in full, then a back-reference
        seen = False
        for r in out["results"]:
            if r.get("note") == MIRROR_NOTE:
                if seen:
                    r["note"] = "unofficial mirror"
                seen = True
    trimmed = 0
    while _size(out) > budget and len(out["results"]) > 3:
        out["results"].pop()           # last resort: the weakest hits, and say so
        trimmed += 1
    if trimmed:
        out["trimmed"] = f"{trimmed} lower-ranked result(s) dropped for size; detail=true shows all"
    return out


def _brief(r: dict, query: str) -> dict:
    """id + one line: enough for the model to know a newer note exists and fetch it if needed.
    The line is the one that changes the older passage's subject, when known."""
    line = (r.get("changed_line") or r["extra"].get("summary")
            or index.excerpt(r["text"], query, max_chars=_COMPACT_LINE))
    line = " ".join((line or "").replace("*", "").lstrip("- ").split())
    out = {"id": r["id"], "patch": r["patch"] or None, "source": r["source_kind"], "confidence": _conf(r),
           "line": _cut(_strip_cjk(line) if _is_mirror(r) else line, _COMPACT_LINE)}
    if _is_mirror(r):
        out["note"] = MIRROR_NOTE
    if r["extra"].get("official_notes"):
        _official_note(out, r["extra"], compact=True)
    return out


def _trap(r: dict, compact: bool = False) -> dict:
    x = r["extra"]
    out = {"id": r["id"], "title": r["title"], "poe1_belief_wrong": x.get("wrong_belief"),
           "poe2_rule": x.get("correct_rule") or x.get("summary"), "patch": r["patch"],
           "confidence": _conf(r), "source": r["source_kind"], "url": r["url"]}
    if x.get("conflicts"):            # an unverified part of the rule must travel with the rule
        out["conflicts"] = x["conflicts"]
    if x.get("superseded_by_newer"):
        out["outdated"] = _outdated(r)
    if compact:                     # the rule is the point; title, belief and url are context
        for k in ("title", "url"):
            out.pop(k)
        out["poe1_belief_wrong"] = _cut(out["poe1_belief_wrong"], 80)
        out["poe2_rule"] = _cut(out["poe2_rule"], 200)
        if out.get("conflicts"):
            out["conflicts"] = _cut(out["conflicts"], 150)
    return out


_OFFICIAL_FLOOR = 0.25


def _official_first(rows: list[dict]) -> list[dict]:
    """patch_changes(query=…): GGG's own notes lead — every official chunk scoring at least
    _OFFICIAL_FLOOR of the best official one comes before curated summaries and mirror text
    (a mirror-derived entry said "Poison 3s" where the official notes say 4s). Weaker official
    matches (one incidental word) keep their place by score."""
    off = [r for r in rows if index.is_official_note(r)]
    if not off:
        return rows
    floor = _OFFICIAL_FLOOR * max(r["score"] for r in off)
    lead = [r for r in off if r["score"] >= floor]
    lead_ids = {r["id"] for r in lead}
    return lead + [r for r in rows if r["id"] not in lead_ids]


def _in_subsystem(r: dict, s: str, terms: list[str] | None = None) -> bool:
    """Subsystem filter: the chunk's own subsystem, a curated tag, or any level of its section
    path ("Item Changes > Currency" is crafting as well as items). With a query, also a line of
    the chunk that names a query term and is itself about the subsystem: "New Ascendancy: The
    Knight" sits under "New Class: The Duelist" but is an ascendancy line."""
    if r["extra"].get("subsystem") == s or s in r["tags"]:
        return True
    parts = [p.strip() for p in (r["section"] or "").split(">") if p.strip()]
    if any(s in p.lower() or patchnotes.subsystem_of(p) == s for p in parts):
        return True
    if not terms or r["source_kind"] != "patchnotes" or r["id"].startswith("content:"):
        return False
    # The query word itself is removed before classifying: "Knight" is an ascendancy name, so
    # "Legacy of the Smiling Knight Rune" would otherwise count as an ascendancy line.
    words = [re.compile(r"(?<![\w-])" + re.escape(t) + r"[\w'’-]*", re.I) for t in terms]
    for ln in (r["text"] or "").splitlines():
        if any(p.search(ln) for p in words):
            rest = ln
            for p in words:
                rest = p.sub(" ", rest)
            if patchnotes.subsystem_of(rest) == s:
                return True
    return False


_W_PHRASE = 1.5


def _phrase_re(q: str):
    """Word-bounded whole query ("Ice Shot", "Rapid Attacks II"), when it is a name-like phrase."""
    p = " ".join(q.split())
    if len(p) < 4 or len(p.split()) > 5:
        return None
    return re.compile(r"(?<![\w-])" + re.escape(p) + r"(?![\w-])", re.I)


def _subsystem_free(query: str, s: str) -> str:
    """The query minus words that only repeat the subsystem ("Knight ascendancy" with
    subsystem=ascendancy is "Knight"): such a word matches every chunk of the subsystem."""
    key = s.lower()[:5]
    kept = [w for w in query.split() if not (len(key) >= 4 and w.lower()[:5] == key) and w.lower() != s.lower()]
    return " ".join(kept) if kept else query


# Default patch_changes view ("what changed in 1.0", no query/subsystem): headline sections
# first — campaign, new classes, the league, the full-release intro (Early Access closure) —
# then the big system sections, then item/skill lists, then UI/MTX/bug fixes.
_HEADLINE = re.compile(r"campaign|new class|conquerors|\bleague\b|full release|early access|"
                       r"new platforms|\bacts?\b", re.I)
_MAJOR = re.compile(r"player changes|passive skill tree|ascendancy changes|other new skills|"
                    r"endgame changes|league changes|atlas", re.I)
_MINOR = re.compile(r"bug ?fix|microtransaction|user interface|\bmtx\b|audio", re.I)
_HEADLINE_TAGS = {"campaign", "new-class", "league", "early-access", "acts", "headline", "classes"}


def _overview_tier(r: dict) -> int:
    if index.is_official_note(r) or (r["source_kind"] == "patchnotes" and not r["id"].startswith("content:")):
        top = (r["section"] or "").split(">")[0].strip()
        main_file = bool(re.fullmatch(r"\d+\.\d+\.\d+[a-z]?", r["patch"] or ""))
        if _MINOR.search(top):
            return 3
        if _MAJOR.search(top):                       # "League Changes" is a list, not the league
            return 1
        return 0 if (top.lower() == "general" and main_file) or _HEADLINE.search(top) else 2
    return 1 if _HEADLINE_TAGS & set(r["tags"]) else 2


_DUP_STOP = {"the", "and", "for", "with", "now", "new", "in", "to", "of", "is", "are", "was", "from"}


def _title_words(title: str) -> set[str]:
    """Significant title words, cut to 6 letters ("fracturable"/"fracturing" -> "fractu")."""
    return {w[:6] for w in re.findall(r"[a-z]+", (title or "").lower()) if len(w) > 2 and w not in _DUP_STOP}


def _same_title(a: str, b: str) -> bool:
    """Two curated summaries of one change: titles share at least half their words
    ("Fracturing Orb in 1.0: needs 4 fracturable mods…" / "Fracturing Orb requires 4 fracturable
    modifiers…"), not merely one topic word ("reforging")."""
    wa, wb = _title_words(a), _title_words(b)
    return bool(wa and wb) and len(wa & wb) / len(wa | wb) >= 0.5


def _page(rows: list[dict], limit: int) -> list[dict]:
    """The first `limit` rows with curated near-duplicates folded into the first one (same named
    entity, e.g. 'Reforging Bench renamed to the Forgemaster's Bench' twice): the dropped ids
    are listed in `duplicates` on the kept row."""
    page: list[dict] = []
    for r in rows:
        if len(page) >= limit:
            break
        if r["id"].startswith("content:"):
            dup = next((p for p in page if p["id"].startswith("content:")
                        and index.major_minor(p["patch"]) == index.major_minor(r["patch"])
                        and _same_title(p["title"], r["title"])), None)
            if dup is not None:
                dup.setdefault("duplicates", []).append(r["id"])
                continue
        page.append(r)
    return page


# kb_status field guide: the caller sees numbers without knowing which ones need action.
_STATUS_HELP = {
    "indexed_at": "when kb.db was last rebuilt from data/content + data/raw (auto on file change)",
    "by_source / by_category / documents": "indexed chunks per source kind / category / input files",
    "content.errors": "curated entries SKIPPED by validation (see validation_errors: file, id, reason) "
                      "— fix the YAML, the index picks it up automatically",
    "content.warnings": "entries kept but imperfect (missing details/tags, unquoted patch …); "
                        "harmless for answers",
    "load_errors": "raw files (patch notes, wiki, reddit) that failed to parse",
    "latest_patch_indexed": "newest patch version among indexed patch notes (official or mirror)",
    "latest_official_patch": "newest version from official GGG forum threads",
    "official_1_0_notes": "false = 1.0 facts come from an unofficial mirror / curated notes (<= likely)",
    "wiki_last_crawl / last_patch_check": "when wiki pages / the official forum were last fetched",
    "if stale": "kb_check_patches fetches new patch notes; kb_reindex rebuilds the index now; "
                "wiki pages: `uv run python -m poe2mcp.kb crawl-wiki-incremental` (network)",
}


def _search_terms(query: str) -> list[str]:
    """English terms plus the untranslated Russian stems that searched Russian aliases ("циклон*")."""
    return query_terms(query) + [s + "*" for s in glossary.untranslated(query)]


def _missing_note(query: str, hits: list[dict]) -> str | None:
    """Say so when a named skill/boss/item in the query has no entry of its own, so generic
    hits ("support gem rules") are not presented as advice about that name."""
    missing = index.unmatched_names(query, hits)
    if not missing:
        return None
    return (f"No entry is about {', '.join(missing)}; results match the other words only. "
            "Skill gem stats/supports: gem_info; uniques: unique_info; passives: passive_info.")


def _empty_note(query: str, terms: list[str], hits: list[dict]) -> str | None:
    """Explain an empty (or term-less) search instead of returning a bare count 0, which an
    agent reads as "the KB knows nothing": say which terms were searched and how to retry."""
    if hits:                    # e.g. a Russian alias ("Циклон") found with no English term
        return None
    asked = query_version(query)
    if not terms and asked:
        return (f"The query has no searchable words besides the version {asked}. Name a topic "
                f"(\"poison in {asked}\") or use patch_changes(version=\"{asked}\") for the whole patch.")
    if not terms or all(t.isdigit() for t in terms):
        if glossary.has_cyrillic(query):
            return ("No known PoE2 term in the Russian question (RU->EN glossary found none). Retry in "
                    "English with PoE2 terms before concluding it is unknown; never fall back to PoE1.")
        return "Only numbers in the query; add the mechanic/item/boss name to search for."
    if glossary.has_cyrillic(query):
        return ("Nothing matched the Russian question even after RU->EN term expansion "
                f"({', '.join(terms)}). Retry in English with PoE2 terms before concluding it is "
                "unknown; never fall back to PoE1.")
    return None


def _warning_kinds(warnings: list[dict], top: int = 6) -> dict[str, int]:
    """Validation warnings grouped by reason with ids/indices/values masked."""
    kinds = Counter(re.sub(r"\[\d+\]|'[^']*'|\"[^\"]*\"|\b\d+(\.\d+)?\b", "…", w.get("reason", ""))
                    for w in warnings)
    return dict(kinds.most_common(top))


def register(mcp) -> None:
    @mcp.tool()
    async def mechanics_explain(question: str, limit: int | None = None, detail: bool = False) -> dict:
        """How a PoE2 mechanic works, from patch notes/wiki/curated notes (not PoE1) + PoE1 traps.
        question: EN or RU. detail: full passages (~4-9k chars instead of ~2.5k)."""
        _prepare()
        limit = max(1, min(limit or (5 if detail else 3), 12))
        traps = index.search(question, category="trap", mechanic=True, limit=3 if detail else 2)
        if traps:                                   # drop weak trap matches (other topics)
            traps = [t for t in traps if t["score"] >= (0.5 if detail else 0.85) * traps[0]["score"]]
        trap_ids = {t["id"] for t in traps}
        # Traps are shown once, in their own block; results are filled with other sources.
        hits = [h for h in index.search(question, mechanic=True, limit=limit + 3, demote_builds=True)
                if h["id"] not in trap_ids][:limit]
        # A 0.5 rule a 1.0 entry replaces ("Combo: 8 s" -> "Combo in 1.0: 6 s"): the 1.0 entry is a
        # result of its own, placed right before the rule it replaces (index.link_newer).
        replacing = {r["id"]: r for r in index.newer_entries(hits + traps)}
        if replacing:
            ordered: list[dict] = []
            for h in hits + [t for t in traps if (t["extra"].get("superseded_by_newer") or [""])[0] in replacing]:
                nid = (h["extra"].get("superseded_by_newer") or [""])[0]
                if nid in replacing and nid not in {o["id"] for o in ordered}:
                    ordered.append(replacing[nid])
                if h["id"] not in trap_ids:
                    ordered.append(h)
            hits = ordered
        newer = index.official_for(hits) + index.newer_curated(hits)
        newer += [n for n in index.newer_patch_notes(hits, limit=3 if detail else 2)
                  if n["id"] not in {x["id"] for x in newer}]
        pool = hits + [n for n in newer if n["id"] not in {h["id"] for h in hits}]
        index.mark_supersession(pool)
        compact = not detail
        out = {"question": question,
               "results": [_hit(r, question, detail, compact=compact) for r in hits],
               "poe1_traps": [_trap(t, compact=compact) for t in traps]}
        if glossary.has_cyrillic(question):
            out["search_terms"] = _search_terms(question)
        extra_newer = [n for n in newer if n["id"] not in {h["id"] for h in hits}]
        if extra_newer:
            out["newer_patch_notes"] = [_hit(n, question, detail) if detail else _brief(n, question)
                                        for n in extra_newer]
        if not hits:
            out["note"] = (_empty_note(question, query_terms(question), hits)
                           or "No PoE2 source found. Do not answer from PoE1 knowledge; say it is unknown.")
        else:
            out["guidance"] = ("Answer from these PoE2 sources only; newer patch wins; on conflict state both "
                               "with their patch." + ("" if detail else " detail=true: full text."))
            note = _missing_note(question, hits)
            if note:
                out["note"] = note
        return out if detail else _fit(out, _COMPACT_BUDGET)

    @mcp.tool()
    async def kb_search(query: str, category: str | None = None, patch: str | None = None,
                        limit: int = 5, detail: bool = False) -> dict:
        """Search the PoE2 knowledge base (curated notes, wiki, patch notes, reddit).
        category: farming|boss|progression|crafting|mechanic|trap|hidden|build|economy|league|patch|
        community. patch: "0.5", "1.0" (prefix match)."""
        _prepare()
        hits = index.search(query, category=category, patch=patch, limit=max(1, min(limit, 25)))
        index.mark_supersession(hits)
        out = {"query": query, "count": len(hits),
               "results": [_hit(r, query, detail, compact=not detail) for r in hits]}
        terms = query_terms(query)
        if glossary.has_cyrillic(query):
            out["search_terms"] = _search_terms(query)
        asked = query_version(query)
        if asked and not patch:
            out["version_boost"] = asked
        note = _empty_note(query, terms, hits) or _missing_note(query, hits)
        if note:
            out["note"] = note
        return out if detail else _fit(out, _COMPACT_BUDGET)

    @mcp.tool()
    async def poe1_traps(topic: str | None = None, limit: int | None = None, detail: bool = False) -> dict:
        """PoE1 beliefs that are WRONG in PoE2 (curated). topic: optional filter ("chaos orb").
        Without topic: one line per trap (id + PoE2 rule). detail: full belief/rule/url."""
        _prepare()
        if topic:
            limit = max(1, min(limit or 8, 50))
            rows = index.search(topic, category="trap", mechanic=True, limit=limit)
            traps = [_trap(r, compact=not detail) for r in rows]
            total = len(rows)
        else:
            limit = max(1, min(limit or 20, 200))
            every = index.get_chunks("category = 'trap'", order="title")
            rows, total = every[:limit], len(every)
            traps = ([_trap(r) for r in rows] if detail else
                     [{"id": r["id"], "rule": _cut(r["extra"].get("correct_rule") or r["extra"].get("summary"), 110),
                       "confidence": _conf(r)} for r in rows])
        out = {"topic": topic, "count": len(traps), "traps": traps}
        if total > len(traps):
            out["more"] = f"{total - len(traps)} more; pass topic=… or raise limit"
        if not detail:
            out["hint"] = "detail=true: PoE1 belief, full rule, source url"
        return out

    @mcp.tool()
    async def patch_changes(version: str = "1.0", subsystem: str | None = None,
                            query: str | None = None, limit: int = 10, detail: bool = False) -> dict:
        """What changed in a patch, from official patch notes and curated summaries.
        version: "1.0", "0.5.5" (prefix). subsystem: crafting|skills|supports|passives|ascendancy|
        items|uniques|endgame|league|monsters|campaign|player|ui|bugfix|general."""
        _prepare()
        limit = max(1, min(limit, 30))
        s = (subsystem or "").lower()
        q = _subsystem_free(query, s) if query and s else query
        if q:
            rows = index.search(q, patch=version, source_kinds=("patchnotes",), limit=200)
            cur = index.search(q, patch=version, limit=50)
            ids = {r["id"] for r in rows}
            rows += [r for r in cur if r["doc"].startswith("content/patch/") and r["id"] not in ids]
            index.inherit_from_superseded(rows)
            phrase = _phrase_re(q)
            if phrase:                     # the exact name ("Ice Shot") beats partial-word matches
                for r in rows:
                    if phrase.search(r["text"] or "") or phrase.search(r["title"] or ""):
                        r["score"] = round(r["score"] * _W_PHRASE, 4)
            rows.sort(key=lambda r: -r["score"])
            rows = _official_first(rows)
        else:
            rows = [r for r in index.get_chunks("source_kind = 'patchnotes' OR doc LIKE 'content/patch/%'")
                    if version_matches(r["patch"], version)]
            rows.sort(key=lambda r: (_overview_tier(r), not index.is_official_note(r),
                                     version_tuple(r["patch"]) or (0,), r["n"]))
        if s:
            terms = query_terms(q) if q else None
            rows = [r for r in rows if _in_subsystem(r, s, terms)]
        # Every version that contributed a match — curated summaries ("1.0") count too, otherwise
        # a subsystem whose only matches are curated reported versions_found: [].
        versions = sorted({r["patch"] for r in rows if r["patch"] and r["patch"] != "any"},
                          key=lambda v: version_tuple(v) or (0,))
        official = [v for v in patchnotes.official_versions() if version_matches(v, version)]
        page = _page(rows, limit)
        index.older_referencing(page)
        changes = []
        for r in page:
            h = _hit(r, q or subsystem or "", detail)
            if r.get("duplicates"):
                h["duplicates"] = r["duplicates"]
            changes.append(h)
        out = {"version": version, "subsystem": subsystem, "total_matches": len(rows),
               "versions_found": versions, "official_notes": bool(official), "changes": changes}
        if rows and not official:
            out["note"] = (f"No official GGG patch notes for {version} indexed yet; results come from an "
                           f"{MIRROR_NOTE} and/or curated summaries (confidence <= likely); the mirror "
                           "ranks below the wiki.")
        if len(rows) > limit:
            out["more"] = f"{len(rows) - limit} more; narrow with subsystem/query or raise limit"
        return out

    @mcp.tool()
    async def kb_reindex() -> dict:
        """Rebuild the knowledge-base index from data/content and data/raw."""
        return index.reindex()

    @mcp.tool()
    async def kb_status(show_errors: int = 20) -> dict:
        """Knowledge-base health: entry counts, validation errors, last crawl and patch check."""
        index.ensure_fresh(force_check=True)
        conn = index.connect()
        try:
            meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM kb_meta")}
            vers = [r[0] for r in conn.execute("SELECT DISTINCT patch FROM chunks WHERE source_kind='patchnotes'")]
        finally:
            conn.close()
        val = json.loads(meta.get("validation", "{}"))
        latest = max((v for v in vers if version_tuple(v)), key=version_tuple, default=None)
        official = patchnotes.official_versions()
        return {
            "indexed_at": json.loads(meta.get("indexed_at", "null")),
            **index.counts(),
            "content": {"files": val.get("files"), "entries_loaded": val.get("entries"),
                        "errors": len(val.get("errors", [])), "warnings": len(val.get("warnings", [])),
                        "warnings_by_reason": _warning_kinds(val.get("warnings", []))},
            "validation_errors": val.get("errors", [])[:show_errors],
            "load_errors": val.get("load_errors", [])[:show_errors],
            "latest_patch_indexed": latest,
            "latest_official_patch": re.sub(r"-(hotfix|restart|maintenance)\d*$", "", official[-1]) if official else None,
            "official_1_0_notes": any(version_matches(v, "1.0") for v in official),
            "wiki_last_crawl": state.get("wiki_last_crawl"),
            "last_patch_check": state.get("patch_last_check"),
            "unresolved_official_notes": watch.unresolved_pointers(),
            "help": _STATUS_HELP,
        }

    @mcp.tool()
    async def kb_check_patches() -> dict:
        """Check the official forums for new patch-note threads now; save and index them."""
        return await watch.check_new_patches()
