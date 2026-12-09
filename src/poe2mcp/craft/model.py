"""Crafting data model and versioned rules.

Rules come from `data/rules/craft_rules.yaml` (two YAML documents: "0.5" and "1.0" which
`inherits: 0.5` and lists overrides/additions/removals). A small built-in rule set for the core
currencies/omens (from the 2026-12-08 recon) is the fallback when the file is missing or lacks
an entry; when both define an entry the file wins and differences are reported as warnings.

Contested rules (limits the community disagrees on, engine assumptions) are toggleable by name
so a caller can see how much an answer depends on them.
"""

from __future__ import annotations

import copy
import logging
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from poe2mcp import config
from poe2mcp.craft.classes import class_matches

log = logging.getLogger(__name__)

AFFIXES = ("prefix", "suffix")
CONFIDENCE_RANK = {"exact": 0, "estimated": 1, "uniform": 2}
RULES_FILE = config.RULES_DIR / "craft_rules.yaml"
PATCHES = ("0.5", "1.0")
PATCH_1_0_RELEASE = date(2026, 12, 11)


def normalize_patch(patch: str | None) -> str | None:
    """'0.5.5.10' (game data), '1.0.0' (patch notes), '0.5.5h', 'v0.5' -> the rules version
    ('0.5' / '1.0'). Other tools report full versions, and an agent passes them on: an unknown
    version used to fall back silently to the 9-currency built-in rules. ValueError otherwise."""
    if patch is None or str(patch).strip() == "":
        return None
    # the tools' own patch_detail ('1.0 (pre-release)', '0.5.5h (live)') is echoed back by
    # agents: a parenthesised note is dropped. A hotfix letter only after a third component
    # ('0.5.5h'); '1.0b' / '0.5x' are typos, not versions (audit CR3-10).
    m = re.match(r"^\s*v?(\d+)\.(\d+)(?:(?:\.\d+)+[a-z]?)?\s*(?:\([^()]*\))?\s*$",
                 str(patch), re.IGNORECASE)
    key = f"{int(m.group(1))}.{int(m.group(2))}" if m else None
    if key not in PATCHES:
        raise ValueError(f"patch must be one of {list(PATCHES)} (full versions such as "
                         f"'0.5.5.10' or '1.0.0' are accepted); got {patch!r}")
    return key


def default_patch(today: date | None = None) -> str:
    """Rules patch matching the installed game data (see poe2mcp.patch); `today` only matters
    when no game data is installed, then the calendar decides."""
    from poe2mcp.patch import active_patch, game_data_version

    if game_data_version() is None:
        return "1.0" if (today or date.today()) >= PATCH_1_0_RELEASE else "0.5"
    return active_patch()


def worst_confidence(values) -> str:
    vals = [v for v in values if v in CONFIDENCE_RANK]
    return max(vals, key=CONFIDENCE_RANK.__getitem__) if vals else "uniform"


# --------------------------------------------------------------------------- item model


@dataclass(frozen=True)
class ModDef:
    """One explicit modifier (or a projected representative of several, see pool.Projection).

    Identity (eq/hash) is (id, affix, groups, level): weights may be rescaled for sensitivity
    runs without breaking equality between an item's mods and the pool's mods.
    """

    id: str
    affix: str                                   # prefix | suffix
    groups: tuple[str, ...]                      # same group cannot coexist on an item
    level: int = 1                               # required (mod) level
    weight: float = field(default=0.0, compare=False)
    confidence: str = field(default="uniform", compare=False)   # exact | estimated | uniform
    weight_source: str = field(default="", compare=False)
    weight_lo: float | None = field(default=None, compare=False)   # spread between estimate
    weight_hi: float | None = field(default=None, compare=False)   # sources, if they differ
    tier: int | None = field(default=None, compare=False)       # 1 = best in its group
    tags: tuple[str, ...] = field(default=(), compare=False)
    text: str = field(default="", compare=False)
    lumped: int = field(default=0, compare=False)  # >0: bucket standing for N neutral groups
    members: int = field(default=1, compare=False)
    name: str = field(default="", compare=False)  # affix name shown in game ("Rotund", "of Magma")
    # Tier ladder (RePoE mod "type", e.g. LocalEnergyShieldPercent). mods_for_base lists mods
    # under this name, while `groups` (RePoE exclusivity groups, e.g. DefencesPercent) decide
    # which mods cannot coexist; users see the ladder name, so both are accepted as "group".
    ladder: str = field(default="", compare=False)
    # Desecrated-only mod of an Abyssal lord ("ulaman" | "amanamu" | "kurgal"): never rolled by
    # ordinary currency, only offered when a bone's desecrated mod is revealed.
    lord: str = field(default="", compare=False)

    # Hand-written eq/hash with the same identity as the generated ones: the planner compares
    # and hashes millions of item states, and the generated versions build a tuple per call
    # (they were ~40 % of craft_plan's state enumeration).
    def __post_init__(self):
        object.__setattr__(self, "_h", hash((self.id, self.affix, self.groups, self.level)))

    def __eq__(self, other):
        if self is other:
            return True
        if other.__class__ is not ModDef:
            return NotImplemented
        return (self._h == other._h and self.id == other.id and self.affix == other.affix
                and self.groups == other.groups and self.level == other.level)

    def __hash__(self):
        return self._h

    @property
    def group_name(self) -> str:
        """The group name players see in mods_for_base (ladder, else the exclusivity group)."""
        return self.ladder or (self.groups[0] if self.groups else self.id)

    def group_names(self) -> set[str]:
        """Every name a target/current-mod spec may use for this mod's group (lower case)."""
        out = {g.lower() for g in self.groups}
        if self.ladder:
            out.add(self.ladder.lower())
        return out


