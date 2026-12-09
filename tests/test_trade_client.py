"""trade2 client and MCP tools against recorded responses (respx; no network).

Fixtures in tests/fixtures/trade/: data_*.json are verbatim trade2 data endpoint responses
(2026-12-08); search/fetch/exchange are real responses from the Standard league with seller
account and character names replaced, exchange trimmed to 5 listings.
"""

import json
from pathlib import Path

import httpx
import pytest

from poe2mcp import http, ratelimit, server
from poe2mcp.ratelimit import Limiter
from poe2mcp.sources import SOURCES, Policy
from poe2mcp.tools import items as items_tools
from poe2mcp.tools import trade as trade_tools
from poe2mcp.items import parse_item_text
from poe2mcp.trade import client as tc
from poe2mcp.trade.listings import item_text_from_trade

FX = Path(__file__).parent / "fixtures"
API = "https://www.pathofexile.com/api/trade2"
SEARCH_HEADERS = {"x-rate-limit-policy": "trade-search-request-limit", "x-rate-limit-rules": "Ip",
                  "x-rate-limit-ip": "5:10:60,15:60:300,30:300:1800,600:21600:3600",
                  "x-rate-limit-ip-state": "3:10:0,3:60:0,3:300:0,3:21600:0"}


def _fx(name):
    return json.loads((FX / "trade" / name).read_text(encoding="utf-8"))


def _fx_item(name):
    return (FX / "items" / name).read_text(encoding="utf-8")


class _Collector:
    """Stands in for the MCP server: keeps the raw tool functions so tests get plain dicts."""

    def __init__(self):
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


@pytest.fixture
def env(monkeypatch, respx_mock):
    monkeypatch.setattr(http, "_CLIENT", http.HttpClient(use_cache=False))
    # Fresh, permissive limiters: tests check accounting, not sleeping.
    monkeypatch.setattr(ratelimit, "_LIMITERS", {
        ("trade", p): Limiter("trade", Policy(p, ((1000, 60, 0),))) for p in tc.POLICIES})
    monkeypatch.setattr(tc, "_INDEX", None)
    monkeypatch.setattr(tc, "_poesessid", lambda: None)
    for name in ("leagues", "stats", "items", "static", "filters"):
        respx_mock.get(f"{API}/data/{name}").mock(
            return_value=httpx.Response(200, json=_fx(f"data_{name}.json")))
    monkeypatch.setattr(trade_tools.prices_api, "convert", _fake_convert)
    monkeypatch.setattr(trade_tools.prices_api, "price_of", _fake_price_of)
    monkeypatch.setattr(trade_tools.rate_sources, "ggg_window", _no_ggg)
    return respx_mock


async def _no_ggg(league, base, quote, now=None):
    return None


# poe.ninja-like rates for price conversion: 1 divine = 400 exalted = 4 chaos.
_DIV_VALUE = {"divine": 1.0, "exalted": 1 / 400, "chaos": 0.25}
CONVERT_CALLS: list[tuple] = []


async def _fake_convert(amount, from_cur, to_cur, league=None):
    CONVERT_CALLS.append((from_cur, to_cur, league))
    if from_cur not in _DIV_VALUE:
        raise LookupError(f"no poe.ninja price for: {from_cur}")
    rate = _DIV_VALUE[from_cur] / _DIV_VALUE[to_cur]
    return {"amount": amount, "result": amount * rate, "rate": rate, "league": league}


async def _fake_price_of(name, league=None, category=None):
    """poe.ninja price_of with the same rates; only the three reference currencies are known."""
    key = {"Divine Orb": "divine", "Exalted Orb": "exalted", "Chaos Orb": "chaos"}.get(name, name)
    if key not in _DIV_VALUE:
        return None
    div = _DIV_VALUE[key]
    return {"name": name, "divine": div, "exalted": div * 400, "chaos": div * 4,
            "match": "exact", "league": league, "fetched_at": "2026-12-08T10:00:00Z"}


def _listing(template, i, **listing_kw):
    """Copy of a recorded fetch entry with its own id and seller (one seller per listing, so
    the duplicate-seller rule does not merge them)."""
    listing = dict(template["listing"], account={"name": f"Seller#{i}", "online": None},
                   **listing_kw)
    return dict(template, id=i, listing=listing)


def _fetch_side_effect(request):
    template = _fx("fetch_securable.json")["result"][0]
    ids = request.url.path.rsplit("/", 1)[1].split(",")
    assert request.url.params["realm"] == "poe2" and request.url.params["query"] == "Q1"
    return httpx.Response(200, json={"result": [_listing(template, i) for i in ids]})


@pytest.fixture
def tools(env):
    c = _Collector()
    trade_tools.register(c)
    items_tools.register(c)
    return c.tools


def test_pick_default_league_skips_permanent_and_hardcore():
    items = _fx("data_leagues.json")["result"]
    assert tc.pick_default_league(items) == "Forbidden Rites"
    assert tc.pick_default_league([{"id": "Standard"}, {"id": "Hardcore"}]) == "Standard"
    assert tc.pick_default_league([{"id": "HC Conquerors of Wraeclast"},
                                   {"id": "Conquerors of Wraeclast"}]) == "Conquerors of Wraeclast"


async def test_fetch_batches_of_ten(env):
    route = env.get(url__startswith=f"{API}/fetch/").mock(side_effect=_fetch_side_effect)
    ids = [f"id{i}" for i in range(25)]
    out = await tc.fetch(ids, "Q1")
    assert [r["id"] for r in out] == ids
    assert route.call_count == 3
    assert tc.budget()["policies"]["trade-fetch"]["left"] == 997


async def test_search_posts_body_to_league_url_and_adapts_to_headers(env):
    route = env.post(f"{API}/search/poe2/Standard").mock(
        return_value=httpx.Response(200, json=_fx("search_standard.json"), headers=SEARCH_HEADERS))
    before = tc.request_counts()
    body = {"query": {"status": {"option": "online"}}, "sort": {"price": "asc"}}
    sr = await tc.search(body, "Standard")
    assert json.loads(route.calls.last.request.content) == body
    assert "cookie" not in route.calls.last.request.headers
    assert sr.total == 10000 and len(sr.result) == 100 and sr.inexact
    assert sr.url == f"https://www.pathofexile.com/trade2/search/poe2/Standard/{sr.id}"
    b = tc.budget(before)
    assert b["spent"] == {"trade-search": 1}
    s = b["policies"]["trade-search"]
    assert (s["left"], s["window_s"]) == (2, 10)                       # server said 3/5 used
    # every window is reported, incl. the 30 / 300 s rule with its 30 min lockout
    assert {"window_s": 300, "used": 3, "max": 30, "lockout_s": 1800} in s["windows"]


async def test_league_with_space_is_url_encoded_and_400_gives_hint(env):
    env.post(f"{API}/search/poe2/Forbidden%20Rites").mock(
        return_value=httpx.Response(400, json={"error": {"code": 2, "message": "Invalid query"}}))
    with pytest.raises(tc.TradeError) as e:
        await tc.search({"query": {}}, "Forbidden Rites")
    assert e.value.status == 400 and e.value.message == "Invalid query"
    assert "Standard" in e.value.hint


async def test_session_cookie_only_after_the_site_refuses(env, monkeypatch):
    """A04: a stored POESESSID is not sent on search/fetch/exchange (they answer 200 without
    it); only one retry after 401/403 carries it."""
    monkeypatch.setattr(tc, "_poesessid", lambda: "0123456789abcdef0123456789abcdef")
    route = env.post(f"{API}/search/poe2/Standard").mock(
        return_value=httpx.Response(200, json=_fx("search_standard.json")))
    await tc.search({"query": {}}, "Standard")
    assert route.call_count == 1 and "cookie" not in route.calls.last.request.headers
    fetch = env.get(url__startswith=f"{API}/fetch/").mock(side_effect=_fetch_side_effect)
    await tc.fetch(["a1"], "Q1")
    assert "cookie" not in fetch.calls.last.request.headers
    ex = env.post(f"{API}/exchange/poe2/Standard").mock(
        return_value=httpx.Response(200, json=_fx("exchange_standard.json")))
    await tc.exchange(["exalted"], ["divine"], "Standard")
    assert "cookie" not in ex.calls.last.request.headers
    route.mock(side_effect=[httpx.Response(403, json={"error": {"message": "Forbidden"}}),
                            httpx.Response(200, json=_fx("search_standard.json"))])
    await tc.search({"query": {}}, "Standard")
    first, second = route.calls[-2].request, route.calls[-1].request
    assert "cookie" not in first.headers
    assert second.headers["cookie"] == "POESESSID=0123456789abcdef0123456789abcdef"
    too_complex = {"error": {"code": 2, "message": "Query is too complex. Please reduce the amount "
                                                   "of filters used.\nLogging in will increase this limit."}}
    route.mock(side_effect=[httpx.Response(400, json=too_complex),
                            httpx.Response(200, json=_fx("search_standard.json"))])
    await tc.search({"query": {}}, "Standard")
    assert "cookie" in route.calls[-1].request.headers and "cookie" not in route.calls[-2].request.headers
    # without a stored session the 403 is reported, no retry
    monkeypatch.setattr(tc, "_poesessid", lambda: None)
    route.mock(return_value=httpx.Response(403, json={"error": {"message": "Forbidden"}}))
    n = route.call_count
    with pytest.raises(tc.TradeError):
        await tc.search({"query": {}}, "Standard")
    assert route.call_count == n + 1


