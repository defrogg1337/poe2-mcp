"""Time to kill (TTK) and unavoidable-hit check for a boss whose life is curated in bosses.yaml.

TTK = boss life / the build's DPS (PoB FullDPS, or the realistic estimate dps_basis() made of it).
That is the time of uninterrupted full-DPS uptime on one life pool, so it is a floor, never the
fight length: movement, immune/invulnerable windows, phase heals (life_notes) and the boss's own
resistances (PoB uses the enemy config, enemyIsBoss defaults to 'Pinnacle') are not modelled.
The TTK bands are guide values of this tool, not GGG data.

Notable hits are unavoidable (no dodge roll / evade / block) unmitigated hits; they are compared
with PoB's maximum hit taken of the same damage type, which already includes res/armour/ES.
"""

from __future__ import annotations

import re

from poe2mcp.advisor import stats as st
from poe2mcp.advisor.model import Entry
from poe2mcp.advisor.score import ELEMENTS, HC_POOL_MARGIN, NEAR_EHP_RATIO, Check, pool

# Upper bounds (seconds of pure DPS uptime on one life pool) -> label. Past the last one the
# fight is not recommended: real fights take several times longer than the pure-uptime number.
TTK_BANDS: tuple[tuple[float, str], ...] = ((30, "fast"), (60, "ok"), (120, "long"))
TTK_TOO_SLOW = "too slow: not recommended (over 120 s of pure DPS uptime)"
BAND_BASIS = ("advisor heuristic (not GGG data): <=30 s fast, <=60 s ok, <=120 s long, "
              "over 120 s too slow")
_MAIN_VARIANTS = ("regular", "high")       # the repeatable / highest-level fight is the one to judge
_HIT_MARGIN = 1.25                          # max hit below 1.25x the hit: survives, but barely
CAVEATS = ("TTK = life / DPS with 100% uptime on one life pool: a floor, not the fight length "
           "(movement, immune phases, phase heals not modelled)",
           "life excludes waystone/atlas modifiers and party scaling (+85% life per extra player)",
           "PoB DPS assumes the enemy config (enemyIsBoss default 'Pinnacle'), not this boss's own resistances")
HITS_NOTE = ("these hits cannot be dodge-rolled, evaded or blocked - step out of them; damage is unmitigated "
             "at the fight level (poe2db skill damage x rarity), compared with PoB's max hit taken")


def _num(v) -> float | None:
    n = st.parse_number(v)
    return n if n is not None and n > 0 else None


def _records(e: Entry) -> list[dict]:
    return [r for r in e.get("life") or [] if isinstance(r, dict) and _num(r.get("value"))]


def main_records(e: Entry) -> list[dict]:
    """Per monster: the repeatable fight (variant regular/high), else its highest level."""
    by_monster: dict[str, list[dict]] = {}
    for r in _records(e):
        by_monster.setdefault(str(r.get("monster") or e.title), []).append(r)
    out = []
    for recs in by_monster.values():
        main = [r for r in recs if r.get("variant") in _MAIN_VARIANTS]
        out.append(max(main or recs, key=lambda r: _num(r.get("level")) or 0))
    return out


def ttk_label(seconds: float) -> str:
    return next((label for bound, label in TTK_BANDS if seconds <= bound), TTK_TOO_SLOW)


def _fight_row(r: dict, dps: float | None) -> dict:
    row = {"monster": r.get("monster"), "variant": r.get("variant"), "level": r.get("level"),
           "life": round(_num(r["value"])), "life_method": r.get("method"), "confidence": r.get("confidence")}
    if dps:
        row["ttk_seconds"] = round(_num(r["value"]) / dps, 1)
    return {k: v for k, v in row.items() if v is not None}


