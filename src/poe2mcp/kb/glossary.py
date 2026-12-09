"""Russian -> English PoE2 terms, so Russian questions hit the English knowledge base.

Every indexed source (wiki, patch notes, curated notes) is English, and FTS5 cannot match
"конверсия" to "conversion". Players ask in Russian and in slang ("экз", "дива", "ЕС", "блид"),
so a query containing Cyrillic is expanded into English terms before searching.

Keys are space-separated stems; a trailing `*` means "word starts with", otherwise the word must
match exactly (short or ambiguous stems: "яд" would otherwise catch "ядро"). Multi-word keys
("энергетический щит") are matched on consecutive words. The longest match wins (more words
first, then the longer stem), which is how "ядро души" beats "яд" and "крит удар" beats "крит".
Russian inflection lives in word endings, so stems cover the cases without a morphology library.
"""

from __future__ import annotations

import re

# (russian stems, english terms). Order does not matter; matching picks the longest key.
_ENTRIES: tuple[tuple[str, str], ...] = (
    # --- damage and damage types ------------------------------------------------------------
    ("урон*", "damage"), ("дамаг*", "damage"), ("дмг", "damage"),
    ("физ", "physical"), ("физы", "physical"), ("физическ*", "physical"), ("физ*", "physical"),
    ("огн*", "fire"), ("огонь", "fire"), ("фаер*", "fire"), ("пламен*", "fire"),
    ("холод*", "cold"), ("ледян*", "cold ice"), ("лед", "ice cold"), ("льд*", "ice cold"),
    ("молни*", "lightning"), ("электрич*", "lightning"), ("электрокут*", "electrocute"),
    ("хаос*", "chaos"), ("стихийн*", "elemental"), ("элементальн*", "elemental"), ("элем*", "elemental"),
    ("крит*", "critical"), ("критическ* удар*", "critical hit"), ("крит* шанс*", "critical chance"),
    ("шанс* крит*", "critical chance"), ("множител*", "multiplier bonus"), ("мульт*", "multiplier bonus"),
    ("конверси*", "conversion"), ("конверт*", "conversion convert"), ("преобразов*", "conversion convert"),
    ("пробит*", "penetration"), ("пенетрац*", "penetration"), ("пен", "penetration"),
    ("дот", "damage over time"), ("доты", "damage over time"), ("периодическ* урон*", "damage over time"),
    ("удар*", "hit"), ("хит", "hit"), ("попадани*", "hit"), ("точност*", "accuracy"),
    ("импейл*", "impale"), ("пронзани*", "impale"),
    ("армор брейк*", "armour break"), ("разрушени* брон*", "armour break"), ("брейк*", "break"),
    # --- defences ---------------------------------------------------------------------------
    ("брон*", "armour"), ("армор*", "armour"),
    ("уклонени*", "evasion"), ("эвейж*", "evasion"), ("ивейж*", "evasion"), ("эвейд*", "evasion"),
    ("отклонени*", "deflection"), ("дефлект*", "deflection"),
    ("энергетическ* щит*", "energy shield"), ("энерго щит*", "energy shield"),
    ("энергощит*", "energy shield"), ("ес", "energy shield"), ("еска", "energy shield"),
    ("щит*", "shield"), ("блок*", "block"),
    ("резист*", "resistance"), ("сопротивлени*", "resistance"), ("рез", "resistance"),
    ("резы", "resistance"), ("резов", "resistance"),
    ("здоров*", "life"), ("жизн*", "life"), ("хп", "life"),
    ("мана", "mana"), ("маны", "mana"), ("ману", "mana"), ("маной", "mana"), ("мане", "mana"),
    ("реген*", "regeneration"), ("регенерац*", "regeneration"), ("восстановлени*", "recovery"),
    ("лич", "leech lich"), ("лича", "leech lich"), ("личем", "leech"), ("личу", "leech"),
    ("вампир*", "leech"), ("высасыв*", "leech"),
    ("иммун*", "immune immunity"), ("снижени*", "reduction"), ("смерт*", "death"),
    ("уворот*", "dodge roll"), ("перекат*", "dodge roll"), ("додж*", "dodge roll"),
    ("спринт*", "sprint"), ("порог*", "threshold"),
    # --- ailments ---------------------------------------------------------------------------
    ("яд", "poison"), ("яда", "poison"), ("ядом", "poison"), ("яду", "poison"), ("яды", "poison"),
    ("ядов", "poison"), ("ядовит*", "poison"), ("отравл*", "poison"), ("пойзон*", "poison"),
    ("поджог*", "ignite"), ("поджиг*", "ignite"), ("подожж*", "ignite"), ("игнайт*", "ignite"),
    ("горени*", "ignite"), ("воспламенени*", "ignite"), ("воспламеняемост*", "flammability"),
    ("кровотечени*", "bleeding bleed"), ("кровоточ*", "bleeding bleed"), ("блид*", "bleeding bleed"),
    ("шок*", "shock"), ("заморо*", "freeze"), ("фриз*", "freeze"),
    ("охлажд*", "chill"), ("чилл*", "chill"), ("чил", "chill"),
    ("оглуш*", "stun"), ("стан", "stun"), ("станы", "stun"), ("стана", "stun"), ("станит", "stun"),
    ("пин", "pin"), ("пинн*", "pin"), ("ослеплени*", "blind"), ("слепот*", "blind"),
    ("замедлени*", "slow"), ("недуг*", "ailment"), ("аилмент*", "ailment"), ("эйлмент*", "ailment"),
    ("порог* недуг*", "ailment threshold"), ("магнитуд*", "magnitude"), ("величин*", "magnitude"),
    ("длительн*", "duration"),
    ("стак*", "stack stacks"), ("стек*", "stack stacks"), ("наслаив*", "stack stacks"),
    ("складыва*", "stack stacks"),
    # --- charges, buffs, minions, skills ----------------------------------------------------
    ("заряд*", "charge"), ("френзи*", "frenzy charge"), ("эндьюранс*", "endurance charge"),
    ("пауэр* заряд*", "power charge"), ("ярост*", "rage"), ("рейдж*", "rage"),
    ("дух", "spirit"), ("духа", "spirit"), ("духом", "spirit"), ("духу", "spirit"),
    ("спирит*", "spirit"), ("резерв*", "reservation"), ("аур*", "aura"),
    # "курс" is the exchange rate ("курс дивы к экзу"), not a curse: curses are "проклятия".
    # Exact form only ("в курсе" = "aware"), or next to a currency word.
    ("проклят*", "curse"), ("курс!", "exchange"), ("курса!", "exchange"),
    ("курс* див*", "exchange divine orb"), ("курс* экз*", "exchange exalted orb"),
    ("курс* хаос*", "exchange chaos orb"), ("курс* валют*", "exchange currency"),
    ("курс* обмен*", "exchange"), ("метк*", "mark"),
    ("вестник*", "herald"), ("херальд*", "herald"), ("бафф*", "buff"), ("баф*", "buff"),
    ("нерф*", "nerf"),
    ("миньон*", "minion"), ("прислужник*", "minion"), ("приспешник*", "minion"),
    ("призыв*", "summon minion"), ("скелет*", "skeleton"), ("зомби", "zombie"),
    ("спектр*", "spectre"), ("компаньон*", "companion"), ("тотем*", "totem"),
    ("ловушк*", "trap"), ("трап*", "trap"), ("мина", "mine"), ("мины", "mine"),
    ("саппорт*", "support"), ("суппорт*", "support"), ("поддержк*", "support"),
    ("гем*", "gem"), ("камн*", "gem"), ("камен*", "gem"), ("скил*", "skill"), ("умени*", "skill"),
    ("навык*", "skill"), ("атак*", "attack"), ("заклинани*", "spell"), ("спелл*", "spell"),
    ("спел*", "spell"), ("каст*", "cast"), ("снаряд*", "projectile"), ("прожект*", "projectile"),
    ("проджектайл*", "projectile"), ("скорост*", "speed"), ("скорост* атак*", "attack speed"),
    ("скорост* передвижени*", "movement speed"), ("мувспид*", "movement speed"),
    ("актив*", "active"),
    ("одинаков*", "same duplicate copies"), ("дубл*", "duplicate copies"), ("копи", "copies"),
    ("копии", "copies"), ("копий", "copies"), ("линейдж*", "lineage"),
    ("категори*", "category"), ("независим*", "independent"), ("отдельн*", "independent"),
    ("формул*", "formula"),
    # --- weapons and gear -------------------------------------------------------------------
    ("оружи*", "weapon"), ("свап*", "weapon set swap"), ("оружейн* набор*", "weapon set"),
    ("набор* оружи*", "weapon set"), ("сет* оружи*", "weapon set"),
    ("стрел*", "arrow"), ("лук", "bow"), ("лука", "bow"), ("луки", "bow"), ("луком", "bow"),
    ("арбалет*", "crossbow"), ("копь*", "spear"), ("копье", "spear"), ("посох*", "staff"),
    ("квотерстафф*", "quarterstaff"), ("булав*", "mace"), ("меч*", "sword"), ("топор*", "axe"),
    ("кинжал*", "dagger"), ("жезл*", "wand"), ("ванд*", "wand"), ("скипетр*", "sceptre"),
    ("колчан*", "quiver"), ("кольц*", "ring"), ("амулет*", "amulet"), ("пояс*", "belt"),
    ("перчат*", "gloves"), ("сапог*", "boots"), ("ботин*", "boots"), ("шлем*", "helmet"),
    ("нагрудник*", "body armour"), ("доспех*", "body armour"),
    ("сокет*", "socket"), ("гнезд*", "socket"), ("рун*", "rune"),
    ("ядро души", "soul core"), ("ядр* душ*", "soul core"), ("соул кор*", "soul core"),
    ("ядр*", "core"), ("талисман*", "talisman"), ("чарм*", "charm"), ("оберег*", "charm"),
    ("фласк*", "flask"), ("флакон*", "flask"), ("бутыл*", "flask"), ("банк*", "flask"),
    ("пассивк*", "passive"), ("пассив*", "passive"), ("дерев*", "tree"), ("нотабл*", "notable"),
    ("кейстоун*", "keystone"), ("асценд*", "ascendancy"), ("вознесени*", "ascendancy"),
    ("подкласс*", "ascendancy"), ("уровн*", "level"), ("лвл*", "level"), ("левел*", "level"),
    ("квалит*", "quality"), ("качеств*", "quality"),
    # --- item modifiers and rarity ----------------------------------------------------------
    ("аффикс*", "affix"), ("префикс*", "prefix"), ("суффикс*", "suffix"),
    ("мод", "modifier"), ("моды", "modifier"), ("модов", "modifier"), ("модам", "modifier"),
    ("модификатор*", "modifier"), ("имплисит*", "implicit"), ("имплицит*", "implicit"),
    ("эксплисит*", "explicit"), ("уник*", "unique"), ("редк*", "rare"), ("рар*", "rare"),
    ("магическ*", "magic"), ("магик*", "magic"), ("нормальн*", "normal"), ("обычн*", "normal"),
    ("крафт*", "crafting craft"), ("скрафт*", "crafting craft"),
    ("коррапт*", "corrupted"), ("оскверн*", "corrupted desecrated"), ("десекрат*", "desecrated"),
    ("порч*", "corrupted"), ("перековк*", "reforge"), ("реролл*", "reroll"), ("рерол*", "reroll"),
    # --- currency, omens and their slang ----------------------------------------------------
    ("орб*", "orb"), ("сфер*", "orb"), ("валют*", "currency"), ("карренси*", "currency"),
    ("экзальт*", "exalted orb"), ("экз", "exalted orb"), ("экзы", "exalted orb"),
    ("экзов", "exalted orb"), ("экзом", "exalted orb"), ("возвышени*", "exalted orb"),
    ("хаос орб*", "chaos orb"), ("сфер* хаос*", "chaos orb"), ("хаосы", "chaos orb"),
    ("алхимк*", "orb alchemy"), ("алхими*", "orb alchemy"), ("алх", "orb alchemy"),
    ("алхи", "orb alchemy"), ("аннул*", "orb annulment"), ("отмен*", "annulment"),
    ("дивайн*", "divine orb"), ("дива", "divine orb"), ("дивы", "divine orb"), ("див", "divine orb"),
    ("дивов", "divine orb"), ("диву", "divine orb"), ("божествен*", "divine orb"),
    ("фрактур*", "fracturing orb fractured"), ("фрактир*", "fracturing orb fractured"),
    ("раскол*", "fracturing orb fractured"), ("зафрактур*", "fracturing orb fractured"),
    ("эссенци*", "essence"), ("эссенс*", "essence"), ("эсс", "essence"),
    ("омен*", "omen"), ("знамени*", "omen"), ("предзнаменовани*", "omen"),
    ("регал*", "regal orb"), ("царск*", "regal orb"),
    ("трансмут*", "orb transmutation"), ("трансм*", "orb transmutation"),
    ("аугмент*", "orb augmentation"), ("аугм*", "orb augmentation"), ("огмент*", "orb augmentation"),
    ("ваал*", "vaal orb"), ("вааль*", "vaal orb"),
    ("шанс*", "chance"), ("шансовк*", "orb chance"), ("сфер* шанс*", "orb chance"),
    ("зеркал*", "mirror kalandra"), ("мирор*", "mirror kalandra"),
    ("гемкаттер*", "gemcutter prism"), ("призм*", "gemcutter prism"),
    ("стеклодув*", "glassblower bauble"), ("гласблоуер*", "glassblower bauble"),
    ("баубл*", "glassblower bauble"), ("артифисер*", "artificer orb"),
    ("точильн*", "whetstone"), ("скрап*", "armourer scrap"), ("катализатор*", "catalyst"),
    ("шард*", "shard"), ("осколк*", "shard"), ("дистилл*", "distilled emotion"),
    ("золот*", "gold"), ("голд*", "gold"),
    ("вендор*", "vendor"), ("торговц*", "vendor"), ("рецепт*", "recipe"),
    ("торговл*", "trade"), ("трейд*", "trade"), ("обмен*", "exchange"),
    ("цен*", "price"), ("стоимост*", "cost"),
    # verb slang: "экзать/экзнуть кольцо", "апнуть вейстоуны", "заролить"
    ("экза*", "exalted orb"), ("экзн*", "exalted orb"), ("заэкз*", "exalted orb"),
    ("ап", "upgrade"), ("апать", "upgrade"), ("апнут*", "upgrade"), ("апну", "upgrade"),
    ("апгрейд*", "upgrade"), ("улучш*", "upgrade"), ("шмот*", "gear"),
    # --- endgame, leagues, farming ----------------------------------------------------------
    # "карт" alone is also the genitive plural of map ("на старте карт"); div cards are "карточки".
    ("карт*", "map"), ("карточк*", "divination card"), ("гадальн* карт*", "divination card"),
    ("мап*", "map"), ("маппинг*", "map mapping"), ("тир*", "tier"),
    ("вейстоун*", "waystone"), ("путев* камн*", "waystone"),
    ("табличк*", "tablet"), ("таблет*", "tablet"), ("атлас*", "atlas"), ("крепост*", "fortress"),
    ("башн*", "tower"), ("босс*", "boss"), ("пинакл*", "pinnacle"), ("убер*", "uber"),
    ("фарм*", "farm farming"), ("лут*", "loot drop"), ("дроп*", "drop"), ("добыч*", "loot"),
    # "падает с босса" is loot; "падает fps / фпс" is performance (the longer key wins).
    ("пада*", "drop"), ("выпада*", "drop"), ("пада* fps", "fps performance"),
    ("пада* фпс", "fps performance"), ("пада* кадр*", "fps performance"), ("фпс", "fps performance"),
    ("редкост*", "rarity"), ("рарност*", "rarity"), ("количеств*", "quantity"),
    ("опыт*", "experience"), ("экспа*", "experience"),
    ("кампани*", "campaign"), ("эндгейм*", "endgame"), ("лиг*", "league"),
    # "на старте карт" is the start of maps, not a league-starter build.
    ("лигастарт*", "league starter"), ("старт* лиг*", "league start"), ("старт*", "start"),
    ("патч*", "patch"), ("билд*", "build"), ("сборк*", "build"),
    ("делири*", "delirium"), ("бездн*", "abyss"), ("абисс*", "abyss"), ("ритуал*", "ritual"),
    ("экспедици*", "expedition"), ("бреач*", "breach"), ("разлом*", "breach"),
    ("испытани* хаос*", "trial chaos"), ("санктум*", "sanctum"), ("убежищ*", "hideout"),
    ("хайдаут*", "hideout"),
    # --- classes and ascendancies -----------------------------------------------------------
    ("класс*", "class"), ("воин*", "warrior"), ("ведьм*", "witch"), ("волшебниц*", "sorceress"),
    ("чародейк*", "sorceress"), ("рейнджер*", "ranger"), ("охотниц*", "huntress"),
    ("наемник*", "mercenary"), ("монах*", "monk"), ("друид*", "druid"), ("дуэлянт*", "duelist"),
    ("тень", "shadow"), ("гемлинг*", "gemling legionnaire"), ("титан*", "titan"),
    ("вожд*", "chieftain"), ("инферналист*", "infernalist"), ("кровав* маг*", "blood mage"),
    ("чайул*", "chayula"), ("дедай*", "deadeye"), ("патфайндер*", "pathfinder"),
    ("следопыт*", "pathfinder"), ("штормвивер*", "stormweaver"), ("хрономант*", "chronomancer"),
    ("тактик*", "tactician"), ("аколит*", "acolyte"), ("амазонк*", "amazon"),
    ("ритуалист*", "ritualist"), ("оракул*", "oracle"), ("рыцар*", "knight"),
    ("ассасин*", "assassin"), ("инфильтратор*", "infiltrator"), ("сталкер*", "stalker"),
    # --- bosses (curated boss entries are found by these English names/aliases) ---------------
    ("ксешт*", "xesht"), ("атзир*", "atziri"), ("азири", "atziri"), ("красн* королев*", "red queen atziri"),
    ("арбитр*", "arbiter"), ("арбитр* пепл*", "arbiter ash"), ("арбитр* божеств*", "arbiter divinity"),
    ("корол* туман*", "king mists"), ("королев* туман*", "queen mists"), ("бодах*", "bodach"),
    ("симулякр*", "simulacrum"), ("симул*", "simulacrum"), ("тангмаз*", "tangmazu"),
    ("олрот*", "olroth"), ("аберрац*", "aberration"), ("абберац*", "aberration"),
    ("кулемак*", "kulemak"), ("триалмастер*", "trialmaster"), ("мастер* испытани*", "trialmaster"),
    ("зарок*", "zarokh"), ("геонор*", "geonor"), ("джаманр*", "jamanra"), ("жаманр*", "jamanra"),
    ("дориан*", "doryani"), ("напуатц*", "napuatzi"), ("врун*", "vruun"),
    # --- mechanics with no obvious stem above (A20 RU coverage) ------------------------------
    ("рекуп*", "recoup"), ("возмещени*", "recoup"),
    ("экспоз*", "exposure"), ("уязвимост*", "exposure"),
    ("руническ* защит*", "runic ward"), ("руническ* вард*", "runic ward"), ("вард*", "ward"),
    ("руническ*", "runic"),
    ("энерги*", "energy"), ("мета", "meta"), ("мета* камн*", "meta gem energy"),
    ("мета* гем*", "meta gem energy"),
    ("добиван*", "culling strike"), ("добива*", "culling strike"), ("кулл*", "culling strike"),
    ("калл*", "culling strike"),
    ("комбо", "combo"), ("вливани*", "infusion"), ("инфуз*", "infusion"),
    ("ошеломл*", "daze"), ("дейз*", "daze"), ("дэйз*", "daze"),
    ("пригвожд*", "pin pinned"), ("пиннед", "pin pinned"),
    ("электрокьют*", "electrocute"), ("электрошок*", "electrocute"),
    ("натиск*", "onslaught"), ("онслот*", "onslaught"), ("иссуш*", "withered wither"),
    ("визер*", "withered wither"), ("присутстви*", "presence"), ("слав*", "glory"),
    ("знамя", "banner"), ("знамена", "banner"), ("баннер*", "banner"), ("стойк*", "stance"),
    ("гард*", "guard"), ("парир*", "parry"), ("парри*", "parry"), ("торнс*", "thorns"),
    ("шип*", "thorns"), ("оверкилл*", "overkill"),
    # damage-calculation questions ("в каком порядке считается урон: увеличенный, больший").
    # Bare "считаю/считается ли" is "I think / does it count as", not a calculation.
    ("порядок", "order"), ("порядк*", "order"), ("расчет*", "calculation"), ("подсчет*", "calculation"),
    ("как счита*", "calculation"), ("счита* урон*", "calculation damage"), ("рассчитыва*", "calculation"),
    ("увеличен*", "increased"), ("инкриз*", "increased"), ("добавлен*", "added"),
    # --- 1.0 player wording (R4 sims S09/C1/C4/C5) ------------------------------------------
    ("экзпожур*", "exposure"), ("экспожур*", "exposure"), ("экспоуз*", "exposure"),
    ("вайт* баз*", "white normal base"), ("бел* баз*", "white normal base"), ("вайт*", "white normal"),
    ("баз*", "base"), ("некрот*", "necrotic"), ("тени", "shadow"), ("теней", "shadow"),
    ("тенью", "shadow"), ("шедоу*", "shadow"),
    ("перевыбир*", "respec reallocate"), ("перевыбор*", "respec reallocate"), ("респек*", "respec"),
    ("нод", "node"), ("ноды", "node"), ("нода", "node"), ("нодов", "node"), ("ноду", "node"),
    ("нодам", "node"), ("узел", "node"), ("узл*", "node"),
    ("осад*", "siege"), ("замок", "castle stronghold"), ("замки", "castle stronghold"),
    ("замка", "castle stronghold"), ("замков", "castle stronghold"),
    ("фракци*", "faction"), ("варрик*", "varric"), ("командир*", "commander"),
    ("коммандер*", "commander"), ("сокровищниц*", "treasury"),
    ("квест*", "quest"), ("задани*", "quest"), ("интерлюди*", "interlude"),
    ("акт", "act"), ("акты", "act"), ("акта", "act"), ("актов", "act"), ("акте", "act"),
    ("сехем*", "sekhema sekhemas"), ("секхем*", "sekhema sekhemas"),
    ("наград*", "reward"), ("ревард*", "reward"), ("новичк*", "beginner new player"),
    ("нубам", "beginner new player"), ("обзор*", "overview"),
    ("удален*", "removed"), ("удалил*", "removed"), ("убран*", "removed"), ("вырезал*", "removed"),
    # 1.0 classes and ascendancies (unofficial RU renderings players use)
    ("дуэлист*", "duelist"), ("мастер* оружи*", "master at arms"),
    ("мастер* боя", "master at arms"), ("мастер* на все руки", "master at arms"),
    ("мастер* арм*", "master at arms"), ("убийц*", "assassin"), ("лазутчик*", "infiltrator"),
    ("диверсант*", "infiltrator saboteur"), ("саботаж*", "saboteur"), ("инфильтр*", "infiltrator"),
    ("шэдоу*", "shadow"), ("шадоу*", "shadow"),
)

