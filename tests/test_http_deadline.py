"""CR1-02 / CR1-03: one wait deadline per request() call; batch crawls pace instead of failing."""

import httpx
import pytest
import respx

from poe2mcp import config, http
from poe2mcp.data.ingest import fetch
from poe2mcp.data.weights import poe2db
from poe2mcp.http import HttpClient, RateLimited
from poe2mcp.ratelimit import BATCH_MAX_WAIT_S, Limiter
from poe2mcp.sources import Policy


class FakeClock:
    def __init__(self, t=1_000_000.0):
        self.t = t
        self.slept = []

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.slept.append(s)
        self.t += s


@pytest.fixture(autouse=True)
def cache_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_DB", tmp_path / "http_cache.db")


@pytest.fixture
def clk(monkeypatch):
    c = FakeClock()
    monkeypatch.setattr(http, "_monotonic", c)          # the call deadline runs on the same clock
    return c


def _use(monkeypatch, lim):
    monkeypatch.setattr(http, "get_limiter", lambda *a, **k: lim)
    return lim


class _Recorder:
    async def acquire(self):
        return 0.0

    def update_from_headers(self, headers):
        pass

    def penalize(self, seconds):
        pass


# -- CR1-02 ---------------------------------------------------------------------------------
@respx.mock
async def test_429_retries_share_one_wait_budget(clk, monkeypatch):
    _use(monkeypatch, Limiter("poe-ninja", Policy("p", ((100, 10, 0),)), clock=clk, sleep=clk.sleep))
    route = respx.get("https://poe.ninja/poe2/api/x").mock(
        return_value=httpx.Response(429, headers={"retry-after": "20"}))
    c = HttpClient(use_cache=False)
    with pytest.raises(RateLimited) as ei:
        await c.get("poe-ninja", "https://poe.ninja/poe2/api/x", max_wait=30)
    # 1st send; wait 20 s (fits in 30) and resend; the second 20 s penalty does not fit in the
    # 10 s left. A fresh 30 s per retry sent a third request.
    assert route.call_count == 2
    assert sum(clk.slept) == pytest.approx(20, abs=0.5)
    assert ei.value.retry_after_s == pytest.approx(20, abs=0.5)
    await c.aclose()


@respx.mock
async def test_redirect_hops_share_one_wait_budget(clk, monkeypatch):
    _use(monkeypatch, Limiter("poe-ninja", Policy("p", ((1, 20, 0),)), clock=clk, sleep=clk.sleep))
    respx.get("https://poe.ninja/a").mock(
        return_value=httpx.Response(302, headers={"location": "https://poe.ninja/b"}))
    respx.get("https://poe.ninja/b").mock(
        return_value=httpx.Response(302, headers={"location": "https://poe.ninja/c"}))
    last = respx.get("https://poe.ninja/c").mock(return_value=httpx.Response(200, text="ok"))
    c = HttpClient(use_cache=False)
    with pytest.raises(RateLimited):
        await c.get("poe-ninja", "https://poe.ninja/a", max_wait=30, cache_ttl=None)
    assert last.call_count == 0                       # 2 x 20 s of hop waits > 30 s budget
    assert sum(clk.slept) <= 30
    await c.aclose()


@respx.mock
async def test_429_that_opens_the_circuit_reports_the_circuit_pause(monkeypatch):
    monkeypatch.setattr(http, "get_limiter", lambda *a, **k: _Recorder())
    respx.get("https://poe.ninja/poe2/api/y").mock(
        return_value=httpx.Response(429, headers={"retry-after": "5"}))
    c = HttpClient(use_cache=False)
    with pytest.raises(RateLimited) as ei:
        await c.get("poe-ninja", "https://poe.ninja/poe2/api/y", cache_ttl=None)
    assert ei.value.retry_after_s >= http._CIRCUIT_OPEN_S   # was 5: CircuitOpen refuses 300 s
    await c.aclose()


# -- CR1-03: batch callers ------------------------------------------------------------------
@respx.mock
async def test_snapshot_download_paces_through_a_long_penalty(clk, monkeypatch, tmp_path):
    lim = _use(monkeypatch, Limiter("github", Policy("p", ((100, 10, 0),)), clock=clk, sleep=clk.sleep))
    lim.penalize(45)                                  # e.g. another process hit a github 429
    c = HttpClient(use_cache=False)
    monkeypatch.setattr(fetch, "client", lambda: c)
    monkeypatch.setattr(config, "SNAPSHOT_DIR", tmp_path / "snap")
    respx.get(fetch.REPOE_BASE + "a.json").mock(return_value=httpx.Response(200, text="{}"))
    out = await fetch._download_all("repoe", "9.9.9", {"a.json": fetch.REPOE_BASE + "a.json"}, True)
    assert (out / "a.json").read_text() == "{}"       # was RateLimited after the 30 s default
    assert sum(clk.slept) == pytest.approx(45, abs=0.5)
    await c.aclose()


@respx.mock
async def test_weights_crawl_paces_and_interactive_fetch_names_the_wait(clk, monkeypatch):
    lim = _use(monkeypatch, Limiter("poe2db", Policy("p", ((100, 10, 0),)), clock=clk, sleep=clk.sleep))
    route = respx.get(poe2db.BASE_URL + "Rings").mock(
        return_value=httpx.Response(200, text="<html>no data</html>"))
    c = HttpClient(use_cache=False)
    lim.penalize(45)
    short = await poe2db.fetch_page("Rings", c, max_wait=30)   # an interactive budget
    assert short.error == "rate limited, retry in 45s" and route.call_count == 0
    r = await poe2db.fetch_page("Rings", c)                     # crawl default
    assert route.call_count == 1                                # sent after pacing, not 'HTTP 429'
    assert r.error == "no ModsView data on page"
    assert BATCH_MAX_WAIT_S >= 300                              # covers poe2wiki's 5 min lockout
    await c.aclose()
