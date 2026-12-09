import httpx
import respx

from poe2mcp.http import HttpClient


@respx.mock
async def test_set_cookie_is_never_replayed_on_later_requests():
    seen = []

    def handler(request):
        seen.append(request.headers.get("cookie"))
        return httpx.Response(200, json={}, headers={"set-cookie": "POESESSID=leaked; Path=/; Domain=www.pathofexile.com"})

    respx.get(url__regex=r"https://www\.pathofexile\.com/.*").mock(side_effect=handler)
    c = HttpClient(use_cache=False)
    await c.get("ggg-site", "https://www.pathofexile.com/forum/view-forum/2212", cache_ttl=None)
    await c.get("ggg-site", "https://www.pathofexile.com/forum/view-forum/2211", cache_ttl=None)
    await c.get("ggg-site", "https://www.pathofexile.com/forum/view-forum/1", cache_ttl=None,
                cookies={"POESESSID": "mine"})
    assert seen == [None, None, "POESESSID=mine"]
    await c.aclose()
