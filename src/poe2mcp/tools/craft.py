"""MCP tools of the crafting engine.

Every answer says which patch's rules were used, how trustworthy the mod weights are
(exact / estimated / uniform) and gives a probability *range* from a weight-sensitivity run,
because PoE2 mod weights are not in the game files.

Input is accepted the way players have it: `item_text` (the item copied in game, Ctrl+C or
Ctrl+Alt+C), mods as their in-game lines or affix names, targets as phrases ("life",
"fire res T1-T2", "2 ele res"). Every answer echoes how the input was recognized.
"""

from __future__ import annotations

import asyncio
import itertools
import math
import random
import re
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any

from poe2mcp.craft import engine as E
from poe2mcp.craft import resolve as R
from poe2mcp.craft.model import (CONTESTED, CurrencyDef, ItemState, ModDef, OmenDef, Rules,
                                 diff_rules, load_rules, normalize_patch, unverified)
from poe2mcp.craft.pool import Target, make_context
from poe2mcp.craft.prices import UNITS, PriceTable, fetch_prices, get_price_provider
from poe2mcp.craft.source import get_default_source

WEIGHTS_NOTE = ("PoE2 game files carry no usable mod weights: 'estimated' weights are community "
                "samples (poe2db / Craft of Exile), 'uniform' means equal weights were assumed. "
                "Quote the range, not the nominal number.")
# Share of Monte-Carlo runs that may leave the plan before it is called unreliable / rejected.
LEFT_PLAN_WARN = 0.10
LEFT_PLAN_REJECT = 0.50
# Fewer finished Monte-Carlo runs than this = the reliability check is flagged as weak.
MC_MIN_RUNS = 30
# Share of expected item uses (currency, omens, bases) that must be priced for one cost figure.
HEADLINE_COVERAGE = 0.90
# Model and Monte-Carlo cost disagree when they differ by more than MC_GAP_SE standard errors
# AND by more than MC_GAP_REL of the model cost; the headline then comes from Monte-Carlo.
MC_GAP_SE = 3.0
MC_GAP_REL = 0.10
# More fresh bases than this is not a plan a player can follow (the market has no thousands of
# identical ilvl-82 bases): flagged as impractical.
BASES_PRACTICAL_MAX = 200


# Where the simulation is an approximation or silent (craft_rules_status lists, besides these,
# every currency it cannot simulate at all).
MODELLING_NOTES = [
    "Not simulated (craft_odds/plan refuse them; craft_explain shows the rule): Vaal Orb and "
    "other corruption, Orb of Chance, Fluxes/Solvents, quality currencies and infusers, "
    "sockets (Artificer's), Jeweller's Orbs, Orbs of Sacrifice, Mirror, Hinekora's Lock, "
    "Omen of Putrefaction, Altered Collarbone's otherworldly pool, Liquid Contempt affix limits.",
    "Rolled values are not tracked: Divine Orb is a no-op, tiers are exact.",
    "Desecration: the bone's mod is revealed at once, best of 3 weighted options for the target "
    "(craft_explain on a bone gives the model); lord-mod weights are a uniform guess.",
    "craft_plan: neutral mods are lumped per affix (approximate) unless Whittling/Homogenising "
    "are used; the exact-pool Monte-Carlo checks it and replaces the headline when they differ.",
    "Omens with obtainable:false (drop-disabled / Standard-only) are left out of default plans.",
]


class _Fail(Exception):
    def __init__(self, msg: str, **extra):
        super().__init__(msg)
        self.extra = extra

    def as_dict(self) -> dict:
        return {"error": str(self), **self.extra}


@dataclass
class _Setup:
    rules: Rules
    src: Any
    base: Any
    pool: list[ModDef]
    essence: list[ModDef]
    ilvl: int
    parsed: Any = None


def _rules(patch: str | None, rules_off: list[str] | None = None) -> Rules:
    """load_rules with the tool-facing checks: a patch with no rules ('banana', '9.9') and an
    unknown rules_off name are errors, not a silent fallback / no-op."""
    bad = sorted(set(rules_off or ()) - set(CONTESTED))
    if bad:
        raise _Fail(f"unknown rules_off {bad}; toggleable rules: {sorted(CONTESTED)}")
    try:
        return load_rules(patch, disabled=frozenset(rules_off or ()))
    except ValueError as e:
        raise _Fail(str(e)) from e


def _empty_db_hint(src) -> str | None:
    """On an empty game.db every base is 'unknown': say how to fill it instead (game.db sources
    only; poe2mcp.data.repo owns the wording)."""
    repo = getattr(src, "repo", None)
    if repo is None:
        return None
    try:
        from poe2mcp.data.repo import empty_db_hint
    except ImportError:
        return None
    return empty_db_hint(repo)


def _weights_hint(S: _Setup, summary: dict) -> dict:
    """{'weights_hint': ...} when the data layer knows a remedy: weights never fetched, or
    sampled for another patch. Stale weights keep confidence 'estimated' (mod ids survive a
    data refresh), so the hint must not wait for 'uniform' (audit CR7-2: odds on 0.5-sampled
    weights after a 1.0 refresh came with no warning)."""
    repo = getattr(S.src, "repo", None)
    if repo is None:
        return {}
    try:
        from poe2mcp.data.repo import weights_hint
    except ImportError:
        return {}
    hint = weights_hint(repo)
    return {"weights_hint": hint} if hint else {}


def _base_from_name(src, name: str | None):
    """Base of a Magic item whose plain Ctrl+C text has no base line: its name is
    '<prefix> <Base> <of suffix>' ('Crackling Temple Maul of the Brute'). Only an exact base
    name counts (the repo's fuzzy search would turn 'Crackling Temple Maul' into some base)."""
    if not name:
        return None
    words = re.sub(r"\s+of\s+.*$", "", name.strip()).split()
    for i in range(len(words)):
        cand = " ".join(words[i:])
        b = src.base(cand)
        if b is not None and b.name.lower() == cand.lower():
            return b
    return None


def _setup(base: str | None, ilvl: int | None, patch: str | None, rules_off: list[str] | None,
           item_text: str | None = None) -> _Setup:
    rules = _rules(patch, rules_off)
    src = get_default_source()
    if src is None:
        raise _Fail("game data not available (no .poe2mcp/db/game.db yet); run the ingest first")
    parsed = None
    b = None
    if item_text:
        try:
            parsed = R.parse_item(item_text)
        except R.ResolveError as e:
            raise _Fail(str(e)) from e
        base = base or parsed.base_type
        ilvl = ilvl or parsed.item_level
        if not base and (parsed.rarity or "").lower() == "magic":
            b = _base_from_name(src, parsed.name)
    if not base and b is None:
        raise _Fail("base is required (or item_text with a base type line)")
    if not ilvl:
        raise _Fail("ilvl is required (item_text without 'Item Level:' needs ilvl=...)")
    b = b or src.base(base)
    if b is None and parsed is not None and (parsed.rarity or "").lower() == "magic" \
            and getattr(parsed, "base_from_game_data", False):
        # game.db's guess from the name is not a base of this source (custom/fixture pools)
        b = _base_from_name(src, parsed.name)
    if b is None:
        raise _Fail(_empty_db_hint(src) or f"unknown base '{base}'")
    pool = src.pool(b)
    if not pool:
        raise _Fail(f"no rollable explicit mods known for {b.name}")
    # desecrated-only (Abyssal lord) mods: offered by bones, and valid targets / current mods
    if hasattr(src, "desecrated_pool"):
        pool = pool + src.desecrated_pool(b)
    ess = src.essence_mods() if hasattr(src, "essence_mods") else []
    return _Setup(rules, src, b, pool, ess, int(ilvl), parsed)


def _header(rules: Rules, src) -> dict:
    return {"patch": rules.patch, "patch_detail": rules.patch_detail, "rules_status": rules.status,
            "rules_file": bool(rules.file), "data": src.describe()}


def _cur_status(rules: Rules, cur: CurrencyDef, tier: int) -> dict:
    return {"item": cur.tiers[tier].name, "confidence": cur.confidence, "source": cur.source,
            "origin": cur.origin, **({"conflicts": cur.conflicts} if cur.conflicts else {}),
            **({"notes": cur.notes[:300]} if cur.notes else {})}


def _omen_status(om: OmenDef) -> dict:
    return {"item": om.name, "confidence": om.confidence, "source": om.source, "origin": om.origin,
            **({"conflicts": om.conflicts} if om.conflicts else {}),
            **({"obtainable": False} if not om.obtainable else {})}


def _rules_used(rules: Rules, action: E.Action) -> list[dict]:
    cur = rules.currencies[action.currency_id]
    return [_cur_status(rules, cur, action.tier)] + [_omen_status(rules.omens[o])
                                                     for o in action.omen_ids]


def _unobtainable(rules: Rules, actions) -> list[str]:
    return sorted({rules.omens[o].name for a in actions for o in a.omen_ids
                   if not rules.omens[o].obtainable})


def _action_notes(S: _Setup, act: E.Action) -> list[str]:
    """What the player must know about how this action was modelled."""
    notes = []
    steps = E.compile_steps(S.rules, S.base, act)
    if any(isinstance(st, E.AddDesecrated) for st in steps):
        notes.append(E.REVEAL_NOTE)
    bad = _unobtainable(S.rules, [act])
    if bad:
        notes.append(f"{bad} no longer drop in leagues (drop-disabled or Standard-only "
                     "exchange): the result assumes you already own them")
    return notes


def _mod_label(im) -> str:
    # The engine's `crafted` flag marks a mod an essence (or alloy / liquid emotion) added: it
    # only feeds the contested one-such-mod-per-item limit (craft_rules global_limits
    # crafted_mods_max, "whether essence mods count as 'crafted' is community-reported").
    # PoE2 has no crafting bench and shows no "(crafted)" tag, so the label names the source.
    flags = [f for f, v in (("fractured", im.fractured), ("essence", im.crafted),
                            ("desecrated", im.desecrated)) if v]
    if im.mod.lord in ("ulaman", "amanamu", "kurgal"):
        flags.append(im.mod.lord.title())
    tier = f" T{im.mod.tier}" if im.mod.tier and im.mod.members == 1 else ""
    return f"[{im.mod.affix[0].upper()}] {im.mod.text}{tier}" + (f" ({','.join(flags)})" if flags else "")


