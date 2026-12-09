"""Price API used by tools and by the crafting engine.

    await current_league()                  -> "Forbidden Rites" (user override or auto)
    await overview("Currency")              -> [PriceEntry]
    await price_of("Divine Orb")            -> {name, divine, chaos, exalted, volume, change_7d,
                                                source, fetched_at, ...} | None
    await convert(10, "chaos", "exalted")   -> {result, rate, ...}

Network goes through poe2mcp.http (poe.ninja TTL 20 min in the SQLite cache). Parsed overviews
are additionally memoised in-process for a few minutes, because the crafting engine prices many
currencies per plan and re-parsing the cached JSON every time is wasted work.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import httpx

from poe2mcp import http
from poe2mcp.prices import exchange, match, ninja, settings

LEAGUE_KEY = "prices.league"
# One category failing (HTTP status or transport error) must not hide the others.
_FETCH_ERRORS = (http.HttpError, httpx.HTTPError)
_MEMO_TTL_S = 300.0
_MEMO: dict[tuple[str, str], tuple[float, list[PriceEntry]]] = {}

# Words in a query that point to a poe.ninja category; searched before the rest.
_HINTS = {
    "omen": "Ritual", "catalyst": "Breach", "rune": "Runes", "essence": "Essences",
    "soul": "SoulCores", "talisman": "SoulCores", "liquid": "Delirium", "uncut": "UncutGems",
    "idol": "Idols", "flux": "Expedition", "logbook": "Expedition", "alloy": "Verisium",
    "ore": "Verisium", "verisium": "Verisium", "splinter": "Fragments", "fragment": "Fragments",
    "jawbone": "Abyss", "rib": "Abyss", "collarbone": "Abyss", "cranium": "Abyss",
}


@dataclass(frozen=True)
class PriceEntry:
    name: str
    id: str
    details_id: str | None
    category: str            # poe.ninja overview type
    league: str
    primary: str             # unit of primary_value (divine for every populated category so far)
    primary_value: float
    rates: dict[str, float] = field(default_factory=dict)   # x per 1 primary
    volume_primary: float | None = None
    change_7d: float | None = None                          # percent, from sparkline.totalChange
    fetched_at: str | None = None
    art: str | None = None    # art file stem; usually equals the metadata basename (GGG CX)

    def value_in(self, currency: str) -> float | None:
        if currency == self.primary:
            return self.primary_value
        rate = self.rates.get(currency)
        return self.primary_value * rate if rate is not None else None

    def as_price(self) -> dict:
        return {
            "name": self.name,
            "divine": self.value_in("divine"),
            "chaos": self.value_in("chaos"),
            "exalted": self.value_in("exalted"),
            "volume": self.volume_primary,
            "volume_unit": self.primary,
            "change_7d": self.change_7d,
            "category": self.category,
            "league": self.league,
            "source": "poe.ninja",
            "fetched_at": self.fetched_at,
        }


def parse_overview(data: dict, league: str, category: str, fetched_at: str | None) -> list[PriceEntry]:
    core = data.get("core") or {}
    primary = core.get("primary") or "divine"
    rates = {k: float(v) for k, v in (core.get("rates") or {}).items() if v is not None}
    items = {it["id"]: it for it in data.get("items", []) if "id" in it}
    out = []
    for line in data.get("lines", []):
        it = items.get(line.get("id"))
        value = line.get("primaryValue")
        if not it or value is None:
            continue
        out.append(PriceEntry(
            name=it["name"], id=it["id"], details_id=it.get("detailsId"), category=category,
            league=league, primary=primary, primary_value=float(value), rates=rates,
            volume_primary=line.get("volumePrimaryValue"),
            change_7d=(line.get("sparkline") or {}).get("totalChange"),
            fetched_at=fetched_at,
            art=it["image"].rsplit("/", 1)[-1].removesuffix(".png") if it.get("image") else None,
        ))
    return out


async def leagues() -> list[dict]:
    return await ninja.leagues()


async def current_league() -> str:
    """User override from STATE_DB, else the current softcore challenge league on poe.ninja."""
    override = settings.get(LEAGUE_KEY)
    if override:
        return override
    leagues = await ninja.leagues()
    picked = ninja.pick_challenge_league(leagues)
    if picked:
        return picked
    # Between leagues (old one closed, new one not live yet) only permanent leagues exist.
    # Standard prices are better than none; every price result names its league.
    names = [lg.get("name") or lg.get("id") for lg in leagues]
    if "Standard" in names:
        return "Standard"
    raise LookupError("poe.ninja lists no softcore challenge league and no Standard")


def set_league(name: str | None) -> None:
    """Pin the league used for prices; None/"" returns to automatic selection."""
    settings.put(LEAGUE_KEY, name or None)


async def overview(category: str = "Currency", league: str | None = None) -> list[PriceEntry]:
    if category not in ninja.TYPES:
        raise ValueError(f"unknown category {category!r}; known: {', '.join(ninja.TYPES)}")
    league = league or await current_league()
    key = (league, category)
    hit = _MEMO.get(key)
    if hit and time.monotonic() - hit[0] < _MEMO_TTL_S:
        return hit[1]
    data, fetched = await ninja.overview(league, category)
    entries = parse_overview(data, league, category, fetched)
    _MEMO[key] = (time.monotonic(), entries)
    return entries


def _search_order(name: str) -> tuple[list[str], list[str]]:
    """(first pass, rest): hinted categories + Currency first, everything else after."""
    tokens = match.normalize(name).split()
    first = [_HINTS[t] for t in tokens if t in _HINTS]
    first = list(dict.fromkeys([*first, "Currency"]))
    rest = [t for t in ninja.TYPES if t not in first]
    return first, rest


async def find(name: str, league: str | None = None,
               category: str | None = None) -> tuple[PriceEntry, match.Match] | None:
    """Locate an item across poe.ninja categories (cheap ones first, stop at an exact hit).

    A league whose Currency overview is empty has no data at all (launch day before poe.ninja
    fills it, or a dead pinned league): None right away instead of walking all 14 categories,
    ~26 s at the poe.ninja budget (CR7-6). The empty overview is memoised like any other."""
    league = league or await current_league()
    if category:
        first, rest = [category], []
    else:
        first, rest = _search_order(name)
    pool: list[PriceEntry] = []
    errors = 0
    last_error: Exception | None = None
    for i, cat in enumerate(first + rest):
        try:
            entries = await overview(cat, league)
        except _FETCH_ERRORS as e:
            errors += 1
            last_error = e
            continue
        if cat == "Currency" and not entries and not category:
            return None
        pool.extend(entries)
        m = match.best_match(name, pool)
        if m and (m.confidence == "exact" or i == len(first) - 1):
            return m.item, m
    if errors == len(first) + len(rest):
        raise http.HttpError(0, "poe.ninja", f"every category request failed "
                             f"(last: {type(last_error).__name__}: {last_error})"[:300])
    m = match.best_match(name, pool)
    return (m.item, m) if m else None


async def price_of(name: str, league: str | None = None, category: str | None = None) -> dict | None:
    """Price of one item: {name, divine, chaos, exalted, volume, change_7d, source, fetched_at,
    match, alternatives, ...}, or None when poe.ninja does not list it (e.g. uniques)."""
    found = await find(name, league, category)
    if not found:
        return None
    entry, m = found
    out = entry.as_price()
    out["match"] = m.confidence
    if m.confidence != "exact":
        out["query"] = name
        out["alternatives"] = list(m.alternatives)
    return out


async def suggest(name: str, league: str | None = None, category: str | None = None,
                  limit: int = 5) -> list[str]:
    """Closest poe.ninja names for a query with no safe match. Uses the hinted categories plus
    whatever find() already loaded, so after a failed lookup it costs no extra requests."""
    league = league or await current_league()
    cats = [category] if category else _search_order(name)[0]
    pool: list[PriceEntry] = []
    for cat in cats:
        try:
            pool.extend(await overview(cat, league))
        except _FETCH_ERRORS:
            continue
    pool.extend(e for (lg, cat), (_, entries) in list(_MEMO.items())
                if lg == league and cat not in cats and not category for e in entries)
    return match.suggestions(name, pool, limit)


async def convert(amount: float, from_cur: str, to_cur: str, league: str | None = None) -> dict:
    """amount of `from_cur` expressed in `to_cur`. Into a reference currency (divine/exalted/
    chaos) the overview's own rate is used, so results agree with price_check; anything else
    goes through both items' divine values."""
    league = league or await current_league()
    if not await league_has_data(league):
        raise LookupError(f"poe.ninja has no price data for league {league!r} yet")
    a = await find(from_cur, league)
    b = await find(to_cur, league)
    # A near name is another item (e.g. "jewellers" -> Lesser Jeweller's Orb): never convert at it.
    missing = [n for n, f in ((from_cur, a), (to_cur, b)) if not f or f[1].confidence not in match.SAFE]
    if missing:
        raise LookupError(f"no poe.ninja price for: {', '.join(missing)}")
    (ea, _), (eb, _) = a, b
    rate = ea.value_in(eb.id)
    if rate is None:
        da, db_ = ea.value_in("divine"), eb.value_in("divine")
        if not da or not db_:
            raise LookupError(f"no divine value for {ea.name if not da else eb.name}")
        rate = da / db_
    return {"amount": amount, "from": ea.name, "to": eb.name, "result": amount * rate,
            "rate": rate, "league": league, "source": "poe.ninja",
            "fetched_at": ea.fetched_at or eb.fetched_at}


