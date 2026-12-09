"""trade2 client: reference data, search, fetch, bulk exchange — all through poe2mcp.http.

Budget awareness is part of the API: every network call goes through the "trade" source
limiter (policies trade-data/search/fetch/exchange, tightened from X-Rate-Limit-* headers), and
``estimate_cost`` / ``budget`` let callers see the price of a request before and after making it.
Nothing here loops or polls; each function sends a bounded number of requests.

Session cookie (A04): search, fetch and exchange answer 200 without any cookie (checked
2026-12-08), so the POESESSID is NOT sent by default — only on one retry after the site answered
401/403, as a header (never logged), on uncached requests (cache_ttl=None).

League (A29): the league is a URL path segment of a POST that may carry that cookie, so it is
validated against data/leagues and quoted with no safe characters ("../" cannot leave
/api/trade2/search/poe2/).
"""

from __future__ import annotations

import importlib
import math
import re
import time
from dataclasses import dataclass
from typing import Literal, get_args
from urllib.parse import quote

import httpx

from poe2mcp import config
from poe2mcp.http import CircuitOpen, HttpError, HttpResult, SourceDisabled, client
from poe2mcp.ratelimit import get_limiter
from poe2mcp.trade.categories import resolve_category
from poe2mcp.trade.stats import StatIndex, game_translations

SOURCE = "trade"
BASE = "https://www.pathofexile.com"
API = f"{BASE}/api/trade2"
DATA_TTL_S = 4 * 3600
FETCH_BATCH = 10
POLICIES = ("trade-search", "trade-fetch", "trade-exchange", "trade-data")
# Listing status filter; a Literal so MCP tool schemas show the allowed values as an enum.
Status = Literal["online", "onlineleague", "available", "securable", "any"]
STATUSES = get_args(Status)
# What a buyer means -> status option. On trade2 "securable" = Instant Buyout only (merchant
# tab, no whisper, seller may be offline); "available" = Instant Buyout and In Person (online);
# "online" = In Person, seller online (whisper and trade).
Buyout = Literal["instant", "any", "online"]
BUYOUT_STATUS = {"instant": "securable", "any": "available", "online": "online"}
# Permanent leagues are listed after the seasonal ones; used to pick a sensible default.
_PERMANENT = ("Standard", "Hardcore")
# League names are words, spaces and a little punctuation ("HC SSF Conquerors of Wraeclast").
_LEAGUE_RE = re.compile(r"^[\w][\w '()\-]{0,63}$")
_NET_ERRORS = (HttpError, CircuitOpen, SourceDisabled, httpx.HTTPError, OSError)


class TradeError(RuntimeError):
    def __init__(self, status: int, message: str, hint: str | None = None):
        super().__init__(f"trade2 HTTP {status}: {message}")
        self.status = status
        self.message = message
        self.hint = hint


# -- reference data ---------------------------------------------------------------------------
async def get_data(name: str) -> dict:
    """GET /api/trade2/data/{leagues|stats|items|static|filters}, cached 4 h (no auth needed)."""
    res = await client().get(SOURCE, f"{API}/data/{name}", policy="trade-data",
                             cache_ttl=DATA_TTL_S, raise_for_status=False)
    return _json_or_raise(res)


async def leagues() -> list[dict]:
    data = await get_data("leagues")
    return [lg for lg in data.get("result", []) if lg.get("realm", config.REALM) == config.REALM]


def pick_default_league(items: list[dict]) -> str:
    """First softcore seasonal league from data/leagues, else Standard. Never hardcoded: the list
    changes every league launch (1.0 "Conquerors of Wraeclast" from 2026-12-11)."""
    for lg in items:
        lid = lg["id"]
        if lid in _PERMANENT or lid.startswith(("HC ", "SSF ", "Hardcore", "Solo")) or "Ruthless" in lid:
            continue
        return lid
    return "Standard"


async def default_league() -> str:
    return pick_default_league(await leagues())


