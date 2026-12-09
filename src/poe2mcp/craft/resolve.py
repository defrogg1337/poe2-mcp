"""Human input -> engine objects: target phrases, mod lines / affix names, in-game item text.

Players do not know internal mod ids ("IncreasedLife7"); they paste the item (Ctrl+C or
Ctrl+Alt+C) and say "life, fire res T1-T2". Everything here resolves against the base's own mod
pool (GameRepo.mods_for_base via craft.source), so the result is the exact pool mod, and every
resolution is reported back ("recognized") so a wrong guess is visible. Ambiguity is never
guessed away: the caller gets candidates.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace

from poe2mcp.craft.model import ModDef
from poe2mcp.craft.pool import _NUM_SLOT, Clause, Matcher

_RANGE = re.compile(r"\(\s*[+-]?\d+(?:\.\d+)?\s*[-—–]\s*[+-]?\d+(?:\.\d+)?\s*\)")
_NUM = re.compile(r"[+-]?\d+(?:\.\d+)?")
_RANGE_PARTS = re.compile(r"\(\s*([+-]?\d+(?:\.\d+)?)\s*[-—–]\s*([+-]?\d+(?:\.\d+)?)\s*\)")


class ResolveError(ValueError):
    """Input could not be mapped onto the pool; message lists candidates."""


def template(text: str) -> str:
    """Comparable mod text: '+92(85-99) to maximum Life', '+(85-99) to maximum Life' and
    '+# to maximum Life' all become '#tomaximumlife' (per line, newline kept for hybrids)."""
    t = text.replace("—", "-").replace("–", "-").replace("#", "1")
    t = _RANGE.sub("#", t)
    t = re.sub(r"[+-]?#", "#", _NUM.sub("#", t))
    return "\n".join(re.sub(r"\s+", "", ln).lower() for ln in t.split("\n"))


def _slots(text: str) -> list[tuple[float, float]]:
    return [(float(a), float(b)) if a else (float(c), float(c)) for a, b, c in _NUM_SLOT.findall(text)]


def _values(text: str) -> list[float]:
    return [abs(float(v)) for v in _NUM.findall(_RANGE.sub("", text.replace("#", "")))]


def _fit(m: ModDef, values: list[float], ranges: list[tuple[float, float]] | None) -> float:
    """0 = rolled values inside the mod's ranges (or tier ranges identical); larger = further."""
    slots = _slots(m.text)
    var = [s for s in slots if s[0] != s[1]]
    if ranges and len(ranges) == len(var):
        return sum(abs(a - c) + abs(b - d) for (a, b), (c, d) in zip(ranges, var, strict=True))
    if not values:
        return 0.0
    if len(values) != len(slots):
        return 1e9
    off = 0.0
    for v, (lo, hi) in zip(values, slots, strict=True):
        lo, hi = sorted((abs(lo), abs(hi)))
        off += 0.0 if lo <= v <= hi else min(abs(v - lo), abs(v - hi))
    return off


def _brief(m: ModDef) -> dict:
    d = {"mod_id": m.id, "text": m.text, "affix": m.affix, "group": m.group_name}
    if m.tier is not None:
        d["tier"] = m.tier
    if m.name:
        d["name"] = m.name
    return d


# --------------------------------------------------------------------------- one mod


@dataclass
class ModMatch:
    mod: ModDef
    how: str
    approx: bool = False
    alternatives: list[ModDef] = field(default_factory=list)   # equally good, other group
    note: str = ""                                             # reading the caller must check


_SPEC_AFFIX = re.compile(r"^\s*\[([PS])\]\s*", re.IGNORECASE)
_SPEC_COUNT = re.compile(r"\s+x\d+\s*$")
_SPEC_FLAGS = re.compile(r"\s*\(([a-z ,]+)\)\s*$", re.IGNORECASE)
_SPEC_TIER = re.compile(r"\s*\(?\bT(\d+)\)?\s*$")
_FLAG_WORDS = {"fractured": "fractured", "essence": "essence", "crafted": "essence",
               "desecrated": "desecrated"}
_LORDS = {"ulaman", "amanamu", "kurgal"}


