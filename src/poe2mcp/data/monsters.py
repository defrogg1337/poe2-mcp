"""Monster and map-modifier numbers from game data, for the map simulation (advisor.mapsim).

Where each number comes from (checked 2026-12-08, game data 0.5.5.10):

* Per-level monster stats: the game file DefaultMonsterStats as RePoE exports it
  (bosses.REPOE_MONSTER_STATS: {"79": {"life": 24852, "physical_damage": 324.19, "accuracy": ...,
  "evasion": ..., "armour": ...}}). Fetched once through the project http client (github source)
  and kept next to the RePoE snapshot of the installed game data
  (SNAPSHOT_DIR/repoe/<version>/default_monster_stats.min.json); later loads read the file.
* Rarity factors: game.db `mods` of domain 'monster' that every Magic/Rare/Unique monster gets
  (MonsterMagic2 `monster_life_+%_final_from_rarity` 148 -> life x2.48, MonsterRare2 700 -> x8,
  MonsterUnique2 2800 -> x29; MonsterMagic5/Rare5/Unique5 `monster_rarity_damage_+%_final`
  0/0/-35). A factor missing from the data stays None (unknown), never a guess.
* Waystone tier -> area level: game.db base_items 'Waystone (Tier N)' drop_level, which is 64+N
  for T2-T16 (T2 66 ... T16 80). T1 waystones start dropping at level 58 (late campaign) while
  their map is the first endgame tier, so T1 is read as 65 (64+1) - the same ladder the curated
  progression entry quotes (timesaver/domistae: T11 = 75, T15 = 79, T16 = 80).
* Waystone (domain 'area') and Precursor tablet (domain 'tablet') modifiers with their stats, and
  the tablet bases' implicit mods (TowerAdd<Mechanic>ToMapsImplicit) that name the mechanic.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from poe2mcp import config
from poe2mcp.data.bosses import RARITY_DAMAGE, RARITY_LIFE, REPOE_MONSTER_STATS, parse_monster_stats

STATS_FILE = "default_monster_stats.min.json"
RARITIES = ("magic", "rare", "unique")
_RARITY_MOD_RE = re.compile(r"^Monster(Magic|Rare|Unique)\d+$")
# Only mods that can still roll: area mods with no positive spawn weight are retired ladders.
_MOD_SQL = ("SELECT id, domain, generation_type, text, stats_json, spawn_weights_json FROM mods WHERE "
            "(domain IN ('area', 'tablet') AND generation_type IN ('prefix', 'suffix')) "
            "OR id LIKE 'TowerAdd%ToMapsImplicit' OR (domain = 'monster' AND id GLOB 'Monster[MRU]*[0-9]')")


@dataclass(frozen=True)
class ModRow:
    id: str
    domain: str
    generation_type: str
    text: str
    stats: tuple[tuple[str, float, float], ...]      # (stat id, min, max)


@dataclass
class GameData:
    """What the map simulation reads from game data (one game version)."""
    version: str
    levels: dict[int, dict]                           # DefaultMonsterStats by monster level
    mods: dict[str, ModRow]                           # area/tablet/implicit mods by id
    waystones: dict[int, int]                         # waystone tier -> base drop level
    rarity: dict[str, dict] = field(default_factory=dict)
    source: str = ("DefaultMonsterStats (RePoE export), game.db mods (domains area/tablet/monster), "
                   "game.db base_items Waystone drop levels")

    def level_stats(self, level: int) -> dict | None:
        return self.levels.get(int(level))

    def area_level(self, tier: int) -> tuple[int, str] | None:
        """(area level, how it was derived) for a waystone tier, from the Waystone drop levels."""
        if tier < 1 or tier > max(self.waystones or {0: 0}):
            return None
        drop = self.waystones.get(tier)
        if drop is not None and drop == 64 + tier:
            return drop, f"Waystone (Tier {tier}) drop level {drop} (= 64 + tier)"
        if tier == 1 and self.waystones.get(2) == 66:
            return 65, ("T1 = 65: T2-T16 waystones drop at 64+tier; T1 already drops in the late campaign "
                        f"(drop level {drop}), its map is the first endgame tier")
        if drop is not None:
            return drop, f"Waystone (Tier {tier}) drop level {drop}"
        return None


def rarity_factors(rows: list[ModRow]) -> dict[str, dict]:
    """{'magic': {'life': 2.48, 'damage': 1.0, 'life_mod': 'MonsterMagic2', ...}} from the
    monster-domain rarity mods; a factor not in the data is left out (unknown)."""
    out: dict[str, dict] = {}
    for r in rows:
        m = _RARITY_MOD_RE.match(r.id)
        if not m or r.domain != "monster":
            continue
        rarity = m.group(1).lower()
        for sid, lo, _hi in r.stats:
            if sid == RARITY_LIFE:
                out.setdefault(rarity, {}).update(life=round(1 + lo / 100, 4), life_mod=r.id)
            elif sid == RARITY_DAMAGE:
                out.setdefault(rarity, {}).update(damage=round(1 + lo / 100, 4), damage_mod=r.id)
    return out


def _row(mid, domain, gen, text, stats) -> ModRow:
    st = tuple((str(s[0]), float(s[1] or 0), float(s[2] if s[2] is not None else s[1] or 0)) for s in stats)
    return ModRow(str(mid), str(domain), str(gen), str(text or ""), st)


def from_rows(rows: list, waystones: dict, levels: dict, version: str) -> GameData:
    """GameData from plain rows [id, domain, generation_type, text, [[stat, min, max], ...]]
    (the repo loader and the test fixture use the same shape)."""
    mods = [r if isinstance(r, ModRow) else _row(*r) for r in rows]
    return GameData(version=version, levels=parse_monster_stats(levels),
                    mods={m.id: m for m in mods if m.domain != "monster"},
                    waystones={int(k): int(v) for k, v in waystones.items() if v is not None},
                    rarity=rarity_factors(mods))


def rows_from_repo(repo) -> tuple[list[ModRow], dict[int, int], str]:
    """(mod rows, waystone tier -> drop level, game version) from game.db."""
    rows: list[ModRow] = []
    for r in repo.conn.execute(_MOD_SQL):
        tags = [w.get("tag") for w in json.loads(r["spawn_weights_json"] or "[]") if (w.get("weight") or 0) > 0]
        if r["domain"] == "area" and not tags:
            continue
        stats = [[s.get("id"), s.get("min"), s.get("max")] for s in json.loads(r["stats_json"] or "[]")]
        rows.append(_row(r["id"], r["domain"], r["generation_type"], r["text"], stats))
    way: dict[int, int] = {}
    for r in repo.conn.execute("SELECT name, drop_level FROM base_items WHERE name LIKE 'Waystone (Tier %)'"):
        m = re.search(r"\d+", r["name"])
        if m and r["drop_level"] is not None:
            way[int(m.group())] = int(r["drop_level"])
    return rows, way, game_version(repo.meta())


def game_version(meta: dict) -> str:
    return meta.get("repoe_version") or meta.get("active_version") or "unknown"


def stats_path(version: str) -> Path:
    from poe2mcp.data.ingest.fetch import snapshot_dir
    return snapshot_dir("repoe", version) / STATS_FILE


async def monster_stats(version: str, fetch: bool = True) -> dict | None:
    """DefaultMonsterStats JSON: the saved copy for this game version, else one fetch (saved)."""
    p = stats_path(version)
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    if not fetch:
        return None
    from poe2mcp.http import client
    res = await client().get("github", REPOE_MONSTER_STATS, cache_ttl=None)
    data = res.json()
    if not parse_monster_stats(data):
        raise ValueError("RePoE default_monster_stats has no per-level rows")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    return data


_CACHE: dict[str, GameData] = {}


async def load(fetch: bool = True, repo=None) -> tuple[GameData | None, str | None]:
    """(GameData, None) or (None, why not): game.db must be ingested; the monster stats file is
    read from disk or fetched once. Cached per game version for the process."""
    from poe2mcp.data.repo import GameRepo, empty_db_hint

    hint = empty_db_hint(repo)
    if hint:
        return None, hint
    own = repo is None
    repo = repo or GameRepo()
    try:
        version = game_version(repo.meta())
        if version in _CACHE:
            return _CACHE[version], None
        rows, way, version = rows_from_repo(repo)
    finally:
        if own:
            repo.close()
    try:
        levels = await monster_stats(version, fetch)
    except Exception as e:  # noqa: BLE001 - network/parse failures vary; the tool reports them
        return None, f"monster stats (DefaultMonsterStats) unavailable: {str(e)[:160]}"
    if not levels:
        return None, "monster stats (DefaultMonsterStats) not downloaded yet"
    data = from_rows(rows, way, levels, version)
    _CACHE[version] = data
    return data, None
