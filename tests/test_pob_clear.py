"""Clear speed of a build (build_summary `clear`, clear metrics in the rank tools, clear_changes
in what-if/mutation results).

Pure tests cover the clear_index formula, PoB units -> metres and the presentation; tests marked
`pob` run the real Path of Building on fixture builds (`uv run pytest -m pob`).
"""

from __future__ import annotations

import math
import re
from pathlib import Path

import pytest

from poe2mcp.pob import engine as engine_mod
from poe2mcp.pob import codec, setup
from poe2mcp.pob.engine import (
    CLEAR_LANE_M2,
    CLEAR_PIERCE_CAP,
    METRICS,
    POB_UNITS_PER_METRE,
    PobEngine,
    clear_alt_block,
    clear_block,
    clear_changes,
    clear_index,
    clear_metric_note,
    pick_clear_swap,
    units_to_metres,
)

FIXTURES = Path(__file__).parent / "fixtures" / "pob"
BRIDGE = Path(engine_mod.__file__).with_name("bridge.lua")
GOLDEN_TAG = "v0.23.1"


# -- pure ---------------------------------------------------------------------------------------
def test_units_to_metres():
    assert POB_UNITS_PER_METRE == 10
    assert units_to_metres(18) == pytest.approx(1.8)
    assert units_to_metres(56) == pytest.approx(5.6)
    assert units_to_metres(0) == 0
    assert units_to_metres(None) is None


def test_pob_source_says_ten_units_per_metre():
    """The conversion is PoB's own: CalcOffence derives the 'Metres' output as radius / 10 and
    CalcSections displays it with an 'm' suffix."""
    info = setup.active()
    if info is None:
        pytest.skip("PoB not installed")
    src = Path(info["path"]) / "src" / "Modules"
    off = (src / "CalcOffence.lua").read_text(encoding="utf-8", errors="replace")
    assert re.search(r"output\.AreaOfEffectRadiusMetres\s*=\s*output\.AreaOfEffectRadius\s*/\s*10\b", off)
    sections = (src / "CalcSections.lua").read_text(encoding="utf-8", errors="replace")
    assert "{1:output:AreaOfEffectRadiusMetres}m" in sections


def test_clear_index_area_and_projectiles():
    # area only: hits/s x pi r^2
    assert clear_index(2.0, 1.0) == pytest.approx(2 * math.pi)
    # projectiles: 3 x (1 + 2 chains + 2 pierce / 2 + 1 fork) x 6 m^2 lane = 90 per hit
    assert clear_index(1.0, None, projectiles=3, chains=2, pierce=2, fork=1, split=0) == pytest.approx(90)
    # both: the larger coverage counts (here the area: pi x 9 > 1 x 6)
    assert clear_index(1.0, 3.0, projectiles=1) == pytest.approx(math.pi * 9)
    assert clear_index(1.0, 0.5, projectiles=1) == pytest.approx(CLEAR_LANE_M2)
    # "pierces all targets" (PoB 100) counts as the cap
    assert clear_index(1.0, None, projectiles=1, pierce=100) == pytest.approx((1 + CLEAR_PIERCE_CAP / 2) * CLEAR_LANE_M2)
    # a chaining skill without projectiles (Arc-like) counts as one
    assert clear_index(1.0, None, chains=4) == pytest.approx(5 * CLEAR_LANE_M2)
    # split adds segments like fork
    assert clear_index(1.0, None, projectiles=2, split=2) == pytest.approx(2 * 3 * CLEAR_LANE_M2)


