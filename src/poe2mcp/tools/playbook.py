"""Context planning for calling agents.

A model that knows nothing about PoE2 should not guess which of ~60 tools to call. `context_plan`
maps a question to an ordered, minimal tool sequence with what to look for at each step, so the
agent loads only the context it needs. Prompts expose the same playbooks to MCP clients that
surface prompts as slash-commands.

Step args are real argument dicts. Values in <angle brackets> are placeholders: `<entity>`,
`<question>` and `<stats>` are filled from the question when possible (a capitalised name, the
question itself, numbers like "75/75/60 res, 4.5k life"); anything left in brackets must come
from the player or an earlier step. A step with `when` is conditional — skip it unless the
condition holds. Arg names are checked against the live tool schemas in tests and at runtime.
"""

from __future__ import annotations

import re

E = "<entity>"          # a name from the question (unique, gem, boss, class, mechanic...)
Q = "<question>"        # the player's question itself
S = "<stats>"           # numbers the player gave (life, es, res, dps, level)
B = "<build_id from build_load>"

# Step conditions the planner can decide itself (unmet → step dropped, met → `when` removed).
GIVEN_BUILD = "only if the player gave a build"
LOADED = "only with a loaded build"
PASTED = "only if an item was pasted"
NOT_PASTED = "only for a named currency/item (nothing pasted)"
TRADE = "only if the player can trade"
NUMS = "only if the player gave stats or a build"
NO_NUMS = "only when there is no build and no stats"
PASSIVES = "only if the player asks about passives"
MAP_INFO = "only with a build, stats, a waystone tier or map mods"
AREA_Q = "only for area-of-effect / radius questions"
NAMED_GEM = "only when a skill gem is named"

