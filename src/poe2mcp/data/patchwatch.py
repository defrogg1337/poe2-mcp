"""Detect upstream data updates and re-ingest on demand (no background threads).

check_updates() compares the versions stored in game.db meta with what upstream serves now:
  repoe     — version in the <title> of repoe-fork.github.io/poe2/
  pob_data  — PoB-PoE2 version in the <title> of the pob-data mirror (unique texts)
  tree      — latest commit of grindinggear/poe2-skilltree-export
  dat_schema— latest commit of poe-tool-dev/dat-schema (informational: it moves first when a
              patch changes the file formats, i.e. RePoE is about to change)
Callers decide when to call it (data_status tool, server start); results are cached by the
HTTP layer for a few minutes so repeated status calls do not hit GitHub.
"""

from __future__ import annotations

from pathlib import Path

from poe2mcp import config, db
from poe2mcp.data import schema
from poe2mcp.data.ingest import fetch
from poe2mcp.data.ingest.pipeline import read_meta, run_ingest

CHECK_TTL_S = 600.0


def _stored(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    conn = db.connect(path)
    try:
        schema.ensure(conn)
        return read_meta(conn)
    finally:
        conn.close()


async def check_updates(path: Path | None = None) -> dict:
    """{"sources": {name: {current, latest, stale}}, "stale_parts": [...], "errors": {...}}."""
    meta = _stored(path or config.GAME_DB)
    out: dict = {"sources": {}, "stale_parts": [], "errors": {}}

    async def probe(name: str, current: str | None, coro, part: str | None):
        try:
            latest = await coro
        except Exception as e:  # noqa: BLE001 — an unreachable upstream is a status, not a crash
            out["errors"][name] = f"{type(e).__name__}: {e}"
            return
        stale = current != latest
        out["sources"][name] = {"current": current, "latest": latest, "stale": stale}
        if stale and part and part not in out["stale_parts"]:
            out["stale_parts"].append(part)

    await probe("repoe", meta.get("repoe_version"), fetch.repoe_version(CHECK_TTL_S), "repoe")
    # PoB unique texts are ingested together with RePoE.
    await probe("pob_data", meta.get("pob_data_version"), fetch.pob_data_version(CHECK_TTL_S), "repoe")

    async def tree_version():
        return (await fetch.latest_commit(fetch.TREE_FEED, CHECK_TTL_S)).version
    await probe("tree", meta.get("tree_version"), tree_version(), "tree")

    try:
        c = await fetch.latest_commit(fetch.DAT_SCHEMA_FEED, CHECK_TTL_S)
        out["sources"]["dat_schema"] = {"latest_commit": c.sha[:7], "title": c.title, "date": c.date,
                                        "note": "informational; a new commit often precedes a RePoE update"}
    except Exception as e:  # noqa: BLE001
        out["errors"]["dat_schema"] = f"{type(e).__name__}: {e}"
    out["stale"] = bool(out["stale_parts"])
    return out


async def refresh_if_stale(path: Path | None = None) -> dict:
    """Re-ingest only the stale parts. Returns the check plus the ingest summary (if any)."""
    check = await check_updates(path)
    result: dict = {"check": check, "ingest": {}}
    for part in check["stale_parts"]:
        result["ingest"][part] = await run_ingest(only=part, path=path)
    return result