async def test_league_is_validated_and_cannot_change_the_path(tools, env):
    """A29: league '../../../../my-account/x' used to reach another www.pathofexile.com path
    with the session cookie; it is rejected before any request, and '/' is always quoted."""
    search = _search_route(env, headers={})
    for bad in ("../../../../my-account/x?y=1#", "..", "Standard/../../x", "Nope League"):
        out = await tools["trade_search"](stats=[{"stat": "maximum Life"}], league=bad)
        assert "league" in out["error"] and search.call_count == 0
    out = await tools["trade_exchange_rate"]("divine", "exalted", league="../x")
    assert "invalid league" in out["error"]
    assert await tc.resolve_league("standard") == "Standard"
    with pytest.raises(ValueError):
        tc._segment("..")
    with pytest.raises(ValueError):
        tc.search_url("a/b", "Q")
    assert tc.search_url("Forbidden Rites", "Q") == (
        "https://www.pathofexile.com/trade2/search/poe2/Forbidden%20Rites/Q")


async def test_category_mapped_locally_and_typos_cost_no_search(tools, env):
    """A28/A11-4: category='ring' spent a search on HTTP 400 and the hint blamed the league."""
    search = _search_route(env, headers={})
    for given in ("ring", "Rings", "accessory.ring", "Ring"):
        await tools["trade_search"](category=given, league="Standard", limit=0)
        sent = json.loads(search.calls.last.request.content)["query"]
        assert sent["filters"]["type_filters"]["filters"]["category"] == {"option": "accessory.ring"}
    for given, cat in (("chest", "armour.chest"), ("Body Armour", "armour.chest"),
                       ("two hand sword", "weapon.twosword"), ("soul core", "currency.soulcore")):
        assert await tc.category_option(given) == cat
    n = search.call_count
    out = await tools["trade_search"](category="rnig", league="Standard")
    assert "unknown category 'rnig'" in out["error"] and "accessory.ring" in out["error"]
    assert search.call_count == n
    env.post(f"{API}/search/poe2/Standard").mock(
        return_value=httpx.Response(400, json={"error": {"code": 2, "message": "Unknown category"}}))
    with pytest.raises(tc.TradeError) as e:
        await tc.search({"query": {}}, "Standard")
    assert "category" in e.value.hint and "League" not in e.value.hint


def test_poesessid_absent_module_is_none(monkeypatch):
    def boom(name):
        raise ImportError(name)
    monkeypatch.setattr(tc.importlib, "import_module", boom)
    assert tc._poesessid() is None


async def test_exchange_parses_offers(env):
    route = env.post(f"{API}/exchange/poe2/Standard").mock(
        return_value=httpx.Response(200, json=_fx("exchange_standard.json")))
    res = await tc.exchange(["exalted"], ["divine"], "Standard", status="any")
    sent = json.loads(route.calls.last.request.content)
    assert sent["query"]["have"] == ["exalted"] and sent["engine"] == "new"
    assert sent["query"]["status"] == {"option": "any"}
    assert res["total"] == 391 and len(res["offers"]) == 5
    off = res["offers"][0]
    assert off["have"]["currency"] == "exalted" and off["want"]["currency"] == "divine"


def test_estimate_cost_counts_batches_and_waits(monkeypatch):
    monkeypatch.setattr(ratelimit, "_LIMITERS", {
        ("trade", p): Limiter("trade", SOURCES["trade"].policies[p]) for p in tc.POLICIES})
    est = tc.estimate_cost(25)
    assert est["requests"] == {"trade-search": 1, "trade-fetch": 3}
    assert est["est_wait_s"] == 0
    for _ in range(5):
        ratelimit.get_limiter("trade", "trade-search").rules[0].hits.append(
            __import__("time").monotonic())
    assert tc.estimate_cost(10)["est_wait_s"] > 9        # 6th search within 10 s must wait


def _search_route(env, totals=None, body=None, headers=SEARCH_HEADERS):
    """Mock /search; with ``totals`` each call answers the next total (relaxation ladder).
    headers={} for tests with many searches: the recorded rate-limit state would make the
    limiter wait out the 5-per-10 s window."""
    base = body or _fx("search_standard.json")
    seq = iter(totals or [])

    def answer(request):
        total = next(seq, None)
        data = dict(base, id="Q1")
        if total is not None:
            data.update(total=total, result=base["result"][:total])
        return httpx.Response(200, json=data, headers=headers)
    return env.post(f"{API}/search/poe2/Standard").mock(side_effect=answer)


async def test_tool_trade_search_from_stats(tools, env):
    search = _search_route(env)
    env.get(url__startswith=f"{API}/fetch/").mock(side_effect=_fetch_side_effect)
    out = await tools["trade_search"](stats=[{"stat": "maximum Life", "min": 80}],
                                      category="accessory.ring", max_price=5, league="Standard",
                                      limit=12, verbose=True)
    sent = json.loads(search.calls.last.request.content)
    # "maximum Life" = a life modifier (explicit), not the pseudo total that counts Strength
    assert sent["query"]["stats"][0]["filters"] == [{"id": "explicit.stat_3299347043",
                                                     "value": {"min": 80}}]
    # R4-S07: max_price is in divine and matches every currency (exalted equivalent, 1 div =
    # 400 ex in the fake rates); the old default currency='divine' hid exalted listings
    assert sent["query"]["filters"]["trade_filters"]["filters"]["price"] == {"max": 2000}
    assert out["price_filter"] == {"max": 5, "unit": "divine", "all_currencies": True}
    assert sent["sort"] == {"price": "asc"}
    assert out["total"] == 10000 and len(out["listings"]) == 12
    first = out["listings"][0]
    # merchant listings report the seller offline, yet they can be bought (CR4)
    assert first["price"] == "1 exalted" and first["instant_buyout"] and "offline" not in first
    assert first["divine"] == 0.0025 and out["rates"]["exalted_per_divine"] == 400
    assert first["mods"][0] == "+146 to Accuracy Rating (implicit)"
    assert "item_text" not in first                       # opt-in (include_item_text=True)
    assert isinstance(first["age_d"], int)
    assert out["price"]["by_currency"]["exalted"]["median"] == 1
    # trade-data: stats, filters (category), leagues (league) — every argument validated
    # locally; cached 4 h in real use (static is read only when a currency is given)
    assert out["budget"]["spent"] == {"trade-search": 1, "trade-fetch": 2, "trade-data": 3}
    assert out["url"].endswith("/Standard/Q1")
    assert out["cost_estimate"]["requests_total"] == 3


async def test_tool_trade_search_min_price_and_sort(tools, env):
    search = _search_route(env)
    await tools["trade_search"](stats=[{"stat": "#% increased Movement Speed", "min": 30}],
                                category="armour.boots", min_price=2, max_price=5,
                                sort="price_desc", league="Standard", limit=0)
    sent = json.loads(search.calls.last.request.content)
    assert sent["query"]["filters"]["trade_filters"]["filters"]["price"] == {"min": 800, "max": 2000}
    assert sent["sort"] == {"price": "desc"}
    # an explicit currency restricts listings to it; the result says what that hides
    out = await tools["trade_search"](stats=[{"stat": "#% increased Movement Speed", "min": 30}],
                                      category="armour.boots", max_price=5, currency="divine",
                                      league="Standard", limit=0)
    sent = json.loads(search.calls.last.request.content)
    assert sent["query"]["filters"]["trade_filters"]["filters"]["price"] == {"max": 5,
                                                                             "option": "divine"}
    assert out["price_filter"]["unit"] == "divine" and "hidden" in out["price_filter"]["note"]
    bad = await tools["trade_search"](category="armour.boots", sort="best", league="Standard")
    assert "sort must be" in bad["error"]


async def test_tool_trade_search_unresolved_stat_spends_no_search(tools, env):
    out = await tools["trade_search"](stats=[{"stat": "zzqx nonsense"}], league="Standard")
    assert out["unresolved"] == [{"stat": "zzqx nonsense"}]
    assert out["budget"].startswith("spent data") and "search 1" not in out["budget"]