async def resolve_league(league: str | None) -> str:
    """The league to search: the default when None, else the caller's value checked against
    data/leagues (case-insensitive, canonical id returned). Raises ValueError before any search
    for unknown names or anything that is not a plain name (A29: "../../my-account" would
    otherwise become a different URL path). When data/leagues cannot be read, a plain name is
    accepted as is."""
    if league is None or not league.strip():
        return await default_league()
    name = league.strip()
    if not _LEAGUE_RE.fullmatch(name):
        raise ValueError(f"invalid league {league!r}: use a league id from trade_leagues")
    try:
        ids = [lg["id"] for lg in await leagues()]
    except (TradeError, *_NET_ERRORS):
        return name
    for lid in ids:
        if lid.lower() == name.lower():
            return lid
    raise ValueError(f"unknown league {league!r}; trade leagues: {', '.join(ids)}")


async def category_option(value: str) -> str:
    """Category id for what the caller typed ("ring" -> "accessory.ring"), checked against
    data/filters (cached; the built-in list when unreachable). ValueError before any search."""
    try:
        data = await get_data("filters")
        opts = {o["id"]: o.get("text", "")
                for g in data.get("result", []) if g.get("id") == "type_filters"
                for f in g.get("filters", []) if f.get("id") == "category"
                for o in (f.get("option") or {}).get("options", []) if o.get("id")}
    except (TradeError, ValueError, *_NET_ERRORS):
        opts = {}
    return resolve_category(value, opts or None)


_INDEX: tuple[float, StatIndex] | None = None


async def stat_index() -> StatIndex:
    """StatIndex over data/stats (+ game.db wordings when installed), rebuilt at most every
    4 h (the HTTP layer caches the body)."""
    global _INDEX
    if _INDEX is None or time.monotonic() - _INDEX[0] > DATA_TTL_S:
        _INDEX = (time.monotonic(), StatIndex(await get_data("stats"),
                                              game_translations(config.GAME_DB)))
    return _INDEX[1]


# data/items groups whose bases never roll as magic items: their names (gems like "Ferocity",
# "Shock", "Lightning Rod") also appear in magic affix names (CR4-1).
_NOT_MAGIC_GROUPS = ("gem", "currency")


async def base_types() -> list[str]:
    """Base names that can carry magic affixes (the magic-base fallback of parse_item)."""
    data = await get_data("items")
    return [e["type"] for g in data.get("result", []) if g.get("id") not in _NOT_MAGIC_GROUPS
            for e in g.get("entries", []) if e.get("type")]


async def base_group(type_: str) -> str | None:
    """data/items group of a base type ("Gemini Bow" -> "weapon", "Vile Robe" -> "armour")."""
    data = await get_data("items")
    low = type_.strip().lower()
    for g in data.get("result", []):
        if any((e.get("type") or "").lower() == low for e in g.get("entries", [])):
            return g.get("id")
    return None


async def currency_ids() -> dict[str, str]:
    """Exchange ids from data/static: id -> display text (e.g. "divine" -> "Divine Orb")."""
    data = await get_data("static")
    return {e["id"]: e.get("text", "") for g in data.get("result", []) for e in g.get("entries", [])
            if e.get("id") and e["id"] != "sep"}


async def price_currency(value: str) -> str:
    """Validate a listing-price currency against data/static's "Currency" group (cached) and
    return its id; accepts the id or the display name ("divine" / "Divine Orb"). Unknown values
    raise ValueError naming the valid ids — before a search is spent on a filter the site would
    silently ignore or reject (R2-A: currency="zzz" cost one search)."""
    data = await get_data("static")
    group = next((g for g in data.get("result", []) if g.get("id") == "Currency"), {})
    ids = {e["id"]: e.get("text", "") for e in group.get("entries", []) if e.get("id")}
    v = value.strip()
    for k, text in ids.items():
        if v.lower() in (k.lower(), text.lower()):
            return k
    raise ValueError(f"unknown price currency {value!r}; valid: {', '.join(ids)} "
                     "(or '' for exalted-equivalent across currencies)")


