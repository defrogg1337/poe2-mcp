"""Build trade2 search bodies: from explicit requirements or "items similar to this one".

Similar-item policy (a judgement call, documented so callers can override it). Scenario tests
showed that AND-ing every mod of a rare (incl. attributes and a rarity filter) finds nothing:
a 6-affix item matches only near-copies of itself. So the search keeps only what sets a rare's
price, the way players search:
- resistances fold into one pseudo "total elemental resistance" (chaos res stays separate),
  so 38% fire + 35% lightning also finds 40% cold + 33% fire. The min is taken from the same
  total the site compares — explicit + implicit (+ enchant) resistance, runes left out because
  the buyer can socket their own (A11: a Prismatic Ring's 24% implicit alone used to pass);
- attributes and filler (stun threshold, regen, light radius, ...) are dropped;
- the remaining explicit-type mods are ranked by a value table (+skill levels, movement speed,
  spirit, life, ES, attack/cast speed, crit, ...) and the top ``max_stats`` become filters with
  ``min = value * factor``; "reduced X" mods are negated templates and get ``max`` instead.
  Lines of the same stat (a desecrated +256 Armour and an explicit +70, two "% increased
  Armour" lines) are summed into ONE filter on the explicit id, as the site sums them;
- no rarity filter (a magic or unique with the same mods is a valid comparison);
- other implicits, runes and enchants are ignored by default: implicits come from the base,
  runes and enchants can be changed by the buyer.
Life/ES are searched by their explicit stats, not pseudo totals: the pseudo life total also
counts life from Strength, so "has a life mod" would match items without one.

Stat groups (trade2 "Stat Filters" types): and (all), not (none), if (optional filters that only
narrow when present), count (at least ``min`` of the listed filters — "any 2 of fire/cold/
lightning/chaos res >= 30"), weight (sum of value*weight >= ``min``).

``relaxation_plan`` gives the steps a price check walks when too few listings match.
"""

from __future__ import annotations

import re
from typing import Literal

from poe2mcp.items.parser import ParsedItem
from poe2mcp.trade.categories import ITEM_CLASS_CATEGORY, category_for_item_class, local_applies
from poe2mcp.trade.client import STATUSES
from poe2mcp.trade.stats import StatIndex, locality, skeleton

DEFAULT_FACTOR = 0.85
RELAXED_FACTOR = 0.7
DEFAULT_MAX_STATS = 5
MIN_RESULTS = 5          # fewer listings than this = no usable price estimate
MAX_ATTEMPTS = 3
Sort = Literal["price_asc", "price_desc"]     # a Literal so tool schemas list the values
SORTS = {"price_asc": {"price": "asc"}, "price_desc": {"price": "desc"}}
GROUP_TYPES = ("and", "not", "if", "count", "weight")
# Pseudo stats of free affix slots (data/stats 2026-12-08): "# Empty Prefix Modifiers", ...
EMPTY_PREFIX = "pseudo.pseudo_number_of_empty_prefix_mods"
EMPTY_SUFFIX = "pseudo.pseudo_number_of_empty_suffix_mods"
EMPTY_AFFIX = "pseudo.pseudo_number_of_empty_affix_mods"
_EXPLICIT_KINDS = ("explicit", "fractured", "desecrated", "crafted")
_STAT_KEYS = {"stat", "id", "min", "max", "weight", "required"}

