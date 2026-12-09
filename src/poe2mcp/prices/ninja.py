"""poe.ninja PoE2 economy endpoints (verified live 2026-12-08).

    /poe2/api/data/index-state                       leagues with hardcore/private flags
    /poe2/api/economy/leagues                        [{id, name}] (fallback)
    /poe2/api/economy/exchange/current/overview      ?league=&type=   prices of one category
    /poe2/api/economy/exchange/current/details       ?league=&type=&id=<detailsId>  daily history

Overview shape: core.primary is the unit of every `primaryValue` (divine for populated
categories), core.rates[x] = how many x one primary buys. Categories that exist but are empty
return primary "chaos" with no rates — callers must not assume divine.

Uniques: no PoE2 unique-price endpoint exists on poe.ninja (UniqueWeapon/Armour/Accessory return
empty, stash/item overview 404) — unique prices are trade-only.
"""

from __future__ import annotations

from email.utils import parsedate_to_datetime

from poe2mcp import http

SOURCE = "poe-ninja"
BASE = "https://poe.ninja/poe2/api"

# type -> human label. Only categories that returned data on 2026-12-08; the names are
# poe.ninja's, which do not always match the in-game ones (Ritual = Omens, Breach = Catalysts).
TYPES: dict[str, str] = {
    "Currency": "Currency",
    "Fragments": "Fragments",
    "Runes": "Runes",
    "Essences": "Essences",
    "SoulCores": "Soul Cores & Talismans",
    "Ritual": "Omens (Ritual)",
    "Breach": "Catalysts (Breach)",
    "Delirium": "Distilled Emotions / Liquids (Delirium)",
    "Abyss": "Abyssal Bones (Abyss)",
    "Expedition": "Expedition (Flux, logbooks)",
    "Idols": "Idols",
    "Verisium": "Verisium / Alloys",
    "UncutGems": "Uncut Gems",
    "LineageSupportGems": "Lineage Support Gems",
}


def fetched_at(res: http.HttpResult) -> str | None:
    """Server time of the response (survives the HTTP cache, unlike 'now')."""
    date = res.headers.get("date")
    if not date:
        return None
    try:
        return parsedate_to_datetime(date).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return None


async def leagues() -> list[dict]:
    """[{name, hardcore, private}] in poe.ninja order (newest league first)."""
    try:
        res = await http.client().get(SOURCE, f"{BASE}/data/index-state")
        out = [{"name": lg["name"], "hardcore": bool(lg.get("hardcore")),
                "private": bool(lg.get("isPrivate"))}
               for lg in res.json().get("economyLeagues", [])]
        if out:
            return out
    except (http.HttpError, ValueError, KeyError, TypeError):
        pass
    res = await http.client().get(SOURCE, f"{BASE}/economy/leagues")
    return [{"name": lg["id"], "hardcore": _looks_hardcore(lg["id"]), "private": "(PL" in lg["id"]}
            for lg in res.json()]


def _looks_hardcore(name: str) -> bool:
    low = name.lower()
    return low.startswith("hc ") or "hardcore" in low


def pick_challenge_league(items: list[dict]) -> str | None:
    """First softcore, public, non-Standard, non-SSF trade league in poe.ninja order."""
    for lg in items:
        name = lg["name"]
        low = name.lower()
        if lg.get("hardcore") or lg.get("private") or _looks_hardcore(name):
            continue
        if low in ("standard", "solo self-found") or "ssf" in low.split() or "ruthless" in low:
            continue
        return name
    return None


async def overview(league: str, type_: str) -> tuple[dict, str | None]:
    res = await http.client().get(SOURCE, f"{BASE}/economy/exchange/current/overview",
                                  params={"league": league, "type": type_})
    return res.json(), fetched_at(res)


async def details(league: str, type_: str, details_id: str) -> tuple[dict, str | None]:
    res = await http.client().get(SOURCE, f"{BASE}/economy/exchange/current/details",
                                  params={"league": league, "type": type_, "id": details_id})
    return res.json(), fetched_at(res)
