"""Craft of Exile data: parsing (trimmed real file, 2026-12-08), tier matching, refresh_all."""

import json
from pathlib import Path

import pytest

from poe2mcp import db
from poe2mcp.data.weights import craftofexile, match, poe2db, store
from poe2mcp.data.weights.refresh import refresh_all

FIX = Path(__file__).parent / "fixtures" / "weights"
COE = craftofexile.SOURCE_ID

STR_TAGS = ["ring", "amulet", "belt", "str_armour", "str_dex_armour", "str_int_armour",
            "str_dex_int_armour", "mace", "axe", "sword", "spear", "flail", "crossbow", "sceptre",
            "talisman", "default"]

# (id, name, generation_type, level, groups, spawn tags (weight 1; "default" 0), text)
MODS = [
    ("Strength1", "of the Brute", "suffix", 1, ["Strength"], STR_TAGS, "+(5-8) to [Strength|Strength]"),
    ("CastSpeedJewellery1", "of Talent", "suffix", 1, ["IncreasedCastSpeed"], ["ring", "amulet", "default"],
     "(9-12)% increased Cast Speed"),
    ("IncreasedCastSpeed1", "of Talent", "suffix", 1, ["IncreasedCastSpeed"], ["focus", "wand", "default"],
     "(9-12)% increased Cast Speed"),
    ("AddedPhysicalDamage9", "Flaring", "prefix", 75, ["PhysicalDamage"], ["ring", "gloves", "quiver", "default"],
     "Adds (12-19) to (22-32) [Physical|Physical] Damage to [Attack|Attacks]"),
    ("LocalAddedPhysicalDamage9", "Flaring", "prefix", 75, ["PhysicalDamage"], ["bow", "one_hand_weapon", "default"],
     "Adds (26-39) to (44-66) [Physical|Physical] Damage"),
]
BASES = [  # (id, name, item_class, tags)
    ("Rings/Ring1", "Iron Ring", "Ring", ["ring", "default"]),
    ("Gloves/GlovesStrDex1", "Riveted Mitts", "Gloves", ["str_dex_armour", "gloves", "armour", "default"]),
    ("Gloves/GlovesStr1", "Stocky Mitts", "Gloves", ["str_armour", "gloves", "armour", "default"]),
    ("Wands/Wand1", "Attuned Wand", "Wand", ["wand", "onehand", "default"]),
    ("Wands/Wand2", "Volatile Wand", "Wand", ["no_cold_spell_mods", "fire_implicit_skill", "wand", "onehand",
                                               "default"]),
    ("Jewels/JewelStr", "Ruby", "Jewel", ["strjewel", "jewel", "default"]),
]


def _game_db(conn):
    conn.executescript("""
      CREATE TABLE mods(id TEXT PRIMARY KEY, name TEXT, generation_type TEXT, required_level INTEGER,
        groups_json TEXT, spawn_weights_json TEXT, text TEXT);
      CREATE TABLE base_items(id TEXT PRIMARY KEY, name TEXT, item_class TEXT, tags_json TEXT);
      CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
      INSERT INTO meta VALUES('active_version', '0.5.5');""")
    conn.executemany("INSERT INTO mods VALUES(?,?,?,?,?,?,?)", [
        (i, n, g, lvl, json.dumps(gr), json.dumps([{"tag": t, "weight": 0 if t == "default" else 1} for t in tags]), tx)
        for i, n, g, lvl, gr, tags, tx in MODS])
    conn.executemany("INSERT INTO base_items VALUES(?,?,?,?)",
                     [(i, n, c, json.dumps(t)) for i, n, c, t in BASES])
    conn.commit()


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "game.db")
    yield c
    c.close()


@pytest.fixture(scope="module")
def parsed():
    return craftofexile.parse(craftofexile.decode((FIX / "poec_data_trimmed.json").read_text(encoding="utf-8")))


def _rows(pages, page, group):
    p = next(p for p in pages if p.page == page)
    return [r for r in p.rows if group in r.families]


def test_parse_maps_bases_and_skips_untracked(parsed):
    pages, unmapped = parsed
    assert {p.page: p.base_tag for p in pages} == {
        "Ring": "Ring", "Gloves (STR/DEX)": "Gloves:str_dex_armour", "Wand": "Wand",
        "Fire Wand": "Wand:fire_implicit_skill", "Ruby": "Jewel:Ruby"}
    assert unmapped == ["Breach Precursor Tablet"]
    # corrupted modifiers are in the file but only regular prefixes/suffixes are taken
    assert {r.generation_type for p in pages for r in p.rows} == {"prefix", "suffix"}

    ring_str = _rows(pages, "Ring", "Strength")
    assert [(r.level, r.weight) for r in ring_str[:2]] == [(1, 1000.0), (11, 1000.0)]
    assert ring_str[0].values == [[5, 8]]
    assert _rows(pages, "Gloves (STR/DEX)", "Strength")[0].weight == 500.0
    # ring cast speed: poe2db has only a placeholder, Craft of Exile has a weight
    assert _rows(pages, "Ring", "IncreasedCastSpeed")[0].weight == 1000.0


