"""Cross-check of one currency rate across the sources the server can see.

Scenario R3-A/R3-C (Standard, 2026-12-08): 1 divine was 576 exalted on poe.ninja, 1 343 on
GGG's currency exchange in the last hour and 219 in the largest trade-site offer, and the tools
answered with the poe.ninja figure alone. A single confident number is wrong when the sources
disagree, so every rate answer carries all of them, a `sources_disagree` flag and which source
is closest to a deal the user can actually make.

    await ggg_window("Standard", "divine", "exalted")  -> {rate (6 h VWAP), low, high, ...}
    compare({"poe.ninja": 576.4, "ggg_cx": 1343}, "Standard") -> {spread, ...}
"""

from __future__ import annotations

import time
from datetime import date

from poe2mcp import patch
from poe2mcp.prices import exchange

DISAGREE_FACTOR = 1.5          # max/min rate above this = the sources disagree
GGG_WINDOW_HOURS = 6           # finished hours in the GGG exchange window (VWAP)
THIN_GGG_BASE_VOLUME = 5       # fewer base units traded in one hour = a few trades set it
THIN_GGG_HOUR_SHARE = 0.25     # ... or under this share of the window's average hour
THIN_GGG_WINDOW_VOLUME = 30    # fewer base units over the whole window = the window is thin
VOLATILE_PCT = 50.0            # |7-day change| at or above this = the price is not stable
PERMANENT_LEAGUES = ("Standard", "Hardcore", "Solo Self-Found", "Hardcore SSF", "SSF Standard",
                     "HC SSF Standard", "SSF Hardcore")

KIND = {
    "ggg_cx": "actual trades in the in-game Currency Exchange, volume-weighted over the last "
              f"{GGG_WINDOW_HOURS} finished hours",
    "poe.ninja": "poe.ninja daily rate (lags fast moves)",
    "trade_site": "trade-site bulk listings (asking prices of stash offers, not trades)",
}


async def ggg_window(league: str, base: str, quote: str, hours: int = GGG_WINDOW_HOURS,
                     now: float | None = None) -> dict | None:
    """`quote` per 1 `base` on GGG's exchange, volume-weighted over the last `hours` published
    hours (the newest finished hour is often not out yet, so one extra hour is tried).

    R4-S08: the single last hour had 82 div of volume and said 2 x the market (24 570 ex for
    10 div); the 6-hour VWAP agreed with poe.ninja. Returns {rate (VWAP), low, high, volume,
    hours (with trades), window, last_hour {hour, rate, volume, thin?, note?}, thin_hours,
    thin?}; an hour is thin under THIN_GGG_BASE_VOLUME units or THIN_GGG_HOUR_SHARE of the
    window's average hour;
    thin = under THIN_GGG_WINDOW_VOLUME base units in the window. None when nothing was
    published or traded, or for a pair other than divine/exalted/chaos. Each finished hour is
    one ~1 MB request on first use (1 per 5 s), cached for a week."""
    b, q = exchange.METADATA.get(base), exchange.METADATA.get(quote)
    if not b or not q:
        return None
    last = exchange.latest_hour_id(now)
    rows: list[dict] = []
    published = 0
    for k in range(hours + 1):
        if published >= hours:
            break
        hour = last - k * 3600
        dump = await exchange.fetch_hour(hour)
        if not dump:
            continue
        published += 1
        s = exchange.pair_summary(dump.get("markets", []), league, b, q)
        if s:
            rows.append({"hour": time.strftime("%Y-%m-%dT%H:00Z", time.gmtime(hour)), **s})
    if not rows:
        return None
    vb = sum(r["volume_base"] for r in rows)
    vq = sum(r["volume_quote"] for r in rows)
    lows = [r["low"] for r in rows if r.get("low")]
    highs = [r["high"] for r in rows if r.get("high")]
    newest = rows[0]
    rate = vq / vb
    thin_below = max(THIN_GGG_BASE_VOLUME, THIN_GGG_HOUR_SHARE * vb / len(rows))
    out = {"rate": rate, "low": min(lows) if lows else None,
           "high": max(highs) if highs else None,
           "volume": {base: vb, quote: vq}, "hours": len(rows),
           "window": f"{rows[-1]['hour']}..{newest['hour']}",
           "last_hour": {"hour": newest["hour"], "rate": newest["avg"],
                         "volume": newest["volume_base"]},
           "thin_hours": sum(1 for r in rows if r["volume_base"] < thin_below)}
    if newest["volume_base"] < thin_below:
        out["last_hour"]["thin"] = True
    if not 1 / DISAGREE_FACTOR <= newest["avg"] / rate <= DISAGREE_FACTOR:
        out["last_hour"]["note"] = (f"the last hour alone is {newest['avg'] / rate:.2g}x the "
                                    "window rate: a few trades, not the market")
    if vb < THIN_GGG_WINDOW_VOLUME:
        out["thin"] = True
    return out


