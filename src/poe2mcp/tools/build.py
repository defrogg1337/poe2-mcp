"""Build tools backed by a real Path of Building (PoE2) calculation.

Every number comes from PoB running headless (poe2mcp.pob); results carry the PoB version as
`source`. Errors are returned as {"error": ...} so the model can correct its arguments.
"""

from __future__ import annotations

from typing import Any

import httpx

from poe2mcp.http import CircuitOpen, HttpError, SourceDisabled
from poe2mcp.pob import setup
from poe2mcp.pob.codec import CodecError
from poe2mcp.pob.engine import (
    MAX_DPS_LOSS_PCT,
    RANK_MAX_DISTANCE,
    RANK_PASSIVES_BUDGET_S,
    RANK_SUPPORTS_BUDGET_S,
    Metric,
    NodeKind,
    SupportMetric,
    SupportMode,
    engine,
)
from poe2mcp.pob.runtime import PobError
from poe2mcp.pob.setup import PobNotInstalled

# Network failures are caught too: a dead share link or GitHub outage must read as a message
# the agent can relay, not as an opaque tool crash.
_ERRORS = (PobError, CodecError, PobNotInstalled, KeyError, ValueError,
           HttpError, CircuitOpen, SourceDisabled, httpx.HTTPError)
OPTIMISTIC_PREFIX = "FullDPS rests on optimistic config"


async def _run(coro) -> dict:
    try:
        return await coro
    except _ERRORS as e:
        msg = e.args[0] if isinstance(e, KeyError) and e.args else str(e)
        if isinstance(e, httpx.HTTPError):
            msg = f"network error ({type(e).__name__}): {msg}"[:300]
        return {"error": msg}


async def pob_update_status(apply: bool = False, tag: str | None = None) -> dict:
    """check (default) or install+activate a PoB-PoE2 release; the running engine restarts its
    worker on the new checkout at its next call (PobEngine._ensure_worker)."""
    if not apply:
        out = await setup.check_pob_update()
        out["hint"] = ("apply=true installs the latest release (~420 MB download, ~45 MB on disk) and switches "
                       "build_* to it; or run `uv run python -m poe2mcp.pob update` in a terminal")
        return out
    res = await setup.update_pob(tag)
    res["note"] = ("build_* use this PoB from their next call. Golden PoB tests were recorded with v0.23.1; "
                   "after a switch run `uv run pytest -m pob` and compare a known build's numbers")
    return res


async def _optimistic(build_id: str) -> tuple[bool | None, str | None]:
    """(optimistic_config, build_summary's one-line warning). The config check is memoised per
    build state, so after build_load it costs a later build_summary / rank_supports nothing.
    (None, None) when it could not be computed: the caller's result must not fail on it."""
    try:
        s = await engine().summary(build_id)
    except Exception:  # noqa: BLE001 — an extra flag must never turn a good result into an error
        return None, None
    ca = s.get("config_assumptions") or {}
    line = next((w for w in s.get("warnings") or [] if w.startswith(OPTIMISTIC_PREFIX)), None)
    return ca.get("optimistic_config"), line


def flag_load(out: dict, optimistic: bool | None, line: str | None) -> dict:
    """build_load result + optimistic_config flag, and build_summary's warning line if set."""
    if "error" in out or optimistic is None:
        return out
    out["optimistic_config"] = optimistic
    if optimistic and line:
        out.setdefault("warnings", [])
        if line not in out["warnings"]:
            out["warnings"].append(line)
    return out


def flag_rank_supports(out: dict, optimistic: bool | None) -> dict:
    """build_rank_supports result + metric_basis when the base rests on an optimistic config."""
    if "error" in out or not optimistic:
        return out
    out["metric_basis"] = (f"base {out.get('metric')} {out.get('base')} and every pct are computed with the "
                           "build's optimistic config (see build_summary config_assumptions); gains and "
                           "order can differ at a realistic config: set it with build_set_config and re-rank")
    return out


