"""MCP tools for the PoE2 trade site: leagues, item search, price check, currency exchange.

Every call is a bounded burst on explicit user request: trade_search = 1 search +
ceil(limit/10) fetches; price_check_item = max_searches (default 2, at most 3) searches (a fixed
relaxation ladder, only while fewer than 5 listings match) + ceil(limit/10) fetches;
trade_find_value = at most 3 searches + 1 fetch each; trade_exchange_rate = 1 exchange request, 2 when the first direction
has no credible offer. Each result reports the requests it spent and what is left in every
rate-limit window (one line; the full form with verbose=True). Arguments (league, category,
currency, stats, groups) are checked locally first, so a typo never costs a search.

Trade-site prices are screened before they become an answer (poe2mcp.trade.robust): item
estimates drop duplicate/stale/outlier listings, exchange offers outside x0.5-x2 of poe.ninja
are bait or overpriced. Scenario R2-E showed both raw forms mislead by 100x.
"""

from __future__ import annotations

from statistics import median

import httpx

from poe2mcp.http import CircuitOpen, HttpError, SourceDisabled
from poe2mcp.items import parse_item
from poe2mcp.prices import api as prices_api
from poe2mcp.prices import sources as rate_sources
from poe2mcp.trade import client as tc
from poe2mcp.trade import robust
from poe2mcp.trade import value as tv
from poe2mcp.trade.categories import category_for_item_class
from poe2mcp.trade.listings import item_text_from_trade, listing_price, listing_summary, price_summary
from poe2mcp.trade.query import (DEFAULT_FACTOR, MAX_ATTEMPTS, MIN_RESULTS, Sort, build_query,
                                 price_check_plan, resolve_groups, resolve_stats, similar_query)

MAX_LIMIT = 20
TEXT_TOP = 3        # price_check_item: listings that carry item_text by default
VALUE_TOP = 5       # trade_find_value: ranked listings returned
POB_TOP = 5         # trade_find_value: listings checked with PoB when build_id is given
_NET_ERRORS = (HttpError, CircuitOpen, SourceDisabled, httpx.HTTPError, OSError)


def _budget(before: dict, verbose: bool):
    return tc.budget(before) if verbose else tc.budget_line(before)


def _error(e: Exception, before: dict, verbose: bool = False) -> dict:
    if isinstance(e, tc.TradeError):
        out = {"error": e.message, "http_status": e.status}
        if e.hint:
            out["hint"] = e.hint
    else:
        out = {"error": str(e)}
    out["budget"] = _budget(before, verbose)
    return out


def _compact_filters(used: list[dict]) -> list[dict]:
    """Filters without null bounds and with alternatives as bare stat ids (their text repeats
    the filter's own): ~450 chars less on a 3-stat search."""
    out = []
    for f in used:
        g = {k: v for k, v in f.items() if v is not None and k != "alternatives"}
        if f.get("alternatives"):
            g["alternatives"] = [a.split(" | ", 1)[0] for a in f["alternatives"]]
        out.append(g)
    return out


def _no_mods(item, idx, before: dict, verbose: bool) -> dict | None:
    """Refuse a similar-item search when a magic/rare/unique item text yielded no modifier the
    trade site knows: the query would be the base type alone (R2-A: PoB text -> 334 random
    Vaal Gloves, one search wasted). Returns the error result, or None when searchable."""
    if item.rarity not in ("Magic", "Rare", "Unique") or item.unidentified:
        return None
    if any(m is not None for m in idx.match_item(item)):
        return None
    return {"error": "no modifiers recognised in item_text; a search would match the base type "
                     "only, so none was sent",
            "item": {"name": item.name, "base": item.base_type, "rarity": item.rarity},
            "warnings": item.warnings or None,
            "unparsed_lines": item.other_text[:8] or None,
            "hint": "Pass the in-game Ctrl+C text or PoB item text (build_items with_text=True) "
                    "unchanged, or search with stats=[...] instead.",
            "budget": _budget(before, verbose)}


async def _listings(sr: tc.SearchResult, limit: int, text_for: int) -> tuple[dict, list[dict]]:
    """Fetch and summarise the first ``limit`` hits; the first ``text_for`` get item_text.
    Returns (result part, per-listing price facts for statistics)."""
    fetched = await tc.fetch(sr.result[:limit], sr.id) if sr.result and limit else []
    listings = [listing_summary(x, with_text=i < text_for) for i, x in enumerate(fetched)]
    prices = [listing_price(x) for x in fetched]
    return ({"league": sr.league, "total": sr.total, "inexact": sr.inexact or None, "url": sr.url,
             "price": price_summary(prices), "listings": listings}, prices)


async def _similar_with_relaxation(item, idx, league: str, factor: float, buyout_status: str,
                                   max_searches: int = MAX_ATTEMPTS, **query_kw):
    """Run the similar-item search, loosening it (see query.price_check_plan: instant buyout
    first, then every buyable listing, then factor/filters) while fewer than MIN_RESULTS
    listings match, at most ``max_searches`` searches. Returns (search result, filters used,
    attempts, steps left undone: [what the next search would loosen])."""
    _, first = similar_query(item, idx, factor=factor, **query_kw)
    attempts: list[dict] = []
    sr, used = None, first
    plan = price_check_plan(factor, len(first), buyout_status)
    left: list[str] = []
    for i, (status, f, n) in enumerate(plan):
        body, used = similar_query(item, idx, factor=f, max_stats=n, status=status, **query_kw)
        sr = await tc.search(body, league)
        attempts.append({"status": status, "factor": f, "filters": len(used), "total": sr.total})
        if sr.total >= MIN_RESULTS:
            break
        if i + 1 == len(plan):
            break
        attempts[-1]["next"] = _loosening(plan[i], plan[i + 1], used[-1]["text"])
        if len(attempts) >= max_searches:
            left = [attempts[-1]["next"]] + [_loosening(plan[j], plan[j + 1], None)
                                              for j in range(i + 1, len(plan) - 1)]
            break
    return sr, used, attempts, left


