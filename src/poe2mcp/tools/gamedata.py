"""Game data tools: lookup of mods/bases/gems/uniques/passives/currency, data status and refresh.

Outputs are deliberately compact (context budget): long lists are cut and carry a total,
long texts are trimmed. Every fact-bearing result carries `patch`, `source`, `confidence`.
"""

from __future__ import annotations

import json
import re

from poe2mcp.data.repo import AFFIXES, EMPTY_HINT, KINDS, PASSIVE_KINDS, GameRepo, weights_hint

REFRESH_PARTS = ("repoe", "tree", "weights")
WEIGHT_NOTE = "no estimated weights for this base (RePoE spawn weights are 0/1 presence flags)"
NOT_GAME_DATA_HINT = ("game.db holds items, mods, gems, uniques, passives and currency only - no "
                      "monsters, bosses, areas or league mechanics. Try kb_search(query=...) or, "
                      "for a boss, boss_readiness(boss=...).")
MAX_LOOKUP = 30
# PoB unique lists carry variant bookkeeping lines that are not item mods.
_META_LINE = re.compile(r"^(Selected Alt Variant[\w ]*|Variant|Sockets|League|Source|LevelReq|Implicits):\s")
_SIGNED_RANGE = re.compile(r"\((-?\d+(?:\.\d+)?)-(-?\d+(?:\.\d+)?)\)")

_REPO: list[GameRepo] = []


def repo() -> GameRepo:
    if not _REPO:
        _REPO.append(GameRepo())
    return _REPO[0]


def set_repo(r: GameRepo | None) -> None:
    """Point the tools at another game.db (tests). None -> default path again."""
    for old in _REPO:
        old.close()
    _REPO.clear()
    if r is not None:
        _REPO.append(r)


def _trim(s: str | None, n: int = 200) -> str:
    s = (s or "").replace("\n", " / ")
    return s if len(s) <= n else s[: n - 1] + "…"


def _ctx(r: GameRepo, source: str = "RePoE poe2 (game files)") -> dict:
    return {"patch": r.meta().get("active_version"), "source": source, "confidence": "game-files"}


def _implicit_texts(r: GameRepo, mod_ids: list[str] | None) -> list[str]:
    out = []
    for mid in mod_ids or []:
        m = r.mod(mid)
        out.append(_trim(m["text"], 120) if m and m["text"] else mid)
    return out


def _suggest(r: GameRepo, query: str, kind: str) -> list[str]:
    return [h["name"] for h in r.search(query, kind=kind, limit=5)]


def _match(r: GameRepo, asked: str, found: str, kind: str) -> dict:
    """`matched_by` + alternatives, so a fuzzy hit is never mistaken for the asked name."""
    if asked.strip().lower() == (found or "").lower():
        return {"matched_by": "name"}
    alts = [n for n in _suggest(r, asked, kind) if n != found][:4]
    if re.sub(r"\s+I+$", "", found or "").lower() == asked.strip().lower():
        note = f"{asked!r} comes in tiers; this is {found!r} (other tiers: see alternatives)"
    else:
        note = (f"no {kind} is named exactly {asked!r} in game data; this is the closest name, {found!r}, "
                f"which may be a different {kind}")
    return {"matched_by": "fuzzy", "asked": asked, "fuzzy_note": note, **({"alternatives": alts} if alts else {})}


def _words_in(words: list[str], text: str) -> bool:
    t = text.lower()
    return all(w in t for w in words)


def _norm_line(line: str) -> str:
    """'(-25-25)%' -> '(-25 to 25)%': a signed range written with '-' reads as a subtraction."""
    def sub(m: re.Match) -> str:
        a, b = m[1], m[2]
        return f"({a} to {b})" if a.startswith("-") or b.startswith("-") else m[0]
    return _SIGNED_RANGE.sub(sub, line)


def _unique_lines(u: dict) -> tuple[list[str], list[str]]:
    """(implicits, explicits) without PoB variant bookkeeping lines, ranges normalised."""
    lines = [x for x in u["mods_text"] or [] if not _META_LINE.match(x)]
    imp = list(u["implicits"] or [])
    rest = lines[len(imp):] if lines[:len(imp)] == imp else [x for x in lines if x not in imp]
    return [_norm_line(x) for x in imp], [_norm_line(x) for x in rest]