def _describe(state: ItemState) -> dict:
    counts = Counter(_mod_label(im) for im in state.mods)
    return {"rarity": state.rarity,
            "mods": [f"{k} x{n}" if n > 1 else k for k, n in counts.items()]}


# Catalyst quality types whose mod tag is named differently in the game data.
_CATALYST_TAG = {"armour_evasion_and_energy_shield": "defences"}


def _catalyst_kind(rules: Rules, catalyst: str | None) -> str | None:
    """Catalyst name ("Tul's Catalyst", "Refined Tul's Catalyst") or quality type ("cold") ->
    the mod tag the quality favours."""
    if not catalyst:
        return None
    kinds: dict[str, str] = {}
    for cur in rules.currencies.values():
        if cur.family != "catalyst":
            continue
        for t in cur.tiers:
            for op in t.ops:
                if op.get("op") == "set_quality" and str(op.get("type", "")).startswith("catalyst:"):
                    k = str(op["type"]).split(":", 1)[1]
                    kinds[t.name.lower()] = k
                    kinds.setdefault(k, k)
    found = rules.find_currency(catalyst)
    key = found[0].tiers[found[1]].name.lower() if found else catalyst.strip().lower()
    kind = kinds.get(key) or (key if not kinds else None)
    if kind is None:
        valid = sorted({v for v in kinds.values()})
        raise _Fail(f"unknown catalyst '{catalyst}'; give a catalyst name (e.g. \"Tul's "
                    f"Catalyst\") or a quality type: {valid}")
    return _CATALYST_TAG.get(kind, kind)


def _item(S: _Setup, current_mods, rarity, quality, catalyst) -> tuple[ItemState, list[dict]]:
    """Start item from item_text (unless current_mods override it) or current_mods, plus how
    each mod was recognized."""
    catalyst = _catalyst_kind(S.rules, catalyst)
    recognized: list[dict] = []
    corrupted = False
    if S.parsed is not None and current_mods is None:
        try:
            specs, recognized, bad = R.mods_from_parsed(S.parsed, S.pool, S.essence)
            rarity = rarity or R.rarity_of(S.parsed)
        except R.ResolveError as e:
            raise _Fail(str(e)) from e
        if bad:
            raise _Fail("some mods of item_text could not be matched to this base's pool; pass "
                        "them as current_mods (mod id, affix name or line)",
                        recognized=recognized, unresolved=bad)
        quality = quality or S.parsed.quality or 0
        corrupted = S.parsed.corrupted
    else:
        specs = []
        for spec in current_mods or []:
            key = spec if isinstance(spec, str) else (spec.get("id") if isinstance(spec, dict)
                                                      else None)
            if isinstance(key, str):
                # any format the craft tools print: '[P] text T3 (essence)', exact tier text,
                # 'a / b' hybrids, 'Group T3' (R4-S05)
                ms = R.parse_mod_spec(key)
                try:
                    mm = R.find_mod(S.pool, ms.line, ms.affix, ms.tier, extra=S.essence)
                except R.ResolveError as e:
                    raise _Fail(str(e), recognized=recognized) from e
                if mm.mod.id != key:
                    recognized.append({"input": key, "mod_id": mm.mod.id, "text": mm.mod.text,
                                       "tier": mm.mod.tier, "how": mm.how,
                                       **({"flags": sorted(ms.flags)} if ms.flags else {})})
                spec = {**ms.flags, **(spec if isinstance(spec, dict) else {}), "mod": mm.mod}
                spec.pop("id", None)
            specs.append(spec)
    try:
        item = E.build_item(S.pool, S.ilvl, specs, rarity, S.rules, S.base, quality or 0, catalyst,
                            corrupted)
    except E.CraftError as e:
        raise _Fail(str(e), recognized=recognized) from e
    return item, recognized


def _target(S: _Setup, specs) -> tuple[Target, list[dict]]:
    # essence-only mods are valid targets (an essence guarantees them)
    pool = S.pool + S.essence
    try:
        tr = R.resolve_targets(pool, specs)
    except R.ResolveError as e:
        raise _Fail(str(e)) from e
    tgt = Target(tuple(tr.clauses))
    missing = E.unmatched_clauses(tgt, pool, S.ilvl)
    if missing:
        raise _Fail(f"no mod on {S.base.name} at ilvl {S.ilvl} matches: {missing}",
                    recognized=tr.recognized)
    return tgt, tr.recognized


def _action(S: _Setup, currency, omens, guaranteed_mod=None) -> E.Action:
    g = E.resolve_mod(S.pool + S.essence, guaranteed_mod) if guaranteed_mod else None
    act = E.resolve_action(S.rules, currency, omens or [], S.base, S.pool, g, S.essence)
    E.compile_steps(S.rules, S.base, act)          # raises NotSimulatable with the reason
    return act


def _round(x: float) -> float:
    return round(float(x), 5)


def _recognized(item_rec: list[dict], target_rec: list[dict] | None = None) -> dict:
    out = {}
    if item_rec:
        out["item"] = item_rec
        amb = [r["line"] for r in item_rec if "ambiguous" in r]
        checks = []
        if amb:
            checks.append(f"{amb} could be a prefix or a suffix; the first fit was used. Paste "
                          "the Ctrl+Alt+C text or pass current_mods to be exact")
        hyb = [r["line"] for r in item_rec if "check" in r]
        if hyb:
            checks.append(f"{hyb} were read as one hybrid mod (their values fit one hybrid "
                          "tier); if they are separate mods, pass current_mods")
        if checks:
            out["check"] = "; ".join(checks)
    if target_rec:
        out["target"] = target_rec
    return out


