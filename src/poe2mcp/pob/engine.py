"""Host API over the PoB worker: build storage, undo, compact results for tools.

The XML in STATE_DB is the source of truth for a build; the worker only caches whichever build
it loaded last (keyed by XML hash), so a worker restart or another build in between just costs
one reload. Mutations go through PoB itself (so the XML stays a valid PoB save), then the new
XML is stored and the previous one pushed onto a per-build undo stack.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import math
import re
import textwrap
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Literal

import httpx

from poe2mcp import config, db
from poe2mcp.http import CircuitOpen, HttpError, SourceDisabled, client
from poe2mcp.pob import codec, setup
from poe2mcp.pob.runtime import PobError, PobWorker

UNDO_DEPTH = 50
RANK_TIMEOUT_S = 600.0
# Default time budget of build_rank_supports inside PoB (the host timeout stays RANK_TIMEOUT_S).
RANK_SUPPORTS_BUDGET_S = 10.0
# build_rank_supports with a clear metric: swaps that cost the ranked skill more boss DPS than
# this (percent of its CombinedDPS) are not ranked but listed in over_dps_budget.
MAX_DPS_LOSS_PCT = 5.0
# build_rank_passives: time budget inside PoB (refund checks get half of it on top) and the
# farthest node considered; beyond ~10 points the candidate count explodes with no use.
RANK_PASSIVES_BUDGET_S = 12.0
RANK_MAX_DISTANCE = 10
# Gem levels PoB has data for (40, incl. item +levels) and PoB's own quality cap (SkillsTab: 23).
GEM_LEVEL_MAX = 40
GEM_QUALITY_MAX = 23
# An in-game item text is ~10-40 lines; far more is a paste error or a fabricated item.
ITEM_TEXT_MAX_CHARS = 10_000
ITEM_TEXT_MAX_LINES = 80
# config_assumptions: options whose reset to default moves FullDPS by at least this much.
ASSUMPTION_MIN_PCT = 10.0
ASSUMPTION_BUDGET_S = 8.0
# Results of deterministic PoB analyses keyed by (build XML hash, command, args).
ANALYSIS_CACHE_SIZE = 64

# Metrics accepted by the rank tools (PoB power stats of Modules/Data.lua powerStatList without
# the PoE1 ones, summary stats, and the minion damage stats; bridge.lua findPowerStat validates).
METRICS = (
    "FullDPS", "CombinedDPS", "TotalDPS", "TotalDotDPS", "FullDotDPS", "WithImpaleDPS", "AverageDamage",
    "AverageHit", "Speed", "HitChance", "CritChance", "CritMultiplier", "TotalDot", "BleedDPS", "IgniteDPS",
    "PoisonDPS", "BleedChance", "FreezeChance", "IgniteChance", "ShockChance",
    "Life", "LifeUnreserved", "LifeRegen", "LifeRegenRecovery", "LifeLeechRate", "EnergyShield",
    "EnergyShieldRecoveryCap", "EnergyShieldRegen", "EnergyShieldRegenRecovery", "EnergyShieldLeechRate",
    "Mana", "ManaUnreserved", "ManaRegen", "ManaRegenRecovery", "ManaLeechRate", "Spirit", "SpiritUnreserved",
    "TotalEHP", "SecondMinimalMaximumHitTaken", "PhysicalMaximumHitTaken", "FireMaximumHitTaken",
    "ColdMaximumHitTaken", "LightningMaximumHitTaken", "ChaosMaximumHitTaken", "PhysicalTakenHit",
    "FireTakenHit", "ColdTakenHit", "LightningTakenHit", "ChaosTakenHit",
    "FireResist", "ColdResist", "LightningResist", "ChaosResist", "Armour", "PhysicalDamageReduction",
    "Evasion", "EvadeChance", "DeflectionRating", "DeflectChance", "BlockChance", "EffectiveBlockChance",
    "EffectiveSpellBlockChance", "MeleeAvoidChance", "SpellAvoidChance", "ProjectileAvoidChance",
    "EffectiveMovementSpeedMod", "EffectiveLootRarityMod", "Str", "Dex", "Int", "TotalAttr",
    "MinionCombinedDPS", "MinionTotalDPS", "MinionLife", "MinionEnergyShield", "MinionTotalEHP",
    "MinionArmour", "MinionEvasion",
    # clear speed of the main skill (bridge CLEAR_STATS; ClearIndex = clear_index below)
    "AreaOfEffectRadius", "ProjectileCount", "ChainMax", "PierceCount", "ClearIndex",
)
CLEAR_METRICS = ("AreaOfEffectRadius", "ProjectileCount", "ChainMax", "PierceCount", "ClearIndex")
Metric = Literal[METRICS]
SupportMetric = Literal[("auto",) + METRICS]
SupportMode = Literal["auto", "add", "replace"]
SUPPORT_MODES = ("auto", "add", "replace")
# "Ascendancy" = any node of an ascendancy (the tree types those Normal/Notable).
NodeKind = Literal["Normal", "Notable", "Keystone", "Socket", "Ascendancy"]

_DDL = """
CREATE TABLE IF NOT EXISTS pob_builds (
    id TEXT PRIMARY KEY, name TEXT, origin TEXT, xml TEXT NOT NULL,
    pob_version TEXT, created REAL NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS pob_undo (
    build_id TEXT NOT NULL, seq INTEGER NOT NULL, xml TEXT NOT NULL, action TEXT, at REAL NOT NULL,
    PRIMARY KEY (build_id, seq));
CREATE TABLE IF NOT EXISTS pob_user_config (
    build_id TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, at REAL NOT NULL,
    PRIMARY KEY (build_id, key));
"""
# Attempts of a mutation whose stored build was changed by another process meanwhile.
MUTATE_ATTEMPTS = 3

# Summary keys shown to the model, in display order (PoB output names).
SUMMARY_KEYS = [
    "FullDPS", "CombinedDPS", "TotalDPS", "TotalDotDPS", "AverageHit", "Speed", "HitChance", "CritChance",
    "CritMultiplier", "Life", "LifeUnreserved", "EnergyShield", "Mana", "ManaUnreserved", "Spirit",
    "SpiritUnreserved", "TotalEHP", "PhysicalMaximumHitTaken", "FireMaximumHitTaken", "ColdMaximumHitTaken",
    "LightningMaximumHitTaken", "ChaosMaximumHitTaken", "FireResist", "FireResistOverCap", "ColdResist",
    "ColdResistOverCap", "LightningResist", "LightningResistOverCap", "ChaosResist", "ChaosResistOverCap",
    "Armour", "PhysicalDamageReduction", "Evasion", "EvadeChance", "DeflectionRating", "DeflectChance",
    "EffectiveBlockChance", "EffectiveSpellBlockChance", "EffectiveMovementSpeedMod",
    "Str", "ReqStr", "Dex", "ReqDex", "Int", "ReqInt",
]
ITEMS_HINT = "item mods: build_items(build_id, slot=...); with_text=true adds item_text for build_what_if_item"
# Supports PoB cannot price-gate: without max_price_divine, lineage gems above this are flagged.
EXPENSIVE_DIVINE = 1.0
# Deltas smaller than this (absolute) or relative to the base are noise from float math.
DELTA_ABS_EPS = 0.01
DELTA_REL_EPS = 1e-5


def _r(v: Any) -> Any:
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return v
    a = abs(v)
    if a >= 1000:
        return round(v)
    if a >= 10:
        return round(v, 1)
    return round(v, 3)


def compact_stats(stats: dict) -> dict:
    out = {k: _r(stats[k]) for k in SUMMARY_KEYS if k in stats and (stats[k] != 0 or k in (
        "FullDPS", "Life", "EnergyShield", "FireResist", "ColdResist", "LightningResist", "ChaosResist"))}
    if stats.get("Minion"):
        out["Minion"] = {k: _r(v) for k, v in stats["Minion"].items() if v}
    return out


def stat_deltas(base: dict, new: dict, keys: list[str] | None = None) -> dict:
    """{stat: {base, new, delta, pct}} for stats that changed beyond float noise."""
    out = {}
    for k in keys or sorted(set(base) | set(new)):
        b, n = base.get(k, 0), new.get(k, 0)
        if not isinstance(b, (int, float)) or not isinstance(n, (int, float)):
            continue
        d = n - b
        if abs(d) < DELTA_ABS_EPS or abs(d) < DELTA_REL_EPS * max(abs(b), abs(n)):
            continue
        out[k] = {"base": _r(b), "new": _r(n), "delta": _r(d),
                  "pct": round(d / b * 100, 2) if b else None}
    return out


# -- clear speed -------------------------------------------------------------------------------
# PoB distance units per metre: CalcOffence sets AreaOfEffectRadiusMetres = AreaOfEffectRadius / 10
# and CalcSections displays that value with an "m" suffix (also enemyDistance: 10 = 1 m).
POB_UNITS_PER_METRE = 10
# clear_index: one projectile segment (to its next target) clears a lane 1 m wide and 6 m long;
# pierce counts half a segment per pierce, capped at 5 (PoB's PierceCount 100 = all targets).
# Lanes are weighted by the damage they still carry (PoB's own mods: per-pierce/per-chain damage,
# the "less damage" of supports that add projectiles/chains/pierce), and the main skill's
# sub-effect stat sets (Ice Shot's Shards) add their coverage at their hit's share of the main
# hit. The same formula is bridge.lua clearIndex (ranking metric ClearIndex, its comment has the
# details): keep both in step. The bridge sends the weighted parts as Clear* stats.
CLEAR_LANE_M2 = 6.0
CLEAR_PIERCE_CAP = 5
CLEAR_FORMULA = ("clear_index (estimate, m²/s) = hits_per_s × (max(π·radius_m², projectiles × (1 + chain lanes + "
                 f"pierce lanes/2 + fork + split) × support damage × {CLEAR_LANE_M2:g} m² lane) + sub-effect "
                 "coverage × its damage share): ground the main skill covers per second, not kills — compare "
                 "avg_hit with monster life")
CLEAR_WEIGHT_NOTE = (f"lanes weighted by the damage they still carry (PoB's mods): pierce lanes = Σ damage after k "
                     f"pierces (k ≤ {CLEAR_PIERCE_CAP}, e.g. Pierce III 0.8+0.6+0.4+0.2+0), chain lanes the same per "
                     "chain, support damage = the 'less damage' of supports adding projectiles/chains/pierce "
                     "(Chain II ×0.5, Multishot II ×0.75)")
# Fields of `clear` that clear_changes reports (the "does it clear better" numbers).
CLEAR_CHANGE_KEYS = ("radius_m", "radius_secondary_m", "projectiles", "secondary_projectiles", "chains", "pierce",
                     "fork", "split", "hits_per_s", "movement_speed_pct", "clear_index")
# The clear block's dps is the main skill's own CombinedDPS; FullDPS above it by more than this
# (relative) is called out, since FullDPS adds other skills as if used at the same time.
CLEAR_FULL_DPS_GAP = 0.01


def units_to_metres(units: float | None) -> float | None:
    """PoB distance units (radius, enemyDistance) to metres."""
    return None if units is None else units / POB_UNITS_PER_METRE


def clear_index(hits_per_s: float | None, radius_m: float | None, projectiles: float | None = None,
                chains: float | None = None, pierce: float | None = None, fork: float | None = None,
                split: float | None = None, *, chain_lanes: float | None = None,
                pierce_lanes: float | None = None, lane_mult: float | None = None,
                secondary_m2: float | None = None) -> float | None:
    """Estimated ground covered per second (m²/s): hits_per_s × (max(π r², projectile coverage)
    + secondary_m2), projectile coverage = projectiles × (1 + chain_lanes + pierce_lanes/2 + fork
    + split) × lane_mult × 6 m². chain_lanes/pierce_lanes are the damage-weighted counts the
    bridge computes (default: the raw chains and min(pierce, 5)); lane_mult the supports' 'less
    damage' (default 1); secondary_m2 the sub-effect stat sets' weighted coverage per hit. A
    chaining skill without projectiles counts as one. None without hits or without area or
    projectile data (bridge.lua clearIndex gives 0 there)."""
    if not hits_per_s or hits_per_s <= 0:
        return None
    area = math.pi * radius_m ** 2 if radius_m is not None else 0.0
    proj = 0.0
    if (projectiles or 0) > 0 or (chains or 0) > 0:
        p = projectiles if (projectiles or 0) > 0 else 1
        cl = (chains or 0) if chain_lanes is None else chain_lanes
        pl = min(pierce or 0, CLEAR_PIERCE_CAP) if pierce_lanes is None else pierce_lanes
        proj = p * (1 + cl + pl / 2 + (fork or 0) + (split or 0)) * CLEAR_LANE_M2 * (1 if lane_mult is None else lane_mult)
    sec = secondary_m2 or 0.0
    if radius_m is None and proj == 0 and sec == 0:
        return None
    return hits_per_s * (max(area, proj) + sec)


def _secondary_projectiles(sets: list[dict] | None) -> float | None:
    """Projectiles of the sub-effect stat sets (Ice Shot's shards) per main hit; None without any."""
    n = sum(s.get("ProjectileCount") or 0 for s in sets or [])
    return n or None


def _clear_raw(stats: dict) -> dict:
    """Unrounded clear numbers of the main skill from a bridge stats dict (pickStats)."""
    g = stats.get
    hits = g("HitSpeed") if g("HitSpeed") is not None else g("Speed")
    r1 = units_to_metres(g("AreaOfEffectRadius"))
    r2 = units_to_metres(g("AreaOfEffectRadiusSecondary"))
    ems = g("EffectiveMovementSpeedMod")
    out = {
        "radius_m": r1, "radius_secondary_m": r2,
        "projectiles": g("ProjectileCount"), "secondary_projectiles": _secondary_projectiles(g("ClearSecondary")),
        "chains": g("ChainMax"), "pierce": g("PierceCount"),
        "fork": g("ForkCountMax"), "split": g("SplitCount"), "hits_per_s": hits,
        # attacks: PoB keeps AverageHit per weapon pass; the combined output has AverageDamage
        "avg_hit": g("AverageHit") if g("AverageHit") is not None else g("AverageDamage"), "dps": g("CombinedDPS"),
        "movement_speed_pct": (ems - 1) * 100 if ems is not None else None,
        "duration_s": g("Duration") or None, "cooldown_s": g("Cooldown") or None,
    }
    out["clear_index"] = clear_index(hits, r1 if r1 is not None else r2, out["projectiles"], out["chains"],
                                     out["pierce"], out["fork"], out["split"], chain_lanes=g("ClearChainLanes"),
                                     pierce_lanes=g("ClearPierceLanes"), lane_mult=g("ClearLaneMult"),
                                     secondary_m2=g("ClearSecondaryCoverage"))
    return out


def _count(v: float | None) -> int | float | None:
    """Projectile/chain/pierce counts: whole numbers as int, chance-based averages to 2 decimals."""
    if v is None:
        return None
    return int(v) if float(v).is_integer() else round(v, 2)


def _lane_weights(stats: dict) -> dict | None:
    """The damage weights the clear_index applied, only where they differ from the raw counts."""
    out: dict[str, Any] = {}
    m = stats.get("ClearLaneMult")
    if m is not None and m < 1 - 1e-6:
        out["support_damage"] = round(m, 3)
    for key, raw, cap in (("ClearPierceLanes", "PierceCount", CLEAR_PIERCE_CAP), ("ClearChainLanes", "ChainMax", None)):
        lanes, n = stats.get(key), stats.get(raw) or 0
        n = min(n, cap) if cap else n
        if lanes is not None and n and lanes < n - 1e-6:
            out[key.removeprefix("Clear").replace("Lanes", "_lanes").lower()] = round(lanes, 2)
    return out or None


def _dps_basis(stats: dict, skill: str, full_dps_parts: list[dict] | None) -> tuple[dict, str | None]:
    """Which damage number is which: the clear block's dps is the main skill's own CombinedDPS;
    FullDPS sums every skill in Full DPS as if used at the same time."""
    out: dict[str, Any] = {"dps_basis": f"CombinedDPS of {skill} alone (single target)"}
    combined, full = stats.get("CombinedDPS"), stats.get("FullDPS")
    if not full or combined is None or full <= combined * (1 + CLEAR_FULL_DPS_GAP):
        return out, None
    out["full_dps"] = _r(full)
    others = [p["name"] for p in full_dps_parts or [] if p.get("name") and p["name"] != skill.split(" (")[0]]
    with_ = f" (adds {', '.join(others[:3])})" if others else ""
    return out, (f"dps {_r(combined)} = {skill} alone; FullDPS {_r(full)}{with_} counts other skills as if used at "
                 "the same time: clearing and per-skill checks use dps, FullDPS is the build's total")


def clear_block(stats: dict, main_skill: dict | None = None, detail: bool = False,
                full_dps_parts: list[dict] | None = None) -> dict:
    """build_summary `clear`: how comfortably the main skill clears, from PoB's outputs."""
    raw = _clear_raw(stats)
    ms = main_skill or {}
    skill = ms.get("name") or ms.get("groupLabel") or "?"
    if ms.get("part"):
        skill = f"{skill} ({ms['part']})"

    def rnd(v: float | None, nd: int) -> float | None:
        return None if v is None else round(v, nd)

    basis, basis_note = _dps_basis(stats, skill, full_dps_parts)
    out: dict[str, Any] = {
        "skill": skill,
        "radius_m": rnd(raw["radius_m"], 2), "radius_secondary_m": rnd(raw["radius_secondary_m"], 2),
        **{k: _count(raw[k]) for k in ("projectiles", "secondary_projectiles", "chains", "pierce", "fork", "split")},
        "hits_per_s": rnd(raw["hits_per_s"], 2), "avg_hit": _r(raw["avg_hit"]), "dps": _r(raw["dps"]), **basis,
        "movement_speed_pct": rnd(raw["movement_speed_pct"], 1),
        "duration_s": rnd(raw["duration_s"], 2), "cooldown_s": rnd(raw["cooldown_s"], 2),
        "clear_index": rnd(raw["clear_index"], 1),
    }
    notes = [CLEAR_FORMULA]
    sec = stats.get("ClearSecondary") or []
    if sec:
        out["secondary"] = [{"part": s.get("label"), "projectiles": _count(s.get("ProjectileCount")),
                             "radius_m": rnd(units_to_metres(s.get("AreaOfEffectRadius")), 2),
                             "avg_hit": _r(s.get("AverageHit")), "damage_share": round(s.get("weight") or 0, 2)}
                            for s in sec[:3]]
        parts = ", ".join(f"{s.get('label')}: {_count(s.get('ProjectileCount')) or 0} projectiles at "
                          f"{round((s.get('weight') or 0) * 100):g}% of the main hit" for s in sec[:3])
        notes.append(f"sub-effects of each hit counted in clear_index ({parts}); one volley per main hit assumed")
    weights = _lane_weights(stats)
    if weights:
        out["lane_weights"] = weights
        notes.append(CLEAR_WEIGHT_NOTE)
    if basis_note:
        notes.append(basis_note)
    if ms.get("minion"):
        notes.append("the main skill summons minions: these are the summoning skill's own numbers, the "
                     "minions' clear is not modelled (see minion_dps)")
    if (raw["pierce"] or 0) >= 100:
        notes.append(f"pierce 100 = pierces every target (counted as {CLEAR_PIERCE_CAP} in clear_index)")
    if any(isinstance(out[k], float) for k in ("projectiles", "chains", "pierce", "fork", "split")):
        notes.append("fractional counts are chance-based averages")
    if out["clear_index"] is None and out["hits_per_s"]:
        notes.append("PoB gives this skill no area radius and no projectiles/chains: clear_index not estimated "
                     "(single-target hit or a skill PoB does not size)")
    if out["duration_s"]:
        notes.append("duration_s: the effect lasts and may keep hitting after the cast; clear_index counts only "
                     "hits_per_s")
    out["notes"] = notes
    if detail:
        out["radius_tertiary_m"] = rnd(units_to_metres(stats.get("AreaOfEffectRadiusTertiary")), 2)
        out["area_mod"] = stats.get("AreaOfEffectMod")
        out["radius_units"] = stats.get("AreaOfEffectRadius")
        out["units_note"] = f"PoB distance units: {POB_UNITS_PER_METRE} units = 1 metre"
    return out


def clear_alt_block(groups: list[dict], limit: int = 3) -> list[dict]:
    """build_summary `clear_alt`: the other damaging skill groups (bridge clear_alt), by DPS."""
    out = []
    for g in sorted(groups, key=lambda g: -(g.get("dps") or 0))[:limit]:
        r = units_to_metres(g.get("AreaOfEffectRadius"))
        if r is None:
            r = units_to_metres(g.get("AreaOfEffectRadiusSecondary"))
        out.append({"group": g.get("group"), "skill": g.get("skill"),
                    "radius_m": None if r is None else round(r, 2),
                    "projectiles": _count(g.get("ProjectileCount")),
                    **({"secondary_projectiles": _count(g["SecondaryProjectiles"])}
                       if g.get("SecondaryProjectiles") else {}),
                    "dps": _r(g.get("dps")),
                    "clear_index": round(g["ClearIndex"], 1) if g.get("ClearIndex") else None})
    return out


_CLEAR_METRIC_WHAT = {"AreaOfEffectRadius": "area radius", "ProjectileCount": "projectiles",
                      "ChainMax": "chains", "PierceCount": "pierce", "ClearIndex": "area or projectile data"}


def clear_metric_note(metric: str, base: float) -> str | None:
    """How to read a ranking by a clear metric (units, estimate, a base of 0)."""
    if metric not in CLEAR_METRICS:
        return None
    if metric == "AreaOfEffectRadius":
        note = (f"radius in PoB distance units ({POB_UNITS_PER_METRE} = 1 m): base {_r(base)} = "
                f"{_r(units_to_metres(base))} m; PoB rounds the radius down, so a small area gain can show 0")
    elif metric == "ClearIndex":
        note = "estimate, " + CLEAR_FORMULA
    else:
        note = f"{metric}: PoB's count for the skill (chance-based parts averaged)"
    if not base:
        note += f"; base is 0: PoB gives the skill no {_CLEAR_METRIC_WHAT[metric]}, so gains start from nothing"
    return note


def pick_clear_swap(slots: list[dict], dps_base: float, max_dps_loss_pct: float | None,
                    eps: float) -> tuple[dict, bool]:
    """The support slot a clear-metric candidate should replace, from the bridge's per-slot
    {index, name, delta, dps} (dps = change of the skill's CombinedDPS): the best clear gain among
    the slots costing at most max_dps_loss_pct of the DPS, equal gains (within eps) to the slot
    whose removal costs the least DPS. (slot, over_budget): with no positive gain within the
    budget, the best gain at the least DPS cost, flagged."""
    def loss_pct(s: dict) -> float:
        return -(s.get("dps") or 0) / dps_base * 100 if dps_base else 0.0

    def best(cands: list[dict]) -> dict:
        top = max(s["delta"] for s in cands)
        return max((s for s in cands if s["delta"] >= top - eps), key=lambda s: (s.get("dps") or 0, -s["index"]))

    within = [s for s in slots if s["delta"] > eps
              and (max_dps_loss_pct is None or loss_pct(s) <= max_dps_loss_pct)]
    if within:
        return best(within), False
    return best(slots), max_dps_loss_pct is not None


def clear_changes(base_stats: dict, new_stats: dict) -> dict:
    """{clear field: {base, new, delta, pct}} for the clear numbers a change moves (what-if and
    mutations), in `clear`'s field names."""
    b, n = _clear_raw(base_stats), _clear_raw(new_stats)
    keys = list(CLEAR_CHANGE_KEYS)
    return stat_deltas({k: b[k] for k in keys if b[k] is not None},
                       {k: n[k] for k in keys if n[k] is not None}, keys)


# PoB warnings about paying for or reserving a resource ("You do not have enough Mana to use: X",
# "Your unreserved Spirit is negative") and the resource they name.
_RESOURCE_WARNING = re.compile(r"\b(mana|life|energy shield|spirit|rage)\b", re.I)
# A mod line that changes how a resource is paid or reserved (with the resource named in it).
_RESOURCE_CHANGE = re.compile(r"\bcosts?\b|\binstead\b|\breplaced\b|\bspend|\breserv(ed|ation)\b", re.I)


def _resource_caveats(pob_warnings: list[str], unsupported: list[dict]) -> list[str]:
    """A PoB resource warning is unreliable when PoB ignores mod lines that change that resource
    or skill costs (e.g. Pyromantic Pact: 'Gain Infernal Flame instead of spending Mana')."""
    out = []
    for warning in pob_warnings:
        m = _RESOURCE_WARNING.search(warning)
        if not m or not re.search(r"enough|negative|unreserved", warning, re.I):
            continue
        res = m.group(1).lower()
        hits = [u for u in unsupported
                if re.search(rf"\b{res}\b", u.get("line", ""), re.I) and _RESOURCE_CHANGE.search(u["line"])]
        if hits:
            best = next((u for u in hits if re.search(r"\bcosts?\b", u["line"], re.I)), hits[0])
            out.append(f"'{warning}' may not hold in game: PoB ignores {len(hits)} unsupported line(s) that "
                       f"change how {res} is paid or reserved, e.g. {best.get('where')}: '{best['line']}'")
    return out


def derive_warnings(stats: dict, unsupported_count: int, pob_warnings: list[str],
                    unsupported: list[dict] | None = None) -> list[str]:
    w = list(pob_warnings)
    w.extend(_resource_caveats(pob_warnings, unsupported or []))
    for el in ("Fire", "Cold", "Lightning"):
        missing = stats.get(f"Missing{el}Resist", 0)
        if missing > 0:
            w.append(f"{el} resistance {_r(stats.get(f'{el}Resist'))}% is {_r(missing)} below its cap")
    if stats.get("ChaosResist", 0) < 0:
        w.append(f"Chaos resistance is negative ({_r(stats['ChaosResist'])}%)")
    for attr, name in (("Str", "Strength"), ("Dex", "Dexterity"), ("Int", "Intelligence")):
        req, have = stats.get(f"Req{attr}", 0), stats.get(attr, 0)
        if req > have:
            w.append(f"{name} requirement {req} not met (have {have})")
    if stats.get("SpiritUnreserved", 0) < 0:
        w.append(f"Spirit over-reserved by {-stats['SpiritUnreserved']}")
    if unsupported_count:
        w.append(f"{unsupported_count} mod line(s) not supported by PoB — numbers ignore them")
    return w


_SUPPORT_METHOD = {
    "add": "each compatible support not used anywhere in the build is added to the group as an extra gem",
    "replace": "each compatible unused support replaces every current support of the group in turn "
               "(best `limit*3` by add-delta are tried); `replace` is the best swap, worth_pct of a current "
               "support is the loss when it is removed (0 = no effect on this metric, e.g. a utility support "
               "such as chaining or freeze — check it is not needed before replacing it)",
}
_CLEAR_SUPPORT_METHOD = (". Clear metric: dps_pct is the change of the skill's boss DPS (CombinedDPS) in the same "
                         "recalculation, dps_worth_pct the DPS a current support is worth; `replace` is the slot "
                         "with the best clear gain among those costing at most max_dps_loss_pct DPS, equal gains "
                         "to the slot that costs least DPS; swaps or additions costing more DPS are listed in "
                         "over_dps_budget instead of ranked")
_SECTIONS_METHOD = (". `ranked`: gains that hold as configured. `conditional`: gains that hold only if its "
                    "`conditional` reasons are met (usage conditions PoB does not model, config conditions "
                    "switched on, minions, unknown or high lineage price) — the pct is the gain when they are")


class BuildSourceError(ValueError):
    """The build could not be fetched (dead link, network, account): a message for the agent."""


# PoB's error prompt ends with GUI instructions ("Press Enter/Escape to dismiss ...") that mean
# nothing to an agent.
_POB_UI_LINE = re.compile(r"^\s*(press (enter|escape|ctrl)|.*\bF4 to return\b).*$", re.I | re.M)


def clean_pob_error(msg: str) -> str:
    text = _POB_UI_LINE.sub("", msg).strip()
    text = re.sub(r"^error:\s*", "", text, flags=re.I).strip()
    return re.sub(r"\n\s*\n+", "\n", text)


def _check_item_text(item_text: str) -> None:
    if len(item_text) > ITEM_TEXT_MAX_CHARS or item_text.count("\n") + 1 > ITEM_TEXT_MAX_LINES:
        raise ValueError(f"item_text is too long ({len(item_text)} chars, {item_text.count(chr(10)) + 1} lines; "
                         f"max {ITEM_TEXT_MAX_CHARS} / {ITEM_TEXT_MAX_LINES}): pass one item as copied in game")


def _check_gem(level: int | None, quality: int | None) -> None:
    if level is not None and not 1 <= level <= GEM_LEVEL_MAX:
        raise ValueError(f"gem level {level} is out of range 1..{GEM_LEVEL_MAX} (the gem's own level; "
                         "PoB adds +levels from items itself)")
    if quality is not None and not 0 <= quality <= GEM_QUALITY_MAX:
        raise ValueError(f"gem quality {quality} is out of range 0..{GEM_QUALITY_MAX}")


def _check_config_value(key: str, value: Any) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"config {key!r}: value must be a finite number")


async def _price_divine(name: str) -> float | None:
    """poe.ninja divine price of a lineage gem by exact name; None when unlisted or prices are
    unavailable. Looked up in the lineage category only: an unlisted name would otherwise walk
    every poe.ninja category (one rate-limited request each)."""
    try:
        from poe2mcp.prices.api import price_of
        p = await price_of(name, category="LineageSupportGems")
    except Exception:  # noqa: BLE001 — a missing price must not break the ranking
        return None
    if not p or p.get("match") != "exact" or p.get("divine") is None:
        return None
    return round(float(p["divine"]), 2)


async def _lineage_prices(names: list[str]) -> dict[str, float | None]:
    """Prices of lineage gems, one lookup at a time: they all come from one poe.ninja category,
    so the first lookup fills the price cache and the rest are served from it. Concurrent
    lookups would each miss the cache and send the same rate-limited request."""
    prices: dict[str, float | None] = {}
    for name in dict.fromkeys(names):
        prices[name] = await _price_divine(name)
    return prices


def config_assumptions_block(r: dict, min_pct: float = ASSUMPTION_MIN_PCT) -> dict:
    """Stable block read by the advisor: {"optimistic_config": bool, "assumptions": [{"key",
    "value", "default", "dps_delta_pct", ...}], ...}. dps_delta_pct is the FullDPS change if that
    one option were at PoB's default; negative = the build's setting inflates DPS."""
    base = r.get("base") or 0
    user = [str(k) for k in r.get("userSetKeys") or []]
    items = []
    for x in r.get("assumptions") or []:
        if not base:
            break
        pct = round((x["dps"] - base) / base * 100, 1)
        if abs(pct) >= min_pct:
            items.append({"key": x["key"], "value": x["value"], "default": x["default"], "dps_delta_pct": pct,
                          "label": x.get("label"), **({"user_set": True} if x["key"] in user else {})})
    items.sort(key=lambda a: a["dps_delta_pct"])
    out: dict[str, Any] = {
        # options the player set with build_set_config are the character's reviewed config
        "optimistic_config": any(a["dps_delta_pct"] <= -min_pct and not a.get("user_set") for a in items),
        "assumptions": items,
        "user_set_keys": user,
        "metric": r.get("metric", "FullDPS"), "base": _r(base), "checked": len(r.get("assumptions") or []),
        "method": f"each config option set away from PoB's default is reset alone and FullDPS recalculated; "
                  f"listed when it moves FullDPS by >= {min_pct:g}% (negative = the setting inflates DPS: "
                  "stacks, enemy debuffs, conditions the player must keep up). Options the player set with "
                  "build_set_config (user_set_keys) are kept as set: not optimistic, not reset in dps_at_defaults",
    }
    if r.get("combinedDps") is not None and base:
        out["dps_at_defaults"] = {"keys": r.get("combinedKeys") or [], "FullDPS": _r(r["combinedDps"]),
                                  "pct": round((r["combinedDps"] - base) / base * 100, 1)}
    if r.get("skipped"):
        out["not_checked"] = r["skipped"]
    return out


def respec_block(rs: dict) -> dict:
    """rank_passives' refund advice from the bridge's respecCandidates. Only nodes whose refund
    lowers no checked stat under the current config are offered as free; nodes that cost nothing
    now but hold unmodelled lines or condition-gated mods are listed apart, never as free."""
    def node(n: dict) -> dict:
        return {"id": n["id"], "name": n["name"], "type": n["type"]}

    out: dict[str, Any] = {
        "drop_first": [{**node(n), "loss_pct": round(n["loss"] * 100, 2)} for n in rs.get("free") or []],
        "check_before_dropping": [{**node(n), "why": n.get("why") or []} for n in rs.get("check") or []],
        "least_loss": [{**node(n), "loss_pct": round(n["loss"] * 100, 2),
                        **({"worst_stat": n["worstStat"]} if n.get("worstStat") else {}),
                        **({"breaks": n["breaks"]} if n.get("breaks") else {})} for n in rs.get("least") or []],
        "method": (f"each of the {rs.get('candidates')} allocated nodes whose refund removes nothing else (PoB's "
                   "own deallocation cascade, weapon-set passives included) was refunded alone with the same "
                   "calculation as build_what_if_passives(remove=[id]) under the current config. drop_first: no "
                   "damage, pool, EHP, max-hit, resist, defence, recovery or movement stat drops by more than "
                   "0.1%, no other PoB output (leech, thresholds, reservation, costs, charges...) moves, no "
                   "attribute requirement breaks, and no mod line whose value those stats cannot show (leech, "
                   "stun, flask, charm, reservation, on-kill...) — each frees 1 point. check_before_dropping: "
                   "costs nothing on the compared stats, but has lines PoB does not model, mods that need a "
                   "condition switched off in config, an output that moves, or such a line — not free. "
                   "least_loss: the smallest real losses (loss_pct = the worst stat's drop)"),
    }
    if rs.get("withDependents"):
        out["not_candidates"] = (f"{rs['withDependents']} allocated node(s) were not considered: refunding one also "
                                 "removes the nodes that connect only through it (e.g. weapon-set passives)")
    joint = rs.get("jointlyFree")
    if joint is not None and len(out["drop_first"]) > 1:
        if len(joint) == len(out["drop_first"]):
            out["jointly_free"] = "all drop_first entries were also refunded together: still free"
        else:
            out["jointly_free"] = joint
            out["joint_note"] = ("each drop_first entry is free alone, but not all together (attribute margins and "
                                 "small losses add up): refund together only the ids in jointly_free")
    if (rs.get("freeTotal") or 0) > len(out["drop_first"]):
        out["drop_first_total"] = rs["freeTotal"]
    if rs.get("skipped"):
        out["not_checked"] = (f"{rs['skipped']} nodes not checked (time budget); they are never listed as free")
    if not out["drop_first"]:
        out["note"] = "no allocated node is free to refund: every refund costs a stat (see least_loss)"
    return out


def _node_label(n: dict) -> str:
    """'id:name', with the weapon set for weapon-set allocations."""
    return f"{n['id']}:{n.get('name')}" + (f" (weapon set {n['weaponSet']})" if n.get("weaponSet") else "")


def main_skill_block(choice: dict) -> dict | None:
    """build_load's check of the exported main skill (bridge mainSkillSanity): per-group DPS and,
    when the export named a movement/utility skill or a far weaker group, the switch made."""
    tried = choice.get("tried") or []
    if not tried:
        return None
    groups = [{"group": t["group"], "skill": t["skill"], "dps": _r(t["dps"]), **({"utility": True} if t.get("utility") else {})}
              for t in sorted(tried, key=lambda t: -t["dps"])][:5]
    out: dict[str, Any] = {"groups": groups,
                           "method": "each enabled skill group's own CombinedDPS (minions' for a minion skill) as main skill"}
    if choice.get("switchedTo"):
        frm = next((t for t in tried if t["group"] == choice["switchedFrom"]), {})
        to = next((t for t in tried if t["group"] == choice["switchedTo"]), {})
        out["switched"] = (f"main skill switched from group {choice['switchedFrom']} ({frm.get('skill')}, "
                           f"{_r(frm.get('dps') or 0)} DPS) to group {choice['switchedTo']} ({to.get('skill')}, "
                           f"{_r(to.get('dps') or 0)} DPS): {choice.get('reason')}. Switch back with "
                           f"build_set_main_skill(group={choice['switchedFrom']})")
    elif choice.get("mainUtility"):
        out["note"] = "the main skill is a movement/utility skill; no other group deals more damage"
    return out


def full_dps_note(stats: dict, parts: list[dict], groups: list[dict]) -> dict | None:
    """What FullDPS adds up when it is more than one source: FullDPS sums every skill marked
    'include in Full DPS' (and their ailments) as if all were used at the same time, which a
    channelled skill or a second attack in a rotation is not (R4-S03: Ice Shot + Snipe)."""
    if len(parts) < 2 or not stats.get("FullDPS"):
        return None
    shown = sorted(parts, key=lambda p: -p["dps"])[:6]
    channelled = [g["label"] for g in groups if g.get("channelled") and g.get("includeInFullDPS") and g.get("enabled")]
    out: dict[str, Any] = {
        "parts": [{"name": p["name"], "dps": _r(p["dps"])} | ({"count": p["count"]} if (p.get("count") or 1) > 1 else {})
                  for p in shown],
        "note": (f"FullDPS {_r(stats['FullDPS'])} adds up {len(parts)} sources as if all were used at once"
                 + (f"; {', '.join(channelled)} is channelled and cannot run while other skills are used"
                    if channelled else "")
                 + f". For one skill's boss DPS use the main skill's CombinedDPS ({_r(stats.get('CombinedDPS') or 0)})"),
    }
    return out


def _short(text: str, width: int = 300) -> str:
    return textwrap.shorten(text, width, placeholder="…")


def _base_suggestions(item_text: str, limit: int = 3) -> str | None:
    """Base types from game.db whose names match the tail of the item's first line (where the
    base type sits in a trade listing), to help fix text PoB could not read. Read-only; None when
    the game DB is absent."""
    first = next((ln.strip() for ln in item_text.splitlines()
                  if ln.strip() and not ln.startswith(("Item Class:", "Rarity:", "--"))), "")
    words = first.split()
    if not words or not config.GAME_DB.exists():
        return None
    from poe2mcp.data.repo import GameRepo
    repo = GameRepo()
    try:
        names: list[str] = []
        for n in range(min(3, len(words)), 0, -1):
            for hit in repo.search(" ".join(words[-n:]), kind="base", limit=limit):
                if hit["name"] not in names:
                    names.append(hit["name"])
            if names:
                break
    except Exception:  # noqa: BLE001 — a hint must never mask the parse error itself
        return None
    finally:
        repo.close()
    return ", ".join(names[:limit]) or None


class PobEngine:
    """Async facade; one worker, commands serialised by a lock.

    Every read of a build's stored XML and every worker round trip on it happen under the lock,
    so parallel tool calls on one build never compute on (or overwrite with) a stale XML. The
    worker is bound to one PoB checkout; when the active checkout changes (pob_update), the next
    call restarts it there, and results carry the tag of the checkout that computed them."""

    def __init__(self, db_path=None):
        self._db_path = db_path or config.STATE_DB
        self._conn = None
        self._worker: PobWorker | None = None
        self._lock = asyncio.Lock()
        self._analysis: OrderedDict[tuple, dict] = OrderedDict()

    # -- storage ---------------------------------------------------------------------------
    def _db(self):
        if self._conn is None:
            self._conn = db.connect(self._db_path)
            db.ensure_schema(self._conn, "pob", 2, _DDL)
        return self._conn

    def _get(self, build_id: str):
        row = self._db().execute("SELECT * FROM pob_builds WHERE id=?", (build_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown build_id {build_id[:40]!r}; load it with build_load first")
        return row

    def _store_new(self, xml: str, name: str | None, origin: str, tag: str | None) -> str:
        build_id = uuid.uuid4().hex[:10]
        now = time.time()
        self._db().execute(
            "INSERT INTO pob_builds(id, name, origin, xml, pob_version, created, updated) VALUES(?,?,?,?,?,?,?)",
            (build_id, name, origin, xml, tag, now, now))
        self._db().commit()
        return build_id

    def _replace_xml(self, build_id: str, old_xml: str, new_xml: str, action: str,
                     user_config: tuple[str, Any] | None = None) -> bool:
        """Store new_xml and push old_xml on the undo stack, only if the stored build is still
        old_xml (compare-and-swap in one IMMEDIATE transaction). Other processes (CLI, a second
        MCP client) share the store: False means the build changed since it was read, and the
        caller must redo its change on the new state instead of overwriting that change."""
        c = self._db()
        c.execute("BEGIN IMMEDIATE")
        try:
            cur = c.execute("SELECT xml FROM pob_builds WHERE id=?", (build_id,)).fetchone()
            if cur is None or cur["xml"] != old_xml:
                c.rollback()
                return False
            seq = c.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM pob_undo WHERE build_id=?",
                            (build_id,)).fetchone()[0]
            c.execute("INSERT INTO pob_undo(build_id, seq, xml, action, at) VALUES(?,?,?,?,?)",
                      (build_id, seq, old_xml, action, time.time()))
            c.execute("DELETE FROM pob_undo WHERE build_id=? AND seq <= ?", (build_id, seq - UNDO_DEPTH))
            c.execute("UPDATE pob_builds SET xml=?, updated=? WHERE id=?", (new_xml, time.time(), build_id))
            if user_config is not None:
                c.execute("INSERT INTO pob_user_config(build_id, key, value, at) VALUES(?,?,?,?) "
                          "ON CONFLICT(build_id, key) DO UPDATE SET value=excluded.value, at=excluded.at",
                          (build_id, user_config[0], json.dumps(user_config[1]), time.time()))
            c.commit()
            return True
        except BaseException:
            c.rollback()
            raise

    def _mark_user_config(self, build_id: str, key: str, value: Any) -> None:
        c = self._db()
        c.execute("INSERT INTO pob_user_config(build_id, key, value, at) VALUES(?,?,?,?) "
                  "ON CONFLICT(build_id, key) DO UPDATE SET value=excluded.value, at=excluded.at",
                  (build_id, key, json.dumps(value), time.time()))
        c.commit()

    def _user_config(self, build_id: str) -> dict[str, Any]:
        """Config values the player set with build_set_config ({key: value}); the bridge counts a
        key as user-set while the build still has that value (an undo of it un-sets it)."""
        rows = self._db().execute("SELECT key, value FROM pob_user_config WHERE build_id=? ORDER BY key",
                                  (build_id,)).fetchall()
        return {r["key"]: json.loads(r["value"]) for r in rows}

    # -- worker ----------------------------------------------------------------------------
    async def _ensure_worker(self) -> PobWorker:
        """The worker for the active PoB checkout. After update_pob (from a tool, the CLI or
        another process) the old worker is stopped and a new one starts on the new checkout,
        so numbers never come from one PoB version under another's label. Called once per
        locked operation: the operation then runs every round trip on that worker."""
        info = setup.active()
        if info is None:
            await setup.ensure_pob()
            info = setup.active()
            if info is None:
                raise setup.PobNotInstalled("Path of Building install did not complete")
        path = Path(info["path"])
        old = self._worker
        if old is not None and Path(old.pob_dir) != path:
            self._worker = None
            self._analysis.clear()
            old.abort()
            await asyncio.to_thread(old.stop)
        if self._worker is None:
            self._worker = PobWorker(path, tag=str(info.get("tag") or path.name))
        return self._worker

    async def _call(self, worker: PobWorker, cmd: str, args: dict | None = None, timeout: float = 90.0,
                    start_gen: int | None = None) -> dict:
        """One worker round trip. Callers hold self._lock.

        start_gen pins the process the operation loaded its build into: if that process died or
        was replaced, the call fails instead of running on a fresh worker's default build.
        A cancelled caller (client cancel or timeout) cannot stop the worker thread, which would
        go on loading or mutating a build the host no longer tracks. So the worker is aborted
        (killed, and calls issued before the abort refuse to run) and loaded_key cleared: the
        next operation starts a fresh worker and reloads its build from the stored XML."""
        call = functools.partial(worker.call, cmd, args, timeout, abort_gen=worker.abort_gen, start_gen=start_gen)
        try:
            return await asyncio.to_thread(call)
        except asyncio.CancelledError:
            worker.abort()
            raise

    async def _ensure_loaded(self, worker: PobWorker, xml: str, name: str | None = None,
                             check_main: bool = False) -> tuple[dict | None, int]:
        """Load `xml` into the worker unless it is already the loaded build. Returns (the
        summary when a load happened, the worker generation that holds the build). Callers hold
        self._lock and pass the generation as start_gen to every later call of the operation."""
        key = hashlib.sha1(xml.encode("utf-8")).hexdigest()
        if worker.alive and worker.loaded_key == key and not check_main:
            return None, worker.generation
        worker.loaded_key = None
        try:
            res = await self._call(worker, "load_xml", {"xml": xml, "name": name or "build", "check_main": check_main})
        except PobError as e:
            worker.loaded_key = None
            raise PobError(f"PoB could not load the build: {clean_pob_error(str(e))}", e.fatal, e.log) from None
        worker.loaded_key = key
        return res, worker.generation

    async def _on_build(self, build_id: str, cmd: str, args: dict | None = None, timeout: float = 90.0) -> dict:
        async with self._lock:
            worker = await self._ensure_worker()
            row = self._get(build_id)
            _, gen = await self._ensure_loaded(worker, row["xml"], row["name"])
            res = await self._call(worker, cmd, args, timeout, start_gen=gen)
            res["_tag"] = worker.tag
            return res

    async def _analysis_cached(self, build_id: str, cmd: str, args: dict, timeout: float = 90.0,
                               keep=lambda r: True) -> dict:
        """Read-only analysis reply, memoised per build state: the same XML, PoB version and
        arguments always give the same numbers, so repeated rank/summary calls are free."""
        async with self._lock:
            worker = await self._ensure_worker()
            row = self._get(build_id)
            key = (hashlib.sha1(row["xml"].encode("utf-8")).hexdigest(), worker.tag, cmd,
                   json.dumps(args, sort_keys=True, default=str))
            if key in self._analysis:
                self._analysis.move_to_end(key)
                return self._analysis[key]
            _, gen = await self._ensure_loaded(worker, row["xml"], row["name"])
            res = await self._call(worker, cmd, args, timeout, start_gen=gen)
            res["_tag"] = worker.tag
            if keep(res):
                self._analysis[key] = res
                while len(self._analysis) > ANALYSIS_CACHE_SIZE:
                    self._analysis.popitem(last=False)
            return res

    async def _mutate(self, build_id: str, cmd: str, args: dict, action: str) -> dict:
        """Apply one change through PoB and store the result (undo keeps the previous XML).

        The save is a compare-and-swap on the stored XML: when another process changed the build
        after it was read, the change is redone on the new stored state (up to MUTATE_ATTEMPTS),
        so neither change is lost. A change that leaves the build as it was is not stored and
        pushes no undo step; the result says why (no_change)."""
        for _attempt in range(MUTATE_ATTEMPTS):
            async with self._lock:
                worker = await self._ensure_worker()
                # Read the XML under the lock: a parallel mutation of this build must see the other's result.
                row = self._get(build_id)
                _, gen = await self._ensure_loaded(worker, row["xml"], row["name"])
                # Stats before the change, so every mutation reports its own delta.
                before = (await self._call(worker, "summary", start_gen=gen))["stats"]
                try:
                    res = await self._call(worker, cmd, args, start_gen=gen)
                    no_change = res.get("noChange")
                    new_xml = None if no_change else (await self._call(worker, "export_xml", start_gen=gen))["xml"]
                except PobError:
                    # A failed mutation or export may have half-applied: force a reload next time.
                    worker.loaded_key = None
                    raise
                if not no_change and new_xml == row["xml"]:
                    no_change = "the build is unchanged by this edit"
                if no_change:
                    # the bridge left the build as loaded (or PoB saved the same XML). Setting an
                    # option to the value it has still confirms it as the player's real config.
                    if cmd == "set_config" and res.get("configChange"):
                        self._mark_user_config(build_id, args["key"], res["configChange"].get("after"))
                    res["_tag"] = worker.tag
                    break
                user_config = None
                if cmd == "set_config" and res.get("configChange"):
                    user_config = (args["key"], res["configChange"].get("after"))
                if self._replace_xml(build_id, row["xml"], new_xml, action, user_config):
                    # Worker now holds exactly new_xml's state.
                    worker.loaded_key = hashlib.sha1(new_xml.encode("utf-8")).hexdigest()
                    res["_tag"] = worker.tag
                    break
                # Another process saved this build after we read it: drop this result (the worker
                # holds a state built on the old XML) and redo the change on the stored state.
                worker.loaded_key = None
        else:
            raise PobError(f"build {build_id} kept changing in another process; '{action}' was not saved — retry")
        out = self._present(build_id, res)
        changes = stat_deltas(before, res["stats"], SUMMARY_KEYS)
        out["changes"] = changes
        cc = clear_changes(before, res["stats"])
        if cc:
            out["clear_changes"] = cc
        if no_change:
            out["no_change"] = f"no change: {no_change}"
            out["unchanged"] = out["no_change"]
        elif not changes:
            out["unchanged"] = "no summary stat changed"
        return out

    # -- presentation ----------------------------------------------------------------------
    def _context(self, res: dict | None = None) -> dict:
        # The tag of the checkout of the worker that computed `res` (set by _on_build & co), not
        # active.json: they differ until the next call after an update restarts the worker.
        tag = (res or {}).get("_tag") or (self._worker.tag if self._worker else None) \
            or (setup.active() or {}).get("tag", "?")
        return {"source": f"Path of Building PoE2 {tag} (calculation)", "confidence": "pob-calc"}

    def _present(self, build_id: str, s: dict, detail: bool = False) -> dict:
        stats = s["stats"]
        config_all = s.get("config") or {}
        # Quest-reward choices are long text options; show them only with detail.
        config = {k: v for k, v in config_all.items() if detail or not k.startswith("quest")}
        quests = len(config_all) - len(config)
        if quests:
            config["quest_rewards_set"] = quests
        out = {
            "build_id": build_id,
            "character": s["character"],
            "main_skill": s["mainSkill"],
            "stats": compact_stats(stats),
            "config": config,
            "unsupported_mods": s["unsupportedCount"],
            "warnings": derive_warnings(stats, s["unsupportedCount"], s.get("pobWarnings") or [],
                                        s.get("unsupported") or []),
            **self._context(s),
        }
        if not stats.get("FullDPS") and stats.get("CombinedDPS"):
            out["note"] = "FullDPS is 0: no skill group is marked 'include in Full DPS'; use CombinedDPS"
        if detail:
            out["skill_groups"] = s["skillGroups"]
            out["items"] = s["items"]
            out["items_hint"] = ITEMS_HINT
            out["unsupported"] = s["unsupported"]
        else:
            out["skill_groups"] = [f"{g['index']}:{g['label']}{'*' if g.get('main') else ''}"
                                   f"{' (channelled)' if g.get('channelled') else ''}"
                                   f"{'' if g['enabled'] else ' (off)'}" for g in s["skillGroups"]]
        fd = full_dps_note(stats, s.get("fullDpsParts") or [], s["skillGroups"])
        if fd:
            out["full_dps"] = fd
        if "allocated" in s:
            out["allocated"] = [_node_label(n) + (" (path)" if n.get("path") else "") for n in s["allocated"]]
        if s.get("alreadyAllocated"):
            out["already_allocated"] = [_node_label(n) for n in s["alreadyAllocated"]]
        if "deallocated" in s:
            out["deallocated"] = [_node_label(n) for n in s["deallocated"]]
            also = s.get("alsoDeallocated") or []
            if also:
                out["also_deallocated"] = [_node_label(n) for n in also]
                sets = sorted({n["weaponSet"] for n in also if n.get("weaponSet")})
                out["cascade_warning"] = (
                    f"PoB also removed {len(also)} node(s) that connect to the tree only through the removed "
                    "one(s)" + (f", incl. weapon set {' and '.join(map(str, sets))} passives" if sets else "")
                    + "; build_undo restores them")
        if s.get("levelKept"):
            lk = s["levelKept"]
            out["level_note"] = (f"character level kept at {lk['kept']}: PoB's level 'Auto' mode would have set it "
                                 f"to {lk['pobAutoLevel']} from the points spent; the build's level mode is now Manual")
        if "equipped" in s:
            out["equipped"] = s["equipped"]
        if "configChange" in s:
            out["config_change"] = s["configChange"]
            if s["configChange"].get("before") == s["configChange"].get("after"):
                out["config_change"]["unchanged"] = "the option already had this value"
        return out

    # -- public API ------------------------------------------------------------------------
    async def resolve_source(self, source: str) -> tuple[str, str]:
        """(xml, origin) from a PoB code, a share link or raw XML."""
        kind, val = codec.classify(source)
        if kind == "xml":
            return val, "xml"
        if kind == "url":
            try:
                # capped while streaming: a huge body is never fully downloaded or cached
                res = await client().get(val.source_id, val.url, max_bytes=codec.MAX_XML_BYTES)
            except HttpError as e:
                if "-byte limit" in str(e):
                    raise codec.TooLarge(f"{val.link} returned more than {codec.MAX_XML_BYTES // 1024} KB; "
                                         "a PoB build is far smaller") from None
                if e.status in (404, 410):
                    why = f"HTTP {e.status} — the link is dead, private or mistyped"
                elif not e.status:            # transport failure (http.NetworkError)
                    why = f"{str(e)[:200]}; retry later or paste the PoB code"
                else:
                    why = f"HTTP {e.status} — {str(e)[:200]}"
                raise BuildSourceError(f"could not fetch {val.link}: {why}") from None
            except (CircuitOpen, SourceDisabled) as e:
                raise BuildSourceError(f"could not fetch {val.link}: {e}") from None
            except httpx.HTTPError as e:
                raise BuildSourceError(f"could not fetch {val.link}: network error "
                                       f"({type(e).__name__}); retry later or paste the PoB code") from None
            if len(res.content) > codec.MAX_XML_BYTES:
                raise codec.TooLarge(f"{val.link} returned {len(res.content) // 1024} KB; a PoB build is far smaller")
            body = res.text.strip()
            if body.startswith("<"):
                codec.check_xml(body)
                return body, val.link
            return codec.decode_code(body), val.link
        return codec.decode_code(val), "code"

    async def load(self, source: str, name: str | None = None) -> dict:
        """Load a PoB code, share link, XML, or `account:<character>` (the logged-in account's
        character, imported through PoB's own character importer)."""
        if source.strip().lower().startswith("account:"):
            return await self._load_account(source.strip()[len("account:"):].strip(), name)
        xml, origin = await self.resolve_source(source)
        async with self._lock:
            worker = await self._ensure_worker()
            # Load first so that a build PoB rejects never gets a build_id. check_main: the
            # exported main skill is checked against the other groups' DPS (R4-S13).
            res, gen = await self._ensure_loaded(worker, xml, name, check_main=True)
            choice = res.get("mainSkillChoice") or {}
            if choice.get("switchedTo"):
                xml = (await self._call(worker, "export_xml", start_gen=gen))["xml"]
                worker.loaded_key = hashlib.sha1(xml.encode("utf-8")).hexdigest()
            build_id = self._store_new(xml, name, origin, worker.tag)
            res["_tag"] = worker.tag
        out = self._present(build_id, res)
        block = main_skill_block(choice)
        if block:
            out["main_skill_choice"] = block
            if block.get("switched"):
                out["warnings"].insert(0, block["switched"])
        return out

    async def _load_account(self, character: str, name: str | None) -> dict:
        """Fetch the character from the account (character-window, needs account_login) and
        import it with PoB's character importer (bridge load_json); the main skill is set to the
        highest-DPS skill group and the exported XML is stored like any other build."""
        if not character:
            raise ValueError("source 'account:<character name>' needs a character name (see account_characters)")
        from poe2mcp.account import api as account_api   # lazy: the account stack is optional for builds

        try:
            char = await account_api.get_character(character)
        except account_api.AccountError as e:
            raise BuildSourceError(f"could not fetch character {character!r} from the account: {e}") from None
        except (HttpError, CircuitOpen, SourceDisabled, httpx.HTTPError) as e:
            raise BuildSourceError(f"could not fetch character {character!r} from the account: "
                                   f"{type(e).__name__}: {str(e)[:200]}") from None
        label = name or character
        async with self._lock:
            worker = await self._ensure_worker()
            worker.loaded_key = None
            try:
                res = await self._call(worker, "load_json", {"character": char["pob_character"], "name": label})
                # export from the very process that imported the character, never a restarted one
                xml = (await self._call(worker, "export_xml", start_gen=worker.generation))["xml"]
            except PobError as e:
                worker.loaded_key = None
                raise PobError(f"PoB could not import character {character!r}: {clean_pob_error(str(e))}",
                               e.fatal, e.log) from None
            worker.loaded_key = hashlib.sha1(xml.encode("utf-8")).hexdigest()
            build_id = self._store_new(xml, label, f"account:{character}", worker.tag)
            res["_tag"] = worker.tag
        out = self._present(build_id, res)
        choice = res.get("mainSkillChoice") or {}
        out["main_skill_choice"] = {
            "method": choice.get("method"),
            "groups": [{"group": t["group"], "skill": t["skill"], "dps": _r(t["dps"])}
                       for t in sorted(choice.get("tried") or [], key=lambda t: -t["dps"])][:5],
            "note": "config is PoB's default (no charges, buffs or enemy conditions): set it with "
                    "build_set_config; pick another main skill with build_set_main_skill",
        }
        return out

    async def summary(self, build_id: str, detail: bool = False) -> dict:
        """Summary plus what a load does not compute: minion DPS of non-main minion groups and
        the config assumptions block (how much FullDPS rests on non-default config)."""
        s = await self._on_build(build_id, "summary")
        out = self._present(build_id, s, detail)
        out["clear"] = clear_block(s["stats"], s.get("mainSkill"), detail, s.get("fullDpsParts"))
        out["clear_alt"] = clear_alt_block((await self._analysis_cached(build_id, "clear_alt", {}))["groups"])
        minions = (await self._analysis_cached(build_id, "minion_dps", {}))["groups"]
        if minions:
            out["minion_dps"] = [{k: _r(v) for k, v in m.items() if v is not None} for m in minions]
            out["minion_note"] = ("minion damage of skill groups other than the main one; FullDPS counts "
                                  "them only if the group is included in Full DPS. Rank their supports "
                                  "with build_rank_supports(group=...) (metric auto = minion DPS)")
        ca = config_assumptions_block(await self._analysis_cached(
            build_id, "config_assumptions", {"max_seconds": ASSUMPTION_BUDGET_S, "threshold_pct": ASSUMPTION_MIN_PCT,
                                             "user_config": self._user_config(build_id)},
            timeout=RANK_TIMEOUT_S))
        out["config_assumptions"] = ca
        if ca["optimistic_config"]:
            worst = ", ".join(f"{a['key']}={a['value']} (default {a['default']}: {a['dps_delta_pct']:+g}%)"
                              for a in ca["assumptions"] if a["dps_delta_pct"] < 0 and not a.get("user_set"))
            out["warnings"].append(f"FullDPS rests on optimistic config: {worst}; see config_assumptions")
        return out

    async def skills(self, build_id: str) -> dict:
        r = await self._on_build(build_id, "skills")
        return {"build_id": build_id, **{k: v for k, v in r.items() if k != "_tag"}}

    async def items(self, build_id: str, slot: str | None = None, with_text: bool = False) -> dict:
        r = await self._on_build(build_id, "items", {"slot": slot, "with_text": with_text})
        items = [{k: v for k, v in it.items() if v not in ([], None)} for it in r["items"]]
        out = {"build_id": build_id, "items": items, **self._context(r)}
        if slot and not items:
            out["note"] = f"slot {slot!r} is empty"
        if not with_text:
            out["hint"] = "with_text=true adds item_text (PoB item text) to edit and pass to build_what_if_item"
        return out

    async def what_if_item(self, build_id: str, slot: str, item_text: str) -> dict:
        _check_item_text(item_text)
        try:
            r = await self._on_build(build_id, "what_if_item", {"slot": slot, "item_text": item_text})
        except PobError as e:
            hint = _base_suggestions(item_text) if "no known base type" in str(e) else None
            if hint:
                raise PobError(f"{e} Base types in game data close to the item's first line: {hint}") from e
            raise
        out = {"build_id": build_id, "slot": slot, "item": r["item"], "parsed_as": r.get("parsed"),
               "replaces": r.get("replaced"),
               "changes": stat_deltas(r["base"], r["new"], SUMMARY_KEYS), **self._context(r)}
        cc = clear_changes(r["base"], r["new"])
        if cc:
            out["clear_changes"] = cc
        if r.get("normalised"):
            out["note"] = ("item text was not in PoB/Ctrl+C format; it was read as shown in parsed_as "
                           "(rarity, name, base) — check that this is the intended item")
        if r.get("inactiveSocket"):
            nid = r["inactiveSocket"]
            out["warning"] = (f"jewel socket {nid} is not allocated, so a jewel there does nothing yet; "
                              f"its path cost: build_what_if_passives(add=[{nid}]) or build_tree")
        return out

    async def what_if_passives(self, build_id: str, add: list | None = None, remove: list | None = None,
                               with_path: bool = True) -> dict:
        r = await self._on_build(build_id, "what_if_nodes",
                                 {"add": add or [], "remove": remove or [], "with_path": with_path})
        removed = r["removed"]
        main_added = [n for n in r["added"] if not n.get("weaponSet")]
        main_removed = [n for n in removed if not n.get("weaponSet")]
        out: dict[str, Any] = {
            "build_id": build_id,
            "added": [_node_label(n) for n in r["added"]],
            "removed": [_node_label(n) for n in removed if not n.get("cascade")],
            "points": len(main_added) - len(main_removed),
            "changes": stat_deltas(r["base"], r["new"], SUMMARY_KEYS), **self._context(r)}
        cc = clear_changes(r["base"], r["new"])
        if cc:
            out["clear_changes"] = cc
        cascade = [n for n in removed if n.get("cascade")]
        if cascade:
            out["also_removed"] = [_node_label(n) for n in cascade]
            out["cascade_note"] = ("PoB's deallocation also removes these: they connect to the tree only through "
                                   "the removed node(s) (weapon-set passives included); the changes count them")
        ws = [n for n in removed if n.get("weaponSet")]
        if ws:
            out["weapon_set_points"] = -len(ws)
        if r.get("orphaned"):
            out["would_also_remove"] = [_node_label(n) for n in r["orphaned"]]
            out["orphan_warning"] = ("with_path=false: these nodes stay in the calculation, but build_allocate_passives"
                                     "(deallocate) removes them too (they would no longer connect to the tree)")
        if r.get("notAllocated"):
            out["not_allocated"] = r["notAllocated"]
        if r.get("alreadyAllocated"):
            out["already_allocated"] = r["alreadyAllocated"]
        if not r["added"] and not removed:
            out["no_change"] = "no change: " + "; ".join(
                ([f"not allocated: {', '.join(r['notAllocated'])}"] if r.get("notAllocated") else [])
                + ([f"already allocated: {', '.join(r['alreadyAllocated'])}"] if r.get("alreadyAllocated") else [])
                or ["no nodes given"])
        return out

    async def rank_passives(self, build_id: str, metric: str = "FullDPS", limit: int = 10,
                            max_distance: int = 6, kinds: list[str] | None = None,
                            max_seconds: float = RANK_PASSIVES_BUDGET_S) -> dict:
        max_distance = max(1, min(int(max_distance), RANK_MAX_DISTANCE))
        r = await self._analysis_cached(build_id, "rank_nodes",
                                        {"metric": metric, "limit": limit, "max_distance": max_distance,
                                         "kinds": kinds or [], "max_seconds": max_seconds},
                                        timeout=RANK_TIMEOUT_S,
                                        keep=lambda res: not res.get("skipped") and not res.get("pathEstimated")
                                        and not (res.get("respec") or {}).get("skipped"))
        base = r["base"]
        pts = r.get("points") or {}
        # clear metric: the boss-DPS change (main skill's CombinedDPS) of the same recalculation
        clear_metric = r.get("dpsMetric") is not None
        dps_base = r.get("dpsBase") or 0
        results = []
        for n in r["results"]:
            res = {
                "id": n["id"], "name": n["name"], "type": n["type"], "points": n["distance"],
                "delta_path": _r(n["pathDelta"]), "per_point": _r(n["perPoint"]),
                "pct_path": round(n["pathDelta"] / base * 100, 2) if base else None,
                "pct_per_point": round(n["perPoint"] / base * 100, 3) if base else None,
                "delta_node_only": _r(n["delta"]),
                **({"dps_pct_path": round(n.get("dpsPathDelta", 0) / dps_base * 100, 2) if dps_base else None}
                   if clear_metric else {}),
                **({"ascendancy": n["ascendancy"]} if n.get("ascendancy") else {}),
                "path": [f"{p['id']}:{p['name']}" for p in n["path"]],
            }
            if n["type"] == "Keystone":
                res["note"] = ("keystone: has a drawback PoB may not reflect in this metric (e.g. life "
                               "set to 1); read it with passive_info before taking it")
            if n.get("socket"):
                res["socket"] = True
            if n.get("estimated"):
                res["path_delta_estimated"] = True
                res["estimate_note"] = "delta_path/per_point use the node alone: its travel nodes were not calculated"
            results.append(res)
        out = {"build_id": build_id, "metric": r["metric"], "base": _r(base),
               "candidates": r["candidates"], "results": results,
               "points": {"free": pts.get("free"), "used": pts.get("used"), "available": pts.get("available"),
                          "ascendancy_free": pts.get("ascendancyFree"),
                          "ascendancy_used": pts.get("ascendancyUsed")},
               "method": "single-node delta for every reachable node (nearest first), full-path delta for "
                         f"the best {limit * 3}; sorted by path delta per point, ties by fewer points. Path "
                         "is in allocation order; ascendancy nodes only of the build's ascendancy and within "
                         f"its free points; max_distance {max_distance}",
               **self._context(r)}
        if any(n.get("socket") for n in r["results"]):
            out["socket_note"] = ("an empty jewel socket adds nothing until a jewel is in it: sockets are listed "
                                  "by distance (delta_path = the travel nodes); socket status and jewels: build_tree")
        cm = clear_metric_note(r["metric"], base)
        if cm:
            out["metric_note"] = cm
        if clear_metric:
            out["dps_metric"] = (f"{r['dpsMetric']} of the main skill (boss damage of that skill alone): dps_pct_path "
                                 "is its change for the whole path, from the same recalculation")
            out["dps_base"] = _r(dps_base)
        if r.get("skipped") or r.get("pathEstimated"):
            out["budget"] = {"max_seconds": max_seconds, "calcs": r.get("calcBudget"),
                             "nodes_not_evaluated": r.get("skipped") or 0,
                             "path_delta_estimated": r.get("pathEstimated") or 0,
                             "note": "calc budget reached (a fixed number of PoB calcs per max_seconds, so identical "
                                     "calls rank the identical nodes): farther nodes were not evaluated; the shown "
                                     "nodes always get full-path deltas, entries marked path_delta_estimated use the "
                                     "node alone. Lower max_distance, narrow kinds or raise max_seconds"}
        if r.get("skippedAscendancy"):
            out["skipped_ascendancy"] = r["skippedAscendancy"]
        if pts.get("free") is not None and pts["free"] <= 0:
            out["note"] = ("no unspent passive points (estimate from level and quest points): each "
                           "suggestion needs a respec of `points` other nodes — see respec")
        if r.get("respec") is not None:
            out["respec"] = respec_block(r["respec"])
        if any(str(k).lower() == "ascendancy" for k in kinds or []) and not any(n.get("ascendancy") for n in results):
            used, free = pts.get("ascendancyUsed"), pts.get("ascendancyFree")
            if not free:
                why = f"no free ascendancy points ({used}/{pts.get('ascendancyMax', 8)} spent): ascendancy nodes need a respec"
            elif r.get("skippedAscendancy"):
                why = f"every reachable ascendancy node needs more than the {free} free ascendancy point(s)"
            else:
                why = (f"no unallocated ascendancy node within max_distance={max_distance} changes "
                       f"{r['metric']}")
            out["ascendancy_note"] = why
        return out

    async def rank_supports(self, build_id: str, group: int | None = None, metric: str = "auto",
                            limit: int = 10, mode: str = "auto", index: int | None = None,
                            max_price_divine: float | None = None,
                            max_seconds: float = RANK_SUPPORTS_BUDGET_S,
                            max_dps_loss_pct: float | None = MAX_DPS_LOSS_PCT) -> dict:
        if mode not in SUPPORT_MODES:
            raise ValueError("mode must be auto, add or replace")
        r = await self._analysis_cached(
            build_id, "rank_supports",
            {"group": group, "metric": metric, "limit": limit, "mode": mode, "index": index,
             "max_seconds": max_seconds},
            timeout=RANK_TIMEOUT_S, keep=lambda res: not res.get("skipped"))
        base = r["base"]
        dist = r.get("distance") or {}

        def pct(v: float) -> float | None:
            return round(v / base * 100, 2) if base else None

        # clear metric: every gain comes with the boss-DPS change of the same recalculation
        clear_metric = r.get("dpsMetric") is not None
        dps_base = r.get("dpsBase") or 0

        def dps_pct(v: float | None) -> float | None:
            return round(v / dps_base * 100, 2) if dps_base and v is not None else None

        eps = max(abs(base) * 1e-4, 1e-6)
        prices = await _lineage_prices([g["name"] for g in r["results"] if g.get("lineage")])
        ranked, conditional, over_budget, over_dps = [], [], [], []
        for g in r["results"]:
            delta, dps, repl, over = g["delta"], g.get("dpsDelta"), g.get("replace"), False
            if clear_metric and g.get("bySlot"):
                slot, over = pick_clear_swap(g["bySlot"], dps_base, max_dps_loss_pct, eps)
                delta, dps, repl = slot["delta"], slot.get("dps"), slot
            elif clear_metric and max_dps_loss_pct is not None and (dps_pct(dps) or 0) < -max_dps_loss_pct:
                over = True
            res: dict[str, Any] = {"name": g["name"], "delta": _r(delta), "pct": pct(delta)}
            if clear_metric:
                res["dps_pct"] = dps_pct(dps)
            if repl:
                res["replace"] = f"{repl['index']}:{repl['name']}"
                if g.get("bySlot") and len(g["bySlot"]) > 1:
                    res["pct_by_replaced"] = {s["name"]: pct(s["delta"]) for s in g["bySlot"]}
                    if clear_metric:
                        res["dps_pct_by_replaced"] = {s["name"]: dps_pct(s.get("dps")) for s in g["bySlot"]}
            if over:
                over_dps.append(res)
                continue
            # reasons: the gain holds only if something PoB cannot check (or the wallet) allows it
            reasons, depends = [], []
            if g.get("usage"):
                reasons.append(_short(g["usage"]))
            if g.get("onKill"):
                reasons.append("on-kill / on-death effect: an enemy must die for it to apply, so it is worth ~0 "
                               "against a single boss (PoB adds it to the DPS as if enemies kept dying)")
            if g.get("distance") and dist:
                reasons.append(f"scales with distance to the enemy: measured at {dist['metres']:g} m "
                               f"({dist['source']}); set enemyDistance with build_set_config for your real range")
            for c in g.get("conditions") or []:
                if c.get("active"):
                    reasons.append(f"assumes {c['condition']} (config {c['config']}={c.get('value')})")
                elif c.get("config"):
                    depends.append(f"{c['condition']} (config {c['config']}={c.get('value')}: not counted)")
                else:
                    depends.append(c["condition"])
            if g.get("needsMinion"):
                src = g["needsMinion"]
                reasons.append(f"needs a Minion (minions in the build come from {src})" if isinstance(src, str)
                               else "needs a Minion")
            if g.get("lineage"):
                price = prices.get(g["name"])
                res["lineage"] = True
                res["price_divine"] = price
                if price is None:
                    reasons.append("price unknown: lineage gem not priced on poe.ninja (usually expensive)")
                    if max_price_divine is None:
                        res["expensive"] = True
                elif max_price_divine is not None and price > max_price_divine:
                    over_budget.append(f"{g['name']} ({price} div)")
                    continue
                elif max_price_divine is None and price > EXPENSIVE_DIVINE:
                    res["expensive"] = True
                    reasons.append(f"expensive: {price} div")
            if depends:
                res["depends_on"] = depends
            if reasons:
                res["conditional"] = reasons
                conditional.append(res)
            else:
                ranked.append(res)
        if clear_metric:
            # re-picked swaps can change the order
            ranked.sort(key=lambda x: -(x["delta"] or 0))
            conditional.sort(key=lambda x: -(x["delta"] or 0))
            over_dps.sort(key=lambda x: -(x["delta"] or 0))
        out = {"build_id": build_id, "group": r["group"], "skill": r["skill"], "metric": r["metric"],
               **({"metric_reason": r["metricReason"]} if r.get("metricReason") else {}),
               "base": _r(base), "mode": r["mode"],
               "supports": f"{r['supports']}/{r['maxSupports']} (PoB does not track sockets; "
                           f"{r['maxSupports']} is the PoE2 maximum)",
               "current": [{"index": c["index"], "name": c["name"], "worth_pct": pct(c["value"]),
                            **({"dps_worth_pct": dps_pct(c.get("dpsValue"))} if clear_metric else {}),
                            **({"disabled": True} if c.get("disabled") else {})} for c in r["current"]],
               "tried": r["tried"], "ranked": ranked[:limit],
               "conditional": conditional[:max(3, limit // 2)],
               "dropped": {"non_positive": r["droppedNonPositive"],
                           "not_applicable": [f"{d['name']}: {d['reason']}" for d in r["droppedNotApplicable"]]},
               "method": _SUPPORT_METHOD[r["mode"]] + _SECTIONS_METHOD, **self._context(r)}
        if clear_metric:
            out["dps_metric"] = f"{r['dpsMetric']} of {r['skill']} (boss damage of this skill alone)"
            out["dps_base"] = _r(dps_base)
            out["max_dps_loss_pct"] = max_dps_loss_pct
            out["over_dps_budget"] = over_dps[:max(3, limit // 2)]
            out["method"] += _CLEAR_SUPPORT_METHOD
        if dist:
            out["distance_assumption"] = {
                "enemyDistance": dist["enemyDistance"], "metres": dist["metres"], "source": dist["source"],
                **({"note": "base and gains are computed at this distance, not the build's config (PoB's "
                            "default 2 m); summary numbers differ"} if dist.get("assumed") else {})}
        if r.get("metric") == "FullDPS" and len(r.get("fullDpsGroups") or []) > 1:
            out["metric_note"] = (f"FullDPS sums {len(r['fullDpsGroups'])} skill groups ({', '.join(r['fullDpsGroups'])}) "
                                  "as if used at once; for this skill alone rank with metric=CombinedDPS")
        cm = clear_metric_note(r["metric"], base)
        if cm:
            out["metric_note"] = cm
        if over_budget:
            out["dropped"]["over_max_price"] = over_budget
        if r.get("skipped"):
            out["budget"] = {"max_seconds": max_seconds, "calcs_skipped": r["skipped"],
                             "note": "time budget reached: some supports or swaps were not tried; "
                                     "raise max_seconds for a complete ranking"}
        if not ranked and not conditional and base == 0 and r["metric"] not in CLEAR_METRICS:
            others = [m for m in ("FullDPS", "CombinedDPS", "MinionCombinedDPS") if m != r["metric"]]
            out["note"] = (f"{r['metric']} is 0 for this group: PoB computes no damage for it with this metric "
                           f"(a buff, mark or utility group); try metric={' or '.join(others)}")
        return out

    async def config_options(self, build_id: str, filter: str | None = None, limit: int = 30) -> dict:
        r = await self._on_build(build_id, "config_options", {"filter": filter})
        opts = r["options"]
        out = {"options": opts[:limit], "total": len(opts)}
        if len(opts) > limit:
            out["truncated"] = f"showing {limit} of {len(opts)}; narrow `filter` or raise `limit`"
        return out

    async def set_config(self, build_id: str, key: str, value: Any) -> dict:
        _check_config_value(key, value)
        return await self._mutate(build_id, "set_config", {"key": key, "value": value}, f"config {key}={value}")

    async def set_main_skill(self, build_id: str, group: int, skill: int | None = None,
                             part: int | None = None) -> dict:
        return await self._mutate(build_id, "set_main_skill", {"group": group, "skill": skill, "part": part},
                                  f"main skill group {group}")

    async def equip_item(self, build_id: str, slot: str, item_text: str) -> dict:
        _check_item_text(item_text)
        return await self._mutate(build_id, "equip_item", {"slot": slot, "item_text": item_text}, f"equip {slot}")

    async def alloc_passives(self, build_id: str, nodes: list) -> dict:
        return await self._mutate(build_id, "alloc_nodes", {"nodes": nodes}, f"alloc {nodes}")

    async def dealloc_passives(self, build_id: str, nodes: list) -> dict:
        return await self._mutate(build_id, "dealloc_nodes", {"nodes": nodes}, f"dealloc {nodes}")

    async def add_gem(self, build_id: str, name: str, group: int | str | None = None,
                      level: int | None = None, quality: int | None = None) -> dict:
        _check_gem(level, quality)
        return await self._mutate(build_id, "add_gem",
                                  {"group": group, "name": name, "level": level, "quality": quality},
                                  f"add gem {name}")

    async def set_gem(self, build_id: str, group: int, index: int, name: str | None = None,
                      level: int | None = None, quality: int | None = None, enabled: bool | None = None,
                      remove: bool = False) -> dict:
        _check_gem(level, quality)
        return await self._mutate(build_id, "set_gem",
                                  {"group": group, "index": index, "name": name, "level": level,
                                   "quality": quality, "enabled": enabled, "remove": remove},
                                  f"set gem {group}/{index}")

    async def undo(self, build_id: str) -> dict:
        """Revert the last stored change. The previous XML is loaded into PoB first and the undo
        is committed only after that worked (a failed or cancelled reload leaves the undo
        unapplied, so a retry does not undo two steps), and only if no other process changed the
        build meanwhile."""
        async with self._lock:
            # Under the lock, like _mutate: an undo racing a mutation must not interleave with it.
            worker = await self._ensure_worker()
            cur = self._get(build_id)
            c = self._db()
            row = c.execute("SELECT seq, xml, action FROM pob_undo WHERE build_id=? ORDER BY seq DESC LIMIT 1",
                            (build_id,)).fetchone()
            if row is None:
                raise ValueError("nothing to undo")
            res, gen = await self._ensure_loaded(worker, row["xml"], cur["name"])
            if res is None:
                res = await self._call(worker, "summary", start_gen=gen)
            res["_tag"] = worker.tag
            c.execute("BEGIN IMMEDIATE")
            try:
                now = c.execute("SELECT xml FROM pob_builds WHERE id=?", (build_id,)).fetchone()
                still = c.execute("SELECT 1 FROM pob_undo WHERE build_id=? AND seq=?", (build_id, row["seq"])).fetchone()
                if now is None or now["xml"] != cur["xml"] or still is None:
                    c.rollback()
                    raise ValueError("the build was changed by another process during the undo; nothing was "
                                     "undone — check build_summary and retry")
                c.execute("UPDATE pob_builds SET xml=?, updated=? WHERE id=?", (row["xml"], time.time(), build_id))
                c.execute("DELETE FROM pob_undo WHERE build_id=? AND seq=?", (build_id, row["seq"]))
                c.commit()
            except BaseException:
                if c.in_transaction:
                    c.rollback()
                raise
        out = self._present(build_id, res)
        out["undone"] = row["action"]
        return out

    async def tree(self, build_id: str, sockets: int = 5) -> dict:
        """Allocated keystones/notables/ascendancy nodes, jewel sockets with status and jewel
        mods, the nearest unallocated sockets with their path, and the point budget."""
        r = await self._on_build(build_id, "tree", {"sockets": sockets})
        pts = r.get("points") or {}
        sockets_out = []
        for s in r.get("sockets") or []:
            e = {"id": s["id"], "slot": s["slot"], "status": s["status"]}
            if s["status"] == "filled":
                e.update({"jewel": s.get("jewel"), "base": s.get("base"), "rarity": s.get("rarity"),
                          "mods": s.get("mods") or []})
            elif s["status"] == "unallocated_with_jewel":
                e.update({"jewel": s.get("jewel"), "distance": s.get("distance"), "path": s.get("path"),
                          "note": "the socket is not allocated, so this jewel does nothing until the path is taken"})
            sockets_out.append(e)
        out = {
            "build_id": build_id, "class": r.get("class"), "ascendancy": r.get("ascendancy"),
            "points": {"used": pts.get("used"), "available": pts.get("available"), "free": pts.get("free"),
                       "ascendancy_used": pts.get("ascendancyUsed"), "ascendancy_free": pts.get("ascendancyFree"),
                       "weapon_set_1": pts.get("weaponSet1"), "weapon_set_2": pts.get("weaponSet2")},
            "keystones": [f"{n['id']}:{n['name']}" for n in r.get("keystones") or []],
            "notables": [f"{n['id']}:{n['name']}" + (f" (weapon set {n['weaponSet']})" if n.get("weaponSet") else "")
                         for n in r.get("notables") or []],
            "ascendancy_nodes": [f"{n['id']}:{n['name']}" for n in r.get("ascendancyNodes") or []],
            "small_nodes": {"total": r.get("smallTotal"),
                            "by_name": dict(sorted((r.get("small") or {}).items(), key=lambda kv: -kv[1])[:12])},
            "jewel_sockets": sockets_out,
            "nearest_unallocated_sockets": [
                {"id": s["id"], "slot": s["slot"], "distance": s["distance"], "path": s["path"],
                 **({"jewel": s["jewel"]} if s.get("jewel") else {})}
                for s in r.get("nearestUnallocatedSockets") or []],
            "unallocated_sockets": r.get("unallocatedSockets"),
            "nearest_empty_socket": r.get("nearestEmptySocket"),
            "points_note": "used = main-tree points; weapon-set points are extra allocations of the same budget "
                           "swapped with the weapon set (PoB's EstimatePlayerProgress)",
            "hint": "value of a node: build_what_if_passives; a jewel in a socket: build_what_if_item(slot=...); "
                    "reachable notables/keystones: build_rank_passives(kinds=...)",
            **self._context(r),
        }
        if r.get("unmodelled"):
            out["unmodelled"] = [f"{u['id']}:{u['name']}: {u['line']}" for u in r["unmodelled"]][:15]
        return out

    async def export(self, build_id: str) -> dict:
        row = self._get(build_id)
        return {"build_id": build_id, "code": codec.encode_xml(row["xml"]), "origin": row["origin"],
                "pob_version": row["pob_version"]}

    async def close(self) -> None:
        if self._worker is not None:
            worker, self._worker = self._worker, None
            worker.abort()
            await asyncio.to_thread(worker.stop)


_ENGINE: PobEngine | None = None


def engine() -> PobEngine:
    global _ENGINE
    if _ENGINE is None:
        _ENGINE = PobEngine()
    return _ENGINE
