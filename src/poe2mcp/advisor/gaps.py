"""What to improve: concrete stat deficits against a target (a strategy, a boss or a stage
bar), general advice from curated build-mistake entries (bmist-*), and optional entry-cost
prices for the fragments/tablets a strategy names.
"""

from __future__ import annotations

import re
import statistics

from poe2mcp.advisor.model import CONF_RANK, Catalog, Entry, Requirements, patch_relation
from poe2mcp.advisor.score import (HC_POOL_MARGIN, RES_CAP, Check, check_requirements, hardcore_requirements,
                                   verdict)
from poe2mcp.advisor.stats import ELEMENTS, BuildStats, fmt

# --- deficits ----------------------------------------------------------------------------------

_UNKNOWN_HINT = {
    "dps": "give dps (PoB FullDPS) to check this",
    "ehp": "give life and es (PoB Life / EnergyShield) to check this: the bar is a life+ES pool",
    "life_or_es": "give life and/or es to check this",
    "resists": "give fire/cold/lightning res to check this",
    "chaos_res": "give chaos res to check this",
}


def deficits(checks: list[Check], stats: BuildStats | None = None, against: str | None = None) -> list[dict]:
    """One actionable line per failed or unknown check. `against` says what the numbers are
    (e.g. 'median of 6 late_endgame strategy thresholds'), so a median is not read as a target."""
    out: list[dict] = []
    res = (stats or {}).get("res") or {}
    for c in checks:
        if c.status == "unknown":
            out.append({"stat": c.name, "status": "unknown",
                         "action": _UNKNOWN_HINT.get(c.name, c.detail)})
            continue
        if c.status != "fail":
            continue
        if c.name == "boss_gate":
            out.append({"stat": c.name, "action": f"needs {c.detail}"})
        elif c.name == "resists":
            for el in ELEMENTS:
                v = res.get(el)
                if v is not None and v < RES_CAP:
                    d = {"stat": f"{el}_res", "have": v, "need": RES_CAP, "gap": f"+{RES_CAP - v:.0f}",
                         "action": f"cap {el} res: {v:.0f}% -> {RES_CAP:.0f}% (+{RES_CAP - v:.0f})"}
                    if c.quick_fix:
                        d["quick_fix"] = True
                    out.append(d)
        elif c.name == "chaos_res":
            out.append({"stat": "chaos_res", "have": c.have, "need": c.need, "gap": f"+{c.need - c.have:.0f}",
                        "action": f"chaos res {c.have:.0f}% -> {c.need:.0f}%"})
        elif c.name == "life_or_es":
            out.append({"stat": c.name, "have": round(c.have) if c.have is not None else None,
                        "need": c.need, "gap": f"x{1 / c.ratio:.1f}" if c.ratio else None,
                        "action": f"raise life/ES: {c.detail}"})
        elif c.name not in ("dps", "ehp"):
            # Boss floor checks (level, pool_floor, ttk, max_hit, res_floor): the detail says it.
            out.append({"stat": c.name, "have": c.have, "need": c.need, "action": f"{c.name}: {c.detail}"})
        else:
            label = {"dps": "DPS", "ehp": "life+ES pool"}[c.name]
            out.append({"stat": c.name, "have": round(c.have) if c.have is not None else None,
                        "need": c.need, "gap": f"x{1 / c.ratio:.1f}" if c.ratio else None,
                        "action": f"raise {label} {fmt(c.have)} -> {fmt(c.need)}"
                                  + (f" (x{1 / c.ratio:.1f})" if c.ratio else "")})
    if against:
        for d in out:
            if d.get("status") != "unknown":
                d["against"] = against
    return out


# A damage type whose max hit is this many times below the median of the build's own max-hit
# values is flagged. Advisor heuristic (no curated max-hit targets exist), reported as such.
WEAK_MAX_HIT_RATIO = 2.0


def defence(stats: BuildStats) -> dict | None:
    """What the build's defence numbers are and which of them the advisor compares: guide
    thresholds are life+ES pools; PoB TotalEHP and max hit are shown as extra signal only."""
    life, es, ehp, mh = stats.get("life"), stats.get("es"), stats.get("ehp"), stats.get("max_hit") or {}
    if life is None and es is None and ehp is None and not mh:
        return None
    out: dict = {}
    if life is not None or es is not None:
        out.update(life=life, es=es, life_plus_es=(life or 0) + (es or 0))
    if ehp is not None:
        out["pob_total_ehp" if life is not None or es is not None else "ehp_given"] = round(ehp)
    hits = {t: round(v) for t, v in mh.items() if v is not None}
    if hits:
        out["max_hit"] = hits
        weakest = min(hits, key=hits.get)
        out["weakest_max_hit"] = {"type": weakest, "value": hits[weakest]}
    out["compared"] = ("min_ehp / life / ES thresholds (guide numbers) are compared with life+ES; "
                       "PoB TotalEHP and max hit are not compared with them (different scale), "
                       "shown as extra signal")
    return out