def test_clear_index_weights_lanes_by_damage_and_adds_sub_effects():
    """CF1: lanes count by the damage they keep, sub-effect stat sets (Ice Shot's shards) add
    their weighted coverage; without the weights the formula is the raw one."""
    # Pierce III: 'pierces all' (100) weighted 0.8+0.6+0.4+0.2+0 = 2 lanes, not 5
    raw = clear_index(1.0, None, projectiles=1, pierce=100)
    weighted = clear_index(1.0, None, projectiles=1, pierce=100, pierce_lanes=2.0)
    assert raw == pytest.approx((1 + 5 / 2) * CLEAR_LANE_M2) and weighted == pytest.approx(2 * CLEAR_LANE_M2)
    # Chain II: 3 lanes at half damage
    assert clear_index(1.0, None, projectiles=1, chains=2, lane_mult=0.5) == pytest.approx(1.5 * CLEAR_LANE_M2)
    # chain lanes weighted separately from the raw chain count
    assert clear_index(2.0, None, projectiles=1, chains=4, chain_lanes=1.0) == pytest.approx(2 * 2 * CLEAR_LANE_M2)
    # shards: 12 projectiles at full share per arrow = 72 m^2 on top of the arrow's lane
    assert clear_index(1.5, None, projectiles=1, secondary_m2=72.0) == pytest.approx(1.5 * (CLEAR_LANE_M2 + 72))
    # a sub-effect alone still counts (no own area/projectile data on the main set)
    assert clear_index(1.0, None, secondary_m2=10.0) == pytest.approx(10.0)


def test_bridge_documents_weights_and_sub_effects():
    lua = BRIDGE.read_text(encoding="utf-8")
    assert "display_statset_hide_usage_stats" in lua and '"PiercedCount"' in lua
    assert "ClearSecondaryCoverage" in lua and "ClearLaneMult" in lua
    assert "0.8, 0.6, 0.4, 0.2, 0" in lua                      # Pierce III example in the formula comment


def test_pick_clear_swap_least_dps_cost_and_budget():
    """CL-1/CL-3: equal clear gains go to the slot that costs least DPS (not the first slot);
    slots over max_dps_loss_pct are not picked while another slot is within it."""
    slots = [{"index": 2, "name": "Elemental Armament II", "delta": 119.1, "dps": -4871.0},
             {"index": 3, "name": "Cold Attunement", "delta": 119.1, "dps": -1847.0},
             {"index": 4, "name": "Ricochet II", "delta": 119.1, "dps": 0.0},
             {"index": 5, "name": "Rapid Attacks II", "delta": 78.0, "dps": -4782.0},
             {"index": 6, "name": "Ice Bite II", "delta": 119.1, "dps": 0.0}]
    slot, over = pick_clear_swap(slots, 27739.0, 5.0, 0.01)
    assert slot["name"] == "Ricochet II" and over is False
    # a slightly better clear gain over the budget loses to a within-budget one
    slots2 = [{"index": 2, "name": "A", "delta": 120.0, "dps": -4871.0},
              {"index": 4, "name": "B", "delta": 100.0, "dps": -100.0}]
    assert pick_clear_swap(slots2, 27739.0, 5.0, 0.01) == (slots2[1], False)
    assert pick_clear_swap(slots2, 27739.0, None, 0.01) == (slots2[0], False)   # no budget: best gain
    # every slot over budget (Chain II costs ~50%): least-cost slot, flagged
    chain = [{"index": 2, "name": "A", "delta": 59.5, "dps": -16510.0},
             {"index": 4, "name": "B", "delta": 59.5, "dps": -14075.0}]
    assert pick_clear_swap(chain, 27739.0, 5.0, 0.01) == (chain[1], True)


