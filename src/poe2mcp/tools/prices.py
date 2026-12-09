"""Price tools: poe.ninja economy (all exchange categories) + GGG currency exchange."""

from __future__ import annotations

from typing import Literal

import httpx

from poe2mcp import http
from poe2mcp.prices import api, match, ninja, settings, sources

# httpx transport errors (connect failure, timeout) are not OSError: without them in the tuple
# the agent saw only "Error executing tool price_check" (A30-1).
_NETWORK_ERRORS = (http.HttpError, http.CircuitOpen, http.SourceDisabled, httpx.HTTPError,
                   LookupError, ValueError, OSError)


def _fail(e: Exception) -> dict:
    """Structured error: what failed and whether retrying can help."""
    network = isinstance(e, (http.HttpError, http.CircuitOpen, http.SourceDisabled,
                             httpx.HTTPError, OSError))
    msg = str(e) or type(e).__name__
    out = {"ok": False, "error": f"{type(e).__name__}: {msg}"[:300], "source": "poe.ninja"}
    if network:
        out["hint"] = "network/source problem, not a bad argument: retry later"
    return out


def _non_english(name: str) -> bool:
    """Russian (or any non-Latin) item names never match poe.ninja; looking them up only burns
    requests on unrelated categories (A28-7)."""
    return any(ch.isalpha() and not ch.isascii() for ch in name)


def _apply_caveat(out: dict, league: str | None) -> None:
    """Attach the league-start warning and lower a 'high' confidence when it applies."""
    cav = sources.price_caveat(league)
    if not cav:
        return
    out["league_note"] = cav["league_note"]
    if cav["lower"] and out.get("confidence") == "high":
        out["confidence"] = "medium"
        out["confidence_note"] = "see league_note"


def _r(x: float | None, digits: int = 4) -> float | None:
    if x is None:
        return None
    # Significant digits, not decimals: 0.000047 div and 534 ex must both stay readable.
    return float(f"{x:.{digits}g}")


THIN_VOLUME_DIV = 0.5     # divine traded per day
THIN_UNITS = 3            # units traded per day
THIN_RULE = (f"thin = under {THIN_VOLUME_DIV:g} divine traded/day, or under {THIN_UNITS} units/day "
             "(units_day = volume_divine / divine price); either way a few trades set the price. "
             "So a pricey item can be thin at a large divine volume (Hinekora's Lock: 12 600 div "
             "= ~2 units/day) while a cheap one with less volume is not.")

Sort = Literal["volume", "value"]
Category = Literal[tuple(ninja.TYPES)]      # poe.ninja overview types; shown as an enum


def _units_day(volume_div: float | None, price_div: float | None) -> float | None:
    """Units traded per day: poe.ninja's volumePrimaryValue is traded *value* in the primary
    currency (alch: 21.5 div/day at 0.0096 div = ~2200 units), so units = volume / price."""
    if not volume_div or not price_div:
        return None
    return volume_div / price_div


def _thin(volume_div: float | None, price_div: float | None) -> bool:
    """Too little trading to trust the price: a handful of trades can set it (seen: +1700 % in
    a week on 4 divine of volume). Heuristic thresholds (THIN_RULE), both per day."""
    if not volume_div or volume_div < THIN_VOLUME_DIV:
        return True
    units = _units_day(volume_div, price_div)
    return units is not None and units < THIN_UNITS


def _round_ggg(s: dict | None) -> dict | None:
    """ggg_window result with numbers rounded (nested last_hour / volume too)."""
    if not s:
        return None
    return {k: _round_summary(v) if isinstance(v, dict) else
            (_r(v) if isinstance(v, float) else v) for k, v in s.items()}


