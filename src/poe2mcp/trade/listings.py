"""Compact views of fetched trade listings and asking-price statistics.

Fetch results are large (icons, properties, hashes); tools return only what a player needs to
decide: price, item name, age, its key mods, and flags (instant buyout, offline, stale) — plus,
on request, the item rebuilt as in-game clipboard text (``item_text``), so a listing can go
straight into item_parse / price_check_item / build_what_if_item. item_text roughly doubles a
listing, so it is opt-in (R2-E: 8 boots with item_text = 13k chars).
"""

from __future__ import annotations

import re
from datetime import datetime
from statistics import median

from poe2mcp.trade.categories import ITEM_CLASS_CATEGORY
from poe2mcp.trade.query import is_filler
from poe2mcp.trade.robust import STALE_DAYS, age_days

_MOD_KEYS = (("enchantMods", "enchant"), ("implicitMods", "implicit"), ("runeMods", "rune"),
             ("fracturedMods", "fractured"), ("explicitMods", None), ("desecratedMods", "desecrated"),
             ("craftedMods", "crafted"))
# Mod arrays the text builder knows; any other "*Mods" key means the text would miss lines.
_KNOWN_MOD_ARRAYS = {k for k, _ in _MOD_KEYS} | {"pseudoMods"}
_MARKUP_PAIR = re.compile(r"\[([^\]|]+)\|([^\]]+)\]")
_MARKUP_ONE = re.compile(r"\[([^\]]+)\]")
_SEP = "--------"
# The first, value-less property of gear is its class label in singular ("Boots", "Ring",
# "Body Armour"); the clipboard's "Item Class:" line uses the plural class name.
_PLURAL_EXCEPTIONS = {"Quarterstaff": "Quarterstaves", "Staff": "Staves", "Focus": "Foci"}


def strip_markup(text: str) -> str:
    """"+43 to [Evasion] Rating" / "[ItemRarity|Rarity of Items]" -> plain game text."""
    return _MARKUP_ONE.sub(r"\1", _MARKUP_PAIR.sub(r"\2", text))


def _mod_text(mod) -> str:
    # 2026 fetch payloads use objects {"description": ...}; older ones used plain strings.
    return strip_markup(mod.get("description", "") if isinstance(mod, dict) else str(mod))


def listing_summary(entry: dict, max_mods: int = 8, with_text: bool = False,
                    now: datetime | None = None) -> dict:
    """Compact listing (~400 chars): price, item, ilvl, age_d (days since indexed), mods that
    matter for price (filler such as attributes / stun threshold counted in mods_hidden), and
    flags only when they deviate from the usual (instant_buyout, offline, corrupted, stale).
    with_text adds the full clipboard text (~600 chars) for item_parse / build_what_if_item."""
    listing = entry.get("listing") or {}
    item = entry.get("item") or {}
    price = listing.get("price") or {}
    account = listing.get("account") or {}
    mods: list[str] = []
    hidden = 0
    for key, tag in _MOD_KEYS:
        for m in item.get(key) or []:
            text = _mod_text(m)
            if is_filler(text):
                hidden += 1         # attributes, stun threshold...: never the reason to buy
                continue
            mods.append(f"{text} ({tag})" if tag else text)
    age = age_days(listing.get("indexed"), now)
    out: dict = {
        "price": f"{_num(price['amount'])} {price.get('currency')}"
        if price and price.get("amount") is not None else None,
        "item": " ".join(x for x in (item.get("name"), item.get("typeLine")) if x),
        "ilvl": item.get("ilvl"),
        "age_d": age,
        "mods": mods[:max_mods],
    }
    # Instant-buyout (merchant tab) listings carry a gold fee; in-person ones need a whisper.
    if "fee" in listing:
        out["instant_buyout"] = True
    # Merchant (instant buyout) listings report the seller as offline (account.online=null),
    # yet they can be bought at any time: "offline" there read as "cannot buy" (CR4).
    elif not account.get("online"):
        out["offline"] = True
    if age is not None and age > STALE_DAYS:
        out["stale"] = True
    if item.get("corrupted"):
        out["corrupted"] = True
    if not item.get("identified", True):
        out["unidentified"] = True
    if len(mods) > max_mods or hidden:
        # Only the short `mods` view is cut; item_text carries every line.
        out["mods_hidden"] = max(0, len(mods) - max_mods) + hidden
    if with_text:
        text, complete = item_text_from_trade(item)
        out["item_text"] = text
        if not complete:
            out["item_text_complete"] = False
    return out


def listing_price(entry: dict) -> dict:
    """Price facts of a fetched listing for statistics (not shown to the caller): amount,
    currency, seller account (to count one player's repeated listing once), indexed."""
    listing = entry.get("listing") or {}
    price = listing.get("price") or {}
    return {"amount": price.get("amount"), "currency": price.get("currency"),
            "seller": (listing.get("account") or {}).get("name"),
            "indexed": listing.get("indexed")}