@dataclass(frozen=True)
class BaseDef:
    id: str
    name: str
    item_class: str
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class ItemMod:
    mod: ModDef
    fractured: bool = False
    crafted: bool = False
    desecrated: bool = False

    def __post_init__(self):
        object.__setattr__(self, "_h", hash((self.mod, self.fractured, self.crafted,
                                             self.desecrated)))

    def __eq__(self, other):
        if self is other:
            return True
        if other.__class__ is not ItemMod:
            return NotImplemented
        return (self._h == other._h and self.mod == other.mod and self.fractured == other.fractured
                and self.crafted == other.crafted and self.desecrated == other.desecrated)

    def __hash__(self):
        return self._h

    def sort_key(self) -> tuple:
        return (self.mod.affix, self.mod.id, self.fractured, self.crafted, self.desecrated)


@dataclass(frozen=True)
class ItemState:
    """Hashable item snapshot; mods are kept sorted so equal items hash equal."""

    rarity: str                                  # normal | magic | rare
    ilvl: int
    mods: tuple[ItemMod, ...] = ()
    corrupted: bool = False
    quality: int = 0
    catalyst: str | None = None                  # quality type, e.g. "life"

    def __post_init__(self):
        object.__setattr__(self, "mods", tuple(sorted(self.mods, key=ItemMod.sort_key)))
        object.__setattr__(self, "_h", hash((self.rarity, self.ilvl, self.mods, self.corrupted,
                                             self.quality, self.catalyst)))

    def __eq__(self, other):
        if self is other:
            return True
        if other.__class__ is not ItemState:
            return NotImplemented
        return (self._h == other._h and self.mods == other.mods and self.rarity == other.rarity
                and self.ilvl == other.ilvl and self.corrupted == other.corrupted
                and self.quality == other.quality and self.catalyst == other.catalyst)

    def __hash__(self):
        return self._h

    def count(self, affix: str) -> int:
        return sum(1 for m in self.mods if m.mod.affix == affix)

    def groups(self) -> set[str]:
        return {g for m in self.mods for g in m.mod.groups}

    def replace(self, **kw) -> ItemState:
        d = dict(rarity=self.rarity, ilvl=self.ilvl, mods=self.mods, corrupted=self.corrupted,
                 quality=self.quality, catalyst=self.catalyst)
        d.update(kw)
        return ItemState(**d)

    def has_fractured(self) -> bool:
        return any(m.fractured for m in self.mods)


# --------------------------------------------------------------------------- rules model


@dataclass
class TierSpec:
    """One usable variant of a currency (e.g. 'Greater Exalted Orb', 'Perfect Essence of Ice')."""

    name: str
    min_mod_level: int
    applies_to: dict
    preconditions: list[dict]
    ops: list[dict]
    omen_hooks: list[str]
    label: str | None = None                     # essence tier: lesser|normal|greater|perfect|corrupted


@dataclass
class CurrencyDef:
    id: str
    name: str
    family: str | None
    tiers: list[TierSpec]
    confidence: str
    source: str
    notes: str = ""
    conflicts: str = ""
    origin: str = "file"                         # file | builtin
    removed: bool = False

    def families(self, tier: TierSpec) -> set[str]:
        """Names an omen's `modifies` may use to target this currency/tier."""
        fam = {self.id}
        if self.family:
            fam.add(self.family)
        if self.family == "essence" and tier.label in ("perfect", "corrupted"):
            fam.add("essence_perfect_or_corrupted")
        if self.family == "desecration_bone" and any(o.get("op") == "reveal_desecrated"
                                                     for o in tier.ops):
            # the engine reveals the bone's mod in the same action, so reveal omens (Abyssal
            # Echoes) combine with the bone
            fam.add("desecration_reveal")
        return fam


@dataclass
class OmenDef:
    id: str
    name: str
    modifies: list[str]
    effect: dict
    confidence: str
    source: str
    conflicts: str = ""
    notes: str = ""
    obtainable: bool = True
    origin: str = "file"


@dataclass
class Limit:
    name: str
    value: Any
    confidence: str = ""
    source: str = ""
    conflicts: str = ""
    applies_to: list[str] = field(default_factory=list)