# Rough price impact of a mod on a rare, highest first (rank, not a price). Matched against the
# lower-cased template skeleton ("# to maximum life"). Weight 0 = never a filter.
_VALUE: tuple[tuple[re.Pattern, float], ...] = tuple((re.compile(p), w) for p, w in (
    (r"^# to level of all .*skills?( gems)?$", 10),
    (r"^#% increased movement speed$", 9),
    (r"^# to spirit$", 8),
    (r"^# to maximum life$", 8),
    (r"^#% increased physical damage$", 8),
    (r"^adds # to # (physical|fire|cold|lightning|chaos) damage( to attacks)?$", 7),
    (r"^# to maximum energy shield$", 7),
    (r"^#% increased (attack|cast) speed$", 7),
    (r"^#% increased energy shield$", 6),
    (r"^#% (to|increased) critical (hit chance|damage bonus)( for (spells|attacks))?$", 6),
    (r"^#% increased critical spell damage bonus$", 6),
    (r"^#% increased spell damage$", 6),
    (r"^#% increased (armour|evasion rating|armour and evasion|armour and energy shield"
     r"|evasion and energy shield)$", 5),
    (r"^# to (armour|evasion rating)$", 4),
    (r"^#% increased (fire|cold|lightning|chaos|elemental|physical|minion) damage$", 4),
    (r"^#% increased rarity of items found$", 3),
    (r"^# to maximum mana$", 3),
    (r"^# to accuracy rating$", 2),
    # Filler: never a reason to pay more for a rare.
    (r"^# to (strength|dexterity|intelligence|all attributes)( and (strength|dexterity|intelligence))?$", 0),
    (r"stun threshold|light radius|life regeneration|mana regeneration|per enemy killed"
     r"|attribute requirements|reduced (charm|flask)|stun buildup|thorns", 0),
))
_ELE_RES_PSEUDO = "pseudo.pseudo_total_elemental_resistance"
_CHAOS_RES_PSEUDO = "pseudo.pseudo_total_chaos_resistance"
_RES_SKELETON = re.compile(r"^#% to (all elemental|fire|cold|lightning|chaos)"
                           r"( and (fire|cold|lightning|chaos))? resistances?$")


def build_query(*, stats: list[dict] | None = None, type_: str | None = None, name: str | None = None,
                category: str | None = None, rarity: str | None = None,
                ilvl_min: int | None = None, ilvl_max: int | None = None,
                min_price: float | None = None, max_price: float | None = None,
                currency: str | None = "divine", status: str = "online",
                corrupted: bool | None = None, identified: bool | None = None,
                sort: str = "price_asc", groups: list[dict] | None = None,
                open_prefix: int | None = None, open_suffix: int | None = None) -> dict:
    """Assemble a search body.

    stats: [{"id": "explicit.stat_...", "min": 10, "max": None}] (min/max optional), AND-ed.
    groups: resolved stat groups [{"type": "count", "min": 2, "filters": [stat, ...]}]
      (see resolve_groups); sent after the AND group.
    open_prefix / open_suffix: at least that many empty affix slots (pseudo "# Empty Prefix
      Modifiers"), i.e. room to craft a missing mod.
    currency: price option id ("divine", "exalted", ...); restricts listings to that currency.
      None means the site default (exalted-orb equivalent across currencies).
    sort: "price_asc" (cheapest first) or "price_desc" (dearest first, e.g. "best within budget").
    """
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    if sort not in SORTS:
        raise ValueError(f"sort must be one of {tuple(SORTS)}")
    q: dict = {"status": {"option": status}}
    if type_:
        q["type"] = type_
    if name:
        q["name"] = name
    and_filters = [_stat_filter(s) for s in stats or []]
    for sid, n in ((EMPTY_PREFIX, open_prefix), (EMPTY_SUFFIX, open_suffix)):
        if n:
            and_filters.append({"id": sid, "value": {"min": int(n)}})
    stat_groups = [{"type": "and", "filters": and_filters}] if and_filters else []
    for g in groups or []:
        stat_groups.append(_group_body(g))
    if stat_groups:
        q["stats"] = stat_groups
    filters: dict = {}
    type_filters: dict = {}
    if category:
        type_filters["category"] = {"option": category}
    if rarity:
        type_filters["rarity"] = {"option": rarity}
    if ilvl_min is not None or ilvl_max is not None:
        type_filters["ilvl"] = _minmax(ilvl_min, ilvl_max)
    if type_filters:
        filters["type_filters"] = {"filters": type_filters}
    if min_price is not None or max_price is not None:
        price = _minmax(min_price, max_price)
        if currency:
            price["option"] = currency
        filters["trade_filters"] = {"filters": {"price": price}}
    misc: dict = {}
    if corrupted is not None:
        misc["corrupted"] = {"option": "true" if corrupted else "false"}
    if identified is not None:
        misc["identified"] = {"option": "true" if identified else "false"}
    if misc:
        filters["misc_filters"] = {"filters": misc}
    if filters:
        q["filters"] = filters
    return {"query": q, "sort": dict(SORTS[sort])}


