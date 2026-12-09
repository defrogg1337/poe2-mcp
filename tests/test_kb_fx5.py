"""FX5-kb (round 4): short official hotfix posts, per-post files, listing pages, change-question
gating, glossary stems, patch_changes overview/subsystem/excerpts, verified-over-unverified,
1.0 entries replacing 0.5 rules, Russian aliases, wiki crawl pacing, blocked-network checks.
No network (respx / monkeypatched clients)."""

import copy
import json
import shutil
from pathlib import Path

import httpx
import pytest
import respx

from poe2mcp import config, http, ratelimit
from poe2mcp.kb import glossary, index, patchnotes, state, watch
from poe2mcp.ratelimit import Limiter
from poe2mcp.sources import SOURCES

FIX = Path(__file__).parent / "fixtures" / "kb"
REPO_OFFICIAL = Path(__file__).parent.parent / "data" / "raw" / "patchnotes" / "1.0.0.official.md"
API = "https://pathofexile2.com/internal-api/community/posts"
LISTING = json.loads((FIX / "poe2site_list_patch_notes.json").read_text(encoding="utf-8"))
P683 = LISTING["data"][0]


# --- helpers --------------------------------------------------------------------------------

def _doc(*bullets: str, para: str = "", link: str = "") -> dict:
    content = []
    if para:
        marks = [{"type": "link", "attrs": {"href": link}}] if link else []
        content.append({"type": "paragraph", "content": [{"type": "text", "text": para, "marks": marks}]})
    if bullets:
        content.append({"type": "bulletList", "content": [
            {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": b}]}]}
            for b in bullets]})
    return {"type": "doc", "content": content}


def _post(pid: int, title: str, doc: dict) -> dict:
    p = copy.deepcopy(P683)
    p.update(id=pid, title=title, content=doc, createTime="2026-12-12T10:00:00+00:00")
    return p


def _listing(*posts: dict, total_pages: int = 1, page: int = 1) -> dict:
    return {"data": list(posts), "meta": {"pagination": {"count": len(posts), "total": len(posts),
                                                         "currentPage": page, "perPage": 20,
                                                         "totalPages": total_pages}}}


def _net(monkeypatch):
    for src in ("ggg-site", "poe2site"):
        t = [0.0]

        async def fake_sleep(s, t=t):
            t[0] += s

        lim = Limiter(src, SOURCES[src].policies["forum"], clock=lambda t=t: t[0], sleep=fake_sleep)
        monkeypatch.setitem(ratelimit._LIMITERS, (src, "forum"), lim)
    monkeypatch.setattr(http, "_CLIENT", http.HttpClient(use_cache=False))


def _point(monkeypatch, tmp: Path, content: Path, raw: Path) -> None:
    monkeypatch.setattr(config, "CONTENT_DIR", content)
    monkeypatch.setattr(config, "RAW_DIR", raw)
    monkeypatch.setattr(config, "KB_DB", tmp / "kb.db")
    monkeypatch.setattr(config, "STATE_DB", tmp / "state.db")
    monkeypatch.setattr(config, "CACHE_DB", tmp / "cache.db")
    monkeypatch.setattr(watch, "AUTO_CHECK", False)


@pytest.fixture
def kb_env(tmp_path, monkeypatch):
    shutil.copytree(FIX / "content_good", tmp_path / "content")
    shutil.copytree(FIX / "raw", tmp_path / "raw")
    _point(monkeypatch, tmp_path, tmp_path / "content", tmp_path / "raw")
    monkeypatch.setattr(index, "_last_stale_check", 0.0)
    index.reindex()
    return tmp_path


def _forum_empty(mock):
    mock.get(url__regex=r".*pathofexile\.com/forum/view-forum/.*").mock(return_value=httpx.Response(404))


async def _call(name, args):
    from mcp.server.mcpserver import MCPServer

    from poe2mcp.tools import kb as kb_tools
    mcp = MCPServer(name="t")
    kb_tools.register(mcp)
    res = await mcp.call_tool(name, args)
    assert not res.is_error, res.content
    sc = res.structured_content
    if sc is None:
        return json.loads(res.content[0].text)
    return sc["result"] if set(sc) == {"result"} else sc


def _ids(rows):
    return [r["id"].removeprefix("content:") for r in rows]


# --- 1. short hotfix posts are notes; one bad post never fails the check -----------------------

def test_one_bullet_site_hotfix_is_saved(tmp_path):
    parsed = patchnotes.parse_site_json(_post(701, "1.0.0 Hotfix 3", _doc("Fixed an instance crash.")))
    r = patchnotes.save_site_post(parsed, tmp_path)
    assert r["written"] and r["version"] == "1.0.0-hotfix3" and r["path"] == "1.0.0-hotfix3.official.md"
    meta = patchnotes.read_md(tmp_path / r["path"])
    assert meta["site_post_id"] == "701" and not meta["pointer"] and "Fixed an instance crash." in meta["body"]
    two = patchnotes.parse_site_json(_post(702, "1.0.0b Patch Notes", _doc("Fixed a crash.", "Fixed a bug with Varric.")))
    assert patchnotes.save_site_post(two, tmp_path)["path"] == "1.0.0b.official.md"


def test_site_pointer_post_is_not_saved(tmp_path):
    parsed = patchnotes.parse_site_json(_post(
        705, "1.0.0 Patch Notes", _doc(para="The full patch notes are here.",
                                       link="https://pathofexile2.com/community/post/683")))
    with pytest.raises(patchnotes.SitePointer) as e:
        patchnotes.save_site_post(parsed, tmp_path)
    assert e.value.target == "https://pathofexile2.com/community/post/683"
    assert list(tmp_path.iterdir()) == []


async def test_check_ingests_short_hotfix_and_skips_bad_post_without_failing(kb_env, monkeypatch):
    _net(monkeypatch)
    listing = _listing(_post(701, "1.0.0 Hotfix 3", _doc("Fixed an instance crash when entering a castle.")),
                       _post(702, "1.0.0 Hotfix 2", {"type": "doc", "content": [{"type": "image"}]}),
                       P683)
    with respx.mock(assert_all_mocked=True) as mock:
        _forum_empty(mock)
        mock.get(API).mock(return_value=httpx.Response(200, json=listing))
        res = await watch.check_new_patches()
    assert res["ok"] and res["errors"] == [], res
    assert state.get("patch_last_check")["failures"] == 0
    assert set(res["new_versions"]) == {"1.0.0-hotfix3", "1.0.0"}
    assert res["skipped_posts"][0]["post_id"] == "702"
    notes = index.get_chunks("source_kind='patchnotes' AND patch='1.0.0-hotfix3'")
    assert notes and "instance crash" in notes[0]["text"] and notes[0]["confidence"] == "verified"
    assert not watch.check_due()                     # finished OK: no back-off retry in 30 min


# --- 2. per-post files, listing pages, no shrinking -----------------------------------------

def test_two_posts_with_same_version_keep_separate_files(tmp_path):
    full = patchnotes.parse_site_json(P683)
    upd = patchnotes.parse_site_json(_post(690, "1.0.0 Patch Notes Update", _doc(
        "Fixed a bug where Cyclone could not be used with Axes.", "Varric now sells more maps.",
        "Fixed a crash.")))
    assert patchnotes.save_site_post(full, tmp_path)["path"] == "1.0.0.official.md"
    assert patchnotes.save_site_post(upd, tmp_path)["path"] == "1.0.0.p690.official.md"
    # Every later check re-saves both: neither overwrites the other, nothing is rewritten.
    assert not patchnotes.save_site_post(upd, tmp_path)["written"]
    assert not patchnotes.save_site_post(full, tmp_path)["written"]
    assert patchnotes.read_md(tmp_path / "1.0.0.official.md")["site_post_id"] == "683"
    assert patchnotes.read_md(tmp_path / "1.0.0.p690.official.md")["site_post_id"] == "690"
    chunks, _ = patchnotes.load_chunks(tmp_path)
    assert {c.doc.rsplit("/", 1)[-1] for c in chunks} == {"1.0.0.official.md", "1.0.0.p690.official.md"}


def test_much_smaller_edit_never_replaces_saved_notes(tmp_path):
    full = patchnotes.parse_site_json(P683)
    patchnotes.save_site_post(full, tmp_path)
    before = (tmp_path / "1.0.0.official.md").read_text(encoding="utf-8")
    cut = patchnotes.parse_site_json(_post(683, P683["title"], _doc("Only one line survived the edit.")))
    r = patchnotes.save_site_post(cut, tmp_path)
    assert not r["written"] and "smaller" in r["reason"]
    assert (tmp_path / "1.0.0.official.md").read_text(encoding="utf-8") == before


async def test_listing_reads_further_pages_until_a_known_post(monkeypatch):
    _net(monkeypatch)
    pages = {1: _listing(_post(720, "1.0.1 Patch Notes", _doc("A change.")), total_pages=3, page=1),
             2: _listing(_post(710, "1.0.0c Patch Notes", _doc("B change.")), P683, total_pages=3, page=2),
             3: _listing(_post(600, "0.5.5 Patch Notes", _doc("C change.")), total_pages=3, page=3)}
    seen = []

    def page(request):
        n = int(request.url.params.get("page", "1"))
        seen.append(n)
        return httpx.Response(200, json=pages[n])

    with respx.mock(assert_all_mocked=True) as mock:
        mock.get(API).mock(side_effect=page)
        posts = await patchnotes.list_site_posts(known={"p2:683"})
        assert seen == [1, 2] and [p["id"] for p in posts] == ["720", "710", "683"]
        seen.clear()
        await patchnotes.list_site_posts(known={"p2:720"})
        assert seen == [1]                           # page 1 already holds a known post
        seen.clear()
        await patchnotes.list_site_posts(pages=3)    # kb_check_patches(pages=3) backfill
        assert seen == [1, 2, 3]


# --- 3. change questions and glossary stems -------------------------------------------------

@pytest.mark.parametrize("q, change", [
    ("best build for new players in 1.0", False),
    ("best way to farm divines in 1.0", False),
    ("new character league start 1.0", False),
    ("отличный билд на лигастарт 1.0", False),
    ("что поменять в билде в 1.0", False),
    ("бафы на ауры в 1.0", False),
    ("what changed for poison in 1.0", True),
    ("what's new in 1.0", True),
    ("new skills in 1.0", True),
    ("removed support gems 1.0", True),
    ("что изменили в яде в 1.0", True),
    ("что поменяли у тотемов в 1.0", True),
    ("чем отличается яд в 1.0", True),
])
def test_change_question(q, change):
    assert index.is_change_question(q) is change


@pytest.mark.parametrize("text, absent", [
    ("я считаю что яд лучше кровотечения", "calculation"),
    ("считается ли это атакой", "calculation"),
    ("в курсе ли ты как работает яд", "exchange"),
    ("падает fps в картах", "drop"),
])
def test_common_russian_words_do_not_become_terms(text, absent):
    assert absent not in glossary.translate(text)


@pytest.mark.parametrize("text, want", [
    ("как считается урон", "calculation"), ("курс дивы к экзу", "exchange"), ("какой курс", "exchange"),
    ("что падает с атзири", "drop"),
    ("экзпожур", "exposure"), ("экспозиция", "exposure"), ("вайт базы подбирать?", "white"),
    ("белые базы", "normal"), ("некротический яд", "necrotic"), ("армия теней", "shadow"),
    ("тень", "shadow"), ("перевыбирать пассивки", "respec"), ("ноды", "node"), ("осада замков", "siege"),
    ("замки", "castle"), ("какую фракцию выбрать", "faction"), ("Варрик", "varric"),
    ("командиры", "commander"), ("сокровищница", "treasury"), ("квесты", "quest"),
    ("интерлюдии", "interlude"), ("акт", "act"), ("в 5 акте", "act"), ("испытание сехем", "sekhema"),
    ("награды", "reward"), ("рыцарь", "knight"), ("мастер оружия", "master"), ("лазутчик", "infiltrator"),
    ("дуэлист", "duelist"), ("удаленные поддержки", "removed"),
])
def test_new_glossary_terms(text, want):
    assert want in glossary.translate(text), glossary.translate(text)


# --- the real KB with the official 1.0.0 notes ------------------------------------------------

@pytest.fixture(scope="module")
def real_off(tmp_path_factory):
    if not REPO_OFFICIAL.exists():
        pytest.skip("official 1.0.0 notes not saved in data/raw/patchnotes")
    mp = pytest.MonkeyPatch()
    tmp = tmp_path_factory.mktemp("realoff")
    (tmp / "raw" / "patchnotes").mkdir(parents=True)
    shutil.copy(REPO_OFFICIAL, tmp / "raw" / "patchnotes" / REPO_OFFICIAL.name)
    _point(mp, tmp, config.CONTENT_DIR, tmp / "raw")
    index.reindex()
    yield tmp
    mp.undo()


@pytest.fixture
def real(real_off, monkeypatch):
    _point(monkeypatch, real_off, config.CONTENT_DIR, real_off / "raw")
    monkeypatch.setattr(index, "_last_stale_check", 1e18)
    return real_off


@pytest.mark.parametrize("q", ["best build for new players in 1.0", "best way to farm divines in 1.0"])
def test_official_boost_only_for_change_questions(real, q):
    res = index.search(q, limit=5)
    assert not index.is_official_note(res[0]), [r["id"] for r in res]


def test_russian_excellent_build_is_not_a_change_question(real):
    res = index.search("отличный билд на лигастарт 1.0", limit=5)
    assert res[0]["id"] == "content:arch-1-0-starter-consensus", [r["id"] for r in res]


def test_unverified_preview_below_verified_entry_of_same_entity(real):
    ids = [r["id"] for r in index.search("what is Infiltrator", limit=8)]
    assert ids.index("content:p10c-infiltrator") < ids.index("content:arch-infiltrator"), ids


def test_verified_over_unverified_unit():
    def row(i, title, conf, score, tags):
        return {"id": f"content:{i}", "title": title, "confidence": conf, "score": score, "tags": tags,
                "extra": {}}
    u = row("arch-x", "Infiltrator (Shadow): preview kit", "unverified", 10.0, ["infiltrator", "shadow"])
    v = row("p10c-x", "Infiltrator ascendancy (Shadow, new in 1.0)", "verified", 6.0, ["infiltrator"])
    other = row("p10c-class", "Shadow class overview", "verified", 2.0, ["shadow"])
    index._verified_over_unverified([u, v, other])
    assert 2.0 < u["score"] < v["score"]


# --- 7. 1.0 entries replace 0.5 rules ---------------------------------------------------------

def test_replaced_ids_stop_at_the_sentence():
    text = ('- Replaces 0.5 rules in: mech-penetration-exposure ("default -20%"). trap-curse-limit-auras and '
            'hid-curse-level-gate still apply.')
    assert index._replaced_ids(text) == ["mech-penetration-exposure"]
    assert index._replaced_ids("- Replaces 0.5 rule in: mech-crit-check / mech-crit-damage-bonus (sources "
                               "only). See also p10-crit.") == ["mech-crit-check", "mech-crit-damage-bonus"]


def test_reindex_links_old_rules_to_1_0_entries(real):
    for old, new in (("mech-penetration-exposure", "m10-exposure-30"), ("mech-combo", "m10-combo-6s"),
                     ("mech-poison", "m10-poison-necrotic"), ("mech-charms", "m10-charm-slots"),
                     ("mech-ignite", "m10-ignite-duration"), ("mech-bleed", "m10-bleeding-magnitude")):
        row = index.get_chunks("id = ?", (f"content:{old}",))[0]
        assert f"content:{new}" in row["extra"]["superseded_by_newer"], (old, row["extra"])


@pytest.mark.parametrize("q, new, old, value", [
    ("how does exposure work", "m10-exposure-30", "mech-penetration-exposure", "-30%"),
    ("экспозиция сколько снижает резисты", "m10-exposure-30", "mech-penetration-exposure", "-30%"),
    ("how does combo work", "m10-combo-6s", "mech-combo", "6 s"),
])
async def test_mechanics_explain_surfaces_1_0_entry_and_flags_old_values(real, q, new, old, value):
    out = await _call("mechanics_explain", {"question": q})
    ids = _ids(out["results"])
    assert new in ids and old in ids and ids.index(new) < ids.index(old), ids
    newer = out["results"][ids.index(new)]
    assert value in (newer.get("summary") or "") + (newer.get("title") or ""), newer
    flagged = out["results"][ids.index(old)]
    assert flagged["outdated"].startswith("OUTDATED: patch 0.5") and new in flagged["outdated"]


async def test_how_does_decay_work_prefers_the_mechanic(real):
    out = await _call("kb_search", {"query": "how does decay work"})
    ids = _ids(out["results"])
    assert ids[0] == "m10-decay-debuff" and ids.index("m10-decay-debuff") < ids.index("g10-sup-decay"), ids


async def test_removed_supports_list_ranks_high(real):
    out = await _call("kb_search", {"query": "removed support gems 1.0", "limit": 5})
    assert "g10-chg-supports-removed-list" in _ids(out["results"])[:3], _ids(out["results"])


@pytest.mark.parametrize("q, want", [("Циклон", "g10-skill-cyclone"), ("Вихрь клинков", "g10-skill-blade-vortex"),
                                     ("Извлечение души", "g10-skill-soul-extraction")])
async def test_russian_gem_alias_found(real, q, want):
    out = await _call("kb_search", {"query": q})
    assert _ids(out["results"])[0] == want, out
    assert "note" not in out


# --- 4. patch_changes --------------------------------------------------------------------------

async def test_default_overview_leads_with_headline_sections(real):
    out = await _call("patch_changes", {"version": "1.0"})
    secs = [c.get("section") or "" for c in out["changes"]]
    assert secs[:2] == ["General", "The Complete Six-Act Campaign"], secs
    for want in ("Conquerors of Wraeclast League", "New Class: The Duelist", "New Class: The Shadow"):
        assert want in secs, secs
    assert not any(c["id"].startswith("content:") for c in out["changes"]), _ids(out["changes"])
    assert "Character creation" in out["changes"][0]["excerpt"] or "Early Access" in out["changes"][0]["excerpt"]


async def test_overview_folds_curated_duplicates(real):
    out = await _call("patch_changes", {"version": "1.0", "subsystem": "crafting", "limit": 30})
    ids = _ids(out["changes"])
    for a, b in (("craft-currency-fracturing-orb-1-0", "p10-fracturing-orb-fracturable"),
                 ("rcp-reforge-renamed-forgemaster-1-0", "p10-forgemaster-workbench")):
        assert not (a in ids and b in ids), ids
        kept = next(c for c in out["changes"] if c["id"].removeprefix("content:") in (a, b))
        assert {f"content:{a}", f"content:{b}"} - {kept["id"]} <= set(kept["duplicates"])


@pytest.mark.parametrize("query", ["Knight", "Knight ascendancy"])
async def test_subsystem_and_query_combine(real, query):
    out = await _call("patch_changes", {"version": "1.0", "subsystem": "ascendancy", "query": query})
    first = out["changes"][0]
    assert first["id"].startswith("patch:1.0.0.official.md:New Class: The Duelist")
    assert "New Ascendancy: The Knight" in first["excerpt"]
    for c in out["changes"]:
        text = json.dumps(c).lower()
        assert "knight" in text, c["id"]
        assert not any(s in (c.get("section") or "") for s in ("Titan", "Deadeye", "Witch Hunter", "Item Changes"))


@pytest.mark.parametrize("query, line", [("Ice Shot", "- Ice Shot:"), ("Rapid Attacks II", "- Rapid Attacks II:")])
async def test_excerpt_is_the_matching_bullet(real, query, line):
    out = await _call("patch_changes", {"version": "1.0", "query": query, "limit": 3})
    assert out["changes"][0]["excerpt"].startswith(line), out["changes"][0]


def test_excerpt_centres_on_the_phrase_line():
    text = ("- Escape Shot: Now deals more damage and shot cooldown is lower.\n"
            "- Ice Shot: Shards now fire 7 Projectiles at all levels.\n"
            "- Snipe: No change.")
    assert index.excerpt(text, "Ice Shot").startswith("- Ice Shot:")
    nested = "- Gemling Legionnaire: quality bonuses changed\n" + "".join(
        f"  - Skill number {i}: Now has {i}% more stuff than before in every way.\n" for i in range(15)
    ) + "  - Freezing Mark: Now has 20% increased effect.\n"
    ex = index.excerpt(nested, "Freezing Mark", max_chars=300)
    assert "Freezing Mark: Now has 20%" in ex and ex.startswith("- Gemling Legionnaire")


# --- 11. wiki crawl pacing, blocked-network runs ---------------------------------------------

async def test_wiki_api_paces_on_batch_budget(monkeypatch):
    from poe2mcp.kb import wiki
    seen = {}

    class Res:
        def json(self):
            return {"query": {}}

    class Client:
        async def get(self, *a, **kw):
            seen.update(kw)
            return Res()

    monkeypatch.setattr(wiki, "client", lambda: Client())
    await wiki._api({"action": "query"})
    assert seen["max_wait"] == ratelimit.BATCH_MAX_WAIT_S


async def test_network_blocked_run_is_not_recorded(kb_env, monkeypatch):
    async def blocked(*a, **kw):
        raise RuntimeError("audit: network blocked")

    monkeypatch.setattr(patchnotes, "list_threads", blocked)
    monkeypatch.setattr(patchnotes, "list_site_posts", blocked)
    res = await watch.check_new_patches()
    assert not res["ok"] and "not recorded" in res["note"]
    assert state.get("patch_last_check") is None


def test_index_rev_upgrade_rebuilds_once(kb_env):
    conn = index.connect()
    with conn:
        conn.execute("INSERT OR REPLACE INTO kb_meta(key, value) VALUES('index_rev', '1')")
    conn.close()
    assert index.ensure_fresh(force_check=True) is True
    assert index.ensure_fresh(force_check=True) is False
