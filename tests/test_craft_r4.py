"""Regressions for round-4 craft findings (docs/review/CR3-craft.md, CR7-cross.md #1-2,
CR8-tests.md #1, docs/scenarios/R4-S02/S05/S06/S07/S11, X-craftplanner.md). Fixture pools only,
no network."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from poe2mcp import server
from poe2mcp.craft import engine as E
from poe2mcp.craft import resolve as R
from poe2mcp.craft.model import ItemState, load_rules, normalize_patch
from poe2mcp.craft.prices import PriceTable, category_for, reset_price_provider, set_price_provider
from poe2mcp.craft.source import FixtureSource, set_default_source

FIX = Path(__file__).parent / "fixtures" / "craft"
DES = FIX / "desecration_pool.yaml"
TINY = FIX / "tiny_pool.yaml"
HYB = FIX / "hybrid_pool.yaml"

STAFF = {"base": "Test Staff", "ilvl": 82, "patch": "0.5"}
ULAMAN_PEN = [{"group": "LightningResistancePenetration"}]


async def call(name: str, args: dict) -> dict:
    res = await server.mcp.call_tool(name, args)
    return json.loads(res.content[0].text)


def best_of_3(p: float, draws: int = 3) -> float:
    return 1 - (1 - p) ** draws


class Prices:
    """poe.ninja stand-in (exalted); records every lookup."""

    def __init__(self, table: dict[str, float]):
        self.table = table
        self.calls: list[str] = []

    async def price_of(self, name: str, category: str | None = None):
        self.calls.append(name)
        if name == "Divine Orb":
            return {"name": name, "exalted": 400.0, "divine": 1.0, "match": "exact"}
        v = self.table.get(name)
        return {"name": name, "exalted": v, "divine": v / 400, "match": "exact"} if v else None


def _use(path: Path):
    set_default_source(FixtureSource.from_file(path))
    set_price_provider(None)
    server.load_modules()


@pytest.fixture
def des_pool():
    _use(DES)
    yield
    set_default_source(None)
    reset_price_provider()


@pytest.fixture
def tiny_pool():
    _use(TINY)
    yield
    set_default_source(None)
    reset_price_provider()


@pytest.fixture
def hybrid_pool():
    _use(HYB)
    yield
    set_default_source(None)
    reset_price_provider()


# ---- CR3-01: Necromancy on a full item is refused, not silently halved ---------------------------


async def test_necromancy_on_full_item_is_refused(des_pool):
    full = {**STAFF, "current_mods": ["PhysPctT2", "FlatPhys", "ElemDmg", "AtkSpd", "Crit", "Acc"]}
    out = await call("craft_odds", {**full, "currency": "Preserved Jawbone",
                                    "omens": ["Omen of Sinistral Necromancy"],
                                    "target": ULAMAN_PEN})
    assert "error" in out and "Necromancy" in out["error"] and "Annul" in out["error"], out
    # without a side omen the full item still works: remove a random mod, desecrate its side
    plain = await call("craft_odds", {**full, "currency": "Preserved Jawbone",
                                      "target": ULAMAN_PEN})
    assert "error" not in plain, plain
    assert plain["probability"]["nominal"] > 0


# ---- CR3-02 / R4-S06: a lord mod given by id IS the item's desecrated mod ------------------------


async def test_lord_mod_by_id_counts_as_desecrated(des_pool):
    item = {**STAFF, "current_mods": ["FlatPhys", "UlamanLightPen", "AtkSpd", "Crit"]}
    second = await call("craft_odds", {**item, "currency": "Preserved Jawbone",
                                       "target": [{"group": "AdditionalComboChance"}]})
    assert "desecrated mod" in second.get("error", ""), second
    light = await call("craft_apply_preview", {**item, "currency": "Orb of Annulment",
                                               "omens": ["Omen of Light"]})
    assert "error" not in light, light
    assert len(light["outcomes"]) == 1 and light["outcomes"][0]["p"] == 1.0
    assert any("Lightning Resistance" in r for r in light["outcomes"][0]["removed"])


async def test_rules_off_desecrated_limit_also_lifts_the_bone_precondition(des_pool):
    """CR3-08: the bones' own {max_desecrated_mods: 0} ignored rules_off."""
    item = {**STAFF, "current_mods": ["FlatPhys", {"id": "UlamanLightPen", "desecrated": True},
                                      "AtkSpd", "Crit"]}
    out = await call("craft_odds", {**item, "currency": "Preserved Jawbone",
                                    "omens": ["Omen of Dextral Necromancy"],
                                    "target": [{"group": "AdditionalComboChance"}],
                                    "rules_off": ["desecrated_mods_max"]})
    assert "error" not in out, out
    assert out["probability"]["nominal"] > 0


