"""GGG poe2-skilltree-export data.json -> passive_nodes rows.

Real structure (commit "0.5.5" bd87e65, checked 2026-12-08): top-level keys tree, classes,
groups, nodes, edges, skillOverrides, jewelSlots, min_x/min_y/max_x/max_y.
nodes: {"<skill id>": {skill, id, name, stats[str], x, y, group, orbit, orbitIndex,
out[str ids], in[str ids], isNotable?, isKeystone?, isMastery?, isJewelSocket?,
ascendancyId? ("Druid1"), isAscendancyStart?, classStartIndex?[int], grantedStrength?, ...}}
plus a pseudo node "root". classes[].ascendancies[] map ascendancy ids to names.
skillOverrides: {"<skill id>": {id, skill, name, stats, isNotable?, ascendancyId?, granted*}}
(80 alternate nodes, none of them in `nodes`); classes[].overridePairs and
classes[].ascendancies[].overridePairs map {replaced node id: override skill id} — a dict when
used (Witch, Huntress, Druid class starts; Abyssal Lich "Witch3b" over Lich "Witch3"), else [].
"""

from __future__ import annotations

from poe2mcp.data.ingest.repoe import dumps
from poe2mcp.data.text import clean_markup

_EXTRA_KEYS = ("grantedStrength", "grantedDexterity", "grantedIntelligence", "grantedPassivePoints",
               "isGenericAttribute", "isAscendancyStart", "isMultipleChoice", "isMultipleChoiceOption",
               "multipleChoiceParent", "flavourText", "recipe", "unlockConstraint", "isFree")


def node_kind(n: dict) -> str:
    if n.get("classStartIndex") is not None:
        return "class_start"
    if n.get("isKeystone"):
        return "keystone"
    if n.get("isJewelSocket"):
        return "jewel_socket"
    if n.get("isMastery"):
        return "mastery"
    if n.get("isNotable"):
        return "notable"
    if n.get("ascendancyId"):
        return "ascendancy"
    return "normal"


def _int(x) -> int | None:
    try:
        return int(x)
    except (TypeError, ValueError):
        return None


def _stats(n: dict) -> list[str]:
    return [clean_markup(line) for s in n.get("stats") or [] for line in str(s).split("\n") if line]


def _extra(n: dict) -> dict:
    extra = {k: n[k] for k in _EXTRA_KEYS if k in n}
    if n.get("grantedSkill"):
        gs = n["grantedSkill"]
        extra["granted_skill"] = gs.get("typeLine") or gs.get("baseType") if isinstance(gs, dict) else gs
    return extra


def _override_holders(classes: list[dict]) -> list[tuple[str, str | None, dict]]:
    """(display name, ascendancy name or None, {replaced node id: override skill id}).

    overridePairs sit on a class (its start-area nodes differ for that class: Witch, Huntress,
    Druid) or on an alternate ascendancy that reuses another one's tree (Abyssal Lich = Lich
    with 13 nodes swapped). Empty pairs are exported as [] — skipped.
    """
    out = []
    for c in classes:
        if isinstance(c.get("overridePairs"), dict) and c["overridePairs"]:
            out.append((c.get("name") or "", None, c["overridePairs"]))
        for a in c.get("ascendancies") or []:
            if isinstance(a.get("overridePairs"), dict) and a["overridePairs"]:
                name = a.get("name") or a.get("id") or ""
                out.append((name, name, a["overridePairs"]))
    return out


def build_passives(tree: dict, version: str) -> list[tuple]:
    """Tree nodes plus the alternate nodes of `skillOverrides`.

    An override row takes the replaced node's position and neighbours, its own id (the
    override skill id, never a node id), name and stats, and extra {override: true,
    replaces, replaces_name, applies_to}. Nodes of the base ascendancy that the alternate one
    keeps unchanged get extra.also_ascendancy, so listing "Abyssal Lich" returns its full tree.
    """
    classes = tree.get("classes") or []
    class_names = [c.get("name") for c in classes]
    asc_names = {a.get("id"): a.get("name") or a.get("id")
                 for c in classes for a in c.get("ascendancies") or []}
    nodes = tree.get("nodes") or {}
    holders = _override_holders(classes)
    also: dict[str, list[str]] = {}            # base node id -> alternate ascendancies sharing it
    for _, asc, pairs in holders:
        if not asc:
            continue
        base_ascs = {nodes.get(str(b), {}).get("ascendancyId") for b in pairs} - {None}
        for key, n in nodes.items():
            if n.get("ascendancyId") in base_ascs and key not in pairs:
                also.setdefault(key, []).append(asc)

    rows = []
    for key, n in nodes.items():
        nid = _int(n.get("skill")) if n.get("skill") is not None else _int(key)
        if nid is None:
            continue  # "root"
        adj = sorted({v for v in map(_int, list(n.get("out") or []) + list(n.get("in") or [])) if v is not None})
        extra = _extra(n)
        if n.get("classStartIndex") is not None:
            idx = n["classStartIndex"]
            idx = idx if isinstance(idx, list) else [idx]
            extra["class_start"] = [class_names[i] for i in idx if isinstance(i, int) and i < len(class_names)]
        if key in also:
            extra["also_ascendancy"] = also[key]       # keep last: repo.passives() matches on it
        asc = n.get("ascendancyId")
        rows.append((nid, clean_markup(n.get("name") or ""), node_kind(n),
                     asc_names.get(asc, asc) if asc else None, dumps(_stats(n)),
                     n.get("x"), n.get("y"), _int(n.get("group")), dumps(adj), version, dumps(extra)))

    overrides = tree.get("skillOverrides") or {}
    taken = {r[0] for r in rows}
    placed: set[str] = set()
    for holder, asc, pairs in holders:
        for base_key, ov_key in pairs.items():
            ov, base = overrides.get(str(ov_key)), nodes.get(str(base_key))
            oid = _int((ov or {}).get("skill", ov_key))
            if not ov or base is None or oid is None or oid in taken:
                continue
            taken.add(oid)
            placed.add(str(ov_key))
            adj = sorted({v for v in map(_int, list(base.get("out") or []) + list(base.get("in") or []))
                          if v is not None})
            extra = _extra(ov) | {"override": True, "replaces": _int(base_key),
                                  "replaces_name": clean_markup(base.get("name") or ""), "applies_to": holder}
            kind = node_kind(ov | {"ascendancyId": ov.get("ascendancyId") or asc} if asc else ov)
            rows.append((oid, clean_markup(ov.get("name") or ""), kind, asc, dumps(_stats(ov)),
                         base.get("x"), base.get("y"), _int(base.get("group")), dumps(adj), version,
                         dumps(extra)))
    # Overrides no class/ascendancy pairs with (generic attribute choices, Pathfinder's
    # alternate attribute nodes): no fixed position, kept so the names resolve.
    for ov_key, ov in overrides.items():
        oid = _int((ov or {}).get("skill", ov_key))
        if ov_key in placed or oid is None or oid in taken:
            continue
        taken.add(oid)
        asc = ov.get("ascendancyId")
        rows.append((oid, clean_markup(ov.get("name") or ""), node_kind(ov),
                     asc_names.get(asc, asc) if asc else None, dumps(_stats(ov)), None, None, None,
                     "[]", version, dumps(_extra(ov) | {"override": True, "override_id": ov.get("id")})))
    return rows
