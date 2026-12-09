"""Targets, state projections and the candidate pool of one random pick.

Projection is what keeps exact maths tractable. A target only cares, for every mod, about
(affix, mod groups, which target matchers it satisfies). Mods sharing those are merged into one
representative whose weight is the sum of its eligible members — exact, because at most one mod
per group can exist and the representative's pick probability equals "some member is picked".

Modes:
  concrete  every mod is itself (previews of small steps)
  group     merge per (affix, groups, signature) — exact for any target
  lumped    additionally merge all target-irrelevant groups of an affix into one bucket whose
            availability with k bucket mods present is the expected weight of the groups NOT
            taken by k weight-proportional draws (heavy groups are the likely ones to be on the
            item already). Approximate; used by the planner and validated by concrete
            Monte-Carlo. (A mean-group-weight version, W*(G-k)/G, overstated the bucket by up to
            6x on skewed pools and the plan cost by 40-80 %: audit A08.)
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass, field

import numpy as np

from poe2mcp.craft.model import AFFIXES, BaseDef, ItemMod, ItemState, ModDef, Rules, worst_confidence


@dataclass(frozen=True)
class Matcher:
    """Conditions a single mod must satisfy (all given fields must hold)."""

    mod_ids: frozenset[str] = frozenset()
    groups: frozenset[str] = frozenset()
    text: str = ""
    max_tier: int | None = None
    min_level: int | None = None
    affix: str | None = None

    def matches(self, m: ModDef) -> bool:
        if m.lumped or m.id.startswith("~"):
            return False
        if self.mod_ids and m.id not in self.mod_ids:
            return False
        # a group name is either the ladder (as mods_for_base lists it) or the exclusivity group
        if self.groups and not (m.group_names() & self.groups):
            return False
        if self.text and self.text not in m.text.lower():
            return False
        if self.affix and m.affix != self.affix:
            return False
        if self.max_tier is not None and (m.tier is None or m.tier > self.max_tier):
            return False
        if self.min_level is not None and m.level < self.min_level:
            return False
        return True

    def describe(self) -> str:
        parts = []
        if self.mod_ids:
            parts.append("mod in " + ",".join(sorted(self.mod_ids)))
        if self.groups:
            parts.append("group " + "/".join(sorted(self.groups)))
        if self.text:
            parts.append(f"text~'{self.text}'")
        if self.affix:
            parts.append(self.affix)
        if self.max_tier is not None:
            parts.append(f"tier<={self.max_tier}")
        if self.min_level is not None:
            parts.append(f"level>={self.min_level}")
        return " ".join(parts) or "any mod"


@dataclass(frozen=True)
class Clause:
    """At least `at_least` distinct mods on the item each match one of `matchers`.

    Sum clause (`min_total` set, "total elemental res >= 80"): every matcher stands for a band of
    tiers worth `values[i]` (the band's lowest roll, so a reached total is guaranteed whatever
    the rolls); the mods' values must add up to at least `min_total`."""

    matchers: tuple[Matcher, ...]
    at_least: int = 1
    min_total: float | None = None
    values: tuple[float, ...] = ()
    label: str = ""


@dataclass(frozen=True)
class Target:
    clauses: tuple[Clause, ...]

    @property
    def matchers(self) -> tuple[Matcher, ...]:
        return tuple(m for c in self.clauses for m in c.matchers)

    def _ranges(self) -> list[range]:
        out, i = [], 0
        for c in self.clauses:
            out.append(range(i, i + len(c.matchers)))
            i += len(c.matchers)
        return out

    def _clause_scores(self, sigs: list[tuple[bool, ...]]) -> list[tuple[float, float]]:
        """(achieved, needed) per clause: matching mods (capped at at_least) or the total."""
        out = []
        for clause, idx in zip(self.clauses, self._ranges(), strict=True):
            if clause.min_total is not None:
                tot = 0.0
                for s in sigs:
                    vals = [clause.values[j - idx.start] for j in idx if s[j]]
                    if vals:
                        tot += max(vals)
                out.append((min(tot, clause.min_total), clause.min_total))
            else:
                n = sum(1 for s in sigs if any(s[j] for j in idx))
                out.append((min(n, clause.at_least), clause.at_least))
        return out

    def satisfied(self, item: ItemState, sig) -> bool:
        sigs = [sig(im.mod) for im in item.mods]
        for clause, idx in zip(self.clauses, self._ranges(), strict=True):
            if clause.min_total is not None:
                (got, need), = self._clause_scores_one(clause, idx, sigs)
                if got < need - 1e-9:
                    return False
                continue
            n = sum(1 for s in sigs if any(s[j] for j in idx))
            if n < clause.at_least:
                return False
        return True

    @staticmethod
    def _clause_scores_one(clause: Clause, idx: range, sigs) -> list[tuple[float, float]]:
        tot = 0.0
        for s in sigs:
            vals = [clause.values[j - idx.start] for j in idx if s[j]]
            if vals:
                tot += max(vals)
        return [(min(tot, clause.min_total), clause.min_total)]

    def progress(self, item: ItemState, sig) -> float:
        """How much of the target the item has: per clause the share met (0..1), summed. Used
        to rank revealed desecration options by what they add to THIS item (audit CR3-03)."""
        return sum(got / need if need > 0 else 1.0
                   for got, need in self._clause_scores([sig(im.mod) for im in item.mods]))

    def describe(self) -> list[str]:
        return [c.label or ((f">={c.at_least} of " if c.at_least > 1 or len(c.matchers) > 1
                             else "") + " | ".join(m.describe() for m in c.matchers))
                for c in self.clauses]


