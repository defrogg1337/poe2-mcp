"""Curated farming strategies, bosses, progression checklists and build mistakes, loaded through
the KB content loader (same validation as the knowledge base), plus the active game patch.

Requirement numbers in the content are rough (often one guide's "comfortable T15" estimate), so
every Entry keeps its sources and the requirement notes that explain where a number came from.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import urlparse

from poe2mcp import config
from poe2mcp.advisor.stats import parse_number
from poe2mcp.kb import content, patchnotes
from poe2mcp.kb.model import AUTHORITY, major_minor, version_matches, version_tuple

STAGES = content.STAGES
STAGE_RANK = {s: i for i, s in enumerate(STAGES)}
CONF_RANK = {"verified": 2, "likely": 1, "unverified": 0}
MISTAKE_PREFIX = "bmist-"
# A patch released this recently is "league start": economy and strategies are still moving.
LEAGUE_START_DAYS = 14

# "5000+ life or ~10000 ES" inside requirements.other: the bosses file states life/ES targets
# only as text, so they are read from there (the number is the source's, not ours).
_LIFE_RE = re.compile(r"(\d[\d,]{2,})\s*\+?\s*(?:max(?:imum)?\s+)?life\b", re.I)
_ES_RE = re.compile(r"~?(\d[\d,]{2,})\s*\+?\s*ES\b")
# Words that mark a requirement note as the explanation of a numeric threshold.
_GUIDE_KINDS = ("guide", "youtube", "reddit", "other")
_RULE_CHANGE_RE = re.compile(r"\brule change\b", re.I)
_LEAGUE_ONLY_RE = re.compile(r"\bleague[- ]only\b|\(league mechanic\)", re.I)
_THRESHOLD_WORDS = re.compile(r"dps|ehp|estimate|heuristic|baseline|band|\d+\s*[km]\b|\d+\+|life|es\b",
                              re.I)


@dataclass(frozen=True)
class Requirements:
    min_dps: float | None = None
    min_ehp: float | None = None
    resists_capped: bool | None = None
    min_chaos_res: float | None = None
    min_life: float | None = None      # parsed from `other` text, alternative to min_es
    min_es: float | None = None
    other: tuple[str, ...] = ()

    @property
    def has_numbers(self) -> bool:
        return any(v is not None for v in (self.min_dps, self.min_ehp, self.min_chaos_res,
                                           self.min_life, self.min_es))

    def as_dict(self) -> dict:
        out = {k: getattr(self, k) for k in ("min_dps", "min_ehp", "resists_capped", "min_chaos_res",
                                             "min_life", "min_es") if getattr(self, k) is not None}
        return out


def _bool(v) -> bool | None:
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in ("true", "yes", "1"):
        return True
    if isinstance(v, str) and v.strip().lower() in ("false", "no", "0"):
        return False
    return None


def normalize_requirements(raw) -> Requirements:
    """Content `requirements` mapping -> Requirements. Tolerates strings ("500k"), missing keys
    and a bare list (treated as `other`)."""
    if isinstance(raw, list):
        raw = {"other": raw}
    if not isinstance(raw, dict):
        return Requirements()
    other = raw.get("other") or []
    other = tuple(str(x).strip() for x in (other if isinstance(other, list) else [other]) if str(x).strip())
    life = es = None
    for note in other:
        if life is None and (m := _LIFE_RE.search(note)):
            life = parse_number(m.group(1))
        if es is None and (m := _ES_RE.search(note)):
            es = parse_number(m.group(1))
    return Requirements(
        min_dps=parse_number(raw.get("min_dps")), min_ehp=parse_number(raw.get("min_ehp")),
        resists_capped=_bool(raw.get("resists_capped")),
        min_chaos_res=parse_number(raw.get("min_chaos_res")),
        min_life=life, min_es=es, other=other)


@dataclass(frozen=True)
class Entry:
    id: str
    title: str
    category: str
    patch: str
    confidence: str
    sources: tuple[dict, ...]
    summary: str
    stage: str | None
    tier: str | None
    playstyle: str | None
    investment: str | None
    requirements: Requirements
    tags: tuple[str, ...]
    raw: dict = field(repr=False, compare=False, hash=False)

    @property
    def url(self) -> str:
        best = max(self.sources, key=lambda s: AUTHORITY.get(s.get("kind", ""), 1), default=None)
        return best["url"] if best else ""

    def get(self, key: str, default=None):
        return self.raw.get(key, default)

    @property
    def file(self) -> str:
        """Content file relative to the content root, e.g. 'patch/1.0_changes.yaml'."""
        return str(self.raw.get("_file") or "")

    @property
    def is_rule_change(self) -> bool:
        """A patch change filed under farming (e.g. 'City maps no longer allow 4 tablet mods'):
        caveat material, not a strategy one can farm."""
        if self.file.startswith("patch/"):
            return True
        loop = str(self.raw.get("loop") or "").strip().lower()
        return loop.startswith("n/a") or bool(_RULE_CHANGE_RE.search(loop))

    @property
    def is_league_only(self) -> bool:
        """Mechanic of one challenge league (Runes of Aldur, Forbidden Rites...): gone once that
        league ends."""
        if "league-only" in self.tags:
            return True
        return bool(_LEAGUE_ONLY_RE.search(f"{self.title} {self.summary}"))

    @property
    def is_pre_release(self) -> bool:
        return "pre-release" in self.tags

    def threshold_source(self) -> dict | None:
        """Where the numeric thresholds come from: the requirement note that explains them and
        the source it names (matched by site name), with the entry's confidence."""
        req = self.requirements
        if not req.has_numbers:
            return None
        note = next((o for o in req.other if _THRESHOLD_WORDS.search(o)), None)
        url = None
        if note:
            low = note.lower()
            for s in self.sources:
                host = urlparse(s.get("url", "")).hostname or ""
                stem = host.removeprefix("www.").split(".")[0]
                words = re.findall(r"[a-z]{4,}", low)
                if stem and any(w in stem for w in words):
                    url = s["url"]
                    break
        out = {"note": note or "no note on where the numbers come from", "url": url,
               "confidence": self.confidence, "caveat": "rough community estimate, not a game rule"}
        if url is None:
            # The note names a site the entry does not link: point at its first guide-type source
            # (numbers come from guides, not patch notes) and say the link is not the named one.
            guide = next((s["url"] for s in self.sources if s.get("kind") in _GUIDE_KINDS), None)
            out["url"] = guide or self.url
            out["url_is_named_source"] = False
        return out