async def test_trade_search_weapon_base_prefers_local_stats(tools, env):
    """R3-A #23: item_type 'Gemini Bow' + '#% increased Attack Speed' resolved to the global
    stat (stat_681332047) -> 0 results; weapon/armour bases now get the (Local) variants."""
    search = _search_route(env)
    out = await tools["trade_search"](
        item_type="Gemini Bow", league="Standard", limit=0,
        stats=[{"stat": "#% increased Physical Damage", "min": 155},
               {"stat": "#% increased Attack Speed", "min": 14}])
    sent = json.loads(search.calls.last.request.content)["query"]
    ids = [f["id"] for f in sent["stats"][0]["filters"]]
    assert ids[1] == "explicit.stat_210067635"                      # Attack Speed (Local)
    assert "(Local)" in out["filters"][1]["text"]       # phys % has one (local) stat in PoE2
    assert sent["type"] == "Gemini Bow"
    assert await tc.base_group("Vile Robe") == "armour" and await tc.base_group("x") is None
    # a ring keeps the global attack speed
    await tools["trade_search"](item_type="Gold Ring", league="Standard", limit=0,
                                stats=[{"stat": "#% increased Attack Speed", "min": 5}])
    sent = json.loads(search.calls.last.request.content)["query"]
    assert sent["stats"][0]["filters"][0]["id"] == "explicit.stat_681332047"


async def test_tool_price_check_item(tools, env):
    search = _search_route(env)
    env.get(url__startswith=f"{API}/fetch/").mock(side_effect=_fetch_side_effect)
    out = await tools["price_check_item"](_fx_item("ee2_rare_ring_adv.txt"), league="Standard",
                                          limit=5, verbose=True)
    sent = json.loads(search.calls.last.request.content)["query"]
    assert sent["filters"]["type_filters"]["filters"] == {"category": {"option": "accessory.ring"}}
    assert "trade_filters" not in sent["filters"]          # all currencies
    assert search.call_count == 1 and len(out["attempts"]) == 1    # enough hits: no relaxation
    est = out["estimate"]
    assert (est["low"], est["typical"], est["low_exalted"], est["typical_exalted"],
            est["based_on"]) == (0.0025, 0.0025, 1, 1, 5)
    assert out["confidence"] == "medium" and out["item"]["base"] == "Prismatic Ring"
    assert out["budget"]["spent"]["trade-fetch"] == 1
    # the top 3 carry item_text for the next step, the rest stay compact
    assert [("item_text" in x) for x in out["listings"]] == [True] * 3 + [False] * 2


def _mixed_fetch(request):
    """Listings priced 15/20/50 exalted, 1/1 divine, 3 'aug' (no poe.ninja rate): the S5 case."""
    template = _fx("fetch_securable.json")["result"][0]
    prices = [(15, "exalted"), (20, "exalted"), (50, "exalted"), (1, "divine"), (1, "divine"),
              (3, "aug")]
    ids = request.url.path.rsplit("/", 1)[1].split(",")
    out = []
    for i, (amount, cur) in zip(ids, prices):
        out.append(_listing(template, i, price={"type": "~price", "amount": amount, "currency": cur}))
    return httpx.Response(200, json={"result": out})


async def test_tool_price_check_item_mixed_currencies_converted(tools, env):
    _search_route(env, totals=[6])
    env.get(url__startswith=f"{API}/fetch/").mock(side_effect=_mixed_fetch)
    CONVERT_CALLS.clear()
    out = await tools["price_check_item"](_fx_item("ee2_rare_ring_adv.txt"), league="Standard", limit=6)
    # the two 1-divine listings count: values 0.0375, 0.05, 0.125, 1, 1 divine -> median 0.125
    est = out["estimate"]
    assert (est["currency"], est["low"], est["typical"], est["low_exalted"],
            est["typical_exalted"], est["based_on"], est["skipped_unconvertible"]) == (
        "divine", 0.0375, 0.125, 15, 50, 5, 1)
    assert "excluded" not in est                    # a 1 div vs 15-50 ex spread is no outlier
    assert out["rates"] == {"league": "Standard", "source": "poe.ninja", "exalted_per_divine": 400,
                            "divine_per_unit": {"divine": 1, "exalted": 0.0025}}
    assert {c[2] for c in CONVERT_CALLS} == {"Standard"}           # same league as the search
    div = [x for x in out["listings"] if x["price"].endswith(" divine")][0]
    assert div["price"] == "1 divine" and div["divine"] == 1 and div["exalted"] == 400
    aug = [x for x in out["listings"] if x["price"].endswith(" aug")][0]
    assert "divine" not in aug and aug["price"] == "3 aug"
    # per-currency breakdown is still there
    assert out["price"]["by_currency"]["exalted"]["count"] == 3


async def test_tool_price_check_item_without_rates_falls_back(tools, env, monkeypatch):
    async def down(*a, **k):
        raise LookupError("poe.ninja down")
    monkeypatch.setattr(trade_tools.prices_api, "convert", down)
    _search_route(env, totals=[6])
    env.get(url__startswith=f"{API}/fetch/").mock(side_effect=_mixed_fetch)
    out = await tools["price_check_item"](_fx_item("ee2_rare_ring_adv.txt"), league="Standard", limit=6)
    assert out["estimate"]["currency"] == "exalted" and "ignored" in out["estimate"]["note"]
    assert "rates" not in out

async def test_tool_price_check_item_relaxes_until_enough(tools, env):
    from test_trade_query import S5_CHEST

    search = _search_route(env, totals=[0, 2, 7])
    env.get(url__startswith=f"{API}/fetch/").mock(side_effect=_fetch_side_effect)
    out = await tools["price_check_item"](S5_CHEST, league="Standard", limit=5, verbose=True,
                                          buyout="any", max_searches=3)
    assert search.call_count == 3                          # hard cap, never a loop
    assert [(a["status"], a["factor"], a["filters"], a["total"]) for a in out["attempts"]] == [
        ("available", 0.85, 4, 0), ("available", 0.7, 4, 2), ("available", 0.7, 3, 7)]
    assert out["attempts"][0]["next"] == "lower factor"
    assert out["attempts"][1]["next"].startswith("drop ")
    bodies = [json.loads(c.request.content)["query"] for c in search.calls]
    assert [len(b["stats"][0]["filters"]) for b in bodies] == [4, 4, 3]
    assert len(out["filters"]) == 3 and out["query_used"].startswith("attempt 3 (max 3)")
    assert out["total"] == 7 and out["confidence"] == "medium (search was loosened)"
    assert out["budget"]["spent"]["trade-search"] == 3


async def test_price_check_instant_buyout_first_then_all_buyable(tools, env):
    """Default buyout='instant': the first search asks for instant-buyout listings only
    (status securable); too few -> every buyable listing (available), then looser filters."""
    from test_trade_query import S5_CHEST

    search = _search_route(env, totals=[2, 3, 9], headers={})
    env.get(url__startswith=f"{API}/fetch/").mock(side_effect=_fetch_side_effect)
    out = await tools["price_check_item"](S5_CHEST, league="Standard", limit=5, max_searches=3)
    statuses = [json.loads(c.request.content)["query"]["status"]["option"] for c in search.calls]
    assert statuses == ["securable", "available", "available"]
    assert out["attempts"][0]["next"] == "all buyable listings"
    assert [a["factor"] for a in out["attempts"]] == [0.85, 0.85, 0.7]
    enough = _search_route(env, totals=[6], headers={})
    n = enough.call_count
    await tools["price_check_item"](S5_CHEST, league="Standard", limit=5)
    assert enough.call_count == n + 1
    assert json.loads(enough.calls.last.request.content)["query"]["status"] == {"option": "securable"}


async def test_trade_search_buyout_maps_to_status(tools, env):
    search = _search_route(env, headers={})
    for buyout, status in (("instant", "securable"), ("any", "available"), ("online", "online")):
        await tools["trade_search"](category="ring", buyout=buyout, league="Standard", limit=0)
        assert json.loads(search.calls.last.request.content)["query"]["status"] == {"option": status}


