"""Schema and persistence for estimated mod weights (game.db).

`mod_weights_estimated` is the contract table (docs/DATA_CONTRACT.md). Scraped rows are first
staged in `mod_weights_raw` with their match result, so that rows fetched before the ingest
filled `mods` (or rows that did not match) are re-matched on the next run without re-fetching.
Publishing rebuilds a source's slice of `mod_weights_estimated` from the staging table.

base_tag format (shared by all sources): "<item class>" or "<item class>:<variant>".
  * item class = game.db base_items.item_class (= poe2db ItemClassesCode): "Ring", "Gloves", ...
  * variant = a RePoE base tag that splits the class ("Gloves:str_dex_armour",
    "Wand:fire_implicit_skill") or the base name of single-base pages ("Jewel:Ruby").
Weights differ per class *and* variant, so a plain RePoE tag such as "str_dex_armour" would be
ambiguous across gloves/boots/helmets/body armours. Consumers look a base up most specific
first: "<class>:<variant tag the base has>", then "<class>:<base name>", then "<class>".
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from datetime import date

from poe2mcp import db
from poe2mcp.data.weights.poe2db import PageResult
from poe2mcp.patch import RELEASES

COMPONENT = "weights"
SCHEMA_VERSION = 2          # v2: values_json for tier rows (Craft of Exile)
CONFIDENCE = "estimated"

# The staging table is re-derivable from the 7-day HTTP cache, so a version bump drops it.
# mod_weights_estimated is never dropped here (the ingest schema also creates it).
DDL = """
DROP TABLE IF EXISTS mod_weights_raw;
CREATE TABLE IF NOT EXISTS mod_weights_estimated(
  mod_id TEXT, base_tag TEXT, weight REAL,
  source TEXT,
  sampled_patch TEXT, confidence TEXT, fetched_at TEXT,
  PRIMARY KEY(mod_id, base_tag, source)
);
CREATE TABLE mod_weights_raw(
  source TEXT NOT NULL,
  page TEXT NOT NULL,             -- poe2db page slug | Craft of Exile base name
  item_class TEXT,
  base_tag TEXT NOT NULL,
  generation_type TEXT,
  name TEXT,                      -- affix name (poe2db) | mod template (Craft of Exile)
  level INTEGER,
  families_json TEXT,
  spawn_tags_json TEXT,
  text TEXT,
  values_json TEXT,               -- tier values (Craft of Exile); NULL for poe2db rows
  weight REAL,                    -- NULL for placeholder rows
  weight_kind TEXT,               -- sampled | placeholder
  fetched_at TEXT,
  mod_id TEXT,                    -- NULL until matched
  match_method TEXT               -- how mod_id was found, or ambiguous/unmatched/no_mods/no_base
);
CREATE INDEX mod_weights_raw_page ON mod_weights_raw(source, page);
"""


# Which game version each staged page was sampled under. Additive and outside the versioned
# DDL on purpose: creating it must not drop the staging table (that would force a re-fetch).
PAGES_DDL = """CREATE TABLE IF NOT EXISTS weights_pages(
  source TEXT NOT NULL, page TEXT NOT NULL,
  fetched_at TEXT,
  game_version TEXT,              -- game.db active_version when the page was fetched
  from_cache INTEGER,             -- 1 = served from the HTTP cache (fetched earlier)
  PRIMARY KEY(source, page))"""


def ensure(conn: sqlite3.Connection) -> None:
    db.ensure_schema(conn, COMPONENT, SCHEMA_VERSION, DDL)
    conn.execute(PAGES_DDL)
    conn.commit()


def save_pages(conn: sqlite3.Connection, source: str, pages: Iterable[PageResult], fetched_at: str,
               replace_source: bool = False) -> int:
    """Replace the staged rows of every successfully parsed page. Returns rows written.

    replace_source drops all staged rows of the source first (single-file sources, where a page
    missing from the new file means it is gone). Each page also records the game version
    active now, which becomes its rows' sampled_patch on publish.
    """
    pages = list(pages)
    conn.execute(PAGES_DDL)
    game_version = active_patch(conn)
    if replace_source and pages and not any(p.error for p in pages):
        conn.execute("DELETE FROM mod_weights_raw WHERE source=?", (source,))
        conn.execute("DELETE FROM weights_pages WHERE source=?", (source,))
    n = 0
    for p in pages:
        if p.error:
            continue  # keep the previous snapshot of a page that failed this time
        conn.execute("DELETE FROM mod_weights_raw WHERE source=? AND page=?", (source, p.page))
        conn.execute("INSERT OR REPLACE INTO weights_pages VALUES(?,?,?,?,?)",
                     (source, p.page, fetched_at, game_version, int(bool(getattr(p, "from_cache", False)))))
        conn.executemany(
            "INSERT INTO mod_weights_raw(source, page, item_class, base_tag, generation_type, name, level,"
            " families_json, spawn_tags_json, text, values_json, weight, weight_kind, fetched_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(source, r.page, r.item_class, r.base_tag, r.generation_type, r.name, r.level,
              json.dumps(list(r.families)), json.dumps(list(r.spawn_tags)), r.text,
              None if r.values is None else json.dumps(r.values), r.weight, r.weight_kind, fetched_at)
             for r in p.rows],
        )
        n += len(p.rows)
    conn.commit()
    return n


def active_patch(conn: sqlite3.Connection) -> str:
    """Game version active in game.db now ("unknown" before the first ingest)."""
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='active_version'").fetchone()
    except sqlite3.OperationalError:
        return "unknown"
    return row["value"] if row and row["value"] else "unknown"


def _major_minor(version: str | None) -> str | None:
    """'0.5.5.10' -> '0.5'. Weights are re-sampled per league patch, not per hotfix build."""
    parts = str(version or "").split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 and all(p.isdigit() for p in parts[:2]) else None


def _patch_on(fetched_at: str | None) -> str | None:
    """Major.minor patch live on the fetch date (patch.RELEASES), None if the date is unusable."""
    try:
        day = date.fromisoformat(str(fetched_at or "")[:10])
    except ValueError:
        return None
    live = [p for p, d in RELEASES.items() if date.fromisoformat(d) <= day]
    return max(live, key=lambda p: tuple(map(int, p.split(".")))) if live else None


def sampled_patch(recorded: str | None, fetched_at: str | None, active: str) -> str:
    """The patch a staged page was sampled under — never simply today's game version.

    `recorded` is game.db's version when the page was fetched. Without it (pages staged before
    that was tracked, or before the first ingest) the fetch date decides; the full active
    version is used only when it is the same major.minor patch as that date's.
    """
    if recorded and recorded != "unknown":
        return recorded
    by_date = _patch_on(fetched_at)
    if by_date is None:
        return "unknown"
    return active if _major_minor(active) == by_date else by_date


def publish(conn: sqlite3.Connection, source: str) -> dict:
    """Rebuild `source` rows of mod_weights_estimated from matched, sampled staging rows.

    If two staged rows of one base_tag matched the same mod id, the first one wins and the
    clash is counted (it indicates a matching error worth looking at). sampled_patch comes from
    when each page was fetched (see sampled_patch()), so a re-ingest of a new patch that only
    re-matches old pages keeps them labelled with the old patch.
    """
    conn.execute(PAGES_DDL)
    active = active_patch(conn)
    conn.execute("DELETE FROM mod_weights_estimated WHERE source=?", (source,))
    rows = conn.execute(
        "SELECT r.mod_id, r.base_tag, r.weight, r.fetched_at, p.game_version FROM mod_weights_raw r"
        " LEFT JOIN weights_pages p ON p.source = r.source AND p.page = r.page"
        " WHERE r.source=? AND r.mod_id IS NOT NULL AND r.weight_kind='sampled' ORDER BY r.rowid",
        (source,),
    ).fetchall()
    flat = flat_base_tags(conn, source)
    rows = [r for r in rows if r["base_tag"] not in flat]
    written = 0
    patches: set[str] = set()
    for r in rows:
        patch = sampled_patch(r["game_version"], r["fetched_at"], active)
        cur = conn.execute(
            "INSERT OR IGNORE INTO mod_weights_estimated(mod_id, base_tag, weight, source,"
            " sampled_patch, confidence, fetched_at) VALUES(?,?,?,?,?,?,?)",
            (r["mod_id"], r["base_tag"], r["weight"], source, patch, CONFIDENCE, r["fetched_at"]),
        )
        written += cur.rowcount
        patches.add(patch)
    conn.commit()
    sp = sorted(patches)
    out = {"published": written, "clashes": len(rows) - written,
           "sampled_patch": sp[0] if len(sp) == 1 else (sp or active)}
    if flat:
        out["not_published_flat"] = flat
    return out


# A base whose every "sampled" weight is one number carries no sampling information. Real case
# (Craft of Exile, 2026-12-08): all 182 jewel rows (Ruby/Emerald/Sapphire) are 100. Published,
# they would label equal-weight odds "estimated"; left out, the craft engine says "uniform".
_FLAT_MIN_ROWS = 2   # real bases have 50+ rows; on 2026-12-08 only the 3 jewels were flat


def flat_base_tags(conn: sqlite3.Connection, source: str) -> dict[str, float]:
    """{base_tag: the single weight} for the source's base tags whose sampled weights are all equal."""
    return {r["base_tag"]: r["w"] for r in conn.execute(
        "SELECT base_tag, MIN(weight) AS w FROM mod_weights_raw WHERE source=? AND weight_kind='sampled'"
        " GROUP BY base_tag HAVING COUNT(*) >= ? AND MIN(weight) = MAX(weight)", (source, _FLAT_MIN_ROWS))}


