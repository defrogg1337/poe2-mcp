"""Advisor tools: what to farm with this build, boss readiness, next progression steps, gaps,
and how smoothly the build clears a given map (map_clear, advisor.mapsim).

Stats come from a loaded PoB build (build_id) and/or numbers the user gives (stats={...});
user numbers override PoB. Strategies/bosses/checklists are curated content with rough
thresholds: every item carries id, patch, confidence, url and where its numbers come from.
The patch advised for is the live one (poe2mcp.patch.live_patch) unless patch= / league_start=
asks for another.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime

import httpx

from poe2mcp import http
from poe2mcp.advisor import advise, gaps, mapsim
from poe2mcp.advisor.model import active_patch, load_catalog, target_patch

SSF_NO_PRICES = "ssf: entry items are not priced (no trade in SSF)"


class _BadArgs(ValueError):
    """A short, user-facing argument error (returned as {"error": ...}, not a traceback)."""


def _today() -> date:
    """The date the tools advise for (one place, so tests can freeze it)."""
    return datetime.now(UTC).date()


async def _prepare(build_id, stats, extra: dict | None = None, patch: str | None = None,
                   league_start: bool | None = None):
    merged = dict(stats or {})
    for k, v in (extra or {}).items():
        if v is not None:
            merged[k] = v
    catalog = load_catalog()
    try:
        known = {e.patch for e in (*catalog.strategies, *catalog.bosses, *catalog.progression)}
        p = target_patch(active_patch(), patch, league_start, known, today=_today())
    except ValueError as e:
        raise _BadArgs(str(e)) from None
    s, info = await advise.resolve_stats(build_id, merged or None)
    return catalog, s, p, info


async def _attach_prices(out: dict, ids: list[str], catalog, max_entries: int = 6,
                         with_rows: bool = True) -> None:
    """Entry cost per shown strategy/boss: every item the entry names (all 3 Crisis Fragments,
    not one), priced on poe.ninja and summed with a breakdown. with_rows=False (farm lists)
    keeps only the totals; the price provenance is given once."""
    costs, prov = [], None
    for i in ids[:max_entries]:
        e = catalog.find(i)
        items = gaps.entry_items(e) if e else []
        if items:
            try:
                rows = await gaps.price_items(items, max_items=len(items))
            except (http.HttpError, http.CircuitOpen, http.SourceDisabled, httpx.HTTPError, OSError) as ex:
                # The advice stands without prices: degrade, never fail the whole tool.
                rows = [{"item": x["item"], "price": None, "error": f"price unavailable: {str(ex)[:100]}"}
                        for x in items]
            prov = prov or next(({"source": r["source"], "league": r.get("league"),
                                  "fetched_at": r.get("fetched_at")} for r in rows if r.get("source")), None)
            cost = {"for": e.id, **gaps.cost_total(rows, gaps.current_route_note(e))}
            if with_rows:
                cost["items"] = rows
            costs.append(cost)
    out["entry_costs"] = costs
    if prov and not with_rows:
        out["entry_prices"] = prov
    if not costs:
        out["entry_costs_note"] = "no fragment/key/tablet names found in these entries"


def _err(e: Exception) -> dict:
    return {"error": str(e)}


async def _game_data(fetch: bool = True):
    """(GameData, None) or (None, why): game.db + DefaultMonsterStats (fetched once, then on disk)."""
    from poe2mcp.data import monsters
    return await monsters.load(fetch=fetch)


def _strs(v) -> list[str]:
    """A list argument the model may also send as one string (one item per line)."""
    if v is None:
        return []
    if isinstance(v, str):
        return [x for x in (p.strip() for p in v.splitlines()) if x]
    return [str(x) for x in v if str(x).strip()]


def register(mcp) -> None:
    @mcp.tool()
    async def farm_advice(build_id: str | None = None, stats: dict | None = None,
                          playstyle: str | None = None, atlas_progress: str | None = None,
                          budget_divine: float | None = None, limit: int = 5,
                          detail: bool = False, price_entry: bool = False,
                          patch: str | None = None, league_start: bool = False,
                          level: int | None = None, hardcore: bool = False, ssf: bool = False) -> dict:
        """What the build can farm now, what is almost reachable, and what to improve next.
        build_id (build_load) and/or stats overriding it, e.g. {dps: '600k', life: 4500, es: 0,
        res: {fire: 75, ...}, level: 88} (PoB names work too). playstyle: clear|bossing.
        atlas_progress: 'T15', 'half atlas', 'pinnacle'... (else guessed from level).
        patch: '0.5'|'1.0' (default live); league_start: newest league. limit: total strategies.
        detail: more for the first 2. hardcore: stricter defence margins + warnings;
        ssf: no trade-dependent advice (no buy routes, prices or returns). Defences: build_gaps."""
        try:
            catalog, s, p, info = await _prepare(build_id, stats, {"atlas_progress": atlas_progress,
                                                                   "level": level}, patch, league_start)
        except _BadArgs as e:
            return _err(e)
        out = advise.farm_advice(catalog, s, p, info, playstyle=playstyle,
                                 atlas_progress=atlas_progress, budget_divine=budget_divine,
                                 limit=max(1, min(limit, 15)), detail=detail, league_start=league_start,
                                 today=_today(), hardcore=hardcore, ssf=ssf)
        if mapsim.has_profile(s):
            data, why = await _game_data()
            if data is not None:
                mapsim.annotate(out, catalog, mapsim.realistic(s), data, hardcore=hardcore,
                                atlas_progress=atlas_progress)
            else:
                out.setdefault("notes", []).append(f"clear verdicts skipped: {why}")
        if price_entry and (ssf or (out.get("mode") or {}).get("ssf")):
            out["entry_costs_note"] = SSF_NO_PRICES
        elif price_entry:
            await _attach_prices(out, [x["id"] for x in out["farm_now"] + out["almost_ready"]
                                       + out["next_tier"]], catalog, with_rows=False)
        return advise.fit(out)

    @mcp.tool()
    async def map_clear(build_id: str | None = None, stats: dict | None = None, tier: int | str | None = None,
                        area_level: int | None = None, map_mods: list[str] | str | None = None,
                        tablets: list[str] | str | None = None, juice: list[str] | str | None = None,
                        hardcore: bool = False) -> dict:
        """How smoothly the build clears a map: per rarity monster life, hits to kill with the main
        skill's average hit, pack/rare time, coverage (clear_index) vs density, map mods that
        conflict with the build, verdict smooth/ok/slow/dangerous with reasons and what to change.
        All numbers are estimates (game-data monster stats, PoB clear profile).
        tier: waystone tier 1-16 ('T15' works), or area_level. map_mods: waystone mods as ids
        (MapPlayerMaximumResists4), text ('-10% maximum Player Resistances', '+40% monster life',
        RU works; '-max res' without a number = game-data mid-roll, labelled) or the pasted
        waystone tooltip (tier, pack size, magic/rare, revives read from it). Mods not understood
        are listed in unknown and lower `confidence`. Always returns a `safety` block.
        tablets: 'Breach Tablet', tablet mod ids or text. juice: mechanics (Breach, Delirium,
        Ritual, Abyss, Expedition), atlas nodes (Rising Pyre) or a farm strategy id.
        build_id/stats as in farm_advice; stats.clear={avg_hit, hits_per_s, radius_m, ...} works
        without PoB."""
        if isinstance(tier, str):
            digits = re.sub(r"\D", "", tier)
            if not digits:
                return {"error": f"tier {tier!r} is not a waystone tier: use 1-16, e.g. 15 or 'T15'"}
            tier = int(digits)
        mods = _strs(map_mods)
        if tier is None and area_level is None and not juice and not mapsim.tooltip_level(mods):
            return {"error": "give tier (waystone tier, e.g. 15) or area_level (e.g. 79), or paste the "
                             "waystone tooltip (it names the tier)"}
        s, info = await advise.resolve_stats(build_id, stats)
        data, why = await _game_data()
        if data is None:
            return {"error": why}
        catalog = load_catalog()
        out = mapsim.run(data, mapsim.realistic(s), tier=tier, area_level=area_level,
                         map_mods=mods, tablets=_strs(tablets), juice=_strs(juice),
                         hardcore=hardcore, catalog=catalog)
        if "error" not in out:
            out["stats_source"] = info["source"]
            for k in ("error", "hint"):
                if k in info:
                    out[f"stats_{k}"] = info[k]
        return mapsim.fit(out)

    @mcp.tool()
    async def boss_readiness(boss: str | None = None, build_id: str | None = None,
                             stats: dict | None = None, price_entry: bool = False,
                             patch: str | None = None, hardcore: bool = False, ssf: bool = False) -> dict:
        """Is the build ready for a boss: per-requirement pass/fail, verdict, mechanics, entry,
        and time_to_kill (boss life / DPS, seconds; unavoidable hits vs PoB max hit) where the
        boss's life is curated. A boss with no curated DPS/life bar is never 'ready': it is judged
        on level-scaled floors (give level, life/es, dps). boss (required): name or id ('xesht',
        'arbiter of ash'). build_id/stats/patch/hardcore/ssf as in farm_advice.
        price_entry: price one attempt's entry items (not with ssf)."""
        if not boss or not str(boss).strip():
            return {"error": "boss is required: e.g. boss='xesht' or boss='arbiter of ash'"}
        try:
            catalog, s, p, info = await _prepare(build_id, stats, patch=patch)
        except _BadArgs as e:
            return _err(e)
        out = advise.boss_readiness(catalog, s, p, boss, info, hardcore=hardcore, ssf=ssf)
        if price_entry and ssf and "boss" in out:
            out["entry_costs_note"] = SSF_NO_PRICES
        elif price_entry and "boss" in out:
            await _attach_prices(out, [out["boss"]["id"]], catalog)
            if out["entry_costs"]:
                out["entry_cost"] = out.pop("entry_costs")[0]
                out.pop("entry_items", None)        # the priced rows repeat them
        return advise.fit(out)

    @mcp.tool()
    async def progression_next(build_id: str | None = None, stats: dict | None = None,
                               atlas_progress: str | None = None, level: int | None = None,
                               patch: str | None = None, league_start: bool = False,
                               hardcore: bool = False, ssf: bool = False) -> dict:
        """Checklist for the current and next game stage: gear targets, build vs stage bars.
        atlas_progress: 'T11', 'campaign act 3'... Other args as in farm_advice."""
        try:
            catalog, s, p, info = await _prepare(build_id, stats, {"atlas_progress": atlas_progress,
                                                                   "level": level}, patch, league_start)
        except _BadArgs as e:
            return _err(e)
        return advise.progression_next(catalog, s, p, info, atlas_progress, league_start=league_start,
                                       today=_today(), hardcore=hardcore, ssf=ssf)

    @mcp.tool()
    async def build_gaps(build_id: str | None = None, stats: dict | None = None,
                         atlas_progress: str | None = None, level: int | None = None,
                         patch: str | None = None, league_start: bool = False,
                         hardcore: bool = False, ssf: bool = False) -> dict:
        """Build deficits for its stage and the next: res, life+ES pool, DPS, max hit, spirit, tips.
        No PoB what-if (use build_what_if_*). build_id/stats/atlas_progress/level/patch/league_start/
        hardcore/ssf as in farm_advice (hardcore: the same x1.5 pool margins)."""
        try:
            catalog, s, p, info = await _prepare(build_id, stats, {"atlas_progress": atlas_progress,
                                                                   "level": level}, patch, league_start)
        except _BadArgs as e:
            return _err(e)
        return advise.build_gaps(catalog, s, p, info, atlas_progress, today=_today(), hardcore=hardcore, ssf=ssf)
