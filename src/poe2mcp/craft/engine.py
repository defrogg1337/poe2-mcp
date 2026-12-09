"""Currency pipelines -> outcome distributions; odds with weight sensitivity; plan search; MC.

One implementation of the crafting semantics (`outcomes` of an atomic step) serves exact
enumeration, sampling and the planner, so the three can never disagree about the rules.

PoE2 semantics (not PoE1): Chaos removes ONE random mod and adds ONE; Alchemy makes a rare with
four mods; no Scouring/Alteration/bench crafts. Fractured mods are never removed.
"""

from __future__ import annotations

import copy
import itertools
import math
import random
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field, replace

import numpy as np

from poe2mcp.craft.classes import class_matches
from poe2mcp.craft.model import (AFFIXES, BaseDef, CurrencyDef, ItemMod, ItemState, ModDef, OmenDef,
                                 Rules, TierSpec, worst_confidence)
from poe2mcp.craft.pool import Clause, CraftContext, Matcher, Target, make_context
from poe2mcp.craft.resolve import ResolveError, find_mod
from poe2mcp.craft.source import normalize_text


class CraftError(ValueError):
    """The action cannot be applied to this item (rarity, slots, preconditions...)."""


class NotSimulatable(ValueError):
    """The rules describe something the engine does not model (reason in the message)."""


class NotApplicable(CraftError, NotSimulatable):
    """The currency cannot be used on this item class at all (e.g. an essence with no mod for
    rings). Both a CraftError (the game refuses it) and NotSimulatable (callers that skip
    unsimulatable actions skip it too)."""


class StateLimit(RuntimeError):
    pass


class PlanTimeout(StateLimit):
    """The planner ran out of its time budget (caller retries with a smaller action set)."""


# --------------------------------------------------------------------------- actions


@dataclass(frozen=True)
class Action:
    currency_id: str
    tier: int = 0
    omen_ids: tuple[str, ...] = ()
    guaranteed: ModDef | None = None
    label: str = ""

    def items(self, rules: Rules) -> list[str]:
        """Names of the items consumed by one use (for prices and usage counts)."""
        cur = rules.currencies[self.currency_id]
        return [cur.tiers[self.tier].name] + [rules.omens[o].name for o in self.omen_ids]


def resolve_action(rules: Rules, currency: str, omens: list[str] | tuple[str, ...] = (),
                   base: BaseDef | None = None, pool: list[ModDef] | None = None,
                   guaranteed: ModDef | None = None,
                   essence_pool: list[ModDef] | None = None) -> Action:
    """Names -> Action. Raises CraftError with suggestions for unknown names.

    essence_pool: essence-only mods (source.essence_mods()) for guaranteed mods that the base's
    random pool lacks."""
    found = rules.find_currency(currency)
    if not found:
        if rules.find_omen(currency):
            raise CraftError(f"'{currency}' is an omen, not a currency: combine it with the "
                             f"currency it modifies, e.g. 'Chaos Orb + {currency}'")
        raise CraftError(f"unknown currency '{currency}'; did you mean: {rules.suggest(currency)}")
    cur, tier = found
    omen_ids = []
    for name in omens:
        om = rules.find_omen(name)
        if not om:
            raise CraftError(f"unknown omen '{name}'; did you mean: {rules.suggest(name)}")
        omen_ids.append(om.id)
    if len(set(omen_ids)) != len(omen_ids):
        raise CraftError("the same omen twice does not stack (one per kind)")
    spec = cur.tiers[tier]
    if guaranteed is None and any(o.get("op") == "add_guaranteed" for o in spec.ops) and base:
        guaranteed = resolve_guaranteed(spec, base, pool or [], essence_pool)
    label = " + ".join([spec.name] + [rules.omens[o].name for o in omen_ids])
    return Action(cur.id, tier, tuple(omen_ids), guaranteed, label)


def guaranteed_refs(spec: TierSpec) -> list[dict]:
    """The `mod_ref` entries of a guaranteed-mod currency: [{classes|jewel, text}, ...]."""
    op = next((o for o in spec.ops if o.get("op") == "add_guaranteed"), None)
    return list(op.get("mod_ref") or []) if op else []


def guaranteed_entry(spec: TierSpec, base: BaseDef) -> dict | None:
    """The mod_ref entry that applies to this base's item class (None = not usable on it)."""
    for ref in guaranteed_refs(spec):
        if "classes" in ref and class_matches(base.item_class, str(ref["classes"])):
            return ref
        if "jewel" in ref and str(ref["jewel"]).lower() in base.name.lower():
            return ref
    return None


def _flat(text: str) -> str:
    return text.replace("—", "-").replace("–", "-").replace(" ", "").lower()


_DEFENCE_LINE = re.compile(r"^\(?\s*[\d.]+\s*(?:-\s*[\d.]+\s*)?\)?% increased (.+)$")
_DEFENCES = {"armour": "armour", "evasion": "evasion", "evasion rating": "evasion",
             "energy shield": "energy shield"}


def _defence_set(text: str) -> frozenset[str] | None:
    """'(68-79)% increased Armour, Evasion and Energy Shield' -> {armour, evasion, energy shield};
    None for anything that is not a plain local defence-percent line."""
    t = re.sub(r"\s+", " ", text.replace("—", "-").replace("–", "-").strip().lower())
    m = _DEFENCE_LINE.match(t)
    if not m or "\n" in text:
        return None
    parts = [p.strip() for p in re.split(r",|\band\b", m.group(1)) if p.strip()]
    if not parts or any(p not in _DEFENCES for p in parts):
        return None
    return frozenset(_DEFENCES[p] for p in parts)


def _local_defence_mod(text: str, pool: list[ModDef]) -> ModDef | None:
    """Essences list one hybrid text for every armour base ('(68-79)% increased Armour, Evasion
    and Energy Shield'); in game the mod is the base's own defence-percent mod with the same
    numbers: '(68-79)% increased Energy Shield' on an int base, '... Armour and Evasion' on a
    str/dex base. The base's pool only holds its own subtype, so the same-numbers defence line
    whose defences are a subset of the essence's is that mod."""
    want = _defence_set(text)
    if not want:
        return None
    nums = re.findall(r"\d+(?:\.\d+)?", text)
    cands = [m for m in pool if m.text and (d := _defence_set(m.text)) is not None and d <= want
             and re.findall(r"\d+(?:\.\d+)?", m.text) == nums]
    if not cands:
        return None
    best = max(len(_defence_set(m.text)) for m in cands)
    return min((m for m in cands if len(_defence_set(m.text)) == best), key=lambda m: m.tier or 99)


def resolve_guaranteed(spec: TierSpec, base: BaseDef, pool: list[ModDef],
                       essence_pool: list[ModDef] | None = None) -> ModDef | None:
    """Map an essence/alloy `mod_ref` entry for this base onto a concrete mod.

    Order: the exact tier in the base's pool (so "Essence of the Body" on a ring is the real
    +(70-84) life tier, T3, and tier targets judge it correctly) -> an essence-only mod with
    that text (game.db is_essence_only) -> a same-template pool mod (numbers differ: group known,
    tier not) -> an affix declared in the rules."""
    entry = guaranteed_entry(spec, base)
    if entry is None:
        return None
    text = str(entry.get("text", ""))
    tmpl = normalize_text(text)
    exact = [m for m in pool if m.text and _flat(m.text) == _flat(text)]
    if exact:
        return min(exact, key=lambda m: (m.tier or 99))
    ess = essence_pool or []
    hit = [m for m in ess if m.text and _flat(m.text) == _flat(text)] or \
          [m for m in ess if m.text and normalize_text(m.text) == tmpl]
    if hit:
        return hit[0]
    local = _local_defence_mod(text, pool)
    if local is not None:
        return local
    same = [m for m in pool if m.text and normalize_text(m.text) == tmpl]
    if same:
        m = min(same, key=lambda m: (m.tier or 99))
        return ModDef(id=f"guaranteed:{tmpl}", affix=m.affix, groups=m.groups, level=0,
                      tags=m.tags, text=text, confidence="exact")
    if entry.get("affix") in AFFIXES:
        return ModDef(id=f"guaranteed:{tmpl}", affix=entry["affix"], groups=(f"guaranteed:{tmpl}",),
                      level=0, text=text, confidence="exact")
    return None


# --------------------------------------------------------------------------- steps


@dataclass(frozen=True)
class SetRarity:
    to: str


@dataclass(frozen=True)
class ClearMods:
    filters: tuple[str, ...]


@dataclass(frozen=True)
class RemoveOne:
    filters: tuple[str, ...]
    only_if: str | None = None
    make_room: ModDef | None = None


@dataclass(frozen=True)
class AddOne:
    affix: str | None
    min_level: int
    tags: frozenset[str] | None = None
    same_tag: bool = False
    required: bool = False


@dataclass(frozen=True)
class AddGuaranteed:
    mod: ModDef
    crafted: bool


@dataclass(frozen=True)
class FractureOne:
    filters: tuple[str, ...]


@dataclass(frozen=True)
class AddDesecrated:
    """Bone: a desecrated mod in an open slot (`affix` forced by a Necromancy omen), revealed at
    once: `choices` options are drawn from the reveal pool (min_level from the bone tier, `lord`
    from a Sovereign/Liege/Blackblooded omen) and the player keeps the most useful one for the
    target; `rerolls` (Omen of Abyssal Echoes) redraws the options when none is useful."""

    affix: str | None
    min_level: int = 0
    lord: str | None = None
    choices: int = 1
    rerolls: int = 0


@dataclass(frozen=True)
class ConsumeQuality:
    pass


@dataclass(frozen=True)
class SetCatalyst:
    """Catalyst: sets the quality type (amount per use is unknown in the rules -> kept as is)."""

    kind: str
    amount: int = 0
    cap: int = 20


SUPPORTED_OPS = {"upgrade_rarity", "set_rarity", "add_random", "remove_random", "clear_mods",
                 "reroll_values", "fracture_random", "add_guaranteed", "add_unrevealed_desecrated",
                 "reveal_desecrated", "identify", "set_quality"}
NOOP_OPS = {"reroll_values", "reveal_desecrated", "identify"}
SIMPLE_FILTERS = {"any", "prefix", "suffix", "lowest_mod_level", "desecrated", "non_fractured",
                  "fracturable", "crafted", "non_crafted", "same_tag_as_existing"}
SUPPORTED_PRECONDITIONS = {"open_affix", "min_mods", "mod_filter", "max_desecrated_mods",
                           "min_quality", "item_has_fractured"}