def register(mcp) -> None:
    @mcp.tool()
    async def craft_odds(currency: str, target: list[dict[str, Any] | str],
                         base: str | None = None, ilvl: int | None = None,
                         item_text: str | None = None, omens: list[str] | None = None,
                         current_mods: list[str | dict[str, Any]] | None = None,
                         rarity: str | None = None, guaranteed_mod: str | None = None,
                         quality: int = 0, catalyst: str | None = None,
                         patch: str | None = None, rules_off: list[str] | None = None) -> dict:
        """Probability that ONE use of currency (+ omens) makes the item meet the target.
        Item: item_text (copied in game) or base ("Gold Ring") + ilvl + current_mods (mod ids, affix
        names, lines with the rolled value or the tier range, the tools' own "[P] text T3 (flags)",
        "Group T3", hybrids as "a / b"; dicts {"id"|"group"+"tier",
        "fractured"|"essence"|"desecrated": true}). Lord (Abyssal) mods count as desecrated.
        currency: "Greater Exalted Orb", essences...; omens: ["Omen of Dextral Exaltation"].
        target (ALL must hold): "life", "fire res T1-T2", "2 ele res", "ele res >= 80", mod line,
        affix or group, or {"group", "max_tier"} / {"text"|"stat", "affix", "min"} /
        {"any_of": [...], "count": N} / {"total": "res", "min": N}.
        Mod weights are estimates: report the {low, high} range, not the nominal value."""
        try:
            S = _setup(base, ilvl, patch, rules_off, item_text)
            tgt, trec = _target(S, target)
            item, irec = _item(S, current_mods, rarity, quality, catalyst)
            act = _action(S, currency, omens, guaranteed_mod)
            res = await asyncio.to_thread(E.odds, S.rules, S.base, S.pool, item, act, tgt)
        except _Fail as e:
            return e.as_dict()
        except (E.CraftError, E.NotSimulatable) as e:
            return {"error": str(e)}
        out = _header(S.rules, S.src)
        out.update(
            base=S.base.name, ilvl=S.ilvl, item=_describe(item), action=act.label,
            target=tgt.describe(), recognized=_recognized(irec, trec),
            probability={"nominal": _round(res.probability), "low": _round(res.low),
                         "high": _round(res.high), "method": res.method,
                         **({"stderr": _round(res.stderr)} if res.method != "exact" else {}),
                         "target_already_met_before": bool(res.already)},
            sensitivity={k: _round(v) for k, v in res.scenarios.items()},
            weights_confidence=res.weights_confidence, rules=_rules_used(S.rules, act),
            note=WEIGHTS_NOTE)
        if act.guaranteed is not None:
            out["guaranteed_mod"] = _guaranteed_desc(act.guaranteed)
        notes = _action_notes(S, act)
        if notes:
            out["model_notes"] = notes
        out.update(_weights_hint(S, res.weights_confidence))
        if S.rules.warnings:
            out["rules_warnings"] = S.rules.warnings[:5]
        return out

    @mcp.tool()
    async def craft_apply_preview(currency: str, base: str | None = None, ilvl: int | None = None,
                                  item_text: str | None = None, omens: list[str] | None = None,
                                  current_mods: list[str | dict[str, Any]] | None = None,
                                  rarity: str | None = None, guaranteed_mod: str | None = None,
                                  quality: int = 0, catalyst: str | None = None, top: int = 10,
                                  patch: str | None = None,
                                  rules_off: list[str] | None = None) -> dict:
        """Top outcomes of one currency (+ omens) use on an item, with probabilities (ranges).
        Item args as in craft_odds."""
        try:
            S = _setup(base, ilvl, patch, rules_off, item_text)
            item, irec = _item(S, current_mods, rarity, quality, catalyst)
            act = _action(S, currency, omens, guaranteed_mod)
            res = await asyncio.to_thread(_preview, S.rules, S.base, S.pool, item, act)
        except _Fail as e:
            return e.as_dict()
        except (E.CraftError, E.NotSimulatable) as e:
            return {"error": str(e)}
        dist, method, ctx = res
        before = Counter(_mod_label(im) for im in ctx.projection.project_item(item).mods)
        rows = []
        for s, p in sorted(dist.items(), key=lambda kv: -kv[1])[:max(1, min(top, 50))]:
            after = Counter(_mod_label(im) for im in s.mods)
            rows.append({"p": _round(p), "rarity": s.rarity,
                         "added": sorted((after - before).elements()),
                         "removed": sorted((before - after).elements())})
        out = _header(S.rules, S.src)
        out.update(base=S.base.name, ilvl=S.ilvl, item=_describe(item), action=act.label,
                   recognized=_recognized(irec), method=method,
                   distinct_outcomes=len(dist), outcomes=rows,
                   weights_confidence=E.weights_summary(S.pool, S.ilvl, lambda m: ())["pool"],
                   rules=_rules_used(S.rules, act), note=WEIGHTS_NOTE)
        if act.guaranteed is not None:
            out["guaranteed_mod"] = _guaranteed_desc(act.guaranteed)
        notes = _action_notes(S, act)
        if notes:
            out["model_notes"] = notes + (["no target given: the kept option is shown as a single "
                                           "weighted draw (pass target to craft_odds)"]
                                          if E.REVEAL_NOTE in notes else [])
        return out

    @mcp.tool()
    async def craft_plan(target_mods: list[dict[str, Any] | str], base: str | None = None,
                         ilvl: int | None = None, item_text: str | None = None,
                         budget: float | None = None,
                         current_mods: list[str | dict[str, Any]] | None = None,
                         rarity: str | None = None,
                         currencies: list[str] | dict[str, float] | None = None,
                         guaranteed_mods: dict[str, str] | None = None,
                         prices: dict[str, float] | None = None, price_unit: str = "exalted",
                         base_cost: float | None = None, allow_restart: bool | None = None,
                         keep_current: bool | None = None, ssf: bool = False,
                         mc_runs: int = 300, effort: str = "normal", max_seconds: float = 15.0,
                         patch: str | None = None, rules_off: list[str] | None = None) -> dict:
        """Cheapest expected crafting plan to target mods: first action, steps, cost, MC check.
        Item as in craft_odds (default: fresh normal base); target_mods as craft_odds target,
        plus "ele res >= 80" / {"total": "res", "min": 100} (total resistance).
        YOUR item (item_text/current_mods): its mods are kept (keep_current, default true) and no
        fresh base is used (allow_restart default false): the plan fills the open affixes;
        single_use_odds gives P(hit) per single use. allow_restart=true discards them on a miss.
        Prices come from poe.ninja; `prices` {name: value} overrides, in price_unit
        (exalted|divine|chaos), as do base_cost and budget. Unpriced actions are left out unless
        listed in `currencies` ("Exalted Orb + Omen of Dextral Exaltation"; bare omens join every
        listed currency, alone and combined). Owned stock: currencies=["12 Exalted Orb", ...] or
        {"Exalted Orb": 12} -> owned report and p_within_owned. ssf=true: no market prices are
        fetched; with counts the cost is the share of your stock used. Default set adds
        desecration (bones, lord omens, Necromancy, Echoes, Omen of Light) for lord-mod targets.
        guaranteed_mods: {essence: mod id/line} if unresolved.
        effort: fast|normal|thorough; max_seconds: wall-time budget. Probabilities/costs are
        ranges; headline is null when < 90% of uses are priced (use priced_cost +
        unpriced_counts); when the exact-pool Monte-Carlo disagrees with the model, headline = MC.
        Omens that no longer drop are planned only when listed in currencies.
        patch: "0.5" / "1.0" (full versions like "0.5.5.10" accepted)."""
        t0 = time.monotonic()
        max_seconds = min(max(float(max_seconds), 3.0), 120.0)
        end = t0 + max_seconds

        def at(frac: float) -> float:
            return t0 + frac * max_seconds

        if effort not in E.EFFORTS:
            return {"error": f"effort must be one of {list(E.EFFORTS)}"}
        if price_unit not in UNITS:
            return {"error": f"price_unit must be one of {list(UNITS)}"}
        warnings: list[str] = []
        timings: dict[str, float] = {}
        skipped: list[dict] = []
        owned: dict[str, float] = {}
        kept: list[str] = []
        fracture_try: list[E.Action] = []
        try:
            S = _setup(base, ilvl, patch, rules_off, item_text)
            tgt, trec = _target(S, target_mods)
            start, irec = _item(S, current_mods, rarity, 0, None)
            own_item = bool(start.mods)
            if own_item and keep_current is not False:
                # R4-S02: 'craft the missing suffix' restarted on a fresh base and threw away
                # four T2 mods. The player's mods are part of the target unless they say not.
                tgt, kept = _keep_target(S, tgt, start)
            if allow_restart is None:
                allow_restart = not own_item
            elif allow_restart and own_item:
                warnings.append(f"allow_restart=true: on a miss the plan may start over on a "
                                f"fresh {S.base.name}, discarding the {len(start.mods)} mods of "
                                "your item")
            ess_cands: list[tuple[int, E.Action]] = []
            cur_names, owned = _owned_currencies(S, currencies)
            if cur_names is not None and not cur_names:
                raise _Fail("currencies lists nothing you own (all counts are 0)")
            if cur_names:
                actions, skipped = _actions_from_spec(S, cur_names, guaranteed_mods or {})
            else:
                # Default set narrowed to the target: no Sinistral/Dextral omens for a side the
                # target has no mod on, bones when a target mod is desecrated-only, Fracturing
                # Orb on thorough, plus the essences that guarantee a target mod (chosen after
                # pricing). Your own item with mods worth locking: a second search with the
                # Fracturing Orb runs if time is left (fracture_try).
                actions = E.default_plan_actions(S.rules, S.base, S.pool, True, effort, tgt,
                                                 ilvl=S.ilvl)
                ess_cands = E.target_essences(S.rules, S.base, S.pool, tgt, S.essence)
                if effort != "thorough" and _fracture_default(effort, start):
                    fracture_try = _fracture_actions(S)
                if guaranteed_mods:
                    warnings.append("guaranteed_mods only applies to essences listed in "
                                    "`currencies`; ignored")
        except _Fail as e:
            return e.as_dict()
        except (E.CraftError, E.NotSimulatable) as e:
            return {"error": str(e)}
        currencies = cur_names
        for sk in skipped:
            warnings.append(f"left out '{sk['currency']}': {sk['why']}")
        bad_omens = _unobtainable(S.rules, actions)
        if bad_omens:
            warnings.append(f"{bad_omens} no longer drop in leagues (drop-disabled or "
                            "Standard-only exchange): planned only because listed in currencies")

        # ---- prices (currencies, then the base)
        tp = time.monotonic()
        # SSF: market prices mean nothing to the player and must not leak into the answer
        # (R4-S11: Standard poe.ninja prices costed a self-found craft)
        provider = None if ssf else get_price_provider()
        names = sorted({n for a in actions for n in a.items(S.rules)} | {"Exalted Orb"}
                       | {n for _, a in ess_cands for n in a.items(S.rules)}
                       | {n for a in fracture_try for n in a.items(S.rules)})
        fam = {t.name: c.family for c in S.rules.currencies.values() for t in c.tiers if c.family}
        # The base lookup (poe.ninja rarely lists bases: it walks every category, 17 s cold in
        # R3-A) runs alongside the currency prices, not after them: it used to eat ~3 s of the
        # planner's budget.
        base_task = None
        if base_cost is None and (prices or {}).get(S.base.name) is None and provider is not None:
            base_task = asyncio.create_task(_base_price(provider, S.base.name, price_unit,
                                                        at(0.2) - time.monotonic()))
        table = await fetch_prices(names, provider, price_unit, prices, fam,
                                   timeout=max(0.5, min(8.0, at(0.28) - time.monotonic())))
        unknown_user = sorted(set(prices or {}) - set(names) - {S.base.name})
        if unknown_user:
            warnings.append(f"prices given for items not used by any considered action: "
                            f"{unknown_user[:8]}")
        priced_mode = bool(table.values)
        base_price: tuple[float, str] | None = None
        if base_cost is not None:
            base_price = (float(base_cost), "user")
        elif (prices or {}).get(S.base.name) is not None:
            base_price = (float(prices[S.base.name]), "user")
        elif priced_mode and base_task is not None:
            base_price = await base_task
        if base_task is not None and not base_task.done():
            base_task.cancel()
        timings["prices_s"] = round(time.monotonic() - tp, 2)

        dropped: list[E.Action] = []
        essences = _pick_essences(ess_cands, table if priced_mode else None, S.rules)
        if owned and not priced_mode:
            # What a self-found player pays is a share of what they hold: one use of an item
            # they own 12 of costs 1/12, so the plan leans on what they have plenty of.
            basis = "share of owned stock"
            top = max(owned.values())
            share = {n: 1.0 / c for n, c in owned.items() if c > 0}
            plenty = 1.0 / top if top > 0 else 1.0
            costs = [sum(share.get(n, plenty) for n in a.items(S.rules)) for a in actions]
            restart = 0.0 if base_price is None else base_price[0]
            unlisted = sorted({n for a in actions for n in a.items(S.rules)} - set(owned))
            warnings.append(
                "cost = share of your stock used (1 use of an item you own N of = 1/N)"
                + (f"; items without a count ({unlisted[:6]}) count as plentiful as your "
                   "largest stack" if unlisted else "")
                + ("; fresh bases are treated as free drops (pass base_cost to change)"
                   if allow_restart and base_price is None else ""))
        elif not priced_mode:
            basis = "uses"
            if not currencies:
                actions = E.default_plan_actions(S.rules, S.base, S.pool, False, target=tgt,
                                                 ilvl=S.ilvl) + essences
            warnings.append(("ssf: no market prices fetched" if ssf else
                             "no prices available (no live source, none given)")
                            + ": cost is the number of items used, NOT currency; only base-tier "
                            "currencies without omens considered; pass prices={...} (value to "
                            "you) or currencies=[...] to widen")
            costs = [float(len(a.items(S.rules))) for a in actions]
            restart = 1.0 if base_price is None else base_price[0]
        else:
            basis = price_unit
            known = [v for v in table.values.values() if v > 0]
            eps = 1e-3 * min(known) if known else 1e-6
            if not currencies:
                actions = actions + essences
            priced = [a for a in actions if all(table.get(n) is not None for n in a.items(S.rules))]
            dropped = [a for a in actions if a not in priced]
            if not currencies:
                actions = priced
            else:
                dropped = []          # listed explicitly: planned (at ~0), not left out
            costs = [sum(table.get(n) if table.get(n) is not None else eps
                         for n in a.items(S.rules)) for a in actions]
            # an unknown base price is planned at 0 and reported (bases_needed), never hidden
            restart = base_price[0] if base_price is not None else 0.0
        restart_cost = float(restart) if allow_restart else None

        # ---- plan (retry with a smaller action set when the time budget is exceeded)
        tpl = time.monotonic()
        tried: list[str] = []
        try:
            res, used_effort = await asyncio.to_thread(
                _plan_with_budget, S, start, tgt, actions, costs, restart_cost, effort,
                bool(currencies), [(at(0.42), at(0.52)), (at(0.6), at(0.66)), (at(0.72), at(0.76))],
                tried, at(0.8))
            if (not res.feasible and priced_mode and dropped and not currencies
                    and time.monotonic() < at(0.55)):
                # only unpriced actions could do it: plan with them at ~0 and say so
                actions = actions + dropped
                costs = costs + [sum(table.get(n) if table.get(n) is not None else eps
                                     for n in a.items(S.rules)) for a in dropped]
                res, used_effort = await asyncio.to_thread(
                    _plan_with_budget, S, start, tgt, actions, costs, restart_cost, effort,
                    False, [(at(0.62), at(0.7)), (at(0.72), at(0.76))], tried, at(0.8))
                if res.feasible:
                    dropped = []
        except E.StateLimit as e:
            return _too_slow(S, e, tried, tgt, ess_cands, currencies, max_seconds,
                             _recognized(irec, trec), round(time.monotonic() - t0, 1))
        fracture_note = None
        if fracture_try and res.feasible and time.monotonic() < at(0.45):
            # deliberate fracture: lock one of your mods before the risky steps (random among
            # the fracturable mods). Its own search, so the main plan never waits on its ~5x
            # state space; kept only when cheaper.
            fa = [a for a in fracture_try if a not in res.actions]
            fc = [sum(table.get(n) if table.get(n) is not None else math.inf
                      for n in a.items(S.rules)) if priced_mode else float(len(a.items(S.rules)))
                  for a in fa]
            fa = [a for a, c in zip(fa, fc, strict=True) if math.isfinite(c)]
            fc = [c for c in fc if math.isfinite(c)]
            if fa and min(fc) >= res.expected_cost:
                fracture_note = (f"Fracturing Orb not tried: one costs {min(fc):g} "
                                 f"{basis if priced_mode else 'uses'}, more than the whole plan")
                fa = []
            if fa:
                try:
                    alt = await asyncio.to_thread(
                        E.plan, S.rules, S.base, S.pool, start, tgt, list(res.actions) + fa,
                        list(res.costs) + fc, restart_cost, deadline=at(0.58),
                        solve_deadline=at(0.64), final_deadline=at(0.68))
                    if alt.feasible and alt.expected_cost < res.expected_cost * 0.999:
                        res = alt
                        fracture_note = ("Fracturing Orb (locks one of your mods) made the plan "
                                         "cheaper")
                    else:
                        fracture_note = "Fracturing Orb considered: no cheaper with it"
                except E.StateLimit:
                    fracture_note = ("Fracturing Orb not considered: its search did not fit the "
                                     "budget")
        timings["plan_s"] = round(time.monotonic() - tpl, 2)
        truncated: list[str] = []
        if used_effort != effort:
            truncated.append(f"time budget: '{effort}' did not fit, planned with a smaller "
                             f"action set ({used_effort}; tried {', '.join(tried)}). Pass "
                             "currencies=[...] or raise max_seconds for the full search")
        if res.note:
            truncated.append(res.note)
        out = _header(S.rules, S.src)
        out.update(base=S.base.name, ilvl=S.ilvl, start=_describe(start), target=tgt.describe(),
                   recognized=_recognized(irec, trec), cost_basis=basis)
        if kept:
            out["kept_mods"] = kept
            out["keep_note"] = ("your item's mods are kept as part of the target and no fresh "
                                "base is used; keep_current=false / allow_restart=true to change")
        if skipped:
            out["skipped_currencies"] = skipped
        if not res.feasible:
            out.update(feasible=False, reason=res.reason, seconds=round(time.monotonic() - t0, 1))
            hint = _infeasible_hint(S, start, tgt, actions, res, bool(currencies))
            if hint:
                out["hint"] = hint
            _price_report(out, table, priced_mode, dropped, None, S.rules)
            if owned:
                out["owned"] = _owned_report(owned, {})
            if warnings:
                out["warnings"] = warnings
            return _finite(out)

        # ---- sensitivity (same policy, other weights) and Monte-Carlo, inside the budget
        ts = time.monotonic()
        scen = await asyncio.to_thread(_sensitivity, S, tgt, res, at(0.82))
        timings["sensitivity_s"] = round(time.monotonic() - ts, 2)
        if any(v is None for v in scen.values()):
            truncated.append("some weight-sensitivity scenarios skipped (time budget)")
        tm = time.monotonic()
        mc = await asyncio.to_thread(E.monte_carlo_plan, S.rules, S.base, S.pool, start, tgt,
                                     res, mc_runs, 7, budget, 300_000, end - 0.6,
                                     owned or None) \
            if mc_runs > 0 else {}
        timings["monte_carlo_s"] = round(time.monotonic() - tm, 2)
        if mc and mc.get("runs", 0) < mc.get("requested", 0):
            truncated.append(f"Monte-Carlo ran {mc.get('runs', 0)} of {mc.get('requested')} "
                             "runs (time budget / step cap)")
        vals = [res.expected_cost] + [v for v in scen.values() if v is not None]
        rel = _reliability(res, mc)
        mc_uses = mc.pop("expected_uses", None) if mc else None
        cost = {"nominal": round(res.expected_cost, 3), "low": round(min(vals), 3),
                "high": round(max(vals), 3), "unit": basis}
        uses = res.expected_uses
        # Only a sound simulation replaces the model: runs that left the plan are dropped from
        # the MC mean (the long, expensive ones), and a few finished runs are noise (CR3-06).
        from_mc = (rel.get("model_vs_monte_carlo") == "disagree" and mc_uses is not None
                   and rel["verdict"] == "ok" and not rel.get("weak_check")
                   and res.expected_cost > 0)
        if from_mc:
            # the headline must not contradict the simulation on the exact pool: MC mean with
            # its 95 % CI, widened by the weight-sensitivity ratios of the model
            m, se = mc["mean_cost"], mc.get("stderr") or 0.0
            lo_r, hi_r = min(vals) / res.expected_cost, max(vals) / res.expected_cost
            cost = {"nominal": round(m, 3), "low": round(max(0.0, m - 1.96 * se) * lo_r, 3),
                    "high": round((m + 1.96 * se) * hi_r, 3), "unit": basis}
            uses = mc_uses
        out.update(
            feasible=rel["verdict"] != "rejected",
            first_action=_first_action(res),
            steps=_chain(res, S.rules, table if priced_mode else None),
            sensitivity={k: (round(v, 3) if v is not None else None) for k, v in scen.items()},
            expected_uses=uses, monte_carlo=mc, reliability=rel,
            model=(f"MDP over {res.ctx.projection.mode} states (target-relevant mods exact"
                   + (", other mods counted per affix, availability = expected weight left "
                      "after weight-proportional draws" if res.ctx.projection.mode == "lumped"
                      else ", every mod group kept (levels/tags matter)")
                   + "); Monte-Carlo runs the policy on the exact pool; sensitivity = this "
                     "policy's cost under other weights"),
            states=res.n_states, actions_considered=len(res.actions), effort=used_effort,
            weights_confidence=E.weights_summary(S.pool, S.ilvl, res.ctx.sig), note=WEIGHTS_NOTE)
        out.update(_weights_hint(S, out["weights_confidence"]))
        if fracture_note:
            out["fracture"] = fracture_note
        if from_mc:
            out["headline_source"] = "monte_carlo"
            out["model_expected_cost"] = {"nominal": round(res.expected_cost, 3),
                                          "low": round(min(vals), 3), "high": round(max(vals), 3),
                                          "unit": basis, "expected_uses": res.expected_uses}
        if rel["verdict"] == "rejected":
            out["reason"] = rel["explanation"]
        _cost_report(out, S, uses, start, table, priced_mode, base_price, cost, basis)
        _price_report(out, table, priced_mode, dropped, res, S.rules)
        if owned:
            out["owned"] = _owned_report(owned, uses)
            if mc.get("p_within_owned") is not None:
                out["p_within_owned"] = mc["p_within_owned"]
            short = [n for n, r in out["owned"].items() if not r["enough_on_average"]]
            if short:
                warnings.append(f"on average the plan needs more {short} than you own: "
                                f"p_within_owned={mc.get('p_within_owned')} is the chance your "
                                "stock is enough")
        if start.mods and time.monotonic() < end - 0.3:
            shots = await asyncio.to_thread(_single_use_odds, S, start, tgt, actions, costs,
                                            end - 0.3)
            if shots:
                out["single_use_odds"] = shots
                best = min((s["cost_per_hit"] for s in shots
                            if s.get("cost_per_hit") is not None), default=None)
                if best is not None and res.expected_cost > 10 * best:
                    out["single_use_note"] = (
                        "the plan's expected cost is far above a single try: it pays to REPAIR "
                        "misses (annulments can hit the mods you keep). If you can accept a "
                        "miss, single_use_odds is the realistic choice: P(hit) per use and "
                        "cost per expected hit")
        if rel["verdict"] in ("unreliable", "weak") or from_mc:
            warnings.append(rel["explanation"])
        if any(isinstance(st, E.AddDesecrated) for a in res.actions
               for st in E.compile_steps(S.rules, S.base, a)):
            out["model_notes"] = [E.REVEAL_NOTE]
        took = time.monotonic() - t0
        if took > max_seconds:
            truncated.append(f"ran {took:.1f} s for max_seconds={max_seconds:g} (machine under "
                             "load: some step could not be cut short)")
        if truncated:
            out["truncated"] = truncated
        if warnings:
            out["warnings"] = warnings
        out["timings"] = {**timings, **res.stats}
        out["seconds"] = round(time.monotonic() - t0, 1)
        out["max_seconds"] = max_seconds
        return _finite(out)

    @mcp.tool()
    def craft_explain(name: str, base: str | None = None, patch: str | None = None) -> dict:
        """Rule of a currency/essence/omen: pipeline, preconditions, confidence, simulatable.
        base: the mod an essence adds on that base. patch: "0.5" / "1.0" (or a full version)."""
        try:
            rules = _rules(patch)
        except _Fail as e:
            return e.as_dict()
        found = rules.find_currency(name)
        out = {"patch": rules.patch, "patch_detail": rules.patch_detail,
               "rules_status": rules.status}
        if found:
            cur, t = found
            spec = cur.tiers[t]
            out.update(kind="currency", id=cur.id, name=spec.name, family=cur.family,
                       tiers=[{"name": x.name, "min_mod_level": _min_level(x)} for x in cur.tiers],
                       applies_to=spec.applies_to, preconditions=spec.preconditions,
                       pipeline=[_op_text(o, spec.min_mod_level) for o in spec.ops],
                       omen_hooks=[rules.omens[h].name if h in rules.omens else h
                                   for h in spec.omen_hooks],
                       confidence=cur.confidence, source=cur.source, origin=cur.origin,
                       simulatable=E.simulatable(rules, cur, t) or "yes")
            refs = E.guaranteed_refs(spec)
            if refs:
                out["guaranteed_mod_by_item_class"] = [
                    {"classes": r.get("classes") or r.get("jewel"), "mod": r.get("text")}
                    for r in refs[:20]]
                if base:
                    out["on_base"] = _essence_on_base(rules, spec, base)
            if cur.notes:
                out["notes"] = cur.notes
            if cur.conflicts:
                out["conflicts"] = cur.conflicts
            if cur.id == "chaos_orb":
                out["poe1_trap"] = "PoE2 Chaos Orb is remove-one + add-one, NOT a full reroll."
            if cur.family == "desecration_bone" and out["simulatable"] == "yes":
                out["model"] = E.REVEAL_NOTE
            return out
        om = rules.find_omen(name)
        if om:
            out.update(kind="omen", id=om.id, name=om.name, modifies=om.modifies, effect=om.effect,
                       confidence=om.confidence, source=om.source, origin=om.origin,
                       obtainable=om.obtainable,
                       simulatable=E.omen_simulatable(rules, om) or "yes",
                       stacking=rules.limits.get("omen_stacking").value
                       if rules.limits.get("omen_stacking") else "unknown")
            if not om.obtainable:
                out["obtainable_note"] = ("no longer drops in leagues (drop-disabled, or traded "
                                          "only in Standard): default plans leave it out")
            if om.notes:
                out["notes"] = om.notes
            if om.conflicts:
                out["conflicts"] = om.conflicts
            return out
        return {"error": f"unknown currency/omen '{name}'", "did_you_mean": rules.suggest(name)}

    @mcp.tool()
    def craft_rules_status(patch: str | None = None, rules_off: list[str] | None = None,
                           diff_from: str | None = None) -> dict:
        """Crafting rules of a patch: confidence, simulatable, contested and unverified rules.
        rules_off: contested rules to disable (also on other craft tools). diff_from: "0.5" -> what
        `patch` adds/changes/removes relative to it. not_simulatable lists every currency the
        engine cannot simulate (Vaal, Chance, Fluxes, quality, sockets...) by reason;
        modelling_notes says where the simulation approximates."""
        try:
            rules = _rules(patch, rules_off)
            diff_from = normalize_patch(diff_from) if diff_from else None
        except _Fail as e:
            return e.as_dict()
        except ValueError as e:
            return {"error": f"diff_from: {e}"}
        if diff_from:
            old = load_rules(diff_from, disabled=frozenset(rules_off or ()))
            return {"patch": rules.patch, "patch_detail": rules.patch_detail,
                    "status": rules.status, "diff": diff_rules(old, rules),
                    "unverified": unverified(rules),
                    "note": "1.0 entries come from an unofficial patch-notes copy unless their "
                            "source says otherwise; 'unverified' = nobody confirmed it in game"
                    if rules.patch == "1.0" else ""}
        sim, non = 0, Counter()
        examples: dict[str, list[str]] = {}
        for cur in rules.currencies.values():
            for i, t in enumerate(cur.tiers):
                why = E.simulatable(rules, cur, i)
                if why is None:
                    sim += 1
                else:
                    non[why] += 1
                    # one name per currency (16 Thaumaturgic Flux levels are one entry)
                    names = examples.setdefault(why, [])
                    if cur.name not in names and not cur.removed:
                        names.append(cur.name)
        conf = Counter(c.confidence for c in rules.currencies.values())
        return {
            "patch": rules.patch, "patch_detail": rules.patch_detail, "status": rules.status,
            "rules_file": rules.file or "missing (built-in fallback)",
            "currencies": len(rules.currencies), "omens": len(rules.omens),
            "currency_confidence": dict(conf),
            "simulatable_variants": sim,
            "not_simulatable": [{"reason": r, "count": n, "items": examples[r][:10]}
                                for r, n in non.most_common()],
            "modelling_notes": MODELLING_NOTES,
            "omens_not_simulatable": {o.name: why for o in rules.omens.values()
                                      if (why := E.omen_simulatable(rules, o))},
            "contested_rules": [{k: (v[:160] if k == "conflicts" and isinstance(v, str) else v)
                                 for k, v in c.items() if not (k == "conflicts" and not v)}
                                for c in rules.contested_status()],
            "builtin_fallbacks": sorted(c.id for c in rules.currencies.values()
                                        if c.origin == "builtin"),
            "unverified": unverified(rules),
            "warnings": rules.warnings[:20],
            **({"hint": "diff_from='0.5' lists what 1.0 changes"} if rules.patch == "1.0" else {}),
        }