# Each playbook: (intent, trigger regex (ru+en), steps).
# A step = (tool, args, why) or (tool, args, why, when).
PLAYBOOKS: list[tuple[str, str, list[tuple]]] = [
    # --- direct lookups: one tool answers them; checked first so they are not drowned by
    # generic words like "build" or "how".
    ("lookup_unique",
     r"уник|unique|ventor|kalandra|headhunter|mageblood|tabula",
     [("unique_info", {"name": E}, "mods of the unique (or item_class='Ring' to list uniques of a class)"),
      ("game_lookup", {"query": E, "kind": "unique"}, "fuzzy name match", "only if unique_info finds nothing")]),
    ("supports",
     r"(best|лучш\w*|какие|which|good).{0,20}(supports?|саппорт\w*)|(supports?|саппорт\w*) (for|для|на|к) "
     r"|supports? best|(aoe|area|площад|радиус)\w* (supports?|саппорт\w*)",
     [("build_load", {"source": "<PoB code / pobb.in link>"}, "build_id", GIVEN_BUILD),
      ("build_rank_supports", {"build_id": B, "limit": 8}, "supports ranked by PoB DPS delta "
       "(metric='AreaOfEffectRadius' / 'ClearIndex' for area or clear questions)", LOADED),
      ("game_lookup", {"query": "area of effect", "kind": "gem"}, "area supports in game data (Magnified/Concentrated "
       "Area, ...)", AREA_Q),
      ("gem_info", {"name": E}, "recommended_supports (unranked) + the gem's tags", NAMED_GEM),
      ("kb_search", {"query": "<entity> supports", "category": "build"}, "community setups", NAMED_GEM)]),
    ("lookup_gem",
     r"\bгем\b|\bgem\b|skill gem|support gem|что за (скилл|саппорт)|fireball|ice shot|spark\b",
     [("gem_info", {"name": E, "level": 20}, "tags, cost, per-level stats"),
      ("kb_search", {"query": "<entity> support", "category": "build"}, "community supports / archetypes")]),
    ("spirit",
     r"спирит|spirit|\bаур[аыу]?\b|aura|резерв|reserv",
     [("gem_info", {"name": "<aura / buff gem name>"}, "Spirit reservation of that gem (one call per gem)"),
      ("mechanics_explain", {"question": Q}, "where Spirit comes from and how reservation works")]),
    ("lookup_passive",
     r"пассивк|passive|keystone|кейстоун|ключев|notable|нотабл|ascendan|асцендант|дерев|tree",
     [("passive_info", {"name": E}, "node stats (kind='keystone' lists keystones)"),
      ("game_lookup", {"query": E, "kind": "passive"}, "fuzzy match", "only if passive_info finds nothing")]),
    ("lookup_base",
     r"какие моды|what mods|могут быть на|can roll|лучший тир|best tier|base type|база предмета",
     [("mods_for_base", {"base": "<base or item class>", "query": "<mod text>"}, "mod tiers"),
      ("game_lookup", {"query": "<base>", "kind": "base"}, "exact base name", "only if the base is not found")]),
    ("limits",
     r"лимит|rate limit|запрос(ов|ы) к|бан по ip|ip ban",
     [("rate_limits", {}, "per-source budgets (shared machine-wide)")]),
    ("readiness",
     r"(mcp|данн|pob|вес|патчнот|patch ?notes|data).{0,60}готов|готов\w*.{0,40}(mcp|данн|pob)|ready for (1\.0|the patch|patch|launch|the league|league)|patch day"
     r"|день патча|статус всего|status of everything|pob.{0,25}(обнов|update|верси|version)"
     r"|(обнов\w*|update).{0,40}(pob|вес|weights)|вес(а|ов)? мод|mod weights",
     [("readiness_status", {}, "one view: game data, PoB engine, weights, KB/patch notes, leagues — each with the fix"),
      ("pob_update", {}, "PoB engine active vs latest (apply=true only when the player agrees)"),
      ("data_refresh", {"only": "weights"}, "re-sample mod weights", "only if readiness_status says weights are stale"),
      ("kb_check_patches", {}, "fetch new official patch notes"),
      ("league_info", {}, "current price league; switches to the new league once poe.ninja lists it"),
      ("trade_leagues", {}, "leagues on the trade site")]),
    ("meta",
     r"актуальн|обнови|обновлял|свеж|refresh|update data|up to date|stale|данные игры|game data|версия данных|data version",
     [("data_status", {}, "game data versions + staleness"),
      ("kb_status", {}, "knowledge base freshness"),
      ("kb_check_patches", {}, "new official patch notes", "only if the player asks about new patch notes"),
      ("data_refresh", {}, "re-ingest game data", "only if data_status says stale")]),
    ("vendor",
     r"вендор|vendor|рецепт|recipe|reforg|перековк|forgemaster|salvage|дизенчант|disenchant|chaos recipe|3 одинаков|three of the same",
     [("kb_search", {"query": Q, "category": "crafting"}, "vendor/bench recipes (PoE2 has no PoE1 vendor recipes)"),
      ("poe1_traps", {"topic": "vendor recipe"}, "which PoE1 recipes do not exist")]),
    ("guides",
     r"гайд|guide|mobalytics|мобалитикс|maxroll|макролл|ninja.{0,20}build",
     [("guide_import", {"url_or_text": "<PoB code / pobb.in link, or the guide page's visible text with its URL as the first line>"},
       "guide_id + skills/supports/uniques/notables; mobalytics/maxroll/poe.ninja are not fetched by the server: "
       "open the page the player asked for in your browser and pass its text"),
      ("build_load", {"source": "<player's own PoB code / pobb.in link>"}, "build_id",
       "only to compare the player's build with the guide"),
      ("guide_compare", {"build_id": B, "guide": "<guide_id from guide_import>"},
       "missing skills, supports, uniques, keystones, notables", "only with both a build and a guide")]),
    ("class_choice",
     r"(начинать|играть|игра[юе]|взять|брать|start|play|pick|take).{0,40}(shadow|duelist|ranger|witch|warrior|monk|mercenary|sorceress|huntress|druid|класс|асцендант)"
     r"|(shadow|duelist|ranger|witch|warrior|monk|mercenary|sorceress|huntress|druid).{0,30}(начинать|играть|start|play|асценд|ascend)"
     r"|какой класс|which class|что (это )?за класс",
     [("kb_search", {"query": "<entity> ascendancy", "category": "build"}, "class/ascendancy overview, 1.0 status"),
      ("patch_changes", {"version": "1.0", "query": E}, "what changed for that class")]),
    ("leveling",
     r"кампани|campaign|прокач|качать|кач(аюсь|аться)|leveling|levelling|level up|лвлинг|левелинг|трайал|trial|испытани"
     r"|sekhema|сехем|\bакт\b|\bact \d|интерлюд|interlude|квест|quest|не пропуст|missable",
     [("progression_next", {"atlas_progress": "campaign", "stats": S},
       "campaign checklist: quest rewards, resist targets, trials"),
      ("kb_search", {"query": Q, "category": "leveling"}, "per-class early skills/supports, trial timing"),
      ("kb_search", {"query": Q, "category": "hidden"}, "missable rewards / non-obvious rules",
       "only if the player asks what not to miss"),
      ("boss_readiness", {"boss": "<campaign boss>", "stats": S}, "a dangerous campaign boss",
       "only for a named boss"),
      ("gem_info", {"name": "<skill>"}, "what a leveling skill does", "only for a named skill")]),
    ("build_patch",
     r"(1\.0|патч|patch|нерф|nerf).{0,80}(билд|build|pob)|(билд|build|pob).{0,80}(1\.0|патч|patch|нерф|nerf)|касает|affect",
     [("build_load", {"source": "<PoB code / pobb.in link>"}, "build_id"),
      ("build_patch_impact", {"build_id": B, "version": "1.0"},
       "official patch lines for every gem, support, unique, keystone and the ascendancy of the build"),
      ("patch_changes", {"version": "1.0", "query": E}, "lines for one entity",
       "only for something build_patch_impact did not cover")]),
    ("tree_build",
     r"(дерев|tree|пассивк|passive|джевел|jewel|сокет|socket).{0,80}(pobb|poe\.ninja|maxroll|билд|build)|(pobb|poe\.ninja|maxroll|билд|build).{0,80}(дерев|tree|пассивк|passive|джевел|jewel)",
     [("build_load", {"source": "<PoB code / pobb.in link>"}, "build_id"),
      ("build_tree", {"build_id": B}, "allocated keystones/notables, jewel sockets"),
      ("build_rank_passives", {"build_id": B, "metric": "FullDPS"},
       "next nodes with paths and gain per point (metric='TotalEHP' for defence, kinds=['Socket'] for jewels); "
       "drop_first lists only verified ~0-loss nodes"),
      ("build_what_if_passives", {"build_id": B, "add": ["<node>"], "remove": ["<node>"]},
       "verify a respec before recommending it"),
      ("passive_info", {"name": "<node>"}, "what a node/keystone does", "only for a named node")]),
    ("exchange",
     r"обменя|обмен|exchange|курс|\brate\b(?!\s*limit)|(по|с)?меня(ть|ю) .{0,20}(экз|exalt|див|div|хаос|chaos)|how many .{0,15}(exalt|ex|chaos|div)"
     r"|сколько (получу )?(экз|ex|хаос|chaos|div|див)|в (экз|экзальт|дивайн|дива|хаос)|ex per div|div to ex|за \d+ ?(div|див|экз|ex|хаос|chaos)",
     [("trade_exchange_rate", {"have": "<currency the player has>", "want": "<currency wanted>", "amount": 1},
       "all sources (GGG exchange, poe.ninja, trade) with a disagreement flag"),
      ("currency_rates", {"top": 10}, "a broader price list", "only if the player asks for one")]),
    ("boss_fight",
     r"(бой|fight|kill|убить|убийств|завалить|победить|survive|выжить|пережить|ваншот|one-?shot).{0,40}(босс|boss|arbiter|арбитр|xesht|ксешт|king|корол|атзир|atziri)"
     r"|(босс|boss).{0,40}(dps|урон|pob|конфиг|config)|(arbiter|арбитр|xesht|ксешт|atziri|атзир|boss|босс).{0,60}(survive|выжить|пережить|ваншот|one-?shot)",
     [("build_load", {"source": "<PoB code / pobb.in link>"}, "build numbers", GIVEN_BUILD),
      ("boss_readiness", {"boss": E, "build_id": B, "stats": S},
       "requirements, boss life + time-to-kill, big hits vs your max hit, entry cost"),
      ("build_config_options", {"build_id": B, "filter": "boss"}, "current enemy settings", LOADED),
      ("build_set_config", {"build_id": B, "key": "enemyIsBoss", "value": "Pinnacle"}, "DPS against a pinnacle",
       LOADED)]),
    ("league_start",
     r"старт\w* (лиг|1\.0)|на старте|league start|стартер|starter|new league|новая лига|conquerors|первые (дни|часы)|новичк|new player|beginner|newbie",
     [("patch_changes", {"version": "1.0"}, "what changed; check confidence (official vs pre-release)"),
      ("kb_search", {"query": "league starter 1.0", "category": "build"}, "starter archetypes + 1.0 status"),
      ("progression_next", {"stats": S, "league_start": True}, "campaign → early endgame checklist",
       NUMS),
      ("farm_advice", {"stats": S, "league_start": True}, "early endgame farms",
       NUMS)]),
    ("build_fix",
     r"билд|build|pob|pobb|фикс|fix|улучш|upgrade|что не так|weak|squish|умира|die|dps|урон",
     [("build_load", {"source": "<PoB code / pobb.in / poe.ninja link, or 'account:<character>'>"},
       "build_id + summary; note warnings and unsupported_mods"),
      ("build_gaps", {"build_id": B}, "deficits vs stage: resists, chaos res, EHP, DPS, spirit"),
      ("build_rank_passives", {"build_id": B, "metric": "FullDPS", "limit": 8},
       "cheapest point-for-point gains (metric='TotalEHP' if gaps show defence problems)"),
      ("build_rank_supports", {"build_id": B, "limit": 8}, "better support gems for the main skill"),
      ("build_what_if_item", {"build_id": B, "slot": "<slot>", "item_text": "<item text>"},
       "value of a concrete candidate item", "only for a concrete item"),
      ("poe1_traps", {"topic": "<mechanic the fix relies on>"}, "do not recommend PoE1-only mechanics")]),
    ("stats_check",
     r"(резист|resist|\bres\b|\bрез).{0,25}\d{2}|\d{2}\s*/\s*\d{2}\s*/\s*-?\d{2}|(\d{3,}|\d\s*[kк])\s*(life|жизн|хп\b|\bhp\b)",
     [("build_gaps", {"stats": S}, "the player's numbers against the targets for their stage"),
      ("progression_next", {"stats": S}, "what to fix next at that stage")]),
    ("defence",
     r"защит|defen[cs]|выжива|survivab|\behp\b|умира|dying|\bdie\b|танк|tanky",
     [("build_load", {"source": "<PoB code / pobb.in link>"}, "build_id", GIVEN_BUILD),
      ("build_gaps", {"build_id": B, "stats": S}, "defence deficits: resists, chaos res, EHP, max hit"),
      ("build_rank_passives", {"build_id": B, "metric": "TotalEHP", "limit": 8}, "cheapest defence nodes",
       LOADED),
      ("mechanics_explain", {"question": Q}, "how the defence layer works in PoE2")]),
    ("clear",
     r"зачист|\bчист(ит|ить|ят|ка|ку|ки)\b|\bчищ\w*|клир|\bclear(ing| speed)?\b|радиус|radius|\baoe\b|area of effect|площад"
     r"|удобн|комфорт|намаз|\bjuice|джус|сок[ауо]? |медленн\w* (чист|чищ)"
     r"|мод[ыа]? (на )?(карт|мап|вейстоун)|map mods|waystone mod|вейстоун|waystone|таблет|tablet|плотност|density"
     r"|брич|breach|делир|delirium|ритуал|ritual|абисс|abyss|бездн|экспед|expedition|max res|макс\w* рез"
     r"|\bchain\b|\bfork\b|\bpierce\b|цеп(ь|и)|форк|пробити",
     [("build_load", {"source": "<PoB code / pobb.in link>"}, "build_id", GIVEN_BUILD),
      ("build_summary", {"build_id": B}, "`clear`: radius, projectiles/chains/pierce, hits per second, movement, clear_index",
       LOADED),
      ("map_clear", {"build_id": B, "stats": S, "tier": "<waystone tier>", "map_mods": ["<waystone mod text>"],
                     "tablets": ["<tablet mod text>"], "juice": ["<Breach / Delirium / Ritual / Abyss / Expedition>"]},
       "monster life at that level x rarity x juice vs your hits, packs per second, dangerous mods, verdict "
       "(repeat per tier / juice / build to compare)", MAP_INFO),
      ("build_rank_supports", {"build_id": B, "metric": "ClearIndex", "limit": 8},
       "supports that clear better; read the boss-damage column too — never trade away boss DPS silently "
       "(metric='AreaOfEffectRadius' / 'ProjectileCount' / 'ChainMax' for one aspect)", LOADED),
      ("build_rank_passives", {"build_id": B, "metric": "ClearIndex", "limit": 8}, "passives that clear better",
       PASSIVES),
      ("mechanics_explain", {"question": Q}, "how area / chain / fork / pierce work in PoE2 (no build given)",
       NO_NUMS)]),
    ("farm",
     r"фарм|farm|что (мне )?(фармить|делать)|strategy|страт|money|деньг|div/h|доход|atlas|атлас|карт|map"
     r"|(резист|resist).{0,40}(норм|хватит|enough|ok for|достаточно)",
     [("build_load", {"source": "<PoB code / pobb.in link>"}, "need DPS/EHP/resists", GIVEN_BUILD),
      ("farm_advice", {"build_id": B, "stats": S, "atlas_progress": "<T-tier or atlas progress>"},
       "ready vs stretch strategies with reasons and source confidence"),
      ("progression_next", {"build_id": B, "stats": S}, "what to unlock next"),
      ("price_check", {"name": "<key drop or input of the strategy>"}, "turn 'profitable' into numbers",
       "only for strategies the player is considering")]),
    ("boss",
     r"босс|boss|arbiter|арбитр|xesht|ксешт|king in the mists|корол[ья] (в )?туман|atziri|атзир|olroth|олрот|pinnacle|пиннакл|simulacrum|симулякр|uber|убер",
     [("build_load", {"source": "<PoB code / pobb.in link>"}, "numbers for the check", GIVEN_BUILD),
      ("boss_readiness", {"boss": E, "build_id": B, "stats": S},
       "requirements, dangerous mechanics, gaps (omit boss to rank all curated bosses if supported)"),
      ("mechanics_explain", {"question": Q}, "how to mitigate the boss's damage")]),
    ("patch_craft",
     r"(1\.0|патч|patch|лиг|league).{0,40}(крафт|craft|фрактур|фракч|fractur|омен|omen|эссенц|essence)|(крафт|craft|фрактур|фракч|fractur).{0,40}(1\.0|патч|patch)",
     [("craft_rules_status", {"patch": "1.0", "diff_from": "0.5"}, "added/changed/removed crafting rules + unverified list"),
      ("patch_changes", {"version": "1.0", "subsystem": "crafting"}, "patch-note lines behind the diff")]),
    ("craft_rule",
     r"(что делает|what does|как работает|how does).{0,30}(orb|орб|омен|omen|essence|эссенц|alloy|bone|кост)",
     [("craft_explain", {"name": E}, "exact rule, patch, confidence"),
      ("poe1_traps", {"topic": E}, "PoE1 behaviour that is wrong here")]),
    ("craft",
     r"крафт|craft|скрафт|\bомен|omen|essence|эссенц|exalt|экзальт|chaos orb|хаос орб|хаос с омен|fractur|фрактур|desecrat|десекр|кост[иья] |\bbones?\b|alloy|реролл|reroll|(exalt\w*|экз\w*) ?slam|slam\w* (an? |the )?(exalt|item|предмет)|высокого тира|high tier|план и цен",
     [("mods_for_base", {"base": "<base>", "ilvl": "<item level>"}, "which mods/tiers exist; mod groups for targets"),
      ("craft_rules_status", {}, "which rules are verified/contested for the active patch"),
      ("craft_odds", {"currency": "<currency>", "target": "<mod group or text>", "base": "<base>", "ilvl": "<item level>"},
       "one-step probability with range", "only once base, item level and target are known (or item_text)"),
      ("craft_plan", {"target_mods": ["<mod>"], "base": "<base>", "ilvl": "<item level>"},
       "expected cost/uses (item_text+current_mods to fill an open affix on the player's item)",
       "only once base, item level and targets are known"),
      ("kb_search", {"query": "<method> crafting", "category": "crafting"}, "known methods/recipes"),
      ("trade_search", {"item_text": "<similar finished item>", "buyout": "instant", "limit": 10}, "craft vs buy",
       TRADE)]),
    ("trade_buy",
     r"купить|buy|трейд|trade|закуп|найди|найти|\bfind\b|апгрейд за|upgrade for|бюджет|budget|до \d+ ?(div|див|ex|экз)|under \d+ ?(div|ex)",
     [("trade_leagues", {}, "pick league (do not assume)"),
      ("build_load", {"source": "<PoB code / pobb.in link>"}, "know which stats matter", "only if buying for a build"),
      ("trade_find_value", {"stats": ["<stat the player wants>"], "category": "<item class>", "max_price": "<budget>"},
       "best value per divine: strict → count-group relaxed → open affix slot to craft the missing mod (≤3 searches)"),
      ("trade_search", {"groups": [{"type": "count", "min": 2, "stats": ["<resist stat>", "<resist stat>", "<resist stat>"]}],
                        "buyout": "instant", "max_price": "<budget>", "limit": 10},
       "manual search with specific filters (open_prefix/open_suffix to craft the rest); watch `budget` (5 searches/10 s)",
       "only if trade_find_value does not fit"),
      ("build_what_if_item", {"build_id": B, "slot": "<slot>", "item_text": "<listing item text>"},
       "rank 1-3 best listings by PoB delta per divine", LOADED)]),
    ("loot",
     r"вайт|белы[ех] баз|white base|normal base|что (стоит )?подбирать|what to pick ?up|pick ?up|подбира|поднима|\bлут|loot",
     [("kb_search", {"query": Q, "category": "economy"}, "what is worth picking up / which bases"),
      ("mechanics_explain", {"question": Q}, "loot rules (rarity, bases, item level)"),
      ("price_check", {"name": "<drop name>"}, "current value", "only for a named drop")]),
    ("price",
     r"цен[аыу]|\bprice|стоимост|сколько .{0,12}стои|скока стои|почем(?!у)|почём|оцени|worth|how much is|продать (за|подороже)|sell for|выгодно продав",
     [("price_check", {"name": E}, "currency/fragments/omens/essences/runes via poe.ninja (league-aware)",
       NOT_PASTED),
      ("price_check_item", {"item_text": "<pasted item>"}, "rare/unique items via trade listings", PASTED),
      ("item_parse", {"item_text": "<pasted item>"}, "know what it is", PASTED),
      ("currency_rates", {"top": 15}, "what is valuable right now", "only for 'what is valuable' questions")]),
    ("whatis",
     r"что так(ое|ой|ая)|кто так(ой|ая)|what('?s| is| are)\b|who is|tell me about|расскажи (про|о)",
     [("kb_search", {"query": E}, "curated + official entries about it"),
      ("patch_changes", {"version": "1.0", "query": E}, "what 1.0 changed about it"),
      ("mechanics_explain", {"question": Q}, "if it is a mechanic")]),
    ("mechanics",
     r"как работает|how does|механик|mechanic|формул|formula|почему|why|stack|стак|конверс|конверт|convers|работа(ет|ют) ли|does .* work"
     r"|крит|crit|\bES\b|energy shield|armour|броня|evasion|уклон|deflect|ailment|ignite|poison|\bяд|bleed|shock|freeze|leech|лич"
     r"|\bман[аыу]\b|\bmana\b|тотем|totem|минион|minion",
     [("poe1_traps", {"topic": E}, "first: what PoE1 intuition gets wrong here"),
      ("mechanics_explain", {"question": Q}, "patch-tagged rule with sources; newer patch notes supersede wiki"),
      ("patch_changes", {"version": "1.0", "query": E}, "what 1.0 changed", "only if the question is about the new patch")]),
    ("patch",
     r"патч|patch|нерф|nerf|бафф|buff|изменени|change|поменял|что нового|what'?s new",
     [("patch_changes", {"version": "1.0", "query": E}, "what changed; check `confidence` (official vs pre-release)"),
      ("kb_search", {"query": Q}, "curated context for the change")]),
    ("item",
     r"предмет|\bitem\b|ролл|\broll|тир предмет|item tier|affix|аффикс|implicit|имплисит|мой (шлем|ботинки|кольцо|амулет|пояс|нагрудник|перчатки)",
     [("item_parse", {"item_text": "<pasted item>"}, "tiers/affixes; open prefix/suffix slots"),
      ("mods_for_base", {"base": "<base>", "ilvl": "<item level>"}, "what else could roll / better tiers"),
      ("price_check_item", {"item_text": "<pasted item>"}, "value", TRADE),
      ("build_what_if_item", {"build_id": B, "slot": "<slot>", "item_text": "<pasted item>"}, "value for the player's build",
       LOADED)]),
    ("account",
     r"аккаунт|account|персонаж|character|мой перс|my char|стеш|stash|login|логин",
     [("account_status", {}, "is a POESESSID stored"),
      ("account_characters", {}, "list characters"),
      ("account_character", {"name": "<character name>"}, "gear overview"),
      ("build_load", {"source": "account:<character name>"}, "import the character into PoB for calculations")]),
]