# -- search / fetch / exchange ----------------------------------------------------------------
@dataclass
class SearchResult:
    id: str
    result: list[str]
    total: int
    inexact: bool
    league: str

    @property
    def url(self) -> str:
        return search_url(self.league, self.id)


def _segment(value: str) -> str:
    """A URL path segment: '/' is quoted too, and dot segments never reach the URL."""
    if value.strip(".") == "" or "/" in value or "\\" in value:
        raise ValueError(f"invalid path segment {value!r}")
    return quote(value, safe="")


def search_url(league: str, query_id: str) -> str:
    return f"{BASE}/trade2/search/{config.REALM}/{_segment(league)}/{quote(query_id, safe='')}"


def exchange_url(league: str, query_id: str) -> str:
    return f"{BASE}/trade2/exchange/{config.REALM}/{_segment(league)}/{quote(query_id, safe='')}"


def has_session() -> bool:
    """A POESESSID is stored (the value itself never leaves this module)."""
    return _poesessid() is not None


async def _send(method: str, url: str, policy: str, auth: bool = False, **kw) -> HttpResult:
    """One uncached trade request without the session cookie; repeated once with it only when
    the site refuses anonymous access (401/403, 400 "logging in") and a session is stored (A04).
    auth=True sends the cookie at once, for queries known to need it (weighted-sum groups)."""
    send = client().post if method == "POST" else client().get
    first = _auth_headers() if auth else None
    res = await send(SOURCE, url, policy=policy, cache_ttl=None, raise_for_status=False,
                     **({"headers": first} if first else {}), **kw)
    if first:
        return res
    # 400 "Query is too complex ... Logging in will increase this limit" (seen 2026-12-08 for a
    # weighted-sum group) is the other case where the session is what the site asks for.
    if res.status in (401, 403) or (res.status == 400 and "logging in" in res.text.lower()):
        auth = _auth_headers()
        if auth:
            res = await send(SOURCE, url, policy=policy, headers=auth, cache_ttl=None,
                             raise_for_status=False, **kw)
    return res


async def search(query: dict, league: str, auth: bool = False) -> SearchResult:
    """POST /api/trade2/search/poe2/{league}. One trade-search request; returns up to 100 ids.
    auth: send the session cookie at once (weighted-sum groups: anonymous searches get 400)."""
    res = await _send("POST", f"{API}/search/{config.REALM}/{_segment(league)}", "trade-search",
                      auth=auth, json=query)
    data = _json_or_raise(res, league=league)
    return SearchResult(data.get("id", ""), list(data.get("result") or []), int(data.get("total") or 0),
                        bool(data.get("inexact")), league)


async def fetch(ids: list[str], query_id: str) -> list[dict]:
    """GET /api/trade2/fetch/{ids} in batches of 10 (one trade-fetch request per batch)."""
    out: list[dict] = []
    for i in range(0, len(ids), FETCH_BATCH):
        batch = ",".join(quote(x, safe="") for x in ids[i:i + FETCH_BATCH])
        res = await _send("GET", f"{API}/fetch/{batch}", "trade-fetch",
                          params={"query": query_id, "realm": config.REALM})
        out.extend(r for r in (_json_or_raise(res).get("result") or []) if r)
    return out


