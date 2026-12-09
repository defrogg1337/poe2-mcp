"""Parsers of the data ingest, on small slices of the real upstream files (tests/fixtures/data)."""

import json
from pathlib import Path

from poe2mcp.data.ingest import fetch, pob_uniques, repoe, tree
from poe2mcp.data.text import Translator, clean_markup, render_entry

FX = Path(__file__).parent / "fixtures" / "data"
R = FX / "repoe"


def load(p: Path):
    return json.loads(p.read_text(encoding="utf-8"))


def translator() -> Translator:
    return Translator(load(R / "stat_translations" / "stat_descriptions.min.json"))


def test_clean_markup():
    assert clean_markup("+(5-8) to [Strength|Strength]") == "+(5-8) to Strength"
    assert clean_markup("Adds [Fire] Damage") == "Adds Fire Damage"
    assert clean_markup("Grants Skill: <underline>{Fire Spell on Hit}") == "Grants Skill: Fire Spell on Hit"
    assert clean_markup(None) == ""


def test_inverted_reduced_ranges_are_reordered():
    # Real RePoE text of ReducedBleedDuration1 (0.5.5.10): negated range comes out reversed.
    assert clean_markup("(40-36)% reduced Duration of [Bleeding|Bleeding] on You") == \
        "(36-40)% reduced Duration of Bleeding on You"
    assert clean_markup("(10-8)% reduced Flask Charges used") == "(8-10)% reduced Flask Charges used"
    assert clean_markup("(-25-25)% reduced Rarity") == "(-25-25)% reduced Rarity"
    assert clean_markup("(0.5-1.5)% x") == "(0.5-1.5)% x"


def test_translator_matches_repoe_text_for_real_mods():
    tr = translator()
    mods = load(R / "mods.min.json")
    for mid in ("Strength1", "IncreasedLife3", "FireResist2", "AbyssModRingAmanamuSuffixLifeLeechAmount"):
        m = mods[mid]
        assert tr.render(m["stats"]) == [clean_markup(m["text"])], mid
    # Mods without RePoE text are rendered from stat_translations.
    assert tr.render(mods["MonsterDamageGainedAsFire1"]["stats"]) == ["Gain 40% of Damage as Extra Fire Damage"]
    # Zero-valued stats are hidden like in game.
    assert tr.render(mods["LocalTrapThrowSpeed1"]["stats"]) == []


def test_render_entry_handlers_and_conditions():
    entry = {"ids": ["x"], "English": [
        {"condition": [{"min": 1}], "format": ["#"], "index_handlers": [["milliseconds_to_seconds"]],
         "string": "Lasts {0} seconds"},
        {"condition": [{"max": -1}], "format": ["#"], "index_handlers": [["negate"]],
         "string": "{0}% reduced thing"}]}
    assert render_entry(entry, [(1500, 2000)]) == "Lasts (1.5-2) seconds"
    assert render_entry(entry, [(-20, -10)]) == "(10-20)% reduced thing"
    plus = {"ids": ["y"], "English": [{"condition": [{}], "format": ["+#"], "index_handlers": [[]],
                                       "string": "{0} to [Strength|Strength]"}]}
    assert render_entry(plus, [(7, 7)]) == "+7 to Strength"


def test_mods_by_base_tiers_and_desecrated_pool():
    mods, bases = load(R / "mods.min.json"), load(R / "base_items.min.json")
    rows = repoe.build_mods_by_base(load(R / "mods_by_base.min.json"), mods, bases)
    gold = {r[1]: r for r in rows if r[0] == "Metadata/Items/Rings/FourRing10"}
    # tier 1 = highest required level in the group on this base
    assert gold["IncreasedLife3"][2] == 1 and gold["IncreasedLife1"][2] == 3
    assert gold["Strength3"][2:] == (1, "normal", "Strength")
    # abyss mods are not in RePoE mods_by_base: added from spawn tags
    assert gold["AbyssModRingAmanamuSuffixLifeLeechAmount"][3] == "desecrated"
    # non-equipment bases never get the desecrated pool
    assert not any(r[0] == "Metadata/Items/Currency/CurrencyRerollRare" for r in rows)


