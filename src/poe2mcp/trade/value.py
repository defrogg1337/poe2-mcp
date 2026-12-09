"""Value search: which listings give the most of what the buyer wants per divine.

A strict AND search returns the cheapest items that have everything, which is rarely the best
deal. Players search smarter, and so does ``value_ladder`` (at most 3 searches):
1. strict — every wanted stat at its min (AND);
2. count-relaxed — any n-1 of the n stats (trade2 "count" group): an item missing one stat is
   often much cheaper and the gap can be covered by another slot;
3. open-slot — n-1 of n plus at least one empty affix slot (pseudo "# Empty Modifiers"): buy
   it and craft the missing mod.
Stats marked ``required`` (movement speed on boots by default: R4-S07) stay in the AND part of
every step; only the others are relaxed.
Listings from all steps are scored (weighted sum of the wanted stats as the listing has them,
or a PoB delta when a build is given) and ranked by score per divine, each with a short reason.
A listing that scores <= 0 (a PoB downgrade) is never ranked by score per divine — dividing a
loss by the price rewards expensive items — but after every gain, least loss first.
"""

from __future__ import annotations

import re
import sqlite3
from statistics import median

from poe2mcp import config
from poe2mcp.items import parse_item_text
from poe2mcp.trade.listings import item_text_from_trade
from poe2mcp.trade.query import EMPTY_AFFIX
from poe2mcp.trade.stats import StatIndex, skeleton

_AFFIX_MAX = {"Rare": 3, "Magic": 1}
_AFFIX_KEYS = ("explicitMods", "fracturedMods", "desecratedMods", "craftedMods")
# Scoring (CR4-4): points of a stat = weight x 100 x value/min, capped at CAP_X x min, so a stat
# far above its min cannot hide a missing one; a missing stat costs MISSING_PENALTY x 100 x weight.
CAP_X = 1.25
MISSING_PENALTY = 0.5
_QUALIFIER = re.compile(r"\s+\([A-Z][A-Za-z ]*\)$")
_RANGE = re.compile(r"\(-?\d[\d.]*-\d[\d.]*\)")
_REQUIRED_BY_DEFAULT = re.compile(r"movement speed", re.IGNORECASE)


def mark_required(filters: list[dict]) -> list[str]:
    """Movement speed is a hard requirement unless the caller says required=False (R4-S07: the
    n-1-of-n step dropped it and ranked boots without it first). Returns the texts marked."""
    marked = []
    for f in filters:
        if f.get("required") is None and _REQUIRED_BY_DEFAULT.search(f.get("text") or ""):
            f["required"] = True
            marked.append(f.get("text") or f["id"])
    return marked


def value_ladder(filters: list[dict]) -> list[dict]:
    """Search specs per step: {"step", "stats" (AND), "groups", "why"}; 1 step when nothing
    can be relaxed (one stat, or every stat required)."""
    steps = [{"step": "strict", "stats": filters, "groups": [],
              "why": "has every wanted stat"}]
    req = [f for f in filters if f.get("required")]
    opt = [f for f in filters if not f.get("required")]
    if len(filters) < 2 or not opt:
        return steps
    n = len(opt)
    groups = [{"type": "count", "min": n - 1, "filters": opt}] if n >= 2 else []
    have = (f"every required stat and {n - 1} of the {n} others" if req and n >= 2 else
            "every required stat" if req else f"{n - 1} of {n} wanted stats")
    steps.append({"step": "count_relaxed", "stats": req, "groups": groups,
                  "why": f"has {have} (cheaper; cover the gap elsewhere)"})
    steps.append({"step": "open_slot", "stats": req + [{"id": EMPTY_AFFIX, "min": 1}],
                  "groups": groups,
                  "why": f"has {have} and an empty affix: craft the missing one"})
    return steps


def listing_stats(entry: dict, index: StatIndex) -> tuple[dict[str, float], dict]:
    """(stat id -> value, {"prefix": open, "suffix": open}) of a fetched listing.

    Values: every line of a stat summed under its explicit id (fractured/desecrated/crafted fold
    in, like the site), implicit ids as they are, pseudo totals (resistances, life, ...)."""
    item = entry.get("item") or {}
    parsed = parse_item_text(item_text_from_trade(item)[0])
    matches = index.match_item(parsed)
    totals: dict[str, float] = {}
    counted: set[int] = set()
    for mod, m in zip(parsed.mods, matches):
        if m is None or m.value is None or mod.kind == "skill" or id(m) in counted:
            continue
        counted.add(id(m))
        sid = m.stat_id
        if mod.kind in ("fractured", "desecrated", "crafted"):
            sid = index.to_group(sid, "explicit") or sid
        totals[sid] = totals.get(sid, 0) + m.value
    for pid, info in index.pseudo_totals(parsed, matches).items():
        totals[pid] = info["value"]
    return totals, open_affixes(item)


