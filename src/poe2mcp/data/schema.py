"""game.db schema (docs/DATA_CONTRACT.md). Owned by the data ingest.

Columns beyond the contract are additive (allowed by the contract): they carry data the
contract did not foresee but that the tools need (mod `type`, per-base tier, gem extras...).
`mod_weights_estimated` is created here with IF NOT EXISTS and is never dropped: it is filled
by the weights workstream and must survive a re-ingest / schema bump.
"""

from __future__ import annotations

import sqlite3

from poe2mcp import db

COMPONENT = "game"
SCHEMA_VERSION = 1

# Tables the ingest owns and fully rewrites. Order matters only for readability.
OWNED_TABLES = ("meta", "mods", "base_items", "mods_by_base", "gems", "uniques", "passive_nodes",
                "stat_translations", "currency_items", "game_fts")

DDL = """
DROP TABLE IF EXISTS meta;
DROP TABLE IF EXISTS mods;
DROP TABLE IF EXISTS base_items;
DROP TABLE IF EXISTS mods_by_base;
DROP TABLE IF EXISTS gems;
DROP TABLE IF EXISTS uniques;
DROP TABLE IF EXISTS passive_nodes;
DROP TABLE IF EXISTS stat_translations;
DROP TABLE IF EXISTS currency_items;
DROP TABLE IF EXISTS game_fts;

CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE mods(
  id TEXT PRIMARY KEY,
  name TEXT,
  domain TEXT,
  generation_type TEXT,
  required_level INTEGER,
  groups_json TEXT,
  family_json TEXT,
  implicit_tags_json TEXT,
  spawn_weights_json TEXT,
  stats_json TEXT,
  text TEXT,
  is_essence_only INTEGER,
  tier INTEGER,
  game_version TEXT,
  type TEXT,                      -- RePoE mod "type": one tier ladder
  adds_tags_json TEXT
);
CREATE INDEX mods_gen ON mods(generation_type, domain);
CREATE INDEX mods_type ON mods(type);

CREATE TABLE base_items(
  id TEXT PRIMARY KEY,
  name TEXT,
  item_class TEXT,
  tags_json TEXT,
  implicits_json TEXT,
  drop_level INTEGER,
  properties_json TEXT,
  requirements_json TEXT,
  game_version TEXT,
  release_state TEXT,
  domain TEXT
);
CREATE INDEX base_items_name ON base_items(name COLLATE NOCASE);
CREATE INDEX base_items_class ON base_items(item_class);

CREATE TABLE mods_by_base(
  base_id TEXT, mod_id TEXT,
  tier INTEGER,                   -- 1 = best of its (generation_type, group) ladder on this base
  pool TEXT,                      -- normal (RePoE mods_by_base) | desecrated (from spawn tags)
  mod_group TEXT,                 -- ladder key the tier was computed in
  PRIMARY KEY(base_id, mod_id)
);
CREATE INDEX mods_by_base_mod ON mods_by_base(mod_id);

CREATE TABLE IF NOT EXISTS mod_weights_estimated(
  mod_id TEXT, base_tag TEXT, weight REAL,
  source TEXT,
  sampled_patch TEXT, confidence TEXT, fetched_at TEXT,
  PRIMARY KEY(mod_id, base_tag, source)
);

CREATE TABLE gems(
  id TEXT PRIMARY KEY, name TEXT, is_support INTEGER, tags_json TEXT,
  description TEXT, requirements_json TEXT,
  levels_json TEXT,
  support_category TEXT,
  game_version TEXT,
  extra_json TEXT                 -- gem_type, colour, skill types, quality/static text, supports
);
CREATE INDEX gems_name ON gems(name COLLATE NOCASE);

CREATE TABLE uniques(
  id TEXT PRIMARY KEY, name TEXT, base_name TEXT, item_class TEXT, mods_text_json TEXT,
  game_version TEXT,
  implicits_json TEXT,            -- the implicit lines (also included first in mods_text_json)
  meta_json TEXT                  -- league, level requirement, variant, source of the text
);
CREATE INDEX uniques_name ON uniques(name COLLATE NOCASE);

CREATE TABLE passive_nodes(
  id INTEGER PRIMARY KEY, name TEXT, kind TEXT,
  ascendancy TEXT, stats_json TEXT, x REAL, y REAL, group_id INTEGER,
  out_json TEXT,
  game_version TEXT,
  extra_json TEXT                 -- granted attributes/skill, flavour, recipe, class start
);
CREATE INDEX passive_nodes_name ON passive_nodes(name COLLATE NOCASE);

CREATE TABLE stat_translations(stat_id TEXT PRIMARY KEY, text_json TEXT);

CREATE TABLE currency_items(
  id TEXT PRIMARY KEY, name TEXT, description TEXT, stack_size INTEGER, game_version TEXT,
  item_class TEXT
);
CREATE INDEX currency_items_name ON currency_items(name COLLATE NOCASE);

CREATE VIRTUAL TABLE game_fts USING fts5(
  kind UNINDEXED, ref_id UNINDEXED, name, text,
  tokenize = 'unicode61 remove_diacritics 2', prefix = '2 3'
);
"""


def ensure(conn: sqlite3.Connection) -> None:
    db.ensure_schema(conn, COMPONENT, SCHEMA_VERSION, DDL)