# ---- CR3-03: reveal ranking looks at the item, not at raw matcher counts -------------------------


async def test_reveal_rank_ignores_clauses_the_item_already_meets(des_pool):
    item = {**STAFF, "current_mods": ["FlatPhys", "ElemDmg", "AtkSpd", "Crit"],
            "currency": "Preserved Jawbone", "omens": ["Omen of Sinistral Necromancy"]}
    a = await call("craft_odds", {**item, "target": ULAMAN_PEN})
    b = await call("craft_odds", {**item, "target": ULAMAN_PEN + [
        {"any_of": [{"group": "LocalPhysicalDamagePercent"}, {"group": "LocalAddedPhys"}]}]})
    # prefix reveal pool: PhysPct 100+900, three lords x500; Ulaman 500/2500 per option
    assert a["probability"]["nominal"] == pytest.approx(best_of_3(0.2), abs=1e-5)
    assert b["probability"]["nominal"] == pytest.approx(a["probability"]["nominal"], abs=1e-9)


# ---- CR3-04: the closing usage solve timing out keeps the finished policy ------------------------


def test_closing_solve_timeout_returns_the_policy():
    src = FixtureSource.from_file(TINY)
    b = src.base("Test Ring")
    pool = src.pool(b)
    rules = load_rules("0.5")
    tgt = E.parse_target([{"group": "IncreasedLife", "max_tier": 1}])
    acts = E.default_plan_actions(rules, b, pool, with_tiers_and_omens=False)
    costs = [1.0] * len(acts)
    ref = E.plan(rules, b, pool, ItemState("normal", 80), tgt, acts, costs, 1.0)
    cut = E.plan(rules, b, pool, ItemState("normal", 80), tgt, acts, costs, 1.0,
                 final_deadline=time.monotonic() - 1.0)
    assert cut.feasible and cut.policy == ref.policy
    assert cut.expected_cost == pytest.approx(ref.expected_cost, rel=1e-6)
    assert "closing usage solve" in cut.note
    assert sum(cut.expected_uses.values()) > 0


async def test_tool_returns_a_plan_when_the_closing_solve_misses_the_budget(tiny_pool,
                                                                            monkeypatch):
    """CR3-04 / CR8-1 at the tool level: the solvable case must come back as a plan (it was
    'plan too large or too slow' once the closing solve passed its deadline)."""
    real = E.plan

    def late(*a, **k):
        k["final_deadline"] = time.monotonic() - 1.0
        return real(*a, **k)
    monkeypatch.setattr(E, "plan", late)
    out = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "mc_runs": 40,
                                    "max_seconds": 5, "target_mods": ["life T1"]})
    assert "error" not in out, out
    assert out["feasible"] and out["seconds"] <= 5 + 2.0
    assert any("closing usage solve" in t for t in out["truncated"])


# ---- R4-S05 / CR3-05: abandoned dense solves never keep the process alive ------------------------


def test_abandoned_dense_solve_runs_in_a_daemon_thread(monkeypatch):
    gate = threading.Event()

    def slow(n, *a, **k):
        gate.wait(5)
        return np.zeros(n)
    monkeypatch.setattr(E, "_dense", slow)
    try:
        with pytest.raises(E.PlanTimeout):
            E._solve_chain(3, np.array([0]), np.array([1]), np.array([0.5]), np.ones(3), None,
                           time.monotonic() + 0.1)
        workers = [t for t in threading.enumerate() if t.name.startswith("craft-dense-solve")]
        assert workers and all(t.daemon for t in workers)
    finally:
        gate.set()