# Rules that can be switched off (rules_off): disputed rules, engine assumptions, and a few
# verified limits kept toggleable for what-ifs. contested_status() marks which are actually in
# dispute (confidence below "verified").
CONTESTED: dict[str, str] = {
    "crafted_mods_max": "At most 1 crafted (essence/alloy/emotion) mod per item.",
    "desecrated_mods_max": "At most 1 desecrated mod per item.",
    "desecrated_reveal_normal_pool": "A revealed desecrated mod is offered from the base's normal "
                                     "explicit pool plus its desecrated-only (Abyssal lord) mods; "
                                     "off = lord mods only. Engine assumption (wiki: 'sometimes an "
                                     "offered modifier may be one that cannot normally roll').",
    "fractured_mods_max": "Fracturing Orb cannot be used on an item that already has a fractured mod.",
    "class_limit:jewel": "Rare jewels have at most 2 prefixes / 2 suffixes.",
    "homogenising_shared_tag": "Homogenising omens = new mod shares a mod tag with an existing mod.",
    "essence_make_room": "Remove-then-add-guaranteed currencies remove a mod that makes room for "
                         "the guaranteed mod (same group / same affix when full). Engine assumption.",
    "catalysing_as_filter": "Catalysing Exaltation modelled as 'only mods of the quality type' "
                            "(true boost size unknown: result is an upper bound). Engine assumption.",
}


@dataclass
class Rules:
    patch: str
    patch_detail: str
    status: str                                  # live | pre-release | builtin
    rarity_limits: dict[str, dict[str, int]]
    class_overrides: list[dict]
    limits: dict[str, Limit]
    currencies: dict[str, CurrencyDef]
    omens: dict[str, OmenDef]
    file: str | None
    warnings: list[str] = field(default_factory=list)
    disabled: frozenset[str] = frozenset()
    _limit_cache: dict = field(default_factory=dict, repr=False, compare=False)

    # ---- toggles
    def enabled(self, name: str) -> bool:
        return name not in self.disabled

    def limit(self, name: str, default=None):
        lim = self.limits.get(name)
        if lim is None or (name in CONTESTED and not self.enabled(name)):
            return default
        return lim.value

    # ---- affix limits
    def affix_limits(self, item_class: str, rarity: str) -> dict[str, int]:
        # Hot path of every planner/sampler step: memoised per (class, rarity).
        key = (item_class, rarity)
        hit = self._limit_cache.get(key)
        if hit is None:
            hit = self._affix_limits(item_class, rarity)
            self._limit_cache[key] = hit
        return hit

    def _affix_limits(self, item_class: str, rarity: str) -> dict[str, int]:
        out = dict(self.rarity_limits.get(rarity, {"prefix": 0, "suffix": 0}))
        for ov in self.class_overrides:
            toggle = "class_limit:" + "+".join(ov.get("classes", []))
            if not self.enabled(toggle):
                continue
            if class_matches(item_class, list(ov.get("classes", []))) and rarity in ov:
                out.update({k: int(v) for k, v in ov[rarity].items() if k in AFFIXES})
        return out

    # ---- lookup
    def find_currency(self, name: str) -> tuple[CurrencyDef, int] | None:
        key = _norm_name(name)
        for cur in self.currencies.values():
            if cur.removed:
                continue
            for i, t in enumerate(cur.tiers):
                if _norm_name(t.name) == key:
                    return cur, i
        for cur in self.currencies.values():
            if not cur.removed and key in (_norm_name(cur.id), _norm_name(cur.name)):
                return cur, 0
        return None

    def find_omen(self, name: str) -> OmenDef | None:
        key = _norm_name(name)
        for om in self.omens.values():
            if key in (_norm_name(om.id), _norm_name(om.name)):
                return om
        # "Greater Exaltation" -> "Omen of Greater Exaltation"
        for om in self.omens.values():
            if _norm_name("omen of " + name) == _norm_name(om.name):
                return om
        return None

    def suggest(self, name: str, limit: int = 5) -> list[str]:
        key = _norm_name(name)
        words = [w for w in key.split() if len(w) > 2]
        names = [t.name for c in self.currencies.values() for t in c.tiers] + \
                [o.name for o in self.omens.values()]
        hits = [n for n in names if all(w in _norm_name(n) for w in words)]
        if not hits:
            hits = [n for n in names if any(w in _norm_name(n) for w in words)]
        return hits[:limit]

    def contested_status(self) -> list[dict]:
        out = []
        for name, desc in CONTESTED.items():
            lim = self.limits.get(name)
            om = self.omens.get("omen_of_homogenising_exaltation") if name.startswith("homog") else None
            ov = next((o for o in self.class_overrides
                       if "class_limit:" + "+".join(o.get("classes", [])) == name), None)
            entry = {"rule": name, "enabled": self.enabled(name), "meaning": desc}
            if lim:
                entry.update(value=lim.value, confidence=lim.confidence, source=lim.source,
                             conflicts=lim.conflicts)
            elif om:
                entry.update(confidence=om.confidence, source=om.source, conflicts=om.conflicts)
            elif ov:
                entry.update(value={k: ov[k] for k in ("magic", "rare") if k in ov},
                             confidence=ov.get("confidence", ""), source=ov.get("source", ""),
                             conflicts=ov.get("note", ""))
            else:
                entry.update(confidence="assumption", source="engine")
            # a verified limit stays toggleable for what-ifs but is not in dispute
            entry["contested"] = entry.get("confidence") != "verified"
            out.append(entry)
        return out

    def max_rarity(self, item_class: str) -> str | None:
        """Highest rarity the item class can have (flasks/charms/relics: magic), None = rare."""
        for ov in self.class_overrides:
            if ov.get("max_rarity") and class_matches(item_class, list(ov.get("classes", []))):
                return str(ov["max_rarity"])
        return None