def test_build_mods_text_and_global_tier():
    mods = load(R / "mods.min.json")
    tiers = repoe.global_tiers(mods, ["Strength1", "Strength2", "Strength3"])
    assert tiers == {"Strength3": 1, "Strength2": 2, "Strength1": 3}
    rows = {r[0]: r for r in repoe.build_mods(mods, translator(), "0.5.5.10", tiers)}
    s3 = rows["Strength3"]
    assert s3[1] == "of the Bear" and s3[3] == "suffix" and s3[4] == 22
    assert s3[10] == "+(13-16) to Strength" and s3[12] == 1 and s3[14] == "Strength"
    assert rows["MonsterDamageGainedAsFire1"][10] == "Gain 40% of Damage as Extra Fire Damage"
    assert rows["UniqueIncreasedLife2"][12] is None


def test_build_gems():
    rows = {r[1]: r for r in repoe.build_gems(load(R / "skill_gems.min.json"), load(R / "skills.min.json"),
                                              load(R / "base_items.min.json"), "v")}
    fb = rows["Fireball"]
    levels, extra = json.loads(fb[6]), json.loads(fb[9])
    assert fb[2] == 0 and "spell" in json.loads(fb[3])
    assert levels["20"]["costs"] == {"Mana": 104}
    assert levels["20"]["text"][0] == "Deals 224 to 336 Fire Damage"
    assert any(t.startswith("[Explosion]") for t in extra["static_text"])
    assert extra["cast_time_s"] == 1.2 and extra["crit_chance_pct"] == 7.0
    br = rows["Brutality I"]
    assert br[2] == 1 and br[7] == "Brutality"
    assert "Supported Skills deal 25% more Physical Damage" in json.loads(br[9])["static_text"]


def test_build_gems_static_costs_and_damage_multiplier():
    # Real 0.5.5.10 slices: Herald of Ice keeps its spirit cost only in skills[*].static,
    # Lightning Arrow's attack damage scales via stat_sets[*].per_level.damage_multiplier.
    rows = {r[1]: r for r in repoe.build_gems(load(R / "skill_gems_static.min.json"),
                                              load(R / "skills_static.min.json"), {}, "v")}
    hoi, la, blink = rows["Herald of Ice"], rows["Lightning Arrow"], rows["Blink"]
    assert json.loads(hoi[9])["static_costs"] == {"reservations": {"spirit": 30}}
    assert json.loads(hoi[6])["20"]["damage_multiplier_pct"] == 286          # Explosion stat set
    la_levels, la_extra = json.loads(la[6]), json.loads(la[9])
    assert la_levels["1"]["damage_multiplier_pct"] == 80 and la_levels["20"]["damage_multiplier_pct"] == 250
    assert la_levels["20"]["costs"] == {"Mana": 40} and la_extra["static_costs"] == {"attack_speed_multiplier": -10}
    blink_extra, blink_levels = json.loads(blink[9]), json.loads(blink[6])
    assert blink_extra["static_costs"] == {"costs": {"Mana": 0}, "stored_uses": 1}
    assert blink_levels["20"]["cooldown"] == 3500                            # per-level value kept
    br = {r[1]: r for r in repoe.build_gems(load(R / "skill_gems.min.json"), load(R / "skills.min.json"),
                                            load(R / "base_items.min.json"), "v")}["Brutality I"]
    assert json.loads(br[9])["static_costs"] == {"cost_multiplier": 120}    # support cost multiplier


def test_build_currency_with_augment_text():
    rows = {r[1]: r for r in repoe.build_currency(load(R / "base_items.min.json"), load(R / "augments.min.json"), "v")}
    assert rows["Chaos Orb"][2].startswith("Removes a random modifier")
    assert rows["Chaos Orb"][3] == 20
    assert "Armour: +45 to maximum Life" in rows["Body Rune"][2]
    assert rows["Omen of Sinistral Erasure"][5] == "Omen"
    assert "Gold Ring" not in rows


def test_parse_pob_unique_variants():
    u = pob_uniques.parse_unique(
        "Blackflame\nAmethyst Ring\nVariant: Pre 0.5.0\nVariant: Current\nImplicits: 1\n"
        "{tags:chaos}+(7-13)% to Chaos Resistance\n{variant:1}{tags:fire}50% increased Ignite Magnitude\n"
        "{variant:2}{tags:fire}(80-100)% increased Ignite Magnitude\n")
    assert u["base"] == "Amethyst Ring" and u["meta"]["variant"] == "Current"
    assert u["implicits"] == ["+(7-13)% to Chaos Resistance"]
    assert u["explicits"] == ["(80-100)% increased Ignite Magnitude"]
    u = pob_uniques.parse_unique("X\nIron Ring\nLeague: Y\nRequires Level 42\nImplicits: 0\nfoo\n")
    assert u["meta"] == {"league": "Y", "requires_level": 42} and u["explicits"] == ["foo"]