def test_clear_block_sub_effects_weights_and_dps_basis():
    stats = {"ProjectileCount": 1, "ChainMax": 2, "PierceCount": 100, "Speed": 1.5, "AverageDamage": 1000.0,
             "CombinedDPS": 1500.0, "FullDPS": 2400.0, "ClearLaneMult": 0.5, "ClearChainLanes": 2.0,
             "ClearPierceLanes": 2.0, "ClearSecondaryCoverage": 54.0,
             "ClearSecondary": [{"label": "Shards", "ProjectileCount": 12, "AverageHit": 450.0, "weight": 0.45,
                                 "coverage": 54.0}]}
    c = clear_block(stats, {"name": "Ice Shot"}, full_dps_parts=[{"name": "Ice Shot", "dps": 1500},
                                                                  {"name": "Snipe", "dps": 900}])
    assert c["projectiles"] == 1 and c["secondary_projectiles"] == 12
    assert c["secondary"] == [{"part": "Shards", "projectiles": 12, "radius_m": None, "avg_hit": 450.0,
                               "damage_share": 0.45}]
    assert c["lane_weights"] == {"support_damage": 0.5, "pierce_lanes": 2.0}   # chains keep full damage
    lanes = 1 * (1 + 2 + 2 / 2) * 0.5 * CLEAR_LANE_M2
    assert c["clear_index"] == pytest.approx(round(1.5 * (lanes + 54), 1))
    notes = " | ".join(c["notes"])
    assert "Shards: 12 projectiles at 45% of the main hit" in notes and "Pierce III" in notes
    # dps is the skill's own CombinedDPS; FullDPS is named as something else
    assert c["dps"] == 1500 and c["full_dps"] == 2400 and "Ice Shot alone" in c["dps_basis"]
    assert "Snipe" in notes and "FullDPS 2400" in notes
    # same dps: no full_dps line
    single = clear_block({**stats, "FullDPS": 1500.0}, {"name": "Ice Shot"})
    assert "full_dps" not in single and "secondary_projectiles" in single
    # secondary projectiles move in clear_changes
    cc = clear_changes(stats, {**stats, "ClearSecondary": [{"label": "Shards", "ProjectileCount": 14,
                                                            "weight": 0.45, "coverage": 63.0}],
                               "ClearSecondaryCoverage": 63.0})
    assert cc["secondary_projectiles"]["delta"] == 2 and cc["clear_index"]["delta"] > 0


def test_clear_index_without_data_is_none():
    assert clear_index(None, 2.0) is None
    assert clear_index(0, 2.0) is None
    assert clear_index(1.5, None) is None                        # no radius, no projectiles/chains
    assert clear_index(1.5, None, projectiles=0, chains=0) is None


def test_bridge_formula_constants_match_python():
    """bridge.lua clearIndex (the ranking metric) and engine.clear_index (summary) share a formula."""
    lua = BRIDGE.read_text(encoding="utf-8")
    assert float(re.search(r"local CLEAR_LANE_M2 = ([\d.]+)", lua).group(1)) == CLEAR_LANE_M2
    assert int(re.search(r"local CLEAR_PIERCE_CAP = (\d+)", lua).group(1)) == CLEAR_PIERCE_CAP
    assert "math.pi * (r / 10) ^ 2" in lua                     # radius in units -> metres, as units_to_metres


def test_clear_metrics_are_rank_metrics():
    for m in ("AreaOfEffectRadius", "ProjectileCount", "ChainMax", "PierceCount", "ClearIndex",
              "EffectiveMovementSpeedMod"):
        assert m in METRICS


STATS_AREA = {"AreaOfEffectRadius": 18, "AreaOfEffectMod": 1.35, "Speed": 2.0, "HitSpeed": 4.0,
              "AverageHit": 1234.6, "CombinedDPS": 9876.4, "FullDPS": 20000, "EffectiveMovementSpeedMod": 1.248,
              "Duration": 4.0, "Cooldown": 0}
STATS_PROJ = {"ProjectileCount": 2.5, "ChainMax": 2, "PierceCount": 100, "ForkCountMax": 1, "SplitCount": 0,
              "Speed": 1.5, "AverageDamage": 500.0, "CombinedDPS": 700.0, "EffectiveMovementSpeedMod": 1.0}


