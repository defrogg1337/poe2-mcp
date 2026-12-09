"""Stat matching against a real /api/trade2/data/stats response (saved 2026-12-08)."""

import json
from pathlib import Path

import pytest

from poe2mcp.items import parse_item_text
from poe2mcp.trade.stats import StatIndex, skeleton

FX = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def idx():
    return StatIndex(json.loads((FX / "trade" / "data_stats.json").read_text(encoding="utf-8")))


def _item(name):
    return parse_item_text((FX / "items" / name).read_text(encoding="utf-8"))


def test_skeleton_normalises_numbers_and_signs():
    assert skeleton("+15% to Cold Resistance") == skeleton("#% to Cold Resistance")
    assert skeleton("Adds 1,043 to 2.5 Fire") == "adds # to # fire"


def test_groups_from_real_data(idx):
    assert {"pseudo", "explicit", "implicit", "fractured", "crafted", "enchant", "rune",
            "desecrated", "skill"} <= set(idx.groups)


def test_simple_and_average_values(idx):
    m = idx.match("+37% to Cold Resistance")
    assert (m.stat_id, m.value) == ("explicit.stat_4220027924", 37)
    m = idx.match("Adds 10 to 273 Lightning Damage")
    assert m.values == [10, 273] and m.value == 141.5


def test_local_variant_depends_on_item_class(idx):
    assert idx.match("+70 to Armour", item_class="Body Armours").stat_id == "explicit.stat_3484657501"
    assert idx.match("+70 to Armour", item_class="Rings").stat_id == "explicit.stat_809229260"
    assert idx.match("16% increased Attack Speed", item_class="Spears").template.endswith("(Local)")


def test_reduced_maps_to_negated_increased(idx):
    m = idx.match("48% reduced Duration of Bleeding on You")
    assert m.negated and m.values == [-48] and m.template.startswith("#% increased")


def test_literal_numbers_in_template_must_match(idx):
    m = idx.match("3% increased Attack Speed per 10 Dexterity")
    assert m and m.stat_id == "explicit.stat_889691035"
    assert idx.match("3% increased Attack Speed per 11 Dexterity") is None


def test_groups_and_fallback_to_explicit(idx):
    assert idx.match("18% increased Physical Damage", "rune").stat_id == "rune.stat_1509134228"
    assert idx.match("Grants Skill: Level 18 Cackling Companions", "skill").stat_id == "skill.hyena_cackle"
    assert idx.to_group("desecrated.stat_3484657501", "explicit") == "explicit.stat_3484657501"


def test_match_item_sets_ids_and_joins_two_line_implicit(idx):
    it = _item("ee2_tablet_corrupted_adv.txt")
    matches = idx.match_item(it)
    assert matches[0] is matches[1] and matches[0].stat_id.startswith("implicit.")
    assert matches[0].value == 17
    assert all(m.stat_id for m in it.mods)


def test_match_item_desecrated_and_fractured_groups(idx):
    it = _item("ee2_amulet_enchant_adv.txt")
    idx.match_item(it)
    ids = {m.mod_name: m.stat_id for m in it.mods if m.mod_name}
    assert ids["of the Ice"] == "fractured.stat_4220027924"
    assert ids["of Amanamu"] == "desecrated.stat_378817135"
    assert it.mods[0].stat_id.startswith("enchant.")


def test_plain_item_without_class_guesses_local_from_properties(idx):
    it = parse_item_text((FX / "items" / "pob_bow_runes_plain.txt").read_text(encoding="utf-8"))
    idx.match_item(it)
    speed = next(m for m in it.mods if "Attack Speed" in m.text)
    assert speed.stat_id == "explicit.stat_210067635"     # "(Local)" variant


def test_pseudo_totals_ring(idx):
    p = idx.pseudo_totals(_item("ee2_rare_ring_adv.txt"))
    assert p["pseudo.pseudo_total_cold_resistance"]["value"] == 23     # 8 all-ele + 15 cold
    assert p["pseudo.pseudo_total_fire_resistance"]["value"] == 8
    assert p["pseudo.pseudo_total_elemental_resistance"]["value"] == 39
    assert p["pseudo.pseudo_total_strength"]["value"] == 12


def test_pseudo_totals_hybrid_resistance(idx):
    p = idx.pseudo_totals(_item("ee2_amulet_enchant_adv.txt"))
    assert p["pseudo.pseudo_total_chaos_resistance"]["value"] == 17
    assert p["pseudo.pseudo_total_resistance"]["value"] == 37 + 17 + 17
    assert p["pseudo.pseudo_total_mana"]["value"] == 90


def test_find_by_text(idx):
    assert idx.find("maximum Life")[0].id == "pseudo.pseudo_total_life"
    assert idx.find("# to maximum Life")[0].id == "explicit.stat_3299347043"
    assert idx.find("explicit.stat_4220027924")[0].text == "#% to Cold Resistance"
    assert idx.find("no such stat words xyz") == []


