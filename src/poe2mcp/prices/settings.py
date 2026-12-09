"""User settings (league override, account name) in STATE_DB.

Only non-secret values live here. The POESESSID never touches any DB — it is in keyring only.
The DB path is read at call time so tests can point config.STATE_DB at a temp directory.
"""

from __future__ import annotations

import json

from poe2mcp import config, db

_DDL = "CREATE TABLE IF NOT EXISTS user_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);"


def _conn():
    conn = db.connect(config.STATE_DB)
    db.ensure_schema(conn, "user_settings", 1, _DDL)
    return conn


def get(key: str, default=None):
    conn = _conn()
    try:
        row = conn.execute("SELECT value FROM user_settings WHERE key=?", (key,)).fetchone()
    finally:
        conn.close()
    return json.loads(row["value"]) if row else default


def put(key: str, value) -> None:
    """Store `value`; None deletes the key (back to automatic behaviour)."""
    conn = _conn()
    try:
        if value is None:
            conn.execute("DELETE FROM user_settings WHERE key=?", (key,))
        else:
            conn.execute("INSERT INTO user_settings(key, value) VALUES(?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (key, json.dumps(value)))
        conn.commit()
    finally:
        conn.close()