def test_clear_block_area_skill():
    c = clear_block(STATS_AREA, {"name": "Dark Consequences", "groupLabel": "Despair"})
    assert c["skill"] == "Dark Consequences"
    assert c["radius_m"] == 1.8 and c["radius_secondary_m"] is None
    assert c["projectiles"] is None and c["chains"] is None and c["pierce"] is None
    assert c["hits_per_s"] == 4.0                                # HitSpeed wins over Speed
    assert c["avg_hit"] == 1235 and c["dps"] == 9876               # the skill's own CombinedDPS
    assert c["movement_speed_pct"] == 24.8
    assert c["duration_s"] == 4.0 and c["cooldown_s"] is None      # cooldown 0 = none
    assert c["clear_index"] == pytest.approx(round(4.0 * math.pi * 1.8 ** 2, 1))
    assert c["notes"][0].startswith("clear_index (estimate")
    assert any("duration_s" in n for n in c["notes"])
    assert "radius_units" not in c                               # detail only
    d = clear_block(STATS_AREA, {"name": "Dark Consequences"}, detail=True)
    assert d["radius_units"] == 18 and d["area_mod"] == 1.35


def test_clear_block_projectile_skill_notes():
    c = clear_block(STATS_PROJ, {"name": "Ice Shot", "minion": True})
    assert c["projectiles"] == 2.5 and c["chains"] == 2 and isinstance(c["chains"], int)
    assert c["pierce"] == 100 and c["fork"] == 1 and c["split"] == 0
    assert c["hits_per_s"] == 1.5 and c["avg_hit"] == 500.0         # attacks: AverageDamage
    assert c["movement_speed_pct"] == 0
    assert c["clear_index"] == pytest.approx(round(1.5 * 2.5 * (1 + 2 + 2.5 + 1) * CLEAR_LANE_M2, 1))
    notes = " | ".join(c["notes"])
    assert "summons minions" in notes and "pierces every target" in notes and "chance-based" in notes


def test_clear_block_without_area_or_projectiles():
    c = clear_block({"Speed": 1.2, "CombinedDPS": 100}, {"name": "Strike"})
    assert c["clear_index"] is None
    assert any("not estimated" in n for n in c["notes"])


def test_clear_changes_reports_only_moved_clear_fields():
    base = {"AreaOfEffectRadius": 56, "AreaOfEffectRadiusSecondary": 36, "Speed": 1.0,
            "EffectiveMovementSpeedMod": 1.1, "Life": 100}
    new = {"AreaOfEffectRadius": 39, "AreaOfEffectRadiusSecondary": 36, "Speed": 1.0,
           "EffectiveMovementSpeedMod": 1.1, "Life": 200}
    cc = clear_changes(base, new)
    assert set(cc) == {"radius_m", "clear_index"}
    assert cc["radius_m"]["base"] == 5.6 and cc["radius_m"]["new"] == 3.9 and cc["radius_m"]["delta"] < 0
    assert cc["clear_index"]["delta"] < 0
    assert clear_changes(base, dict(base)) == {}
    mv = clear_changes(base, {**base, "EffectiveMovementSpeedMod": 1.25, "Speed": 1.5})
    assert mv["movement_speed_pct"]["delta"] == pytest.approx(15) and mv["hits_per_s"]["delta"] == 0.5


def test_clear_alt_block_top_three_by_dps():
    groups = [{"group": i, "skill": f"S{i}", "dps": d, "AreaOfEffectRadius": r, "ProjectileCount": p,
               "ClearIndex": ci}
              for i, d, r, p, ci in ((1, 10, 20, None, 12.0), (2, 500, None, 3, 40.04), (3, 50, None, None, 0),
                                     (4, 300, 25, 1, 7.0))]
    alt = clear_alt_block(groups)
    assert [a["skill"] for a in alt] == ["S2", "S4", "S3"]
    assert alt[0] == {"group": 2, "skill": "S2", "radius_m": None, "projectiles": 3, "dps": 500,
                      "clear_index": 40.0}
    assert alt[1]["radius_m"] == 2.5 and alt[2]["clear_index"] is None


def test_clear_metric_note():
    assert clear_metric_note("FullDPS", 100) is None
    assert "56 = 5.6 m" in clear_metric_note("AreaOfEffectRadius", 56)
    assert "estimate" in clear_metric_note("ClearIndex", 10)
    assert "base is 0" in clear_metric_note("ChainMax", 0)


