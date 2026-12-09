"""Assembled advice for the advisor tools. Pure functions over (Catalog, BuildStats, PatchInfo)
so they can be tested and run on profiles without MCP or PoB; tools/advisor.py only resolves
the stats and the target patch and formats errors.

The four tools are often called together, so each block has one owner: build_gaps carries the
full defence block, stage-bar deficits and curated tips; farm_advice / progression_next /
boss_readiness show a one-line defence digest and short flags and point at build_gaps.
Every result is kept under OUTPUT_BUDGET characters (fit()).
"""

from __future__ import annotations

import dataclasses
import functools
import importlib
import json
import re
import statistics
from collections.abc import Callable
from datetime import date
from typing import Any

from poe2mcp.advisor import fight, gaps, stats as st
from poe2mcp.advisor.model import (CONF_RANK, STAGE_RANK, STAGES, Catalog, Entry, PatchInfo, Requirements,
                                   major_minor, patch_relation)
from poe2mcp.advisor.score import (HC_POOL_MARGIN, NEAR_DPS_RATIO, NEAR_EHP_RATIO, Check, Scored,
                                   check_requirements, distance, hardcore_requirements, infer_stage,
                                   is_ready, next_stage, pool, rank, score_entry)
from poe2mcp.advisor.score import verdict as overall_verdict

_TEXT = 180
CAVEAT_LIMIT = 8
_INVESTMENT = {"none": 0, "low": 1, "medium": 2, "high": 3}
# Characters of a tool result as the cli prints it (JSON, indent 2; the MCP wire form is
# smaller). Past this the model's context pays more than the extra items are worth.
OUTPUT_BUDGET = 6000
# detail=True expands only the first few strategies: the rest stay one-liners.
DETAIL_ITEMS = 2
PREVIEW_LIMIT = 3
SEE_BUILD_GAPS = "build_gaps: full defence block, deficits vs stage bars, curated tips"
NO_BOSS_NUMBERS = ("boss HP and hit damage are not published in the curated data, so time-to-kill "
                   "and a max-hit target are not computed")
NO_BOSS_HITS = ("no unavoidable-hit damage is curated for this boss, so no max-hit target is computed; "
                "time_to_kill uses the curated life")


def _cut(s: Any, n: int = _TEXT) -> str | None:
    if not s:
        return None
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[:n].rsplit(" ", 1)[0] + " …"


# --- stats resolution --------------------------------------------------------------------------

async def resolve_stats(build_id: str | None, stats: dict | None) -> tuple[st.BuildStats, dict]:
    """BuildStats from a loaded PoB build and/or user-typed stats (user values win).
    Returns (stats, info) where info has `source` and, on trouble, `error` or `hint`."""
    info: dict = {"source": []}
    out = st.empty()
    if build_id:
        try:
            engine_mod = importlib.import_module("poe2mcp.pob.engine")
        except ImportError:
            info["error"] = "PoB engine module is not available; pass stats={...} instead of build_id"
        else:
            try:
                summary = await engine_mod.engine().summary(build_id)
            except Exception as e:  # noqa: BLE001 — PoB/runtime errors vary; report, don't crash
                info["error"] = f"could not read build {build_id!r}: {(e.args[0] if e.args else e)!s:.200}"
            else:
                out = st.from_pob_summary(summary)
                info["source"].append(f"PoB build {build_id}")
                if summary.get("source"):
                    info["pob"] = summary["source"]
    if stats:
        user = st.from_user(stats)
        if out.get("level") and user.get("level") and user["level"] != out["level"]:
            info["level_note"] = (f"PoB build is level {out['level']}; level={user['level']} only changes the "
                                  f"stage guess, PoB numbers are for level {out['level']}")
        out = st.merge(out, user)
        info["source"].append("user stats")
    miss = st.missing(out)
    if not info["source"] or ("dps" in miss and "ehp (or life/es)" in miss and "error" not in info):
        # Only atlas_progress / level given is still "no build stats" (A16-10).
        info["hint"] = ("no build stats: load a build with build_load and pass build_id, or pass "
                        "stats={dps, life, es, res:{fire,cold,lightning,chaos}, level}")
    info["source"] = " + ".join(info["source"]) or "none"
    return out, info


def _build_view(stats: st.BuildStats) -> dict:
    b = st.compact(stats)
    for k in ("max_hit", "movement_speed", "atlas_progress", "ehp"):
        b.pop(k, None)
    return b


def _context(stats: st.BuildStats, info: dict, atlas_progress: str | None, patch: PatchInfo,
             league_start: bool = False, basis: dict | None = None) -> tuple[str | None, dict]:
    stage, how = infer_stage(atlas_progress or stats.get("atlas_progress"), stats.get("level"))
    if stage is None and league_start:
        # Nothing else known and the player asks about a league start: the first endgame days.
        stage, how = "early_endgame", "league_start (first endgame days; pass atlas_progress to change)"
    ctx = {"build": _build_view(stats), "stats_source": info["source"],
           "stage": {"value": stage, "decided_by": how},
           "active_patch": patch.as_dict()}
    if st.missing(stats):
        ctx["missing_stats"] = st.missing(stats)
    if basis and basis.get("optimistic_config"):
        # Only when it changes the verdicts; the assumptions name the config keys that matter.
        ctx["dps_basis"] = {k: v for k, v in basis.items() if k != "pob_config"}
    for k in ("error", "hint", "level_note"):
        if k in info:
            ctx[k] = info[k]
    return stage, ctx


def _quick_fixes(defs: list[dict]) -> list[str]:
    return list(dict.fromkeys(d["action"] for d in defs if d.get("quick_fix")))


def _flag_lines(stats: st.BuildStats) -> list[str]:
    return [d["action"] for d in gaps.flags(stats)]


_NOTE = ("Requirement numbers are rough community estimates (see threshold_source); verdicts are "
         "guidance. Defence bars are life+ES pools, compared with your life+ES (not PoB TotalEHP).")


def _notes(patch: PatchInfo, catalog: Catalog) -> list[str]:
    notes = [_NOTE]
    if patch.patch:
        older = sum(1 for e in catalog.strategies if patch_relation(e.patch, patch.patch) == "older")
        if older:
            notes.append(f"{older} of {len(catalog.strategies)} curated strategies were written for an "
                         f"older patch than {patch.patch}: mechanics/returns may have changed.")
        if patch.pre_release:
            notes.append(f"Patch {patch.patch} launches {patch.since} (in {-patch.days_live} d): everything "
                         "about it is pre-release; entries for it are listed under preview.")
        elif patch.league_start:
            notes.append(f"Patch {patch.patch} went live {patch.since} ({patch.days_live} d ago): league "
                         "start, prices and best strategies are still moving.")
    return notes


# --- output budget -----------------------------------------------------------------------------

def size(out: dict) -> int:
    return len(json.dumps(out, ensure_ascii=False, indent=2, default=str))


_ITEM_LISTS = ("farm_now", "almost_ready", "next_tier")
_DETAIL_KEYS = ("summary", "atlas_setup", "loop", "risks")


def _drop_item_keys(keys: tuple[str, ...]) -> Callable[[dict], bool]:
    def step(out: dict) -> bool:
        hit = False
        for lst in _ITEM_LISTS:
            for it in out.get(lst) or []:
                for k in keys:
                    hit |= it.pop(k, None) is not None
        return hit
    return step


def _drop_keys(*keys: str) -> Callable[[dict], bool]:
    def step(out: dict) -> bool:
        return any([out.pop(k, None) is not None for k in keys])
    return step


def _shorten_list(key: str, n: int) -> Callable[[dict], bool]:
    """Keeps the first n: the label in trimmed.dropped says so ('preview beyond 1'), since the
    block itself stays in the output."""
    def step(out: dict) -> bool:
        v = out.get(key)
        if isinstance(v, list) and len(v) > n:
            out[key] = v[:n]
            return True
        return False
    return step


def _drop_tail_item(out: dict) -> bool:
    """One strategy off the longest list (next_tier first on ties); each list keeps one."""
    lists = [k for k in reversed(_ITEM_LISTS) if len(out.get(k) or []) > 1]
    if not lists:
        return False
    k = max(lists, key=lambda x: len(out[x]))
    out[k].pop()
    return True


def _ttk_generic_caveats(out: dict) -> bool:
    """The fixed TTK caveats go first (they are in the tool docs); the boss's own life_notes stay."""
    t = out.get("time_to_kill")
    if not isinstance(t, dict) or not t.get("caveats"):
        return False
    kept = [c for c in t["caveats"] if c not in fight.CAVEATS[1:]]
    if len(kept) == len(t["caveats"]):
        return False
    t["caveats"] = kept
    return True