# --------------------------------------------------------------------------- bucket availability

BUCKETS = ("~other_", "~abyss_")      # lumped neutral mods: normal pool / Abyssal lord mods


@functools.lru_cache(maxsize=8192)
def expected_remaining(ws: tuple[float, ...], k: int) -> float:
    """Expected total weight of the groups left after k draws without replacement, each draw
    picking a group with probability proportional to its weight. Exact (closed forms for the
    last two draws, vectorised); `ws` sorted so equal pools share the cache entry."""
    w = np.asarray(ws, dtype=float)
    total = float(w.sum())
    if k <= 0:
        return total
    if k >= len(ws) or total <= 0:
        return 0.0
    q = float((w * w).sum())
    if k == 1:
        return total - q / total
    if k == 2:
        rest = total - w
        q_rest = q - w * w
        r1 = np.where(rest > 0, rest - q_rest / np.where(rest > 0, rest, 1.0), 0.0)
        return float((w / total * r1).sum())
    if k == 3:
        rest = total - w                                    # after drawing g
        rest2 = rest[:, None] - w[None, :]                  # after drawing g then h
        q2 = q - (w * w)[:, None] - (w * w)[None, :]
        r1 = np.where(rest2 > 0, rest2 - q2 / np.where(rest2 > 0, rest2, 1.0), 0.0)
        p_h = np.where(rest[:, None] > 0, w[None, :] / np.where(rest > 0, rest, 1.0)[:, None], 0.0)
        np.fill_diagonal(p_h, 0.0)
        r2 = (p_h * r1).sum(axis=1)
        return float((w / total * r2).sum())
    acc = 0.0
    for i, wi in enumerate(ws):
        if wi > 0:
            acc += wi / total * expected_remaining(ws[:i] + ws[i + 1:], k - 1)
    return acc


# --------------------------------------------------------------------------- projection

_NUM_SLOT = re.compile(r"\((-?\d+(?:\.\d+)?)-(-?\d+(?:\.\d+)?)\)|(-?\d+(?:\.\d+)?)")


def combined_text(ms: list[ModDef]) -> str:
    """Text covering several tiers: '+(36-45)% to Cold Resistance' for T1+T2 (first mod's text
    when the members do not share one number layout)."""
    slots: list[list[tuple[float, float]]] = []
    for m in ms:
        nums = [(float(a), float(b)) if a else (float(c), float(c))
                for a, b, c in _NUM_SLOT.findall(m.text)]
        if slots and len(nums) != len(slots[0]):
            return ms[0].text
        slots.append(nums)
    if not slots or not slots[0]:
        return ms[0].text
    lo = [min(s[i][0] for s in slots) for i in range(len(slots[0]))]
    hi = [max(s[i][1] for s in slots) for i in range(len(slots[0]))]
    it = iter(zip(lo, hi, strict=True))

    def fmt(x: float) -> str:
        return str(int(x)) if x.is_integer() else f"{x:g}"

    def sub(_m: re.Match) -> str:
        a, b = next(it)
        return fmt(a) if a == b else f"({fmt(a)}-{fmt(b)})"

    return _NUM_SLOT.sub(sub, ms[0].text)