def staged_version(conn: sqlite3.Connection, source: str) -> str | None:
    """Game version the source's staged pages were last sampled under, None if nothing staged."""
    conn.execute(PAGES_DDL)
    row = conn.execute("SELECT game_version, fetched_at FROM weights_pages WHERE source=?"
                       " ORDER BY fetched_at DESC LIMIT 1", (source,)).fetchone()
    if row is None:      # staged before pages were tracked: fall back to the fetch date
        row = conn.execute("SELECT NULL AS game_version, MAX(fetched_at) AS fetched_at FROM mod_weights_raw"
                           " WHERE source=?", (source,)).fetchone()
        if row is None or row["fetched_at"] is None:
            return None
    v = sampled_patch(row["game_version"], row["fetched_at"], active_patch(conn))
    return None if v == "unknown" else v


def needs_refetch(conn: sqlite3.Connection, source: str) -> tuple[bool, str]:
    """(bypass the HTTP cache?, why). True when the staged pages were sampled under another
    major.minor patch than game.db now holds: the 7-day cache would re-serve the old patch's
    pages. Hotfix builds (same major.minor) and a game.db without version keep the cache."""
    active = active_patch(conn)
    staged = staged_version(conn, source)
    if active == "unknown" or staged is None:
        return False, "no game version or nothing staged yet: cache allowed"
    if _major_minor(staged) != _major_minor(active):
        return True, f"game data changed from {staged} to {active}: HTTP cache bypassed"
    return False, f"staged pages sampled under {staged}, game data {active}: cache allowed"