def _one_shot_detail(out: dict) -> bool:
    """one_shot keeps its answer; the per-hit lists go (the answer names the largest)."""
    o = out.get("one_shot")
    return isinstance(o, dict) and any([o.pop(k, None) is not None for k in ("avoidable_hits", "unquantified_damage")])


_FIT_STEPS: tuple[tuple[str, Callable[[dict], bool]], ...] = (
    ("detail fields", _drop_item_keys(_DETAIL_KEYS)),
    ("returns/unchecked", _drop_item_keys(("returns", "unchecked"))),
    ("excluded_closed_league", _drop_keys("excluded_closed_league")),
    ("entry_costs beyond 3", _shorten_list("entry_costs", 3)),
    ("preview beyond 1", _shorten_list("preview", 1)),
    ("patch_caveats beyond 3", _shorten_list("patch_caveats", 3)),
    ("tips beyond 1", _shorten_list("tips", 1)),
    ("other_matches", _drop_keys("other_matches")),
    ("unchecked_conditions beyond 2", _shorten_list("unchecked_conditions", 2)),
    ("dangerous_mechanics beyond 4", _shorten_list("dangerous_mechanics", 4)),
    ("threshold_source", _drop_item_keys(("threshold_source",))),
    ("clear verdicts (map_clear has them)", _drop_item_keys(("clear",))),
    ("time_to_kill generic caveats", _ttk_generic_caveats),
    ("one_shot detail", _one_shot_detail),
    ("next_stage_bar", _drop_keys("next_stage_bar")),
)


def fit(out: dict, budget: int = OUTPUT_BUDGET) -> dict:
    """Trim a result to `budget` characters: detail fields first, then secondary blocks, then
    the lowest-ranked strategies. Says what was dropped (accumulated over repeated calls)."""
    if size(out) <= budget:
        return out
    # The note itself counts against the budget, so it is in place while trimming.
    trimmed = out.pop("trimmed", None) or {
        "dropped": [], "why": f"output capped at ~{budget} chars; ask with a smaller limit or "
                              "without detail for the dropped fields"}
    out["trimmed"] = trimmed
    dropped = trimmed["dropped"]
    for label, step in _FIT_STEPS:
        if size(out) <= budget:
            break
        if step(out) and label not in dropped:
            dropped.append(label)
    n = 0
    while size(out) > budget and _drop_tail_item(out):
        n += 1
        if n == 1:
            dropped.append("")
        dropped[-1] = f"{n} lower-ranked strategies"
        if out.get("entry_costs"):
            shown = {x["id"] for k in _ITEM_LISTS for x in out.get(k) or []}
            out["entry_costs"] = [c for c in out["entry_costs"] if c["for"] in shown]
    return out


# --- patch / league filtering -------------------------------------------------------------------

def _launched(entry_patch: str, today: date) -> bool:
    from poe2mcp.patch import RELEASES

    d = RELEASES.get(major_minor(entry_patch))
    return d is None or date.fromisoformat(d) <= today


def is_preview(e: Entry, patch: PatchInfo, today: date) -> bool:
    """Pre-release information: for a patch newer than the target, for a patch that has not
    launched yet, or unverified entries tagged pre-release. Never offered as 'ready'."""
    if patch_relation(e.patch, patch.patch) == "newer" or not _launched(e.patch, today):
        return True
    return e.is_pre_release and e.confidence == "unverified"


def closed_league(e: Entry, patch: PatchInfo, catalog: Catalog, today: date) -> str | None:
    """Why a league-only mechanic cannot be played (None = it can). League mechanics do not
    carry over to another patch, and end on the date the league-end entry gives. An explicit
    patch= request for that patch still shows them (flagged)."""
    if not e.is_league_only:
        return None
    mm = major_minor(e.patch)
    if mm != patch.patch:
        return f"{mm} league mechanic; target patch is {patch.patch}"
    if patch.requested:
        return None
    end = catalog.league_end.get(mm)
    if end and date.fromisoformat(end) <= today:
        return f"{mm} leagues ended {end}"
    return None


def unplayable(catalog: Catalog, patch: PatchInfo, today: date | None = None) -> set[str]:
    """Strategy ids that are previews or closed leagues on the target patch: kept out of the
    stage bars too, so a bar never rests on a farm the advice itself excludes."""
    today = today or date.today()
    return {e.id for e in catalog.strategies
            if is_preview(e, patch, today) or closed_league(e, patch, catalog, today)}


def _caveat_view(e: Entry) -> dict:
    return {"id": e.id, "title": _cut(e.title, 100), "patch": e.patch, "confidence": e.confidence,
            "url": e.url}


def _caveats(entries: list[Entry], patch: PatchInfo, tags: set[str] | None = None) -> list[dict]:
    """Rule changes of the target patch (city tablets, Atlas points, interludes...), best
    confidence first; shown so 0.5-era advice is read with them in mind."""
    sel = [e for e in entries if major_minor(e.patch) == patch.patch and (tags is None or tags & set(e.tags))]
    sel.sort(key=lambda e: -CONF_RANK.get(e.confidence, 0))
    return [_caveat_view(e) for e in sel[:CAVEAT_LIMIT]]


def _wants_caveats(patch: PatchInfo, older_shown: bool = False) -> bool:
    """Rule-change caveats of the target patch: around a launch, on request, and for as long as
    the advice shown was written for an older patch (A16-5: they vanished 14 days after 1.0
    launched while 26 of 28 strategies were still 0.5 content)."""
    return patch.requested or patch.league_start or patch.pre_release or older_shown


# --- boss gates: strategies that need a pinnacle kill ------------------------------------------

# One-word boss names too generic to mean the boss in free text ("vessel", "the king").
_GENERIC_NAME_WORDS = {"king", "queen", "vessel", "raven", "temporal", "divinity", "ash", "sim", "simu"}
_KILL_RE = re.compile(r"\b(?:re-?)?kill\w*|\bdefeat\w*|\bbeat\b|\bslay\w*", re.I)
_ANY_PINNACLE_RE = re.compile(r"\b(?:kill\w*|defeat\w*|beat)\b[^.;>]{0,30}\bpinnacles?\b|\bpinnacle[- ]level\b", re.I)


def _gate_names(catalog: Catalog) -> list[tuple[str, Entry]]:
    """(name, boss) for pinnacle bosses, longest name first, generic aliases left out."""
    out = []
    for b in catalog.bosses:
        if b.tier != "pinnacle":
            continue
        for n in boss_names(b):
            words = n.removeprefix("the ").split()
            if not words or {"boss", "bosses"} & set(words) or any(w.isdigit() for w in words):
                continue
            if len(words) == 1 and (len(words[0]) < 5 or words[0] in _GENERIC_NAME_WORDS):
                continue
            out.append((n, b))
    out.sort(key=lambda x: -len(x[0]))
    return out


def _named(text: str, names: list[tuple[str, Entry]]) -> list[Entry]:
    found: list[Entry] = []
    low = " " + " ".join(re.findall(r"[\w']+", text.lower().replace("ё", "е"))) + " "
    for n, b in names:
        if f" {n} " in low:
            low = low.replace(f" {n} ", " | ")
            if b not in found:
                found.append(b)
    return found


def gate_bosses(catalog: Catalog, e: Entry, names: list[tuple[str, Entry]] | None = None) -> list[Entry]:
    """Pinnacle bosses a strategy depends on: named in requirements.other, or named after a
    kill verb in the loop ('re-kill Arbiter'; 'Tangmazu key' is loot, not a kill). A generic
    'kill pinnacles' / 'pinnacle-level' with no name gates on the easiest pinnacle with numbers."""
    names = names if names is not None else _gate_names(catalog)
    found = _named(" . ".join(e.requirements.other), names)
    clauses = re.split(r"->|[;.,]", str(e.get("loop") or ""))
    for i, clause in enumerate(clauses):
        k = _KILL_RE.search(clause)
        if k:
            text = clause[k.end():]
        elif i + 1 < len(clauses) and _KILL_RE.match(clauses[i + 1].strip()):
            text = clause                     # "path to Atziri -> kill"
        else:
            continue
        found += [b for b in _named(text, names) if b not in found]
    if not found and _ANY_PINNACLE_RE.search(" . ".join(e.requirements.other)):
        pins = [b for b in catalog.bosses if b.tier == "pinnacle" and b.requirements.min_dps]
        if pins:
            found.append(min(pins, key=lambda b: b.requirements.min_dps))
    return found