# --------------------------------------------------------------------------- helpers


def _guaranteed_desc(m: ModDef) -> dict:
    d = {"text": m.text, "affix": m.affix}
    if not m.id.startswith("guaranteed:"):
        d["mod_id"] = m.id
        d["group"] = m.group_name
    if m.tier is not None:
        d["tier"] = m.tier
    return d


def _essence_on_base(rules: Rules, spec, base: str) -> dict:
    src = get_default_source()
    b = src.base(base) if src else None
    if b is None:
        return {"error": f"unknown base '{base}'"}
    pool = src.pool(b)
    ess = src.essence_mods() if hasattr(src, "essence_mods") else []
    try:
        act = E.resolve_action(rules, spec.name, [], b, pool, None, ess)
        E.compile_steps(rules, b, act)
    except E.NotApplicable as e:
        return {"base": b.name, "item_class": b.item_class, "usable": False, "why": str(e)}
    except (E.CraftError, E.NotSimulatable) as e:
        return {"base": b.name, "item_class": b.item_class, "usable": "unknown", "why": str(e)}
    return {"base": b.name, "item_class": b.item_class, "usable": True,
            "adds": _guaranteed_desc(act.guaranteed), "applies_to": spec.applies_to}


def _min_level(spec) -> int:
    """A tier's minimum mod level; bones declare it on their op (Ancient: 40), not the tier."""
    return spec.min_mod_level or max((int(o.get("min_mod_level") or 0) for o in spec.ops),
                                     default=0)


