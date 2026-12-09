"""Where bases and mods (with spawn weights) come from.

`ModSource` is what the engine needs. `GameRepoSource` adapts poe2mcp.data.repo.GameRepo
(owned by the ingest workstream, imported lazily so the craft engine works without it);
`FixtureSource` serves a small YAML/dict pool for tests and hand-made what-ifs.

Weight resolution for game data (PoE2 ships no weights in game files):
  * RePoE spawn_weights are 0/1 PRESENCE flags: they only decide whether a mod can spawn on the
    base (first matching tag > 0). They are never used as weights.
  * mod_weights_estimated (poe2db / Craft of Exile, base_tag "Ring", "Gloves:str_dex_armour",
    "Jewel:Ruby"; most specific tag wins) -> confidence "estimated". When sources disagree the
    nominal weight is their mean and [min, max] feeds the sensitivity band.
  * no estimate -> the pool's median estimated weight (or 1000) with confidence "uniform".
Fixture pools may declare real weights with confidence "exact" (hand-made what-ifs, tests).
"""

from __future__ import annotations

import json
import re
import statistics
from pathlib import Path
from typing import Protocol

import yaml

from poe2mcp.craft.model import AFFIXES, BaseDef, ModDef

UNIFORM_WEIGHT = 1000.0


class ModSource(Protocol):
    def describe(self) -> dict: ...
    def base(self, name_or_id: str) -> BaseDef | None: ...
    def pool(self, base: BaseDef) -> list[ModDef]: ...


def first_matching_weight(spawn_weights: list[dict], base_tags) -> float | None:
    """RePoE semantics: the first spawn_weights entry whose tag the base has decides."""
    tags = set(base_tags)
    for sw in spawn_weights or []:
        if sw.get("tag") in tags:
            return float(sw.get("weight") or 0)
    return None


def normalize_text(text: str) -> str:
    """Comparable mod text: numbers -> '#', dash variants unified, whitespace collapsed."""
    t = text.replace("—", "-").replace("–", "-").lower()
    t = re.sub(r"\d+(\.\d+)?", "#", t)
    t = re.sub(r"\s+", "", t)
    return t


def _groups(mod_id: str, groups) -> tuple[str, ...]:
    g = tuple(str(x) for x in (groups or ()))
    return g or (mod_id,)          # a mod without a group still excludes itself


LORDS = ("ulaman", "amanamu", "kurgal")


def lord_of(mod_id: str, name: str = "", spawn_weights=None) -> str:
    """Abyssal lord owning a desecrated-only mod: spawn tag '<lord>_mod', else the affix name
    ("Kurgal's", "of Ulaman"), else the id ("AbyssMod...UlamanPrefix...")."""
    for sw in spawn_weights or []:
        tag = str(sw.get("tag", ""))
        if tag.endswith("_mod") and tag[:-4] in LORDS and float(sw.get("weight") or 0) > 0:
            return tag[:-4]
    hay = f"{name} {mod_id}".lower()
    return next((lord for lord in LORDS if lord in hay), "abyss")