@dataclass
class ModSpec:
    line: str
    affix: str | None = None
    tier: int | None = None
    flags: dict = field(default_factory=dict)


def parse_mod_spec(text: str) -> ModSpec:
    """A current-mod string in any format the craft tools print -> its parts:
    '[P] (68-79)% increased Energy Shield T3 (essence)' -> line, affix=prefix, tier=3,
    flags={essence}. 'a / b' is a hybrid mod written on one line (R4-S05/S07: the tools' own
    output and the exact tier text were rejected as current_mods)."""
    s = text.strip()
    out = ModSpec(s)
    m = _SPEC_AFFIX.match(s)
    if m:
        out.affix = "prefix" if m.group(1).upper() == "P" else "suffix"
        s = s[m.end():]
    s = _SPEC_COUNT.sub("", s)
    m = _SPEC_FLAGS.search(s)
    if m:
        words = [w.strip().lower() for w in m.group(1).split(",")]
        if words and all(w in _FLAG_WORDS or w in _LORDS for w in words):
            out.flags = {_FLAG_WORDS[w]: True for w in words if w in _FLAG_WORDS}
            if any(w in _LORDS for w in words):
                out.flags["desecrated"] = True
            s = s[:m.start()]
    m = _SPEC_TIER.search(s)
    if m and m.start() > 0:
        out.tier = int(m.group(1))
        s = s[:m.start()]
    out.line = re.sub(r"\s+/\s+", "\n", s.strip())
    return out


def find_mod(pool: list[ModDef], line: str, affix: str | None = None, tier: int | None = None,
             name: str | None = None, ranges: list[tuple[float, float]] | None = None,
             extra: list[ModDef] | None = None) -> ModMatch:
    """A mod line ('+92 to maximum Life', '+92(85-99) to maximum Life', the exact tier text
    '(68-79)% increased Energy Shield'), an affix name ('Rotund', 'of Magma'), a mod id or a
    group name with a tier -> the pool mod. `affix`/`tier`/`name`/`ranges` come from Ctrl+Alt+C
    headers (or parse_mod_spec) and break ties. `extra`: essence-only mods tried when the pool
    fails."""
    key = line.strip()
    if ranges is None and _RANGE.search(key):
        # the exact tier text: its ranges pick the tier (it 'matched 7 tiers' before)
        ranges = [(float(a), float(b)) for a, b in _RANGE_PARTS.findall(key)]
    for src, label in ((pool, ""), (extra or [], " (essence-only mod)")):
        by_id = [m for m in src if m.id == key]
        if by_id:
            return ModMatch(by_id[0], "mod id" + label)
        if name is None:
            hit = [m for m in src if m.name and m.name.lower() == key.lower()
                   and (affix is None or m.affix == affix)]
            if len({m.id for m in hit}) == 1:
                return ModMatch(hit[0], "affix name" + label)
            if hit:
                raise ResolveError(f"affix name '{key}' is ambiguous: "
                                   f"{[_brief(m) for m in hit[:6]]}")
        tmpl = template(key)
        cands = [m for m in src if template(m.text) == tmpl and (affix is None or m.affix == affix)]
        if not cands:
            continue
        if name:
            named = [m for m in cands if m.name and m.name.lower() == name.lower()]
            if len(named) == 1:
                return ModMatch(named[0], "text + affix name" + label)
        vals = _values(key)
        if not vals and not ranges and tier is None and len({m.id for m in cands}) > 1:
            raise ResolveError(f"'{key}' matches {len(cands)} tiers; give the rolled value, the "
                               f"tier or the affix name: {[_brief(m) for m in cands[:6]]}")

        def score(m: ModDef) -> tuple:
            return (_fit(m, vals, ranges), 0 if tier is None or m.tier == tier else 1, m.tier or 99)

        best = min(cands, key=score)
        how = "text + tier range" if ranges else (
            "text + rolled value in tier range" if vals else "text + tier")
        # same line, other mod group (rarity exists as prefix AND suffix on rings): keep the
        # best fit per group as alternatives instead of silently picking one
        alts = {}
        for m in sorted(cands, key=score):
            if m.groups != best.groups and score(m)[:2] == score(best)[:2]:
                alts.setdefault(m.groups, m)
        return ModMatch(best, how + label, approx=_fit(best, vals, ranges) > 0,
                        alternatives=list(alts.values()))
    # a group name as mods_for_base lists it ('LocalEnergyShieldPercent'), with a tier
    low = key.lower()
    in_group = [m for m in pool if low in m.group_names() and (affix is None or m.affix == affix)]
    if in_group:
        if tier is not None:
            hit = [m for m in in_group if m.tier == tier]
            if len({m.id for m in hit}) == 1:
                return ModMatch(hit[0], "group name + tier")
        tiers = sorted({m.tier for m in in_group if m.tier is not None})
        raise ResolveError(f"'{key}' is a mod group, not one mod: give its tier ('{key} T3' or "
                           f"{{\"group\": \"{key}\", \"tier\": 3}}; tiers here: {tiers}) or the "
                           "mod line with its rolled value")
    # last resort: a text fragment naming a single mod group
    sub = [m for m in pool if low and low in m.text.lower() and (affix is None or m.affix == affix)]
    if sub and len({m.groups for m in sub}) == 1 and (len(sub) == 1 or tier is not None):
        return ModMatch(next((m for m in sub if m.tier == tier), sub[0]), "text fragment")
    if sub:
        raise ResolveError(f"'{key}' is ambiguous: {[_brief(m) for m in sub[:8]]}")
    raise ResolveError(f"mod '{key}' is not in this base's pool")


