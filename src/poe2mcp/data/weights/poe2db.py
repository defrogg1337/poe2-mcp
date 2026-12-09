"""poe2db.tw "Modifiers Calc" scraper.

What the pages really contain (checked against live pages 2026-12-08, saved as test fixtures):

* ``/us/Modifiers`` links every item-class page as ``<Page>#ModifiersCalc`` (78 pages: weapons,
  armour per attribute variant, jewellery, jewels, flasks, charms, relics, tablets).
* Each class page has no weight table in HTML; the data is one JSON literal passed to
  ``new ModsView({...})`` in an inline script. ``opt`` describes the page
  (``ItemClassesCode`` e.g. "Gloves", ``tags`` e.g. "str_dex_armour" for attribute variants,
  ``BaseItemName`` for single-base pages such as jewels). ``gen`` maps
  ``ModGenerationTypeID`` -> "Prefix"/"Suffix".
* ``normal`` is the list of regular prefixes/suffixes. Per row: ``Name`` (affix name),
  ``Level`` (mod level), ``ModGenerationTypeID``, ``ModFamilyList`` (= RePoE groups),
  ``spawn_no`` (= the RePoE spawn tag list of the mod, in order), ``str`` (HTML text) and
  ``DropChance`` = the weight. No RePoE mod id is exposed (``hover`` is an opaque token).
* Sampled weights are JSON *strings* ("1000", "500", ...; Krakenbul / Prohibited Library
  recombinator data, trade listings for non-recombinable bases). Rows without data carry the
  *integer* 1 — e.g. all jewel mods and ring cast speed. Those are kept as ``placeholder`` and
  never published as a weight.
* Other lists (desecrated, corrupted, essence, ...) only carry placeholder 1/0 and are ignored.

License: CC BY-NC-SA 3.0, personal use with attribution (see sources.py "poe2db").
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from poe2mcp.http import CircuitOpen, HttpClient, HttpError, NetworkError, RateLimited
from poe2mcp.http import client as default_client
from poe2mcp.ratelimit import BATCH_MAX_WAIT_S

log = logging.getLogger(__name__)

SOURCE_ID = "poe2db"
BASE_URL = "https://poe2db.tw/us/"
INDEX_URL = BASE_URL + "Modifiers"
CACHE_TTL_S = 7 * 86400   # weights change with patches, not daily
# force=True: a TTL no stored copy can meet, so every page is re-downloaded, yet (unlike
# cache_ttl=0) the fresh response is still written to the HTTP cache for later runs.
REFRESH_TTL_S = 1e-3
ATTRIBUTION = "poe2db.tw (CC BY-NC-SA 3.0); weights compiled by Krakenbul / Prohibited Library"

_MODSVIEW = "new ModsView("
_GEN_FALLBACK = {"1": "prefix", "2": "suffix"}


@dataclass(frozen=True)
class WeightRow:
    page: str                     # poe2db page slug, e.g. "Gloves_str_dex"
    item_class: str               # poe2db ItemClassesCode, e.g. "Gloves"
    base_tag: str                 # "Gloves:str_dex_armour" | "Ring" | "Jewel:Ruby"
    generation_type: str          # prefix | suffix
    name: str                     # affix name ("of the Brute")
    level: int
    families: tuple[str, ...]
    spawn_tags: tuple[str, ...]
    text: str                     # plain text, lines joined with "\n"
    weight: float | None          # None for placeholder rows
    weight_kind: str              # "sampled" | "placeholder"
    values: list | None = None    # tier rows only (Craft of Exile): rolled values, nested lists


@dataclass
class PageResult:
    page: str
    item_class: str = ""
    base_tag: str = ""
    rows: list[WeightRow] = field(default_factory=list)
    error: str | None = None
    from_cache: bool = False      # served from the HTTP cache (sampled at an earlier fetch)

    @property
    def sampled(self) -> int:
        return sum(1 for r in self.rows if r.weight_kind == "sampled")


# -- parsing -------------------------------------------------------------------------------

def parse_class_index(html: str) -> list[str]:
    """Page slugs of all item-class "Modifiers Calc" pages linked from /us/Modifiers."""
    soup = BeautifulSoup(html, "html.parser")
    pages: list[str] = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if not href.endswith("#ModifiersCalc"):
            continue
        path = urlsplit(urljoin(INDEX_URL, href)).path
        slug = unquote(path.rsplit("/", 1)[-1])
        if slug and slug not in pages:
            pages.append(slug)
    return pages


def extract_modsview(html: str) -> dict | None:
    """The JSON object literal given to `new ModsView(...)`, or None if the page has none."""
    i = html.find(_MODSVIEW)
    if i < 0:
        return None
    obj, _ = json.JSONDecoder().raw_decode(html, i + len(_MODSVIEW))
    return obj if isinstance(obj, dict) else None


def html_to_text(fragment: str) -> str:
    soup = BeautifulSoup(fragment, "html.parser")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    text = soup.get_text().replace("—", "-").replace("–", "-")
    return "\n".join(" ".join(line.split()) for line in text.split("\n") if line.strip())


def _base_tag(opt: dict, page: str) -> tuple[str, str]:
    item_class = str(opt.get("ItemClassesCode") or page)
    # Shield pages list two tags ("str_armour,str_shield"); the armour tag alone identifies them.
    tags = str(opt.get("tags") or "").split(",")[0].strip()
    variant = tags or opt.get("BaseItemName")
    return item_class, f"{item_class}:{variant}" if variant else item_class


def _weight(raw) -> tuple[float | None, str]:
    # Sampled weights are strings; untracked mods get the integer 1 (see module docstring).
    if isinstance(raw, str) and raw.strip():
        try:
            return float(raw), "sampled"
        except ValueError:
            pass
    return None, "placeholder"


def parse_page(html: str, page: str) -> PageResult:
    data = extract_modsview(html)
    if data is None:
        return PageResult(page=page, error="no ModsView data on page")
    item_class, base_tag = _base_tag(data.get("opt") or {}, page)
    gen = {str(k): str(v).lower() for k, v in (data.get("gen") or {}).items()} or _GEN_FALLBACK
    res = PageResult(page=page, item_class=item_class, base_tag=base_tag)
    for m in data.get("normal") or []:
        gtype = gen.get(str(m.get("ModGenerationTypeID")), "")
        if gtype not in ("prefix", "suffix"):
            continue
        weight, kind = _weight(m.get("DropChance"))
        try:
            level = int(m.get("Level") or 0)
        except (TypeError, ValueError):
            level = 0
        res.rows.append(WeightRow(
            page=page, item_class=item_class, base_tag=base_tag, generation_type=gtype,
            name=html_to_text(str(m.get("Name") or "")), level=level,
            families=tuple(m.get("ModFamilyList") or ()), spawn_tags=tuple(m.get("spawn_no") or ()),
            text=html_to_text(str(m.get("str") or "")), weight=weight, weight_kind=kind,
        ))
    return res


# -- fetching ------------------------------------------------------------------------------

def page_url(page: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_'\-]+", page):
        raise ValueError(f"not a poe2db page slug: {page!r}")
    return BASE_URL + page


def cache_ttl(force: bool) -> float:
    return REFRESH_TTL_S if force else CACHE_TTL_S


async def discover_pages(http: HttpClient | None = None, force: bool = False,
                         max_wait: float | None = BATCH_MAX_WAIT_S) -> list[str]:
    """max_wait: crawls pace through the poe2db budget (batch default) instead of failing."""
    http = http or default_client()
    res = await http.get(SOURCE_ID, INDEX_URL, cache_ttl=cache_ttl(force), max_wait=max_wait)
    return parse_class_index(res.text)


async def fetch_page(page: str, http: HttpClient | None = None, force: bool = False,
                     max_wait: float | None = BATCH_MAX_WAIT_S) -> PageResult:
    http = http or default_client()
    try:
        res = await http.get(SOURCE_ID, page_url(page), cache_ttl=cache_ttl(force),
                             max_wait=max_wait)
    except RateLimited as e:
        return PageResult(page=page, error=f"rate limited, retry in {e.retry_after_s:.0f}s")
    except NetworkError as e:
        return PageResult(page=page, error=f"network error: {e.kind}")
    except HttpError as e:
        return PageResult(page=page, error=f"HTTP {e.status}")
    except (CircuitOpen, httpx.HTTPError) as e:
        return PageResult(page=page, error=f"{type(e).__name__}: {e}")
    out = parse_page(res.text, page)
    out.from_cache = bool(getattr(res, "from_cache", False))
    return out


async def scrape_all(classes: list[str] | None = None, http: HttpClient | None = None,
                     force: bool = False) -> list[PageResult]:
    """Fetch and parse class pages sequentially; the poe2db limiter paces the requests.

    `classes` are page slugs as listed on /us/Modifiers (case-insensitive), None = all.
    Unknown slugs raise ValueError before any class page is fetched. force: bypass the
    7-day HTTP cache (after a game patch the cached pages hold the previous patch's weights).
    """
    http = http or default_client()
    available = await discover_pages(http, force)
    if classes:
        by_lower = {p.lower(): p for p in available}
        unknown = [c for c in classes if c.lower() not in by_lower]
        if unknown:
            raise ValueError(f"unknown poe2db class pages {unknown}; available: {', '.join(available)}")
        pages = [by_lower[c.lower()] for c in classes]
    else:
        pages = available
    results = []
    for page in pages:
        r = await fetch_page(page, http, force)
        if r.error:
            log.warning("poe2db %s: %s", page, r.error)
        results.append(r)
    return results