def defence_line(stats: BuildStats) -> str | None:
    """One-line defence digest for tools that point at build_gaps for the full block."""
    d = defence(stats)
    if not d:
        return None
    parts = []
    if "life_plus_es" in d:
        parts.append(f"life+ES {fmt(d['life_plus_es'])} (life {fmt(d['life'] or 0)} + ES {fmt(d['es'] or 0)})")
    if "weakest_max_hit" in d:
        w = d["weakest_max_hit"]
        parts.append(f"weakest max hit {w['type']} {fmt(w['value'])}")
    return "; ".join(parts) or None


# Tags of bmist-* tips that only apply to one defence style; a build whose numbers show a
# different style does not get them (R2-F: an Ice Shot Deadeye evasion tip on an ES Infernalist).
_STYLE_TAGS = {"evasion": "evasion", "deflection": "evasion", "armour": "armour",
               "energy-shield": "energy-shield"}


def defence_styles(stats: BuildStats | None) -> dict[str, bool] | None:
    """Which defence styles the build's PoB numbers show (None = not known, nothing filtered).
    A style counts when its rating is the larger of armour/evasion and at least the life+ES
    pool (advisor heuristic); ES-based = more ES than life."""
    if not stats:
        return None
    life, es = stats.get("life"), stats.get("es")
    arm, eva = stats.get("armour"), stats.get("evasion")
    if life is None and es is None and arm is None and eva is None:
        return None
    pool = (life or 0) + (es or 0)
    out = {"energy-shield": (es or 0) > (life or 0)}
    if arm is not None or eva is not None:
        a, e = arm or 0, eva or 0
        out["evasion"] = e >= a and e >= pool
        out["armour"] = a > e and a >= pool
    return out


def _fits_build(tip: Entry, styles: dict[str, bool] | None) -> bool:
    if not styles:
        return True
    need = {_STYLE_TAGS[t] for t in tip.tags if t in _STYLE_TAGS}
    return all(styles.get(s, True) for s in need)


def max_hit_flags(stats: BuildStats) -> list[dict]:
    """Damage types the build takes much bigger hits from than the rest (relative weakness)."""
    hits = {t: v for t, v in (stats.get("max_hit") or {}).items() if v}
    if len(hits) < 3:
        return []
    ref = statistics.median(hits.values())
    out = []
    for t, v in sorted(hits.items(), key=lambda x: x[1]):
        if v * WEAK_MAX_HIT_RATIO <= ref:
            out.append({"stat": f"{t}_max_hit", "have": round(v), "kind": "max_hit",
                        "action": f"{t} max hit {fmt(v)} is {ref / v:.1f}x below the median of your "
                                  f"max-hit values ({fmt(ref)}): weakest defence layer, raise it "
                                  f"({'armour/life' if t == 'physical' else 'chaos res/life' if t == 'chaos' else 'res/life'})",
                        "basis": f"heuristic: flagged when {WEAK_MAX_HIT_RATIO:g}x below the build's own "
                                 "median; no curated max-hit target exists"})
    return out


def flags(stats: BuildStats) -> list[dict]:
    """Problems visible from stats alone, independent of any target. Conditions come from PoB
    (over-reserved spirit, lopsided max hit) and from the curated mistake entries (chaos res at
    0 or below)."""
    out = max_hit_flags(stats)
    asc = stats.get("ascendancy_free")
    if asc and asc > 0:
        out.append({"stat": "ascendancy_points", "have": asc, "kind": "ascendancy",
                    "action": f"{asc} ascendancy points unspent: the next Ascendancy trial is free power"})
    spirit = stats.get("spirit_unreserved")
    if spirit is not None and spirit < 0:
        out.append({"stat": "spirit", "have": spirit, "kind": "spirit",
                    "action": f"spirit over-reserved by {-spirit}: drop a buff or add spirit"})
    chaos = (stats.get("res") or {}).get("chaos")
    if chaos is not None and chaos <= 0 and not stats.get("chaos_immune"):
        out.append({"stat": "chaos_res", "have": chaos, "kind": "chaos_res",
                    "action": f"chaos res is {chaos:.0f}%: no chaos defence (see tip bmist-chaos-res-ignored)"})
    return out