# ---- R4-S06 / X-craftplanner: desecration in the default action set ------------------------------


def test_default_actions_include_bone_lord_and_side_omen_combos():
    src = FixtureSource.from_file(DES)
    b = src.base("Test Staff")
    pool = src.pool(b) + src.desecrated_pool(b)
    rules = load_rules("0.5")
    tgt = E.parse_target(ULAMAN_PEN)
    acts = E.default_plan_actions(rules, b, pool, True, "normal", tgt, ilvl=82)
    labels = {a.label for a in acts}
    assert "Preserved Jawbone + Omen of Sinistral Necromancy + Omen of the Sovereign" in labels \
        or "Preserved Jawbone + Omen of the Sovereign + Omen of Sinistral Necromancy" in labels
    assert "Orb of Annulment + Omen of Light" in labels
    # no Gnawed bone at ilvl 82, no other lord's omen, no Dextral (target is a prefix)
    assert not any("Gnawed" in x or "Liege" in x or "Dextral Necromancy" in x for x in labels)
    plain = E.default_plan_actions(rules, b, pool, True, "normal",
                                   E.parse_target([{"group": "LocalAttackSpeed"}]), ilvl=82)
    assert not any("Jawbone" in a.label for a in plain)


async def test_plan_reaches_a_lord_mod_with_default_currencies(des_pool):
    set_price_provider(Prices({"Orb of Transmutation": 0.1, "Orb of Augmentation": 0.1,
                               "Regal Orb": 0.5, "Orb of Alchemy": 0.3, "Exalted Orb": 1,
                               "Chaos Orb": 5, "Orb of Annulment": 3, "Preserved Jawbone": 4,
                               "Ancient Jawbone": 6, "Omen of the Sovereign": 10,
                               "Omen of Sinistral Necromancy": 10, "Omen of Abyssal Echoes": 10,
                               "Omen of Light": 2}))
    out = await call("craft_plan", {**STAFF, "base_cost": 1, "mc_runs": 60,
                                    "target_mods": ULAMAN_PEN})
    assert out.get("feasible"), out
    assert any("Jawbone" in s["use"] for s in out["steps"]), out["steps"]


async def test_bare_omens_are_combined_on_one_use(des_pool):
    """R4-S06: listed omens were only ever used one at a time (Sovereign alone 0.5 here,
    Sovereign + Sinistral 1.0)."""
    set_price_provider(Prices({"Preserved Jawbone": 10, "Omen of the Sovereign": 5,
                               "Omen of Sinistral Necromancy": 5, "Orb of Annulment": 1,
                               "Omen of Light": 1}))
    out = await call("craft_plan", {**STAFF, "current_mods": ["FlatPhys", "ElemDmg", "AtkSpd",
                                                              "Crit"],
                                    "mc_runs": 60, "target_mods": ULAMAN_PEN,
                                    "currencies": ["Preserved Jawbone", "Omen of the Sovereign",
                                                   "Omen of Sinistral Necromancy",
                                                   "Orb of Annulment", "Omen of Light"]})
    assert out.get("feasible"), out
    first = out["first_action"]["use"]
    assert "Omen of the Sovereign" in first and "Omen of Sinistral Necromancy" in first, first
    # bone + both omens = 20 for a sure hit; bone alone ~47, + Sovereign alone 32 (with undos)
    assert out["expected_cost"]["nominal"] == pytest.approx(20.0, rel=1e-6)


# ---- X-craftplanner #7: Perfect essences next to the cheapest essence ----------------------------


