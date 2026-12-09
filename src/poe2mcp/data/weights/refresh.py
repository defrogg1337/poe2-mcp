"""One entry point that refreshes every weight source (CLI, data_refresh tool), and the
re-match step the ingest runs after rebuilding `mods`."""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import httpx

from poe2mcp import config, db
from poe2mcp.data.weights import craftofexile, match, poe2db, store
from poe2mcp.http import CircuitOpen, HttpClient, HttpError

log = logging.getLogger(__name__)

ALL_SOURCES = (poe2db.SOURCE_ID, craftofexile.SOURCE_ID)

REFRESH_HINT = ("refresh estimated mod weights: data_refresh(only='weights') or "
                "`uv run python -m poe2mcp.data.weights --all` (~5 min, poe2db + Craft of Exile)")


def rematch_all(conn: sqlite3.Connection, sources: tuple[str, ...] = ALL_SOURCES) -> dict:
    """Re-match the staged rows of every source to game.db mod ids and republish them (no
    network). The ingest calls this after rebuilding `mods`: a source left out would keep
    the previous patch's mod ids. Flags published weights sampled for another patch."""
    store.ensure(conn)
    out: dict = {"sources": {}}
    for src in sources:
        out["sources"][src] = {"match": match.rematch(conn, src), "publish": store.publish(conn, src)}
    if poe2db.SOURCE_ID in sources and craftofexile.SOURCE_ID in sources:
        out["agreement"] = store.agreement(conn, poe2db.SOURCE_ID, craftofexile.SOURCE_ID)
    st = store.status(conn)
    if st["stale"]:
        out["stale"] = {"active_version": st["active_version"], "sampled_patches": st["stale_patches"],
                        "hint": REFRESH_HINT}
    return out


async def refresh_all(db_path: Path = config.GAME_DB, *, sources: tuple[str, ...] = ALL_SOURCES,
                      classes: list[str] | None = None, fetch: bool = True,
                      http: HttpClient | None = None, force: bool | None = None) -> dict:
    """Fetch, stage, match to game.db mods and publish every source.

    Responses are cached 7 days. force=None (default) bypasses that cache for a source whose
    staged pages were sampled under another game patch than game.db now holds — otherwise
    the first refresh after a patch would re-publish the old patch's cached pages; force=True
    always bypasses it, False never. With fetch=False only re-matches what is staged (no
    network). `classes` limits poe2db to some class pages. Raises ValueError for unknown
    poe2db class pages; network failures are reported per source.
    """
    report: dict = {"db": str(db_path), "sources": {}}
    conn = db.connect(db_path)
    try:
        store.ensure(conn)
        fetched: dict[str, tuple[list[poe2db.PageResult], bool]] = {}
        for src in sources if fetch else ():
            if src not in ALL_SOURCES:
                raise ValueError(f"unknown weight source {src!r}; known: {ALL_SOURCES}")
            entry: dict = {}
            report["sources"][src] = entry
            if force is None:
                bypass, entry["cache"] = store.needs_refetch(conn, src)
            else:
                bypass, entry["cache"] = force, "HTTP cache bypassed (force)" if force else "cache allowed"
            try:
                if src == poe2db.SOURCE_ID:
                    pages = await poe2db.scrape_all(classes, http, force=bypass)
                    fetched[src] = (pages, False)
                    entry["attribution"] = poe2db.ATTRIBUTION
                else:
                    pages, unmapped = await craftofexile.fetch(http, force=bypass)
                    fetched[src] = (pages, True)
                    entry["attribution"] = craftofexile.ATTRIBUTION
                    entry["unmapped_bases"] = unmapped
            except (HttpError, CircuitOpen, httpx.HTTPError) as e:
                entry["error"] = f"{type(e).__name__}: {e}"
                log.warning("weights %s: %s", src, entry["error"])
                continue
            entry["pages"] = len(pages)
            entry["pages_from_cache"] = sum(p.from_cache for p in pages)
            entry["page_errors"] = {p.page: p.error for p in pages if p.error}
            entry["rows"] = sum(len(p.rows) for p in pages)
            entry["sampled"] = sum(p.sampled for p in pages)

        fetched_at = datetime.now(UTC).isoformat(timespec="seconds")
        for src, (pages, replace) in fetched.items():
            store.save_pages(conn, src, pages, fetched_at, replace_source=replace)
        res = rematch_all(conn, sources)
    finally:
        conn.close()
    for src, part in res.pop("sources").items():
        report["sources"].setdefault(src, {}).update(part)
    report.update(res)
    return report