def _unique_line(u: dict, n: int = 110) -> str:
    """One-line summary of a unique: its explicit mods joined, trimmed."""
    imp, exp = _unique_lines(u)
    return _trim("; ".join(exp or imp), n)


def _kb_titles(query: str, limit: int = 5) -> list[dict]:
    """Knowledge-base entries whose title contains every word of the query.

    Bosses, areas and mechanics live in kb.db, not game.db. Read-only; empty when the
    knowledge base has not been built yet or cannot be read (it is an optional hint).
    """
    words = re.findall(r"\w+", query.lower())
    if not words:
        return []
    try:
        from poe2mcp import config
        if not config.KB_DB.exists():
            return []
        from poe2mcp.kb import index
        rows = index.get_chunks(" AND ".join("title LIKE ?" for _ in words),
                                tuple(f"%{w}%" for w in words),
                                order="(doc LIKE 'content/%') DESC, authority_rank DESC, n LIMIT 50")
    except Exception:  # noqa: BLE001 - a hint must never break the lookup
        return []
    out, seen = [], set()
    for c in rows:
        if c["title"] in seen:
            continue
        seen.add(c["title"])
        out.append({"title": _trim(c["title"], 100), "category": c.get("category"), "patch": c.get("patch")})
        if len(out) >= limit:
            break
    return out


# --- newer release than the installed game data ---------------------------------------------
# Official notes of a release (1.0) can be out while game.db is still the previous one (0.5):
# the tools then print old numbers. They attach the official lines that change the thing
# (poe2mcp.tools.impact) and the curated entries named after it, and answer names that exist
# only in the new release from those entries instead of fuzzy-matching an unrelated old item.
_GEM_TAGS = frozenset({"gem", "support", "skill", "new-skill", "new-support"})
_UNIQUE_TAGS = frozenset({"unique"})
_PASSIVE_TAGS = frozenset({"ascendancy", "new-ascendancy", "keystone", "notable"})
_GRANTS_SKILL = "Grants Skill: Level {} {}"


def _pending(r: GameRepo) -> str | None:
    """'1.0' when official notes of a newer release than game.db are saved, else None."""
    try:
        from poe2mcp.tools import impact
        return impact.pending_release(r.meta().get("active_version"))
    except Exception:  # noqa: BLE001 - optional annotation: never breaks a lookup
        return None


def _rel_key(prefix: str, rel: str) -> str:
    return f"{prefix}_{rel.replace('.', '_')}"


def _kb_named(name: str, rel: str, tags: frozenset[str]) -> list[dict]:
    try:
        from poe2mcp.tools import impact
        return impact.kb_entries(name, rel, set(tags))
    except Exception:  # noqa: BLE001
        return []


def _official_lines(names: list[str], rel: str, kind: str) -> dict | None:
    try:
        from poe2mcp.tools import impact
        for n in dict.fromkeys(x for x in names if x):
            got = impact.lines_for(n, rel, kind)
            if got:
                return got
    except Exception:  # noqa: BLE001
        return None
    return None


def _annotate(out: dict, r: GameRepo, rel: str | None, names: list[str], kind: str,
              tags: frozenset[str]) -> dict:
    """Add `changed_in_<rel>` (official lines + curated entries about any of `names`) to a
    lookup result built from older game data; lift 'removed' / 'renamed to' to the top."""
    if not rel:
        return out
    block = _official_lines(names, rel, kind) or {}
    kb: list[dict] = []
    for n in names:
        kb += [e for e in _kb_named(n, rel, tags) if e["id"] not in {x["id"] for x in kb}]
    if kb:
        block["kb"] = kb[:2]
    if not block:
        return out
    block["note"] = (f"the data above is game data {r.meta().get('active_version')}, from before {rel}; "
                     f"these official {rel} lines / curated {rel} entries change it")
    if "removed" in block:
        out[_rel_key("removed_in", rel)] = block.pop("removed")
    if "renamed_to" in block:
        out[_rel_key("renamed_in", rel)] = block.pop("renamed_to")
    out[_rel_key("changed_in", rel)] = block
    return out