class Projection:
    def __init__(self, pool: list[ModDef], target: Target | None = None, mode: str = "concrete",
                 keep_levels: bool = False, keep_tags: bool = False):
        self.mode = mode
        self.target = target
        self.matchers = target.matchers if target else ()
        self.keep_levels = keep_levels
        self.keep_tags = keep_tags
        self._sig_cache: dict[str, tuple[bool, ...]] = {}
        self._reps: dict[str, ModDef] = {}
        self._rep_sig: dict[str, tuple[bool, ...]] = {}
        self._key_cache: dict[str, str] = {}
        self.relevant_groups = {g for m in pool if any(self.sig(m)) for g in m.groups}
        if mode != "concrete":
            members: dict[str, list[ModDef]] = {}
            for m in pool:
                members.setdefault(self.key(m), []).append(m)
            for k, ms in members.items():
                self._reps[k] = self._make_rep(k, ms)

    # signature = which matchers a mod satisfies
    def sig(self, m: ModDef) -> tuple[bool, ...]:
        if m.id in self._rep_sig:
            return self._rep_sig[m.id]
        s = self._sig_cache.get(m.id)
        if s is None:
            s = tuple(mt.matches(m) for mt in self.matchers)
            self._sig_cache[m.id] = s
        return s

    def is_neutral(self, m: ModDef) -> bool:
        return not any(self.sig(m)) and not (set(m.groups) & self.relevant_groups)

    def key(self, m: ModDef) -> str:
        k = self._key_cache.get(m.id)
        if k is None:
            k = self._key(m)
            self._key_cache[m.id] = k
        return k

    def _key(self, m: ModDef) -> str:
        if self.mode == "concrete" or m.id.startswith("~"):
            return m.id
        if self.mode == "lumped" and self.is_neutral(m):
            # lord mods get their own bucket (they are only offered by a reveal). Approximation:
            # a few lord mods share a group with normal mods (Strength/Dexterity, LifeLeech), and
            # bucket members have no groups, so that exclusion is not seen across the two
            # buckets (at most one desecrated mod; Monte-Carlo on the exact pool checks the plan)
            return f"~abyss_{m.affix}" if m.lord else f"~other_{m.affix}"
        bits = "".join("1" if b else "0" for b in self.sig(m))
        k = f"{m.affix}|{'+'.join(sorted(m.groups))}|{bits}"
        if self.keep_levels:
            k += f"|L{m.level}"
        if self.keep_tags:
            k += "|T" + ",".join(sorted(m.tags))
        return k

    def _make_rep(self, key: str, ms: list[ModDef]) -> ModDef:
        m0 = ms[0]
        if key.startswith(BUCKETS):
            groups = {g for m in ms for g in m.groups}
            kind = "Abyssal lord" if key.startswith("~abyss_") else "other"
            rep = ModDef(id=key, affix=m0.affix, groups=(), level=min(m.level for m in ms),
                         confidence=worst_confidence(m.confidence for m in ms),
                         text=f"{kind} {m0.affix} ({len(groups)} groups)", lumped=len(groups),
                         members=len(ms), lord="abyss" if kind != "other" else "")
        else:
            tiers = sorted(m.tier for m in ms if m.tier is not None)
            label = m0.text if len(ms) == 1 else (
                f"{combined_text(ms)} [{len(ms)} tiers"
                + (f" T{tiers[0]}-T{tiers[-1]}" if tiers else "") + "]")
            ladders = {m.ladder for m in ms}
            rep = ModDef(id=key, affix=m0.affix, groups=m0.groups,
                         level=min(m.level for m in ms), tier=tiers[0] if tiers else None,
                         tags=m0.tags, confidence=worst_confidence(m.confidence for m in ms),
                         text=label, members=len(ms),
                         ladder=m0.ladder if len(ladders) == 1 else "")
        self._rep_sig[rep.id] = tuple(any(self.sig(m)[i] for m in ms)
                                      for i in range(len(self.matchers))) if not rep.lumped \
            else tuple(False for _ in self.matchers)
        return rep

    def rep(self, m: ModDef) -> ModDef:
        if self.mode == "concrete" or m.id.startswith("~") and m.id in self._reps:
            return m
        k = self.key(m)
        if k not in self._reps:            # a mod outside the pool (e.g. essence-only)
            self._reps[k] = self._make_rep(k, [m])
        return self._reps[k]

    def project_item(self, item: ItemState) -> ItemState:
        if self.mode == "concrete":
            return item
        return item.replace(mods=tuple(ItemMod(self.rep(im.mod), im.fractured, im.crafted,
                                               im.desecrated) for im in item.mods))

    def merge(self, eligible: list[ModDef], item: ItemState) -> list[tuple[ModDef, float]]:
        """Eligible concrete mods -> (representative, weight) choices for one pick."""
        if self.mode == "concrete":
            return [(m, m.weight) for m in eligible]
        acc: dict[str, float] = {}
        bucket_groups: dict[str, dict[tuple[str, ...], float]] = {}
        for m in eligible:
            k = self.key(m)
            acc[k] = acc.get(k, 0.0) + m.weight
            if k.startswith(BUCKETS):
                per = bucket_groups.setdefault(k, {})
                per[m.groups] = per.get(m.groups, 0.0) + m.weight
        out = []
        for k, w in acc.items():
            if k in bucket_groups:
                present = sum(1 for im in item.mods if im.mod.id == k)
                if present:
                    w = expected_remaining(tuple(sorted(bucket_groups[k].values())), present)
            if w > 0:
                out.append((self._reps[k], w))
        return out


