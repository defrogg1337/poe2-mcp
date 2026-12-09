# Third-party material in test fixtures

The files below are excerpts of third-party pages and API responses, kept **only as test inputs**
for the parsers that read them (the project does not ship or serve them). Everything not listed
here was written for the tests (synthetic) or is derived from game data.

Path of Exile 2 names, item/skill/passive texts and numbers are game data © Grinding Gear Games.

| Fixture | Source | Licence / owner | Notes |
|---|---|---|---|
| `weights/Rings.html`, `weights/Gloves_str_dex.html`, `weights/Ruby.html`, `weights/Modifiers.html` | https://poe2db.tw/us/Rings, https://poe2db.tw/us/Gloves_str_dex, https://poe2db.tw/us/Ruby, https://poe2db.tw/us/Modifiers (fetched 2026-12-08) | poe2db.tw, CC BY-NC-SA 3.0 | Trimmed to the `new ModsView({...})` data (`baseitem`, `gen`, `opt`, `normal`) and the `#ModifiersCalc` links the parser reads. |
| `bosses/raw_subset.json` → `poe2db`, `area`, `poe2db_monster` | https://poe2db.tw/us/The_Arbiter_of_Ash, …/Xesht,_We_That_Are_One, …/The_King_in_the_Mists, …/Phya,_Sentinel_of_the_Cradle, …/The_Burning_Monolith, …/Twisted_Domain, …/Crux_of_Nothingness, …/The_Matriarch_Halls, …/Monster (fetched 2026-12-08) | poe2db.tw, CC BY-NC-SA 3.0 | Scripts, styles, images and hover attributes removed. Still ~1 MB: the monster parser walks whole variety tabs. |
| `bosses/raw_subset.json` → `wiki` | https://www.poe2wiki.net/wiki/The_Arbiter_of_Ash, …/Xesht,_We_That_Are_One, …/The_King_in_the_Mists | poe2wiki.net, CC BY-NC-SA 3.0 | Wikitext of three pages. |
| `bosses/raw_subset.json` → `repoe_monster_stats`, `repoe_index` | https://repoe-fork.github.io/poe2/default_monster_stats.min.json, https://repoe-fork.github.io/poe2/ | RePoE (data extracted from the game files; data © Grinding Gear Games) | |
| `data/repoe/*.min.json`, `data/repoe/stat_translations/*` | https://repoe-fork.github.io/poe2/ | RePoE; data © Grinding Gear Games | Small slices of the upstream files. |
| `data/pob-data/Uniques/ring.min.json` | https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2 (`src/Data`) | MIT (Path of Building Community); data © Grinding Gear Games | Slice. |
| `data/tree/data.json` | GGG passive skill tree export | © Grinding Gear Games | Slice. |
| `advisor/mapsim_gamedata.json` | game.db (RePoE 0.5.5.10) + RePoE `default_monster_stats` | RePoE; data © Grinding Gear Games | Derived subset. |
| `kb/forum_2211.html`, `kb/forum_2212.html`, `kb/thread_4006357.html`, `kb/thread_4012719.html`, `kb/thread_4023062_pointer.html` | https://www.pathofexile.com/forum/view-forum/2211, …/view-forum/2212, https://www.pathofexile.com/forum/view-thread/4006357, …/4012719, …/4023062 | © Grinding Gear Games | Forum markup samples for the patch-note watcher. Players' account names replaced with `PlayerN`, players' reply texts removed; GGG staff posts kept. |
| `kb/poe2site_list_patch_notes.json`, `kb/poe2site_post_683.json` | https://pathofexile2.com/internal-api/community/posts?tags[]=patch-notes&sort=new, https://pathofexile2.com/internal-api/community/posts/683 | © Grinding Gear Games | API response samples. |
| `kb/raw/patchnotes/0.5.5.md` | https://www.pathofexile.com/forum/view-thread/4000864 | © Grinding Gear Games | A few lines of the 0.5.5 notes. (`kb/raw/patchnotes/1.0.0.md` is a synthetic "mirror".) |
| `kb/raw/wiki/Damage_conversion.wikitext` | https://www.poe2wiki.net/wiki/Damage_conversion | poe2wiki.net, CC BY-NC-SA 3.0 | Excerpt. |
| `trade/data_stats.json`, `trade/data_items.json`, `trade/data_static.json`, `trade/data_filters.json`, `trade/data_leagues.json` | https://www.pathofexile.com/api/trade2/data/stats (…/items, …/static, …/filters, …/leagues), saved 2026-12-08 | © Grinding Gear Games | `data_stats.json` (~850 KB) is kept whole: the stat matcher is tested against the complete stat list. |
| `trade/live_*.json`, `trade/search_standard.json`, `trade/fetch_*.json`, `trade/exchange_standard.json`, `trade/stat_translations_sample.json` | pathofexile.com trade2 search/fetch/exchange responses | © Grinding Gear Games | Seller account and character names replaced with placeholders (`Seller#1001`, `SellerChar1`). |
| `prices/cx_*.json` | https://web.poecdn.com/api/currency-exchange/poe2/{hour} | © Grinding Gear Games | Hourly currency-exchange snapshots. |
| `prices/ninja_*.json` | https://poe.ninja/poe2/api (currency, runes, ritual, details, index state, leagues) | poe.ninja | Response samples. |
| `items/ee2_*.txt` | https://github.com/Kvan7/Exiled-Exchange-2 (`renderer/specs/Parser/items.ts`) | MIT; item texts © Grinding Gear Games | Verbatim test item texts. |
| `items/pob_*.txt` | https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2 (`spec/System/TestItemParse_spec.lua`) | MIT; item texts © Grinding Gear Games | Verbatim test item texts. |
| `pob/*.code.txt` | Path of Building (PoE2) export codes of sample characters | game data © Grinding Gear Games | No notes, author or account data inside. |

Synthetic (written for the tests): `guides/example_ice_shot_deadeye.html` / `.txt` (shaped like a
saved mobalytics.gg build page, invented text, author "Example Author"),
`guides/maxroll_style_copied.txt`, `account/*.json`, `kb/raw/reddit/*.json`,
`kb/raw/patchnotes/1.0.0.md`, `kb/content_*`, `advisor/content`, `advisor/scenario`, `craft/*.yaml`,
`items/synth_*.txt`. `guides/catalog.json` lists game-data names taken from game.db.
