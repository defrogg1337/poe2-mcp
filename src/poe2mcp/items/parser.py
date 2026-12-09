"""Parser for PoE2 item text copied in game (Ctrl+C and the advanced Ctrl+Alt+C form).

The section model and the advanced-mod header grammar are ported from Exiled-Exchange-2
(https://github.com/Kvan7/Exiled-Exchange-2, MIT, renderer/src/parser/Parser.ts and
advanced-mod-desc.ts): text is split on "--------" lines, the first section is the name plate,
every later section is claimed by exactly one recogniser. Only the English client text is
supported.

Why not a full port: EE2 resolves names/bases against its own bundled game database; here the
caller can pass the trade site's base-type list instead (``base_types``), and stat ids are
resolved separately by ``poe2mcp.trade.stats`` so parsing stays offline and deterministic.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field

SEPARATOR = "--------"

# Plain Ctrl+C marks non-explicit lines with a trailing tag; the advanced form uses headers but
# still tags single lines (e.g. a desecrated or fractured stat inside a prefix block).
_LINE_MARKERS = {
    " (implicit)": "implicit",
    " (enchant)": "enchant",
    " (rune)": "rune",
    " (added rune)": "rune",
    " (desecrated)": "desecrated",
    " (fractured)": "fractured",
    " (crafted)": "crafted",
}
_UNSCALABLE = " — Unscalable Value"

_FLAG_LINES = {
    "Corrupted": "corrupted",
    "Mirrored": "mirrored",
    "Fractured Item": "fractured",
    "Sanctified": "sanctified",
    "Unmodifiable": "unmodifiable",
    "Split": "split",
}
_UNID_RE = re.compile(r"^Unidentified(?: \(Tier (\d+)\))?$")

# Flask/charm property lines (no "Key: value" form). Without quality the property block has no
# colon at all, and these lines used to become explicit mods (A13-1).
_FLASK_PROP_RE = re.compile(
    r"^(?:Lasts [\d.]+ Seconds"
    r"|Consumes \d+ of \d+ Charges on use"
    r"|Currently has \d+ Charges"
    r"|Recovers [\d,]+ (?:Life|Mana)(?: and [\d,]+ (?:Life|Mana))? over [\d.]+ Seconds"
    r"|Recovers [\d,]+% of (?:maximum )?(?:Life|Mana).*)$")
_AUGMENTED_RE = re.compile(r"\s*\((?:augmented|unmet)\)")


class NonEnglishItemText(ValueError):
    """Item text from a non-English game client: names, bases and mods cannot be read."""

# { [Fractured |Desecrated |Crafted ]<Type> Modifier ["Name"] [(Tier: N)] [(Rank: N)] [— tags] }
_HEADER_RE = re.compile(
    r"^\{\s*(?:(?P<origin>Fractured|Desecrated|Crafted)\s+)?(?P<type>.+?)\s+Modifier"
    r'(?:\s+"(?P<name>[^"]*)")?(?:\s+\(Tier:\s*(?P<tier>\d+)\))?(?:\s+\(Rank:\s*(?P<rank>\d+)\))?'
    r"(?:\s+—\s+(?P<tags>.*?))?\s*\}$"
)
# "8(5-8)", "+4.4(3.81-4.4)", "48(50-46)" — rolled value followed by its tier range.
_ROLL_RE = re.compile(r"([+-]?\d[\d,]*(?:\.\d+)?)\((-?\d[\d,]*(?:\.\d+)?)-(-?\d[\d,]*(?:\.\d+)?)\)")
_NUM_RE = re.compile(r"[+-]?\d[\d,]*(?:\.\d+)?")


@dataclass
class ItemMod:
    text: str                       # stat line without roll ranges and markers
    kind: str                       # implicit|explicit|enchant|rune|desecrated|fractured|crafted|skill
    values: list[float] = field(default_factory=list)
    ranges: list[tuple[float, float]] | None = None   # tier roll ranges (Ctrl+Alt+C only)
    affix: str | None = None        # prefix|suffix (Ctrl+Alt+C only)
    tier: int | None = None
    mod_name: str | None = None     # affix name, e.g. "of the Penguin"
    tags: list[str] = field(default_factory=list)
    group: int | None = None        # lines sharing one advanced header (hybrid mods)
    unique: bool = False
    stat_id: str | None = None      # trade stat id, filled by poe2mcp.trade.stats

    def to_dict(self) -> dict:
        d = {"text": self.text, "kind": self.kind, "values": self.values}
        for k in ("ranges", "affix", "tier", "mod_name", "stat_id"):
            v = getattr(self, k)
            if v:
                d[k] = [list(r) for r in v] if k == "ranges" else v
        if self.tags:
            d["tags"] = self.tags
        if self.unique:
            d["unique"] = True
        return d


@dataclass
class ParsedItem:
    item_class: str | None = None
    rarity: str | None = None
    name: str | None = None
    base_type: str | None = None
    item_level: int | None = None
    quality: int | None = None
    sockets: int | None = None
    requirements: dict[str, int] = field(default_factory=dict)
    properties: dict[str, str] = field(default_factory=dict)
    mods: list[ItemMod] = field(default_factory=list)
    granted_skills: list[str] = field(default_factory=list)
    corrupted: bool = False
    unidentified: bool = False
    unidentified_tier: int | None = None
    mirrored: bool = False
    fractured: bool = False
    sanctified: bool = False
    note: str | None = None
    advanced: bool = False          # Ctrl+Alt+C text (has tiers/affix headers)
    pob_format: bool = False        # Path of Building item text (converted, see pob_to_clipboard)
    item_class_inferred: bool = False   # item_class looked up from the base (no "Item Class:")
    base_from_game_data: bool = False   # magic base found in game.db names (preferred over the trade list)
    other_text: list[str] = field(default_factory=list)   # flavour / help text, unparsed lines
    warnings: list[str] = field(default_factory=list)     # what the parser had to guess or skip

    def mods_of(self, *kinds: str) -> list[ItemMod]:
        return [m for m in self.mods if m.kind in kinds]

    @property
    def runes(self) -> list[ItemMod]:
        return self.mods_of("rune")

    def to_dict(self) -> dict:
        d = asdict(self)
        d["mods"] = [m.to_dict() for m in self.mods]
        return {k: v for k, v in d.items() if v not in (None, [], {}, False)}


def parse_item_text(text: str, base_types: Iterable[str] | None = None) -> ParsedItem:
    """Parse clipboard item text.

    base_types: optional list of known base type names (e.g. from trade data/items). Only needed
    to recover the base of a *magic* item copied with plain Ctrl+C, where the base is embedded in
    the name between affixes ("Crackling Temple Maul of the Brute").
    """
    pob = is_pob_text(text)
    if pob:
        text = pob_to_clipboard(text)
    sections = _sections(text)
    if not sections:
        raise ValueError("empty item text")
    item = ParsedItem(pob_format=pob)
    _parse_nameplate(sections[0], item)
    if item.rarity is None:
        if _non_english(sections):
            raise NonEnglishItemText(
                "English client text required: this item text is from a non-English game client "
                "(no 'Item Class:'/'Rarity:' lines). Switch the game language to English, copy "
                "the item again (Ctrl+C or Ctrl+Alt+C) and paste it unchanged.")
        item.warnings.append("no 'Rarity:' line in the first block: name/base may be wrong")
    explicit_seen = False
    for idx, sec in enumerate(sections[1:]):
        first = sec[0]
        if first.startswith("Requires") or first == "Requirements:":
            _parse_requirements(sec, item)
        elif first.startswith("Item Level:"):
            item.item_level = _int(first.split(":", 1)[1])
        elif first.startswith("Sockets:"):
            item.sockets = first.split(":", 1)[1].split().count("S") or len(first.split(":", 1)[1].split())
        elif first.startswith("Note:"):
            item.note = first.split(":", 1)[1].strip()
        elif all(_is_flag(line) for line in sec):
            for line in sec:
                _apply_flag(line, item)
        elif all(line.startswith("Grants Skill:") for line in sec):
            for line in sec:
                item.granted_skills.append(line.split(":", 1)[1].strip())
                item.mods.append(_mod_from_line(line, "skill"))
        elif first.startswith("{"):
            item.advanced = True
            explicit_seen |= _parse_advanced(sec, item)
        elif _marker_kind(first) in ("implicit", "enchant", "rune") and all(_marker_kind(x) for x in sec):
            for line in sec:
                item.mods.append(_mod_from_line(line, "explicit"))
        elif idx == 0 and _looks_like_properties(sec):
            _parse_properties(sec, item)
        elif (not explicit_seen and not item.advanced and item.rarity in ("Magic", "Rare", "Unique")
              and not item.unidentified):
            explicit_seen = True
            for line in sec:
                mod = _mod_from_line(line, "explicit")
                mod.unique = item.rarity == "Unique"
                item.mods.append(mod)
        else:
            item.other_text.extend(sec)
    _resolve_base(item, base_types)
    if item.rarity in ("Magic", "Rare", "Unique") and not item.unidentified and not item.mods_of(
            "explicit", "fractured", "desecrated", "crafted"):
        if item.other_text:
            item.warnings.append("no explicit modifiers recognised; unparsed lines are in "
                                 "other_text (copy the item in game with Ctrl+C and paste it "
                                 "unchanged)")
        else:
            # A13-4: separators lost (re-typed or flattened text) -> only the name plate is left.
            item.warnings.append(f"a {item.rarity} item with no modifiers: the text is probably "
                                 "incomplete or lost its '--------' separator lines")
    return item


def _non_english(sections: list[list[str]]) -> bool:
    """No English 'Rarity:' header, yet the name plate is either written in a non-Latin script
    or starts with 'Key: value' header lines (another client's 'Item Class'/'Rarity')."""
    plate = sections[0]
    if any(ch.isalpha() and not ch.isascii() for line in plate for ch in line):
        return True
    return len(plate) >= 2 and all(re.fullmatch(r"[^:]{2,40}:\s*\S.*", x) for x in plate[:2]) \
        and not plate[0].startswith("Item Class:")


# -- sections ---------------------------------------------------------------------------------
def _sections(text: str) -> list[list[str]]:
    out: list[list[str]] = [[]]
    # A UTF-8 BOM (Notepad, PowerShell Out-File) would otherwise glue onto "Item Class:".
    # splitlines(): lone-CR line endings must split too (A13-7).
    for raw in text.lstrip("﻿").splitlines():
        line = raw.strip()
        if line == SEPARATOR:
            out.append([])
        elif line:
            out[-1].append(line)
    return [s for s in out if s]


def _parse_nameplate(sec: list[str], item: ParsedItem) -> None:
    lines = list(sec)
    if lines and lines[0].startswith("Item Class:"):
        item.item_class = lines.pop(0).split(":", 1)[1].strip()
    if lines and lines[0].startswith("Rarity:"):
        item.rarity = lines.pop(0).split(":", 1)[1].strip()
    # "You cannot use this item. Its stats will be ignored" sits in the name plate when unmet.
    lines = [x for x in lines if not x.startswith("You cannot use this item")]
    if len(lines) >= 2:
        item.name, item.base_type = lines[0], lines[1]
    elif lines:
        item.name = lines[0]
        if item.rarity in ("Normal", "Rare", "Unique") or item.rarity is None:
            # Rare/unique with one name line = unidentified (only the base is shown).
            item.base_type = re.sub(r"^Superior ", "", lines[0])


def _parse_requirements(sec: list[str], item: ParsedItem) -> None:
    keys = {"str": "str", "strength": "str", "dex": "dex", "dexterity": "dex",
            "int": "int", "intelligence": "int"}
    for line in sec:
        # Older/PoE1-style block: "Requirements:" then one "Level: 65" / "Dex: 70" per line.
        m = re.fullmatch(r"(Level|Str|Dex|Int|Strength|Dexterity|Intelligence):\s*(\d+)(?:\s*\(\w+\))?", line)
        if m:
            key = m.group(1).lower()
            item.requirements["level" if key == "level" else keys[key]] = int(m.group(2))
            continue
        body = line.split(":", 1)[1] if ":" in line else ""
        body = re.sub(r"\s*\((?:augmented|unmet)\)", "", body)
        for part in body.split(","):
            part = part.strip()
            m = re.fullmatch(r"Level (\d+)", part)
            if m:
                item.requirements["level"] = int(m.group(1))
                continue
            m = re.fullmatch(r"(\d+) (\w+)", part)
            if m and m.group(2).lower() in keys:
                item.requirements[keys[m.group(2).lower()]] = int(m.group(1))


def _looks_like_properties(sec: list[str]) -> bool:
    # The block right under the name plate: "Quality: +20% (augmented)", "Armour: 174", charm
    # lines like "Lasts 3.40 (augmented) Seconds". Modifier blocks never use "Key: value".
    # A flask/charm without quality has only colon-less lines ("Lasts 3.00 Seconds",
    # "Consumes 40 of 80 Charges on use"), recognised by their fixed wording.
    return any(":" in line or "(augmented)" in line
               or _FLASK_PROP_RE.match(_AUGMENTED_RE.sub("", line)) for line in sec)


def _parse_properties(sec: list[str], item: ParsedItem) -> None:
    for line in sec:
        if ":" in line:
            key, val = (s.strip() for s in line.split(":", 1))
            val = _AUGMENTED_RE.sub("", val)
            item.properties[key] = val
            if key == "Quality":
                item.quality = _int(val)
        else:
            # "Recovers 1392 (augmented) Life over 4.00 Seconds": the tag would make two
            # flasks of one base compare unequal (A13-8).
            item.properties[_AUGMENTED_RE.sub("", line)] = ""


def _is_flag(line: str) -> bool:
    return line in _FLAG_LINES or bool(_UNID_RE.match(line))


def _apply_flag(line: str, item: ParsedItem) -> None:
    m = _UNID_RE.match(line)
    if m:
        item.unidentified = True
        item.unidentified_tier = int(m.group(1)) if m.group(1) else None
    else:
        setattr(item, _FLAG_LINES[line], True)


# -- modifiers --------------------------------------------------------------------------------
def _marker_kind(line: str) -> str | None:
    for suffix, kind in _LINE_MARKERS.items():
        if line.endswith(suffix):
            return kind
    return None


def _mod_from_line(line: str, default_kind: str) -> ItemMod:
    text = line
    if text.endswith(_UNSCALABLE):
        text = text[: -len(_UNSCALABLE)]
    kind = default_kind
    marker = _marker_kind(text)
    if marker:
        text = text[: text.rindex(" (")]
        kind = marker
    ranges: list[tuple[float, float]] = []

    def _strip_range(m: re.Match) -> str:
        a, b = _num(m.group(2)), _num(m.group(3))
        ranges.append((min(a, b), max(a, b)))
        return m.group(1)

    text = _ROLL_RE.sub(_strip_range, text)
    values = [_num(v) for v in _NUM_RE.findall(text)]
    return ItemMod(text=text, kind=kind, values=values, ranges=ranges or None)


def _parse_advanced(sec: list[str], item: ParsedItem) -> bool:
    """Parse a block of "{ header }" + stat lines. Returns True if it held explicit affixes."""
    explicit = False
    header: dict | None = None
    group = max((m.group for m in item.mods if m.group is not None), default=-1)
    for line in sec:
        if line.startswith("{") and line.endswith("}"):
            m = _HEADER_RE.match(line)
            header = m.groupdict() if m else {"type": "", "origin": None, "name": None,
                                                "tier": None, "tags": None}
            group += 1
            continue
        if header is None:
            item.other_text.append(line)
            continue
        kind, affix, unique = _kind_from_header(header)
        explicit |= kind not in ("implicit", "enchant")
        mod = _mod_from_line(line, kind)
        if mod.kind in ("implicit", "enchant", "rune") and kind not in ("implicit", "enchant"):
            mod.kind = kind  # a header is more reliable than a trailing marker
        mod.affix, mod.unique, mod.group = affix, unique, group
        mod.mod_name = header.get("name") or None
        mod.tier = int(header["tier"]) if header.get("tier") else None
        mod.tags = [t.strip() for t in header["tags"].split(",")] if header.get("tags") else []
        item.mods.append(mod)
    return explicit


def _kind_from_header(h: dict) -> tuple[str, str | None, bool]:
    t = (h.get("type") or "").strip()
    origin = (h.get("origin") or "").lower()
    if t == "Prefix" or t == "Suffix":
        return (origin or "explicit"), t.lower(), False
    if "Implicit" in t:
        # EE2 treats corrupted implicits as enchants (same trade group).
        return ("enchant" if t.startswith("Corrupted") else "implicit"), None, False
    if t == "Enchant":
        return "enchant", None, False
    if "Unique" in t:
        return (origin or "explicit"), None, True
    return (origin or "explicit"), None, False


# -- Path of Building item text ----------------------------------------------------------------
# build_items(with_text=True) returns PoB's Item:BuildRaw() form, e.g.
#   Rarity: RARE / Doom Grasp / Vaal Gloves / Unique ID: 4f.. / Item Level: 82 / Quality: 20 /
#   Sockets: S S / LevelReq: 65 / Implicits: 1 / {enchant}{rune}+12% to Fire Resistance /
#   {tags:life}{range:0.5}+80 to maximum Life / ... / Corrupted
# — no "--------" separators, "{...}" line prefixes, and "Implicits: N" instead of "(implicit)"
# markers. R2-A: parsed as a name plate only, so 0 mods and a base-type-only search.
_POB_PREFIX_RE = re.compile(r"^\{([^}]*)\}")
_POB_TAGS = ("tags", "range", "enchant", "rune", "crafted", "fractured", "desecrated", "variant",
             "custom", "implicit")
_POB_META_RE = re.compile(r"^([A-Za-z][A-Za-z ]*?):\s*(.*)$")
_POB_KIND_TAGS = ("rune", "enchant", "fractured", "desecrated", "crafted")
_POB_RANGE_RE = re.compile(r"\((-?\d+(?:\.\d+)?)-(-?\d+(?:\.\d+)?)\)")


def is_pob_text(text: str) -> bool:
    """PoB item text: no separator lines, and PoB-only lines ("Implicits: N", "Unique ID:",
    "LevelReq:") or "{tags:...}"-style mod prefixes."""
    lines = [x.strip() for x in text.lstrip("﻿").splitlines() if x.strip()]
    if any(x == SEPARATOR for x in lines):
        return False
    return any(x.startswith(("Implicits:", "Unique ID:", "LevelReq:")) for x in lines) or any(
        (m := _POB_PREFIX_RE.match(x)) and m.group(1).split(":")[0].strip().lower() in _POB_TAGS
        for x in lines)


def pob_to_clipboard(text: str) -> str:
    """Rewrite PoB item text as in-game Ctrl+C text: rolled values from {range:r} applied to
    "(a-b)" ranges, {variant:..} lines outside the selected variant dropped, implicits marked
    " (implicit)", {rune}/{enchant}/{crafted}/{fractured}/{desecrated} turned into the clipboard
    markers, PoB bookkeeping lines (Unique ID, *BasePercentile, Prefix/Suffix ids...) dropped."""
    lines = [x.strip() for x in text.lstrip("﻿").splitlines() if x.strip()]
    plate: list[str] = []
    meta: dict[str, str] = {}
    i = 0
    if lines and lines[0].startswith("Rarity:"):
        plate.append("Rarity: " + lines[0].split(":", 1)[1].strip().title())
        i = 1
    while i < len(lines) and not _POB_META_RE.match(lines[i]) and not lines[i].startswith("{") \
            and len(plate) < 3:
        plate.append(lines[i])
        i += 1
    n_impl: int | None = None
    while i < len(lines):
        m = _POB_META_RE.match(lines[i])
        if not m or lines[i].startswith("{"):
            break
        key, val = m.group(1).strip(), m.group(2).strip()
        i += 1
        if key == "Implicits":
            n_impl = _int(val) or 0
            break
        meta[key] = val
    selected = meta.get("Selected Variant")
    implicits, explicits, flags = [], [], []
    for j, raw in enumerate(lines[i:]):
        if raw in _FLAG_LINES or _UNID_RE.match(raw):
            flags.append(raw)
            continue
        line = _pob_mod_line(raw, "implicit" if n_impl is not None and j < n_impl else "explicit",
                             selected)
        if line:
            (implicits if n_impl is not None and j < n_impl else explicits).append(line)
    sections = [plate]
    if meta.get("Quality"):
        sections.append([f"Quality: +{_int(meta['Quality'])}% (augmented)"])
    if meta.get("LevelReq"):
        sections.append([f"Requires: Level {_int(meta['LevelReq'])}"])
    if meta.get("Sockets"):
        sections.append([f"Sockets: {meta['Sockets']}"])
    if meta.get("Item Level"):
        sections.append([f"Item Level: {_int(meta['Item Level'])}"])
    for block in (implicits, explicits, flags):
        if block:
            sections.append(block)
    return f"\n{SEPARATOR}\n".join("\n".join(s) for s in sections)


def _pob_mod_line(line: str, default_kind: str, selected: str | None) -> str | None:
    tags: dict[str, str] = {}
    while m := _POB_PREFIX_RE.match(line):
        key, _, val = m.group(1).partition(":")
        tags[key.strip().lower()] = val.strip()
        line = line[m.end():].strip()
    if "variant" in tags and selected and selected not in tags["variant"].split(","):
        return None
    if not line:
        return None
    if "range" in tags:
        try:
            line = _apply_range(line, float(tags["range"]))
        except ValueError:
            pass
    kind = next((k for k in _POB_KIND_TAGS if k in tags), default_kind)
    return line if kind == "explicit" else f"{line} ({kind})"


def _apply_range(line: str, r: float) -> str:
    """"+(7-13)% to X" at range 0.5 -> "+10% to X" (PoB rounds integer ranges to integers)."""
    def roll(m: re.Match) -> str:
        a, b = float(m.group(1)), float(m.group(2))
        v = a + (b - a) * r
        if "." not in m.group(1) and "." not in m.group(2):
            return str(int(math.floor(v + 0.5)))
        return f"{v:.2f}".rstrip("0").rstrip(".")
    return _POB_RANGE_RE.sub(roll, line)


# -- base type ---------------------------------------------------------------------------------
def _resolve_base(item: ParsedItem, base_types: Iterable[str] | None) -> None:
    if item.base_type or not item.name:
        return
    if item.unidentified:
        item.base_type = item.name      # unidentified items show only the base
    elif item.rarity == "Magic":
        name = item.name
        # Advanced text names the affixes, so the base is what is left after removing them.
        for mod in item.mods:
            if mod.mod_name and mod.affix == "prefix" and name.startswith(mod.mod_name + " "):
                name = name[len(mod.mod_name) + 1:]
            elif mod.mod_name and mod.affix == "suffix" and name.endswith(" " + mod.mod_name):
                name = name[: -len(mod.mod_name) - 1]
        if name != item.name:
            item.base_type = name
            return
        if base_types:
            item.base_type = base_from_list(item.name, base_types)
    elif item.rarity in ("Currency", "Gem") or item.rarity is None:
        item.base_type = item.name


def base_from_list(name: str, bases: Iterable[str]) -> str | None:
    """Base inside a plain-Ctrl+C magic name ("[Prefix ]Base[ of Suffix]") from a list of base
    names. Whole words only, and a base never sits after "of": "Greatbow of Ferocity" is a
    Greatbow, not the support gem Ferocity named by its suffix (CR4-1; a substring match also
    read "Shocking Ring" as the gem Shock). Plausible placement first, then the longest name."""
    best: tuple | None = None
    for b in bases:
        if not b:
            continue
        m = re.search(rf"(?<!\w){re.escape(b)}(?!\w)", name)
        if not m:
            continue
        left, right = name[:m.start()].strip(), name[m.end():].strip()
        plausible = (not right or right.startswith("of ")) and "of" not in left.split()
        key = (plausible, len(b), -m.start())
        if best is None or key > best[0]:
            best = (key, b)
    return best[1] if best else None


def _num(s: str) -> float:
    v = float(s.replace(",", ""))
    return int(v) if v.is_integer() else v


def _int(s: str) -> int | None:
    m = _NUM_RE.search(s)
    return int(float(m.group(0).replace(",", ""))) if m else None