def estimated_max_hit(stats: st.BuildStats, kind: str) -> tuple[float, str] | None:
    """(max hit, basis) from life+ES and res when PoB's max hit is unknown (typed stats). ADVISOR
    HEURISTIC: pool / (1 - res); armour, block, ES bypass and damage conversion are ignored, and
    physical is the bare pool (no armour known, a lower bound)."""
    life, es = stats.get("life"), stats.get("es")
    pool = (life or 0) + (es or 0)
    if pool <= 0:
        return None
    if kind == "physical":
        return float(pool), f"estimated: life+ES {st.fmt(pool)} with no armour known (heuristic lower bound)"
    res = (stats.get("res") or {}).get(kind)
    if res is None or kind not in st.HIT_TYPES:
        return None
    res = min(float(res), 90.0)
    return pool / (1 - res / 100), f"estimated: life+ES {st.fmt(pool)} / (1 - {res:.0f}% {kind} res) (heuristic)"


def hit_checks(e: Entry, stats: st.BuildStats, hits: list[dict] | None = None) -> list[dict]:
    """Each notable hit (default: the unavoidable ones) vs the build's max hit of that damage
    type: PoB's, else an estimate from life+ES and res (labelled)."""
    mh = stats.get("max_hit") or {}
    out = []
    if hits is None:
        hits = [h for h in e.get("notable_hits") or [] if isinstance(h, dict) and h.get("unavoidable") is not False]
    for h in hits:
        if not isinstance(h, dict) or not _num(h.get("approx_damage")):
            continue
        dmg, kind = _num(h["approx_damage"]), str(h.get("damage_type") or "").lower()
        mine = _num(mh.get(kind))
        est = estimated_max_hit(stats, kind) if mine is None else None
        if mine is None and est:
            mine = est[0]
        if mine is None:
            result = "your max hit of this type is unknown"
        elif mine < dmg:
            result = f"kills you from full: max {kind} hit {st.fmt(mine)} < ~{st.fmt(dmg)}"
        elif mine < dmg * _HIT_MARGIN:
            result = f"survives with little margin: max {kind} hit {st.fmt(mine)} vs ~{st.fmt(dmg)}"
        else:
            result = f"survives: max {kind} hit {st.fmt(mine)} vs ~{st.fmt(dmg)}"
        row = {"hit": hit_name(h.get("name")), "type": kind, "approx_damage": round(dmg),
               "level": h.get("level"), "result": result}
        if est:
            row["max_hit_basis"] = est[1]
        if row["hit"] != h.get("name"):
            row["skill_id"] = h.get("name")
        out.append(row)
    return out


# --- "what one-shots me": heavy hits beyond the curated unavoidable ones -------------------------

_HEAVY_RE = re.compile(r"\bheavy\b|\bhuge\b|\bmassive\b|\bslams?\b|\bnuke\b|one-?shot|\bclap\b|\bfists?\b"
                       r"|\bbarrage\b|\bburst\b|\bcrush\w*|\bbig\b", re.I)
_TYPE_RE = re.compile(r"\b(physical|fire|cold|lightning|chaos)\b", re.I)
HEAVY_SHOWN = 4


def _words(s: str | None) -> set[str]:
    return set(re.findall(r"[a-z]+", str(s or "").lower()))


