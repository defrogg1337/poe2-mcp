"""Curated YAML knowledge (data/content/**) -> validated entries -> chunks.

Researchers write these files by hand while the server runs, so the loader must never crash on
them: a broken file is salvaged entry by entry, a broken entry is skipped, and every problem is
reported as (file, id, reason) so it can be sent back to whoever owns the file.
"""

from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from poe2mcp import config
from poe2mcp.kb.model import AUTHORITY, CONFIDENCES, Chunk

CATEGORIES = ("farming", "boss", "progression", "crafting", "mechanic", "trap", "hidden",
              "build", "economy", "league", "leveling")
SOURCE_KINDS = tuple(AUTHORITY)
STAGES = ("campaign", "early_endgame", "mid_endgame", "late_endgame", "pinnacle")
_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_PATCH_RE = re.compile(r"^(?:any|\d+\.\d+(?:\.\d+[a-z]?)?)$")

# Category-specific fields: (field, required). Required ones make the entry unusable if missing
# (a trap without the PoE1 belief and the PoE2 rule is not a trap).
_EXTRA: dict[str, tuple[tuple[str, bool], ...]] = {
    "trap": (("wrong_belief", True), ("correct_rule", True)),
    "farming": (("stage", False), ("loop", False)),
    "boss": (("tier", False), ("entry", False)),
    "progression": (("stage", False), ("checklist", False)),
    "crafting": (("steps", False),),
}
# Fields rendered into the searchable text, in this order (labels are what the model reads).
_TEXT_FIELDS = (
    ("wrong_belief", "PoE1 belief (wrong in PoE2)"), ("correct_rule", "PoE2 rule"),
    ("poe1_difference", "Difference from PoE1"), ("conflicts", "Conflicting sources"),
    ("stage", "Stage"), ("tier", "Tier"), ("entry", "Entry"), ("requirements", "Requirements"),
    ("dangerous_mechanics", "Dangerous mechanics"), ("drops", "Drops"),
    ("life", "Boss life"), ("notable_hits", "Notable hits"), ("life_notes", "Life notes"),
    ("playstyle", "Playstyle"), ("investment", "Investment"), ("atlas_setup", "Atlas setup"),
    ("loop", "Loop"), ("returns", "Returns"), ("risks", "Risks"), ("checklist", "Checklist"),
    ("gear_targets", "Gear targets"), ("item_targets", "Item targets"), ("steps", "Steps"),
    ("cost_estimate", "Cost estimate"),
)


@dataclass
class Issue:
    file: str
    id: str | None
    reason: str
    level: str = "error"     # error = entry skipped; warning = entry kept

    def as_dict(self) -> dict:
        return {"file": self.file, "id": self.id, "reason": self.reason, "level": self.level}