async def test_trade_search_groups_and_open_slots(tools, env, monkeypatch):
    """Count group = any 2 of 4 resistances >= 30; weight group; empty suffix to craft."""
    search = _search_route(env, headers={})
    res = [{"stat": f"{el} resistance", "min": 30} for el in ("fire", "cold", "lightning", "chaos")]
    weight = {"type": "weight", "min": 150, "stats": [{"stat": "maximum Life", "weight": 1}]}
    # live 2026-12-08: anonymous weighted-sum searches get 400 "Query is too complex ...
    # Logging in will increase this limit" -> refused locally without a session
    out = await tools["trade_search"](category="ring", league="Standard", groups=[weight])
    assert "logged-in session" in out["error"] and search.call_count == 0
    monkeypatch.setattr(tc, "_poesessid", lambda: "0123456789abcdef0123456789abcdef")
    out = await tools["trade_search"](
        category="ring", league="Standard", limit=0, open_suffix=1,
        stats=[{"stat": "maximum Life", "min": 60}],
        groups=[{"type": "count", "min": 2, "stats": res},
                {"type": "weight", "min": 150, "stats": [{"stat": "maximum Life", "weight": 1},
                                                         {"stat": "total Elemental Resistance",
                                                          "weight": 2}]},
                {"type": "not", "stats": [{"stat": "explicit.stat_3917489142"}]}])
    assert search.calls.last.request.headers["cookie"].startswith("POESESSID=")   # weight: login
    sent = json.loads(search.calls.last.request.content)["query"]["stats"]
    assert sent[0] == {"type": "and", "filters": [
        {"id": "explicit.stat_3299347043", "value": {"min": 60}},
        {"id": "pseudo.pseudo_number_of_empty_suffix_mods", "value": {"min": 1}}]}
    assert sent[1]["type"] == "count" and sent[1]["value"] == {"min": 2}
    assert [f["id"] for f in sent[1]["filters"]] == [
        "pseudo.pseudo_total_fire_resistance", "pseudo.pseudo_total_cold_resistance",
        "pseudo.pseudo_total_lightning_resistance", "pseudo.pseudo_total_chaos_resistance"]
    assert all(f["value"] == {"min": 30} for f in sent[1]["filters"])
    assert sent[2] == {"type": "weight", "value": {"min": 150}, "filters": [
        {"id": "explicit.stat_3299347043", "value": {"weight": 1.0}},
        {"id": "pseudo.pseudo_total_elemental_resistance", "value": {"weight": 2.0}}]}
    assert sent[3] == {"type": "not", "filters": [{"id": "explicit.stat_3917489142"}]}
    assert out["groups"][0] == {"type": "count", "min": 2, "max": None, "stats": 4}
    n = search.call_count
    for bad in ([{"type": "count", "stats": res}], [{"type": "xor", "min": 1, "stats": res}],
                [{"type": "count", "min": 5, "stats": res}], [{"type": "and", "stats": []}],
                [{"type": "count", "min": 1, "stats": [{"text": "maximum Life"}]}]):
        out = await tools["trade_search"](category="ring", league="Standard", groups=bad)
        assert "error" in out
    assert search.call_count == n                      # malformed groups cost no search


async def test_trade_find_value_ladder_and_ranking(tools, env, monkeypatch):
    """<= 3 searches (strict, any n-1 of n, n-1 + empty affix), ranked by score per divine."""
    bodies = []

    def answer(request):
        bodies.append(json.loads(request.content)["query"])
        return httpx.Response(200, json=dict(_fx("search_standard.json"), id="Q1", total=3,
                                             result=[f"s{len(bodies)}_{i}" for i in range(3)]))
    env.post(f"{API}/search/poe2/Standard").mock(side_effect=answer)
    template = _fx("live_pseudo_life_ring.json")["fetch"]["result"][0]   # +93 life, 15% all res

    def fetch(request):
        ids = request.url.path.rsplit("/", 1)[1].split(",")
        out = []
        for n, i in enumerate(ids):
            e = _listing(template, i, price={"type": "~b/o", "amount": [4, 1, 2][n],
                                             "currency": "divine"}, fee=100)
            out.append(e)
        return httpx.Response(200, json={"result": out})
    env.get(url__startswith=f"{API}/fetch/").mock(side_effect=fetch)
    out = await tools["trade_find_value"](
        stats=[{"stat": "maximum Life", "min": 80}, {"stat": "fire resistance", "min": 10},
               {"stat": "chaos resistance", "min": 10}],
        category="ring", max_price=5, league="Standard")
    assert [s["step"] for s in out["steps"]] == ["strict", "count_relaxed", "open_slot"]
    assert all(b["status"] == {"option": "securable"} for b in bodies)
    assert bodies[1]["stats"][0]["type"] == "count" and bodies[1]["stats"][0]["value"] == {"min": 2}
    assert bodies[2]["stats"][0]["filters"] == [
        {"id": "pseudo.pseudo_number_of_empty_affix_mods", "value": {"min": 1}}]
    # max 5 divine -> exalted equivalent across currencies (1 div = 400 ex in the fake rates)
    assert bodies[0]["filters"]["trade_filters"]["filters"]["price"] == {"max": 2000}
    best = out["ranked"][0]
    assert best["divine"] == 1 and best["rank"] == 1 and best["value_x"] > 1
    assert "chaos" in best["why"].lower() and "instant buyout" in best["why"]
    assert out["ranked"][0]["score_per_divine"] >= out["ranked"][-1]["score_per_divine"]
    assert out["budget"]["spent"]["trade-search"] == 3 if isinstance(out["budget"], dict) \
        else "search 3" in out["budget"]
    assert len(json.dumps(out)) < 6000
    # with a build: PoB delta per divine replaces the stat score (engine faked here)
    from poe2mcp.pob import engine as pob_engine

    class _Fake:
        async def what_if_item(self, build_id, slot, item_text):
            assert build_id == "b1" and slot == "Ring 1" and "Item Class: Rings" in item_text
            return {"changes": {"TotalEHP": {"base": 1000, "new": 1100, "delta": 100}}}
    monkeypatch.setattr(pob_engine, "engine", lambda: _Fake())
    out = await tools["trade_find_value"](
        stats=[{"stat": "maximum Life", "min": 80}], category="ring", league="Standard",
        build_id="b1", slot="Ring 1", pob_metric="TotalEHP")
    assert out["scoring"].startswith("PoB TotalEHP") and out["ranked"][0]["score"] == 100
    assert out["ranked"][0]["score_per_divine"] == 100


async def test_tool_default_league_failure_returns_hint(tools, env):
    env.post(f"{API}/search/poe2/Forbidden%20Rites").mock(
        return_value=httpx.Response(400, json={"error": {"code": 2, "message": "Invalid query"}}))
    out = await tools["trade_search"](item_text=_fx_item("ee2_rare_ring_adv.txt"))
    assert out["error"] == "Invalid query" and "hint" in out
    assert out["budget"].startswith("spent ") and "search 1" in out["budget"]


def _exchange_body(have, want, offers, total=None):
    """trade2 exchange response with offers [(pay, get, stock, indexed)]: each seller gives
    `get` of `want` (stock units) for `pay` of `have`."""
    result = {}
    for i, (pay, get, stock, indexed) in enumerate(offers):
        result[f"k{i}"] = {"id": f"x{i}", "item": None, "listing": {
            "indexed": indexed, "account": {"name": f"Seller#{3000 + i}", "online": {"league": "Standard"}},
            "offers": [{"exchange": {"currency": have, "amount": pay},
                        "item": {"currency": want, "amount": get, "stock": stock}}]}}
    return {"id": "E1", "complexity": None, "result": result, "total": total or len(offers)}


# Scenario R2-E (Standard, 2026-12-08), offers as recorded; poe.ninja said ~414 ex per div.
R2E_DIV_TO_EX = _exchange_body("divine", "exalted", [
    (1, 1, 55, "2025-03-02T10:00:00Z"), (1, 1, 3, "2025-06-11T10:00:00Z"),
    (10, 1, 120, "2025-01-20T10:00:00Z"), (20, 1, 26353, "2024-12-30T10:00:00Z")])
R2E_EX_TO_DIV = _exchange_body("exalted", "divine", [
    (2, 1, 382, "2025-02-14T10:00:00Z"), (10, 1, 204, "2025-05-05T10:00:00Z")])


async def test_tool_exchange_rate_r2e_baits_are_not_the_rate(tools, env):
    """R2-E regression: every trade-site offer was bait/overpriced, the old tool answered
    'median 5.5 div per exalted'. Now they are excluded and 10 div -> poe.ninja-based 4000 ex."""
    route = env.post(f"{API}/exchange/poe2/Standard").mock(side_effect=[
        httpx.Response(200, json=R2E_DIV_TO_EX), httpx.Response(200, json=R2E_EX_TO_DIV)])
    out = await tools["trade_exchange_rate"]("divine", "exalted", amount=10, league="Standard",
                                             verbose=True)
    sent = [json.loads(c.request.content)["query"] for c in route.calls]
    assert [(q["have"], q["want"]) for q in sent] == [(["divine"], ["exalted"]), (["exalted"], ["divine"])]
    assert out["reference"]["want_per_have"] == 400 and out["reference"]["source"] == "poe.ninja"
    assert out["credible"] == 0 and out["offers"] == [] and out["best_rate"] is None
    assert out["excluded"] == {"overpriced": 4}
    # "2 ex -> 1 div" seen from the divine side: too good to be real
    assert out["reverse"]["excluded"] == {"bait": 2} and out["reverse"]["offers"] == []
    fa = out["for_amount"]
    assert fa["pay"] == "10 divine" and fa["receive"] == "4000 exalted"
    assert fa["want_per_have"] == 400 and "poe.ninja" in fa["basis"]
    assert "Currency Exchange" in out["why_no_offers"] and "ggg_cx" in out["why_no_offers"]
    assert out["budget"]["spent"]["trade-exchange"] == 2


