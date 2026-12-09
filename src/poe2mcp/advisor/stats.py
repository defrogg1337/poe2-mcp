"""Normalised build stats (BuildStats) from a PoB summary or from numbers the user typed.

The advisor never talks to PoB directly when scoring: everything is judged against this flat
dict, so it works the same whether the numbers came from a loaded build, a pasted PoB summary,
or "I have ~600k dps and capped res". Mapping is tolerant: unknown keys are ignored, missing
keys stay None (None means "unknown", never "zero").
"""

from __future__ import annotations

import re
from typing import Any, TypedDict

ELEMENTS = ("fire", "cold", "lightning")
RES_KEYS = (*ELEMENTS, "chaos")
HIT_TYPES = ("physical", "fire", "cold", "lightning", "chaos")
PLAYSTYLES = ("clear", "bossing")


# Functional form because "class" is a key. movement_speed is a multiplier (1.25 = +25%).
# pob_config: the DPS-relevant part of the PoB config the numbers were computed with
# (enemyIsBoss, stacks...); config_assumptions: the PoB module's verdict on that config
# ({"optimistic_config": bool, "assumptions": [{key, value, default, dps_delta_pct}]}).
BuildStats = TypedDict("BuildStats", {
    "dps": float | None, "ehp": float | None, "life": int | None, "es": int | None,
    "res": dict[str, float | None], "max_hit": dict[str, float | None] | None,
    "movement_speed": float | None, "spirit_unreserved": int | None, "level": int | None,
    "class": str | None, "ascendancy": str | None, "main_skill": str | None,
    "playstyle_hint": str | None, "atlas_progress": str | None, "budget_divine": float | None,
    "armour": float | None, "evasion": float | None,
    "pob_config": dict | None, "config_assumptions": dict | None,
    "dps_inflated": bool,       # set by dps_basis(): DPS from an optimistic config, no estimate
    "ascendancy_free": int | None,
    "chaos_immune": bool | None,  # Chaos Inoculation: chaos damage cannot hurt the build
    "clear": dict | None,         # main-skill clear profile (clear_profile), for advisor.mapsim
}, total=False)


FIELDS = ("dps", "ehp", "life", "es", "res", "max_hit", "movement_speed", "spirit_unreserved",
          "level", "class", "ascendancy", "main_skill", "playstyle_hint", "atlas_progress",
          "budget_divine", "armour", "evasion", "pob_config", "config_assumptions", "ascendancy_free",
          "chaos_immune", "clear")
# Chaos res used for a Chaos Inoculation build: immune, judged as capped (the 75% cap).
CHAOS_IMMUNE_RES = 75.0
# Not echoed in compact(): reported elsewhere (dps_basis, flags, tip filtering).
_NOT_ECHOED = ("pob_config", "config_assumptions", "armour", "evasion", "ascendancy_free", "clear")
# PoB config keys that change the DPS number against a target (shown with boss/farm verdicts).
_DPS_CONFIG_RE = re.compile(r"boss|enemy|stack|charge|shapeshift|demon", re.I)
_DPS_CONFIG_MAX = 8

# PoB output names (poe2mcp.pob.engine.SUMMARY_KEYS), first positive value wins.
_POB_DPS = ("FullDPS", "CombinedDPS", "TotalDPS", "TotalDotDPS")