def _loosening(cur: tuple, nxt: tuple, last_filter: str | None) -> str:
    """What the next price-check step changes: (status, factor, max_stats) -> words."""
    if nxt[0] != cur[0]:
        return "all buyable listings"
    if nxt[2] == cur[2]:
        return "lower factor"
    return f"drop '{last_filter}'" if last_filter else "drop the least valuable filter"


def _parse(item_text: str, bases: list[str]):
    """Parse item text with game-data fill-ins (poe2mcp.items.parse_item): PoB text has no
    "Item Class:" line, and the class decides the category filter and "(Local)" stats (A13)."""
    return parse_item(item_text, bases)


async def _locality(item_type: str | None, cat: str | None) -> str | bool | None:
    """Which "(Local)" stats apply to a search by base without a category: the base's
    data/items group ("weapon" / "armour"; armour = its own defences only, CR4-2), False for
    other known bases, None when unknown (the category decides)."""
    if not item_type or cat:
        return None
    group = await tc.base_group(item_type)
    if group in ("weapon", "armour"):
        return group
    return False if group else None


def _full_matches(rows: list[dict], steps: list[dict]) -> dict:
    """The strict step's size and its cheapest listings with prices (R4-S05: 542 full matches
    existed, yet only relaxed 1-ex items were shown and 'buy the full item for X' had no X)."""
    strict = next((s for s in steps if s["step"] == "strict"), None)
    hits = sorted((r for r in rows if r["step"] == "strict"),
                  key=lambda r: (r.get("divine") is None, r.get("divine") or 0))
    return {"total": strict["total"] if strict else 0,
            "cheapest": [{"price": r["price"], "divine": r.get("divine"), "item": r["item"]}
                         for r in hits[:3]]}


def _sig(x: float) -> float:
    return float(f"{x:.4g}")


def _fmt(x: float) -> str:
    """4 significant digits as text, without a trailing ".0" ("4000 exalted", "0.0025 divine")."""
    v = _sig(x)
    return str(int(v)) if v.is_integer() else str(v)


async def _divine_rates(currencies: set[str], league: str) -> tuple[float, dict[str, float]] | None:
    """(exalted per divine, {currency: divine per unit}) from poe.ninja for the same league;
    None when unavailable. Currencies poe.ninja lacks are left out."""
    to_div: dict[str, float] = {}
    try:
        ex_per_div = (await prices_api.convert(1, "divine", "exalted", league))["rate"]
        for cur in currencies:
            if cur == "divine":
                to_div[cur] = 1.0
                continue
            try:
                to_div[cur] = (await prices_api.convert(1, cur, "divine", league))["rate"]
            except LookupError:
                continue
    except (LookupError, ValueError, *_NET_ERRORS):
        return None
    return ex_per_div, to_div


def _screened(listings: list[dict], prices: list[dict], values: list[float | None]) -> dict:
    """Screen listings (robust.screen_listings) and estimate from what is left. Marks every
    dropped listing with `excluded` = reason."""
    points = [{"value": v, "seller": p.get("seller"), "indexed": p.get("indexed")}
              for v, p in zip(values, prices)]
    scr = robust.screen_listings(points)
    for i, reason in scr["reasons"].items():
        listings[i]["excluded"] = reason
    kept = [float(values[i]) for i in scr["kept"]]
    if not kept:
        return {}
    est = robust.estimate(kept)
    if scr["excluded"]:
        est["excluded"] = scr["excluded"]
        est["rule"] = robust.SCREEN_RULE
    if scr["stale_kept"]:
        est["stale_kept"] = scr["stale_kept"]
        est["stale_note"] = (f"{scr['stale_kept']} comps are older than {robust.STALE_DAYS} days "
                             "(kept: too few fresh ones); old asks are often abandoned")
    return est


async def _estimate(listings: list[dict], prices: list[dict], league: str) -> tuple[dict, dict | None]:
    """Estimate in divine (every listing converted with poe.ninja rates of the same league, so
    3 listings at 15-50 ex and 2 at 1 div form one estimate), screened for duplicates, stale
    lots and outliers. Falls back to the most frequent currency when rates are unavailable.
    Adds divine/exalted to each converted listing. Returns (estimate, rates or None)."""
    curs = {p["currency"] for p in prices if p.get("currency") and p.get("amount") is not None}
    if not curs:
        return {}, None
    got = await _divine_rates(curs, league)
    if got:
        ex_per_div, to_div = got
        values: list[float | None] = []
        for x, p in zip(listings, prices):
            rate = to_div.get(p.get("currency"))
            if rate is None or p.get("amount") is None:
                values.append(None)
                continue
            div = float(p["amount"]) * rate
            x["divine"], x["exalted"] = _sig(div), _sig(div * ex_per_div)
            values.append(div)
        est = _screened(listings, prices, values)
        if est:
            for k in ("low", "low_quartile", "typical"):
                est[k] = _sig(est[k])
            est = {"currency": "divine", **est,
                   "low_exalted": _sig(est["low"] * ex_per_div),
                   "typical_exalted": _sig(est["typical"] * ex_per_div)}
            skipped = sum(1 for p, v in zip(prices, values) if p.get("currency") and v is None)
            if skipped:
                est["skipped_unconvertible"] = skipped
            rates = {"league": league, "source": "poe.ninja", "exalted_per_divine": _sig(ex_per_div),
                     "divine_per_unit": {c: _sig(r) for c, r in sorted(to_div.items())}}
            return est, rates
    # poe.ninja unreachable / no rates: the most frequent currency only.
    main = price_summary(prices).get("main_currency")
    if not main:
        return {}, None
    values = [float(p["amount"]) if p.get("currency") == main and p.get("amount") is not None
              else None for p in prices]
    est = _screened(listings, prices, values)
    if not est:
        return {}, None
    return {"currency": main, **est,
            "note": "listings in other currencies ignored (no conversion rates)"}, None


