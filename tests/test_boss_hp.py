"""Boss life / notable hits (poe2mcp.data.bosses) and the time_to_kill block of boss_readiness.

Fixture tests/fixtures/bosses/raw_subset.json is a real `refresh --save-raw` dump (2026-12-08,
patch 0.5.5) cut to four bosses: Arbiter of Ash, Xesht, King in the Mists, Phya (+ their poe2db
area pages, poe2wiki wikitext, RePoE default_monster_stats and the "Monster Unique Stats" tab).
The poe2db pages are stripped of scripts, styles, images and hover attributes (the parsers read
none of them). Sources and licences: tests/fixtures/NOTICE.md.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from poe2mcp.advisor import advise, fight, model, stats as st
from poe2mcp.data import bosses as b

FIX = Path(__file__).parent / "fixtures" / "bosses" / "raw_subset.json"
SUBSET = {k: v for k, v in b.BOSS_SOURCES.items()
          if k in ("boss-arbiter-of-ash", "boss-xesht-we-that-are-one", "boss-king-in-the-mists",
                   "boss-fortress-phya-phyx")}


@pytest.fixture(scope="module")
def raw() -> dict:
    return json.loads(FIX.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def updates(raw) -> dict:
    # Phyx has no page in the subset: only Phya for the Fortress entry.
    srcs = dict(SUBSET, **{"boss-fortress-phya-phyx": SUBSET["boss-fortress-phya-phyx"][:1]})
    return b.build_updates(raw, srcs)


@pytest.fixture(scope="module")
def stats_table(raw) -> dict:
    return b.parse_monster_stats(json.loads(raw["repoe_monster_stats"]))


# --- parsers -------------------------------------------------------------------------------------

def test_poe2db_monster_page_varieties_and_unavoidable_hits(raw):
    vs = b.parse_poe2db_monster(raw["poe2db"]["The_Arbiter_of_Ash"])
    main = next(v for v in vs if v.type_id == "DemonClawBoss")
    assert (main.name, main.life_multiplier, main.level) == ("The Arbiter of Ash", 9.9, 74)
    assert round(main.listed_life) == 147381            # poe2db's number, before the rarity factor
    assert main.areas == ["The_Burning_Monolith"]
    donut = next(h for h in main.hits if h.skill == "GSDemonClawBossFlameSeedDonutNuke")
    assert (donut.damage_type, donut.low, donut.high, donut.unavoidable) == ("fire", 18307, 27461, True)
    assert not next(h for h in main.hits if h.skill == "MPSDemonClawBossPulsingBall").unavoidable
    # The standalone (spectre) copy is a separate variety, not the boss.
    assert any(v.type_id == "DemonClawBossStandalone" for v in vs)


def test_poe2db_area_row_is_in_fight_life_with_rarity(raw):
    rows = b.parse_poe2db_area(raw["area"]["The_Burning_Monolith"])
    aoa = next(r for r in rows if r.name == "The Arbiter of Ash")
    assert (aoa.level, aoa.life) == (74, 4274058)
    assert aoa.life_factors["MonsterUnique2"] == 29
    assert aoa.damage_factors == {"MonsterUnique8": 0.98, "MonsterUnique5": 0.65}


def test_unique_rarity_stats(raw):
    r = b.parse_unique_rarity(raw["poe2db_monster"])
    assert r[b.RARITY_LIFE] == 2800 and r[b.RARITY_DAMAGE] == -35


@pytest.mark.parametrize("area, monster, slug", [
    ("The_Burning_Monolith", "The Arbiter of Ash", "The_Arbiter_of_Ash"),
    ("Twisted_Domain", "Xesht, We That Are One", "Xesht,_We_That_Are_One"),
    ("The_Matriarch_Halls", "Phya, Sentinel of the Cradle", "Phya,_Sentinel_of_the_Cradle"),
])
def test_formula_reproduces_poe2db_area_life(raw, stats_table, area, monster, slug):
    """The computed formula (RePoE base life x variety multiplier x Unique rarity) gives exactly
    the in-fight life poe2db lists on the area page: the check behind every computed level."""
    row = next(r for r in b.parse_poe2db_area(raw["area"][area]) if r.name == monster)
    v = next(v for v in b.parse_poe2db_monster(raw["poe2db"][slug]) if v.areas and v.name == monster)
    rarity = 1 + b.parse_unique_rarity(raw["poe2db_monster"])[b.RARITY_LIFE] / 100
    assert b.boss_life(stats_table[row.level]["life"], v.life_multiplier, rarity) == row.life


@pytest.mark.parametrize("text, want", [
    ("| level = 74 (quest)<br>82 (regular)", {"quest": 74, "regular": 82}),
    ("| level = 79 (quest)<br>82", {"quest": 79, "regular": 82}),
    ("| level = 78-82", {"low": 78, "high": 82}),
    ("| level = 75+", {"low": 75}),
    ("| level = 80", {"regular": 80}),
    ("no infobox", {}),
])
def test_wiki_levels(text, want):
    assert b.parse_wiki_levels(text) == want


def test_wiki_levels_from_real_pages(raw):
    assert b.parse_wiki_levels(raw["wiki"]["The Arbiter of Ash"]) == {"quest": 74, "regular": 82}
    assert b.parse_wiki_levels(raw["wiki"]["Xesht, We That Are One"]) == {"quest": 79, "regular": 82}
    assert b.parse_wiki_levels(raw["wiki"]["The King in the Mists"]) == {"low": 78, "high": 82}


def test_repoe_patch(raw):
    assert b.repoe_patch(raw["repoe_index"]) == "0.5.5"


# --- build_updates -------------------------------------------------------------------------------

def test_arbiter_of_ash_life_explicit_and_computed(updates):
    life = {r["variant"]: r for r in updates["boss-arbiter-of-ash"]["life"]}
    q, reg = life["quest"], life["regular"]
    assert (q["level"], q["value"], q["method"], q["confidence"]) == (74, 4274058, "explicit", "verified")
    assert q["source"] == "https://poe2db.tw/us/The_Burning_Monolith"
    assert (reg["level"], reg["method"], reg["confidence"]) == (82, "computed", "likely")
    assert reg["value"] == round(32956 * 9.9 * 29) and "assumed" in reg["formula"]
    assert all(r["patch"] == "0.5.5" for r in life.values())


def test_xesht_and_phya_life(updates):
    x = {r["variant"]: r["value"] for r in updates["boss-xesht-we-that-are-one"]["life"]}
    assert x == {"quest": 10378195, "regular": round(32956 * 14.4 * 29)}
    phya = updates["boss-fortress-phya-phyx"]["life"]
    # No wiki level for Phya: only the area page's level, explicit.
    assert [(r["level"], r["value"], r["method"]) for r in phya] == [(65, 1155778, "explicit")]


def test_king_uses_the_endgame_variety_not_act1(updates):
    life = updates["boss-king-in-the-mists"]["life"]
    assert [(r["variant"], r["level"], r["method"]) for r in life] == [
        ("low", 78, "computed"), ("area", 80, "explicit"), ("high", 82, "computed")]
    assert all("VoodooKingBoss2MAP" in r["formula"] or r["method"] == "explicit" for r in life)
    assert life[1]["value"] == 3378319 and life[1]["where"] == "Crux of Nothingness"


def test_notable_hits_scaled_and_filtered(updates, stats_table):
    hits = updates["boss-arbiter-of-ash"]["notable_hits"]
    donut = next(h for h in hits if h["name"] == "GSDemonClawBossFlameSeedDonutNuke")
    ratio = stats_table[82]["physical_damage"] / stats_table[74]["physical_damage"]
    assert donut["approx_damage"] == round(27461 * 0.98 * 0.65 * ratio)
    assert donut["level"] == 82 and donut["damage_type"] == "fire" and donut["unavoidable"]
    # Tiny unavoidable hits (King's ~550 Punishment) are not "notable".
    assert updates["boss-king-in-the-mists"]["notable_hits"] == []
    for u in updates.values():
        assert all(h["approx_damage"] >= b.MIN_NOTABLE_HIT for h in u["notable_hits"])


def test_missing_variety_is_reported_not_guessed(raw):
    bad = {"boss-x": (b.BossSource("The Arbiter of Ash", "The_Arbiter_of_Ash", None, None, "NoSuchType"),)}
    u = b.build_updates(raw, bad)["boss-x"]
    assert u["life"] == [] and "not found" in u["notes"][0]


# --- writing bosses.yaml -------------------------------------------------------------------------

_YAML = """# header comment
- id: boss-a
  title: "A"
  tags: [a]
  tier: pinnacle
  entry: "x"