# --------------------------------------------------------------------------- targets


def _canon(s: str) -> str:
    """'Fire Resistances' / 'fire resist' / 'fire res' -> 'fire res'."""
    s = re.sub(r"\s+", " ", s.strip().lower())
    return re.sub(r"\bresist(?:ance|ances|s)?\b", "res", s)


_TEXT_ALIASES = {
    "life": "to maximum life", "maximum life": "to maximum life", "max life": "to maximum life",
    "hp": "to maximum life", "flat life": "to maximum life",
    "mana": "to maximum mana", "maximum mana": "to maximum mana", "max mana": "to maximum mana",
    "es": "to maximum energy shield", "energy shield": "to maximum energy shield",
    "fire res": "to fire resistance", "cold res": "to cold resistance",
    "lightning res": "to lightning resistance", "light res": "to lightning resistance",
    "chaos res": "to chaos resistance",
    "all res": "to all elemental resistances", "all elemental res": "to all elemental resistances",
    "rarity": "increased rarity of items found", "item rarity": "increased rarity of items found",
    "cast speed": "increased cast speed", "attack speed": "increased attack speed",
    "movement speed": "increased movement speed", "accuracy": "to accuracy rating",
    "strength": "to strength", "str": "to strength", "dexterity": "to dexterity",
    "dex": "to dexterity", "intelligence": "to intelligence", "int": "to intelligence",
    "all attributes": "to all attributes", "spirit": "to spirit",
}
_ELE = ["to fire resistance", "to cold resistance", "to lightning resistance"]
_ANY_ALIASES = {"ele res": _ELE, "elemental res": _ELE, "res": _ELE + ["to chaos resistance"]}
TEXT_ALIASES = {_canon(k): v for k, v in _TEXT_ALIASES.items()}
ANY_ALIASES = {_canon(k): v for k, v in _ANY_ALIASES.items()}

_TIER_SUFFIX = re.compile(r"[\s(]+t(?:ier)?\s*(?:<=|≤)?\s*(\d+)(?:\s*-\s*t?(\d+))?\s*\)?\s*$",
                          re.IGNORECASE)
_COUNT_PREFIX = re.compile(r"^\s*([1-6])\s*(?:x\b|×)?\s+(?=[a-z])", re.IGNORECASE)


TARGET_KEYS = frozenset({"mod_id", "mod_ids", "group", "groups", "text", "max_tier", "min_level",
                         "affix", "count", "stat", "min", "total"})


@dataclass
class TargetResolution:
    clauses: list[Clause] = field(default_factory=list)
    recognized: list[dict] = field(default_factory=list)