def test_pick_essences_keeps_a_replace_essence_per_clause():
    from poe2mcp.tools import craft as T

    rules = load_rules("0.5")
    cur = next(c for c in rules.currencies.values() if c.family == "essence" and any(
        E.is_replace(t) for t in c.tiers) and any(not E.is_replace(t) for t in c.tiers))
    add_t = next(i for i, t in enumerate(cur.tiers) if not E.is_replace(t))
    rep_t = next(i for i, t in enumerate(cur.tiers) if E.is_replace(t))
    add = E.Action(cur.id, add_t, (), None, cur.tiers[add_t].name)
    rep = E.Action(cur.id, rep_t, (), None, cur.tiers[rep_t].name)
    table = PriceTable(unit="exalted", values={add.label: 1.0, rep.label: 500.0})
    picked = T._pick_essences([(0, add), (0, rep)], table, rules)
    assert add in picked and rep in picked


# ---- total resistance targets --------------------------------------------------------------------


def test_total_res_clause_sums_tier_values():
    src = FixtureSource.from_file(TINY)
    b = src.base("Test Ring")
    pool = src.pool(b)
    tr = R.resolve_targets(pool, ["ele res >= 30"])
    tgt = E.Target(tuple(tr.clauses))
    ctx = E.make_context(load_rules("0.5"), b, pool, tgt, "concrete")

    def item(*ids):
        return E.build_item(pool, 80, list(ids), "rare")
    # step = max(10, 30/4): FireResT1 (31-35) counts 30, FireResT2 (16-20) and ColdResT1
    # (10-15) count 10 each
    assert tgt.satisfied(item("FireResT1"), ctx.sig)
    assert not tgt.satisfied(item("FireResT2", "ColdResT1"), ctx.sig)
    assert tgt.satisfied(item("FireResT1", "ColdResT1"), ctx.sig)
    assert tr.clauses[0].min_total == 30
    assert R.resolve_targets(pool, [{"total": "ele res", "min": 30}]).clauses[0].min_total == 30


async def test_plan_with_total_res_target(tiny_pool):
    out = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "mc_runs": 60,
                                    "target_mods": ["life", "ele res >= 30"]})
    assert out.get("feasible"), out
    assert out["target"][1].startswith("total elemental res >= 30")


# ---- R4-S02: fill the open affix of MY item ------------------------------------------------------


async def test_own_item_keeps_its_mods_and_reports_single_use_odds(tiny_pool):
    out = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "mc_runs": 60,
                                    "current_mods": ["LifeT2", "ManaT1", "PhysT1", "StrT1"],
                                    "rarity": "rare", "target_mods": ["cold res"]})
    assert out.get("feasible"), out
    assert len(out["kept_mods"]) == 4
    assert all(s["use"] != "restart on a fresh base" for s in out["steps"])
    assert out["bases_needed"]["count"] == 0
    ex = next(r for r in out["single_use_odds"] if r["use"] == "Exalted Orb")
    # suffix-only (prefixes full): cold 1000 / (1000 + fire 200 + 800)
    assert ex["p_hit"] == pytest.approx(0.5, abs=1e-5)
    # explicit allow_restart=true warns that the item's mods are at stake
    again = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "mc_runs": 0,
                                      "current_mods": ["LifeT2", "ManaT1", "PhysT1", "StrT1"],
                                      "rarity": "rare", "allow_restart": True,
                                      "target_mods": ["cold res"]})
    assert any("discarding the 4 mods" in w for w in again["warnings"])


# ---- R4-S07: a hybrid prefix must not hide an open suffix ----------------------------------------

BOOTS = """Item Class: Boots
Rarity: Rare
Dire Track
Test Boots
--------
Item Level: 82
--------
30% increased Movement Speed
42% increased Evasion Rating
+124 to maximum Life
+37% to Fire Resistance
+31% to Cold Resistance
+101 to Stun Threshold
"""