KNOWN_EFFECT_KEYS = {"op_override", "filter", "count", "distribution", "weight_boost", "consume",
                     "requires_rarity", "requires_class", "replace_ops", "rerolls", "scope"}
NOOP_NOTES = {
    "reroll_values": "numeric values are rerolled; the engine tracks mods/tiers, not rolled values",
    "reveal_desecrated": "folded into the bone: the offered options are drawn (with replacement) "
                         "from the reveal pool and the player keeps one that matches the target",
}
REVEAL_NOTE = ("Desecration modelled as: bone adds a desecrated mod to a random open affix "
               "(Necromancy omens force the side), revealed at once; each of the 3 offered options "
               "is an independent weighted draw from the base's normal pool plus its Abyssal lord "
               "mods (a lord omen: only that lord's mods) and the player keeps a target mod when "
               "one is offered (P = 1-(1-p)^3 for one target; Omen of Abyssal Echoes = one redraw). "
               "Lord-mod weights are unknown (uniform guess): quote the range.")
LORD_OMENS = {"mod_group:ulaman": "ulaman", "mod_group:amanamu": "amanamu",
              "mod_group:kurgal": "kurgal"}


def _filters_supported(filters) -> str | None:
    for f in filters:
        if f in SIMPLE_FILTERS or f.startswith("tag:"):
            continue
        return f"filter '{f}' not modelled"
    return None


def _op_filters(op: dict) -> tuple[str, ...]:
    base = op.get("filter")
    extra = op.get("_omen_filters", [])
    return tuple(f for f in ([base] if base else []) + list(extra) if f and f != "any")


def effective_ops(rules: Rules, cur: CurrencyDef, spec: TierSpec,
                  omens: list[OmenDef]) -> tuple[list[dict], list[str]]:
    """Currency pipeline after omen effects; second value = reasons it is not simulatable."""
    ops = copy.deepcopy(spec.ops)
    problems: list[str] = []
    fams = cur.families(spec)
    for om in omens:
        if not set(om.modifies) & fams:
            problems.append(f"{om.name} does not modify {spec.name} (modifies {om.modifies})")
            continue
        eff = om.effect
        if eff.get("disabled"):
            problems.append(f"{om.name} is disabled in this patch")
            continue
        unknown = set(eff) - KNOWN_EFFECT_KEYS
        if unknown:
            problems.append(f"{om.name}: effect keys {sorted(unknown)} not modelled")
            continue
        if "replace_ops" in eff:
            ops = copy.deepcopy(eff["replace_ops"])
        if "rerolls" in eff:                  # Omen of Abyssal Echoes: Well of Souls redraw
            op = next((o for o in ops if o.get("op") == "reveal_desecrated"), None)
            if op is None:
                problems.append(f"{om.name}: {spec.name} has no reveal step to modify")
                continue
            op["rerolls"] = int(op.get("rerolls") or 0) + int(eff["rerolls"])
            continue
        tgt = eff.get("op_override")
        if tgt is None and "filter" in eff:
            tgt = next((o["op"] for o in ops if o.get("op") in
                        ("add_unrevealed_desecrated", "add_random")), None)
        if tgt:
            op = next((o for o in ops if o.get("op") == tgt), None)
            if op is None:
                problems.append(f"{om.name}: {spec.name} has no '{tgt}' step to modify")
                continue
            if "filter" in eff:
                op.setdefault("_omen_filters", []).append(eff["filter"])
            for k in ("count", "distribution", "weight_boost", "consume"):
                if k in eff:
                    op[k] = eff[k]
    return ops, problems


def compile_steps(rules: Rules, base: BaseDef, action: Action) -> list:
    """Action -> atomic steps. Raises NotSimulatable with the reason."""
    cur = rules.currencies[action.currency_id]
    spec = cur.tiers[action.tier]
    omens = [rules.omens[o] for o in action.omen_ids]
    ops, problems = effective_ops(rules, cur, spec, omens)
    if problems:
        raise NotSimulatable("; ".join(problems))
    steps: list = []
    guaranteed_later = action.guaranteed if any(o.get("op") == "add_guaranteed" for o in ops) else None
    for op in ops:
        name = op.get("op")
        if name not in SUPPORTED_OPS:
            raise NotSimulatable(f"op '{name}' is not modelled by the engine")
        filters = _op_filters(op)
        bad = _filters_supported(filters)
        if bad and not (name == "add_unrevealed_desecrated" and all(
                f in LORD_OMENS or f in AFFIXES for f in filters)):
            raise NotSimulatable(f"{name}: {bad}")
        if name in ("upgrade_rarity", "set_rarity"):
            steps.append(SetRarity(op.get("to", "rare")))
        elif name == "clear_mods":
            steps.append(ClearMods(filters))
        elif name == "remove_random":
            room = guaranteed_later if rules.enabled("essence_make_room") else None
            for _ in range(int(op.get("count") or 1)):
                steps.append(RemoveOne(filters, op.get("only_if"), room))
        elif name == "add_random":
            steps.extend(_add_steps(rules, spec, op, filters))
        elif name == "add_guaranteed":
            if action.guaranteed is None:
                if guaranteed_entry(spec, base) is None:
                    where = [str(r.get("classes") or r.get("jewel")) for r in guaranteed_refs(spec)]
                    raise NotApplicable(f"{spec.name} cannot be used on {base.item_class}: it "
                                        f"guarantees a mod only on {'; '.join(where) or 'nothing'}")
                raise NotSimulatable(f"{spec.name}: guaranteed mod for {base.item_class} "
                                     "could not be resolved to an affix/group; pass the mod id")
            crafted = bool(op.get("crafted", cur.family in ("essence", "alloy", "liquid_emotion")))
            steps.append(AddGuaranteed(action.guaranteed, crafted))
        elif name == "fracture_random":
            steps.extend(FractureOne(filters) for _ in range(int(op.get("count") or 1)))
        elif name == "add_unrevealed_desecrated":
            if op.get("special_pool"):
                raise NotSimulatable(f"{spec.name}: special pool '{op['special_pool']}' "
                                     "(otherworldly mods, unknown chance) not modelled")
            affs = {f for f in filters if f in AFFIXES}
            lords = {LORD_OMENS[f] for f in filters if f in LORD_OMENS}
            if len(affs) > 1:
                raise NotSimulatable("Sinistral and Dextral Necromancy contradict each other")
            if len(lords) > 1:
                raise NotSimulatable(f"lord omens contradict each other: {sorted(lords)}")
            reveal = next((o for o in ops if o.get("op") == "reveal_desecrated"), {})
            step = AddDesecrated(next(iter(affs), None),
                                 int(op.get("min_mod_level") or spec.min_mod_level or 0),
                                 next(iter(lords), None), int(reveal.get("choices") or 1),
                                 int(reveal.get("rerolls") or 0))
            steps.extend(step for _ in range(int(op.get("count") or 1)))
        elif name == "set_quality":
            kind = str(op.get("type") or "")
            steps.append(SetCatalyst(kind.split(":", 1)[-1], int(op.get("amount") or 0),
                                     int(op.get("cap") or 20)))
    return steps


def _add_steps(rules: Rules, spec: TierSpec, op: dict, filters: tuple[str, ...]) -> list[AddOne]:
    if op.get("weight_boost"):
        if not rules.enabled("catalysing_as_filter"):
            raise NotSimulatable("Catalysing Exaltation boost size is unknown "
                                 "(enable 'catalysing_as_filter' for an upper bound)")
    same_tag = "same_tag_as_existing" in filters
    if same_tag and not rules.enabled("homogenising_shared_tag"):
        raise NotSimulatable("Homogenising 'same type' semantics disabled (contested rule)")
    tags = frozenset(f[4:] for f in filters if f.startswith("tag:")) or None
    affixes = [f for f in filters if f in AFFIXES]
    if len(set(affixes)) > 1:
        raise NotSimulatable("conflicting affix restrictions (prefix and suffix) on one pick")
    affix = affixes[0] if affixes else None
    lvl = spec.min_mod_level
    out: list = []
    if op.get("distribution"):
        for aff in AFFIXES:
            for _ in range(int(op["distribution"].get(aff, 0))):
                out.append(AddOne(aff, lvl, tags, same_tag, required=not out))
    else:
        for i in range(int(op.get("count") or 1)):
            out.append(AddOne(affix, lvl, tags, same_tag, required=(i == 0)))
    if op.get("weight_boost"):
        out = [replace(s, tags=frozenset({"__catalyst__"})) for s in out]
    if op.get("consume"):
        out.append(ConsumeQuality())
    return out


# --------------------------------------------------------------------------- checks


def _mod_ok(rules: Rules, im: ItemMod, filters) -> bool:
    m = im.mod
    for f in filters:
        if f in ("any", "non_fractured", "lowest_mod_level", "same_tag_as_existing"):
            continue
        if f in AFFIXES and m.affix != f:
            return False
        if f == "desecrated" and not im.desecrated:
            return False
        if f == "crafted" and not im.crafted:
            return False
        if f == "non_crafted" and im.crafted:
            return False
        if f == "fracturable" and (im.fractured or (
                im.desecrated and rules.limit("desecrated_mods_fracturable", True) is False)):
            return False
        if f.startswith("tag:") and f[4:] not in m.tags:
            return False
    return True


def _families_for_limits(cur: CurrencyDef, spec: TierSpec) -> set[str]:
    fam = cur.families(spec)
    if spec.label in ("perfect", "corrupted"):
        fam.add(f"{spec.label}_essence")
    return fam