def _short_boss(b: Entry) -> str:
    return re.sub(r"\s*\([^)]*\)", "", b.title).split(",")[0].strip()


# --- pinnacle/uber bosses with no published DPS / pool bar ---------------------------------------

_BAR_TIERS = ("pinnacle", "uber")
NO_THRESHOLD = "unknown (no published threshold)"


def missing_bars(e: Entry) -> list[str]:
    """Bars ('dps', 'pool') a boss has no curated number for, at any tier. Resists alone say
    nothing about killing Atziri at 39k DPS or Count Geonor at level 3, so such a boss is never
    judged ready (pinnacle/uber: peer bar; others: level-scaled floors, see fight.floor_checks)."""
    r = e.requirements
    out = [] if r.min_dps else ["dps"]
    if not (r.min_ehp or r.min_life or r.min_es):
        out.append("pool")
    return out


def peer_bar(catalog: Catalog, e: Entry, missing: list[str]) -> tuple[Requirements | None, dict]:
    """HEURISTIC stand-in for the missing bars: the median of the curated bars of the other
    bosses of the same tier (same patch when there are any; an uber boss with no uber peers
    falls back to the pinnacles, a floor for it). Not this boss's number: labelled as such."""
    peers: list[Entry] = []
    tier = e.tier
    for tier in ([e.tier] if e.tier == "pinnacle" else [e.tier, "pinnacle"]):
        peers = [b for b in catalog.bosses if b.tier == tier and b.id != e.id and not missing_bars(b)]
        same = [b for b in peers if major_minor(b.patch) == major_minor(e.patch)]
        peers = same or peers
        if peers:
            break
    if not peers:
        return None, {}

    def med(attr: str) -> float | None:
        xs = [getattr(b.requirements, attr) for b in peers if getattr(b.requirements, attr)]
        return float(statistics.median(xs)) if xs else None

    kw: dict = {}
    if "dps" in missing:
        kw["min_dps"] = med("min_dps")
    if "pool" in missing:
        kw.update(min_life=med("min_life"), min_es=med("min_es"))
        if not (kw["min_life"] or kw["min_es"]):
            kw["min_ehp"] = med("min_ehp")
    req = Requirements(**kw)
    basis = (f"HEURISTIC, not this boss's number: median of {len(peers)} other {tier} bosses' curated "
             f"bars (patch {major_minor(peers[0].patch)})")
    return (req if req.has_numbers else None), {"basis": basis, "peers": [b.id for b in peers]}


def judge_boss(catalog: Catalog, e: Entry, stats: st.BuildStats,
               active: str | None, hc: bool = False) -> tuple[Scored, dict | None]:
    """(score, heuristic block). A boss without a DPS or pool bar is never ready.
    Pinnacle/uber: a ready-looking verdict (only resists were checked) becomes 'unknown', and the
    heuristic block compares the build with the median bar of its peers (verdict_with_peer_bar).
    Other tiers (campaign, citadel, map bosses): judged on level-scaled floors (fight.floor_checks);
    failing them gives stretch/not_ready, passing them 'unknown' (still no curated bar)."""
    s = score_entry(e, stats, active=active, hc=hc)
    missing = missing_bars(e)
    if not missing:
        return s, None
    if e.tier not in _BAR_TIERS:
        floor, info = fight.floor_checks(e, stats, hc)
        checks = s.checks + floor
        v = overall_verdict(checks)
        heur = {"missing_bars": missing, "kind": "floor", **info, "verdict_with_floor": v}
        return dataclasses.replace(s, checks=checks, verdict="unknown" if is_ready(v) else v), heur
    req, basis = peer_bar(catalog, e, missing)
    extra = check_requirements(req, stats, hc) if req else []
    heur = {"missing_bars": missing, **basis}
    if req:
        # Hardcore: the bar shown is the one the checks used (x1.5 pool), not the softcore one (CR6-7).
        heur["bar"] = (hardcore_requirements(req) if hc else req).as_dict()
        if hc:
            heur["bar"]["hardcore"] = f"pool bars x{HC_POOL_MARGIN:g} (softcore median x{HC_POOL_MARGIN:g})"
        heur["checks"] = [c.text() for c in extra]
        heur["verdict_with_peer_bar"] = overall_verdict(s.checks + extra)
        heur["dist"] = distance(s.checks + extra)
        heur["_checks"] = s.checks + extra
    if is_ready(s.verdict):
        s = dataclasses.replace(s, verdict="unknown")
    elif hc and heur.get("verdict_with_peer_bar") == "not_ready" and s.verdict == "stretch":
        # Hardcore: the stricter of the two at top level (R4-S11: Bodach 'stretch' at x0.30 DPS).
        s = dataclasses.replace(s, verdict="not_ready")
    return s, heur


def boss_gates(catalog: Catalog, stats: st.BuildStats, active: str | None,
               hc: bool = False) -> dict[str, list[Check]]:
    """Per strategy id: one check per pinnacle kill it needs, judged like boss_readiness would.
    Atlas rush needs Arbiter of Ash + Divinity (~1M DPS): not 'almost ready' at 39k DPS. A boss
    with no published bar (Atziri) is unknown, which still keeps the strategy out of farm_now; it
    fails outright when the build misses even the median bar of the other pinnacles."""
    out: dict[str, list[Check]] = {}
    cache: dict[str, tuple[Scored, dict | None]] = {}
    names = _gate_names(catalog)
    for e in catalog.strategies:
        checks = []
        for b in gate_bosses(catalog, e, names):
            if b.id not in cache:
                cache[b.id] = judge_boss(catalog, b, stats, active, hc)
            s, heur = cache[b.id]
            v, shown, dist = s.verdict, s.verdict, distance(s.checks)
            if heur:
                shown = NO_THRESHOLD
                hv = heur.get("verdict_with_peer_bar")
                if hv in ("stretch", "not_ready"):
                    v, dist = hv, heur["dist"]
                    shown += f"; vs median of other pinnacles (heuristic): {hv}"
            status = "unknown" if v == "unknown" else "pass" if is_ready(v) else "fail"
            checks.append(Check("boss_gate", status, None, None, None, v == "stretch",
                                f"{_short_boss(b)} kill, boss_readiness '{b.id}' = {shown}",
                                dist=dist, blocking=True))
        if checks:
            out[e.id] = checks
    return out


# --- floors for strategies whose source states no DPS / pool threshold (R4-S13) ------------------
#
# Like a boss with no curated bar (fight.floor_checks), a strategy with no DPS or life+ES number is
# not 'ready' on resists alone for a 3k-DPS build: it is checked against ADVISOR HEURISTIC floors
# for its stage - a fraction of the stage's median DPS bar and the level-scaled life+ES floor at
# the stage's lowest area level. Only failed floors are added; stats not given are not checked.

STRATEGY_DPS_FLOOR_RATIO = 0.1
# Lowest area level of a stage's maps (waystone tier N ~ area level 64+N): T1 65, T11 75, T16 80.
STAGE_AREA_LEVEL = {"early_endgame": 65, "mid_endgame": 75, "late_endgame": 80, "pinnacle": 82}


def strategy_floors(catalog: Catalog, stats: st.BuildStats, skip: set[str] | frozenset = frozenset(),
                    hc: bool = False) -> dict[str, list[Check]]:
    """Per strategy id with no DPS and/or no pool threshold: the floor checks it fails (dps_floor,
    pool_floor)."""
    dps_bars: dict[str, tuple[float | None, str | None]] = {}

    def dps_bar(stage: str) -> tuple[float | None, str | None]:
        # The stage's median DPS bar, else the next stage that states one (early_endgame has none).
        if stage not in dps_bars:
            dps_bars[stage] = (None, None)
            for s in STAGES[STAGE_RANK[stage]:]:
                b = gaps.stage_bar(catalog, s, skip)
                if b and b["requirements"].min_dps:
                    dps_bars[stage] = (b["requirements"].min_dps, s)
                    break
        return dps_bars[stage]

    have_dps = stats.get("dps")
    have_pool, _ = pool(stats)
    out: dict[str, list[Check]] = {}
    for e in catalog.strategies:
        if e.stage not in STAGE_AREA_LEVEL:
            continue
        r, checks = e.requirements, []
        if not r.min_dps and have_dps is not None:
            bar, src = dps_bar(e.stage)
            if bar:
                need = bar * STRATEGY_DPS_FLOOR_RATIO
                ratio = have_dps / need
                ok = ratio >= 1 and not stats.get("dps_inflated")
                checks.append(Check("dps_floor", "pass" if ok else "fail", have_dps, need, ratio,
                                    ratio >= NEAR_DPS_RATIO,
                                    f"{st.fmt(have_dps)} vs {st.fmt(need)} (no DPS in source; heuristic floor "
                                    f"{STRATEGY_DPS_FLOOR_RATIO:.0%} of {src} median {st.fmt(bar)})"
                                    + (", optimistic PoB config: not counted as passed"
                                       if ratio >= 1 and stats.get("dps_inflated") else "")))
        if not (r.min_ehp or r.min_life or r.min_es) and have_pool is not None:
            lvl = STAGE_AREA_LEVEL[e.stage]
            need = fight.pool_floor(lvl) * (HC_POOL_MARGIN if hc else 1.0)
            ratio = have_pool / need
            checks.append(Check("pool_floor", "pass" if ratio >= 1 else "fail", have_pool, need, ratio,
                                ratio >= NEAR_EHP_RATIO,
                                f"life+ES {st.fmt(have_pool)} vs {st.fmt(need)} (no pool in source; heuristic "
                                f"level-{lvl} floor" + (f" x{HC_POOL_MARGIN:g} hardcore)" if hc else ")")))
        # Only failing floors are added: a passing one says nothing the source did not (and would
        # count as evidence in the ranking).
        checks = [c for c in checks if c.status == "fail"]
        if checks:
            out[e.id] = checks
    return out