# -- real PoB -----------------------------------------------------------------------------------
# witch_infernalist_despair: main skill Dark Consequences (Despair, an area); group 4 Orb of
# Storms (area 5.6 m, secondary 3.6 m on v0.23.1). mercenary_gemling_t05: main skill Ice Shot
# (group 8, one projectile, no chains/pierce); Herald of Thunder (group 10) has a token 0.008 DPS.
INFERNALIST = "witch_infernalist_despair"
GEMLING = "mercenary_gemling_t05"
ORB_GROUP = 4
ICE_SHOT_GROUP = 8
RICOCHET_INDEX = 4

MS_RING = """Item Class: Rings
Rarity: Rare
Swift Loop
Sapphire Ring
--------
Item Level: 80
--------
+25% to Cold Resistance (implicit)
--------
25% increased Movement Speed
"""


@pytest.fixture(scope="module")
def pob_ready():
    if setup.active() is None:
        pytest.skip("PoB not installed: run poe2mcp.pob.setup.update_pob()")
    return setup.active()


@pytest.fixture
async def eng(tmp_path, pob_ready):
    e = PobEngine(db_path=tmp_path / "state.db")
    yield e
    await e.close()


@pytest.fixture
def no_price(monkeypatch):
    async def none(name):              # keep the PoB tests off the network
        return None

    monkeypatch.setattr(engine_mod, "_price_divine", none)


def _code(name: str) -> str:
    return (FIXTURES / f"{name}.code.txt").read_text().strip()


@pytest.mark.pob
async def test_summary_clear_of_an_area_skill_and_alt_groups(eng, pob_ready):
    bid = (await eng.load(_code(INFERNALIST)))["build_id"]
    s = await eng.summary(bid)
    c = s["clear"]
    assert c["skill"] == "Dark Consequences"
    assert c["radius_m"] > 0 and c["hits_per_s"] > 0 and c["dps"] > 0 and c["avg_hit"] > 0
    assert c["projectiles"] is None                              # not a projectile skill
    assert c["movement_speed_pct"] == pytest.approx((s["stats"]["EffectiveMovementSpeedMod"] - 1) * 100, abs=0.06)
    assert c["clear_index"] == pytest.approx(c["hits_per_s"] * math.pi * c["radius_m"] ** 2, rel=0.01)
    alt = s["clear_alt"]
    assert 0 < len(alt) <= 3 and all(a["dps"] >= 1 for a in alt)
    assert [a["dps"] for a in alt] == sorted((a["dps"] for a in alt), reverse=True)
    assert all(a["skill"] != "Wolf Pack" for a in alt)           # minion groups are left out
    orb = next(a for a in alt if a["group"] == ORB_GROUP)
    assert orb["skill"] == "Orb of Storms" and orb["radius_m"] > c["radius_m"]
    # the ranking metric ClearIndex (bridge.lua) is the summary's formula (engine.clear_index)
    r = await eng.rank_passives(bid, metric="ClearIndex", limit=1, max_distance=2, max_seconds=2)
    assert r["metric"] == "ClearIndex" and r["base"] == pytest.approx(c["clear_index"], abs=0.06)
    if pob_ready["tag"] == GOLDEN_TAG:
        assert c["radius_m"] == 1.8 and orb["radius_m"] == 5.6