def item_text_from_trade(item: dict) -> tuple[str, bool]:
    """Rebuild the in-game Ctrl+C text of a trade2 fetch ``item``.

    Layout follows the game clipboard: name plate (Item Class, Rarity, name, base on its own
    line), properties (quality, defences, weapon stats), requirements, sockets, item level,
    rune/enchant lines, implicits, explicits (fractured/desecrated/crafted tagged inline), flags.
    Both poe2mcp.items.parser and Path of Building parse this form. Magic items get their base
    on a second line too (the game prints one line, but both parsers accept two and it spares
    them guessing the base from affix names).

    Returns (text, complete); complete=False when the JSON has data the text cannot carry
    (unknown mod arrays, missing base), so a PoB calculation from it may be off.
    """
    complete = bool(item.get("baseType") or item.get("typeLine"))
    props = list(item.get("properties") or [])
    head: list[str] = []
    if props and not props[0].get("values"):
        cls = _item_class(strip_markup(props.pop(0).get("name", "")))
        if cls:
            head.append(f"Item Class: {cls}")
    if item.get("rarity"):
        head.append(f"Rarity: {item['rarity']}")
    type_line = item.get("typeLine") or item.get("baseType") or ""
    base = item.get("baseType") or type_line
    if item.get("name"):
        head += [item["name"], base]
    elif type_line and base and type_line != base and item.get("rarity") == "Magic":
        head += [type_line, base]
    elif type_line:
        head.append(type_line)
    sections = [head]

    lines = [p for p in (_property_line(p) for p in props) if p]
    if lines:
        sections.append(lines)
    req = _requirements_line(item.get("requirements") or [])
    if req:
        sections.append([req])
    if item.get("sockets"):
        sections.append(["Sockets: " + " ".join("S" for _ in item["sockets"])])
    if item.get("ilvl"):
        sections.append([f"Item Level: {item['ilvl']}"])

    def tagged(key: str, tag: str | None) -> list[str]:
        out = []
        for m in item.get(key) or []:
            for line in _mod_text(m).split("\n"):
                if line.strip():
                    out.append(f"{line} ({tag})" if tag else line)
        return out

    for block in (tagged("enchantMods", "enchant") + tagged("runeMods", "rune"),
                  tagged("implicitMods", "implicit"),
                  tagged("fracturedMods", "fractured") + tagged("explicitMods", None)
                  + tagged("desecratedMods", "desecrated") + tagged("craftedMods", "crafted")):
        if block:
            sections.append(block)
    flags = [line for key, line in (("mirrored", "Mirrored"), ("corrupted", "Corrupted"),
                                    ("sanctified", "Sanctified")) if item.get(key)]
    if item.get("identified") is False:
        flags.insert(0, "Unidentified")
    if flags:
        sections.append(flags)
    if any(k.endswith("Mods") and k not in _KNOWN_MOD_ARRAYS and item.get(k) for k in item):
        complete = False
    return f"\n{_SEP}\n".join("\n".join(s) for s in sections if s), complete


def _item_class(label: str) -> str | None:
    if label in ITEM_CLASS_CATEGORY:
        return label
    for cand in (_PLURAL_EXCEPTIONS.get(label), label + "s"):
        if cand in ITEM_CLASS_CATEGORY:
            return cand
    return None


def _property_line(prop: dict) -> str | None:
    """One property in clipboard form; displayMode 0 "Name: v", 1 "v Name", 3 "{0}" template."""
    name = strip_markup(prop.get("name", ""))
    values = prop.get("values") or []
    if not values:
        return name or None
    vals = [str(v[0]) for v in values if v]
    # value type 1 = changed by mods/quality; the game prints "(augmented)" after the value.
    aug = " (augmented)" if any(len(v) > 1 and v[1] == 1 for v in values) else ""
    mode = prop.get("displayMode", 0)
    if mode == 3:
        out = name
        for i, v in enumerate(vals):
            out = out.replace(f"{{{i}}}", v)
        return out
    if mode == 1:
        return f"{', '.join(vals)} {name}"
    if mode in (2, 4):
        return None          # progress bars / separators carry no item stat
    return f"{name}: {', '.join(vals)}{aug}"


def _requirements_line(reqs: list[dict]) -> str | None:
    parts = []
    for r in reqs:
        name = strip_markup(r.get("name", ""))
        vals = [str(v[0]) for v in r.get("values") or [] if v]
        if not vals:
            continue
        parts.append(f"{vals[0]} {name}" if r.get("displayMode") == 1 else f"{name} {vals[0]}")
    return "Requires: " + ", ".join(parts) if parts else None


def price_summary(listings: list[dict]) -> dict:
    """Min/median asking price per currency over the given listing prices (listing_price()).

    These are asking prices of the listings the site returned (cheapest first unless another
    sort was asked for), not sale prices.
    """
    by_cur: dict[str, list[float]] = {}
    for x in listings:
        if x.get("amount") is not None and x.get("currency"):
            by_cur.setdefault(x["currency"], []).append(float(x["amount"]))
    stats = {
        cur: {"count": len(v), "min": _num(min(v)), "median": _num(median(v)), "max": _num(max(v))}
        for cur, v in sorted(by_cur.items(), key=lambda kv: -len(kv[1]))
    }
    out: dict = {"priced": sum(len(v) for v in by_cur.values()), "by_currency": stats}
    if stats:
        main = next(iter(stats))
        out["main_currency"] = main
    return out


def _num(v: float):
    return int(v) if float(v).is_integer() else round(v, 2)
