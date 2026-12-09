"""Item text parser on real PoE2 clipboard texts.

Fixtures in tests/fixtures/items/ are verbatim copies of item texts used as test data by
- Exiled-Exchange-2 (MIT), renderer/specs/Parser/items.ts  -> ee2_*.txt (mostly Ctrl+Alt+C)
- PathOfBuilding-PoE2 (MIT), spec/System/TestItemParse_spec.lua -> pob_*.txt (plain Ctrl+C)
"""

import json
from pathlib import Path

import pytest

from poe2mcp.items import parse_item_text

FX = Path(__file__).parent / "fixtures"


def _item(name, bases=None):
    return parse_item_text((FX / "items" / name).read_text(encoding="utf-8"), bases)


@pytest.fixture(scope="module")
def bases():
    data = json.loads((FX / "trade" / "data_items.json").read_text(encoding="utf-8"))
    return [e["type"] for g in data["result"] for e in g["entries"]]


def test_normal_item_superior_prefix_and_requirements():
    it = _item("ee2_normal_helmet.txt")
    assert (it.item_class, it.rarity, it.name, it.base_type) == (
        "Helmets", "Normal", "Superior Divine Crown", "Divine Crown")
    assert it.quality == 9 and it.item_level == 81
    assert it.requirements == {"level": 75, "str": 67, "int": 67}
    assert it.properties["Armour"] == "174" and it.mods == []


def test_magic_advanced_base_from_affix_names_and_tiers():
    it = _item("ee2_magic_mace_adv.txt")
    assert it.advanced and it.base_type == "Temple Maul"
    pre, suf = it.mods
    assert (pre.affix, pre.tier, pre.mod_name) == ("prefix", 7, "Crackling")
    assert pre.text == "Adds 1 to 50 Lightning Damage" and pre.values == [1, 50]
    assert pre.ranges == [(1, 4), (46, 66)]
    assert (suf.affix, suf.tier, suf.text, suf.values) == ("suffix", 8, "+8 to Strength", [8])
    assert suf.tags == ["Attribute"]


def test_magic_plain_base_needs_base_list(bases):
    text = (FX / "items" / "ee2_magic_mace_adv.txt").read_text(encoding="utf-8")
    plain = "\n".join(line for line in text.splitlines() if not line.startswith("{"))
    assert parse_item_text(plain).base_type is None
    assert parse_item_text(plain, bases).base_type == "Temple Maul"


def test_rare_ring_implicit_hybrid_suffix():
    it = _item("ee2_rare_ring_adv.txt")
    assert it.base_type == "Prismatic Ring" and it.item_level == 79
    assert [m.kind for m in it.mods] == ["implicit"] + ["explicit"] * 5
    hybrid = [m for m in it.mods if m.mod_name == "of Warmth"]
    assert [m.text for m in hybrid] == ["8% increased Mana Regeneration Rate", "5% increased Light Radius"]
    assert hybrid[0].group == hybrid[1].group


def test_all_modifier_types_crossbow():
    it = _item("ee2_crossbow_all_types_adv.txt")
    kinds = [(m.kind, m.text) for m in it.mods]
    assert ("enchant", "45% increased Elemental Damage with Attacks") in kinds
    assert ("rune", "18% increased Physical Damage") in kinds
    assert ("rune", "Gain 30 Mana per enemy killed") in kinds
    assert ("implicit", "Loads an additional bolt") in kinds
    assert ("skill", "Grants Skill: Level 18 Cackling Companions") in kinds
    assert ("fractured", "Adds 10 to 273 Lightning Damage") in kinds
    assert ("desecrated", "Gain 21 Mana per enemy killed") in kinds
    assert it.corrupted and it.fractured and it.sockets == 2 and it.quality == 20
    assert it.granted_skills == ["Level 18 Cackling Companions"]
    leech = next(m for m in it.mods if m.text.startswith("Leeches"))
    assert leech.values == [7.59] and leech.ranges == [(7, 7.9)]


def test_desecrated_line_marker_reversed_range_and_note():
    it = _item("ee2_chest_desecrated_adv.txt")
    unmoving = next(m for m in it.mods if m.mod_name == "Unmoving")
    assert (unmoving.kind, unmoving.text) == ("desecrated", "+256 to Armour")
    bleed = next(m for m in it.mods if "Bleeding" in m.text)
    assert bleed.ranges == [(46, 50)]          # written as 48(50-46) in game text
    assert it.note == "~b/o 10 divine" and it.sockets == 3