async def _divine_price_filter(min_price: float | None, max_price: float | None,
                               league: str) -> tuple[dict, str | None]:
    """Price bounds given in divine as search kwargs. The site's price "option" also restricts
    listings to that currency, so the bounds go out as exalted equivalents (all currencies)
    when a rate exists; otherwise divine-priced listings only, with a note."""
    if min_price is None and max_price is None:
        return {"currency": None}, None
    got = await _divine_rates({"divine"}, league)
    if not got:
        return ({"min_price": min_price, "max_price": max_price, "currency": "divine"},
                "no exalted/divine rate: only listings priced in divine were searched")
    ex = got[0]
    return ({"min_price": None if min_price is None else round(min_price * ex, 2),
             "max_price": None if max_price is None else round(max_price * ex, 2),
             "currency": None}, None)


def _price_filter_view(min_price: float | None, max_price: float | None,
                       only_cur: str | None) -> dict:
    """What the price bounds mean, stated in the result (R4-S07: the unit was implicit)."""
    if min_price is None and max_price is None:
        return {}
    out = {k: v for k, v in (("min", min_price), ("max", max_price)) if v is not None}
    if only_cur:
        out.update(unit=only_cur, note=f"only listings priced in {only_cur} were searched; "
                                       "cheaper listings in other currencies are hidden (omit "
                                       "currency to search every currency, bounds in divine)")
    else:
        out.update(unit="divine", all_currencies=True)     # sent as the exalted equivalent
    return out


async def _add_divine(listings: list[dict], prices: list[dict], league: str) -> dict | None:
    """Divine value of every listing in a convertible currency (poe.ninja, same league), so
    a 3-exalted and a 1-divine listing can be compared at a glance. Returns the rates used."""
    curs = {p["currency"] for p in prices if p.get("currency") and p.get("amount") is not None}
    got = await _divine_rates(curs, league) if curs else None
    if not got:
        return None
    ex_per_div, to_div = got
    for x, p in zip(listings, prices):
        rate = to_div.get(p.get("currency"))
        if rate is not None and p.get("amount") is not None:
            x["divine"] = _sig(float(p["amount"]) * rate)
    return {"exalted_per_divine": _sig(ex_per_div)}           # poe.ninja, same league


async def _value_rows(entries: list[tuple[str, dict]], wanted: list[dict], idx,
                      league: str) -> tuple[list[dict], str | None]:
    """Score every fetched listing (trade.value) and price it in divine (poe.ninja rates).
    Without rates, divine-priced listings still get a price (CR4: poe.ninja down priced
    nothing yet the output claimed 'per divine'); returns (rows, note on unpriced listings)."""
    prices = [listing_price(e) for _, e in entries]
    curs = {p["currency"] for p in prices if p.get("currency") and p.get("amount") is not None}
    got = await _divine_rates(curs, league) if curs else None
    to_div = got[1] if got else {"divine": 1.0}
    rows = []
    for (step, e), p in zip(entries, prices):
        totals, open_slots = tv.listing_stats(e, idx)
        sc = tv.score_listing(totals, wanted)
        summary = listing_summary(e, max_mods=6)
        row = {"price": summary["price"], "item": summary["item"], "step": step,
               "score": sc["score"], "have": sc["have"], "missing": sc["missing"],
               "missing_ids": sc["missing_ids"]}
        if sc["required_missing"]:
            row["required_missing"] = True
        rate = to_div.get(p.get("currency"))
        if rate is not None and p.get("amount"):
            div = float(p["amount"]) * rate
            row["divine"] = _sig(div)
            if sc["score"] > 0:
                row["score_per_divine"] = _sig(sc["score"] / max(div, 1e-4))
        if open_slots and (open_slots["prefix"] or open_slots["suffix"]):
            row["open"] = open_slots
        for k in ("instant_buyout", "offline", "stale", "corrupted"):
            if summary.get(k):
                row[k] = True
        row["mods"] = summary["mods"]
        row["_text"] = item_text_from_trade(e.get("item") or {})[0]
        rows.append(row)
    unpriced = sum(1 for r in rows if r.get("divine") is None)
    note = None
    if unpriced:
        note = (f"{unpriced} listing(s) could not be converted to divine"
                + ("" if got else " (poe.ninja rates unavailable: only divine-priced listings "
                                  "were converted)") + "; they rank after the priced ones")
    return rows, note


def _pob_metric(metric: str) -> str:
    """Canonical PoB summary key for pob_metric, checked before any search (CR4-5: 'DPS' or
    'fulldps' scored every listing 0 and the ranking was arbitrary, after 3 searches)."""
    try:
        from poe2mcp.pob.engine import SUMMARY_KEYS
    except ImportError:
        return metric               # PoB not installed: _pob_scores reports it
    aliases = {"dps": "FullDPS", "ehp": "TotalEHP", "es": "EnergyShield"}
    by_low = {k.lower(): k for k in SUMMARY_KEYS}
    low = metric.strip().lower()
    if low in by_low or low in aliases:
        return by_low.get(low) or aliases[low]
    raise ValueError(f"unknown pob_metric {metric!r}; use a PoB summary key such as FullDPS, "
                     "TotalEHP, Life, EnergyShield, FireResist, EffectiveMovementSpeedMod. "
                     "No search was spent.")


