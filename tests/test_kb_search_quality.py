"""Regressions from the A14 (KB retrieval quality) and A20 (mechanics coverage) audits:
release-step freshness, a version in the query as a boost (not digits), Russian word forms /
slang / bosses / mechanics, explicit notes for empty Russian searches, entity-based curated
supersession, changelog-free excerpts, compact poe1_traps, one confidence scale."""

import json
import shutil
from pathlib import Path

import pytest

from poe2mcp import config
from poe2mcp.kb import glossary, index, watch
from poe2mcp.kb.model import CONFIDENCES, Chunk, query_terms, query_version

FIX = Path(__file__).parent / "fixtures" / "kb"


def _point(tmp_path, monkeypatch, content_dir: Path, raw_dir: Path) -> None:
    monkeypatch.setattr(config, "CONTENT_DIR", content_dir)
    monkeypatch.setattr(config, "RAW_DIR", raw_dir)
    monkeypatch.setattr(config, "KB_DB", tmp_path / "kb.db")
    monkeypatch.setattr(config, "STATE_DB", tmp_path / "state.db")
    monkeypatch.setattr(config, "CACHE_DB", tmp_path / "cache.db")
    monkeypatch.setattr(index, "_last_stale_check", 0.0)
    monkeypatch.setattr(watch, "AUTO_CHECK", False)
    index.reindex()


@pytest.fixture
def kb_env(tmp_path, monkeypatch):
    shutil.copytree(FIX / "content_good", tmp_path / "content")
    shutil.copytree(FIX / "raw", tmp_path / "raw")
    _point(tmp_path, monkeypatch, tmp_path / "content", tmp_path / "raw")
    return tmp_path


@pytest.fixture(scope="module")
def real_kb(tmp_path_factory):
    """The shipped curated content (data/content), no raw dumps; built once for the module."""
    mp = pytest.MonkeyPatch()
    tmp = tmp_path_factory.mktemp("realkb")
    (tmp / "raw").mkdir()
    _point(tmp, mp, config.CONTENT_DIR, tmp / "raw")
    yield tmp
    mp.undo()


@pytest.fixture
def real(real_kb, monkeypatch):
    """Re-point config at the module index for each test (other fixtures may have moved it)."""
    monkeypatch.setattr(config, "CONTENT_DIR", config.CONTENT_DIR)
    monkeypatch.setattr(config, "RAW_DIR", real_kb / "raw")
    monkeypatch.setattr(config, "KB_DB", real_kb / "kb.db")
    monkeypatch.setattr(config, "STATE_DB", real_kb / "state.db")
    monkeypatch.setattr(config, "CACHE_DB", real_kb / "cache.db")
    monkeypatch.setattr(index, "_last_stale_check", 1e18)       # no stale re-check mid-test
    monkeypatch.setattr(watch, "AUTO_CHECK", False)
    return real_kb


def _mcp():
    from mcp.server.mcpserver import MCPServer

    from poe2mcp.tools import kb as kb_tools
    mcp = MCPServer(name="t")
    kb_tools.register(mcp)
    return mcp


async def _call(name, args):
    res = await _mcp().call_tool(name, args)
    assert not res.is_error, res.content
    sc = res.structured_content
    if sc is None:
        return json.loads(res.content[0].text)
    return sc["result"] if set(sc) == {"result"} else sc


def _size(out) -> int:
    return len(json.dumps(out, ensure_ascii=False, indent=2))


def _ids(rows) -> list[str]:
    return [r["id"].removeprefix("content:") for r in rows]


# --- A14-1: freshness by release step --------------------------------------------------------

def test_freshness_is_a_release_step_and_bare_minor_is_current():
    pats = ["0.4.0", "0.5.0", "0.5.1", "0.5.2b", "0.5.3", "0.5.4f", "0.5.5", "0.5.5c", "0.5.5h", "0.5",
            "1.0.0", "1.0", "", "any"]
    f = index._fresh_orders([Chunk(id=str(i), source_kind="wiki", title="t", text="x", patch=p)
                             for i, p in enumerate(pats)])
    # A verified curated "0.5" entry is not older than wiki text revised in 0.5.5h …
    assert f["0.5"] >= f["0.5.5h"] > f["0.5.0"]
    # … 1.0 is a real step above every 0.5.x (was 1.0 vs 0.944) …
    assert f["1.0"] - f["0.5.5h"] >= 0.4 and f["1.0"] >= f["1.0.0"]
    # … and an unknown patch is the minimum, below any dated release.
    assert f[""] == min(f.values()) and f[""] < f["0.4.0"]


