"""Name matching for price lookups.

The trap this guards against: "Exalted Orb", "Greater Exalted Orb" and "Perfect Exalted Orb" are
different items with prices that differ by orders of magnitude. A plain fuzzy matcher happily
maps one onto another. So matching goes strictly from safe to loose:

  1. exact (after normalisation) on name, poe.ninja id or detailsId, plus a few player aliases;
  2. "all query words present" — the candidate with the FEWEST extra words wins, so
     "exalted" -> Exalted Orb, never Greater Exalted Orb;
  3. typo-level fuzzy match, refused whenever tier words (greater/perfect/lesser...) differ or
     a whole word is swapped: "Perfect Essence of Haste" is close to "Perfect Essence of
     Battle" as a string, but it is a different item, not a typo.

A "partial" match may never ADD a tier word either: when poe.ninja lists only "Perfect Essence
of the Mind", the query "Essence of the Mind" must not get the Perfect price (A12-1: 551 ex for
an item worth a few). Such hits come back as confidence "other_tier", which every caller treats
as "not found" and shows as a candidate instead.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

# Words that change which item it is, not how it is spelled.
TIER_WORDS = frozenset({"greater", "perfect", "lesser", "ancient", "faded", "diluted",
                        "concentrated", "potent", "corrupted", "vaal"})

# Player shorthand -> canonical name. Only ones that are not already poe.ninja ids.
ALIASES = {
    "div": "divine orb", "divine": "divine orb",
    "ex": "exalted orb", "exa": "exalted orb", "exalt": "exalted orb", "exalted": "exalted orb",
    "c": "chaos orb", "chaos": "chaos orb",
    "alchemy": "orb of alchemy", "annulment": "orb of annulment",
    "augmentation": "orb of augmentation", "transmutation": "orb of transmutation",
    "trans": "orb of transmutation", "regal": "regal orb", "mirror": "mirror of kalandra",
}

_FUZZY_CUTOFF = 0.82
_WORD_CUTOFF = 0.75      # each query word must be a typo of some candidate word


def _stem(tok: str) -> str:
    # "orbs" == "orb"; applied to both sides, so "chaos" -> "chao" is harmless.
    return tok[:-1] if len(tok) > 3 and tok.endswith("s") and not tok.endswith("ss") else tok


def normalize(text: str) -> str:
    text = text.lower().replace("’", "").replace("'", "").replace("-", " ")
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    return " ".join(_stem(t) for t in text.split())


@dataclass(frozen=True)
class Match:
    item: object
    confidence: str            # exact | partial | ambiguous | other_tier | fuzzy
    alternatives: tuple[str, ...] = ()


# Confidences under which a price may be quoted for the query; anything else is another item.
SAFE = ("exact", "partial")


def _keys(item) -> set[str]:
    keys = {normalize(item.name)}
    for attr in ("id", "details_id"):
        val = getattr(item, attr, None)
        if val:
            keys.add(normalize(val))
    return keys


def _cover(q_tokens: set[str], c_tokens: set[str]) -> set[str] | None:
    """Candidate tokens matched by the query (each query word equal to, or a >=3-letter prefix
    of, a candidate word: "exalt" -> "exalted"), or None if some query word matches nothing.
    Tier words must match exactly — "great" must not select Greater."""
    used = set()
    for qt in q_tokens:
        if qt in c_tokens:
            used.add(qt)
            continue
        hit = next((ct for ct in sorted(c_tokens) if len(qt) >= 3 and ct.startswith(qt)
                    and ct not in TIER_WORDS), None)
        if hit is None:
            return None
        used.add(hit)
    return used


def best_match(query: str, items: list) -> Match | None:
    """Items need `.name` (and optionally `.id`, `.details_id`)."""
    q = normalize(query)
    if not q or not items:
        return None
    alias = ALIASES.get(q)
    if alias:
        alias = normalize(alias)

    for want in (q, alias):
        if want:
            hits = [it for it in items if want in _keys(it)]
            if hits:
                return Match(hits[0], "exact")

    q_tokens = set(q.split())
    subset, other_tier = [], []
    for it in items:
        c_tokens = set(normalize(it.name).split())
        used = _cover(q_tokens, c_tokens)
        if used is None:
            continue
        extra = c_tokens - used
        # An extra tier word means a different tier of the item, never a fuller spelling.
        (other_tier if extra & TIER_WORDS else subset).append((len(extra), len(it.name), it))
    if not subset and other_tier:
        other_tier.sort(key=lambda t: (t[0], t[1]))
        return Match(other_tier[0][2], "other_tier", tuple(t[2].name for t in other_tier[1:4]))
    if subset:
        subset.sort(key=lambda t: (t[0], t[1]))
        best_extra = subset[0][0]
        alts = tuple(t[2].name for t in subset[1:4])
        # Several equally good candidates = the query is ambiguous; still answer, but say so.
        conf = "partial" if sum(1 for t in subset if t[0] == best_extra) == 1 else "ambiguous"
        return Match(subset[0][2], conf, alts)

    q_tiers = q_tokens & TIER_WORDS
    scored = []
    for it in items:
        n = normalize(it.name)
        if set(n.split()) & TIER_WORDS != q_tiers:
            continue
        ratio = difflib.SequenceMatcher(None, q, n).ratio()
        if ratio >= _FUZZY_CUTOFF and _words_are_typos(q.split(), n.split()):
            scored.append((ratio, it))
    if not scored:
        return None
    scored.sort(key=lambda t: -t[0])
    return Match(scored[0][1], "fuzzy", tuple(t[1].name for t in scored[1:4]))


def _words_are_typos(q_words: list[str], c_words: list[str]) -> bool:
    return all(max((difflib.SequenceMatcher(None, w, c).ratio() for c in c_words), default=0)
               >= _WORD_CUTOFF for w in q_words)


def suggestions(query: str, items: list, limit: int = 5) -> list[str]:
    """Closest names for a query that matched nothing safely ("did you mean"), best first:
    names sharing the most query words, then by string similarity. For display only."""
    q = normalize(query)
    if not q:
        return []
    q_tokens = set(q.split())
    scored = []
    for it in items:
        n = normalize(it.name)
        shared = len(q_tokens & set(n.split()))
        ratio = difflib.SequenceMatcher(None, q, n).ratio()
        if shared or ratio >= 0.6:
            scored.append((shared, ratio, it.name))
    scored.sort(key=lambda t: (-t[0], -t[1]))
    return list(dict.fromkeys(t[2] for t in scored))[:limit]