def _norm_name(s: str) -> str:
    s = s.lower().replace("_", " ").replace("’", "'")
    s = re.sub(r"[^a-z0-9 ]", "", s)
    return re.sub(r"\s+", " ", s).strip()


# --------------------------------------------------------------------------- built-in fallback

_RECON = "builtin: recon 2026-12-08 (orchestrator brief)"
# Official 0.5.0 notes: "items can only have 1 crafted modifier at a time ... items are limited
# to 1 Desecrated modifier" (data/raw/patchnotes/0.5.0.md, Item Changes).
PATCH_0_5_0_NOTES = "https://www.pathofexile.com/forum/view-thread/3932540"
# Omens that no longer drop (wiki Crafting 'Drop-disabled') or only trade in Standard (0.5.0
# notes): a plan built on them cannot be followed in a league.
DROP_DISABLED_OMENS = ("omen_of_sinistral_alchemy", "omen_of_dextral_alchemy",
                       "omen_of_sinistral_coronation", "omen_of_dextral_coronation",
                       "omen_of_greater_annulment", "omen_of_homogenising_exaltation",
                       "omen_of_homogenising_coronation")


def _cur(id_, name, tiers, rarity, ops, hooks=(), pre=(), conf="likely", notes=""):
    return {"id": id_, "name": name,
            "tiers": [{"name": n, "min_mod_level": lvl} for n, lvl in tiers],
            "applies_to": {"rarity": list(rarity), "corrupted": False},
            "preconditions": list(pre), "ops": ops, "omen_hooks": list(hooks),
            "confidence": conf, "source": _RECON, "notes": notes}


def _omen(id_, name, modifies, effect, conf="likely", conflicts=""):
    return {"id": id_, "name": name, "modifies": modifies, "effect": effect,
            "confidence": conf, "source": _RECON, "conflicts": conflicts,
            "obtainable": id_ not in DROP_DISABLED_OMENS}


