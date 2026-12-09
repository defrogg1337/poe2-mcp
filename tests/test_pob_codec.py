"""PoB code/link handling and result shaping — no PoB runtime, no network."""

from __future__ import annotations

import base64
import zlib
from pathlib import Path

import httpx
import pytest

from poe2mcp import http as http_mod
from poe2mcp.pob import codec, engine as engine_mod
from poe2mcp.pob.engine import PobEngine, derive_warnings, stat_deltas

FIXTURES = Path(__file__).parent / "fixtures" / "pob"


def _code(name: str) -> str:
    return (FIXTURES / f"{name}.code.txt").read_text().strip()


def test_fixture_codes_are_poe2_builds():
    for name in ("mercenary_gemling_t05", "mercenary_witchhunter_t03"):
        xml = codec.decode_code(_code(name))
        assert xml.lstrip().startswith("<?xml") or xml.lstrip().startswith("<PathOfBuilding2")
        assert "<PathOfBuilding2>" in xml
        assert 'className="Mercenary"' in xml


def test_encode_decode_roundtrip():
    xml = codec.decode_code(_code("mercenary_gemling_t05"))
    code = codec.encode_xml(xml)
    assert "+" not in code and "/" not in code
    assert codec.decode_code(code) == xml
    # standard-alphabet base64 and stray whitespace are tolerated, like PoB's importer
    std = base64.b64encode(zlib.compress(xml.encode())).decode()
    assert codec.decode_code(std[:50] + "\n" + std[50:]) == xml


def test_rejects_poe1_and_garbage():
    poe1 = codec.encode_xml('<?xml version="1.0"?><PathOfBuilding><Build/></PathOfBuilding>')
    with pytest.raises(codec.CodecError, match="Path of Exile 1"):
        codec.decode_code(poe1)
    with pytest.raises(codec.CodecError):
        codec.decode_code("bm90IGEgemxpYiBzdHJlYW0")
    with pytest.raises(codec.CodecError):
        codec.classify("hello, world!")


def test_inflate_variants():
    data = b"<PathOfBuilding2/>" * 10
    raw = zlib.compressobj(9, zlib.DEFLATED, -15)
    raw_bytes = raw.compress(data) + raw.flush()
    assert codec.inflate(zlib.compress(data)) == data
    assert codec.inflate(raw_bytes) == data
    assert codec.inflate(b"junk") == b""


@pytest.mark.parametrize("link, source_id, url", [
    ("https://pobb.in/Nqt6FK5lIc6F", "pobb", "https://pobb.in/pob/Nqt6FK5lIc6F"),
    ("pobb.in/pob/abc-DEF_1", "pobb", "https://pobb.in/pob/abc-DEF_1"),
    ("https://poe2db.tw/pob/AbC", "poe2db", "https://poe2db.tw/pob/AbC/raw"),
    ("https://pastebin.com/q1w2e3", "pobb", "https://pastebin.com/raw/q1w2e3"),
    ("https://rentry.co/mybuild", "pobb", "https://rentry.co/paste/mybuild/raw"),
])
def test_parse_link(link, source_id, url):
    rc = codec.parse_link(link)
    assert (rc.source_id, rc.url) == (source_id, url)
    assert codec.classify(link)[0] == "url"


@pytest.mark.parametrize("link, site", [
    ("https://poe.ninja/poe2/pob/1a2b", "poe.ninja"),
    ("https://poe.ninja/poe2/pob/raw/1a2b", "poe.ninja"),
    ("https://maxroll.gg/poe2/pob/xyz12", "maxroll.gg"),
    ("https://www.maxroll.gg/poe2/api/pob/xyz12", "maxroll.gg"),
    ("maxroll.gg/poe2/planner/abc123xy", "maxroll.gg"),
])
def test_no_fetch_hosts_are_refused_with_copy_instructions(link, site):
    """FX1-11: maxroll (robots.txt) and poe.ninja (internal PoB endpoints) are never downloaded;
    the error tells the player to copy the PoB code from the page."""
    with pytest.raises(codec.NotFetched) as e:
        codec.classify(link)
    msg = str(e.value)
    assert site in msg and "does not fetch" in msg and "copy" in msg and "build_load" in msg


async def test_build_load_never_requests_no_fetch_hosts(monkeypatch, tmp_path):
    from poe2mcp.pob import engine as engine_mod

    calls = []

    class Spy:
        async def get(self, *a, **kw):
            calls.append(a)
            raise AssertionError("no request may be sent")

    monkeypatch.setattr(engine_mod, "client", lambda: Spy())
    e = engine_mod.PobEngine(db_path=tmp_path / "s.db")
    for link in ("https://poe.ninja/poe2/pob/2bef", "https://maxroll.gg/poe2/pob/xyz12"):
        with pytest.raises(codec.NotFetched, match="copy"):
            await e.resolve_source(link)
    assert calls == []


def test_parse_link_unknown_host():
    with pytest.raises(codec.CodecError, match="unsupported"):
        codec.parse_link("https://example.com/build/1")


def test_classify_kinds():
    assert codec.classify(_code("mercenary_witchhunter_t03"))[0] == "code"
    xml = codec.decode_code(_code("mercenary_witchhunter_t03"))
    assert codec.classify(xml)[0] == "xml"


async def test_resolve_source_downloads_share_link(monkeypatch):
    code = _code("mercenary_witchhunter_t03")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, text=code)

    fake = http_mod.HttpClient(transport=httpx.MockTransport(handler), use_cache=False)
    monkeypatch.setattr(engine_mod, "client", lambda: fake)
    xml, origin = await PobEngine(db_path=None).resolve_source("https://pobb.in/Cv_L7Nv9fp9Y")
    await fake.aclose()
    assert seen == ["https://pobb.in/pob/Cv_L7Nv9fp9Y"]
    assert origin == "https://pobb.in/Cv_L7Nv9fp9Y"
    assert "<PathOfBuilding2>" in xml