ALWAYS_FIRST = [("data_status", {}, "game data version + whether it is stale (call once per session)")]

GUIDANCE = [
    "Never answer from PoE1 memory; if a tool returns nothing, say it is unknown.",
    "Args in <angle brackets> are placeholders: fill them from the question or ask the player; skip a step "
    "whose `when` does not hold; drop optional args you do not have (e.g. build_id without a build).",
    "Quote numbers from tool output (PoB calc, prices) — not estimates.",
    "Mention `patch` and `confidence` when an answer relies on likely/unverified entries.",
    "Network tools have per-source budgets (rate_limits). Batch trade work; never loop searches.",
]

_ITEM_START = re.compile(r"^\s*(item class:|rarity:)", re.IGNORECASE)
_PLAYER_LINE = re.compile(r"[а-яё]|\?", re.IGNORECASE)
_SSF = re.compile(r"\bssf\b|\bссф\b|solo self|соло|без трейд|не (могу|могут) торговать|can'?t trade|no trad", re.IGNORECASE)
_HC = re.compile(r"hardcore|хардкор|\bhc\b|\bхк\b", re.IGNORECASE)
_PATCH_CTX = re.compile(r"\b1\.0\b|в (новом|этом) патче|new patch|after the patch|после патча|in the patch")
_NO_TRADE_TOOLS = {"trade_search", "trade_find_value", "price_check_item", "price_check", "currency_rates",
                   "trade_exchange_rate", "trade_leagues"}