def _op_text(op: dict, min_level: int) -> str:
    name = op.get("op", "?")
    extra = {k: v for k, v in op.items() if k not in ("op", "mod_ref")}
    if name == "add_random" and min_level:
        extra["min_mod_level"] = min_level
    if "mod_ref" in op:
        extra["mod"] = "see guaranteed_mod_by_item_class (pass base= for one base)"
    return name + (f" {extra}" if extra else "")


def _guaranteed_for(S: _Setup, name: str, given: dict[str, str]) -> str | None:
    """guaranteed_mods entry for a currency, matched by its tier name ('Greater Essence of
    Enhancement') or the essence name without tier ('Essence of Enhancement')."""
    found = S.rules.find_currency(name)
    keys = {name.strip().lower()}
    if found:
        keys |= {found[0].tiers[found[1]].name.lower(), found[0].name.lower()}
    return next((v for k, v in given.items() if k.strip().lower() in keys), None)


# '12 Exalted Orb' / 'Exalted Orb x12', 'Exalted Orb: 12' / 'Exalted Orb (12)'
_COUNT_FORMS = (re.compile(r"^\s*(\d+)\s*(?:x|×)?\s+(.+?)\s*$", re.IGNORECASE),
                re.compile(r"^\s*(.+?)\s*(?:x|×|:|=)\s*(\d+)\s*$", re.IGNORECASE),
                re.compile(r"^\s*(.+?)\s*\((\d+)\)\s*$"))