# --- A14-5: a version in the query is a boost, not two digit terms ---------------------------

def test_version_in_query_is_not_split_into_digits():
    assert query_terms("откуда брать крит в 1.0") == ["critical"]
    assert query_version("откуда брать крит в 1.0") == "1.0"
    assert query_terms("1.0") == [] and query_version("1.0") == "1.0"
    assert query_version("what changed in 0.5.5h?") == "0.5.5h"
    assert query_version("2.5 metres radius") is None and query_version("1.25 * A") is None
    assert query_terms("5000") == ["5000"]                    # plain numbers keep old behaviour


def test_version_in_query_ranks_that_patch_first(real):
    top = _ids(index.search("что поменяли в ядах в 1.0", limit=3))
    assert top[0] == "p10-poison-changes", top
    crit = index.search("откуда брать крит в 1.0", limit=3)
    assert all(r["patch"].startswith("1.0") for r in crit), _ids(crit)


# --- A14-2/4/10, A20-1: Russian forms, slang, bosses, mechanics --------------------------------

@pytest.mark.parametrize("ru, en", [
    ("ядах", "poison"), ("яде", "poison"), ("ядами", "poison"),
    ("курс дивы к экзу", "exalted"), ("экзать кольцо", "exalted"), ("заэкзать", "exalted"),
    ("апнуть вейстоуны", "upgrade"), ("мапы", "map"),
    ("атзири", "atziri"), ("Атзири", "atziri"), ("Арбитр пепла", "ash"), ("ксешта", "xesht"),
    ("Король туманов", "mists"), ("бодах", "bodach"), ("симулякр", "simulacrum"),
    ("рекуп", "recoup"), ("экспозиция", "exposure"), ("руническая защита", "ward"),
    ("энергия мета-камней", "energy"), ("добивание", "culling"), ("комбо", "combo"),
    ("стихийные вливания", "infusion"), ("ошеломление", "daze"), ("пин", "pin"),
    ("электрокут", "electrocute"), ("в каком порядке считается урон", "order"),
])
def test_glossary_covers_forms_slang_bosses_and_mechanics(ru, en):
    assert en in glossary.translate(ru), (ru, glossary.translate(ru))


def test_glossary_false_friends_are_gone():
    assert "curse" not in glossary.translate("курс дивы к экзу")
    assert "map" not in glossary.translate("карточки гадалки")
    assert "divination" in glossary.translate("карточки гадалки")
    assert "starter" not in glossary.translate("где фармить на старте карт")
    assert glossary.translate("есть ли") == []                 # "ес" + ending must not fire
    assert "poison" not in glossary.translate("ядро души")
    assert "stun" not in glossary.translate("станем ли мы")    # verb, not "стан"


@pytest.mark.parametrize("q, want", [
    ("Как работает рекуп?", "mech-recoup"),
    ("Что делает экспозиция с сопротивлениями врага?", "mech-penetration-exposure"),
    ("Как работает руническая защита?", "mech-runic-ward"),
    ("Как работает энергия у мета-камней?", "mech-meta-energy"),
    ("Какой порог у добивания?", "mech-culling"),
    ("Как работает комбо?", "mech-combo"),
])
async def test_russian_mechanic_questions_find_the_mechanic(real, q, want):
    out = await _call("mechanics_explain", {"question": q})
    assert want in _ids(out["results"]), (q, _ids(out["results"]))


async def test_russian_boss_question_finds_atziri(real):
    out = await _call("kb_search", {"query": "как попасть к атзири и что с неё падает"})
    assert _ids(out["results"])[0] == "boss-atziri-red-queen"
    assert out["search_terms"] == ["atziri", "drop"]


# --- A14-3: explicit note instead of a bare empty result -------------------------------------

