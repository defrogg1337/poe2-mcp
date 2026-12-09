"""prices.api against recorded poe.ninja responses (respx; no network)."""

import json
from datetime import date
from pathlib import Path

import httpx
import pytest

from poe2mcp import config, http
from poe2mcp.prices import api, exchange, match, ninja, sources

FX = Path(__file__).parent / "fixtures" / "prices"
NINJA = "https://poe.ninja/poe2/api"
DATE = {"date": "Tue, 08 Dec 2026 10:00:00 GMT"}
EMPTY = {"core": {"items": [], "rates": {}, "primary": "chaos", "secondary": "divine"},
         "lines": [], "items": []}


def _fx(name):
    return json.loads((FX / name).read_text(encoding="utf-8"))


class _NoLimit:
    async def acquire(self):
        return 0.0

    def update_from_headers(self, headers):
        pass

    def penalize(self, seconds):
        pass


@pytest.fixture
def env(tmp_path, monkeypatch, respx_mock):
    # League-start caveats depend on the date: pin it (3 days before the 1.0 launch).
    monkeypatch.setattr(sources, "_today", lambda: date(2026, 12, 8))
    monkeypatch.setattr(config, "STATE_DB", tmp_path / "state.db")
    monkeypatch.setattr(http, "_CLIENT", http.HttpClient(use_cache=False))
    monkeypatch.setattr(http, "get_limiter", lambda *a, **k: _NoLimit())
    api.clear_memo()
    respx_mock.get(f"{NINJA}/data/index-state").mock(
        return_value=httpx.Response(200, json=_fx("ninja_index_state.json"), headers=DATE))
    by_type = {"Currency": "ninja_currency.json", "Ritual": "ninja_ritual.json",
               "Runes": "ninja_runes.json"}

    def overview(request):
        t = request.url.params["type"]
        body = _fx(by_type[t]) if t in by_type else EMPTY
        return httpx.Response(200, json=body, headers=DATE)

    route = respx_mock.get(f"{NINJA}/economy/exchange/current/overview").mock(side_effect=overview)
    # GGG currency-exchange hours: unpublished unless a test says otherwise
    respx_mock.get(url__startswith=exchange.URL).mock(return_value=httpx.Response(404))
    yield respx_mock, route
    api.clear_memo()


def test_pick_challenge_league():
    items = [{"name": "HC Forbidden Rites", "hardcore": True}, {"name": "Standard"},
             {"name": "SSF Forbidden Rites"}, {"name": "X (PL1)", "private": True},
             {"name": "Forbidden Rites"}, {"name": "Runes of Aldur"}]
    assert ninja.pick_challenge_league(items) == "Forbidden Rites"
    assert ninja.pick_challenge_league([{"name": "Standard"}, {"name": "Hardcore"}]) is None


async def test_current_league_auto_and_override(env):
    assert await api.current_league() == "Forbidden Rites"
    api.set_league("Runes of Aldur")
    assert await api.current_league() == "Runes of Aldur"
    api.set_league(None)
    assert await api.current_league() == "Forbidden Rites"


async def test_leagues_fallback_when_index_state_fails(env):
    mock, _ = env
    mock.get(f"{NINJA}/data/index-state").mock(return_value=httpx.Response(500))
    mock.get(f"{NINJA}/economy/leagues").mock(
        return_value=httpx.Response(200, json=_fx("ninja_leagues.json")))
    assert await api.current_league() == "Forbidden Rites"


async def test_price_of_divine(env):
    p = await api.price_of("Divine Orb")
    assert p["name"] == "Divine Orb" and p["match"] == "exact"
    assert p["divine"] == 1
    assert p["exalted"] == pytest.approx(358.6)
    assert p["chaos"] == pytest.approx(10.45)
    assert p["volume"] > 0 and p["change_7d"] is not None
    assert p["source"] == "poe.ninja" and p["fetched_at"] == "2026-12-08T10:00:00Z"
    assert p["league"] == "Forbidden Rites"