# User-facing aliases, compared after _nk() normalisation (lowercase, alphanumerics only).
_USER_ALIASES: dict[str, tuple[str, ...]] = {
    "dps": ("dps", "fulldps", "combineddps", "totaldps", "damage"),
    "ehp": ("ehp", "totalehp", "effectivehp", "effectivehealth"),
    "life": ("life", "hp", "maxlife"),
    "es": ("es", "energyshield"),
    "movement_speed": ("movementspeed", "movespeed", "ms"),
    "spirit_unreserved": ("spiritunreserved", "freespirit", "spirit"),
    "level": ("level", "lvl", "characterlevel"),
    "class": ("class", "classname", "charclass"),
    "ascendancy": ("ascendancy", "ascendancyname", "ascend"),
    "main_skill": ("mainskill", "skill"),
    "playstyle_hint": ("playstylehint", "playstyle"),
    "atlas_progress": ("atlasprogress", "atlas", "progress", "stage"),
    "budget_divine": ("budgetdivine", "budget", "divines", "divine"),
}
_RES_ALIASES = {el: (f"{el}res", f"{el}resist", f"{el}resistance", el) for el in RES_KEYS}
_ALL_ELE_ALIASES = ("eleres", "elementalres", "elementalresist", "elementalresistance")
_RES_GROUP_ALIASES = ("res", "resists", "resistances", "resistance")
_MULT = {"k": 1e3, "к": 1e3, "m": 1e6, "м": 1e6, "kk": 1e6, "кк": 1e6, "b": 1e9,
         "млн": 1e6, "mln": 1e6, "mil": 1e6, "million": 1e6, "тыс": 1e3, "thousand": 1e3,
         "млрд": 1e9, "bn": 1e9}
_NUM_RE = re.compile(r"(-?\d+(?:\.\d+)?)(million|thousand|млрд|млн|mln|mil|тыс\w*|bn|kk|кк|k|к|m|м|b)?\.?")
# "1,200,000" / "6,000": every comma group has exactly three digits -> thousands separators.
# A leading "0," group is never a thousands group ("0,600кк" = 0.6M).
_THOUSANDS_RE = re.compile(r"-?[1-9]\d{0,2}(?:,\d{3})+(?:\.\d+)?")
# "6.000" / "600.000" / "1.000.000": a dot as thousands separator (RU/DE typing). A single dot
# group counts only with no unit after it ("1.250M" is 1.25M) and never after a leading 0.
_DOT_THOUSANDS_RE = re.compile(r"-?[1-9]\d{0,2}(?:\.\d{3})+")
_MINUS = str.maketrans({"−": "-"})       # Unicode minus (RU typography): "−5" = -5
# Chaos resistance typed as immunity (Chaos Inoculation): "immune", "CI", "иммун".
_IMMUNE_RE = re.compile(r"^\s*(?:immune|immunity|ci|chaos\s*inoculation|иммун\w*)\s*$", re.I)


def _nk(key: Any) -> str:
    return re.sub(r"[^a-zа-я0-9]", "", str(key).lower())