def test_placeholder_weights():
    assert craftofexile._weight("1") == (None, "placeholder")
    assert craftofexile._weight("0") == (None, "placeholder")
    assert craftofexile._weight("250") == (250.0, "sampled")


def test_decode_rejects_other_layouts():
    with pytest.raises(ValueError):
        craftofexile.decode('poecd={"bases": {}}')


def test_base_tags_for(conn):
    _game_db(conn)
    assert match.base_tags_for(conn, "Ring") == {"ring", "default"}
    assert "str_dex_armour" in match.base_tags_for(conn, "Gloves:str_dex_armour")
    assert match.base_tags_for(conn, "Wand:fire_implicit_skill") >= {"fire_implicit_skill", "wand"}
    assert match.base_tags_for(conn, "Wand") == {"wand", "onehand", "default"}
    assert match.base_tags_for(conn, "Jewel:Ruby") >= {"strjewel"}
    assert match.base_tags_for(conn, "Nope") == frozenset()


def test_tier_matching_uses_spawn_tags_and_values(conn, parsed):
    _game_db(conn)
    store.ensure(conn)
    pages, _ = parsed
    store.save_pages(conn, COE, pages, "2026-12-08T00:00:00+00:00", replace_source=True)
    stats = match.rematch(conn, COE)
    got = {(r["page"], r["level"], json.loads(r["families_json"])[0]): (r["mod_id"], r["match_method"])
           for r in conn.execute("SELECT * FROM mod_weights_raw WHERE mod_id IS NOT NULL")}
    assert got[("Ring", 1, "IncreasedCastSpeed")] == ("CastSpeedJewellery1", "group+level+spawn+values")
    assert got[("Wand", 1, "IncreasedCastSpeed")][0] == "IncreasedCastSpeed1"
    assert got[("Gloves (STR/DEX)", 1, "Strength")][0] == "Strength1"
    assert got[("Ring", 75, "PhysicalDamage")][0] == "AddedPhysicalDamage9"
    assert stats["matched"] == len(got)

    pub = store.publish(conn, COE)
    assert pub["clashes"] == 0 and pub["published"] == len(got)
    w = dict(conn.execute("SELECT base_tag || '|' || mod_id, weight FROM mod_weights_estimated").fetchall())
    assert w["Ring|CastSpeedJewellery1"] == 1000.0 and w["Gloves:str_dex_armour|Strength1"] == 500.0


def test_same_values_resolved_by_template_words(conn):
    # real case: amulet "+1 to Level of all Melee/Minion/Projectile Skills" share group, level, value
    conn.executescript("""
      CREATE TABLE mods(id TEXT PRIMARY KEY, name TEXT, generation_type TEXT, required_level INTEGER,
        groups_json TEXT, spawn_weights_json TEXT, text TEXT);""")
    spawn = json.dumps([{"tag": "amulet", "weight": 1}, {"tag": "default", "weight": 0}])
    conn.executemany("INSERT INTO mods VALUES(?,?,'prefix',5,'[\"IncreaseSocketedGemLevel\"]',?,?)", [
        ("GlobalMeleeSkillGemLevel1", "Lord's", spawn, "+1 to Level of all [Melee] Skills"),
        ("GlobalMinionSpellSkillGemLevel1", "Lord's", spawn, "+1 to Level of all [Minion] Skills"),
    ])
    idx = match.ModIndex(conn)
    tags = frozenset({"amulet", "default"})
    assert idx.match_tier("prefix", ["IncreaseSocketedGemLevel"], 5, [1], tags) == (None, "ambiguous")
    assert idx.match_tier("prefix", ["IncreaseSocketedGemLevel"], 5, [1], tags,
                          "+# to Level of all Minion Skills") == \
        ("GlobalMinionSpellSkillGemLevel1", "group+level+spawn+values+words")


def test_base_tags_majority_ignores_odd_bases(conn):
    conn.executescript("CREATE TABLE base_items(id TEXT PRIMARY KEY, name TEXT, item_class TEXT, tags_json TEXT);")
    dex = '["dex_armour","dex_shield","buckler","shield","armour","default"]'
    conn.executemany("INSERT INTO base_items VALUES(?,?,'Buckler',?)", [
        ("B1", "Leather Buckler", dex), ("B2", "Wooden Buckler", dex),
        ("B3", "Hybrid Buckler", '["str_dex_armour","str_dex_shield","buckler","shield","armour","default"]')])
    assert "dex_armour" in match.base_tags_for(conn, "Buckler")


class _FakeHttp:
    def __init__(self):
        self.ttls: list = []

    async def get(self, source_id, url, **kw):
        self.ttls.append(kw.get("cache_ttl"))
        name = url.rsplit("/", 1)[-1]
        path = FIX / ("poec_data_trimmed.json" if source_id == COE else f"{name}.html")

        class R:
            text = path.read_text(encoding="utf-8")
            from_cache = kw.get("cache_ttl") == craftofexile.CACHE_TTL_S
        return R()