# --- item views --------------------------------------------------------------------------------

def _check_line(c: Check) -> str:
    """Passes and quick fixes in a word (the numbers are in build / quick_fixes); fails in full."""
    if c.status == "pass":
        return f"{c.name} ok"
    if c.quick_fix:
        return f"{c.name}: quick fix ({c.points_missing:.0f} pts)"
    return c.text()


def _ts_view(ts: dict) -> dict:
    out = {"note": _cut(ts["note"], 110), "url": ts["url"]}
    if ts.get("url_is_named_source") is False:
        # The note names a site the entry does not link (e.g. 'timesaver'): the url is another
        # source of the entry, not where the numbers were read.
        out["url_is_named_source"] = False
    return out


def _item_view(s: Scored, detail: bool = False, returns: bool = False) -> dict:
    e = s.entry
    out = {"id": e.id, "title": _cut(e.title, 90), "stage": e.stage, "verdict": s.verdict,
           "checks": [_check_line(c) for c in s.checks] or ["no numeric requirement in source"],
           "investment": e.investment, "patch": e.patch, "confidence": e.confidence, "url": e.url}
    ts = e.threshold_source()
    if ts:
        out["threshold_source"] = _ts_view(ts)
    flags = [f for f in s.flags if f != "no numeric requirements in source"]
    if flags:
        out["flags"] = flags
    unchecked = [o for o in e.requirements.other if o != (ts or {}).get("note")]
    if unchecked:
        out["unchecked"] = _cut(unchecked[0], 110)
    if (returns or detail) and e.get("returns"):
        out["returns"] = _cut(e.get("returns"), 140)
    if detail:
        for k in _DETAIL_KEYS:
            if e.get(k):
                out[k] = _cut(e.get(k), 240)
    return out


def _preview_view(s: Scored) -> dict:
    e = s.entry
    return {"id": e.id, "title": _cut(e.title, 90), "stage": e.stage, "patch": e.patch,
            "confidence": e.confidence, "summary": _cut(e.summary, 120), "url": e.url}


def _allocate(buckets: list[list], limit: int) -> list[list]:
    """`limit` items in total, taken round-robin so every non-empty bucket is represented."""
    taken = [0] * len(buckets)
    while sum(taken) < limit:
        moved = False
        for i, b in enumerate(buckets):
            if taken[i] < len(b) and sum(taken) < limit:
                taken[i] += 1
                moved = True
        if not moved:
            break
    return [b[:n] for b, n in zip(buckets, taken)]


def _improve(items: list[Scored], stats: st.BuildStats, bar: dict | None,
             max_lines: int = 6, hc: bool = False) -> tuple[list[dict], list[str]]:
    """(improve, quick_fixes): one line per distinct deficit across the shown strategies, with
    the strategies it unlocks; resist gaps of a few points are quick fixes, listed apart."""
    groups: dict[tuple, dict] = {}
    quick: list[str] = []
    for s in items:
        for d in gaps.deficits(s.checks, stats):
            if d.get("status") == "unknown":
                continue
            if d.get("quick_fix"):
                quick.append(d["action"])
                continue
            key = (d["stat"], d.get("need") if d.get("need") is not None else d["action"])
            g = groups.setdefault(key, {"stat": d["stat"], "action": d["action"], "unlocks": []})
            if len(g["unlocks"]) < 4:
                g["unlocks"].append(s.entry.id)
    out = list(groups.values())
    seen = {g["stat"] for g in out}
    if bar:
        _, _, bar_defs = gaps.bar_gaps(bar, stats, hc)
        for d in bar_defs:
            if d.get("quick_fix"):
                quick.append(d["action"])
            elif d["stat"] not in seen and d.get("status") != "unknown":
                out.append({"stat": d["stat"], "action": d["action"], "unlocks": [f"{bar['stage']} bar"]})
    return out[:max_lines], list(dict.fromkeys(quick))


# --- farm_advice -------------------------------------------------------------------------------

_TRADE_BUY_RE = re.compile(r"\bbuy\w*\b|\bpurchas\w*|\btrade\s+for\b", re.I)
_TRADE_ALT_RE = re.compile(r"\b(?:farm|craft|drop)\w*\s+or\s+buy\b|\bbuy\w*\s+or\s+(?:farm|craft)", re.I)
_TRADE_SELL_RE = re.compile(r"\bsell\w*\b|\bbulk-sell\b|\bcurrency exchange\b|\btrade\b", re.I)
SSF_NOTE = ("ssf: trade-dependent advice is left out: strategies whose loop/entry needs buying are excluded, "
            "returns (trade value in divines) are not shown, entry items are not priced; selling steps "
            "are flagged (in SSF the loot is only worth what you use)")
HC_NOTES = (f"hardcore: defence bars x{HC_POOL_MARGIN:g} and resist gaps are never a quick fix (advisor "
            "heuristic margins); one death ends the character in the HC league",
            "hardcore: 'stretch' means not yet - do not attempt; check boss_readiness(hardcore=true) for every "
            "boss a strategy kills")


# Explicit trade markers: a buy that names the market is trade whatever the context.
_TRADE_MARKER_RE = re.compile(r"\b(?:trade|traded|trading|market|players?|currency exchange|exchange|"
                              r"poe\.ninja|merchant tab|whispers?)\b", re.I)
# In-game shops: buying with Tribute at a Ritual altar, gold at a vendor, favours... is not trade
# (CR6-5: 'Run all altars -> buy/defer omens -> spend all Tribute' is the SSF Ritual loop).
_INGAME_BUY_RE = re.compile(r"\b(?:tribute|altars?|ritual|vendors?|gold|favou?rs?|reroll\w*|kalguur\w*|"
                            r"gwennen|tujen|dannig|rog|npc)\b", re.I)
_CLAUSE_SPLIT = re.compile(r"->|[;.\n]")


def trade_need(e: Entry) -> str | None:
    """'buy' when the strategy's loop/entry/setup needs buying from other players: a buy clause
    with an explicit trade marker, or a plain 'buy X' with no in-game shop (altar/Tribute,
    vendor/gold, NPC) in it or the clauses next to it, and no farm/craft alternative named.
    'sell' when its value is realised by selling, else None."""
    text = " ".join(str(e.get(k) or "") for k in ("loop", "entry", "atlas_setup"))
    clauses = [c for c in _CLAUSE_SPLIT.split(text) if c.strip()]
    for i, c in enumerate(clauses):
        if not _TRADE_BUY_RE.search(c) or _TRADE_ALT_RE.search(c):
            continue
        near = " ".join(clauses[max(0, i - 1):i + 2])
        if _TRADE_MARKER_RE.search(c) or not _INGAME_BUY_RE.search(near):
            return "buy"
    if _TRADE_SELL_RE.search(text):
        return "sell"
    return None


def _mode_flags(playstyle: str | None, hardcore: bool, ssf: bool) -> tuple[str | None, bool, bool, str | None]:
    """(playstyle, hardcore, ssf, note): 'hardcore ssf' typed as a playstyle sets the flags; any
    other unknown playstyle is reported instead of silently ignored."""
    if not playstyle or playstyle in st.PLAYSTYLES:
        return playstyle, hardcore, ssf, None
    low = playstyle.lower()
    said_hc = bool(re.search(r"\bhc\b|hardcore|хардкор", low))
    said_ssf = bool(re.search(r"\bssf\b|self[- ]?found|ссф", low))
    hc, sf = hardcore or said_hc, ssf or said_ssf
    rest = next((p for p in st.PLAYSTYLES if p in low), None)
    note = None
    if not (said_hc or said_ssf or rest):
        note = (f"playstyle {playstyle!r} not recognised (valid: {', '.join(st.PLAYSTYLES)}); "
                "use hardcore=true / ssf=true for those modes")
    return rest, hc, sf, note