# --------------------------------------------------------------------------- context


@dataclass
class CraftContext:
    """Everything one computation needs: rules, base, concrete pool and a projection."""

    rules: Rules
    base: BaseDef
    pool: list[ModDef]
    projection: Projection
    _cand_cache: dict = field(default_factory=dict, repr=False)
    _out_cache: dict = field(default_factory=dict, repr=False)
    _state_intern: dict = field(default_factory=dict, repr=False)

    def limits(self, rarity: str) -> dict[str, int]:
        return self.rules.affix_limits(self.base.item_class, rarity)

    def open_affixes(self, item: ItemState) -> set[str]:
        lim = self.limits(item.rarity)
        return {a for a in AFFIXES if item.count(a) < lim.get(a, 0)}

    def candidates(self, item: ItemState, min_level: int = 0, affix: str | None = None,
                   tag_filter: frozenset[str] | None = None) -> list[tuple[ModDef, float]]:
        """Weighted choices for one random added mod (after slot/group/level/omen filters)."""
        key = (item, min_level, affix, tag_filter)
        hit = self._cand_cache.get(key)
        if hit is not None:
            return hit
        open_a = self.open_affixes(item)
        if affix:
            open_a &= {affix}
        occupied = item.groups()
        # desecrated-only (lord) mods never come from ordinary currency
        eligible = [m for m in self.pool
                    if m.affix in open_a and m.level <= item.ilvl and m.level >= min_level
                    and m.weight > 0 and not m.lord and not (set(m.groups) & occupied)
                    and (tag_filter is None or set(m.tags) & tag_filter)]
        out = self.projection.merge(eligible, item)
        self._cand_cache[key] = out
        return out

    def reveal_candidates(self, item: ItemState, affix: str, min_level: int = 0,
                          lord: str | None = None) -> list[tuple[ModDef, float]]:
        """Weighted options for ONE offered mod when a desecrated `affix` mod is revealed: the
        base's desecrated-only (lord) mods plus, unless the rule 'desecrated_reveal_normal_pool'
        is off, its normal pool; a lord omen keeps only that lord's mods."""
        key = ("reveal", item, affix, min_level, lord)
        hit = self._cand_cache.get(key)
        if hit is not None:
            return hit
        normal = lord is None and self.rules.enabled("desecrated_reveal_normal_pool")
        occupied = item.groups()
        eligible = [m for m in self.pool
                    if m.affix == affix and min_level <= m.level <= item.ilvl and m.weight > 0
                    and ((m.lord and (lord is None or m.lord == lord)) or (normal and not m.lord))
                    and not (set(m.groups) & occupied)]
        out = self.projection.merge(eligible, item)
        self._cand_cache[key] = out
        return out

    def sig(self, m: ModDef) -> tuple[bool, ...]:
        return self.projection.sig(m)


def make_context(rules: Rules, base: BaseDef, pool: list[ModDef], target: Target | None = None,
                 mode: str = "concrete", keep_levels: bool = False,
                 keep_tags: bool = False) -> CraftContext:
    return CraftContext(rules=rules, base=base, pool=pool,
                        projection=Projection(pool, target, mode, keep_levels, keep_tags))