async def _pob_scores(rows: list[dict], build_id: str, slot: str,
                      metric: str) -> tuple[bool, str | None, str | None]:
    """Replace the stat score of the POB_TOP best-by-stats listings with the PoB delta of
    ``metric`` (build_what_if_item; the build is not changed) and drop the others, since the
    two scores are not comparable. Returns (PoB scores used, note, verdict): note when PoB is
    unavailable or the metric never moved (stat scores kept, CR4-5) or rows were cut to
    POB_TOP; verdict when every checked listing is a downgrade (R4-S07: losses were ranked
    'per divine')."""
    try:
        from poe2mcp.pob.engine import engine      # optional: PoB may not be installed
    except ImportError as e:
        return False, f"PoB unavailable ({e}); ranked by stat score", None
    rows.sort(key=lambda r: -(r.get("score_per_divine") or 0))
    results = []
    for r in rows[:POB_TOP]:
        try:
            results.append((r, await engine().what_if_item(build_id, slot, r["_text"])))
        except Exception as e:  # noqa: BLE001 — PoB errors must not lose the trade results
            return False, f"PoB what-if failed ({str(e)[:160]}); ranked by stat score", None
    deltas = [(r, (res.get("changes") or {}).get(metric)) for r, res in results]
    if all(not ((ch or {}).get("delta") or 0) for _, ch in deltas):
        return False, (f"PoB {metric} did not change for any of the {len(deltas)} checked "
                       "listings (this metric may not apply to the slot: try TotalEHP, Life or "
                       "a resistance for defensive gear); ranked by stat score instead"), None
    for r, ch in deltas:
        delta = (ch or {}).get("delta") or 0
        r["stat_score"], r["score"] = r["score"], _sig(delta)
        r["pob"] = {metric: ch}
        r.pop("score_per_divine", None)
        if delta > 0 and r.get("divine"):
            r["score_per_divine"] = _sig(delta / max(r["divine"], 1e-4))
        elif delta <= 0:
            r["downgrade"] = f"{metric} {_fmt(delta)}"
    note = (f"only the {POB_TOP} best listings by stat score per divine were checked with PoB"
            if len(rows) > POB_TOP else None)
    rows[:] = [r for r, _ in deltas]
    verdict = None
    if all(((ch or {}).get("delta") or 0) <= 0 for _, ch in deltas):
        best = max(((ch or {}).get("delta") or 0) for _, ch in deltas)
        verdict = (f"every checked listing is worse than your current {slot} by {metric} (best "
                   f"{_fmt(best)}): none is an upgrade. Ranked by least loss, cheapest first. "
                   "Keep the current item, or look for an item with an open affix to craft what "
                   "it lacks (see each row's missing stats).")
    return True, note, verdict