def builtin_document() -> dict:
    """Core rules known from the recon; used only where the rules file is silent."""
    add1 = {"op": "add_random", "count": 1, "filter": "any"}
    rem1 = {"op": "remove_random", "count": 1, "filter": "non_fractured"}
    return {
        "version": "builtin",
        "rarity_limits": {"normal": {"prefix": 0, "suffix": 0}, "magic": {"prefix": 1, "suffix": 1},
                          "rare": {"prefix": 3, "suffix": 3}},
        "item_class_overrides": [{"classes": ["jewel"], "rare": {"prefix": 2, "suffix": 2},
                                  "confidence": "unverified", "source": _RECON},
                                 {"classes": ["flask", "charm", "relic"], "max_rarity": "magic",
                                  "rare": {"prefix": 0, "suffix": 0}, "confidence": "verified",
                                  "source": "https://www.poe2wiki.net/wiki/Crafting"}],
        "global_limits": [
            {"name": "crafted_mods_max", "value": 1, "confidence": "verified",
             "source": PATCH_0_5_0_NOTES, "applies_to": ["essence", "alloy", "liquid_emotion"]},
            {"name": "desecrated_mods_max", "value": 1, "confidence": "verified",
             "source": PATCH_0_5_0_NOTES},
            {"name": "fractured_mods_max", "value": 1, "confidence": "verified",
             "source": "https://poe2db.tw/us/Fracturing_Orb"},
        ],
        "currencies": [
            _cur("orb_of_transmutation", "Orb of Transmutation",
                 [("Orb of Transmutation", None), ("Greater Orb of Transmutation", 44),
                  ("Perfect Orb of Transmutation", 70)], ["normal"],
                 [{"op": "upgrade_rarity", "to": "magic"}, add1]),
            _cur("orb_of_augmentation", "Orb of Augmentation",
                 [("Orb of Augmentation", None), ("Greater Orb of Augmentation", 44),
                  ("Perfect Orb of Augmentation", 70)], ["magic"], [add1],
                 pre=[{"open_affix": True}]),
            _cur("regal_orb", "Regal Orb",
                 [("Regal Orb", None), ("Greater Regal Orb", 35), ("Perfect Regal Orb", 50)],
                 ["magic"], [{"op": "upgrade_rarity", "to": "rare"}, add1],
                 hooks=["omen_of_sinistral_coronation", "omen_of_dextral_coronation",
                        "omen_of_homogenising_coronation"]),
            _cur("orb_of_alchemy", "Orb of Alchemy", [], ["normal", "magic"],
                 [{"op": "clear_mods", "filter": "any"}, {"op": "set_rarity", "to": "rare"},
                  {"op": "add_random", "count": 4, "filter": "any"}],
                 hooks=["omen_of_sinistral_alchemy", "omen_of_dextral_alchemy"], conf="verified",
                 notes="Normal AND magic: poe2db.tw/us/Orb_of_Alchemy (checked 2026-12-08) 'Upgrades "
                       "a Normal or Magic item to a Rare item with 4 random modifiers'."),
            _cur("exalted_orb", "Exalted Orb",
                 [("Exalted Orb", None), ("Greater Exalted Orb", 35), ("Perfect Exalted Orb", 50)],
                 ["rare"], [add1], pre=[{"open_affix": True}],
                 hooks=["omen_of_greater_exaltation", "omen_of_sinistral_exaltation",
                        "omen_of_dextral_exaltation", "omen_of_homogenising_exaltation",
                        "omen_of_catalysing_exaltation"]),
            _cur("chaos_orb", "Chaos Orb",
                 [("Chaos Orb", None), ("Greater Chaos Orb", 35), ("Perfect Chaos Orb", 50)],
                 ["rare"], [rem1, add1], pre=[{"min_mods": 1, "mod_filter": "non_fractured"}],
                 hooks=["omen_of_whittling", "omen_of_sinistral_erasure", "omen_of_dextral_erasure"],
                 notes="PoE2 Chaos Orb removes ONE random mod and adds ONE (not a full reroll)."),
            _cur("orb_of_annulment", "Orb of Annulment", [], ["magic", "rare"], [rem1],
                 pre=[{"min_mods": 1, "mod_filter": "non_fractured"}],
                 hooks=["omen_of_greater_annulment", "omen_of_sinistral_annulment",
                        "omen_of_dextral_annulment", "omen_of_light"]),
            _cur("divine_orb", "Divine Orb", [], ["magic", "rare", "unique"],
                 [{"op": "reroll_values", "filter": "non_fractured"}]),
            _cur("fracturing_orb", "Fracturing Orb", [], ["rare"],
                 [{"op": "fracture_random", "count": 1, "filter": "fracturable"}],
                 pre=[{"min_mods": 4, "mod_filter": "fracturable"}]),
        ],
        "essences": [],
        "omens": [
            _omen("omen_of_greater_exaltation", "Omen of Greater Exaltation", "exalted_orb",
                  {"op_override": "add_random", "count": 2}),
            _omen("omen_of_sinistral_exaltation", "Omen of Sinistral Exaltation", "exalted_orb",
                  {"op_override": "add_random", "filter": "prefix"}),
            _omen("omen_of_dextral_exaltation", "Omen of Dextral Exaltation", "exalted_orb",
                  {"op_override": "add_random", "filter": "suffix"}),
            _omen("omen_of_homogenising_exaltation", "Omen of Homogenising Exaltation",
                  "exalted_orb", {"op_override": "add_random", "filter": "same_tag_as_existing"},
                  conf="unverified", conflicts="'same type' = shared tag (assumption)"),
            _omen("omen_of_catalysing_exaltation", "Omen of Catalysing Exaltation", "exalted_orb",
                  {"op_override": "add_random", "weight_boost": "catalyst_quality_type",
                   "consume": "catalyst_quality"}, conf="unverified"),
            _omen("omen_of_sinistral_coronation", "Omen of Sinistral Coronation", "regal_orb",
                  {"op_override": "add_random", "filter": "prefix"}),
            _omen("omen_of_dextral_coronation", "Omen of Dextral Coronation", "regal_orb",
                  {"op_override": "add_random", "filter": "suffix"}),
            _omen("omen_of_greater_annulment", "Omen of Greater Annulment", "orb_of_annulment",
                  {"op_override": "remove_random", "count": 2}),
            _omen("omen_of_sinistral_annulment", "Omen of Sinistral Annulment", "orb_of_annulment",
                  {"op_override": "remove_random", "filter": "prefix"}),
            _omen("omen_of_dextral_annulment", "Omen of Dextral Annulment", "orb_of_annulment",
                  {"op_override": "remove_random", "filter": "suffix"}),
            _omen("omen_of_light", "Omen of Light", "orb_of_annulment",
                  {"op_override": "remove_random", "filter": "desecrated"}),
            _omen("omen_of_whittling", "Omen of Whittling", "chaos_orb",
                  {"op_override": "remove_random", "filter": "lowest_mod_level"}),
            _omen("omen_of_sinistral_erasure", "Omen of Sinistral Erasure", "chaos_orb",
                  {"op_override": "remove_random", "filter": "prefix"}),
            _omen("omen_of_dextral_erasure", "Omen of Dextral Erasure", "chaos_orb",
                  {"op_override": "remove_random", "filter": "suffix"}),
            _omen("omen_of_sinistral_alchemy", "Omen of Sinistral Alchemy", "orb_of_alchemy",
                  {"op_override": "add_random", "distribution": {"prefix": 3, "suffix": 1}}),
            _omen("omen_of_dextral_alchemy", "Omen of Dextral Alchemy", "orb_of_alchemy",
                  {"op_override": "add_random", "distribution": {"prefix": 1, "suffix": 3}}),
            _omen("omen_of_sinistral_crystallisation", "Omen of Sinistral Crystallisation",
                  ["essence_perfect_or_corrupted", "alloy"],
                  {"op_override": "remove_random", "filter": "prefix"}),
            _omen("omen_of_dextral_crystallisation", "Omen of Dextral Crystallisation",
                  ["essence_perfect_or_corrupted", "alloy"],
                  {"op_override": "remove_random", "filter": "suffix"}),
        ],
    }


