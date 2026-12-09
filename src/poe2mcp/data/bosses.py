"""Boss life (HP) and notable hits for the curated boss entries (data/content/farming/bosses.yaml).

Where the numbers come from (checked 2026-12-08, patch 0.5.5):

* poe2wiki has no boss life at all (the {{MonsterBox}} has no life field, Cargo `monsters` holds no
  PoE2 rows); it does give the fight's monster level: "74 (quest)<br>82 (regular)".
* poe2db **area pages** list each unique monster's in-area life with the full formula in a tooltip:
  "14887(Base Stat) * 9.9(Monster Multiplier) * 29(MonsterUnique2) * 1(Map+MapBoss Multiplier)
  = 4274057.7" (The Burning Monolith, Arbiter of Ash, level 74). Those are taken as they are
  (method: explicit).
* For the other fight levels (the repeatable version is fought at a higher level than the area
  page shows) the same formula is applied (method: computed):
      life = DefaultMonsterStats.life[level] x variety life multiplier x unique rarity factor
  - DefaultMonsterStats.life: RePoE export of the game file (repoe-fork, versioned);
  - variety life multiplier: poe2db monster page ("Life 990%");
  - unique rarity factor: the area page's MonsterUnique2 factor, else poe2db Monster page
    "Monster Unique Stats" monster_life_+%_final_from_rarity (2800 -> x29);
  - the Map+MapBoss multiplier is taken as 1 (what poe2db shows at levels 65-80 for these bosses).

Not modelled (said wherever the number is shown): waystone / atlas / tablet modifiers, party scaling
(+85% life final per extra player), phase heals, life buffers, invulnerable phases.

Notable hits: poe2db skill lines "Deals A to B <Type> Damage" of skills flagged "cannot be avoided by
dodge roll or evaded or blocked", at the monster page's level. They are scaled to the fight level by
DefaultMonsterStats damage and multiplied by the area page's MonsterUnique damage factors (x0.98,
x0.65 rarity), i.e. unmitigated hits before map modifiers.

`uv run python -m poe2mcp.data.bosses refresh` re-fetches everything after a patch and rewrites only
the `life:` / `notable_hits:` blocks of the entries in BOSS_SOURCES (comments and the rest of each
entry are left as the curator wrote them).
"""

from __future__ import annotations

import argparse
import asyncio
import html as _html
import json
import math
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from poe2mcp import config

BOSSES_YAML = config.CONTENT_DIR / "farming" / "bosses.yaml"
POE2DB_BASE = "https://poe2db.tw/us/"
POE2DB_MONSTER_PAGE = POE2DB_BASE + "Monster"
REPOE_MONSTER_STATS = "https://repoe-fork.github.io/poe2/default_monster_stats.min.json"
REPOE_INDEX = "https://repoe-fork.github.io/poe2/"
WIKI_API = "https://www.poe2wiki.net/w/api.php"
RARITY_LIFE = "monster_life_+%_final_from_rarity"
RARITY_DAMAGE = "monster_rarity_damage_+%_final"
HITS_PER_MONSTER = 3
# Unavoidable hits below this never decide a fight for an endgame character (a 1k hit is ~20% of a
# 5k pool before any mitigation); listing them would only bury the ones that do.
MIN_NOTABLE_HIT = 1000


@dataclass(frozen=True)
class BossSource:
    """One monster of a curated boss entry.
    poe2db: monster page; area: poe2db area page of the fight (explicit life); wiki: poe2wiki page
    with the fight levels (None = only the area level is known); variety: poe2db type id when the
    monster page lists several (Act 1 vs endgame King, phase clones)."""
    monster: str
    poe2db: str
    area: str | None = None
    wiki: str | None = None
    variety: str | None = None