def register(mcp) -> None:
    @mcp.tool()
    async def trade_leagues(verbose: bool = False) -> dict:
        """PoE2 trade leagues and the default league of trade tools (cached 4 h)."""
        before = tc.request_counts()
        try:
            items = await tc.leagues()
        except (tc.TradeError, *_NET_ERRORS) as e:
            return _error(e, before, verbose)
        return {"leagues": [lg["id"] for lg in items], "default": tc.pick_default_league(items),
                "note": "Ended seasonal leagues can stay listed; a search there fails with "
                        "'Invalid query' (seen 2026-12-08 for Forbidden Rites / Runes of Aldur).",
                "source": "trade2 data/leagues", "budget": _budget(before, verbose)}

    @mcp.tool()
    async def trade_search(item_text: str | None = None, stats: list[dict] | None = None,
                           groups: list[dict] | None = None, category: str | None = None,
                           item_type: str | None = None, min_price: float | None = None,
                           max_price: float | None = None, currency: str | None = None,
                           sort: Sort = "price_asc", buyout: tc.Buyout = "any",
                           open_prefix: int | None = None, open_suffix: int | None = None,
                           league: str | None = None, limit: int = 10,
                           factor: float = DEFAULT_FACTOR, include_item_text: bool = False,
                           verbose: bool = False) -> dict:
        """Search the PoE2 trade site: asking-price summary and compact listings.
        item_text = similar items (key mods at value*factor), or stats (ALL required):
        [{"stat": "maximum Life" | "+#% to Cold Resistance" | "total Elemental Resistance" | id,
        "min": 80}]. groups: [{"type": "count", "min": 2, "stats": [fire/cold/lightning/chaos
        resistance, each "min": 30]}] = any 2 of 4 (finds far more and cheaper items than AND);
        type "weight" (stats with "weight", group "min" = weighted sum; needs login), "not", "if".
        Resists: "fire resistance"/"total Elemental Resistance" = pseudo totals incl. implicits
        and all-res mods (what buyers mean); "+#% to Fire Resistance" = that explicit mod only.
        open_suffix/open_prefix=1: has an empty slot — buy life+2 res and craft the 3rd res.
        buyout: instant (merchant, buy now at the listed price), any (+ in person), online.
        category: "ring", "armour.chest", "Body Armour"...; item_type: exact base.
        min_price/max_price are in DIVINE and match listings in every currency (sent as the
        exalted equivalent at poe.ninja rates; each listing shows its divine value). currency
        ("divine", "exalted", ...) instead restricts results to listings priced in that
        currency, bounds in that unit — it hides cheaper listings in other currencies.
        min_price skips 1-exalted fake asks only with buyout any/online (in-person bait); with
        instant buyout a 1-ex listing is real. price_desc + max_price = best within budget.
        trade_find_value ranks deals per divine.
        Cost: 1 search + ceil(limit/10) fetches (limit <= 20); 5 searches/10 s, do not loop."""
        before = tc.request_counts()
        limit = max(0, min(int(limit), MAX_LIMIT))
        cost = tc.estimate_cost(limit)
        try:
            # Every argument is checked locally (data/* is cached) before a search is spent.
            status = tc.BUYOUT_STATUS.get(buyout)
            if status is None:
                raise ValueError(f"buyout must be one of {tuple(tc.BUYOUT_STATUS)}")
            only_cur = await tc.price_currency(currency) if currency else None
            cat = await tc.category_option(category) if category else None
            lg = await tc.resolve_league(league)
            idx = await tc.stat_index()
            price_filter = _price_filter_view(min_price, max_price, only_cur)
            if only_cur or (min_price is None and max_price is None):
                price_kw = {"min_price": min_price, "max_price": max_price, "currency": only_cur}
                price_note = None
            else:
                # R4-S07: currency='divine' by default hid every listing priced in exalted —
                # in Standard ~1200x cheaper — with no warning.
                price_kw, price_note = await _divine_price_filter(min_price, max_price, lg)
            if price_note:
                price_filter.update(all_currencies=False, note=price_note)
            price_kw.update(status=status, sort=sort)
            extra: dict = {}
            if item_text:
                item = _parse(item_text, await tc.base_types())
                refused = _no_mods(item, idx, before, verbose)
                if refused:
                    return refused
                body, used = similar_query(item, idx, factor=factor, **price_kw)
                if cat:
                    body["query"].setdefault("filters", {}).setdefault(
                        "type_filters", {"filters": {}})["filters"]["category"] = {"option": cat}
                extra["item"] = {"name": item.name, "base": item.base_type, "rarity": item.rarity,
                                 "category": cat or category_for_item_class(item.item_class)}
                extra_groups, missing = resolve_groups(groups or [], idx,
                                                       category=extra["item"]["category"])
                if missing:
                    # CR4: unresolved group stats were dropped and the search sent anyway
                    return {"error": "could not match some group stats to trade stat ids",
                            "unresolved": missing, "budget": _budget(before, verbose)}
                if extra_groups or open_prefix or open_suffix:
                    plus = build_query(groups=extra_groups, open_prefix=open_prefix,
                                       open_suffix=open_suffix)["query"].get("stats", [])
                    body["query"].setdefault("stats", []).extend(plus)
                    used = used + [f for g in extra_groups for f in g["filters"]]
            elif stats or groups or category or item_type:
                # weapon/armour base without a category: still prefer "(Local)" stats
                local = await _locality(item_type, cat)
                used, unresolved = resolve_stats(stats or [], idx, category=cat, local=local)
                res_groups, missing = resolve_groups(groups or [], idx, category=cat, local=local)
                unresolved += missing
                if unresolved:
                    return {"error": "could not match some stats to trade stat ids",
                            "unresolved": unresolved, "budget": _budget(before, verbose)}
                body = build_query(stats=used, groups=res_groups, category=cat, type_=item_type,
                                   open_prefix=open_prefix, open_suffix=open_suffix, **price_kw)
                for g in res_groups:
                    used = used + [dict(f, group=g["type"]) for f in g["filters"]]
                if res_groups:
                    extra["groups"] = [{"type": g["type"], "min": g["min"], "max": g["max"],
                                        "stats": len(g["filters"])} for g in res_groups]
            else:
                return {"error": "give item_text, or stats / groups / category / item_type"}
            weighted = any(g.get("type") == "weight" for g in body["query"].get("stats", []))
            if weighted and not tc.has_session():
                raise ValueError("weight groups need a logged-in session (anonymous searches get "
                                 "'Query is too complex', checked 2026-12-08); use a count group "
                                 "or log in with the CLI. No search was spent.")
            out, prices = await _listings(await tc.search(body, lg, auth=weighted), limit,
                                          text_for=limit if include_item_text else 0)
        except (tc.TradeError, *_NET_ERRORS) as e:
            return _error(e, before, verbose)
        except ValueError as e:
            return {"error": str(e), "budget": _budget(before, verbose)}
        out.update(extra)
        out["filters"] = used if verbose else _compact_filters(used)
        out["sort"] = sort
        out["buyout"] = buyout
        if price_filter:
            out["price_filter"] = price_filter
        rates = await _add_divine(out["listings"], prices, lg)
        if rates:
            out["rates"] = rates
        if out["total"] < MIN_RESULTS:
            out["advice"] = ("Few matches. Loosen the filters: lower min values / factor, drop "
                             "the least important stat, or widen the price range"
                             + ("; price_check_item does this automatically." if item_text else "."))
        if verbose:
            out["cost_estimate"] = cost
        out["source"] = "pathofexile.com trade2 (asking prices, not sales)"
        out["budget"] = _budget(before, verbose)
        return out

    @mcp.tool()
    async def price_check_item(item_text: str, league: str | None = None,
                               factor: float = DEFAULT_FACTOR, limit: int = 10,
                               buyout: tc.Buyout = "instant", max_searches: int = 2,
                               include_item_text: bool = False, verbose: bool = False) -> dict:
        """Estimate a copied item's worth from comparable trade listings (divine/exalted).
        Key mods at value*factor; resistances as one total incl. implicits. Instant-buyout
        listings first (real, clickable prices), then all buyable ones, then looser filters while
        < 5 hits; outliers, stale and repeat listings excluded. buyout: instant | any | online.
        max_searches (1-3, default 2): searches this call may spend loosening the query; when
        it stops early, `more` says what another search would loosen. Pricing several items:
        keep 1-2 per item (15 searches/60 s lock the trade site).
        Cost: max_searches searches + ceil(limit/10) fetches. Asking prices overstate sales."""
        before = tc.request_counts()
        limit = max(1, min(int(limit), MAX_LIMIT))
        max_searches = max(1, min(int(max_searches), MAX_ATTEMPTS))
        try:
            status = tc.BUYOUT_STATUS.get(buyout)
            if status is None:
                raise ValueError(f"buyout must be one of {tuple(tc.BUYOUT_STATUS)}")
            lg = await tc.resolve_league(league)
            idx = await tc.stat_index()
            item = _parse(item_text, await tc.base_types())
            refused = _no_mods(item, idx, before, verbose)
            if refused:
                return refused
            sr, used, attempts, left = await _similar_with_relaxation(
                item, idx, lg, factor, status, max_searches=max_searches, currency=None)
            out, prices = await _listings(sr, limit, text_for=limit if include_item_text else TEXT_TOP)
        except (tc.TradeError, *_NET_ERRORS) as e:
            return _error(e, before, verbose)
        except ValueError as e:
            return {"error": str(e), "budget": _budget(before, verbose)}
        estimate, rates = await _estimate(out["listings"], prices, lg)
        if rates:
            out["rates"] = rates
        weak = out["total"] < MIN_RESULTS or not estimate or estimate["based_on"] < 3
        relaxed = len(attempts) > 1
        out.update({
            "item": {"name": item.name, "base": item.base_type, "rarity": item.rarity,
                     "category": category_for_item_class(item.item_class)},
            "filters": used if verbose else _compact_filters(used),
            "attempts": attempts,
            "query_used": f"attempt {len(attempts)} (max {max_searches}): "
                          f"{attempts[-1]['status']}, factor {attempts[-1]['factor']}, "
                          f"{attempts[-1]['filters']} filters",
            "estimate": estimate or None,
            "confidence": "low" if weak else ("medium (search was loosened)" if relaxed else "medium"),
            "advice": None if out["total"] or left else
                      "No comparable listings even after loosening. The item may be rare enough "
                      "to need a manual search (trade_search with your own stats) or the league "
                      "may have no market for it.",
            "source": "pathofexile.com trade2 (asking prices, not sales)",
            "budget": _budget(before, verbose),
        })
        if left:
            out["more"] = {"searches": len(left), "would_loosen": left,
                           "how": f"call again with max_searches={len(attempts) + len(left)} "
                                  f"(spends up to {len(attempts) + len(left)} searches)"}
        return out

    @mcp.tool()
    async def trade_find_value(stats: list[dict], category: str | None = None,
                               item_type: str | None = None, max_price: float | None = None,
                               min_price: float | None = None, buyout: tc.Buyout = "instant",
                               build_id: str | None = None, slot: str | None = None,
                               pob_metric: str = "FullDPS", league: str | None = None,
                               top: int = VALUE_TOP, include_item_text: bool = False,
                               verbose: bool = False) -> dict:
        """Best deals per divine for the stats you want — not just the cheapest full match.
        Up to 3 searches: strict (all stats), any n-1 of n (count group: often far cheaper),
        n-1 of n + an empty affix (buy and craft the missing mod). "required": true keeps a
        stat in every step (movement speed is required by default). Every listing is scored:
        100 x weight per stat at its min (weight multiplies, default 1; up to 1.25x min counts;
        a missing stat costs 50 x weight; max is a hard limit), or the PoB delta of pob_metric
        (a PoB summary key: FullDPS, TotalEHP, Life, ...; TotalEHP/Life for defensive slots)
        when build_id + slot are given; ranked by score per divine with a reason. Downgrades
        (PoB delta <= 0) rank last, least loss first. full_matches = cheapest listings with
        every stat. stats: [{"stat": "maximum Life", "min": 70}, {"stat": "fire resistance",
        "min": 30, "weight": 2}, {"stat": "movement speed", "min": 25, "required": true}].
        max_price/min_price in divine. buyout instant = clickable prices.
        Cost: <= 3 searches + <= 3 fetches (10 cheapest listings per step are scored)."""
        before = tc.request_counts()
        top = max(1, min(int(top), MAX_LIMIT))
        try:
            status = tc.BUYOUT_STATUS.get(buyout)
            if status is None:
                raise ValueError(f"buyout must be one of {tuple(tc.BUYOUT_STATUS)}")
            if not stats:
                raise ValueError("give stats: [{'stat': 'maximum Life', 'min': 70}, ...]")
            if bool(build_id) != bool(slot):
                raise ValueError("build_id and slot go together (slot e.g. 'Ring 1', 'Helmet')")
            metric = _pob_metric(pob_metric) if build_id else pob_metric
            cat = await tc.category_option(category) if category else None
            lg = await tc.resolve_league(league)
            idx = await tc.stat_index()
            local = await _locality(item_type, cat)
            wanted, unresolved = resolve_stats(stats, idx, category=cat, local=local)
            if unresolved:
                return {"error": "could not match some stats to trade stat ids",
                        "unresolved": unresolved, "budget": _budget(before, verbose)}
            auto_required = tv.mark_required(wanted)
            price_kw, price_note = await _divine_price_filter(min_price, max_price, lg)
            entries: dict[str, tuple[str, dict]] = {}
            steps = []
            for step in tv.value_ladder(wanted):
                if steps and step["step"] == "open_slot" and not steps[-1]["total"]:
                    continue        # subset of an empty count-relaxed search
                body = build_query(stats=step["stats"], groups=step["groups"], category=cat,
                                   type_=item_type, status=status, sort="price_asc", **price_kw)
                sr = await tc.search(body, lg)
                steps.append({"step": step["step"], "why": step["why"], "total": sr.total,
                              "url": sr.url})
                for e in await tc.fetch(sr.result[:10], sr.id) if sr.result else []:
                    entries.setdefault(e.get("id") or str(len(entries)), (step["step"], e))
        except (tc.TradeError, *_NET_ERRORS) as e:
            return _error(e, before, verbose)
        except ValueError as e:
            return {"error": str(e), "budget": _budget(before, verbose)}
        rows, unpriced_note = await _value_rows(list(entries.values()), wanted, idx, lg)
        full = _full_matches(rows, steps)
        pob_used, pob_note, verdict = False, None, None
        if build_id and rows:
            pob_used, pob_note, verdict = await _pob_scores(rows, build_id, slot, metric)
        ranked = tv.rank(rows, top)
        for i, r in enumerate(ranked, 1):
            r["rank"] = i
            r["why"] = tv.why(r)
            r.pop("missing_ids", None)
            for k in ("have", "missing", "_text") if not verbose else ("_text",):
                v = r.pop(k, None)
                if k == "_text" and include_item_text:
                    r["item_text"] = v
        out = {"league": lg, "buyout": buyout,
               "wanted": _compact_filters(wanted), "steps": steps, "ranked": ranked,
               "full_matches": full,
               "scoring": ("PoB " + metric + " delta per divine (downgrades last, least loss "
                           "first)" if pob_used else
                           "100 x weight per wanted stat at its min (up to 1.25x), -50 x weight "
                           "per missing stat, per divine")}
        if auto_required:
            out["required"] = (f"kept in every step: {', '.join(auto_required)} (pass "
                               "required: false to relax it)")
        if verdict:
            out["verdict"] = verdict
        note = rate_sources.league_note(lg)
        if note:
            out["league_note"] = note
        if price_note:
            out["price_note"] = price_note
        if unpriced_note:
            out["unpriced_note"] = unpriced_note
        if pob_note:
            out["pob_note"] = pob_note
        if not ranked:
            out["advice"] = ("No listings: lower the mins, drop a stat, raise max_price or use "
                             "buyout='any'.")
        elif not build_id:
            out["next"] = ("build_what_if_item(build_id, slot, item_text) on the top 1-3 "
                           "(include_item_text=True) to check them against the build")
        out["source"] = "pathofexile.com trade2 (asking prices, not sales)"
        out["budget"] = _budget(before, verbose)
        return out

    @mcp.tool()
    async def trade_exchange_rate(have: str, want: str, amount: float = 1.0,
                                  league: str | None = None, status: tc.Status = "online",
                                  limit: int = 5, verbose: bool = False) -> dict:
        """What `amount` of `have` really buys of `want`, from every rate source: GGG's in-game
        Currency Exchange (volume-weighted over the last 6 finished hours, thin hours flagged;
        divine/exalted/chaos pairs), poe.ninja, trade-site bulk offers. `sources` flags
        disagreement (> 1.5x) and names the robust one; for_amount uses it. volatile: the
        rate moved >= 50% in 7 days. have/want: ids or names ("divine", "Exalted Orb"). Offers
        outside x0.5-x2 of the reference are bait/overpriced and ignored. 1-2 trade requests
        (+ up to 7 GGG hourly dumps on first use, ~1 MB each, cached)."""
        before = tc.request_counts()
        amount = float(amount) if amount and amount > 0 else 1.0
        limit = max(1, min(int(limit), MAX_LIMIT))
        try:
            ids = await tc.currency_ids()
            h, w = _currency_id(have, ids), _currency_id(want, ids)
            if not h or not w:
                bad = have if not h else want
                return {"error": f"unknown currency {bad!r}",
                        "examples": [k for k in list(ids)[:25]], "budget": _budget(before, verbose)}
            lg = await tc.resolve_league(league)
            ninja_ref = await _reference(h, w, ids, lg)
            ggg = await _ggg_rate(h, w, lg)
            ref = _preferred_reference(ninja_ref, ggg, lg)
            res = await tc.exchange([h], [w], lg, status=status)
            scr = robust.screen_offers(_offers(res), ref and ref["have_per_want"])
            credible = sorted(scr["credible"], key=lambda o: o["rate"])
            reverse = None
            if not credible:
                rev = await tc.exchange([w], [h], lg, status=status)
                rscr = robust.screen_offers(_offers(rev, invert=True), ref and ref["have_per_want"],
                                            lower_is_better=False)
                rcred = sorted(rscr["credible"], key=lambda o: -o["rate"])
                reverse = {"total": rev["total"], "url": rev["url"],
                           "meaning": f"offers selling {h} for {w}; rate = {h} received per 1 {w}",
                           "median_rate": _sig(median(o["rate"] for o in rcred)) if rcred else None,
                           "excluded": _counts(rscr["excluded"]),
                           "offers": [_offer_view(o) for o in rcred[:limit]]}
        except (tc.TradeError, *_NET_ERRORS) as e:
            return _error(e, before, verbose)
        except ValueError as e:
            return {"error": str(e), "budget": _budget(before, verbose)}
        rates = [o["rate"] for o in credible]
        for_amount = _for_amount(amount, h, w, credible, ref)
        sources = _sources(amount, h, w, lg, ninja_ref, ggg, credible, reverse, scr)
        if sources.get("sources_disagree"):
            for_amount["warning"] = (f"rate sources differ {sources['spread']}x: "
                                     + ", ".join(f"{k} {v}" for k, v in
                                                 sources["receive_by_source"].items() if v)
                                     + " — see sources.recommendation")
        out = {
            "league": lg, "have": h, "want": w,
            "for_amount": for_amount,
            "sources": sources,
            "reference": ref,
            "total": res["total"], "url": res["url"],
            "best_rate": _sig(rates[0]) if rates else None,
            "median_rate": _sig(median(rates)) if rates else None,
            "meaning": f"rate = {h} paid per 1 {w}",
            "credible": len(credible),
            "excluded": _counts(scr["excluded"]),
            "screen": scr["method"],
            "offers": [_offer_view(o) for o in credible[:limit]],
            "excluded_sample": [_offer_view(o) for o in scr["excluded"][:3]],
            "source": "pathofexile.com trade2 exchange; reference "
                      + (ref["source"] if ref else "none"),
        }
        vol = rate_sources.volatility((ninja_ref or {}).get("change_7d"))
        if vol:
            out.update(vol)
        if reverse is not None:
            out["reverse"] = reverse
            out["why_no_offers"] = (
                f"No credible offer sells {w} for {h} on the trade site ({status}, {lg}): "
                + (f"{len(scr['excluded'])} offers were bait/overpriced. " if scr["excluded"] else
                   "none listed. ")
                + "The trade-site bulk exchange only shows stash listings; in PoE2 currency is "
                "mostly swapped in the in-game Currency Exchange — its rate over the last "
                "hours is in sources (ggg_cx) for divine/exalted/chaos pairs, see also "
                "currency_rates.")
        out["budget"] = _budget(before, verbose)
        return out