def test_unique_flavour_text_is_not_a_mod():
    it = _item("ee2_unique_focus_adv.txt")
    assert (it.name, it.base_type) == ("The Eternal Spark", "Crystal Focus")
    assert len(it.mods) == 5 and all(m.unique and m.kind == "explicit" for m in it.mods)
    assert any("stormcloud" in line for line in it.other_text)


def test_unidentified_with_tier():
    it = _item("ee2_unid_magic_ring.txt")
    assert it.unidentified and it.unidentified_tier == 4 and it.base_type == "Sapphire Ring"
    assert [m.kind for m in it.mods] == ["implicit"]


def test_enchant_section_and_prefixed_origin_headers():
    it = _item("ee2_amulet_enchant_adv.txt")
    assert it.mods[0].kind == "enchant" and it.mods[0].text == "Allocates Cooked"
    frac = next(m for m in it.mods if m.mod_name == "of the Ice")
    desc = next(m for m in it.mods if m.mod_name == "of Amanamu")
    assert (frac.kind, frac.affix, frac.tier) == ("fractured", "suffix", 2)
    assert (desc.kind, desc.affix) == ("desecrated", "suffix")
    assert it.fractured


def test_tablet_two_line_implicit_and_help_text():
    it = _item("ee2_tablet_corrupted_adv.txt")
    assert it.corrupted and it.note == "~b/o 1 exalted"
    assert [m.text for m in it.mods_of("implicit")] == ["Adds a Mirror of Delirium to a Map",
                                                       "17 uses remaining"]
    assert it.other_text == ["Can be used in a personal Map Device to add modifiers to a Map."]


def test_plain_ctrl_c_implicit_marker_and_granted_skill():
    it = _item("pob_spear_plain.txt")
    assert not it.advanced and it.base_type == "Jagged Spear"
    assert it.mods[0].kind == "implicit"
    assert it.mods[0].text == "Bleeding you inflict deals Damage 11% faster"
    assert it.granted_skills == ["Spear Throw"]
    explicit = [m.text for m in it.mods_of("explicit")]
    assert explicit[0] == "Adds 39 to 62 Fire Damage" and len(explicit) == 5
    assert it.requirements == {"level": 59, "str": 33, "dex": 81}


def test_plain_ctrl_c_runes_desecrated_corrupted_without_item_class():
    it = _item("pob_bow_runes_plain.txt")
    assert it.item_class is None and it.base_type == "Warmonger Bow"
    assert len(it.runes) == 4 and it.runes[2].text == "Bonded: 5% increased maximum Life"
    assert it.mods[-1].kind == "desecrated" and it.mods[-1].values == [57, 98]
    assert it.corrupted and it.sockets == 3


def test_empty_text_is_an_error():
    with pytest.raises(ValueError):
        parse_item_text("  \n")


def test_to_dict_is_compact():
    d = _item("ee2_magic_mace_adv.txt").to_dict()
    assert "corrupted" not in d and d["mods"][0]["tier"] == 7


# PoB item text as build_items(with_text=True) returns it (Item:BuildRaw form, R2-A gloves):
# no separators, "{...}" prefixes, "Implicits: N" counting the enchant/rune lines.
POB_GLOVES = """Rarity: RARE
Doom Grasp
Vaal Gloves
Unique ID: 4f0a1b2c3d4e5f60718293a4b5c6d7e8
Item Level: 82
Quality: 20
Sockets: S S
LevelReq: 65
ArmourBasePercentile: 0.5
Implicits: 1
{enchant}{rune}+12% to Fire Resistance
{tags:attack}{range:0.5}Adds (3-5) to (7-9) Physical Damage to Attacks
{tags:life}+85 to maximum Life
{range:0.5}+(30-35)% to Cold Resistance
{crafted}+20% to Lightning Resistance
{fractured}{tags:speed}10% increased Attack Speed
Corrupted
"""


def test_pob_item_text_is_parsed():
    """R2-A regression: PoB text used to parse as a name plate with 0 mods."""
    from poe2mcp.items.parser import is_pob_text

    assert is_pob_text(POB_GLOVES) and not is_pob_text(
        (FX / "items" / "ee2_rare_ring_adv.txt").read_text(encoding="utf-8"))
    it = parse_item_text(POB_GLOVES)
    assert (it.rarity, it.name, it.base_type, it.item_level, it.quality) == (
        "Rare", "Doom Grasp", "Vaal Gloves", 82, 20)
    assert it.pob_format and it.corrupted and it.sockets == 2
    assert it.requirements == {"level": 65} and not it.warnings
    assert [(m.kind, m.text) for m in it.mods] == [
        ("rune", "+12% to Fire Resistance"),
        ("explicit", "Adds 4 to 8 Physical Damage to Attacks"),
        ("explicit", "+85 to maximum Life"),
        ("explicit", "+33% to Cold Resistance"),
        ("crafted", "+20% to Lightning Resistance"),
        ("fractured", "10% increased Attack Speed")]
    assert it.mods[3].values == [33]


