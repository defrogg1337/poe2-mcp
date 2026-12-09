"""poe2db weight parser on real saved pages (tests/fixtures/weights, fetched 2026-12-08, trimmed
to the ModsView data the parser reads; licence: tests/fixtures/NOTICE.md)."""

from pathlib import Path

import pytest

from poe2mcp.data.weights import poe2db

FIX = Path(__file__).parent / "fixtures" / "weights"


def _page(name: str) -> str:
    return (FIX / f"{name}.html").read_text(encoding="utf-8")


def _row(res: poe2db.PageResult, name: str) -> poe2db.WeightRow:
    return next(r for r in res.rows if r.name == name)


def test_class_index_lists_all_modifier_calc_pages():
    pages = poe2db.parse_class_index(_page("Modifiers"))
    assert len(pages) == 78
    assert pages[:2] == ["Claws", "Daggers"]
    # relative links without /us/ are resolved too
    assert {"Rings", "Gloves_str_dex", "Ruby", "Urn_Relic", "Abyss_Tablet"} <= set(pages)
    assert len(set(pages)) == len(pages)


def test_rings_page():
    res = poe2db.parse_page(_page("Rings"), "Rings")
    assert res.error is None
    assert (res.item_class, res.base_tag) == ("Ring", "Ring")
    assert len(res.rows) == 203
    assert {r.generation_type for r in res.rows} == {"prefix", "suffix"}
    assert res.sampled == 198

    brute = _row(res, "of the Brute")
    assert (brute.generation_type, brute.level, brute.weight, brute.weight_kind) == ("suffix", 1, 1000.0, "sampled")
    assert brute.families == ("Strength",)
    assert brute.text == "+(5-8) to Strength"
    assert brute.spawn_tags[0] == "ring" and brute.spawn_tags[-1] == "default"

    # ring cast speed carries poe2db's integer placeholder 1, not a sampled weight
    talent = _row(res, "of Talent")
    assert (talent.weight, talent.weight_kind) == (None, "placeholder")


def test_hybrid_mod_text_keeps_lines():
    res = poe2db.parse_page(_page("Rings"), "Rings")
    hybrid = next(r for r in res.rows if "Light Radius" in r.text and "Mana Regeneration" in r.text)
    assert hybrid.text.split("\n") == ["(8-12)% increased Mana Regeneration Rate", "5% increased Light Radius"]


def test_attribute_variant_page_has_own_base_tag_and_weights():
    res = poe2db.parse_page(_page("Gloves_str_dex"), "Gloves_str_dex")
    assert res.base_tag == "Gloves:str_dex_armour"
    assert len(res.rows) == 184 and res.sampled == 184
    assert _row(res, "of the Brute").weight == 500.0   # 1000 on rings: weights are per class


def test_jewel_page_has_only_placeholders():
    res = poe2db.parse_page(_page("Ruby"), "Ruby")
    assert res.base_tag == "Jewel:Ruby"
    assert len(res.rows) == 50 and res.sampled == 0


def test_base_tag_variants():
    # opt blocks as seen on the live Shields_str / Foci / Ruby pages
    assert poe2db._base_tag({"ItemClassesCode": "Shield", "tags": "str_armour,str_shield"}, "Shields_str") \
        == ("Shield", "Shield:str_armour")
    assert poe2db._base_tag({"ItemClassesCode": "Focus", "tags": None}, "Foci") == ("Focus", "Focus")
    assert poe2db._base_tag({"ItemClassesCode": "Jewel", "tags": None, "BaseItemName": "Ruby"}, "Ruby") \
        == ("Jewel", "Jewel:Ruby")


def test_page_without_modsview():
    res = poe2db.parse_page("<html><body>nothing</body></html>", "Nope")
    assert res.error and not res.rows


def test_page_url_rejects_non_slugs():
    assert poe2db.page_url("Gloves_str_dex") == "https://poe2db.tw/us/Gloves_str_dex"
    with pytest.raises(ValueError):
        poe2db.page_url("../marked")


class _FakeHttp:
    def __init__(self):
        self.urls: list[str] = []

    async def get(self, source_id, url, **kw):
        assert source_id == "poe2db" and kw["cache_ttl"] == poe2db.CACHE_TTL_S
        self.urls.append(url)
        name = url.rsplit("/", 1)[-1]

        class R:
            text = _page(name)
        return R()


async def test_scrape_all_selected_classes():
    http = _FakeHttp()
    res = await poe2db.scrape_all(["rings", "Gloves_str_dex"], http=http)
    assert [r.page for r in res] == ["Rings", "Gloves_str_dex"]
    assert http.urls == [poe2db.INDEX_URL, poe2db.BASE_URL + "Rings", poe2db.BASE_URL + "Gloves_str_dex"]


async def test_scrape_all_unknown_class_fetches_nothing_more():
    http = _FakeHttp()
    with pytest.raises(ValueError, match="Ringz"):
        await poe2db.scrape_all(["Ringz"], http=http)
    assert http.urls == [poe2db.INDEX_URL]


@pytest.mark.network
async def test_live_rings_page():
    res = await poe2db.fetch_page("Rings")
    assert res.error is None, res.error
    assert res.base_tag == "Ring"
    assert res.sampled > 100
    assert _row(res, "of the Brute").weight_kind == "sampled"
