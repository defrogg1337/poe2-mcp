from poe2mcp import server
from poe2mcp.tools.playbook import PLAYBOOKS, plan


def test_plan_routes_lookups_to_lookup_tools():
    """Scenario S8: simple lookups were routed to mechanics/build-fix playbooks."""
    def first_tool(q):
        return plan(q)["steps"][0]["tool"]
    assert first_tool("Какие уники есть на кольца?") == "unique_info"
    assert first_tool("Что за гем Fireball, сколько урона на 20 лвл?") == "gem_info"
    assert first_tool("Покажи keystone Resolute Technique") == "passive_info"
    assert first_tool("Какие лимиты запросов к сайтам у тебя стоят?") == "rate_limits"
    assert first_tool("Через 3 дня старт 1.0, посоветуй лиг-стартер") == "patch_changes"
    assert "build_fix" not in plan("как работает конверсия урона")["intents"]
    # R2-D: Russian words "моды"/"продать"/"стоит" misrouted to item/price
    assert plan("Если я конвертирую физический урон в холод, работают ли на него моды на физ урон?")["intents"][0] == "mechanics"
    assert plan("Если продать вендору 3 одинаковых кольца — что будет?")["intents"][0] == "vendor"
    assert plan("А Shadow/Duelist — стоит ли начинать ими?")["intents"][0] == "class_choice"
    # R3-C: "what changed in 1.0 crafting" started with mods_for_base (needs a base)
    assert first_tool("Что поменялось в 1.0 для крафта и фрактура?") == "craft_rules_status"
    # R3-A routing
    assert first_tool("Сколько получу экзальтов за 10 дивайнов?") == "trade_exchange_rate"
    assert "craft" in plan("Лук Gemini Bow ilvl 82: физ% и скорость атаки высокого тира — план и цена")["intents"]
    ring = ("У меня кольцо — экзальт или хаос с оменом?\nItem Class: Rings\nRarity: Rare\nGold Ring\n"
            "+12% to Critical Hit Chance\n+40 to maximum Energy Shield\n")
    assert plan(ring)["intents"][0] == "craft"
    # Audit A17/A24/A25/A26
    after = "Item Class: Rings\nRarity: Rare\nGold Ring\n+40 to maximum Life\nсколько это стоит?"
    assert "price" in plan(after)["intents"], "question typed after a pasted item must count"
    assert "craft" not in plan("хочу поменять экзальты на дивайны")["intents"]
    assert first_tool("Потяну ли я арбитра на своём билде?") in ("build_load", "boss_readiness")
    assert plan("как качаться по кампании за ведьму, когда делать трайал")["intents"][0] == "leveling"
    ssf = plan("I play SSF hardcore and can't trade. How do I craft my gear?")
    assert "trade_buy" not in ssf["intents"] and all(s["tool"] != "trade_search" for s in ssf["steps"])
    tree = plan("Помоги с деревом пассивок для моего билда https://pobb.in/abc")
    assert tree["steps"][0]["tool"] == "build_load" and tree["intents"][0] == "tree_build"
    assert "fallback" in plan("asdf qwerty")
    # R2 findings
    assert first_tool("Сколько стоит обменять 10 дивайнов на экзальты на трейде прямо сейчас?") == "trade_exchange_rate"
    assert "craft" not in plan("Сколько стоит обменять 10 дивайнов на экзальты")["intents"]
    tools = [s["tool"] for s in plan("Настрой PoB на бой с боссом Arbiter, мой билд https://pobb.in/x")["steps"]]
    assert "build_set_config" in tools


def test_plan_routes_russian_and_english_questions():
    assert plan("что мне фармить на моём билде?")["intents"][0] == "farm"
    assert "craft" in plan("how to craft a ring with life and resists using omens")["intents"]
    assert plan("как работает конверсия урона")["intents"][0] == "mechanics"
    assert plan("hello")["steps"], "unknown question still gets a plan"


