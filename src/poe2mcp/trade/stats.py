"""Index of trade2 stats (/api/trade2/data/stats): mod line -> trade stat id.

Matching idea follows Exiled-Exchange-2 (MIT): reduce both the stat template and the item line
to a "skeleton" where every number becomes '#', look the skeleton up, then confirm with a regex
built from the template (templates also contain literal numbers, e.g. "per 10 Strength").
Fallbacks, in order: increased<->reduced / more<->less with negated values (the trade site only
lists one polarity), and a plural-insensitive skeleton ("Has 2 Charm Slots" vs "Has # Charm Slot").

Templates may end with a qualifier such as "(Local)": several stats share the same text and the
qualifier decides which one applies to the item being matched (local stats on weapons/armour).

Number words and wording variants (A11): the site lists one template per stat, the game prints
others — "Loads 2 additional bolts" for "Loads an additional bolt", "fire an additional Arrow"
for "fire # additional Arrows", "Always Poison on Hit" for "#% chance to Poison on Hit". "a/an
additional" is read as 1 everywhere; the other variants come from game.db stat_translations
(RePoE, English strings keyed to trade ids, as Exiled-Exchange-2 does) when it is installed.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from poe2mcp.trade.categories import category_for_item_class, local_applies, local_kind

# Parsed-item mod kind -> trade stat group id.
GROUP_FOR_KIND = {
    "explicit": "explicit", "implicit": "implicit", "enchant": "enchant", "rune": "rune",
    "desecrated": "desecrated", "fractured": "fractured", "crafted": "crafted", "skill": "skill",
}
_NUM_OR_HASH = re.compile(r"[+-]?(?:#|\d[\d,]*(?:\.\d+)?)")
_NUM = r"([+-]?\d[\d,]*(?:\.\d+)?)"
_QUALIFIER = re.compile(r"\s+\(([A-Z][A-Za-z ]*)\)$")
_SWAPS = {"increased": "reduced", "reduced": "increased", "more": "less", "less": "more"}
_SWAP_RE = re.compile(r"\b(increased|reduced|more|less)\b")
# Properties that only weapons / armour show; used when the text lacks an "Item Class:" line.
_WEAPON_PROPS = ("Physical Damage", "Attacks per Second")
_ARMOUR_PROPS = ("Armour", "Evasion Rating", "Energy Shield", "Block chance")
_AN_ADDITIONAL = re.compile(r"\b(?:an?|one) (additional)\b", re.IGNORECASE)
_MARKUP = re.compile(r"\[(?:[^\]|]+\|)?([^\]]+)\]")


def _norm(text: str) -> str:
    t = text.replace("’", "'")
    t = re.sub(r"[ \t]*\n[ \t]*", "\n", t)
    return re.sub(r"[ \t]+", " ", t).strip()


def skeleton(text: str) -> str:
    return _NUM_OR_HASH.sub("#", _norm(text).lower())


def _loose(sk: str) -> str:
    return re.sub(r"(\w)s\b", r"\1", sk)


def words_to_numbers(text: str) -> str:
    """"fire an additional Arrow" -> "fire 1 additional Arrow" (the game's singular wording)."""
    return _AN_ADDITIONAL.sub(r"1 \1", text)


def game_translations(path: Path) -> list[dict]:
    """stat_translations entries of game.db that name trade ids; [] when game data is absent.
    Read-only: the trade tools must work without an ingested game.db."""
    if not path.exists():
        return []
    key = (str(path), path.stat().st_mtime)
    if key not in _TRANSLATIONS:
        _TRANSLATIONS.clear()
        _TRANSLATIONS[key] = _read_translations(path)
    return _TRANSLATIONS[key]


_TRANSLATIONS: dict[tuple[str, float], list[dict]] = {}     # one game.db version at a time


def _read_translations(path: Path) -> list[dict]:
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            rows = conn.execute("SELECT text_json FROM stat_translations "
                                "WHERE text_json LIKE '%\"trade_stats\"%'").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    out = []
    for (tj,) in rows:
        try:
            out.append(json.loads(tj))
        except (TypeError, ValueError):
            continue
    return out


@dataclass(frozen=True)
class StatEntry:
    id: str
    text: str            # template as served by the trade site
    group: str
    body: str            # template without qualifier
    qualifier: str | None
    regex: re.Pattern


@dataclass
class StatMatch:
    stat_id: str
    template: str
    group: str
    values: list[float]
    negated: bool = False
    loose: bool = False
    alternatives: list[str] = field(default_factory=list)

    @property
    def value(self) -> float | None:
        """Filter value the trade site compares: single roll, or the average for "# to #"."""
        if not self.values:
            return None
        v = sum(self.values) / len(self.values)
        return int(v) if float(v).is_integer() else round(v, 2)


def _template_regex(body: str) -> re.Pattern:
    out = []
    for part in re.split(r"([+-]?#)", _norm(body)):
        out.append(_NUM if re.fullmatch(r"[+-]?#", part) else re.escape(part))
    return re.compile("".join(out), re.IGNORECASE)


class StatIndex:
    def __init__(self, data: dict, translations: Iterable[dict] = ()):
        """data: /api/trade2/data/stats body. translations: game.db stat_translations entries
        (game_translations()) adding the game's other wordings of the same stats."""
        self.by_id: dict[str, StatEntry] = {}
        self._exact: dict[str, dict[str, list[StatEntry]]] = {}
        self._loose: dict[str, dict[str, list[StatEntry]]] = {}
        # group -> loose skeleton -> [(entry, variant text with '#', value rule)]
        self._variants: dict[str, dict[str, list[tuple[StatEntry, str, tuple]]]] = {}
        for grp in data.get("result", []):
            gid = grp["id"]
            exact = self._exact.setdefault(gid, {})
            loose = self._loose.setdefault(gid, {})
            for e in grp.get("entries", []):
                text = e.get("text") or ""
                m = _QUALIFIER.search(text)
                body = text[: m.start()] if m else text
                entry = StatEntry(e["id"], text, gid, body, m.group(1) if m else None,
                                  _template_regex(body))
                self.by_id[entry.id] = entry
                sk = skeleton(body)
                exact.setdefault(sk, []).append(entry)
                loose.setdefault(_loose(sk), []).append(entry)
                if "#" not in body and _AN_ADDITIONAL.search(body):
                    # "Loads an additional bolt": the number the game prints for 2+ goes here
                    self._add_variant(entry, _AN_ADDITIONAL.sub(r"# \1", body), ("slots",))
        for tr in translations:
            self._add_translation(tr)

    def _add_variant(self, entry: StatEntry, text: str, rule: tuple) -> None:
        key = _loose(skeleton(words_to_numbers(text)))
        bucket = self._variants.setdefault(entry.group, {}).setdefault(key, [])
        if not any(e.id == entry.id and t == text for e, t, _ in bucket):
            bucket.append((entry, words_to_numbers(text), rule))

    def _add_translation(self, tr: dict) -> None:
        """Index the game's wordings of one stat (single-value translations only). The value
        the site compares is the raw stat value; that holds only when one handler-free wording
        equals the site template, so other translations are skipped."""
        entries = [self.by_id[t["id"]] for t in tr.get("trade_stats") or []
                   if isinstance(t, dict) and t.get("id") in self.by_id]
        if not entries:
            return
        variants = []
        for var in tr.get("English") or []:
            fmt = var.get("format") or []
            handlers = var.get("index_handlers") or [[]]
            string = _MARKUP.sub(r"\1", var.get("string") or "")
            if (not fmt or re.search(r"\{[1-9]\}", string) or any(h for h in handlers[1:])
                    or any(f != "ignore" for f in fmt[1:]) or handlers[0] not in ([], ["negate"])):
                continue
            negate = handlers[0] == ["negate"]
            if "{0}" in string:
                if fmt[0] == "ignore":
                    continue
                variants.append((string.replace("{0}", fmt[0]), ("negate",) if negate else ("slots",),
                                 not negate))
                continue
            cond = (var.get("condition") or [{}])[0] or {}
            lo, hi = cond.get("min"), cond.get("max")
            if lo is None or (hi is not None and hi != lo):
                continue
            variants.append((string, ("fixed", lo), True))
        plain = {_loose(skeleton(text)) for text, _, identity in variants if identity}
        for entry in entries:
            if _loose(skeleton(entry.body)) not in plain:
                continue
            for text, rule, _ in variants:
                if _loose(skeleton(text)) != _loose(skeleton(entry.body)):
                    self._add_variant(entry, text, rule)

    @property
    def groups(self) -> list[str]:
        return list(self._exact)

    def has(self, stat_id: str) -> bool:
        return stat_id in self.by_id

    def to_group(self, stat_id: str, group: str) -> str | None:
        """Same stat in another group (ids share the numeric part: explicit.stat_1 / desecrated.stat_1)."""
        _, _, rest = stat_id.partition(".")
        cand = f"{group}.{rest}"
        return cand if cand in self.by_id else None

    # -- matching ------------------------------------------------------------------------------
    def match(self, text: str, group: str = "explicit", item_class: str | None = None,
              local: bool | str | None = None) -> StatMatch | None:
        """Match one stat line. ``local`` overrides the item-class guess for "(Local)" stats:
        False = none, "weapon" / "armour" = that kind (armour: only its own defences and block
        are local), True = the item class's kind, or every "(Local)" stat when it is unknown."""
        norm = _norm(text)
        ctx = (item_class, locality(item_class, local))
        numeric = words_to_numbers(norm)
        for line in dict.fromkeys((norm, numeric)):
            found = self._match_exact(line, group, ctx)
            if found:
                if not found.values and line != numeric:
                    found.values = [1]      # "Loads an additional bolt": value 1, not "any"
                return found
            swapped = _SWAP_RE.sub(lambda m: _SWAPS[m.group(1)], line)
            if swapped != line:
                found = self._match_exact(swapped, group, ctx)
                if found:
                    found.negated = True
                    found.values = [-v for v in found.values]
                    return found
            cands = self._loose.get(group, {}).get(_loose(skeleton(line)))
            hits = [(c, v) for c in cands or [] if (v := _loose_values(c.body, line)) is not None]
            if hits:
                best = self._rank([h[0] for h in hits], ctx)
                values = dict((h[0].id, h[1]) for h in hits)[best[0].id]
                return StatMatch(best[0].id, best[0].text, group, values, loose=True,
                                 alternatives=[c.id for c in best[1:]])
        return self._match_variant(numeric, group, ctx)

    def _match_variant(self, line: str, group: str, ctx: tuple) -> StatMatch | None:
        """Other wordings of a stat (see module doc); values converted to the site's terms."""
        hits: dict[str, tuple[StatEntry, list[float]]] = {}
        for entry, text, rule in self._variants.get(group, {}).get(_loose(skeleton(line)), []):
            vals = _loose_values(text, line)
            if vals is None or entry.id in hits:
                continue
            if rule[0] == "fixed":
                vals = [rule[1]]
            elif rule[0] == "negate":
                vals = [-v for v in vals]
            hits[entry.id] = (entry, vals)
        if not hits:
            return None
        ranked = self._rank([h[0] for h in hits.values()], ctx)
        best = ranked[0]
        return StatMatch(best.id, best.text, group, hits[best.id][1], loose=True,
                         alternatives=[c.id for c in ranked[1:]])

    def _match_exact(self, norm: str, group: str, ctx: tuple) -> StatMatch | None:
        cands = self._exact.get(group, {}).get(skeleton(norm), [])
        hits = []
        for c in cands:
            m = c.regex.fullmatch(norm)
            if m:
                hits.append((c, [_to_num(g) for g in m.groups()]))
        if not hits:
            return None
        ranked = self._rank([h[0] for h in hits], ctx)
        values = dict((h[0].id, h[1]) for h in hits)[ranked[0].id]
        return StatMatch(ranked[0].id, ranked[0].text, group, values,
                         alternatives=[c.id for c in ranked[1:]])

    @staticmethod
    def _rank(cands: list[StatEntry], ctx: tuple) -> list[StatEntry]:
        item_class, local = ctx
        cat = category_for_item_class(item_class) or ""

        def score(e: StatEntry) -> int:
            q = (e.qualifier or "").lower()
            if not q:
                return 1
            if q == "local":
                return 2 if local_applies(local, e.body) else -1
            if q in ("charm", "flask"):
                return 2 if cat.startswith("flask") else -1
            if q == "jewel":
                return 2 if cat == "jewel" else -1
            return 0

        return sorted(cands, key=score, reverse=True)

    def match_item(self, item) -> list[StatMatch | None]:
        """Set ``stat_id`` on every mod of a ParsedItem; returns matches aligned with item.mods.

        Multi-line stats (e.g. tablet implicits) are tried by joining a line with the next one
        of the same kind when the single line does not match.
        """
        mods = item.mods
        local = local_kind(item.item_class)
        if local is None and item.item_class is None:
            local = ("weapon" if any(k in item.properties for k in _WEAPON_PROPS) else
                     "armour" if any(k in item.properties for k in _ARMOUR_PROPS) else None)
        out: list[StatMatch | None] = [None] * len(mods)
        i = 0
        while i < len(mods):
            mod = mods[i]
            m = self._match_kind(mod.text, mod.kind, item.item_class, local)
            step = 1
            if m is None and i + 1 < len(mods) and mods[i + 1].kind == mod.kind \
                    and mods[i + 1].group == mod.group:
                m = self._match_kind(mod.text + "\n" + mods[i + 1].text, mod.kind,
                                     item.item_class, local)
                if m is not None:
                    step = 2
            for j in range(i, i + step):
                out[j] = m
                mods[j].stat_id = m.stat_id if m else None
            i += step
        return out

    def _match_kind(self, text: str, kind: str, item_class: str | None,
                    local: str | None) -> StatMatch | None:
        group = GROUP_FOR_KIND.get(kind, "explicit")
        m = self.match(text, group, item_class, local or False)
        if m is None and group in ("desecrated", "fractured", "crafted"):
            m = self.match(text, "explicit", item_class, local or False)
        return m

    # -- pseudo stats --------------------------------------------------------------------------
    def pseudo_totals(self, item, matches: list[StatMatch | None] | None = None) -> dict[str, dict]:
        """Totals the trade site exposes as pseudo stats (resistances, life, mana, attributes).

        Returns {pseudo_id: {"value": total, "mods": [indexes of contributing item.mods]}}.
        Runes/implicits/enchants count, as on the trade site's totals; local stats do not exist
        for these templates so no double counting.
        """
        if matches is None:
            matches = self.match_item(item)
        acc: dict[str, float] = {}
        used: dict[str, list[int]] = {}

        def add(key: str, v: float, idx: int) -> None:
            acc[key] = acc.get(key, 0) + v
            used.setdefault(key, []).append(idx)

        seen_ids: set[tuple[str, int | None]] = set()
        for idx, (mod, m) in enumerate(zip(item.mods, matches)):
            if m is None or m.value is None or mod.kind == "skill":
                continue
            key_seen = (m.stat_id, id(m))
            if key_seen in seen_ids:     # second line of a joined multi-line stat
                continue
            seen_ids.add(key_seen)
            t = skeleton(self.by_id[m.stat_id].body)
            v = m.value
            res = r"(fire|cold|lightning|chaos)"
            attr = r"(strength|dexterity|intelligence)"
            if mm := re.fullmatch(rf"#% to {res} resistance", t):
                add(f"res_{mm.group(1)}", v, idx)
            elif mm := re.fullmatch(rf"#% to {res} and {res} resistances", t):
                add(f"res_{mm.group(1)}", v, idx)
                add(f"res_{mm.group(2)}", v, idx)
            elif t == "#% to all elemental resistances":
                for el in ("fire", "cold", "lightning"):
                    add(f"res_{el}", v, idx)
            elif t == "# to maximum life":
                add("life", v, idx)
            elif t == "# to maximum mana":
                add("mana", v, idx)
            elif mm := re.fullmatch(rf"# to {attr}", t):
                add(mm.group(1), v, idx)
            elif mm := re.fullmatch(rf"# to {attr} and {attr}", t):
                add(mm.group(1), v, idx)
                add(mm.group(2), v, idx)
            elif t == "# to all attributes":
                for a in ("strength", "dexterity", "intelligence"):
                    add(a, v, idx)

        out: dict[str, dict] = {}

        def put(pid: str, keys: list[str]) -> None:
            present = [k for k in keys if k in acc]
            if present and f"pseudo.{pid}" in self.by_id:
                idxs = sorted({i for k in present for i in used[k]})
                total = sum(acc[k] for k in present)
                out[f"pseudo.{pid}"] = {"value": int(total) if float(total).is_integer() else total,
                                        "mods": idxs}

        for el in ("fire", "cold", "lightning", "chaos"):
            put(f"pseudo_total_{el}_resistance", [f"res_{el}"])
        put("pseudo_total_elemental_resistance", ["res_fire", "res_cold", "res_lightning"])
        put("pseudo_total_resistance", ["res_fire", "res_cold", "res_lightning", "res_chaos"])
        put("pseudo_total_life", ["life"])
        put("pseudo_total_mana", ["mana"])
        for a in ("strength", "dexterity", "intelligence"):
            put(f"pseudo_total_{a}", [a])
        return out

    # -- lookup by free text -------------------------------------------------------------------
    def find(self, query: str, groups: tuple[str, ...] = ("pseudo", "explicit", "implicit"),
             limit: int = 5) -> list[StatEntry]:
        """Resolve a user's stat description ("maximum life", "+#% to Cold Resistance") to entries.

        Exact skeleton matches first (in group order), then templates containing every word of
        the query, shortest first.
        """
        if query in self.by_id:
            return [self.by_id[query]]
        sk = skeleton(query)
        exact = [e for g in groups for e in self._exact.get(g, {}).get(sk, [])]
        if exact:
            return exact[:limit]
        words = [w for w in re.findall(r"[a-z]+", query.lower())]
        if not words:
            return []
        hits = []
        for g_rank, g in enumerate(groups):
            for entries in self._exact.get(g, {}).values():
                for e in entries:
                    low = e.text.lower()
                    if all(w in low for w in words):
                        hits.append((g_rank, len(e.text), e))
        hits.sort(key=lambda h: (h[0], h[1]))
        return [h[2] for h in hits[:limit]]


def locality(item_class: str | None, local: bool | str | None) -> str | None:
    """Local kind ("weapon" / "armour" / None) from an item class and an optional override."""
    kind = local_kind(item_class)
    if local is None or local is True:
        return kind or ("weapon" if local is True else None)
    return local or None


def _to_num(s: str) -> float:
    v = float(s.replace(",", ""))
    return int(v) if v.is_integer() else v


def _loose_values(body: str, text: str) -> list[float] | None:
    """Values for '#' slots when only the plural-insensitive skeleton matched.

    Literal numbers of the template must still equal the text's numbers in the same position.
    """
    slots = _NUM_OR_HASH.findall(body)
    nums = re.findall(_NUM, text)
    if len(slots) != len(nums):
        return None
    out = []
    for slot, num in zip(slots, nums):
        if slot.lstrip("+-") == "#":
            out.append(_to_num(num))
        elif _to_num(slot) != _to_num(num):
            return None
    return out