async def test_tool_exchange_rate_fills_amount_from_credible_offers(tools, env):
    body = _exchange_body("divine", "exalted", [
        (1, 2000, 2000, "2026-12-07T10:00:00Z"),       # 0.0005 div/ex: 5x better than market = bait
        (1, 390, 2000, "2026-12-07T10:00:00Z"),        # 5 whole lots
        (1, 380, 10000, "2026-12-06T10:00:00Z"),
        (1, 1, 55, "2025-03-02T10:00:00Z")])           # overpriced
    route = env.post(f"{API}/exchange/poe2/Standard").mock(return_value=httpx.Response(200, json=body))
    out = await tools["trade_exchange_rate"]("Divine Orb", "exalted", amount=10, league="Standard")
    assert route.call_count == 1 and "reverse" not in out
    assert out["excluded"] == {"bait": 1, "overpriced": 1} and out["credible"] == 2
    assert [o["offer"] for o in out["offers"]] == ["1 divine -> 390 exalted", "1 divine -> 380 exalted"]
    fa = out["for_amount"]
    # 5 lots x 390 (stock 2000) + 5 div at 380 = 1950 + 1900
    assert fa["receive"] == "3850 exalted" and fa["want_per_have"] == 385
    assert fa["trade_fill"] == {"spent": 10, "received": 3850, "offers_used": 2}
    assert 400 / 1.5 <= fa["want_per_have"] <= 400 * 1.5
    assert {o["excluded"] for o in out["excluded_sample"]} == {"bait", "overpriced"}
    assert isinstance(out["budget"], str) and "spent exchange 1" in out["budget"]
    bad = await tools["trade_exchange_rate"]("gold bars", "divine", league="Standard")
    assert "unknown currency" in bad["error"]


async def test_tool_exchange_rate_partial_fill_tops_up_with_reference(tools, env):
    body = _exchange_body("divine", "exalted", [(1, 390, 780, "2026-12-07T10:00:00Z")])
    env.post(f"{API}/exchange/poe2/Standard").mock(return_value=httpx.Response(200, json=body))
    out = await tools["trade_exchange_rate"]("divine", "exalted", amount=10, league="Standard")
    fa = out["for_amount"]
    assert fa["trade_fill"]["spent"] == 2 and fa["receive"] == f"{780 + 8 * 400} exalted"
    assert "remaining 8" in fa["basis"]


async def test_tool_exchange_rate_without_reference_uses_robust_band(tools, env, monkeypatch):
    async def unknown(*a, **k):
        return None
    monkeypatch.setattr(trade_tools.prices_api, "price_of", unknown)
    body = _exchange_body("divine", "exalted", [
        (1, 390, 4000, None), (1, 400, 4000, None), (1, 410, 4000, None), (1, 1, 55, None)])
    env.post(f"{API}/exchange/poe2/Standard").mock(return_value=httpx.Response(200, json=body))
    out = await tools["trade_exchange_rate"]("divine", "exalted", amount=1, league="Standard")
    assert out["reference"] is None and out["screen"].startswith("no reference")
    assert out["excluded"] == {"overpriced": 1} and out["credible"] == 3
    assert out["for_amount"]["receive"] == "410 exalted"


async def test_tool_exchange_rate_recorded_baits(tools, env):
    """Recorded response (exalted -> divine, status any): five '1 ex -> 1 div' offers."""
    route = env.post(f"{API}/exchange/poe2/Standard").mock(
        return_value=httpx.Response(200, json=_fx("exchange_standard.json")))
    out = await tools["trade_exchange_rate"]("Exalted Orb", "divine", league="Standard", status="any")
    assert out["have"] == "exalted" and out["want"] == "divine"
    assert out["excluded"] == {"bait": 5} and out["best_rate"] is None
    assert route.call_count == 2 and "reverse" in out


async def test_tool_exchange_rate_empty_tries_reverse_and_explains(tools, env):
    empty = {"id": "E", "complexity": None, "result": {}, "total": 0}
    route = env.post(f"{API}/exchange/poe2/Standard").mock(side_effect=[
        httpx.Response(200, json=empty), httpx.Response(200, json=_fx("exchange_standard.json"))])
    out = await tools["trade_exchange_rate"]("exalted", "divine", league="Standard", verbose=True)
    sent = [json.loads(c.request.content)["query"] for c in route.calls]
    assert [(q["have"], q["want"]) for q in sent] == [(["exalted"], ["divine"]), (["divine"], ["exalted"])]
    assert out["best_rate"] is None and out["reverse"]["total"] == 391
    assert "none listed" in out["why_no_offers"] and "Currency Exchange" in out["why_no_offers"]
    assert out["for_amount"]["receive"] == "0.0025 divine"          # poe.ninja: 1 ex
    assert out["budget"]["spent"]["trade-exchange"] == 2


# -- R2-E chest: price_check_item must not call a < 1 div item 100 div -------------------------
# Prices as recorded (div): 1, 1, 8, 100 and three 1250 listings from one seller with one
# timestamp. Indexed dates as in R2-E (comps 2024-12..2025-08).
R2E_CHEST_LISTINGS = [
    (1, "Seller#1", "2025-06-02T09:00:00Z"), (1, "Seller#2", "2025-08-10T09:00:00Z"),
    (8, "Seller#3", "2025-02-11T09:00:00Z"), (100, "Seller#4", "2024-12-20T09:00:00Z"),
    (1250, "Seller#5", "2026-08-21T11:06:20Z"), (1250, "Seller#5", "2026-08-21T11:06:20Z"),
    (1250, "Seller#5", "2026-08-21T11:06:20Z")]


def _r2e_chest_fetch(request):
    template = _fx("fetch_securable.json")["result"][0]
    ids = request.url.path.rsplit("/", 1)[1].split(",")
    out = []
    for i, (amount, seller, indexed) in zip(ids, R2E_CHEST_LISTINGS):
        e = _listing(template, i, price={"type": "~price", "amount": amount, "currency": "divine"},
                     indexed=indexed)
        e["listing"]["account"]["name"] = seller
        out.append(e)
    return httpx.Response(200, json={"result": out})


async def test_tool_price_check_item_r2e_placeholders_dropped(tools, env):
    from test_trade_query import S5_CHEST

    _search_route(env, totals=[7])
    env.get(url__startswith=f"{API}/fetch/").mock(side_effect=_r2e_chest_fetch)
    out = await tools["price_check_item"](S5_CHEST, league="Standard", limit=7)
    est = out["estimate"]
    assert est["typical"] == 1 and est["low"] == 1 and est["low_quartile"] == 1
    assert est["excluded"] == {"duplicate": 2, "outlier_high": 2} and "duplicate" in est["rule"]
    assert est["based_on"] == 3 and est["stale_kept"] == 3          # all comps are > 60 days old
    assert [x.get("excluded") for x in out["listings"]] == [
        None, None, None, "outlier_high", "outlier_high", "duplicate", "duplicate"]
    assert all(x.get("stale") for x in out["listings"][:4])


# -- recorded live responses of the R2-E re-check (Standard, 2026-12-08, sellers anonymised) ---
def _ninja_at(ex_per_div):
    async def price_of(name, league=None, category=None):
        div = {"Divine Orb": 1.0, "Exalted Orb": 1 / ex_per_div}.get(name)
        if div is None:
            return None
        return {"name": name, "divine": div, "exalted": div * ex_per_div, "match": "exact",
                "league": league}
    return price_of


async def test_live_exchange_div_to_ex_no_bait_in_answer(tools, env, monkeypatch):
    rec = _fx("live_r2e_exchange_div_ex.json")
    monkeypatch.setattr(trade_tools.prices_api, "price_of", _ninja_at(rec["ninja_exalted_per_divine"]))
    env.post(f"{API}/exchange/poe2/Standard").mock(side_effect=[
        httpx.Response(200, json=rec["forward"]), httpx.Response(200, json=rec["reverse"])])
    out = await tools["trade_exchange_rate"]("divine", "exalted", amount=10, league="Standard")
    assert out["credible"] == 0 and out["excluded"] == {"overpriced": 5}
    assert out["reverse"]["excluded"] == {"bait": 1}
    assert out["for_amount"]["receive"] == "4136 exalted"
    assert len(json.dumps(out)) < 2500