def test_all_equal_weights_are_not_published_as_samples(conn, parsed):
    # Craft of Exile gives every jewel mod weight 100 (real file: Ruby 50, Emerald 74, Sapphire 58
    # rows): that is no sample, so the engine must fall back to "uniform", not say "estimated".
    _game_db(conn)
    conn.execute("INSERT INTO mods VALUES('FireDamagePercentageJewel1','Flaming','prefix',1,"
                 "'[\"FireDamagePercentage\"]','[{\"tag\":\"strjewel\",\"weight\":1}]',"
                 "'(5-15)% increased [Fire|Fire] Damage')")
    store.ensure(conn)
    pages, _ = parsed
    store.save_pages(conn, COE, pages, "2026-12-08T00:00:00+00:00", replace_source=True)
    match.rematch(conn, COE)
    assert conn.execute("SELECT COUNT(*) FROM mod_weights_raw WHERE base_tag='Jewel:Ruby'"
                        " AND mod_id IS NOT NULL").fetchone()[0] >= 1
    pub = store.publish(conn, COE)
    assert pub["not_published_flat"] == {"Jewel:Ruby": 100.0}
    tags = {r[0] for r in conn.execute("SELECT DISTINCT base_tag FROM mod_weights_estimated")}
    assert "Jewel:Ruby" not in tags and "Ring" in tags                 # varied weights stay


async def test_refresh_bypasses_cache_after_patch_change_and_keeps_sampled_patch(conn, tmp_path):
    _game_db(conn)
    path = tmp_path / "game.db"
    http = _FakeHttp()
    rep = await refresh_all(path, classes=["Rings"], http=http)
    assert set(http.ttls) == {poe2db.CACHE_TTL_S}                     # same patch: cache allowed
    assert rep["sources"][COE]["pages_from_cache"] == 5 and "stale" not in rep

    conn.execute("UPDATE meta SET value='1.0.0.1' WHERE key='active_version'")   # 1.0 ingested
    conn.commit()
    again = await refresh_all(path, fetch=False)                     # what the ingest does
    assert again["sources"][COE]["publish"]["sampled_patch"] == "0.5.5"     # not "1.0.0.1"
    assert again["stale"]["sampled_patches"] == ["0.5.5"]

    http = _FakeHttp()
    rep = await refresh_all(path, classes=["Rings"], http=http)
    assert set(http.ttls) == {poe2db.REFRESH_TTL_S}                   # 7-day cache bypassed
    assert "0.5.5 to 1.0.0.1" in rep["sources"][COE]["cache"] and rep["sources"][COE]["pages_from_cache"] == 0
    assert rep["sources"][COE]["publish"]["sampled_patch"] == "1.0.0.1" and "stale" not in rep

    http = _FakeHttp()
    await refresh_all(path, classes=["Rings"], http=http)            # now staged under 1.0: cache ok
    assert set(http.ttls) == {poe2db.CACHE_TTL_S}
    http = _FakeHttp()
    await refresh_all(path, sources=(COE,), http=http, force=True)
    assert http.ttls == [poe2db.REFRESH_TTL_S]


def test_cli_force_flag_and_empty_db_exit(monkeypatch, tmp_path, capsys):
    from poe2mcp.data.weights import __main__ as cli
    seen = {}

    async def fake_refresh(db_path, **kw):
        seen.update(kw)
        return {"sources": {}}
    monkeypatch.setattr(cli, "refresh_all", fake_refresh)
    assert cli.main(["--all", "--force", "--db", str(tmp_path / "none.db")]) == 3   # no mods: say so
    assert seen["force"] is True and "poe2mcp-ingest" in capsys.readouterr().err
    cli.main(["--all", "--db", str(tmp_path / "none.db")])
    assert seen["force"] is None                                        # automatic by default


async def test_refresh_all_both_sources_and_agreement(conn, tmp_path):
    _game_db(conn)
    rep = await refresh_all(tmp_path / "game.db", classes=["Rings"], http=_FakeHttp())
    p2, coe = rep["sources"]["poe2db"], rep["sources"]["craftofexile"]
    assert p2["publish"]["published"] == 2          # Strength1, AddedPhysicalDamage9 on Ring
    assert coe["unmapped_bases"] == ["Breach Precursor Tablet"]
    assert coe["publish"]["sampled_patch"] == "0.5.5"
    agree = rep["agreement"]
    assert agree["pairs"] == 2 and agree["equal"] == 2 and agree["differ_gt_2x"] == 0
    assert agree["only_craftofexile"] >= 1           # ring cast speed etc.

    again = await refresh_all(tmp_path / "game.db", fetch=False)   # rematch only, idempotent
    assert again["agreement"] == agree


async def test_refresh_all_reports_unknown_class(tmp_path):
    with pytest.raises(ValueError):
        await refresh_all(tmp_path / "game.db", sources=(poe2db.SOURCE_ID,), classes=["Ringz"],
                          http=_FakeHttp())


@pytest.mark.network
async def test_live_craftofexile_file():
    pages, unmapped = await craftofexile.fetch()
    assert sum(p.sampled for p in pages) > 1000
    assert "Ring" in {p.page for p in pages}