# --------------------------------------------------------------------------- loading


def _read_documents(path: Path) -> dict[str, dict]:
    with path.open(encoding="utf-8") as fh:
        docs = [d for d in yaml.safe_load_all(fh) if isinstance(d, dict)]
    return {str(d.get("version")): d for d in docs}


def _apply_inheritance(child: dict, parent: dict, warnings: list[str]) -> dict:
    """Build a full document for a patch that `inherits` another and lists only changes."""
    doc = copy.deepcopy(parent)
    doc["version"] = child.get("version")
    doc["status"] = child.get("status", "")
    # the parent's patch_detail ("0.5.5h") would mislabel the child's rules
    doc["patch_detail"] = child.get("patch_detail") or (
        f"{child.get('version')} ({child.get('status')})" if child.get("status")
        else str(child.get("version")))
    default_conf = child.get("confidence_default")
    limits = {g["name"]: g for g in doc.get("global_limits", [])}
    for g in child.get("global_limits_overrides", []) or []:
        limits[g["name"]] = {**limits.get(g["name"], {}), **g}
    doc["global_limits"] = list(limits.values())

    by_id = {c["id"]: c for c in doc.get("currencies", [])}
    by_id.update({e["id"]: e for e in doc.get("essences", [])})
    for ov in child.get("currency_overrides", []) or []:
        cur = by_id.get(ov["id"])
        if cur is None:
            warnings.append(f"{child.get('version')}: override for unknown currency {ov['id']}")
            continue
        for key in ("preconditions", "ops", "applies_to"):
            if key in ov:
                cur[key] = copy.deepcopy(ov[key])
        if "rename" in ov:
            cur["previous_name"] = cur.get("name")
            cur["name"] = ov["rename"]
            if cur.get("tiers"):
                for t in cur["tiers"]:
                    t["name"] = t["name"].replace(cur["previous_name"], ov["rename"])
        for op in cur.get("ops", []) or []:
            if op.get("op") != "add_guaranteed":
                continue
            refs = op.get("mod_ref") or []
            for rm in ov.get("mod_ref_remove", []) or []:
                refs = [r for r in refs if not (r.get("classes") == rm.get("classes")
                                                and r.get("text") == rm.get("text"))]
            for ch in ov.get("mod_ref_change", []) or []:
                for r in refs:
                    if r.get("classes") == ch.get("classes") and r.get("text") == ch.get("from"):
                        r["text"] = ch["to"]
            op["mod_ref"] = refs
        note = ov.get("note") or ov.get("quote")
        if note:
            cur["notes"] = (cur.get("notes", "") + f" [{child.get('version')}] {note}").strip()
        cur["confidence"] = ov.get("confidence", default_conf or cur.get("confidence"))
        cur["source"] = ov.get("source", cur.get("source"))
        if ov.get("conflicts"):
            cur["conflicts"] = ov["conflicts"]

    omens = {o["id"]: o for o in doc.get("omens", [])}
    for ov in child.get("omen_overrides", []) or []:
        om = omens.get(ov["id"])
        if om is None:
            warnings.append(f"{child.get('version')}: override for unknown omen {ov['id']}")
            continue
        for key in ("modifies", "effect"):
            if key in ov:
                om[key] = copy.deepcopy(ov[key])
        om["confidence"] = ov.get("confidence", default_conf or om.get("confidence"))
        om["source"] = ov.get("source", om.get("source"))

    for add in child.get("additions", []) or []:
        if add.get("ops"):
            new = {"tiers": [], "applies_to": {}, "preconditions": [], "omen_hooks": [],
                   **copy.deepcopy(add)}
            new.setdefault("name", add["id"])
            new["confidence"] = add.get("confidence", default_conf or "unverified")
            new["notes"] = add.get("note", "")
            doc.setdefault("currencies", []).append(new)
        else:
            warnings.append(f"{child.get('version')}: addition {add['id']} has no ops "
                            f"(info only): {add.get('note', '')[:120]}")
    removed = {r["id"] for r in child.get("removals", []) or []}
    for c in doc.get("currencies", []):
        if c["id"] in removed:
            c["removed"] = True
    doc["removed_ids"] = sorted(removed)
    return doc


def _tiers_of(raw: dict) -> list[TierSpec]:
    """Normalise both layouts: shared ops + named tiers (orbs) and per-tier ops (essences)."""
    shared = dict(applies_to=raw.get("applies_to") or {},
                  preconditions=list(raw.get("preconditions") or []),
                  ops=list(raw.get("ops") or []), omen_hooks=list(raw.get("omen_hooks") or []))
    tiers = raw.get("tiers") or []
    if not tiers:
        return [TierSpec(name=raw.get("name", raw["id"]), min_mod_level=0, **shared)]
    out = []
    for t in tiers:
        spec = dict(shared)
        for key in ("applies_to", "preconditions", "ops", "omen_hooks"):
            if key in t:
                spec[key] = t[key] if t[key] is not None else spec[key]
        out.append(TierSpec(name=t.get("name", raw.get("name", raw["id"])),
                            min_mod_level=int(t.get("min_mod_level") or 0),
                            label=t.get("tier"), **spec))
    return out