async def _reference(h: str, w: str, ids: dict[str, str], league: str) -> dict | None:
    """poe.ninja rate in the offers' units (have per 1 want), or None. Only exact / unambiguous
    name matches count: a near name is a different item (Perfect Essence of Haste vs Battle)."""
    try:
        pw = await prices_api.price_of(ids.get(w) or w, league)
        if not pw or pw.get("match") not in ("exact", "partial"):
            return None
        if pw.get(h):                                   # have is divine / exalted / chaos
            per_want = pw[h]
        else:
            ph = await prices_api.price_of(ids.get(h) or h, league)
            if not ph or ph.get("match") not in ("exact", "partial") or not ph.get("divine"):
                return None
            per_want = pw["divine"] / ph["divine"]
    except (LookupError, ValueError, *_NET_ERRORS):
        return None
    if not per_want:
        return None
    out = {"have_per_want": _sig(per_want), "want_per_have": _sig(1 / per_want),
           "source": "poe.ninja", "league": pw.get("league", league),
           "fetched_at": pw.get("fetched_at")}
    if pw.get("change_7d") is not None:
        out["change_7d"] = pw["change_7d"]          # of `want`, in poe.ninja's primary unit
    return out


async def _ggg_rate(h: str, w: str, league: str) -> dict | None:
    """GGG currency exchange, volume-weighted over the last published hours: `w` per 1 `h`
    (reference currencies only). R4-S08: one thin hour said 2x the market."""
    try:
        return await rate_sources.ggg_window(league, h, w)
    except (LookupError, ValueError, *_NET_ERRORS):
        return None


