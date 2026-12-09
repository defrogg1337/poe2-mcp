"""Live smoke tests: poe.ninja and GGG currency exchange still answer in the shapes we parse.

Run with `uv run pytest -m network tests/test_prices_network.py`. No account/cookie requests here.
"""

import pytest

from poe2mcp import http
from poe2mcp.prices import api, exchange, ninja

pytestmark = pytest.mark.network


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setattr(http, "_CLIENT", http.HttpClient(use_cache=False))
    api.clear_memo()
    yield
    api.clear_memo()


async def test_ninja_league_and_prices(live):
    leagues = await ninja.leagues()
    assert any(lg["name"] == "Standard" for lg in leagues)
    league = await api.current_league()  # challenge league, or Standard between leagues
    assert league
    div = await api.price_of("Divine Orb", league)
    assert div["divine"] == 1 and div["chaos"] > 0 and div["exalted"] > 1
    ex = await api.price_of("Exalted Orb", league)
    gex = await api.price_of("Greater Exalted Orb", league)
    assert ex["name"] == "Exalted Orb" and gex["name"] == "Greater Exalted Orb"
    assert ex["exalted"] == pytest.approx(1.0, rel=0.05)
    assert len(await api.overview("Currency", league)) > 10


async def test_ggg_currency_exchange_last_hour(live):
    league = await api.current_league()
    hour = exchange.latest_hour_id()
    dump = await exchange.fetch_hour(hour) or await exchange.fetch_hour(hour - 3600)
    assert dump and dump["markets"]
    s = exchange.pair_summary(dump["markets"], league, exchange.METADATA["divine"],
                              exchange.METADATA["exalted"])
    assert s and s["avg"] > 10
