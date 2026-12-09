"""In-game "Item Class" -> trade2 category option (type_filters.category), and the reverse
direction for what agents type ("ring", "chest", "Body Armour").

Option ids are the ones served by /api/trade2/data/filters (checked 2026-12-08). Item class names
are the English client strings seen in copied item text.
"""

from __future__ import annotations

import difflib
import re

ITEM_CLASS_CATEGORY: dict[str, str] = {
    "Claws": "weapon.claw",
    "Daggers": "weapon.dagger",
    "One Hand Swords": "weapon.onesword",
    "One Hand Axes": "weapon.oneaxe",
    "One Hand Maces": "weapon.onemace",
    "Spears": "weapon.spear",
    "Flails": "weapon.flail",
    "Two Hand Swords": "weapon.twosword",
    "Two Hand Axes": "weapon.twoaxe",
    "Two Hand Maces": "weapon.twomace",
    "Quarterstaves": "weapon.warstaff",
    "Talismans": "weapon.talisman",
    "Bows": "weapon.bow",
    "Crossbows": "weapon.crossbow",
    "Wands": "weapon.wand",
    "Sceptres": "weapon.sceptre",
    "Staves": "weapon.staff",
    "Fishing Rods": "weapon.rod",
    "Helmets": "armour.helmet",
    "Body Armours": "armour.chest",
    "Gloves": "armour.gloves",
    "Boots": "armour.boots",
    "Quivers": "armour.quiver",
    "Shields": "armour.shield",
    "Foci": "armour.focus",
    "Bucklers": "armour.buckler",
    "Amulets": "accessory.amulet",
    "Belts": "accessory.belt",
    "Rings": "accessory.ring",
    "Jewels": "jewel",
    "Life Flasks": "flask.life",
    "Mana Flasks": "flask.mana",
    "Charms": "flask.charm",
    "Waystones": "map.waystone",
    "Tablet": "map.tablet",
    "Relics": "sanctum.relic",
    "Skill Gems": "gem.activegem",
    "Support Gems": "gem.supportgem",
    "Meta Gems": "gem.metagem",
    "Omen": "currency.omen",
}

# data/filters type_filters.category options (2026-12-08): the offline fallback when the
# endpoint cannot be read, so a typo is still caught before a search is spent.
KNOWN_CATEGORIES: dict[str, str] = {
    "weapon": "Any Weapon", "weapon.onemelee": "Any One-Handed Melee Weapon",
    "weapon.unarmed": "Unarmed", "weapon.claw": "Claw", "weapon.dagger": "Dagger",
    "weapon.onesword": "One-Handed Sword", "weapon.oneaxe": "One-Handed Axe",
    "weapon.onemace": "One-Handed Mace", "weapon.spear": "Spear", "weapon.flail": "Flail",
    "weapon.twomelee": "Any Two-Handed Melee Weapon", "weapon.twosword": "Two-Handed Sword",
    "weapon.twoaxe": "Two-Handed Axe", "weapon.twomace": "Two-Handed Mace",
    "weapon.warstaff": "Quarterstaff", "weapon.talisman": "Talisman",
    "weapon.ranged": "Any Ranged Weapon", "weapon.bow": "Bow", "weapon.crossbow": "Crossbow",
    "weapon.caster": "Any Caster Weapon", "weapon.wand": "Wand", "weapon.sceptre": "Sceptre",
    "weapon.staff": "Staff", "weapon.rod": "Fishing Rod", "armour": "Any Armour",
    "armour.helmet": "Helmet", "armour.chest": "Body Armour", "armour.gloves": "Gloves",
    "armour.boots": "Boots", "armour.quiver": "Quiver", "armour.shield": "Shield",
    "armour.focus": "Focus", "armour.buckler": "Buckler", "accessory": "Any Accessory",
    "accessory.amulet": "Amulet", "accessory.belt": "Belt", "accessory.ring": "Ring",
    "gem": "Any Gem", "gem.activegem": "Skill Gem", "gem.supportgem": "Support Gem",
    "gem.metagem": "Meta Gem", "jewel": "Any Jewel", "flask": "Any Flask",
    "flask.life": "Life Flask", "flask.mana": "Mana Flask", "flask.charm": "Charm",
    "map": "Any Endgame Item", "map.waystone": "Waystone", "map.fragment": "Map Fragment",
    "map.logbook": "Logbook", "map.breachstone": "Breachstone", "map.barya": "Barya",
    "map.bosskey": "Pinnacle Key", "map.ultimatum": "Ultimatum Key", "map.tablet": "Tablet",
    "card": "Divination Card", "sanctum.relic": "Relic", "currency": "Any Currency",
    "currency.omen": "Omen", "currency.socketable": "Any Augment", "currency.rune": "Rune",
    "currency.soulcore": "Soul Core", "currency.idol": "Idol",
}
# Words agents use that no id, label or item class spells out.
_ALIASES = {"chest": "armour.chest", "body": "armour.chest", "helm": "armour.helmet",
            "ammy": "accessory.amulet", "jewellery": "accessory",
            "warstaff": "weapon.warstaff", "staves": "weapon.staff", "foci": "armour.focus",
            "waystones": "map.waystone", "maps": "map.waystone", "soul core": "currency.soulcore",
            "augment": "currency.socketable", "two hand": "weapon.twomelee",
            "one hand": "weapon.onemelee"}