async def test_exchange_rate_shows_every_source_and_flags_disagreement(tools, env, monkeypatch):
    """R3-A/R3-C Q7: poe.ninja 413.6 (recorded), GGG last hour 1343 ex/div — the old answer was
    the poe.ninja figure alone. Now every source is listed, the 3.2x spread is flagged, GGG
    (actual in-game trades) is the recommended reference and for_amount uses it."""
    rec = _fx("live_r2e_exchange_div_ex.json")
    monkeypatch.setattr(trade_tools.prices_api, "price_of", _ninja_at(rec["ninja_exalted_per_divine"]))

    async def ggg(league, base, quote, now=None):
        assert (league, base, quote) == ("Standard", "divine", "exalted")
        return {"rate": 1343.0, "low": 1000.0, "high": 5000.0,
                "volume": {"divine": 113, "exalted": 151759}, "hour": "2026-12-08T09:00Z"}
    monkeypatch.setattr(trade_tools.rate_sources, "ggg_window", ggg)
    env.post(f"{API}/exchange/poe2/Standard").mock(side_effect=[
        httpx.Response(200, json=rec["forward"]), httpx.Response(200, json=rec["reverse"])])
    out = await tools["trade_exchange_rate"]("divine", "exalted", amount=10, league="Standard")
    src = out["sources"]
    known = {k: v for k, v in src["want_per_have"].items() if v}
    assert len(known) >= 2 and known["ggg_cx"] == 1343
    assert known["poe.ninja"] == pytest.approx(rec["ninja_exalted_per_divine"], rel=1e-3)
    assert src["sources_disagree"] is True and src["spread"] > 1.5
    assert src["closest_to_real_trade"] == "ggg_cx"
    assert "Currency Exchange" in src["recommendation"]
    assert src["league_note"].startswith("Standard prices")
    assert src["receive_by_source"]["ggg_cx"] == "13430 exalted"
    fa = out["for_amount"]
    assert fa["receive"] == "13430 exalted" and "GGG" in fa["basis"]
    assert "differ" in fa["warning"]
    assert out["reference"]["source"].startswith("GGG")
    assert src["trade_site_largest_offer"]["stock"] > 0
    # agreeing sources: no flag
    async def ggg_close(league, base, quote, now=None):
        return {"rate": rec["ninja_exalted_per_divine"] * 1.2, "low": 1.0, "high": 2.0,
                "volume": {"divine": 50, "exalted": 1}, "hour": "h"}
    monkeypatch.setattr(trade_tools.rate_sources, "ggg_window", ggg_close)
    env.post(f"{API}/exchange/poe2/Standard").mock(side_effect=[
        httpx.Response(200, json=rec["forward"]), httpx.Response(200, json=rec["reverse"])])
    out = await tools["trade_exchange_rate"]("divine", "exalted", amount=10, league="Standard")
    assert out["sources"]["sources_disagree"] is False and "warning" not in out["for_amount"]


def test_rate_compare_thin_ggg_and_league_note():
    from datetime import date

    from poe2mcp.prices import sources

    thin = sources.compare({"ggg_cx": 1300, "poe.ninja": 500}, "Forbidden Rites",
                           ggg_thin=True)
    assert thin["sources_disagree"] is True and thin["closest_to_real_trade"] == "poe.ninja"
    assert "league_note" not in thin
    one = sources.compare({"ggg_cx": None, "poe.ninja": 500}, "Standard")
    assert one["sources_disagree"] is None and one["unavailable"] == ["ggg_cx"]
    assert "1.0" in sources.league_note("Standard", today=date(2026, 12, 8))
    assert sources.league_note("Standard", today=date(2027, 1, 8)).startswith("Standard")
    assert sources.league_note("Forbidden Rites") is None


async def test_live_chest_estimate_has_no_placeholder_asks(tools, env):
    from test_trade_query import S5_CHEST

    rec = _fx("live_r2e_chest.json")
    env.post(f"{API}/search/poe2/Standard").mock(side_effect=[
        httpx.Response(200, json=s["response"], headers=SEARCH_HEADERS) for s in rec["searches"]])
    env.get(url__startswith=f"{API}/fetch/").mock(return_value=httpx.Response(200, json=rec["fetch"]))
    out = await tools["price_check_item"](S5_CHEST, league="Standard")
    est = out["estimate"]
    assert [a["total"] for a in out["attempts"]] == [4, 11]
    assert est["excluded"] == {"outlier_high": 2} and est["typical"] < 1 and est["based_on"] == 8
    kept = [x["divine"] for x in out["listings"] if "divine" in x and not x.get("excluded")]
    assert max(kept) < 25 * est["low_quartile"]
    assert all(x.get("stale") for x in out["listings"])          # Standard: 1-2 years old


async def test_live_boots_search_output_is_compact(tools, env):
    """R2-E: 8 boots were 13.3k chars (mods + item_text each + 2.4k budget); target <= 4k."""
    rec = _fx("live_r2e_boots.json")
    search = _search_route(env, body=rec["search"])
    env.get(url__startswith=f"{API}/fetch/").mock(return_value=httpx.Response(200, json=rec["fetch"]))
    args = dict(stats=[{"stat": "#% increased Movement Speed", "min": 30},
                       {"stat": "total Elemental Resistance", "min": 50},
                       {"stat": "maximum Life", "min": 40}],
                category="armour.boots", max_price=3, league="Standard", limit=8)
    out = await tools["trade_search"](**args)
    sent = json.loads(search.calls.last.request.content)
    assert sent["query"]["stats"] == rec["query"]["query"]["stats"]
    assert len(out["listings"]) == 8 and not any("item_text" in x for x in out["listings"])
    assert len(json.dumps(out, ensure_ascii=False)) <= 4000
    assert isinstance(out["budget"], str) and "\n" not in out["budget"]
    full = await tools["trade_search"](**args, include_item_text=True, verbose=True)
    assert all("Item Level:" in x["item_text"] for x in full["listings"])
    assert isinstance(full["budget"], dict) and "cost_estimate" in full

async def test_trade_search_refuses_item_text_without_mods(tools, env):
    """R2-A: text that yields no modifier must not spend a search on the base type alone."""
    search = _search_route(env)
    out = await tools["trade_search"](item_text="Rarity: Rare\nDoom Grasp\nVaal Gloves\n--------\n"
                                                "something unparseable\n", league="Standard")
    assert "no modifiers recognised" in out["error"] and search.call_count == 0
    assert out["item"]["base"] == "Vaal Gloves" and "search" not in out["budget"].split("|")[0]
    out = await tools["price_check_item"]("Rarity: Rare\nDoom Grasp\nVaal Gloves\n", league="Standard")
    assert "no modifiers recognised" in out["error"] and search.call_count == 0


async def test_trade_search_accepts_pob_item_text(tools, env):
    from test_items_parser import POB_GLOVES

    search = _search_route(env)
    env.get(url__startswith=f"{API}/fetch/").mock(side_effect=_fetch_side_effect)
    out = await tools["trade_search"](item_text=POB_GLOVES, league="Standard", limit=1)
    sent = json.loads(search.calls.last.request.content)["query"]
    assert sent["stats"][0]["filters"] and out["filters"]
    assert any(f["id"] == "explicit.stat_3299347043" for f in sent["stats"][0]["filters"])  # life


async def test_trade_search_validates_currency_before_searching(tools, env):
    search = _search_route(env)
    bad = await tools["trade_search"](category="armour.boots", currency="zzz", league="Standard")
    assert "unknown price currency 'zzz'" in bad["error"] and "divine" in bad["error"]
    assert search.call_count == 0
    await tools["trade_search"](category="armour.boots", currency="Exalted Orb", max_price=5,
                                league="Standard", limit=0)
    sent = json.loads(search.calls.last.request.content)["query"]
    assert sent["filters"]["trade_filters"]["filters"]["price"]["option"] == "exalted"
    bad = await tools["trade_search"](category="armour.boots", buyout="nope", league="Standard")
    assert "buyout must be one of" in bad["error"] and search.call_count == 1


async def test_tool_schemas_list_allowed_values():
    server.load_modules()
    tools_by_name = {t.name: t for t in await server.mcp.list_tools()}
    props = tools_by_name["trade_search"].input_schema["properties"]
    assert _enum(props["sort"]) == ["price_asc", "price_desc"]
    assert _enum(props["buyout"]) == ["instant", "any", "online"]
    assert "trade_find_value" in tools_by_name
    assert "any" in _enum(tools_by_name["trade_exchange_rate"].input_schema["properties"]["status"])
    cr = tools_by_name["currency_rates"].input_schema["properties"]
    assert _enum(cr["sort"]) == ["volume", "value"] and "Ritual" in _enum(cr["category"])


