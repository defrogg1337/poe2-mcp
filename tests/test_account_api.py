"""character-window client and account tools (respx + in-memory keyring; no network)."""

import json
from pathlib import Path

import httpx
import keyring
import pytest
from mcp.server.mcpserver import MCPServer

from poe2mcp import config, http
from poe2mcp.account import api, session
from poe2mcp.tools import account as account_tools

from test_account_session import MemoryKeyring

FX = Path(__file__).parent / "fixtures" / "account"
CW = "https://www.pathofexile.com/character-window"
SID = "fedcba9876543210fedcba9876543210"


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
    monkeypatch.setattr(config, "STATE_DB", tmp_path / "state.db")
    monkeypatch.setattr(http, "_CLIENT", http.HttpClient())   # cache ON: must still not cache
    monkeypatch.setattr(config, "CACHE_DB", tmp_path / "cache.db")
    monkeypatch.setattr(http, "get_limiter", lambda *a, **k: _NoLimit())
    old = keyring.get_keyring()
    kr = MemoryKeyring()
    keyring.set_keyring(kr)
    yield respx_mock, kr
    keyring.set_keyring(old)


@pytest.fixture
def tools():
    srv = MCPServer(name="t")
    account_tools.register(srv)

    async def call(name, args=None):
        res = await srv.call_tool(name, args or {})
        return res.content[0].text

    return call


async def test_not_logged_in_makes_no_request(env):
    mock, _ = env
    with pytest.raises(api.NotLoggedIn):
        await api.list_characters()
    assert not mock.calls


async def test_list_characters_sends_cookie_and_is_not_cached(env):
    mock, _ = env
    session.set_poesessid(SID)
    route = mock.get(f"{CW}/get-characters").mock(
        return_value=httpx.Response(200, json=_fx("get_characters.json")))
    chars = await api.list_characters()
    await api.list_characters()
    assert [c["name"] for c in chars] == ["TestRanger", "OldWitch"]
    assert chars[0] == {"name": "TestRanger", "class": "Deadeye", "level": 92,
                        "league": "Forbidden Rites", "realm": "poe2"}
    assert route.call_count == 2                      # second call not served from cache
    req = route.calls.last.request
    assert req.headers["cookie"] == f"POESESSID={SID}"
    assert req.url.params["realm"] == "poe2"


async def test_refreshed_session_cookie_does_not_stay_in_shared_client(env):
    mock, _ = env
    session.set_poesessid(SID)
    mock.get(f"{CW}/get-characters").mock(return_value=httpx.Response(
        200, json=[], headers={"set-cookie": f"POESESSID={'a' * 32}; path=/; domain=.pathofexile.com"}))
    trade = mock.get("https://www.pathofexile.com/api/trade2/data/leagues").mock(
        return_value=httpx.Response(200, json={}))
    await api.list_characters()
    await http.client().get("trade", "https://www.pathofexile.com/api/trade2/data/leagues", cache_ttl=0)
    assert "cookie" not in trade.calls.last.request.headers


async def test_account_name_with_discriminator_is_encoded(env):
    mock, _ = env
    session.set_poesessid(SID)
    api.set_account_name("Exile#1234")
    route = mock.get(f"{CW}/get-characters").mock(return_value=httpx.Response(200, json=[]))
    await api.list_characters()
    req = route.calls.last.request
    assert req.url.params["accountName"] == "Exile#1234"
    assert "Exile%231234" in str(req.url)


async def test_official_api_shape_also_accepted(env):
    mock, _ = env
    session.set_poesessid(SID)
    mock.get(f"{CW}/get-characters").mock(return_value=httpx.Response(
        200, json={"characters": _fx("get_characters.json"), "accountName": "Exile#1234"}))
    assert len(await api.list_characters()) == 2
    assert api.account_name() == "Exile#1234"


@pytest.mark.parametrize("status, exc", [(403, api.AuthError), (401, api.AuthError),
                                         (404, api.AccountError), (500, api.AccountError)])
async def test_http_errors_are_mapped(env, status, exc):
    mock, _ = env
    session.set_poesessid(SID)
    mock.get(f"{CW}/get-characters").mock(return_value=httpx.Response(status, text="nope"))
    with pytest.raises(exc) as ei:
        await api.list_characters()
    assert SID not in str(ei.value)


async def test_get_character_builds_pob_json(env):
    mock, _ = env
    session.set_poesessid(SID)
    items = mock.get(f"{CW}/get-items").mock(return_value=httpx.Response(200, json=_fx("get_items.json")))
    mock.get(f"{CW}/get-passive-skills").mock(
        return_value=httpx.Response(200, json=_fx("get_passive_skills.json")))
    char = await api.get_character("TestRanger")
    assert items.calls.last.request.url.params["character"] == "TestRanger"
    pob = char["pob_character"]
    assert (pob["name"], pob["class"], pob["level"], pob["league"]) == \
        ("TestRanger", "Deadeye", 92, "Forbidden Rites")
    assert [i["inventoryId"] for i in pob["equipment"]] == ["Weapon", "BodyArmour"]
    assert pob["jewels"][0]["name"] == "Storm Eye"
    # Keys PoB's ImportPassiveTreeAndJewels iterates without nil checks:
    p = pob["passives"]
    assert p["hashes"] == [4739, 55193, 10364, 44683]
    assert p["specialisations"] == {} and p["skill_overrides"] == {} and p["quest_stats"] == []
    assert p["alternate_ascendancy"] == 0 and p["jewel_data"] == {"0": {"type": "JewelDex"}}
    summary = api.character_summary(char, detail=True)
    assert summary["equipment"][0]["name"] == "Doom Spire, Gemini Bow"
    assert summary["equipment"][0]["rarity"] == "rare"
    assert summary["equipment"][1]["corrupted"] is True
    assert "120% increased Physical Damage" in summary["equipment"][0]["mods"]