def _round_summary(s: dict | None) -> dict | None:
    return {k: _r(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v
            for k, v in s.items()} if s else None


def _price_view(p: dict) -> dict:
    out = {k: v for k, v in p.items() if k not in ("divine", "chaos", "exalted", "volume")}
    out.update(divine=_r(p["divine"]), exalted=_r(p["exalted"]), chaos=_r(p["chaos"]),
               volume_divine=_r(p["volume"], 3) if p.get("volume_unit") == "divine" else None)
    out.pop("volume_unit", None)
    return out


def _trend(pairs: dict[str, list[dict]]) -> dict | None:
    """Change over the last 7 daily points of the item's price (divine pair first, else the
    first pair) and a volatile flag (R4-S08: +199% in a week had no flag)."""
    pid = "divine" if "divine" in pairs else next(iter(pairs), None)
    pts = [p["rate"] for p in pairs.get(pid) or [] if p.get("rate")] if pid else []
    if len(pts) < 2:
        return None
    window = pts[-8:]
    change = (window[-1] / window[0] - 1) * 100
    out = {"pair": pid, "days": len(window) - 1, "change_pct": round(change, 1),
           "low": _r(min(window)), "high": _r(max(window))}
    vol = sources.volatility(change)
    if vol:
        out["volatile"] = True
        out["volatility_note"] = vol["volatility_note"]
    return out


def register(mcp) -> None:
    @mcp.tool()
    async def price_check(name: str, league: str | None = None,
                          category: Category | None = None) -> dict:
        """poe.ninja price (divine/exalted/chaos) of a currency, fragment, rune, essence, omen etc.
        English item names only. No exact match -> found=false + candidates: quote no price (a
        base-tier name never gets a Greater/Perfect price). Uniques are not on poe.ninja.
        thin=true: too little trading to trust; volatile=true: moved >= 50% in 7 days (confidence
        lowered). league_note: league-start warning (e.g. Standard
        prices before/after a launch; confidence is lowered then). category, league: league_info."""
        if _non_english(name):
            return {"found": False, "query": name, "candidates": [], "source": "poe.ninja",
                    "confidence": "none",
                    "message": "poe.ninja item names are English: pass the English name "
                               "(game_lookup finds English names). No request was made."}
        try:
            p = await api.price_of(name, league, category)
            if p and p["match"] in match.SAFE:
                view = _price_view(p)
                view["found"] = True
                if p.get("volume_unit") == "divine":
                    units = _units_day(p.get("volume"), p.get("divine"))
                    view["units_day"] = _r(units, 3) if units is not None else None
                    if _thin(p.get("volume"), p.get("divine")):
                        view["thin"] = True
                        view["thin_rule"] = THIN_RULE
                if p["match"] != "exact":
                    view["confidence"] = "check name"
                elif view.get("thin"):
                    view["confidence"] = "low"
                    view["confidence_note"] = "thinly traded: a few trades set this price"
                else:
                    view["confidence"] = "high"
                vol = sources.volatility(p.get("change_7d"))
                if vol:
                    view.update(vol)
                    if view["confidence"] == "high":
                        view["confidence"] = "medium"
                _apply_caveat(view, p.get("league"))
                return view
            used_league = p["league"] if p else (league or await api.current_league())
            candidates = await api.suggest(name, used_league, category)
            empty_league = not p and not await api.league_has_data(used_league)
        except _NETWORK_ERRORS as e:
            return _fail(e)
        if p:       # fuzzy/ambiguous/other tier: a near name is not the item that was asked for
            candidates = list(dict.fromkeys([p["name"], *p.get("alternatives", []), *candidates]))
        if empty_league:
            msg = (f"poe.ninja has no price data for league {used_league!r} (new league not "
                   "populated yet, or a dead pinned league: see league_info); no price.")
        elif p and p["match"] == "other_tier":
            msg = (f"{name!r} is not on poe.ninja ({used_league}); only other tiers are listed "
                   "(Greater/Perfect/... are different items with different prices): no price.")
        else:
            msg = (f"{name!r} is not on poe.ninja ({used_league}); no price. "
                   "Candidates are other items.")
        out = {"found": False, "query": name, "league": used_league, "message": msg,
               "candidates": candidates[:5], "source": "poe.ninja", "confidence": "none"}
        if not empty_league:
            cav = sources.price_caveat(used_league)
            if cav:
                out["league_note"] = cav["league_note"]
        if any(w in name.lower() for w in ("essence", "omen", "catalyst", "rune", "soul core",
                                            "orb", "splinter", "liquid")):
            out["try"] = {"tool": "trade_exchange_rate",
                          "args": {"have": "divine", "want": name},
                          "why": "bulk currency-like items can still have trade-site exchange offers"}
        else:
            out["try"] = {"tool": "price_check_item / trade_search",
                          "why": "uniques, rares and bases are priced from trade listings"}
        return out

    @mcp.tool()
    async def currency_rates(league: str | None = None, top: int = 15,
                             category: Category = "Currency", include_ggg: bool = True,
                             sort: Sort = "volume") -> dict:
        """1 divine in exalted/chaos plus the top items of a poe.ninja category with prices.
        thin=true: too little trading, not a fact; volatile=true: moved >= 50% in 7 days. The
        divine rate is cross-checked with GGG's official exchange, volume-weighted over the last
        6 finished hours (~1 MB per hour on first use, cached; include_ggg=False skips it):
        divine_rate_check says whether the sources disagree (> 1.5x) and which is closer
        to a real trade. trade_exchange_rate adds trade-site offers for one pair."""
        top = max(1, min(top, 60))
        if sort not in ("volume", "value"):
            return {"error": "sort must be 'volume' or 'value'"}
        try:
            entries = await api.overview(category, league)
        except _NETWORK_ERRORS as e:
            return _fail(e)
        if not entries:
            return {"error": f"poe.ninja has no data for {category!r}", "source": "poe.ninja"}
        ref = entries[0]
        key = (lambda e: -(e.value_in("divine") or 0)) if sort == "value" else \
            (lambda e: -(e.volume_primary or 0))
        ranked = sorted(entries, key=key)[:top]
        items = []
        for e in ranked:
            row = {"name": e.name, "divine": _r(e.value_in("divine")),
                   "exalted": _r(e.value_in("exalted")), "chaos": _r(e.value_in("chaos")),
                   "volume_divine": _r(e.volume_primary, 3) if e.primary == "divine" else None,
                   "change_7d": e.change_7d}
            if e.primary == "divine":
                units = _units_day(e.volume_primary, e.value_in("divine"))
                row["units_day"] = _r(units, 3) if units is not None else None
                if _thin(e.volume_primary, e.value_in("divine")):
                    row["thin"] = True
            if sources.volatility(e.change_7d):
                row["volatile"] = True
            items.append(row)
        out = {
            "league": ref.league,
            "category": category,
            "sort": sort,
            "thin_rule": THIN_RULE if ref.primary == "divine" else
            "volume unit is not divine in this category; thin not computed",
            "divine": {"exalted": _r(ref.rates.get("exalted")), "chaos": _r(ref.rates.get("chaos"))}
            if ref.primary == "divine" else None,
            "items": items,
            "source": "poe.ninja",
            "fetched_at": ref.fetched_at,
        }
        if ref.primary != "divine":
            return out
        ggg: dict[str, dict | None] = {}
        if include_ggg:
            try:
                for cur in ("exalted", "chaos"):
                    ggg[cur] = _round_ggg(await sources.ggg_window(ref.league, "divine", cur))
                out["ggg_cx"] = ggg
                out["ggg_note"] = (f"exalted/chaos per 1 divine on GGG's currency exchange, "
                                   f"volume-weighted over the last {sources.GGG_WINDOW_HOURS} "
                                   "finished hours (one hour alone can be a few trades); "
                                   "low/high = extreme ratios in the window")
            except _NETWORK_ERRORS as e:
                out["ggg_error"] = str(e)[:200]
        ninja_ex = out["divine"]["exalted"]
        g_ex = ggg.get("exalted") or {}
        check = sources.compare({"poe.ninja": ninja_ex, "ggg_cx": g_ex.get("rate")},
                                ref.league, ggg_thin=bool(g_ex.get("thin")))
        if not include_ggg:
            check["unavailable"] = ["ggg_cx (include_ggg=False)"]
        out["divine_rate_check"] = {"exalted_per_divine": {"poe.ninja": ninja_ex,
                                                           "ggg_cx": g_ex.get("rate")},
                                    **check}
        return out

    @mcp.tool()
    async def price_history(name: str, league: str | None = None, days: int = 14,
                            ggg_hours: int = 0) -> dict:
        """Daily poe.ninja price history {date, rate, volume} per pair currency, last `days` days.
        English item names; a base-tier name never gets another tier's history (found=false +
        candidates). ggg_hours (0-6): hourly GGG exchange prices of the last finished hours,
        `ggg_hourly` (Divine Orb: exalted per divine; others: divine per item, item resolved by
        its game-data metadata id; slow: ~1 MB per hour). league_note: league-start warning."""
        if _non_english(name):
            return {"found": False, "query": name, "source": "poe.ninja",
                    "message": "poe.ninja item names are English: pass the English name."}
        days = max(1, min(days, 90))
        try:
            h = await api.history(name, league, days, cx_hours=max(0, min(ggg_hours, 6)))
        except _NETWORK_ERRORS as e:
            return _fail(e)
        if not h:
            return {"found": False, "error": f"no poe.ninja history for {name!r}",
                    "source": "poe.ninja"}
        if h.get("found") is False:
            h["message"] = (f"{name!r} is not on poe.ninja ({h['league']}); "
                            + ("only other tiers are listed (different items): "
                               if h["match"] == "other_tier" else "")
                            + "no history. Candidates are other items.")
            return h
        for points in h.get("pairs", {}).values():
            for p in points:
                p["rate"] = _r(p["rate"])
                p["volume"] = _r(p["volume"], 3)
        if "ggg_hourly" in h:
            h["ggg_hourly"] = [_round_summary(row) for row in h["ggg_hourly"]]
        trend = _trend(h.get("pairs") or {})
        if trend:
            h["trend"] = trend
        h["confidence"] = "high" if h["match"] == "exact" else "check name"
        _apply_caveat(h, h.get("league"))
        return h

    @mcp.tool()
    async def league_info(set_league: str | None = None) -> dict:
        """League used for prices, plus leagues and categories poe.ninja tracks.
        set_league: pin a league for price tools; "auto" = newest softcore challenge league."""
        if set_league is not None:
            api.set_league(None if set_league.strip().lower() in ("", "auto") else set_league.strip())
            api.clear_memo()
        try:
            leagues = await api.leagues()
            current = await api.current_league()
        except _NETWORK_ERRORS as e:
            return _fail(e)
        pinned = settings.get(api.LEAGUE_KEY)
        out = {
            "current": current,
            "mode": "pinned by user" if pinned else "auto",
            "leagues": [lg["name"] for lg in leagues if not lg.get("private")],
            "categories": ninja.TYPES,
            "not_available": "PoE2 unique prices (no poe.ninja endpoint) — use trade tools",
            "source": "poe.ninja",
        }
        if pinned and pinned not in out["leagues"]:
            out["warning"] = f"pinned league {pinned!r} is not listed by poe.ninja"
        return out