def _new_in_release(r: GameRepo, asked: str, rel: str, kind: str, kb: list[dict],
                    official: dict | None, fuzzy: str | None) -> dict:
    """Answer for a name known only from the newer release's notes / curated entries."""
    ver = r.meta().get("active_version")
    out: dict = {
        "name": asked, "in_game_data": False,
        "status": (f"not in the installed game data ({ver}, from before {rel}); named in the official "
                   f"{rel} notes / curated {rel} entries below. Its stats arrive with the {rel} data "
                   f"(data_status says when; then data_refresh)."),
    }
    if kb:
        out["kb"] = kb
    if official:
        out["official"] = official
    if fuzzy:
        out["closest_in_game_data"] = {"name": fuzzy, "note": f"a different {kind} with a similar name, "
                                                              f"not {asked!r}"}
    conf = kb[0]["confidence"] if kb else "official"
    return out | {"patch": rel, "source": f"official {rel} patch notes + curated {rel} entries", "confidence": conf}


def _granted_by(r: GameRepo, skill: str, limit: int = 6) -> list[str]:
    """Uniques whose text grants this skill ('Grants Skill: Level (1-20) Purity of Fire')."""
    pat = re.compile(r"^Grants Skill: Level \S+ " + re.escape(skill) + r"$", re.I)
    out = []
    for u in r.conn.execute("SELECT name, mods_text_json FROM uniques WHERE mods_text_json LIKE ? ORDER BY name",
                            (f"%{skill}%",)):
        if any(pat.match(x) for x in json.loads(u["mods_text_json"] or "[]")):
            out.append(u["name"])
    return out[:limit]


def _spirit(r: GameRepo, g: dict, want: list[str]) -> dict:
    """Spirit reservation of a persistent skill: the static value, the per-level values, or why
    there is none (item-granted auras such as Purity of Fire carry no reservation in game data)."""
    ex, levels = g["extra"] or {}, g["levels"] or {}
    static = ((ex.get("static_costs") or {}).get("reservations") or {}).get("spirit")
    if static is not None:
        return {"spirit_reservation": static}
    per_level = {lv: s for lv in want if (s := ((levels.get(lv) or {}).get("reservations") or {}).get("spirit"))}
    if per_level:
        return {"spirit_reservation": per_level}
    if "HasReservation" not in (ex.get("types") or []):
        return {}
    items = _granted_by(r, g["name"])
    note = (f"game data ({r.meta().get('active_version')}) has no Spirit reservation value for this skill, "
            "although it is a reservation (HasReservation) skill")
    if items:
        note += (f"; it is granted by items ({', '.join(items)}): an item-granted skill is not a socketed gem, so "
                 "check the item / in-game tooltip for its Spirit cost instead of assuming one")
    else:
        note += "; check the in-game tooltip for its Spirit cost"
    return {"spirit_reservation": None, "spirit_note": note, **({"granted_by": items} if items else {})}


def _compact_hit(r: GameRepo, h: dict) -> dict | None:
    kind, ref = h["kind"], h["ref_id"]
    if kind == "mod":
        m = r.mod(ref)
        if not m:
            return None
        return {"kind": "mod", "id": ref, "name": m["name"], "gen": m["generation_type"],
                "domain": m["domain"], "ilvl": m["required_level"], "tier_abs": m["tier"],
                "text": _trim(m["text"], 140), "_type": (m["type"], m["generation_type"], m["domain"])}
    if kind == "base":
        b = r.base(ref)
        return b and {"kind": "base", "id": ref, "name": b["name"], "class": b["item_class"],
                      "drop_level": b["drop_level"], "implicits": _implicit_texts(r, b["implicits"])}
    if kind == "gem":
        g = r.gem(ref)
        return g and {"kind": "gem", "id": ref, "name": g["name"], "type": (g["extra"] or {}).get("gem_type"),
                      "tags": (g["tags"] or [])[:6], "desc": _trim(g["description"], 160)}
    if kind == "unique":
        u = r.unique(ref)
        if not u:
            return None
        _, exp = _unique_lines(u)
        return {"kind": "unique", "name": u["name"], "base": u["base_name"], "class": u["item_class"],
                "mods": [_trim(x, 100) for x in exp[:4]], "mods_total": len(exp)}
    if kind == "passive":
        p = r.passive(int(ref))
        return p and {"kind": "passive", "id": p["id"], "name": p["name"], "node": p["kind"],
                      "ascendancy": p["ascendancy"], "stats": [_trim(s, 120) for s in (p["stats"] or [])[:4]]}
    if kind == "currency":
        c = r.currency(ref)
        return c and {"kind": "currency", "id": ref, "name": c["name"], "class": c["item_class"],
                      "desc": _trim(c["description"], 200)}
    return None