async def test_exalted_and_greater_exalted_differ(env):
    ex = await api.price_of("Exalted Orb")
    gex = await api.price_of("Greater Exalted Orb")
    assert ex["name"] == "Exalted Orb" and gex["name"] == "Greater Exalted Orb"
    assert ex["divine"] == pytest.approx(0.002789)
    assert ex["exalted"] == pytest.approx(1.0, rel=1e-3)
    assert gex["divine"] != ex["divine"]


async def test_hinted_category_searched_first(env):
    _, route = env
    p = await api.price_of("Omen of Chance")
    assert p["category"] == "Ritual"
    assert [c.request.url.params["type"] for c in route.calls] == ["Ritual"]


async def test_unknown_item_scans_all_categories_then_none(env):
    _, route = env
    assert await api.price_of("Headhunter") is None
    assert len(route.calls) == len(ninja.TYPES)


async def test_overview_is_memoised(env):
    _, route = env
    await api.price_of("Divine Orb")
    await api.price_of("Chaos Orb")
    assert len(route.calls) == 1


async def test_convert(env):
    r = await api.convert(10, "chaos", "exalted")
    assert r["from"] == "Chaos Orb" and r["to"] == "Exalted Orb"
    assert r["result"] == pytest.approx(10 * 0.09571 / 0.002789, rel=1e-3)
    d = await api.convert(2, "div", "chaos")
    assert d["result"] == pytest.approx(20.9)  # core rate, same as price_check
    with pytest.raises(LookupError):
        await api.convert(1, "Headhunter", "divine")


async def test_history_from_details(env):
    mock, _ = env
    det = mock.get(f"{NINJA}/economy/exchange/current/details").mock(
        return_value=httpx.Response(200, json=_fx("ninja_details_alch.json"), headers=DATE))
    h = await api.history("Orb of Alchemy", days=3)
    assert det.calls.last.request.url.params["id"] == "orb-of-alchemy"
    assert set(h["pairs"]) == {"divine", "exalted", "chaos"}
    pts = h["pairs"]["divine"]
    assert len(pts) == 3 and pts[0]["date"] < pts[-1]["date"] == "2026-12-07"
    assert pts[-1]["rate"] == pytest.approx(0.004647)


def test_parse_overview_handles_empty_category():
    assert api.parse_overview(EMPTY, "L", "Omens", None) == []


def test_parse_overview_non_divine_primary():
    data = {"core": {"primary": "chaos", "rates": {"divine": 0.1, "exalted": 30}},
            "lines": [{"id": "x", "primaryValue": 5}], "items": [{"id": "x", "name": "X"}]}
    (e,) = api.parse_overview(data, "L", "Currency", None)
    assert e.value_in("chaos") == 5 and e.value_in("divine") == pytest.approx(0.5)
    assert e.value_in("exalted") == 150


async def test_tools_price_check_and_rates(env):
    from mcp.server.mcpserver import MCPServer

    from poe2mcp.tools import prices as tools

    srv = MCPServer(name="t")
    tools.register(srv)

    async def call(name, args):
        res = await srv.call_tool(name, args)
        return json.loads(res.content[0].text)

    p = await call("price_check", {"name": "div"})
    assert p["name"] == "Divine Orb" and p["divine"] == 1 and p["confidence"] == "high"
    r = await call("currency_rates", {"top": 5})
    assert r["divine"] == {"exalted": 358.6, "chaos": 10.45}
    assert len(r["items"]) == 5 and r["items"][0]["volume_divine"] >= r["items"][-1]["volume_divine"]
    info = await call("league_info", {"set_league": "Runes of Aldur"})
    assert info["current"] == "Runes of Aldur" and info["mode"] == "pinned by user"
    info = await call("league_info", {"set_league": "auto"})
    assert info["current"] == "Forbidden Rites" and "Ritual" in info["categories"]
    miss = await call("price_check", {"name": "Headhunter"})
    assert miss["found"] is False and "divine" not in miss
    assert miss["try"]["tool"].startswith("price_check_item")
    assert p["found"] is True


