"""Shared types and helpers of the knowledge base: chunks, source authority, patch versions.

Why a separate module: content, wiki, patch notes and reddit all emit the same `Chunk` and must
agree on authority ranks and version ordering, otherwise ranking across sources is meaningless.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

from poe2mcp.kb import glossary

# Source priority from the brief: dev_post > patchnotes > wiki > poe2db > guide > reddit/youtube.
AUTHORITY: dict[str, int] = {
    "dev_post": 6,
    "patchnotes": 5,
    "wiki": 4,
    "poe2db": 3,
    "guide": 2,
    "other": 2,
    "reddit": 1,
    "youtube": 1,
}

CONFIDENCES = ("verified", "likely", "unverified")

# Rough token estimate (English, mixed numbers): ~4 chars per token. Good enough for chunk sizing.
CHARS_PER_TOKEN = 4
CHUNK_MIN_TOKENS = 300
CHUNK_MAX_TOKENS = 800


@dataclass
class Chunk:
    id: str
    source_kind: str
    title: str
    text: str
    section: str = ""
    url: str = ""
    patch: str = ""                  # "0.5", "1.0", "0.5.5f", "any" or "" when unknown
    confidence: str = "likely"
    rev_timestamp: str = ""          # ISO-8601 (wiki revision, post date, reddit created)
    category: str = ""
    tags: list[str] = field(default_factory=list)
    entities: list[str] = field(default_factory=list)
    doc: str = ""                    # file the chunk came from (relative), for status/debug
    extra: dict = field(default_factory=dict)
    authority_rank: int | None = None

    def __post_init__(self) -> None:
        if self.authority_rank is None:
            self.authority_rank = AUTHORITY.get(self.source_kind, 1)


def est_tokens(text: str) -> int:
    return max(1, len(text) // CHARS_PER_TOKEN)


# --- versions -------------------------------------------------------------------------------

_VER_RE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?([a-z])?(?:-(hotfix|restart|maintenance)(\d*))?")


def version_tuple(v: str | None) -> tuple[int, ...] | None:
    """Sortable key for "0.5", "0.5.5f", "0.5.5-hotfix10", "1.0.0". None for "any"/unknown.

    Hotfixes sort after their base patch; a letter patch (0.5.5f) after all hotfixes of 0.5.5.
    """
    if not v:
        return None
    m = _VER_RE.match(v.strip().lower())
    if not m:
        return None
    major, minor = int(m.group(1)), int(m.group(2))
    patch = int(m.group(3)) if m.group(3) else 0
    letter = (ord(m.group(4)) - ord("a") + 1) if m.group(4) else 0
    sub = 0
    if m.group(5):
        sub = 1 + (int(m.group(6)) if m.group(6) else 0)
    return (major, minor, patch, letter, sub)


def version_matches(patch: str, wanted: str) -> bool:
    """`wanted`="1.0" matches "1.0", "1.0.0", "1.0.1b"; "0.5.5" matches "0.5.5f-hotfix"."""
    if not wanted:
        return True
    p, w = (patch or "").lower(), wanted.lower().strip()
    if p == w:
        return True
    pt, wt = version_tuple(p), version_tuple(w)
    if pt is None or wt is None:
        return False
    # Compare only the components the caller specified (major.minor[.patch[letter]]).
    n = 2 + (1 if re.match(r"^\d+\.\d+\.\d+", w) else 0) + (1 if re.match(r"^\d+\.\d+\.\d+[a-z]", w) else 0)
    return pt[:n] == wt[:n]


def major_minor(v: str) -> str:
    t = version_tuple(v)
    return f"{t[0]}.{t[1]}" if t else (v or "")


def parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


class PatchCalendar:
    """Maps a timestamp to the patch that was live then (from patch-note release dates).

    Wiki revisions and reddit posts carry only a date; knowing "this was written during 0.5.5"
    is what lets newer-patch knowledge win over older text.
    """

    def __init__(self, releases: dict[str, datetime]):
        items = sorted(((d, v) for v, d in releases.items() if version_tuple(v)), key=lambda x: x[0])
        self._dates = [d for d, _ in items]
        self._versions = [v for _, v in items]

    def patch_at(self, ts: str | datetime | None) -> str:
        d = ts if isinstance(ts, datetime) else parse_iso(ts)
        if d is None or not self._dates:
            return ""
        i = bisect.bisect_right(self._dates, d) - 1
        if i < 0:
            return ""
        # Hotfix/restart threads are not content patches: report their base version.
        return re.sub(r"-(hotfix|restart|maintenance)\d*$", "", self._versions[i])


_STOP = set("""a an and are as at be by can do does for from how i in is it its me my of on or
so that the this to was what when where which who why will with work works you your vs versus
explain tell about poe poe2 path exile game get gets getting got much many need should if
there any some into than then also just""".split())

# Community shorthand -> wiki terms. Small on purpose: only abbreviations players actually type.
_SYNONYMS = {
    "crit": "critical", "es": "energy shield", "dot": "damage over time", "ele": "elemental",
    "res": "resistance", "aoe": "area", "ms": "movement speed", "phys": "physical",
    "dps": "damage", "hp": "life", "ehp": "life", "mtx": "microtransaction",
}


# A game version written in a question ("in 1.0", "0.5.5", "patch 0.5.5h"). Not a stat value:
# "1.5 attacks per second" has a unit word next to it, which callers check (see query_version).
_QVER = re.compile(r"(?<![\w.])(\d\.\d(?:\.\d{1,2}[a-z]?)?)(?![\w.]|%|\s*(?:x|s|sec|m|aps|"
                   r"seconds?|metres?|meters?|times|секунд|сек|раз|м)\b)", re.I)


def query_version(q: str) -> str | None:
    """The game version a question asks about ("что поменяли в ядах в 1.0" -> "1.0"), or None.

    Search uses it as a soft boost for chunks of that patch: a version is a filter, not two
    search terms "1" and "0" (which match every chunk containing a digit)."""
    for m in _QVER.finditer(q or ""):
        v = m.group(1).lower()
        t = version_tuple(v)
        if t and (t[0], t[1]) != (0, 0):
            return v
    return None


def query_terms(q: str) -> list[str]:
    """Search terms of a question: English words (stopwords dropped, shorthand expanded) plus
    the English glossary terms of any Russian words — the indexed sources are all English.

    Bare numbers are dropped when the question has any word term: "50% of a 5000 hit" is the
    player's arithmetic, and "5000" as an OR-term ranked Stash tabs ("holds up to 5000") first.
    A game version ("1.0") is never split into digit terms: see query_version.
    """
    q = _QVER.sub(" ", q or "")
    words = re.findall(r"[a-z0-9][a-z0-9'+]*", q.lower())
    if glossary.has_cyrillic(q):
        words += glossary.translate(q)
    out: list[str] = []
    for w in words:
        w = w.strip("'")
        if not w or w in _STOP:
            continue
        for t in _SYNONYMS.get(w, w).split():
            if t not in out:
                out.append(t)
    words_only = [t for t in out if not t.isdigit()]
    return words_only or out


def fts_query(q: str) -> str:
    """OR-query of quoted terms: bm25 rewards documents matching more (and rarer) terms."""
    return " OR ".join(f'"{t}"' for t in query_terms(q))
