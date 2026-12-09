"""Account data through the legacy /character-window/* endpoints with the user's POESESSID.

Not verified for PoE2 with a real session (only "403 without cookie" is). Requests are sent only
from explicit tool calls, are never cached (http.py skips the cache for cookie requests) and use
the "character-window" budget of the ggg-site source.

PoB compatibility: PoB-PoE2 `loadBuildFromJSON(characterJSON)` (HeadlessWrapper.lua) expects the
*official API* character object (GET api.pathofexile.com/character/poe2/{name} -> .character):

    {name, class, level, league,
     equipment: [item...],  jewels: [item...],  skills: [gem item with socketedItems...],
     passives: {hashes, specialisations: {set1:[...], set2:[...]}, jewel_data, skill_overrides,
                alternate_ascendancy, mastery_effects, quest_stats}}

character-window splits this over get-items ({items, character}) and get-passive-skills
({hashes, items=jewels, jewel_data, ...}). Item JSON is the same GGG format in both, so
`get_character` re-assembles the official shape and fills the keys PoB iterates unconditionally
(specialisations, skill_overrides, quest_stats) with empty values when absent.
"""

from __future__ import annotations

import re

from poe2mcp import config, http
from poe2mcp.account import session
from poe2mcp.prices import settings

SOURCE = "ggg-site"
POLICY = "character-window"
BASE = "https://www.pathofexile.com/character-window"
ACCOUNT_KEY = "account.name"

# inventoryId values that are bags, not equipped gear.
_NOT_EQUIPPED = {"MainInventory", "ExpandedMainInventory", "Cursor", "Map", "PassiveJewels"}


class AccountError(RuntimeError):
    """Readable, secret-free error for tools."""


class NotLoggedIn(AccountError):
    pass


class AuthError(AccountError):
    """GGG rejected the session (expired/invalid POESESSID or private profile)."""


def account_name() -> str | None:
    """Account name ("Name#1234") from settings — needed by some endpoints, not secret."""
    return settings.get(ACCOUNT_KEY)


def set_account_name(name: str | None) -> None:
    settings.put(ACCOUNT_KEY, (name or "").strip() or None)


async def _get(endpoint: str, params: dict) -> object:
    sid = session.get_poesessid()
    if not sid:
        raise NotLoggedIn("not logged in: ask the user to run `uv run python -m poe2mcp.cli login` "
                          "in a terminal (hidden input); never ask for the cookie in chat — "
                          "see account_status.how_to_login")
    # http.py never stores Set-Cookie and never caches credentialed requests.
    res = await http.client().get(
        SOURCE, f"{BASE}/{endpoint}", policy=POLICY, params=params,
        cookies={"POESESSID": sid}, cache_ttl=0, raise_for_status=False,
    )
    if res.status in (401, 403):
        raise AuthError(f"{endpoint}: HTTP {res.status} — POESESSID expired/invalid or the "
                           "profile/characters tab is private")
    if res.status == 404:
        raise AccountError(f"{endpoint}: not found (wrong character or account name?)")
    if res.status == 429:
        raise AccountError(f"{endpoint}: rate limited by GGG, retry after "
                           f"{res.headers.get('retry-after', '?')} s")
    if res.status >= 400:
        raise AccountError(f"{endpoint}: HTTP {res.status}")
    try:
        data = res.json()
    except ValueError:
        raise AuthError(f"{endpoint}: response is not JSON (login page? session expired?)") from None
    if data is False:
        raise AccountError(f"{endpoint}: GGG returned false (private or no access)")
    return data


def _with_account(params: dict) -> dict:
    name = account_name()
    return {**params, "accountName": name} if name else params


async def list_characters() -> list[dict]:
    """[{name, class, level, league}] of the session's account, PoE2 realm."""
    data = await _get("get-characters", _with_account({"realm": config.REALM}))
    chars = data.get("characters", []) if isinstance(data, dict) else data
    if isinstance(data, dict) and data.get("accountName") and not account_name():
        set_account_name(data["accountName"])
    out = []
    for c in chars or []:
        if c.get("accountName") and not account_name():
            set_account_name(c["accountName"])
        out.append({"name": c.get("name"), "class": c.get("class"), "level": c.get("level"),
                    "league": c.get("league"), "realm": c.get("realm")})
    return out