_FLAG_TOOLS = ("farm_advice", "boss_readiness", "build_gaps", "progression_next")
_HC_ONLY_TOOLS = ("map_clear",)                 # takes hardcore but has no ssf switch
_NEEDS_PLAYER_NUMBERS = {"clear", "farm", "boss", "boss_fight", "defence", "build_fix", "tree_build"}

# Names that look like entities but are not (capitalised question words, acronyms, tool words).
_STOP = {
    "i", "pob", "poe", "poe2", "ssf", "hc", "dps", "es", "ehp", "what", "whats", "how", "which", "is", "are",
    "does", "do", "can", "should", "my", "the", "a", "an", "why", "when", "where", "who", "best", "help",
    "please", "tell", "explain", "price", "me", "about", "good", "for", "in", "of", "to", "and", "or", "with",
    "on", "it", "work", "works", "worth", "much", "many", "new", "changed", "change", "changes", "support",
    "supports", "gem", "unique", "boss", "build", "craft", "crafting", "farm", "kill", "patch", "league",
    "starter", "ok", "now", "still", "get", "use", "this", "that", "any", "all", "vs", "per", "max", "life",
    "res", "resist", "resists", "level", "lvl", "ilvl", "maps", "map", "t1", "items", "item", "hardcore",
    "standard", "play", "playing", "want", "need", "after", "before", "be", "will", "did", "has", "have",
    "anything", "something", "there", "than", "more", "less", "if", "from", "at", "by", "as", "so", "be",
}


