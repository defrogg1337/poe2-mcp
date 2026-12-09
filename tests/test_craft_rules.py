"""Rules loading: the real data/rules/craft_rules.yaml, inheritance, builtin fallback, toggles."""

from __future__ import annotations

import textwrap

import pytest

from poe2mcp.craft import engine as E
from poe2mcp.craft.model import RULES_FILE, default_patch, load_rules

CORE = ["orb_of_transmutation", "orb_of_augmentation", "regal_orb", "orb_of_alchemy",
        "exalted_orb", "chaos_orb", "orb_of_annulment", "divine_orb", "fracturing_orb"]
CRAFTING_OMENS = ["omen_of_greater_exaltation", "omen_of_sinistral_exaltation",
                  "omen_of_dextral_exaltation", "omen_of_homogenising_exaltation",
                  "omen_of_catalysing_exaltation", "omen_of_sinistral_coronation",
                  "omen_of_dextral_coronation", "omen_of_greater_annulment",
                  "omen_of_sinistral_annulment", "omen_of_dextral_annulment", "omen_of_light",
                  "omen_of_whittling", "omen_of_sinistral_erasure", "omen_of_dextral_erasure",
                  "omen_of_sinistral_alchemy", "omen_of_dextral_alchemy",
                  "omen_of_sinistral_crystallisation", "omen_of_dextral_crystallisation",
                  "omen_of_sinistral_necromancy", "omen_of_dextral_necromancy"]


def _counts(rules):
    sim = non = 0
    for cur in rules.currencies.values():
        for i in range(len(cur.tiers)):
            if E.simulatable(rules, cur, i) is None:
                sim += 1
            else:
                non += 1
    return sim, non


@pytest.mark.skipif(not RULES_FILE.exists(), reason="rules file not present")
@pytest.mark.parametrize("patch", ["0.5", "1.0"])
def test_real_rules_file_loads_and_core_is_simulatable(patch, capsys):
    rules = load_rules(patch)
    assert rules.file and rules.patch == patch
    sim, non = _counts(rules)
    with capsys.disabled():
        print(f"\n[craft rules {patch}] currencies={len(rules.currencies)} "
              f"variants simulatable={sim} not_simulatable={non} omens={len(rules.omens)}")
    assert sim > 0
    for cid in CORE:
        cur = rules.currencies[cid]
        assert cur.origin == "file"
        for i in range(len(cur.tiers)):
            assert E.simulatable(rules, cur, i) is None, (cid, E.simulatable(rules, cur, i))
    for oid in CRAFTING_OMENS:
        assert E.omen_simulatable(rules, rules.omens[oid]) is None, oid
    # essences: every normal/greater/perfect tier is simulatable (mod resolved per base)
    essences = [c for c in rules.currencies.values() if c.family == "essence"]
    assert len(essences) >= 20
    assert all(E.simulatable(rules, c, i) is None for c in essences for i in range(len(c.tiers)))
    bones = [c for c in rules.currencies.values() if c.family == "desecration_bone"]
    # Altered Collarbone's otherworldly pool (unknown chance) is not modelled and says so
    assert bones and all(E.simulatable(rules, c, 0) is None for c in bones
                         if c.id != "altered_collarbone")
    assert "otherworldly" in E.simulatable(rules, rules.currencies["altered_collarbone"], 0)
    for oid in ("omen_of_the_sovereign", "omen_of_abyssal_echoes", "omen_of_light"):
        assert E.omen_simulatable(rules, rules.omens[oid]) is None, oid
    # unknown ops are reported, never raised
    assert E.simulatable(rules, rules.currencies["vaal_orb"], 0)


@pytest.mark.skipif(not RULES_FILE.exists(), reason="rules file not present")
def test_real_file_tier_levels_and_1_0_overrides():
    r05, r10 = load_rules("0.5"), load_rules("1.0")
    ex = r05.find_currency("Greater Exalted Orb")
    assert ex and ex[0].tiers[ex[1]].min_mod_level == 35
    assert r05.find_currency("Perfect Orb of Transmutation")[0].tiers[2].min_mod_level == 70
    assert r10.status == "pre-release"
    frac = r10.currencies["fracturing_orb"].tiers[0]
    assert frac.ops[0]["filter"] == "fracturable"
    assert r10.limit("desecrated_mods_fracturable") is False
    assert r05.find_omen("Greater Exaltation").id == "omen_of_greater_exaltation"


