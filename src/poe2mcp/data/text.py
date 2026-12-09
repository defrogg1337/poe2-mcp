"""Stat text helpers: strip RePoE/GGG markup and render mod stats from stat_translations.

RePoE already ships a rendered `text` for most item mods (with `[Key|Shown]` link markup);
the renderer here covers the rest and is the same code path consumers can use for any
(stat id, min, max) list, e.g. a rolled item.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

_LINK = re.compile(r"\[([^\]|]+)\|([^\]]*)\]|\[([^\]|]+)\]")
_STYLE = re.compile(r"<\w+>\{([^}]*)\}")  # GGG tree export: "<underline>{Fire Spell on Hit}"


def clean_markup(s: str | None) -> str:
    """'+5 to [Strength|Strength]' -> '+5 to Strength'; '[Fire] Damage' -> 'Fire Damage'."""
    if not s:
        return ""
    s = _STYLE.sub(r"\1", s)
    return fix_ranges(_LINK.sub(lambda m: m.group(2) if m.group(1) is not None else m.group(3), s))


_RANGE = re.compile(r"\((-?\d+(?:\.\d+)?)-(-?\d+(?:\.\d+)?)\)")


def fix_ranges(s: str) -> str:
    """'(40-36)% reduced X' -> '(36-40)% reduced X'.

    RePoE renders negative stats through the "negate" handler without re-ordering the range,
    so ~365 "reduced" mod texts come out inverted.
    """
    def swap(m: re.Match) -> str:
        a, b = m.group(1), m.group(2)
        return f"({b}-{a})" if float(a) > float(b) else m.group(0)
    return _RANGE.sub(swap, s)


def _num(v: float) -> str:
    if abs(v - round(v)) < 1e-9:
        return str(int(round(v)))
    return f"{v:.2f}".rstrip("0").rstrip(".")


# Value transforms named by RePoE "index_handlers". Unknown handlers leave the value as is
# (better a slightly wrong number than no text at all).
_HANDLERS = {
    "negate": lambda v: -v,
    "double": lambda v: v * 2,
    "negate_and_double": lambda v: -v * 2,
    "times_twenty": lambda v: v * 20,
    "add_one": lambda v: v + 1,
    "subtract_one": lambda v: v - 1,
    "plus_two_hundred": lambda v: v + 200,
    "per_minute_to_per_second": lambda v: v / 60,
    "milliseconds_to_seconds": lambda v: v / 1000,
    "deciseconds_to_seconds": lambda v: v / 10,
    "divide_by_one_hundred_and_negate": lambda v: -v / 100,
}
_DIVIDE = {"two": 2, "five": 5, "ten": 10, "fifteen": 15, "fifty": 50, "one_hundred": 100,
           "one_thousand": 1000}


def _apply(handler: str, v: float) -> float:
    fn = _HANDLERS.get(handler)
    if fn is None:
        base = re.sub(r"_\d+dp(_if_required)?$", "", handler)
        fn = _HANDLERS.get(base)
        if fn is None and base.startswith("divide_by_"):
            d = _DIVIDE.get(base.removeprefix("divide_by_"))
            if d:
                return v / d
    return fn(v) if fn else v


def _cond_ok(cond: dict, v: float) -> bool:
    ok = ("min" not in cond or v >= cond["min"]) and ("max" not in cond or v <= cond["max"])
    return not ok if cond.get("negated") else ok


class Translator:
    """Renders stat lists using RePoE stat_translations entries ({"ids", "English"})."""

    def __init__(self, entries: Iterable[dict]):
        self._by_stat: dict[str, dict] = {}
        for e in entries:
            for sid in e.get("ids", []):
                self._by_stat.setdefault(sid, e)

    def entry(self, stat_id: str) -> dict | None:
        return self._by_stat.get(stat_id)

    def render(self, stats: Iterable[dict]) -> list[str]:
        """stats: [{"id", "min", "max"}] -> display lines (markup stripped)."""
        stats = list(stats)
        values = {s["id"]: (s.get("min", 0) or 0, s.get("max", 0) or 0) for s in stats}
        done: set[str] = set()
        lines: list[str] = []
        for s in stats:
            if s["id"] in done:
                continue
            e = self._by_stat.get(s["id"])
            if e is None:
                continue
            done.update(e["ids"])
            line = render_entry(e, [values.get(i, (0, 0)) for i in e["ids"]])
            if line:
                lines.append(line)
        return lines


def render_entry(entry: dict, vals: list[tuple[float, float]]) -> str:
    if all(lo == 0 and hi == 0 for lo, hi in vals):
        return ""  # the game hides zero-valued stats
    for variant in entry.get("English", []):
        conds = variant.get("condition", [])
        probe = [hi if hi != 0 else lo for lo, hi in vals]
        if all(_cond_ok(c, probe[i]) for i, c in enumerate(conds) if i < len(probe)):
            return clean_markup(_fill(variant, vals))
    return ""


def _fill(variant: dict, vals: list[tuple[float, float]]) -> str:
    out = variant.get("string", "")
    fmts = variant.get("format", [])
    handlers = variant.get("index_handlers", [])
    for i, (lo, hi) in enumerate(vals):
        fmt = fmts[i] if i < len(fmts) else "#"
        if fmt == "ignore":
            continue
        for h in handlers[i] if i < len(handlers) else []:
            lo, hi = _apply(str(h), lo), _apply(str(h), hi)
        lo, hi = min(lo, hi), max(lo, hi)
        text = _num(lo) if lo == hi else f"({_num(lo)}-{_num(hi)})"
        if fmt == "+#" and lo >= 0:
            text = "+" + text
        out = out.replace("{%d}" % i, text)
    return out