async def exchange(have: list[str], want: list[str], league: str, status: str = "online",
                   minimum: int = 1) -> dict:
    """POST /api/trade2/exchange/poe2/{league} (bulk currency exchange), one request.

    Result: {"id", "total", "offers": [{"have": {...}, "want": {...}, "account", "online"}]},
    where each offer means: the seller gives ``want.amount`` of what we want (stock
    ``want.stock``) for ``have.amount`` of what we pay.
    """
    body = {"engine": "new",
            "query": {"status": {"option": status}, "have": have, "want": want, "minimum": minimum},
            "sort": {"have": "asc"}}
    res = await _send("POST", f"{API}/exchange/{config.REALM}/{_segment(league)}", "trade-exchange",
                      json=body)
    data = _json_or_raise(res, league=league)
    raw = data.get("result") or {}
    listings = raw.values() if isinstance(raw, dict) else raw
    offers = []
    for lst in listings:
        listing = (lst or {}).get("listing") or {}
        acc = listing.get("account") or {}
        for off in listing.get("offers") or []:
            offers.append({"have": off.get("exchange") or {}, "want": off.get("item") or {},
                           "account": acc.get("name"), "online": bool(acc.get("online")),
                           "indexed": listing.get("indexed")})
    return {"id": data.get("id", ""), "total": int(data.get("total") or 0), "offers": offers,
            "url": exchange_url(league, data.get("id", ""))}


# -- budget ------------------------------------------------------------------------------------
def request_counts() -> dict[str, int]:
    return {p: get_limiter(SOURCE, p).total_requests for p in POLICIES}


def budget(before: dict[str, int] | None = None) -> dict:
    """Requests spent since ``before`` (from request_counts()) and what is left per policy.

    Machine-wide state (shared with other processes on this IP). ``left``/``window_s`` is the
    tightest window right now; ``windows`` lists every rule as "used/max per window_s", with
    the lockout the site imposes when that rule is exceeded — the 30-per-300 s search rule
    (30 min lockout) is the one a session actually runs into, not the 5-per-10 s one.
    """
    out: dict = {"policies": {}}
    for p in POLICIES:
        st = get_limiter(SOURCE, p).status()
        tight = None
        windows = []
        for r in st["rules"]:
            left = r["max"] - r["used"]
            windows.append({"window_s": _num(r["period_s"]), "used": r["used"], "max": r["max"],
                            "lockout_s": _num(r["lockout_s"])})
            if tight is None or left < tight[0]:
                tight = (left, _num(r["period_s"]))
        entry: dict = {"left": tight[0], "window_s": tight[1]} if tight else {}
        if len(windows) > 1:
            entry["windows"] = windows
        if st["blocked_for_s"]:
            entry["blocked_for_s"] = st["blocked_for_s"]
        out["policies"][p] = entry
    if before is not None:
        now_counts = request_counts()
        out["spent"] = {p: now_counts[p] - before.get(p, 0) for p in POLICIES
                        if now_counts[p] - before.get(p, 0)}
        out["spent_total"] = sum(out["spent"].values())
    return out


def budget_line(before: dict[str, int] | None = None) -> str:
    """One-line form of budget(): what this call spent, then every window of the policies it
    used (trade-search when it used none) as used/max@window!lockout, e.g.
    "spent search 1, fetch 1 | search 4/5@10s!1m 6/15@1m!5m 9/30@5m!30m 40/600@6h!1h; fetch
    1/12@4s!10s ..." (!30m = locked out 30 min if that window is exceeded). budget() keeps the
    full structured form (verbose=True)."""
    full = budget(before)
    spent = full.get("spent") or {}
    shown = [p for p in POLICIES if p in spent] or ["trade-search"]
    parts = []
    for p in shown:
        st = get_limiter(SOURCE, p).status()
        wins = " ".join(f"{r['used']}/{r['max']}@{_dur(r['period_s'])}"
                        + (f"!{_dur(r['lockout_s'])}" if r["lockout_s"] else "")
                        for r in st["rules"])
        if st["blocked_for_s"]:
            wins += f" BLOCKED {st['blocked_for_s']}s"
        parts.append(f"{p.removeprefix('trade-')} {wins}")
    head = ("spent " + ", ".join(f"{p.removeprefix('trade-')} {n}" for p, n in spent.items())
            if spent else "spent 0")
    return f"{head} | " + "; ".join(parts)