class FixtureSource:
    """In-memory pool: {'bases': [...], 'mods': [...]} (see tests/fixtures/craft/*.yaml)."""

    def __init__(self, data: dict, name: str = "fixture"):
        self.name = name
        self._bases = [BaseDef(id=b["id"], name=b["name"], item_class=b["item_class"],
                               tags=tuple(b.get("tags", ()))) for b in data.get("bases", [])]
        self._mods = list(data.get("mods", []))
        self._essence = list(data.get("essence_mods", []))
        self._desecrated = list(data.get("desecrated_mods", []))

    @classmethod
    def from_file(cls, path: str | Path) -> FixtureSource:
        p = Path(path)
        return cls(yaml.safe_load(p.read_text(encoding="utf-8")), name=p.name)

    def describe(self) -> dict:
        return {"source": f"fixture:{self.name}", "game_version": "fixture"}

    def base(self, name_or_id: str) -> BaseDef | None:
        key = name_or_id.lower()
        return next((b for b in self._bases if key in (b.id.lower(), b.name.lower())), None)

    def pool(self, base: BaseDef) -> list[ModDef]:
        out = []
        for m in self._mods:
            sw = m.get("spawn_weights") or [{"tag": t, "weight": w}
                                            for t, w in (m.get("weights") or {}).items()]
            w = first_matching_weight(sw, base.tags)
            if not w:
                continue
            lo, hi = m.get("weight_range") or (None, None)
            out.append(ModDef(id=m["id"], affix=m["affix"], groups=_groups(m["id"], m.get("groups")),
                              level=int(m.get("level", 1)), weight=w,
                              confidence=m.get("confidence", "exact"),
                              weight_source=m.get("weight_source", "fixture"),
                              weight_lo=lo, weight_hi=hi,
                              tier=m.get("tier"), tags=tuple(m.get("tags", ())),
                              text=m.get("text", m["id"]), name=m.get("name", ""),
                              ladder=m.get("ladder", "")))
        return out

    def essence_mods(self) -> list[ModDef]:
        """Essence-only mods (never rolled randomly; only granted by essences)."""
        return [ModDef(id=m["id"], affix=m["affix"], groups=_groups(m["id"], m.get("groups")),
                       level=int(m.get("level", 1)), confidence="exact", tier=m.get("tier"),
                       tags=tuple(m.get("tags", ())), text=m.get("text", m["id"]),
                       name=m.get("name", ""), ladder=m.get("ladder", ""))
                for m in self._essence]

    def desecrated_pool(self, base: BaseDef) -> list[ModDef]:
        """Desecrated-only (Abyssal lord) mods of the base: `desecrated_mods` entries whose
        weights/spawn_weights name one of the base's tags; `lord` as given or derived."""
        out = []
        for m in self._desecrated:
            sw = m.get("spawn_weights") or [{"tag": t, "weight": w}
                                            for t, w in (m.get("weights") or {}).items()]
            w = first_matching_weight(sw, base.tags)
            if not w:
                continue
            out.append(ModDef(id=m["id"], affix=m["affix"], groups=_groups(m["id"], m.get("groups")),
                              level=int(m.get("level", 1)), weight=w,
                              confidence=m.get("confidence", "exact"), weight_source="fixture",
                              tier=m.get("tier"), tags=tuple(m.get("tags", ())),
                              text=m.get("text", m["id"]), name=m.get("name", ""),
                              ladder=m.get("ladder", ""),
                              lord=m.get("lord") or lord_of(m["id"], m.get("name", ""))))
        return out


