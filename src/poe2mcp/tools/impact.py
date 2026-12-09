"""Build x official patch notes: which lines of GGG's notes change what a build uses.

The notes are read line by line from the official patch-note files the knowledge base indexes
(data/raw/patchnotes, official copies only - never the machine-translated mirror). A line counts
for a gem, unique, ascendancy or passive only when that name is the line's *subject* ("Ice Shot:
Now offered as ...", "Rebalanced Unique item: Headhunter." + its sub-bullets), not a passing
mention: a keyword search for "Snipe" also returns Skeletal Snipers and Sniper's Mark.

The same matcher backs gem_info / unique_info / passive_info (`changed_in_<release>`), so the
0.5 numbers those tools print carry the official change lines next to them.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

_BUDGET = 4700                       # compact result: ~5k chars of JSON with the build header
_LINE_CHARS = 240
_MAX_LINES = 6                       # per entity, compact mode
_NOT_MENTIONED_MAX = 60
_KIND_ORDER = ("ascendancy", "skill", "support", "unique", "keystone", "notable", "ascendancy_node")

# "New Unique item: X." / "Rebalanced Unique Item: X" / "New Lineage Support: X." /
# "New Ascendancy: The Knight" / "New Spear Skill: Blood Rage." -> the line is about X.
_LABEL = re.compile(r"^(?P<kind>new|reworked|rebalanced|removed)\b[^:]{0,40}?\b(?:unique item|support|skill|"
                    r"ascendancy|keystone|notable|gem)\s*:\s*(?P<name>.+?)\s*$", re.I)
_PREV_NOTE = re.compile(r"\s*\*?\((?:previously|was)\s+[^)]*\)\*?\s*$", re.I)
_BULLET = re.compile(r"^(?P<indent>\s*)[-*•]\s+(?P<text>.*)$")
_BOLD_ONLY = re.compile(r"^\*\*(?P<t>[^*]+)\*\*:?\s*$")
_NEW_MARK = re.compile(r"^\*?\(NEW\)\*?\s*", re.I)
# Neighbouring words that do not turn a name into a longer proper name
# ("The Sands of Time Unique Body Armour now ...", "Turtle Charm Ascendancy Passive Skill now ...").
_ALLOW = frozenset({"unique", "support", "skill", "gem", "ascendancy", "passive", "notable", "keystone",
                    "item", "body", "armour", "belt", "ring", "amulet", "helmet", "gloves", "boots",
                    "quiver", "shield", "bow", "crossbow", "sceptre", "staff", "wand", "jewel"})
_PREV = re.compile(r"\((?:previously|was)\s+([^)]+)\)", re.I)
# The clause a "(previously …)" belongs to starts after the last sentence/clause break before it.
_NOW_CUT = re.compile(r"^(?:.*(?:\.\s|,\s|;\s|:\s))?(?P<now>.*?)\s*$", re.S)
_NOW_LEAD = re.compile(r"^(?:and\s+)?(?:it\s+)?(?:also\s+)?(?:now\s+(?:has|grants|deals|gives|causes|is|are)\s+"
                       r"|now\s+)?", re.I)
_REMOVED = re.compile(r"\b(?:can no longer be obtained|has been removed|have been removed|deleted from)\b", re.I)
_RENAMED = re.compile(r"\brenamed to ([A-Z][\w'’ -]+?)(?:\.|,|$)")


@dataclass(frozen=True)
class NoteLine:
    n: int                   # document order (across files)
    text: str                # the line without bullet / (NEW) markers
    section: str             # "Skill Changes > Bow Skill Changes"
    subject: str             # what the line is about ('' if it has no subject of its own)
    label: bool              # "Rebalanced Unique item: X" style line: its sub-bullets are about X
    parent: int | None       # n of the top-level line an indented line belongs to
    version: str
    url: str


# --- official notes -------------------------------------------------------------------------

_NOTES: dict[tuple, list[NoteLine]] = {}
_META: dict[tuple, list[dict]] = {}


def _dir_sig(d: Path) -> tuple:
    return tuple(sorted((p.name, p.stat().st_mtime_ns) for p in d.glob("*.md"))) if d.exists() else ()


def _official_metas() -> list[dict]:
    """Official (non-mirror) patch-note files the KB indexes, oldest first."""
    from poe2mcp.kb import patchnotes
    from poe2mcp.kb.model import version_tuple

    d = patchnotes.raw_dir()
    sig = (str(d), _dir_sig(d))
    if sig not in _META:
        metas, _ = patchnotes._metas(d)
        sel = [m for m in patchnotes._select(metas) if not m["unofficial"] and version_tuple(m["version"])]
        _META.clear()
        _META[sig] = sorted(sel, key=lambda m: version_tuple(m["version"]))
    return _META[sig]


def newest_official_release() -> str | None:
    """major.minor of the newest release with official notes ("1.0"), None if there are none."""
    from poe2mcp.kb.model import major_minor

    metas = _official_metas()
    return major_minor(metas[-1]["version"]) if metas else None


def pending_release(game_version: str | None) -> str | None:
    """The release ("1.0") whose official notes are out but which the installed game data
    predates; None when game data is as new as the newest notes (or either is unknown)."""
    from poe2mcp.kb.model import version_tuple

    rel = newest_official_release()
    have, new = version_tuple(game_version or ""), version_tuple(rel or "")
    return rel if have and new and new[:2] > have[:2] else None


def _clean(text: str) -> str:
    return _NEW_MARK.sub("", text.replace("**", "").strip()).strip()


def _subject(text: str) -> tuple[str, bool]:
    from poe2mcp.kb import index

    m = _LABEL.match(text)
    if m:
        # "New Skill: Soul Rend, available on a new base item ... similarly to Soul Extraction."
        name = re.split(r"[.,;]\s|\.$", _PREV_NOTE.sub("", m.group("name")).strip(), maxsplit=1)[0]
        return name.strip(), True
    return index._line_head(text)[1].strip().rstrip(","), False


def _parse(meta: dict, start: int) -> list[NoteLine]:
    out: list[NoteLine] = []
    stack: list[tuple[int, str]] = []
    parent: int | None = None
    for raw in meta["body"].splitlines():
        if not raw.strip():
            continue
        h = re.match(r"^(#+)\s*(.+?)\s*:?\s*$", raw)
        if h:
            level, title = len(h.group(1)), h.group(2).strip()
            if level == 1 or title.lower().startswith("updated patch notes"):
                stack = [] if level == 1 else [(level, title.rstrip(":"))]
            else:
                stack = [s for s in stack if s[0] < level] + [(level, title)]
            parent = None
            continue
        b = _BOLD_ONLY.match(raw.strip())
        if b:                                   # "**Gemling Legionnaire**" in the 8 Dec update
            stack = [s for s in stack if s[0] < 9] + [(9, b.group("t").strip())]
            parent = None
            continue
        m = _BULLET.match(raw)
        indented = bool(m and m.group("indent"))
        text = _clean(m.group("text") if m else raw)
        if not text:
            continue
        subject, label = _subject(text)
        n = start + len(out)
        out.append(NoteLine(n=n, text=text, section=" > ".join(t for _, t in stack), subject=subject,
                            label=label, parent=parent if indented else None,
                            version=meta["version"], url=meta.get("url") or ""))
        if not indented:
            parent = n
    return out


def official_notes(version: str) -> list[NoteLine]:
    """Every line of the official notes of `version` ("1.0" = 1.0.0 and its hotfixes)."""
    from poe2mcp.kb.model import version_matches

    metas = [m for m in _official_metas() if version_matches(m["version"], version)]
    key = (version, tuple((m["file"], m["version"], len(m["body"])) for m in metas))
    if key not in _NOTES:
        lines: list[NoteLine] = []
        for m in metas:
            lines += _parse(m, len(lines))
        _NOTES.clear()
        _NOTES[key] = lines
    return _NOTES[key]


# --- matching -------------------------------------------------------------------------------

def _norm(s: str) -> str:
    s = re.sub(r"\s+", " ", (s or "").replace("’", "'").strip().lower())
    return re.sub(r"^the ", "", s)


def names_subject(subject: str, name: str) -> bool:
    """Is `name` what a line whose grammatical subject is `subject` talks about?"""
    from poe2mcp.kb import index

    if not subject or not name:
        return False
    s, n = _norm(subject), _norm(name)
    if s == n or s.rstrip(".") == n:
        return True
    if len(n) <= 3:
        return False
    bare = re.sub(r"^the\s+", "", name.replace("’", "'").strip(), flags=re.I)
    subj = subject.replace("’", "'")
    if " " in bare:
        return index._mentions(subj, bare, _ALLOW)
    return index._line_names(subj, bare)


def _section_is(line: NoteLine, name: str) -> bool:
    last = line.section.split(">")[-1].strip()
    return bool(last) and _norm(last) == _norm(name) and "bug fix" not in line.section.lower()


def attribute(lines: list[NoteLine], entities: list[dict]) -> dict[str, list[NoteLine]]:
    """name -> the lines about it, in document order.

    1. A line whose subject names an entity belongs to it; a label line's ("Rebalanced Unique
       item: X") sub-bullets belong to X as well.
    2. Sub-bullets of a generic line ("The Advanced Thaumaturgy quality effects ... for the
       following skills:") belong to their own subject, or to the parent's entity when they
       have no subject of their own.
    3. An ascendancy also gets the remaining top-level lines of its own section.
    """
    by_n = {ln.n: ln for ln in lines}
    out: dict[str, list[NoteLine]] = {e["name"]: [] for e in entities}
    claimed: set[int] = set()
    names = [e["name"] for e in entities]
    owner: dict[int, list[str]] = {}
    for ln in lines:
        hits = [n for n in names if names_subject(ln.subject, n)]
        if not hits and ln.parent is not None:
            par = by_n.get(ln.parent)
            if par is not None and (par.label or not ln.subject):
                hits = list(owner.get(par.n, []))
        if hits:
            owner[ln.n] = hits
            claimed.add(ln.n)
            for n in hits:
                out[n].append(ln)
    for e in entities:
        if e["kind"] != "ascendancy":
            continue
        mine = [ln for ln in lines if _section_is(ln, e["name"])]
        # Skills listed under a generic line of the section (Gemling's per-skill quality list) are
        # not ascendancy changes; neither are the 8 Dec update's corrections of those entries.
        listed = {_norm(ln.subject) for ln in mine if ln.parent is not None and ln.subject}
        for ln in mine:
            if ln.n in claimed or _norm(ln.subject) in listed:
                continue
            if ln.parent is None or not ln.subject:
                out[e["name"]].append(ln)
        out[e["name"]].sort(key=lambda x: x.n)
    return out


def was_now(text: str) -> list[str]:
    """'X (previously Y)' pairs of one line as 'X (was Y)', X cut to its own clause."""
    out = []
    for m in _PREV.finditer(text):
        now = _NOW_LEAD.sub("", _NOW_CUT.match(text[:m.start()]).group("now").strip(), count=1).strip()
        if now:
            out.append(f"{_cut(now, 90)} (was {_cut(m.group(1).strip(), 60)})")
    return out


def _cut(s: str, n: int | None) -> str:
    if n is None or len(s) <= n:
        return s
    return s[:n].rsplit(" ", 1)[0] + " …"


def _render(ln: NoteLine, by_n: dict[int, NoteLine], own: list[NoteLine], n: int | None) -> str:
    """'[section] line' with the parent line as context for a sub-bullet of a list the
    entity's lines do not already include."""
    sec = ln.section.split(">")[-1].strip() or "General"
    par = by_n.get(ln.parent) if ln.parent is not None else None
    if par is not None and par not in own:
        sec += "; under: " + _cut(par.subject or par.text, 60)
    return f"[{sec}] {_cut(ln.text, n)}"


def lines_for(name: str, version: str, kind: str = "skill", limit: int | None = 4,
              chars: int | None = _LINE_CHARS) -> dict | None:
    """Official lines of `version` about one name (gem / unique / passive), or None."""
    lines = official_notes(version)
    if not lines:
        return None
    got = attribute(lines, [{"name": name, "kind": kind}])[name]
    if not got:
        return None
    by_n = {ln.n: ln for ln in lines}
    out: dict = {"lines": [_render(ln, by_n, got, chars) for ln in got[:limit]],
                 "source": "official patch notes", "url": got[0].url, "version": got[0].version}
    if limit is not None and len(got) > limit:
        out["more_lines"] = len(got) - limit
    wn = list(dict.fromkeys(x for ln in got for x in was_now(ln.text)))
    if wn:
        out["was_now"] = wn[:4]
    removed = next((ln.text for ln in got if _REMOVED.search(ln.text)), None)
    if removed:
        out["removed"] = _cut(removed, 200)
    ren = next((m.group(1).strip() for ln in got if (m := _RENAMED.search(ln.text))), None)
    if ren:
        out["renamed_to"] = ren
    return out


# --- curated 1.0 entries (kb.db, read-only) -------------------------------------------------

_KB: dict[tuple, list[dict]] = {}
_TITLE_TAIL = re.compile(r"(?:\s+(?:ascendancy|class|unique|support|skill|gem|item))+$", re.I)


def _title_head(title: str) -> str:
    """'Master at Arms ascendancy (Duelist, new in 1.0)' -> 'master at arms': the name before the
    first bracket/colon minus a trailing kind word (entity_names keeps only the capitalised run,
    'Master', and these entries have no aliases)."""
    head = _TITLE_TAIL.sub("", re.split(r"[(:—–]", title or "", maxsplit=1)[0].strip())
    return _norm(head) if len(head) >= 4 else ""


def _curated_patch_entries() -> list[dict]:
    """Curated patch entries (data/content/patch/*.yaml) as indexed in kb.db. Read-only: an
    absent kb.db gives [] (the kb tools build it), it is never created from here."""
    from poe2mcp import config

    path = Path(config.KB_DB)
    if not path.exists():
        return []
    key = (str(path), path.stat().st_mtime_ns)
    if key not in _KB:
        try:
            from poe2mcp.kb import content, index
            rows = index.get_chunks("id LIKE 'content:%' AND doc LIKE 'content/patch/%'", path=path)
        except Exception:  # noqa: BLE001 - optional hint: a broken kb.db must not break lookups
            return []
        for r in rows:
            r["_names"] = {_norm(x) for x in content.entity_names(r["title"], r["extra"].get("aliases"))}
            if head := _title_head(r["title"]):
                r["_names"].add(head)
        _KB.clear()
        _KB[key] = rows
    return _KB[key]


def kb_entries(name: str, version: str, tags: set[str], limit: int = 3) -> list[dict]:
    """Curated entries of `version` named exactly `name` (title name or alias) and carrying one
    of `tags`; the most specific first (an entry about one item before a 70-name list)."""
    from poe2mcp.kb.model import version_matches

    n = _norm(name)
    if not n:
        return []
    hits = [r for r in _curated_patch_entries()
            if n in r["_names"] and version_matches(r["patch"], version) and tags & set(r["tags"])]
    hits.sort(key=lambda r: (len(r["_names"]), r["n"]))
    out = []
    for r in hits[:limit]:
        x = r["extra"]
        src = (x.get("sources") or [{}])[0].get("url") or r["url"]
        out.append({"id": x.get("entry_id") or r["id"].removeprefix("content:"), "title": r["title"],
                    "summary": _cut(x.get("summary") or "", 420), "url": src,
                    "confidence": r["confidence"], "patch": r["patch"],
                    "names": sorted(r["_names"]) if len(r["_names"]) <= 4 else None})
    return [{k: v for k, v in e.items() if v is not None} for e in out]


# --- build ----------------------------------------------------------------------------------

def _node_name(s: str) -> str:
    name = s.split(":", 1)[1] if ":" in s and s.split(":", 1)[0].isdigit() else s
    return re.sub(r"\s*\(weapon set \d\)\s*$", "", name).strip()


async def build_entities(build_id: str) -> tuple[list[dict], dict]:
    """(entities, build info): gems (active + support), equipped uniques (incl. unique jewels),
    ascendancy, keystones, notables and ascendancy nodes of a loaded build."""
    from poe2mcp.pob.engine import engine

    eng = engine()
    skills = await eng.skills(build_id)
    items = await eng.items(build_id)
    tree = await eng.tree(build_id, sockets=0)
    ents: dict[str, dict] = {}

    def add(name: str | None, kind: str) -> None:
        if name and name.strip() and _norm(name) not in ents:
            ents[_norm(name)] = {"name": name.strip(), "kind": kind}

    if tree.get("ascendancy"):
        add(tree["ascendancy"], "ascendancy")
    for g in skills.get("groups") or []:
        for gem in g.get("gems") or []:
            add(gem.get("name"), "support" if gem.get("support") else "skill")
    for it in items.get("items") or []:
        if str(it.get("rarity", "")).upper() == "UNIQUE":
            add(it.get("name"), "unique")
    for s in tree.get("jewel_sockets") or []:
        if str(s.get("rarity", "")).upper() == "UNIQUE":
            add(s.get("jewel"), "unique")
    for k in tree.get("keystones") or []:
        add(_node_name(k), "keystone")
    for k in tree.get("notables") or []:
        add(_node_name(k), "notable")
    for k in tree.get("ascendancy_nodes") or []:
        add(_node_name(k), "ascendancy_node")
    info = {"class": tree.get("class"), "ascendancy": tree.get("ascendancy")}
    return list(ents.values()), info


def impact(entities: list[dict], version: str, detail: bool = False) -> dict:
    """Per entity the official lines of `version` about it; compact (<= ~5k chars) unless detail."""
    lines = official_notes(version)
    if not lines:
        return {"error": f"no official patch notes for {version!r} are saved (data/raw/patchnotes); "
                         "kb_check_patches fetches new ones", "version": version}
    by_n = {ln.n: ln for ln in lines}
    got = attribute(lines, entities)
    order = {k: i for i, k in enumerate(_KIND_ORDER)}
    changed, quiet = [], {}
    for e in sorted(entities, key=lambda e: order.get(e["kind"], 99)):
        own = got[e["name"]]
        section = [ln for ln in lines if _section_is(ln, e["name"])] if e["kind"] == "ascendancy" else []
        if not own and not section:
            quiet.setdefault(e["kind"], []).append(e["name"])
            continue
        changed.append({"e": e, "lines": own, "section": len(section)})
    files = {}
    for ln in lines:
        files.setdefault(ln.version, ln.url)

    by_kind: dict[str, str] = {}
    for kind in dict.fromkeys(e["kind"] for e in entities):
        ks = [e for e in entities if e["kind"] == kind]
        by_kind[kind] = f"{sum(1 for e in ks if got[e['name']])}/{len(ks)}"

    def render(line_chars: int | None, max_lines: int | None, names: bool) -> dict:
        out_changed = []
        for c in changed:
            own = c["lines"]
            row: dict = {"name": c["e"]["name"], "kind": c["e"]["kind"],
                         "lines": [_render(ln, by_n, own, line_chars) for ln in own[:max_lines]]}
            if max_lines is not None and len(own) > max_lines:
                row["more_lines"] = len(own) - max_lines
            if c["section"] > len(own):
                row["section_lines"] = (f"{c['section']} lines in this ascendancy's section; those about the "
                                        "build's own gems/nodes are listed under those names")
            wn = list(dict.fromkeys(x for ln in own for x in was_now(ln.text)))
            if wn:                         # kept at every budget step: the numbers are the point
                row["was_now"] = wn[:None if detail else 4]
            out_changed.append(row)
        return {
            "version": version,
            "notes": [{"version": v, "url": u} for v, u in files.items()],
            "counts": {"entities": len(entities), "with_changes": len(changed),
                       "change_lines": sum(len(c["lines"]) for c in changed), "changed_by_kind": by_kind},
            "changed": out_changed,
            "not_mentioned": ({k: v[:None if detail else _NOT_MENTIONED_MAX] for k, v in quiet.items()}
                              if names else {k: len(v) for k, v in quiet.items()}),
            "method": ("listed: lines whose subject is the name ('Ice Shot: ...', 'Rebalanced Unique item: X' + "
                       "its sub-bullets), and for the ascendancy its own section; quoted verbatim, no verdicts. "
                       "not_mentioned is not 'unchanged' (the full 1.0 passive tree is published separately)."),
            "source": "official GGG patch notes", "confidence": "official",
        }

    if detail:
        return render(None, None, True)
    for chars, max_lines, names in ((_LINE_CHARS, _MAX_LINES, True), (200, 5, True), (160, 4, False),
                                    (130, 3, False), (110, 2, False), (90, 2, False)):
        out = render(chars, max_lines, names)
        if len(json.dumps(out, ensure_ascii=False)) <= _BUDGET:
            break
    if out["not_mentioned"] and not names:
        out["more"] = "names not mentioned and full lines: detail=true"
    return out


def register(mcp) -> None:
    @mcp.tool()
    async def build_patch_impact(build_id: str, version: str = "1.0", detail: bool = False) -> dict:
        """Which official patch-note lines change what a loaded build uses: its gems (supports
        too), equipped uniques, ascendancy, keystones/notables/ascendancy nodes. Per name: GGG's
        own lines (was -> now where the notes give it) and the notes URL; no verdicts. Also the
        names no line is about. build_id from build_load (a PoB link/code is loaded first).
        detail: every line in full (default compact, ~5k chars)."""
        from poe2mcp.tools.build import _run

        async def go() -> dict:
            from poe2mcp.pob.engine import engine

            bid = build_id.strip()
            loaded = None
            if "/" in bid or len(bid) > 40:            # a share link or PoB code, not a build_id
                loaded = await engine().load(bid)
                bid = loaded["build_id"]
            ents, info = await build_entities(bid)
            out = {"build_id": bid, **{k: v for k, v in info.items() if v}, **impact(ents, version, detail)}
            if loaded:
                out["loaded"] = "the link was loaded as build_id " + bid
            return out

        return await _run(go())