def check(ctx: CraftContext, item: ItemState, action: Action, steps: list) -> list[str]:
    """Why the action cannot be used on this item (empty list = usable)."""
    rules = ctx.rules
    cur = rules.currencies[action.currency_id]
    spec = cur.tiers[action.tier]
    errs: list[str] = []
    at = spec.applies_to or {}
    if item.corrupted and rules.limit("corrupted_items_unmodifiable", True):
        errs.append("item is corrupted")
    if at.get("rarity") and item.rarity not in at["rarity"]:
        errs.append(f"{spec.name} needs rarity {at['rarity']}, item is {item.rarity}")
    if at.get("fractured") is False and item.has_fractured() and rules.enabled("fractured_mods_max"):
        errs.append("item already has a fractured mod")
    if at.get("classes") and not class_matches(ctx.base.item_class, list(at["classes"])):
        errs.append(f"{spec.name} cannot be used on {ctx.base.item_class} (classes {at['classes']})")
    if at.get("max_item_level") and item.ilvl > int(at["max_item_level"]):
        errs.append(f"item level {item.ilvl} > {at['max_item_level']}")
    for pre in spec.preconditions:
        if not isinstance(pre, dict):
            errs.append(f"precondition {pre!r} not understood")
            continue
        if pre.get("open_affix") and not ctx.open_affixes(item):
            errs.append("no open affix slot")
        if "min_mods" in pre:
            f = pre.get("mod_filter", "any")
            n = sum(1 for im in item.mods if _mod_ok(rules, im, (f,)) and not
                    (f == "non_fractured" and im.fractured))
            if n < int(pre["min_mods"]):
                errs.append(f"needs at least {pre['min_mods']} {f} mods (item has {n})")
        if "max_desecrated_mods" in pre and rules.enabled("desecrated_mods_max"):
            # the bones' {max_desecrated_mods: 0} restates the global 1-desecrated-mod limit:
            # rules_off=['desecrated_mods_max'] switches both (audit CR3-08)
            n = sum(1 for im in item.mods if im.desecrated)
            if n > int(pre["max_desecrated_mods"]):
                errs.append(f"item has {n} desecrated mods (max {pre['max_desecrated_mods']})")
        if "min_quality" in pre and item.quality < int(pre["min_quality"]):
            errs.append(f"needs quality >= {pre['min_quality']}")
        if "item_has_fractured" in pre and bool(pre["item_has_fractured"]) != item.has_fractured():
            errs.append("fractured-mod precondition not met")
    for om_id in action.omen_ids:
        eff = rules.omens[om_id].effect
        if eff.get("requires_rarity") and item.rarity != eff["requires_rarity"]:
            errs.append(f"{rules.omens[om_id].name} only triggers on {eff['requires_rarity']} items")
        rc = eff.get("requires_class")
        if rc and not class_matches(ctx.base.item_class, rc if isinstance(rc, list) else [rc]):
            errs.append(f"{rules.omens[om_id].name} only triggers on {rc}")
    # global limits
    fams = _families_for_limits(cur, spec)
    crafted_max = rules.limit("crafted_mods_max")
    lim = rules.limits.get("crafted_mods_max")
    if crafted_max is not None and any(isinstance(s, AddGuaranteed) and s.crafted for s in steps) \
            and (not lim.applies_to or fams & set(lim.applies_to)):
        if sum(1 for im in item.mods if im.crafted) >= int(crafted_max):
            errs.append(f"item already has {crafted_max} crafted mod(s) (contested rule "
                        "'crafted_mods_max')")
    des_max = rules.limit("desecrated_mods_max")
    if des_max is not None and any(isinstance(s, AddDesecrated) for s in steps):
        if sum(1 for im in item.mods if im.desecrated) >= int(des_max):
            errs.append(f"item already has {des_max} desecrated mod(s)")
    top = rules.max_rarity(ctx.base.item_class)
    if top is not None:
        rank = {"normal": 0, "magic": 1, "rare": 2}
        if any(isinstance(s, SetRarity) and rank.get(s.to, 2) > rank.get(top, 2) for s in steps):
            errs.append(f"{spec.name} cannot be used on {ctx.base.item_class}: flasks, charms and "
                        f"relics can be at most {top}")
    for st in steps:
        if isinstance(st, AddDesecrated):
            errs.extend(_desecrated_errors(ctx, item, st))
            break
    if errs:
        return errs
    # first random/guaranteed effect must be possible
    state = item
    for st in steps:
        if isinstance(st, (SetRarity, ClearMods, ConsumeQuality, SetCatalyst)):
            state = outcomes(ctx, state, st)[0][1]
            continue
        if isinstance(st, AddOne) and st.required and not _add_choices(ctx, state, st):
            errs.append("no mod can be added (slots full, groups taken or filters exclude all)")
        elif isinstance(st, RemoveOne):
            skipped = st.only_if == "no_open_affix" and ctx.open_affixes(state)
            if not skipped and not _removable(ctx, state, st):
                errs.append("no removable mod matches the filter")
        elif isinstance(st, AddGuaranteed) and not any(isinstance(s, RemoveOne) for s in steps):
            if not _guaranteed_fits(ctx, state, st.mod):
                errs.append("guaranteed mod does not fit (group taken or affix full)")
        break
    return errs


def _desecrated_errors(ctx: CraftContext, item: ItemState, st: AddDesecrated) -> list[str]:
    """Where a bone's mod cannot go: a forced side that is full while the other side is open
    (the bone then does not replace a mod), or a lord with no mod for this base / item level."""
    errs = []
    open_a = ctx.open_affixes(item)
    if st.affix and open_a and st.affix not in open_a:
        errs.append(f"no open {st.affix} slot for the desecrated mod")
    elif st.affix and not open_a:
        # Full item + Necromancy: the bone first removes a random mod, and which side it may
        # take is not documented (wiki/poe2db describe only 'adds a prefix/suffix'). Modelling
        # it as 'any side' made the forced mod vanish half the time (audit CR3-01), so the
        # action is refused instead of guessed.
        side = "Sinistral" if st.affix == "prefix" else "Dextral"
        errs.append(f"the item is full: what Omen of {side} Necromancy does when the bone has "
                    f"to remove a mod first is undocumented, so it is not simulated; annul a "
                    f"{st.affix} first (Orb of Annulment + Omen of {side} Annulment) and "
                    "desecrate into the open slot")
    if st.lord:
        sides = [st.affix] if st.affix else list(AFFIXES)
        if not any(m.lord == st.lord and m.affix in sides and st.min_level <= m.level <= item.ilvl
                   for m in ctx.pool):
            errs.append(f"no {st.lord.title()} desecrated {'/'.join(sides)} mod can roll on "
                        f"{ctx.base.name} at item level {item.ilvl}"
                        + (f" (bone minimum mod level {st.min_level})" if st.min_level else ""))
    return errs


# --------------------------------------------------------------------------- outcomes


def _removable(ctx: CraftContext, s: ItemState, st: RemoveOne) -> list[int]:
    idx = [i for i, im in enumerate(s.mods) if not im.fractured and _mod_ok(ctx.rules, im, st.filters)]
    if st.make_room is not None and idx:
        g = set(st.make_room.groups)
        same = [i for i in idx if set(s.mods[i].mod.groups) & g]
        if same:
            idx = same
        elif s.count(st.make_room.affix) >= ctx.limits(s.rarity).get(st.make_room.affix, 0):
            idx = [i for i in idx if s.mods[i].mod.affix == st.make_room.affix] or idx
    if "lowest_mod_level" in st.filters and idx:
        low = min(s.mods[i].mod.level for i in idx)
        idx = [i for i in idx if s.mods[i].mod.level == low]
    return idx


def _add_choices(ctx: CraftContext, s: ItemState, st: AddOne) -> list[tuple[ModDef, float]]:
    tags = st.tags
    if tags == frozenset({"__catalyst__"}):
        tags = frozenset({s.catalyst}) if s.catalyst else frozenset()
    if st.same_tag:
        existing = frozenset(t for im in s.mods for t in im.mod.tags)
        tags = existing if tags is None else tags & existing
    if tags is not None and not tags:
        return []
    return ctx.candidates(s, st.min_level, st.affix, tags)


def _guaranteed_fits(ctx: CraftContext, s: ItemState, mod: ModDef) -> bool:
    rep = ctx.projection.rep(mod)
    if set(rep.groups) & s.groups():
        return False
    return s.count(rep.affix) < ctx.limits(s.rarity).get(rep.affix, 0)


def outcomes(ctx: CraftContext, s: ItemState, st) -> list[tuple[float, ItemState]]:
    """All results of one atomic step with probabilities (cached per context)."""
    key = (s, st)
    hit = ctx._out_cache.get(key)
    if hit is not None:
        return hit
    # Interned results: equal states reached along different paths become one object, so the
    # planner's dict lookups hit the identity fast path instead of comparing mod tuples.
    states = ctx._state_intern
    res = [(p, states.setdefault(x, x)) for p, x in _outcomes(ctx, s, st)]
    ctx._out_cache[key] = res
    return res


def _outcomes(ctx: CraftContext, s: ItemState, st) -> list[tuple[float, ItemState]]:
    if isinstance(st, SetRarity):
        return [(1.0, s.replace(rarity=st.to))]
    if isinstance(st, ClearMods):
        keep = tuple(im for im in s.mods if im.fractured or not _mod_ok(ctx.rules, im, st.filters))
        return [(1.0, s.replace(mods=keep))]
    if isinstance(st, ConsumeQuality):
        return [(1.0, s.replace(quality=0, catalyst=None))]
    if isinstance(st, SetCatalyst):
        q = s.quality if s.catalyst == st.kind else 0
        return [(1.0, s.replace(catalyst=st.kind, quality=min(st.cap, q + st.amount)))]
    if isinstance(st, RemoveOne):
        if st.only_if == "no_open_affix" and ctx.open_affixes(s):
            return [(1.0, s)]
        idx = _removable(ctx, s, st)
        if not idx:
            return [(1.0, s)]
        acc: dict[ItemState, float] = defaultdict(float)
        for i in idx:
            acc[s.replace(mods=s.mods[:i] + s.mods[i + 1:])] += 1.0 / len(idx)
        return [(p, x) for x, p in acc.items()]
    if isinstance(st, AddOne):
        ch = _add_choices(ctx, s, st)
        total = sum(w for _, w in ch)
        if total <= 0:
            return [(1.0, s)]
        return [(w / total, s.replace(mods=s.mods + (ItemMod(m),))) for m, w in ch]
    if isinstance(st, AddGuaranteed):
        if not _guaranteed_fits(ctx, s, st.mod):
            return [(1.0, s)]
        return [(1.0, s.replace(mods=s.mods + (ItemMod(ctx.projection.rep(st.mod),
                                                       crafted=st.crafted),)))]
    if isinstance(st, FractureOne):
        idx = [i for i, im in enumerate(s.mods)
               if not im.fractured and _mod_ok(ctx.rules, im, st.filters)]
        if not idx:
            return [(1.0, s)]
        acc = defaultdict(float)
        for i in idx:
            im = s.mods[i]
            acc[s.replace(mods=s.mods[:i] + (replace(im, fractured=True),) + s.mods[i + 1:])] += \
                1.0 / len(idx)
        return [(p, x) for x, p in acc.items()]
    if isinstance(st, AddDesecrated):
        open_a = sorted(ctx.open_affixes(s) & ({st.affix} if st.affix else set(AFFIXES)))
        if not open_a:
            return [(1.0, s)]
        cands = {a: ctx.reveal_candidates(s, a, st.min_level, st.lord) for a in open_a}
        # affix of the new mod: uniform over open affixes that can offer anything (assumption)
        sides = [a for a in open_a if cands[a]]
        if not sides:         # nothing to offer: an unrevealed placeholder holds the slot
            out = []
            for aff in open_a:
                ph = ModDef(id=f"~desecrated_{aff}", affix=aff, groups=(f"~desecrated_{aff}",),
                            level=0, text=f"unrevealed desecrated {aff}")
                out.append((1.0 / len(open_a),
                            s.replace(mods=s.mods + (ItemMod(ph, desecrated=True),))))
            return out
        acc: dict[ItemState, float] = defaultdict(float)
        for aff in sides:
            for p, m in _reveal_pick(ctx, cands[aff], st.choices, st.rerolls, s):
                acc[s.replace(mods=s.mods + (ItemMod(m, desecrated=True),))] += p / len(sides)
        return [(p, x) for x, p in acc.items()]
    raise TypeError(f"unknown step {st!r}")