# Stems that mark a "what changed" question (index.is_change_question). Deliberately narrow:
# "отличный" (excellent), "поменять" (to swap gear), "бафы" (buffs as a noun) are not changes.
CHANGE_RU = (r"изменени|изменил|изменял|изменен|поменял|нерф|бафнул|бафанул|апнул|ребаланс|"
             r"переработ|что нового|что нов\w* в|разниц|отлича|отличи[ея]|убрал|добавил|удалил|удален")

# Russian case/number endings tried after an exact (non-*) key fails: "ядах"/"яде" -> "яд",
# "экзу" -> "экз". Only for exact keys; "*" keys already accept any ending. "ем" is left out
# ("станем" is a verb, not "стан").
_ENDINGS = ("ами", "ями", "ам", "ям", "ах", "ях", "ов", "ев", "ом", "ой", "ей", "ою", "ею",
            "а", "я", "у", "ю", "е", "ы", "и")

_CYR = re.compile(r"[а-яё]", re.I)
_WORD = re.compile(r"[a-zа-яё0-9]+")


def _compile() -> list[tuple[tuple[str, ...], tuple[str, ...], int]]:
    out = []
    for key, en in _ENTRIES:
        stems = tuple(key.split())
        out.append((stems, tuple(en.split()), sum(len(s.rstrip("*!")) for s in stems)))
    return out