async def test_tool_price_check_never_substitutes(env):
    from mcp.server.mcpserver import MCPServer

    from poe2mcp.tools import prices as tools

    srv = MCPServer(name="t")
    tools.register(srv)

    async def call(name, args):
        return json.loads((await srv.call_tool(name, args)).content[0].text)

    typo = await call("price_check", {"name": "Omen of Chanse"})
    assert typo["found"] is False and "divine" not in typo
    assert typo["candidates"][0] == "Omen of Chance"
    absent = await call("price_check", {"name": "Perfect Essence of Haste"})
    assert absent["found"] is False and "not on poe.ninja" in absent["message"]
    assert absent["try"]["tool"] == "trade_exchange_rate"
    assert absent["try"]["args"] == {"have": "divine", "want": "Perfect Essence of Haste"}


async def test_tool_currency_rates_sort_and_thin(env):
    from mcp.server.mcpserver import MCPServer

    from poe2mcp.tools import prices as tools

    srv = MCPServer(name="t")
    tools.register(srv)

    async def call(name, args):
        return json.loads((await srv.call_tool(name, args)).content[0].text)

    by_value = await call("currency_rates", {"category": "Ritual", "top": 60, "sort": "value"})
    prices = [i["divine"] for i in by_value["items"]]
    assert prices == sorted(prices, reverse=True) and by_value["sort"] == "value"
    rows = {i["name"]: i for i in by_value["items"]}
    assert rows["Omen of Light"].get("thin") is None             # 6471 div/day
    assert rows["Omen of the Liege"]["thin"] is True             # 0.016 div/day
    assert "0.5 divine" in by_value["thin_rule"] and "3 units/day" in by_value["thin_rule"]
    # thin follows the stated rule exactly: volume < 0.5 div/day or units_day < 3
    for r in by_value["items"]:
        expect = r["volume_divine"] < 0.5 or (r["units_day"] is not None and r["units_day"] < 3)
        assert bool(r.get("thin")) == expect, r
        assert r["units_day"] == pytest.approx(r["volume_divine"] / r["divine"], rel=1e-2)          # both sides rounded
    by_volume = await call("currency_rates", {"category": "Ritual", "top": 3})
    assert by_volume["items"][0]["volume_divine"] >= by_volume["items"][-1]["volume_divine"]
    # allowed values are in the schema (enum); a wrong one is rejected before the tool runs
    with pytest.raises(Exception, match="volume"):
        await call("currency_rates", {"sort": "price"})


def _cx_dump(league, ex_volume, div_volume=100):
    div, ex = exchange.METADATA["divine"], exchange.METADATA["exalted"]
    return {"next_change_id": 0, "markets": [{
        "league": league, "market_pair": [div, ex],
        "volume_traded": {div: div_volume, ex: ex_volume},
        "lowest_ratio": {div: 1, ex: 800}, "highest_ratio": {div: 1, ex: 1200}}]}


async def test_tool_currency_rates_flags_ninja_vs_ggg_disagreement(env):
    """R3-A #32: ninja 576 vs GGG last hour 1343 ex/div side by side, no comment. Now the
    divine rate is cross-checked by default and a > 1.5x spread is flagged."""
    from mcp.server.mcpserver import MCPServer

    from poe2mcp.tools import prices as tools

    mock, _ = env
    mock.get(url__startswith=exchange.URL).mock(
        return_value=httpx.Response(200, json=_cx_dump("Forbidden Rites", 100_000)))
    srv = MCPServer(name="t")
    tools.register(srv)
    r = json.loads((await srv.call_tool("currency_rates", {"top": 3})).content[0].text)
    chk = r["divine_rate_check"]
    assert chk["exalted_per_divine"] == {"poe.ninja": 358.6, "ggg_cx": 1000}
    assert chk["sources_disagree"] is True and chk["spread"] == pytest.approx(2.79, abs=0.01)
    assert chk["closest_to_real_trade"] == "ggg_cx"
    assert r["ggg_cx"]["exalted"]["low"] == 800 and "league_note" not in chk
    assert r["ggg_cx"]["exalted"]["hours"] == 6        # a 6-hour window, not one hour
    off = json.loads((await srv.call_tool("currency_rates", {"top": 3, "include_ggg": False}))
                     .content[0].text)
    assert off["divine_rate_check"]["sources_disagree"] is None
    assert "include_ggg=False" in off["divine_rate_check"]["unavailable"][0]