# Curated entry id -> monsters whose life it shows. Explicit on purpose: a wrong page would
# silently attach another monster's life (Freythorn is the Act 1 King, not the Crux one).
BOSS_SOURCES: dict[str, tuple[BossSource, ...]] = {
    "boss-arbiter-of-ash": (BossSource("The Arbiter of Ash", "The_Arbiter_of_Ash", "The_Burning_Monolith",
                                       "The Arbiter of Ash", "DemonClawBoss"),),
    "boss-arbiter-of-divinity": (BossSource("The Arbiter of Divinity", "The_Arbiter_of_Divinity",
                                            "The_Origin_Tower", "The Arbiter of Divinity", "ArbiterofDivinity_"),),
    "boss-xesht-we-that-are-one": (BossSource("Xesht, We That Are One", "Xesht,_We_That_Are_One",
                                              "Twisted_Domain", "Xesht, We That Are One", "ItThatReturned"),),
    "boss-king-in-the-mists": (BossSource("The King in the Mists", "The_King_in_the_Mists", "Crux_of_Nothingness",
                                          "The King in the Mists", "VoodooKingBoss2MAP"),),
    "boss-olroth-origin-of-the-fall": (BossSource("Olroth, Origin of the Fall", "Olroth,_Origin_of_the_Fall",
                                                  "Obscure_Island", "Olroth, Origin of the Fall", "Olroth"),),
    "boss-tangmazu-raven-trickster": (BossSource("The Raven Trickster", "The_Raven_Trickster",
                                                 "The_Withered_Willow", "The Raven Trickster", "TangmazuBoss"),),
    "boss-the-aberration": (BossSource("The Aberration", "The_Aberration", "Ruins_of_Kingsmarch",
                                       "The Aberration", "CyclopsSpiderBoss"),),
    "boss-vessel-of-kulemak": (BossSource("Vessel of Kulemak", "Vessel_of_Kulemak", "The_Well_of_Souls",
                                          "Vessel of Kulemak", "KulemakBoss"),),
    "boss-the-bodach": (BossSource("The Bodach", "The_Bodach", "Caer_Tarth", "The Bodach", "RitualWendigoBoss"),),
    "boss-atziri-red-queen": (BossSource("Atziri, the Red Queen", "Atziri,_the_Red_Queen", None,
                                         "Atziri, the Red Queen", "AtziriBossPhaseOne"),),
    "boss-trialmaster": (BossSource("The Trialmaster", "The_Trialmaster", "The_Trial_of_Chaos",
                                    "The Trialmaster", "TheTrialmaster_"),),
    "boss-zarokh-the-temporal": (BossSource("Zarokh, the Temporal", "Zarokh,_the_Temporal", "Trial_of_the_Sekhemas",
                                            "Zarokh, the Temporal", "SilentSpiresApparition"),),
    "boss-fortress-phya-phyx": (
        BossSource("Phya, Sentinel of the Cradle", "Phya,_Sentinel_of_the_Cradle", "The_Matriarch_Halls",
                   None, "GeneticsScientistFemale"),
        BossSource("Phyx, Sentinel of the Spark", "Phyx,_Sentinel_of_the_Spark", "The_Patriarch_Halls",
                   None, "GeneticsScientistMale__")),
}


def page_url(slug: str) -> str:
    return POE2DB_BASE + quote(slug, safe="_")


# --- parsing -----------------------------------------------------------------------------------

@dataclass
class Hit:
    skill: str
    damage_type: str
    low: float
    high: float
    unavoidable: bool = False   # poe2db: "base skill cannot be avoided by dodge roll or evaded or blocked"


@dataclass
class Variety:
    """One monster variety block of a poe2db monster page."""
    name: str
    type_id: str
    life_multiplier: float | None = None      # "Life 990%" -> 9.9
    level: int | None = None                  # level of the page's per-level numbers and skills
    listed_life: float | None = None          # poe2db: base x multiplier (x map), before rarity
    areas: list[str] = field(default_factory=list)
    hits: list[Hit] = field(default_factory=list)