async def test_stash_requires_account_name(env):
    session.set_poesessid(SID)
    with pytest.raises(api.AccountError):
        await api.get_stash_tab("Forbidden Rites", 0)


async def test_stash_tab_params(env):
    mock, _ = env
    session.set_poesessid(SID)
    api.set_account_name("Exile#1234")
    route = mock.get(f"{CW}/get-stash-items").mock(
        return_value=httpx.Response(200, json={"numTabs": 1, "tabs": [], "items": []}))
    assert (await api.get_stash_tab("Forbidden Rites", 2))["numTabs"] == 1
    params = route.calls.last.request.url.params
    assert (params["league"], params["tabIndex"], params["tabs"], params["realm"]) == \
        ("Forbidden Rites", "2", "1", "poe2")


async def test_tools_never_return_the_secret(env, tools):
    mock, kr = env
    session.set_poesessid(SID.upper())          # as `cli login` does (hidden terminal input)
    mock.get(f"{CW}/get-characters").mock(return_value=httpx.Response(200, json=_fx("get_characters.json")))
    out = await tools("account_login", {"account_name": "Exile#1234"})
    assert json.loads(out) == {"ok": True, "logged_in": True, "characters": 2,
                               "account_name": "Exile#1234"}
    status = await tools("account_status")
    assert json.loads(status)["logged_in"] is True
    chars = await tools("account_characters")
    for text in (out, status, chars):
        assert SID not in text.lower()
    assert json.loads(await tools("account_logout")) == {"ok": True, "removed": True}
    assert kr.store == {}


async def test_login_tool_takes_no_session_cookie():
    """A04-1: the cookie must never be a tool argument (it would land in the transcript)."""
    srv = MCPServer(name="t")
    account_tools.register(srv)
    (tool,) = [t for t in await srv.list_tools() if t.name == "account_login"]
    schema = getattr(tool, "input_schema", None) or tool.inputSchema
    assert set(schema.get("properties", {})) == {"account_name"}
    assert "cli login" in tool.description


async def test_login_without_session_explains_terminal_login(env, tools):
    mock, kr = env
    out = json.loads(await tools("account_login"))
    assert out["ok"] is False and out["logged_in"] is False
    assert "poe2mcp.cli login" in out["how_to_login"]
    assert not mock.calls and kr.store == {}


async def test_login_check_failure_keeps_session_and_old_account_name(env, tools):
    """A12-5: a 403 (private profile / typo in account_name) must not wipe a valid session,
    and the unverified account_name must not stay stored."""
    mock, kr = env
    session.set_poesessid(SID)
    api.set_account_name("Exile#1234")
    mock.get(f"{CW}/get-characters").mock(return_value=httpx.Response(403, text="Forbidden"))
    out = json.loads(await tools("account_login", {"account_name": "Exlie#1243"}))
    assert out["ok"] is False and out["logged_in"] is True
    assert session.has_session() and api.account_name() == "Exile#1234"
    assert SID not in json.dumps(out)


async def test_transport_error_is_structured(env, tools):
    """A30-1: httpx.ConnectError used to escape as an opaque 'Error executing tool'."""
    mock, _ = env
    session.set_poesessid(SID)
    mock.get(f"{CW}/get-characters").mock(side_effect=httpx.ConnectError("boom"))
    out = json.loads(await tools("account_characters"))
    assert out["ok"] is False and "ConnectError" in out["error"] and "retry" in out["hint"]


def test_rarity_frames_11_to_14_and_unverified_skills_warning():
    assert api.item_brief({"frameType": 13, "typeLine": "Gemini Bow"})["rarity"] == "rare"
    char = {"items": {"character": {"realm": "pc"}}, "pob_character": api.to_pob_character(
        {"character": {"name": "X"}, "items": []}, {})}
    warnings = api.character_summary(char)["warnings"]
    assert any("no skills" in w for w in warnings) and any("'pc'" in w for w in warnings)


async def test_character_tool_summary(env, tools):
    mock, _ = env
    session.set_poesessid(SID)
    mock.get(f"{CW}/get-items").mock(return_value=httpx.Response(200, json=_fx("get_items.json")))
    mock.get(f"{CW}/get-passive-skills").mock(
        return_value=httpx.Response(200, json=_fx("get_passive_skills.json")))
    out = json.loads(await tools("account_character", {"name": "TestRanger"}))
    assert out["ok"] and out["class"] == "Deadeye" and out["passives_allocated"] == 4
    assert out["equipment"][0] == {"slot": "Weapon", "name": "Doom Spire, Gemini Bow",
                                   "rarity": "rare", "ilvl": 79}