@dataclass
class Catalog:
    strategies: list[Entry]
    bosses: list[Entry]
    progression: list[Entry]
    mistakes: list[Entry]
    skipped: int = 0          # entries the content validator rejected
    # Patch/rule changes relevant to farming and progression (patch/*.yaml entries, plus
    # farming-category entries that describe a rule change): shown as caveats, never as farms.
    changes: list[Entry] = field(default_factory=list)
    # patch -> date its challenge leagues ended, read from entries tagged `league-end`.
    league_end: dict[str, str] = field(default_factory=dict)

    def find(self, entry_id: str) -> Entry | None:
        for e in (*self.strategies, *self.bosses, *self.progression, *self.mistakes, *self.changes):
            if e.id == entry_id:
                return e
        return None


def _entry(d: dict) -> Entry:
    return Entry(
        id=d["id"], title=d["title"], category=d["category"], patch=d["patch"],
        confidence=d["confidence"], sources=tuple(d["sources"]), summary=d["summary"],
        stage=d.get("stage") if d.get("stage") in STAGE_RANK else None,
        tier=d.get("tier") if isinstance(d.get("tier"), str) else None,
        playstyle=d.get("playstyle") if isinstance(d.get("playstyle"), str) else None,
        investment=d.get("investment") if isinstance(d.get("investment"), str) else None,
        requirements=normalize_requirements(d.get("requirements")),
        tags=tuple(d.get("tags") or ()), raw=d)