@dataclass
class AreaRow:
    """A unique monster row of a poe2db area page: life *with* rarity and map multipliers."""
    level: int
    name: str
    life: int
    life_formula: str                         # tooltip without the result
    life_factors: dict[str, float] = field(default_factory=dict)     # MonsterUnique* on Life
    damage_factors: dict[str, float] = field(default_factory=dict)   # MonsterUnique* on Damage


_TAB_RE = re.compile(r'data-tabname="([^"<]+?)\s*<small>([^<]*)</small>"\s*data-category="MonsterVarieties"')
_LIFE_PCT_RE = re.compile(r'</i>Life</div><div>([\d.,]+)%</div>')
_LEVEL_RE = re.compile(r'<div class="th">Level</div><div>(\d+)</div>')
_LIFE_TIP_RE = re.compile(r"<div class=\"th\">Life</div><div><span[^>]*title='[^']*= ([\d.]+)'")
_DEALS_RE = re.compile(r"Deals ([\d.,]+) to ([\d.,]+) (Physical|Fire|Cold|Lightning|Chaos) Damage")
_SKILL_ID_RE = re.compile(r"[A-Z][A-Za-z0-9_]{5,}")
_UNAVOIDABLE = "cannot be avoided by dodge roll or evaded or blocked"
_TIP_RE = re.compile(r"title='([^']*)'")
_FACTOR_RE = re.compile(r"([\d.]+)\((MonsterUnique\d+)\)")


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def _text_lines(fragment: str) -> list[str]:
    s = re.sub(r"<script.*?</script>|<style.*?</style>", " ", fragment, flags=re.S)
    s = re.sub(r"<br\s*/?>|</(?:tr|div|p|li|h\d)>", "\n", s)
    s = _html.unescape(re.sub(r"<[^>]+>", " ", s))
    return [ln for ln in (re.sub(r"\s+", " ", x).strip() for x in s.splitlines()) if ln]


def _hits(fragment: str) -> list[Hit]:
    """poe2db's skill list: a skill id line (one CamelCase token), its 'Deals A to B Type Damage'
    line(s), then stat lines - the unavoidable flag among them - until the next skill id."""
    out: list[Hit] = []
    skill: str | None = None
    current: list[Hit] = []
    for ln in _text_lines(fragment):
        if _SKILL_ID_RE.fullmatch(ln):
            skill, current = ln, []
            continue
        m = _DEALS_RE.search(ln)
        if m and skill:
            h = Hit(skill, m.group(3).lower(), _num(m.group(1)), _num(m.group(2)))
            current.append(h)
            out.append(h)
        elif current and _UNAVOIDABLE in ln:
            for h in current:
                h.unavoidable = True
    return out


def parse_poe2db_monster(page: str) -> list[Variety]:
    """Every monster variety on a poe2db monster page, with its life numbers and damaging skills."""
    marks = list(_TAB_RE.finditer(page))
    out = []
    for i, m in enumerate(marks):
        chunk = page[m.end():marks[i + 1].start() if i + 1 < len(marks) else len(page)]
        v = Variety(name=_html.unescape(m.group(1)).strip(), type_id=m.group(2).strip())
        if (lp := _LIFE_PCT_RE.search(chunk)):
            v.life_multiplier = _num(lp.group(1)) / 100
        if (lv := _LEVEL_RE.search(chunk)):
            v.level = int(lv.group(1))
        if (tip := _LIFE_TIP_RE.search(chunk)):
            v.listed_life = float(tip.group(1))
        if (area := re.search(r"<th>Area<td>(.*?)(?:<tr>|</table>)", chunk, re.S)):
            v.areas = list(dict.fromkeys(_html.unescape(a) for a in
                                         re.findall(r'href="(?:/us/)?([^"/]+)"', area.group(1))))
        v.hits = _hits(chunk)
        out.append(v)
    return out


def _cell_text(cell: str) -> str:
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", cell))).strip()


