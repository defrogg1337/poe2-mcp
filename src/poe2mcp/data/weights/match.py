"""Map staged weight rows to RePoE mod ids in game.db `mods`.

Neither source exposes RePoE mod ids, so rows are matched by what identifies a mod.

poe2db rows carry generation type, affix name, mod level, family list (= RePoE groups), the mod's
spawn tag list and its text:
  1. candidates with the same (generation_type, name, level); if none,
     candidates with the same (generation_type, level, normalised text);
  2. narrow by group overlap, then identical spawn tag set, then identical text
     (a filter that would remove every candidate is skipped);
  3. accept exactly one survivor only if it shares a group or the text with the row,
     so a lone same-named mod of another kind is not taken blindly.
Same-named mods are common (e.g. "Flaring" exists as ring/gloves/quiver, one-hand, two-hand and
sceptre variants); the spawn tag list is what tells them apart.

Craft of Exile rows carry generation type, mod groups, tier ilvl (= mod level), the rolled values
and the base they belong to (no affix name, no spawn tags):
  1. candidates with the same (generation_type, level) sharing a group;
  2. keep those that can spawn on the base (RePoE rule: the first spawn tag the base has decides),
     then those whose numbers equal the row's values.
  A survivor whose numbers differ is still accepted (method "...+novalues"): group, level, type
  and spawnability already pin the tier ladder; values drift between patches.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass

_BRACKET_PAIR = re.compile(r"\[([^\]|]*)\|([^\]]*)\]")
_BRACKET = re.compile(r"\[([^\]|]*)\]")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def normalize_text(text: str | None) -> str:
    """Comparable form of mod text from RePoE ("[Attack|Attacks]") or poe2db (plain text).

    Lines are sorted: hybrid mods list their stats in a different order on poe2db.
    """
    if not text:
        return ""
    t = _BRACKET_PAIR.sub(r"\2", text)
    t = _BRACKET.sub(r"\1", t)
    t = t.replace("—", "-").replace("–", "-").lower()
    lines = sorted(" ".join(line.split()) for line in t.split("\n") if line.strip())
    return " / ".join(lines)


def numbers(values) -> tuple[float, ...]:
    """Sorted absolute numbers of a text or a nested value list (order/sign-insensitive)."""
    if isinstance(values, str):
        flat = [float(x) for x in _NUMBER.findall(values)]
    else:
        flat = []
        stack = [values]
        while stack:
            v = stack.pop()
            if isinstance(v, list):
                stack.extend(v)
            elif isinstance(v, int | float):
                flat.append(abs(float(v)))
    return tuple(sorted(flat))


def _words(text: str) -> frozenset[str]:
    return frozenset(re.findall(r"[a-z]+", normalize_text(text)))


def _json_list(raw) -> list:
    if not raw:
        return []
    try:
        val = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return val if isinstance(val, list) else []


@dataclass(frozen=True)
class _Mod:
    id: str
    groups: frozenset[str]
    spawn: tuple[tuple[str, float], ...]   # ordered (tag, weight) as in RePoE
    text: str
    nums: tuple[float, ...]

    @property
    def spawn_tags(self) -> frozenset[str]:
        return frozenset(t for t, _ in self.spawn)

    def spawns_on(self, base_tags: frozenset[str]) -> bool:
        for tag, weight in self.spawn:
            if tag in base_tags:
                return weight > 0
        return False


class ModIndex:
    """In-memory lookup over prefix/suffix mods of game.db."""

    def __init__(self, conn: sqlite3.Connection):
        self.by_name: dict[tuple, list[_Mod]] = defaultdict(list)
        self.by_text: dict[tuple, list[_Mod]] = defaultdict(list)
        self.by_level: dict[tuple, list[_Mod]] = defaultdict(list)
        self.size = 0
        cols = {r[1] for r in conn.execute("PRAGMA table_info(mods)")}
        if not {"id", "name", "generation_type", "required_level"} <= cols:
            return
        spawn_col = "spawn_weights_json" if "spawn_weights_json" in cols else "NULL"
        groups_col = "groups_json" if "groups_json" in cols else "NULL"
        text_col = "text" if "text" in cols else "NULL"
        q = (f"SELECT id, name, generation_type, required_level, {groups_col}, {spawn_col}, {text_col}"
             " FROM mods WHERE generation_type IN ('prefix','suffix')")
        for mid, name, gen, lvl, groups, spawns, text in conn.execute(q):
            spawn = tuple((str(s.get("tag")), float(s.get("weight") or 0))
                          for s in _json_list(spawns) if isinstance(s, dict))
            ntext = normalize_text(text)
            mod = _Mod(mid, frozenset(_json_list(groups)), spawn, ntext, numbers(ntext))
            level = int(lvl or 0)
            self.by_name[(gen, (name or "").strip().lower(), level)].append(mod)
            self.by_level[(gen, level)].append(mod)
            if mod.text:
                self.by_text[(gen, level, mod.text)].append(mod)
            self.size += 1

    def match(self, generation_type: str, name: str, level: int, families, spawn_tags,
              text: str) -> tuple[str | None, str]:
        """poe2db row -> (mod_id, method) or (None, "ambiguous" | "unmatched")."""
        fam, tags, ntext = frozenset(families), frozenset(spawn_tags), normalize_text(text)
        cands = self.by_name.get((generation_type, name.strip().lower(), level), [])
        method = ["name"]
        if not cands:
            cands = self.by_text.get((generation_type, level, ntext), [])
            method = ["text"]
        if not cands:
            return None, "unmatched"
        for label, pred in (("family", lambda m: bool(m.groups & fam)),
                            ("spawn", lambda m: m.spawn_tags == tags),
                            ("text", lambda m: m.text == ntext)):
            if len(cands) == 1:
                break
            kept = [m for m in cands if pred(m)]
            if kept and len(kept) < len(cands):
                cands = kept
                method.append(label)
        if len(cands) > 1:
            return None, "ambiguous"
        m = cands[0]
        if not (m.groups & fam or (ntext and m.text == ntext)):
            return None, "unmatched"
        return m.id, "+".join(method)

    def match_tier(self, generation_type: str, groups, level: int, values,
                   base_tags: frozenset[str], template: str = "") -> tuple[str | None, str]:
        """Craft of Exile tier -> (mod_id, method) or (None, "ambiguous" | "unmatched" | "no_base")."""
        if not base_tags:
            return None, "no_base"
        grp = frozenset(groups)
        cands = [m for m in self.by_level.get((generation_type, level), []) if m.groups & grp]
        cands = [m for m in cands if m.spawns_on(base_tags)]
        if not cands:
            return None, "unmatched"
        want = numbers(values)
        same = [m for m in cands if m.nums == want]
        if same:
            cands, label = same, "values"
        else:
            label = "novalues"
        if len(cands) > 1 and template:
            # generic groups (gem levels, ailment durations, ...) share level and values;
            # the wording of the template is what differs
            words = _words(template)
            same_words = [m for m in cands if _words(m.text) == words]
            if same_words:
                cands, label = same_words, label + "+words"
        if len(cands) > 1:
            return None, "ambiguous"
        return cands[0].id, f"group+level+spawn+{label}"


def base_tags_for(conn: sqlite3.Connection, base_tag: str) -> frozenset[str]:
    """RePoE tags carried by most game.db bases behind a base_tag ("Gloves:str_dex_armour",
    "Ring", "Jewel:Ruby"). The variant is a tag if any base of the class has it, else a base name.

    Majority, not intersection: a few odd bases (a str/dex buckler among dex ones, unique-only
    "demigods" belts, element-locked wands) must not strip the tags the typical base has.
    """
    item_class, _, variant = base_tag.partition(":")
    try:
        rows = conn.execute("SELECT name, tags_json FROM base_items WHERE item_class=?",
                            (item_class,)).fetchall()
    except sqlite3.OperationalError:
        return frozenset()
    bases = [(name, frozenset(_json_list(tags))) for name, tags in rows]
    if variant:
        by_tag = [t for _, t in bases if variant in t]
        bases_tags = by_tag or [t for n, t in bases if n == variant]
    else:
        bases_tags = [t for _, t in bases]
    counts = Counter(t for tags in bases_tags for t in tags)
    return frozenset(t for t, n in counts.items() if n * 2 > len(bases_tags))


def rematch(conn: sqlite3.Connection, source: str) -> dict:
    """(Re)match every staged row of `source` against `mods`; returns counts and match rate.

    All rows are redone, not only pending ones: a new game version can rename or re-level mods,
    and a full pass over a few thousand rows is cheap.
    """
    index = ModIndex(conn)
    rows = conn.execute(
        "SELECT rowid, base_tag, generation_type, name, level, families_json, spawn_tags_json, text,"
        " values_json FROM mod_weights_raw WHERE source=?", (source,),
    ).fetchall()
    tag_cache: dict[str, frozenset[str]] = {}
    updates = []
    for r in rows:
        if index.size == 0:
            updates.append((None, "no_mods", r["rowid"]))
            continue
        if r["values_json"] is not None:      # tier rows (Craft of Exile)
            bt = r["base_tag"]
            if bt not in tag_cache:
                tag_cache[bt] = base_tags_for(conn, bt)
            mod_id, method = index.match_tier(r["generation_type"], _json_list(r["families_json"]),
                                              r["level"] or 0, json.loads(r["values_json"]),
                                              tag_cache[bt], r["text"] or "")
        else:
            mod_id, method = index.match(r["generation_type"], r["name"] or "", r["level"] or 0,
                                         _json_list(r["families_json"]),
                                         _json_list(r["spawn_tags_json"]), r["text"] or "")
        updates.append((mod_id, method, r["rowid"]))
    conn.executemany("UPDATE mod_weights_raw SET mod_id=?, match_method=? WHERE rowid=?", updates)
    conn.commit()
    return {"mods_indexed": index.size, "attempted": len(rows), **match_stats(conn, source)}


def match_stats(conn: sqlite3.Connection, source: str) -> dict:
    """Match rate over all staged rows and over rows that carry a sampled weight."""
    def count(extra: str) -> int:
        return conn.execute(f"SELECT COUNT(*) FROM mod_weights_raw WHERE source=? {extra}",
                            (source,)).fetchone()[0]

    total, matched = count(""), count("AND mod_id IS NOT NULL")
    s_total = count("AND weight_kind='sampled'")
    s_matched = count("AND weight_kind='sampled' AND mod_id IS NOT NULL")
    by_method = dict(conn.execute(
        "SELECT COALESCE(match_method,'pending'), COUNT(*) FROM mod_weights_raw WHERE source=?"
        " GROUP BY 1", (source,)).fetchall())
    return {
        "rows": total, "matched": matched,
        "match_rate": round(matched / total, 4) if total else 0.0,
        "sampled_rows": s_total, "sampled_matched": s_matched,
        "sampled_match_rate": round(s_matched / s_total, 4) if s_total else 0.0,
        "by_method": by_method,
    }