@pytest.mark.parametrize("path_kind", ["file", "builtin"])
def test_orb_of_alchemy_applies_to_normal_and_magic(path_kind, tmp_path):
    """S3 suspected Alchemy was normal-only in PoE2. poe2db (re-checked 2026-12-08): 'Upgrades a
    Normal or Magic item to a Rare item with 4 random modifiers' -> magic stays allowed."""
    if path_kind == "file" and not RULES_FILE.exists():
        pytest.skip("rules file not present")
    rules = load_rules("0.5", path=None if path_kind == "file" else tmp_path / "none.yaml")
    alch = rules.currencies["orb_of_alchemy"]
    assert alch.tiers[0].applies_to["rarity"] == ["normal", "magic"]
    assert "Normal or Magic" in alch.notes and "poe2db" in alch.notes


def test_default_patch_follows_installed_game_data(monkeypatch):
    """Rules must match the mod data they run on: 0.5 data keeps 0.5 rules even after 1.0's
    release date; the calendar only decides when no game data is installed."""
    from datetime import date

    import poe2mcp.patch as patch

    monkeypatch.setattr(patch, "game_data_version", lambda: "0.5.5.10")
    assert default_patch(date(2026, 12, 20)) == "0.5"
    monkeypatch.setattr(patch, "game_data_version", lambda: "1.0.0.3")
    assert default_patch(date(2026, 12, 10)) == "1.0"
    monkeypatch.setattr(patch, "game_data_version", lambda: None)
    assert default_patch(date(2026, 12, 10)) == "0.5"
    assert default_patch(date(2026, 12, 11)) == "1.0"


def test_missing_file_uses_builtin(tmp_path):
    rules = load_rules("0.5", path=tmp_path / "nope.yaml")
    assert rules.status == "builtin" and rules.file is None
    assert "chaos_orb" in rules.currencies and rules.currencies["chaos_orb"].origin == "builtin"
    assert any("not found" in w for w in rules.warnings)


def test_file_overrides_builtin_and_fallback_fills_gaps(tmp_path):
    p = tmp_path / "rules.yaml"
    p.write_text(textwrap.dedent("""\
        version: "0.5"
        rarity_limits: {normal: {prefix: 0, suffix: 0}, magic: {prefix: 1, suffix: 1},
                        rare: {prefix: 3, suffix: 3}}
        currencies:
          - id: exalted_orb
            name: Exalted Orb
            tiers:
              - {name: Exalted Orb, min_mod_level: null}
              - {name: Greater Exalted Orb, min_mod_level: 40}
            applies_to: {rarity: [rare]}
            ops: [{op: add_random, count: 1, filter: any}]
            confidence: verified
          - id: weird_orb
            name: Weird Orb
            ops: [{op: summon_dragon}]
        omens: []
        ---
        version: "1.0"
        inherits: "0.5"
        status: pre-release
        currency_overrides:
          - {id: exalted_orb, rename: Lofty Orb, confidence: unverified}
        removals:
          - {id: weird_orb}
        """), encoding="utf-8")
    r = load_rules("0.5", path=p)
    assert r.find_currency("Greater Exalted Orb")[0].tiers[1].min_mod_level == 40
    assert any("min_mod_level 40 != builtin 35" in w for w in r.warnings)
    assert r.currencies["chaos_orb"].origin == "builtin"           # gap filled from builtin
    assert "summon_dragon" in E.simulatable(r, r.currencies["weird_orb"])
    r10 = load_rules("1.0", path=p)
    assert r10.find_currency("Greater Lofty Orb") is not None
    assert r10.currencies["weird_orb"].removed
    assert r10.find_currency("Weird Orb") is None


def test_contested_rules_are_listed_and_toggleable():
    r = load_rules("0.5", disabled={"crafted_mods_max"})
    status = {c["rule"]: c for c in r.contested_status()}
    assert {"crafted_mods_max", "desecrated_mods_max", "class_limit:jewel",
            "homogenising_shared_tag", "fractured_mods_max"} <= set(status)
    assert status["crafted_mods_max"]["enabled"] is False
    assert status["desecrated_mods_max"]["enabled"] is True
    assert r.limit("crafted_mods_max") is None
    assert load_rules("0.5").limit("crafted_mods_max") == 1