def _factors(tip: str) -> dict[str, float]:
    return {k: float(f) for f, k in _FACTOR_RE.findall(tip)}


def parse_poe2db_area(page: str) -> list[AreaRow]:
    """Unique monsters of a poe2db area page with life as poe2db computes it for that area."""
    out: list[AreaRow] = []
    for table in re.findall(r"<table[^>]*>(.*?)</table>", page, re.S):
        head = re.search(r"<thead>(.*?)<tbody>", table, re.S)
        if not head:
            continue
        cols = [_cell_text(c) for c in re.split(r"<th[^>]*>", head.group(1))[1:]]
        if not {"Level", "Name", "Life"} <= set(cols):
            continue
        for row in table.split("<tbody>", 1)[1].split("<tr>")[1:]:
            cells = dict(zip(cols, re.split(r"<td[^>]*>", row)[1:]))
            if "UniqueItem" not in cells.get("Name", ""):
                continue
            level = _cell_text(cells.get("Level", ""))
            life_tip = _TIP_RE.search(cells.get("Life", ""))
            if not level.isdigit() or not life_tip:
                continue
            life_txt = _html.unescape(life_tip.group(1))
            formula, _, result = life_txt.rpartition("=")
            dmg_tip = _TIP_RE.search(cells.get("Damage", ""))
            out.append(AreaRow(level=int(level), name=_cell_text(cells["Name"]), life=round(float(result)),
                               life_formula=formula.strip(), life_factors=_factors(life_txt),
                               damage_factors=_factors(_html.unescape(dmg_tip.group(1)) if dmg_tip else "")))
    return out


def parse_unique_rarity(page: str) -> dict[str, float]:
    """poe2db Monster page, "Monster Unique Stats" tab: the rarity stats every Unique monster gets."""
    i = page.find('id="MonsterUniqueStats"')
    if i < 0:
        raise ValueError("poe2db Monster page has no 'Monster Unique Stats' tab")
    j = page.find('class="tab-pane', i + 30)
    out = {}
    for ln in _text_lines(page[i:j if j > 0 else i + 20000]):
        m = re.fullmatch(r"([a-z_%+]+) (-?[\d.]+) (-?[\d.]+)", ln)
        if m:
            out[m.group(1)] = float(m.group(2))
    for need in (RARITY_LIFE, RARITY_DAMAGE):
        if need not in out:
            raise ValueError(f"poe2db Monster page: {need} not in Monster Unique Stats")
    return out


def parse_monster_stats(data: dict) -> dict[int, dict]:
    """RePoE default_monster_stats: {"74": {"life": 14887, "physical_damage": 279.68, ...}}."""
    return {int(k): v for k, v in data.items() if str(k).isdigit() and isinstance(v, dict)}


def parse_wiki_levels(wikitext: str) -> dict[str, int]:
    """{{MonsterBox}} level -> {variant: level}. '74 (quest)<br>82 (regular)' -> quest/regular;
    an unlabelled level after a quest one is the repeatable (regular) version; '78-82' -> low/high;
    '75+' -> low; a single number -> regular."""
    m = re.search(r"^\|\s*level\s*=(.*)$", wikitext, re.M)
    if not m:
        return {}
    out: dict[str, int] = {}
    for part in re.split(r"<br\s*/?>|,|;", m.group(1)):
        part = part.strip()
        if (r := re.fullmatch(r"(\d+)\s*[-–]\s*(\d+)", part)):
            out["low"], out["high"] = int(r.group(1)), int(r.group(2))
        elif (p := re.fullmatch(r"(\d+)\s*\+", part)):
            out["low"] = int(p.group(1))
        elif (n := re.fullmatch(r"(\d+)\s*(?:\(([^)]*)\))?", part)):
            label = (n.group(2) or "").strip().lower() or ("regular" if "regular" not in out else n.group(1))
            out[label] = int(n.group(1))
    return out


