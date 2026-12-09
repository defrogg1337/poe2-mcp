# poe2mcp — Path of Exile 2 assistant MCP server

**User guide:** [docs/GUIDE.en.md](docs/GUIDE.en.md) · **Русская инструкция:** [docs/GUIDE.ru.md](docs/GUIDE.ru.md)

Local MCP server that makes an AI assistant actually useful for PoE2: real Path of Building
calculations, a crafting probability engine, live prices and smart trade search, juiced-map and
boss simulations with your build's stats, and a patch-aware knowledge base that keeps PoE1
knowledge out of the answers. Ask in English or Russian; the assistant picks the tools itself
(`context_plan`).

## What it can do
| Area | Tools | Backed by |
|---|---|---|
| Builds | `build_load` (PoB code / pobb.in / poe2db / pastebin links, or `account:<character>`; maxroll and poe.ninja forbid automated access — paste the code), `build_summary`, `build_items`, `build_tree`, `build_gaps`, `build_rank_passives`, `build_rank_supports`, `build_what_if_item`, `build_what_if_passives`, `build_set_config`, `build_equip_item`, `build_undo`, `build_export`, `build_patch_impact` (what the official 1.0 notes change for this build's gems/uniques/keystones/ascendancy), `pob_update` | Path of Building PoE2 (headless, real calc) |
| Guides | `guide_import` (the guide page's visible text read by the assistant in its browser, a PoB code, pasted text or a saved page; the server itself never fetches guide sites), `guide_compare` (missing skills, supports, uniques, keystones, notables vs your build) | the page/text the player saved |
| Farming & bosses | `map_clear` (juiced-map simulation: monster life by tier/rarity vs your hits, waystone/tablet mods or a pasted waystone, dangers, verdict), `farm_advice`, `boss_readiness` (boss life → time-to-kill, big hits vs your max hit), `progression_next` (campaign → pinnacles); `hardcore` / `ssf` modes | curated strategies/bosses + your PoB stats |
| Crafting | `craft_odds`, `craft_apply_preview`, `craft_plan`, `craft_explain`, `craft_rules_status`, `mods_for_base` — incl. essences, omens, desecration (bones, lord omens) | game data (RePoE) + estimated mod weights (poe2db, Craft of Exile) + machine rules per patch |
| Trade | `trade_find_value` (best value per divine: strict → "any N of" stat groups → open affix slot to craft the missing mod), `trade_search` (instant buyout, `count`/`weight`/`not` stat groups, open prefix/suffix), `price_check_item`, `trade_exchange_rate`, `item_parse` | trade2 API (5 searches / 10 s) |
| Prices | `price_check`, `currency_rates`, `price_history`, `league_info` | poe.ninja economy, GGG currency exchange |
| Knowledge | `mechanics_explain`, `poe1_traps`, `kb_search` (RU/EN), `patch_changes`, `kb_check_patches` | official patch notes (pathofexile.com + pathofexile2.com) > wiki > curated notes > guides |
| Game data | `game_lookup`, `gem_info`, `unique_info`, `passive_info`, `data_status`, `data_refresh` | RePoE PoE2, GGG tree export |
| Account | `account_status`, `account_characters`, `account_character` (login only via terminal, see below) | pathofexile.com (session cookie stays local) |
| Meta | `context_plan` (which tools to call for a question, with ready-to-use args), `readiness_status` (patch-day view: data, PoB, weights, notes, leagues — each with its fix), `rate_limits`, `server_status` | — |

Every fact carries `patch` and `confidence` (verified / likely / unverified). Crafting odds are
ranges, because PoE2 mod weights are not in the game files (they are community estimates).
Item text must come from an **English** game client.

## Quick start (Windows)
Requirements: [uv](https://docs.astral.sh/uv/) and git (uv installs Python itself).
```powershell
git clone <repository URL> poe2_mcp
cd poe2_mcp
uv sync
uv run poe2mcp-ingest                          # game data → .poe2mcp/db/game.db (~30 s)
uv run python -m poe2mcp.data.weights --all    # mod weight estimates (~5 min)
uv run python -m poe2mcp.kb bootstrap          # official patch notes + wiki pages
uv run python -m poe2mcp.kb reindex            # knowledge base index
```
Path of Building PoE2 is downloaded from its official GitHub release on the first build call
(~420 MB archive, ~45 MB kept). The latest release, v0.24.0, cannot be loaded yet, so a first install
falls back to the tested v0.23.1 automatically (`uv run python -m poe2mcp.pob update v0.23.1` does it
directly).

macOS/Linux: same commands; nothing is Windows-only except that the account login is stored via
`keyring` (Credential Manager / Keychain / Secret Service). Tested on Windows only.

### Connect
- **Claude Code**: copy `.mcp.json.example` to `.mcp.json` and put the absolute path of this
  folder in it, or `claude mcp add poe2 -- uv run --directory <path> poe2mcp`.
- **Claude Desktop**: add the same `mcpServers.poe2` block to `claude_desktop_config.json`
  (`%APPDATA%\Claude\` on Windows) and restart.
- **Any MCP client**: stdio command `uv run --directory <path> poe2mcp`.
- **Without MCP** (args via a JSON file — PowerShell mangles inline JSON):
  ```powershell
  uv run python -m poe2mcp.cli list -v
  uv run python -m poe2mcp.cli call context_plan "@args.json"
  ```

### Account (optional)
```powershell
uv run python -m poe2mcp.cli login
```
Asks for your POESESSID cookie with hidden input and stores it in the OS credential store.
**Never paste the cookie into a chat.** Then `build_load` with `source="account:<character>"`.
Log out with the `account_logout` tool.

## Staying current
- `readiness_status` first: it lists what is stale and the command for each item.
- `data_status` / `data_refresh`: detects new RePoE / GGG tree versions and re-ingests; weights
  re-map automatically. After a patch: `uv run python -m poe2mcp.data.weights --all`
  (the cache is bypassed automatically when the game version changes; `--force` always).
- Patch notes: checked every 6 h while the server runs (and via `kb_check_patches`), on the
  pathofexile.com forums and the pathofexile2.com patch-notes feed; official text outranks
  mirrors/wiki, and curated entries to re-verify are listed.
- PoB: `pob_update` tool or `uv run python -m poe2mcp.pob check|update`. A release whose Lua the
  bundled LuaJIT cannot load (v0.24.0 uses syntax of PoB's own LuaJIT fork) is refused and the
  working engine kept; `readiness_status` shows why.
- Boss life data: `uv run python -m poe2mcp.data.bosses refresh`.
- Crafting rules: `data/rules/craft_rules.yaml` (one document per patch). Active rules follow the
  installed game data version, so rules always match the mods they are applied to.

## Request budgets (never get IP-banned)
All network access goes through one client with per-source budgets shared by every process on
the machine (`rate_limits` shows them live). Trade search: 5 / 10 s (+ GGG's longer windows,
tightened automatically from `X-Rate-Limit-*` headers). Every 429 pauses the source; repeated
errors pause it longer; a call that would have to wait more than 30 s returns "retry in N s"
instead of hanging. Never fetched: Mobalytics, Maxroll and poe.ninja build pages (their terms or
robots.txt forbid automated access — the assistant's browser, a PoB code or a saved page is used
instead) and Reddit (blocks automated clients — export JSON from your browser into
`data/raw/reddit/` and run `kb reindex`).

## Docs
[User guide (EN)](docs/GUIDE.en.md) · [Инструкция (RU)](docs/GUIDE.ru.md) ·
[Status & limitations](docs/STATUS.md) · [Architecture](docs/ARCHITECTURE.md) ·
[Dev guide](docs/DEV_GUIDE.md) · [Data contract](docs/DATA_CONTRACT.md) ·
[Content schema](docs/CONTENT_SCHEMA.md)

## Licence
poe2mcp's code is released under the [MIT License](LICENSE). Game data, Path of Building, wiki,
poe2db, Craft of Exile and poe.ninja data keep their own terms and are mostly fetched at runtime,
not stored in this repository — see [NOTICE.md](NOTICE.md).

Not affiliated with or endorsed by Grinding Gear Games.