def register(mcp) -> None:
    @mcp.tool()
    async def build_load(source: str, name: str | None = None) -> dict:
        """Load a build into Path of Building; returns build_id (for build_* tools) and a summary.
        source: PoB code, link (pobb.in, poe2db, pastebin, rentry), XML, or "account:<character name>"
        (logged-in account's character; main skill = highest DPS group). maxroll/poe.ninja links are
        not fetched (their terms): paste the PoB code from the page. main_skill_choice: per-group
        DPS; a movement/utility or far weaker exported main skill is switched to the best group.
        optimistic_config=true: FullDPS rests on non-default config (see build_summary)."""
        out = await _run(engine().load(source, name))
        if "error" in out:
            return out
        return flag_load(out, *await _optimistic(out["build_id"]))

    @mcp.tool()
    async def build_summary(build_id: str, detail: bool = False) -> dict:
        """PoB stats of a loaded build: DPS, pools, EHP, max hits, resists, defences, config.
        config_assumptions: options moving FullDPS >= 10% (optimistic_config=true if DPS rests on
        them). clear: main skill's radius (m), projectiles (+ secondary_projectiles of sub-effects such
        as Ice Shot's shards)/chains/pierce, hits/s, movement, dps (that skill's CombinedDPS; dps_basis/
        full_dps say how FullDPS differs) and clear_index (estimate, m²/s, lanes weighted by the damage
        they keep); clear_alt: other damaging groups. detail: skill groups and
        items. Takes a few seconds."""
        return await _run(engine().summary(build_id, detail))

    @mcp.tool()
    async def build_items(build_id: str, slot: str | None = None, with_text: bool = False) -> dict:
        """Equipped items with mods per slot. slot: one slot ("Ring 1").
        with_text: add PoB item_text (editable; build_what_if_item/build_equip_item accept it)."""
        return await _run(engine().items(build_id, slot, with_text))

    @mcp.tool()
    async def build_skills(build_id: str) -> dict:
        """Skill groups and gems with indexes (for build_set_main_skill/rank_supports/set_gem)."""
        return await _run(engine().skills(build_id))

    @mcp.tool()
    async def build_what_if_item(build_id: str, slot: str, item_text: str) -> dict:
        """Stat deltas if item_text were equipped in slot; the build is not changed.
        slot: "Weapon 1", "Helmet", "Body Armour", "Ring 1", "Charm 1", "Flask 1"...
        item_text: copied in game (Ctrl+C), PoB text or a trade listing.
        clear_changes: moved clear numbers (radius_m, projectiles, chains, hits_per_s, clear_index...)."""
        return await _run(engine().what_if_item(build_id, slot, item_text))

    @mcp.tool()
    async def build_what_if_passives(build_id: str, add: list[str | int] | None = None,
                                     remove: list[str | int] | None = None, with_path: bool = True) -> dict:
        """Stat deltas from adding/removing passives (ids or names); the build is not changed.
        with_path: include travel nodes to added nodes, and remove everything PoB's deallocation
        removes with the removed ones (also_removed: e.g. weapon-set passives hanging off them).
        clear_changes: moved clear numbers (radius_m, projectiles, chains, hits_per_s, clear_index...)."""
        return await _run(engine().what_if_passives(build_id, add, remove, with_path))

    @mcp.tool()
    async def build_rank_passives(build_id: str, metric: Metric = "FullDPS", limit: int = 10,
                                  max_distance: int = 6, kinds: list[NodeKind] | None = None,
                                  max_seconds: float = RANK_PASSIVES_BUDGET_S) -> dict:
        """Best unallocated passives by PoB delta of metric per point (with path).
        max_distance: max points away (<= 10). kinds: Normal|Notable|Keystone|Socket|Ascendancy
        (Socket: nearest jewel sockets). max_seconds: budget (1-60; ~60 PoB calcs per second, deterministic;
        partial result flagged). Clear metrics: AreaOfEffectRadius, ProjectileCount, ChainMax,
        PierceCount, ClearIndex, EffectiveMovementSpeedMod (clear metrics add dps_pct_path: the
        main skill's boss DPS change for the path, same recalculation).
        No free points: `respec` lists nodes free to refund, checked across all stats."""
        return await _run(engine().rank_passives(
            build_id, metric, max(1, min(limit, 30)), max(1, min(max_distance, RANK_MAX_DISTANCE)), kinds,
            max(1.0, min(max_seconds, 60.0))))

    @mcp.tool()
    async def build_tree(build_id: str, sockets: int = 5) -> dict:
        """Allocated passive tree: keystones, notables, ascendancy nodes, small-node counts, point
        budget, jewel sockets (filled with jewel mods / empty) and the `sockets` nearest
        unallocated sockets with path; nearest_empty_socket gives the distance to one."""
        return await _run(engine().tree(build_id, max(0, min(sockets, 20))))

    @mcp.tool()
    async def pob_update(apply: bool = False, tag: str | None = None) -> dict:
        """Path of Building engine version: active PoB-PoE2 release vs the latest one.
        apply=true: download and switch to `tag` (default latest; ~420 MB download, slow);
        build_* use it from the next call. An older tag rolls back."""
        try:
            return await pob_update_status(apply, tag)
        except (RuntimeError, ValueError, OSError, httpx.HTTPError) as e:
            return {"error": f"PoB update failed: {type(e).__name__}: {str(e)[:300]}"}

    @mcp.tool()
    async def build_rank_supports(build_id: str, group: int | None = None, metric: SupportMetric = "auto",
                                  limit: int = 10, mode: SupportMode = "auto", index: int | None = None,
                                  max_price_divine: float | None = None,
                                  max_seconds: float = RANK_SUPPORTS_BUDGET_S,
                                  max_dps_loss_pct: float | None = MAX_DPS_LOSS_PCT) -> dict:
        """Best support gems for a skill group (default main) by PoB delta of metric. Takes 2-12 s.
        metric auto: minion CombinedDPS / FullDPS / group CombinedDPS; clear metrics: AreaOfEffectRadius,
        ProjectileCount, ChainMax, PierceCount, ClearIndex. mode auto: replace when the
        group has 5 supports, else add. index: only replace that gem (see build_skills).
        `conditional`: gains needing conditions PoB can't check, or lineage gems unpriced/> 1 div;
        max_price_divine drops lineage gems above it. Clear metrics: each gain has dps_pct (the
        skill's boss DPS change, same recalculation); `replace` = best clear gain costing at most
        max_dps_loss_pct DPS (equal gains: the slot costing least DPS); costlier swaps go to
        over_dps_budget (null: no limit)."""
        loss = None if max_dps_loss_pct is None else max(0.0, min(float(max_dps_loss_pct), 100.0))
        out = await _run(engine().rank_supports(build_id, group, metric, max(1, min(limit, 30)), mode, index,
                                                max_price_divine, max(1.0, min(max_seconds, 120.0)), loss))
        if "error" in out:
            return out
        return flag_rank_supports(out, (await _optimistic(build_id))[0])

    @mcp.tool()
    async def build_config_options(build_id: str, filter: str | None = None, limit: int = 30) -> dict:
        """PoB config options matching filter (key/label substring): type, value, default, allowed.
        presetBossSkills presets are PoE1 bosses, not usable for PoE2."""
        return await _run(engine().config_options(build_id, filter, max(1, min(limit, 200))))

    @mcp.tool()
    async def build_set_config(build_id: str, key: str, value: Any = None) -> dict:
        """Set a PoB config option (e.g. enemyIsBoss, usePowerCharges); null = PoB default.
        0/false are kept. Changes the build (build_undo); returns summary and stat changes."""
        return await _run(engine().set_config(build_id, key, value))

    @mcp.tool()
    async def build_set_main_skill(build_id: str, group: int, skill: int | None = None,
                                   part: int | None = None) -> dict:
        """Set the main skill group (optionally active `skill` and `part`). Changes the build."""
        return await _run(engine().set_main_skill(build_id, group, skill, part))

    @mcp.tool()
    async def build_equip_item(build_id: str, slot: str, item_text: str) -> dict:
        """Equip item_text in slot (slots as in build_what_if_item). Changes the build."""
        return await _run(engine().equip_item(build_id, slot, item_text))

    @mcp.tool()
    async def build_allocate_passives(build_id: str, nodes: list[str | int], deallocate: bool = False) -> dict:
        """Allocate passives with path (ids/names) or remove (deallocate). Changes the build.
        Lists every node added (path ones marked) or removed (also_deallocated: nodes PoB drops
        because they connect only through a removed one, with their weapon set). The character
        level is kept (level_note if PoB's Auto level mode would have moved it)."""
        e = engine()
        return await _run(e.dealloc_passives(build_id, nodes) if deallocate else e.alloc_passives(build_id, nodes))

    @mcp.tool()
    async def build_add_gem(build_id: str, name: str, group: int | None = None, level: int | None = None,
                            quality: int | None = None, new_group: bool = False) -> dict:
        """Add a gem to skill group `group` (default main) or a new group. Changes the build."""
        return await _run(engine().add_gem(build_id, name, "new" if new_group else group, level, quality))

    @mcp.tool()
    async def build_set_gem(build_id: str, group: int, index: int, name: str | None = None,
                            level: int | None = None, quality: int | None = None,
                            enabled: bool | None = None, remove: bool = False) -> dict:
        """Edit gem `index` of `group`: replace (name), level, quality, enabled, remove.
        Changes the build."""
        return await _run(engine().set_gem(build_id, group, index, name, level, quality, enabled, remove))

    @mcp.tool()
    async def build_undo(build_id: str) -> dict:
        """Revert the last change made by a build_set_*/equip/allocate/gem tool."""
        return await _run(engine().undo(build_id))

    @mcp.tool()
    async def build_export(build_id: str) -> dict:
        """PoB import code of the build's current state."""
        return await _run(engine().export(build_id))