def resolve_stats(requirements: list[dict], index: StatIndex, category: str | None = None,
                  local: bool | str | None = None) -> tuple[list[dict], list[dict]]:
    """Turn user requirements into stat filters.

    requirements: [{"stat": "<stat id or text like 'maximum Life'>", "min": .., "max": ..}].
    Text resolves to the explicit modifier first ("maximum Life" = items that roll a life mod);
    pseudo totals only when asked for ("total ...", "pseudo ...") or for resistances, where the
    total is what buyers mean. On weapons the "(Local)" variant of a stat (physical damage %,
    attack speed, accuracy) wins over the global one; on armour only the item's own defences
    and block are local — attack speed / accuracy on gloves or quivers are global (CR4-2).
    `local` ("weapon" / "armour" / bool) overrides the category guess (trade_search derives it
    from item_type: R3-A searched a Gemini Bow by global attack speed and found 0). Other
    candidates are returned under "alternatives" so the caller can correct a wrong pick.
    min / max / weight are coerced to numbers here, before any search (a string "80" used to
    reach the site, then crash the value scoring).
    Returns (filters, unresolved).
    """
    kind = locality(_class_hint(category), local)
    filters, unresolved = [], []
    for i, req in enumerate(requirements):
        if not isinstance(req, dict) or set(req) - _STAT_KEYS or not (req.get("stat") or req.get("id")):
            raise ValueError(f"stats[{i}] = {req!r}: expected {{'stat': '<text or id>', 'min': .., "
                             "'max': .., 'weight': .. (weight groups only)}")
        key = str(req.get("stat") or req.get("id") or "").strip()
        low = key.lower()
        pseudo_first = any(w in low for w in ("total", "pseudo")) or (
            "resist" in low and "#" not in key and not re.search(r"\d", key))
        groups = ("pseudo", "explicit", "implicit") if pseudo_first else ("explicit", "pseudo", "implicit")
        hits = index.find(key, groups=groups, limit=8) if key else []
        if not any(w in low for w in ("count", "number", "modifiers")):
            # "# total Elemental Resistances" counts resistance mods; nobody means that.
            hits = [h for h in hits if not h.id.startswith(("pseudo.pseudo_count_",
                                                            "pseudo.pseudo_number_"))]
        if not hits:
            unresolved.append({"stat": key})
            continue
        hits = _prefer_locality(hits, kind)
        best = hits[0]
        f = {"id": best.id, "text": best.text, "min": _number(req, "min", i),
             "max": _number(req, "max", i)}
        if req.get("weight") is not None:
            f["weight"] = _number(req, "weight", i)
        if req.get("required") is not None:
            f["required"] = bool(req["required"])
        if best.group == "pseudo" and not best.id.startswith("pseudo.pseudo_number_"):
            f["note"] = ("pseudo total: sums matching modifiers incl. implicits/runes (life also "
                         "counts Strength); not the item's own Armour/Evasion/ES value")
        if best.id != key:
            alts = hits[1:4]
            # Always show the other reading (explicit <-> pseudo) so a wrong pick is one edit away.
            other = "explicit" if best.group == "pseudo" else "pseudo"
            if not any(h.group == other for h in alts):
                alts += [h for h in index.find(key, groups=(other,), limit=3)
                         if not h.id.startswith(("pseudo.pseudo_count_", "pseudo.pseudo_number_"))][:1]
            if alts:
                f["alternatives"] = [f"{h.id} | {h.text}" for h in alts]
        filters.append(f)
    return filters, unresolved


