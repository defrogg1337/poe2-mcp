# poe2mcp user guide

*Русская версия: [GUIDE.ru.md](GUIDE.ru.md)*

poe2mcp is a local MCP server for Path of Exile 2. You connect it to an AI assistant (Claude Code,
Claude Desktop or any other MCP client) and the assistant stops guessing: it calculates your build
in a real Path of Building, computes crafting odds from game data, searches the trade site, reads
official patch notes and keeps PoE1 knowledge out of PoE2 answers.

Everything runs on your machine. The only network traffic is to public game/community sources,
under strict request budgets (see [Request budgets](#request-budgets)).

## Contents
1. [What it can do](#what-it-can-do)
2. [Install](#install)
3. [Connect to an assistant](#connect-to-an-assistant)
4. [Account login (optional)](#account-login-optional)
5. [How to ask](#how-to-ask)
6. [Reading the answers](#reading-the-answers)
7. [Request budgets](#request-budgets)
8. [Patch day checklist](#patch-day-checklist)
9. [Troubleshooting](#troubleshooting)
10. [Limitations](#limitations)

## What it can do

- **Builds through Path of Building.** Load a PoB code, a pobb.in / poe2db / pastebin link or a
  character from your account. Get real PoB numbers (DPS, life/ES, EHP, max hit, resistances),
  find gaps for your stage, rank supports and passives by their actual PoB gain, try an item or a
  set of passives without changing the build, edit gems/config/items with undo, export a new code.
- **Passive tree.** What is allocated, which unallocated nodes are worth most per point (with the
  path), node and ascendancy lookups.
- **Crafting odds and plans.** Probability that one currency use (with omens, essences,
  desecration, catalysts) hits your target; a preview of the top outcomes; the cheapest expected
  plan to a set of mods with cost from live prices; the exact rule of any currency/omen; which mods
  can roll on a base.
- **Trade search.** Instant-buyout filter, `count`/`weight`/`not` stat groups ("any 3 of these
  5 stats"), open prefix/suffix slots, and a "best value per divine" search that relaxes your
  requirements step by step (strict match → any N of the stats → an item with an open affix where
  you craft the missing mod). Price check of a copied item from comparable listings.
- **Prices and exchange.** poe.ninja prices for currency, fragments, runes, essences, omens etc.,
  price history, and what an amount of one currency really buys of another at current rates.
- **Farming and bosses with your real stats.** What your build can farm now and what is almost
  in reach, boss readiness (time to kill from boss life, big hits vs your max hit), the next
  progression step from the campaign to pinnacle bosses. Hardcore and SSF modes.
- **Clear speed and juiced-map simulation (`map_clear`).** Monster life by tier and rarity vs your
  hits, waystone/tablet mods (game wording, Russian or shorthand) or a pasted waystone tooltip,
  Breach/Delirium/Ritual/Abyss juice, a safety block (max hit, uncapped resistances, level gap,
  recovery, monster speed/crit) and a verdict with the bands it used.
- **Guides.** Mobalytics, Maxroll and poe.ninja build guides through the assistant's own browser
  (it opens the page you asked for and passes the visible text), a PoB code, pasted text or a saved
  page. Then compare the guide with your build: missing skills, supports, uniques, keystones,
  notables.
- **Patch notes and 1.0 changes.** Official patch notes outrank the wiki and curated notes.
  `patch_changes` answers "what changed for X", `build_patch_impact` lists the patch-note lines
  that touch the gems, uniques, keystones and ascendancy your build actually uses.
- **Readiness.** `readiness_status` shows in one view whether game data, the PoB engine, mod
  weights, boss data, patch notes, leagues and crafting rules are current, each with the command
  that fixes it.
- **Account import.** List your characters and load one into PoB as a build.

## Install

### Windows
Requirements: [uv](https://docs.astral.sh/uv/) and git. uv installs the right Python by itself.

```powershell
git clone <repository URL> poe2_mcp
cd poe2_mcp
uv sync
```

First data load (once, then after patches):
```powershell
uv run poe2mcp-ingest                          # game data from RePoE + GGG tree export (~30 s)
uv run python -m poe2mcp.data.weights --all    # crafting mod weight estimates (~5 min)
uv run python -m poe2mcp.kb bootstrap          # official patch notes + wiki pages for the knowledge base
uv run python -m poe2mcp.kb reindex            # rebuild the knowledge-base index
```

Path of Building PoE2 is not part of the repository. It is downloaded from the official GitHub
release on the first build call (archive ~420 MB, ~45 MB kept on disk; textures and fonts are
skipped). The newest release, v0.24.0, cannot be loaded yet (see [Limitations](#limitations)), so a
first install falls back to the tested v0.23.1 on its own (both archives get downloaded). To install
it directly:
```powershell
uv run python -m poe2mcp.pob update v0.23.1
```

Runtime state (databases, PoB checkout, caches) lives in `.poe2mcp/` inside the project folder.
Set the `POE2MCP_HOME` environment variable to keep it elsewhere.

### macOS / Linux
Nothing in the code is Windows-only, but it has only been tested on Windows. The commands are the
same (use your shell's syntax). The one difference is where the account session is stored: the
server uses `keyring`, which means Windows Credential Manager on Windows, Keychain on macOS and the
Secret Service (GNOME Keyring, KWallet) on Linux. A headless Linux box without a keyring daemon
cannot store the login; everything else works without it.

## Connect to an assistant

The server speaks MCP over stdio. The command is always:
```
uv run --directory <absolute path to poe2_mcp> poe2mcp
```

**Claude Code.** Copy `.mcp.json.example` to `.mcp.json` in the project folder and put the
absolute path in it. Claude Code picks it up when started in that folder. Alternatively, register
it for all your projects:
```powershell
claude mcp add poe2 -- uv run --directory C:\path\to\poe2_mcp poe2mcp
```

**Claude Desktop.** Add the same block to `claude_desktop_config.json`
(Windows: `%APPDATA%\Claude\claude_desktop_config.json`, macOS:
`~/Library/Application Support/Claude/claude_desktop_config.json`) and restart the app:
```json
{
  "mcpServers": {
    "poe2": {
      "command": "uv",
      "args": ["run", "--directory", "C:\\path\\to\\poe2_mcp", "poe2mcp"]
    }
  }
}
```
If the app cannot find `uv`, put the full path to `uv.exe` in `command`.

**Any other MCP client.** Register a stdio server with the command above.

**Without MCP (scripts, other agents).** The CLI runs the same tools in-process. Pass arguments
through a JSON file (PowerShell mangles inline JSON):
```powershell
uv run python -m poe2mcp.cli list -v                       # all tools with their arguments
uv run python -m poe2mcp.cli call context_plan "@args.json"
```
where `args.json` is e.g. `{"question": "can my build farm T15 breach maps?"}`.

## Account login (optional)

Needed only to list your characters and import one as a build. Everything else works without it.

1. Log in at pathofexile.com in your browser.
2. Open DevTools (F12) → **Application** tab in Chrome/Edge (**Storage** in Firefox) → Cookies →
   `https://www.pathofexile.com` → copy the value of `POESESSID` (32 hex characters).
3. In a terminal in the project folder run:
   ```powershell
   uv run python -m poe2mcp.cli login
   ```
   Paste the value at the hidden prompt. It is stored in the OS credential store and checked with
   one request.

**Never paste POESESSID into a chat.** It is full access to your account. No tool accepts it, and
the assistant is instructed never to ask for it. After the terminal login you can say "check my
login, my account is Name#1234" in chat (`account_login`), then "load my character X"
(`build_load` with `account:X`).

Logout: ask the assistant to log out (`account_logout`) or run
`uv run python -m poe2mcp.cli call account_logout`. Logging out on pathofexile.com also invalidates
the session.

## How to ask

You do not need to name tools. The assistant calls `context_plan` with your question and gets the
tools to call, in order, with arguments filled from your text. Russian and English both work.

### Example questions

| Task | Question | Tools used |
|---|---|---|
| Build check | "Here is my build https://pobb.in/... — what are its weak spots?" | `build_load`, `build_summary`, `build_gaps` |
| Build check | «Вот мой PoB-код: ... Каких резистов и сколько ЕХП мне не хватает для T15?» | `build_load`, `build_gaps`, `progression_next` |
| Supports | "Which supports should I use on my main skill instead of the current ones?" | `build_rank_supports` |
| Passives | «Какие 5 пассивок дадут больше всего урона за очко?» | `build_rank_passives`, `build_what_if_passives` |
| Item upgrade | "What does this ring give me? [item text]" | `item_parse`, `build_what_if_item` |
| Patch impact | «Как патч 1.0 меняет мой билд?» | `build_patch_impact`, `patch_changes` |
| Guide | "Compare my build with this Mobalytics guide: <link>" | assistant's browser → `guide_import`, `guide_compare` |
| Craft odds | «Какой шанс получить +3 к уровню спелл-скиллов экзальтом на этот амулет? [текст]» | `item_parse`, `craft_odds` |
| Craft plan | "Cheapest way to craft a ring with T1 life and two resistances, budget 2 div?" | `craft_plan`, `price_check` |
| Craft rule | «Что делает Omen of Sinistral Exaltation?» | `craft_explain` |
| Trade | "Find gloves with life, two resistances and attack speed under 3 div, instant buyout only" | `trade_find_value`, `trade_search` |
| Price check | «Сколько стоит этот предмет? [текст]» | `price_check_item` |
| Currency | "How many exalts is a divine now, and where is it trending?" | `currency_rates`, `price_history`, `trade_exchange_rate` |
| Maps | «Потянет ли мой билд T15 с Breach и Delirium? Вот тултип вейстоуна: ...» | `map_clear` |
| Bosses | "Am I ready for Arbiter of Ash? What can one-shot me?" | `boss_readiness` |
| Farming | «Что мне фармить в SSF с этим билдом?» | `farm_advice` |
| Progression | "I just finished the campaign — what next?" | `progression_next` |
| Mechanics | «Как работает броня в PoE2? Так же, как в PoE1?» | `mechanics_explain`, `poe1_traps` |
| Patch notes | "What changed for Monk in 1.0?" | `patch_changes` |
| Patch day | «Сервер готов к новому патчу?» | `readiness_status` |
| Account | "Load my character SomeName from my account" | `account_characters`, `build_load` |

### Tips
- **Give the build.** A PoB code or pobb.in link (or `account:<character>`) turns generic advice
  into numbers for your character. Farming, boss and map questions use your PoB stats.
- **Give the map context:** tier, juice (Breach, Delirium, Ritual, Abyss...), waystone and tablet
  mods, or just paste the waystone tooltip.
- **Say your mode and league:** SSF changes crafting and farming advice (no trade), hardcore makes
  the safety thresholds stricter. Prices use the current trade league unless you name another.
- **Item text:** copy it in game with Ctrl+C (Ctrl+Alt+C adds tiers and affix names). It must come
  from an **English** game client.
- **Guides from Mobalytics/Maxroll/poe.ninja:** give the link and let an assistant with a browser
  open it, or paste the guide's PoB code. Gear and tree on those pages are images, so the PoB code
  gives the most complete comparison.

## Reading the answers

- **`patch` and `confidence`.** Every knowledge fact carries the patch it applies to and a
  confidence: `verified` (official source or game data), `likely`, `unverified`. Entries replaced by
  a newer patch are marked OUTDATED. The assistant should say when something is unverified or from
  an older patch.
- **PoB numbers vs estimates.** DPS, EHP, max hit, resistances and what-if deltas are real PoB
  calculations. Clear speed (`clear_index`), map verdicts and some boss life values are estimates;
  the answer states the basis (for `map_clear`, `verdict_basis` and the bands it used).
- **Crafting odds are ranges.** PoE2 mod weights are not in the game files; they are community
  estimates (poe2db, Craft of Exile). A good answer quotes the range, not a single "exact" number.
- **Trade prices are asking prices** from current listings, not sale prices. The item price check
  searches for comparable items (each of your stats at 85% of its roll or better, relaxed step by
  step when too few are listed), so its number is an estimate from similar listings, not a
  guaranteed sale.

## Request budgets

All network access goes through one client with a budget per source, shared by every process on
the machine (two chats share one budget). Ask "show rate limits" (`rate_limits`) to see live usage.

- **Trade search: 5 searches per 10 s**, plus GGG's longer windows (15 per minute, 30 per 5 min).
  Limits tighten automatically from the trade site's rate-limit headers.
- A 429 pauses the source; repeated errors (403/429/503) pause it for 5 minutes. A call that
  would have to wait more than 30 s returns "retry in N s" instead of hanging.
- Trade is used only when you ask. There is no polling, sniping or background searching.
- poe.ninja prices are cached for about 20 minutes; poe2db and wiki pages for a day.

**Never fetched by the server:**
- **Mobalytics** (terms of service forbid access by anything but a web browser),
  **Maxroll** (robots.txt forbids automated retrieval), **poe.ninja builds and characters**
  (internal endpoints, not for third-party use). Use the assistant's browser, a PoB code or a saved
  page instead.
- **Reddit** blocks automated clients. Export a thread as JSON in your browser into
  `data/raw/reddit/` and run `uv run python -m poe2mcp.kb reindex`.

## Patch day checklist

1. Ask "is the server ready for the patch?" (`readiness_status`). It lists what is stale and the
   command for each item. Then, as it says:
2. Game data: `data_status` / `data_refresh`, or `uv run poe2mcp-ingest`. Game data updates only
   after RePoE publishes the new version; the detector notices it.
3. Mod weights: `uv run python -m poe2mcp.data.weights --all` (the cache is bypassed automatically
   when the game version changes; `--force` bypasses it always).
4. PoB: `uv run python -m poe2mcp.pob check`, then `uv run python -m poe2mcp.pob update`. A release
   whose Lua this engine cannot load is refused and the working one is kept (currently v0.24.0 is
   refused, v0.23.1 stays active). `pob update <old tag>` rolls back.
5. Boss data: `uv run python -m poe2mcp.data.bosses refresh`.
6. Patch notes: `kb_check_patches` (also runs every 6 h while the server is up) or
   `uv run python -m poe2mcp.kb check-patches`.
7. Crafting rules: ask for `craft_rules_status` with `patch=1.0 diff_from=0.5` to see what changed
   and which rules are unverified.

## Troubleshooting

| Symptom | Fix |
|---|---|
| First build call is slow or fails | PoB is being downloaded (~420 MB archive, ~45 MB kept). If it reports no engine because the latest release was refused, run `uv run python -m poe2mcp.pob update v0.23.1`. |
| "No game data", empty lookups | Run `uv run poe2mcp-ingest`; check with `data_status`. |
| Crafting says weights are missing or stale | `uv run python -m poe2mcp.data.weights --all` (after a patch add `--force` if needed). |
| Knowledge base has no patch notes | `uv run python -m poe2mcp.kb bootstrap`, then `uv run python -m poe2mcp.kb reindex`. |
| "rate limited — retry in N s" or a circuit pause | The source's budget or GGG's penalty is active. Wait the stated time; `rate_limits` shows the state. Do not retry in a loop. |
| Item text is rejected | It is from a non-English client. Switch the game language to English and copy again. |
| Some tools are missing | Ask for `server_status`: it lists modules that failed to load and why. |
| Login does not stick | The session expired or the cookie was copied wrong (must be 32 hex characters). Run the terminal login again. |

## Limitations

The full, current list is in [docs/STATUS.md](STATUS.md). The main ones:
- `map_clear` is an estimate, not a measurement: coverage/kill thresholds are heuristics, how much
  league mechanics buff monsters is not published.
- PoB v0.24.0 is not usable yet (it needs PoB's own LuaJIT fork); v0.23.1 is used.
- Game data follows RePoE; until it publishes a new patch, new gems/uniques come from the
  knowledge base and are marked as such.
- Mod weights are estimates, so crafting odds are ranges. Some currencies (Vaal, Orb of Chance,
  sockets/quality and others) are not simulated.
- Account import uses the legacy character endpoints; the stash is not supported.
- Item text only from an English client.