_COMPILED = _compile()


def size() -> int:
    """Number of glossary keys (a key is one spelling/slang form)."""
    return len(_ENTRIES)


def has_cyrillic(text: str) -> bool:
    return bool(_CYR.search(text or ""))


def _match(word: str, stem: str) -> bool:
    """`stem*` = prefix; `stem!` = this exact word only; plain = the word or the word plus a
    case ending (see _ENDINGS)."""
    if stem.endswith("*"):
        return word.startswith(stem[:-1])
    if stem.endswith("!"):
        return word == stem[:-1]
    return word == stem or (len(stem) >= 2 and word.startswith(stem) and word[len(stem):] in _ENDINGS)


def _scan(text: str) -> tuple[list[str], list[str]]:
    """(English terms of the glossary matches, Cyrillic words no glossary key consumed)."""
    words = _WORD.findall((text or "").lower().replace("ё", "е"))
    out: list[str] = []
    rest: list[str] = []
    i = 0
    while i < len(words):
        if not _CYR.search(words[i]):
            i += 1
            continue
        best = None
        for stems, en, weight in _COMPILED:
            n = len(stems)
            if (i + n <= len(words) and all(_match(words[i + k], stems[k]) for k in range(n))
                    and (best is None or (n, weight) > (len(best[0]), best[2]))):
                best = (stems, en, weight)
        if best is None:
            rest.append(words[i])
            i += 1
            continue
        for t in best[1]:
            if t not in out:
                out.append(t)
        i += len(best[0])
    return out, rest


