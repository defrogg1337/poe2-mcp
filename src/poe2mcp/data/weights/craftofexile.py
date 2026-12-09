"""Craft of Exile weight data (one JSON file per patch).

File: https://www.craftofexile.com/json/poe2/main/poec_data.json — a JSON object prefixed with
"poecd=" (checked 2026-12-08). Parts used:
  bases.seq      {id_base, name_base, id_bgroup}: crafting bases, e.g. "Ring", "Gloves (STR/DEX)",
                 "Fire Wand", "Ruby", "Breach Precursor Tablet"
  modifiers.seq  {id_modifier, affix (prefix|suffix|corrupted|socket), id_mgroup (1 Base,
                 10 Desecrated, 13 Essence), modgroups (JSON text, = RePoE groups), name_modifier}
  basemods       {id_base: [id_modifier, ...]}
  tiers          {id_modifier: {id_base: [{ilvl, weighting, nvalues, ...}, ...]}}
Only regular prefixes/suffixes (mgroup 1) are taken. Weights are strings; "0" and "1" mark
untracked mods (all tablets, waystones, corrupted, socket and desecrated entries) and are kept as
placeholders, mirroring poe2db's integer 1. A base whose weights are all one value (jewels: 100)
is not published either (store.publish). The site calls its non-recombinator weights biased
(trade-derived), hence confidence stays "estimated".

Craft of Exile bases are mapped to the shared base_tag convention (see store.py) by BASE_MAP.
Element-specific wands/staves have no poe2db counterpart; they get "<class>:<element>_implicit_skill",
the RePoE tag that distinguishes those bases. Tablets and waystones carry no sampled weights and
are not mapped.
"""

from __future__ import annotations

import json
import logging

from poe2mcp.data.weights.poe2db import REFRESH_TTL_S, PageResult, WeightRow
from poe2mcp.http import HttpClient, client as default_client

log = logging.getLogger(__name__)

SOURCE_ID = "craftofexile"
DATA_URL = "https://www.craftofexile.com/json/poe2/main/poec_data.json"
CACHE_TTL_S = 7 * 86400
ATTRIBUTION = "craftofexile.com (weights from recombinators / trade listings; site notes bias)"
_PREFIX = "poecd="

_ATTR = {"STR": "str", "DEX": "dex", "INT": "int", "STR/DEX": "str_dex", "STR/INT": "str_int",
         "DEX/INT": "dex_int"}
_ELEMENTS = {"Fire": "fire", "Ice": "cold", "Lightning": "lightning", "Chaos": "chaos",
             "Physical": "physical"}


def _build_base_map() -> dict[str, str]:
    m: dict[str, str] = {}
    for name in ("Ring", "Amulet", "Belt", "Quiver", "Bow", "Claw", "Crossbow", "Dagger", "Flail",
                 "One Hand Axe", "One Hand Mace", "One Hand Sword", "Sceptre", "Spear", "Staff",
                 "Talisman", "Two Hand Axe", "Two Hand Mace", "Two Hand Sword", "Warstaff", "Wand",
                 "Focus"):
        m[name] = name
    for coe, cls in (("Body Armour", "Body Armour"), ("Boots", "Boots"), ("Gloves", "Gloves"),
                     ("Helmet", "Helmet")):
        for attr, tag in _ATTR.items():
            m[f"{coe} ({attr})"] = f"{cls}:{tag}_armour"
    m["Grasping Mail"] = "Body Armour:str_dex_int_armour"
    for attr in ("STR", "STR/DEX", "STR/INT"):
        m[f"Shield ({attr})"] = f"Shield:{_ATTR[attr]}_armour"
    m["Shield (DEX)"] = "Buckler"
    for coe, tag in _ELEMENTS.items():
        m[f"{coe} Wand"] = f"Wand:{tag}_implicit_skill"
        m[f"{coe} Staff"] = f"Staff:{tag}_implicit_skill"
    for jewel in ("Ruby", "Emerald", "Sapphire"):
        m[jewel] = f"Jewel:{jewel}"
    m["Life Flask"] = "LifeFlask"
    m["Mana Flask"] = "ManaFlask"
    m["Charm"] = "UtilityFlask"
    return m


BASE_MAP = _build_base_map()


def decode(text: str) -> dict:
    if text.startswith(_PREFIX):
        text = text[len(_PREFIX):]
    data = json.loads(text)
    if not isinstance(data, dict) or "tiers" not in data:
        raise ValueError("unexpected Craft of Exile data layout (no 'tiers')")
    return data


def _seq(data: dict, key: str) -> list[dict]:
    part = data.get(key) or {}
    return part.get("seq") or [] if isinstance(part, dict) else []


def _weight(raw) -> tuple[float | None, str]:
    try:
        w = float(raw)
    except (TypeError, ValueError):
        return None, "placeholder"
    return (w, "sampled") if w > 1 else (None, "placeholder")


def parse(data: dict) -> tuple[list[PageResult], list[str]]:
    """One PageResult per mapped base; also returns names of bases left unmapped."""
    mods = {m["id_modifier"]: m for m in _seq(data, "modifiers")
            if m.get("id_mgroup") == "1" and m.get("affix") in ("prefix", "suffix")}
    tiers = data.get("tiers") or {}
    basemods = data.get("basemods") or {}
    pages: list[PageResult] = []
    unmapped: list[str] = []
    for base in _seq(data, "bases"):
        name, bid = base.get("name_base") or "", base.get("id_base")
        base_tag = BASE_MAP.get(name)
        if base_tag is None:
            unmapped.append(name)
            continue
        item_class = base_tag.partition(":")[0]
        res = PageResult(page=name, item_class=item_class, base_tag=base_tag)
        for mid in basemods.get(bid) or []:
            m = mods.get(mid)
            if m is None:
                continue
            try:
                groups = tuple(json.loads(m.get("modgroups") or "[]"))
            except ValueError:
                groups = ()
            for t in (tiers.get(mid) or {}).get(bid) or []:
                weight, kind = _weight(t.get("weighting"))
                try:
                    values = json.loads(t.get("nvalues") or "[]")
                    level = int(t.get("ilvl") or 0)
                except (TypeError, ValueError):
                    continue
                res.rows.append(WeightRow(
                    page=name, item_class=item_class, base_tag=base_tag,
                    generation_type=m["affix"], name=m.get("name_modifier") or "", level=level,
                    families=groups, spawn_tags=(), text=m.get("name_modifier") or "",
                    weight=weight, weight_kind=kind, values=values,
                ))
        pages.append(res)
    return pages, unmapped


async def fetch(http: HttpClient | None = None, force: bool = False) -> tuple[list[PageResult], list[str]]:
    """force: bypass the 7-day HTTP cache (after a game patch it holds the old patch's file)."""
    http = http or default_client()
    res = await http.get(SOURCE_ID, DATA_URL, cache_ttl=REFRESH_TTL_S if force else CACHE_TTL_S)
    pages, unmapped = parse(decode(res.text))
    for p in pages:
        p.from_cache = bool(getattr(res, "from_cache", False))
    return pages, unmapped
