"""GameRepo adapter: presence flags, estimate sources, uniform fallback, sensitivity band."""

from __future__ import annotations

from poe2mcp.craft import engine as E
from poe2mcp.craft.model import ItemState, load_rules
from poe2mcp.craft.source import GameRepoSource


class FakeRepo:
    BASE = {"id": "R", "name": "Gold Ring", "item_class": "Ring", "tags": ["ring", "default"]}
    MODS = [
        {"id": "Life1", "generation_type": "prefix", "groups": ["Life"], "required_level": 1,
         "tier": 1, "implicit_tags": ["life"], "text": "+# to maximum Life", "pool": "normal",
         "spawn_weights": [{"tag": "ring", "weight": 1}, {"tag": "default", "weight": 0}]},
        {"id": "Mana1", "generation_type": "prefix", "groups": ["Mana"], "required_level": 1,
         "tier": 1, "implicit_tags": ["mana"], "text": "+# to maximum Mana", "pool": "normal",
         "spawn_weights": [{"tag": "ring", "weight": 1}]},
        {"id": "Fire1", "generation_type": "suffix", "groups": ["Fire"], "required_level": 1,
         "tier": 1, "implicit_tags": [], "text": "+#% to Fire Resistance", "pool": "normal",
         "spawn_weights": [{"tag": "ring", "weight": 1}]},
        {"id": "NoRing", "generation_type": "suffix", "groups": ["X"], "required_level": 1,
         "tier": 1, "implicit_tags": [], "text": "x", "pool": "normal",
         "spawn_weights": [{"tag": "ring", "weight": 0}, {"tag": "default", "weight": 1}]},
    ]
    EST = {
        "Life1": [{"base_tag": "Ring", "weight": 400.0, "source": "poe2db"},
                  {"base_tag": "Ring", "weight": 800.0, "source": "craftofexile"},
                  {"base_tag": "Amulet", "weight": 5.0, "source": "poe2db"}],
        "Mana1": [{"base_tag": "Ring", "weight": 1000.0, "source": "poe2db"}],
    }

    def meta(self):
        return {"active_version": "test"}

    def base(self, name):
        return self.BASE

    def mods_for_base(self, base_id, generation_types=("prefix", "suffix")):
        return [dict(m) for m in self.MODS]

    def estimated_weights(self, mod_id):
        return self.EST.get(mod_id, [])


def test_repo_adapter_weights():
    src = GameRepoSource(FakeRepo())
    b = src.base("Gold Ring")
    pool = {m.id: m for m in src.pool(b)}
    assert "NoRing" not in pool                       # presence flag 0 on the first tag
    life = pool["Life1"]
    assert life.confidence == "estimated" and life.weight == 600.0
    assert (life.weight_lo, life.weight_hi) == (400.0, 800.0)
    assert pool["Mana1"].weight == 1000.0 and pool["Mana1"].weight_lo is None
    fire = pool["Fire1"]                              # no estimate: median, flagged uniform
    assert fire.confidence == "uniform" and fire.weight == 800.0


def test_source_spread_widens_band():
    src = GameRepoSource(FakeRepo())
    b = src.base("Gold Ring")
    pool = src.pool(b)
    rules = load_rules("0.5")
    res = E.odds(rules, b, pool, ItemState("normal", 80),
                 E.resolve_action(rules, "Orb of Transmutation"),
                 E.parse_target([{"group": "Life"}]))
    assert res.probability == 600 / 2400
    lo_src = res.scenarios["estimate sources: target mods at low source weight"]
    hi_src = res.scenarios["estimate sources: target mods at high source weight"]
    assert lo_src == 400 / 2200 and hi_src == 800 / 2600
    assert res.low <= lo_src and res.high >= hi_src
