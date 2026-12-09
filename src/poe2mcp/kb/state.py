"""Small key/value store in STATE_DB for KB bookkeeping (last crawl, seen threads, last check).

Lives in STATE_DB, not KB_DB, because kb.db is rebuilt from scratch on every reindex while this
state must survive it.
"""

from __future__ import annotations

import json

from poe2mcp import config, db

_DDL = "CREATE TABLE IF NOT EXISTS kb_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);"


def _conn():
    conn = db.connect(config.STATE_DB)
    db.ensure_schema(conn, "kb_state", 1, _DDL)
    return conn


def get(key: str, default=None):
    conn = _conn()
    try:
        row = conn.execute("SELECT value FROM kb_state WHERE key=?", (key,)).fetchone()
    finally:
        conn.close()
    return json.loads(row["value"]) if row else default


def put(key: str, value) -> None:
    conn = _conn()
    try:
        conn.execute("INSERT INTO kb_state(key, value) VALUES(?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))
        conn.commit()
    finally:
        conn.close()
