# Third-party notice

poe2mcp's own code is MIT-licensed (see [LICENSE](LICENSE)). It works with game data and
community sources that belong to others and keep their own terms. Most of them are **fetched at
runtime onto your machine and are not part of this repository**.

**poe2mcp is not affiliated with or endorsed by Grinding Gear Games.** Path of Exile and Path of
Exile 2 are trademarks of Grinding Gear Games.

| Source | What is used | Terms | In this repo? |
|---|---|---|---|
| Grinding Gear Games | Game data, passive tree export (`grindinggear/poe2-skilltree-export`), official patch notes (pathofexile.com, pathofexile2.com), trade site and currency exchange, character endpoints | © Grinding Gear Games. Used for personal, low-volume, on-request use; trade is never polled | No (fetched at runtime). Curated notes in `data/content/` summarise and cite patch notes |
| [RePoE (repoe-fork)](https://github.com/repoe-fork) | PoE2 game data export (mods, bases, gems, uniques, stat translations, monster stats) | The data belongs to Grinding Gear Games | No (fetched at runtime) |
| [Path of Building Community — PoE2](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2) | Build calculation engine, run unmodified in a local LuaJIT worker | MIT | No: the official release is downloaded at runtime into `.poe2mcp/vendor/`, not vendored |
| [Exiled-Exchange-2](https://github.com/Kvan7/Exiled-Exchange-2) | Item-text section model, advanced-mod header grammar and stat-matching approach, ported to Python in `src/poe2mcp/items/parser.py` and `src/poe2mcp/trade/stats.py` | MIT | Ported logic (attributed in the source files) |
| [poe2db.tw](https://poe2db.tw) | Estimated mod weights, boss life values and data gaps | CC BY-NC-SA 3.0 (attribution, non-commercial, share-alike) | Fetched at runtime; curated entries that cite poe2db carry its URL and stay under CC BY-NC-SA 3.0 |
| [poe2wiki.net](https://www.poe2wiki.net) | Mechanics pages for the knowledge base | CC BY-NC-SA 3.0 | Fetched at runtime by `poe2mcp.kb bootstrap` into `data/raw/wiki/` (gitignored); curated entries that cite the wiki carry its URL and stay under CC BY-NC-SA 3.0 |
| [Craft of Exile](https://www.craftofexile.com) | Mod weight estimates (trade-derived, one data file per patch) | Personal use; weights are estimates, not game data | No (fetched at runtime) |
| [poe.ninja](https://poe.ninja) | Economy API (currency and item prices, history) | Public economy endpoints only; builds/character endpoints are not used | No (fetched at runtime, cached) |

Not fetched by poe2mcp: Mobalytics, Maxroll guides and poe.ninja builds (their terms or
robots.txt forbid automated access) and Reddit (blocks automated clients). Guide content reaches
the server only as text, a PoB code or a saved page that the player or the player's assistant
provides.

Python dependencies (installed by `uv sync`, not vendored) keep their own licences; see
`pyproject.toml` and `uv.lock`.

Because some runtime data is under CC BY-NC-SA 3.0 (non-commercial), a database built by this tool
from those sources is for personal, non-commercial use.
