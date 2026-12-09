"""http.py guards: source/host refusal, 429 penalties + circuit, max wait, redirects,
credential-free cache, transport-error wrapping (respx / MockTransport; no network)."""

import json
import sqlite3

import httpx
import pytest
import respx

from poe2mcp import config, http, ratelimit
from poe2mcp.http import (CircuitOpen, HttpClient, HttpError, NetworkError, RateLimited,
                          RedirectBlocked, SourceDisabled)
from poe2mcp.sources import SOURCES


@pytest.fixture(autouse=True)
def cache_db(tmp_path, monkeypatch):
    path = tmp_path / "http_cache.db"
    monkeypatch.setattr(config, "CACHE_DB", path)
    return path


class _Recorder:
    """Limiter stand-in: never waits, records penalties (old no-kwarg acquire signature)."""

    def __init__(self):
        self.penalties = []
        self.acquired = 0

    async def acquire(self):
        self.acquired += 1
        return 0.0

    def update_from_headers(self, headers):
        pass

    def penalize(self, seconds):
        self.penalties.append(seconds)


# -- source / host refusal ------------------------------------------------------------------
@respx.mock
async def test_disabled_source_is_refused_before_any_request():
    route = respx.get(url__regex=r".*").mock(return_value=httpx.Response(200))
    c = HttpClient(use_cache=False)
    with pytest.raises(SourceDisabled):
        await c.get("reddit", "https://www.reddit.com/r/PathOfExile2/top.json")
    assert route.call_count == 0
    await c.aclose()


@respx.mock
async def test_host_outside_the_source_is_refused():
    route = respx.get(url__regex=r".*").mock(return_value=httpx.Response(200))
    c = HttpClient(use_cache=False)
    with pytest.raises(ValueError, match="not registered"):
        await c.get("poe-ninja", "https://evil.example.com/api")
    with pytest.raises(ValueError):                     # trade host is not a poe2wiki host
        await c.get("poe2wiki", "https://www.pathofexile.com/api/trade2/data/stats")
    assert route.call_count == 0
    await c.aclose()


def test_poe2site_source_is_registered():
    src = SOURCES["poe2site"]
    assert src.hosts == ("pathofexile2.com", "www.pathofexile2.com")
    assert src.default_policy == "forum"
    assert src.policies["forum"].rules == ((1, 3, 0),)
    assert src.cache_ttl_s == 3600 and src.enabled


# -- 429: penalty on every answer, wiki lockout, circuit ------------------------------------
@respx.mock
async def test_wiki_429_without_retry_after_pauses_five_minutes_and_is_not_resent():
    route = respx.get(url__regex=r"https://www\.poe2wiki\.net/.*").mock(
        return_value=httpx.Response(429))
    c = HttpClient(use_cache=False)
    with pytest.raises(RateLimited) as ei:
        await c.get("poe2wiki", "https://www.poe2wiki.net/w/api.php", cache_ttl=None)
    assert ei.value.status == 429 and isinstance(ei.value, HttpError)
    assert ei.value.retry_after_s == pytest.approx(300, abs=2)
    assert route.call_count == 1                       # 300 s > max_wait: no silent resend
    st = ratelimit.get_limiter("poe2wiki").status()
    assert st["blocked_for_s"] == pytest.approx(300, abs=2)
    await c.aclose()