def _class_hint(category: str | None) -> str | None:
    """Any item class of the category, enough for has_local_stats()."""
    if not category:
        return None
    for cls, cat in ITEM_CLASS_CATEGORY.items():
        if cat == category or cat.startswith(category + "."):
            return cls
    return None


def _number(req: dict, key: str, i: int) -> float | None:
    v = req.get(key)
    if v is None:
        return None
    if isinstance(v, bool):
        raise ValueError(f"stats[{i}].{key} must be a number, got {v!r}")
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"stats[{i}].{key} must be a number, got {v!r}") from None
    return int(x) if x.is_integer() else x


def _prefer_locality(hits: list, kind: str | None) -> list:
    """Among entries with the same text, put "(Local)" first where it applies to the gear
    (categories.local_applies: weapons, armour defences)."""
    first = hits[0]
    same = [h for h in hits if h.body == first.body and h.group == first.group]
    if len(same) < 2:
        return hits
    want = local_applies(kind, first.body)
    pick = next((h for h in same if (h.qualifier == "Local") == want), first)
    return [pick] + [h for h in hits if h is not pick]


def similar_query(item: ParsedItem, index: StatIndex, *, factor: float = DEFAULT_FACTOR,
                  max_stats: int = DEFAULT_MAX_STATS, include_implicits: bool = False,
                  status: str = "online", min_price: float | None = None,
                  max_price: float | None = None, currency: str | None = "divine",
                  sort: str = "price_asc") -> tuple[dict, list[dict]]:
    """Search body for items comparable to ``item`` plus the filters used, most valuable first
    (so dropping the last filter is the cheapest way to loosen the search)."""
    matches = index.match_item(item)
    kinds = _EXPLICIT_KINDS + (("implicit",) if include_implicits else ())
    unique = (item.rarity or "").lower() == "unique"
    chosen: list[dict] = []

    if not unique:
        pseudo = index.pseudo_totals(item, matches)
        for pid, weight in ((_ELE_RES_PSEUDO, 6.0), (_CHAOS_RES_PSEUDO, 5.0)):
            info = pseudo.get(pid)
            if not info:
                continue
            # The site's pseudo total counts implicits too; runes are the buyer's choice.
            idxs = [i for i in info["mods"] if item.mods[i].kind not in ("rune", "skill")]
            total = _sum_res(pid, item, matches, idxs, index)
            if total:
                chosen.append(_with_factor(pid, index.by_id[pid].text, total, factor,
                                           weight=weight + abs(total) / 100))

    # One filter per final trade id, values summed: the site sums every line of a stat.
    grouped: dict[str, dict] = {}
    counted: set[int] = set()
    for mod, m in zip(item.mods, matches):
        if m is None or mod.kind not in kinds or id(m) in counted:
            continue
        counted.add(id(m))              # a joined two-line stat is one match
        if unique and item.advanced and not mod.ranges:
            continue        # fixed unique line: the name filter already guarantees it
        sk = skeleton(index.by_id[m.stat_id].body)
        if not unique and _RES_SKELETON.match(sk):
            continue        # folded into the resistance totals above
        weight = _value(sk) if not unique else 1.0
        if weight <= 0:
            continue
        sid = m.stat_id
        if mod.kind in ("fractured", "desecrated", "crafted"):
            sid = index.to_group(sid, "explicit") or sid
        weight += _roll_quality(mod, m.value)
        g = grouped.get(sid)
        if g is None:
            grouped[sid] = {"text": index.by_id[sid].text if sid in index.by_id else m.template,
                            "value": m.value, "negated": m.negated, "weight": weight}
            continue
        if g["value"] is not None and m.value is not None:
            g["value"] = _tidy(g["value"] + m.value)
            g["negated"] = g["value"] < 0
        g["weight"] = max(g["weight"], weight)
    for sid, g in grouped.items():
        chosen.append(_with_factor(sid, g["text"], g["value"], factor, negated=g["negated"],
                                   weight=g["weight"]))
    chosen.sort(key=lambda f: f.pop("_weight"), reverse=True)
    chosen = chosen[:max(0, max_stats)]

    category = None if unique else _category(item)
    body = build_query(
        stats=chosen or None,
        type_=item.base_type if (unique or not category) else None,
        name=item.name if unique and not item.unidentified else None,
        category=category,
        identified=False if item.unidentified else None,
        status=status, min_price=min_price, max_price=max_price, currency=currency, sort=sort,
    )
    return body, chosen