def test_decompression_bomb_is_refused_without_inflating_it():
    """A small code that inflates to hundreds of MB (A29-adversarial-2 / A07-pob-5)."""
    import tracemalloc

    comp = zlib.compressobj(9)
    chunk = b"A" * (1 << 20)
    raw = b"".join(comp.compress(chunk) for _ in range(64)) + comp.flush()     # 64 MB of 'A'
    code = base64.urlsafe_b64encode(raw).decode()
    assert len(code) < 200_000
    tracemalloc.start()
    try:
        with pytest.raises(codec.TooLarge, match="MB"):
            codec.decode_code(code)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 3 * codec.MAX_XML_BYTES                       # never the 64 MB
    # a real build is far below the cap
    assert codec.inflate(zlib.compress(b"<PathOfBuilding2/>"), codec.MAX_XML_BYTES) == b"<PathOfBuilding2/>"
    # PoB's own Inflate (worker side) keeps its unlimited, b''-on-failure contract
    assert codec.inflate(b"junk") == b""


def test_oversized_source_is_refused():
    with pytest.raises(codec.TooLarge):
        codec.classify("<PathOfBuilding2>" + "x" * (codec.MAX_XML_BYTES + 1))
    with pytest.raises(codec.TooLarge):
        codec.decode_code("A" * (codec.MAX_XML_BYTES + 4))


def _fake_client(monkeypatch, handler):
    fake = http_mod.HttpClient(transport=httpx.MockTransport(handler), use_cache=False)
    monkeypatch.setattr(engine_mod, "client", lambda: fake)
    return fake


async def test_dead_share_link_is_a_clear_error(monkeypatch):
    fake = _fake_client(monkeypatch, lambda request: httpx.Response(404, text="Not Found"))
    with pytest.raises(engine_mod.BuildSourceError, match=r"HTTP 404 .*dead, private or mistyped"):
        await PobEngine(db_path=None).resolve_source("https://pobb.in/zzzzzzzzzzzz")
    await fake.aclose()


async def test_build_load_tool_reports_fetch_failures(monkeypatch, tmp_path):
    """build_load returns {'error'} (not an opaque tool crash) for 404 and network errors (A30-contracts-2)."""
    from poe2mcp import server
    from poe2mcp.tools import build as build_tools

    def refuse(request):
        raise httpx.ConnectError("no route", request=request)

    server.load_modules()
    monkeypatch.setattr(build_tools, "engine", lambda: PobEngine(db_path=tmp_path / "s.db"))
    for handler, expect in ((lambda r: httpx.Response(404, text="gone"), "HTTP 404"),
                            (refuse, "network error")):
        fake = _fake_client(monkeypatch, handler)
        res = await server.mcp.call_tool("build_load", {"source": "https://pobb.in/zzzzzzzzzzzz"})
        await fake.aclose()
        assert not res.is_error, res.content
        assert expect in res.content[0].text and "could not fetch https://pobb.in/zzzzzzzzzzzz" in res.content[0].text


async def test_oversized_download_is_refused(monkeypatch):
    fake = _fake_client(monkeypatch, lambda request: httpx.Response(200, content=b"A" * (codec.MAX_XML_BYTES + 1)))
    with pytest.raises(codec.TooLarge, match="far smaller"):
        await PobEngine(db_path=None).resolve_source("https://pastebin.com/q1w2e3")
    await fake.aclose()


async def test_oversized_link_body_is_cut_while_streaming(monkeypatch):
    """CR2-07: the cap applies during the download, not after the whole body is in memory."""
    chunk, sent = b"A" * 65536, []

    async def body():
        for _ in range(800):                                  # 50 MB if read to the end
            sent.append(1)
            yield chunk

    fake = _fake_client(monkeypatch, lambda request: httpx.Response(200, content=body()))
    with pytest.raises(codec.TooLarge, match="far smaller"):
        await PobEngine(db_path=None).resolve_source("https://pastebin.com/q1w2e3")
    await fake.aclose()
    assert len(sent) * len(chunk) <= codec.MAX_XML_BYTES + 2 * len(chunk)


def test_stat_deltas_epsilon_and_pct():
    base = {"FullDPS": 1000.0, "Life": 2000, "CritChance": 5.0, "Armour": 0}
    new = {"FullDPS": 1100.0, "Life": 2000.000001, "CritChance": 5.004, "Armour": 150}
    d = stat_deltas(base, new)
    assert d["FullDPS"] == {"base": 1000, "new": 1100, "delta": 100, "pct": 10.0}
    assert "Life" not in d and "CritChance" not in d       # float noise / below 0.01
    assert d["Armour"]["pct"] is None                         # no % from a zero base


def test_derive_warnings():
    stats = {"FireResist": 60, "MissingFireResist": 15, "ColdResist": 75, "MissingColdResist": 0,
             "ChaosResist": -10, "Str": 50, "ReqStr": 80, "SpiritUnreserved": -5}
    w = derive_warnings(stats, unsupported_count=2, pob_warnings=["from pob"])
    text = " | ".join(w)
    assert "from pob" in text and "Fire resistance 60% is 15 below" in text
    assert "Cold" not in text
    assert "Chaos resistance is negative" in text
    assert "Strength requirement 80 not met" in text
    assert "Spirit over-reserved by 5" in text
    assert "2 mod line(s) not supported" in text