def repoe_patch(index_html: str) -> str:
    """'RePoE - PoE2 version 0.5.5.10' -> '0.5.5' (curated files use major.minor.patch)."""
    m = re.search(r"PoE2 version (\d+\.\d+\.\d+)", index_html)
    return m.group(1) if m else "unknown"


# --- computing ---------------------------------------------------------------------------------

def boss_life(base_life: float, life_multiplier: float, rarity_factor: float, map_multiplier: float = 1.0) -> int:
    """In-fight life of a Unique monster (solo, no map/atlas modifiers)."""
    return round(base_life * life_multiplier * rarity_factor * map_multiplier)


def pick_variety(varieties: list[Variety], src: BossSource) -> Variety | None:
    """The configured variety (type id), else the first same-named one that is not a standalone
    (spectre) copy."""
    if src.variety:
        return next((v for v in varieties if v.type_id == src.variety), None)
    named = [v for v in varieties if v.name.lower() == src.monster.lower() and v.life_multiplier]
    return next((v for v in named if "standalone" not in v.type_id.lower()), named[0] if named else None)


def _variant_for(level: int, levels: dict[str, int]) -> str:
    return next((k for k, lv in levels.items() if lv == level), "area")


def life_records(src: BossSource, variety: Variety, rows: list[AreaRow], levels: dict[str, int],
                 stats: dict[int, dict], rarity: dict[str, float], patch: str) -> list[dict]:
    """Explicit records from the area page, then computed ones for fight levels it does not show."""
    out: list[dict] = []
    seen: set[int] = set()
    for r in rows:
        if r.level in seen:
            continue
        seen.add(r.level)
        out.append({"monster": src.monster, "variant": _variant_for(r.level, levels), "level": r.level,
                    "where": (src.area or "").replace("_", " "),
                    "value": r.life, "method": "explicit", "formula": r.life_formula,
                    "confidence": "verified", "source": page_url(src.area or src.poe2db), "patch": patch})
    rfactor = next((r.life_factors["MonsterUnique2"] for r in rows if "MonsterUnique2" in r.life_factors),
                   1 + rarity[RARITY_LIFE] / 100)
    wanted = dict(levels) or ({} if seen else {"listed": variety.level} if variety.level else {})
    for variant, level in wanted.items():
        base = (stats.get(level) or {}).get("life")
        if level in seen or not base or not variety.life_multiplier:
            continue
        seen.add(level)
        rec = {"monster": src.monster, "variant": variant, "level": level,
               "value": boss_life(base, variety.life_multiplier, rfactor), "method": "computed",
               "formula": (f"{base:g}(DefaultMonsterStats life L{level}) * {variety.life_multiplier:g}"
                           f"({variety.type_id}) * {rfactor:g}(Unique rarity) * 1(map multiplier, assumed)"),
               "confidence": "likely", "source": page_url(src.poe2db), "patch": patch}
        out.append(rec)
    return sorted(out, key=lambda r: r["level"])


def notable_hits(src: BossSource, variety: Variety, rows: list[AreaRow], level: int | None,
                 stats: dict[int, dict], rarity: dict[str, float], limit: int = HITS_PER_MONSTER) -> list[dict]:
    """The hardest unavoidable hits (no dodge roll / evade / block), scaled to `level`."""
    if not variety.level or variety.level not in stats:
        return []
    level = level if level in stats else variety.level
    factors = next((r.damage_factors for r in rows if r.damage_factors), None) or \
        {RARITY_DAMAGE: 1 + rarity[RARITY_DAMAGE] / 100}
    mult = math.prod(factors.values()) * stats[level]["physical_damage"] / stats[variety.level]["physical_damage"]
    best: dict[tuple[str, str], Hit] = {}
    for h in variety.hits:
        key = (h.skill, h.damage_type)
        if h.unavoidable and (key not in best or h.high > best[key].high):
            best[key] = h
    out = []
    for h in sorted(best.values(), key=lambda h: h.high, reverse=True)[:limit]:
        if h.high * mult < MIN_NOTABLE_HIT:
            continue
        out.append({"monster": src.monster, "name": h.skill, "damage_type": h.damage_type,
                    "approx_damage": round(h.high * mult), "level": level, "unavoidable": True,
                    "method": "computed",
                    "formula": (f"poe2db {h.low:,.0f}-{h.high:,.0f} at L{variety.level} * "
                                + " * ".join(f"{v:g}({k})" for k, v in factors.items())
                                + (f" * damage L{level}/L{variety.level}" if level != variety.level else "")),
                    "source": page_url(src.poe2db)})
    return out