def translate(text: str) -> list[str]:
    """English terms for the Russian words of `text`, in order, de-duplicated.

    Latin words are left to the English pipeline; Cyrillic words without a glossary entry are
    not translated (see untranslated: they still search Cyrillic aliases).
    """
    return _scan(text)[0]


# Russian function words and question chatter: never a name.
_RU_STOP = set("""а без бы был была были было быть в вам вас ваш весь во вообще вот все всё всего
всех вы где да даже для до его ее её если есть еще ещё же за зачем и из или им их к как какая
какие каким какой какую когда кто ли либо лучше между меня мне мной мог могу можно мой моя мы на
над надо наш не него нее неё нет ни них но ну о об однако он она они оно от очень по под после
при про раз разве с сам себе себя со так также такое там твой те тебе тем то тогда того тоже той
только том тот ту ты у уже хочу хотя чего чей чем через что чтобы чтоб чье чья эта эти это этот
я сейчас теперь вопрос подскажи подскажите скажи скажите пожалуйста норм нормально стоит стоить
лучший лучшая лучшее лучшие самый самая самое самые сколько скок почему зачем откуда куда""".split())


# Common verbs/adverbs of questions ("как работает", "что лучше взять", "сколько снижает").
_RU_STOP_PREFIX = ("работа", "работе", "дела", "сдела", "будет", "буду", "нужн", "брать", "взять", "возьм",
                   "кача", "прокач", "игра", "мож", "хоч", "хот", "скаж", "подска", "объясн", "понима",
                   "поним", "знаю", "знает", "сколь", "снижа", "повыша", "увелич", "уменьш", "получ",
                   "пишет", "говор", "счита", "думаю", "кажет", "вообщ", "сейчас", "теперь", "всегда",
                   "никогда", "иногда", "просто", "именно", "лучш", "хуже", "больш", "меньш", "новичк",
                   "новый", "новая", "новое", "новые", "нового", "главн", "обзор", "совет", "помоги",
                   "помощ", "стоит", "станет", "стал", "был", "есть", "нет", "сам", "свой", "свое",
                   "своя", "свои", "моего", "моей", "моих", "мои", "твоего", "этого", "этой", "этих",
                   "попаст", "попад", "найти", "найд", "пройти", "пройд", "убить", "убива", "открыт",
                   "открыв", "использ", "ставить", "постав", "собира", "собрат", "выбрат", "выбира")


def untranslated(text: str) -> list[str]:
    """Cyrillic words of `text` that no glossary key covers and that are not function words, as
    FTS prefix stems ("Циклона" -> "циклон", "Извлечение" -> "извлечен"): curated entries carry
    Russian aliases ("Вихрь клинков"), which only a Cyrillic term can match. Words of 3 letters
    or fewer are skipped (prepositions, particles)."""
    out: list[str] = []
    for w in _scan(text)[1]:
        if len(w) <= 3 or w in _RU_STOP or w.startswith(_RU_STOP_PREFIX):
            continue
        stem = w
        for end in sorted(_ENDINGS + ("ие", "ия", "ий", "ый", "ая", "ое", "ые", "ого", "ему"),
                          key=len, reverse=True):
            if len(w) - len(end) >= 4 and w.endswith(end):
                stem = w[:-len(end)]
                break
        if stem not in out:
            out.append(stem)
    return out