def main_skill_dps(pob: st.BuildStats, stats: st.BuildStats) -> tuple[st.BuildStats, dict | None]:
    """Farm checks judge the main skill's DPS from PoB's clear block - the number map_clear uses -
    not FullDPS, which adds every skill group together (a channelled Snipe next to Ice Shot).
    `pob`: the stats before dps_basis; `stats`: after it (its realistic/PoB ratio is kept).
    Unchanged when the clear block has no DPS of its own or the player typed a DPS."""
    c = pob.get("clear") or {}
    full, skill = pob.get("dps"), c.get("dps")
    if not (full and skill) or not str(c.get("basis") or "").startswith("PoB clear block")             or abs(skill - full) <= 0.01 * full:
        return stats, None
    k = (stats.get("dps") or full) / full
    out: st.BuildStats = {**stats, "dps": skill * k}  # type: ignore[typeddict-item]
    note = {"skill": c.get("skill"), "dps": round(skill * k), "pob_full_dps": round(full),
            "basis": c.get("dps_basis") or f"CombinedDPS of {c.get('skill') or 'the main skill'} alone",
            "why": "farm checks use the main skill's DPS (PoB clear block, the same basis as map_clear); "
                   "FullDPS adds every skill group together"}
    if abs(k - 1) > 1e-6:
        note["scaled"] = f"x{k:.2f} for PoB config defaults (see dps_basis)"
    return out, note


def farm_advice(catalog: Catalog, stats: st.BuildStats, patch: PatchInfo, info: dict | None = None, *,
                playstyle: str | None = None, atlas_progress: str | None = None,
                budget_divine: float | None = None, limit: int = 5, detail: bool = False,
                league_start: bool = False, today: date | None = None,
                hardcore: bool = False, ssf: bool = False) -> dict:
    """Strategies the build can farm now (ready / ready after a quick res fix), almost (stretch:
    close fails only), the next tier (not_ready at this/next stage, closest first), pre-release
    previews, rule-change caveats, and what to improve. `limit` counts strategies across the
    three lists together; detail expands the first DETAIL_ITEMS of them.
    A campaign character gets no map farms in farm_now / almost_ready (they need waystones and
    the Atlas): those are listed under next_tier. hardcore: stricter margins and warnings;
    ssf: no trade-dependent suggestions."""
    info = info or {"source": "user stats"}
    today = today or date.today()
    pob = stats
    stats, basis = st.dps_basis(stats)
    stats, skill_dps = main_skill_dps(pob, stats)
    playstyle, hardcore, ssf, play_note = _mode_flags(playstyle, hardcore, ssf)
    playstyle = playstyle if playstyle in st.PLAYSTYLES else stats.get("playstyle_hint")
    if budget_divine is None:
        budget_divine = stats.get("budget_divine")
    league_start = league_start or patch.league_start
    stage, ctx = _context(stats, info, atlas_progress, patch, league_start, basis)
    if skill_dps:
        ctx["dps_main_skill"] = skill_dps
    gates = boss_gates(catalog, stats, patch.patch, hardcore)
    for sid, floor in strategy_floors(catalog, stats, unplayable(catalog, patch, today), hardcore).items():
        gates[sid] = [*gates.get(sid, []), *floor]
    ranked = rank(catalog.strategies, stats, stage=stage, playstyle=playstyle, active=patch.patch, gates=gates,
                  hc=hardcore)
    cur = STAGE_RANK.get(stage) if stage else None
    campaign = stage == "campaign"

    def band(s: Scored, lo: int, hi: int) -> bool:
        return cur is None or s.entry.stage is None or cur + lo <= STAGE_RANK[s.entry.stage] <= cur + hi

    def reachable(s: Scored) -> bool:
        # Campaign: only campaign content can be farmed now; maps need waystones and the Atlas.
        return s.entry.stage == "campaign" if campaign else band(s, -1, 1)

    preview, closed, active, ssf_out = [], [], [], []
    for s in ranked:
        if is_preview(s.entry, patch, today):
            preview.append(s)
        elif (why := closed_league(s.entry, patch, catalog, today)):
            closed.append(s.entry.id)
        else:
            if s.entry.is_league_only:
                end = catalog.league_end.get(major_minor(s.entry.patch))
                s.flags.append("league-only mechanic" + (f"; that league ended {end}" if end else ""))
            need = trade_need(s.entry) if ssf else None
            if need == "buy":
                ssf_out.append(s.entry.id)
                continue
            if need == "sell":
                s.flags.append("ssf: the loop sells loot; in SSF its value is only what you use")
            active.append(s)

    def pref(s: Scored) -> tuple:
        # League start / stated budget: among equally good options prefer league-start tagged and
        # cheaper setups (qualitative investment only; no divine price per level is guessed).
        cheap = budget_divine is not None or league_start
        return (0 if league_start and "league-start" in s.entry.tags else 1,
                _INVESTMENT.get(s.entry.investment or "", 2) if cheap else 0)

    now = [s for s in active if is_ready(s.verdict) and reachable(s)]
    now.sort(key=lambda s: (-round(s.score, 1), *pref(s)))
    almost = [s for s in active if s.verdict == "stretch" and reachable(s)]
    almost.sort(key=lambda s: (distance(s.checks), *pref(s), -s.score))
    taken = {id(s) for s in now + almost}
    tier = [s for s in active if id(s) not in taken and band(s, 0, 1)
            and (s.verdict in ("not_ready", "unknown") or campaign)]
    tier.sort(key=lambda s: (distance(s.checks), STAGE_RANK.get(s.entry.stage or "", 9), -s.score))
    now, almost, tier = _allocate([now, almost, tier], limit)

    bar = gaps.stage_bar(catalog, next_stage(stage) if stage else None, unplayable(catalog, patch, today))
    improve, quick = _improve(now + almost + tier, stats, bar, hc=hardcore)
    n_detail = DETAIL_ITEMS if detail else 0
    views = [_item_view(s, detail=i < n_detail, returns=i < len(now) and not ssf)
             for i, s in enumerate(now + almost + tier)]
    if ssf:
        for v in views:
            v.pop("returns", None)
    out = {**ctx}
    if hardcore or ssf:
        out["mode"] = {"hardcore": hardcore, "ssf": ssf}
    if hardcore:
        out["hardcore_warnings"] = list(HC_NOTES)
    if quick:
        out["quick_fixes"] = quick
    out.update({
        "playstyle": playstyle, "budget_divine": budget_divine,
        "farm_now": views[:len(now)],
        "almost_ready": views[len(now):len(now) + len(almost)],
        "next_tier": views[len(now) + len(almost):],
        "improve": improve,
        "build_flags": _flag_lines(stats),
        "defence": gaps.defence_line(stats),
        "preview": [_preview_view(s) for s in preview[:PREVIEW_LIMIT]],
        "next_stage_bar": gaps.bar_view(bar, hc=hardcore),
        "notes": _notes(patch, catalog),
        "see_also": SEE_BUILD_GAPS})
    if play_note:
        out["notes"].append(play_note)
    if campaign:
        out["notes"].append("campaign stage: map farms need waystones and the Atlas (after the campaign), so "
                            "none is offered in farm_now/almost_ready; endgame farms are under next_tier.")
    if ssf:
        out["notes"].append(SSF_NOTE)
        if ssf_out:
            out["excluded_ssf"] = ssf_out[:6]
    shown = now + almost + tier
    if _wants_caveats(patch, any(s.patch_relation == "older" for s in shown)):
        cav = _caveats([e for e in catalog.changes if e.category == "farming"], patch)
        if cav:
            out["patch_caveats"] = cav
    if closed:
        out["excluded_closed_league"] = closed[:6]
    if any(s.verdict == "ready_after_quick_fix" for s in now):
        out["notes"].append("ready_after_quick_fix: ready once quick_fixes (a few res points) are done.")
    if not now:
        see = [x for x, items in (("almost_ready (close, fix the listed gaps)", almost),
                                  ("next_tier (bigger upgrades)", tier)) if items]
        out["notes"].append("No curated strategy is fully ready for these stats"
                            + (f": see {' and '.join(see)}." if see else
                               "; none is close either - see improve and build_gaps."))
    if not almost and not tier:
        out["notes"].append("Every curated strategy at this stage and above checks out: for harder "
                            "content use boss_readiness (pinnacle/uber bosses).")
    return fit({k: v for k, v in out.items()
                if v not in (None, []) or k in (*_ITEM_LISTS, "preview", "improve")})