_CACHE: dict[str, tuple[tuple, Catalog]] = {}


def _signature(root: Path) -> tuple:
    files = sorted(list(root.rglob("*.yaml")) + list(root.rglob("*.yml"))) if root.exists() else []
    return tuple((p.as_posix(), p.stat().st_mtime_ns, p.stat().st_size) for p in files)


def load_catalog(content_dir: Path | None = None) -> Catalog:
    """Validated entries of the advisor's categories; cached until a content file changes
    (researchers edit the YAML while the server runs)."""
    root = Path(content_dir or config.CONTENT_DIR)
    sig = _signature(root)
    hit = _CACHE.get(str(root))
    if hit and hit[0] == sig:
        return hit[1]
    res = content.load_content(root)
    entries = [_entry(e) for e in res.entries]
    # Patch-change entries also use category farming/progression; only strategy- and
    # checklist-shaped entries that are not rule changes are advice material.
    strategies = [e for e in entries if e.category == "farming" and not e.is_rule_change
                  and ("requirements" in e.raw or "loop" in e.raw)]
    strategy_ids = {e.id for e in strategies}
    cat = Catalog(
        strategies=strategies,
        bosses=[e for e in entries if e.category == "boss"],
        progression=[e for e in entries if e.category == "progression" and e.raw.get("checklist")],
        mistakes=[e for e in entries if e.id.startswith(MISTAKE_PREFIX)],
        skipped=len(res.errors),
        changes=[e for e in entries if e.category in _CHANGE_CATEGORIES and e.id not in strategy_ids
                 and (e.file.startswith("patch/") or (e.category == "farming" and e.is_rule_change))],
        league_end=_league_end(entries))
    _CACHE[str(root)] = (sig, cat)
    return cat


_CHANGE_CATEGORIES = ("farming", "league", "progression")


def _league_end(entries: list[Entry]) -> dict[str, str]:
    """patch -> ISO date its leagues ended: the newest source date of a `league-end` entry
    (e.g. the hotfix thread that announced the end of the 0.5 leagues)."""
    out: dict[str, str] = {}
    for e in entries:
        if "league-end" not in e.tags:
            continue
        dates = [str(s.get("date")) for s in e.sources if s.get("date")]
        if dates:
            mm = major_minor(e.patch) or e.patch
            out[mm] = max(dates + ([out[mm]] if mm in out else []))
    return out


# --- active patch ------------------------------------------------------------------------------

@dataclass(frozen=True)
class PatchInfo:
    patch: str | None          # major.minor live now, e.g. "1.0"
    version: str | None        # newest released version, e.g. "1.0.0"
    since: str | None          # date the major.minor went live
    days_live: int | None
    official_notes: bool       # GGG notes for it are indexed (not only a mirror)
    source: str = "patch notes in data/raw/patchnotes (release dates)"
    requested: bool = False    # chosen by the caller (patch= / league_start=), not the live one

    @property
    def league_start(self) -> bool:
        return self.days_live is not None and self.days_live <= LEAGUE_START_DAYS

    @property
    def pre_release(self) -> bool:
        """Not launched yet: everything known about it is preview information."""
        return self.days_live is not None and self.days_live < 0

    def as_dict(self) -> dict:
        """Compact: flags only when true, version only when it says more than the patch."""
        out = {"patch": self.patch, "since": self.since, "days_live": self.days_live, "source": self.source}
        if self.version and self.version != self.patch:
            out["version"] = self.version
        if not self.official_notes:
            out["official_notes"] = False
        for flag in ("league_start", "requested", "pre_release"):
            if getattr(self, flag):
                out[flag] = True
        return out


