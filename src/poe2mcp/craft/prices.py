"""Currency prices for plan costs.

The real implementation lives in poe2mcp.prices (another workstream); it is imported lazily so
the craft engine works without it. Without any price, plans are costed in "uses" (1 per item).

Why this module is careful (scenario S3, craft_plan run 31): lookups used to run all at once
under one 20 s `wait_for`. On a cold cache poe.ninja is rate limited (1 request / 2 s) and every
name poe.ninja does not list (the base "Gold Ring", some omens) walked all 14 categories, several
lookups fetching the same category in parallel; the timeout then threw away EVERY price, Chaos
and Exalted included. Now: one lookup at a time inside the item's own category (the overview is
memoised after the first hit, so the rest are free), a per-call deadline that keeps whatever was
priced, explicit reasons for every unpriced item, and an explicit unit (exalted by default —
what the PoE2 economy is quoted in).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from dataclasses import dataclass, field
from typing import Protocol

log = logging.getLogger(__name__)

UNITS = ("exalted", "divine", "chaos")


class PriceProvider(Protocol):
    async def price_of(self, name: str, category: str | None = None) -> dict | None:
        """{'exalted': float, 'divine': float, 'chaos': float, 'match': 'exact', ...} or None."""


class _FunctionProvider:
    def __init__(self, fn):
        self.fn = fn

    async def price_of(self, name: str, category: str | None = None) -> dict | None:
        res = self.fn(name, category=category) if category else self.fn(name)
        if inspect.isawaitable(res):
            res = await res
        return res


_STATE: dict = {"override": False, "provider": None}


def set_price_provider(provider: PriceProvider | None) -> None:
    """Force a provider (or None = no prices). Used by tests and callers with their own prices."""
    _STATE.update(override=True, provider=provider)


def reset_price_provider() -> None:
    _STATE.update(override=False, provider=None)


def get_price_provider() -> PriceProvider | None:
    if _STATE["override"]:
        return _STATE["provider"]
    try:
        from poe2mcp.prices.api import price_of
    except ImportError:
        return None
    return _FunctionProvider(price_of)


@dataclass
class PriceTable:
    """Prices of plan items in one unit, with the reason for every missing one."""

    unit: str
    values: dict[str, float] = field(default_factory=dict)
    source: dict[str, str] = field(default_factory=dict)        # name -> "user" | "poe.ninja"
    missing: dict[str, str] = field(default_factory=dict)       # name -> why unpriced
    divine_in_unit: float | None = None                         # 1 divine expressed in `unit`
    league: str | None = None
    fetched_at: str | None = None
    units_day: dict[str, float | None] = field(default_factory=dict)   # live prices only
    thin: set[str] = field(default_factory=set)                 # a few trades set the price

    def get(self, name: str) -> float | None:
        return self.values.get(name)

    def is_thin(self, name: str) -> bool:
        return name in self.thin

    def describe(self, names) -> dict:
        out = {}
        for n in names:
            if n not in self.values:
                continue
            d = {"price": round(self.values[n], 4), "source": self.source.get(n)}
            if n in self.units_day and self.units_day[n] is not None:
                d["units_day"] = round(self.units_day[n], 2)
            if n in self.thin:
                d["thin"] = True
            out[n] = d
        return out


# A handful of trades sets the poe.ninja price: under 3 units per day, or (for items worth at
# least THIN_PRICE_DIV) under 0.5 divine traded per day. Cheap staples trade far below 0.5
# divine a day in value while changing hands thousands of times (Orb of Augmentation: 1 750
# units/day), so the value rule alone flagged nearly every plan (audit CR3-07).
THIN_VOLUME_DIV = 0.5
THIN_UNITS = 3.0
THIN_PRICE_DIV = 0.05


def _thin_info(res: dict) -> tuple[float | None, bool | None]:
    """(units traded per day, thin?) of a poe.ninja price; (None, None) when the volume is not
    in divine (the thin rule is defined on divine volume)."""
    vol, div = res.get("volume"), res.get("divine")
    if res.get("volume_unit", "divine") != "divine" or vol is None:
        return None, None
    units = vol / div if vol and div else None
    if not vol or units is None:
        return units, True
    thin = units < THIN_UNITS or (div >= THIN_PRICE_DIV and vol < THIN_VOLUME_DIV)
    return units, thin


# poe.ninja overview type per rules family (verified 2026-12-08 against the live overviews:
# bones under Abyss, Fluxes under Expedition, Liquid emotions under Delirium, Alloys under
# Verisium). Searching 'Currency' for them returned nothing (audit CR7-1).
FAMILY_CATEGORY = {"essence": "Essences", "catalyst": "Breach", "desecration_bone": "Abyss",
                   "liquid_emotion": "Delirium", "alloy": "Verisium"}
_WORD_CATEGORY = (("jawbone", "Abyss"), ("collarbone", "Abyss"), ("cranium", "Abyss"),
                  ("vertebrae", "Abyss"), (" rib", "Abyss"), ("flux", "Expedition"),
                  ("liquid ", "Delirium"), ("alloy", "Verisium"), ("catalyst", "Breach"))


def category_for(name: str, family: str | None = None) -> str:
    """poe.ninja category of a crafting item (searching only there avoids walking every
    category for names poe.ninja does not list)."""
    low = " " + name.lower()
    if low.startswith(" omen of"):
        return "Ritual"
    if family in FAMILY_CATEGORY:
        return FAMILY_CATEGORY[family]
    if "essence of" in low:
        return "Essences"
    for word, cat in _WORD_CATEGORY:
        if word in low:
            return cat
    return "Currency"


async def fetch_prices(names: list[str], provider: PriceProvider | None, unit: str = "exalted",
                       user: dict[str, float] | None = None, families: dict[str, str] | None = None,
                       timeout: float = 10.0) -> PriceTable:
    """Prices of `names` in `unit`: user-given first (assumed to be in `unit`), then live.

    Only exact name matches are accepted: a fuzzy match prices a different item (Greater vs
    base Orb, "Essence of the Body" vs "Essence of the Mind"). Never raises."""
    if unit not in UNITS:
        raise ValueError(f"unknown price unit {unit!r}; use one of {', '.join(UNITS)}")
    table = PriceTable(unit=unit)
    user = user or {}
    want = list(dict.fromkeys(names))
    for n in want:
        if user.get(n) is not None:
            table.values[n] = float(user[n])
            table.source[n] = "user"
    todo = [n for n in want if n not in table.values]
    if provider is None or not todo:
        # everything user-priced (SSF / own prices): no network for a divine rate either
        for n in todo:
            table.missing[n] = "no live price source"
        if "Divine Orb" in table.values:
            table.divine_in_unit = table.values["Divine Orb"]
        elif unit == "divine":
            table.divine_in_unit = 1.0
        return table
    deadline = time.monotonic() + timeout
    # Divine Orb first: the divine rate makes every cost readable in both units.
    for n in ["Divine Orb"] + todo:
        left = deadline - time.monotonic()
        if left <= 0:
            if n in todo and n not in table.values:
                table.missing[n] = "price lookup timed out (poe.ninja slow or rate limited)"
            continue
        try:
            res = await asyncio.wait_for(
                provider.price_of(n, category=category_for(n, (families or {}).get(n))), left)
        except TimeoutError:
            table.missing.setdefault(n, "price lookup timed out (poe.ninja slow or rate limited)")
            continue
        except Exception as e:  # noqa: BLE001 — a price failure must not break a plan
            log.info("price_of(%s) failed: %s", n, e)
            table.missing.setdefault(n, f"price lookup failed: {type(e).__name__}")
            continue
        val = res.get(unit) if res else None
        if not res or res.get("match", "exact") != "exact" or val is None:
            if n in todo:
                closest = f" (closest listing: {res['name']})" if res and res.get("name") else ""
                table.missing[n] = "not listed on poe.ninja" + closest
            continue
        if n == "Divine Orb":
            table.divine_in_unit = float(val)
            table.league = res.get("league")
            table.fetched_at = res.get("fetched_at")
        if n in todo:
            table.values[n] = float(val)
            table.source[n] = "poe.ninja"
            units, thin = _thin_info(res)
            table.units_day[n] = units
            if thin:
                table.thin.add(n)
    if table.divine_in_unit is None and unit == "divine":
        table.divine_in_unit = 1.0
    if table.divine_in_unit is None and "Divine Orb" in table.values:
        table.divine_in_unit = table.values["Divine Orb"]
    return table