@pytest.mark.pob
async def test_summary_clear_of_a_projectile_skill_counts_its_shards(eng):
    """CF1 / CL-1: Ice Shot's arrow sprays a cone of shards (stat set 'Shards'): they are part of
    its clear, not 1 projectile with nothing else."""
    bid = (await eng.load(_code(GEMLING)))["build_id"]
    s = await eng.summary(bid)
    c = s["clear"]
    assert c["skill"] == "Ice Shot" and c["projectiles"] == 1 and c["chains"] == 0 and c["pierce"] == 0
    assert c["avg_hit"] and c["avg_hit"] > 0                     # attack: AverageDamage
    assert c["secondary_projectiles"] >= 7                       # 0.5 data: 8-11 shards (+ the build's)
    shards = c["secondary"][0]
    assert shards["part"] == "Shards" and shards["projectiles"] == c["secondary_projectiles"]
    assert 0 < shards["damage_share"] <= 1
    arrow_only = c["hits_per_s"] * CLEAR_LANE_M2
    assert c["clear_index"] == pytest.approx(
        c["hits_per_s"] * (CLEAR_LANE_M2 + shards["projectiles"] * CLEAR_LANE_M2 * shards["damage_share"]), rel=0.02)
    assert c["clear_index"] > 5 * arrow_only
    assert any("Shards" in n for n in c["notes"])
    # the summary's formula (Python) and the ranking metric (bridge) agree
    r = await eng.rank_passives(bid, metric="ClearIndex", limit=1, max_distance=2, max_seconds=2)
    assert r["base"] == pytest.approx(c["clear_index"], abs=0.06)
    # measuring the shards leaves the build as it was (stat set restored, nothing cached wrong)
    again = await eng.summary(bid)
    assert again["clear"] == c and again["stats"]["FullDPS"] == s["stats"]["FullDPS"]
    # a mutation saves the gem state: the Shards stat set was not left selected
    await eng.set_gem(bid, ICE_SHOT_GROUP, RICOCHET_INDEX, name="Pierce I")
    xml = codec.decode_code((await eng.export(bid))["code"])
    assert "IceShotPlayer" in xml and not re.search(r'grantedEffect="IceShotPlayer"[^>]*index="2"', xml)
    assert all(a["skill"] != "Herald of Thunder" for a in s["clear_alt"])   # token DPS left out


@pytest.mark.pob
async def test_summary_clear_dps_basis_names_full_dps(eng):
    """CF1 item 4: clear.dps is Ice Shot's CombinedDPS, FullDPS adds channelled Snipe: both named."""
    s = await eng.summary((await eng.load(_code(GEMLING)))["build_id"])
    c = s["clear"]
    assert c["dps"] == round(s["stats"]["CombinedDPS"]) and c["full_dps"] == round(s["stats"]["FullDPS"])
    assert c["full_dps"] > c["dps"] * 1.1 and "Ice Shot alone" in c["dps_basis"]
    assert any("Snipe" in n and "FullDPS" in n for n in c["notes"])


@pytest.mark.pob
async def test_clear_index_discounts_pierce_and_chain_damage(eng):
    """CF1 item 2 / CL-3: Pierce III ('20% less damage per enemy pierced') no longer gives +250%,
    Chain II's 50% less damage halves its lanes."""
    bid = (await eng.load(_code(GEMLING)))["build_id"]
    base = (await eng.summary(bid))["clear"]["clear_index"]
    pierce = await eng.set_gem(bid, ICE_SHOT_GROUP, RICOCHET_INDEX, name="Pierce III")
    s = await eng.summary(bid)
    assert s["clear"]["pierce"] == 100 and s["clear"]["lane_weights"]["pierce_lanes"] == pytest.approx(2.0, abs=0.01)
    # unweighted, pierce-all counted 2.5 extra lanes (+250%); weighted: 1 extra lane (+100%)
    assert pierce["clear_changes"]["clear_index"]["pct"] == pytest.approx(100, abs=3)
    assert s["clear"]["clear_index"] == pytest.approx(2 * base, rel=0.03)
    await eng.undo(bid)
    await eng.set_gem(bid, ICE_SHOT_GROUP, RICOCHET_INDEX, name="Chain II")
    c = (await eng.summary(bid))["clear"]
    assert c["chains"] == 2 and c["lane_weights"]["support_damage"] == pytest.approx(0.5)
    assert c["clear_index"] == pytest.approx(1.5 * base, rel=0.03)     # 3 lanes x 0.5, not x3