# --- boss_readiness ----------------------------------------------------------------------------

_STOP = {"the", "boss", "bosses", "and", "босс", "боссы", "босса", "боссов"}
_TIER_RANK = {"pinnacle": 3, "uber": 2, "citadel": 1, "map_boss": 0}


def _tokens(s: str) -> set[str]:
    # \w keeps Cyrillic: Russian boss aliases ("Арбитр пепла") must be matchable. Digits stay:
    # "Act 5 boss" is not "Act 1 final boss".
    return {t for t in re.findall(r"\w+", s.lower().replace("ё", "е"))
            if (len(t) > 2 or t.isdigit()) and t not in _STOP}


def _norm(s: str) -> str:
    return " ".join(re.findall(r"[\w']+", s.lower().replace("ё", "е")))


def boss_names(e: Entry) -> set[str]:
    """Names a boss entry answers to: its title without the parenthetical, each comma/'and'
    part ('Xesht, We That Are One' -> 'xesht'), the part after a label colon ('Campaign
    killer: Count Geonor'), with and without a leading 'the', plus any `aliases` field."""
    title = re.sub(r"\([^)]*\)", " ", e.title)
    parts = [title] + ([title.split(":", 1)[1]] if ":" in title else [])
    names: set[str] = set()
    for p in parts:
        for piece in [p, *re.split(r",|\band\b", p)]:
            n = _norm(piece)
            if n:
                names |= {n, n.removeprefix("the ").strip()}
    for a in e.get("aliases") or []:
        names.add(_norm(str(a)))
    return names - {""}


def find_boss(catalog: Catalog, query: str) -> tuple[Entry | None, list[dict], bool]:
    """(best boss, alternatives, ambiguous). Exact id > exact name/alias > every query word in a
    name > every word in id/tags/name > partial overlap; ties go to the higher tier (pinnacle
    first), then confidence. 'Xesht' is the pinnacle, not 'Marshal of Xesht' in a map-boss entry."""
    q = query.strip().lower()
    qn, qt = _norm(q), _tokens(q)
    scored = []
    for e in catalog.bosses:
        names = boss_names(e)
        name_tokens = set().union(*(_tokens(n) for n in names)) if names else set()
        other = {t for t in _tokens(e.id) | {t for tag in e.tags for t in _tokens(tag)} if not t.isdigit()}
        if e.id in (q, f"boss-{q}", f"boss-{qn.replace(' ', '-')}"):
            level, frac = 5, 1.0
        elif qn and (qn in names or qn.removeprefix("the ").strip() in names):
            level, frac = 4, 1.0
        elif qt and qt <= name_tokens:
            level, frac = 3, 1.0
        elif qt and qt <= name_tokens | other:
            level, frac = 2, 1.0
        else:
            hit = len(qt & (name_tokens | other)) if qt else 0
            if not hit:
                continue
            level, frac = 1, hit / len(qt)
        scored.append(((level, frac, _TIER_RANK.get(e.tier or "", 0), CONF_RANK.get(e.confidence, 0)), e))
    if not scored:
        return None, [], False
    scored.sort(key=lambda x: x[0], reverse=True)
    best_key = scored[0][0]
    ambiguous = len(scored) > 1 and scored[1][0][:2] == best_key[:2] and best_key[0] < 5
    alts = [{"id": e.id, "title": _cut(e.title, 90), "tier": e.tier} for _, e in scored[1:4]]
    return scored[0][1], alts, ambiguous


def dps_config_line(stats: st.BuildStats, basis: dict | None, source: str) -> str:
    """Which config the DPS number was computed with, in one line (S7: 'DPS by boss' is only
    meaningful with enemyIsBoss etc. stated)."""
    dps = st.fmt(stats.get("dps"))
    if "PoB" not in source:
        return f"DPS {dps} as given by you (config unknown)"
    if basis and basis.get("pob_config"):
        cfg = ", ".join(f"{k}={v}" for k, v in basis["pob_config"].items())
        line = f"PoB DPS {st.fmt(basis.get('pob_dps'))} computed with config: {cfg}"
    else:
        line = (f"PoB DPS {dps}: no boss/enemy option set in the build's config (PoB defaults); "
                "set enemyIsBoss with build_set_config for a boss number")
    if basis and basis.get("dps_for_verdicts") is not None:
        line += f"; verdict uses {st.fmt(basis['dps_for_verdicts'])} (optimistic assumptions removed"
        if basis.get("dps_all_defaults") is not None:
            line += f"; all options at default: {st.fmt(basis['dps_all_defaults'])}"
        line += ")"
    if basis and basis.get("kept_as_set_by_you"):
        line += f"; kept as set by you (build_set_config): {', '.join(basis['kept_as_set_by_you'])}"
    return line


def _put_after(out: dict, anchor: str, keys: tuple[str, ...]) -> dict:
    """`keys` (those present) moved right after `anchor`, so they are read with it."""
    moved = {k: out.pop(k) for k in keys if k in out}
    res: dict = {}
    for k, v in out.items():
        res[k] = v
        if k == anchor:
            res.update(moved)
    return res


_NULL_TAIL = re.compile(r"[;,]?\s*\bnull\b\s*$", re.I)
_UNDOCUMENTED = re.compile(r"not documented|unverified|not verified|^\s*unknown\b", re.I)


def _floor_reason(e: Entry, s: Scored, heur: dict) -> str:
    tier = "campaign" if fight.is_campaign(e) else e.tier or "this"
    head = (f"no curated DPS / life+ES threshold for this {tier} boss, so it is never judged 'ready'; "
            "judged on the advisor's level-scaled floors (heuristic, see floor)")
    floor_names = {"level", "pool_floor", "ttk", "max_hit", "res_floor"}
    fails = [c.name for c in s.checks if c.status == "fail" and not c.quick_fix]
    unknown = [c.name for c in s.checks if c.status == "unknown" and c.name in floor_names]
    if fails:
        return f"{head}: {', '.join(dict.fromkeys(fails))} fail"
    if heur.get("verdict_with_floor") in ("ready", "ready_after_quick_fix"):
        return f"{head}: every floor passes, which is not a published bar - treat as unknown"
    if unknown:
        return f"{head}: not computable without {', '.join(unknown)} (give level, life/es, dps, max hit)"
    return f"{head}: no boss level known, nothing to compare"


def _fails(checks: list[Check]) -> list[str]:
    return [f"{c.name} ({c.detail})" for c in checks if c.status == "fail"]


def _unknowns(checks: list[Check]) -> list[str]:
    return list(dict.fromkeys(c.name for c in checks if c.status == "unknown"))


def _hc_go_line(s: Scored, heur: dict | None) -> str:
    """The HC go / no-go line. A boss with no curated bar can never be 'ready' (judge_boss), so
    for it the line says what CAN be met: the advisor floors (or the median bar of the other
    pinnacles) with HC margins, and which of them fail (CR6-1, R4-S11)."""
    if heur is None:
        if s.verdict == "ready":
            return "hardcore: verdict 'ready' with the HC margins - attempt; learn the mechanics below first"
        fails = _fails(s.checks)
        return (f"hardcore: verdict '{s.verdict}' - do not attempt yet"
                + (f"; fix first: {'; '.join(fails)}" if fails else "")
                + (f"; not checked: {', '.join(_unknowns(s.checks))}" if _unknowns(s.checks) else ""))
    if heur.get("kind") == "floor":
        what, v, checks = "the advisor's level-scaled floors (HC margins)", heur.get("verdict_with_floor"), s.checks
    elif heur.get("verdict_with_peer_bar"):
        what, v = "the median bar of the other pinnacles (HC margins)", heur["verdict_with_peer_bar"]
        checks = heur.get("_checks") or []
    else:
        return ("hardcore: no curated bar and no comparable one for this boss, so 'ready' is never given and "
                "nothing to meet can be named - learn the fight in softcore or from videos first")
    head = "hardcore: this boss has no curated bar, so 'ready' is never given (not a reason to wait for it)"
    if is_ready(v or ""):
        return (f"{head}; you meet {what} - you may attempt it: learn the mechanics first (softcore/videos), "
                "keep a portal and leave at the first unexpected big hit")
    fails, unknown = _fails(checks), _unknowns(checks)
    if fails:
        return f"{head}; do not attempt yet - failing ({what}): {'; '.join(fails)}"
    return (f"{head}; {what} not computable without: {', '.join(unknown) or 'stats'} - give them "
            "(level, life/es, dps, res; max hit via build_load) to get a go / no-go")


