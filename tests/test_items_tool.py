"""item_parse tool on recorded trade2 data (respx; no network) and the local game.db."""

import json
from pathlib import Path

import httpx
import pytest

from poe2mcp import http, ratelimit
from poe2mcp.items import resolve
from poe2mcp.ratelimit import Limiter
from poe2mcp.sources import Policy
from poe2mcp.tools import items as items_tools
from poe2mcp.trade import client as tc

FX = Path(__file__).parent / "fixtures"
API = "https://www.pathofexile.com/api/trade2"


class _Collector:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


@pytest.fixture
def item_parse(monkeypatch, respx_mock):
    monkeypatch.setattr(http, "_CLIENT", http.HttpClient(use_cache=False))
    monkeypatch.setattr(ratelimit, "_LIMITERS", {
        ("trade", p): Limiter("trade", Policy(p, ((1000, 60, 0),))) for p in tc.POLICIES})
    monkeypatch.setattr(tc, "_INDEX", None)
    monkeypatch.setattr(tc, "_poesessid", lambda: None)
    for name in ("leagues", "stats", "items", "static"):
        respx_mock.get(f"{API}/data/{name}").mock(return_value=httpx.Response(
            200, json=json.loads((FX / "trade" / f"data_{name}.json").read_text(encoding="utf-8"))))
    col = _Collector()
    items_tools.register(col)
    return col.tools["item_parse"]


POB_MAUL = """Rarity: RARE
Doom Hammer
Temple Maul
Item Level: 82
LevelReq: 65
Implicits: 0
{range:0.5}(150-169)% increased Physical Damage
{range:0.5}(14-16)% increased Attack Speed"""


@pytest.mark.skipif(resolve.item_class_for_base("Temple Maul") is None, reason="game.db not installed")
async def test_pob_weapon_gets_category_and_local_stat_ids(item_parse):
    """A13-3: PoB text had trade_category null and attack speed matched the GLOBAL stat id."""
    out = await item_parse(item_text=POB_MAUL)
    assert out["item_class"] == "Two Hand Maces" and out["item_class_inferred"] is True
    assert out["trade_category"] == "weapon.twomace"
    speed = next(m for m in out["mods"] if "Attack Speed" in m["text"])
    assert speed["stat_id"] == "explicit.stat_210067635"          # "(Local)" variant
    assert out["confidence"].startswith("medium (PoB text")


async def test_non_english_text_is_a_clear_error(item_parse):
    out = await item_parse(item_text=(FX / "items" / "synth_russian_ring.txt").read_text(encoding="utf-8"))
    assert out["english_client_text_required"] is True
    assert "English client text required" in out["error"]


async def test_tool_description_states_english_only():
    col = _Collector()
    items_tools.register(col)
    assert "ENGLISH" in col.tools["item_parse"].__doc__
