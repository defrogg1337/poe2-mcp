"""RePoE poe2 JSON -> game.db rows. Pure functions over decoded JSON (no I/O, no network).

Real structure (RePoE PoE2 0.5.5.10, checked 2026-12-08):
- mods.json: {mod_id: {domain, generation_type, required_level, groups[], type, name,
  spawn_weights[{tag, weight}], stats[{id, min, max}], text?, implicit_tags[], adds_tags[],
  is_essence_only, generation_weights[], grants_effects[]}}. spawn weights are 0/1 presence
  flags in PoE2, not real weights. `text` carries "[Key|Shown]" link markup; ~20% have none.
- mods_by_base.json: {class_name: {"tag,set": {bases: [base ids], mods: {generation_type:
  {group: {mod_id: required_level}}}}}} — only domain "item" mods; desecrated (abyss) mods
  are added here from spawn tags.
- base_items.json: {metadata_id: {name, item_class, tags[], implicits[], drop_level,
  properties{}, requirements?{}, release_state, domain, ...}}.
- skill_gems.json: {gem_id: {base_item{display_name, id}, gem_type, grants_skills[], tags[],
  support_text?, requirement_weights{}, recommended_supports[], color, ...}};
  skills.json: {skill_id: {active_skill{description, types[]}, per_level{lvl: {costs, ...}},
  static{reservations, costs, cooldown, stored_uses, cost_multiplier, attack_speed_multiplier}
  (level-independent values, NOT repeated in per_level),
  stat_sets[{label?, static{stat_text, quality_stats, crit_chance, damage_multiplier?},
  per_level{lvl: {stat_text{ids: text}, damage_multiplier?}}}], support_gem?{allowed_types,
  excluded_types}, cast_time}}. damage_multiplier = attack damage / damage effectiveness in %.
- uniques.json: {n: {id, name, item_class, ...}} — names only, no mods (those come from PoB).
- stat_translations/*.json: [{ids[], English[{condition[], format[], index_handlers[],
  string}], trade_stats?[]}].
Every accessor uses .get(): the format "may change at any time".
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable

from poe2mcp.data.text import Translator, clean_markup


def dumps(o) -> str:
    return json.dumps(o, ensure_ascii=False, separators=(",", ":"))


def spawns_on(spawn_weights: Iterable[dict], tags: Iterable[str]) -> bool:
    """PoE spawn rule: the first spawn_weights entry whose tag the base has decides."""
    tags = set(tags)
    for w in spawn_weights or []:
        if w.get("tag") in tags:
            return (w.get("weight") or 0) > 0
    return False


def _ladder(levels: dict[str, int]) -> dict[str, int]:
    """{mod_id: level} -> {mod_id: tier}; tier 1 = highest level, equal levels share a tier."""
    order = sorted(set(levels.values()), reverse=True)
    rank = {lvl: i + 1 for i, lvl in enumerate(order)}
    return {mid: rank[lvl] for mid, lvl in levels.items()}


# --- mods -----------------------------------------------------------------------------------

def mod_text(mod_id: str, m: dict, tr: Translator) -> str:
    if m.get("text"):
        return clean_markup(m["text"])
    return "\n".join(tr.render(m.get("stats") or []))


def build_mods(mods: dict, tr: Translator, version: str, global_tiers: dict[str, int]) -> list[tuple]:
    rows = []
    for mid, m in mods.items():
        sw = m.get("spawn_weights") or []
        essence_only = bool(m.get("is_essence_only")) or (
            "Essence" in mid and m.get("domain") == "item"
            and not any((w.get("weight") or 0) > 0 for w in sw))
        rows.append((
            mid, m.get("name") or "", m.get("domain"), m.get("generation_type"),
            int(m.get("required_level") or 0), dumps(m.get("groups") or []),
            dumps(m.get("families") or m.get("family") or []), dumps(m.get("implicit_tags") or []),
            dumps(sw), dumps(m.get("stats") or []), mod_text(mid, m, tr), int(essence_only),
            global_tiers.get(mid), version, m.get("type") or "", dumps(m.get("adds_tags") or []),
        ))
    return rows


def global_tiers(mods: dict, spawnable: Iterable[str]) -> dict[str, int]:
    """Absolute tier of every spawnable mod within (domain, generation_type, type).

    The contract's tier is per item class, but one mod id serves many classes, so the mods
    table holds the absolute ladder position; the per-base tier is mods_by_base.tier.
    """
    ladders: dict[tuple, dict[str, int]] = defaultdict(dict)
    for mid in spawnable:
        m = mods.get(mid)
        if not m:
            continue
        key = (m.get("domain"), m.get("generation_type"),
               m.get("type") or next(iter(m.get("groups") or []), mid))
        ladders[key][mid] = int(m.get("required_level") or 0)
    out: dict[str, int] = {}
    for levels in ladders.values():
        out.update(_ladder(levels))
    return out


def build_mods_by_base(mbb: dict, mods: dict, base_items: dict) -> list[tuple]:
    """(base_id, mod_id, tier, pool, group) rows.

    "normal" pool: RePoE mods_by_base (already resolved against base tags by RePoE).
    "desecrated" pool: abyss/desecrated mods, which RePoE leaves out, from spawn tags.
    """
    rows: list[tuple] = []
    for tagsets in (mbb or {}).values():
        for ent in (tagsets or {}).values():
            ladder_rows = []
            for gen, groups in (ent.get("mods") or {}).items():
                for group, ms in (groups or {}).items():
                    if isinstance(ms, list):  # tolerate a list-of-ids variant of the format
                        ms = {mid: int(mods.get(mid, {}).get("required_level") or 0) for mid in ms}
                    for mid, tier in _ladder({k: int(v or 0) for k, v in ms.items()}).items():
                        ladder_rows.append((mid, tier, "normal", group))
            for b in ent.get("bases") or []:
                rows.extend((b, *r) for r in ladder_rows)

    desecrated = {mid: m for mid, m in mods.items()
                  if m.get("domain") == "desecrated" and m.get("generation_type") in ("prefix", "suffix")}
    by_tags: dict[frozenset, list[tuple]] = {}
    for bid, b in base_items.items():
        if b.get("domain") != "item":
            continue
        tags = frozenset(b.get("tags") or [])
        if tags not in by_tags:
            ladders: dict[tuple, dict[str, int]] = defaultdict(dict)
            for mid, m in desecrated.items():
                if spawns_on(m.get("spawn_weights"), tags):
                    group = next(iter(m.get("groups") or []), m.get("type") or mid)
                    ladders[(m["generation_type"], group)][mid] = int(m.get("required_level") or 0)
            by_tags[tags] = [(mid, tier, "desecrated", g)
                             for (gen, g), levels in ladders.items()
                             for mid, tier in _ladder(levels).items()]
        rows.extend((bid, *r) for r in by_tags[tags])
    return rows


# --- base items / currency -------------------------------------------------------------------

def build_bases(base_items: dict, version: str) -> list[tuple]:
    return [(bid, b.get("name") or "", b.get("item_class") or "", dumps(b.get("tags") or []),
             dumps(b.get("implicits") or []), int(b.get("drop_level") or 0),
             dumps(b.get("properties") or {}), dumps(b.get("requirements") or {}), version,
             b.get("release_state") or "", b.get("domain") or "")
            for bid, b in base_items.items()]


# Stackables a player trades/crafts with. Runes/soul cores/talismans are class SoulCore.
CURRENCY_CLASSES = ("StackableCurrency", "Currency", "Omen", "SoulCore", "UncutSkillGemStackable",
                    "UncutSupportGemStackable", "UncutReservationGemStackable")


def _usable(b: dict) -> bool:
    name = b.get("name") or ""
    return bool(name) and not name.startswith("[") and b.get("release_state") not in ("unreleased", "legacy")


def augment_text(aug: dict) -> str:
    parts = []
    for cat, v in (aug.get("categories") or {}).items():
        lines = " / ".join(clean_markup(t).replace("\n", " ") for t in v.get("stat_text") or [])
        if lines:
            parts.append(f"{cat}: {lines}")
    head = f"Augment (req. level {aug['required_level']})" if aug.get("required_level") else "Augment"
    return f"{head}. " + "; ".join(parts) if parts else ""


def build_currency(base_items: dict, augments: dict, version: str) -> list[tuple]:
    rows = []
    for bid, b in base_items.items():
        if b.get("item_class") not in CURRENCY_CLASSES or not _usable(b):
            continue
        props = b.get("properties") or {}
        desc = clean_markup(props.get("description") or "")
        aug = augment_text(augments.get(bid) or {})
        desc = " ".join(x for x in (desc, aug) if x)
        rows.append((bid, b["name"], desc, props.get("stack_size"), version, b["item_class"]))
    return rows


# --- gems ----------------------------------------------------------------------------------

_ROMAN_SUFFIX = re.compile(r"\s+(?:I|II|III|IV|V)$")


def _quality_text(q: dict) -> str:
    return clean_markup(re.sub(r"\{[^}]*\}", "#", q.get("stat") or ""))


# Cost/reservation keys of a skill. RePoE puts them in skills[*].per_level when they scale with
# level and in skills[*].static when they do not (Herald of Ice: static {reservations:{spirit:30}},
# per_level {} — reading per_level alone made such gems look free).
_COST_KEYS = ("costs", "reservations", "cooldown", "stored_uses", "cost_multiplier",
              "attack_speed_multiplier", "cooldown_bypass_type")


def _set_label(ss: dict, i: int) -> str:
    label = ss.get("label")
    if isinstance(label, list) and label and isinstance(label[0], str):
        return label[0]
    return "skill" if i == 0 else f"set {i + 1}"


def _by_set(values: dict[str, float]) -> float | dict[str, float]:
    """One stat set -> the bare number; several -> {stat set label: value}."""
    return next(iter(values.values())) if len(values) == 1 else values


def build_gems(skill_gems: dict, skills: dict, base_items: dict, version: str) -> list[tuple]:
    names_by_id = {gid: (g.get("base_item") or {}).get("display_name") for gid, g in skill_gems.items()}
    rows = []
    for gid, g in skill_gems.items():
        name = (g.get("base_item") or {}).get("display_name") or (base_items.get(gid) or {}).get("name") or gid
        gem_type = g.get("gem_type") or ""
        is_support = gem_type == "support"
        granted = [skills[s] for s in g.get("grants_skills") or [] if s in skills]
        active = next((s["active_skill"] for s in granted if s.get("active_skill")), {})
        description = clean_markup(g.get("support_text") or active.get("description") or "")

        levels: dict[str, dict] = {}
        static_text: list[str] = []
        quality: list[str] = []
        crit = None
        static_costs: dict = {}
        static_dmg: dict[str, float] = {}
        dmg_by_level: dict[str, dict[str, float]] = {}
        for sk in granted:
            for k, v in (sk.get("static") or {}).items():
                if k in _COST_KEYS and k not in static_costs:
                    static_costs[k] = v
            for lvl, pl in (sk.get("per_level") or {}).items():
                slot = levels.setdefault(str(lvl), {})
                for k in _COST_KEYS:
                    if k in (pl or {}) and k not in slot:
                        slot[k] = pl[k]
            for i, ss in enumerate(sk.get("stat_sets") or []):
                label = _set_label(ss, i)
                named = label not in ("skill", f"set {i + 1}")
                prefix = f"[{label}] " if i > 0 and named else ""
                st = ss.get("static") or {}
                static_text += [prefix + clean_markup(t) for t in (st.get("stat_text") or {}).values()]
                quality += [_quality_text(q) for q in st.get("quality_stats") or []]
                if crit is None and st.get("crit_chance") is not None:
                    crit = st["crit_chance"] / 100
                if st.get("damage_multiplier") is not None:
                    static_dmg.setdefault(label, st["damage_multiplier"])
                for lvl, pl in (ss.get("per_level") or {}).items():
                    pl = pl or {}
                    texts = [prefix + clean_markup(t) for t in (pl.get("stat_text") or {}).values()]
                    if texts:
                        levels.setdefault(str(lvl), {}).setdefault("text", []).extend(texts)
                    if pl.get("damage_multiplier") is not None:
                        dmg_by_level.setdefault(str(lvl), {}).setdefault(label, pl["damage_multiplier"])
        for lvl, dm in dmg_by_level.items():
            levels.setdefault(lvl, {})["damage_multiplier_pct"] = _by_set(dm)
        levels = {k: levels[k] for k in sorted(levels, key=lambda x: int(x) if x.isdigit() else 0)}

        sup = next((s["support_gem"] for s in granted if s.get("support_gem")), None)
        extra = {
            "gem_type": gem_type, "color": g.get("color"), "skills": g.get("grants_skills") or [],
            "types": active.get("types") or [], "weapon_restrictions": active.get("weapon_restrictions") or [],
            "static_text": list(dict.fromkeys(static_text)), "quality_text": list(dict.fromkeys(quality)),
            "crit_chance_pct": crit,
            "cast_time_s": next((s["cast_time"] / 1000 for s in granted if s.get("cast_time")), None),
            "recommended_supports": [names_by_id.get(r) or r.rsplit("/", 1)[-1]
                                     for r in g.get("recommended_supports") or []],
            "support": {k: sup.get(k) for k in ("allowed_types", "excluded_types", "added_types") if sup.get(k)}
            if sup else None,
            "crafting_types": g.get("crafting_types") or [], "is_lineage": bool(g.get("is_lineage")),
            # Level-independent values; a level's own entry in levels_json overrides them.
            "static_costs": static_costs or None,
            "damage_multiplier_pct": _by_set(static_dmg) if static_dmg else None,
        }
        requirements = {"attribute_weights": g.get("requirement_weights") or {},
                        "drop_level": (base_items.get(gid) or {}).get("drop_level")}
        rows.append((gid, name, int(is_support), dumps(g.get("tags") or []), description,
                     dumps(requirements), dumps(levels),
                     _ROMAN_SUFFIX.sub("", name) if is_support else None, version, dumps(extra)))
    return rows


# --- stat translations -------------------------------------------------------------------------

def build_stat_translations(entries: list[dict]) -> list[tuple]:
    seen: dict[str, str] = {}
    for e in entries:
        payload = None
        for sid in e.get("ids") or []:
            if sid not in seen:
                payload = payload or dumps(e)
                seen[sid] = payload
    return list(seen.items())