def _reveal_pick(ctx: CraftContext, cands: list[tuple[ModDef, float]], choices: int,
                 rerolls: int, item: ItemState | None = None) -> list[tuple[float, ModDef]]:
    """Which offered mod the player keeps. Options are `choices` independent weighted draws;
    the player ranks them by what keeping them does to THIS item: target met first, then how
    much of the unmet target it adds, then a neutral mod over one that would block a target
    group (same group, wrong tier, or a clause the item already meets), and keeps the best one
    shown. With `rerolls`, a showing without any useful mod is redrawn. Without a target every
    option ranks equal: the kept mod has the single-draw distribution."""
    total = sum(w for _, w in cands)
    if total <= 0:
        return []
    proj = ctx.projection
    tgt = proj.target
    base_prog = tgt.progress(item, proj.sig) if (tgt is not None and item is not None) else 0.0

    def rank(m: ModDef) -> tuple[int, float, int]:
        if tgt is None or item is None:
            n = sum(proj.sig(m))
            blocks = not n and bool(set(m.groups) & proj.relevant_groups)
            return 0, float(n), 0 if blocks else 1
        after = item.replace(mods=item.mods + (ItemMod(m, desecrated=True),))
        done = tgt.satisfied(after, proj.sig)
        gain = tgt.progress(after, proj.sig) - base_prog
        gain = round(gain, 9) if gain > 1e-9 else 0.0
        blocks = not gain and bool(set(m.groups) & proj.relevant_groups)
        return int(done), gain, 0 if blocks else 1

    classes: dict[tuple[int, float, int], list[tuple[ModDef, float]]] = defaultdict(list)
    for m, w in cands:
        classes[rank(m)].append((m, w / total))
    n = max(1, choices)
    first: list[tuple[float, ModDef, bool]] = []     # (P kept on one showing, mod, useful)
    above = 0.0
    for key in sorted(classes, reverse=True):
        mass = sum(p for _, p in classes[key])
        p_class = (1.0 - above) ** n - (1.0 - above - mass) ** n
        above += mass
        for m, p in classes[key]:
            first.append((p_class * p / mass if mass > 0 else 0.0, m, key[0] > 0 or key[1] > 0))
    useful = sum(p for key, xs in classes.items() if key[0] > 0 or key[1] > 0 for _, p in xs)
    q0 = max(0.0, 1.0 - useful) ** n                 # P(no target mod among the options)
    keep_useful = sum(q0 ** i for i in range(max(0, rerolls) + 1))
    out = [(p * (keep_useful if u else q0 ** max(0, rerolls)), m) for p, m, u in first]
    return [(p, m) for p, m in out if p > 0]


# --------------------------------------------------------------------------- apply / sample


def _prepare(ctx: CraftContext, item: ItemState, action: Action) -> tuple[ItemState, list]:
    steps = compile_steps(ctx.rules, ctx.base, action)
    item = ctx.projection.project_item(item)
    errs = check(ctx, item, action, steps)
    if errs:
        raise CraftError("; ".join(errs))
    return item, steps


def apply(ctx: CraftContext, item: ItemState, action: Action,
          max_states: int = 200_000) -> dict[ItemState, float]:
    """Exact distribution of resulting items (in ctx's projection)."""
    item, steps = _prepare(ctx, item, action)
    dist: dict[ItemState, float] = {item: 1.0}
    for st in steps:
        new: dict[ItemState, float] = defaultdict(float)
        for s, p in dist.items():
            for q, s2 in outcomes(ctx, s, st):
                new[s2] += p * q
            if len(new) > max_states:
                raise StateLimit(f"more than {max_states} intermediate states")
        dist = new
    return dict(dist)


def sample(ctx: CraftContext, item: ItemState, action: Action, rng: random.Random,
           steps: list | None = None) -> ItemState:
    """One random result of the action (same distribution as `apply`). `steps`: precompiled
    steps of the action (Monte-Carlo loops compile once)."""
    if steps is None:
        item, steps = _prepare(ctx, item, action)
    else:
        item = ctx.projection.project_item(item)
        errs = check(ctx, item, action, steps)
        if errs:
            raise CraftError("; ".join(errs))
    s = item
    for st in steps:
        s = _sample_step(ctx, s, st, rng)
    return s


def _pick(rng: random.Random, weights) -> int:
    r = rng.random() * sum(weights)
    acc = 0.0
    for i, w in enumerate(weights):
        acc += w
        if r < acc:
            return i
    return len(weights) - 1


def _sample_step(ctx: CraftContext, s: ItemState, st, rng: random.Random) -> ItemState:
    """Draw one outcome of a step without building the whole outcome list: a random add on the
    concrete pool has ~100 outcomes, and materialising them all per sample made Monte-Carlo the
    slowest part of craft_plan. Must stay equivalent to `_outcomes` (tests compare them)."""
    if isinstance(st, AddOne):
        ch = _add_choices(ctx, s, st)
        if not ch or sum(w for _, w in ch) <= 0:
            return s
        m = ch[_pick(rng, [w for _, w in ch])][0]
        return s.replace(mods=s.mods + (ItemMod(m),))
    if isinstance(st, RemoveOne):
        if st.only_if == "no_open_affix" and ctx.open_affixes(s):
            return s
        idx = _removable(ctx, s, st)
        if not idx:
            return s
        i = idx[rng.randrange(len(idx))]
        return s.replace(mods=s.mods[:i] + s.mods[i + 1:])
    outs = outcomes(ctx, s, st)
    if len(outs) == 1:
        return outs[0][1]
    return outs[_pick(rng, [p for p, _ in outs])][1]


# --------------------------------------------------------------------------- odds


def needs_detail(rules: Rules, base: BaseDef, action: Action) -> tuple[bool, bool]:
    """(keep_levels, keep_tags) the projection must preserve for this action."""
    try:
        steps = compile_steps(rules, base, action)
    except NotSimulatable:
        return False, False
    lv = any(isinstance(s, RemoveOne) and "lowest_mod_level" in s.filters for s in steps)
    tg = any(isinstance(s, AddOne) and (s.same_tag or s.tags) for s in steps)
    return lv, tg


def scaled_pools(pool: list[ModDef], sig) -> list[tuple[str, list[ModDef]]]:
    """Sensitivity scenarios.

    * estimate sources disagree -> target mods at the lowest / highest source weight;
    * non-exact weights of target mods (or, if those are exact, of the other mods) x0.5 / x2
      (scaling everything equally would change nothing).
    """
    out = []
    spread = [m for m in pool if any(sig(m)) and m.weight_lo is not None]
    if spread:
        for label, attr in (("low", "weight_lo"), ("high", "weight_hi")):
            out.append((f"estimate sources: target mods at {label} source weight",
                        [replace(m, weight=getattr(m, attr)) if any(sig(m)) and
                         m.weight_lo is not None else m for m in pool]))
    tgt = [m for m in pool if m.confidence != "exact" and any(sig(m))]
    if tgt:
        sel = {m.id for m in tgt}
        label = "non-exact target-mod weights"
    else:
        other = [m for m in pool if m.confidence != "exact"]
        if not other:
            return out
        sel = {m.id for m in other}
        label = "non-exact other-mod weights"
    for f in (0.5, 2.0):
        out.append((f"{label} x{f:g}",
                    [replace(m, weight=m.weight * f) if m.id in sel else m for m in pool]))
    return out


@dataclass
class OddsResult:
    probability: float
    low: float
    high: float
    method: str                      # exact | monte_carlo
    stderr: float = 0.0
    already: float = 0.0             # target already satisfied before the action
    scenarios: dict = field(default_factory=dict)
    weights_confidence: dict = field(default_factory=dict)
    outcomes: int = 0


def weights_summary(pool: list[ModDef], ilvl: int, sig) -> dict:
    tgt = [m for m in pool if m.level <= ilvl and any(sig(m))]
    elig = [m for m in pool if m.level <= ilvl and not m.lord]   # the randomly rollable pool
    return {"target_mods": worst_confidence(m.confidence for m in tgt) if tgt else "n/a",
            "pool": worst_confidence(m.confidence for m in elig) if elig else "n/a",
            "pool_mods": len(elig),
            "by_confidence": {c: sum(1 for m in elig if m.confidence == c)
                              for c in ("exact", "estimated", "uniform")}}


def _odds_once(rules, base, pool, item, action, target, mc_samples, seed) -> tuple[float, str, float, int]:
    lv, tg = needs_detail(rules, base, action)
    ctx = make_context(rules, base, pool, target, "group", lv, tg)
    try:
        dist = apply(ctx, item, action)
        p = sum(q for s, q in dist.items() if target.satisfied(s, ctx.sig))
        return p, "exact", 0.0, len(dist)
    except StateLimit:
        ctx = make_context(rules, base, pool, target, "concrete")
        rng = random.Random(seed)
        hits = sum(target.satisfied(sample(ctx, item, action, rng), ctx.sig)
                   for _ in range(mc_samples))
        p = hits / mc_samples
        return p, "monte_carlo", math.sqrt(max(p * (1 - p), 1e-12) / mc_samples), 0


def odds(rules: Rules, base: BaseDef, pool: list[ModDef], item: ItemState, action: Action,
         target: Target, sensitivity: bool = True, mc_samples: int = 20000,
         seed: int = 1) -> OddsResult:
    """P(item satisfies target after one use of action), with a weight-sensitivity range."""
    ctx0 = make_context(rules, base, pool, target, "concrete")
    already = 1.0 if target.satisfied(item, ctx0.sig) else 0.0
    p, method, se, n = _odds_once(rules, base, pool, item, action, target, mc_samples, seed)
    scen = {"nominal": p}
    if sensitivity:
        for label, sp in scaled_pools(pool, ctx0.sig):
            scen[label] = _odds_once(rules, base, sp, item, action, target, mc_samples, seed)[0]
    vals = list(scen.values())
    return OddsResult(probability=p, low=min(vals), high=max(vals), method=method, stderr=se,
                      already=already, scenarios=scen,
                      weights_confidence=weights_summary(pool, item.ilvl, ctx0.sig), outcomes=n)


