"""Map clear simulation (advisor.mapsim, data.monsters, map_clear tool, farm_advice clear verdicts).

Game data comes from tests/fixtures/advisor/mapsim_gamedata.json: rows copied from game.db
(RePoE 0.5.5.10) and DefaultMonsterStats levels 60-85 - no network, no PoB.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from poe2mcp import config, server
from poe2mcp.advisor import mapsim, model
from poe2mcp.advisor import stats as st
from poe2mcp.data import monsters

FIX = Path(__file__).parent / "fixtures" / "advisor"
PATCH_05 = model.PatchInfo("0.5", "0.5.5h", "2026-06-01", 180, True, "fixture")
L79_LIFE, L80_LIFE, L79_PHYS = 24852, 31065, 324.19000244140625


@pytest.fixture(scope="module")
def data() -> monsters.GameData:
    raw = json.loads((FIX / "mapsim_gamedata.json").read_text(encoding="utf-8"))
    return monsters.from_rows(raw["mods"], raw["waystones"], raw["monster_stats"], raw["version"])


def build(avg_hit=30000.0, hps=3.0, dps=400000.0, radius=3.0, res=75, life=5000, **kw) -> st.BuildStats:
    clear = {"skill": "Test Skill", "avg_hit": avg_hit, "hits_per_s": hps, "dps": dps, "radius_m": radius,
             "movement_speed_pct": 30}
    return st.from_user({"life": life, "es": 0, "res": {"fire": res, "cold": res, "lightning": res, "chaos": 0},
                         "clear": {k: v for k, v in clear.items() if v is not None}, **kw})


def fx_of(data, map_mods=(), tablets=()) -> mapsim.Effects:
    fx = mapsim.Effects()
    mapsim.resolve_mods(data, fx, list(map_mods), "map")
    mapsim.resolve_mods(data, fx, list(tablets), "tablet")
    mapsim.finish_juice(fx)
    return fx


# --- game data -----------------------------------------------------------------------------------

def test_rarity_factors_come_from_monster_mods(data):
    r = data.rarity
    assert (r["magic"]["life"], r["rare"]["life"], r["unique"]["life"]) == (2.48, 8.0, 29.0)
    assert r["magic"]["life_mod"] == "MonsterMagic2" and r["unique"]["damage_mod"] == "MonsterUnique5"
    assert (r["magic"]["damage"], r["rare"]["damage"], r["unique"]["damage"]) == (1.0, 1.0, 0.65)


def test_rarity_factor_missing_from_data_stays_unknown(data):
    rows = [m for m in json.loads((FIX / "mapsim_gamedata.json").read_text(encoding="utf-8"))["mods"]
            if m[0] != "MonsterRare2"]
    d = monsters.from_rows(rows, data.waystones, {str(k): v for k, v in data.levels.items()}, "x")
    assert "life" not in d.rarity.get("rare", {})
    out = mapsim.simulate(d, 79, mapsim.Effects(), build())
    assert [m["rarity"] for m in out["monsters"]] == ["white", "magic"]
    assert "rare life factor not in game data" in out["unknown"]


@pytest.mark.parametrize("tier,level", [(1, 65), (2, 66), (11, 75), (15, 79), (16, 80)])
def test_waystone_tier_to_area_level(data, tier, level):
    assert data.area_level(tier)[0] == level
    assert data.area_level(17) is None and data.area_level(0) is None


# --- life scaling ----------------------------------------------------------------------------------

def test_life_scales_with_level_and_rarity(data):
    b = build(avg_hit=25000, dps=200000)
    t15 = mapsim.simulate(data, 79, mapsim.Effects(), b)
    t16 = mapsim.simulate(data, 80, mapsim.Effects(), b)
    w15, w16 = t15["monsters"][0], t16["monsters"][0]
    assert (w15["hits"], w16["hits"]) == (1, 2)          # 24,852 < 25k avg hit < 31,065
    assert t15["one_shots"] == "white packs" and t16["one_shots"].startswith("no")
    rare15 = next(m for m in t15["monsters"] if m["rarity"] == "rare")
    assert rare15["ttk_s"] == round(L79_LIFE * 8 / 200000, 2)
    magic = next(m for m in t15["monsters"] if m["rarity"] == "magic")
    assert magic["hits"] == 3                             # 24,852 x 2.48 = 61,633


def test_more_monster_life_mod_scales_every_rarity(data):
    fx = fx_of(data, ["MapMonsterLifeIncrease4"])          # (26-30)% more Monster Life -> 28% mid-roll
    assert fx.mult("life_more") == pytest.approx(1.28)
    out = mapsim.simulate(data, 79, fx, build(dps=200000))
    rare = next(m for m in out["monsters"] if m["rarity"] == "rare")
    assert rare["ttk_s"] == round(L79_LIFE * 8 * 1.28 / 200000, 2)


# --- modifier parsing ------------------------------------------------------------------------------

def test_real_waystone_and_tablet_ids(data):
    fx = fx_of(data, ["MapPlayerMaximumResists4", "MapMonstersElementalPenetration4", "mapmonsterdamageasfire4",
                      "MapPlayerRecoveryRate4", "MapPlayerTemporalChains1", "MapMonsterDamageIncrease4"],
               ["TowerPackSizeIncrease1", "Breach Tablet", "Irradiated Tablet", "Expedition Tablet",
                "Expedition Tablet"])
    assert fx.get("max_res") == -9 and fx.get("pen") == 15 and fx.get("extra_fire") == 22
    assert fx.mult("recovery") == pytest.approx(0.62) and fx.get("dmg_inc") == 22
    assert fx.mult("pack_more") == pytest.approx(1.10 * 1.08)    # max-res mod 10% + TemporalChains 8%
    assert fx.get("pack_inc") == 6 and "curse:Temporal Chains" in fx.flags
    assert fx.get("area_level") == 1                               # Irradiated (curated +1)
    assert {"breach", "expedition"} <= set(fx.mechanics)
    assert fx.juice_density == [(35.0, "2 Expedition tablets: +35% density (farm-expedition-tablets-core)")]
    assert not fx.unparsed


@pytest.mark.parametrize("text,key,value", [
    ("+40% monster life", "life_more", 1.4),
    ("Monsters deal 30% extra fire damage", "extra_fire", 30),
    ("Monsters deal 22% of Damage as Extra Cold", "extra_cold", 22),
    ("-10% max res", "max_res", -10),
    ("-(8-10)% maximum Player Resistances".replace("(8-10)", "9"), "max_res", -9),
    ("Players have 40% less Recovery Rate of Life and Energy Shield", "recovery", 0.6),
    ("Monster Damage Penetrates 15% Elemental Resistances", "pen", 15),
    ("20% increased Monster Damage", "dmg_inc", 20),
    ("+35% Monster Elemental Resistances", "mon_res", 35),
    ("12% increased Pack Size in Map", "pack_inc", 12),
])
def test_player_text(text, key, value):
    fx = mapsim.Effects()
    assert mapsim.apply_text(fx, text)
    got = fx.mult(key) if key in mapsim._PROD else fx.get(key)
    assert got == pytest.approx(value)


def test_unrecognised_text_is_reported_not_guessed(data):
    fx = fx_of(data, ["Monsters dance the tango", "XYZ123"])
    assert fx.unparsed == ["Monsters dance the tango", "XYZ123"] and not fx.num and not fx.prod


# --- verdicts --------------------------------------------------------------------------------------

def test_plain_map_is_smooth_and_juice_makes_it_slow(data):
    b = build()
    plain = mapsim.run(data, b, tier=15)
    assert plain["verdict"] == "smooth" and plain["estimate"] is True
    # Breach + Irradiated: level 80, whites need 2 hits; Breach is decided by rare kill speed.
    # Rares at level 80 have 248,520 life: 40k DPS -> 6.2 s (slow band), 100k DPS -> 2.5 s.
    juiced = mapsim.run(data, build(dps=40000), tier=15, tablets=["Irradiated Tablet"], juice=["Breach", "Rising Pyre"])
    assert juiced["level"]["area_level"] == 80
    assert juiced["verdict"] == "slow"
    assert any(r.startswith("Breach: ") and r.endswith(": slow") for r in juiced["reasons"]), juiced["reasons"]
    assert juiced["density"]["juice_pct"] == 40
    assert "Breach monster life/damage vs map monsters is not published" in juiced["unknown"]
    fast = mapsim.run(data, build(dps=100000), tier=15, tablets=["Irradiated Tablet"], juice=["Breach"])
    assert fast["juice"][0].endswith(": smooth"), fast["juice"]


def test_density_juice_lowers_coverage_verdict(data):
    b = build(radius=2.0)                       # clear_index 3 x pi x 4 = 37.7 m^2/s
    plain = mapsim.run(data, b, tier=15)
    assert plain["density"]["coverage"] == 38 and plain["verdict"] == "ok"
    exp = mapsim.run(data, b, tier=15, tablets=["Expedition Tablet"] * 4)
    # coverage 38 / 1.7 = 22 m^2/s is in the slow band, but whites die in one hit and rares in
    # 0.5 s: coverage pulls the verdict at most one step below kill power (CL-1).
    assert exp["density"]["juice_pct"] == 70 and exp["verdict"] == "ok"
    assert any("for this juice" in c for c in exp["change"])
    assert any("capped at 'ok': kill power is smooth" in r for r in exp["reasons"]), exp["reasons"]
    weak = mapsim.run(data, build(radius=2.0, avg_hit=20000), tier=15, tablets=["Expedition Tablet"] * 4)
    assert weak["verdict"] == "slow"             # whites 2 hits (ok) -> coverage may make it slow


def test_max_res_and_penetration_make_it_dangerous(data):
    out = mapsim.run(data, build(), tier=15, map_mods=["MapPlayerMaximumResists4", "MapMonstersElementalPenetration4"])
    assert out["verdict"] == "dangerous"
    assert out["danger"][0].startswith("fire res 75% -> effective 51%")
    assert "drop the penetration mod" in out["change"]


def test_uncapped_warning_only_for_the_element_monsters_add(data):
    """Live Ice Shot check: extra FIRE was flagged as 'uncapped cold/lightning res'."""
    b = st.from_user({"life": 5000, "es": 0, "res": {"fire": 75, "cold": 60, "lightning": 75, "chaos": 0},
                      "clear": {"skill": "Test Skill", "avg_hit": 30000.0, "hits_per_s": 3.0, "dps": 400000.0,
                                "radius_m": 3.0}})
    fire = mapsim.run(data, b, tier=10, map_mods=["Monsters deal 30% extra fire damage"])
    assert not any("uncapped" in d for d in fire["danger"]), fire["danger"]
    cold = mapsim.run(data, b, tier=10, map_mods=["Monsters deal 30% extra cold damage"])
    assert any(d.startswith("uncapped cold res while monsters add extra cold") for d in cold["danger"]), cold["danger"]


def test_reduced_recovery_warns_and_is_dangerous_in_hardcore(data):
    sc = mapsim.run(data, build(), tier=15, map_mods=["MapPlayerRecoveryRate4"])
    hc = mapsim.run(data, build(), tier=15, map_mods=["MapPlayerRecoveryRate4"], hardcore=True)
    assert sc["verdict"] == "ok" and any("less life/ES recovery" in d for d in sc["danger"])
    assert hc["verdict"] == "dangerous" and "drop the reduced-recovery mod" in hc["change"]


def test_low_physical_max_hit_vs_monster_damage(data):
    b = build(max_hit={"physical": 1500})
    out = mapsim.run(data, b, tier=15, map_mods=["20% increased Monster Damage"])
    assert out["verdict"] == "dangerous"
    ratio = 1500 / (L79_PHYS * 1.2)
    assert any(f"{ratio:.1f}x a reference rare hit" in d for d in out["danger"])
    assert "drop the increased-monster-damage mod" in out["change"]


def test_no_clear_profile_is_unknown_but_still_flags_danger(data):
    b = st.from_user({"life": 4000, "res": 75})
    out = mapsim.run(data, b, tier=15)
    assert out["verdict"] == "unknown" and any("no clear profile" in u for u in out["unknown"])
    bad = mapsim.run(data, b, tier=15, map_mods=["MapPlayerMaximumResists4", "MapMonstersElementalPenetration4"])
    assert bad["verdict"] == "dangerous"


def test_profile_without_area_data_is_never_smooth(data):
    out = mapsim.run(data, build(radius=None), tier=11)
    assert out["verdict"] == "ok" and out["reasons"][0].startswith("coverage not judged")


def test_output_stays_under_budget(data):
    mods = [m for m in data.mods if m.endswith("4") and m.startswith("Map")][:20]
    out = mapsim.run(data, build(max_hit={"physical": 1500}), tier=16, map_mods=mods + ["gibberish"] * 3,
                     tablets=["Breach Tablet", "Delirium Tablet", "Ritual Tablet", "Abyss Tablet"],
                     juice=["Rising Pyre", "Frantic Invasion"], hardcore=True)
    assert len(json.dumps(out, ensure_ascii=False)) <= mapsim.OUTPUT_BUDGET
    assert out["verdict"] == "dangerous" and out["reasons"] and out["change"]


def test_optimistic_pob_config_scales_the_clear_profile():
    b = st.from_pob_summary({"stats": {"FullDPS": 1_000_000, "AverageHit": 50000, "Speed": 4, "Life": 4000},
                             "config_assumptions": {"optimistic_config": True, "assumptions": [
                                 {"key": "enemyShocked", "value": True, "default": False, "dps_delta_pct": -50}]}})
    r = mapsim.realistic(b)
    assert r["dps"] == pytest.approx(500000) and r["clear"]["avg_hit"] == pytest.approx(25000)


# --- clear profile from PoB / typed stats ---------------------------------------------------------

def test_clear_profile_from_pob_clear_block_and_fallback():
    block = {"skill": "Ice Shot", "radius_m": 1.8, "projectiles": 3, "pierce": 2, "hits_per_s": 4.2,
             "avg_hit": 41000, "dps": 170000, "movement_speed_pct": 25, "clear_index": 120.5, "notes": ["estimate"]}
    b = st.from_pob_summary({"stats": {"FullDPS": 180000, "Life": 3000}, "clear": block})
    assert b["clear"]["clear_index"] == 120.5 and b["clear"]["basis"] == "PoB clear block"
    # E1 not landed: the PoB stats still give the hit, rate and radius (10 PoB units = 1 m).
    f = st.from_pob_summary({"stats": {"FullDPS": 180000, "AverageHit": 41000, "Speed": 4.2,
                                       "AreaOfEffectRadius": 25, "EffectiveMovementSpeedMod": 1.3}})
    assert f["clear"]["radius_m"] == 2.5 and f["clear"]["avg_hit"] == 41000 and f["clear"]["hits_per_s"] == 4.2
    assert f["clear"]["movement_speed_pct"] == 30.0 and f["clear"]["basis"] == "stats (no PoB clear block)"
    assert "clear" not in st.compact(f)
    # Typed clear numbers override PoB's field by field.
    m = st.merge(b, st.from_user({"clear": {"avg_hit": 60000}}))
    assert m["clear"]["avg_hit"] == 60000 and m["clear"]["clear_index"] == 120.5
    typed = st.from_user({"dps": "300k", "life": 4000})["clear"]
    assert typed == {"dps": 300000.0, "basis": "stats (no PoB clear block)"}
    assert not mapsim.has_profile(st.from_user({"dps": "300k"}))


# --- data loading ----------------------------------------------------------------------------------

async def test_monster_stats_fetched_once_then_read_from_disk(tmp_path, monkeypatch):
    import poe2mcp.http as http_mod

    monkeypatch.setattr(config, "SNAPSHOT_DIR", tmp_path)
    calls = []
    payload = {"79": {"life": L79_LIFE, "physical_damage": L79_PHYS}}

    class Res:
        def json(self):
            return payload

    class Client:
        async def get(self, source, url, **kw):
            calls.append((source, url))
            return Res()

    monkeypatch.setattr(http_mod, "client", lambda: Client())
    assert await monsters.monster_stats("9.9.9", fetch=False) is None
    assert await monsters.monster_stats("9.9.9") == payload
    assert await monsters.monster_stats("9.9.9") == payload
    assert calls == [("github", monsters.REPOE_MONSTER_STATS)]
    assert (tmp_path / "repoe" / "9.9.9" / monsters.STATS_FILE).is_file()


@pytest.mark.skipif(not config.GAME_DB.exists(), reason="game.db not ingested")
def test_real_game_db_rows():
    from poe2mcp.data.repo import GameRepo

    rows, way, version = monsters.rows_from_repo(GameRepo())
    d = monsters.from_rows(rows, way, {}, version)
    for mid in ("MapPlayerMaximumResists4", "MapMonstersElementalPenetration4", "MapMonsterLifeIncrease4",
                "TowerPackSizeIncrease1", "TowerAddBreachToMapsImplicit"):
        assert mid in d.mods, mid
    assert d.rarity["rare"]["life"] == 8.0 and d.area_level(15)[0] == 79


# --- tools -----------------------------------------------------------------------------------------

async def call(name: str, args: dict) -> dict:
    res = await server.mcp.call_tool(name, args)
    assert not res.is_error, res.content
    sc = res.structured_content
    if sc is None:
        return json.loads(res.content[0].text)
    return sc.get("result", sc) if set(sc) == {"result"} else sc


@pytest.fixture
def tools(monkeypatch, data):
    import poe2mcp.tools.advisor as tools_mod

    monkeypatch.setattr(config, "CONTENT_DIR", FIX / "content")
    monkeypatch.setattr(tools_mod, "active_patch", lambda: PATCH_05)
    loads = []

    async def game_data(fetch=True):
        loads.append(fetch)
        return data, None

    monkeypatch.setattr(tools_mod, "_game_data", game_data)
    server.load_modules()
    assert "poe2mcp.tools.advisor" in server.LOADED, server.FAILED.get("poe2mcp.tools.advisor")
    return loads


STATS = {"dps": "300k", "ehp": 4000, "res": 75, "chaos_res": 0}


async def test_farm_advice_gets_clear_verdicts(tools):
    out = await call("farm_advice", {"stats": {**STATS, "clear": {"avg_hit": 40000, "hits_per_s": 4, "radius_m": 3}},
                                     "atlas_progress": "T16", "playstyle": "clear"})
    item = next(x for x in out["farm_now"] if x["id"] == "fx-easy-clear")
    # The player's tier (T16) + the block's Irradiated tablet = level 81 -> one 40k hit per white.
    assert item["clear"].startswith("smooth at your T16 (whites 1 hit, rares ~0.8 s)"), item["clear"]
    weak = await call("farm_advice", {"stats": {**STATS, "clear": {"avg_hit": 20000, "hits_per_s": 4, "radius_m": 3}},
                                      "atlas_progress": "T16", "playstyle": "clear"})
    item = next(x for x in weak["farm_now"] if x["id"] == "fx-easy-clear")
    # Breach is judged on rare kills (0.8 s): 2-hit whites make it "ok", not "slow" (CL-4).
    assert item["clear"].startswith("ok at your T16 (whites 2 hits, rares ~0.8 s)"), item["clear"]


async def test_farm_advice_without_clear_profile_loads_nothing(tools):
    out = await call("farm_advice", {"stats": STATS, "atlas_progress": "T16", "playstyle": "clear"})
    assert tools == [] and not any("clear" in x for x in out["farm_now"] + out["next_tier"])


async def test_map_clear_tool(tools):
    err = await call("map_clear", {"stats": STATS})
    assert "tier" in err["error"]
    out = await call("map_clear", {"stats": {**STATS, "clear": {"avg_hit": 40000, "hits_per_s": 4, "radius_m": 3}},
                                   "tier": 15, "map_mods": ["MapPlayerMaximumResists4", "+40% monster life"],
                                   "tablets": "Breach Tablet", "juice": ["fx-easy-clear"]})
    assert out["verdict"] in mapsim.VERDICTS and out["estimate"] is True
    assert out["level"]["area_level"] == 80                 # tier 15 + the strategy's Irradiated tablet
    assert out["map"]["strategies"] == ["fx-easy-clear"] and out["map"]["juice"] == ["Breach"]
    assert out["stats_source"] == "user stats" and out["patch"] == "0.5.5.10"
    assert len(json.dumps(out, ensure_ascii=False)) <= mapsim.OUTPUT_BUDGET


def test_curated_juice_blocks_resolve(data):
    """Every `juice` block in data/content resolves to known mechanics/tablets/nodes."""
    cat = model.load_catalog()
    blocks = [e for e in cat.strategies if isinstance(e.get("juice"), dict)]
    assert len(blocks) >= 10
    for e in blocks:
        fx = mapsim.Effects()
        mapsim.apply_block(data, fx, e.get("juice"))
        assert not fx.unparsed, (e.id, fx.unparsed)
        for m in e.get("juice").get("mechanics") or []:
            assert m in fx.mechanics, (e.id, m)
    lavish = mapsim.run(data, build(), juice=["farm-breach-catalyst-lavish"], catalog=cat)
    assert lavish["level"]["area_level"] == 80 and lavish["density"]["juice_pct"] == 40
    assert lavish["map"]["strategies"] == ["farm-breach-catalyst-lavish"]
    # No waystone tier in the block: the strategy's stage gives it (early_endgame -> T1, level 65).
    basic = mapsim.run(data, build(), juice=["farm-abyss-pits-and-exiles-basic"], catalog=cat)
    assert basic["level"]["area_level"] == 65 and basic["density"]["juice_pct"] == 25


def test_mid_tier_max_res_mod_alone_is_a_warning_not_smooth(data):
    out = mapsim.run(data, build(), tier=15, map_mods=["MapPlayerMaximumResists3"])     # -(6-8)% -> -7
    assert out["verdict"] == "ok"
    assert out["danger"] == [next(d for d in out["danger"] if "effective 68%" in d and "x1.28" in d)]


async def test_map_clear_accepts_tier_text(tools):
    out = await call("map_clear", {"stats": {**STATS, "clear": {"avg_hit": 40000, "hits_per_s": 4, "radius_m": 3}},
                                   "tier": "T11"})
    assert out["level"]["area_level"] == 75
    bad = await call("map_clear", {"stats": STATS, "tier": "red"})
    assert "not a waystone tier" in bad["error"]


# --- CF2 (CL-1..CL-4): mod wordings, tooltips, safety, tier bands, juice, farm tier, KB ----------

@pytest.mark.parametrize("text,key,value", [
    ("Players have -10% to all maximum Resistances", "max_res", -10),
    ("Monsters have 30% increased Attack Speed", "mon_speed", 30),
    ("Monsters have 15% increased Attack, Cast and Movement Speed", "mon_speed", 15),
    ("Rare Monsters have 1 additional Modifier", "rare_extra", 1),
    ("rare monsters have an extra modifier", "rare_extra", 1),
    ("12% increased Pack size", "pack_inc", 12),
    ("Monster Pack Size: +17%", "pack_inc", 17),
    ("40% more Monster Life", "life_more", 1.4),
    ("Monsters deal 30% of Damage as Extra Cold", "extra_cold", 30),
    ("+40% жизни монстрам", "life_more", 1.4),
    ("монстры наносят 20% урона как доп. холод", "extra_cold", 20),
    ("-10% к максимальным сопротивлениям", "max_res", -10),
    ("монстры имеют 30% увеличенной скорости атаки", "mon_speed", 30),
    ("редкие монстры имеют доп. модификатор", "rare_extra", 1),
])
def test_game_and_player_wordings(text, key, value):
    fx = mapsim.Effects()
    missed: list[str] = []
    assert mapsim.apply_text(fx, text, unparsed=missed) and not missed
    got = fx.mult(key) if key in mapsim._PROD else fx.get(key)
    assert got == pytest.approx(value)


def test_ignited_ground_wordings():
    for text in ("Area has patches of Ignited Ground", "горящая земля"):
        fx = mapsim.Effects()
        assert mapsim.apply_text(fx, text) and "ground:ignited" in fx.flags


def test_numberless_shorthand_reads_the_game_data_mod(data):
    fx = fx_of(data, ["-max res", "доп. урон холодом"], ["+pack size"])
    assert fx.get("max_res") == -9                      # MapPlayerMaximumResists4 -(8-10)% mid-roll
    assert fx.get("extra_cold") == 22                   # MapMonsterDamageAsCold4 (20-24)%
    assert fx.get("pack_inc") == 6                      # TowerPackSizeIncrease1 (5-7)%
    assert not fx.unparsed and len(fx.assumed) == 3
    assert any("MapPlayerMaximumResists4" in a for a in fx.assumed)
    out = mapsim.run(data, build(), tier=15, map_mods=["-max res"])
    assert out["danger"] and out["confidence"]["level"] == "reduced"


def test_unparsed_lines_are_listed_and_lower_confidence(data):
    """CL-2/CL-4: a line inside a multi-line item was dropped silently when another line parsed."""
    clean = mapsim.run(data, build(), tier=15, map_mods=["-8% maximum Player Resistances"])
    assert clean["confidence"] == {"level": "normal"}
    out = mapsim.run(data, build(), tier=15, map_mods=["-8% maximum Player Resistances\nMonsters dance the tango"])
    assert out["map"]["unparsed"] == ["Monsters dance the tango"]
    assert out["unknown"][0].startswith("1 mod(s) not understood, the verdict ignores them: Monsters dance the tango")
    assert out["confidence"]["level"] == "low" and "1 mod(s) not understood" in out["confidence"]["why"]


TOOLTIP = """Item Class: Waystones
Rarity: Rare
Doom Sanctum
Waystone (Tier 12)
--------
Waystone Tier: 12
Revives Available: 0
Monster Pack Size: +17%
Magic Monsters: +45%
Rare Monsters: +18%
Item Rarity: +31%
Waystone Drop Chance: +210%
--------
Item Level: 79
--------
Monster Damage Penetrates 14% Elemental Resistances
-8% maximum Player Resistances
Players have 40% less Recovery Rate of Life and Energy Shield
Monsters have 15% increased Attack, Cast and Movement Speed
Area has patches of Ignited Ground
Rare Monsters have 1 additional Modifier
--------
Can be used in a Map Device, allowing you to enter a Map. Waystones can only be used once.
--------
Corrupted
"""


def test_pasted_waystone_tooltip_gives_tier_and_header_numbers(data):
    out = mapsim.run(data, build(), map_mods=[TOOLTIP])
    assert "error" not in out and out["level"]["area_level"] == 76
    assert "unparsed" not in out["map"] and len(out["map"]["mods"]) == 6
    tip = out["map"]["tooltip"]
    assert (tip["tier"], tip["item_level"], tip["revives"], tip["pack_size"]) == (12, 79, 0, 17)
    assert tip["rewards_pct"] == {"rarity": 31, "waystone_drop": 210}
    assert out["density"]["x"] == 1.17 and out["density"]["magic_x"] == 1.45 and out["density"]["rare_x"] == 1.18
    assert any("revives available: 0" in c for c in out["safety"]["checks"])


async def test_map_clear_tool_reads_the_tier_from_a_tooltip(tools):
    out = await call("map_clear", {"stats": {**STATS, "clear": {"avg_hit": 40000, "hits_per_s": 4, "radius_m": 3}},
                                   "map_mods": TOOLTIP})
    assert "error" not in out and out["map"]["tooltip"]["tier"] == 12 and out["level"]["area_level"] == 76


def es_build(**kw) -> st.BuildStats:
    """CL-2: HC Infernalist (PoB numbers): ES-heavy, capped res, physical the weakest max hit."""
    return st.from_user({"life": 1665, "es": 5939, "level": 92,
                         "res": {"fire": 76, "cold": 75, "lightning": 75, "chaos": 75},
                         "max_hit": {"physical": 8809, "fire": 31300, "cold": 30200, "lightning": 30200},
                         "clear": {"skill": "Dark Consequences", "avg_hit": 63000, "hits_per_s": 8.92,
                                   "dps": 564000, "radius_m": 1.8, "movement_speed_pct": 20}, **kw})


def test_hardcore_safety_flags_the_weak_physical_layer(data):
    sc = mapsim.run(data, es_build(), tier=12, juice=["Ritual", "Abyss"])
    hc = mapsim.run(data, es_build(), tier=12, juice=["Ritual", "Abyss"], hardcore=True)
    assert sc["safety"]["checks"] and hc["safety"]["checks"]          # always present
    assert hc["verdict"] != "smooth" and hc["safety"]["level"] == "caution"
    assert any("weakest layer" in c for c in hc["safety"]["checks"])
    fast = mapsim.run(data, es_build(), tier=12, hardcore=True,
                      map_mods=["Monsters have 15% increased Attack, Cast and Movement Speed"])
    assert fast["verdict"] == "dangerous" and fast["safety"]["level"] == "risky"
    assert any("physical is your weakest layer" in d and "attack/cast speed" in d for d in fast["danger"])


def test_reduced_recovery_names_the_build_pool(data):
    out = mapsim.run(data, es_build(), tier=12, map_mods=["Players have 40% less Recovery Rate of Life and Energy Shield"])
    line = next(d for d in out["danger"] if "less life/ES recovery" in d)
    assert "ES-heavy pool (5939 ES / 1665 life)" in line


def test_uncapped_res_and_level_gap_without_any_map_mod(data):
    """CL-3: level 54 Witchhunter with 10% lightning / 25% cold res at T12, plain map."""
    wh = st.from_user({"life": 1170, "es": 0, "level": 54,
                       "res": {"fire": 53, "cold": 25, "lightning": 10, "chaos": 11},
                       "clear": {"avg_hit": 1809, "hits_per_s": 1.49, "dps": 2939, "projectiles": 1}})
    out = mapsim.run(data, wh, tier=12)
    assert out["verdict"] == "dangerous" and out["safety"]["level"] == "risky"
    assert any(d.startswith("uncapped res") and "lightning 10% (-65)" in d and "x3.60" in d for d in out["danger"])
    assert any("character level 54 is 22 below area level 76" in d for d in out["danger"])
    # Near-capped res (CL-1: cold 71, lightning 73) is listed but does not change a softcore verdict.
    near = mapsim.run(data, build(res=72), tier=1)
    assert near["verdict"] == "smooth" and any("uncapped res" in c for c in near["safety"]["checks"])


def test_verdict_follows_the_tier(data):
    """CL-1: one arrow, no pierce (clear_index 9.2): 'slow' at every tier from T1 to juiced T16."""
    ice = st.from_user({"life": 1887, "es": 1738, "level": 90, "res": {"fire": 75, "cold": 71, "lightning": 73},
                        "clear": {"skill": "Ice Shot", "avg_hit": 18161, "hits_per_s": 1.53, "dps": 27739,
                                  "projectiles": 1, "movement_speed_pct": 23}})
    t1, t10, t15 = (mapsim.run(data, ice, tier=t) for t in (1, 10, 15))
    assert t1["verdict"] == "ok" and t10["verdict"] == "slow" and t15["verdict"] == "slow"
    assert t1["verdict_basis"].startswith("kill power smooth; coverage ok") and "Bands:" in t1["verdict_basis"]
    juiced = mapsim.run(data, ice, tier=16, map_mods=["Monsters deal 30% of Damage as Extra Cold"],
                        hardcore=True)
    assert juiced["verdict"] == "dangerous"                 # 71% cold + extra cold, hardcore
    assert any(d.startswith("uncapped cold res while monsters add extra cold") for d in juiced["danger"])
    assert mapsim.run(data, build(), tier=1)["verdict"] == "smooth"


def test_breach_and_delirium_are_judged_on_different_curated_facts(data):
    """CL-4: Breach and Delirium gave identical output. Whites take 2 hits, rares die instantly,
    the radius is small: Breach (rare kills) is fine, Delirium (pace) is not."""
    b = build(avg_hit=20000, dps=2_000_000, radius=1.0)
    br = mapsim.run(data, b, tier=15, juice=["Breach"])
    de = mapsim.run(data, b, tier=15, juice=["делириум"])
    assert br["juice"][0].startswith("Breach: kills extend the decaying bar") and br["juice"][0].endswith(": smooth")
    assert de["juice"][0].startswith("Delirium: the fog moves on") and de["juice"][0].endswith(": slow")
    assert br["map"]["juice_facts"] != de["map"]["juice_facts"]
    assert "Breach monster scaling not published" in " ".join(br["confidence"]["why"])


def test_expedition_says_remnants_are_not_modelled(data):
    out = mapsim.run(data, build(), tier=12, juice=["Expedition"])
    assert "remnant modifiers" in out["juice"][0] and "NOT modelled" in out["juice"][0]
    assert "Expedition remnant modifiers not modelled" in out["confidence"]["why"]


async def test_farm_advice_uses_the_players_tier(tools):
    out = await call("farm_advice", {"stats": {**STATS, "clear": {"avg_hit": 40000, "hits_per_s": 4, "radius_m": 3}},
                                     "atlas_progress": "T8-T12", "playstyle": "clear"})
    lines = [x["clear"] for k in ("farm_now", "almost_ready", "next_tier") for x in out[k] if "clear" in x]
    assert lines and all(" at your T12 " in x for x in lines), lines
    assert mapsim.player_tier("T8-T12") == 12 and mapsim.player_tier("тир 15") == 15


def test_farm_advice_judges_the_main_skill_dps():
    """CL-1/CL-3: FullDPS (Ice Shot + channelled Snipe) 39k was used while map_clear used 27.7k."""
    from poe2mcp.advisor import advise

    s = st.from_pob_summary({"stats": {"FullDPS": 39265, "Life": 1887, "FireResist": 75, "ColdResist": 75,
                                       "LightningResist": 75, "ChaosResist": 0},
                             "clear": {"skill": "Ice Shot", "dps": 27739, "avg_hit": 18161, "hits_per_s": 1.53}})
    out, note = advise.main_skill_dps(s, s)
    assert out["dps"] == 27739 and note["skill"] == "Ice Shot" and note["pob_full_dps"] == 39265
    typed = st.merge(s, st.from_user({"dps": 50000}))
    assert advise.main_skill_dps(typed, typed)[1] is None          # a typed DPS wins


def test_kb_waystone_danger_rule_is_not_superseded_by_a_ui_note():
    """CL-4: the 1.0 UI/trade note mentions 'Waystone monster level tooltip' after its colon; it
    marked the 0.5 waystone mod-danger rule OUTDATED. Only same-entity entries supersede."""
    from poe2mcp.kb import index
    from poe2mcp.kb.model import Chunk

    def chunk(cid, title, patch, tags):
        return Chunk(id=f"content:{cid}", source_kind="curated", title=title, text=title, patch=patch,
                     category="mechanic", tags=tags, confidence="verified")

    old = chunk("mech-waystone-mod-danger", "Waystone (map) modifiers: which are dangerous for which defences",
                "0.5", ["waystone", "map mods", "dangerous mods"])
    ui = chunk("p10-ui-trade-currency", "UI: trade market filters, currency stack order, Waystone monster level "
               "tooltip", "1.0", ["ui", "trade", "currency", "waystone", "qol"])
    combo, combo10 = chunk("mech-combo", "Combo", "0.5", ["combo"]), chunk("m10-combo-6s", "Combo in 1.0: falls "
                                                                           "off after 6 s", "1.0", ["combo"])
    index.link_newer([old, ui, combo, combo10])
    assert "superseded_by_newer" not in old.extra
    assert combo.extra["superseded_by_newer"] == ["content:m10-combo-6s"]      # same entity still links
    rows = [{"id": c.id, "title": c.title, "patch": c.patch, "tags": c.tags, "extra": dict(c.extra), "text": c.text,
             "category": c.category, "source_kind": c.source_kind} for c in (old, ui)]
    index.mark_supersession(rows)
    assert "superseded_by" not in rows[0]


def test_coverage_bands_on_the_weighted_pob_scale(data):
    """CF1 landed sub-effect shards and damage-weighted lanes: Ice Shot clear_index 9.2 -> 119.1."""
    ice = st.from_pob_summary({"stats": {"FullDPS": 39265, "Life": 1887, "FireResist": 75, "ColdResist": 75,
                                         "LightningResist": 75, "PhysicalMaximumHitTaken": 3995},
                               "clear": {"skill": "Ice Shot", "avg_hit": 18161, "hits_per_s": 1.53, "dps": 27739,
                                         "projectiles": 1, "secondary_projectiles": 12, "clear_index": 119.1,
                                         "dps_basis": "CombinedDPS of Ice Shot alone (single target)"}})
    t1, t15 = mapsim.run(data, ice, tier=1), mapsim.run(data, ice, tier=15)
    assert t1["verdict"] == "smooth" and t1["density"]["coverage"] == 119
    assert t15["verdict"] == "slow" and t15["verdict_basis"].startswith("kill power slow; coverage ok (60")
    assert t1["build"]["dps"] == "28k" and t1["build"]["dps_basis"].startswith("CombinedDPS of Ice Shot alone")


def test_fallback_clear_index_has_the_bridge_shape_and_says_it_is_cruder():
    c = {"hits_per_s": 1.5, "projectiles": 1, "secondary": [{"part": "Shards", "projectiles": 12, "damage_share": 0.5}]}
    assert mapsim.clear_index(c) == pytest.approx(1.5 * (6 + 12 * 6 * 0.5))
    assert mapsim.clear_index({"hits_per_s": 1.5, "projectiles": 1, "secondary_projectiles": 12}) == pytest.approx(1.5 * 78)
    out = mapsim.simulate(_data(), 79, mapsim.Effects(),
                          st.from_user({"clear": {"avg_hit": 30000, "hits_per_s": 1.5, "projectiles": 1}}))
    assert "fallback formula (cruder)" in out["build"]["basis"]


def _data() -> monsters.GameData:
    raw = json.loads((FIX / "mapsim_gamedata.json").read_text(encoding="utf-8"))
    return monsters.from_rows(raw["mods"], raw["waystones"], raw["monster_stats"], raw["version"])
