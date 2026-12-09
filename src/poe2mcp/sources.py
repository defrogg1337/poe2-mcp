"""Registry of every external source and its request budget.

This table is the single place where request rates live. The MCP exposes it through the
`rate_limits` tool so the user (and calling agents) can see exactly how hard each site is hit.

Rules are (max_hits, period_seconds, lockout_seconds_if_exceeded). A request is allowed only
when every rule of the policy has room. For GGG endpoints the limiter additionally tightens
itself from the X-Rate-Limit-* response headers (never loosens below what is configured here).
The lockout is enforced by http.py when the site answers 429: non-GGG sources pause for the
policy's largest lockout (at least Retry-After; 60 s when both are absent), GGG sources for
what the headers say (Retry-After / exceeded rule).
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Policy:
    name: str
    rules: tuple[tuple[int, float, float], ...]
    note: str = ""


@dataclass(frozen=True)
class Source:
    id: str
    hosts: tuple[str, ...]
    policies: dict[str, Policy]
    default_policy: str
    adaptive_headers: bool = False      # GGG-style X-Rate-Limit-* headers
    enabled: bool = True
    terms: str = ""
    cache_ttl_s: float | None = None    # default response cache TTL; None = do not cache
    extra: dict[str, str] = field(default_factory=dict)


def _p(name: str, *rules: tuple[int, float, float], note: str = "") -> Policy:
    return Policy(name=name, rules=tuple(rules), note=note)


SOURCES: dict[str, Source] = {
    # --- GGG trade site (undocumented API; personal low-volume use only) -------------------
    "trade": Source(
        id="trade",
        hosts=("www.pathofexile.com",),
        policies={
            # User decision 2026-12-08: 5 requests / 10 s for search. Observed server rules
            # (2026-12-08): 5:10:60, 15:60:300, 30:300:1800, 600:21600:3600 — we mirror them.
            "trade-search": _p("trade-search", (5, 10, 60), (15, 60, 300), (30, 300, 1800),
                               (600, 21600, 3600), note="POST /api/trade2/search"),
            # Observed 2026-12-08: fetch 12:4:10,16:12:300,50:300:300,1000:21600:1800. Our short
            # windows are stricter; the 300 s and 6 h windows are mirrored so a fresh
            # ratelimit.db does not depend on headers to learn them.
            "trade-fetch": _p("trade-fetch", (5, 10, 60), (15, 60, 300), (50, 300, 300),
                              (1000, 21600, 1800),
                              note="GET /api/trade2/fetch (<=10 ids per call)"),
            # Observed 2026-12-08: exchange 5:15:60,10:90:300,30:300:1800 (mirrored below).
            "trade-exchange": _p("trade-exchange", (5, 15, 60), (10, 90, 300), (30, 300, 1800),
                                 note="POST /api/trade2/exchange"),
            "trade-data": _p("trade-data", (1, 2, 0), note="GET /api/trade2/data/* (cached 4h)"),
        },
        default_policy="trade-data",
        adaptive_headers=True,
        terms="Undocumented GGG endpoints. Only on explicit user request; no polling/sniping/automation.",
        cache_ttl_s=300,
    ),
    "ggg-api": Source(
        id="ggg-api",
        hosts=("api.pathofexile.com", "web.poecdn.com"),
        policies={"default": _p("default", (1, 5, 60), note="official API; adapts to headers")},
        default_policy="default",
        adaptive_headers=True,
        terms="Official API. New OAuth apps not accepted (2026-12). currency-exchange is public.",
        cache_ttl_s=600,
    ),
    "ggg-site": Source(
        id="ggg-site",
        hosts=("www.pathofexile.com",),
        policies={
            "character-window": _p("character-window", (1, 5, 60),
                                   note="legacy /character-window/* with POESESSID"),
            "forum": _p("forum", (1, 3, 0), note="patch notes forum pages"),
        },
        default_policy="forum",
        adaptive_headers=True,
        terms="Session cookie stays local. Forum scraped politely for patch notes.",
        cache_ttl_s=3600,
    ),
    "poe2site": Source(
        id="poe2site",
        hosts=("pathofexile2.com", "www.pathofexile2.com"),
        policies={"forum": _p("forum", (1, 3, 0), note="patch notes pages")},
        default_policy="forum",
        adaptive_headers=True,
        terms="official PoE2 site (patch notes)",
        cache_ttl_s=3600,
    ),
    # --- Community data -------------------------------------------------------------------
    "poe-ninja": Source(
        id="poe-ninja",
        hosts=("poe.ninja",),
        policies={"default": _p("default", (1, 2, 0), (20, 60, 0))},
        default_policy="default",
        terms="Only economy endpoints are public. Cache aggressively (15-30 min).",
        cache_ttl_s=1200,
    ),
    "poe2db": Source(
        id="poe2db",
        hosts=("poe2db.tw",),
        policies={"default": _p("default", (1, 3, 0), (15, 60, 0))},
        default_policy="default",
        terms="CC BY-NC-SA 3.0. Personal/non-commercial use, attribution. Gap-filling only.",
        cache_ttl_s=86400,
    ),
    "poe2wiki": Source(
        id="poe2wiki",
        hosts=("www.poe2wiki.net",),
        policies={"default": _p("default", (1, 3, 300), (15, 60, 300))},
        default_policy="default",
        terms="MediaWiki api.php with non-browser UA (Anubis blocks browser UAs). 429 => 5 min pause.",
        cache_ttl_s=86400,
    ),
    "github": Source(
        id="github",
        hosts=("raw.githubusercontent.com", "github.com", "api.github.com",
               "repoe-fork.github.io", "codeload.github.com", "objects.githubusercontent.com"),
        policies={"default": _p("default", (2, 1, 0), (50, 60, 0))},
        default_policy="default",
        terms="RePoE (data belongs to GGG), PoB-PoE2 (MIT), GGG skilltree export.",
        cache_ttl_s=3600,
    ),
    "craftofexile": Source(
        id="craftofexile",
        hosts=("www.craftofexile.com", "craftofexile.com"),
        policies={"default": _p("default", (1, 10, 0), (5, 60, 0))},
        default_policy="default",
        terms="One data file per patch (json/poe2/main/poec_data.json). Weights are trade-derived "
              "estimates (site says biased). Personal use.",
        cache_ttl_s=7 * 86400,
    ),
    "pobb": Source(
        id="pobb",
        hosts=("pobb.in", "maxroll.gg", "pastebin.com", "rentry.co"),
        policies={"default": _p("default", (1, 2, 0))},
        default_policy="default",
        terms="Build-code share sites; fetch only codes the user gave us.",
        cache_ttl_s=86400,
    ),
    # --- Build-guide sites: checked 2026-12-08 for guide_import, all refuse automated access,
    # so they are registered DISABLED (http.py refuses them). guide_import reads pages the player
    # saved/copied in a browser instead; see poe2mcp/guides/sites.py.
    "mobalytics": Source(
        id="mobalytics",
        hosts=("mobalytics.gg",),
        policies={"default": _p("default", (1, 5, 0), (10, 300, 0), note="build guide pages")},
        default_policy="default",
        enabled=False,
        terms="ToS (Gamers Net, 2026-07-23) forbid access/download by any tool other than a web "
              "browser. Disabled: the player saves the page or pastes its text/PoB code.",
    ),
    "maxroll-guides": Source(
        id="maxroll-guides",
        hosts=("maxroll.gg",),
        policies={"default": _p("default", (1, 5, 0), (10, 300, 0), note="build guide pages")},
        default_policy="default",
        enabled=False,
        terms="robots.txt (Ziff Davis) prohibits automated retrieval incl. RAG; /poe2/planner/ "
              "disallowed. Disabled: the player pastes the planner's PoB export.",
    ),
    "ninja-builds": Source(
        id="ninja-builds",
        hosts=("poe.ninja",),
        policies={"default": _p("default", (1, 5, 0), (10, 300, 0), note="builds/character pages")},
        default_policy="default",
        enabled=False,
        terms="poe.ninja docs/api: builds, character and Path of Building endpoints are internal, "
              "not for third-party use. Disabled: the player copies the PoB code from the page.",
    ),
    "reddit": Source(
        id="reddit",
        hosts=("www.reddit.com", "old.reddit.com"),
        policies={"default": _p("default", (1, 2, 60))},
        default_policy="default",
        enabled=False,
        terms="Reddit blocks automated clients (403) — disabled. Import user-exported JSON instead.",
    ),
}


def source_for_host(host: str) -> Source | None:
    for s in SOURCES.values():
        if host in s.hosts:
            return s
    return None