def to_pob_character(items_json: dict, passives_json: dict) -> dict:
    """Merge character-window get-items + get-passive-skills into the official-API character
    object PoB-PoE2's loadBuildFromJSON consumes."""
    char = dict(items_json.get("character") or {})
    items = items_json.get("items") or []
    passives = passives_json or {}
    return {
        "name": char.get("name"),
        "class": char.get("class"),
        "level": char.get("level"),
        "league": char.get("league"),
        "equipment": [it for it in items if it.get("inventoryId") not in _NOT_EQUIPPED],
        "jewels": passives.get("items") or [],
        "skills": items_json.get("skills") or char.get("skills") or [],
        "passives": {
            "hashes": passives.get("hashes") or [],
            "specialisations": passives.get("specialisations") or {},
            "jewel_data": passives.get("jewel_data") or {},
            "skill_overrides": passives.get("skill_overrides") or {},
            "alternate_ascendancy": passives.get("alternate_ascendancy") or 0,
            "mastery_effects": passives.get("mastery_effects") or {},
            "quest_stats": passives.get("quest_stats") or [],
        },
    }


async def get_character(name: str) -> dict:
    """{items: raw get-items, passives: raw get-passive-skills, pob_character: merged object for
    PoB loadBuildFromJSON}. Two requests (character-window budget: 1 per 5 s)."""
    params = _with_account({"character": name, "realm": config.REALM})
    items = await _get("get-items", params)
    passives = await _get("get-passive-skills", params)
    if not isinstance(items, dict) or not isinstance(passives, dict):
        raise AccountError("unexpected character-window response shape")
    return {"items": items, "passives": passives, "pob_character": to_pob_character(items, passives)}


async def get_stash_tab(league: str, index: int = 0) -> dict:
    """Raw stash tab `index` of `league` plus the tab list (tabs=1). Needs the account name."""
    if not account_name():
        raise AccountError("stash needs the account name (Name#1234): pass account_name to account_login")
    return await _get("get-stash-items", _with_account(
        {"league": league, "realm": config.REALM, "tabs": 1, "tabIndex": index}))


# -- compact views for tools ---------------------------------------------------------------
# Mirrors PoB's ImportTab rarityMap (11-14 are the PoE2 normal/magic/rare/unique frames).
_RARITY = {0: "normal", 1: "magic", 2: "rare", 3: "unique", 4: "gem", 5: "currency",
           9: "relic", 10: "relic", 11: "normal", 12: "magic", 13: "rare", 14: "unique"}
_MARKUP = re.compile(r"<<[^>]*>>")


def item_brief(item: dict, detail: bool = False) -> dict:
    name = _MARKUP.sub("", item.get("name") or "").strip()
    base = _MARKUP.sub("", item.get("typeLine") or item.get("baseType") or "").strip()
    out = {"slot": item.get("inventoryId"), "name": f"{name}, {base}" if name else base,
           "rarity": _RARITY.get(item.get("frameType"), item.get("frameType")),
           "ilvl": item.get("ilvl")}
    if item.get("corrupted"):
        out["corrupted"] = True
    if detail:
        mods = []
        for key in ("enchantMods", "implicitMods", "runeMods", "fracturedMods", "explicitMods",
                    "desecratedMods", "craftedMods"):
            mods.extend(item.get(key) or [])
        out["mods"] = [m[:120] for m in mods][:12]
        if item.get("socketedItems"):
            out["socketed"] = [_MARKUP.sub("", s.get("typeLine") or "") for s in item["socketedItems"]]
    return out


def character_summary(char: dict, detail: bool = False) -> dict:
    pob = char["pob_character"]
    out = {
        "name": pob["name"], "class": pob["class"], "level": pob["level"], "league": pob["league"],
        "equipment": [item_brief(it, detail) for it in pob["equipment"]],
        "skills": [_MARKUP.sub("", s.get("typeLine") or s.get("baseType") or "")
                   for s in pob["skills"]][:20],
        "passives_allocated": len(pob["passives"]["hashes"]),
        "jewels": len(pob["jewels"]),
    }
    # A12-4: the character-window shape is not verified for PoE2; say so instead of presenting
    # "no skills" or a PoE1 character as fact.
    warnings = []
    if not pob["skills"]:
        warnings.append("no skills in the response: PoE2 gems may live elsewhere in this endpoint "
                        "(not verified for PoE2) — do not conclude the character has no skills")
    realm = (char.get("items", {}).get("character") or {}).get("realm")
    if realm and realm != config.REALM:
        warnings.append(f"character realm is {realm!r}, not {config.REALM!r}")
    if warnings:
        out["warnings"] = warnings
    return out
