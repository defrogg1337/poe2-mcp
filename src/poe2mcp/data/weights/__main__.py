"""CLI: fetch estimated mod weights, match them to game.db mods and publish.

  uv run python -m poe2mcp.data.weights --all                 # poe2db (78 pages, ~5 min) + Craft of Exile
  uv run python -m poe2mcp.data.weights                       # poe2db only, all class pages
  uv run python -m poe2mcp.data.weights --classes Rings,Amulets
  uv run python -m poe2mcp.data.weights --rematch-only        # no network: re-match staged rows
  uv run python -m poe2mcp.data.weights --all --force         # ignore the 7-day HTTP cache

Class names are poe2db page slugs as linked from https://poe2db.tw/us/Modifiers
(Rings, Gloves_str_dex, One_Hand_Maces, Ruby, ...). Responses are cached for 7 days; the cache
is bypassed automatically when game.db holds another patch than the staged pages were sampled
under (first refresh after a patch), and always with --force.
Exit codes: 0 ok, 1 a source or page failed, 2 bad arguments, 3 game.db has no mods yet
(run `uv run poe2mcp-ingest` first, otherwise nothing can be matched).
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
from pathlib import Path

from poe2mcp import config, db, http
from poe2mcp.data.weights import poe2db
from poe2mcp.data.weights.refresh import ALL_SOURCES, refresh_all


async def _run(db_path: Path, sources: tuple[str, ...], classes: list[str] | None, fetch: bool,
               force: bool | None) -> dict:
    try:
        return await refresh_all(db_path, sources=sources, classes=classes, fetch=fetch, force=force)
    finally:
        await http.client().aclose()


def _mods_indexed(db_path: Path) -> int:
    if not db_path.exists():
        return 0
    conn = db.connect(db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM mods").fetchone()[0]
    except sqlite3.OperationalError:
        return 0
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m poe2mcp.data.weights", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--all", action="store_true", help="all sources (poe2db + Craft of Exile)")
    ap.add_argument("--classes", help="comma-separated poe2db page slugs (default: all)")
    ap.add_argument("--rematch-only", action="store_true", help="skip fetching; re-match and publish")
    ap.add_argument("--db", type=Path, default=config.GAME_DB, help="game.db path")
    ap.add_argument("--force", action="store_true",
                    help="bypass the 7-day HTTP cache (default: automatic after a game-patch change)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    sources = ALL_SOURCES if (args.all or args.rematch_only) else (poe2db.SOURCE_ID,)
    classes = [c.strip() for c in args.classes.split(",") if c.strip()] if args.classes else None
    try:
        report = http.run(_run(args.db, sources, classes, not args.rematch_only,
                               True if args.force else None))
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    print(json.dumps(report, indent=1, ensure_ascii=False))
    if not _mods_indexed(args.db):
        print("game.db has no mods: run `uv run poe2mcp-ingest` (or the data_refresh tool) first;"
              " the fetched weights stay staged and are matched on the next run", file=sys.stderr)
        return 3
    failed = [s for s in report["sources"].values() if s.get("error") or s.get("page_errors")]
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