def category_for_item_class(item_class: str | None) -> str | None:
    return ITEM_CLASS_CATEGORY.get(item_class or "")


def has_local_stats(item_class: str | None) -> bool:
    """Weapons and armour pieces carry "(Local)" stats (they modify the item itself)."""
    return local_kind(item_class) is not None


def local_kind(item_class: str | None) -> str | None:
    """"weapon", "armour" or None: which "(Local)" stats an item class can carry."""
    cat = category_for_item_class(item_class) or ""
    if cat.startswith("weapon."):
        return "weapon"
    if cat.startswith("armour."):
        return "armour"
    return None


# On armour only the defences of the item itself (and a shield's block) are local; attack
# speed, accuracy, crit or damage on gloves/helmets/quivers are global (CR4-2, R4-S02: gloves
# "13% increased Attack Speed" was matched to the weapon-only id and priced against nothing).
_ARMOUR_LOCAL = re.compile(r"\b(armour|evasion|energy shield|block)\b", re.IGNORECASE)


def local_applies(kind: str | None, template: str) -> bool:
    """Does the "(Local)" variant of ``template`` apply to an item of this local kind?"""
    if kind == "weapon":
        return True
    if kind == "armour":
        return bool(_ARMOUR_LOCAL.search(template))
    return False


def resolve_category(value: str, options: dict[str, str] | None = None) -> str:
    """Map what an agent types to a trade2 category id, or raise ValueError naming close ids.

    Accepts the id ("accessory.ring"), the site label ("Ring", "Body Armour"), the item class
    ("Rings", "Body Armours"), the last part of an id ("ring", "chest", "waystone") and a few
    aliases. options: data/filters categories {id: label}; KNOWN_CATEGORIES when None.
    Checked locally because the site answers an unknown category with HTTP 400 after the
    search is already counted (R-A28: category="ring" spent the only search of a budget).
    """
    opts = options or KNOWN_CATEGORIES
    v = " ".join(value.strip().lower().replace("_", " ").split())
    if not v:
        raise ValueError("empty category")
    by_id = {k.lower(): k for k in opts}
    by_label = {t.lower(): k for k, t in opts.items()}
    by_class = {c.lower(): k for c, k in ITEM_CLASS_CATEGORY.items() if k in opts}
    for cand in (v, v.removesuffix("s"), v.removesuffix("es"), v + "s"):
        for table in (by_id, by_label, by_class):
            if cand in table:
                return table[cand]
    if v in _ALIASES and _ALIASES[v] in opts:
        return _ALIASES[v]
    tail = [k for k in opts if k.rsplit(".", 1)[-1] in (v, v.replace(" ", ""), v.removesuffix("s"))]
    if len(tail) == 1:
        return tail[0]
    close = difflib.get_close_matches(v, list(by_id) + list(by_label), n=4, cutoff=0.6)
    hint = sorted({by_id.get(c) or by_label[c] for c in close})
    raise ValueError(f"unknown category {value!r}" + (f"; did you mean {', '.join(hint)}?" if hint else "")
                     + " Use an id such as accessory.ring, armour.chest, weapon.bow, or a group: "
                       "weapon, armour, accessory, jewel, flask, map, gem, currency.")