# --------------------------------------------------------------------------- target parsing


def parse_matcher(spec) -> Matcher:
    if isinstance(spec, str):
        return Matcher(text=spec.lower())
    ids = spec.get("mod_ids") or ([spec["mod_id"]] if spec.get("mod_id") else [])
    groups = spec.get("groups") or ([spec["group"]] if spec.get("group") else [])
    return Matcher(mod_ids=frozenset(ids), groups=frozenset(g.lower() for g in groups),
                   text=(spec.get("text") or "").lower(),
                   max_tier=spec.get("max_tier"), min_level=spec.get("min_level"),
                   affix=spec.get("affix"))


def parse_target(specs: list) -> Target:
    """[{"group": "Life", "max_tier": 2}, "fire resistance",
        {"any_of": [{...}, {...}], "count": 2}]  -> Target (all clauses must hold)."""
    clauses = []
    for sp in specs:
        if isinstance(sp, dict) and "any_of" in sp:
            clauses.append(Clause(tuple(parse_matcher(x) for x in sp["any_of"]),
                                  int(sp.get("count", 1))))
        else:
            clauses.append(Clause((parse_matcher(sp),),
                                  int(sp.get("count", 1)) if isinstance(sp, dict) else 1))
    return Target(tuple(clauses))


def unmatched_clauses(target: Target, pool: list[ModDef], ilvl: int) -> list[str]:
    """Clauses no rollable mod can satisfy (typo in text, tier too high for ilvl...)."""
    out = []
    for c, desc in zip(target.clauses, target.describe(), strict=True):
        n = sum(1 for m in pool if m.level <= ilvl and any(mt.matches(m) for mt in c.matchers))
        if n == 0:
            out.append(desc)
    return out


def resolve_mod(pool: list[ModDef], spec) -> ModDef:
    """current_mods entry -> ModDef: a ModDef / {"mod": ModDef} (from item_text), mod id,
    {"group": G, "tier": T}, an affix name ("Rotund"), or a mod line with its rolled value
    ("+92 to maximum Life" -> the tier whose range holds 92)."""
    if isinstance(spec, ModDef):
        return spec
    if isinstance(spec, dict) and isinstance(spec.get("mod"), ModDef):
        return spec["mod"]
    if isinstance(spec, dict) and "id" not in spec and "group" in spec:
        g = spec["group"].lower()
        cands = [m for m in pool if g in m.group_names()
                 and (spec.get("tier") is None or m.tier == spec["tier"])]
        if len({m.id for m in cands}) == 1:
            return cands[0]
        if not cands:
            raise CraftError(f"mod {spec!r} is not in this base's pool")
        raise CraftError(f"mod {spec!r} is ambiguous: {[m.id for m in cands[:8]]}")
    key = spec["id"] if isinstance(spec, dict) else spec
    try:
        return find_mod(pool, str(key)).mod
    except ResolveError as e:
        raise CraftError(str(e)) from e


def build_item(pool: list[ModDef], ilvl: int, mods: list, rarity: str | None = None,
               rules: Rules | None = None, base: BaseDef | None = None,
               quality: int = 0, catalyst: str | None = None, corrupted: bool = False) -> ItemState:
    ims = []
    for spec in mods or []:
        m = resolve_mod(pool, spec)
        flags = spec if isinstance(spec, dict) else {}
        # an Abyssal lord mod only ever comes from desecration: it IS the item's desecrated
        # mod whether or not the input said so (audit CR3-02: by id it was a normal mod, so a
        # second bone was allowed and Omen of Light found nothing to remove)
        ims.append(ItemMod(m, bool(flags.get("fractured")),
                           bool(flags.get("crafted") or flags.get("essence")),
                           bool(flags.get("desecrated")) or bool(m.lord)))
    if rarity is None:
        npre = sum(1 for im in ims if im.mod.affix == "prefix")
        nsuf = len(ims) - npre
        rarity = "normal" if not ims else ("magic" if npre <= 1 and nsuf <= 1 else "rare")
    item = ItemState(rarity, ilvl, tuple(ims), corrupted, quality, catalyst)
    if rules and base:
        lim = rules.affix_limits(base.item_class, rarity)
        for a in AFFIXES:
            if item.count(a) > lim.get(a, 0):
                raise CraftError(f"{item.count(a)} {a}es exceed the {rarity} limit {lim.get(a)}")
        groups = [g for im in ims for g in im.mod.groups]
        if len(groups) != len(set(groups)):
            raise CraftError("two current mods share a mod group")
    return item


# --------------------------------------------------------------------------- simulatability


def simulatable(rules: Rules, cur: CurrencyDef, tier: int = 0) -> str | None:
    """None if the engine can simulate this currency tier, else the reason."""
    spec = cur.tiers[tier]
    if cur.removed:
        return "removed in this patch"
    for op in spec.ops:
        name = op.get("op")
        if name not in SUPPORTED_OPS:
            return f"op '{name}' not modelled"
        bad = _filters_supported(_op_filters(op))
        if bad and name != "add_unrevealed_desecrated":
            return bad
        if name == "add_guaranteed" and not op.get("mod_ref"):
            return "add_guaranteed without mod_ref"
        if name == "add_unrevealed_desecrated" and op.get("special_pool"):
            return f"special pool '{op['special_pool']}' (otherworldly mods) not modelled"
    for pre in spec.preconditions:
        if not isinstance(pre, dict) or set(pre) - SUPPORTED_PRECONDITIONS:
            return f"precondition {pre!r} not modelled"
    if not spec.ops:
        return "no ops"
    return None


def omen_simulatable(rules: Rules, om: OmenDef) -> str | None:
    eff = om.effect
    if eff.get("disabled"):
        return "disabled"
    unknown = set(eff) - KNOWN_EFFECT_KEYS
    if unknown:
        return f"effect keys {sorted(unknown)} not modelled"
    for op in eff.get("replace_ops") or []:
        if op.get("op") not in SUPPORTED_OPS:
            return f"replacement op '{op.get('op')}' not modelled"
    f = eff.get("filter")
    if f and f not in SIMPLE_FILTERS and not f.startswith("tag:") and f not in LORD_OMENS:
        return f"filter '{f}' not modelled"
    if f == "same_tag_as_existing" and not rules.enabled("homogenising_shared_tag"):
        return "contested rule 'homogenising_shared_tag' disabled"
    if eff.get("weight_boost") and not rules.enabled("catalysing_as_filter"):
        return "boost size unknown ('catalysing_as_filter' disabled)"
    targets = [c for c in rules.currencies.values()
               if any(set(om.modifies) & c.families(t) for t in c.tiers)]
    if targets and all(any(simulatable(rules, c, i) for i in range(len(c.tiers))) for c in targets):
        return "modifies only currencies the engine cannot simulate"
    return None


# --------------------------------------------------------------------------- planning (MDP)

RESTART = -1


@dataclass
class PlanResult:
    feasible: bool
    expected_cost: float
    start: ItemState
    policy: dict[ItemState, int]
    states: list[ItemState]
    visits: dict[ItemState, float]
    expected_uses: dict[str, float]
    actions: list[Action]
    costs: list[float]
    restart_cost: float | None
    ctx: CraftContext
    n_states: int
    reason: str = ""
    # policy edges of live states: state -> [(next state, p)] (for the human-readable chain)
    edges: dict[ItemState, list[tuple[ItemState, float]]] = field(default_factory=dict)
    # expected uses per action index (RESTART included) under the policy
    action_uses: dict[int, float] = field(default_factory=dict)
    note: str = ""                       # e.g. policy search cut short by the time budget
    stats: dict = field(default_factory=dict)


def _action_dist(ctx: CraftContext, s: ItemState, steps: list) -> dict[ItemState, float]:
    cur: dict[ItemState, float] = {s: 1.0}
    for st in steps:
        nxt: dict[ItemState, float] = defaultdict(float)
        for x, p in cur.items():
            for q, y in outcomes(ctx, x, st):
                nxt[y] += p * q
        cur = nxt
    return cur


def _enumerate(ctx: CraftContext, start: ItemState, fresh: ItemState | None, target: Target,
               actions: list[Action], max_states: int, deadline: float | None = None):
    steps_cache: dict[int, list] = {}
    rarities: dict[int, frozenset[str] | None] = {}     # cheap pre-filter before check()
    for i, a in enumerate(actions):
        try:
            steps_cache[i] = compile_steps(ctx.rules, ctx.base, a)
        except NotSimulatable:
            continue
        r = (ctx.rules.currencies[a.currency_id].tiers[a.tier].applies_to or {}).get("rarity")
        rarities[i] = frozenset([r] if isinstance(r, str) else r) if r else None
    index: dict[ItemState, int] = {}
    states: list[ItemState] = []

    def idx(s: ItemState) -> int:
        if s not in index:
            if len(states) >= max_states:
                raise StateLimit(f"plan state space exceeds {max_states}")
            index[s] = len(states)
            states.append(s)
        return index[s]

    queue = [idx(start)] + ([idx(fresh)] if fresh is not None else [])
    trans: dict[int, list[tuple[int, list[tuple[int, float]]]]] = {}
    goal: set[int] = set()
    head = 0
    while head < len(queue):
        if deadline is not None and time.monotonic() > deadline:
            raise PlanTimeout(f"time budget exhausted after {len(states)} states")
        si = queue[head]
        head += 1
        if si in trans or si in goal:
            continue
        s = states[si]
        if target.satisfied(s, ctx.sig):
            goal.add(si)
            continue
        tr = []
        for ai, steps in steps_cache.items():
            ok_r = rarities[ai]
            if ok_r is not None and s.rarity not in ok_r:
                continue
            if check(ctx, s, actions[ai], steps):
                continue
            dist: dict[int, float] = defaultdict(float)
            for y, p in _action_dist(ctx, s, steps).items():
                dist[idx(y)] += p
            outs = [(j, p) for j, p in dist.items() if p > 0]
            if outs == [(si, 1.0)]:
                continue                      # no-op on this state
            tr.append((ai, outs))
            for j, _ in outs:
                if j not in trans and j not in goal:
                    queue.append(j)
        if fresh is not None and s != fresh:
            tr.append((RESTART, [(index[fresh], 1.0)]))
        trans[si] = tr
    return states, index, trans, goal


