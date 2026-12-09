"""Item-class phrase matching.

Rules (and essence tooltips) name item classes with umbrella phrases: "Martial Weapon",
"Armour, Belt or Jewellery", "One Handed Melee Weapon or Bow", snake_case tokens like
`basic_jewel`. Game data uses concrete classes ("Two Hand Sword", "Body Armour"). This module
is the single place that maps one onto the other, so a wrong umbrella is fixed once.
"""

from __future__ import annotations

import functools
import re


def norm_class(name: str) -> str:
    """'Two Hand Sword' / 'two_hand_sword' / 'Two Handed Sword' -> 'two hand sword'."""
    s = name.strip().lower().replace("_", " ").replace("-", " ")
    s = re.sub(r"\bhanded\b", "hand", s)
    return re.sub(r"\s+", " ", s)


ONE_HAND_MELEE = {"one hand sword", "one hand axe", "one hand mace", "dagger", "claw", "spear",
                  "flail"}
TWO_HAND_MELEE = {"two hand sword", "two hand axe", "two hand mace", "quarterstaff",
                  "warstaff"}
RANGED = {"bow", "crossbow"}
CASTER = {"wand", "staff", "sceptre"}
WEAPONS = ONE_HAND_MELEE | TWO_HAND_MELEE | RANGED | CASTER | {"talisman"}
ARMOUR = {"body armour", "helmet", "gloves", "boots", "shield", "buckler", "focus"}
JEWELLERY = {"ring", "amulet"}
JEWELS = {"jewel", "basic jewel", "time lost jewel", "radius jewel"}
# Game data class names are CamelCase without spaces (LifeFlask; charms are UtilityFlask).
FLASKS = {"lifeflask", "manaflask", "life flask", "mana flask", "flask"}
CHARMS = {"utilityflask", "utility flask", "charm"}
RELICS = {"relic", "sanctumspecialrelic"}

UMBRELLAS: dict[str, set[str]] = {
    "one hand melee weapon": ONE_HAND_MELEE,
    "two hand melee weapon": TWO_HAND_MELEE,
    "melee weapon": ONE_HAND_MELEE | TWO_HAND_MELEE,
    "martial weapon": ONE_HAND_MELEE | TWO_HAND_MELEE | RANGED | {"talisman"},
    "caster weapon": CASTER,
    "weapon": WEAPONS,
    "weapons": WEAPONS,
    "armour": ARMOUR,
    "jewellery": JEWELLERY,
    "jewel": JEWELS,
    "mace": {"one hand mace", "two hand mace"},
    "sword": {"one hand sword", "two hand sword"},
    "axe": {"one hand axe", "two hand axe"},
    "equipment": WEAPONS | ARMOUR | JEWELLERY | {"belt", "quiver"},
    "flask": FLASKS,
    "charm": CHARMS,
    "relic": RELICS,
}


def split_phrase(phrase: str) -> list[str]:
    """'Belt, Body Armour, Helmet or Shield' -> ['belt', 'body armour', 'helmet', 'shield']."""
    parts = re.split(r",|\bor\b|\band\b", phrase)
    return [norm_class(p) for p in parts if p.strip()]


def class_matches(item_class: str, phrase: str | list[str]) -> bool:
    """True if a concrete item class is covered by a rules phrase (or list of tokens)."""
    # Called for every (state, action) pair by the planner: memoised on hashable arguments.
    return _class_matches(item_class, tuple(phrase) if isinstance(phrase, list) else phrase)


@functools.lru_cache(maxsize=4096)
def _class_matches(item_class: str, phrase: str | tuple[str, ...]) -> bool:
    ic = norm_class(item_class)
    tokens = list(phrase) if isinstance(phrase, tuple) else split_phrase(phrase)
    for tok in tokens:
        tok = norm_class(tok)
        if tok == ic or tok.rstrip("s") == ic.rstrip("s"):
            return True
        if ic in UMBRELLAS.get(tok, ()):
            return True
        # 'basic jewel' / 'time lost jewel' restrict jewels; we only know "Jewel" from data,
        # so any jewel token accepts any jewel class (finer split needs base names).
        if tok in JEWELS and ic in JEWELS:
            return True
    return False