def _tools(q):
    return [s["tool"] for s in plan(q)["steps"]]


def test_round4_routing_findings():
    # R4-S12 Q4: "<entity> 1.0" → lookup + official notes for that entity, no league-start dump
    hh = plan("Headhunter 1.0")
    assert "league_start" not in hh["intents"]
    assert hh["steps"][0]["tool"] == "unique_info" and hh["steps"][0]["args"] == {"name": "Headhunter"}
    pc = [s for s in hh["steps"] if s["tool"] == "patch_changes"]
    assert pc and pc[0]["args"] == {"version": "1.0", "query": "Headhunter"}
    # Q6: currency name + price word is a price lookup, not a craft
    p = plan("price chaos orb")
    assert p["intents"][0] == "price" and "craft" not in p["intents"]
    assert p["steps"][0] == {"tool": "price_check", "args": {"name": "chaos orb"}, "why": p["steps"][0]["why"],
                             "intent": "price"}
    # Q13 / Q15
    assert plan("rate limits")["intents"] == ["limits"]
    assert plan("ascendancy trials when")["intents"][0] == "leveling"
    assert "lookup_passive" not in plan("ascendancy trials when")["intents"]
    # Q11: the player's numbers are used
    r = plan("my resists 60/60/40 ok?")
    assert r["intents"][0] == "stats_check"
    assert r["steps"][0]["tool"] == "build_gaps"
    assert r["steps"][0]["args"]["stats"] == {"res": {"fire": 60, "cold": 60, "lightning": 40}}
    # Q2/3/16/17: "what is X" / bare names are searched, not sent to a generic mechanics plan
    for q, ent in (("Varric", "Varric"), ("what is Infiltrator", "Infiltrator"),
                   ("что такое forgemaster", "forgemaster"), ("is twister good", "twister")):
        out = plan(q)
        kb = [s for s in out["steps"] if s["tool"] == "kb_search"]
        assert "fallback" not in out or kb[0]["args"]["query"] == ent
        assert any(s["args"]["query"] == ent for s in kb) or any(ent in s["args"]["query"] for s in kb), \
            (q, out["steps"])
        assert all("<" not in s["args"]["query"] for s in kb), "entity placeholder must be filled"
    # Q8: no network re-check as step 1 of every patch question
    assert "kb_check_patches" not in _tools("what changed totems")
    # S09: '1.0' alone is not league start; slang routes to mechanics/loot
    assert "league_start" not in plan("тотемы в 1.0 жрут мою ману?")["intents"]
    assert "mechanics_explain" in _tools("тотемы в 1.0 жрут мою ману?")
    assert plan("яд в 1.0 стакается?")["intents"] == ["mechanics"]
    assert "price" not in plan("вайт базы подбирать?")["intents"]
    assert _tools("скок спирита надо на 2 ауры")[0] == "gem_info"
    # S10: build link + "what in 1.0 affects it" → build_load + build_patch_impact
    for q in ("Вот мой билд из 0.5 https://pobb.in/Nqt6FK5lIc6F (Ice Shot Gemling). Что из 1.0 патча его касает "
              "(гемы, пассивки, уники, Gemling), что сломается? Перечисли конкретно с было→стало.",
              "Which 1.0 patch changes affect my build https://pobb.in/abc"):
        t = _tools(q)
        assert t[:2] == ["build_load", "build_patch_impact"], (q, t)
    # S15: patch-day readiness
    t = _tools("Завтра выходит 1.0. Что мне сделать, чтобы MCP был готов: обновить данные, PoB, веса, "
               "патчноуты, цены на новую лигу? Покажи статус всего.")
    assert t[0] == "readiness_status" and {"pob_update", "data_refresh", "league_info"} <= set(t)
    assert not {"farm_advice", "progression_next"} & set(t)
    # S11: long HC SSF question → farm, bosses, defence, craft; flags and numbers filled; no trade
    s11 = plan("HC SSF Monk, level 78, 2.5k life 1k ES, res 75/75/60/-10, ~150k DPS, T10 maps. What's safe to farm, "
               "which bosses can I try, what defensive changes first, how do I craft upgrades from my own drops "
               "(I have 12 exalts, 3 essences of the body, 2 greater chaos)? Did 1.0 change anything for Hardcore?")
    assert {"farm", "boss", "craft"} <= set(s11["intents"]), s11["intents"]
    fa = next(s for s in s11["steps"] if s["tool"] == "farm_advice")
    assert fa["args"]["hardcore"] is True and fa["args"]["ssf"] is True
    assert fa["args"]["stats"] == {"res": {"fire": 75, "cold": 75, "lightning": 60, "chaos": -10},
                                   "life": 2500, "es": 1000, "dps": 150000, "level": 78}
    assert not {"trade_search", "trade_find_value", "price_check"} & {s["tool"] for s in s11["steps"]}
    cp = [s for s in s11["steps"] if s["tool"] == "craft_plan"]
    assert cp and cp[0]["args"]["allow_restart"] is False and cp[0]["args"]["ssf"] is True
    mine = plan("хочу докрафтить суффикс на моём кольце\nItem Class: Rings\nRarity: Rare\nGold Ring\n+40 to maximum Life\n")
    cp = [s for s in mine["steps"] if s["tool"] == "craft_plan"]
    assert cp and cp[0]["args"]["keep_current"] is True and "item_text" in cp[0]["args"]
    # Hardcore alone is not SSF: trade stays available
    assert "trade_buy" in plan("hardcore trade league: find me a cheap ring with life under 5 div")["intents"]
    # craft without base/ilvl → ask the player first
    assert any("item level" in a for a in plan("craft ring")["ask_player"])
    # guides
    g = plan("сравни мой билд с гайдом на mobalytics")
    assert g["intents"][0] == "guides" and _tools("сравни мой билд с гайдом на mobalytics")[0] == "guide_import"
    # S01: class overview for a first-time player
    q1 = ("Первый раз играю в PoE2, хочу на старте 1.0 взять Duelist. Что это за класс, какие асцендансы, "
          "что качать первым, как не умереть в кампании, что важно не пропустить?")
    assert {"class_choice", "leveling"} <= set(plan(q1)["intents"])