@pytest.mark.parametrize("line,stat,value", [
    ("Loads 2 additional bolts", "explicit.stat_1967051901", 2),
    ("Loads an additional bolt", "explicit.stat_1967051901", 1),
    ("Bow Attacks fire an additional Arrow", "explicit.stat_3885405204", 1),
    ("Bow Attacks fire 2 additional Arrows", "explicit.stat_3885405204", 2),
    ("Grenade Skills Fire 2 additional Projectiles", "explicit.stat_1980802737", 2),
    ("Attacks Chain 2 additional times", "explicit.stat_3868118796", 2),
    ("You can apply an additional Curse", "explicit.stat_30642521", 1),
    ("Arrows Pierce 2 additional Targets", "explicit.stat_3423006863", 2),
])
def test_number_word_lines_match_without_game_data(idx, line, value, stat):
    """A11-3: number words / singular wording used to be unmatched, so the top mod of a
    crossbow or bow was silently left out of price checks."""
    m = idx.match(line, item_class="Crossbows")
    assert m is not None and (m.stat_id, m.value) == (stat, value)


def test_game_wordings_from_stat_translations():
    """Wordings only game.db knows ("Always Poison", "Chains an additional time") map to the
    site's template with the raw stat value."""
    data = json.loads((FX / "trade" / "data_stats.json").read_text(encoding="utf-8"))
    tr = json.loads((FX / "trade" / "stat_translations_sample.json").read_text(encoding="utf-8"))
    plain, full = StatIndex(data), StatIndex(data, tr)
    assert plain.match("Always Poison on Hit with Attacks") is None
    m = full.match("Always Poison on Hit with Attacks")
    assert (m.stat_id, m.value) == ("explicit.stat_3954735777", 100)
    m = full.match("Chains an additional time", item_class="Bows")
    assert m.stat_id.endswith("stat_1028592286") and m.value == 100
    assert full.match("+37% to Cold Resistance").stat_id == "explicit.stat_4220027924"


def test_every_fixture_mod_is_matched_except_unlevelled_skill(idx):
    from poe2mcp.items.parser import NonEnglishItemText

    unmatched = []
    for p in sorted((FX / "items").glob("*.txt")):
        try:
            it = parse_item_text(p.read_text(encoding="utf-8"))
        except NonEnglishItemText:
            continue                    # the parser refuses other client languages by design
        for mod, m in zip(it.mods, idx.match_item(it)):
            if m is None:
                unmatched.append(mod.text)
    # neither has a trade2 stat (data/stats 2026-12-08 lists no "Removes Bleeding when used")
    assert sorted(unmatched) == ["Grants Skill: Spear Throw", "Removes Bleeding when used"]


GLOVES = """Item Class: Gloves
Rarity: Rare
Havoc Grip
Elegant Wraps
--------
Quality: +20% (augmented)
Evasion Rating: 120 (augmented)
Energy Shield: 40 (augmented)
--------
Item Level: 82
--------
12% increased Fire Resistance (rune)
--------
Adds 12 to 21 Physical Damage to Attacks
45% increased Evasion and Energy Shield
+39% to Lightning Resistance
13% increased Attack Speed
+150 to Accuracy Rating
+40 to Evasion Rating"""


def test_armour_attack_speed_and_accuracy_are_global(idx):
    """CR4-2 / R4-S02: on gloves (and quivers, helmets) attack speed and accuracy are global
    stats; the weapon-only '(Local)' ids matched nothing on the trade site. The item's own
    defences stay local."""
    for cls in ("Gloves", "Quivers", "Helmets"):
        assert idx.match("13% increased Attack Speed", item_class=cls).stat_id == "explicit.stat_681332047"
        assert idx.match("+150 to Accuracy Rating", item_class=cls).stat_id == "explicit.stat_803737631"
    assert idx.match("+40 to Evasion Rating", item_class="Gloves").stat_id == "explicit.stat_53045048"
    assert idx.match("+70 to Armour", item_class="Helmets").stat_id == "explicit.stat_3484657501"
    assert idx.match("+150 to Accuracy Rating", item_class="Bows").stat_id == "explicit.stat_691932474"
    it = parse_item_text(GLOVES)
    ids = {m.text: m.stat_id for m in it.mods if idx.match_item(it)}
    assert ids["13% increased Attack Speed"] == "explicit.stat_681332047"
    assert ids["+150 to Accuracy Rating"] == "explicit.stat_803737631"
    assert ids["+40 to Evasion Rating"] == "explicit.stat_53045048"
    # PoB / typed text without an Item Class line: armour properties -> armour locality
    no_class = parse_item_text(GLOVES.split("\n", 1)[1])
    idx.match_item(no_class)
    by_text = {m.text: m.stat_id for m in no_class.mods}
    assert by_text["13% increased Attack Speed"] == "explicit.stat_681332047"
    assert by_text["+40 to Evasion Rating"] == "explicit.stat_53045048"
