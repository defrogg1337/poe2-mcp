# game.db contract (shared by ingest, craft, gamedata tools, advisor)

Owner of the schema: **data ingest** (`src/poe2mcp/data/`). Consumers read only these tables/columns.
Adding columns is fine; renaming/removing requires an orchestrator decision.

All JSON columns hold JSON text. `game_version` = version string of the source snapshot
(e.g. "0.5.5.10"); the "active" version is in `meta`.

```sql
meta(key TEXT PRIMARY KEY, value TEXT)
  -- keys: active_version, repoe_version, tree_version, pob_data_version, ingested_at (ISO),
  --       sources_json (per-source version/url/fetched_at)
  -- pob_data_version = the PoB-data version whose unique texts are in `uniques`. A failed
  --   PoB-data download never wipes the texts: the ingest re-uses the previous snapshot (or
  --   keeps the table) and does not record the new version, so the next run retries.

mods(
  id TEXT PRIMARY KEY,            -- RePoE mod id, e.g. "Strength3"
  name TEXT,                      -- affix name ("of the Brute"), may be empty
  domain TEXT,                    -- item, crafted, misc, abyss_jewel, flask, desecrated, ... (RePoE domain)
  generation_type TEXT,           -- prefix | suffix | unique | corrupted | essence | ... (RePoE).
                                  --   Desecrated (abyss) mods are domain 'desecrated' with type
                                  --   prefix/suffix; repo.mods_for_base's pseudo type "desecrated"
                                  --   selects mods_by_base.pool = 'desecrated'
  required_level INTEGER,         -- mod level (ilvl requirement)
  groups_json TEXT,               -- ["Strength"]  (mod groups: same group cannot coexist)
  family_json TEXT,               -- families if present in source, else [] (RePoE poe2: always [])
  implicit_tags_json TEXT,        -- tags the mod adds (for catalysts/homogenising)
  spawn_weights_json TEXT,        -- [{"tag":"ring","weight":1}, ...] as in RePoE: in PoE2 these are
                                  --   0/1 presence flags (first matching tag decides), NOT weights
  stats_json TEXT,                -- [{"id":"additional_strength","min":8,"max":12}, ...]
  text TEXT,                      -- human-readable rendered text ("+(8-12) to Strength")
  is_essence_only INTEGER,        -- 1 if only obtainable via essence/alloy/special source
  tier INTEGER,                   -- derived ABSOLUTE ladder position: 1 = highest level within
                                  --   (domain, generation_type, RePoE mod type) over all bases;
                                  --   NULL if not spawnable. The per-base tier is mods_by_base.tier
  game_version TEXT,
  type TEXT,                      -- RePoE mod "type" (one tier ladder)       [additive]
  adds_tags_json TEXT             -- tags the mod adds                       [additive]
)

base_items(
  id TEXT PRIMARY KEY,            -- metadata path "Metadata/Items/Rings/Ring1"
  name TEXT,                      -- "Gold Ring"
  item_class TEXT,                -- "Ring", "Body Armour", ...
  tags_json TEXT,                 -- ["ring","default"]
  implicits_json TEXT,            -- [mod ids]
  drop_level INTEGER,
  properties_json TEXT,           -- armour/evasion/es/damage/aps/crit/etc
  requirements_json TEXT,
  game_version TEXT,
  release_state TEXT,             -- released | unreleased | legacy       [additive]
  domain TEXT                     -- RePoE base domain                      [additive]
)

mods_by_base(base_id TEXT, mod_id TEXT, PRIMARY KEY(base_id, mod_id),
  tier INTEGER,                   -- 1 = best (highest level) of its ladder ON THIS BASE  [additive]
  pool TEXT,                      -- normal (RePoE mods_by_base) | desecrated (from spawn tags) [additive]
  mod_group TEXT)                 -- ladder key the tier was computed in               [additive]
  -- which explicit mods can roll on which base (from RePoE mods_by_base or computed from tags)

mod_weights_estimated(
  mod_id TEXT, base_tag TEXT, weight REAL,
  source TEXT,                    -- "poe2db" | "craftofexile" | ...
  sampled_patch TEXT,             -- game version game.db held when the source page was FETCHED
                                  --   (pages staged before that was tracked: the patch live on the
                                  --   fetch date). A re-ingest re-matches every source to the new
                                  --   mod ids but keeps this label, so 0.5 samples stay "0.5..."
  confidence TEXT, fetched_at TEXT,
  PRIMARY KEY(mod_id, base_tag, source)
)  -- weights are NOT in game files for PoE2; always estimates. A source whose weights for a base
   -- are all one value (Craft of Exile jewels: 100) is not published: consumers fall back to
   -- equal weights and say "uniform". Staging tables mod_weights_raw / weights_pages are internal.

gems(
  id TEXT PRIMARY KEY, name TEXT, is_support INTEGER, tags_json TEXT,
  description TEXT, requirements_json TEXT,
  levels_json TEXT,               -- {"<level>": {costs?{Mana:n}, reservations?{spirit:n}, cooldown? (ms),
                                  --   stored_uses?, cost_multiplier? (%), attack_speed_multiplier?,
                                  --   damage_multiplier_pct? (attack damage / effectiveness, %: a number,
                                  --   or {stat set label: n} when several stat sets have one), text?[]}}
                                  --   Only values that vary by level; see extra_json.static_costs
  support_category TEXT,          -- support "family" that cannot be duplicated on one skill, if known
  game_version TEXT,
  extra_json TEXT                 -- [additive] gem_type, color, types, static_text, quality_text,
                                  --   crit_chance_pct, cast_time_s, support{allowed/excluded_types},
                                  --   static_costs{reservations, costs, cooldown, stored_uses,
                                  --   cost_multiplier, ...} = level-independent values (Herald of Ice:
                                  --   {reservations:{spirit:30}}), overridden by a level's own value,
                                  --   damage_multiplier_pct (level-independent), recommended_supports
)

uniques(id TEXT PRIMARY KEY, name TEXT, base_name TEXT, item_class TEXT, mods_text_json TEXT, game_version TEXT,
  implicits_json TEXT,            -- [additive] implicit lines (also first in mods_text_json)
  meta_json TEXT)                 -- [additive] league, source, requires_level, variant, limited_to, radius,
                                  --   text_source; alt-variant uniques (Morior Invictus, Mageblood...):
                                  --   alt_variants = PoB's default picks (their mods ARE in mods_text_json),
                                  --   alt_variant_mods = the other current choices the item can roll

passive_nodes(
  id INTEGER PRIMARY KEY, name TEXT, kind TEXT,   -- normal|notable|keystone|mastery|jewel_socket|ascendancy|class_start
                                  --   'ascendancy' = a small ascendancy node; ascendancy notables are
                                  --   kind 'notable' with `ascendancy` set
  ascendancy TEXT, stats_json TEXT, x REAL, y REAL, group_id INTEGER,
  out_json TEXT,                  -- adjacent node ids
  game_version TEXT,
  extra_json TEXT                 -- [additive] granted attributes/skill, flavour, recipe, class_start;
                                  --   alternate nodes (tree skillOverrides): override=true, replaces
                                  --   (node id), replaces_name, applies_to (class or ascendancy name);
                                  --   their id is the override skill id, x/y/out are the replaced node's
                                  --   (NULL/[] for overrides without a fixed node, e.g. attribute choices).
                                  --   Abyssal Lich = its 13 override rows + the Lich nodes it keeps,
                                  --   which list it in also_ascendancy
)

stat_translations(stat_id TEXT PRIMARY KEY, text_json TEXT)

currency_items(id TEXT PRIMARY KEY, name TEXT, description TEXT, stack_size INTEGER, game_version TEXT,
  item_class TEXT)                -- [additive]
  -- currency, omens, essences, runes, soul cores, bones, catalysts, emotions (from base_items by class)
```

