"""Regressions from scenario R3-A (docs/scenarios/R3-A-craft-trade.md): craft_plan with
default currencies on an ES body armour timed out (12 s normal, 7.9 s fast) and the error told
to use effort='fast' even after 'fast' had failed; essence mods were labelled '(crafted)'."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from poe2mcp import config, server
from poe2mcp.craft import engine as E
from poe2mcp.craft.model import ItemMod, ItemState, ModDef, load_rules
from poe2mcp.craft.prices import reset_price_provider, set_price_provider
from poe2mcp.craft.source import FixtureSource, set_default_source

FIX = Path(__file__).parent / "fixtures" / "craft" / "tiny_pool.yaml"
REAL = pytest.mark.skipif(not config.GAME_DB.exists(), reason="game.db not ingested")


class Prices:
    def __init__(self, table: dict[str, float]):
        self.table = table

    async def price_of(self, name: str, category: str | None = None):
        if name == "Divine Orb":
            return {"name": name, "exalted": 400.0, "divine": 1.0, "match": "exact"}
        v = self.table.get(name)
        return {"name": name, "exalted": v, "divine": v / 400, "match": "exact"} if v else None


async def call(name: str, args: dict) -> tuple[dict, str]:
    res = await server.mcp.call_tool(name, args)
    text = res.content[0].text
    return json.loads(text), text


@pytest.fixture
def fixture_pool():
    set_default_source(FixtureSource.from_file(FIX))
    set_price_provider(None)
    server.load_modules()
    yield
    set_default_source(None)
    reset_price_provider()


@pytest.fixture
def real_db():
    set_default_source(None)
    set_price_provider(None)
    server.load_modules()
    yield
    reset_price_provider()


ROBE_TARGET = [{"group": "LocalEnergyShieldPercent", "max_tier": 4},
               {"group": "LocalEnergyShield", "max_tier": 3},
               {"group": "IncreasedLife", "max_tier": 6},
               {"any_of": ["fire res T1-T3", "cold res T1-T3", "lightning res T1-T3"]}]
ROBE_PRICES = {
    "Orb of Transmutation": 0.5, "Greater Orb of Transmutation": 1.7, "Orb of Augmentation": 0.3,
    "Greater Orb of Augmentation": 8.3, "Regal Orb": 0.8, "Greater Regal Orb": 13.8,
    "Orb of Alchemy": 1.6, "Exalted Orb": 1.0, "Greater Exalted Orb": 19.7,
    "Perfect Exalted Orb": 416.0, "Chaos Orb": 154.0, "Greater Chaos Orb": 300.0,
    "Orb of Annulment": 139.0, "Fracturing Orb": 14560.0, "Omen of Dextral Exaltation": 264.0,
    "Omen of Sinistral Exaltation": 300.0, "Omen of Greater Exaltation": 198.0,
    "Greater Essence of Enhancement": 3.0, "Greater Essence of the Body": 20.0}


# ---- 1. default currencies fit the time budget --------------------------------------------------

# Time the tool may need beyond max_seconds to wrap up (reporting after Monte-Carlo stops).
BUDGET_SLACK = 2.0


def assert_budget_contract(out: dict, max_seconds: float = 15.0) -> bool:
    """The time-budget contract for a SOLVABLE case: a plan comes back (timings, and
    `truncated` saying what was cut) within max_seconds + slack by the tool's own clock (audit
    A02: wall-clock asserts failed on a loaded machine). The 'too slow' answer is a failure
    here: accepting it made these tests pass on the very regression they guard (audit CR8-1:
    _too_slow() always builds an error with 'too slow' and a non-empty 'tried')."""
    assert "error" not in out, ("no plan for a solvable case", out.get("error"),
                                out.get("tried"), out.get("seconds"))
    assert out["timings"] and out["seconds"] <= max_seconds + BUDGET_SLACK, \
        (out["seconds"], out.get("timings"), out.get("truncated"))
    return True


@REAL
async def test_es_body_default_currencies_plan_within_15s(real_db):
    """Vile Robe (int ES base) ilvl 82, 4 targets, NO currencies list: was 'plan too large or
    too slow' after 12 s. Now: a plan within max_seconds=15 (or, on an overloaded machine, an
    honest 'too slow' within the budget)."""
    set_price_provider(Prices(ROBE_PRICES))
    out, text = await call("craft_plan", {"base": "Vile Robe", "ilvl": 82, "base_cost": 1,
                                          "target_mods": ROBE_TARGET})
    assert_budget_contract(out)
    assert out["feasible"] and out["first_action"]["use"] and out["steps"]
    # target-relevant essences are in the default set (cheapest per clause)
    assert any("Essence" in s["use"] for s in out["steps"]) or out["actions_considered"] > 40
    assert "(crafted)" not in text and "Fracturing Orb" not in out.get("expected_uses", {})


@REAL
async def test_thorough_falls_back_instead_of_failing(real_db):
    """effort='thorough' adds Fracturing Orb (~5x states): it must fall back to a smaller set
    and say so, not fail and not recommend the effort that just failed."""
    set_price_provider(Prices(ROBE_PRICES))
    out, _ = await call("craft_plan", {"base": "Vile Robe", "ilvl": 82, "base_cost": 1,
                                       "effort": "thorough", "target_mods": ROBE_TARGET})
    assert_budget_contract(out)
    assert out["feasible"]
    if out["effort"] != "thorough":
        assert any("did not fit" in t for t in out["truncated"])


def test_dense_solve_is_abandoned_at_the_deadline(monkeypatch):
    """A02-3: an uninterruptible dense solve made craft_plan overrun max_seconds 2x under CPU
    contention. The planner now stops waiting at the deadline (PlanTimeout, caller falls back)."""
    import numpy as np

    def slow(*a, **k):
        time.sleep(1.0)
        return np.zeros(a[0])
    monkeypatch.setattr(E, "_dense", slow)
    t = time.monotonic()
    with pytest.raises(E.PlanTimeout, match="dense solve"):
        E._solve_chain(3, np.array([0]), np.array([1]), np.array([0.5]), np.ones(3), None,
                       time.monotonic() + 0.2)
    assert time.monotonic() - t < 0.8


async def test_plan_reports_its_own_time_against_the_budget(fixture_pool):
    out, _ = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "mc_runs": 20,
                                       "max_seconds": 5, "target_mods": ["life T1"]})
    assert assert_budget_contract(out, 5) and out["max_seconds"] == 5


# ---- 2. default action set narrowed to the target ------------------------------------------------


def test_default_set_has_no_fracturing_and_no_useless_side_omens():
    src = FixtureSource.from_file(FIX)
    b = src.base("Test Ring")
    pool = src.pool(b)
    rules = load_rules("0.5")
    normal = E.default_plan_actions(rules, b, pool, True, "normal")
    assert not any(a.currency_id == "fracturing_orb" for a in normal)
    assert any(a.currency_id == "fracturing_orb"
               for a in E.default_plan_actions(rules, b, pool, True, "thorough"))
    prefix_only = E.parse_target([{"group": "IncreasedLife"}])
    narrowed = E.default_plan_actions(rules, b, pool, True, "normal", prefix_only)
    assert not any("dextral" in o for a in narrowed for o in a.omen_ids)
    assert any("sinistral" in o for a in narrowed for o in a.omen_ids)
    assert any("dextral" in o for a in normal for o in a.omen_ids)


def test_pick_essences_one_cheapest_per_clause():
    from poe2mcp.craft.prices import PriceTable
    from poe2mcp.tools import craft as T

    a1 = E.Action("essence_x", 2, (), None, "Greater Essence of X")
    a2 = E.Action("essence_y", 2, (), None, "Greater Essence of Y")
    a3 = E.Action("essence_z", 1, (), None, "Essence of Z")
    a4 = E.Action("essence_z", 2, (), None, "Greater Essence of Z")
    table = PriceTable(unit="exalted", values={"Greater Essence of X": 30.0,
                                                "Greater Essence of Y": 5.0})
    picked = T._pick_essences([(0, a1), (0, a2), (1, a3), (1, a4)], table)
    assert [a.label for a in picked] == ["Essence of Z", "Greater Essence of Y"]
    assert [a.label for a in T._pick_essences([(0, a1), (0, a2)], None)] == [
        "Greater Essence of X"]


# ---- 3. every fallback timed out: no advice to use the effort that just failed -------------------


async def test_all_levels_time_out_gives_concrete_hint(fixture_pool, monkeypatch):
    def boom(*a, **k):
        raise E.PlanTimeout("time budget exhausted after 999 states")
    monkeypatch.setattr(E, "plan", boom)
    set_price_provider(Prices({"Orb of Transmutation": 0.1, "Orb of Augmentation": 0.1,
                               "Regal Orb": 0.5, "Exalted Orb": 1, "Chaos Orb": 1,
                               "Orb of Annulment": 2, "Orb of Alchemy": 0.3,
                               "Omen of Sinistral Exaltation": 5, "Omen of Dextral Exaltation": 5,
                               "Omen of Greater Exaltation": 5}))
    out, _ = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "effort": "fast",
                                       "target_mods": ["life T1", "fire res T1"]})
    assert "too slow" in out["error"]
    assert "effort='fast'" not in json.dumps(out)
    assert out["tried"] and out["tried"][0].startswith("fast")
    assert any(t.startswith("minimal") for t in out["tried"])
    assert "Orb of Transmutation" in out["try"]["currencies"] and out["try"]["max_seconds"] > 15
    explicit, _ = await call("craft_plan", {"base": "Test Ring", "ilvl": 80,
                                            "currencies": ["Orb of Alchemy", "Chaos Orb"],
                                            "target_mods": ["life T1"]})
    assert "too slow" in explicit["error"] and "effort=" not in explicit["hint"]


async def test_first_level_timeout_falls_back_and_says_so(fixture_pool, monkeypatch):
    real = E.plan
    calls = []

    def first_fails(rules, base, pool, start, target, actions, *a, **k):
        calls.append(len(actions))
        if len(calls) == 1:
            raise E.PlanTimeout("time budget exhausted after 50000 states")
        return real(rules, base, pool, start, target, actions, *a, **k)
    monkeypatch.setattr(E, "plan", first_fails)
    set_price_provider(Prices({"Orb of Transmutation": 0.1, "Orb of Augmentation": 0.1,
                               "Regal Orb": 0.5, "Exalted Orb": 1, "Chaos Orb": 1,
                               "Orb of Annulment": 2, "Orb of Alchemy": 0.3,
                               "Omen of Sinistral Exaltation": 5, "Omen of Dextral Exaltation": 5,
                               "Omen of Greater Exaltation": 5}))
    out, _ = await call("craft_plan", {"base": "Test Ring", "ilvl": 80, "mc_runs": 20,
                                       "base_cost": 0.1, "target_mods": ["life T1"]})
    assert out["feasible"], out
    assert len(calls) == 2 and calls[1] < calls[0]
    assert out["effort"] != "normal" and "did not fit" in out["truncated"][0]


# ---- 4. essence mods are not labelled "crafted" -----------------------------------------------


def test_essence_mod_label_is_not_crafted():
    from poe2mcp.tools import craft as T

    m = ModDef(id="LifeT1", affix="prefix", groups=("IncreasedLife",), text="+50 to maximum Life",
               tier=1)
    label = T._mod_label(ItemMod(m, crafted=True))
    assert "(essence)" in label and "crafted" not in label
    item = E.build_item([m], 80, [{"id": "LifeT1", "essence": True}], "magic")
    assert item.mods[0].crafted


def test_fast_eq_hash_keep_value_semantics():
    a = ModDef(id="X", affix="prefix", groups=("G",), level=5, weight=10.0, text="a")
    b = ModDef(id="X", affix="prefix", groups=("G",), level=5, weight=99.0, text="b")
    assert a == b and hash(a) == hash(b) and a != ModDef(id="X", affix="suffix", groups=("G",))
    s1 = ItemState("rare", 80, (ItemMod(a), ItemMod(b, fractured=True)))
    s2 = ItemState("rare", 80, (ItemMod(b, fractured=True), ItemMod(a)))
    assert s1 == s2 and hash(s1) == hash(s2) and len({s1, s2}) == 1
    assert s1 != s1.replace(rarity="magic") and s1 != "rare"