def test_clear_and_map_juice_questions_route_to_map_clear():
    q = "Как быстро мой билд чистит T15 с бричем и делириумом? https://pobb.in/abc"
    out = plan(q)
    assert out["intents"][0] == "clear"
    assert _tools(q)[:3] == ["build_load", "build_summary", "map_clear"]
    juice = plan("мапы с намазкой: monsters have 40% increased life, extra fire damage — норм чистить будет?")
    assert juice["intents"][0] == "clear" and juice["steps"][0]["tool"] == "map_clear"
    assert any("build" in a for a in juice["ask_player"])
    sup = _tools("какой саппорт даст больше радиуса и зачистки, мой билд https://pobb.in/abc")
    assert "build_rank_supports" in sup and plan("какой саппорт даст больше радиуса и зачистки, мой билд "
                                                 "https://pobb.in/abc")["intents"][0] in ("clear", "supports")


def _step(out, tool):
    return next((s for s in out["steps"] if s["tool"] == tool), None)


def test_clear_sims_fill_args_and_route_ru():
    link = "https://pobb.in/Nqt6FK5lIc6F"
    # CL-1: RU juiced T15 question → map_clear with tier, juice and mods filled
    ru = plan(f"мой билд {link}. А если T15 с бричем и делириумом и модами +40% жизни монстрам и доп. урон холодом — потяну?")
    assert ru["intents"][0] == "clear"
    assert _step(ru, "build_load")["args"]["source"] == link
    mc = _step(ru, "map_clear")["args"]
    assert mc["tier"] == 15 and mc["juice"] == ["Breach", "Delirium"]
    assert any("40%" in m for m in mc["map_mods"]) and "tablets" not in mc
    # CL-4: "breach or delirium for my build", "почему так медленно чищу", "T16 juiced ok?"
    for q in (f"breach or delirium for my build {link}", f"почему так медленно чищу {link}", f"T16 juiced ok? {link}"):
        out = plan(q)
        assert out["intents"][0] == "clear" and _step(out, "map_clear"), (q, out["intents"])
        assert all("<" not in str(s["args"].get("source", "")) for s in out["steps"]), q
    assert _step(plan(f"T16 juiced ok? {link}"), "map_clear")["args"]["tier"] == 16
    # no build: explain mechanics, never a map_clear call that must fail
    nb = plan("что лучше для зачистки: chain или fork")
    assert not _step(nb, "map_clear") and _step(nb, "mechanics_explain")
    # 'clear speed vs boss dmg' must not call boss_readiness with a made-up boss
    assert not _step(plan(f"clear speed vs boss dmg {link}"), "boss_readiness")
    # a map-mod danger question is a map question
    assert plan(f"мод -max res опасен для моего билда {link}?")["intents"][0] == "clear"
    # two tiers → both known, guidance says to repeat per tier
    two = plan(f"как мой билд {link} чистит T8-T12?")
    assert _step(two, "map_clear")["args"]["tier"] == 8 and any("once per tier" in g for g in two["guidance"])
    # build without a tier → ask for it
    assert any("waystone tier" in a for a in plan(f"how fast do I clear {link}")["ask_player"])