def build_updates(raw: dict, sources: dict[str, tuple[BossSource, ...]] | None = None) -> dict[str, dict]:
    """Entry id -> {"life": [...], "notable_hits": [...], "notes": [...]} from raw responses."""
    sources = sources or BOSS_SOURCES
    stats = parse_monster_stats(json.loads(raw["repoe_monster_stats"]))
    rarity = parse_unique_rarity(raw["poe2db_monster"])
    patch = repoe_patch(raw.get("repoe_index", ""))
    out: dict[str, dict] = {}
    for eid, srcs in sources.items():
        life: list[dict] = []
        hits: list[dict] = []
        notes: list[str] = []
        for s in srcs:
            page = raw["poe2db"].get(s.poe2db)
            v = pick_variety(parse_poe2db_monster(page), s) if page else None
            if v is None:
                notes.append(f"{s.monster}: variety {s.variety or s.monster!r} not found on poe2db")
                continue
            rows = [r for r in parse_poe2db_area(raw["area"].get(s.area, "")) if r.name == s.monster] if s.area else []
            if s.area and not rows:
                notes.append(f"{s.monster}: not listed on poe2db area page {s.area}")
            levels = parse_wiki_levels(raw["wiki"].get(s.wiki, "")) if s.wiki else {}
            recs = life_records(s, v, rows, levels, stats, rarity, patch)
            life += recs
            hits += notable_hits(s, v, rows, max((r["level"] for r in recs), default=None), stats, rarity)
        out[eid] = {"life": life, "notable_hits": hits, "notes": notes}
    return out


# --- writing bosses.yaml -----------------------------------------------------------------------

def _yaml_scalar(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return f"{v:g}"
    return json.dumps(str(v), ensure_ascii=False)


def render_block(key: str, records: list[dict]) -> list[str]:
    """`  key:` + a list of flat mappings, 2-space YAML like the rest of bosses.yaml."""
    lines = [f"  {key}:"]
    for rec in records:
        for i, (k, v) in enumerate(rec.items()):
            lines.append(f"    {'- ' if i == 0 else '  '}{k}: {_yaml_scalar(v)}")
    return lines


def replace_blocks(text: str, entry_id: str, blocks: dict[str, list[str]]) -> str:
    """Rewrite `key:` blocks of one entry in place (or insert them before `tier:`), leaving every
    other line - comments, order, quoting - exactly as the curator wrote it."""
    lines = text.split("\n")
    start = next((i for i, ln in enumerate(lines)
                  if re.fullmatch(rf"- id: ['\"]?{re.escape(entry_id)}['\"]?\s*", ln)), None)
    if start is None:
        raise KeyError(entry_id)
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("- ")), len(lines))
    entry = lines[start:end]
    for key, block in blocks.items():
        k0 = next((i for i, ln in enumerate(entry) if ln.startswith(f"  {key}:")), None)
        if k0 is not None:
            k1 = next((i for i in range(k0 + 1, len(entry))
                       if entry[i].strip() and not entry[i].startswith("    ")), len(entry))
            entry[k0:k1] = block
        else:
            at = next((i for i, ln in enumerate(entry) if ln.startswith("  tier:")), len(entry))
            entry[at:at] = block
    lines[start:end] = entry
    return "\n".join(lines)