def relaxation_plan(factor: float, n_filters: int) -> list[tuple[float, int]]:
    """(factor, max_stats) per attempt: as given, then factor 0.7, then without the least
    valuable filter — at most MAX_ATTEMPTS, each strictly looser than the one before."""
    plan = [(factor, n_filters)]
    if factor > RELAXED_FACTOR:
        plan.append((RELAXED_FACTOR, n_filters))
    f = min(factor, RELAXED_FACTOR)
    n = n_filters
    while len(plan) < MAX_ATTEMPTS and n > 1:
        n -= 1
        plan.append((f, n))
    return plan[:MAX_ATTEMPTS] if n_filters else plan[:1]


def price_check_plan(factor: float, n_filters: int, buyout_status: str) -> list[tuple[str, float, int]]:
    """(status, factor, max_stats) per attempt, at most MAX_ATTEMPTS. With instant buyout
    ("securable") the first attempt asks only for listings that can be bought right now at the
    listed price (no whisper, no price-fixing asks); the next one widens to every buyable
    listing ("available"), then the factor/filter ladder of relaxation_plan continues."""
    base = relaxation_plan(factor, n_filters)
    if buyout_status != "securable":
        return [(buyout_status, f, n) for f, n in base]
    plan = [("securable", *base[0]), ("available", *base[0])]
    plan += [("available", f, n) for f, n in base[1:]]
    return plan[:MAX_ATTEMPTS]


def _category(item: ParsedItem) -> str | None:
    """Trade category of the item. PoB text has no class line: parse with
    poe2mcp.items.parse_item, which fills item_class from the base (A13)."""
    return category_for_item_class(item.item_class)


def _sum_res(pid: str, item: ParsedItem, matches, idxs: list[int], index: StatIndex) -> float:
    """Resistance total of the mods at ``idxs`` (pseudo_totals' contributors minus runes)."""
    els = ("fire", "cold", "lightning") if pid == _ELE_RES_PSEUDO else ("chaos",)
    total = 0.0
    for i in idxs:
        m = matches[i]
        if m is None or m.value is None:
            continue
        mm = _RES_SKELETON.match(skeleton(index.by_id[m.stat_id].body))
        if not mm:
            continue
        named = ("fire", "cold", "lightning") if mm.group(1) == "all elemental" else \
            tuple(x for x in (mm.group(1), mm.group(3)) if x)
        total += m.value * sum(1 for e in named if e in els)
    return int(total) if float(total).is_integer() else total


def _value(sk: str) -> float:
    for rx, w in _VALUE:
        if rx.search(sk):
            return w
    return 1.0          # unknown mod: kept only when nothing better fills the filter slots


def is_filler(mod_text: str) -> bool:
    """Mod that never makes a rare worth more (attributes, stun threshold, light radius, ...):
    compact listings hide it (still in item_text)."""
    return _value(skeleton(mod_text)) <= 0


