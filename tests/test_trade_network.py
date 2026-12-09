"""Live smoke tests against pathofexile.com trade2 (run with: uv run pytest -m network).

Cost per run: up to 2 trade-data requests (0 when cached), 1 search, 1 fetch.
"""

import pytest

from poe2mcp import http, ratelimit
from poe2mcp.tools import trade as trade_tools
from poe2mcp.trade import client as tc

pytestmark = pytest.mark.network


@pytest.fixture(autouse=True)
async def fresh_client(monkeypatch):
    # pytest-asyncio gives each test its own event loop; the shared HttpClient's connection pool
    # would otherwise hold sockets bound to the previous (closed) loop.
    c = http.HttpClient()
    monkeypatch.setattr(http, "_CLIENT", c)
    yield
    await c.aclose()


class _Collector:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


async def test_live_data_leagues_and_stats():
    leagues = [lg["id"] for lg in await tc.leagues()]
    assert "Standard" in leagues
    idx = await tc.stat_index()
    assert idx.match("+37% to Cold Resistance").stat_id == "explicit.stat_4220027924"
    assert idx.has("pseudo.pseudo_total_life")
    print("leagues:", leagues, "default:", tc.pick_default_league(await tc.leagues()))


async def test_live_trade_search_one_fetch():
    c = _Collector()
    trade_tools.register(c)
    out = await c.tools["trade_search"](stats=[{"stat": "maximum Life", "min": 50}],
                                        category="accessory.ring", league="Standard",
                                        limit=1, currency="")
    print("session cookie used:", tc._poesessid() is not None)
    print("result:", {k: out.get(k) for k in ("error", "http_status", "total", "url", "price")})
    print("listings:", out.get("listings"))
    print("budget:", out.get("budget"))
    for p in ("trade-search", "trade-fetch"):
        print(p, "limiter rules after headers:", ratelimit.get_limiter("trade", p).status()["rules"])
    if out.get("http_status") in (401, 403):
        pytest.fail(f"search refused without login: {out}")
    assert "error" not in out, out
    assert out["total"] > 0 and len(out["listings"]) == 1
    # budget is a compact one-line string by default (full dict only with verbose output)
    assert "search" in str(out["budget"])