def apply_updates(text: str, updates: dict[str, dict]) -> str:
    for eid, u in updates.items():
        blocks = {k: render_block(k, u[k]) for k in ("life", "notable_hits") if u[k]}
        if blocks:
            text = replace_blocks(text, eid, blocks)
    return text


# --- refresh (network) -------------------------------------------------------------------------

async def fetch_raw(sources: dict[str, tuple[BossSource, ...]] | None = None,
                    cache_ttl: float | None = None) -> dict:
    """Every response build_updates needs, as text, so a refresh can be replayed offline (tests)."""
    from poe2mcp.http import client
    from poe2mcp.ratelimit import BATCH_MAX_WAIT_S

    sources = sources or BOSS_SOURCES
    _c = client()

    class _Paced:                      # a batch crawl paces on the budget instead of failing at 30 s
        @staticmethod
        async def get(source, url, **kw):
            kw.setdefault("max_wait", BATCH_MAX_WAIT_S)
            return await _c.get(source, url, **kw)

    c = _Paced()
    raw: dict = {"repoe_monster_stats": (await c.get("github", REPOE_MONSTER_STATS, cache_ttl=cache_ttl)).text,
                 "repoe_index": (await c.get("github", REPOE_INDEX, cache_ttl=cache_ttl)).text,
                 "poe2db_monster": (await c.get("poe2db", POE2DB_MONSTER_PAGE, cache_ttl=cache_ttl)).text,
                 "poe2db": {}, "area": {}, "wiki": {}}
    for s in (s for srcs in sources.values() for s in srcs):
        for key, slug in (("poe2db", s.poe2db), ("area", s.area)):
            if slug and slug not in raw[key]:
                raw[key][slug] = (await c.get("poe2db", page_url(slug), cache_ttl=cache_ttl)).text
        if s.wiki and s.wiki not in raw["wiki"]:
            r = await c.get("poe2wiki", WIKI_API, cache_ttl=cache_ttl,
                            params={"action": "parse", "page": s.wiki, "prop": "wikitext",
                                    "redirects": "1", "format": "json"})
            raw["wiki"][s.wiki] = r.json().get("parse", {}).get("wikitext", {}).get("*", "")
    return raw


async def refresh(path: Path = BOSSES_YAML, dry_run: bool = False, save_raw: Path | None = None,
                  from_raw: Path | None = None) -> dict:
    raw = json.loads(from_raw.read_text(encoding="utf-8")) if from_raw else await fetch_raw()
    if save_raw:
        save_raw.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    updates = build_updates(raw)
    if not dry_run:
        path.write_text(apply_updates(path.read_text(encoding="utf-8"), updates), encoding="utf-8")
    return {eid: {"life": [f"{r['monster']} {r['variant']} L{r['level']}: {r['value']:,} ({r['method']})"
                           for r in u["life"]],
                  "notable_hits": [f"{h['name']} {h['damage_type']} ~{h['approx_damage']:,}" for h in u["notable_hits"]],
                  "notes": u["notes"]} for eid, u in updates.items()}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m poe2mcp.data.bosses",
                                 description="Boss life / notable hits in data/content/farming/bosses.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("refresh", help="fetch poe2db + RePoE + poe2wiki, rewrite the life/notable_hits blocks")
    r.add_argument("--dry-run", action="store_true", help="print only, do not write bosses.yaml")
    r.add_argument("--save-raw", type=Path, help="also save the raw responses (JSON) to this file")
    r.add_argument("--from-raw", type=Path, help="replay a --save-raw file instead of fetching")
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    res = asyncio.run(refresh(dry_run=args.dry_run, save_raw=args.save_raw, from_raw=args.from_raw))
    print(json.dumps(res, ensure_ascii=False, indent=1))
    if not args.dry_run:
        print("next: uv run python -m poe2mcp.kb validate; uv run python -m poe2mcp.kb reindex")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