async def test_tool_price_history_divine_gets_ggg_hours(env):
    """R3-A #33: price_history('Divine Orb', ggg_hours=6) silently had no GGG block."""
    from mcp.server.mcpserver import MCPServer

    from poe2mcp.tools import prices as tools

    mock, _ = env
    mock.get(f"{NINJA}/economy/exchange/current/details").mock(
        return_value=httpx.Response(200, json=_fx("ninja_details_alch.json"), headers=DATE))
    mock.get(url__startswith=exchange.URL).mock(
        return_value=httpx.Response(200, json=_cx_dump("Forbidden Rites", 50_000)))
    srv = MCPServer(name="t")
    tools.register(srv)
    h = json.loads((await srv.call_tool("price_history", {"name": "Divine Orb", "days": 3,
                                                           "ggg_hours": 2})).content[0].text)
    assert len(h["ggg_hourly"]) == 2 and h["ggg_hourly"][0]["avg"] == 500
    assert "exalted per 1 divine" in h["ggg_hourly_note"]
    mock.get(url__startswith=exchange.URL).mock(return_value=httpx.Response(404))
    api.clear_memo()
    empty = json.loads((await srv.call_tool("price_history", {"name": "Divine Orb", "days": 3,
                                                               "ggg_hours": 1})).content[0].text)
    assert empty["ggg_hourly"] == [] and "no data" in empty["ggg_hourly_note"]


# --- fix wave F5 -------------------------------------------------------------------------------

def _tools():
    from mcp.server.mcpserver import MCPServer

    from poe2mcp.tools import prices as tools

    srv = MCPServer(name="t")
    tools.register(srv)

    async def call(name, args):
        return json.loads((await srv.call_tool(name, args)).content[0].text)

    return call


# Essences as poe.ninja lists them when only the top tier trades (A12-1: live 2026-12-08).
ESSENCES = {
    "core": {"primary": "divine", "rates": {"exalted": 358.6, "chaos": 10.45}},
    "items": [{"id": "perfect-essence-of-the-mind", "name": "Perfect Essence of the Mind",
               "detailsId": "perfect-essence-of-the-mind", "image": "/a/ManaEssence.png"},
              {"id": "greater-essence-of-ice", "name": "Greater Essence of Ice",
               "image": "/a/ColdEssence.png"},
              {"id": "essence-of-haste", "name": "Essence of Haste", "image": "/a/SpeedEssence.png"}],
    "lines": [{"id": "perfect-essence-of-the-mind", "primaryValue": 1.537, "volumePrimaryValue": 40},
              {"id": "greater-essence-of-ice", "primaryValue": 0.02, "volumePrimaryValue": 3},
              {"id": "essence-of-haste", "primaryValue": 0.001, "volumePrimaryValue": 2}],
}


@pytest.fixture
def essences(env):
    mock, route = env
    by_type = {"Currency": "ninja_currency.json", "Ritual": "ninja_ritual.json",
               "Runes": "ninja_runes.json"}

    def overview(request):
        t = request.url.params["type"]
        body = ESSENCES if t == "Essences" else _fx(by_type[t]) if t in by_type else EMPTY
        return httpx.Response(200, json=body, headers=DATE)

    route.mock(side_effect=overview)
    details = mock.get(f"{NINJA}/economy/exchange/current/details").mock(
        return_value=httpx.Response(200, json=_fx("ninja_details_alch.json"), headers=DATE))
    return details


async def test_base_tier_name_never_gets_another_tiers_price(essences):
    """A12-1: 'Essence of the Mind' was answered with the Perfect price (found=true)."""
    call = _tools()
    p = await call("price_check", {"name": "Essence of the Mind"})
    assert p["found"] is False and "divine" not in p and "exalted" not in p
    assert p["candidates"][0] == "Perfect Essence of the Mind"
    assert "other tiers" in p["message"]
    assert (await api.price_of("Essence of the Mind"))["match"] == "other_tier"
    ice = await call("price_check", {"name": "Essence of Ice"})
    assert ice["found"] is False and ice["candidates"][0] == "Greater Essence of Ice"
    with pytest.raises(LookupError):
        await api.convert(1, "Essence of the Mind", "divine")
    # the exact tier is still priced
    perfect = await call("price_check", {"name": "Perfect Essence of the Mind"})
    assert perfect["found"] is True and perfect["divine"] == pytest.approx(1.537)