def _preferred_reference(ninja_ref: dict | None, ggg: dict | None, league: str) -> dict | None:
    """Reference for screening offers and topping up for_amount: the GGG window (actual
    in-game trades) unless it was thin, else poe.ninja."""
    if ggg and ggg.get("rate") and not ggg.get("thin"):
        return {"have_per_want": _sig(1 / ggg["rate"]), "want_per_have": _sig(ggg["rate"]),
                "source": f"GGG currency exchange ({ggg.get('hours')} h volume-weighted)",
                "league": league, "window": ggg.get("window")}
    return ninja_ref


def _sources(amount: float, h: str, w: str, league: str, ninja_ref: dict | None,
             ggg: dict | None, credible: list[dict], reverse: dict | None, scr: dict) -> dict:
    """Every rate source side by side (want per 1 have), what `amount` gets by each, and the
    verdict of prices.sources.compare (spread, sources_disagree, closest_to_real_trade)."""
    trade = None
    if credible:
        trade = 1 / median(o["rate"] for o in credible)
    elif reverse and reverse.get("median_rate"):
        trade = 1 / reverse["median_rate"]
    rates = {"ggg_cx": ggg["rate"] if ggg else None,
             "poe.ninja": ninja_ref["want_per_have"] if ninja_ref else None,
             "trade_site": trade}
    out: dict = {"want_per_have": {k: _sig(v) if v else None for k, v in rates.items()},
                 "receive_by_source": {k: f"{_fmt(amount * v)} {w}" if v else None
                                       for k, v in rates.items()}}
    if ggg:
        out["ggg_cx"] = {k: ({kk: (_sig(vv) if isinstance(vv, float) else vv)
                              for kk, vv in v.items()} if isinstance(v, dict) else
                             _sig(v) if isinstance(v, float) else v)
                         for k, v in ggg.items() if k != "rate"}
    # The biggest trade-site lot, credible or not: players see it first (R3-A: 219 ex/div x13k).
    lots = [o for o in scr["credible"] + scr["excluded"] if o.get("stock")]
    if lots:
        big = max(lots, key=lambda o: o["stock"])
        out["trade_site_largest_offer"] = {"want_per_have": _sig(1 / big["rate"]),
                                           "stock": big["stock"]}
        if big.get("excluded"):
            out["trade_site_largest_offer"]["excluded"] = big["excluded"]
    out.update(rate_sources.compare(rates, league, ggg_thin=bool(ggg and ggg.get("thin"))))
    if out.get("sources_disagree"):
        out["kinds"] = {k: rate_sources.KIND[k] for k, v in rates.items() if v}
    return out