def test_pob_text_implicit_block_and_variants():
    text = ("Rarity: UNIQUE\nBlackflame\nAmethyst Ring\nSelected Variant: 2\nImplicits: 1\n"
            "{tags:chaos}{range:0}+(7-13)% to Chaos Resistance\n"
            "{variant:1}{tags:fire}50% increased Ignite Magnitude\n"
            "{variant:2}{tags:fire}{range:1}(80-100)% increased Ignite Magnitude\n")
    it = parse_item_text(text)
    assert it.rarity == "Unique" and it.base_type == "Amethyst Ring"
    assert [(m.kind, m.text) for m in it.mods] == [
        ("implicit", "+7% to Chaos Resistance"), ("explicit", "100% increased Ignite Magnitude")]


# --- fix wave F5 (A13). synth_*.txt are hand-written in the in-game format (audit A13 texts),
# not recorded from the client.

def test_charm_without_quality_properties_are_not_mods():
    """A13-1: 'Lasts 3.00 Seconds' etc. became explicit mods, the real mods went to other_text."""
    it = _item("synth_magic_charm_noquality.txt")
    assert "Lasts 3.00 Seconds" in it.properties
    assert "Consumes 40 of 80 Charges on use" in it.properties
    assert [m.text for m in it.mods_of("explicit")] == ["Recover 28 Life when Used",
                                                         "10% increased Duration"]
    assert not any("Charges" in m.text for m in it.mods) and not it.warnings


def test_flask_without_quality_properties_are_not_mods():
    it = _item("synth_magic_flask_noquality.txt")
    assert "Recovers 1160 Life over 4.00 Seconds" in it.properties
    assert [m.text for m in it.mods_of("explicit")] == ["40% increased Amount Recovered",
                                                         "Removes Bleeding when used"]


def test_advanced_charm_without_quality():
    it = _item("synth_charm_noquality_adv.txt")
    assert "Currently has 80 Charges" in it.properties
    assert [(m.affix, m.text) for m in it.mods_of("explicit")] == [
        ("prefix", "Recover 28 Life when Used"), ("suffix", "10% increased Duration")]
    assert it.base_type == "Ruby Charm"


def test_colonless_property_keys_drop_augmented_tag():
    """A13-8: 'Recovers 1392 (augmented) Life ...' was a dict key with the tag inside."""
    text = (FX / "items" / "synth_magic_flask_noquality.txt").read_text(encoding="utf-8").replace(
        "Recovers 1160 Life", "Quality: +20% (augmented)\nRecovers 1392 (augmented) Life")
    it = parse_item_text(text)
    assert "Recovers 1392 Life over 4.00 Seconds" in it.properties and it.quality == 20


def test_non_english_client_text_is_refused():
    """A13-2: Russian text gave base 'Редкость: Редкий' and lost every mod, silently."""
    from poe2mcp.items import NonEnglishItemText

    with pytest.raises(NonEnglishItemText, match="English client text required"):
        _item("synth_russian_ring.txt")
    german = ("Gegenstandsklasse: Ringe\nSeltenheit: Selten\nUntergangs Schlinge\nPrismaring\n"
              "--------\n+12 zu Stärke")
    with pytest.raises(NonEnglishItemText):
        parse_item_text(german)
    # an English name with no headers is not a language problem
    assert parse_item_text("Divine Orb").name == "Divine Orb"


def test_lone_cr_line_endings():
    """A13-7: CR-only text collapsed into one line that became item_class."""
    text = (FX / "items" / "ee2_rare_ring_adv.txt").read_text(encoding="utf-8")
    it = parse_item_text(text.replace("\r\n", "\n").replace("\n", "\r"))
    assert it.item_class == "Rings" and it.base_type == "Prismatic Ring" and len(it.mods) == 6


def test_separator_less_rare_warns():
    """A13-4: a rare without separators kept only name/base, with no warning."""
    text = ("Item Class: Rings\nRarity: Rare\nRune Loop\nPrismatic Ring\nRequires: Level 45\n"
            "+12 to Strength\n+15% to Cold Resistance")
    it = parse_item_text(text)
    assert any("separator" in w for w in it.warnings)


# --- game-data fill-ins (game.db, read-only) ---------------------------------------------------
from poe2mcp.items import parse_item  # noqa: E402
from poe2mcp.items import resolve  # noqa: E402