def _enum(prop: dict) -> list:
    if "enum" in prop:
        return prop["enum"]
    for alt in prop.get("anyOf", []):
        if "enum" in alt:
            return alt["enum"]
    raise AssertionError(f"no enum in {prop}")


def test_budget_line_is_one_compact_line(env):
    line = tc.budget_line(tc.request_counts())
    assert "\n" not in line and line.startswith("spent 0 | search ") and len(line) < 200

async def test_tool_trade_leagues(tools):
    out = await tools["trade_leagues"]()
    assert "Standard" in out["leagues"] and out["default"] == "Forbidden Rites"


async def test_tool_item_parse_with_stat_ids(tools):
    out = await tools["item_parse"](item_text=_fx_item("ee2_rare_ring_adv.txt"))
    assert out["base_type"] == "Prismatic Ring" and out["trade_category"] == "accessory.ring"
    assert out["mods"][1]["stat_id"] == "explicit.stat_2144192055"
    assert out["pseudo"]["pseudo.pseudo_total_cold_resistance"] == 23
    assert "unmatched_mods" not in out and "warnings" not in out
    # budget only appears because this test runs without the HTTP cache (reference data fetched)
    assert out["budget"].startswith("spent data ") and "search" not in out["budget"].split("|")[0]


async def test_tool_item_parse_bom_and_requirements_block(tools):
    from test_trade_query import S5_CHEST

    old_style = S5_CHEST.replace("Requires: Level 65, 70 Dex, 70 Int",
                                 "Requirements:\nLevel: 65\nDex: 70\nInt: 70")
    out = await tools["item_parse"](item_text="\ufeff" + old_style)
    assert out["item_class"] == "Body Armours" and out["base_type"] == "Torment Jacket"
    assert out["requirements"] == {"level": 65, "dex": 70, "int": 70}
    assert len(out["mods"]) == 6 and "warnings" not in out
    broken = await tools["item_parse"](item_text="Gloom Shroud\n--------\nsomething odd")
    assert broken["warnings"] and broken["confidence"].startswith("low")


async def test_tool_item_parse_offline_still_parses(tools, env):
    env.get(f"{API}/data/items").mock(side_effect=httpx.ConnectError("offline"))
    env.get(f"{API}/data/stats").mock(side_effect=httpx.ConnectError("offline"))
    out = await tools["item_parse"](item_text=_fx_item("pob_spear_plain.txt"))
    assert out["base_type"] == "Jagged Spear" and len(out["notes"]) == 2
    assert "stat_id" not in out["mods"][0]


# -- recorded live responses (Standard, 2026-12-08) -------------------------------------------
async def test_pseudo_es_counts_mods_not_item_defence(tools, env):
    """Why scenario S9 got 0 boots for "maximum Energy Shield >= 100": the trade site's pseudo
    ES total sums ES *modifiers* (+44, +55 local flat ES) and never the item's own ES (133), so
    100 is out of reach on boots. Free text now maps to the explicit local stat instead."""
    rec = _fx("live_pseudo_es_boots.json")
    assert rec["search"]["total"] == 997
    for entry in rec["fetch"]["result"]:
        item = parse_item_text(item_text_from_trade(entry["item"])[0])
        idx = await tc.stat_index()
        idx.match_item(item)
        flat = [m.values[0] for m in item.mods if m.stat_id == "explicit.stat_4052037485"]
        own_es = int(item.properties["Energy Shield"])
        assert flat and max(flat) < 100 and max(flat) < own_es
    search = _search_route(env, body=rec["search"])
    out = await tools["trade_search"](stats=[{"stat": "maximum Energy Shield", "min": 40}],
                                      category="armour.boots", league="Standard", limit=0)
    sent = json.loads(search.calls.last.request.content)["query"]["stats"][0]["filters"]
    assert sent == [{"id": "explicit.stat_4052037485", "value": {"min": 40}}]
    assert out["total"] == 997


async def test_pseudo_life_filter_returns_hits(tools, env):
    """Pseudo filters themselves work: the recorded pseudo-life ring search found 49 listings
    (S9's explicit-life search found 40); S9's 0 came from AND-ing a 70% total-res filter."""
    rec = _fx("live_pseudo_life_ring.json")
    search = _search_route(env, body=rec["search"])
    out = await tools["trade_search"](stats=[{"stat": "total maximum Life", "min": 90},
                                             {"stat": "#% increased Cast Speed", "min": 15}],
                                      category="accessory.ring", max_price=5, league="Standard",
                                      limit=0)
    sent = json.loads(search.calls.last.request.content)
    assert sent["query"]["stats"] == rec["query"]["query"]["stats"]
    assert out["total"] == 49 and "note" in out["filters"][0]


@pytest.mark.parametrize("fixture", ["live_pseudo_es_boots.json", "live_pseudo_life_ring.json",
                                     "fetch_securable.json", "fetch_standard.json"])
def test_item_text_from_listing_parses_with_base_line(fixture):
    data = _fx(fixture)
    results = data["fetch"]["result"] if "fetch" in data else data["result"]
    for entry in results:
        it = entry["item"]
        text, complete = item_text_from_trade(it)
        assert complete
        lines = text.splitlines()
        assert lines[lines.index(f"Rarity: {it['rarity']}") + (2 if it.get("name") else 1)] == it["baseType"]
        parsed = parse_item_text(text)
        assert parsed.base_type == it["baseType"] and parsed.rarity == it["rarity"]
        assert parsed.item_level == it["ilvl"] and not parsed.warnings
        n_mods = sum(len(it.get(k) or []) for k in ("implicitMods", "explicitMods", "runeMods",
                                                    "fracturedMods", "desecratedMods", "enchantMods"))
        assert len([m for m in parsed.mods if m.kind != "skill"]) >= n_mods
        if it.get("implicitMods"):
            assert parsed.mods_of("implicit")


def test_item_text_layout_for_gear():
    entry = _fx("live_pseudo_life_ring.json")["fetch"]["result"][0]["item"]
    text, _ = item_text_from_trade(entry)
    assert text.startswith("Item Class: Rings\nRarity: Rare\nGolem Hold\nBreach Ring\n--------\n")
    assert "Item Level: " in text and "Maximum Quality is 50% (implicit)" in text
    assert "+93 to maximum Life\n" in text and "[" not in text
    boots = _fx("live_pseudo_es_boots.json")["fetch"]["result"][0]["item"]
    btext, _ = item_text_from_trade(boots)
    assert "Energy Shield: 133 (augmented)" in btext and "Requires: Level" in btext
    weird = dict(entry, veiledMods=["Veiled Prefix"])
    assert item_text_from_trade(weird)[1] is False


async def test_tools_registered_on_server():
    server.load_modules()
    assert {"poe2mcp.tools.items", "poe2mcp.tools.trade"} <= set(server.LOADED)
    names = {t.name for t in await server.mcp.list_tools()}
    assert {"item_parse", "trade_leagues", "trade_search", "trade_exchange_rate",
            "price_check_item"} <= names


def _value_env(env, amounts=(4, 1, 2), corrupted=False):
    """Search answers 3 ids per step; fetch prices them at `amounts` divine (live ring template:
    +93 life, 15% all res). Returns the list of sent query bodies."""
    bodies = []

    def answer(request):
        bodies.append(json.loads(request.content)["query"])
        return httpx.Response(200, json=dict(_fx("search_standard.json"), id="Q1", total=3,
                                             result=[f"s{len(bodies)}_{i}" for i in range(3)]))
    env.post(f"{API}/search/poe2/Standard").mock(side_effect=answer)
    template = _fx("live_pseudo_life_ring.json")["fetch"]["result"][0]

    def fetch(request):
        ids = request.url.path.rsplit("/", 1)[1].split(",")
        out = []
        for n, i in enumerate(ids):
            e = _listing(template, i, price={"type": "~b/o", "amount": amounts[n],
                                             "currency": "divine"}, fee=100)
            if corrupted:
                e = dict(e, item=dict(e["item"], corrupted=True))
            out.append(e)
        return httpx.Response(200, json={"result": out})
    env.get(url__startswith=f"{API}/fetch/").mock(side_effect=fetch)
    return bodies