def one_shot(e: Entry, stats: st.BuildStats) -> dict | None:
    """Answer to 'what will one-shot me': every hit with curated damage (unavoidable or not) vs
    the max hit of its type, plus the heavy hits the boss's dangerous_mechanics name WITHOUT a
    number - their damage is unknown, so they are compared with nothing and listed with the
    build's physical (and weakest) max hit instead of being read as 'nothing kills you'."""
    numbered = [h for h in e.get("notable_hits") or [] if isinstance(h, dict) and _num(h.get("approx_damage"))]
    rows = hit_checks(e, stats, numbered)
    covered = [_words(hit_name(h.get("name"))) for h in numbered]
    unq: list[str] = []
    for m in e.get("dangerous_mechanics") or []:
        name, sep, rest = str(m).partition(":")
        if not sep or not _HEAVY_RE.search(str(m)):
            continue
        parts = [_words(re.sub(r"\([^)]*\)", "", p)) for p in name.split("/")]
        if all(p and any(p <= c for c in covered) for p in parts):
            continue                                   # every named part has a curated number
        t = _TYPE_RE.search(str(m))
        label = " ".join(re.sub(r"\([^)]*\)", "", name).split())
        unq.append(label + (f" ({t.group(1).lower()})" if t else ""))
    if not rows and not unq:
        return None
    mh = {k: v for k, v in (stats.get("max_hit") or {}).items() if _num(v)}
    phys = _num(mh.get("physical"))
    weakest = min(mh, key=mh.get) if mh else None
    kills = [r for r in rows if r["result"].startswith("kills you")]
    if kills:
        k = max(kills, key=lambda r: r["approx_damage"])
        answer = f"{k['hit']} (~{st.fmt(k['approx_damage'])} {k['type']}) {k['result']}"
    elif rows:
        big = max(rows, key=lambda r: r["approx_damage"])
        answer = (f"none of the {len(rows)} hits with curated damage one-shots you (largest: {big['hit']} "
                  f"~{st.fmt(big['approx_damage'])} {big['type']}: {big['result']})")
    else:
        answer = "no hit of this boss has curated damage"
    out: dict = {"answer": answer}
    if unq:
        if phys is not None:
            ref = f"your max physical hit is {st.fmt(phys)}"
            if weakest and weakest != "physical":
                ref += f" (weakest: {weakest} {st.fmt(mh[weakest])})"
        elif est := estimated_max_hit(stats, "physical"):
            ref = f"your max physical hit is ~{st.fmt(est[0])} ({est[1]})"
        else:
            ref = "your max hit is unknown (load the build with build_load)"
        out["answer"] += (f"; {len(unq)} heavy hit(s) named in the mechanics have NO curated damage, so "
                          f"whether they one-shot you is unknown - {ref}: step out of them, do not tank them")
        out["unquantified_heavy_hits"] = unq[:HEAVY_SHOWN]
        out["unquantified_damage"] = "unknown: not in the curated boss data (no number published)"
    avoidable = [r for r, h in zip(rows, numbered) if h.get("unavoidable") is False]
    if avoidable:
        out["avoidable_hits"] = avoidable[:HEAVY_SHOWN]
    return out


def hit_name(skill_id) -> str | None:
    """'GSDemonClawBossFlameSeedDonutNuke' -> 'Flame Seed Donut Nuke': the internal skill id
    without its GS prefix and monster part (up to 'Boss'), camel case split. Plain names stay."""
    if not isinstance(skill_id, str) or " " in skill_id or not re.fullmatch(r"[A-Za-z0-9]+", skill_id):
        return skill_id
    s = re.sub(r"^(?:GS|MPS|EG|EA)(?=[A-Z])", "", skill_id)
    if "Boss" in s and not s.endswith("Boss"):
        s = s.split("Boss", 1)[1]
    words = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", s)
    return " ".join(words) or skill_id


_RANGE_X = re.compile(r"~?(\d+(?:\.\d+)?)\s*(?:-|–|to)\s*~?(\d+(?:\.\d+)?)\s*x\b", re.I)
_UP_TO_X = re.compile(r"\bup to\s*~?(\d+(?:\.\d+)?)\s*x\b", re.I)
_ONE_X = re.compile(r"~?(\d+(?:\.\d+)?)\s*x\b", re.I)


def phase_heal(e: Entry) -> tuple[float, float, str] | None:
    """(low, high, note): the life multiplier a kill needs when a life_note states one ('heals
    to full ...: the kill needs ~1.5-2x the life value', 'up to ~2x', '~1.7x'), else None."""
    for n in e.get("life_notes") or []:
        n = str(n)
        if m := _RANGE_X.search(n):
            lo, hi = float(m.group(1)), float(m.group(2))
        elif m := _UP_TO_X.search(n):
            lo, hi = 1.0, float(m.group(1))
        elif m := _ONE_X.search(n):
            lo = hi = float(m.group(1))
        else:
            continue
        if 1 <= lo <= hi <= 5:
            return lo, hi, n
    return None


