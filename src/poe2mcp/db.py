"""SQLite helpers shared by all subsystems."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from poe2mcp import config


def connect(path: Path) -> sqlite3.Connection:
    config.ensure_dirs()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Several processes share these files (MCP server, CLI calls, agents): wait up to 30 s for a
    # writer instead of the implicit 5 s.
    conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def ensure_schema(conn: sqlite3.Connection, component: str, version: int, ddl: str) -> None:
    """Apply `ddl` once per (component, version). Bump `version` to rebuild a component.

    Rebuild = caller drops its own tables in the ddl (DROP TABLE IF EXISTS ...) — data in these
    DBs is always re-derivable from sources, so destructive migrations are acceptable.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS _schema (component TEXT PRIMARY KEY, version INTEGER NOT NULL)"
    )
    row = conn.execute("SELECT version FROM _schema WHERE component=?", (component,)).fetchone()
    if row and row["version"] == version:
        return
    conn.executescript(ddl)
    conn.execute(
        "INSERT INTO _schema(component, version) VALUES(?, ?) "
        "ON CONFLICT(component) DO UPDATE SET version=excluded.version",
        (component, version),
    )
    conn.commit()