# Real PoB-PoE2 0.23.1 texts (Uniques/body, belt, staff, shield), trimmed to a few variants.
MORIOR = """Morior Invictus
Grand Regalia
Has Alt Variant: true
Has Alt Variant Two: true
Source: Drops from unique{Arbiter of Ash} in normal{The Burning Monolith}
Selected Variant: 6
Selected Alt Variant: 2
Selected Alt Variant Two: 3
Variant: Spirit (Pre 0.4.0)
Variant: Spirit
Variant: Life
Variant: Mana
Variant: Pre 0.4.0
Variant: Current
Sockets: S S S S
{variant:5}(200-300)% increased Armour, Evasion and Energy Shield
{variant:6}(300-400)% increased Armour, Evasion and Energy Shield
{variant:3}+(45-60) to maximum Life per Socket filled
{variant:4}+(50-60) to maximum Mana per Socket filled
{variant:1}+(6-10) to Spirit per Socket filled
{variant:2}+(10-14) to Spirit per Socket filled
"""
MAGEBLOOD = """Mageblood
Utility Belt
Has Alt Variant: true
Selected Variant: 1
Selected Alt Variant: 2
Allow Duplicate Variants: true
Variant: Legacy of Amethyst
Variant: Legacy of Basalt
Variant: Legacy of Bismuth
League: Runes of Aldur
{variant:1}Legacy of Amethyst
{variant:2}Legacy of Basalt
{variant:3}Legacy of Bismuth
Implicits: 1
Has (1-3) Charm Slot
20% of Flask Recovery applied Instantly
"""


def test_parse_pob_unique_alt_variants():
    u = pob_uniques.parse_unique(MORIOR)
    assert u["base"] == "Grand Regalia"
    assert u["explicits"] == ["(300-400)% increased Armour, Evasion and Energy Shield",
                              "+(45-60) to maximum Life per Socket filled",
                              "+(10-14) to Spirit per Socket filled"]         # main + both alt picks
    assert not any(x.startswith(("Variant", "Selected")) for x in u["explicits"])
    assert u["meta"]["alt_variants"] == ["Spirit", "Life"]
    assert u["meta"]["alt_variant_mods"] == ["+(50-60) to maximum Mana per Socket filled"]   # no Pre-x.y
    m = pob_uniques.parse_unique(MAGEBLOOD)
    assert m["implicits"] == ["Has (1-3) Charm Slot"]
    assert m["explicits"] == ["Legacy of Amethyst", "Legacy of Basalt", "20% of Flask Recovery applied Instantly"]
    assert m["meta"]["alt_variant_mods"] == ["Legacy of Bismuth"] and m["meta"]["league"] == "Runes of Aldur"


def test_parse_pob_unique_base_after_variants_or_per_variant():
    p = pob_uniques.parse_unique(
        "Pillar of the Caged God\nVariant: Pre 0.2.0\nVariant: Current\nLong Quarterstaff\nImplicits: 1\n"
        "16% increased Melee Strike Range with this weapon\n"
        "{variant:1}2% increased Attack Speed per 10 Dexterity\n{variant:2}1% increased Attack Speed per 10 Dexterity\n")
    assert p["base"] == "Long Quarterstaff" and p["meta"]["variant"] == "Current"
    assert p["explicits"] == ["1% increased Attack Speed per 10 Dexterity"]
    s = pob_uniques.parse_unique(
        "The Surrender\n{variant:1}Stone Tower Shield\n{variant:2}Vaal Tower Shield\nVariant: Pre 0.4.0\n"
        "Variant: Current\nImplicits: 1\nGrants Skill: Raise Shield\n(40-60)% increased Block chance\n")
    assert s["base"] == "Vaal Tower Shield" and s["explicits"] == ["(40-60)% increased Block chance"]
    c = pob_uniques.parse_unique(
        "Controlled Metamorphosis\nDiamond\nHas Alt Variant: true\nSelected Variant: 2\nSelected Alt Variant: 4\n"
        "Variant: Pre 0.4.0\nVariant: Current\nVariant: Small Ring\nVariant: Medium Ring\nLimited to: 1\n"
        "Radius: Variable\n{variant:3}Only affects Passives in Small Ring\n"
        "{variant:4}Only affects Passives in Medium Ring\n-(20-5)% to all Elemental Resistances\n")
    assert c["explicits"] == ["Only affects Passives in Medium Ring", "-(20-5)% to all Elemental Resistances"]
    assert c["meta"]["limited_to"] == "1" and c["meta"]["radius"] == "Variable"