def open_affixes(item: dict) -> dict:
    """Empty prefix/suffix slots from the fetch JSON (each mod carries tier "P3"/"S1"); a
    hybrid mod spans several lines but is one affix."""
    cap = _AFFIX_MAX.get(item.get("rarity") or "")
    if cap is None:
        return {}
    seen: set[tuple] = set()
    used = {"P": 0, "S": 0}
    for key in _AFFIX_KEYS:
        for line in item.get(key) or []:
            for mod in (line.get("mods") if isinstance(line, dict) else None) or []:
                tier = str(mod.get("tier") or "")[:1]
                ident = (mod.get("name"), mod.get("tier"), key)
                if tier in used and ident not in seen:
                    seen.add(ident)
                    used[tier] += 1
    return {"prefix": max(0, cap - used["P"]), "suffix": max(0, cap - used["S"])}


def stat_points(f: dict, v: float | None) -> float:
    """Points of one wanted stat at listing value v (None = the listing lacks it).

    weight is a multiplier (default 1): with a min, 100 x weight at the min, up to CAP_X times
    that; below the min, proportionally less. A max is a constraint: above it the stat scores
    nothing. Without bounds the raw value x weight counts."""
    w = float(f["weight"]) if f.get("weight") is not None else 1.0
    lo, hi = f.get("min"), f.get("max")
    if v is None:
        return -MISSING_PENALTY * 100 * w if lo or hi is not None else 0.0
    if hi is not None and v > hi:
        return 0.0
    if lo:
        return w * 100 * min(v / lo, CAP_X)
    return w * 100 if hi is not None else w * v


def score_listing(totals: dict[str, float], wanted: list[dict]) -> dict:
    """{"score", "have", "missing", "missing_ids", "required_missing"}: score = sum of
    stat_points, never below 0."""
    score, have, missing, missing_ids = 0.0, [], [], []
    required_missing = False
    for f in wanted:
        v = totals.get(f["id"])
        lo, hi = f.get("min"), f.get("max")
        ok = v is not None and (lo is None or v >= lo) and (hi is None or v <= hi)
        score += stat_points(f, v)
        if ok:
            have.append(_short(f, v))
        else:
            missing.append(_short(f, v))
            missing_ids.append(f)
            required_missing |= bool(f.get("required"))
    return {"score": round(max(score, 0.0), 1), "have": have, "missing": missing,
            "missing_ids": missing_ids, "required_missing": required_missing}


def rank(rows: list[dict], top: int) -> list[dict]:
    """Gains (score > 0) by score per divine, unpriced gains after them; then everything that
    scores <= 0 (a PoB downgrade, or nothing wanted) by least loss, cheapest first — never by
    loss per divine, which would favour the expensive ones (R4-S07). value_x = how many times
    the median score/div of the gains in this result set a gain gives."""
    gains = [r for r in rows if (r.get("score") or 0) > 0 and r.get("score_per_divine") is not None]
    mid = median(r["score_per_divine"] for r in gains) if gains else None
    for r in gains:
        if mid:
            r["value_x"] = round(r["score_per_divine"] / mid, 2)

    def key(r: dict) -> tuple:
        s = r.get("score") or 0
        spd = r.get("score_per_divine")
        if r.get("required_missing"):
            return (3, -s, r.get("divine") or 0)
        if s > 0 and spd is not None:
            return (0, -spd, 0)
        if s > 0:
            return (1, -s, 0)
        return (2, -s, r.get("divine") if r.get("divine") is not None else float("inf"))
    rows.sort(key=key)
    return rows[:top]


