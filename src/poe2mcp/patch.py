"""Which game patch the server should reason about.

One answer for every subsystem (crafting rules, advisor, knowledge-base ranking), derived from
the game data actually installed: rules must match the mod data they are applied to. A calendar
switch would flip crafting to 1.0 rules on release day while game.db still holds 0.5 mods.
"""

from __future__ import annotations

import re

from poe2mcp import config

KNOWN_RULE_PATCHES = ("0.5", "1.0")

# Launch dates (servers up), not patch-note dates: GGG posts notes days before launch.
# Only needed until game data for a new patch is ingested; data version wins afterwards.
RELEASES = {"0.5": "2026-05-29", "1.0": "2026-12-11"}


def live_patch(today=None) -> tuple[str, str | None]:
    """(major.minor, launch date ISO) of the game as played today: the newer of the installed
    game data and the latest launch date that has passed. Used for advice about what to play;
    crafting math uses active_patch() because rules must match the installed mod data."""
    from datetime import date

    today = today or date.today()
    launched = [p for p, d in RELEASES.items() if date.fromisoformat(d) <= today]
    by_date = max(launched, key=lambda p: tuple(map(int, p.split(".")))) if launched else None
    by_data = _major_minor(game_data_version() or "")
    cands = [p for p in (by_date, by_data) if p]
    if not cands:
        return KNOWN_RULE_PATCHES[-1], None
    best = max(cands, key=lambda p: tuple(map(int, p.split("."))))
    return best, RELEASES.get(best)


def _major_minor(version: str) -> str | None:
    m = re.match(r"\s*(\d+)\.(\d+)", version or "")
    return f"{int(m.group(1))}.{int(m.group(2))}" if m else None


def game_data_version() -> str | None:
    """Full version of the installed game data (e.g. '0.5.5.10'), None if not ingested."""
    if not config.GAME_DB.exists():
        return None
    try:
        from poe2mcp.data.repo import GameRepo

        return GameRepo().meta().get("active_version")
    except Exception:  # noqa: BLE001 — a broken/missing DB just means "unknown"
        return None


def active_patch() -> str:
    """Rules patch ('0.5', '1.0', ...) matching installed game data; latest known as fallback."""
    mm = _major_minor(game_data_version() or "")
    if mm is None:
        return KNOWN_RULE_PATCHES[-1]
    if mm in KNOWN_RULE_PATCHES:
        return mm
    # Newer data than any rule set we have: use the newest rules we have, older data: oldest.
    newer = [p for p in KNOWN_RULE_PATCHES if tuple(map(int, p.split("."))) <= tuple(map(int, mm.split(".")))]
    return newer[-1] if newer else KNOWN_RULE_PATCHES[0]
