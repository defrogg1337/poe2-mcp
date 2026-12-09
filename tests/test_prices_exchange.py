"""GGG currency-exchange dumps (trimmed real responses for hours 1796673600/1796677200)."""

import json
from pathlib import Path

import httpx
import pytest

from poe2mcp import http
from poe2mcp.prices import exchange

FX = Path(__file__).parent / "fixtures" / "prices"
DIV, EX, CHAOS = (exchange.METADATA[k] for k in ("divine", "exalted", "chaos"))


def _dump(hour):
    return json.loads((FX / f"cx_{hour}.json").read_text(encoding="utf-8"))


class _NoLimit:
    async def acquire(self):
        return 0.0

    def update_from_headers(self, headers):
        pass

    def penalize(self, seconds):
        pass


def test_latest_hour_id_is_last_finished_hour():
    assert exchange.latest_hour_id(1796680800 + 1234) == 1796677200
    assert exchange.latest_hour_id(1796680800) == 1796677200


def test_pair_summary_real_dump():
    markets = _dump(1796677200)["markets"]
    s = exchange.pair_summary(markets, "Runes of Aldur", DIV, EX)
    assert s["avg"] == pytest.approx(31179 / 56)
    assert (s["low"], s["high"]) == (430, 619)
    # Same market read the other way round.
    r = exchange.pair_summary(markets, "Runes of Aldur", EX, DIV)
    assert r["avg"] == pytest.approx(56 / 31179)
    chaos = exchange.pair_summary(markets, "Runes of Aldur", DIV, CHAOS)
    assert 3 < chaos["avg"] < 8
    assert exchange.pair_summary(markets, "No Such League", DIV, EX) is None


def test_find_metadata_by_art_name():
    markets = _dump(1796677200)["markets"]
    assert exchange.find_metadata(markets, "Runes of Aldur", "CurrencyUpgradeToRare") == \
        "Metadata/Items/Currency/CurrencyUpgradeToRare"
    assert exchange.find_metadata(markets, "Runes of Aldur", "Nope") is None


async def test_hourly_skips_unpublished_hour(monkeypatch, respx_mock):
    monkeypatch.setattr(http, "_CLIENT", http.HttpClient(use_cache=False))
    monkeypatch.setattr(http, "get_limiter", lambda *a, **k: _NoLimit())
    for hour in (1796673600, 1796677200):
        respx_mock.get(f"{exchange.URL}/{hour}").mock(return_value=httpx.Response(200, json=_dump(hour)))
    respx_mock.get(f"{exchange.URL}/1796670000").mock(
        return_value=httpx.Response(404, json={"next_change_id": 1796670000, "markets": []}))
    rows = await exchange.hourly("Runes of Aldur", "CurrencyModValues", EX, hours=3,
                                 now=1796680800 + 10)
    assert [r["hour"] for r in rows] == ["2026-12-07T20:00Z", "2026-12-07T21:00Z"]
    assert all(400 < r["avg"] < 700 for r in rows)