async def test_hybrid_lines_read_as_one_mod(hybrid_pool):
    out = await call("craft_odds", {"item_text": BOOTS, "currency": "Exalted Orb",
                                    "target": ["lightning res"]})
    assert "error" not in out, out
    assert any("Stun Threshold" in m and m.startswith("[P]") for m in out["item"]["mods"])
    assert out["probability"]["nominal"] == pytest.approx(0.5, abs=1e-5)   # light vs stun
    assert "hybrid" in out["recognized"]["check"]
    # the same hybrid written 'a / b' as a current mod
    cm = await call("craft_odds", {"base": "Test Boots", "ilvl": 82, "rarity": "rare",
                                   "currency": "Exalted Orb", "target": ["lightning res"],
                                   "current_mods": ["30% increased Movement Speed",
                                                    "42% increased Evasion Rating / +101 to Stun "
                                                    "Threshold", "+124 to maximum Life",
                                                    "+37% to Fire Resistance",
                                                    "+31% to Cold Resistance"]})
    assert "error" not in cm, cm
    assert cm["probability"]["nominal"] == pytest.approx(0.5, abs=1e-5)


# ---- R4-S05: current_mods in the formats the tools print -----------------------------------------


@pytest.mark.parametrize("spec,mod_id,flag", [
    ("+(40-60) to maximum Life", "LifeT2", None),               # exact tier text
    ("[P] +(40-60) to maximum Life T2", "LifeT2", None),        # the tools' own label
    ("IncreasedLife T1", "LifeT1", None),                       # group name + tier
    ("[S] +(16-20)% to Fire Resistance T2 (fractured)", "FireResT2", "fractured"),
])
async def test_current_mod_formats_round_trip(tiny_pool, spec, mod_id, flag):
    out = await call("craft_odds", {"base": "Test Ring", "ilvl": 80, "rarity": "rare",
                                    "current_mods": [spec, "ManaT1"], "currency": "Exalted Orb",
                                    "target": ["cold res"]})
    assert "error" not in out, out
    rec = next(r for r in out["recognized"]["item"] if r["input"] == spec)
    assert rec["mod_id"] == mod_id
    if flag:
        assert any(flag in m for m in out["item"]["mods"])


async def test_group_name_without_tier_says_give_a_tier(tiny_pool):
    out = await call("craft_odds", {"base": "Test Ring", "ilvl": 80, "rarity": "rare",
                                    "current_mods": ["IncreasedLife"], "currency": "Exalted Orb",
                                    "target": ["cold res"]})
    assert "mod group" in out["error"] and "tier" in out["error"]


# ---- target phrasing (R4-S02 / S06 / S07) --------------------------------------------------------


def test_target_dict_text_placeholder_stat_and_min():
    src = FixtureSource.from_file(TINY)
    pool = src.pool(src.base("Test Ring"))
    tr = R.resolve_targets(pool, [{"text": "+#% to Fire Resistance", "max_tier": 1}])
    mt = tr.clauses[0].matchers[0]
    assert mt.max_tier == 1 and "fireresistance" in mt.groups
    tr2 = R.resolve_targets(pool, [{"stat": "Fire Resistance", "min": 30}])
    assert tr2.clauses[0].matchers[0].max_tier == 1          # only T1 (31-35) can roll 30


def test_numberless_mod_text_matches():
    src = FixtureSource.from_file(DES)
    b = src.base("Test Staff")
    pool = src.pool(b) + src.desecrated_pool(b)
    tr = R.resolve_targets(pool, ["Attacks with this Weapon Penetrate Lightning Resistance"])
    assert "lightningresistancepenetration" in tr.clauses[0].matchers[0].groups


# ---- R4-S11: owned stock, SSF -------------------------------------------------------------------


async def test_owned_counts_and_ssf_never_fetch_prices(tiny_pool):
    p = Prices({"Orb of Transmutation": 1, "Orb of Augmentation": 1, "Exalted Orb": 1})
    set_price_provider(p)
    out = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "mc_runs": 80, "ssf": True,
                                    "allow_restart": True, "target_mods": ["life"],
                                    "currencies": ["5 Orb of Transmutation",
                                                   "Orb of Augmentation x3",
                                                   "Regal Orb: 2", "12 Exalted Orb"]})
    assert out.get("feasible"), out
    assert p.calls == []                                   # SSF: no market lookup at all
    assert out["cost_basis"] == "share of owned stock"
    assert out["owned"]["Orb of Transmutation"]["owned"] == 5
    assert 0.0 <= out["p_within_owned"] <= 1.0
    as_dict = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "mc_runs": 0,
                                        "ssf": True, "allow_restart": True,
                                        "target_mods": ["life"],
                                        "currencies": {"Orb of Transmutation": 5,
                                                       "Orb of Augmentation": 3}})
    assert as_dict.get("feasible"), as_dict
    assert as_dict["owned"]["Orb of Augmentation"]["owned"] == 3