def _simulate_wait(policy: str, n: int) -> float:
    """Seconds the limiter would make ``n`` back-to-back requests of ``policy`` wait right now."""
    lim = get_limiter(SOURCE, policy)
    lim.status()            # reload machine-wide hits from the shared store
    # The shared limiter stamps hits with wall-clock time, the in-memory one with monotonic
    # time; compare against the limiter's own clock or every hit looks live (or expired).
    now = lim._clock()
    rules = [(r.max_hits, r.period, sorted(r.hits)) for r in lim.rules]
    t = max(now, lim.blocked_until)
    for _ in range(n):
        while True:
            wait = 0.0
            for max_hits, period, hits in rules:
                live = [h for h in hits if h > t - period]
                if len(live) >= max_hits:
                    wait = max(wait, live[0] + period - t + 0.15)
            if wait <= 0:
                break
            t += wait
        for _, _, hits in rules:
            hits.append(t)
    return round(t - now, 1)


def estimate_cost(n_items: int) -> dict:
    """Cost of one search that shows ``n_items`` listings: 1 search + ceil(n/10) fetches.

    est_wait_s is how long the rate limiter would hold these requests given the current window
    state (0 when there is room); network time is extra (~0.5-1 s per request).
    """
    n_fetch = math.ceil(max(0, n_items) / FETCH_BATCH)
    wait = _simulate_wait("trade-search", 1) + (_simulate_wait("trade-fetch", n_fetch) if n_fetch else 0)
    return {"requests": {"trade-search": 1, "trade-fetch": n_fetch}, "requests_total": 1 + n_fetch,
            "est_wait_s": round(wait, 1)}


# -- helpers -----------------------------------------------------------------------------------
def _num(v: float):
    return int(v) if float(v).is_integer() else v


def _dur(seconds: float) -> str:
    s = int(seconds)
    if s and s % 3600 == 0:
        return f"{s // 3600}h"
    if s and s % 60 == 0:
        return f"{s // 60}m"
    return f"{_num(seconds)}s"


def _auth_headers() -> dict[str, str] | None:
    sid = _poesessid()
    return {"Cookie": f"POESESSID={sid}"} if sid else None


def _poesessid() -> str | None:
    """Session id from poe2mcp.account (owned by the account subsystem); None if unavailable."""
    try:
        session = importlib.import_module("poe2mcp.account.session")
    except ImportError:
        return None
    getter = getattr(session, "get_poesessid", None)
    try:
        return getter() if getter else None
    except Exception:  # noqa: BLE001 — a broken keyring must not break public trade calls
        return None


def _json_or_raise(res: HttpResult, league: str | None = None) -> dict:
    if res.status < 400:
        return res.json()
    message = res.text[:300]
    try:
        err = res.json().get("error") or {}
        message = err.get("message") or message
    except ValueError:
        pass
    hint = None
    low = message.lower()
    if res.status == 400 and "logging in" in low:
        hint = ("Too many/complex filters for an anonymous search (weight groups count heavily): "
                "use fewer filters or a count group, or log in (account login via the CLI).")
    elif res.status == 400 and "category" in low:
        hint = ("Unknown item category: use an id such as accessory.ring / armour.chest / "
                "weapon.bow (trade_search maps 'ring', 'Body Armour', 'Rings').")
    elif res.status == 400 and ("stat" in low or "filter" in low):
        hint = "A filter was rejected: check stat ids, group types and min/max values."
    elif res.status == 400 and league and ("league" in low or "invalid query" in low):
        hint = (f"League {league!r} may not be open for trade (seasonal leagues that ended still "
                "appear in data/leagues). Try league='Standard' or another id from trade_leagues.")
    elif res.status in (401, 403):
        hint = "Trade site refused the request; it may require a logged-in session (POESESSID)."
    elif res.status == 429:
        hint = "Rate limited by the trade site; wait before searching again."
    raise TradeError(res.status, message, hint)