def _owned_currencies(S: _Setup, currencies) -> tuple[list[str] | None, dict[str, float]]:
    """currencies as a list ('12 Exalted Orb', 'Exalted Orb x12', 'Exalted Orb: 12', plain
    names) or {name: count} -> (names for _actions_from_spec, {canonical item name: count}).
    R4-S11: counts were rejected as 'unknown currency' and the plan assumed unlimited stock."""
    if currencies is None:
        return None, {}
    items = list(currencies.items()) if isinstance(currencies, dict) else \
        [(c, None) for c in currencies]
    names: list[str] = []
    owned: dict[str, float] = {}
    for raw, count in items:
        name = str(raw).strip()
        if count is None and "+" not in name and not _known_item(S.rules, name):
            for i, rx in enumerate(_COUNT_FORMS):
                m = rx.match(name)
                if not m:
                    continue
                n, nm = (m.group(1), m.group(2)) if i == 0 else (m.group(2), m.group(1))
                if _known_item(S.rules, nm):
                    name, count = nm.strip(), n
                    break
        if count is not None:
            try:
                cnt = float(count)
            except (TypeError, ValueError):
                raise _Fail(f"currencies: count for '{raw}' must be a number, got {count!r}") \
                    from None
            if cnt < 0:
                raise _Fail(f"currencies: negative count for '{raw}'")
            canon = _known_item(S.rules, name)
            if canon is None:
                raise _Fail(f"unknown currency '{name}'; did you mean: {S.rules.suggest(name)}")
            owned[canon] = owned.get(canon, 0.0) + cnt
            if cnt == 0:
                continue                  # 'I have none': not planned with
        names.append(name)
    return names, owned


def _known_item(rules: Rules, name: str) -> str | None:
    """Canonical item name of a currency tier or omen (as Action.items reports it)."""
    found = rules.find_currency(name)
    if found:
        return found[0].tiers[found[1]].name
    om = rules.find_omen(name)
    return om.name if om else None


def _owned_report(owned: dict[str, float], uses: dict[str, float]) -> dict:
    return {n: {"owned": c, "expected_uses": round(uses.get(n, 0.0), 2),
                "enough_on_average": uses.get(n, 0.0) <= c} for n, c in sorted(owned.items())}


def _actions_from_spec(S: _Setup, currencies: list[str],
                       guaranteed: dict[str, str]) -> tuple[list[E.Action], list[dict]]:
    """'Chaos Orb', 'Exalted Orb + Omen of X'; a bare omen = allowed with every listed currency
    it modifies (and their omen-free form stays allowed).

    A listed currency the engine cannot use here (an essence with no mod for this item class, a
    guaranteed mod it cannot determine, an unmodelled op) is skipped and reported instead of
    failing the whole plan; unknown names still fail (a typo should not silently shrink the
    plan)."""
    actions: list[E.Action] = []
    skipped: list[dict] = []
    bare: list[str] = []
    used_keys: set[str] = set()
    for spec in currencies:
        parts = [p.strip() for p in spec.split("+") if p.strip()]
        if not parts:
            continue
        if len(parts) == 1 and S.rules.find_currency(parts[0]) is None and \
                S.rules.find_omen(parts[0]) is not None:
            bare.append(parts[0])
            continue
        g = _guaranteed_for(S, parts[0], guaranteed)
        if g is not None:
            used_keys.add(g)
        try:
            actions.append(_action(S, parts[0], parts[1:], g))
        except E.NotApplicable as e:
            skipped.append({"currency": spec, "why": str(e)})
        except E.NotSimulatable as e:
            why = str(e)
            if "could not be resolved" in why:
                why = (f"{why.split(';')[0]}; pass guaranteed_mods={{\"{parts[0]}\": \"<mod id "
                       "or mod line from mods_for_base>\"}}")
            skipped.append({"currency": spec, "why": why})
    unused = [k for k, v in guaranteed.items() if v not in used_keys]
    if unused:
        raise _Fail(f"guaranteed_mods names currencies not listed in `currencies`: {unused}")
    # Bare omens join every listed currency they modify, alone AND together (up to 3 per use):
    # Bone + Sovereign + Sinistral was never formed from bare omens, so the planner paid for
    # Sovereign alone (0.44) where the combination gives 0.875 (R4-S06).
    usable: dict[str, set[int]] = {o: set() for o in bare}
    plain = [i for i, a in enumerate(actions) if not a.omen_ids]
    for omen in bare:
        for i in plain:
            try:
                _action(S, actions[i].label, [omen])
            except (E.CraftError, E.NotSimulatable):
                continue
            usable[omen].add(i)
        if not usable[omen]:
            raise _Fail(f"omen '{omen}' modifies none of the listed currencies; combine it "
                        f"explicitly, e.g. 'Chaos Orb + {omen}'")
    for i in plain:
        mine = [o for o in bare if i in usable[o]]
        for k in range(1, min(3, len(mine)) + 1):
            for combo in itertools.combinations(mine, k):
                try:
                    act = _action(S, actions[i].label, list(combo))
                except (E.CraftError, E.NotSimulatable):
                    continue              # contradicting omens (Sinistral + Dextral, two lords)
                if act not in actions:
                    actions.append(act)
    if not actions:
        raise _Fail("currencies lists no usable currency", skipped=skipped)
    return actions, skipped


def _pick_essences(cands: list[tuple[int, E.Action]], table: PriceTable | None,
                   rules: Rules | None = None) -> list[E.Action]:
    """Per target clause: the cheapest priced 'add' essence (else the lowest tier), and the
    cheapest 'replace' one (Perfect essence / Alloy: removes a random mod, works on a rare)
    with its Crystallisation-omen variants. Several essences of one kind for a clause only
    multiply states; but keeping only the overall cheapest left Perfect essences out of every
    plan (X-craftplanner #7), though they are the only essence step on a full rare."""
    def kind(act: E.Action) -> str:
        if rules is None or act.currency_id not in rules.currencies:
            return "add"
        spec = rules.currencies[act.currency_id].tiers[act.tier]
        return "replace" if E.is_replace(spec) else "add"

    def price(act: E.Action) -> float | None:
        if table is None:
            return None
        vals = [table.get(n) for n in act.items(rules)] if rules is not None else \
            [table.get(act.label)]
        return None if any(v is None for v in vals) else sum(vals)

    best: dict[tuple[int, str], tuple[tuple, E.Action]] = {}
    for ci, act in cands:
        if act.omen_ids:
            continue
        v = price(act)
        key = (v is None, v if v is not None else 0.0, act.tier)
        k = (ci, kind(act))
        if k not in best or key < best[k][0]:
            best[k] = (key, act)
    chosen = {(a.currency_id, a.tier) for _, a in best.values()}
    out: list[E.Action] = []
    for _, act in sorted(best.values(), key=lambda x: x[1].label):
        if act not in out:
            out.append(act)
    for _, act in cands:                       # omen variants of a chosen replace step
        if act.omen_ids and (act.currency_id, act.tier) in chosen and act not in out:
            out.append(act)
    return out


def _levels(actions: list[E.Action], rules: Rules, effort: str,
            explicit: bool) -> list[tuple[str, list[int]]]:
    """Action subsets tried in turn when the time budget runs out, each strictly smaller.
    Default set: as requested -> 'fast' (single omens, no essences / Fracturing Orb) ->
    'minimal' (currency tiers only). Explicit currencies: as given -> without omens (listed
    essences are kept: they were asked for)."""
    def is_ess(a: E.Action) -> bool:
        # essences add an essence-mod twin of their mod, a Fracturing Orb a fractured twin of
        # every mod: both multiply the state space, so the fallbacks drop them first
        return (rules.currencies[a.currency_id].family in ("essence", "alloy")
                or a.currency_id == "fracturing_orb")

    full = list(range(len(actions)))
    if explicit:
        cand = [("as given", full),
                ("no omen combinations", [i for i, a in enumerate(actions) if not a.omen_ids])]
    else:
        cand = [(effort, full),
                ("fast, no essences", [i for i, a in enumerate(actions)
                                       if len(a.omen_ids) <= 1 and not is_ess(a)]),
                ("minimal: currency tiers only, no omens/essences",
                 [i for i, a in enumerate(actions) if not a.omen_ids and not is_ess(a)])]
    out: list[tuple[str, list[int]]] = []
    for label, keep in cand:
        if keep and (not out or len(keep) < len(out[-1][1])):
            out.append((label, keep))
    return out


def _plan_with_budget(S: _Setup, start, tgt, actions, costs, restart, effort: str, explicit: bool,
                      windows: list[tuple[float, float]], tried: list[str], final: float):
    """E.plan inside the time budget, falling back to smaller action sets (_levels) when one
    does not fit; window k = (enumeration deadline, policy-search deadline) of attempt k;
    `final` = hard end of the closing visits solve (nothing in the planner runs past it).
    Returns (result, label of the set used); failed attempts are appended to `tried`.
    Raises PlanTimeout when every attempt timed out."""
    levels = _levels(actions, S.rules, effort, explicit)
    last: Exception | None = None
    for k, ((label, keep), (d_enum, d_solve)) in enumerate(zip(levels, windows)):
        if time.monotonic() >= d_enum:
            continue
        try:
            res = E.plan(S.rules, S.base, S.pool, start, tgt, [actions[i] for i in keep],
                         [costs[i] for i in keep], restart, deadline=d_enum, solve_deadline=d_solve,
                         final_deadline=final)
            return res, (effort if k == 0 else label)
        except E.PlanTimeout as e:
            tried.append(f"{label} ({len(keep)} actions)")
            last = e
    raise E.PlanTimeout(str(last) if last else "time budget exhausted")