def why(row: dict) -> str:
    """One line a player can check: what it has, what is missing and whether it can be crafted."""
    parts = []
    if row.get("downgrade"):
        parts.append(f"worse than your current item ({row['downgrade']})")
    if row.get("have"):
        parts.append("has " + ", ".join(row["have"]))
    if row.get("missing"):
        parts.append("missing " + ", ".join(row["missing"]) + craft_note(row))
    if row.get("value_x"):
        parts.append(f"{row['value_x']}x the median value per divine here")
    if row.get("instant_buyout"):
        parts.append("instant buyout")
    return "; ".join(parts)


def craft_note(row: dict) -> str:
    """Can the missing stat be crafted into this listing? Never on a corrupted item (R4-S05:
    a corrupted helmet was ranked first with 'craft it'); only when an open slot is on the side
    (prefix/suffix) the missing mod rolls on, as far as game data tells."""
    op = row.get("open") or {}
    if not (op.get("prefix") or op.get("suffix")):
        return ""
    if row.get("corrupted"):
        row["craftable"] = False
        return " — corrupted: cannot be crafted"
    open_sides = {s for s in ("prefix", "suffix") if op.get(s)}
    unknown, blocked = False, []
    for f in row.get("missing_ids") or []:
        sides = affix_sides(f.get("text") or "")
        if not sides:
            unknown = True
        elif not sides & open_sides:
            blocked.append(f"{_plain(f)} is a {'/'.join(sorted(sides))}")
    slots = f"open {op.get('prefix', 0)} prefix / {op.get('suffix', 0)} suffix"
    if blocked:
        row["craftable"] = False
        return f" — {slots}, but {', '.join(blocked)}: cannot be crafted here"
    row["craftable"] = True
    return (f" — {slots}, craft it" + (" (check the mod is a matching prefix/suffix with "
                                       "mods_for_base)" if unknown else ""))


# -- affix side of a stat, from game.db mods (read-only; absent game data = unknown) ----------
_SIDES: dict[tuple[str, float], dict[str, set[str]]] = {}


def reset_cache() -> None:
    """Forget the game.db affix-side index (it also follows game.db's mtime)."""
    _SIDES.clear()


def _side_index() -> dict[str, set[str]]:
    path = config.GAME_DB
    try:
        key = (str(path), path.stat().st_mtime) if path.exists() else None
    except OSError:
        key = None
    if key is None:
        return {}
    if key not in _SIDES:
        idx: dict[str, set[str]] = {}
        try:
            conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
            try:
                for text, gen in conn.execute(
                        "SELECT text, generation_type FROM mods WHERE domain = 'item' AND "
                        "generation_type IN ('prefix', 'suffix') AND text != ''"):
                    for line in (text or "").split("\n"):
                        idx.setdefault(skeleton(_RANGE.sub("#", line)), set()).add(gen)
            finally:
                conn.close()
        except sqlite3.Error:
            idx = {}
        _SIDES.clear()
        _SIDES[key] = idx
    return _SIDES[key]


def affix_sides(template: str) -> set[str]:
    """{"prefix"} / {"suffix"} / both / empty (unknown) for a trade stat template. Pseudo
    totals map to their mod ("+#% total to Fire Resistance" -> the fire resistance suffix)."""
    body = _QUALIFIER.sub("", template)
    if re.search(r"resistance", body, re.IGNORECASE) and "total" in body.lower():
        return {"suffix"}           # every resistance mod on gear is a suffix
    idx = _side_index()
    cands = [body, body.replace("total to ", "to "), body.replace("total ", "to ")]
    for c in cands:
        hit = idx.get(skeleton(c))
        if hit:
            return set(hit)
    return set()


def _plain(f: dict) -> str:
    return _QUALIFIER.sub("", f.get("text") or f["id"])


def _short(f: dict, v) -> str:
    """'+93 to maximum Life' for a value; the template itself when the listing lacks the stat
    (R4-S05: 'missing 0% increased Energy Shield' read as a value of 0)."""
    text = _plain(f)
    if v is None:
        shown = text
    else:
        num = str(int(v)) if float(v).is_integer() else str(round(v, 1))
        shown = text.replace("#", num, 1) if "#" in text else f"{text} {num}"
    bounds = []
    if f.get("min") is not None and (v is None or v < f["min"]):
        bounds.append(f"min {f['min']}")
    if f.get("max") is not None and v is not None and v > f["max"]:
        bounds.append(f"max {f['max']}")
    if f.get("required") and v is None:
        bounds.append("required")
    return shown + (f" ({', '.join(bounds)})" if bounds else "")