async def test_price_history_refuses_other_tier(essences):
    call = _tools()
    h = await call("price_history", {"name": "Essence of the Mind", "days": 3})
    assert h["found"] is False and h["candidates"][0] == "Perfect Essence of the Mind"
    assert "pairs" not in h and not essences.calls        # no details request for a wrong item


def test_no_partial_match_adds_a_tier_word():
    """All tiered names of the Currency/Runes fixtures, tier word stripped, with the base tier
    removed from the list: the match may never be a safe one that adds a tier (audit: 37 cases)."""
    pool = [e for f, c in (("ninja_currency.json", "Currency"), ("ninja_runes.json", "Runes"))
            for e in api.parse_overview(_fx(f), "L", c, None)]
    checked = 0
    for e in pool:
        words = e.name.split()
        if words[0].lower() not in match.TIER_WORDS:
            continue
        query = " ".join(words[1:])
        items = [x for x in pool if match.normalize(x.name) != match.normalize(query)]
        m = match.best_match(query, items)
        checked += 1
        if m and m.confidence in match.SAFE:
            added = set(match.normalize(m.item.name).split()) - set(match.normalize(query).split())
            assert not added & match.TIER_WORDS, (query, m.item.name)
    assert checked >= 10


def _cx_tiers(league):
    div = exchange.METADATA["divine"]
    base = "Metadata/Items/Currency/CurrencyAddModToRare"

    def market(item, item_vol, div_vol):
        return {"league": league, "market_pair": [item, div],
                "volume_traded": {item: item_vol, div: div_vol},
                "lowest_ratio": {item: 1, div: 1}, "highest_ratio": {item: 1, div: 1}}

    # Exalted ~0.0005 div, Perfect Exalted ~0.5 div: 1000x apart, as in the audit dump.
    return {"next_change_id": 0, "markets": [market(base, 20_000, 10),
                                             market(base + "3", 20, 10)]}


async def test_price_history_ggg_uses_the_tiers_own_metadata(env):
    """A12-2: poe.ninja's art stem is shared by Exalted/Greater/Perfect Exalted Orb; the CX row
    of the base tier (1000x cheaper) was reported for Perfect Exalted Orb."""
    if exchange.metadata_id("Perfect Exalted Orb") is None:
        pytest.skip("game.db not installed")
    mock, _ = env
    mock.get(f"{NINJA}/economy/exchange/current/details").mock(
        return_value=httpx.Response(200, json=_fx("ninja_details_alch.json"), headers=DATE))
    mock.get(url__startswith=exchange.URL).mock(
        return_value=httpx.Response(200, json=_cx_tiers("Forbidden Rites")))
    h = await _tools()("price_history", {"name": "Perfect Exalted Orb", "days": 2, "ggg_hours": 1})
    assert h["ggg_hourly"][0]["avg"] == pytest.approx(0.5)
    assert "CurrencyAddModToRare3" in h["ggg_hourly_note"]


async def test_price_history_ggg_no_shared_art_fallback(env, monkeypatch):
    """Without a game-data id, a shared art stem must not resolve to the base tier's market."""
    mock, _ = env
    monkeypatch.setattr(exchange, "metadata_id", lambda name: None)
    mock.get(f"{NINJA}/economy/exchange/current/details").mock(
        return_value=httpx.Response(200, json=_fx("ninja_details_alch.json"), headers=DATE))
    cx = mock.get(url__startswith=exchange.URL).mock(
        return_value=httpx.Response(200, json=_cx_tiers("Forbidden Rites")))
    h = await _tools()("price_history", {"name": "Perfect Exalted Orb", "days": 2, "ggg_hours": 1})
    assert h["ggg_hourly"] == [] and "shared by several tiers" in h["ggg_hourly_note"]
    assert not cx.calls


