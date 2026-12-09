"""Names the guide parsers recognise: gems (active/support), uniques, keystones, notables,
ascendancies — read once from game.db. Without game data the parsers still work on structured
pages and PoB codes; pasted text then yields only links, codes and notes."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import cached_property

# Ascendancy -> class (PoE2 1.0). game.db has ascendancy nodes but no class link; Spirit Walker
# and Martial Artist are left out rather than guessed.
ASCENDANCY_CLASS: dict[str, str] = {
    "Titan": "Warrior", "Warbringer": "Warrior", "Smith of Kitava": "Warrior",
    "Deadeye": "Ranger", "Pathfinder": "Ranger",
    "Amazon": "Huntress", "Ritualist": "Huntress",
    "Stormweaver": "Sorceress", "Chronomancer": "Sorceress", "Disciple of Varashta": "Sorceress",
    "Infernalist": "Witch", "Blood Mage": "Witch", "Lich": "Witch", "Abyssal Lich": "Witch",
    "Tactician": "Mercenary", "Witchhunter": "Mercenary", "Gemling Legionnaire": "Mercenary",
    "Invoker": "Monk", "Acolyte of Chayula": "Monk",
    "Oracle": "Druid", "Shaman": "Druid",
    "Knight": "Duelist", "Master at Arms": "Duelist",
    "Assassin": "Shadow", "Infiltrator": "Shadow",
}
CLASSES = ("Warrior", "Ranger", "Huntress", "Sorceress", "Witch", "Mercenary", "Monk", "Druid",
           "Duelist", "Shadow", "Marauder", "Templar")


def slugify(name: str) -> str:
    """Mobalytics-style slug: "Garukhan's Resolve" -> "garukhans-resolve"."""
    s = name.lower().replace("'", "").replace("’", "")
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


@dataclass
class Catalog:
    gems: dict[str, bool] = field(default_factory=dict)          # name -> is_support
    uniques: set[str] = field(default_factory=set)
    keystones: set[str] = field(default_factory=set)
    notables: set[str] = field(default_factory=set)
    ascendancies: set[str] = field(default_factory=lambda: set(ASCENDANCY_CLASS))
    nodes: dict[int, tuple[str, str]] = field(default_factory=dict)  # id -> (name, kind)

    @property
    def empty(self) -> bool:
        return not self.gems

    @cached_property
    def by_slug(self) -> dict[str, str]:
        m: dict[str, str] = {}
        for n in sorted(self.uniques) + sorted(self.gems):
            m.setdefault(slugify(n), n)
        return m

    def name_for_slug(self, slug: str) -> str:
        """Display name of a gem/unique slug; title-cased slug when unknown."""
        if not slug:
            return ""
        if slug in self.by_slug:
            return self.by_slug[slug]
        words = slug.split("-")
        roman = {"i", "ii", "iii", "iv", "v"}
        return " ".join(w.upper() if w in roman else w.capitalize() for w in words)

    @classmethod
    def from_dict(cls, d: dict) -> Catalog:
        return cls(gems=dict(d.get("gems") or {}), uniques=set(d.get("uniques") or ()),
                   keystones=set(d.get("keystones") or ()), notables=set(d.get("notables") or ()),
                   nodes={int(k): tuple(v) for k, v in (d.get("nodes") or {}).items()})


_LOADED: Catalog | None = None


def load() -> Catalog:
    """The catalog, cached once game data is present (an empty one is retried next call, so a
    data_refresh during the session is picked up)."""
    global _LOADED
    if _LOADED is None:
        cat = _read()
        if not cat.empty:
            _LOADED = cat
        return cat
    return _LOADED


def _read() -> Catalog:
    from poe2mcp.data.repo import GameRepo   # lazy: guides work without game data

    repo = GameRepo()
    try:
        if repo.is_empty():
            return Catalog()
        c = repo.conn
        gems: dict[str, bool] = {}
        for r in c.execute("SELECT name, is_support FROM gems WHERE name IS NOT NULL AND name != ''"):
            gems.setdefault(r["name"], bool(r["is_support"]))
        uniques = {r[0] for r in c.execute("SELECT name FROM uniques WHERE name IS NOT NULL")}
        keystones, notables, nodes = set(), set(), {}
        for r in c.execute("SELECT id, name, kind, ascendancy FROM passive_nodes"
                           " WHERE kind IN ('keystone','notable') AND name IS NOT NULL"):
            nodes[int(r["id"])] = (r["name"], r["kind"])
            if r["ascendancy"] is None:
                (keystones if r["kind"] == "keystone" else notables).add(r["name"])
        return Catalog(gems=gems, uniques=uniques, keystones=keystones, notables=notables, nodes=nodes)
    except Exception:  # noqa: BLE001 — a missing/locked game.db must not break guide parsing
        return Catalog()
    finally:
        repo.close()
