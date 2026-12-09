"""Robust price statistics for trade-site data: asking-price fantasies and bait offers out.

Recorded in scenario R2-E (Standard, 2026-12-08):
- item search: comps at 1, 1, 8, 100, 1250, 1250, 1250 div, the three 1250s one seller's
  placeholder (same timestamp). A plain median said 100 div for an item worth < 1 div.
- bulk exchange: "1 div -> 1 ex", "2 ex -> 1 div" offers with large stock while the market
  (poe.ninja) was ~414 ex per div. They sort first, so best/median rates were these baits.

Item estimates therefore drop duplicate listings (same seller and price), stale lots when fresh
ones exist, and high outliers; exchange offers are checked against a poe.ninja reference band
(or, without one, against the stock-weighted median in log space).
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from statistics import median

STALE_DAYS = 60
# Highest asking price still counted, as a multiple of the low quartile. Measured on R2-E: real
# comps spread 1-8 div, placeholders sat at 100-1250x; 25x keeps genuine 1 div vs 15 ex spreads.
HIGH_CAP_X_Q1 = 25.0
# Lowest ask still counted, as a fraction of the median: a 1-exalted "bait" next to 5-7 div
# comps is ~2000x below; a genuine 15 ex vs 1 div spread (~27-80x) stays inside.
LOW_CAP_X_MEDIAN = 100.0
TUKEY_K = 1.5
MIN_LOG_SPREAD = math.log(2)          # equal prices must not turn a 2x ask into an outlier
REFERENCE_BAND = (0.5, 2.0)           # credible exchange rate = within this factor of poe.ninja
MAD_K = 3.0


def age_days(indexed: str | None, now: datetime | None = None) -> int | None:
    """Whole days since the listing was (re)indexed; None when the timestamp is missing/bad."""
    if not indexed:
        return None
    try:
        ts = datetime.fromisoformat(indexed.replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return max(0, (now - ts).days)


def quantile(values: list[float], q: float) -> float:
    """Linear-interpolated quantile of an unsorted, non-empty list."""
    s = sorted(values)
    pos = (len(s) - 1) * q
    lo = math.floor(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def screen_listings(points: list[dict], now: datetime | None = None) -> dict:
    """Pick the listings an item estimate should rest on.

    points: [{"value": price in one unit (e.g. divine), "seller": str|None, "indexed": iso|None}]
    in the order the site returned them. Returns {"kept": [index], "reasons": {index: reason},
    "excluded": {reason: count}, "stale_kept": n}. Reasons: duplicate (same seller and price —
    one player's repeated listing counts once), stale (older than STALE_DAYS, dropped only while
    >= 3 fresh lots remain), outlier_high / outlier_low (see _fences; a price <= 0 is low).
    """
    reasons: dict[int, str] = {}
    seen: set[tuple] = set()
    live: list[int] = []
    for i, p in enumerate(points):
        if p.get("value") is None:
            continue
        key = (p.get("seller") or p.get("indexed") or f"#{i}", round(float(p["value"]), 6))
        if key in seen:
            reasons[i] = "duplicate"
            continue
        seen.add(key)
        live.append(i)

    ages = {i: age_days(points[i].get("indexed"), now) for i in live}
    stale = {i for i in live if ages[i] is not None and ages[i] > STALE_DAYS}
    if len(live) - len(stale) >= 3:
        for i in stale:
            reasons[i] = "stale"
        live = [i for i in live if i not in stale]

    # A price of 0 is never a real ask, and it used to switch the screening off (CR4-3).
    for i in [i for i in live if float(points[i]["value"]) <= 0]:
        reasons[i] = "outlier_low"
    live = [i for i in live if i not in reasons]
    vals = [float(points[i]["value"]) for i in live]
    if len(vals) >= 3:
        lo, hi = _fences(vals)
        kept = []
        for i, v in zip(live, vals):
            if v > hi:
                reasons[i] = "outlier_high"
            elif v < lo:
                reasons[i] = "outlier_low"
            else:
                kept.append(i)
        live = kept

    excluded: dict[str, int] = {}
    for r in reasons.values():
        excluded[r] = excluded.get(r, 0) + 1
    return {"kept": live, "reasons": reasons, "excluded": excluded,
            "stale_kept": sum(1 for i in live if i in stale)}


def _fences(vals: list[float]) -> tuple[float, float]:
    """(low, high) bounds of a credible ask. Tukey's fence in log space, plus caps around an
    anchor: the low quartile while its cap still keeps at least half of the asks (R2-E: one
    seller's 1250-div placeholders over 1-8 div comps), else the median. Anchoring on q1 alone
    let two 1-exalted baits out of five turn every real 5-7 div ask into an "outlier" and the
    estimate into ~1 ex (CR4-3). The low side is fenced the same way from n = 3 on."""
    q1, q3, mid = quantile(vals, 0.25), quantile(vals, 0.75), median(vals)
    spread = max(math.log(q3 / q1), MIN_LOG_SPREAD)
    anchor = q1 if 2 * sum(1 for v in vals if v <= q1 * HIGH_CAP_X_Q1) >= len(vals) else mid
    hi = min(q3 * math.exp(TUKEY_K * spread), anchor * HIGH_CAP_X_Q1)
    lo = max(q1 * math.exp(-TUKEY_K * spread), mid / LOW_CAP_X_MEDIAN)
    return lo, hi


def estimate(values: list[float]) -> dict:
    """low / low_quartile / typical (median) of the screened values."""
    return {"low": min(values), "low_quartile": quantile(values, 0.25),
            "typical": median(values), "based_on": len(values)}


SCREEN_RULE = (f"duplicates (same seller+price) count once; lots older than {STALE_DAYS} days "
               "are dropped while >= 3 fresh ones remain; asks above "
               f"{HIGH_CAP_X_Q1:g}x the low quartile (the median when that would drop half the "
               f"asks), below 1/{LOW_CAP_X_MEDIAN:g} of the median, or outside the log-IQR fence "
               "are outliers")


# -- bulk exchange -----------------------------------------------------------------------------
def screen_offers(offers: list[dict], reference: float | None, lower_is_better: bool = True) -> dict:
    """Split exchange offers into credible ones and bait.

    offers: [{"rate": have per 1 want, "stock": units in stock or None, ...}]. With a reference
    rate (poe.ninja, same units) an offer outside REFERENCE_BAND x reference is excluded: "bait"
    when it is better for the buyer than the market (no one sells at a loss in bulk),
    "overpriced" when worse. Without a reference the centre is the median weighted by stock
    and the band is MAD_K robust deviations in log space (at least x2 either way).
    lower_is_better: True when rate = price paid (the usual direction).
    Returns {"credible": [...], "excluded": [...], "method": str, "centre": float|None}.
    """
    rated = [o for o in offers if o.get("rate")]
    if not rated:
        return {"credible": [], "excluded": [], "method": "no offers", "centre": None}
    if reference:
        centre = reference
        lo_f, hi_f = REFERENCE_BAND
        lo, hi = centre * lo_f, centre * hi_f
        method = f"poe.ninja reference, band x{lo_f:g}-x{hi_f:g}"
    else:
        logs = [math.log(o["rate"]) for o in rated]
        weights = [max(1.0, float(o.get("stock") or 1)) for o in rated]
        c = _weighted_median(logs, weights)
        mad = median(abs(x - c) for x in logs) * 1.4826
        width = max(MAD_K * mad, math.log(2))
        centre, lo, hi = math.exp(c), math.exp(c - width), math.exp(c + width)
        method = "no reference: stock-weighted median, MAD band in log space"
    credible, excluded = [], []
    for o in rated:
        r = o["rate"]
        if lo <= r <= hi:
            credible.append(o)
            continue
        better = r < lo if lower_is_better else r > hi
        excluded.append(dict(o, excluded="bait" if better else "overpriced"))
    return {"credible": credible, "excluded": excluded, "method": method, "centre": centre}


def _weighted_median(xs: list[float], ws: list[float]) -> float:
    pairs = sorted(zip(xs, ws))
    half = sum(ws) / 2
    acc = 0.0
    for x, w in pairs:
        acc += w
        if acc >= half:
            return x
    return pairs[-1][0]


def fill(offers: list[dict], amount: float) -> dict:
    """Walk offers best-first and spend ``amount`` of `have` in whole lots.

    offer: {"pay": units of have per lot, "get": units of want per lot, "stock": want units in
    stock or None}. A lot cannot be split (the site trades in multiples of the listed ratio).
    Returns {"spent", "received", "per_have" (want per 1 have), "unspent", "offers_used"}.
    """
    remaining, received, used = float(amount), 0.0, 0
    for o in sorted(offers, key=lambda o: o["pay"] / o["get"]):
        lots = math.floor(remaining / o["pay"] + 1e-9)
        if o.get("stock") is not None:
            lots = min(lots, math.floor(o["stock"] / o["get"] + 1e-9))
        if lots <= 0:
            continue
        received += lots * o["get"]
        remaining -= lots * o["pay"]
        used += 1
        if remaining < 1e-9:
            break
    spent = amount - remaining
    return {"spent": round(spent, 6), "received": round(received, 6),
            "per_have": round(received / spent, 6) if spent else None,
            "unspent": round(remaining, 6), "offers_used": used}
