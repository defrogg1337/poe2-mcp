"""Ingest orchestration: probe versions -> snapshot -> parse -> rewrite game.db in one transaction.

Re-running is idempotent: each part ("repoe", "tree") deletes and rewrites exactly the tables
it owns inside one transaction, so readers (the running MCP server) see either the old or the
new snapshot, never a mix. A part whose source version equals meta is skipped unless forced.
PoB unique texts ride along with "repoe" but fail on their own: if the PoB-data download fails,
the previous snapshot (or the current uniques table) is used and its version stays in meta.
"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

from poe2mcp import config, db
from poe2mcp.data import schema
from poe2mcp.data.ingest import fetch, pob_uniques, repoe, tree
from poe2mcp.data.text import Translator

PARTS = ("repoe", "tree")

# Mod domains a player meets on items; monster/area/heist mods stay out of fuzzy search.
FTS_MOD_DOMAINS = ("item", "crafted", "desecrated", "flask", "misc", "veiled", "tablet",
                   "abyss_jewel", "affliction_jewel")
# PoE1 leftovers present in the PoE2 files; kept in base_items, hidden from search.
_LEGACY_CLASS_PREFIXES = ("Heist", "Delve", "Incubator", "Incursion", "Microtransaction", "HiddenItem",
                          "PantheonSoul", "ArchnemesisMod", "ConventionTreasure", "GiftBox", "Sentinel",
                          "MemoryLine", "Pinnacle", "UncutSkillGem_OLD", "UncutSupportGem_OLD",
                          "UncutReservationGem_OLD", "DONOTUSE")
_GEM_CLASSES = ("Active Skill Gem", "Support Skill Gem", "Meta Skill Gem")


def _load(path: Path):
    return json.loads(path.read_bytes())


def _load_opt(path: Path, default):
    return _load(path) if path.is_file() else default


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    out = {}
    for t in ("mods", "base_items", "mods_by_base", "gems", "uniques", "passive_nodes",
              "stat_translations", "currency_items", "game_fts", "mod_weights_estimated"):
        try:
            out[t] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        except sqlite3.OperationalError:
            out[t] = 0
    return out


def _fts_rows_repoe(conn: sqlite3.Connection) -> list[tuple]:
    rows: list[tuple] = []
    q = ",".join("?" * len(FTS_MOD_DOMAINS))
    for r in conn.execute(f"SELECT id, name, text, generation_type FROM mods WHERE domain IN ({q})"
                          " AND text != ''", FTS_MOD_DOMAINS):
        rows.append(("mod", r["id"], r["name"] or "", f"{r['text']} ({r['generation_type']})"))
    for r in conn.execute("SELECT id, name, item_class, tags_json, release_state FROM base_items"):
        name, cls = r["name"] or "", r["item_class"] or ""
        if (not name or name.startswith("[") or r["release_state"] in ("unreleased", "legacy")
                or cls in _GEM_CLASSES or cls in repoe.CURRENCY_CLASSES
                or cls.startswith(_LEGACY_CLASS_PREFIXES)):
            continue
        rows.append(("base", r["id"], name, f"{cls} {' '.join(json.loads(r['tags_json']))}"))
    for r in conn.execute("SELECT id, name, description, tags_json FROM gems"):
        if r["name"] and not r["name"].startswith("[") and r["name"] != "Coming Soon":
            rows.append(("gem", r["id"], r["name"], f"{r['description']} {' '.join(json.loads(r['tags_json']))}"))
    for r in conn.execute("SELECT id, name, base_name, mods_text_json FROM uniques"):
        rows.append(("unique", r["id"], r["name"], f"{r['base_name']} " + " ".join(json.loads(r["mods_text_json"]))))
    for r in conn.execute("SELECT id, name, description FROM currency_items"):
        rows.append(("currency", r["id"], r["name"], r["description"] or ""))
    return rows


def write_repoe(conn: sqlite3.Connection, repoe_dir: Path, pob_dir: Path | None, version: str,
                pob_version: str | None, keep_uniques: bool = False) -> dict[str, int]:
    """Parse a RePoE snapshot (+ optional PoB uniques) and replace the RePoE-owned tables.

    keep_uniques: leave the uniques table as it is (no PoB texts available this time — a
    names-only rebuild would wipe every unique's mod text).
    """
    mods = _load(repoe_dir / "mods.min.json")
    mbb = _load_opt(repoe_dir / "mods_by_base.min.json", {})
    bases = _load(repoe_dir / "base_items.min.json")
    gems = _load_opt(repoe_dir / "skill_gems.min.json", {})
    skills = _load_opt(repoe_dir / "skills.min.json", {})
    uniques = _load_opt(repoe_dir / "uniques.min.json", {})
    augments = _load_opt(repoe_dir / "augments.min.json", {})
    st_entries = _load_opt(repoe_dir / "stat_translations" / "stat_descriptions.min.json", [])
    pob_lists = ([_load(p) for p in sorted((pob_dir / "Uniques").glob("*.min.json"))]
                 if pob_dir and (pob_dir / "Uniques").is_dir() else [])

    tr = Translator(st_entries)
    mbb_rows = repoe.build_mods_by_base(mbb, mods, bases)
    tiers = repoe.global_tiers(mods, {r[1] for r in mbb_rows})
    mod_rows = repoe.build_mods(mods, tr, version, tiers)
    base_rows = repoe.build_bases(bases, version)
    gem_rows = repoe.build_gems(gems, skills, bases, version)
    uniq_rows = None if keep_uniques else pob_uniques.build_uniques(pob_lists, uniques, bases, version,
                                                                    pob_version)
    cur_rows = repoe.build_currency(bases, augments, version)
    st_rows = repoe.build_stat_translations(st_entries)

    tables = ["mods", "base_items", "mods_by_base", "gems", "currency_items", "stat_translations"]
    with conn:
        for t in tables + ([] if uniq_rows is None else ["uniques"]):
            conn.execute(f"DELETE FROM {t}")
        conn.execute("DELETE FROM game_fts WHERE kind != 'passive'")
        conn.executemany(f"INSERT INTO mods VALUES({','.join('?' * 16)})", mod_rows)
        conn.executemany(f"INSERT INTO base_items VALUES({','.join('?' * 11)})", base_rows)
        conn.executemany("INSERT OR IGNORE INTO mods_by_base VALUES(?,?,?,?,?)", mbb_rows)
        conn.executemany(f"INSERT INTO gems VALUES({','.join('?' * 10)})", gem_rows)
        if uniq_rows is not None:
            conn.executemany(f"INSERT INTO uniques VALUES({','.join('?' * 8)})", uniq_rows)
        conn.executemany("INSERT INTO currency_items VALUES(?,?,?,?,?,?)", cur_rows)
        conn.executemany("INSERT INTO stat_translations VALUES(?,?)", st_rows)
        conn.executemany("INSERT INTO game_fts(kind, ref_id, name, text) VALUES(?,?,?,?)",
                         _fts_rows_repoe(conn))
    n_uniques = len(uniq_rows) if uniq_rows is not None else \
        conn.execute("SELECT COUNT(*) FROM uniques").fetchone()[0]
    return {"mods": len(mod_rows), "base_items": len(base_rows), "mods_by_base": len(mbb_rows),
            "gems": len(gem_rows), "uniques": n_uniques, "currency_items": len(cur_rows),
            "stat_translations": len(st_rows)}


def write_tree(conn: sqlite3.Connection, tree_dir: Path, version: str) -> dict[str, int]:
    rows = tree.build_passives(_load(tree_dir / "data.json"), version)
    with conn:
        conn.execute("DELETE FROM passive_nodes")
        conn.execute("DELETE FROM game_fts WHERE kind = 'passive'")
        conn.executemany(f"INSERT INTO passive_nodes VALUES({','.join('?' * 11)})", rows)
        conn.executemany(
            "INSERT INTO game_fts(kind, ref_id, name, text) VALUES('passive',?,?,?)",
            [(str(r[0]), r[1], " ".join(json.loads(r[4])) + (f" {r[3]}" if r[3] else ""))
             for r in rows if r[1]])
    return {"passive_nodes": len(rows)}


def read_meta(conn: sqlite3.Connection) -> dict[str, str]:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}


def set_meta(conn: sqlite3.Connection, values: dict[str, str | None]) -> None:
    with conn:
        conn.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                         [(k, v) for k, v in values.items() if v is not None])


def remap_weights(conn: sqlite3.Connection) -> dict | None:
    """Re-match the staged estimated weights of EVERY source (poe2db and Craft of Exile) to the
    freshly ingested mod ids and republish them; flags weights sampled for another version.

    Same path as `python -m poe2mcp.data.weights --rematch-only` (no network). The weights
    package is another workstream: imported lazily, and skipped silently if it is absent.
    """
    try:
        from poe2mcp.data.weights import refresh
    except ImportError:
        return None
    try:
        return refresh.rematch_all(conn)
    except Exception as e:  # noqa: BLE001 — weights are optional; never fail the ingest on them
        return {"error": f"{type(e).__name__}: {e}"}


def _unique_texts(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM uniques WHERE mods_text_json != '[]'").fetchone()[0]


async def _ingest_repoe(conn, meta, sources, force) -> dict:
    version = await fetch.repoe_version()
    pob_dir = pob_version = pob_error = None
    try:
        pob_version = await fetch.pob_data_version()
    except Exception as e:  # noqa: BLE001 — uniques without mod text beat no ingest at all
        pob_error = f"{type(e).__name__}: {e}"
    if (not force and meta.get("repoe_version") == version and table_counts(conn)["mods"]
            and (pob_version is None or meta.get("pob_data_version") == pob_version)):
        return {"status": "up_to_date", "version": version}
    repoe_dir = await fetch.fetch_repoe(version, force)
    if pob_version:
        try:
            pob_dir = await fetch.fetch_pob_data(pob_version, force)
        except Exception as e:  # noqa: BLE001
            pob_error = f"{type(e).__name__}: {e}"
    # The PoB part is transactional on its own: a failed download must neither wipe the unique
    # texts nor record the new pob version (the next run would then call it up to date).
    pob_note = None
    if pob_dir is None:
        pob_version = None
        old = meta.get("pob_data_version")
        fallback = (old and fetch.complete_snapshot("pob-data", old)) or fetch.complete_snapshot("pob-data")
        if fallback is not None:
            pob_dir, pob_version = fallback, fetch.read_manifest(fallback).get("version") or old
            pob_note = f"unique texts from the previous pob-data snapshot {pob_version}"
        elif _unique_texts(conn):
            pob_note = f"unique texts kept from pob-data {old}"
    keep = pob_dir is None and bool(_unique_texts(conn))
    counts = write_repoe(conn, repoe_dir, pob_dir, version, pob_version, keep_uniques=keep)
    man = fetch.read_manifest(repoe_dir)
    sources["repoe"] = {"version": version, "url": fetch.REPOE_BASE, "fetched_at": man.get("fetched_at"),
                        "snapshot": str(repoe_dir)}
    if pob_dir:
        sources["pob_data"] = {"version": pob_version, "url": fetch.POB_DATA_BASE,
                               "fetched_at": fetch.read_manifest(pob_dir).get("fetched_at"),
                               "snapshot": str(pob_dir), "used_for": "unique item texts"}
    # pob_version is None unless its texts were written: meta then keeps the old version, so
    # the next run sees the newer upstream version and retries.
    set_meta(conn, {"repoe_version": version, "active_version": version, "pob_data_version": pob_version})
    out = {"status": "ingested", "version": version, "counts": counts}
    weights = remap_weights(conn)
    if weights is not None:
        out["weights_remap"] = weights
    if pob_error:
        out["pob_data_error"] = pob_error
    if pob_note:
        out["pob_data_fallback"] = pob_note
    return out


async def _ingest_tree(conn, meta, sources, force) -> dict:
    commit = await fetch.latest_commit(fetch.TREE_FEED)
    if not force and meta.get("tree_version") == commit.version and table_counts(conn)["passive_nodes"]:
        return {"status": "up_to_date", "version": commit.version}
    tree_dir = await fetch.fetch_tree(commit, force)
    counts = write_tree(conn, tree_dir, commit.version)
    sources["tree"] = {"version": commit.version, "commit": commit.sha, "commit_date": commit.date,
                       "url": fetch.TREE_RAW.format(sha=commit.sha),
                       "fetched_at": fetch.read_manifest(tree_dir).get("fetched_at"),
                       "snapshot": str(tree_dir)}
    set_meta(conn, {"tree_version": commit.version})
    return {"status": "ingested", "version": commit.version, "counts": counts}


async def run_ingest(only: str | None = None, force: bool = False, path: Path | None = None) -> dict:
    """Ingest the given part (or all parts) into game.db. Never raises for a source failure:
    errors are reported per part so one broken upstream does not block the others."""
    if only is not None and only not in PARTS:
        raise ValueError(f"only must be one of {PARTS}")
    t0 = time.monotonic()
    conn = db.connect(path or config.GAME_DB)
    try:
        schema.ensure(conn)
        meta = read_meta(conn)
        sources = json.loads(meta.get("sources_json") or "{}")
        result: dict = {"parts": {}, "errors": {}}
        for part, fn in (("repoe", _ingest_repoe), ("tree", _ingest_tree)):
            if only and part != only:
                continue
            try:
                result["parts"][part] = await fn(conn, meta, sources, force)
            except Exception as e:  # noqa: BLE001 — report, keep going with the other part
                result["errors"][part] = f"{type(e).__name__}: {e}"
                continue
            if result["parts"][part].get("pob_data_error"):   # unique texts not updated: say so
                result["errors"]["pob_data"] = result["parts"][part]["pob_data_error"]
        if any(p.get("status") == "ingested" for p in result["parts"].values()):
            set_meta(conn, {"ingested_at": _now(), "sources_json": json.dumps(sources)})
        result["tables"] = table_counts(conn)
        result["elapsed_s"] = round(time.monotonic() - t0, 1)
        return result
    finally:
        conn.close()