def _strip_item_text(q: str) -> tuple[str, bool]:
    """Remove pasted item blocks (English game text) but keep the player's own lines, including
    a question typed after the item: item lines never contain Cyrillic or '?'."""
    out, in_item, pasted = [], False, False
    for line in q.splitlines():
        if _ITEM_START.match(line):
            in_item, pasted = True, True
            continue
        if in_item and not _PLAYER_LINE.search(line):
            continue
        in_item = False
        out.append(line)
    return "\n".join(out), pasted


def _entity(text: str) -> str | None:
    """Best guess at the thing the question is about: quoted text, else the first capitalised
    Latin name ("Headhunter", "Arbiter of Ash", "Rapid Attacks II"), else 1-3 leftover Latin words
    ("twister", "spark") once question words are removed."""
    m = re.search(r"[\"«“']([^\"»”']{2,60})[\"»”']", text)
    if m:
        return m.group(1).strip()
    text = re.sub(r"https?://\S+", " ", text)
    for m in re.finditer(r"\b[A-Z][\w'’-]*(?:\s+(?:of|the|in|[A-Z][\w'’-]*|I{1,3}|IV|V)\b)*", text):
        words = [w for w in m.group(0).split()]
        while words and words[0].lower() in _STOP:
            words.pop(0)
        while words and words[-1].lower() in _STOP:
            words.pop()
        if words and not re.fullmatch(r"T\d+|\d.*", words[0]):
            return " ".join(words)
    words = [w for w in re.findall(r"[a-z][a-z'’-]+", text.lower()) if w not in _STOP and len(w) > 2]
    if 1 <= len(words) <= 3:
        return " ".join(words)
    return None


def _num(s: str, suffix: str | None) -> float:
    v = float(s.replace(",", "."))
    suffix = (suffix or "").lower()
    if suffix in ("k", "к"):
        v *= 1000
    elif suffix in ("m", "м", "кк", "kk"):
        v *= 1_000_000
    return v


def _stats(text: str) -> dict:
    """Numbers the player typed: '75/75/60/-10' resists, '2.5k life', '1k ES', '150k DPS',
    'level 78'. Passed straight to the advisor tools' `stats` argument."""
    t = text.lower()
    out: dict = {}
    m = re.search(r"(-?\d{1,2})\s*/\s*(-?\d{1,2})\s*/\s*(-?\d{1,2})(?:\s*/\s*(-?\d{1,2}))?", t)
    if m:
        res = {"fire": int(m.group(1)), "cold": int(m.group(2)), "lightning": int(m.group(3))}
        if m.group(4) is not None:
            res["chaos"] = int(m.group(4))
        out["res"] = res
    # life/ES need 3+ digits or a k suffix: "T1 life" or "+3 to ES" are not the player's pool.
    for key, words in (("life", r"life|жизн|хп\b|\bhp\b|лайф"), ("es", r"es\b|энерг|енерг|energy shield|\bэс\b")):
        for m in re.finditer(r"(?<![\d.,])(\d+(?:[.,]\d+)?)\s*([kк])?\s*(?:" + words + ")", t):
            if m.group(2) or len(m.group(1)) >= 3:
                out[key] = int(_num(m.group(1), m.group(2)))
                break
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(kk|кк|k|к|m|м)?\s*(?:dps|дпс)", t)
    if m:
        out["dps"] = int(_num(m.group(1), m.group(2)))
    m = re.search(r"(?:level|lvl|лвл|уровень|ур\.)\s*(\d{1,3})\b|\b(\d{1,3})\s*(?:level|lvl|лвл|ур\b|уровн)", t)
    if m:
        lvl = int(m.group(1) or m.group(2))
        if 1 <= lvl <= 100:
            out["level"] = lvl
    return out