def estimate(e: Entry, stats: st.BuildStats) -> dict | None:
    """The time_to_kill block of boss_readiness, or None when the entry has no curated life.
    A phase heal stated in life_notes (x1.5-2) gives the headline range and the band verdict;
    ttk_seconds stays the one-life-pool floor."""
    recs = _records(e)
    if not recs:
        return None
    dps = _num(stats.get("dps"))
    main = main_records(e)
    shown = main + [r for r in recs if r.get("variant") == "quest" and r not in main]
    out: dict = {"fights": [_fight_row(r, dps) for r in shown]}
    if dps is None:
        out["verdict"] = "unknown: no DPS known (load a PoB build or pass stats={dps: ...})"
    else:
        worst = max(_num(r["value"]) / dps for r in main)
        out["ttk_seconds"] = round(worst, 1)
        judged = worst
        if heal := phase_heal(e):
            lo, hi, _ = heal
            judged = worst * hi
            out["ttk_floor_basis"] = "ttk_seconds: one life pool (floor)"
            out["ttk_with_phase_heal_seconds"] = (f"{worst * lo:.1f}-{worst * hi:.1f}" if lo < hi
                                                  else f"{worst * hi:.1f}")
            out["phase_heal"] = f"x{lo:g}-{hi:g} life (life_notes)" if lo < hi else f"x{hi:g} life (life_notes)"
        out["verdict"] = (f"unknown: DPS rests on an optimistic config (TTK {judged:.0f} s is a best case)"
                          if stats.get("dps_inflated") else ttk_label(judged))
        out["band_basis"] = BAND_BASIS + ("; judged on the phase-heal upper end" if heal else "")
    hits = hit_checks(e, stats)
    if hits:
        out["unavoidable_hits"] = hits
        out["hits_note"] = HITS_NOTE
    notes = [str(n) for n in e.get("life_notes") or [] if n]
    out["caveats"] = [*notes, *CAVEATS]
    return out


# --- floor checks: bosses with no curated DPS / life+ES bar --------------------------------------
#
# A boss whose curated entry states no DPS and no pool target (campaign bosses, Citadels, map
# bosses) is never judged "ready" on resists alone. It is judged on floors scaled to the boss's
# level instead: the character's level, a life+ES floor for that level, the TTK on the curated
# life and the max hit against the curated unavoidable hits. All are ADVISOR HEURISTICS, said so
# in the output; passing them gives "unknown" (no curated bar), failing them "stretch"/"not_ready".

# Approximate area level of the campaign boss fights (0.5 campaign layout; advisor table, +-3
# levels; unverified for the 1.0 campaign). By id, then by the entry's act-N tags.
CAMPAIGN_BOSS_LEVEL = {"boss-campaign-count-geonor": 15, "boss-campaign-jamanra": 31,
                       "boss-campaign-viper-napuatzi": 40, "boss-campaign-doryani": 44}
# Act 5 (1.0): Oriath Harbour 54 -> Noble Terraces 60 per poe2wiki before launch (leveling/
# general.yaml lvl-campaign-structure); the official 1.0.0 notes give no area levels.
CAMPAIGN_ACT_LEVEL = {1: 15, 2: 31, 3: 44, 4: 55, 5: 60}
# Acts with no published area level: (lower bound, why). Act 6 follows Act 5, so at least ~60.
CAMPAIGN_ACT_LOWER_BOUND = {6: (60, "Act 6 area levels are not published (official 1.0.0 notes give none, "
                                    "poe2wiki lists none before launch); at least Act 5's ~60 - a lower bound")}
_ACT_TAG = re.compile(r"act-?(\d)")
_BAR_TIERS = ("pinnacle", "uber")
# Citadel / map bosses with no curated level: at least the first endgame maps.
ENDGAME_MIN_LEVEL = 65
LEVEL_SLACK = 2              # softcore: up to this many levels under the boss is fine
HC_LEVEL_SLACK = 0           # hardcore: at or above the boss's level
NEAR_LEVELS = 5              # a few more levels under: "close"
TTK_NEAR_SECONDS = 240       # too slow, but within 2x of the 120 s band: "close"
CAMPAIGN_RES_FLOOR = 0.0     # campaign: no elemental res below 0% (HC: below 25%)
HC_CAMPAIGN_RES_FLOOR = 25.0
NEAR_RES_FLOOR_POINTS = 20.0
FLOOR_BASIS = ("ADVISOR HEURISTIC floors, not this boss's published numbers: character level vs the "
               "boss's area level, life+ES vs a level-scaled floor (12 x level + level^2 / 4), TTK on the "
               "curated life, max hit vs the curated unavoidable hits")


