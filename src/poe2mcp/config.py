"""Paths and process-wide settings.

Only one environment variable exists: POE2MCP_HOME (where runtime state lives).
Everything else is a constant here or in sources.py, so behaviour is visible in code.
"""

from __future__ import annotations

import os
from pathlib import Path

from poe2mcp import __version__

# Repository root (…/poe2_mcp). Curated content and rules ship inside the repo.
REPO_ROOT = Path(__file__).resolve().parents[2]
CONTENT_DIR = REPO_ROOT / "data" / "content"
RULES_DIR = REPO_ROOT / "data" / "rules"
RAW_DIR = REPO_ROOT / "data" / "raw"

# Runtime state (SQLite DBs, HTTP cache, PoB checkout) — machine-specific, so overridable.
HOME = Path(os.environ.get("POE2MCP_HOME", REPO_ROOT / ".poe2mcp")).resolve()
DB_DIR = HOME / "db"
VENDOR_DIR = HOME / "vendor"          # PoB checkout, LuaJIT runtime, downloaded dumps
SNAPSHOT_DIR = HOME / "snapshots"     # raw source dumps per game version

GAME_DB = DB_DIR / "game.db"          # structured game data (mods, bases, gems, tree, ...)
KB_DB = DB_DIR / "kb.db"              # knowledge base (curated content + wiki + patch notes, FTS5)
CACHE_DB = DB_DIR / "http_cache.db"   # HTTP response cache
STATE_DB = DB_DIR / "state.db"        # builds, undo history, settings

# No personal data in the UA: GGG asks for an identifiable client, not a person.
USER_AGENT = f"poe2mcp/{__version__} (local personal assistant tool)"

REALM = "poe2"


def ensure_dirs() -> None:
    for d in (HOME, DB_DIR, VENDOR_DIR, SNAPSHOT_DIR):
        d.mkdir(parents=True, exist_ok=True)