def test_clear_resim_cl5():
    link = "https://pobb.in/Nqt6FK5lIc6F"
    # hardcore reaches map_clear (a literal agent got 'slow' where HC says 'dangerous')
    hc = plan(f"я на хардкоре, потяну T15 с бричем? {link}")
    assert _step(hc, "map_clear")["args"]["hardcore"] is True and "ssf" not in _step(hc, "map_clear")["args"]
    # a pasted waystone tooltip is simulated as is
    tip = ("потяну эту карту? " + link + "\nItem Class: Waystones\nRarity: Rare\nDread Lair\nWaystone (Tier 15)\n"
           "--------\nItem Level: 79\n--------\nMonster Pack Size: +30%\nMonsters have 40% increased Life\n")
    out = plan(tip)
    mc = _step(out, "map_clear")["args"]
    assert out["intents"][0] == "clear" and mc["tier"] == 15
    assert mc["map_mods"][0].startswith("Item Class: Waystones") and "Monsters have 40% increased Life" in mc["map_mods"][0]
    # 'aoe support best' without a build → area supports from game data, not a gem named 'aoe'
    aoe = plan("aoe support best")
    assert _step(aoe, "game_lookup")["args"] == {"query": "area of effect", "kind": "gem"}
    assert not _step(aoe, "gem_info")


async def test_every_planned_tool_and_arg_exists():
    server.load_modules()
    schemas = {}
    for t in await server.mcp.list_tools():
        schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {}
        schemas[t.name] = set((schema.get("properties") or {}).keys())
    planned = {tool for _, _, steps in PLAYBOOKS for tool, *_ in steps} | {"data_status"}
    missing = planned - set(schemas)
    assert not missing, f"playbooks reference tools that do not exist: {missing}"
    bad = [(intent, step[0], k) for intent, _, steps in PLAYBOOKS for step in steps
           for k in step[1] if k not in schemas[step[0]]]
    assert not bad, f"playbook args the tools do not take: {bad}"
    # injected args (hardcore/ssf/currencies) survive the live-schema filter
    out = plan("SSF hardcore: what can I farm with 3k life 75/75/75 res?", schemas)
    fa = next(s for s in out["steps"] if s["tool"] == "farm_advice")
    assert fa["args"].get("hardcore") is True and fa["args"].get("ssf") is True