def _acts(e: Entry) -> list[int]:
    return sorted({int(m.group(1)) for t in e.tags if (m := _ACT_TAG.fullmatch(t))})


def is_campaign(e: Entry) -> bool:
    """A campaign boss: tagged campaign, a boss-campaign-* id, or a non-pinnacle boss tagged with
    an act (the 1.0 Acts 5-6 entry carries act-5/act-6 only)."""
    return ("campaign" in e.tags or e.id.startswith("boss-campaign-")
            or (e.tier not in _BAR_TIERS and bool(_acts(e))))


def pool_floor(level: float) -> float:
    """Life+ES floor for a fight of this level (advisor heuristic): ~240 at 15, ~1000 at 44,
    ~1840 at 65, ~2650 at 82. A minimum to survive stray hits, not a comfortable target."""
    return round(12 * level + level * level / 4)


def boss_level(e: Entry) -> tuple[int | None, str, bool]:
    """(level, where it comes from, is_lower_bound)."""
    levels = [int(_num(r.get("level"))) for r in main_records(e) if _num(r.get("level"))]
    if levels:
        return max(levels), f"curated life records (level {max(levels)})", False
    hits = [int(_num(h.get("level"))) for h in e.get("notable_hits") or []
            if isinstance(h, dict) and _num(h.get("level"))]
    if hits:
        return max(hits), f"curated notable hits (level {max(hits)})", False
    if is_campaign(e):
        if e.id in CAMPAIGN_BOSS_LEVEL:
            lvl = CAMPAIGN_BOSS_LEVEL[e.id]
            return lvl, f"approximate campaign area level ~{lvl} (advisor table, 0.5 campaign, +-3)", False
        acts = _acts(e)
        if acts:
            act = acts[-1]                      # the latest act the entry covers: the hardest fight
            if act in CAMPAIGN_ACT_LEVEL:
                lvl = CAMPAIGN_ACT_LEVEL[act]
                src = " from poe2wiki before the 1.0 launch" if act == 5 else ""
                return lvl, f"approximate Act {act} area level ~{lvl} (advisor table{src}, +-3)", False
            if act in CAMPAIGN_ACT_LOWER_BOUND:
                lvl, why = CAMPAIGN_ACT_LOWER_BOUND[act]
                return lvl, why, True
        return None, "campaign boss of an act with no level in the advisor table (area level unknown)", False
    if e.tier in ("citadel", "map_boss"):
        return (ENDGAME_MIN_LEVEL, f"endgame {e.tier}: at least area level {ENDGAME_MIN_LEVEL} "
                                   "(no curated level)", True)
    return None, "no curated level", False


def floor_checks(e: Entry, stats: st.BuildStats, hc: bool = False) -> tuple[list[Check], dict]:
    """Checks against the level-scaled floors (see module notes) and a basis block."""
    lvl, how, lower = boss_level(e)
    info: dict = {"basis": FLOOR_BASIS, "boss_level": lvl, "level_basis": how}
    if hc:
        info["hardcore"] = (f"hardcore margins: level >= boss level, life+ES floor x{HC_POOL_MARGIN:g}, "
                            "max hit >= 1.25x every curated hit")
    out: list[Check] = []
    if lvl is not None:
        need = lvl - (HC_LEVEL_SLACK if hc else LEVEL_SLACK)
        have = stats.get("level")
        approx = "at least " if lower else "~"
        if have is None:
            out.append(Check("level", "unknown", None, need, None, False,
                             f"character level not given (boss area level {approx}{lvl})"))
        else:
            out.append(Check("level", "pass" if have >= need else "fail", have, need, have / need if need else None,
                             have >= need - NEAR_LEVELS,
                             f"character level {have} vs boss area level {approx}{lvl} (need {need}+)"))
        need_pool = pool_floor(lvl) * (HC_POOL_MARGIN if hc else 1.0)
        have_pool, _ = pool(stats)
        if have_pool is None:
            out.append(Check("pool_floor", "unknown", None, need_pool, None, False,
                             f"life/ES not given (floor {st.fmt(need_pool)} for level {lvl})"))
        else:
            r = have_pool / need_pool
            out.append(Check("pool_floor", "pass" if r >= 1 else "fail", have_pool, need_pool, r,
                             r >= NEAR_EHP_RATIO,
                             f"life+ES {st.fmt(have_pool)} vs level-{lvl} floor {st.fmt(need_pool)} (heuristic)"))
    out += _ttk_floor(e, stats)
    out += _hit_floor(e, stats, hc)
    if is_campaign(e):
        out += _res_floor(stats, hc)
    return out, info