def plan_context(rules: Rules, base: BaseDef, pool: list[ModDef], target: Target,
                 actions: list[Action]) -> CraftContext:
    """Projection the planner runs on. Lumped (neutral mods counted per affix) unless an action
    depends on mod levels (Whittling) or tags (Homogenising): a lumped bucket has neither, so
    those plans keep every group (exact transitions, larger state space)."""
    lv = tg = False
    for a in actions:
        x, y = needs_detail(rules, base, a)
        lv, tg = lv or x, tg or y
    if lv or tg:
        return make_context(rules, base, pool, target, "group", lv, tg)
    return make_context(rules, base, pool, target, "lumped")


def plan(rules: Rules, base: BaseDef, pool: list[ModDef], start: ItemState, target: Target,
         actions: list[Action], costs: list[float], restart_cost: float | None = None,
         max_states: int = 20000, max_iter: int = 100,
         deadline: float | None = None, solve_deadline: float | None = None,
         final_deadline: float | None = None) -> PlanResult:
    """Cheapest-expected-cost policy (stochastic shortest path, policy iteration).

    States are lumped projections (target-relevant mods exact, other mods counted per affix).
    `restart_cost` enables "start over on a fresh normal base" at that price.
    `deadline` (time.monotonic()) bounds state enumeration and pruning, `solve_deadline`
    (default: deadline) the policy search: the first policy evaluation raises PlanTimeout,
    later improvement rounds stop early instead (the last evaluated policy is returned with
    `note` saying it may not be the cheapest). `final_deadline` bounds the closing expected-visits
    solve (PlanTimeout past it); without it that solve gets a grace period after solve_deadline.
    """
    t_start = time.monotonic()
    sd = solve_deadline if solve_deadline is not None else deadline
    ctx = plan_context(rules, base, pool, target, actions)
    s0 = ctx.projection.project_item(start)
    fresh = ItemState("normal", start.ilvl) if restart_cost is not None else None
    states, index, trans, goal = _enumerate(ctx, s0, fresh, target, actions, max_states, deadline)
    cost_of = {i: c for i, c in enumerate(costs)}
    cost_of[RESTART] = restart_cost or 0.0

    def fail(reason: str) -> PlanResult:
        return PlanResult(False, math.inf, s0, {}, states, {}, {}, actions, costs, restart_cost,
                          ctx, len(states), reason)

    if index[s0] in goal:
        return PlanResult(True, 0.0, s0, {}, states, {s0: 0.0}, {}, actions, costs, restart_cost,
                          ctx, len(states), "target already satisfied")

    # prune actions that can strand the item in a state from which the goal is unreachable
    allowed = {s: list(tr) for s, tr in trans.items()}
    while True:
        alive = set(goal)
        changed = True
        while changed:
            _check_deadline(deadline, "pruning dead ends")
            changed = False
            for s, tr in allowed.items():
                if s not in alive and any(any(j in alive for j, _ in outs) for _, outs in tr):
                    alive.add(s)
                    changed = True
        pruned = False
        for s in list(allowed):
            keep = [(a, outs) for a, outs in allowed[s] if all(j in alive for j, _ in outs)]
            if len(keep) != len(allowed[s]):
                allowed[s] = keep
                pruned = True
        if not pruned:
            break
    if index[s0] not in alive:
        return fail("target unreachable with the given currencies"
                    + ("" if restart_cost is not None else " (restart disallowed)"))

    t_enum = time.monotonic()
    live = [s for s in allowed if s in alive and s not in goal and allowed[s]]
    pos = {s: k for k, s in enumerate(live)}
    n = len(live)

    # (state, action) pairs and their transitions as flat arrays: policy evaluation and
    # improvement are then numpy operations instead of Python loops over every outcome
    # (the loops made craft_plan run 44 s on a body armour with 14 currencies).
    p_row, p_cost, p_act, t_pair, t_col, t_p, first = [], [], [], [], [], [], []
    for s in live:
        r = pos[s]
        first.append(len(p_row))
        for a, outs in allowed[s]:
            pid = len(p_row)
            p_row.append(r)
            p_cost.append(cost_of[a])
            p_act.append(a)
            for j, p in outs:
                t_pair.append(pid)
                t_col.append(pos.get(j, n))       # n = absorbed (goal): value 0
                t_p.append(p)
    p_row_a = np.asarray(p_row, dtype=np.int64)
    p_cost_a = np.asarray(p_cost, dtype=float)
    t_pair_a = np.asarray(t_pair, dtype=np.int64)
    t_col_a = np.asarray(t_col, dtype=np.int64)
    t_p_a = np.asarray(t_p, dtype=float)
    first_a = np.asarray(first, dtype=np.int64)
    t_first = np.flatnonzero(np.r_[True, t_pair_a[1:] != t_pair_a[:-1]])   # per pair (contiguous)

    # initial proper policy: move toward the goal in graph distance (then cheapest)
    d_ext = np.full(n + 1, np.inf)
    d_ext[n] = 0.0
    for _ in range(n + 1):
        _check_deadline(sd, "initial policy")
        pair_d = 1.0 + np.minimum.reduceat(d_ext[t_col_a], t_first)
        new_d = np.minimum(d_ext[:n], np.minimum.reduceat(pair_d, first_a))
        if np.array_equal(new_d, d_ext[:n]):
            break
        d_ext[:n] = new_d
    pair_d = 1.0 + np.minimum.reduceat(d_ext[t_col_a], t_first)
    order = np.lexsort((p_cost_a, pair_d, p_row_a))      # by row, then distance, then cost
    _, firsts = np.unique(p_row_a[order], return_index=True)
    init = order[firsts]
    t_init = time.monotonic()
    ev = {"solves": 0, "solves_s": 0.0, "max_s": 0.0}

    def chain(pol_pairs: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        chosen = np.zeros(len(p_row), dtype=bool)
        chosen[pol_pairs] = True
        m = chosen[t_pair_a]
        return p_row_a[t_pair_a[m]], t_col_a[m], t_p_a[m]

    def evaluate(pol_pairs: np.ndarray, v0: np.ndarray | None, transpose: bool = False,
                 rhs: np.ndarray | None = None, dl: float | None = sd) -> np.ndarray:
        t = time.monotonic()
        rows, cols, probs = chain(pol_pairs)
        b = p_cost_a[pol_pairs] if rhs is None else rhs
        if transpose:
            keep = cols < n
            rows, cols, probs = cols[keep], rows[keep], probs[keep]
        try:
            return _solve_chain(n, rows, cols, probs, b, v0, dl)
        finally:
            took = time.monotonic() - t
            ev["solves"] += 1
            ev["solves_s"] += took
            ev["max_s"] = max(ev["max_s"], took)

    # Modified policy iteration: after an improvement the new policy is evaluated only
    # approximately (a few cheap sparse sweeps from the old values); an exact solve is done when
    # no further improvement shows, so the result is still greedy w.r.t. its exact values (=
    # optimal), with 2-3 dense solves instead of one per round. A solve cannot be interrupted,
    # so one that would end past the deadline (judged by the slowest so far) is not started.
    stop_note = ("policy search stopped by the time budget: the plan is valid but may not be "
                 "the cheapest")
    pol = init.copy()
    V = evaluate(pol, None)
    exact = True
    note = ""
    iters = 1
    v_ext = np.zeros(n + 1)
    for _ in range(max_iter):
        if sd is not None and time.monotonic() > sd:
            note = stop_note
            break
        v_ext[:n] = V
        q = p_cost_a + np.bincount(t_pair_a, weights=t_p_a * v_ext[t_col_a],
                                   minlength=len(p_row))
        best_q = np.minimum.reduceat(q, first_a)
        cur_q = q[pol]
        improve = best_q < cur_q - 1e-9 * (1 + np.abs(cur_q))
        if not improve.any():
            if exact:
                break
            if sd is not None and time.monotonic() + ev["max_s"] > sd:
                note = stop_note
                break
            try:
                V = evaluate(pol, V)
            except PlanTimeout:
                note = stop_note
                break
            exact = True
            continue
        is_best = q <= best_q[p_row_a]
        cand = np.flatnonzero(is_best)
        _, firsts = np.unique(p_row_a[cand], return_index=True)
        best_pair = cand[firsts]
        pol = np.where(improve, best_pair, pol)
        rows, cols, probs = chain(pol)
        V = _sweeps(n, rows, cols, probs, p_cost_a[pol], V, MPI_SWEEPS)
        exact = False
        iters += 1

    # Expected visits per state under the returned policy (one solve of A^T x = e, the start
    # row of the fundamental matrix). Expected uses AND the expected cost (visits . cost) come
    # from it, exact even when the search above stopped with approximate values. It is needed
    # whatever the time: dense solves are short, the iterative one gets a grace period.
    e = np.zeros(n)
    e[pos[index[s0]]] = 1.0
    try:
        visits_vec = evaluate(pol, None, transpose=True, rhs=e,
                              dl=final_deadline if final_deadline is not None else
                              None if n <= DENSE_MAX or sd is None else sd + 2.0)
        expected = float(visits_vec @ p_cost_a[pol])
    except PlanTimeout:
        # The policy is complete; only its usage counts are missing. Throwing it away made the
        # caller skip every later attempt and answer 'too slow' (audit CR3-04). Expected cost =
        # the policy's value at the start (exact when the last evaluation was), visits from a
        # bounded number of sparse sweeps, rescaled to that cost.
        rows, cols, probs = chain(pol)
        keep = cols < n
        visits_vec = _sweeps(n, cols[keep], rows[keep], probs[keep], e, e.copy(), 400) \
            if keep.any() else e.copy()
        expected = float(V[pos[index[s0]]])
        approx = float(visits_vec @ p_cost_a[pol])
        if approx > 0 and math.isfinite(expected):
            visits_vec = visits_vec * (expected / approx)
        note = "; ".join(x for x in (note, (
            "closing usage solve cut by the time budget: expected cost is the policy's value"
            + ("" if exact else " (approximate)") + ", per-currency uses are estimates")) if x)
    uses: dict[str, float] = defaultdict(float)
    action_uses: dict[int, float] = defaultdict(float)
    pol_act = {s: p_act[int(pol[pos[s]])] for s in live}
    pol_outs = {s: allowed[s][int(pol[pos[s]]) - first[pos[s]]][1] for s in live}
    for s in live:
        a = pol_act[s]
        v = float(visits_vec[pos[s]])
        if v < 1e-9:
            continue
        action_uses[a] += v
        if a == RESTART:
            uses["fresh base (restart)"] += v
        else:
            for name in actions[a].items(rules):
                uses[name] += v
    policy = {states[s]: pol_act[s] for s in live}
    visits = {states[s]: float(visits_vec[pos[s]]) for s in live}
    edges = {states[s]: [(states[j], p) for j, p in pol_outs[s]] for s in live}
    stats = {"live_states": n, "iterations": iters, "exact_solves": ev["solves"],
             "enumerate_s": round(t_enum - t_start, 2),
             "setup_s": round(t_init - t_enum, 2), "exact_solves_s": round(ev["solves_s"], 2),
             "solve_s": round(time.monotonic() - t_enum, 2)}
    return PlanResult(True, expected, s0, policy, states, visits,
                      {k: round(v, 3) for k, v in uses.items()}, actions, costs, restart_cost,
                      ctx, len(states), edges=edges, action_uses=dict(action_uses), note=note,
                      stats=stats)


# Above this many live states the dense solve (n^2 memory: 6000 -> 288 MB, ~0.3 s) is replaced
# by Jacobi iteration (slow to converge on restart-heavy plans, hence only for huge chains).
DENSE_MAX = 6000


# Sparse value sweeps per approximate policy evaluation (modified policy iteration).
MPI_SWEEPS = 60


def _sweeps(n: int, rows: np.ndarray, cols: np.ndarray, probs: np.ndarray, b: np.ndarray,
            x: np.ndarray, k: int) -> np.ndarray:
    """k Jacobi sweeps x <- b + P x (cols == n = absorbed, value 0)."""
    keep = cols < n
    rows, cols, probs = rows[keep], cols[keep], probs[keep]
    for _ in range(k):
        x = b + np.bincount(rows, weights=probs * x[cols], minlength=n)
    return x


def _check_deadline(deadline: float | None, what: str) -> None:
    if deadline is not None and time.monotonic() > deadline:
        raise PlanTimeout(f"time budget exhausted ({what})")


# Dense solves run in their own thread so the caller can stop WAITING at its deadline: a numpy
# solve cannot be interrupted, and on a loaded machine (parallel test suites, oversubscribed BLAS
# threads) one solve took many seconds, so craft_plan ran 30-36 s with max_seconds=15 (audit
# A02). An abandoned solve finishes in the background and its result is dropped.
# Daemon threads, not a ThreadPoolExecutor: the executor's workers are joined at interpreter
# exit, so a CLI call reported 9.9 s but its process lived 21.8 s waiting for abandoned solves
# (R4-S05). At most _SOLVE_SLOTS solves run at once; a new solve waits for a slot within its
# own deadline and says so when abandoned ones still hold them (audit CR3-05).
_SOLVE_SLOTS = 2
_SOLVE_SEM = threading.BoundedSemaphore(_SOLVE_SLOTS)


def _run_dense(n, rows, cols, probs, b, deadline: float) -> np.ndarray:
    if not _SOLVE_SEM.acquire(timeout=max(0.0, deadline - time.monotonic())):
        raise PlanTimeout("time budget exhausted (dense solve: previous solves abandoned at "
                          "their deadline are still running)")
    box: dict = {}
    done = threading.Event()

    def work():
        try:
            box["x"] = _dense(n, rows, cols, probs, b)
        except BaseException as e:  # noqa: BLE001 — re-raised in the caller's thread
            box["e"] = e
        finally:
            _SOLVE_SEM.release()
            done.set()
    threading.Thread(target=work, name="craft-dense-solve", daemon=True).start()
    if not done.wait(timeout=max(0.0, deadline - time.monotonic())):
        raise PlanTimeout(f"time budget exhausted (dense solve over {n} states did not "
                          "finish: machine under load)")
    if "e" in box:
        raise box["e"]
    return box["x"]


def _dense(n: int, rows: np.ndarray, cols: np.ndarray, probs: np.ndarray,
           b: np.ndarray) -> np.ndarray:
    # bincount over flat indices: np.add.at took ~1 s per call on 2 000 states
    # astype: with no transient-to-transient transition bincount returns int64 (numpy quirk)
    A = -np.bincount(rows * n + cols, weights=probs, minlength=n * n).astype(float).reshape(n, n)
    A[np.diag_indices(n)] += 1.0
    try:
        return np.linalg.solve(A, b)
    except np.linalg.LinAlgError:
        return np.linalg.lstsq(A, b, rcond=None)[0]


def _solve_chain(n: int, rows: np.ndarray, cols: np.ndarray, probs: np.ndarray, b: np.ndarray,
                 x0: np.ndarray | None, deadline: float | None) -> np.ndarray:
    """x = b + P x for a transient Markov chain given as P[rows, cols] = probs (cols == n means
    absorbed). Dense LU up to DENSE_MAX states (waited for only until the deadline), else Jacobi
    iteration from x0 (warm start from the previous policy's values) until converged;
    PlanTimeout when the deadline passes."""
    keep = cols < n
    rows, cols, probs = rows[keep], cols[keep], probs[keep]
    if n <= DENSE_MAX:
        _check_deadline(deadline, "policy evaluation")
        if deadline is None:
            return _dense(n, rows, cols, probs, b)
        return _run_dense(n, rows, cols, probs, b, deadline)
    x = (b.copy() if x0 is None else x0.astype(float).copy())
    w = probs
    for it in range(1, 10_000_000):
        nx = b + np.bincount(rows, weights=w * x[cols], minlength=n)
        diff = float(np.max(np.abs(nx - x)))
        x = nx
        if diff <= 1e-9 * (1.0 + float(np.max(np.abs(x)))):
            return x
        if it % 25 == 0:
            _check_deadline(deadline, f"iterative policy evaluation over {n} states")
    return x


def evaluate_policy(rules: Rules, base: BaseDef, pool: list[ModDef], target: Target,
                    result: PlanResult, max_states: int = 20000,
                    deadline: float | None = None) -> float | None:
    """Expected cost of `result`'s policy when the mod weights are `pool`'s (sensitivity runs).

    Re-optimising for every weight scenario tripled craft_plan's run time; the question a
    player asks is "what does THIS plan cost if the weights are off", which only needs the
    policy's own transitions. None when the policy does not cover a reached state."""
    pj = result.ctx.projection
    ctx = make_context(rules, base, pool, target, pj.mode, pj.keep_levels, pj.keep_tags)
    fresh = ItemState("normal", result.start.ilvl)
    steps: dict[int, list] = {}
    order: dict[ItemState, int] = {}
    edges: dict[ItemState, tuple[int, dict[ItemState, float]]] = {}
    stack = [result.start]
    while stack:
        s = stack.pop()
        if s in order or target.satisfied(s, ctx.sig):
            continue
        a = result.policy.get(s)
        if a is None or len(order) >= max_states:
            return None
        if deadline is not None and len(order) % 64 == 0 and time.monotonic() > deadline:
            return None
        order[s] = len(order)
        if a == RESTART:
            outs = {fresh: 1.0}
        else:
            if a not in steps:
                steps[a] = compile_steps(rules, base, result.actions[a])
            outs = _action_dist(ctx, s, steps[a])
        edges[s] = (a, outs)
        stack.extend(y for y in outs if y not in order)
    if result.start not in order:
        return 0.0
    n = len(order)
    b = np.zeros(n)
    rows, cols, probs = [], [], []
    for s, (a, outs) in edges.items():
        r = order[s]
        b[r] = (result.restart_cost or 0.0) if a == RESTART else result.costs[a]
        for y, p in outs.items():
            if y in order:
                rows.append(r)
                cols.append(order[y])
                probs.append(p)
    try:
        V = _solve_chain(n, np.asarray(rows, dtype=np.int64), np.asarray(cols, dtype=np.int64),
                         np.asarray(probs, dtype=float), b, None, deadline)
    except PlanTimeout:
        return None
    v = float(V[order[result.start]])
    return v if math.isfinite(v) else None


def monte_carlo_plan(rules: Rules, base: BaseDef, pool: list[ModDef], start: ItemState,
                     target: Target, result: PlanResult, runs: int = 500, seed: int = 7,
                     budget: float | None = None, max_total_steps: int = 300_000,
                     deadline: float | None = None,
                     owned: dict[str, float] | None = None) -> dict:
    """Run the plan's policy on concrete items (exact pool, no lumping) to check its numbers.

    Runs that leave the plan (a reached state has no policy action, or the chosen action is not
    applicable to the concrete item) are counted separately from runs cut short by the step cap
    or the time budget: only the former say the plan is unreliable.
    owned: {item name: count the player has} -> p_within_owned = share of runs that reached the
    target using no more of any listed item than owned (unlisted items are not limited)."""
    ctx = make_context(rules, base, pool, target, "concrete")
    lump = result.ctx.projection
    rng = random.Random(seed)
    fresh = ItemState("normal", start.ilvl)
    steps: dict[int, list] = {}
    costs_out: list[float] = []
    uses_total: dict[int, float] = defaultdict(float)     # action -> uses over finished runs
    ok = off = failed = done = steps_total = within_owned = 0
    stopped = ""
    item_names = {a: (["fresh base (restart)"] if a == RESTART else result.actions[a].items(rules))
                  for a in set(result.policy.values())}
    for _ in range(runs):
        if deadline is not None and time.monotonic() > deadline:
            stopped = "time budget"
            break
        if steps_total > max_total_steps:
            stopped = f"step cap {max_total_steps}"
            break
        s, cost = start, 0.0
        run_uses: dict[int, int] = defaultdict(int)
        while True:
            if target.satisfied(s, ctx.sig):
                ok += 1
                costs_out.append(cost)
                for a_, k in run_uses.items():
                    uses_total[a_] += k
                if owned:
                    used: dict[str, int] = defaultdict(int)
                    for a_, k in run_uses.items():
                        for nm in item_names.get(a_, []):
                            used[nm] += k
                    if all(used.get(nm, 0) <= c for nm, c in owned.items()):
                        within_owned += 1
                break
            a = result.policy.get(lump.project_item(s))
            if a is None:
                off += 1
                break
            steps_total += 1
            if steps_total % 512 == 0 and (steps_total > 2 * max_total_steps or (
                    deadline is not None and time.monotonic() > deadline)):
                stopped = "time budget (a run was abandoned)"
                break
            if a == RESTART:
                s, cost = fresh, cost + (result.restart_cost or 0.0)
                run_uses[a] += 1
                continue
            if a not in steps:
                steps[a] = compile_steps(rules, base, result.actions[a])
            try:
                s = sample(ctx, s, result.actions[a], rng, steps[a])
            except (CraftError, NotSimulatable):
                failed += 1
                break
            cost += result.costs[a]
            run_uses[a] += 1
        if stopped:
            break
        done += 1
    out = {"runs": done, "requested": runs, "succeeded": ok, "left_plan": off + failed,
           "left_plan_detail": {"state_not_in_policy": off, "action_not_applicable": failed}}
    if costs_out:
        arr = np.array(costs_out)
        out.update(mean_cost=float(arr.mean()),
                   stderr=float(arr.std(ddof=1) / math.sqrt(len(arr))) if len(arr) > 1 else None,
                   p50=float(np.percentile(arr, 50)), p80=float(np.percentile(arr, 80)),
                   p95=float(np.percentile(arr, 95)))
        # mean uses per item over finished crafts (the cost report's basis when the model
        # and the simulation disagree)
        names: dict[str, float] = defaultdict(float)
        for a, k in uses_total.items():
            for name in (["fresh base (restart)"] if a == RESTART
                         else result.actions[a].items(rules)):
                names[name] += k / len(costs_out)
        out["expected_uses"] = {k: round(v, 3) for k, v in names.items()}
    else:
        # JSON has no NaN: missing statistics are None with the reason
        out.update(mean_cost=None, stderr=None, p50=None, p80=None, p95=None,
                   no_statistics=("no simulated craft finished" + (f" ({stopped})" if stopped
                                                                    else "")))
    if budget is not None and done:
        out["p_within_budget"] = round(sum(1 for c in costs_out if c <= budget) / done, 4)
    if owned and done:
        out["p_within_owned"] = round(within_owned / done, 4)
    if stopped:
        out["note"] = f"stopped after {done} of {runs} runs ({stopped}); not a plan failure"
    return out


# Omen pairs that contradict each other on one use (prefix-only AND suffix-only).
def _conflicting(combo: tuple[str, ...]) -> bool:
    return any("sinistral" in a for a in combo) and any("dextral" in a for a in combo)


EFFORTS = ("fast", "normal", "thorough")


def target_affixes(target: Target, pool: list[ModDef]) -> set[str]:
    """Affixes (prefix/suffix) of the mods that satisfy some target matcher."""
    return {m.affix for m in pool for mt in target.matchers if mt.matches(m)}


def _omen_useful(omen_id: str, affixes: set[str] | None) -> bool:
    """Sinistral omens act on prefixes, Dextral on suffixes: one for a side the target has no
    mod on only adds work to the planner (adding/removing a mod there never moves toward it)."""
    if affixes is None:
        return True
    if "sinistral" in omen_id:
        return "prefix" in affixes
    if "dextral" in omen_id:
        return "suffix" in affixes
    return True


def lord_targets(target: Target | None, pool: list[ModDef]) -> set[str]:
    """Abyssal lords whose desecrated-only mods satisfy a target matcher."""
    if target is None:
        return set()
    return {m.lord for m in pool if m.lord for mt in target.matchers if mt.matches(m)}


def desecration_actions(rules: Rules, base: BaseDef, pool: list[ModDef],
                        target: Target | None, ilvl: int | None = None,
                        max_omens: int = 3) -> list[Action]:
    """Bones usable on this base, each alone and with every non-contradicting combination of
    the omens that can matter for the target: the lord omen of a lord with a target mod,
    Sinistral/Dextral Necromancy for a side the target has mods on, Abyssal Echoes. Plus Orb of
    Annulment + Omen of Light (undo a wrong desecration). R4-S06: the default set had no bones,
    so a lord-mod target was 'unreachable', and listed omens were never combined (Sovereign +
    Sinistral is 0.875 vs 0.44 for Sovereign alone)."""
    lords = lord_targets(target, pool)
    affixes = target_affixes(target, pool) if target is not None else None
    out: list[Action] = []
    for cur in rules.currencies.values():
        if cur.family != "desecration_bone" or cur.removed:
            continue
        for t, spec in enumerate(cur.tiers):
            at = spec.applies_to or {}
            if simulatable(rules, cur, t):
                continue
            if at.get("classes") and not class_matches(base.item_class, list(at["classes"])):
                continue
            if ilvl is not None and at.get("max_item_level") and ilvl > int(at["max_item_level"]):
                continue
            hooks = []
            for h in spec.omen_hooks:
                om = rules.omens.get(h)
                if om is None or not om.obtainable or omen_simulatable(rules, om):
                    continue
                eff = om.effect
                rc = eff.get("requires_class")
                if rc and not class_matches(base.item_class, rc if isinstance(rc, list) else [rc]):
                    continue
                f = eff.get("filter")
                if f in LORD_OMENS and LORD_OMENS[f] not in lords:
                    continue
                if f in AFFIXES and affixes is not None and f not in affixes:
                    continue
                hooks.append(h)
            combos: list[tuple[str, ...]] = [()]
            for k in range(1, max_omens + 1):
                combos += [c for c in itertools.combinations(hooks, k) if not _conflicting(c)
                           and sum(1 for h in c if rules.omens[h].effect.get("filter")
                                   in LORD_OMENS) <= 1]
            for combo in combos:
                try:
                    act = resolve_action(rules, spec.name, [rules.omens[o].name for o in combo],
                                         base, pool)
                    compile_steps(rules, base, act)
                except (CraftError, NotSimulatable):
                    continue
                out.append(act)
    if out and "orb_of_annulment" in rules.currencies and "omen_of_light" in rules.omens \
            and rules.omens["omen_of_light"].obtainable:
        try:
            act = resolve_action(rules, rules.currencies["orb_of_annulment"].tiers[0].name,
                                 [rules.omens["omen_of_light"].name], base, pool)
            compile_steps(rules, base, act)
            out.append(act)
        except (CraftError, NotSimulatable):
            pass
    return out


def default_plan_actions(rules: Rules, base: BaseDef, pool: list[ModDef],
                         with_tiers_and_omens: bool, effort: str = "normal",
                         target: Target | None = None, desecration: bool | None = None,
                         fracture: bool | None = None, ilvl: int | None = None) -> list[Action]:
    """Core currencies (and, when prices make the trade-off meaningful, tiers and omen combos).

    effort: fast = tiers + single omens; normal = + non-contradicting omen pairs;
    thorough = + Omen of Light (only matters with desecrated mods) + Fracturing Orb + bones.
    Fracturing Orb multiplies the state space ~5x (every mod gets a fractured twin: R3-A body
    armour 2 981 -> 15 617 states, 12 s timeout) and at its price almost never pays, so it is
    only planned on request (thorough, fracture=True or currencies=[...]); the caller asks for it
    when the starting item already holds target mods worth locking.
    desecration: None = bones (desecration_actions) when a target mod is a desecrated-only lord
    mod, or effort='thorough'.
    target: drop Sinistral/Dextral omens for a side the target has no mod on.
    Omens with obtainable: false (drop-disabled, Standard-only) are never in a default plan."""
    core = ["orb_of_transmutation", "orb_of_augmentation", "regal_orb", "orb_of_alchemy",
            "exalted_orb", "chaos_orb", "orb_of_annulment"]
    if fracture is None:
        fracture = effort == "thorough"
    if fracture:
        core.append("fracturing_orb")
    if desecration is None:
        desecration = effort == "thorough" or bool(lord_targets(target, pool))
    skip_omens = {"omen_of_homogenising_exaltation", "omen_of_homogenising_coronation",
                  "omen_of_catalysing_exaltation", "omen_of_whittling"}  # need levels/tags
    if effort != "thorough":
        skip_omens.add("omen_of_light")
    affixes = target_affixes(target, pool) if target is not None else None
    out = []
    for cid in core:
        cur = rules.currencies.get(cid)
        if not cur or cur.removed:
            continue
        tiers = range(len(cur.tiers)) if with_tiers_and_omens else [0]
        for t in tiers:
            if simulatable(rules, cur, t):
                continue
            # omens that no longer drop (or trade only in Standard) are planned only when listed
            hooks = [h for h in cur.tiers[t].omen_hooks if h in rules.omens and h not in skip_omens
                     and rules.omens[h].obtainable and _omen_useful(h, affixes)
                     and not omen_simulatable(rules, rules.omens[h])] if with_tiers_and_omens else []
            combos = [()] + [(h,) for h in hooks]
            if effort != "fast":
                combos += [(a, b) for i, a in enumerate(hooks) for b in hooks[i + 1:]
                           if not _conflicting((a, b))]
            for combo in combos:
                try:
                    act = resolve_action(rules, cur.tiers[t].name,
                                         [rules.omens[o].name for o in combo], base, pool)
                    compile_steps(rules, base, act)
                except (CraftError, NotSimulatable):
                    continue
                out.append(act)
    if desecration:
        out += [a for a in desecration_actions(rules, base, pool, target, ilvl,
                                               3 if with_tiers_and_omens else 1) if a not in out]
    return out


def target_essences(rules: Rules, base: BaseDef, pool: list[ModDef], target: Target,
                    essence_pool: list[ModDef] | None = None) -> list[tuple[int, Action]]:
    """Essences and Alloys whose guaranteed mod on this base satisfies a target clause, as
    (clause index, action), every simulatable tier. Essences that cannot give a target mod are
    never in a default plan: each adds an essence-mod twin of its mod to the state space.
    'Replace' tiers (Perfect essences, Alloys: remove a random mod, then add theirs) also come
    with each Crystallisation omen (the removal from one side only)."""
    out: list[tuple[int, Action]] = []
    for cur in rules.currencies.values():
        if cur.family not in ("essence", "alloy") or cur.removed:
            continue
        for t, spec in enumerate(cur.tiers):
            if simulatable(rules, cur, t) or guaranteed_entry(spec, base) is None:
                continue
            try:
                act = resolve_action(rules, spec.name, [], base, pool, None, essence_pool)
                compile_steps(rules, base, act)
            except (CraftError, NotSimulatable):
                continue
            g = act.guaranteed
            ci = next((i for i, c in enumerate(target.clauses)
                       if g is not None and any(mt.matches(g) for mt in c.matchers)), None)
            if ci is None:
                continue
            out.append((ci, act))
            if not is_replace(spec):
                continue
            for h in spec.omen_hooks:
                om = rules.omens.get(h)
                if om is None or not om.obtainable or omen_simulatable(rules, om):
                    continue
                try:
                    a2 = resolve_action(rules, spec.name, [om.name], base, pool, g, essence_pool)
                    compile_steps(rules, base, a2)
                except (CraftError, NotSimulatable):
                    continue
                out.append((ci, a2))
    return out


def is_replace(spec: TierSpec) -> bool:
    """A guaranteed-mod tier that first removes a random mod (Perfect essence, Alloy)."""
    return any(o.get("op") == "remove_random" for o in spec.ops) and \
        any(o.get("op") == "add_guaranteed" for o in spec.ops)