async def test_standard_prices_near_launch_carry_league_note(env, monkeypatch):
    """A28-4 / A12-8: Standard prices were 'high' confidence with no league-start warning."""
    mock, _ = env
    mock.get(f"{NINJA}/economy/exchange/current/details").mock(
        return_value=httpx.Response(200, json=_fx("ninja_details_alch.json"), headers=DATE))
    call = _tools()
    p = await call("price_check", {"name": "Divine Orb", "league": "Standard"})
    assert p["found"] is True and p["confidence"] == "medium"
    assert "do not carry over to the 1.0 league" in p["league_note"]
    h = await call("price_history", {"name": "Exalted Orb", "league": "Standard", "days": 2})
    assert "league_note" in h and h["confidence"] == "medium"
    # first week after a launch: any league's prices swing
    monkeypatch.setattr(sources, "_today", lambda: date(2026, 12, 13))
    api.clear_memo()
    q = await call("price_check", {"name": "Divine Orb"})
    assert q["confidence"] == "medium" and "launched on 2026-12-11" in q["league_note"]
    # far from any launch, a challenge league answer stays confident and un-noted
    monkeypatch.setattr(sources, "_today", lambda: date(2026, 9, 1))
    r = await call("price_check", {"name": "Divine Orb"})
    assert r["confidence"] == "high" and "league_note" not in r


async def test_thin_price_is_low_confidence(env):
    """A28-8: 'high (thinly traded)' contradicted the thin rule."""
    p = await _tools()("price_check", {"name": "Omen of the Liege"})
    assert p["thin"] is True and p["confidence"] == "low"


async def test_empty_league_is_named(env, monkeypatch):
    """A12-7: an empty league (launch day / dead pin) was reported as 'item not on poe.ninja'."""
    mock, route = env
    route.mock(return_value=httpx.Response(200, json=EMPTY, headers=DATE))
    p = await _tools()("price_check", {"name": "Divine Orb", "league": "Fresh League"})
    assert p["found"] is False and "no price data for league 'Fresh League'" in p["message"]


async def test_russian_name_makes_no_request(env):
    """A28-7: a Russian name fetched an unrelated category and pointed to trade_search."""
    _, route = env
    p = await _tools()("price_check", {"name": "Знамение великого возвышения"})
    assert p["found"] is False and "English" in p["message"] and not route.calls


async def test_transport_errors_are_structured(env):
    """A30-1: httpx.ConnectError escaped every price tool as 'Error executing tool X'."""
    mock, route = env
    route.mock(side_effect=httpx.ConnectError("network down"))
    mock.get(f"{NINJA}/data/index-state").mock(side_effect=httpx.ConnectError("network down"))
    mock.get(f"{NINJA}/economy/leagues").mock(side_effect=httpx.ConnectError("network down"))
    call = _tools()
    for name, args in (("price_check", {"name": "Divine Orb", "league": "Standard"}),
                       ("price_history", {"name": "Divine Orb", "league": "Standard"}),
                       ("currency_rates", {"league": "Standard"}),
                       ("league_info", {})):
        out = await call(name, args)
        assert out["ok"] is False and "Error" in out["error"], (name, out)
        assert "retry" in out["hint"], name


async def test_empty_league_lookup_stops_after_currency(env):
    """CR7-6: on launch day (league listed, no data) find() walked all 14 categories — ~26 s
    at the poe.ninja budget before every trade tool's price conversion. One request now."""
    mock, route = env
    route.mock(return_value=httpx.Response(200, json=EMPTY, headers=DATE))
    assert await api.price_of("Gnawed Jawbone", "Fresh League") is None
    assert len(route.calls) == 2                    # Abyss (hinted) + Currency, then stop
    with pytest.raises(LookupError, match="no price data for league 'Fresh League'"):
        await api.convert(1, "divine", "exalted", "Fresh League")
    with pytest.raises(LookupError):
        await api.convert(1, "chaos", "divine", "Fresh League")
    assert len(route.calls) == 2                    # the empty Currency overview is memoised