def _too_slow(S: _Setup, err: Exception, tried: list[str], tgt, ess_cands, currencies,
              max_seconds: float, recognized: dict, seconds: float) -> dict:
    """Every action set timed out: say what was tried and give a concrete smaller call."""
    core = ["Orb of Transmutation", "Orb of Augmentation", "Regal Orb", "Exalted Orb",
            "Chaos Orb"]
    ess_by_clause: dict[str, list[str]] = {}
    for ci, act in ess_cands:
        ess_by_clause.setdefault(tgt.describe()[ci], []).append(act.label)
    picks = [v[0] for v in ess_by_clause.values()]
    out = {"error": f"plan too large or too slow for max_seconds={max_seconds:g} ({err})",
           "tried": tried or ["(no attempt fitted the time budget)"],
           "hint": ("Every action set the planner tried timed out. Plan with fewer currencies "
                    "(below), fewer/looser target mods, or a larger max_seconds."
                    if not currencies else
                    "Even without omen combinations the listed currencies did not fit: list "
                    "fewer currencies (below), loosen the target or raise max_seconds."),
           "try": {"currencies": core + picks, "max_seconds": min(120, max_seconds * 2)},
           "recognized": recognized, "seconds": seconds}
    if ess_by_clause:
        out["essences_for_target"] = ess_by_clause
    return out


def _keep_target(S: _Setup, tgt: Target, start: ItemState) -> tuple[Target, list[str]]:
    """Target + one clause per mod already on the player's item: 'this mod group at this tier
    or better' (an essence-only or tierless mod: that exact mod). A clause the target already
    holds for that group is not duplicated."""
    from poe2mcp.craft.pool import Clause, Matcher
    extra, kept = [], []
    for im in start.mods:
        m = im.mod
        if m.id.startswith("~"):
            continue
        if m.tier is not None and (m.ladder or m.groups):
            names = frozenset({m.ladder.lower()}) if m.ladder else \
                frozenset(g.lower() for g in m.groups)
            mt = Matcher(groups=names, max_tier=m.tier, affix=m.affix)
        else:
            mt = Matcher(mod_ids=frozenset({m.id}))
        if not any(len(c.matchers) == 1 and c.at_least == 1 and c.min_total is None
                   and c.matchers[0] == mt for c in tgt.clauses):
            extra.append(Clause((mt,), 1))
        kept.append(_mod_label(im))
    return Target(tgt.clauses + tuple(extra)), kept


def _fracture_default(effort: str, start: ItemState) -> bool:
    """Fracturing Orb considered: on request (thorough), or when the player's item already
    holds mods worth locking before risky steps (X-craftplanner: fracture as a deliberate
    role). Fresh bases: no (5x states, rarely pays)."""
    if effort == "thorough":
        return True
    return effort != "fast" and len(start.mods) >= 4


def _fracture_actions(S: _Setup) -> list[E.Action]:
    cur = S.rules.currencies.get("fracturing_orb")
    if cur is None or cur.removed or E.simulatable(S.rules, cur, 0):
        return []
    try:
        act = E.resolve_action(S.rules, cur.tiers[0].name, [], S.base, S.pool)
        E.compile_steps(S.rules, S.base, act)
    except (E.CraftError, E.NotSimulatable):
        return []
    return [act]


def _infeasible_hint(S: _Setup, start: ItemState, tgt, actions, res, explicit: bool) -> str | None:
    """Why nothing in the action set moves the item (R4-S11: Essence of the Body on a white
    base said only 'unreachable'): the first reason per currency on the item as it is."""
    ctx = make_context(S.rules, S.base, S.pool, tgt, "concrete")
    item = start
    usable, why = [], {}
    for a in actions:
        try:
            steps = E.compile_steps(S.rules, S.base, a)
        except E.NotSimulatable as e:
            why.setdefault(a.label, str(e))
            continue
        errs = E.check(ctx, item, a, steps)
        if errs:
            why.setdefault(a.label, errs[0])
        else:
            usable.append(a.label)
    lords = E.lord_targets(tgt, S.pool)
    parts = []
    if lords and not any(S.rules.currencies[a.currency_id].family == "desecration_bone"
                         for a in actions):
        parts.append(f"a target mod is a desecrated-only {sorted(lords)} mod: add a bone for "
                     f"{S.base.item_class} (e.g. 'Ancient Jawbone' / 'Preserved Collarbone') and "
                     "the lord's omen to currencies")
    if not usable:
        parts.append("no listed currency can be used on the item as it is: "
                     + "; ".join(f"{k}: {v}" for k, v in list(why.items())[:5]))
        if start.rarity == "normal" and explicit:
            parts.append("a white item needs Orb of Transmutation (magic) or Orb of Alchemy "
                         "(rare) first")
    if start.mods and res.restart_cost is None:
        parts.append("your item's mods are kept and no fresh base is used: the open affixes "
                     "may not fit the target (keep_current=false or allow_restart=true to widen)")
    return "; ".join(parts) or None


def _single_use_odds(S: _Setup, start: ItemState, tgt, actions, costs,
                     deadline: float, top: int = 6) -> list[dict]:
    """For the player's own item: P(target met after ONE use) of each applicable action, with
    its cost and cost per expected hit (R4-S02: 'fill one open affix' is a single-shot
    decision; the plan's guaranteed-path cost alone was 981 divine)."""
    rows = []
    for a, c in zip(actions, costs, strict=True):
        if time.monotonic() > deadline:
            break
        lv, tg = E.needs_detail(S.rules, S.base, a)
        ctx = make_context(S.rules, S.base, S.pool, tgt, "group", lv, tg)
        try:
            dist = E.apply(ctx, start, a, max_states=20_000)
        except (E.CraftError, E.NotSimulatable, E.StateLimit):
            continue
        p = sum(q for s, q in dist.items() if tgt.satisfied(s, ctx.sig))
        if p <= 0:
            continue
        rows.append({"use": a.label, "p_hit": _round(p), "cost": round(c, 4),
                     "cost_per_hit": round(c / p, 4) if c > 0 else None})
    rows.sort(key=lambda r: (r["cost_per_hit"] is None, r["cost_per_hit"] or 0, -r["p_hit"]))
    return rows[:top]


def _sensitivity(S: _Setup, tgt, res, deadline: float) -> dict:
    out = {}
    ctx = make_context(S.rules, S.base, S.pool, tgt, "concrete")
    for label, sp in E.scaled_pools(S.pool, ctx.sig):
        if time.monotonic() > deadline:
            out[label] = None
            continue
        out[label] = E.evaluate_policy(S.rules, S.base, sp, tgt, res, deadline=deadline)
    return out


def _reliability(res, mc: dict) -> dict:
    """Does the Monte-Carlo run of the policy on the exact pool support the MDP numbers?
    Fewer than MC_MIN_RUNS finished crafts are no check at all: verdict 'weak' and no
    agree/disagree (R4-S02: 9/300 runs, R4-S05: 3/300 were called 'ok' / 'agree')."""
    if not mc or not mc.get("runs"):
        return {"verdict": "unchecked", "explanation": "no Monte-Carlo runs (mc_runs=0 or no time)"}
    done, left = mc["runs"], mc["left_plan"]
    share = left / done
    if share >= LEFT_PLAN_REJECT:
        return {"verdict": "rejected", "left_plan_share": round(share, 3),
                "explanation": (f"{left}/{done} simulated crafts reached item states the plan does "
                                "not cover (the lumped model misjudged which outcomes occur): the "
                                "cost figure is not trustworthy; narrow currencies or target")}
    succeeded = int(mc.get("succeeded", done - left))
    if succeeded < MC_MIN_RUNS:
        return {"verdict": "weak", "left_plan_share": round(share, 3),
                "model_vs_monte_carlo": "inconclusive",
                "weak_check": (f"only {succeeded} of {mc.get('requested', done)} simulated crafts "
                               f"reached the target (at least {MC_MIN_RUNS} needed): the cost is "
                               "the model's, not checked by simulation"),
                "explanation": (f"Monte-Carlo finished only {succeeded} crafts (each one is long "
                                "or the time ran out): the plan's cost is unchecked")}
    notes = []
    verdict = "ok"
    if share >= LEFT_PLAN_WARN:
        verdict = "unreliable"
        notes.append(f"{left}/{done} simulated crafts left the plan (the Monte-Carlo mean covers "
                     "only the runs that stayed on it: a lower bound)")
    mean, se = mc.get("mean_cost"), mc.get("stderr")
    agree = None
    if mean is not None and se is not None and res.expected_cost > 0:
        gap = abs(mean - res.expected_cost)
        # outside the simulation's noise AND a difference a player would notice (the old
        # 25 %-of-cost slack called a 48 % overestimate 'agrees': audit A08)
        agree = not (gap > MC_GAP_SE * se and gap > MC_GAP_REL * res.expected_cost)
        if not agree:
            notes.append(f"model cost {res.expected_cost:.4g} vs Monte-Carlo on the exact pool "
                         f"{mean:.4g} ± {1.96 * se:.2g} (95% CI): the headline uses Monte-Carlo")
    out = {"verdict": verdict, "left_plan_share": round(share, 3),
           "explanation": "; ".join(notes) or "Monte-Carlo on the exact pool agrees with the model"}
    if agree is not None:
        out["model_vs_monte_carlo"] = "agree" if agree else "disagree"
    if done < mc.get("requested", done) / 2 or done < MC_MIN_RUNS:
        out["weak_check"] = (f"only {done} of {mc.get('requested', done)} simulated crafts "
                             "finished: the check is weak")
    return out