async def test_kb_search_explains_empty_russian_and_version_only_queries(kb_env):
    miss = await _call("kb_search", {"query": "абракадабра шмяк"})
    # Unknown Russian words are still searched as alias stems (FX5 #8), and shown as such.
    assert miss["count"] == 0 and "Retry in English" in miss["note"]
    assert miss["search_terms"] == ["абракадабр*", "шмяк*"]
    ver = await _call("kb_search", {"query": "что нового в 1.0"})
    assert ver["count"] == 0 and "patch_changes" in ver["note"] and ver["version_boost"] == "1.0"
    known = await _call("kb_search", {"query": "конверсия урона атзири"})
    assert known["search_terms"][:2] == ["conversion", "damage"]


# --- A14-6 / A20-13: supersession needs an entity, not shared tags / a mod line --------------

def _cur(eid, title, patch, tags, cat="mechanic", text=""):
    return {"id": f"content:{eid}", "source_kind": "wiki", "title": title, "patch": patch, "tags": tags,
            "category": cat, "text": text, "rev_timestamp": "", "extra": {}, "entities": []}


def test_shared_tags_do_not_supersede_but_same_entity_does():
    trap = _cur("trap-charm-manual", "Charms cannot be pressed manually", "0.5", ["charm", "belt", "slots"], "trap")
    slots = _cur("p10-charm-slots", "Max Charm slots 6 (was 3); belt implicit +1-2", "1.0", ["charm", "belt", "rune"])
    remnant = _cur("p05-052-remnant-rewards", "0.5.2: better Remnant rewards T14+, Necrotic Catalyst",
                   "0.5", ["remnant", "delirium", "expedition"], "farming")
    nerfs = _cur("p10-league-content-nerfs", "Runic modifier rarity cut; fewer Delirium Tablets", "1.0",
                 ["expedition", "runic", "delirium"], "farming")
    orb = _cur("craft-currency-fracturing-orb", "Fracturing Orb", "0.5", ["fracture", "fracturing"], "crafting")
    orb10 = _cur("p10-fracturing-orb-fracturable", "Fracturing Orb requires 4 fracturable modifiers", "1.0",
                 ["fracturing", "fracture", "desecrated"], "crafting")
    reforge = _cur("p10-reforging-fractured-mods", "Reforging: new material replaces mods with Fractured mods",
                   "1.0", ["reforging", "fractured", "fracture"], "crafting")
    pool = [trap, slots, remnant, nerfs, orb, orb10, reforge]
    index.mark_supersession(pool)
    assert "superseded_by" not in trap and "superseded_by" not in remnant
    assert orb["superseded_by"] == ["content:p10-fracturing-orb-fracturable"]


def test_mod_pool_line_does_not_supersede_the_mechanic():
    wiki = {"id": "wiki:Daze:0.0", "source_kind": "wiki", "title": "Daze", "patch": "0.5.0",
            "text": "Daze is a debuff.", "rev_timestamp": "2026-06-01T00:00:00Z", "tags": [], "entities": [],
            "extra": {}, "category": "mechanic"}
    note = {"id": "patch:1.0.0.md:Item Modifier & Jewel Changes:2", "source_kind": "patchnotes",
            "title": "Patch 1.0.0", "section": "Item Changes > Item Modifier & Jewel Changes", "patch": "1.0.0",
            "text": "- Chance to **Blind**, **Daze**, or inflict **Incision** on hit modifiers can no longer "
                    "appear on Jewels.\n- The **of Amanamu** modifier granting chance to Daze on hit can no "
                    "longer roll on Gloves.", "rev_timestamp": "2026-12-07T00:00:00Z", "tags": [],
            "entities": [], "extra": {}, "category": "patch"}
    real = dict(note, id="patch:1.0.0.md:Player Changes:9", section="Player Changes",
                text="- Daze now causes targets to receive 40% more Stun buildup.")
    index.mark_supersession([wiki, note, real])
    assert wiki["superseded_by"] == [real["id"]]


# --- A20-3: excerpts are definitions, not changelog lines --------------------------------------

_DAZE = ("Daze is a debuff which causes afflicted targets to receive 50% more Stun buildup.\n\n"
         "## Version history\nVersion 0.3.0:\n\n- (Passive tree) sources of Daze Buildup have been replaced "
         "with chance to Daze on Hit, with adjusted values.\n\nVersion 0.1.0:\n\n- Introduced to the game.")