def _hc_boss_warnings(e: Entry, s: Scored, stats: st.BuildStats, out: dict, heur: dict | None = None
                      ) -> list[str]:
    w = [f"hardcore: one death ends the character in the HC league; margins used here are stricter "
         f"(defence x{HC_POOL_MARGIN:g}, no resist quick fixes, max hit >= 1.25x the curated hits)",
         _hc_go_line(s, heur)]
    mech = e.get("dangerous_mechanics") or []
    if not mech or any(_UNDOCUMENTED.search(str(m)) for m in mech):
        w.append("hardcore: this boss's mechanics are not (fully) documented in the curated data - learn the "
                 "fight in softcore or from videos first")
    ttk = out.get("time_to_kill") or {}
    hits = ttk.get("unavoidable_hits") or []
    if any(str(h.get("result", "")).startswith(("kills you", "survives with little")) for h in hits):
        w.append("hardcore: an unavoidable hit kills you or leaves little margin (see time_to_kill)")
    elif e.get("notable_hits") and not any(v for v in (stats.get("max_hit") or {}).values()):
        w.append("hardcore: max hit unknown - load the build in PoB (build_load) to compare it with the "
                 "boss's unavoidable hits before attempting")
    if (stats.get("res") or {}).get("chaos") is not None and (stats.get("res") or {})["chaos"] < 0 \
            and not stats.get("chaos_immune"):
        w.append("hardcore: negative chaos res is a common HC death cause - raise it before attempting")
    return w


def boss_readiness(catalog: Catalog, stats: st.BuildStats, patch: PatchInfo, boss: str,
                   info: dict | None = None, *, hardcore: bool = False, ssf: bool = False) -> dict:
    """hardcore: stricter margins (defence x HC_POOL_MARGIN, no quick fixes, floors at the boss's
    level) and explicit warnings. ssf: no trade-dependent suggestions (no buy route, no prices)."""
    info = info or {"source": "user stats"}
    e, alts, ambiguous = find_boss(catalog, boss)
    if e is None:
        return {"error": f"no curated boss matches {boss!r}",
                "known_bosses": [b.id for b in catalog.bosses]}
    stats, basis = st.dps_basis(stats, for_boss=True)
    _, ctx = _context(stats, info, None, patch, basis=basis)       # the config itself: dps_config
    s, heur = judge_boss(catalog, e, stats, patch.patch, hardcore)
    campaign = fight.is_campaign(e)
    flag_defs = gaps.flags(stats)
    if campaign:
        # Endgame chaos-res advice (~60%) is not a campaign priority (A25-8).
        flag_defs = [f for f in flag_defs if f["stat"] != "chaos_res"]
    defs = gaps.deficits(s.checks, stats) + flag_defs
    ts = e.threshold_source()
    d = gaps.defence(stats) or {}
    conds = [c for o in e.requirements.other[:4] if (c := _cut(_NULL_TAIL.sub("", o), 140))]
    boss_view = {"id": e.id, "title": e.title, "tier": e.tier, "patch": e.patch,
                 "confidence": e.confidence, "url": e.url}
    if campaign:
        boss_view["stage"] = "campaign"
    out = {**{k: ctx[k] for k in ("build", "stats_source", "missing_stats", "active_patch", "dps_basis")
              if k in ctx},
           "boss": boss_view,
           "verdict": s.verdict, "checks": [c.text() for c in s.checks],
           "dps_config": dps_config_line(stats, basis, info["source"]),
           "not_computed": NO_BOSS_NUMBERS,
           "threshold_source": ts,
           "defence": gaps.defence_line(stats),
           "max_hit": d.get("max_hit"),
           "unchecked_conditions": conds,
           "dangerous_mechanics": [_cut(m, 140) for m in (e.get("dangerous_mechanics") or [])[:6]],
           "entry": _cut(e.get("entry"), 240),
           "entry_items": [] if ssf else gaps.entry_items(e),
           "quick_fixes": _quick_fixes(defs),
           "missing": [{"stat": x["stat"], "action": x["action"]} for x in defs if not x.get("quick_fix")],
           "tips": gaps.tips(catalog, gaps.tip_kinds(defs), patch.patch, limit=2, stats=stats)}
    if s.flags:
        out["flags"] = s.flags
    if hardcore or ssf:
        out["mode"] = {"hardcore": hardcore, "ssf": ssf}
    if ssf and _TRADE_BUY_RE.search(str(e.get("entry") or "")):
        out["ssf_note"] = "ssf: the entry text names a bought item; only self-found entry items apply"
    ttk = fight.estimate(e, stats)
    if ttk:
        out["time_to_kill"] = ttk
        out = _put_after(out, "dps_config", ("time_to_kill",))
        if e.get("notable_hits"):
            out.pop("not_computed")
        else:
            out["not_computed"] = NO_BOSS_HITS
        if ttk["verdict"] == fight.TTK_TOO_SLOW and is_ready(s.verdict):
            out["flags"] = [*out.get("flags", []), f"passes the curated bars, but time_to_kill is "
                                                   f"~{ttk['ttk_seconds']:.0f} s of pure DPS uptime: not recommended"]
        dps_fail = next((c for c in s.checks if c.name == "dps" and c.status == "fail"), None)
        if dps_fail and ttk["verdict"] in [label for _, label in fight.TTK_BANDS]:
            # R4-S04: 'dps FAIL' next to TTK 'fast' read as a contradiction. The curated bar is the
            # stricter judgement (it allows for movement, phases and heals the uptime number leaves out).
            ttk["verdict"] = (f"below the curated DPS bar ({st.fmt(dps_fail.have)} vs {st.fmt(dps_fail.need)}): "
                              f"'{ttk['verdict']}' by pure uptime only - the bar decides the verdict")
    shot = fight.one_shot(e, stats)
    if shot:
        out["one_shot"] = shot
        out = _put_after(out, "time_to_kill" if "time_to_kill" in out else "dps_config", ("one_shot",))
    if heur and heur.get("kind") == "floor":
        out["verdict_reason"] = _floor_reason(e, s, heur)
        out["floor"] = {k: heur[k] for k in ("basis", "boss_level", "level_basis", "hardcore",
                                              "verdict_with_floor") if heur.get(k) is not None}
        out = _put_after(out, "verdict", ("verdict_reason", "floor"))
    elif heur:
        out["verdict_reason"] = (f"{NO_THRESHOLD}: the curated data has no {' / '.join(heur['missing_bars'])} "
                                 f"bar for this {e.tier} boss, so it is never judged ready on resists alone")
        if heur.get("bar"):
            out["vs_other_pinnacles"] = {k: heur[k] for k in ("basis", "bar", "checks", "verdict_with_peer_bar")}
        out = _put_after(out, "verdict", ("verdict_reason", "vs_other_pinnacles"))
    if hardcore:
        out["hardcore_warnings"] = _hc_boss_warnings(e, s, stats, out, heur)
        out = _put_after(out, "verdict", ("hardcore_warnings",))
    for k in ("error", "hint"):
        if k in ctx:
            out[k] = ctx[k]
    if alts:
        out["other_matches"] = alts
    if ambiguous:
        out["ambiguous"] = (f"{boss!r} matches several bosses equally; picked the highest tier "
                            f"({e.tier}). Pass an id from other_matches for another one.")
    return fit({k: v for k, v in out.items() if v not in (None, [])})


# --- progression_next --------------------------------------------------------------------------

def _prog_sort(e: Entry, active: str | None) -> tuple:
    rel = patch_relation(e.patch, active)
    return ({"current": 0, "any": 1, "older": 2, "unknown": 2, "newer": 3}[rel],
            -CONF_RANK.get(e.confidence, 0))


# Checklist claims only the official notes of the entry's patch can settle (R4-S01: the 1.0
# checklist said '-10% penalty per act (-60% endgame)' while the 1.0 notes publish no penalty
# values): (claim in the line, topic, how the official notes would state it).
_OFFICIAL_ONLY = (
    (re.compile(r"\bres\w*\b[^.;]{0,60}\bpenalt|\bpenalt\w*[^.;]{0,40}\bres", re.I), "resistance penalty",
     re.compile(r"resist\w*[^.\n]{0,60}penalt|penalt\w*[^.\n]{0,60}resist", re.I)),
)