# --- stage bar ---------------------------------------------------------------------------------

def stage_bar(catalog: Catalog, stage: str | None, exclude: set[str] | frozenset = frozenset()
              ) -> dict | None:
    """Typical requirement of a stage: median of the numeric thresholds of its strategies.
    Returned with the ids it was computed from, because those numbers are rough estimates.
    exclude: ids not playable on the target patch (closed leagues, previews)."""
    if stage is None:
        return None
    ents = [e for e in catalog.strategies if e.stage == stage and e.id not in exclude]
    if not ents:
        return None

    def med(attr: str) -> float | None:
        vals = [getattr(e.requirements, attr) for e in ents if getattr(e.requirements, attr) is not None]
        return statistics.median(vals) if vals else None

    capped = [e.requirements.resists_capped for e in ents if e.requirements.resists_capped is not None]
    req = Requirements(min_dps=med("min_dps"), min_ehp=med("min_ehp"),
                       resists_capped=(sum(capped) * 2 > len(capped)) if capped else None,
                       min_chaos_res=med("min_chaos_res"))
    with_numbers = [e.id for e in ents if e.requirements.has_numbers]
    if with_numbers:
        label = (f"median of {len(with_numbers)} {stage} strategy thresholds; "
                 "a typical entry bar of this stage's farms, not a target")
    else:
        # No numbers at all: only the resist majority is a bar (A16-12: 'median of 0').
        label = (f"no {stage} strategy states DPS/pool numbers; resists: majority of {len(capped)} "
                 f"{stage} entries; a typical entry bar, not a target")
    return {"stage": stage, "requirements": req, "label": label,
            "basis": {"method": f"median over {len(with_numbers)} of {len(ents)} {stage} strategies "
                                "that state numbers; resists_capped = majority; min_ehp is a life+ES pool",
                      "ids": with_numbers[:8] or [e.id for e in ents if e.requirements.resists_capped][:8],
                      "caveat": "content thresholds are rough guide estimates"}}


def bar_view(bar: dict | None, with_ids: bool = False, hc: bool = False) -> dict | None:
    """hc: the pool numbers shown are the hardcore ones the checks use (x HC_POOL_MARGIN)."""
    if bar is None:
        return None
    req = bar["requirements"]
    if hc:
        req = hardcore_requirements(req)
    out = {"stage": bar["stage"], "label": bar["label"], **req.as_dict()}
    if hc and (req.min_ehp or req.min_life or req.min_es):
        out["hardcore"] = f"pool bars x{HC_POOL_MARGIN:g} (softcore median x{HC_POOL_MARGIN:g})"
    if with_ids:
        out["from"] = bar["basis"]["ids"][:5]
    return out


def gaps_to(req: Requirements, stats: BuildStats, against: str | None = None, hc: bool = False
            ) -> tuple[str, list[Check], list[dict]]:
    checks = check_requirements(req, stats, hc)
    return verdict(checks), checks, deficits(checks, stats, against)


def bar_gaps(bar: dict, stats: BuildStats, hc: bool = False) -> tuple[str, list[Check], list[dict]]:
    """Deficits against a stage bar, each labelled as a median of that stage's thresholds
    (the stage the build is judged at, so a 200k bar is never read as a 1M pinnacle one).
    hc: hardcore margins (see score.check_requirements)."""
    return gaps_to(bar["requirements"], stats, f"{bar['stage']} bar (median of farm thresholds, not a target)", hc)


# --- tips (curated build mistakes) -------------------------------------------------------------

# Deficit kind -> tags of bmist-* entries that address it.
_TIP_TAGS = {
    "resists": {"elemental", "overcap"},
    "fire_res": {"elemental", "overcap"}, "cold_res": {"elemental", "overcap"},
    "lightning_res": {"elemental", "overcap"},
    "chaos_res": {"chaos"},
    "dps": {"gem-level", "dps"},
    "ehp": {"defense"}, "life_or_es": {"defense"}, "max_hit": {"defense"}, "pool_floor": {"defense"},
    "res_floor": {"elemental"},
    "spirit": {"spirit"},
    "outdated": {"outdated"},
}
# Generic "defense" tips that are really about another stat: not offered for a life/ES or
# max-hit deficit (S2: an uncapped-resist tip was attached to a life/ES gap).
_TIP_EXCLUDE = {"ehp": {"resistance", "spirit"}, "life_or_es": {"resistance", "spirit"},
                "max_hit": {"resistance", "spirit"}, "pool_floor": {"resistance", "spirit"}}
_TIPS_PER_KIND = 2