def parse_number(v: Any) -> float | None:
    """10, 1.5, "600k", "3M", "1,200,000", "75%" -> float; anything else -> None.
    A decimal comma (RU/EU: "0,6кк", "0,600кк", "5,5k", "75,5") is a decimal point unless every
    comma group has exactly three digits after a non-zero head ("6,000", "1,200,000" stay
    thousands separators); a dot works the same way ("6.000", "600.000", "1.000.000" are
    thousands) unless a unit follows a single dot group ("1.250M" = 1.25M). "1.5 млн",
    "300 тыс", "2 million" and a Unicode minus ("−5") work too."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if not isinstance(v, str):
        return None
    s = re.sub(r"[\s  ]", "", v.strip().lower()).replace("%", "").lstrip("~+≈")
    s = s.translate(_MINUS)
    num = re.match(r"-?[\d.,]+", s)
    if num and "," not in num.group(0) and _DOT_THOUSANDS_RE.fullmatch(num.group(0)) \
            and (num.group(0).count(".") > 1 or not s[num.end():].strip(".")):
        s = num.group(0).replace(".", "") + s[num.end():]
    elif num and "," in num.group(0):
        head = num.group(0)
        if _THOUSANDS_RE.fullmatch(head):
            head = head.replace(",", "")
        elif head.count(",") == 1 and "." not in head:
            head = head.replace(",", ".")
        else:
            return None
        s = head + s[num.end():]
    m = _NUM_RE.fullmatch(s)
    if not m:
        return None
    unit = m.group(2) or ""
    if unit.startswith("тыс"):
        unit = "тыс"
    return float(m.group(1)) * _MULT.get(unit, 1.0)


def is_immune(v: Any) -> bool:
    """A typed chaos res that means Chaos Inoculation ('immune', 'CI')."""
    return isinstance(v, str) and bool(_IMMUNE_RE.match(v))


def _int(v: Any) -> int | None:
    n = parse_number(v)
    return round(n) if n is not None else None


def _str(v: Any) -> str | None:
    if isinstance(v, dict):
        v = v.get("name") or v.get("label")
    return v.strip() if isinstance(v, str) and v.strip() else None


def _ms(v: Any) -> float | None:
    """Movement speed as a multiplier: PoB gives 1.25; a user may type 25 (= +25%)."""
    n = parse_number(v)
    if n is None:
        return None
    return round(1 + n / 100, 4) if n > 3 else n


def empty() -> BuildStats:
    out: dict = {k: None for k in FIELDS}
    out["res"] = {k: None for k in RES_KEYS}
    return out  # type: ignore[return-value]


def _norm(d: dict) -> dict[str, Any]:
    return {_nk(k): v for k, v in d.items()}


def _first_positive(n: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for k in keys:
        v = parse_number(n.get(_nk(k)))
        if v is not None and v > 0:
            return v
    return None


# Clear profile (the PoB summary's `clear` block, contract in docs/review/CLEAR_BRIEF.md).
CLEAR_FIELDS = ("skill", "radius_m", "radius_secondary_m", "projectiles", "secondary_projectiles", "chains", "pierce",
                "fork", "split", "hits_per_s", "avg_hit", "dps", "full_dps", "movement_speed_pct", "duration_s",
                "cooldown_s", "clear_index")
# Fallbacks when a summary has no `clear` block: PoB output names (bridge.lua STATS/CLEAR_STATS,
# radii in PoB units, 10 units = 1 m) and names a player may type; first positive value wins.
_CLEAR_FALLBACK: dict[str, tuple[str, ...]] = {
    "avg_hit": ("averagehit", "avghit", "hit"),
    "hits_per_s": ("hitspers", "hitspersecond", "hitspeed", "speed", "attackspeed", "castspeed"),
    "radius_m": ("radiusm", "radius", "aoeradius"),
    "radius_secondary_m": ("radiussecondarym",),
    "projectiles": ("projectiles", "projectilecount"),
    "chains": ("chains", "chainmax"),
    "pierce": ("pierce", "piercecount"),
    "fork": ("fork", "forkcountmax"),
    "split": ("split", "splitcount"),
    "clear_index": ("clearindex",),
    "duration_s": ("durations", "duration"),
    "cooldown_s": ("cooldowns", "cooldown"),
}
_POB_RADIUS = {"radius_m": "areaofeffectradius", "radius_secondary_m": "areaofeffectradiussecondary"}


def clear_profile(summary: dict) -> dict | None:
    """The main skill's clear numbers: the summary's `clear` block (PoB), else what the PoB stats
    or typed stats give (AverageHit, Speed, AreaOfEffectRadius/10, ProjectileCount...). None when
    nothing about offence is known. `basis` says where the numbers came from."""
    if not isinstance(summary, dict):
        return None
    stats = summary.get("stats") if isinstance(summary.get("stats"), dict) else summary
    block = summary.get("clear") if isinstance(summary.get("clear"), dict) else {}
    out: dict[str, Any] = {}
    for f in CLEAR_FIELDS:
        v = block.get(f)
        if f == "skill":
            if _str(v):
                out[f] = _str(v)
        elif parse_number(v) is not None:
            out[f] = parse_number(v)
    from_block = bool(out)
    if _str(block.get("dps_basis")):
        out["dps_basis"] = _str(block.get("dps_basis"))      # "CombinedDPS of <skill> alone"
    if isinstance(block.get("secondary"), list):
        out["secondary"] = [x for x in block["secondary"] if isinstance(x, dict)][:3]
    n = _norm(stats)
    filled = []
    for f, keys in _CLEAR_FALLBACK.items():
        if out.get(f) is None:
            v = _first_positive(n, keys)
            if v is None and f in _POB_RADIUS and (u := _first_positive(n, (_POB_RADIUS[f],))):
                v = u / 10
            if v is not None:
                out[f] = v
                filled.append(f)
    if out.get("dps") is None:
        dps = _first_positive(n, _POB_DPS + ("dps",))
        if dps is not None:
            out["dps"] = dps
    if out.get("movement_speed_pct") is None and (ms := _ms(n.get("effectivemovementspeedmod"))) is not None:
        out["movement_speed_pct"] = round((ms - 1) * 100, 1)
    if not any(out.get(k) for k in ("avg_hit", "dps", "clear_index", "radius_m", "projectiles")):
        return None
    if "skill" not in out and _str(summary.get("main_skill")):
        out["skill"] = _str(summary.get("main_skill"))
    if isinstance(block.get("notes"), list):
        out["notes"] = [str(x) for x in block["notes"]][:3]
    out["basis"] = ("PoB clear block" if from_block and not filled else
                    "PoB clear block + stats" if from_block else "stats (no PoB clear block)")
    return out


def from_pob_summary(summary: dict) -> BuildStats:
    """Map a PoB summary — the `build_summary` tool result ({stats, character, main_skill}) or a
    bare PoB stats dict (FullDPS, TotalEHP, Life, FireResist, ...) — onto BuildStats."""
    out = empty()
    if not isinstance(summary, dict):
        return out
    stats = summary.get("stats") if isinstance(summary.get("stats"), dict) else summary
    n = _norm(stats)
    out["dps"] = _first_positive(n, _POB_DPS)
    minion = stats.get("Minion") or stats.get("minion")
    if out["dps"] is None and isinstance(minion, dict):
        out["dps"] = _first_positive(_norm(minion), _POB_DPS)
    out["ehp"] = parse_number(n.get("totalehp"))
    out["life"] = _int(n.get("life"))
    out["es"] = _int(n.get("energyshield"))
    out["res"] = {el: parse_number(n.get(f"{el}resist")) for el in RES_KEYS}
    hits = {t: parse_number(n.get(f"{t}maximumhittaken")) for t in HIT_TYPES}
    out["max_hit"] = hits if any(v is not None for v in hits.values()) else None
    out["movement_speed"] = _ms(n.get("effectivemovementspeedmod"))
    out["spirit_unreserved"] = _int(n.get("spiritunreserved"))
    out["armour"] = parse_number(n.get("armour"))
    out["evasion"] = parse_number(n.get("evasion"))
    # Chaos Inoculation: PoB sets output.ChaosInoculation and Life = 1 (CalcDefence.lua). The
    # bridge may not export the flag, so Life 1 with an ES pool is read as CI too.
    ci = n.get("chaosinoculation")
    if (ci not in (None, False, 0, "0", "false")
            or (out["life"] == 1 and (out["es"] or 0) > 1)):
        _set_ci(out)
    cfg = summary.get("config")
    if isinstance(cfg, dict):
        rel = {k: v for k, v in cfg.items() if _DPS_CONFIG_RE.search(k) and not k.startswith("quest")}
        out["pob_config"] = dict(list(rel.items())[:_DPS_CONFIG_MAX])
    ca = summary.get("config_assumptions")
    if isinstance(ca, dict):
        out["config_assumptions"] = ca

    top = _norm(summary)
    char = summary.get("character") if isinstance(summary.get("character"), dict) else {}
    out["level"] = _int(char.get("level", top.get("level")))
    out["class"] = _str(char.get("class", top.get("class")))
    out["ascendancy"] = _str(char.get("ascendancy", top.get("ascendancy")))
    out["ascendancy_free"] = _int(char.get("ascendancyFree"))
    out["main_skill"] = _str(summary.get("main_skill") or summary.get("mainSkill"))
    out["clear"] = clear_profile(summary)
    return out


def _set_ci(out: dict) -> None:
    out["chaos_immune"] = True
    out["res"] = {**(out.get("res") or {}), "chaos": CHAOS_IMMUNE_RES}


def from_user(d: dict) -> BuildStats:
    """Stats typed by the user: contract keys, loose aliases ("fire_res", "resists": 75,
    "dps": "600k") and PoB names all work. Elemental res given as one number applies to all
    three elements."""
    out = from_pob_summary(d) if isinstance(d, dict) else empty()
    if not isinstance(d, dict):
        return out
    n = _norm(d)

    def pick(aliases: tuple[str, ...]) -> Any:
        for a in aliases:
            if a in n and n[a] is not None:
                return n[a]
        return None

    num = {"dps": parse_number, "ehp": parse_number, "life": _int, "es": _int,
           "movement_speed": _ms, "spirit_unreserved": _int, "level": _int,
           "budget_divine": parse_number}
    for field, aliases in _USER_ALIASES.items():
        v = pick(aliases)
        if v is None:
            continue
        val = num[field](v) if field in num else _str(v)
        if val is not None:
            out[field] = val  # type: ignore[literal-required]

    res = dict(out["res"])
    group = pick(_RES_GROUP_ALIASES)
    allele = pick(_ALL_ELE_ALIASES)
    if group is not None and not isinstance(group, dict):
        allele = group if allele is None else allele
    if allele is not None and parse_number(allele) is not None:
        for el in ELEMENTS:
            res[el] = parse_number(allele)
    immune = False
    if isinstance(group, dict):
        g = _norm(group)
        for el in RES_KEYS:
            v = next((g[a] for a in (el, *_RES_ALIASES[el]) if a in g), None)
            if parse_number(v) is not None:
                res[el] = parse_number(v)
            elif el == "chaos" and is_immune(v):
                immune = True
    for el in RES_KEYS:
        v = pick(_RES_ALIASES[el][:3])          # "fire_res" etc.; bare "fire" only inside res{}
        if parse_number(v) is not None:
            res[el] = parse_number(v)
        elif el == "chaos" and is_immune(v):
            immune = True
    ci = pick(("chaosinoculation", "ci", "chaosimmune"))
    if ci is True or (isinstance(ci, str) and ci.strip().lower() in ("true", "yes", "1", "да")):
        immune = True
    out["res"] = res
    if immune or out.get("chaos_immune"):
        # A CI build read from PoB keys (Life 1 + ES) keeps chaos at the cap even when the
        # same dict also carries PoB's ChaosResist (CR6-6).
        _set_ci(out)

    mh = d.get("max_hit")
    if isinstance(mh, dict):
        m = _norm(mh)
        out["max_hit"] = {t: parse_number(m.get(t)) for t in HIT_TYPES}
    if out["playstyle_hint"] not in (None, *PLAYSTYLES):
        out["playstyle_hint"] = None
    return out


def merge(base: BuildStats, override: BuildStats) -> BuildStats:
    """`override` values that are known replace `base` (user-typed numbers beat PoB, e.g. when
    PoB's config does not reflect the real character)."""
    def pick(o, b):
        return o if o is not None else b

    out = empty()
    for k in FIELDS:
        if k == "clear":
            b, o = base.get(k) or {}, override.get(k) or {}
            out[k] = ({**b, **{x: v for x, v in o.items() if v is not None},
                       "basis": " + ".join(dict.fromkeys(x["basis"] for x in (b, o) if x.get("basis")))}
                      if b and o else (o or b or None))
        elif k in ("res", "max_hit"):
            b, o = base.get(k) or {}, override.get(k) or {}
            keys = RES_KEYS if k == "res" else HIT_TYPES
            vals = {x: pick(o.get(x), b.get(x)) for x in keys}
            out[k] = vals if k == "res" or any(v is not None for v in vals.values()) else None
        else:
            out[k] = pick(override.get(k), base.get(k))  # type: ignore[literal-required]
    if override.get("dps") is not None:
        # A typed DPS replaces PoB's: PoB's config caveats no longer describe the number.
        out["pob_config"] = out["config_assumptions"] = None
    if out.get("chaos_immune"):
        out["res"]["chaos"] = CHAOS_IMMUNE_RES
    return out


# --- DPS basis: which config the number assumes, and a realistic estimate ---------------------

def _assumption_text(a: dict) -> str:
    pct = parse_number(a.get("dps_delta_pct"))
    s = f"{a.get('key')}={a.get('value')}"
    if a.get("default") is not None:
        s += f" (default {a.get('default')})"
    return s + (f": {pct:+.0f}% DPS" if pct is not None else "")


_BOSS_KEY = re.compile(r"boss", re.I)
ASSUMPTIONS_SHOWN = 5


def dps_basis(stats: BuildStats, for_boss: bool = False) -> tuple[BuildStats, dict | None]:
    """(stats to judge with, how the DPS was obtained). Contract of the PoB module
    (pob.engine.config_assumptions_block): dps_delta_pct is the FullDPS change if that one option
    were at PoB's default, negative = the build's setting inflates DPS; dps_at_defaults is PoB's
    recalculation with all inflating options at default together.

    When the config is optimistic, verdicts use a realistic DPS: dps_at_defaults if PoB gave it,
    else DPS / (1 + sum of the gains g = -d / (100 + d) of the inflating options) — exact for one
    option, additive (so conservative) for several. With no usable deltas the DPS is kept but
    marked inflated (a DPS check never passes on it).
    for_boss: boss-target options (enemyIsBoss...) are realistic in a boss fight, not removed.
    The returned stats carry no config_assumptions, so a second call is a no-op."""
    ca, cfg, dps = stats.get("config_assumptions"), stats.get("pob_config"), stats.get("dps")
    if not ca and not cfg:
        return stats, None
    out: BuildStats = {**stats, "config_assumptions": None}  # type: ignore[typeddict-item]
    info: dict = {"pob_dps": round(dps) if dps is not None else None}
    if cfg:
        info["pob_config"] = cfg
    every = [a for a in (ca or {}).get("assumptions") or [] if isinstance(a, dict)]
    inflating = [a for a in every if (parse_number(a.get("dps_delta_pct")) or 0) < 0
                 or a.get("dps_delta_pct") is None]
    # Options the player set with build_set_config (the PoB module lists them in user_set_keys
    # and flags them user_set): reviewed by the player, so they are the character's real config
    # and stay in (R4-S04: honest Withered/Demonflame values were reset with the rest).
    user = user_set_keys(ca) | {str(a.get("key")) for a in every if a.get("user_set")}
    kept = [a for a in inflating if str(a.get("key")) in user]
    inflating = [a for a in inflating if a not in kept]
    if kept:
        info["kept_as_set_by_you"] = [_assumption_text(a) for a in kept[:ASSUMPTIONS_SHOWN]]
    if not ca or not ca.get("optimistic_config") or dps is None:
        return out, info
    if for_boss:
        if every and all(_BOSS_KEY.search(str(a.get("key"))) for a in inflating):
            return out, info      # only boss-target options inflate: realistic against a boss
        inflating = [a for a in inflating if not _BOSS_KEY.search(str(a.get("key")))]
    if not inflating:
        return out, info          # every inflating option was set by the player: DPS as is
    # One list for the warning and the assumptions (R3: the warning named 4 keys, assumptions 5).
    shown = inflating[:ASSUMPTIONS_SHOWN]
    keys = ", ".join(str(a["key"]) for a in shown if a.get("key")) or "see build_config_options"
    if len(inflating) > len(shown):
        keys += f" +{len(inflating) - len(shown)} more"
    info["optimistic_config"] = True
    info["assumptions"] = [_assumption_text(a) for a in shown]
    combined = ca.get("dps_at_defaults") if isinstance(ca.get("dps_at_defaults"), dict) else {}
    deltas = [d for a in inflating if (d := parse_number(a.get("dps_delta_pct"))) is not None and -100 < d < 0]
    real, how = None, None
    ckeys = [str(k) for k in combined.get("keys") or []]
    all_defaults = parse_number(combined.get("FullDPS"))
    if all_defaults and not (for_boss and any(_BOSS_KEY.search(k) for k in ckeys)) \
            and not user & set(ckeys):
        real, how = all_defaults, "PoB recalculated with those options at default"
        if ckeys and set(ckeys) != {str(a.get("key")) for a in inflating}:
            how = f"PoB recalculated with {', '.join(ckeys)} at default"
    elif deltas:
        real = dps / (1 + sum(-d / (100 + d) for d in deltas))
        how = "DPS / (1 + sum of the per-option gains), from dps_delta_pct"
        if kept:
            how += "; options you set kept"
    if real is not None:
        out["dps"] = real
        info["dps_for_verdicts"] = round(real)
        if all_defaults and round(all_defaults) != round(real):
            info["dps_all_defaults"] = round(all_defaults)
        info["warning"] = (f"PoB DPS {fmt(dps)} rests on an optimistic config ({keys}); verdicts use "
                           f"{fmt(real)} ({how}). If an option is realistic for your character, set it "
                           "with build_set_config (options you set are kept), or pass stats={dps: N}.")
    else:
        out["dps_inflated"] = True
        info["warning"] = (f"PoB DPS {fmt(dps)} rests on an optimistic config ({keys}) and no realistic "
                           "estimate is known: DPS checks are not counted as passed.")
    return out, info


def missing(stats: BuildStats) -> list[str]:
    """Key stats the advisor needs but does not have."""
    out = []
    if stats.get("dps") is None:
        out.append("dps")
    if stats.get("ehp") is None and stats.get("life") is None and stats.get("es") is None:
        out.append("ehp (or life/es)")
    res = stats.get("res") or {}
    out += [f"{el}_res" for el in RES_KEYS if res.get(el) is None]
    return out


def _short(v: float) -> str:
    a = abs(v)
    if a >= 1e6:
        return f"{v / 1e6:.2f}M".replace(".00M", "M")
    if a >= 1e4:
        return f"{v / 1e3:.0f}k"
    return f"{v:.0f}" if float(v).is_integer() or a >= 100 else f"{v:.2f}"


def fmt(v: float | None) -> str:
    return "?" if v is None else _short(v)


def compact(stats: BuildStats) -> dict:
    """Known stats only, for echoing back what the advice was based on."""
    out: dict[str, Any] = {}
    for k in FIELDS:
        if k in _NOT_ECHOED:
            continue
        v = stats.get(k)
        if k == "res":
            r = {el: x for el, x in (v or {}).items() if x is not None}
            if r:
                out["res"] = r
        elif k == "max_hit":
            r = {t: round(x) for t, x in (v or {}).items() if x is not None}
            if r:
                out["max_hit"] = r
        elif v is not None:
            out[k] = round(v) if k in ("dps", "ehp") else v
    return out


def user_set_keys(ca: dict | None) -> set[str]:
    """Config keys the player set with build_set_config, as the PoB module reports them in
    config_assumptions.user_set_keys (a list, or a {key: value} mapping)."""
    raw = (ca or {}).get("user_set_keys")
    if isinstance(raw, dict):
        return {str(k) for k in raw}
    if isinstance(raw, (list, tuple, set)):
        return {str(k) for k in raw if isinstance(k, (str, int))}
    return set()
