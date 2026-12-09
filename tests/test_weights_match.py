"""Matching poe2db rows to RePoE mod ids and publishing into mod_weights_estimated."""

import json
from pathlib import Path

import pytest

from poe2mcp import db
from poe2mcp.data.weights import match, poe2db, store
from poe2mcp.data.weights.__main__ import main

FIX = Path(__file__).parent / "fixtures" / "weights"
SRC = poe2db.SOURCE_ID

STR_TAGS = ["ring", "amulet", "belt", "str_armour", "str_dex_armour", "str_int_armour",
            "str_dex_int_armour", "mace", "axe", "sword", "spear", "flail", "crossbow", "sceptre",
            "talisman", "default"]

# (id, name, generation_type, level, groups, spawn tags, text) — shaped like RePoE PoE2 data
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
    ("LocalAddedPhysicalDamageTwoHand9", "Flaring", "prefix", 75, ["PhysicalDamage"],
     ["bow", "two_hand_weapon", "default"], "Adds (37-55) to (63-94) [Physical|Physical] Damage"),
]

MODS_DDL = """CREATE TABLE mods(id TEXT PRIMARY KEY, name TEXT, domain TEXT, generation_type TEXT,
  required_level INTEGER, groups_json TEXT, family_json TEXT, implicit_tags_json TEXT,
  spawn_weights_json TEXT, stats_json TEXT, text TEXT, is_essence_only INTEGER, tier INTEGER,
  game_version TEXT);
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);"""


def _fill_game_db(conn):
    conn.executescript(MODS_DDL)
    conn.executemany(
        "INSERT INTO mods(id, name, domain, generation_type, required_level, groups_json, spawn_weights_json,"
        " text, game_version) VALUES(?,?,'item',?,?,?,?,?,'0.5.5')",
        [(i, n, g, lvl, json.dumps(gr), json.dumps([{"tag": t, "weight": 1} for t in tags]), tx)
         for i, n, g, lvl, gr, tags, tx in MODS])
    conn.execute("INSERT INTO meta VALUES('active_version', '0.5.5')")
    conn.commit()


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "game.db")
    yield c
    c.close()


def _staged_rings(conn):
    store.ensure(conn)
    page = poe2db.parse_page((FIX / "Rings.html").read_text(encoding="utf-8"), "Rings")
    assert store.save_pages(conn, SRC, [page], "2026-12-08T00:00:00+00:00") == 203


def _raw(conn, name):
    return conn.execute("SELECT mod_id, match_method FROM mod_weights_raw WHERE name=?", (name,)).fetchone()


def test_contract_table_shape(conn):
    store.ensure(conn)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(mod_weights_estimated)")]
    assert cols == ["mod_id", "base_tag", "weight", "source", "sampled_patch", "confidence", "fetched_at"]
    pk = [r[1] for r in sorted(conn.execute("PRAGMA table_info(mod_weights_estimated)"), key=lambda r: r[5]) if r[5]]
    assert pk == ["mod_id", "base_tag", "source"]


def test_rows_stay_pending_until_mods_exist_then_match(conn):
    _staged_rings(conn)

    stats = match.rematch(conn, SRC)          # game.db not ingested yet
    assert stats["mods_indexed"] == 0 and stats["matched"] == 0
    assert stats["by_method"] == {"no_mods": 203}
    assert store.publish(conn, SRC)["published"] == 0

    _fill_game_db(conn)                       # next run: ingest has filled mods
    stats = match.rematch(conn, SRC)
    assert stats["matched"] == 3
    assert _raw(conn, "of the Brute")["mod_id"] == "Strength1"
    # same name + level + group: the spawn tag list picks the ring variant
    assert tuple(_raw(conn, "Flaring")) == ("AddedPhysicalDamage9", "name+spawn")
    assert _raw(conn, "of Talent")["mod_id"] == "CastSpeedJewellery1"
    assert _raw(conn, "of the Wrestler")["match_method"] == "unmatched"

    pub = store.publish(conn, SRC)
    assert pub == {"published": 2, "clashes": 0, "sampled_patch": "0.5.5"}   # of Talent is a placeholder
    rows = {r["mod_id"]: dict(r) for r in conn.execute("SELECT * FROM mod_weights_estimated")}
    assert rows["Strength1"]["weight"] == 1000.0 and rows["Strength1"]["base_tag"] == "Ring"
    assert rows["AddedPhysicalDamage9"]["weight"] == 400.0
    assert {r["source"] for r in rows.values()} == {"poe2db"}
    assert {r["confidence"] for r in rows.values()} == {"estimated"}


def test_lone_same_name_candidate_of_other_kind_is_rejected(conn):
    _fill_game_db(conn)
    idx = match.ModIndex(conn)
    assert idx.match("suffix", "of the Brute", 1, ["Dexterity"], [], "+(5-8) to Dexterity") == (None, "unmatched")
    assert idx.match("suffix", "Unknown name", 1, ["Strength"], STR_TAGS,
                     "+(5-8) to Strength") == ("Strength1", "text")


def test_text_normalisation():
    assert match.normalize_text("Adds (1-2) to [Physical|Physical] Damage to [Attack|Attacks]") == \
        match.normalize_text("Adds (1—2) to Physical  Damage to Attacks")
    assert match.normalize_text("b\na") == match.normalize_text("a\nb")


def test_rescrape_replaces_page_and_republish_is_idempotent(conn):
    _staged_rings(conn)
    _fill_game_db(conn)
    page = poe2db.parse_page((FIX / "Rings.html").read_text(encoding="utf-8"), "Rings")
    store.save_pages(conn, SRC, [page, poe2db.PageResult(page="Amulets", error="HTTP 503")], "t2")
    assert conn.execute("SELECT COUNT(*) FROM mod_weights_raw").fetchone()[0] == 203
    match.rematch(conn, SRC)
    assert store.publish(conn, SRC)["published"] == store.publish(conn, SRC)["published"] == 2


def test_cli_rematch_only(conn, tmp_path, capsys):
    _staged_rings(conn)
    _fill_game_db(conn)
    assert main(["--rematch-only", "--db", str(tmp_path / "game.db")]) == 0
    out = json.loads(capsys.readouterr().out)
    p2 = out["sources"]["poe2db"]
    assert p2["match"]["matched"] == 3 and p2["publish"]["published"] == 2
    assert out["sources"]["craftofexile"]["match"]["rows"] == 0   # nothing staged for it yet