FTS: `game_fts(kind, ref_id, name, text)` — FTS5 over names/text of mods, bases, gems, uniques,
passives, currency for fuzzy lookup.

Python API (implemented by ingest owner in `src/poe2mcp/data/repo.py`):
```python
class GameRepo:
    def __init__(self, path=config.GAME_DB): ...
    def meta(self) -> dict[str, str]
    def mods_for_base(self, base_name_or_id: str, generation_types=("prefix","suffix")) -> list[dict]
    def mod(self, mod_id: str) -> dict | None
    def base(self, name_or_id: str) -> dict | None
    def gem(self, name: str) -> dict | None
    def search(self, query: str, kind: str | None = None, limit: int = 10) -> list[dict]
    def estimated_weights(self, mod_id: str) -> list[dict]
    def passive(self, id_or_name) -> dict | None
    def weights_status(self) -> dict   # {published, by_source{src:{patch:n}}, stale, stale_patches}

# readiness hints (module functions): a str remedy for the agent, or None when fine
def empty_db_hint(repo: GameRepo | None = None) -> str | None   # game.db has no mods -> data_refresh
def weights_hint(repo: GameRepo | None = None) -> str | None    # no / stale estimated weights
```
Every returned dict is a plain dict with JSON columns already decoded. Craft and other tools
that look up bases/mods should return `empty_db_hint()` instead of "unknown base" on an empty DB.