def _split_phrase(text: str) -> tuple[str, int, int | None]:
    """'2 ele res T1-T2' -> ('ele res', 2, 2)."""
    count = 1
    m = _COUNT_PREFIX.match(text)
    if m:
        count, text = int(m.group(1)), text[m.end():]
    max_tier = None
    m = _TIER_SUFFIX.search(text)
    if m and m.start() > 0:
        max_tier = int(m.group(2) or m.group(1))
        text = text[:m.start()]
    return re.sub(r"\s+", " ", text.strip()), count, max_tier


def _groups_of(ms: list[ModDef]) -> list[str]:
    """Group names as mods_for_base shows them (ladder names)."""
    return sorted({m.group_name for m in ms})


def _group_index(pool: list[ModDef]) -> dict[str, str]:
    """lower-case name -> name, for ladder names (what mods_for_base lists) and exclusivity
    groups (engine names) alike."""
    out = {g.lower(): g for m in pool for g in m.groups}
    out.update({m.ladder.lower(): m.ladder for m in pool if m.ladder})
    return out


def _ladder_set(m: ModDef) -> frozenset[str]:
    """Matcher names for 'this mod's tier ladder': tiers are numbered per ladder, so a tier
    limit must not spill over to other ladders sharing the exclusivity group."""
    return frozenset({m.ladder.lower()}) if m.ladder else frozenset(g.lower() for g in m.groups)


def resolve_phrase(pool: list[ModDef], phrase: str) -> tuple[list[Matcher], int, dict]:
    """One target phrase -> (matchers [any of], count, recognition record)."""
    text, count, max_tier = _split_phrase(phrase)
    low, key = text.lower(), _canon(text)
    rec: dict = {"input": phrase}

    def done(ms: list[Matcher], how: str, examples: list[ModDef]):
        rec.update(how=how, matches=[m.describe() for m in ms], groups=_groups_of(examples)[:6])
        if count > 1:
            rec["count"] = count
        return ms, count, rec

    groups = _group_index(pool)
    if low.replace(" ", "") in groups:
        g = groups[low.replace(" ", "")]
        return done([Matcher(groups=frozenset({g.lower()}), max_tier=max_tier)], "group name",
                    [m for m in pool if g.lower() in m.group_names()])
    ids = [m for m in pool if m.id.lower() == low]
    if ids:
        return done([Matcher(mod_ids=frozenset({ids[0].id}))], "mod id", ids)
    named = [m for m in pool if m.name and m.name.lower() == low]
    if named:
        m = named[0]
        rec["note"] = f"affix name '{m.name}' = T{m.tier} {m.text}; target = that tier or better"
        return done([Matcher(groups=_ladder_set(m),
                             max_tier=max_tier if max_tier is not None else m.tier)],
                    "affix name", [m])
    frags = [f for f in ANY_ALIASES.get(key, []) if any(f in m.text.lower() for m in pool)]
    if frags:
        return done([Matcher(text=f, max_tier=max_tier) for f in frags], "shorthand (any of)",
                    [m for m in pool if any(f in m.text.lower() for f in frags)])
    frag = TEXT_ALIASES.get(key)
    if frag and any(frag in m.text.lower() for m in pool):
        return done([Matcher(text=frag, max_tier=max_tier)], "shorthand",
                    [m for m in pool if frag in m.text.lower()])
    if re.search(r"[#\d]", low):
        same = [m for m in pool if template(m.text) == template(low)]
        if same:
            gs = _ladder_set(same[0])
            vals = _values(low)
            if vals:
                # "+90 to maximum Life" = any tier that can roll at least 90
                ok = [m.tier for m in same if m.tier is not None and all(
                    v <= max(abs(a), abs(b)) for v, (a, b) in zip(vals, _slots(m.text), strict=False))]
                mt = Matcher(groups=gs, max_tier=min(max_tier or 99, max(ok)) if ok else max_tier)
                rec["note"] = "number = minimum wanted value: tiers that can roll it"
            else:
                # an exact tier line "(92-100)% increased Energy Shield" = that tier or better
                exact = [m.tier for m in same if m.tier is not None
                         and _RANGE.search(low) and _slots(m.text) == _slots(text)]
                mt = Matcher(groups=gs, max_tier=min([max_tier or 99] + exact)
                             if exact else max_tier)
                if exact:
                    rec["note"] = f"exact tier text: T{min(exact)} or better"
            return done([mt], "mod text", same)
    sub = [m for m in pool if low in m.text.lower()]
    if not sub and _wordtext(low):
        # the mod text without its numbers ('Projectiles deal increased Damage with Hits against
        # Enemies further than 6m': R4-S06 got 'no mod matches')
        w = _wordtext(low)
        sub = [m for m in pool if w in _wordtext(m.text)]
    gs = _groups_of(sub)
    if len(gs) == 1:
        return done([Matcher(groups=frozenset({gs[0].lower()}), max_tier=max_tier)],
                    "text fragment", sub)
    if len(gs) > 1:
        cands = []
        for g in gs[:10]:
            m = min((x for x in sub if x.group_name == g), key=lambda x: x.tier or 99)
            cands.append({"group": g, "affix": m.affix, "example": m.text})
        raise ResolveError(f"target '{phrase}' is ambiguous ({len(gs)} mod groups); use "
                           f"{{\"group\": ...}} or a more specific text: {cands}")
    # nothing in the pool: keep as text so the caller reports "no mod matches"
    return [Matcher(text=low, max_tier=max_tier)], count, {**rec, "how": "no match"}