def _ttk_floor(e: Entry, stats: st.BuildStats) -> list[Check]:
    main = main_records(e)
    if not main:
        return []
    dps = _num(stats.get("dps"))
    if dps is None or stats.get("dps_inflated"):
        why = "DPS not given" if dps is None else "DPS rests on an optimistic config"
        return [Check("ttk", "unknown", None, TTK_BANDS[-1][0], None, False, f"{why}: TTK on the curated life unknown")]
    worst = max(_num(r["value"]) / dps for r in main)
    heal = phase_heal(e)
    if heal:
        worst *= heal[1]
    limit = TTK_BANDS[-1][0]
    return [Check("ttk", "pass" if worst <= limit else "fail", worst, limit, limit / worst,
                  worst <= TTK_NEAR_SECONDS,
                  f"~{worst:.0f} s of pure DPS uptime on the curated life"
                  + (f" x{heal[1]:g} phase heal" if heal else "") + f" (limit {limit:.0f} s)")]


def _hit_floor(e: Entry, stats: st.BuildStats, hc: bool) -> list[Check]:
    hits = [h for h in e.get("notable_hits") or [] if isinstance(h, dict) and _num(h.get("approx_damage"))]
    if not hits:
        return []
    margin = _HIT_MARGIN if hc else 1.0
    mh = stats.get("max_hit") or {}
    ratios = []
    for h in hits:
        kind = str(h.get("damage_type") or "").lower()
        mine = _num(mh.get(kind))
        if mine is not None:
            ratios.append((mine / _num(h["approx_damage"]), h, kind, mine))
    if not ratios:
        return [Check("max_hit", "unknown", None, None, None, False,
                      "max hit of the curated hits' damage types unknown (load a PoB build)")]
    r, h, kind, mine = min(ratios, key=lambda x: x[0])
    rr = r / margin
    return [Check("max_hit", "pass" if rr >= 1 else "fail", mine, _num(h["approx_damage"]) * margin, rr,
                  rr >= NEAR_EHP_RATIO,
                  f"max {kind} hit {st.fmt(mine)} vs {hit_name(h.get('name'))} ~{st.fmt(_num(h['approx_damage']))}"
                  + (f" (x{margin:g} hardcore margin)" if hc else ""))]


def _res_floor(stats: st.BuildStats, hc: bool) -> list[Check]:
    need = HC_CAMPAIGN_RES_FLOOR if hc else CAMPAIGN_RES_FLOOR
    res = stats.get("res") or {}
    known = {el: res[el] for el in ELEMENTS if res.get(el) is not None}
    if not known:
        return [Check("res_floor", "unknown", None, need, None, False, "elemental res not given")]
    low = min(known.values())
    bad = [f"{el} {v:.0f}" for el, v in known.items() if v < need]
    return [Check("res_floor", "fail" if bad else "pass", low, need, None, low >= need - NEAR_RES_FLOOR_POINTS,
                  (f"{', '.join(bad)} below {need:.0f}% (campaign floor, heuristic)" if bad
                   else f"elemental res >= {need:.0f}% (campaign floor, heuristic)"),
                  dist=(need - low) / NEAR_RES_FLOOR_POINTS if bad else None)]