def _roll_quality(mod, value) -> float:
    """0..1 position of the roll inside its tier (advanced text only); tie-break, not rank."""
    if value is None or not mod.ranges:
        return 0.0
    lo, hi = mod.ranges[0]
    return max(0.0, min(1.0, (mod.values[0] - lo) / (hi - lo))) * 0.5 if hi > lo else 0.0


def _with_factor(sid: str, text: str, value, factor: float, negated: bool = False,
                 weight: float = 0.0) -> dict:
    f = {"id": sid, "text": text, "_weight": weight}
    if value is None:
        return f
    bound = _round(value * factor)
    if negated or value < 0:
        f["max"] = bound
    else:
        f["min"] = bound
    return f


def _stat_filter(s: dict, weighted: bool = False) -> dict:
    """One filter of a stat group; "weight" only goes out in weight groups (CR4: it was copied
    into and/count filters, where the site may count it toward query complexity)."""
    f: dict = {"id": s["id"]}
    keys = ("min", "max", "weight") if weighted else ("min", "max")
    value = {k: s[k] for k in keys if s.get(k) is not None}
    if value:
        f["value"] = value
    return f


def _group_body(g: dict) -> dict:
    body: dict = {"type": g["type"],
                  "filters": [_stat_filter(s, g["type"] == "weight") for s in g["filters"]]}
    value = {k: g[k] for k in ("min", "max") if g.get(k) is not None}
    if value:
        body["value"] = value
    return body


def resolve_groups(groups: list[dict], index: StatIndex, category: str | None = None,
                   local: bool | None = None) -> tuple[list[dict], list[dict]]:
    """Validate and resolve user stat groups; ValueError for a malformed group (no search spent).

    groups: [{"type": "count", "min": 2, "stats": [{"stat": "fire resistance", "min": 30}, ...]},
             {"type": "weight", "min": 150, "stats": [{"stat": "maximum Life", "weight": 1},
                                                      {"stat": "total Elemental Resistance",
                                                       "weight": 2}]},
             {"type": "not", "stats": [{"stat": "reduced Movement Speed"}]}]
    Returns (resolved groups with "filters", unresolved stats).
    """
    resolved, unresolved = [], []
    for i, g in enumerate(groups):
        if not isinstance(g, dict):
            raise ValueError(f"groups[{i}] must be an object like {{'type': 'count', 'min': 2, "
                             "'stats': [...]}")
        unknown = set(g) - {"type", "min", "max", "stats"}
        if unknown:
            raise ValueError(f"groups[{i}]: unknown keys {sorted(unknown)}; expected type, min, "
                             "max, stats")
        gtype = str(g.get("type") or "and").lower()
        if gtype not in GROUP_TYPES:
            raise ValueError(f"groups[{i}].type must be one of {GROUP_TYPES}")
        stats = g.get("stats") or []
        if not stats:
            raise ValueError(f"groups[{i}] has no stats")
        if gtype in ("count", "weight") and g.get("min") is None and g.get("max") is None:
            raise ValueError(f"groups[{i}] ({gtype}) needs min (count: how many of the stats; "
                             "weight: the weighted sum)")
        if gtype == "count" and g.get("min") is not None and not 0 < int(g["min"]) <= len(stats):
            raise ValueError(f"groups[{i}].min must be 1..{len(stats)} (number of stats)")
        filters, missing = resolve_stats(stats, index, category=category, local=local)
        if gtype == "weight":
            for f in filters:
                f.setdefault("weight", 1.0)
        unresolved += missing
        resolved.append({"type": gtype, "min": g.get("min"), "max": g.get("max"),
                         "filters": filters})
    return resolved, unresolved


def _minmax(lo, hi) -> dict:
    return {k: v for k, v in (("min", lo), ("max", hi)) if v is not None}


def _tidy(v: float):
    return int(v) if float(v).is_integer() else round(v, 2)


def _round(v: float):
    if abs(v) >= 10:
        return int(v) if v > 0 else -int(-v)   # truncate toward zero: never stricter than intended
    return round(v, 2)
