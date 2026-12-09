"""Read API over game.db (docs/DATA_CONTRACT.md).

Every method returns plain dicts. JSON columns are decoded and exposed under the column name
without the `_json` suffix (`groups_json` -> `groups`, `stats_json` -> `stats`).
Lookups by name are case-insensitive and served by NOCASE indexes; fuzzy lookup uses FTS5.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from poe2mcp import config, db
from poe2mcp.data import schema

EMPTY_HINT = ("game.db is empty: call data_refresh (downloads ~45 MB, ~30 s) or run "
              "`uv run poe2mcp-ingest` in the project directory.")
WEIGHTS_MISSING_HINT = (
    "no estimated mod weights in game.db: crafting odds use equal weights (confidence 'uniform'). "
    "Fetch them with data_refresh(only='weights') (~5 min) or "
    "`uv run python -m poe2mcp.data.weights --all`.")
WEIGHTS_STALE_HINT = (
    "estimated mod weights were sampled for patch {sampled}, game data is {active}: "
    "refresh with data_refresh(only='weights') or `uv run python -m poe2mcp.data.weights --all` "
    "(bypasses the HTTP cache automatically after a patch change).")

KINDS = ("mod", "base", "gem", "unique", "passive", "currency")
PASSIVE_KINDS = ("keystone", "notable", "ascendancy", "normal", "mastery", "jewel_socket", "class_start")
AFFIXES = ("prefix", "suffix")


def decode(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    out = {}
    for k in row.keys():
        v = row[k]
        if k.endswith("_json"):
            out[k[:-5]] = json.loads(v) if v else None
        else:
            out[k] = v
    return out


def fts_query(text: str) -> str:
    """User text -> safe FTS5 query: every word as a quoted prefix term (implicit AND)."""
    words = re.findall(r"\w+", text.lower())
    return " ".join(f'"{w}"*' for w in words)


class GameRepo:
    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path else config.GAME_DB
        self._conn: sqlite3.Connection | None = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = db.connect(self.path)
            schema.ensure(self._conn)
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _one(self, sql: str, *args) -> dict | None:
        return decode(self.conn.execute(sql, args).fetchone())

    def _all(self, sql: str, *args) -> list[dict]:
        return [decode(r) for r in self.conn.execute(sql, args).fetchall()]

    # --- meta -------------------------------------------------------------------------------
    def meta(self) -> dict[str, str]:
        return {r["key"]: r["value"] for r in self.conn.execute("SELECT key, value FROM meta")}

    def counts(self) -> dict[str, int]:
        from poe2mcp.data.ingest.pipeline import table_counts
        return table_counts(self.conn)

    def is_empty(self) -> bool:
        return self.conn.execute("SELECT 1 FROM mods LIMIT 1").fetchone() is None

    # --- mods / bases -------------------------------------------------------------------------
    def mod(self, mod_id: str) -> dict | None:
        return self._one("SELECT * FROM mods WHERE id=?", mod_id)

    def base(self, name_or_id: str) -> dict | None:
        """Exact id, else exact name (released, craftable bases first), else best FTS hit."""
        b = self._one("SELECT * FROM base_items WHERE id=?", name_or_id)
        if b:
            return b
        b = self._one(
            "SELECT b.* FROM base_items b WHERE b.name = ? COLLATE NOCASE ORDER BY"
            " (b.release_state = 'released') DESC,"
            " EXISTS(SELECT 1 FROM mods_by_base mb WHERE mb.base_id = b.id) DESC, b.id LIMIT 1",
            name_or_id)
        if b:
            return b
        hit = self.search(name_or_id, kind="base", limit=1)
        return self._one("SELECT * FROM base_items WHERE id=?", hit[0]["ref_id"]) if hit else None

    def mods_for_base(self, base_name_or_id: str, generation_types=AFFIXES,
                      ilvl: int | None = None) -> list[dict]:
        """Mods that can roll on the base, best tier first within each group.

        generation_types: RePoE generation types (prefix, suffix, corrupted, unique, ...);
        the pseudo type "desecrated" adds the abyss/desecrated pool (which itself is made of
        prefixes and suffixes). Each dict is the mods row plus `tier` (on this base: 1 = best
        of its group), `abs_tier` (mods.tier, the absolute ladder position), `pool`, `group`.
        """
        b = self.base(base_name_or_id)
        if not b:
            return []
        gens = [g for g in generation_types if g != "desecrated"]
        want_des = "desecrated" in generation_types
        clauses, args = [], [b["id"]]
        if gens:
            clauses.append(f"(mb.pool = 'normal' AND m.generation_type IN ({','.join('?' * len(gens))}))")
            args += gens
        if want_des:
            clauses.append("mb.pool = 'desecrated'")
        if not clauses:
            return []
        sql = ("SELECT m.*, mb.tier AS base_tier, mb.pool AS pool, mb.mod_group AS mod_group"
               " FROM mods_by_base mb JOIN mods m ON m.id = mb.mod_id WHERE mb.base_id = ?"
               f" AND ({' OR '.join(clauses)})")
        if ilvl is not None:
            sql += " AND m.required_level <= ?"
            args.append(int(ilvl))
        sql += " ORDER BY mb.pool, m.generation_type, mb.mod_group, mb.tier"
        out = []
        for r in self._all(sql, *args):
            r["abs_tier"] = r["tier"]
            r["tier"] = r.pop("base_tier")
            r["group"] = r.pop("mod_group")
            r["base_id"] = b["id"]
            out.append(r)
        return out

    def estimated_weights(self, mod_id: str) -> list[dict]:
        try:
            return self._all("SELECT * FROM mod_weights_estimated WHERE mod_id=?", mod_id)
        except sqlite3.OperationalError:
            return []

    def weights_for_base(self, base: dict, mod_ids: list[str]) -> dict[str, dict]:
        """Best estimated weight per mod for this base.

        base_tag of the weights workstream is "<item class>" or "<item class>:<variant>" with
        variant = attribute tag or base name; the most specific match wins, then a plain tag.
        """
        if not mod_ids:
            return {}
        cls = base.get("item_class") or ""
        tags = list(base.get("tags") or [])
        prefs = [f"{cls}:{base.get('name')}"] + [f"{cls}:{t}" for t in tags] + [cls] + tags
        rank = {t: i for i, t in enumerate(prefs)}
        out: dict[str, dict] = {}
        try:
            for i in range(0, len(mod_ids), 500):
                chunk = mod_ids[i:i + 500]
                for r in self._all("SELECT * FROM mod_weights_estimated WHERE mod_id IN"
                                   f" ({','.join('?' * len(chunk))})", *chunk):
                    if r["base_tag"] not in rank:
                        continue
                    cur = out.get(r["mod_id"])
                    if cur is None or rank[r["base_tag"]] < rank[cur["base_tag"]]:
                        out[r["mod_id"]] = r
        except sqlite3.OperationalError:
            return {}
        return out

    def stat_translation(self, stat_id: str) -> dict | None:
        r = self._one("SELECT * FROM stat_translations WHERE stat_id=?", stat_id)
        return r["text"] if r else None

    # --- gems / uniques / currency / passives -----------------------------------------------------
    def gem(self, name: str) -> dict | None:
        g = self._one("SELECT * FROM gems WHERE id=?", name) or self._one(
            "SELECT * FROM gems WHERE name = ? COLLATE NOCASE ORDER BY length(id), id LIMIT 1", name)
        if g:
            return g
        hit = self.search(name, kind="gem", limit=1)
        return self._one("SELECT * FROM gems WHERE id=?", hit[0]["ref_id"]) if hit else None

    def unique(self, name: str) -> dict | None:
        u = self._one("SELECT * FROM uniques WHERE name = ? COLLATE NOCASE", name)
        if u:
            return u
        hit = self.search(name, kind="unique", limit=1)
        return self._one("SELECT * FROM uniques WHERE id=?", hit[0]["ref_id"]) if hit else None

    def currency(self, name: str) -> dict | None:
        return self._one("SELECT * FROM currency_items WHERE id=? OR name = ? COLLATE NOCASE LIMIT 1",
                         name, name)

    def passive(self, id_or_name) -> dict | None:
        """By node id (int or numeric string), else by name (notables/keystones first)."""
        if isinstance(id_or_name, int) or str(id_or_name).strip().isdigit():
            return self._one("SELECT * FROM passive_nodes WHERE id=?", int(id_or_name))
        p = self._one(
            "SELECT * FROM passive_nodes WHERE name = ? COLLATE NOCASE ORDER BY"
            " CASE kind WHEN 'keystone' THEN 0 WHEN 'notable' THEN 1 ELSE 2 END,"
            " (extra_json LIKE '%\"override\":true%'), id LIMIT 1", id_or_name)   # regular node first
        if p:
            return p
        hit = self.search(str(id_or_name), kind="passive", limit=1)
        return self.passive(int(hit[0]["ref_id"])) if hit else None

    def passives(self, kind: str | None = None, query: str | None = None,
                 ascendancy: str | None = None, limit: int = 20) -> tuple[list[dict], int]:
        """Passive nodes filtered by kind / text / ascendancy -> (rows, total matches).

        kind: a passive_nodes.kind value, except "ascendancy" = every node of an ascendancy
        class (the export tags those nodes ascendancy/notable/...); "notable" and "keystone"
        mean the main tree unless `ascendancy` is given. query: every word must occur in the
        name, stat text or ascendancy name. Order: keystones, notables, others; then by name.
        """
        where, args = ["1=1"], []
        if kind == "ascendancy":
            where.append("ascendancy IS NOT NULL")
        elif kind:
            where.append("kind = ?")
            args.append(kind)
            if kind in ("keystone", "notable") and not ascendancy:
                where.append("ascendancy IS NULL")
        if ascendancy:
            # An alternate ascendancy (Abyssal Lich) shares the unchanged nodes of its base one;
            # those rows list it in extra.also_ascendancy (the last key of extra_json).
            where.append("(ascendancy LIKE ? OR (ascendancy IS NOT NULL AND extra_json LIKE ?))")
            args += [f"%{ascendancy.strip()}%", f'%"also_ascendancy":[%{ascendancy.strip()}%']
        for w in re.findall(r"\w+", (query or "").lower()):
            where.append("(name LIKE ? OR stats_json LIKE ? OR ifnull(ascendancy, '') LIKE ?)")
            args += [f"%{w}%"] * 3
        cond = " AND ".join(where)
        total = self.conn.execute(f"SELECT COUNT(*) FROM passive_nodes WHERE {cond}", args).fetchone()[0]
        rows = self._all(
            f"SELECT * FROM passive_nodes WHERE {cond} ORDER BY CASE kind WHEN 'keystone' THEN 0"
            " WHEN 'notable' THEN 1 ELSE 2 END, ascendancy, name, id LIMIT ?", *args, int(limit))
        return rows, total

    def uniques(self, item_class: str | None = None, query: str | None = None,
                limit: int = 50) -> tuple[list[dict], int]:
        """Uniques by item class (case-insensitive, plural accepted: "Rings") and/or text
        (every word in name, base or mod text) -> (rows ordered by name, total matches)."""
        where, args = ["1=1"], []
        if item_class:
            c = item_class.strip()
            where.append("item_class COLLATE NOCASE IN (?, ?)")
            args += [c, c[:-1] if c.lower().endswith("s") else c]
        for w in re.findall(r"\w+", (query or "").lower()):
            where.append("(name LIKE ? OR base_name LIKE ? OR mods_text_json LIKE ?)")
            args += [f"%{w}%"] * 3
        cond = " AND ".join(where)
        total = self.conn.execute(f"SELECT COUNT(*) FROM uniques WHERE {cond}", args).fetchone()[0]
        return self._all(f"SELECT * FROM uniques WHERE {cond} ORDER BY name LIMIT ?", *args, int(limit)), total

    def unique_classes(self) -> list[str]:
        return [r[0] for r in self.conn.execute(
            "SELECT DISTINCT item_class FROM uniques WHERE item_class IS NOT NULL ORDER BY 1")]

    def passive_names(self, ids: list[int]) -> dict[int, str]:
        if not ids:
            return {}
        rows = self.conn.execute(f"SELECT id, name FROM passive_nodes WHERE id IN ({','.join('?' * len(ids))})",
                                 ids).fetchall()
        return {r["id"]: r["name"] for r in rows}

    def weights_status(self) -> dict:
        """Published estimated weights per source/patch and whether they are stale (sampled for
        another major.minor patch than the active game data)."""
        from poe2mcp.data.weights import store
        return store.status(self.conn)

    # --- search -------------------------------------------------------------------------------
    def search(self, query: str, kind: str | None = None, limit: int = 10) -> list[dict]:
        """FTS over names and text; exact name matches first, then name hits, then bm25."""
        q = fts_query(query)
        if not q:
            return []
        sql = ("SELECT kind, ref_id, name, text, bm25(game_fts, 0, 0, 10.0, 1.0) AS score"
               " FROM game_fts WHERE game_fts MATCH ?")
        args: list = [q]
        if kind:
            sql += " AND kind = ?"
            args.append(kind)
        sql += (" ORDER BY (lower(name) = ?) DESC, (lower(name) LIKE ?) DESC, score"
                " LIMIT ?")
        args += [query.strip().lower(), f"%{query.strip().lower()}%", int(limit)]
        try:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]
        except sqlite3.OperationalError:
            return []


# --- readiness hints for other subsystems (craft tools, gamedata tools) ---------------------------

def empty_db_hint(repo: GameRepo | None = None) -> str | None:
    """EMPTY_HINT when game.db has no mods (fresh install: data_refresh never ran), else None.

    Call it before reporting "unknown base/mod": on an empty DB every name is unknown and the
    agent would retry spellings instead of running data_refresh.
    """
    if repo is None:
        if not config.GAME_DB.exists():
            return EMPTY_HINT
        repo = own = GameRepo()
    else:
        own = None
    try:
        return EMPTY_HINT if repo.is_empty() else None
    except sqlite3.Error:
        return EMPTY_HINT
    finally:
        if own is not None:
            own.close()


def weights_hint(repo: GameRepo | None = None) -> str | None:
    """A remedy when estimated mod weights are missing or sampled for another patch, else None
    (also None on an empty game.db: empty_db_hint() comes first)."""
    if repo is None and not config.GAME_DB.exists():
        return None
    r = repo or GameRepo()
    try:
        if r.is_empty():
            return None
        st = r.weights_status()
    except sqlite3.Error:
        return None
    finally:
        if repo is None:
            r.close()
    if not st["published"]:
        return WEIGHTS_MISSING_HINT
    if st["stale"]:
        return WEIGHTS_STALE_HINT.format(sampled=", ".join(st["stale_patches"]), active=st["active_version"])
    return None