def status(conn: sqlite3.Connection) -> dict:
    """Published rows per source and patch, and whether they were sampled for another patch."""
    active = active_patch(conn)
    try:
        rows = conn.execute("SELECT source, sampled_patch, COUNT(*) AS n FROM mod_weights_estimated"
                            " GROUP BY source, sampled_patch").fetchall()
    except sqlite3.OperationalError:
        rows = []
    by_source: dict[str, dict[str, int]] = {}
    for r in rows:
        by_source.setdefault(r["source"], {})[r["sampled_patch"]] = r["n"]
    total = sum(r["n"] for r in rows)
    stale = sorted({r["sampled_patch"] for r in rows
                    if _major_minor(r["sampled_patch"] or "") != _major_minor(active)})
    return {"active_version": active, "published": total, "by_source": by_source,
            "stale": bool(total) and active != "unknown" and bool(stale), "stale_patches": stale}


def agreement(conn: sqlite3.Connection, a: str = "poe2db", b: str = "craftofexile",
              factor: float = 2.0) -> dict:
    """How often two sources agree on the same (mod_id, base_tag).

    `differ_gt_factor` counts pairs whose weights differ by more than `factor` (a zero on one
    side counts as differing). The craft engine turns such spreads into probability ranges.
    """
    pairs = conn.execute(
        "SELECT x.weight, y.weight FROM mod_weights_estimated x JOIN mod_weights_estimated y"
        " ON x.mod_id=y.mod_id AND x.base_tag=y.base_tag WHERE x.source=? AND y.source=?",
        (a, b)).fetchall()
    equal = differ = 0
    for wa, wb in pairs:
        if wa == wb:
            equal += 1
        elif min(wa, wb) <= 0 or max(wa, wb) / min(wa, wb) > factor:
            differ += 1
    only = {s: conn.execute(
        "SELECT COUNT(*) FROM mod_weights_estimated x WHERE x.source=? AND NOT EXISTS (SELECT 1 FROM"
        " mod_weights_estimated y WHERE y.source=? AND y.mod_id=x.mod_id AND y.base_tag=x.base_tag)",
        (s, o)).fetchone()[0] for s, o in ((a, b), (b, a))}
    n = len(pairs)
    return {
        "pairs": n, "equal": equal, "equal_share": round(equal / n, 4) if n else 0.0,
        f"differ_gt_{factor:g}x": differ, "differ_share": round(differ / n, 4) if n else 0.0,
        f"only_{a}": only[a], f"only_{b}": only[b],
    }