needs_game_db = pytest.mark.skipif(resolve.item_class_for_base("Temple Maul") is None,
                                   reason="game.db not installed")

POB_MAUL = """Rarity: RARE
Doom Hammer
Temple Maul
Item Level: 82
LevelReq: 65
Implicits: 0
{range:0.5}(150-169)% increased Physical Damage
{range:0.5}(14-16)% increased Attack Speed"""


@needs_game_db
def test_pob_text_gets_item_class_from_base():
    """A13-3: PoB text had no item class -> no trade category, global stat ids."""
    it = parse_item(POB_MAUL)
    assert it.item_class == "Two Hand Maces" and it.item_class_inferred
    assert parse_item_text(POB_MAUL).item_class is None        # the offline parser stays pure


@needs_game_db
def test_identified_magic_base_without_trade_base_list():
    """A26-1: craft tools need the base of an identified magic item copied with plain Ctrl+C."""
    text = (FX / "items" / "ee2_magic_mace_adv.txt").read_text(encoding="utf-8")
    plain = "\n".join(line for line in text.splitlines() if not line.startswith("{"))
    it = parse_item(plain)
    assert it.base_type == "Temple Maul" and it.base_from_game_data
    assert parse_item(text).base_type == "Temple Maul"           # advanced: from affix names
    charm = parse_item((FX / "items" / "synth_magic_charm_noquality.txt").read_text(encoding="utf-8"))
    assert charm.base_type == "Ruby Charm"
    ring = parse_item("Item Class: Rings\nRarity: Magic\nGlinting Sapphire Ring of the Fox\n"
                      "--------\n+10% to Cold Resistance")
    assert ring.base_type == "Sapphire Ring"

GREATBOW = "Rarity: Magic\nGreatbow of Ferocity\n--------\n+12 to Dexterity"


def test_magic_base_from_trade_list_never_a_gem_in_the_suffix(bases):
    """CR4-1: the trade base list (incl. gems) matched 'Ferocity' (a support gem named like the
    suffix 'of Ferocity') and 'Shock' inside 'Shocking'; whole words, never after 'of'."""
    assert "Ferocity" in bases and "Lightning Rod" in bases and "Shock" in bases
    bow = "Rarity: Magic\nShortbow of Ferocity\n--------\n+12 to Dexterity"
    assert parse_item_text(bow, bases).base_type == "Shortbow"
    buckler = "Rarity: Magic\nPearl Buckler of the Lightning Rod\n--------\n+5 to Strength"
    assert parse_item_text(buckler, bases).base_type == "Pearl Buckler"
    ring = "Rarity: Magic\nShocking Amethyst Ring\n--------\nAdds 1 to 9 Lightning Damage"
    assert parse_item_text(ring, bases).base_type == "Amethyst Ring"


@needs_game_db
def test_magic_base_prefers_game_data_and_strips_affixes(bases):
    """CR4-1: without an Item Class line the gem base also set the class (Support Gems ->
    a gem search). game.db with affix stripping wins over the trade list."""
    it = parse_item(GREATBOW, bases)
    assert (it.base_type, it.item_class, it.base_from_game_data) == ("Greatbow", "Bows", True)
    it = parse_item(GREATBOW)
    assert (it.base_type, it.item_class) == ("Greatbow", "Bows")
    ring = parse_item("Rarity: Magic\nHale Amethyst Ring of the Penguin\n--------\n"
                      "+74 to maximum Life\n+31% to Cold Resistance", bases)
    assert (ring.base_type, ring.item_class) == ("Amethyst Ring", "Rings")


def test_game_bases_cache_follows_game_db(monkeypatch, tmp_path):
    """CR7-3: a game.db missing at the first lookup was cached as 'no bases' for the process
    lifetime, so items parsed after data_refresh still had no class."""
    from poe2mcp import config
    from poe2mcp.data.repo import GameRepo
    from poe2mcp.items import resolve

    path = tmp_path / "game.db"
    monkeypatch.setattr(config, "GAME_DB", path)
    resolve.reset_cache()
    assert resolve.item_class_for_base("Temple Maul") is None          # no game data yet
    assert not path.exists()                                           # and none created
    repo = GameRepo(path)                                              # data_refresh writes it
    repo.conn.execute("INSERT INTO base_items(id, name, item_class, release_state) VALUES "
                      "('Metadata/Items/Weapons/TwoHandMaces/T1', 'Temple Maul', "
                      "'Two Hand Mace', 'released')")
    repo.conn.commit()
    repo.close()
    assert resolve.item_class_for_base("Temple Maul") == "Two Hand Maces"
    resolve.reset_cache()