@dataclass
class LoadResult:
    entries: list[dict] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    files: int = 0

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.level == "error"]

    @property
    def warnings(self) -> list[Issue]:
        return [i for i in self.issues if i.level == "warning"]


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _parse_file(path: Path, rel: str, issues: list[Issue]) -> list[tuple[object, int]]:
    """Returns (raw_entry, line) pairs. On a YAML error, re-parses each top-level `- ` block on
    its own so one bad entry (often a half-written one) does not hide the rest of the file."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (UnicodeDecodeError, OSError) as e:
        issues.append(Issue(rel, None, f"cannot read file: {e}"))
        return []
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        issues.append(Issue(rel, None, f"YAML error, salvaging entry by entry: {_yaml_err(e)}",
                            "warning"))
        return _salvage(text, rel, issues)
    if data is None:
        return []
    if isinstance(data, dict) and isinstance(data.get("entries"), list):
        data = data["entries"]
    if not isinstance(data, list):
        issues.append(Issue(rel, None, f"top level must be a list of entries, got {type(data).__name__}"))
        return []
    return [(d, 0) for d in data]


def _yaml_err(e: yaml.YAMLError) -> str:
    mark = getattr(e, "problem_mark", None)
    where = f" (line {mark.line + 1}, col {mark.column + 1})" if mark else ""
    return f"{getattr(e, 'problem', None) or e}{where}".replace("\n", " ")


def _salvage(text: str, rel: str, issues: list[Issue]) -> list[tuple[object, int]]:
    lines = text.splitlines()
    starts = [i for i, ln in enumerate(lines) if ln.startswith("- ")]
    out: list[tuple[object, int]] = []
    for n, s in enumerate(starts):
        e = starts[n + 1] if n + 1 < len(starts) else len(lines)
        block = "\n".join(lines[s:e])
        try:
            data = yaml.safe_load(block)
        except yaml.YAMLError as err:
            m = re.search(r"^- id:\s*['\"]?([^'\"\s]+)", block, re.M)
            mark = getattr(err, "problem_mark", None)
            line = s + 1 + (mark.line if mark else 0)
            issues.append(Issue(rel, m.group(1) if m else None,
                                f"YAML error at line {line}: {getattr(err, 'problem', None) or err}"))
            continue
        if isinstance(data, list):
            out.extend((d, s + 1) for d in data)
    return out


def _str(v) -> str | None:
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return str(v)
    if isinstance(v, (_dt.date, _dt.datetime)):
        return v.isoformat()
    return None


def validate_entry(raw: object, rel: str, issues: list[Issue]) -> dict | None:
    """Normalize one entry; append issues; return None if it must be skipped."""
    if not isinstance(raw, dict):
        issues.append(Issue(rel, None, f"entry is not a mapping: {str(raw)[:60]!r}"))
        return None
    eid = _str(raw.get("id"))
    errs: list[str] = []
    warns: list[str] = []

    if not eid:
        errs.append("missing id")
    elif not _ID_RE.match(eid):
        errs.append(f"id {eid!r} is not kebab-case")
    title = _str(raw.get("title"))
    if not title:
        errs.append("missing title")
    cat = _str(raw.get("category"))
    if cat not in CATEGORIES:
        errs.append(f"category {cat!r} not in {'/'.join(CATEGORIES)}")

    patch = raw.get("patch")
    if isinstance(patch, float):
        warns.append(f"patch {patch} is a number; quote it (\"{patch}\")")
    patch = _str(patch)
    if not patch or not _PATCH_RE.match(patch):
        errs.append(f"patch {raw.get('patch')!r} must be \"0.5\", \"1.0\", \"any\" (quoted)")

    conf = _str(raw.get("confidence"))
    if conf not in CONFIDENCES:
        errs.append(f"confidence {conf!r} not in {'/'.join(CONFIDENCES)}")

    sources: list[dict] = []
    raw_sources = raw.get("sources")
    if not isinstance(raw_sources, list) or not raw_sources:
        errs.append("sources must be a non-empty list")
    else:
        for i, s in enumerate(raw_sources):
            if not isinstance(s, dict):
                warns.append(f"sources[{i}] is not a mapping; ignored")
                continue
            url, kind = _str(s.get("url")), _str(s.get("kind"))
            if not url or not url.startswith(("http://", "https://")):
                warns.append(f"sources[{i}].url {url!r} is not an http(s) URL")
            if kind not in SOURCE_KINDS:
                warns.append(f"sources[{i}].kind {kind!r} not in {'/'.join(SOURCE_KINDS)}; treated as other")
                kind = "other"
            sources.append({"url": url or "", "kind": kind, "date": _str(s.get("date")) or ""})
        if not sources:
            errs.append("no usable sources")

    summary = _str(raw.get("summary"))
    if not summary:
        errs.append("missing summary")
    details = raw.get("details")
    if details is not None and not isinstance(details, str):
        warns.append("details should be a string (markdown block); converted")
        details = yaml.safe_dump(details, allow_unicode=True, sort_keys=False)
    if not details:
        warns.append("missing details")

    tags = raw.get("tags")
    if tags is None:
        warns.append("missing tags")
        tags = []
    elif not isinstance(tags, list):
        warns.append("tags must be a list")
        tags = [tags] if isinstance(tags, str) else []
    tags = [str(t).strip() for t in tags if str(t).strip()]
    if any(t != t.lower() for t in tags):
        warns.append("tags should be lowercase")
        tags = [t.lower() for t in tags]

    for fname, required in _EXTRA.get(cat or "", ()):
        if required and raw.get(fname) in (None, "", []):
            errs.append(f"category {cat} needs field {fname!r}")
    if cat in ("farming", "progression") and raw.get("stage") not in (None, *STAGES):
        warns.append(f"stage {raw.get('stage')!r} not in {'/'.join(STAGES)}")

    for m in errs:
        issues.append(Issue(rel, eid, m))
    for m in warns:
        issues.append(Issue(rel, eid, m, "warning"))
    if errs:
        return None
    entry = dict(raw)
    entry.update(id=eid, title=title, category=cat, patch=patch, confidence=conf,
                 sources=sources, summary=summary, details=details or "", tags=tags, _file=rel)
    return entry


def load_content(content_dir: Path | None = None) -> LoadResult:
    root = content_dir or config.CONTENT_DIR
    res = LoadResult()
    if not root.exists():
        return res
    seen: dict[str, str] = {}
    for path in sorted(list(root.rglob("*.yaml")) + list(root.rglob("*.yml"))):
        rel = _rel(path, root)
        res.files += 1
        for raw, _line in _parse_file(path, rel, res.issues):
            entry = validate_entry(raw, rel, res.issues)
            if entry is None:
                continue
            if entry["id"] in seen:
                res.issues.append(Issue(rel, entry["id"], f"duplicate id (first defined in {seen[entry['id']]})"))
                continue
            seen[entry["id"]] = rel
            res.entries.append(entry)
    return res


def validate_content(content_dir: Path | None = None) -> dict:
    """{ok, files, entries, errors[], warnings[]}: ok is False if any entry had to be skipped."""
    r = load_content(content_dir)
    return {"ok": not r.errors, "files": r.files, "entries": len(r.entries),
            "errors": [i.as_dict() for i in r.errors], "warnings": [i.as_dict() for i in r.warnings]}


def _fmt(v) -> str:
    if isinstance(v, list):
        return "; ".join(_fmt(x) for x in v)
    if isinstance(v, dict):
        return ", ".join(f"{k}: {_fmt(x)}" for k, x in v.items() if x not in (None, "", []))
    return str(v).strip()


MIRROR_URL = re.compile(r"path-of-exile-2-1\.0-patch-notes-en", re.I)
# Leading capitalised words of a title: the thing a curated patch entry is named after
# ("Fracturing Orb requires …" -> "Fracturing Orb", "Totems: player pays …" -> "Totems").
_NAME_RUN = re.compile(r"^((?:[A-Z][\w'’-]*)(?:\s+[A-Z][\w'’-]*)*)")
_NOT_A_NAME = {"max", "many", "all", "misc", "new", "notable", "lower", "more", "less", "passive", "tree",
               "skill", "skills", "support", "supports", "mod", "mods", "league", "ui", "qol",
               "weapon", "weapons", "crit", "free", "six", "reworked", "removed", "early", "access"}


def entity_names(title: str, aliases: list[str] | None = None) -> list[str]:
    """Names a curated entry is about, for matching it to the official patch-note line that
    changes the same thing: the title's leading capitalised run (minus leading generic words
    like "Max", "Passive"), its first two words when longer, and the aliases."""
    out: list[str] = []
    m = _NAME_RUN.match((title or "").strip())
    words = m.group(1).split() if m else []
    while words and words[0].lower() in _NOT_A_NAME:
        words = words[1:]
    if words and not (len(words) == 1 and len(words[0]) < 5):      # "Fire" of "Fire/Cold/…"
        out.append(" ".join(words))
        if len(words) > 2:
            out.append(" ".join(words[:2]))
    out += [a for a in aliases or [] if len(a) >= 4]
    return list(dict.fromkeys(out))


def entry_to_chunk(e: dict) -> Chunk:
    """One chunk per entry: curated entries are already short and self-contained.

    The entry is labelled with its *weakest* source: a curated note is a compilation, and a GGG
    press release listed next to "per senseos" / "poe2db says" does not make those parts
    official. Ranking an entry by its strongest link made community rumours look like dev posts.
    """
    weakest = min(e["sources"], key=lambda s: AUTHORITY.get(s["kind"], 1))
    parts = [e["summary"], e["details"].strip()]
    for f, label in _TEXT_FIELDS:
        if e.get(f) not in (None, "", [], {}):
            parts.append(f"{label}: {_fmt(e[f])}")
    dates = sorted(s["date"] for s in e["sources"] if s["date"])
    extra = {k: e[k] for k in ("wrong_belief", "correct_rule", "poe1_difference", "conflicts")
             if e.get(k)}
    extra.update(summary=e["summary"], entry_id=e["id"],
                 sources=[{"url": s["url"], "kind": s["kind"]} for s in e["sources"]])
    if any(MIRROR_URL.search(s["url"]) for s in e["sources"]):
        extra["unofficial_mirror"] = True
        # The mirror is the entry's only patch-notes source (a press release / dev post is not
        # the patch notes): once official notes for that release are indexed, they win (index.py).
        if not any(s["kind"] == "patchnotes" and not MIRROR_URL.search(s["url"]) for s in e["sources"]):
            extra["mirror_only"] = True
    # Boss/unique names players actually type ("Xesht", "AoA") must find the entry by name.
    aliases = [a.strip() for a in e.get("aliases") or [] if isinstance(a, str) and a.strip()]
    if aliases:
        extra["aliases"] = aliases
    return Chunk(
        id=f"content:{e['id']}", source_kind=weakest["kind"], title=e["title"], section=e["category"],
        text="\n\n".join(p for p in parts if p), url=weakest["url"], patch=e["patch"],
        confidence=e["confidence"], rev_timestamp=dates[-1] if dates else "",
        category=e["category"], tags=e["tags"], entities=[e["id"], *e["tags"][:3], *aliases],
        doc=f"content/{e['_file']}", extra=extra,
    )


def format_report(report: dict, max_warnings: int = 30) -> str:
    out = [f"files: {report['files']}  entries loaded: {report['entries']}  "
           f"errors: {len(report['errors'])}  warnings: {len(report['warnings'])}"]
    for title, items, cap in (("ERRORS (entry skipped)", report["errors"], 10_000),
                              ("WARNINGS (entry kept)", report["warnings"], max_warnings)):
        if not items:
            continue
        out.append(f"\n{title}:")
        for i in items[:cap]:
            out.append(f"  {i['file']}  [{i['id'] or '-'}]  {i['reason']}")
        if len(items) > cap:
            out.append(f"  ... {len(items) - cap} more")
    return "\n".join(out)