def _wordtext(text: str) -> str:
    """Letters only ('(60-79)% increased Damage ... 6m' -> 'increased damage ... m')."""
    return " ".join(re.findall(r"[a-z]+", text.lower()))


def _first_max(m: ModDef) -> float | None:
    """Highest roll of the mod's first number (the value a 'min' threshold compares to)."""
    s = _slots(m.text)
    return max(abs(s[0][0]), abs(s[0][1])) if s else None


def _matcher_from_dict(pool: list[ModDef], spec: dict) -> tuple[Matcher, dict | None]:
    """Dict specs keep their exact meaning; a group given as display text is fixed up.
    "group" accepts the name mods_for_base shows (tier ladder) or the engine's exclusivity
    group. "text"/"stat" with '#' or numbers is read like a target phrase ('+#% to Cold
    Resistance' -> the cold res group); "min" = tiers that can roll at least that value."""
    bad = set(spec) - TARGET_KEYS
    if bad:
        raise ResolveError(f"unknown target key(s) {sorted(bad)}; valid: {sorted(TARGET_KEYS)}")
    ids = spec.get("mod_ids") or ([spec["mod_id"]] if spec.get("mod_id") else [])
    groups = spec.get("groups") or ([spec["group"]] if spec.get("group") else [])
    known = _group_index(pool)
    fixed: list[str] = []
    rec = None
    for g in groups:
        if g.lower() in known or not pool:
            fixed.append(g.lower())
            continue
        ms, _, r = resolve_phrase(pool, g)
        got = [x for mt in ms for x in mt.groups]
        if not got:
            raise ResolveError(f"unknown mod group '{g}'; groups on this base (as "
                               f"mods_for_base lists them): {_groups_of(pool)[:40]}")
        fixed.extend(got)
        rec = r
    text = (spec.get("text") or spec.get("stat") or "").strip()
    max_tier = spec.get("max_tier")
    if text and pool and (re.search(r"[#\d]", text) or not any(
            text.lower() in m.text.lower() for m in pool)):
        # '+#% to Cold Resistance' (R4-S02: 'no mod matches') or a numberless mod text
        ms, _, r = resolve_phrase(pool, text)
        got = [x for mt in ms for x in mt.groups]
        if len(ms) == 1 and got:
            fixed.extend(got)
            if ms[0].max_tier is not None:
                max_tier = ms[0].max_tier if max_tier is None else min(max_tier, ms[0].max_tier)
            rec, text = r, ""
    mt = Matcher(mod_ids=frozenset(ids), groups=frozenset(fixed), text=text.lower(),
                 max_tier=max_tier, min_level=spec.get("min_level"), affix=spec.get("affix"))
    if spec.get("min") is not None:
        lo = float(spec["min"])
        hits = [m for m in pool if mt.matches(m)]
        ladders = {m.ladder or m.groups for m in hits}
        if not hits or len(ladders) != 1:
            raise ResolveError(f"'min' needs a target naming one mod group (got {len(ladders)} "
                               f"groups for {spec!r}); add \"group\"")
        ok = [m.tier for m in hits if m.tier is not None and (_first_max(m) or 0) >= lo]
        if not ok:
            raise ResolveError(f"no tier of {spec!r} can roll {lo:g} on this base")
        mt = replace(mt, max_tier=max(ok) if mt.max_tier is None else min(mt.max_tier, max(ok)))
        rec = {"input": spec, "how": "min value -> tiers that can roll it",
               "matches": [mt.describe()]}
    return mt, rec