def test_monte_carlo_counts_runs_within_owned_stock():
    src = FixtureSource.from_file(TINY)
    b = src.base("Test Ring")
    pool = src.pool(b)
    rules = load_rules("0.5")
    tgt = E.parse_target([{"group": "IncreasedLife"}])
    acts = [E.resolve_action(rules, "Orb of Transmutation", [], b, pool),
            E.resolve_action(rules, "Orb of Augmentation", [], b, pool)]
    res = E.plan(rules, b, pool, ItemState("normal", 80), tgt, acts, [1.0, 1.0], 0.0)
    none = E.monte_carlo_plan(rules, b, pool, ItemState("normal", 80), tgt, res, 200,
                              owned={"Orb of Transmutation": 0})
    lots = E.monte_carlo_plan(rules, b, pool, ItemState("normal", 80), tgt, res, 200,
                              owned={"Orb of Transmutation": 10_000, "Orb of Augmentation": 10_000})
    assert none["p_within_owned"] == 0.0 and lots["p_within_owned"] == 1.0


async def test_infeasible_plan_names_the_missing_step(tiny_pool):
    out = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "allow_restart": False,
                                    "target_mods": ["life"], "currencies": ["Exalted Orb"]})
    assert out["feasible"] is False
    assert "Orb of Transmutation" in out["hint"]


# ---- MC reliability needs enough finished runs ---------------------------------------------------


def test_few_monte_carlo_runs_are_weak_not_ok():
    from poe2mcp.tools import craft as T

    res = SimpleNamespace(expected_cost=100.0)
    mc = {"runs": 9, "requested": 300, "succeeded": 9, "left_plan": 0, "mean_cost": 101.0,
          "stderr": 30.0}
    rel = T._reliability(res, mc)
    assert rel["verdict"] == "weak" and rel["model_vs_monte_carlo"] == "inconclusive"
    enough = T._reliability(res, {**mc, "runs": 300, "succeeded": 300})
    assert enough["verdict"] == "ok"


# ---- CR7-1 / CR7-2 / CR3-10 ---------------------------------------------------------------------


@pytest.mark.parametrize("name,family,cat", [
    ("Gnawed Jawbone", "desecration_bone", "Abyss"), ("Preserved Rib", None, "Abyss"),
    ("Thaumaturgic Flux (Level 13)", None, "Expedition"),
    ("Liquid Paranoia", "liquid_emotion", "Delirium"), ("Sovereign Alloy", "alloy", "Verisium"),
    ("Omen of Light", None, "Ritual"), ("Greater Essence of the Body", "essence", "Essences"),
    ("Chaos Orb", None, "Currency"),
])
def test_price_category_per_family(name, family, cat):
    assert category_for(name, family) == cat


def test_stale_estimated_weights_get_the_hint(monkeypatch):
    from poe2mcp.data import repo as repo_mod
    from poe2mcp.tools import craft as T

    monkeypatch.setattr(repo_mod, "weights_hint", lambda r: "weights sampled for 0.4")
    S = SimpleNamespace(src=SimpleNamespace(repo=object()))
    assert T._weights_hint(S, {"pool": "estimated", "target_mods": "estimated"}) == {
        "weights_hint": "weights sampled for 0.4"}


def test_patch_accepts_own_patch_detail_and_rejects_letter_typos():
    assert normalize_patch("1.0 (pre-release)") == "1.0"
    assert normalize_patch("0.5.5h") == "0.5"
    for bad in ("1.0b", "0.5x"):
        with pytest.raises(ValueError):
            normalize_patch(bad)