def test_build_uniques_merges_pob_and_repoe():
    rows = {r[1]: r for r in pob_uniques.build_uniques(
        [load(FX / "pob-data" / "Uniques" / "ring.min.json")], load(R / "uniques.min.json"),
        load(R / "base_items.min.json"), "v", "0.23.1")}
    a = rows["Andvarius"]
    assert a[2] == "Gold Ring" and a[3] == "Ring"
    assert json.loads(a[6]) == ["(6-15)% increased Rarity of Items found"]
    assert "+10 to Dexterity" in json.loads(a[4])
    assert json.loads(rows["Tabula Rasa"][4]) == []          # in RePoE, no PoB text


def test_build_passives():
    rows = {r[0]: r for r in tree.build_passives(load(FX / "tree" / "data.json"), "0.5.5@x")}
    aof = rows[18684]
    assert aof[1] == "Avatar of Fire" and aof[2] == "keystone"
    assert json.loads(aof[4]) == ["75% of Damage Converted to Fire Damage", "Deal no Non-Fire Damage"]
    assert json.loads(aof[8]) == [27296]
    hof = rows[22541]
    assert hof[2] == "notable" and hof[3] == "Smith of Kitava"
    assert json.loads(hof[10])["granted_skill"] == "Fire Spell on Hit"
    assert rows[47175][2] == "class_start" and rows[55190][2] == "jewel_socket"
    assert rows[55190][1] == "Jewel Socket"
    assert len(rows) == 6                                       # "root" pseudo node skipped


def test_build_passives_skill_overrides():
    # Real 0.5.5 export slice: Abyssal Lich (Witch3b) swaps Lich (Witch3) nodes, Huntress swaps a
    # class-start node, "Strength" is an override with no fixed node.
    rows = {r[0]: r for r in tree.build_passives(load(FX / "tree" / "overrides.json"), "0.5.5@x")}
    rtf = rows[390]
    assert rtf[1] == "Rupture the Flesh" and rtf[2] == "notable" and rtf[3] == "Abyssal Lich"
    assert (rtf[5], rtf[6]) == (4429.43, -18384.9)                 # the replaced node's position
    assert json.loads(rtf[8]) == [62797]
    ex = json.loads(rtf[10])
    assert ex["override"] is True and ex["replaces"] == 23352 and ex["replaces_name"] == "Rupture the Soul"
    small = rows[11965]
    assert small[2] == "ascendancy" and small[3] == "Abyssal Lich"   # small ascendancy node
    assert rows[23352][3] == "Lich" and "also_ascendancy" not in json.loads(rows[23352][10])
    assert json.loads(rows[58932][10])["also_ascendancy"] == ["Abyssal Lich"]   # kept by Abyssal Lich
    hunt = rows[39263]
    assert hunt[3] is None and json.loads(hunt[10])["applies_to"] == "Huntress"
    strength = rows[26297]
    assert strength[5] is None and json.loads(strength[10])["override_id"] == "generic_attribute_strength"
    assert len(rows) == 4 + 4


def test_parse_atom_latest():
    xml = ('<feed><title>x</title><entry><id>tag:github.com,2008:Grit::Commit/'
           'bd87e6512c92b868542eddfb1ba4ea8b6dc2da36</id><title>\n 0.5.5\n</title>'
           '<updated>2026-09-04T17:12:04Z</updated></entry><entry><id>Commit/' + "a" * 40 + '</id></entry></feed>')
    c = fetch.parse_atom_latest(xml)
    assert c.sha.startswith("bd87e65") and c.title == "0.5.5" and c.version == "0.5.5@bd87e65"