def tips(catalog: Catalog, kinds: list[str], active_patch: str | None = None, limit: int = 4,
         stats: BuildStats | None = None) -> list[dict]:
    """Curated mistake entries matching the deficit kinds, best confidence first. Entries written
    for a newer patch than the live one are skipped, and so are tips for another defence style
    than the build's (evasion tips for an ES build)."""
    out: list[dict] = []
    seen: set[str] = set()
    styles = defence_styles(stats)
    for kind in dict.fromkeys(kinds):
        want = _TIP_TAGS.get(kind)
        if not want:
            continue
        cands = [m for m in catalog.mistakes if want & set(m.tags) and m.id not in seen
                 and not _TIP_EXCLUDE.get(kind, set()) & set(m.tags)
                 and patch_relation(m.patch, active_patch) != "newer" and _fits_build(m, styles)]
        cands.sort(key=lambda m: (-len(want & set(m.tags)), -CONF_RANK.get(m.confidence, 0)))
        for m in cands[:_TIPS_PER_KIND]:
            seen.add(m.id)
            out.append({"id": m.id, "for": kind, "tip": _cut(m.summary, 220), "patch": m.patch,
                        "confidence": m.confidence, "url": m.url})
    return out[:limit]


def tip_kinds(defs: list[dict]) -> list[str]:
    return [d.get("kind") or d["stat"] for d in defs if d.get("status") != "unknown"]


def _cut(s: str, n: int) -> str:
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[:n].rsplit(" ", 1)[0] + " …"


# --- entry costs -------------------------------------------------------------------------------

_KINDS = (r"(?:Fragment|Splinter|Breachstone|Invitation|Logbook|Barya|Ultimatum|[Tt]ablet|Reflection|"
          r"Origin Core)s?")
_ITEM_RE = re.compile(rf"((?:[A-Z][\w']*\s+){{1,3}}{_KINDS})\b")
# "Ancient + Faded + Weathered Crisis Fragment": one shared noun, several items.
_GROUP_RE = re.compile(rf"((?:[A-Z][\w']*\s*\+\s*)+)([A-Z][\w']*)\s+((?:[A-Z][\w']*\s+){{0,2}}{_KINDS})\b")
# "5x Call of the Shadows": an explicitly counted key whose name has no item-kind noun.
_COUNTED_RE = re.compile(r"\b(\d+)\s*x\s+([A-Z][\w']*(?:\s+(?:of|the|[A-Z][\w']*))*)")
_QTY_BEFORE = re.compile(r"(\d+)\s*x?\s*$")
_LEADING_NOISE = {"The", "A", "An", "Use", "With", "Older", "Quest", "Repeatable", "Find", "Full",
                  "Allocate", "Endgame", "Cheap", "Any", "Generic", "Then", "Combine", "Bank", "Buy",
                  "Craft"}


def _expand_groups(text: str) -> str:
    def repl(m: re.Match) -> str:
        heads = [w.strip() for w in m.group(1).split("+") if w.strip()] + [m.group(2)]
        return ", ".join(f"{h} {m.group(3)}" for h in heads)
    return _GROUP_RE.sub(repl, text)


# "Older route: Breach Splinters -> Breachstone": items after this are not the current way in.
_OLDER_ROUTE_RE = re.compile(r"\b(?:older|old|previous|legacy|pre-\d[\d.]*)\s+route\b", re.I)
# Items used in a stack (N splinters -> one key): an unstated count is unknown, not 1.
_STACKED = ("Splinter",)


def entry_items(entry: Entry) -> list[dict]:
    """Fragment/key/tablet names an entry mentions in its access or atlas-setup text, each with
    the quantity the text states ({"item", "qty"}; qty None = not stated: one fragment/tablet,
    but an unknown count for splinters, flagged qty_unknown). Every item of a combined entry is
    listed: the Arbiter needs Ancient + Faded + Weathered. Items named after 'Older route:'
    are flagged route='older' (Xesht 0.5: the key drops from Tul and Esh; splinters are the
    pre-0.5 way)."""
    text = _expand_groups(" ".join(str(entry.get(k) or "") for k in ("entry", "atlas_setup")))
    older = _OLDER_ROUTE_RE.search(text)
    cut = older.start() if older else len(text)
    out: list[dict] = []
    for m in _ITEM_RE.finditer(text):
        words = m.group(1).split()
        while words and words[0] in _LEADING_NOISE:
            words = words[1:]
        if len(words) < 2:
            continue
        name = re.sub(r"(Fragment|Splinter|[Tt]ablet)s$", r"\1", " ".join(words))
        q = _QTY_BEFORE.search(text[:m.start()])
        _add(out, name, int(q.group(1)) if q else None, m.start() >= cut)
    for m in _COUNTED_RE.finditer(text):
        if not _ITEM_RE.match(m.group(2) + " "):
            _add(out, m.group(2), int(m.group(1)), m.start() >= cut)
    return out