def _fill(value, entity: str | None, question: str, stats: dict):
    """Replace <entity>/<question>/<stats> placeholders; leave the others for the agent."""
    if isinstance(value, dict):
        return {k: _fill(v, entity, question, stats) for k, v in value.items()}
    if isinstance(value, list):
        return [_fill(v, entity, question, stats) for v in value]
    if value == S:
        return stats if stats else "<stats from the player: {life, es, res:{fire,cold,lightning,chaos}, dps, level}>"
    if value == Q:
        return question
    if isinstance(value, str) and E in value:
        return value.replace(E, entity) if entity else value.replace(E, "<name from the question>")
    return value


_LINK = re.compile(r"(?:https?://)?(?:www\.)?(?:pobb\.in|poe\.ninja|maxroll\.gg|pastebin\.com|rentry\.co|poe2db\.tw)"
                   r"/[^\s)\"'<>]+", re.IGNORECASE)
_CODE = re.compile(r"[A-Za-z0-9_\-+/=]{300,}")
_JUICE = (("Breach", r"брич|breach"), ("Delirium", r"делир|delirium"), ("Ritual", r"ритуал|ritual"),
          ("Abyss", r"абисс|abyss|бездн"), ("Expedition", r"экспед|expedition"))


def _link(text: str) -> str | None:
    """The build link or PoB code the player pasted (fills build_load's source)."""
    m = _LINK.search(text)
    if m:
        url = m.group(0).rstrip(".,;:!?»)")
        return url if url.lower().startswith("http") else "https://" + url
    m = _CODE.search(text)
    return m.group(0) if m else None


def _tiers(text: str) -> list[int]:
    """Waystone tiers named in the question: 'T15', 'тир 12', 'tier 8', ranges 'T8-T12' (both ends)."""
    out: list[int] = []
    for m in re.finditer(r"\b[tт](\d{1,2})(?:\s*[-–]\s*[tт]?(\d{1,2}))?\b|(?:тир\w*|tier)\s*(\d{1,2})", text,
                         re.IGNORECASE):
        for g in m.groups():
            if g and 1 <= int(g) <= 16 and int(g) not in out:
                out.append(int(g))
    return out


def _juice(q: str) -> list[str]:
    return [name for name, pat in _JUICE if re.search(pat, q)]


def _map_mod_lines(text: str) -> list[str]:
    """Fragments that look like map/waystone modifiers the player typed ('+40% жизни монстрам',
    'Monsters deal 30% of Damage as Extra Cold', '-10% max res')."""
    text = _LINK.sub(" ", text)
    parts = re.split(r"[\n;,]|\s(?:и|and|с|with)\s", text)
    out = []
    for p in parts:
        p = p.strip(" .?!—-:«»\"'")
        if re.search(r"\d\s*%|max res|макс\w* рез|pack size|размер пак", p, re.IGNORECASE) and len(p) <= 120:
            out.append(p)
    return out[:8]


def _fill_map(args: dict, link: str | None, tiers: list[int], juice: list[str], mods: list[str]) -> dict:
    """Fill build link / waystone tier / juice / map mods from the question; drop optional
    placeholders the question does not answer (a literal agent must not send '<waystone tier>')."""
    out = dict(args)
    src = out.get("source")
    if isinstance(src, str) and src.startswith("<") and "PoB code" in src and link:
        out["source"] = link
    if out.get("tier") == "<waystone tier>" and tiers:
        out["tier"] = tiers[0]
    if isinstance(out.get("juice"), list) and any(str(v).startswith("<") for v in out["juice"]):
        if juice:
            out["juice"] = juice
        else:
            out.pop("juice")
    if isinstance(out.get("map_mods"), list) and any(str(v).startswith("<") for v in out["map_mods"]):
        if mods:
            out["map_mods"] = mods
        else:
            out.pop("map_mods")
    if isinstance(out.get("tablets"), list) and any(str(v).startswith("<") for v in out["tablets"]):
        out.pop("tablets")                       # tablet text is rarely typed: ask if it matters
    return out