class GameRepoSource:
    """Adapter over poe2mcp.data.repo.GameRepo (DATA_CONTRACT.md)."""

    def __init__(self, repo):
        self.repo = repo
        self._pools: dict[str, list[ModDef]] = {}
        self._essence: list[ModDef] | None = None

    @classmethod
    def open(cls) -> GameRepoSource | None:
        from poe2mcp import config
        if not config.GAME_DB.exists():
            return None
        try:
            from poe2mcp.data.repo import GameRepo
        except ImportError:
            return None
        return cls(GameRepo(config.GAME_DB))

    def describe(self) -> dict:
        meta = self.repo.meta()
        return {"source": "game.db", "game_version": meta.get("active_version"),
                "repoe_version": meta.get("repoe_version"), "ingested_at": meta.get("ingested_at")}

    def base(self, name_or_id: str) -> BaseDef | None:
        b = self.repo.base(name_or_id)
        if not b:
            return None
        return BaseDef(id=b["id"], name=b.get("name", ""), item_class=b.get("item_class", ""),
                       tags=tuple(_col(b, "tags") or ()))

    def pool(self, base: BaseDef) -> list[ModDef]:
        if base.id in self._pools:
            return self._pools[base.id]
        rows = []
        for m in self.repo.mods_for_base(base.id, generation_types=AFFIXES):
            if m.get("is_essence_only") in (1, "1", True) or m.get("generation_type") not in AFFIXES:
                continue
            if m.get("pool", "normal") != "normal":
                continue
            sw = _col(m, "spawn_weights")
            if sw and not first_matching_weight(sw, base.tags):
                continue                      # presence flag says: cannot spawn on this base
            rows.append((m, self._estimates(m["id"], base)))
        known = [statistics.fmean(w.values()) for _, w in rows if w]
        fallback = statistics.median(known) if known else UNIFORM_WEIGHT
        out = []
        for m, ws in rows:
            vals = list(ws.values())
            if vals:
                weight, conf = statistics.fmean(vals), "estimated"
                lo, hi = (min(vals), max(vals)) if len(set(vals)) > 1 else (None, None)
                wsrc = "+".join(sorted(ws))
            else:
                weight, conf, lo, hi, wsrc = fallback, "uniform", None, None, "none"
            tier = m.get("tier")
            out.append(ModDef(id=m["id"], affix=m["generation_type"],
                              groups=_groups(m["id"], _col(m, "groups") or [m.get("group")]),
                              level=int(m.get("required_level") or 1), weight=weight,
                              confidence=conf, weight_source=wsrc, weight_lo=lo, weight_hi=hi,
                              tier=int(tier) if tier not in (None, "") else None,
                              tags=tuple(_col(m, "implicit_tags") or ()),
                              text=m.get("text") or m.get("name") or m["id"],
                              name=m.get("name") or "",
                              # mods_for_base lists the mod under mods_by_base.mod_group
                              ladder=str(m.get("group") or m.get("type") or "")))
        self._pools[base.id] = out
        return out

    def desecrated_pool(self, base: BaseDef) -> list[ModDef]:
        """Desecrated-only (Abyssal lord) mods of the base (mods_by_base pool 'desecrated', what
        mods_for_base lists as 'desecrated'). No source publishes their weights: they get the
        base's median estimated weight with confidence 'uniform', so the sensitivity range covers
        the guess."""
        key = "des:" + base.id
        if key in self._pools:
            return self._pools[key]
        normal = [m.weight for m in self.pool(base) if m.confidence == "estimated"]
        fallback = statistics.median(normal) if normal else UNIFORM_WEIGHT
        out = []
        for m in self.repo.mods_for_base(base.id, generation_types=("desecrated",)):
            if m.get("pool") != "desecrated" or m.get("generation_type") not in AFFIXES:
                continue
            ws = self._estimates(m["id"], base)
            weight, conf = (statistics.fmean(ws.values()), "estimated") if ws else (fallback, "uniform")
            tier = m.get("tier")
            out.append(ModDef(id=m["id"], affix=m["generation_type"],
                              groups=_groups(m["id"], _col(m, "groups") or [m.get("group")]),
                              level=int(m.get("required_level") or 1), weight=weight,
                              confidence=conf, weight_source="+".join(sorted(ws)) or "none",
                              tier=int(tier) if tier not in (None, "") else None,
                              tags=tuple(_col(m, "implicit_tags") or ()),
                              text=m.get("text") or m.get("name") or m["id"],
                              name=m.get("name") or "",
                              ladder=str(m.get("group") or m.get("type") or ""),
                              lord=lord_of(m["id"], m.get("name") or "",
                                           _col(m, "spawn_weights"))))
        self._pools[key] = out
        return out

    def essence_mods(self) -> list[ModDef]:
        """Essence-only explicit mods of the item domain ("(4-6)% increased maximum Mana" from a
        Perfect Essence of the Mind on a ring): they are not in any random pool, so guaranteed
        essence mods that the base's pool lacks are looked up here by text."""
        if self._essence is None:
            rows = self.repo.conn.execute(
                "SELECT id, name, generation_type, required_level, groups_json, text, type FROM mods"
                " WHERE is_essence_only = 1 AND domain = 'item'"
                " AND generation_type IN ('prefix', 'suffix')").fetchall()
            out = []
            for r in rows:
                groups = json.loads(r["groups_json"]) if r["groups_json"] else []
                out.append(ModDef(id=r["id"], affix=r["generation_type"],
                                  groups=_groups(r["id"], groups),
                                  level=int(r["required_level"] or 1), confidence="exact",
                                  text=r["text"] or r["id"], name=r["name"] or "",
                                  ladder=r["type"] or ""))
            self._essence = out
        return self._essence

    def _estimates(self, mod_id: str, base: BaseDef) -> dict[str, float]:
        """{source: weight} for the most specific base_tag that has rows (1 = poe2db placeholder,
        never published by ingest, so any row here is a real sample)."""
        prefs = [f"{base.item_class}:{base.name}"] + [f"{base.item_class}:{t}" for t in base.tags] \
            + [base.item_class] + list(base.tags)
        rank = {t: i for i, t in enumerate(prefs)}
        rows = [e for e in self.repo.estimated_weights(mod_id)
                if e.get("base_tag") in rank and float(e.get("weight") or 0) > 0]
        if not rows:
            return {}
        best = min(rank[e["base_tag"]] for e in rows)
        return {str(e.get("source", "estimate")): float(e["weight"])
                for e in rows if rank[e["base_tag"]] == best}


def _col(row: dict, name: str):
    """GameRepo returns decoded JSON columns; accept both `x` and `x_json` keys."""
    return row.get(name, row.get(name + "_json"))


_DEFAULT: list = []
_AUTO: dict = {}


def set_default_source(src: ModSource | None) -> None:
    """Override the source used by MCP tools (tests, custom pools). None -> auto again."""
    _DEFAULT.clear()
    if src is not None:
        _DEFAULT.append(src)


def get_default_source() -> ModSource | None:
    """The forced source, else game.db — kept per process while game.db is unchanged, so the
    per-base pools (weights resolved per mod) are built once, not on every tool call."""
    if _DEFAULT:
        return _DEFAULT[0]
    from poe2mcp import config
    try:
        stamp = (str(config.GAME_DB), config.GAME_DB.stat().st_mtime)
    except OSError:
        return None
    if _AUTO.get("stamp") != stamp:
        _AUTO.update(stamp=stamp, src=GameRepoSource.open())
    return _AUTO["src"]
