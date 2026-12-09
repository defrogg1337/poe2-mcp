"""GGG public currency-exchange dumps (web.poecdn.com, no auth; verified 2026-12-08).

    GET https://web.poecdn.com/api/currency-exchange/poe2/{hour_id}
    -> {"next_change_id": hour_id + 3600, "markets": [...]}

`hour_id` is the unix time of an hour start. Each dump covers one finished hour for every
league; the current hour is 404 until it ends, and without an id the API returns the very first
(empty) hour of Dec 2024. One market = one traded pair, items named by metadata path:

    {"league": "Runes of Aldur",
     "market_id": "<A>|<B>", "market_pair": [A, B],
     "volume_traded": {A: 56, B: 31179},          units of each side that changed hands
     "lowest_stock" / "highest_stock": {A, B},     order-book depth seen during the hour
     "lowest_ratio" / "highest_ratio": {A: 1, B: 619}}  extreme A:B exchange ratios

Finished hours never change, so they are cached for a week. A dump is ~1 MB and the source
allows one request per 5 s — fetch only a few hours, only on request.
"""

from __future__ import annotations

import sqlite3
import time

from poe2mcp import config, http

SOURCE = "ggg-api"
URL = "https://web.poecdn.com/api/currency-exchange/poe2"
_FINISHED_HOUR_TTL_S = 7 * 86400

# Metadata paths of the reference currencies (checked against poe.ninja rates on 2026-12-08:
# divine:exalted 430..619 vs ninja 534, divine:chaos 4..6 vs ninja 5.1).
METADATA = {
    "divine": "Metadata/Items/Currency/CurrencyModValues",
    "exalted": "Metadata/Items/Currency/CurrencyAddModToRare",
    "chaos": "Metadata/Items/Currency/CurrencyRerollRare",
}


# Keyed on game.db's (path, mtime): data_refresh replaces the file and old answers (or "no
# game data" before the first refresh) must not outlive it (CR7-3).
_META_CACHE: dict[tuple[str, float, str], str | None] = {}


def reset_cache() -> None:
    """Forget cached metadata ids (they also follow game.db's mtime)."""
    _META_CACHE.clear()


def metadata_id(name: str) -> str | None:
    """Metadata path (the CX market id) of an item by its exact English name, from game.db
    (base item ids are metadata paths: "Perfect Exalted Orb" -> ...CurrencyAddModToRare3).
    Read-only; None when game data is not installed or has no item of that name."""
    path = config.GAME_DB
    try:
        mtime = path.stat().st_mtime if path.exists() else None
    except OSError:
        mtime = None
    if mtime is None:
        return None                 # not cached: game data may be installed later
    key = (str(path), mtime, name.lower())
    if key in _META_CACHE:
        return _META_CACHE[key]
    if _META_CACHE and next(iter(_META_CACHE))[:2] != key[:2]:
        _META_CACHE.clear()         # another game.db version
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT id FROM base_items WHERE name = ? COLLATE NOCASE AND id LIKE 'Metadata/%'"
                " ORDER BY (release_state = 'released') DESC, id LIMIT 1", (name,)).fetchone()
        finally:
            conn.close()
        meta = row[0] if row else None
    except sqlite3.Error:
        meta = None
    _META_CACHE[key] = meta
    return meta


def latest_hour_id(now: float | None = None) -> int:
    """Start of the last *finished* hour."""
    now = time.time() if now is None else now
    return int(now) // 3600 * 3600 - 3600


async def fetch_hour(hour_id: int) -> dict | None:
    """One hourly dump, or None if GGG has not published it yet."""
    res = await http.client().get(SOURCE, f"{URL}/{hour_id}", cache_ttl=_FINISHED_HOUR_TTL_S,
                                  raise_for_status=False)
    if res.status == 404:
        return None
    if res.status >= 400:
        raise http.HttpError(res.status, res.url, res.text)
    return res.json()


def pair_summary(markets: list[dict], league: str, base: str, quote: str) -> dict | None:
    """How many `quote` one `base` bought in this dump: volume-weighted average and the hour's
    extreme ratios. `base`/`quote` are metadata paths. None if the pair did not trade."""
    for m in markets:
        if m.get("league") != league or set(m.get("market_pair", ())) != {base, quote}:
            continue
        vol = m.get("volume_traded") or {}
        if not vol.get(base) or not vol.get(quote):
            return None
        ratios = []
        for key in ("lowest_ratio", "highest_ratio"):
            r = m.get(key) or {}
            if r.get(base) and r.get(quote):
                ratios.append(r[quote] / r[base])
        return {"avg": vol[quote] / vol[base],
                "low": min(ratios) if ratios else None, "high": max(ratios) if ratios else None,
                "volume_base": vol[base], "volume_quote": vol[quote]}
    return None


def find_metadata(markets: list[dict], league: str, basename: str) -> str | None:
    """Metadata path in this dump whose last segment is `basename` (e.g. the art file stem
    poe.ninja exposes). Heuristic — art and metadata names coincide mostly for currency."""
    for m in markets:
        if m.get("league") != league:
            continue
        for path in m.get("market_pair", ()):
            if path.rsplit("/", 1)[-1] == basename:
                return path
    return None


async def hourly(league: str, base: str, quote: str, hours: int = 3,
                 now: float | None = None) -> list[dict]:
    """Last `hours` finished hours of base->quote, oldest first; hours without trades skipped.
    `base`/`quote` are metadata paths, or bare basenames resolved per dump (find_metadata)."""
    out = []
    last = latest_hour_id(now)
    for hour_id in range(last - (hours - 1) * 3600, last + 1, 3600):
        dump = await fetch_hour(hour_id)
        if not dump:
            continue
        markets = dump.get("markets", [])
        b = base if "/" in base else find_metadata(markets, league, base)
        q = quote if "/" in quote else find_metadata(markets, league, quote)
        summary = pair_summary(markets, league, b, q) if b and q else None
        if summary:
            out.append({"hour": time.strftime("%Y-%m-%dT%H:00Z", time.gmtime(hour_id)), **summary})
    return out