async def test_trade_find_value_validates_pob_metric_before_searching(tools, env, monkeypatch):
    """CR4-5 / CR7-4: pob_metric='DPS' / 'fulldps' scored every listing 0 (arbitrary ranking)
    and was only noticed after 3 searches."""
    bodies = _value_env(env)
    out = await tools["trade_find_value"](
        stats=[{"stat": "maximum Life", "min": 80}], category="ring", league="Standard",
        build_id="b1", slot="Ring 1", pob_metric="damage")
    assert "unknown pob_metric" in out["error"] and not bodies
    from poe2mcp.pob import engine as pob_engine

    class _Fake:
        async def what_if_item(self, build_id, slot, item_text):
            return {"changes": {"FullDPS": {"base": 1000, "new": 1100, "delta": 100}}}
    monkeypatch.setattr(pob_engine, "engine", lambda: _Fake())
    out = await tools["trade_find_value"](
        stats=[{"stat": "maximum Life", "min": 80}], category="ring", league="Standard",
        build_id="b1", slot="Ring 1", pob_metric="fulldps")
    assert out["scoring"].startswith("PoB FullDPS") and out["ranked"][0]["score"] == 100


async def test_trade_find_value_metric_that_never_moves_keeps_stat_ranking(tools, env, monkeypatch):
    """CR4-5: a valid metric the slot does not change (FullDPS for a resist ring) gave score 0
    everywhere while 'scoring' still claimed a PoB ranking."""
    _value_env(env)
    from poe2mcp.pob import engine as pob_engine

    class _Fake:
        async def what_if_item(self, build_id, slot, item_text):
            return {"changes": {"TotalEHP": {"base": 1000, "new": 1100, "delta": 100}}}
    monkeypatch.setattr(pob_engine, "engine", lambda: _Fake())
    out = await tools["trade_find_value"](
        stats=[{"stat": "maximum Life", "min": 80}], category="ring", league="Standard",
        build_id="b1", slot="Ring 1", pob_metric="FullDPS")
    assert "did not change" in out["pob_note"] and not out["scoring"].startswith("PoB")
    assert out["ranked"][0]["score"] > 0 and "pob" not in out["ranked"][0]


async def test_trade_find_value_all_downgrades_ranked_by_least_loss(tools, env, monkeypatch):
    """R4-S07: every PoB delta negative -> ranked by delta/price, which favours the expensive
    listings, and no word that all of them are worse than the equipped item."""
    _value_env(env, amounts=(4, 1, 2))
    from poe2mcp.pob import engine as pob_engine
    deltas = iter([-50, -300, -40, -60, -70, -80, -90, -100, -110])

    class _Fake:
        async def what_if_item(self, build_id, slot, item_text):
            return {"changes": {"TotalEHP": {"base": 1000, "delta": next(deltas)}}}
    monkeypatch.setattr(pob_engine, "engine", lambda: _Fake())
    out = await tools["trade_find_value"](
        stats=[{"stat": "maximum Life", "min": 80}], category="ring", league="Standard",
        build_id="b1", slot="Ring 1", pob_metric="TotalEHP", top=5)
    assert "worse than your current Ring 1" in out["verdict"]
    scores = [r["score"] for r in out["ranked"]]
    assert scores == sorted(scores, reverse=True) and scores[0] == -40
    assert all("score_per_divine" not in r and "value_x" not in r for r in out["ranked"])
    assert out["ranked"][0]["why"].startswith("worse than your current item (TotalEHP -40)")


def test_value_rank_never_divides_a_loss_by_the_price():
    from poe2mcp.trade import value as tv

    rows = [{"score": -100, "divine": 3}, {"score": -50, "divine": 0.0025},
            {"score": 30, "divine": 1, "score_per_divine": 30}]
    assert [r["score"] for r in tv.rank(rows, 3)] == [30, -50, -100]


def test_value_scoring_weights_multiply_and_missing_stats_cost():
    """CR4-4: a user weight replaced the 100/min scale (fire res weight 2 counted 60 points,
    less than unweighted), and life 140 with no resistance outscored an item meeting both."""
    from poe2mcp.trade import value as tv

    life = {"id": "L", "text": "+# to maximum Life", "min": 70}
    fire = {"id": "F", "text": "+#% total to Fire Resistance", "min": 30, "weight": 2}
    both = tv.score_listing({"L": 70, "F": 30}, [life, fire])
    assert both["score"] == 300                                   # 100 + 2 x 100
    assert tv.stat_points(fire, 30) > tv.stat_points(dict(fire, weight=None), 30)
    only_life = tv.score_listing({"L": 140}, [life, dict(fire, weight=None)])
    assert only_life["score"] < tv.score_listing({"L": 70, "F": 30}, [life, dict(fire, weight=None)])["score"]
    assert only_life["missing"] == ["+#% total to Fire Resistance (min 30)"]   # not "0%"
    capped = {"id": "L", "text": "+# to maximum Life", "max": 50}
    over = tv.score_listing({"L": 200}, [capped])
    assert over["score"] == 0 and over["missing"] == ["+200 to maximum Life (max 50)"]


def test_value_craft_note_respects_corruption_and_affix_side():
    """R4-S05: a corrupted helmet with an open suffix ranked first with 'craft it', and a
    missing prefix stat was offered for an open suffix."""
    from poe2mcp.trade import value as tv

    fire = {"id": "F", "text": "+#% total to Fire Resistance", "min": 30}
    row = {"missing": ["+#% total to Fire Resistance (min 30)"], "missing_ids": [fire],
           "open": {"prefix": 0, "suffix": 1}, "corrupted": True}
    assert "corrupted: cannot be crafted" in tv.why(row) and row["craftable"] is False
    row = {"missing": ["x"], "missing_ids": [fire], "open": {"prefix": 1, "suffix": 0}}
    assert "is a suffix: cannot be crafted here" in tv.why(row) and row["craftable"] is False
    row = {"missing": ["x"], "missing_ids": [fire], "open": {"prefix": 0, "suffix": 1}}
    assert tv.why(row).endswith("craft it") and row["craftable"] is True


async def test_trade_find_value_required_stat_and_full_matches(tools, env):
    """R4-S07: movement speed (a must-have) was relaxed away by the n-1-of-n step; R4-S05:
    the cheapest full match and its price were not shown."""
    bodies = _value_env(env)
    out = await tools["trade_find_value"](
        stats=[{"stat": "#% increased Movement Speed", "min": 25},
               {"stat": "maximum Life", "min": 60}, {"stat": "fire resistance", "min": 30}],
        category="boots", league="Standard")
    ms = "explicit.stat_2250533757"
    assert [f["id"] for f in bodies[1]["stats"][0]["filters"]] == [ms]          # AND: MS kept
    assert bodies[1]["stats"][1]["type"] == "count" and bodies[1]["stats"][1]["value"] == {"min": 1}
    assert ms not in [f["id"] for f in bodies[1]["stats"][1]["filters"]]
    assert [f["id"] for f in bodies[2]["stats"][0]["filters"]] == [
        ms, "pseudo.pseudo_number_of_empty_affix_mods"]
    assert "Movement Speed" in out["required"]
    assert out["full_matches"]["total"] == 3
    assert [x["divine"] for x in out["full_matches"]["cheapest"]] == [1, 2, 4]
    # required: false relaxes it like any other stat
    bodies.clear()
    await tools["trade_find_value"](
        stats=[{"stat": "#% increased Movement Speed", "min": 25, "required": False},
               {"stat": "maximum Life", "min": 60}], category="boots", league="Standard")
    assert bodies[1]["stats"][0]["type"] == "count"


async def test_price_check_item_default_budget_is_two_searches(tools, env):
    """R4-S02: one price check silently spent 3 searches; pricing 4 items hit the lock."""
    from test_trade_query import S5_CHEST

    search = _search_route(env, totals=[0, 2, 7], headers={})
    env.get(url__startswith=f"{API}/fetch/").mock(side_effect=_fetch_side_effect)
    out = await tools["price_check_item"](S5_CHEST, league="Standard", limit=5, buyout="any")
    assert search.call_count == 2 and out["query_used"].startswith("attempt 2 (max 2)")
    assert out["more"]["searches"] == 1 and out["more"]["would_loosen"][0].startswith("drop ")
    assert "max_searches=3" in out["more"]["how"]
    n = search.call_count
    await tools["price_check_item"](S5_CHEST, league="Standard", limit=5, buyout="any",
                                    max_searches=1)
    assert search.call_count == n + 1


async def test_trade_search_item_text_unresolved_group_spends_no_search(tools, env):
    """CR4: unresolved group stats were dropped silently and the search sent anyway."""
    search = _search_route(env)
    out = await tools["trade_search"](item_text=_fx_item("ee2_rare_ring_adv.txt"),
                                      league="Standard",
                                      groups=[{"type": "count", "min": 1,
                                               "stats": [{"stat": "zzqx nonsense"}]}])
    assert out["unresolved"] == [{"stat": "zzqx nonsense"}] and search.call_count == 0