@pytest.mark.pob
async def test_rank_supports_clear_metric_reports_dps_and_spares_damage_supports(eng, no_price):
    """CF1 item 3 / CL-1, CL-3: every clear gain shows the boss-DPS change of the same calc;
    replace picks a support worth 0% DPS (Ricochet II / Ice Bite II), never Elemental Armament II
    (17.6% of the DPS); Chain II (-50% DPS) is over the default 5% budget."""
    bid = (await eng.load(_code(GEMLING)))["build_id"]
    r = await eng.rank_supports(bid, group=ICE_SHOT_GROUP, metric="ClearIndex", limit=8)
    assert r["mode"] == "replace" and r["max_dps_loss_pct"] == 5.0 and r["dps_base"] > 0
    assert "CombinedDPS" in r["dps_metric"]
    worth = {c["name"]: c["dps_worth_pct"] for c in r["current"]}
    assert worth["Elemental Armament II"] > 10 and worth["Ricochet II"] == 0 and worth["Ice Bite II"] == 0
    assert r["ranked"] and all(x["dps_pct"] is not None and x["dps_pct"] >= -5 for x in r["ranked"])
    assert all(x["replace"] in ("4:Ricochet II", "6:Ice Bite II") for x in r["ranked"])
    assert all(x["dps_pct"] == 0 for x in r["ranked"])
    assert "Pierce III" in {x["name"] for x in r["ranked"]}
    over = {x["name"]: x for x in r["over_dps_budget"]}
    assert "Chain II" in over and over["Chain II"]["dps_pct"] < -40
    assert "Chain II" not in {x["name"] for x in r["ranked"]}
    # no budget: Chain II is ranked, still with its DPS cost next to it
    free = await eng.rank_supports(bid, group=ICE_SHOT_GROUP, metric="ClearIndex", limit=30, max_dps_loss_pct=None)
    chain = next(x for x in free["ranked"] + free["conditional"] if x["name"] == "Chain II")
    assert chain["dps_pct"] < -40 and chain["replace"] in ("4:Ricochet II", "6:Ice Bite II")
    # the ranking left the build untouched
    s = await eng.summary(bid)
    assert s["clear"]["clear_index"] == pytest.approx(r["base"], abs=0.06)


@pytest.mark.pob
async def test_rank_passives_clear_metric_reports_dps(eng):
    bid = (await eng.load(_code(GEMLING)))["build_id"]
    r = await eng.rank_passives(bid, metric="ClearIndex", limit=3, max_distance=3, max_seconds=4)
    assert r["results"] and all(isinstance(x["dps_pct_path"], float) for x in r["results"])
    assert r["dps_base"] > 0 and "CombinedDPS" in r["dps_metric"]
    dps = await eng.rank_passives(bid, metric="FullDPS", limit=3, max_distance=3, max_seconds=4)
    assert all("dps_pct_path" not in x for x in dps["results"])  # DPS metrics need no second column


@pytest.mark.pob
@pytest.mark.network
async def test_ice_shot_pobb_link_counts_shards(eng):
    """The CL-1 build itself (pobb.in/Nqt6FK5lIc6F): shards counted, not '1 projectile'."""
    bid = (await eng.load("https://pobb.in/Nqt6FK5lIc6F"))["build_id"]
    c = (await eng.summary(bid))["clear"]
    assert c["skill"] == "Ice Shot" and c["secondary_projectiles"] >= 7
    assert c["clear_index"] > 5 * c["hits_per_s"] * CLEAR_LANE_M2


@pytest.mark.pob
async def test_rank_supports_by_area_radius_and_concentrated_area_shrinks_it(eng, no_price):
    bid = (await eng.load(_code(INFERNALIST)))["build_id"]
    r = await eng.rank_supports(bid, group=ORB_GROUP, metric="AreaOfEffectRadius", mode="add", limit=10)
    assert r["metric"] == "AreaOfEffectRadius" and r["base"] > 0 and "1 m" in r["metric_note"]
    gains = {x["name"]: x["delta"] for x in r["ranked"] + r["conditional"]}
    assert gains.get("Magnified Area I", 0) > 0                 # more area -> larger radius
    assert "Concentrated Area" not in gains                      # less area: never a radius gain
    ci = await eng.rank_supports(bid, group=ORB_GROUP, metric="ClearIndex", mode="add", limit=10)
    assert any(x["name"].startswith("Magnified Area") and x["delta"] > 0 for x in ci["ranked"])
    # the real gem: Concentrated Area shrinks the radius (mutation -> clear_changes)
    await eng.set_main_skill(bid, ORB_GROUP)
    added = await eng.add_gem(bid, "Concentrated Area", group=ORB_GROUP)
    cc = added["clear_changes"]
    assert cc["radius_m"]["delta"] < 0 and cc["clear_index"]["delta"] < 0
    await eng.undo(bid)
    added = await eng.add_gem(bid, "Magnified Area I", group=ORB_GROUP)
    assert added["clear_changes"]["radius_m"]["delta"] > 0