def _finite(x):
    """JSON has no NaN/Infinity: any non-finite number becomes None."""
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    if isinstance(x, dict):
        return {k: _finite(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_finite(v) for v in x]
    return x


async def _base_price(provider, name: str, unit: str, left: float) -> tuple[float, str] | None:
    """Live price of the base item (poe.ninja rarely lists bases; a short, bounded try)."""
    if left < 0.3:
        return None
    try:
        res = await asyncio.wait_for(provider.price_of(name), min(left, 2.5))
    except Exception:  # noqa: BLE001 — timeouts / provider failures: base stays unpriced
        return None
    if not res or res.get("match", "exact") != "exact" or res.get(unit) is None:
        return None
    return float(res[unit]), "poe.ninja"


def _cost_report(out: dict, S: _Setup, expected_uses: dict[str, float], start: ItemState,
                 table: PriceTable, priced_mode: bool, base_price: tuple[float, str] | None,
                 cost: dict, basis: str) -> None:
    """Costs a player can act on (scenario R2-C run 31: '0.33 div' headline while 6 677
    Transmutes and 6 676 bases were unpriced). The cost is split into the priced part,
    counts of everything unpriced and the bases to buy; a single headline figure is given only
    when >= HEADLINE_COVERAGE of the expected item uses are priced. expected_uses: the model's,
    or Monte-Carlo's when the two disagree."""
    uses = dict(expected_uses)
    restarts = float(uses.pop("fresh base (restart)", 0.0))
    fresh_start = S.parsed is None and not start.mods and start.rarity == "normal"
    bases = restarts + (1.0 if fresh_start else 0.0)
    bases_info = {"count": round(bases, 1), "base": S.base.name,
                  "includes_starting_base": fresh_start}
    if base_price is not None:
        bases_info.update(price=round(base_price[0], 4), price_source=base_price[1])
    elif bases > 0:
        bases_info["note"] = (f"bases not priced (no base_cost, not listed on poe.ninja): "
                              f"{bases:.0f} fresh {S.base.name} are NOT in the cost; pass "
                              "base_cost=<price per base>")
    impractical = bases > BASES_PRACTICAL_MAX
    if impractical:
        bases_info["practical"] = False
        bases_info["practical_note"] = (
            f"the plan needs ~{bases:.0f} identical ilvl-{S.ilvl} {S.base.name} bases (more than "
            f"{BASES_PRACTICAL_MAX}): the market cannot supply that; treat the cost as a lower "
            "bound and prefer allow_restart=false (odds on the bases you have) or a looser target")
    out["bases_needed"] = bases_info
    if not priced_mode:
        out["expected_cost"] = cost
        out["headline"] = None
        out["headline_note"] = (
            "no market prices: cost = share of your stock used (an item you own N of costs 1/N "
            "per use); see owned / p_within_owned" if basis == "share of owned stock" else
            "no prices: costs are counts of items used (bases included at 1 each), not currency")
        if impractical:
            out["headline_note"] += "; " + bases_info["practical_note"]
        return
    price = {n: table.get(n) for n in uses}
    unpriced = {n: round(u, 1) for n, u in uses.items() if price[n] is None and u > 0}
    if base_price is None and bases > 0:
        unpriced[f"{S.base.name} (fresh base)"] = round(bases, 1)
    priced_value = sum(u * price[n] for n, u in uses.items() if price[n] is not None)
    base_value = bases * base_price[0] if base_price is not None else 0.0
    total_uses = sum(uses.values()) + bases
    covered = sum(u for n, u in uses.items() if price[n] is not None) + \
        (bases if base_price is not None else 0.0)
    coverage = covered / total_uses if total_uses > 0 else 1.0
    # weight-sensitivity range of the model cost, shifted by the starting base (not in the model)
    first_base = base_price[0] if (base_price is not None and fresh_start) else 0.0
    scale = (priced_value + base_value) / (cost["nominal"] + first_base) \
        if cost["nominal"] + first_base > 0 else 1.0
    priced = {"nominal": round(priced_value + base_value, 3),
              "low": round((cost["low"] + first_base) * scale, 3),
              "high": round((cost["high"] + first_base) * scale, 3), "unit": basis,
              "covers": "priced items" + (" and bases" if base_price is not None else
                                          " only (bases not included)")}
    conv = _conversions(table, basis, priced)
    if conv:
        priced.update(conv)
    out["priced_cost"] = priced
    out["price_coverage"] = round(coverage, 3)
    out["unpriced_counts"] = unpriced
    out["cost_incomplete"] = bool(unpriced)
    if coverage >= HEADLINE_COVERAGE:
        out["expected_cost"] = priced
        div = priced.get("in_divine", {}).get("nominal")
        out["headline"] = {"cost": priced["nominal"], "low": priced["low"],
                           "high": priced["high"], "unit": basis,
                           **({"in_divine": div} if div is not None else {}),
                           "coverage": round(coverage, 3)}
        if unpriced:
            out["headline_note"] = f"small unpriced remainder not included: {unpriced}"
        if impractical:
            out["headline"]["practical"] = False
            out["headline_note"] = "; ".join(
                x for x in (out.get("headline_note"), bases_info["practical_note"]) if x)
        thin = sorted(n for n in uses if uses[n] > 0 and table.is_thin(n))
        if thin:
            out["headline"]["thin_prices"] = thin
            out["headline_note"] = "; ".join(x for x in (
                out.get("headline_note"),
                f"thinly traded prices {thin[:6]} (a few trades set them): the cost may be off")
                if x)
    else:
        top = sorted(unpriced.items(), key=lambda kv: -kv[1])[:4]
        out["headline"] = None
        out["headline_note"] = (
            f"no single cost: only {coverage:.0%} of the expected item uses are priced "
            f"(unpriced: {', '.join(f'{v:g} x {k}' for k, v in top)}). The priced part alone is "
            f"{priced['nominal']:g} {basis}; give prices=/base_cost= for the rest")


def _label(res, a: int) -> str:
    return "restart on a fresh base" if a == E.RESTART else res.actions[a].label


def _first_action(res) -> dict:
    if not res.policy:
        return {"use": None, "why": res.reason or "target already satisfied"}
    a = res.policy.get(res.start)
    if a is None:
        return {"use": None, "why": "start state not covered by the plan"}
    nxt = sorted(res.edges.get(res.start, []), key=lambda t: -t[1])[:3]
    return {"item_now": _describe(res.start), "use": _label(res, a),
            "most_likely_results": [{"p": round(p, 4), **_describe(s)} for s, p in nxt]}


def _chain(res, rules: Rules, table: PriceTable | None = None, limit: int = 8) -> list[dict]:
    """The policy as a readable sequence: actions ordered by how early (in steps from the start
    item) the plan first uses them, with expected uses and the typical state they are used on.
    Items priced from thinly traded poe.ninja quotes are flagged per step."""
    depth = {res.start: 0}
    queue = [res.start]
    while queue:
        s = queue.pop(0)
        for y, _ in res.edges.get(s, []):
            if y not in depth:
                depth[y] = depth[s] + 1
                queue.append(y)
    first: dict[int, int] = {}
    typical: dict[int, tuple[float, ItemState]] = {}
    for s, a in res.policy.items():
        if s not in depth:
            continue
        first[a] = min(first.get(a, 10**9), depth[s])
        v = res.visits.get(s, 0.0)
        if v > typical.get(a, (-1.0, None))[0]:
            typical[a] = (v, s)
    order = sorted(first, key=lambda a: (first[a], -res.action_uses.get(a, 0.0)))
    out = []
    for i, a in enumerate(order[:limit], 1):
        uses = res.action_uses.get(a, 0.0)
        if uses < 1e-6:
            continue
        row = {"step": i, "use": _label(res, a), "expected_uses": round(uses, 3),
               "typical_item": _describe(typical[a][1])}
        if table is not None and a != E.RESTART:
            thin = [n for n in res.actions[a].items(rules) if table.is_thin(n)]
            if thin:
                row["thin_price"] = thin
        out.append(row)
    return out


def _conversions(table: PriceTable, unit: str, cost: dict) -> dict:
    d = table.divine_in_unit
    if not d:
        return {}
    ex_per_unit = None
    if unit == "exalted":
        ex_per_unit = 1.0
    elif table.get("Exalted Orb"):
        ex_per_unit = 1.0 / table.get("Exalted Orb")
    out = {"in_divine": {k: round(cost[k] / d, 4) for k in ("nominal", "low", "high")},
           "divine_rate": {"1 divine": round(d, 3), "unit": unit}}
    if ex_per_unit and unit != "exalted":
        out["in_exalted"] = {k: round(cost[k] * ex_per_unit, 2) for k in ("nominal", "low", "high")}
    return out


def _price_report(out: dict, table: PriceTable, priced_mode: bool, dropped, res,
                  rules: Rules) -> None:
    if not priced_mode:
        if table.missing:
            out["unpriced"] = dict(list(table.missing.items())[:12])
        return
    used = set(res.expected_uses) if res is not None else set(table.values)
    out["prices"] = {"unit": table.unit, "league": table.league, "fetched_at": table.fetched_at,
                     "used": table.describe(sorted(n for n in used if n in table.values))}
    # reasons only for items that matter: used by the plan or the reason an action was left out
    relevant = used | {n for a in dropped for n in a.items(rules)} if res is not None else None
    missing = {n: why for n, why in table.missing.items() if relevant is None or n in relevant}
    if missing:
        # currencies before omens: a missing base currency matters more than a niche omen
        order = sorted(missing.items(), key=lambda kv: (kv[0].startswith("Omen"), kv[0]))
        out["unpriced"] = dict(order[:30])
    if dropped:
        labels = sorted({a.label for a in dropped}, key=lambda s: ("+" in s, s))
        out["left_out_unpriced_actions"] = labels[:25] + (
            [f"... {len(labels) - 25} more"] if len(labels) > 25 else [])


def _preview(rules, b, pool, item, act):
    for mode, cap in (("concrete", 20_000), ("group", 50_000)):
        lv, tg = E.needs_detail(rules, b, act)
        ctx = make_context(rules, b, pool, None, mode, lv, tg)
        try:
            return E.apply(ctx, item, act, max_states=cap), f"exact ({mode})", ctx
        except E.StateLimit:
            continue
    ctx = make_context(rules, b, pool, None, "group")
    rng = random.Random(3)
    n = 20_000
    acc: Counter = Counter()
    for _ in range(n):
        acc[E.sample(ctx, item, act, rng)] += 1
    return {s: c / n for s, c in acc.items()}, f"monte_carlo ({n} samples, group tiers merged)", ctx