def register(mcp) -> None:
    @mcp.tool()
    def game_lookup(query: str, kind: str | None = None, limit: int = 8) -> dict:
        """Fuzzy search of game data by name/text: mods, bases, gems, uniques, passives, currency.
        kind: mod|base|gem|unique|passive|currency; limit 1-30. Details and lists: gem_info,
        unique_info, passive_info, mods_for_base. Bosses/areas/mechanics: kb_search."""
        r = repo()
        if r.is_empty():
            return {"error": EMPTY_HINT}
        if kind is not None and kind not in KINDS:
            return {"error": f"kind must be one of {list(KINDS)}"}
        asked = int(limit)
        limit = max(1, min(asked, MAX_LOOKUP))
        hits = r.search(query, kind=kind, limit=limit * 5)
        if not hits:
            out: dict = {"query": query, "total": 0, "results": [], "hint": NOT_GAME_DATA_HINT}
            kb = _kb_titles(query)
            if kb:
                out["kb_matches"] = kb
            return out | _ctx(r)
        results: list[dict] = []
        ladders: dict[tuple, dict] = {}
        for h in hits:
            c = _compact_hit(r, h)
            if not c:
                continue
            if c["kind"] == "mod":
                key = c.pop("_type")
                if key in ladders:
                    ladders[key]["more_tiers"] = ladders[key].get("more_tiers", 0) + 1
                    continue
                ladders[key] = c
            results.append(c)
        # Craftable affixes before unique-item / special mods with the same words.
        results.sort(key=lambda c: c["kind"] == "mod" and c["gen"] not in AFFIXES)
        out = {"query": query, "total": len(hits), "results": results[:limit]}
        if asked > MAX_LOOKUP:
            out["note"] = f"limit capped at {MAX_LOOKUP}"
        if kind == "unique" and len(results) > limit:
            out["hint"] = "to list uniques of one item class use unique_info(item_class=...)"
        return out | _ctx(r)

    @mcp.tool()
    def mods_for_base(base: str, group: str | None = None, query: str | None = None,
                      generation_type: str | None = None, ilvl: int | None = None,
                      limit: int = 40, detail: bool = False) -> dict:
        """Mods that can roll on an item base: one line per mod group (best tier, tier count).
        base: e.g. "Gold Ring" (fuzzy; exact names via game_lookup kind="base").
        group: mod group name or substring ("IncreasedLife", "life") -> its tier ladder.
        query: words in mod text. generation_type: prefix|suffix|desecrated|corrupted|unique|all
        (default prefix+suffix). ilvl: only tiers rollable at it. T1 = best tier."""
        r = repo()
        if r.is_empty():
            return {"error": EMPTY_HINT}
        b = r.base(base)
        if not b:
            return {"error": f"unknown base {base!r}", "suggestions": _suggest(r, base, "base")}
        if generation_type in (None, ""):
            gens: tuple = AFFIXES
        elif generation_type == "all":
            gens = (*AFFIXES, "desecrated", "corrupted")
        else:
            gens = (generation_type,)
        mods = r.mods_for_base(b["id"], gens, ilvl)
        weights = r.weights_for_base(b, [m["id"] for m in mods])

        groups: dict[tuple, list[dict]] = {}
        for m in mods:
            gen = "desecrated " + m["generation_type"] if m["pool"] == "desecrated" else m["generation_type"]
            groups.setdefault((gen, m["group"]), []).append(m)
        selected = list(groups)
        want = (group or "").strip().lower()
        if want:
            exact = [k for k in selected if (k[1] or "").lower() == want]
            selected = exact or [k for k in selected if want in (k[1] or "").lower()]
        words = re.findall(r"\w+", (query or "").lower())
        if words:
            selected = [k for k in selected
                        if any(_words_in(words, f"{k[1]} {m['text'] or ''}") for m in groups[k])]

        def tier(m: dict) -> dict:
            t = {"tier": m["tier"], "ilvl": m["required_level"], "text": _trim(m["text"], 140)}
            if detail:
                t |= {"name": m["name"], "id": m["id"]}
            w = (weights.get(m["id"]) or {}).get("weight")
            if w is not None:
                t["weight_est"] = w
            return t

        # A loose substring ("life") can hit many groups: ladders only for a precise match.
        ladders = bool(want) and (detail or len(selected) <= 2)
        out_groups = []
        for k in selected:
            ms = groups[k]
            entry: dict = {"group": k[1], "gen": k[0], "tiers": len(ms)}
            if ladders:
                entry["ladder"] = [tier(m) for m in ms]
            else:
                entry["best"] = tier(ms[0])
            ws = [weights[m["id"]] for m in ms if m["id"] in weights]
            if ws and detail:
                entry["weight_est"] = {"sum": sum(w["weight"] or 0 for w in ws), "tiers_with_weight": len(ws),
                                       "source": ws[0]["source"], "confidence": ws[0]["confidence"]}
            if detail:
                entry["min_ilvl"] = min(m["required_level"] for m in ms)
            out_groups.append(entry)
        limit = max(1, min(int(limit), 200))
        out: dict = {
            "base": {"name": b["name"], "class": b["item_class"], "tags": b["tags"],
                     "implicits": _implicit_texts(r, b["implicits"])},
        }
        if detail:
            out["base"] |= {"id": b["id"], "drop_level": b["drop_level"]}
        if base.strip().lower() not in (b["name"].lower(), b["id"].lower()):
            out["resolved_from"] = base
            out["note"] = "fuzzy name resolved; same class+attribute bases share this pool"
        filt = {k: v for k, v in (("generation_types", list(gens)), ("ilvl", ilvl), ("group", group),
                                  ("query", query)) if v}
        out |= {"filter": filt, "mods_total": len(mods), "groups_total": len(out_groups),
                "groups": out_groups[:limit]}
        if len(out_groups) > limit:
            out["truncated"] = True
        if (want or words) and not out_groups:
            out["hint"] = "no group matched; available groups: " + ", ".join(sorted({k[1] for k in groups}))
        elif want and not ladders:
            out["hint"] = "several groups matched: pass the exact group name for its full tier ladder"
        elif not want and len(out_groups) > 8:
            out["hint"] = "narrow with group=<name> (full tier ladder) or query=<text>"
        if not weights:
            out["weights"] = WEIGHT_NOTE
        if wh := weights_hint(r):       # also when weights exist but were sampled for another patch
            out["weights_hint"] = wh
        return out | _ctx(r)

    @mcp.tool()
    def gem_info(name: str, level: int | None = None, detail: bool = False) -> dict:
        """Skill/support/spirit gem: tags, costs (mana, spirit reservation, cooldown, cost
        multiplier), damage multiplier and stats per level, quality, recommended supports.
        level: one gem level (default 1 and 20)."""
        r = repo()
        if r.is_empty():
            return {"error": EMPTY_HINT}
        g = r.gem(name)
        rel = _pending(r)
        # "Rapid Attacks" -> "Rapid Attacks I" is the same gem family, not a stand-in.
        exact = bool(g) and name.strip().lower() in (g["name"].lower(), g["id"].lower(),
                                                     re.sub(r"\s+I+$", "", g["name"]).lower())
        if rel and not exact:
            # A gem new in the newer release: its curated entry, not a similar old gem
            # ("Fire Trap" is not Ruzhan's Trap, "Detonate" not Detonate Dead).
            kb = _kb_named(name, rel, _GEM_TAGS)
            official = _official_lines([name], rel, "skill") if kb or not g else None
            if kb or official:
                return _new_in_release(r, name, rel, "gem", kb, official, g["name"] if g else None)
        if not g:
            return {"error": f"unknown gem {name!r}", "suggestions": _suggest(r, name, "gem")}
        ex = g["extra"] or {}
        levels = g["levels"] or {}
        want = [str(level)] if level is not None else [x for x in ("1", "20") if x in levels]
        n_static, n_types = (None, None) if detail else (8, 14)
        out = {
            "name": g["name"], "type": ex.get("gem_type"), "is_support": bool(g["is_support"]),
            "support_category": g["support_category"], "tags": g["tags"],
            "description": _trim(g["description"], 500),
            "skill_types": (ex.get("types") or [])[:n_types],
            "weapon_restrictions": ex.get("weapon_restrictions") or None,
            "crit_chance_pct": ex.get("crit_chance_pct"), "cast_time_s": ex.get("cast_time_s"),
            # Level-independent spirit reservation / cost / cooldown / cost multiplier (%);
            # a value listed under levels overrides it for that level.
            "costs_all_levels": ex.get("static_costs"),
            "damage_multiplier_pct": ex.get("damage_multiplier_pct"),
            "static": [_trim(s, 160) for s in (ex.get("static_text") or [])[:n_static]],
            "quality": (ex.get("quality_text") or [])[:None if detail else 3],
            "levels": {lv: levels[lv] for lv in want if lv in levels},
            "max_level": max((int(k) for k in levels if k.isdigit()), default=None),
        }
        if detail:
            out |= {"id": g["id"], "requirements": g["requirements"]}
        if ex.get("support"):
            out["support"] = {k: v[:None if detail else 12] for k, v in ex["support"].items()}
        if ex.get("recommended_supports"):
            out["recommended_supports"] = ex["recommended_supports"][:8]
        if level is not None and str(level) not in levels:
            out["note"] = f"level {level} not in data (available 1..{out['max_level']})"
        out |= _spirit(r, g, want)
        out |= _match(r, name, g["name"], "gem")
        # Notes name tier I supports without the numeral ("Fire Penetration: Can no longer be obtained").
        names = [name, g["name"], re.sub(r"\s+I$", "", g["name"])]
        out = _annotate(out, r, rel, names, "skill", _GEM_TAGS)
        return {k: v for k, v in out.items() if v not in (None, [], {})} | _ctx(r)

    @mcp.tool()
    def passive_info(name: str | None = None, kind: str | None = None, query: str | None = None,
                     ascendancy: str | None = None, limit: int = 40, detail: bool = False) -> dict:
        """Passive tree: one node (name or numeric id) or a list by kind/query/ascendancy.
        kind: keystone|notable|ascendancy|normal|mastery|jewel_socket|class_start."""
        r = repo()
        if r.conn.execute("SELECT 1 FROM passive_nodes LIMIT 1").fetchone() is None:
            return {"error": EMPTY_HINT}
        meta = r.meta()
        ctx = {"patch": meta.get("tree_version"), "source": "GGG poe2-skilltree-export",
               "confidence": "game-files"}
        if kind is not None and kind not in PASSIVE_KINDS:
            return {"error": f"kind must be one of {list(PASSIVE_KINDS)}"}
        if name is not None and kind is None and name.strip().lower().rstrip("s") in PASSIVE_KINDS:
            hit = r.passive(name)                       # name="keystones" means: list them,
            if not hit or hit["name"].lower() != name.strip().lower():   # unless a node is so named
                kind, name = name.strip().lower().rstrip("s"), None
        rel = _pending(r)
        if name is None:
            if not (kind or query or ascendancy):
                return {"error": "give name (one node) or kind / query / ascendancy (list)"}
            rows, total = r.passives(kind, query, ascendancy, max(1, min(int(limit), 200)))
            if not total and ascendancy and rel:
                # A new ascendancy (Knight, Infiltrator ...): its curated entry and/or the official
                # line naming it ("New Ascendancy: The Assassin").
                kb = _kb_named(ascendancy, rel, _PASSIVE_TAGS)
                official = _official_lines([ascendancy], rel, "ascendancy")
                if kb or official:
                    return _new_in_release(r, ascendancy, rel, "ascendancy", kb, official, None)
            nodes = []
            for p in rows:
                stats = [_trim(s, 160) for s in p["stats"] or []]
                n = {"name": p["name"], "id": p["id"]}
                if not kind or kind == "ascendancy":
                    n["kind"] = p["kind"]
                if p["ascendancy"]:
                    n["asc"] = p["ascendancy"]
                n["stats" if detail else "effect"] = stats if detail else _trim("; ".join(stats), 140)
                nodes.append(n)
            filt = {k: v for k, v in (("kind", kind), ("query", query), ("ascendancy", ascendancy)) if v}
            out = {"filter": filt, "total": total, "nodes": nodes}
            if total > len(nodes):
                out["truncated"] = True
            return out | ctx
        p = r.passive(name)
        by_id = str(name).strip().isdigit()
        if rel and not by_id and not (p and p["name"].lower() == str(name).strip().lower()):
            asc = r.passives("ascendancy", None, str(name), 1)[1]
            kb = [] if asc else _kb_named(str(name), rel, _PASSIVE_TAGS)
            if kb:                             # e.g. "Knight": a 1.0 ascendancy, not a fuzzy node
                return _new_in_release(r, str(name), rel, "passive", kb,
                                       _official_lines([str(name)], rel, "ascendancy"),
                                       p["name"] if p else None)
        if not p:
            return {"error": f"unknown passive {name!r}", "suggestions": _suggest(r, str(name), "passive")}
        out = {"id": p["id"], "name": p["name"], "kind": p["kind"], "ascendancy": p["ascendancy"],
               "stats": p["stats"]}
        out |= {"matched_by": "id"} if str(name).strip().isdigit() else _match(r, str(name), p["name"], "passive")
        nb = p["out"] or []
        if detail:
            names = r.passive_names(nb)
            out |= {"neighbours": [{"id": i, "name": names.get(i)} for i in nb[:12]], "group": p["group_id"],
                    "extra": {k: v for k, v in (p["extra"] or {}).items() if k != "unlockConstraint"} or None}
        else:
            names = r.passive_names(nb[:12])
            out["neighbours"] = [names.get(i) or i for i in nb[:12]]
        out["neighbours_total"] = len(nb)
        out = _annotate(out, r, rel, [p["name"]], "notable", _PASSIVE_TAGS)
        return {k: v for k, v in out.items() if v is not None} | ctx

    @mcp.tool()
    def unique_info(name: str | None = None, item_class: str | None = None, query: str | None = None,
                    limit: int = 50, detail: bool = False) -> dict:
        """Unique items: one by name, or a list by item_class ("Ring", "Gloves") and/or query."""
        r = repo()
        if r.is_empty():
            return {"error": EMPTY_HINT}
        meta = r.meta()
        ctx = {"patch": meta.get("active_version"),
               "source": f"PoB-PoE2 {meta.get('pob_data_version')} unique list + RePoE",
               "confidence": "community-maintained (PoB)"}
        if name is None:
            if not (item_class or query):
                return {"error": "give name (one unique) or item_class / query (list)"}
            rows, total = r.uniques(item_class, query, max(1, min(int(limit), 200)))
            if not total and item_class:
                return {"error": f"no uniques of class {item_class!r}", "classes": r.unique_classes()}
            items = []
            for u in rows:
                it = {"name": u["name"], "base": u["base_name"]}
                if not item_class:
                    it["class"] = u["item_class"]
                if detail:
                    it["implicits"], it["explicits"] = _unique_lines(u)
                else:
                    it["mods"] = _unique_line(u)
                items.append(it)
            filt = {k: v for k, v in (("item_class", item_class), ("query", query)) if v}
            out = {"filter": filt, "total": total, "uniques": items}
            if total > len(items):
                out["truncated"] = True
            return out | ctx
        u = r.unique(name)
        rel = _pending(r)
        renamed_from = None
        if rel and not (u and u["name"].lower() == name.strip().lower()):
            kb = _kb_named(name, rel, _UNIQUE_TAGS)
            # A renamed unique (Pledge of Absolution = Aerisvane's Wings): the old item's data.
            old = next((x for e in kb for n in e.get("names") or [] if n != name.strip().lower()
                        and (x := r.unique(n)) and re.sub(r"^the ", "", x["name"].lower().replace("’", "'")) == n),
                       None)
            if old:
                u, renamed_from = old, name
            else:
                official = _official_lines([name], rel, "unique") if kb or not u else None
                if kb or official:             # new in the release ("Requiem" is not The Last Lament)
                    return _new_in_release(r, name, rel, "unique", kb, official, u["name"] if u else None)
        if not u:
            return {"error": f"unknown unique {name!r}", "suggestions": _suggest(r, name, "unique")}
        imp, exp = _unique_lines(u)
        meta_u = dict(u["meta"] or {})
        alt_mods = meta_u.pop("alt_variant_mods", None)
        out = {"name": u["name"], "base": u["base_name"], "class": u["item_class"],
               "implicits": imp, "explicits": exp, "meta": meta_u}
        if renamed_from:
            out |= {"matched_by": "renamed", "asked": renamed_from,
                    "renamed_note": f"{renamed_from!r} is the {rel} name of {u['name']!r} (curated {rel} entry); "
                                    f"the mods below are the old item's"}
        else:
            out |= _match(r, name, u["name"], "unique")
        if alt_mods is not None:
            out["alt_variant_mods"] = [_norm_line(x) for x in alt_mods[:None if detail else 12]]
            out["variable_mods_note"] = (
                "this unique rolls some mods from a list: explicits show PoB's default pick "
                f"({', '.join(meta_u.get('alt_variants') or []) or 'see meta'}); "
                "alt_variant_mods are the other current choices")
        if detail:
            b = r.base(u["base_name"]) if u["base_name"] else None
            out["base_properties"] = b["properties"] if b else None
        if not imp and not exp:
            out["note"] = "no mod text in PoB data for this unique"
        out = _annotate(out, r, rel, list(dict.fromkeys([u["name"], *([renamed_from] if renamed_from else [])])),
                        "unique", _UNIQUE_TAGS)
        return out | ctx

    @mcp.tool()
    async def data_status(check_remote: bool = True) -> dict:
        """Game data versions, ingest time, row counts; check_remote: compare with upstream."""
        from poe2mcp.data import patchwatch

        r = repo()
        meta = r.meta()
        sources = json.loads(meta.get("sources_json") or "{}")
        out: dict = {
            "active_version": meta.get("active_version"), "repoe_version": meta.get("repoe_version"),
            "tree_version": meta.get("tree_version"), "pob_data_version": meta.get("pob_data_version"),
            "ingested_at": meta.get("ingested_at"),
            "sources": {k: {kk: v.get(kk) for kk in ("version", "fetched_at", "url")} for k, v in sources.items()},
            "counts": r.counts(),
        }
        if r.is_empty():
            out["hint"] = EMPTY_HINT
        else:
            st = r.weights_status()
            out["weights"] = {"published": st["published"],
                              "sampled_patch": sorted({p for v in st["by_source"].values() for p in v})}
            if wh := weights_hint(r):
                out["weights"]["hint"] = wh
        if check_remote:
            out["updates"] = await patchwatch.check_updates(r.path)
            if out["updates"].get("stale"):
                out["hint"] = out.get("hint") or "Upstream has newer data: call data_refresh."
        rel = None if r.is_empty() else _pending(r)
        if rel:
            ver = meta.get("active_version")
            upstream = ("" if not check_remote else
                        " Upstream already has newer data (updates.stale): run it now." if out["updates"].get("stale")
                        else f" Upstream has not published {rel} data yet (updates.stale=false).")
            out[_rel_key("missing", rel)] = {
                "game_data": ver, "official_notes": rel,
                "note": (f"Installed game data is {ver}, older than the official {rel} patch notes: {rel} content "
                         "(new classes/ascendancies, new skills and supports, new and reworked uniques, the new "
                         f"passive tree, new bases) is NOT in game data. gem_info / unique_info / passive_info "
                         f"show {ver} numbers and attach {_rel_key('changed_in', rel)} (official lines, curated "
                         f"entries) where {rel} changes them; names new in {rel} are answered from those "
                         f"entries; build_patch_impact lists what {rel} changes for a loaded build."),
                "when_upstream_updates": (f"once RePoE / the passive-tree export publish {rel}, data_status shows "
                                          "updates.stale=true: run data_refresh(), then data_refresh(only='weights'), "
                                          "and pob_update for the PoB engine." + upstream),
            }
            out["hint"] = out.get("hint") or f"Game data predates {rel}: see {_rel_key('missing', rel)}."
        return out

    @mcp.tool()
    async def data_refresh(force: bool = False, only: str | None = None) -> dict:
        """Rebuild game.db from upstream (unchanged parts skipped unless force). only: repoe|tree,
        or "weights" = estimated mod weights for crafting odds (poe2db + Craft of Exile, ~5 min;
        not part of the default run). Default run: ~30 s, ~45 MB on first run."""
        from poe2mcp.data.ingest.pipeline import run_ingest

        if only is not None and only not in REFRESH_PARTS:
            return {"error": f"only must be one of {list(REFRESH_PARTS)}"}
        r = repo()
        if only == "weights":
            if r.is_empty():
                return {"error": "game.db has no mods to match weights to: run data_refresh() first"}
            from poe2mcp.data.weights import refresh_all
            return await refresh_all(r.path, force=True if force else None)
        out = await run_ingest(only=only, force=force, path=r.path)
        if wh := weights_hint(r):
            out["weights_hint"] = wh
        return out