def _currency(raw: dict, origin: str) -> CurrencyDef:
    return CurrencyDef(id=raw["id"], name=raw.get("name", raw["id"]), family=raw.get("family"),
                       tiers=_tiers_of(raw), confidence=str(raw.get("confidence", "unverified")),
                       source=str(raw.get("source", "")), notes=str(raw.get("notes", "") or ""),
                       conflicts=str(raw.get("conflicts", "") or ""), origin=origin,
                       removed=bool(raw.get("removed")))


def _omen_def(raw: dict, origin: str) -> OmenDef:
    mod = raw.get("modifies") or []
    return OmenDef(id=raw["id"], name=raw.get("name", raw["id"]),
                   modifies=[mod] if isinstance(mod, str) else list(mod),
                   effect=dict(raw.get("effect") or {}),
                   confidence=str(raw.get("confidence", "unverified")),
                   source=str(raw.get("source", "")), conflicts=str(raw.get("conflicts", "") or ""),
                   notes=str(raw.get("note", "") or ""), obtainable=raw.get("obtainable", True) is not False,
                   origin=origin)


def _compare_with_builtin(file_cur: CurrencyDef, builtin: CurrencyDef, warnings: list[str]) -> None:
    fl = {t.name: t.min_mod_level for t in file_cur.tiers}
    for t in builtin.tiers:
        if t.name in fl and fl[t.name] != t.min_mod_level:
            warnings.append(f"{t.name}: file min_mod_level {fl[t.name]} != builtin "
                            f"{t.min_mod_level} (file wins)")
    fops = [o.get("op") for o in file_cur.tiers[0].ops]
    bops = [o.get("op") for o in builtin.tiers[0].ops]
    if fops != bops:
        warnings.append(f"{file_cur.id}: file ops {fops} != builtin {bops} (file wins)")


def unverified(rules: Rules) -> dict[str, list[str]]:
    """Names of the rules of this patch that nobody has confirmed yet (confidence unverified)."""
    return {
        "currencies": sorted(c.name for c in rules.currencies.values()
                             if c.confidence == "unverified" and not c.removed),
        "omens": sorted(o.name for o in rules.omens.values() if o.confidence == "unverified"),
        "limits": sorted(n for n, lim in rules.limits.items() if lim.confidence == "unverified"),
    }


def _patch_note(new: str, old: str) -> str:
    """What a patch appended to an entry's notes (inheritance appends '[1.0] ...')."""
    return (new[len(old):] if old and new.startswith(old) else new).strip()[:300]


def diff_rules(old: Rules, new: Rules, path: Path | None = None) -> dict:
    """What `new` adds, changes and removes relative to `old` (e.g. 1.0 vs 0.5).

    Structural comparison of the loaded rules plus the info-only entries of the new patch's
    document (additions without ops, removals of items the engine never modelled)."""
    def live(r: Rules) -> dict[str, CurrencyDef]:
        return {k: c for k, c in r.currencies.items() if not c.removed}

    a, b = live(old), live(new)
    added = [{"id": k, "name": c.name, "confidence": c.confidence, "source": c.source,
              **({"note": c.notes[:300]} if c.notes else {})}
             for k, c in b.items() if k not in a]
    removed = [{"id": k, "name": c.name,
                **({"note": _patch_note(new.currencies[k].notes, c.notes)}
                   if k in new.currencies and new.currencies[k].notes else {})}
               for k, c in a.items() if k not in b]
    changed = []
    for k in sorted(set(a) & set(b)):
        x, y = a[k], b[k]
        fields = [f for f, get in (
            ("name", lambda c: c.name),
            ("tiers", lambda c: [t.name for t in c.tiers]),
            ("ops", lambda c: [t.ops for t in c.tiers]),
            ("preconditions", lambda c: [t.preconditions for t in c.tiers]),
            ("applies_to", lambda c: [t.applies_to for t in c.tiers]),
            ("notes", lambda c: c.notes)) if get(x) != get(y)]
        if not fields and x.confidence == y.confidence:
            continue
        entry = {"id": k, "name": y.name, "changed": fields or ["confidence"],
                 "confidence": y.confidence, "source": y.source}
        if x.name != y.name:
            entry["previous_name"] = x.name
        note = _patch_note(y.notes, x.notes)
        if note:
            entry["note"] = note
        if y.conflicts and y.conflicts != x.conflicts:
            entry["conflicts"] = y.conflicts[:300]
        changed.append(entry)
    omens = []
    for k in sorted(set(old.omens) | set(new.omens)):
        x, y = old.omens.get(k), new.omens.get(k)
        if x is None or y is None:
            omens.append({"id": k, "name": (y or x).name, "change": "added" if x is None else "removed"})
            continue
        fields = [f for f in ("modifies", "effect", "obtainable", "confidence")
                  if getattr(x, f) != getattr(y, f)]
        if fields:
            omens.append({"id": k, "name": y.name, "changed": fields, "confidence": y.confidence,
                          "source": y.source})
    limits = []
    for k in sorted(set(old.limits) | set(new.limits)):
        x, y = old.limits.get(k), new.limits.get(k)
        if y is not None and (x is None or x.value != y.value):
            limits.append({"name": k, "value": y.value, "was": None if x is None else x.value,
                           "confidence": y.confidence, "source": y.source})
    info = []
    p = Path(path) if path else RULES_FILE
    if p.exists():
        try:
            raw = _read_documents(p).get(new.patch) or {}
        except yaml.YAMLError:
            raw = {}
        if raw.get("inherits") and str(raw["inherits"]) == old.patch:
            for add in raw.get("additions") or []:
                if not add.get("ops"):
                    info.append({"id": add["id"], "kind": "addition (not modelled)",
                                 "note": str(add.get("note", ""))[:300],
                                 "confidence": add.get("confidence", "unverified")})
            for rm in raw.get("removals") or []:
                if rm["id"] not in a:
                    info.append({"id": rm["id"], "kind": "removal (not modelled)",
                                 "note": str(rm.get("note", ""))[:300],
                                 "confidence": rm.get("confidence", "unverified")})
    return {"from": old.patch, "to": new.patch, "added": added, "removed": removed,
            "changed": changed, "omens_changed": omens, "limits_changed": limits,
            "info_only": info,
            "counts": {"added": len(added), "removed": len(removed), "changed": len(changed),
                       "omens_changed": len(omens), "limits_changed": len(limits),
                       "info_only": len(info)}}