def plan(question: str, tool_args: dict[str, set[str]] | None = None) -> dict:
    """Route a question to playbooks. tool_args (tool → valid arg names, from the live server)
    drops any arg a tool does not take, so a plan never makes a strict call fail."""
    original, pasted_item = _strip_item_text(question)
    q = original.lower()
    # A pasted item's mod lines ("energy shield", "critical", ...) must not drive routing:
    # route on the player's words only, and remember that an item was pasted.
    # A pasted waystone is a map to simulate: its whole tooltip goes to map_clear (tier, mods, pack size).
    waystone = question[question.lower().find("item class:"):] if pasted_item and re.search(
        r"item class:\s*waystones|waystone \(tier \d+\)", question, re.IGNORECASE) else None
    if waystone:
        q += " waystone"
    elif pasted_item and not re.search(r"предмет|item", q):
        q += " item"
    ssf = bool(_SSF.search(q))
    hc = bool(_HC.search(q))
    patch_ctx = bool(_PATCH_CTX.search(q))
    has_build = bool(re.search(r"pobb\.in|poe\.ninja|maxroll|мой билд|моего билда|моём билде|моем билде|my build"
                               r"|билд:|build:|\bpob\b|pob code|код pob", q)) or bool(_CODE.search(original))
    stats = _stats(original)
    link, tiers, juice, mods = _link(original), _tiers(original), _juice(q), _map_mod_lines(original)
    if waystone:
        tiers = _tiers(waystone) or tiers
        mods = [waystone.strip()]                # map_clear reads the tooltip itself

    matched = []
    for intent, pattern, steps in PLAYBOOKS:
        hits = len(re.findall(pattern, q, flags=re.IGNORECASE))
        if hits:
            matched.append((hits, intent, steps))
    # "build"/"item"/"how" words appear in almost every question: specific intents win ties.
    generic = {"build_fix": 2, "item": 2, "mechanics": 1, "patch": 1, "whatis": 1, "defence": 1, "stats_check": 1}
    matched.sort(key=lambda t: (-t[0] + generic.get(t[1], 0) * 0.5, generic.get(t[1], 0)))
    names = lambda: {m[1] for m in matched}  # noqa: E731

    def lead(intent: str, drop: tuple[str, ...] = ()) -> None:
        nonlocal matched
        matched = [m for m in matched if m[1] not in drop]
        matched.sort(key=lambda m: m[1] != intent)

    # A build-fix plan is only offered when a build is actually mentioned.
    if not has_build:
        matched = [m for m in matched if m[1] not in ("build_fix", "build_patch")] or matched
    # "Which 1.0 changes affect my build" is one combined plan, not a tree/unique/patch lookup.
    if has_build and "build_patch" in names():
        lead("build_patch", ("tree_build", "lookup_unique", "league_start", "patch", "build_fix", "lookup_gem"))
    # Patch-day / "is everything up to date" is a maintenance question, not league-start gameplay.
    if "readiness" in names():
        lead("readiness", ("meta", "league_start", "price", "exchange", "patch"))
    # Guide questions name maxroll/poe.ninja too, which also look like build links.
    if "guides" in names() and re.search(r"гайд|guide|mobalytics|мобалитикс", q):
        lead("guides", ("tree_build", "build_fix"))
    # "rate limits" is the limits question, never an exchange-rate one.
    if "limits" in names():
        matched = [m for m in matched if m[1] not in ("exchange", "trade_buy")]
    # "What to level at league start" is a starter question; campaign words keep it a leveling one.
    if "league_start" in names() and "class_choice" not in names() and not re.search(r"кампани|campaign|\bакт|\bact \d|трайал|trial|испытани", q):
        lead("league_start")
    # "How fast/comfortably do I clear (juiced) maps" is a clear simulation, not a build fix or farm list.
    if "clear" in names() and (
            re.search(r"зачист|\bчист|\bчищ|клир|\bclear|радиус|radius|\baoe\b|удобн|комфорт|намаз|juice|джус"
                      r"|map mods|мод[ыа]? (на )?(карт|мап|вейстоун)|waystone mod|max res|макс\w* рез", q)
            or bool(waystone)
            or (_juice(q) and not re.search(r"фарм|farm|страт|strateg", q))
            or (_tiers(original) and re.search(r"потян|\bok\b|норм|handle|safe|безопас|опас", q))):
        boss_named = re.search(r"arbiter|арбитр|xesht|ксеш|king in the mists|корол|atziri|атзир|olroth|олрот", q)
        lead("clear", ("build_fix", "lookup_passive", "item", "mechanics", "whatis", "patch", "exchange", "trade_buy",
                       "price") + (() if boss_named else ("boss", "boss_fight")))
    # Ascendancy trials are a leveling question, not a passive-node lookup.
    if re.search(r"трайал|trial|испытани|сехем|sekhema", q) and "leveling" in names():
        lead("leveling", ("lookup_passive",))
    # "What changed in crafting in 1.0" is a patch diff, not a craft plan or a league-start plan.
    if "patch_craft" in names():
        lead("patch_craft", ("craft", "league_start", "patch"))
    # A question about what a currency does is a rule lookup, not a craft plan.
    if "craft_rule" in names() and not re.search(r"скрафт|хочу.{0,20}крафт|plan a craft", q):
        lead("craft_rule", ("craft",))
    # boss_fight is a superset of boss (adds PoB config) and must lead when present.
    if "boss_fight" in names():
        lead("boss_fight", ("boss",))
    # Spirit/aura budgets are answered by gem_info, not a generic mechanics plan.
    if "spirit" in names():
        matched = [m for m in matched if m[1] != "mechanics"] + [m for m in matched if m[1] == "mechanics"]
    # Loot questions ("are white bases worth picking up") are not price lookups.
    if "loot" in names() and not re.search(r"цен|стои|price|worth", q):
        matched = [m for m in matched if m[1] != "price"]
    # Currency names ("exalted", "chaos") also trigger the craft playbook; a question about
    # exchanging them is not a craft unless crafting words are present.
    craft_verbs = r"крафт|craft|скрафт|\bомен|\bomen|шанс|odds|план|plan"
    if "exchange" in names() and not re.search(craft_verbs, q):
        matched = [m for m in matched if m[1] not in ("craft", "trade_buy")]
    # "price chaos orb" / "how much is X worth" is a price lookup even when X is a currency.
    if "price" in names() and not re.search(craft_verbs + r"|обмен|exchange|меня(ть|ю)", q):
        matched = [m for m in matched if m[1] not in ("craft", "exchange")] + \
                  [m for m in matched if m[1] == "exchange"]
        matched.sort(key=lambda m: m[1] != "price")
    # A build link plus tree words is a tree question about THAT build, not a node lookup.
    if has_build and "tree_build" in names():
        lead("tree_build", ("lookup_passive", "league_start"))
    # SSF players cannot trade: never route them to buying or pricing.
    if ssf:
        matched = [m for m in matched if m[1] not in ("trade_buy", "price", "exchange")] or matched

    fallback = not matched
    if fallback:
        matched = [(0, "whatis", dict((i, s) for i, _, s in PLAYBOOKS)["whatis"])]
    # Long multi-part questions ("what to farm, which bosses, what defence, how to craft, did
    # 1.0 change HC?") get more intents; a short one keeps a primary + one secondary.
    multi = len(original) > 160 or original.count("?") >= 2 or original.count(",") >= 3
    take = matched[:5] if multi else matched[:2]

    entity = _entity(original)
    decided = {GIVEN_BUILD: has_build, LOADED: has_build, PASTED: pasted_item, NOT_PASTED: not pasted_item,
               TRADE: not ssf, NUMS: has_build or bool(stats), NO_NUMS: not (has_build or stats),
               MAP_INFO: bool(has_build or stats or tiers or mods),
               AREA_Q: bool(re.search(r"\baoe\b|area|площад|радиус|radius", q)),
               NAMED_GEM: bool(entity) and not re.fullmatch(r"(aoe|area|clear|radius|best)( \w+)*", entity.lower()),
               PASSIVES: has_build and bool(re.search(r"пассив|passive|дерев|\btree\b|нод|node", q))}
    seen, steps_out = set(), []
    for _, intent, steps in take:
        for step in steps:
            tool, args, why = step[:3]
            when = step[3] if len(step) > 3 else None
            if when in decided:
                if not decided[when]:
                    continue
                when = None
            key = (tool, str(args.get("category", "")), str(args.get("query", "")) if tool == "kb_search" else "")
            if key in seen or (ssf and tool in _NO_TRADE_TOOLS):
                continue
            seen.add(key)
            args = dict(_fill(args, entity, original.strip()[:300], stats))
            args = _fill_map(args, link, tiers, juice, mods)
            if "stats" in args and not isinstance(args["stats"], dict):
                args.pop("stats")              # no numbers in the question: build_id or ask_player covers it
            if hc and tool in _FLAG_TOOLS + _HC_ONLY_TOOLS:
                args["hardcore"] = True
            if ssf and tool in _FLAG_TOOLS:
                args["ssf"] = True
            if ssf and tool == "craft_plan":
                args["currencies"] = ["<what the player owns, e.g. '12 Exalted Orb'>"]
                args["allow_restart"] = False
                args["ssf"] = True
            if pasted_item and tool == "craft_plan":
                args["item_text"] = "<pasted item>"
                args["keep_current"] = True   # fill the open affix on THEIR item, no restart
            if not has_build and tool not in _BUILD_ONLY:
                args.pop("build_id", None)     # optional there; a placeholder would fail the call
            if tool_args is not None and tool in tool_args:
                args = {k: v for k, v in args.items() if k in tool_args[tool]}
            item = {"tool": tool, "args": args, "why": why, "intent": intent}
            if when:
                item["when"] = when
            steps_out.append(item)
    # "<entity> 1.0" — the lookup tools return installed (pre-1.0) game data; the official notes
    # are the only place the change is, so ask for them right after the lookup.
    if patch_ctx and not ({"patch_changes", "build_patch_impact"} & {s["tool"] for s in steps_out}):
        steps_out.insert(1 if steps_out else 0, {
            "tool": "patch_changes", "args": _fill({"version": "1.0", "query": E}, entity, original, stats),
            "why": "installed game data may predate 1.0: the official notes say what changed", "intent": "patch"})

    guidance = list(GUIDANCE)
    if ssf:
        guidance.append("SSF player: no trade advice, no prices. Craft with what they own "
                        "(craft_plan currencies=<owned>, allow_restart=false).")
    if hc:
        guidance.append("Hardcore: favour defence margins; hardcore=true is set on advisor tools.")
    ask = []
    intents_taken = {i for _, i, _ in take}
    if intents_taken & _NEEDS_PLAYER_NUMBERS and not has_build and not stats:
        ask.append("the build (PoB code / pobb.in link / 'account:<character>') or its numbers: life, ES, "
                   "resists, DPS, level and atlas progress")
    if "clear" in intents_taken and (has_build or stats) and not tiers:
        ask.append("waystone tier (and the map's mods / juice if any) for map_clear")
    if "clear" in intents_taken and (len(tiers) > 1 or len(juice) > 1 or len(_LINK.findall(original)) > 1):
        guidance.append("Several tiers / juice types / builds named: run map_clear once per tier, per juice and per "
                        "build_id and compare; if a build's clear_alt beats its main skill, check it with "
                        "build_set_main_skill + build_undo.")
    if "craft" in intents_taken and not pasted_item and not re.search(r"ilvl|илвл|item level|\d{2}\s*(ур|lvl)", q):
        ask.append("base type, item level and target mods — or the item itself (Ctrl+C in game)")
    out = {
        "intents": [i for _, i, _ in take],
        "first": [{"tool": t, "args": a, "why": w} for t, a, w in ALWAYS_FIRST],
        "steps": steps_out,
        "guidance": guidance,
    }
    if stats:
        out["stats_from_question"] = stats
    if ask:
        out["ask_player"] = ask
    if fallback:
        out["fallback"] = ("question not recognised — generic lookup (kb_search/patch_changes/mechanics_explain); "
                           "if it is about something else, pick tools from the server's tool list")
    return out