@functools.lru_cache(maxsize=8)
def _official_notes(mm: str) -> str | None:
    """Text of the official (not mirrored, not pointer) patch notes of a major.minor, or None."""
    from poe2mcp.kb import patchnotes
    from poe2mcp.kb.model import version_matches

    d = patchnotes.raw_dir()
    texts = []
    for p in sorted(d.glob("*.md")) if d.exists() else []:
        meta = patchnotes.read_md(p)
        if not meta["unofficial"] and not meta["pointer"] and version_matches(meta["version"], mm):
            texts.append(meta["body"])
    return "\n".join(texts) or None


def _official_check(e: Entry, line: str) -> str:
    """The line, with a marker when it states a value the official notes of its patch do not
    (an unverified entry repeating an older patch's number): that value is unknown for the patch."""
    if e.confidence == "verified":
        return line
    mm = major_minor(e.patch)
    for claim, topic, official in _OFFICIAL_ONLY:
        if claim.search(line) and (notes := _official_notes(mm)) and not official.search(notes):
            return (f"{line} [UNVERIFIED for {mm}: the official {mm} patch notes give no {topic} values - "
                    f"unknown for {mm}; the numbers are from earlier patches]")
    return line


def _prog_view(e: Entry, patch: PatchInfo, checklist: int = 6, gear: bool = True,
               caveats: bool = True) -> dict:
    gt = e.get("gear_targets") if isinstance(e.get("gear_targets"), dict) else {}
    out = {"id": e.id, "title": _cut(e.title, 90), "stage": e.stage,
           "checklist": [_official_check(e, _cut(x, 140)) for x in (e.get("checklist") or [])[:checklist]],
           "patch": e.patch, "confidence": e.confidence, "url": e.url}
    if gear and gt:
        out["gear_targets"] = {k: _cut(v, 120) for k, v in gt.items() if v}
    rel = patch_relation(e.patch, patch.patch)
    if rel == "older":
        out["flag"] = (f"written for {e.patch}; target patch is {patch.patch}: verify against "
                       + ("patch_caveats" if caveats else f"patch_changes (patch {patch.patch})"))
    elif rel == "newer" or e.is_pre_release or (rel == "current" and patch.pre_release):
        out["flag"] = f"pre-release info for {e.patch} ({e.confidence})"
    return out


# Tags of patch changes that alter the route through the game (campaign, Atlas, endgame).
_ROUTE_TAGS = {"campaign", "interlude", "act5", "act6", "atlas-tree", "atlas-points",
               "endgame-start", "waystones", "70-nodes", "passive-tree"}


def progression_next(catalog: Catalog, stats: st.BuildStats, patch: PatchInfo, info: dict | None = None,
                     atlas_progress: str | None = None, league_start: bool = False,
                     today: date | None = None, *, hardcore: bool = False, ssf: bool = False) -> dict:
    """hardcore/ssf: gear_check uses the same margins as farm_advice / build_gaps."""
    info = info or {"source": "user stats"}
    stats, basis = st.dps_basis(stats)
    stage, ctx = _context(stats, info, atlas_progress, patch, league_start or patch.league_start, basis)
    if stage is None:
        return {**ctx, "error": "cannot tell the game stage: pass atlas_progress (e.g. 'T15', "
                                "'early_endgame'), level=N or league_start=true"}
    cur = sorted((e for e in catalog.progression if e.stage == stage), key=lambda e: _prog_sort(e, patch.patch))
    nstage = next_stage(stage)
    nxt = sorted((e for e in catalog.progression if e.stage == nstage), key=lambda e: _prog_sort(e, patch.patch))
    skip = unplayable(catalog, patch, today)
    gear: dict = {}
    quick: list[str] = []
    for key, stg in (("current_stage", stage), ("next_stage", nstage)):
        bar = gaps.stage_bar(catalog, stg, skip)
        if bar:
            v, _, defs = gaps.bar_gaps(bar, stats, hardcore)
            quick += _quick_fixes(defs)
            req = (hardcore_requirements(bar["requirements"]) if hardcore else bar["requirements"]).as_dict()
            if "resists_capped" in req:
                # A requirement, not a claim about the build (A25-10).
                req["requires_resists_capped"] = req.pop("resists_capped")
            gear[key] = {"stage": stg, "verdict": v, **req,
                         "missing": [d["action"] for d in defs if not d.get("quick_fix")]}
    shown = cur[:2] + nxt[:2]
    old = sum(1 for e in shown if patch_relation(e.patch, patch.patch) == "older")
    cav = None
    if _wants_caveats(patch, old > 0):
        route = [e for e in catalog.changes + catalog.progression if e.category in ("league", "progression")
                 or e.file.startswith("patch/")]
        cav = _caveats(route, patch, _ROUTE_TAGS) or None
    out = {**ctx}
    if quick:
        out["quick_fixes"] = list(dict.fromkeys(quick))
    out.update({"current": [_prog_view(e, patch, caveats=bool(cav)) for e in cur[:2]],
                "next_stage": nstage,
                "next": [_prog_view(e, patch, checklist=3, gear=False, caveats=bool(cav)) for e in nxt[:2]],
                "gear_check": gear,
                "gear_check_basis": "median of each stage's farm thresholds: a typical entry bar, not a target",
                "build_flags": _flag_lines(stats),
                "defence": gaps.defence_line(stats),
                "notes": [_NOTE],
                "see_also": SEE_BUILD_GAPS})
    _mode_block(out, hardcore, ssf)
    if cav:
        out["patch_caveats"] = cav
        if old:
            out["notes"].append(f"{old} checklist(s) above were written for an older patch than "
                                f"{patch.patch}; patch_caveats lists {patch.patch} changes to the route "
                                f"(confidence per item).")
    if not cur:
        out["note"] = f"no curated progression checklist for {stage}"
    return fit({k: v for k, v in out.items() if v not in (None, [])})


# --- build_gaps --------------------------------------------------------------------------------

HC_GAPS_NOTE = (f"hardcore: stage bars use the same margins as farm_advice/boss_readiness(hardcore=true): "
                f"life+ES bars x{HC_POOL_MARGIN:g}, resist gaps are never a quick fix")
SSF_GAPS_NOTE = ("ssf: fix the deficits from your own drops and crafts; for tested changes use "
                 "build_what_if_item / build_rank_passives, not trade")


def _mode_block(out: dict, hardcore: bool, ssf: bool, note_key: str = "notes") -> None:
    if hardcore or ssf:
        out["mode"] = {"hardcore": hardcore, "ssf": ssf}
        notes = out.setdefault(note_key, [])
        if hardcore:
            notes.append(HC_GAPS_NOTE)
        if ssf:
            notes.append(SSF_GAPS_NOTE)


def build_gaps(catalog: Catalog, stats: st.BuildStats, patch: PatchInfo, info: dict | None = None,
               atlas_progress: str | None = None, today: date | None = None, *,
               hardcore: bool = False, ssf: bool = False) -> dict:
    """Owner of the full defence block, stage-bar deficits and tips (the other tools point here).
    The DPS bar is the median of the build's own stage (and the next), labelled as such.
    hardcore/ssf: the same margins and trade rules as farm_advice (R4-S11: a 3500 pool passed
    build_gaps' 3000 bar while farm_advice(hardcore) asked for 4500)."""
    info = info or {"source": "user stats"}
    stats, basis = st.dps_basis(stats)
    stage, ctx = _context(stats, info, atlas_progress, patch, basis=basis)
    out = {**ctx}
    _mode_block(out, hardcore, ssf)
    d = gaps.defence(stats)
    if d:
        out["defence"] = d
    skip = unplayable(catalog, patch, today)
    quick: list[str] = []
    kinds: list[str] = []
    for key, stg in (("current_stage", stage), ("next_stage", next_stage(stage))):
        bar = gaps.stage_bar(catalog, stg, skip)
        if bar:
            v, _, defs = gaps.bar_gaps(bar, stats, hardcore)
            quick += _quick_fixes(defs)
            kinds += gaps.tip_kinds(defs)
            out[key] = {"bar": gaps.bar_view(bar, with_ids=True, hc=hardcore), "verdict": v,
                        "deficits": [x for x in defs if not x.get("quick_fix")]}
    if quick:
        out = {"quick_fixes": list(dict.fromkeys(quick)), **out}
    if stage is None:
        out["note"] = "stage unknown: deficits need atlas_progress or level"
    out["flags"] = gaps.flags(stats)
    kinds += gaps.tip_kinds(out["flags"])
    out["tips"] = gaps.tips(catalog, kinds, patch.patch, stats=stats)
    out["what_if"] = "to test a concrete fix use build_what_if_item / build_rank_passives (PoB)"
    return fit(out)