@pytest.mark.pob
async def test_rank_supports_by_projectile_counts(eng, no_price):
    bid = (await eng.load(_code(GEMLING)))["build_id"]
    chains = await eng.rank_supports(bid, group=ICE_SHOT_GROUP, metric="ChainMax", mode="add", limit=10,
                                     max_dps_loss_pct=None)
    assert chains["base"] == 0 and {"Chain I", "Chain II"} <= {x["name"] for x in chains["ranked"]}
    assert all(x["delta"] > 0 for x in chains["ranked"])
    # with the default DPS budget the chain supports (30-50% less damage) are listed, not ranked
    budget = await eng.rank_supports(bid, group=ICE_SHOT_GROUP, metric="ChainMax", mode="add", limit=10)
    assert {"Chain I", "Chain II"} <= {x["name"] for x in budget["over_dps_budget"]}
    assert all(x["dps_pct"] < -5 for x in budget["over_dps_budget"])
    pierce = await eng.rank_supports(bid, group=ICE_SHOT_GROUP, metric="PierceCount", mode="add", limit=10)
    assert {x["name"]: x["delta"] for x in pierce["ranked"]}.get("Pierce I", 0) > 0
    proj = await eng.rank_supports(bid, group=ICE_SHOT_GROUP, metric="ProjectileCount", mode="add", limit=10,
                                   max_dps_loss_pct=None)
    assert proj["base"] == 1 and {x["name"]: x["delta"] for x in proj["ranked"]}.get("Multishot I", 0) > 0
    ci = await eng.rank_supports(bid, group=ICE_SHOT_GROUP, metric="ClearIndex", mode="add", limit=10)
    assert "Pierce III" in {x["name"] for x in ci["ranked"]}
    # Chain II's 50% less damage: over the default DPS budget, not ranked
    assert "Chain II" in {x["name"] for x in ci["over_dps_budget"]}
    # a chain support through the real mutation: chains and clear_index go up
    cc = (await eng.add_gem(bid, "Chain II", group=ICE_SHOT_GROUP))["clear_changes"]
    assert cc["chains"]["base"] == 0 and cc["chains"]["new"] > 0 and cc["clear_index"]["delta"] > 0


@pytest.mark.pob
async def test_what_if_reports_clear_changes(eng):
    bid = (await eng.load(_code(INFERNALIST)))["build_id"]
    r = await eng.rank_passives(bid, metric="AreaOfEffectRadius", limit=3, max_distance=4)
    assert r["metric"] == "AreaOfEffectRadius" and r["results"][0]["delta_path"] > 0
    w = await eng.what_if_passives(bid, add=[r["results"][0]["id"]])
    assert w["clear_changes"]["radius_m"]["delta"] > 0 and w["clear_changes"]["clear_index"]["delta"] > 0
    # an item with movement speed: the clear block says how much faster the character moves
    gid = (await eng.load(_code(GEMLING)))["build_id"]
    item = await eng.what_if_item(gid, "Ring 2", MS_RING)
    assert item["clear_changes"]["movement_speed_pct"]["delta"] > 0
    # a change that moves no clear number reports none
    same = await eng.what_if_passives(gid, add=["Beastial Skin"])
    assert "radius_m" not in same.get("clear_changes", {}) and "projectiles" not in same.get("clear_changes", {})