def target_patch(live: PatchInfo, patch: str | None = None, league_start: bool | None = None,
                 known: set[str] | None = None, today: date | None = None) -> PatchInfo:
    """The patch to advise for: `patch` if given, the newest launch when `league_start` (the
    league about to start or just started), else `live` (active_patch()).
    Raises ValueError with a short message for a patch nobody knows about."""
    from poe2mcp.patch import RELEASES

    if patch is None and not league_start:
        return live
    today = today or datetime.now(UTC).date()
    if patch is None:
        newest = max(RELEASES, key=lambda p: version_tuple(p) or ())
        launch = date.fromisoformat(RELEASES[newest])
        mm = newest if (launch - today).days >= -LEAGUE_START_DAYS else (live.patch or newest)
    else:
        mm = major_minor(str(patch).strip())
        allowed = set(RELEASES) | (known or set())
        if not version_tuple(mm) or mm not in allowed:
            raise ValueError(f"unknown patch {patch!r}; use one of {', '.join(sorted(allowed))}")
    since = RELEASES.get(mm)
    days = (today - date.fromisoformat(since)).days if since else None
    official = live.official_notes if mm == live.patch else \
        any(version_matches(v, mm) for v in patchnotes.official_versions())
    how = f"requested patch={patch}" if patch is not None else "league_start=true (newest launch)"
    return PatchInfo(mm, mm, since, days, official, f"{how}; launch dates from poe2mcp.patch",
                     requested=True)


_PATCH_CACHE: tuple[float, PatchInfo] | None = None
_PATCH_TTL_S = 60.0


def active_patch(now: datetime | None = None, releases: dict[str, datetime] | None = None,
                 official: list[str] | None = None) -> PatchInfo:
    """The patch live at `now`: newest version whose patch notes were posted by then. Derived
    from the indexed patch notes, so it moves by itself when new notes are saved."""
    global _PATCH_CACHE
    default = now is None and releases is None and official is None
    if default and _PATCH_CACHE and time.monotonic() - _PATCH_CACHE[0] < _PATCH_TTL_S:
        return _PATCH_CACHE[1]
    now = now or datetime.now(UTC)
    official = patchnotes.official_versions() if official is None else official
    if releases is None:
        # Patch-note post dates are NOT launch dates (1.0 notes appear days before servers go
        # up), so the live patch comes from poe2mcp.patch (launch dates + installed game data).
        from poe2mcp.patch import live_patch

        mm, since_iso = live_patch(now.date())
        days = (now.date() - datetime.fromisoformat(since_iso).date()).days if since_iso else None
        info = PatchInfo(mm, mm, since_iso, days, any(version_matches(v, mm) for v in official),
                         "poe2mcp.patch.live_patch (launch dates + installed game data)")
        if default:
            _PATCH_CACHE = (time.monotonic(), info)
        return info
    live = {re.sub(r"-(hotfix|restart|maintenance)\d*$", "", v): d for v, d in releases.items()
            if d <= now and version_tuple(v)}
    if not live:
        info = PatchInfo(None, None, None, None, False, "no patch notes indexed")
    else:
        version = max(live, key=version_tuple)
        mm = major_minor(version)
        since = min(d for v, d in releases.items() if d <= now and major_minor(v) == mm)
        info = PatchInfo(mm, version, since.date().isoformat(), (now - since).days,
                         any(version_matches(v, mm) for v in official))
    if default:
        _PATCH_CACHE = (time.monotonic(), info)
    return info


def patch_relation(entry_patch: str, active: str | None) -> str:
    """current | any | older | newer | unknown — how an entry's patch relates to the live one."""
    if entry_patch == "any":
        return "any"
    a, e = version_tuple(active), version_tuple(major_minor(entry_patch))
    if not a or not e:
        return "unknown"
    if e[:2] == a[:2]:
        return "current"
    return "older" if e < a else "newer"