def test_excerpt_prefers_definition_and_labels_history():
    assert index.excerpt(_DAZE, "What does daze do?").startswith("Daze is a debuff")
    assert index.excerpt(_DAZE, "daze buildup on hit").startswith("Daze is a debuff")
    hist = index.excerpt(_DAZE, "what changed for daze buildup sources")
    assert hist.startswith("Version 0.3.0: (Passive tree) sources of Daze Buildup")
    only = index.excerpt("Version 0.1.0:\n\n- Introduced to the game.", "hexproof")
    assert only == "Version 0.1.0: Introduced to the game."
    assert index.excerpt("File:Waystone icons.png|Version 0.5.0\n\nTiers: T1-T16.", "waystone tiers") == \
        "Tiers: T1-T16."


# --- A20-4 / A20-6 / A14-12: ranking of the right entry ---------------------------------------

async def test_damage_calculation_order_finds_increased_more_rule(real):
    out = await _call("mechanics_explain", {"question": "In what order are damage modifiers applied: "
                                                       "base, added, conversion, increased, more?"})
    assert {"mech-damage-calc-order", "mech-increased-more"} & set(_ids(out["results"])), _ids(out["results"])


async def test_mechanic_question_does_not_return_build_blurbs(real):
    out = await _call("mechanics_explain", {"question": "What is combo for monk skills?"})
    ids = _ids(out["results"])
    # The 1.0 rule leads (FX5 #7), right before the 0.5 rule it replaces; no build blurbs on top.
    assert ids[0] == "m10-combo-6s" and "mech-combo" in ids, ids
    assert not any(i.startswith(("arch-", "yt-")) for i in ids[:3]), ids


async def test_vendor_recipe_and_boss_name_rank_the_specific_entry(real):
    rec = await _call("kb_search", {"query": "vendor recipe for diamond jewel"})
    assert _ids(rec["results"])[0] in ("rcp-diamond-jewel", "cm-diamond-jewel")
    assert not any("poe1" in i for i in _ids(rec["results"])[:2])      # PoE1-recipe traps are context
    king = await _call("kb_search", {"query": "King in the Mists boss"})
    assert _ids(king["results"])[0] == "boss-king-in-the-mists"
    blk = await _call("mechanics_explain", {"question": "какой максимум шанса блока"})
    assert "mech-block" in _ids(blk["results"])[:2] + _ids(blk["poe1_traps"])


async def test_kb_search_stays_in_budget_with_crosslinked_entries(real):
    out = await _call("kb_search", {"query": "что изменили во фрактуре в 1.0"})
    assert _size(out) <= 2400 and len(out["results"]) >= 3


# --- A21-3 / A30-11: compact poe1_traps --------------------------------------------------------

async def test_poe1_traps_default_is_compact(real):
    out = await _call("poe1_traps", {})
    assert _size(out) < 6000 and out["count"] <= 20 and "more" in out
    assert set(out["traps"][0]) == {"id", "rule", "confidence"}
    clamp = await _call("poe1_traps", {"limit": -1})
    assert clamp["count"] == 1
    topic = await _call("poe1_traps", {"topic": "chaos orb"})
    assert _size(topic) < 6000 and "url" not in topic["traps"][0]
    full = await _call("poe1_traps", {"topic": "chaos orb", "detail": True, "limit": 2})
    assert "url" in full["traps"][0] and "poe1_belief_wrong" in full["traps"][0]


# --- A30-7: one confidence scale ---------------------------------------------------------------

async def test_kb_outputs_use_one_confidence_scale(kb_env):
    from poe2mcp.tools.kb import _brief, _conf
    assert _conf({"confidence": "game-files"}) == "unverified" and _conf({"confidence": "Likely"}) == "likely"
    out = await _call("mechanics_explain", {"question": "how does damage conversion work"})
    every = out["results"] + out["poe1_traps"] + out.get("newer_patch_notes", [])
    assert every and all(r["confidence"] in CONFIDENCES for r in every)
    row = index.search("damage conversion", limit=1)[0]
    assert _brief(row, "damage conversion")["confidence"] in CONFIDENCES
