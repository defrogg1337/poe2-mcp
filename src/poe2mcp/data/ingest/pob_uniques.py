"""Unique item texts from the PoB-PoE2 data mirror (repoe-fork.github.io/pob-data/poe2/Uniques).

RePoE's uniques.json only lists names; PoB keeps each unique as an item text block:

    Blackflame
    Amethyst Ring
    Variant: Pre 0.5.0
    Variant: Current
    Implicits: 1
    {tags:chaos}+(7-13)% to Chaos Resistance
    {variant:1}{tags:fire}50% increased Ignite Magnitude
    {variant:2}{tags:fire}(80-100)% increased Ignite Magnitude

Lines tagged {variant:a,b} apply only to those variants; we keep the selected (or last =
current) variant. "Implicits: N" counts the raw lines that follow, before variant filtering.

Alt variants ("Has Alt Variant[ Two| Three]: true" + "Selected Alt Variant[ Two| Three]: N",
e.g. Morior Invictus, Mageblood, Sunsplinter, The Unborn Lich, Controlled Metamorphosis) are
mods the item rolls from a list: PoB applies lines of the main *and* every selected alt variant,
so do we; the other current (non-"Pre x.y") choices are kept in meta.alt_variant_mods.
"""

from __future__ import annotations

import re

from poe2mcp.data.ingest.repoe import dumps

_HEADER = re.compile(
    r"^(Variant|League|Requires|Source|LevelReq|Implicits|Has Alt Variant( Two| Three)?|Selected Variant|"
    r"Selected Alt Variant( Two| Three)?|Allow Duplicate Variants|Radius|Limited to|Sockets|Item Level|"
    r"Quality|Unreleased|Upgrade|Catalyst)\b")
_VARIANT = re.compile(r"\{variant:([\d,\s]+)\}")
_BRACES = re.compile(r"^(\{[^}]*\})+")
_LEGACY_VARIANT = re.compile(r"\bPre \d")


def _strip(line: str) -> str:
    return _BRACES.sub("", line).strip()


def _variants_of(line: str) -> set[int] | None:
    m = _VARIANT.search(line)
    return {int(x) for x in m.group(1).replace(" ", "").split(",") if x} if m else None


def _applies(line: str, chosen: set[int]) -> bool:
    vs = _variants_of(line)
    return vs is None or bool(vs & chosen)


def _num(line: str) -> int | None:
    return int(re.sub(r"\D", "", line) or 0) or None


def parse_unique(text: str) -> dict | None:
    lines = [ln.rstrip() for ln in text.replace("\r", "").split("\n") if ln.strip()]
    if len(lines) < 2:
        return None
    name = _strip(lines[0])
    rest = lines[1:]
    has_implicits_line = any(_strip(ln).startswith("Implicits:") for ln in rest)
    # The base line usually follows the name, but may come after the Variant headers
    # (Pillar of the Caged God) or differ per variant ("{variant:1}Stone Tower Shield" /
    # "{variant:2}Vaal Tower Shield" for The Surrender).
    base_raw: list[str] = []

    variants: list[str] = []
    selected: int | None = None
    alt_selected: list[int] = []
    has_alt = False
    meta: dict = {}
    pre_mods: list[str] = []      # mod lines above "Implicits:" (Mageblood's Legacy of X)
    implicits_n = 0
    i = 0
    while i < len(rest):
        raw = rest[i]
        line = _strip(raw)
        if _HEADER.match(line):
            i += 1
            if line.startswith("Variant:"):
                variants.append(line.split(":", 1)[1].strip())
            elif line.startswith("Selected Variant:"):
                selected = _num(line)
            elif line.startswith("Selected Alt Variant"):
                if (n := _num(line.split(":", 1)[1])) is not None:
                    alt_selected.append(n)
            elif line.startswith("Has Alt Variant"):
                has_alt = True
            elif line.startswith("League:"):
                meta["league"] = line.split(":", 1)[1].strip()
            elif line.startswith("Source:"):
                meta["source"] = line.split(":", 1)[1].strip()
            elif line.startswith("Limited to:"):
                meta["limited_to"] = line.split(":", 1)[1].strip()
            elif line.startswith("Radius:"):
                meta["radius"] = line.split(":", 1)[1].strip()
            elif m := re.match(r"(?:Requires Level|LevelReq:)\s*(\d+)", line):
                meta["requires_level"] = int(m.group(1))
            elif line.startswith("Implicits:"):
                implicits_n = int(re.sub(r"\D", "", line) or 0)
                break
            continue
        if not base_raw:
            base_raw.append(raw)
            i += 1
            while (_variants_of(raw) is not None and i < len(rest) and _variants_of(rest[i]) is not None
                   and not _HEADER.match(_strip(rest[i]))):
                base_raw.append(rest[i])
                i += 1
            continue
        if has_implicits_line:
            pre_mods.append(raw)
            i += 1
            continue
        break
    if not base_raw:
        return None
    body = rest[i:]
    main = selected or len(variants) or 1
    chosen = {main, *alt_selected}
    base = next((_strip(b) for b in base_raw if _applies(b, {main})), _strip(base_raw[-1]))
    if variants:
        meta["variant"] = variants[main - 1] if main <= len(variants) else variants[-1]
    implicits = [_strip(ln) for ln in body[:implicits_n] if _applies(ln, chosen)]
    explicits = [_strip(ln) for ln in pre_mods + body[implicits_n:] if _applies(ln, chosen)]
    if has_alt:
        meta["alt_variants"] = [variants[n - 1] for n in alt_selected if 0 < n <= len(variants)]

        def current(n: int) -> bool:
            return 0 < n <= len(variants) and not _LEGACY_VARIANT.search(variants[n - 1])
        others = [_strip(ln) for ln in pre_mods + body
                  if (vs := _variants_of(ln)) and not vs & chosen and any(current(n) for n in vs)]
        meta["alt_variant_mods"] = [x for x in dict.fromkeys(others) if x]
    return {"name": name, "base": base, "implicits": [x for x in implicits if x],
            "explicits": [x for x in explicits if x], "meta": meta}


def build_uniques(pob_lists: list[list[str]], repoe_uniques: dict, base_items: dict,
                  version: str, pob_version: str | None) -> list[tuple]:
    class_by_base: dict[str, str] = {}
    for b in base_items.values():
        if b.get("name"):
            class_by_base.setdefault(b["name"], b.get("item_class") or "")
    repoe_by_name = {(u.get("name") or ""): u for u in (repoe_uniques or {}).values()}

    rows: dict[str, tuple] = {}
    for texts in pob_lists:
        for t in texts or []:
            u = parse_unique(t) if isinstance(t, str) else None
            if not u or u["name"] in rows:
                continue
            ru = repoe_by_name.get(u["name"]) or {}
            meta = {**u["meta"], "text_source": f"PoB-PoE2 {pob_version}" if pob_version else "PoB-PoE2",
                    "in_repoe": bool(ru)}
            rows[u["name"]] = (u["name"], u["name"], u["base"],
                               ru.get("item_class") or class_by_base.get(u["base"], ""),
                               dumps(u["implicits"] + u["explicits"]), version, dumps(u["implicits"]),
                               dumps(meta))
    for name, ru in repoe_by_name.items():
        if name and name not in rows:
            rows[name] = (name, name, "", ru.get("item_class") or "", "[]", version, "[]",
                          dumps({"text_source": None, "in_repoe": True}))
    return list(rows.values())