def volatility(change_7d: float | None) -> dict | None:
    """{volatile, change_7d, note} when the 7-day move is at least VOLATILE_PCT percent
    (R4-S08: divine +199% in a week was reported at 'medium' confidence, no warning)."""
    if change_7d is None or abs(change_7d) < VOLATILE_PCT:
        return None
    return {"volatile": True, "change_7d": round(change_7d, 1),
            "volatility_note": f"price moved {change_7d:+.0f}% in 7 days: not a stable rate; "
                               "quote a range and re-check right before trading"}


LAUNCH_LEAD_DAYS = 14          # before a launch, players ask for league-start prices
LAUNCH_SETTLE_DAYS = 7         # after a launch, prices swing by the hour


def _today() -> date:
    return date.today()


def price_caveat(league: str | None, today: date | None = None) -> dict | None:
    """League-start warning for single-item price answers (A28-4): {league_note, lower}.
    lower=True means the number must not be presented as a confident price: Standard (or any
    permanent league) close to or just after a launch, or any league in a launch's first week."""
    if not league:
        return None
    today = today or _today()
    near = []
    for p, d in patch.RELEASES.items():
        days = (date.fromisoformat(d) - today).days
        if -LAUNCH_SETTLE_DAYS <= days <= LAUNCH_LEAD_DAYS:
            near.append((abs(days), days, p, d))
    permanent = league in PERMANENT_LEAGUES
    if not near:
        note = league_note(league, today)
        return {"league_note": note, "lower": False} if note else None
    _, days, p, d = min(near)
    if days > 0:
        if permanent:
            return {"league_note": league_note(league, today), "lower": True}
        return {"league_note": f"{league} prices do not carry over to the {p} league ({d}, in "
                               f"{days} day(s)): it starts with an empty economy.", "lower": False}
    if permanent:
        return {"league_note": f"{league} prices: the {p} league launched on {d}; its economy is "
                               "separate and moves fast. Pass league=<new league> (see league_info) "
                               "once poe.ninja lists it.", "lower": True}
    return {"league_note": f"the {p} league launched on {d}: in the first week prices swing by the "
                           "hour; re-check before trading.", "lower": True}


def league_note(league: str | None, today: date | None = None) -> str | None:
    """Warning for permanent-league prices: they say nothing about a fresh league's economy."""
    if not league or league not in PERMANENT_LEAGUES:
        return None
    today = today or date.today()
    upcoming = sorted((d, p) for p, d in patch.RELEASES.items() if date.fromisoformat(d) > today)
    if upcoming:
        d, p = upcoming[0]
        return (f"{league} prices do not carry over to the {p} league ({d}): it starts with an "
                "empty economy.")
    return f"{league} prices: a permanent league's economy; challenge-league rates differ."


def compare(rates: dict[str, float | None], league: str | None = None,
            ggg_thin: bool = False) -> dict:
    """{source: quote per 1 base} -> spread, sources_disagree, closest_to_real_trade,
    recommendation, league_note. Sources with no rate are listed as unavailable.

    The GGG window (actual trades) is preferred unless it was thin; then poe.ninja. When three
    sources are available and they disagree, the median of them is named as the robust figure,
    so one odd source cannot set the answer alone."""
    have = {k: v for k, v in rates.items() if v}
    out: dict = {}
    if len(have) >= 2:
        spread = max(have.values()) / min(have.values())
        out["spread"] = float(f"{spread:.3g}")
        out["sources_disagree"] = spread > DISAGREE_FACTOR
    else:
        out["sources_disagree"] = None
    missing = [k for k, v in rates.items() if not v]
    if missing:
        out["unavailable"] = missing
    if have.get("ggg_cx") and not ggg_thin:
        best = "ggg_cx"
        why = (f"actual trades in the in-game Currency Exchange, volume-weighted over "
               f"{GGG_WINDOW_HOURS} h")
    elif have.get("poe.ninja"):
        best = "poe.ninja"
        why = "daily average; " + ("GGG window too thin" if have.get("ggg_cx")
                                   else "no GGG exchange data available")
    else:
        best = next(iter(have), None)
        why = "the only source available"
    out["closest_to_real_trade"] = best
    rec = f"Use {best} ({why})." if best else "No rate available."
    if out.get("sources_disagree"):
        rec += (f" Sources differ {out['spread']}x: check the in-game Currency Exchange before "
                "a large swap and quote the range, not one number.")
        if len(have) >= 3:
            vals = sorted(have.values())
            out["median_of_sources"] = float(f"{vals[len(vals) // 2]:.4g}")
    out["recommendation"] = rec
    note = league_note(league)
    if note:
        out["league_note"] = note
    return out