async def test_metadata_id_cache_follows_game_db(monkeypatch, tmp_path):
    """CR7-3: a missing game.db was cached as 'no metadata' for the process lifetime."""
    from poe2mcp.data.repo import GameRepo

    path = tmp_path / "game.db"
    monkeypatch.setattr(config, "GAME_DB", path)
    exchange.reset_cache()
    assert exchange.metadata_id("Perfect Exalted Orb") is None
    repo = GameRepo(path)
    repo.conn.execute("INSERT INTO base_items(id, name, item_class, release_state) VALUES "
                      "('Metadata/Items/Currency/CurrencyAddModToRare3', 'Perfect Exalted Orb', "
                      "'StackableCurrency', 'released')")
    repo.conn.commit()
    repo.close()
    assert exchange.metadata_id("Perfect Exalted Orb") == "Metadata/Items/Currency/CurrencyAddModToRare3"
    exchange.reset_cache()


async def test_ggg_window_is_volume_weighted_and_flags_thin_hours(env):
    """R4-S08: the last hour (82 div traded at ~2x the market) set the headline rate. The
    6-hour VWAP of the GGG dumps agrees with the market; the thin hour is flagged."""
    mock, _ = env
    now = 1_765_000_000.0
    last = exchange.latest_hour_id(now)
    vols = {last: (82, 82 * 2400), last - 3600: (500, 500 * 1200), last - 7200: (600, 600 * 1210),
            last - 3 * 3600: (400, 400 * 1190), last - 4 * 3600: (300, 300 * 1205),
            last - 5 * 3600: (2, 2 * 5000)}

    def dump(request):
        hour = int(request.url.path.rsplit("/", 1)[1])
        if hour not in vols:
            return httpx.Response(404)
        d, e = vols[hour]
        return httpx.Response(200, json=_cx_dump("Standard", e, div_volume=d))
    mock.get(url__startswith=exchange.URL).mock(side_effect=dump)
    w = await sources.ggg_window("Standard", "divine", "exalted", now=now)
    total_d = sum(d for d, _ in vols.values())
    assert w["rate"] == pytest.approx(sum(e for _, e in vols.values()) / total_d)
    assert 1200 < w["rate"] < 1400 and w["hours"] == 6 and w["thin_hours"] == 1
    assert w["last_hour"]["rate"] == 2400 and "thin" not in w
    assert "a few trades" in w["last_hour"]["note"]
    check = sources.compare({"ggg_cx": w["rate"], "poe.ninja": 1206}, "Standard")
    assert check["closest_to_real_trade"] == "ggg_cx" and check["sources_disagree"] is False


async def test_price_check_flags_a_volatile_price(env, monkeypatch):
    """R4-S08: Divine Orb +199% in 7 days kept 'medium/high' confidence with no flag."""
    real = api.price_of
    change = [12.0]

    async def moved(name, league=None, category=None):
        p = await real(name, league, category)
        return dict(p, change_7d=change[0]) if p else p
    monkeypatch.setattr(api, "price_of", moved)
    calm = await _tools()("price_check", {"name": "Exalted Orb"})
    assert calm["confidence"] == "high" and "volatile" not in calm
    change[0] = 199.0
    p = await _tools()("price_check", {"name": "Exalted Orb"})
    assert p["volatile"] is True and p["change_7d"] == 199.0 and "+199%" in p["volatility_note"]
    assert p["confidence"] == "medium"


def test_price_history_trend_flags_a_week_long_move():
    """R4-S08: the ex pair went 398 -> 1206 in a week; price_history had no trend summary."""
    from poe2mcp.tools.prices import _trend

    pts = [{"date": f"2026-12-0{d}", "rate": r, "volume": 1}
           for d, r in enumerate([400, 398, 402, 410, 600, 900, 1100, 1206], start=1)]
    t = _trend({"exalted": pts})
    assert t["volatile"] is True and t["days"] == 7 and t["change_pct"] == pytest.approx(201.5)
    calm = _trend({"exalted": [dict(p, rate=400 + i) for i, p in enumerate(pts)]})
    assert "volatile" not in calm