# Tools whose build_id is required: keep the placeholder so the agent knows to load a build first.
_BUILD_ONLY = {"build_tree", "build_rank_passives", "build_rank_supports", "build_what_if_passives",
               "build_what_if_item", "build_config_options", "build_set_config", "build_patch_impact",
               "guide_compare", "build_summary"}

_TOOL_ARGS: dict[str, set[str]] = {}


def register(mcp) -> None:
    @mcp.tool()
    async def context_plan(question: str) -> dict:
        """Start here for any PoE2 question (RU/EN): which tools to call, in order, with args."""
        if not _TOOL_ARGS:
            for t in await mcp.list_tools():
                schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {}
                _TOOL_ARGS[t.name] = set((schema.get("properties") or {}).keys())
        return plan(question, _TOOL_ARGS)

    @mcp.prompt()
    def fix_my_build(build: str) -> str:
        """Diagnose and fix a PoE2 build (PoB code or link)."""
        return (f"Use the poe2 tools. Load this build with build_load: {build}. Then build_gaps, "
                "build_rank_passives (FullDPS and TotalEHP), build_rank_supports. Recommend the "
                "3-5 highest-impact changes with PoB deltas, cheapest first. Flag unsupported mods.")

    @mcp.prompt()
    def what_to_farm(build: str = "", atlas_progress: str = "") -> str:
        """What to farm right now on this build."""
        return (f"Use the poe2 tools. Build: {build or 'ask me for a PoB link or stats'}. Atlas "
                f"progress: {atlas_progress or 'unknown'}. Call build_load, farm_advice, "
                "progression_next and price_check for key drops; answer with 2-3 strategies, why "
                "they fit, what to improve to unlock the next tier, and source confidence.")

    @mcp.prompt()
    def plan_a_craft(base: str, ilvl: str, target: str) -> str:
        """Plan a craft and compare with buying."""
        return (f"Use the poe2 tools. Plan a craft on {base} ilvl {ilvl} targeting: {target}. Call "
                "mods_for_base, craft_rules_status, craft_plan, then trade_search for a similar "
                "finished item; say whether to craft or buy, with probability ranges.")