def _for_amount(amount: float, h: str, w: str, credible: list[dict], ref: dict | None) -> dict:
    """Spend ``amount`` of have: credible offers first (whole lots), the reference rate (GGG
    window or poe.ninja) for the rest."""
    f = robust.fill(credible, amount) if credible else None
    traded = f["received"] if f else 0.0
    rest = f["unspent"] if f else amount
    out: dict = {"pay": f"{_fmt(amount)} {h}"}
    if f and f["spent"]:
        out["trade_fill"] = {"spent": _sig(f["spent"]), "received": _sig(f["received"]),
                             "offers_used": f["offers_used"]}
    if rest > 1e-9 and ref:
        src = ref.get("source", "poe.ninja")
        received = traded + rest * ref["want_per_have"]
        basis = (f"{src} rate: no credible trade-site offer" if not traded else
                 f"trade offers for {_fmt(amount - rest)} {h}, {src} rate for the remaining "
                 f"{_fmt(rest)} (offers too small / lot sizes)")
    elif rest > 1e-9:
        received = traded
        basis = ("no credible offer and no reference rate: unknown" if not traded else
                 f"trade offers fill only {_fmt(amount - rest)} {h}; no reference for the rest")
    else:
        received = traded
        basis = "credible trade-site offers, best first, whole lots"
    out["receive"] = f"{_fmt(received)} {w}" if received else None
    out["want_per_have"] = _sig(received / amount) if received else None
    out["basis"] = basis
    return out


def _offers(res: dict, invert: bool = False) -> list[dict]:
    """Offers with their rate in "have per 1 want" units. invert=False: rate = pay/get (what you
    pay per unit received). invert=True (reverse direction): rate = get/pay — the same pair
    seen from the other side. pay/get/stock stay in the offer's own terms (for fill())."""
    offers = []
    for off in res["offers"]:
        pay, get = off["have"], off["want"]
        if not pay.get("amount") or not get.get("amount"):
            continue
        stock = get.get("stock")
        offers.append({
            "rate": get["amount"] / pay["amount"] if invert else pay["amount"] / get["amount"],
            "pay": pay["amount"], "get": get["amount"], "stock": stock,

            "pay_cur": pay.get("currency"), "get_cur": get.get("currency"),
            "online": off.get("online")})
    return offers


def _offer_view(o: dict) -> dict:
    v = {"rate": _sig(o["rate"]), "offer": f"{_fmt(o['pay'])} {o['pay_cur']} -> "
                                           f"{_fmt(o['get'])} {o['get_cur']}",
         "stock": o["stock"]}
    if not o.get("online"):
        v["offline"] = True
    if o.get("excluded"):
        v["excluded"] = o["excluded"]
    return v


def _counts(excluded: list[dict]) -> dict:
    out: dict[str, int] = {}
    for o in excluded:
        out[o["excluded"]] = out.get(o["excluded"], 0) + 1
    return out


def _currency_id(value: str, ids: dict[str, str]) -> str | None:
    v = value.strip()
    if v in ids:
        return v
    low = v.lower()
    for k, text in ids.items():
        if text.lower() == low or k.lower() == low:
            return k
    return None