def _add(out: list[dict], name: str, qty: int | None, older: bool = False) -> None:
    if any(x["item"] == name for x in out):
        return
    row: dict = {"item": name, "qty": qty}
    if qty is None and name.endswith(_STACKED):
        row["qty_unknown"] = True
    if older:
        row["route"] = "older"
    out.append(row)


def current_route_note(entry: Entry) -> str | None:
    """The part of the entry text before 'Older route', when that part names no item to buy
    (a key from a boss kill, a quest): said instead of a 0-div total."""
    text = str(entry.get("entry") or "")
    m = _OLDER_ROUTE_RE.search(text)
    if not m:
        return None
    return " ".join(text[:m.start()].split()).rstrip(" .") or None


async def price_items(items: list, max_items: int = 6) -> list[dict]:
    """poe.ninja prices for entry items (names or entry_items() dicts); only confident name
    matches are reported as prices. A stated quantity gives a subtotal."""
    import httpx

    from poe2mcp import http
    from poe2mcp.prices import api

    out = []
    for it in items[:max_items]:
        name, qty = (it["item"], it.get("qty")) if isinstance(it, dict) else (it, None)
        row: dict = {"item": name}
        if qty:
            row["qty"] = qty
        if isinstance(it, dict):
            row.update({k: it[k] for k in ("qty_unknown", "route") if it.get(k)})
        try:
            p = await api.price_of(name)
        except (http.HttpError, http.CircuitOpen, http.SourceDisabled, httpx.HTTPError,
                LookupError, ValueError, OSError) as e:
            # Network trouble degrades to "price unavailable" for this item, never a tool failure.
            out.append({**row, "price": None, "error": f"price unavailable: {str(e)[:100]}"})
            continue
        if not p or p.get("match") not in ("exact", "partial"):
            out.append({**row, "price": None, "note": "no confident poe.ninja match"})
            continue
        row.update(matched=p["name"], divine=_sig(p.get("divine")), exalted=_sig(p.get("exalted")),
                   match=p["match"], league=p.get("league"), source="poe.ninja",
                   fetched_at=p.get("fetched_at"))
        if qty and p.get("divine") is not None:
            row["subtotal_divine"] = _sig(p["divine"] * qty)
        out.append(row)
    return out


def cost_total(priced: list[dict], current_route: str | None = None) -> dict:
    """Sum of one attempt's entry items, with the breakdown and what could not be priced.
    An item without a price, or a stacked item (splinters) whose count is not stated, makes
    the total incomplete — never a 0-div 'complete' attempt. Older-route items are listed
    for reference and not summed; current_route says what the current way in is instead."""
    parts, missing, older, total = [], [], [], 0.0
    for r in priced:
        unit = r.get("divine")
        if r.get("route") == "older":
            older.append(f"{r['item']} {_each(r)}"
                         + (f", x{r['qty']}" if r.get("qty") else ", count not stated" if r.get("qty_unknown") else ""))
            continue
        if unit is None:
            missing.append(r["item"])
            continue
        if r.get("qty_unknown"):
            missing.append(f"{r['item']} ({_each(r)}; count per attempt not stated)")
            continue
        qty = r.get("qty") or 1
        total += unit * qty
        parts.append(f"{r['item']} {f'{qty}x' if qty > 1 else ''}{unit:g}")
    total = round(total, 2)
    out = {"total_divine": total if parts else None, "complete": not missing and bool(parts)}
    if parts:
        out["breakdown"] = " + ".join(parts) + f" = {total:g} div"
    if missing:
        out["unpriced"] = missing
    if older:
        out["older_route"] = older
        if not parts and not missing:
            out["note"] = (f"current way in: {current_route}; not a tradeable entry item, so no price"
                           if current_route else "only an older route names items; current entry not priced")
    return out


def _each(r: dict) -> str:
    """Unit price in the unit that reads well: splinters cost fractions of an exalted, not
    '3.2e-05 div'."""
    div, ex = r.get("divine"), r.get("exalted")
    if div is None:
        return "unpriced"
    if div < 0.01 and ex is not None:
        return f"{ex:g} ex each"
    return f"{div:g} div each"


def _sig(x: float | None) -> float | None:
    # 4 significant digits: enough that a summed entry cost matches the parts (12.56, not 12.6).
    return None if x is None else float(f"{x:.4g}")