- id: boss-b
  title: "B"
  life:
    - value: 1
  tier: citadel
"""


def test_replace_blocks_inserts_replaces_and_is_idempotent(updates):
    upd = {"boss-a": {"life": [{"monster": "A", "value": 5, "method": "computed"}], "notable_hits": []},
           "boss-b": {"life": [{"monster": "B", "value": 7, "note": "x: \"q\""}], "notable_hits": []}}
    once = b.apply_updates(_YAML, upd)
    assert once == b.apply_updates(once, upd)
    data = yaml.safe_load(once)
    assert data[0]["life"] == [{"monster": "A", "value": 5, "method": "computed"}]
    assert data[1]["life"] == [{"monster": "B", "value": 7, "note": 'x: "q"'}]
    assert once.startswith("# header comment\n") and data[0]["tier"] == "pinnacle" and data[1]["tier"] == "citadel"
    assert once.index("  life:") < once.index("  tier: pinnacle")


def test_curated_bosses_yaml_has_life_with_sources(updates):
    """The shipped bosses.yaml was refreshed from the same data: AoA/Xesht numbers agree."""
    entries = {e["id"]: e for e in yaml.safe_load(b.BOSSES_YAML.read_text(encoding="utf-8"))}
    for eid in ("boss-arbiter-of-ash", "boss-xesht-we-that-are-one", "boss-king-in-the-mists",
                "boss-olroth-origin-of-the-fall"):
        life = entries[eid]["life"]
        assert life and all(r["source"].startswith("https://poe2db.tw/") and r["confidence"] for r in life), eid
    for eid in ("boss-arbiter-of-ash", "boss-xesht-we-that-are-one"):
        assert ([r["value"] for r in entries[eid]["life"]] == [r["value"] for r in updates[eid]["life"]])


# --- time to kill --------------------------------------------------------------------------------

def _boss(life: list[dict] | None = None, hits: list[dict] | None = None, notes=None,
          reqs: dict | None = None) -> model.Entry:
    raw = {"id": "boss-test", "title": "Test Boss (pinnacle)", "category": "boss", "patch": "0.5",
           "confidence": "likely", "sources": [{"url": "https://poe2db.tw/us/Test", "kind": "poe2db"}],
           "summary": "s", "tier": "pinnacle", "tags": ["test"],
           "requirements": reqs or {"min_dps": 500000, "resists_capped": True, "other": ["5000+ life or ~10000 ES"]}}
    if life is not None:
        raw["life"] = life
    if hits is not None:
        raw["notable_hits"] = hits
    if notes:
        raw["life_notes"] = notes
    return model._entry(raw)


LIFE = [{"monster": "Test", "variant": "quest", "level": 74, "value": 4_000_000, "method": "explicit",
         "confidence": "verified"},
        {"monster": "Test", "variant": "regular", "level": 82, "value": 9_000_000, "method": "computed",
         "confidence": "likely"}]


def test_ttk_is_life_over_dps_on_the_repeatable_fight():
    out = fight.estimate(_boss(LIFE), st.from_user({"dps": "300k"}))
    assert out["ttk_seconds"] == 30.0 and out["verdict"] == "fast"
    reg, quest = out["fights"]
    assert (reg["variant"], reg["ttk_seconds"], quest["variant"], quest["ttk_seconds"]) == ("regular", 30.0, "quest", 13.3)
    assert any("floor" in c for c in out["caveats"])


@pytest.mark.parametrize("dps, label", [(1e6, "fast"), (2e5, "ok"), (1e5, "long"), (5e4, fight.TTK_TOO_SLOW)])
def test_ttk_bands(dps, label):
    assert fight.estimate(_boss(LIFE), st.from_user({"dps": dps}))["verdict"] == label


def test_ttk_without_dps_or_with_inflated_dps():
    out = fight.estimate(_boss(LIFE), st.from_user({"life": 5000}))
    assert out["verdict"].startswith("unknown") and "ttk_seconds" not in out and out["fights"][0]["life"] == 9_000_000
    s = st.from_user({"dps": "1M"})
    s["dps_inflated"] = True
    assert fight.estimate(_boss(LIFE), s)["verdict"].startswith("unknown: DPS rests on an optimistic")
    assert fight.estimate(_boss(), s) is None


def test_hit_checks_against_pob_max_hit():
    hits = [{"name": "Nuke", "damage_type": "fire", "approx_damage": 20000, "level": 82},
            {"name": "Slam", "damage_type": "physical", "approx_damage": 4000, "level": 82},
            {"name": "Beam", "damage_type": "cold", "approx_damage": 3000, "level": 82},
            {"name": "Orb", "damage_type": "chaos", "approx_damage": 3000, "level": 82}]
    s = st.from_user({"dps": "1M", "max_hit": {"fire": 15000, "physical": 4500, "cold": 9000}})
    res = {h["hit"]: h["result"] for h in fight.estimate(_boss(LIFE, hits), s)["unavoidable_hits"]}
    assert res["Nuke"].startswith("kills you from full")
    assert res["Slam"].startswith("survives with little margin")
    assert res["Beam"].startswith("survives:")
    assert res["Orb"] == "your max hit of this type is unknown"


def _catalog(e: model.Entry) -> model.Catalog:
    return model.Catalog(strategies=[], bosses=[e], progression=[], mistakes=[])


PATCH = model.PatchInfo("0.5", "0.5", "2026-05-29", 193, True, "fixture")


def _ready(e, stats):
    return advise.boss_readiness(_catalog(e), stats, PATCH, "Test Boss", {"source": "user stats"})


def test_boss_readiness_shows_ttk_and_flags_a_slow_ready_build():
    e = _boss(LIFE, notes=["heals to full once"])
    good = st.from_user({"dps": "600k", "life": 6000, "res": 75, "chaos_res": 0})
    out = _ready(e, good)
    assert out["verdict"] == "ready" and out["time_to_kill"]["ttk_seconds"] == 15.0
    assert out["time_to_kill"]["caveats"][0] == "heals to full once"
    assert "max-hit target" in out["not_computed"]                      # no notable_hits curated
    assert list(out).index("time_to_kill") == list(out).index("dps_config") + 1
    slow = _boss(LIFE, reqs={"min_dps": 50000, "resists_capped": True, "other": ["5000+ life or ~10000 ES"]})
    out = _ready(slow, st.from_user({"dps": "60k", "life": 6000, "res": 75}))
    assert out["time_to_kill"]["verdict"] == fight.TTK_TOO_SLOW
    assert any("time_to_kill" in f and "not recommended" in f for f in out["flags"])


def test_boss_readiness_without_life_keeps_old_note():
    out = _ready(_boss(), st.from_user({"dps": "600k", "life": 6000, "res": 75}))
    assert "time_to_kill" not in out and out["not_computed"] == advise.NO_BOSS_NUMBERS


def test_boss_readiness_with_hits_drops_not_computed():
    hits = [{"name": "Nuke", "damage_type": "fire", "approx_damage": 20000, "level": 82}]
    out = _ready(_boss(LIFE, hits), st.from_user({"dps": "600k", "life": 6000, "res": 75,
                                                   "max_hit": {"fire": 25000}}))
    assert "not_computed" not in out and out["time_to_kill"]["unavoidable_hits"][0]["result"].startswith("survives")


def test_real_catalog_arbiter_and_xesht_have_ttk():
    cat = model.load_catalog()
    s = st.from_user({"dps": "1M", "life": 5000, "res": 75})
    for boss in ("arbiter of ash", "xesht"):
        out = advise.boss_readiness(cat, s, PATCH, boss, {"source": "user stats"})
        t = out["time_to_kill"]
        assert t["ttk_seconds"] > 0 and t["fights"][0]["variant"] == "regular", boss
