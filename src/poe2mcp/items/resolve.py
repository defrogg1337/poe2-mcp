"""Fill in what the clipboard text leaves out, from the local game data (game.db, read-only).

`parse_item_text` stays offline and deterministic; this layer adds two lookups that need the
installed game data:

- item class: PoB item text (and hand-typed text) has no "Item Class:" line, so the trade
  category was null and local weapon stats were matched to global stat ids (A13-3);
- base type of an identified magic item copied with plain Ctrl+C ("Crackling Temple Maul of the
  Brute"): game.db first, by affix stripping and never a gem/currency name (CR4-1: the trade
  list's substring match read "Greatbow of Ferocity" as the support gem Ferocity); the trade
  site's base list is the fallback (A26-1: craft tools need the base).

    parse_item(text, base_types=None) -> ParsedItem   (what item_parse and craft tools should use)
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable

from poe2mcp import config
from poe2mcp.data.repo import GameRepo
from poe2mcp.items.parser import ParsedItem, base_from_list, parse_item_text

# game.db item_class -> the English client's "Item Class:" label (as in trade/categories.py).
GAME_CLASS_LABEL = {
    "Claw": "Claws", "Dagger": "Daggers", "One Hand Sword": "One Hand Swords",
    "One Hand Axe": "One Hand Axes", "One Hand Mace": "One Hand Maces", "Spear": "Spears",
    "Flail": "Flails", "Two Hand Sword": "Two Hand Swords", "Two Hand Axe": "Two Hand Axes",
    "Two Hand Mace": "Two Hand Maces", "Warstaff": "Quarterstaves", "Talisman": "Talismans",
    "Bow": "Bows", "Crossbow": "Crossbows", "Wand": "Wands", "Sceptre": "Sceptres",
    "Staff": "Staves", "FishingRod": "Fishing Rods", "Helmet": "Helmets",
    "Body Armour": "Body Armours", "Gloves": "Gloves", "Boots": "Boots", "Quiver": "Quivers",
    "Shield": "Shields", "Focus": "Foci", "Buckler": "Bucklers", "Amulet": "Amulets",
    "Belt": "Belts", "Ring": "Rings", "Jewel": "Jewels", "LifeFlask": "Life Flasks",
    "ManaFlask": "Mana Flasks", "UtilityFlask": "Charms", "Map": "Waystones",
    "TowerAugmentation": "Tablet", "Relic": "Relics", "Active Skill Gem": "Skill Gems",
    "Support Skill Gem": "Support Gems", "Meta Skill Gem": "Meta Gems", "Omen": "Omen",
    "StackableCurrency": "Stackable Currency",
}

# Classes that never roll as a magic item: their names must not be read as a magic base
# ("Greatbow of Ferocity" is not the support gem Ferocity, CR4-1).
_NOT_MAGIC = {"Skill Gems", "Support Gems", "Meta Gems", "Omen", "Stackable Currency"}
# Affix-name domains of equippable items (monster/area affixes share names like "Shocking").
_AFFIX_DOMAINS = ("item", "flask", "tablet", "sanctum_relic", "misc", "crafted", "desecrated")

# Keyed on (path, mtime): data_refresh rewrites game.db and the next call re-reads it (CR7-3: a
# process-lifetime cache kept "no game data" or a pre-1.0 base list until restart).
_BASES: dict[tuple[str, float], list[tuple[str, str]]] = {}
_AFFIXES: dict[tuple[str, float], tuple[frozenset[str], frozenset[str]]] = {}


def reset_cache() -> None:
    """Forget cached game.db lookups (bases, affix names). The caches already follow game.db's
    mtime; the data layer may call this right after a refresh to free the old copy."""
    _BASES.clear()
    _AFFIXES.clear()


def _db_key() -> tuple[str, float] | None:
    path = config.GAME_DB
    try:
        return (str(path), path.stat().st_mtime) if path.exists() else None
    except OSError:
        return None


def _game_bases() -> list[tuple[str, str]]:
    """(base name, item class label) of every released base in game.db; [] without game data."""
    key = _db_key()
    if key is None:             # never create an empty game.db as a side effect; never cache "absent"
        return []
    if key not in _BASES:
        rows: list[tuple[str, str]] = []
        repo = GameRepo(config.GAME_DB)
        try:
            rows = [(r["name"], GAME_CLASS_LABEL[r["item_class"]]) for r in repo.conn.execute(
                "SELECT DISTINCT name, item_class FROM base_items WHERE name != ''"
                " AND release_state IN ('released', 'unique_only')")
                if r["item_class"] in GAME_CLASS_LABEL]
        except sqlite3.Error:
            rows = []
        finally:
            repo.close()
        _BASES.clear()
        _BASES[key] = rows
    return _BASES[key]


def _affix_names() -> tuple[frozenset[str], frozenset[str]]:
    """(prefix names, suffix names) of item affixes in game.db ("Hale", "of the Penguin")."""
    key = _db_key()
    if key is None:
        return frozenset(), frozenset()
    if key not in _AFFIXES:
        pre: set[str] = set()
        suf: set[str] = set()
        try:
            conn = sqlite3.connect(f"file:{config.GAME_DB.as_posix()}?mode=ro", uri=True)
            try:
                marks = ",".join("?" * len(_AFFIX_DOMAINS))
                for name, gen in conn.execute(
                        "SELECT DISTINCT name, generation_type FROM mods WHERE name != '' AND "
                        f"generation_type IN ('prefix', 'suffix') AND domain IN ({marks})",
                        _AFFIX_DOMAINS):
                    (pre if gen == "prefix" else suf).add(name)
            finally:
                conn.close()
        except sqlite3.Error:
            pass
        _AFFIXES.clear()
        _AFFIXES[key] = (frozenset(pre), frozenset(suf))
    return _AFFIXES[key]


def item_class_for_base(base_type: str | None) -> str | None:
    """English "Item Class" label of a base name ("Temple Maul" -> "Two Hand Maces")."""
    if not base_type:
        return None
    want = base_type.casefold()
    labels = {label for name, label in _game_bases() if name.casefold() == want}
    return labels.pop() if len(labels) == 1 else None


def magic_base(name: str, item_class: str | None = None) -> str | None:
    """Base inside a magic item's name, by game.db base names. Only classes that can be magic
    (never gems, omens, currency); restricted to the item's class when it is known. A base whose
    leftover text is exactly a known prefix and/or suffix name wins (affix stripping); otherwise
    the longest whole-word match that does not sit inside the suffix ("... of X")."""
    prefixes, suffixes = _affix_names()
    best: tuple | None = None
    for b, label in _game_bases():
        if label in _NOT_MAGIC or (item_class is not None and label != item_class):
            continue
        m = re.search(rf"(?<!\w){re.escape(b)}(?!\w)", name)
        if not m:
            continue
        left, right = name[:m.start()].strip(), name[m.end():].strip()
        exact = (not left or left in prefixes) and (not right or right in suffixes)
        plausible = (not right or right.startswith("of ")) and "of" not in left.split()
        key = (exact, plausible, len(b))
        if best is None or key > best[0]:
            best = (key, b)
    return best[1] if best else None


def parse_item(text: str, base_types: Iterable[str] | None = None) -> ParsedItem:
    """parse_item_text plus game-data fill-ins (item class, magic base). Raises ValueError
    (NonEnglishItemText for other client languages) like parse_item_text.

    Magic base, in order: affix names of Ctrl+Alt+C text (exact); game.db bases with affix
    stripping (class-aware, never a gem); the trade base list (base_types) only when game
    data has no match, whole words only (parser.base_from_list)."""
    item = parse_item_text(text)
    if (item.base_type is None and item.rarity == "Magic" and item.name
            and not item.unidentified):
        base = magic_base(item.name, item.item_class)
        if base:
            item.base_type = base
            item.base_from_game_data = True
        elif base_types:
            item.base_type = base_from_list(item.name, base_types)
    if item.item_class is None and item.base_type:
        cls = item_class_for_base(item.base_type)
        if cls:
            item.item_class = cls
            item.item_class_inferred = True
    if item.rarity == "Magic" and not item.unidentified and item.base_type is None:
        item.warnings.append("base type of this magic item not found (not in the base lists); "
                             "pass the base name separately")
    return item