# ---- total resistance ('ele res >= 80', {"total": "res", "min": 100})

_TOTAL = re.compile(r"^\s*(?:total\s+|sum\s+of\s+)?(ele(?:mental)?\s+|all\s+)?"
                    r"res(?:ist(?:ance)?s?)?\s*(?:>=|≥|=|:|at least|of)?\s*(\d+)\s*%?\s*$",
                    re.IGNORECASE)
_RES_LINE = re.compile(r"^\+?\(?(\d+(?:\.\d+)?)(?:-\d+(?:\.\d+)?)?\)?% to (.+?) resistances?$")
_ELEMENTS = ("fire", "cold", "lightning")
TOTAL_BAND = 10.0


def _res_value(m: ModDef, with_chaos: bool) -> float:
    """Resistance a mod gives for sure (each line's lowest roll x the elements it names)."""
    total = 0.0
    for ln in m.text.lower().split("\n"):
        mm = _RES_LINE.match(ln.strip())
        if not mm or "maximum" in mm.group(2):
            continue
        what = mm.group(2)
        n = 3 if "all elemental" in what else sum(1 for e in _ELEMENTS if e in what)
        if with_chaos and "chaos" in what:
            n += 1
        total += float(mm.group(1)) * n
    return total


def total_res_clause(pool: list[ModDef], minimum: float, with_chaos: bool) -> tuple[Clause, dict]:
    """Sum clause for 'total (elemental) resistance >= minimum'. Mods are grouped per ladder in
    bands of TOTAL_BAND points; a band counts at its lowest value (the plan then guarantees the
    total whatever the rolls). X-craftplanner/R4-S05: '2 resists' had to be pinned by hand."""
    # Every value band is its own planner state, so the bands are coarse: steps of a quarter
    # of the wanted total (at least TOTAL_BAND), each counted at its step (a mod worth less
    # than one step does not count), capped at the total. 1-point bands made 'life + ele res
    # >= 60' on a ring exceed the time budget during enumeration.
    step = max(TOTAL_BAND, float(minimum) / 4.0)
    bands: dict[tuple, list[ModDef]] = {}
    for m in pool:
        v = min(_res_value(m, with_chaos), float(minimum))
        q = int(v // step)
        if q > 0 and not m.lord:
            bands.setdefault((m.ladder or m.groups, q), []).append(m)
    if not bands:
        raise ResolveError("no resistance mod on this base")
    matchers, values = [], []
    for (_, q), ms in bands.items():
        matchers.append(Matcher(mod_ids=frozenset(m.id for m in ms)))
        values.append(min(q * step, float(minimum)))
    kind = "res incl. chaos" if with_chaos else "elemental res"
    label = f"total {kind} >= {minimum:g}"
    rec = {"input": label, "how": "total resistance (sum clause)",
           "note": f"each resistance mod counts as its lowest roll rounded down to a step of "
                   f"{step:g} (mods under one step do not count), so a reached total is "
                   f"guaranteed and the cost is an upper bound: {len(matchers)} bands over "
                   f"{len({k[0] for k in bands})} mod groups"}
    return Clause(tuple(matchers), 1, float(minimum), tuple(values), label), rec


def _total_spec(sp) -> tuple[float, bool] | None:
    if isinstance(sp, str):
        m = _TOTAL.match(sp)
        if not m:
            return None
        return float(m.group(2)), not (m.group(1) or "").strip()
    if isinstance(sp, dict) and "total" in sp:
        what = str(sp["total"]).lower()
        if sp.get("min") is None or "res" not in what:
            raise ResolveError("total target: {\"total\": \"ele res\" | \"res\", \"min\": N}")
        return float(sp["min"]), not ("ele" in what or "all" in what)
    return None


def resolve_targets(pool: list[ModDef], specs: list) -> TargetResolution:
    """Target list (strings, dicts, {"any_of": [...], "count": N}) -> clauses + how each
    string was understood. Raises ResolveError on ambiguity."""
    out = TargetResolution()

    def one(x) -> list[Matcher]:
        if isinstance(x, str):
            ms, _, rec = resolve_phrase(pool, x)
            out.recognized.append(rec)
            return ms
        mt, rec = _matcher_from_dict(pool, x)
        if rec:
            out.recognized.append(rec)
        return [mt]

    for sp in specs:
        tot = _total_spec(sp)
        if tot is not None:
            clause, rec = total_res_clause(pool, tot[0], tot[1])
            out.clauses.append(clause)
            out.recognized.append(rec)
            continue
        if isinstance(sp, dict) and "any_of" in sp:
            ms = [m for x in sp["any_of"] for m in one(x)]
            out.clauses.append(Clause(tuple(ms), int(sp.get("count", 1))))
        elif isinstance(sp, str):
            ms, count, rec = resolve_phrase(pool, sp)
            out.recognized.append(rec)
            out.clauses.append(Clause(tuple(ms), count))
        else:
            out.clauses.append(Clause(tuple(one(sp)), int(sp.get("count", 1))))
    return out


# --------------------------------------------------------------------------- item text

_KINDS = {"explicit": {}, "fractured": {"fractured": True}, "crafted": {"crafted": True},
          "desecrated": {"desecrated": True}}


def parse_item(text: str):
    """poe2mcp.items.parse_item (parser + game-data fill-ins: the base of an identified magic
    item, PoB text), errors as ResolveError."""
    from poe2mcp.items import parse_item as parse_with_game_data
    try:
        return parse_with_game_data(text)
    except ValueError as e:
        raise ResolveError(f"item_text: {e}") from e


def rarity_of(parsed) -> str:
    r = (parsed.rarity or "").lower()
    if r not in ("normal", "magic", "rare"):
        raise ResolveError(f"item_text rarity '{parsed.rarity}' cannot be crafted here "
                           "(normal, magic or rare only)")
    return r


def mods_from_parsed(parsed, pool: list[ModDef], extra: list[ModDef] | None = None
                     ) -> tuple[list[dict], list[dict], list[dict]]:
    """Explicit mods of a parsed item -> ([{"mod": ModDef, flags}], recognized, unresolved).

    Implicits, enchants and runes are not part of the craftable pool and are skipped."""
    lines = [m for m in parsed.mods if m.kind in _KINDS and not m.unique]
    blocks: list[list] = []              # Ctrl+Alt+C: lines under one header = one mod
    by_group: dict = {}
    for m in lines:
        if m.group is None:
            blocks.append([m])
        elif m.group in by_group:
            by_group[m.group].append(m)
        else:
            by_group[m.group] = [m]
            blocks.append(by_group[m.group])
    hybrids = [x for x in pool if "\n" in x.text]
    found: list[tuple[str, ModMatch, dict]] = []
    bad: list[dict] = []
    used: set[int] = set()
    paired = _hybrid_pairs(blocks, hybrids, used)
    for bi, block in enumerate(blocks):
        if bi in used:
            continue
        head = block[0]
        text = "\n".join(x.text for x in block)
        ranges = [r for x in block for r in (x.ranges or [])] or None
        flags = dict(_KINDS[head.kind])
        if bi in paired:
            mm, text = paired[bi]
            found.append((text, mm, flags))
            continue
        try:
            mm = find_mod(pool, text, head.affix, head.tier, head.mod_name, ranges, extra)
        except ResolveError as e:
            mm = _hybrid_from_lines(blocks, bi, used, hybrids)
            if mm is None:
                bad.append({"line": text, "problem": str(e)[:400]})
                continue
        if mm.how.endswith("(essence-only mod)"):
            flags.setdefault("crafted", True)
        found.append((text, mm, flags))
    _settle_affixes(found, {"magic": 1, "rare": 3}.get((parsed.rarity or "").lower(), 3))
    mods, rec = [], []
    for text, mm, flags in found:
        mods.append({"mod": mm.mod, **flags})
        r = {"line": text, **_brief(mm.mod), "how": mm.how}
        if mm.approx:
            r["warning"] = "rolled value outside every tier range; nearest tier used"
        if mm.alternatives:
            r["ambiguous"] = ("same line exists as another mod; pass current_mods to choose: "
                              + str([_brief(m) for m in mm.alternatives[:3]]))
        if mm.note:
            r["check"] = mm.note
        if flags:
            r["flags"] = sorted(flags)
        rec.append(r)
    return mods, rec, bad


def _settle_affixes(found: list[tuple[str, ModMatch, dict]], limit: int) -> None:
    """Plain Ctrl+C does not say prefix/suffix. A line that fits both (ring rarity) is settled
    when only one choice keeps both affix counts within the rarity's limit."""
    for i, (text, mm, flags) in enumerate(found):
        if not mm.alternatives:
            continue
        others = [x[1].mod.affix for j, x in enumerate(found) if j != i]
        options = [mm.mod] + mm.alternatives
        fits = [o for o in options if others.count(o.affix) + 1 <= limit]
        if fits and len({o.affix for o in fits}) == 1:
            found[i] = (text, ModMatch(fits[0], mm.how + " (affix fixed by slot limits)",
                                       mm.approx), flags)


def _hybrid_pairs(blocks, hybrids: list[ModDef], used: set[int]) -> dict[int, tuple[ModMatch, str]]:
    """Plain Ctrl+C prints a hybrid mod as separate lines that often ALSO read as two ordinary
    mods ('42% increased Evasion Rating' + '+101 to Stun Threshold' on boots: T6 evasion% prefix
    + a stun suffix, or ONE hybrid prefix). Reading them separately hid the open suffix
    (R4-S07: 'no open affix slot'). When the lines' rolled values all fit ONE tier of a hybrid
    mod (two independent mods rarely land in the same hybrid tier), the hybrid reading is used
    and flagged. Returns {first block index: (match, joined text)}; other lines go to `used`."""
    singles = {bi: b[0] for bi, b in enumerate(blocks)
               if len(b) == 1 and b[0].group is None and b[0].kind == "explicit"}
    tmpl = {bi: template(x.text) for bi, x in singles.items()}
    out: dict[int, tuple[ModMatch, str]] = {}
    taken: set[int] = set()
    for h in sorted(hybrids, key=lambda m: (m.tier or 99, m.id)):
        parts = template(h.text).split("\n")
        pick: list[int] = []
        for part in parts:
            bi = next((b for b in singles if b not in taken and b not in pick
                       and tmpl[b] == part), None)
            if bi is None:
                break
            pick.append(bi)
        if len(pick) != len(parts) or len(pick) < 2:
            continue
        vals = [v for b in pick for v in _values(singles[b].text)]
        if not vals or _fit(h, vals, None) != 0:
            continue
        text = "\n".join(singles[b].text for b in pick)
        note = ("these lines also read as separate mods; they fit one tier of this hybrid "
                "mod, so the hybrid was used. If they are separate mods, pass current_mods")
        out[min(pick)] = (ModMatch(h, "hybrid mod from separate lines (values fit one tier)",
                                   note=note), text)
        taken.update(pick)
        used.update(b for b in pick if b != min(pick))
    return out


def _hybrid_from_lines(blocks, bi: int, used: set[int], hybrids: list[ModDef]) -> ModMatch | None:
    """Plain Ctrl+C prints a hybrid mod as separate lines: find the hybrid whose lines are this
    line plus other still-unmatched lines (those are consumed)."""
    head = blocks[bi][0]
    if len(blocks[bi]) != 1 or head.group is not None:
        return None
    t = template(head.text)
    for h in hybrids:
        parts = template(h.text).split("\n")
        if t not in parts:
            continue
        others = [j for j, b in enumerate(blocks) if j != bi and j not in used and len(b) == 1
                  and template(b[0].text) in parts and template(b[0].text) != t]
        if len(others) == len(parts) - 1:
            used.update(others)
            return ModMatch(h, "hybrid mod from separate lines")
    return None