_CACHE: dict[tuple, Rules] = {}


def load_rules(patch: str | None = None, path: Path | None = None,
               disabled: frozenset[str] | set[str] = frozenset()) -> Rules:
    """Rules for a patch ("0.5" / "1.0", or a full version such as "0.5.5.10"): file first,
    built-in fallback, contested toggles. ValueError for a version with no rules."""
    patch = normalize_patch(patch) or default_patch()
    path = Path(path) if path else RULES_FILE
    mtime = path.stat().st_mtime if path.exists() else None
    key = (patch, str(path), mtime, frozenset(disabled))
    if key in _CACHE:
        return _CACHE[key]

    warnings: list[str] = []
    builtin = builtin_document()
    doc: dict | None = None
    if path.exists():
        try:
            docs = _read_documents(path)
        except yaml.YAMLError as e:
            warnings.append(f"rules file unreadable, using built-in rules: {e}")
            docs = {}
        raw = docs.get(patch)
        if raw is not None and raw.get("inherits"):
            parent = docs.get(str(raw["inherits"]))
            if parent is None:
                warnings.append(f"{patch} inherits missing document {raw['inherits']}")
            else:
                raw = _apply_inheritance(raw, parent, warnings)
        if raw is None and docs:
            warnings.append(f"no rules document for patch {patch} in {path.name}; "
                            f"available: {sorted(docs)}; using built-in rules")
        doc = raw
    else:
        warnings.append(f"rules file {path} not found; using built-in rules only")

    src = doc or builtin
    currencies: dict[str, CurrencyDef] = {}
    origin = "file" if doc else "builtin"
    for raw_c in list(src.get("currencies", []) or []) + list(src.get("essences", []) or []):
        currencies[raw_c["id"]] = _currency(raw_c, origin)
    omens = {o["id"]: _omen_def(o, origin) for o in src.get("omens", []) or []}

    if doc:
        for raw_c in builtin["currencies"]:
            b = _currency(raw_c, "builtin")
            if b.id in currencies:
                _compare_with_builtin(currencies[b.id], b, warnings)
            else:
                currencies[b.id] = b
                warnings.append(f"{b.id}: missing in rules file, using built-in fallback")
        for raw_o in builtin["omens"]:
            if raw_o["id"] not in omens:
                omens[raw_o["id"]] = _omen_def(raw_o, "builtin")
                warnings.append(f"{raw_o['id']}: missing in rules file, using built-in fallback")

    limits: dict[str, Limit] = {}
    for g in src.get("global_limits", []) or []:
        limits[g["name"]] = Limit(name=g["name"], value=g.get("value"),
                                  confidence=str(g.get("confidence", "")),
                                  source=str(g.get("source", "")),
                                  conflicts=str(g.get("conflicts", "") or ""),
                                  applies_to=list(g.get("applies_to") or []))
    if doc:
        for g in builtin["global_limits"]:
            limits.setdefault(g["name"], Limit(name=g["name"], value=g["value"],
                                               confidence=g["confidence"], source=g["source"],
                                               applies_to=list(g.get("applies_to") or [])))

    status = "builtin" if not doc else (src.get("status") or ("pre-release" if patch == "1.0"
                                                              else "live"))
    rules = Rules(patch=patch, patch_detail=str(src.get("patch_detail") or patch), status=status,
                  rarity_limits={k: {a: int(v) for a, v in d.items()}
                                 for k, d in (src.get("rarity_limits")
                                              or builtin["rarity_limits"]).items()},
                  class_overrides=list(src.get("item_class_overrides")
                                       or builtin["item_class_overrides"]),
                  limits=limits, currencies=currencies, omens=omens,
                  file=str(path) if doc else None, warnings=warnings,
                  disabled=frozenset(disabled))
    for w in warnings:
        log.info("craft rules %s: %s", patch, w)
    _CACHE[key] = rules
    return rules