@respx.mock
async def test_every_429_is_penalized_and_opens_the_shared_circuit(monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(http, "get_limiter", lambda *a, **k: rec)
    route = respx.get(url__regex=r"https://poe\.ninja/.*").mock(
        return_value=httpx.Response(429, headers={"retry-after": "5"}))
    c = HttpClient(use_cache=False)
    with pytest.raises(RateLimited):
        await c.get("poe-ninja", "https://poe.ninja/poe2/api/economy/index-state", cache_ttl=None)
    assert route.call_count == 3
    assert rec.penalties == [5.0, 5.0, 5.0]            # the last 429 is penalized too
    assert ratelimit.circuit_remaining("poe-ninja") > 0
    # The circuit is machine-wide: a fresh client (another process) is refused as well.
    c2 = HttpClient(use_cache=False)
    with pytest.raises(CircuitOpen):
        await c2.get("poe-ninja", "https://poe.ninja/poe2/api/economy/index-state", cache_ttl=None)
    assert route.call_count == 3
    await c.aclose()
    await c2.aclose()


def test_penalty_for_429_rules():
    pen = http._penalty_for_429
    wiki, trade, ninja = SOURCES["poe2wiki"], SOURCES["trade"], SOURCES["poe-ninja"]
    assert pen(wiki, "default", httpx.Headers({})) == 300
    assert pen(wiki, "default", httpx.Headers({"retry-after": "10"})) == 300
    assert pen(ninja, "default", httpx.Headers({})) == 60
    assert pen(ninja, "default", httpx.Headers({"retry-after": "90"})) == 90
    assert pen(trade, "trade-search", httpx.Headers({"retry-after": "7"})) == 7
    # GGG: the exceeded rule's lockout from the -state header.
    hdr = httpx.Headers({"x-rate-limit-rules": "Ip", "x-rate-limit-ip": "5:10:60,30:300:1800",
                         "x-rate-limit-ip-state": "3:10:0,31:300:0"})
    assert pen(trade, "trade-search", hdr) == 1800


@respx.mock
async def test_fresh_cache_is_served_while_circuit_is_open():
    url = "https://poe2db.tw/us/Rings"
    route = respx.get(url).mock(return_value=httpx.Response(200, text="cached"))
    c = HttpClient()
    assert (await c.get("poe2db", url)).text == "cached"
    for _ in range(3):
        ratelimit.circuit_record("poe2db", True, 3, 300)
    res = await c.get("poe2db", url)
    assert res.from_cache and route.call_count == 1
    await c.aclose()


@respx.mock
async def test_credentialed_403_does_not_trip_the_circuit(monkeypatch):
    monkeypatch.setattr(http, "get_limiter", lambda *a, **k: _Recorder())
    respx.get(url__regex=r".*character-window.*").mock(return_value=httpx.Response(403))
    c = HttpClient(use_cache=False)
    for _ in range(4):
        with pytest.raises(HttpError):
            await c.get("ggg-site", "https://www.pathofexile.com/character-window/get-characters",
                        policy="character-window", cookies={"POESESSID": "x"}, cache_ttl=0)
    assert ratelimit.circuit_remaining("ggg-site") == 0
    await c.aclose()


# -- max wait --------------------------------------------------------------------------------
@respx.mock
async def test_long_penalty_raises_instead_of_waiting_and_post_is_not_sent():
    route = respx.post("https://www.pathofexile.com/api/trade2/search/poe2/Standard").mock(
        return_value=httpx.Response(200, json={}))
    ratelimit.get_limiter("trade", "trade-search").penalize(1800)
    c = HttpClient(use_cache=False)
    with pytest.raises(RateLimited) as ei:
        await c.post("trade", "https://www.pathofexile.com/api/trade2/search/poe2/Standard",
                     policy="trade-search", json={"query": {}}, cache_ttl=None)
    assert ei.value.retry_after_s == pytest.approx(1800, abs=2)
    assert route.call_count == 0
    await c.aclose()


@respx.mock
async def test_post_answered_429_with_long_retry_after_is_not_resent():
    route = respx.post("https://www.pathofexile.com/api/trade2/search/poe2/Standard").mock(
        return_value=httpx.Response(429, headers={"retry-after": "1800"}))
    c = HttpClient(use_cache=False)
    with pytest.raises(RateLimited) as ei:
        await c.post("trade", "https://www.pathofexile.com/api/trade2/search/poe2/Standard",
                     policy="trade-search", json={"query": {}}, cache_ttl=None)
    assert route.call_count == 1
    assert ei.value.retry_after_s == pytest.approx(1800, abs=2)
    await c.aclose()


# -- redirects -------------------------------------------------------------------------------
@respx.mock
async def test_redirect_to_foreign_host_is_blocked():
    respx.get("https://pastebin.com/raw/abc").mock(
        return_value=httpx.Response(302, headers={"location": "https://example.org/elsewhere"}))
    other = respx.get(url__regex=r"https://example\.org/.*").mock(return_value=httpx.Response(200))
    c = HttpClient(use_cache=False)
    with pytest.raises(RedirectBlocked, match="example.org"):
        await c.get("pobb", "https://pastebin.com/raw/abc", cache_ttl=None)
    assert other.call_count == 0
    await c.aclose()


@respx.mock
async def test_redirect_within_the_source_is_followed_and_budgeted(monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(http, "get_limiter", lambda *a, **k: rec)
    respx.get("https://github.com/a/b/releases/latest").mock(return_value=httpx.Response(
        302, headers={"location": "https://objects.githubusercontent.com/file"}))
    respx.get("https://objects.githubusercontent.com/file").mock(
        return_value=httpx.Response(200, text="ok"))
    c = HttpClient(use_cache=False)
    res = await c.get("github", "https://github.com/a/b/releases/latest", cache_ttl=None)
    assert res.text == "ok" and res.url == "https://objects.githubusercontent.com/file"
    assert rec.acquired == 2                           # each hop pays its budget
    await c.aclose()


# -- cache and credentials -------------------------------------------------------------------
@respx.mock
async def test_cookie_header_request_is_never_cached(cache_db):
    url = "https://www.pathofexile.com/api/trade2/data/stats"
    route = respx.get(url).mock(return_value=httpx.Response(200, json={"me": 1}))
    c = HttpClient()
    for _ in range(2):
        await c.get("trade", url, headers={"Cookie": "POESESSID=secret"})
    assert route.call_count == 2
    if cache_db.exists():                              # cache never even opened is fine too
        n = sqlite3.connect(cache_db).execute("SELECT count(*) FROM http_cache").fetchone()[0]
        assert n == 0
    await c.aclose()


@respx.mock
async def test_set_cookie_is_stripped_before_storing(cache_db):
    url = "https://www.pathofexile.com/forum/view-forum/2212"
    route = respx.get(url).mock(return_value=httpx.Response(
        200, text="forum", headers={"set-cookie": "POESESSID=0123abcd; path=/", "x-a": "1"}))
    c = HttpClient()
    first = await c.get("ggg-site", url)
    assert "set-cookie" in first.headers               # live answer is returned untouched
    second = await c.get("ggg-site", url)
    assert second.from_cache and route.call_count == 1
    assert "set-cookie" not in second.headers and second.headers["x-a"] == "1"
    raw = sqlite3.connect(cache_db).execute("SELECT headers FROM http_cache").fetchone()[0]
    assert "POESESSID" not in raw
    await c.aclose()


def test_existing_set_cookie_rows_are_purged_once(cache_db):
    cache_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(cache_db)
    conn.execute("CREATE TABLE http_cache (key TEXT PRIMARY KEY, url TEXT, status INTEGER,"
                 " headers TEXT, body BLOB, stored_at REAL)")
    import time
    now = time.time()
    conn.execute("INSERT INTO http_cache VALUES('a','u',200,?,x'00',?)",
                 (json.dumps({"set-cookie": "POESESSID=deadbeef"}), now))
    conn.execute("INSERT INTO http_cache VALUES('b','u',200,?,x'00',?)",
                 (json.dumps({"content-type": "text/html"}), now))
    conn.commit()
    conn.close()
    c = HttpClient()
    keys = [r[0] for r in c._cache_conn().execute("SELECT key FROM http_cache")]
    assert keys == ["b"]


# -- body size cap ---------------------------------------------------------------------------
@respx.mock
async def test_max_bytes_aborts_large_bodies(monkeypatch):
    monkeypatch.setattr(http, "get_limiter", lambda *a, **k: _Recorder())

    async def chunks():
        for _ in range(100):
            yield b"x" * 1000                          # no Content-Length: streamed

    respx.get("https://pastebin.com/raw/declared").mock(
        return_value=httpx.Response(200, content=b"y" * 5000))
    respx.get("https://pastebin.com/raw/streamed").mock(
        return_value=httpx.Response(200, content=chunks()))
    c = HttpClient(use_cache=False)
    with pytest.raises(HttpError, match="limit"):
        await c.get("pobb", "https://pastebin.com/raw/declared", cache_ttl=None, max_bytes=4096)
    with pytest.raises(HttpError, match="limit"):
        await c.get("pobb", "https://pastebin.com/raw/streamed", cache_ttl=None, max_bytes=4096)
    ok = await c.get("pobb", "https://pastebin.com/raw/declared", cache_ttl=None, max_bytes=5000)
    assert ok.content == b"y" * 5000
    assert len((await c.get("pobb", "https://pastebin.com/raw/declared", cache_ttl=None)).content) == 5000
    await c.aclose()


# -- transport errors ------------------------------------------------------------------------
@pytest.mark.parametrize("exc", [httpx.ConnectError, httpx.ReadTimeout, httpx.ConnectTimeout])
async def test_transport_errors_are_wrapped(exc, monkeypatch):
    monkeypatch.setattr(http, "get_limiter", lambda *a, **k: _Recorder())

    def handler(request):
        raise exc("boom", request=request)

    c = HttpClient(transport=httpx.MockTransport(handler), use_cache=False)
    with pytest.raises(NetworkError) as ei:
        await c.get("poe-ninja", "https://poe.ninja/poe2/api/economy/index-state", cache_ttl=None)
    err = ei.value
    assert isinstance(err, HttpError) and err.status == 0
    assert exc.__name__ in str(err) and len(str(err)) < 300
    await c.aclose()