async def league_has_data(league: str) -> bool:
    """False when poe.ninja's Currency overview for the league is empty (a league listed on
    launch day before it has data, or a dead pinned league)."""
    try:
        return bool(await overview("Currency", league))
    except _FETCH_ERRORS:
        return True         # unknown: do not blame the league for a network problem


async def history(name: str, league: str | None = None, days: int = 14,
                  cx_hours: int = 0) -> dict | None:
    """Daily price history from poe.ninja details: {name, pairs: {currency: [{date, rate,
    volume}]}} oldest -> newest, last `days` days. `rate` = price of the item in that currency.
    cx_hours > 0 adds hourly item->divine rates from GGG's currency exchange (`ggg_hourly`).
    A match that is not exact/partial is another item: {found: False, candidates} instead."""
    league = league or await current_league()
    found = await find(name, league)
    if not found:
        return None
    entry, m = found
    if m.confidence not in match.SAFE:
        return {"found": False, "query": name, "league": league, "match": m.confidence,
                "candidates": [entry.name, *m.alternatives][:5], "source": "poe.ninja"}
    out = {"name": entry.name, "league": league, "category": entry.category,
           "match": m.confidence, "source": "poe.ninja"}
    if entry.details_id:
        data, fetched = await ninja.details(league, entry.category, entry.details_id)
        pairs = {}
        for pair in data.get("pairs", []):
            points = sorted(pair.get("history", []), key=lambda p: p.get("timestamp", ""))[-days:]
            pairs[pair["id"]] = [{"date": p.get("timestamp", "")[:10], "rate": p.get("rate"),
                                  "volume": p.get("volumePrimaryValue")} for p in points]
        out.update(pairs=pairs, fetched_at=fetched)
    if cx_hours > 0:
        # R3-A: price_history("Divine Orb", ggg_hours=6) returned no GGG block and no reason
        # (divine was skipped as its own quote currency). Divine is quoted in exalted instead.
        meta = exchange.metadata_id(entry.name)
        # A12-2: poe.ninja shares one art stem across tiers (Exalted / Greater / Perfect Exalted
        # Orb are all "CurrencyAddModToRare"), so the art name may only be used when it is unique.
        shared_art = entry.art and sum(
            1 for e in await overview(entry.category, league) if e.art == entry.art) > 1
        if entry.id == "divine":
            rows = await exchange.hourly(league, exchange.METADATA["divine"],
                                         exchange.METADATA["exalted"], hours=cx_hours)
            note = "GGG currency exchange, exalted per 1 divine"
        elif meta:
            rows = await exchange.hourly(league, meta, exchange.METADATA["divine"], hours=cx_hours)
            note = f"GGG currency exchange, divine per 1 item; item = {meta} (game data)"
        elif entry.art and not shared_art:
            rows = await exchange.hourly(league, entry.art, exchange.METADATA["divine"],
                                         hours=cx_hours)
            note = "GGG currency exchange, divine per 1 item; item resolved by art name (heuristic)"
        else:
            rows = []
            note = ("GGG currency exchange: no metadata id for this item (not in game data, and "
                    "poe.ninja's art name is " + ("shared by several tiers" if shared_art
                                                  else "missing") + "); not looked up")
        note += " (avg = volume-weighted, low/high = extreme ratios of the hour)"
        if not rows and (meta or entry.id == "divine" or (entry.art and not shared_art)):
            note += (f"; no data for the last {cx_hours} finished hour(s): not published yet, "
                     "or no trades of this item in this league")
        out["ggg_hourly"] = rows
        out["ggg_hourly_note"] = note
    return out


def clear_memo() -> None:
    _MEMO.clear()
