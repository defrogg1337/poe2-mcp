"""GameRepo, offline ingest pipeline and gamedata MCP tools on a temporary game.db."""

import json
from pathlib import Path

import httpx
import pytest

from poe2mcp import config, db, http, server
from poe2mcp.data import patchwatch, schema
from poe2mcp.data.ingest import fetch, pipeline
from poe2mcp.data.repo import GameRepo, fts_query
from poe2mcp.tools import gamedata

FX = Path(__file__).parent / "fixtures" / "data"
TREE_SHA = "bd87e6512c92b868542eddfb1ba4ea8b6dc2da36"


@pytest.fixture
def game_db(tmp_path) -> Path:
    path = tmp_path / "game.db"
    conn = db.connect(path)
    schema.ensure(conn)
    pipeline.write_repoe(conn, FX / "repoe", FX / "pob-data", "0.5.5.10", "0.23.1")
    pipeline.write_tree(conn, FX / "tree", "0.5.5@bd87e65")
    pipeline.set_meta(conn, {"active_version": "0.5.5.10", "repoe_version": "0.5.5.10",
                             "tree_version": "0.5.5@bd87e65", "pob_data_version": "0.23.1",
                             "ingested_at": "2026-12-08T00:00:00+00:00", "sources_json": "{}"})
    conn.close()
    return path


@pytest.fixture
def repo(game_db):
    r = GameRepo(game_db)
    yield r
    r.close()


@pytest.fixture
def tools(game_db, tmp_path, monkeypatch):
    # No patch notes / kb.db: the tools must not pick up the machine's real 1.0 notes here.
    monkeypatch.setattr(config, "RAW_DIR", tmp_path / "no-raw")
    monkeypatch.setattr(config, "KB_DB", tmp_path / "no-kb.db")
    server.load_modules()
    gamedata.set_repo(GameRepo(game_db))
    yield
    gamedata.set_repo(None)


async def call(name: str, args: dict) -> dict:
    res = await server.mcp.call_tool(name, args)
    sc = getattr(res, "structured_content", None) or getattr(res, "structuredContent", None)
    if isinstance(sc, dict):
        return sc.get("result", sc) if set(sc) == {"result"} else sc
    if isinstance(res, tuple):                       # (content, structured) in some SDK versions
        return res[1].get("result", res[1])
    content = getattr(res, "content", res)
    return json.loads(content[0].text)


# --- repo ------------------------------------------------------------------------------------

def test_repo_base_and_mods_for_base(repo):
    b = repo.base("gold ring")
    assert b["id"] == "Metadata/Items/Rings/FourRing10" and b["tags"] == ["ring", "default"]
    assert b["implicits"] == ["RingImplicitItemFoundRarityIncrease1"]
    mods = repo.mods_for_base("Gold Ring")
    by_id = {m["id"]: m for m in mods}
    assert {m["generation_type"] for m in mods} <= {"prefix", "suffix"}
    assert by_id["IncreasedLife3"]["tier"] == 1 and by_id["IncreasedLife3"]["group"] == "IncreasedLife"
    assert by_id["Strength1"]["groups"] == ["Strength"]            # JSON decoded, suffix dropped
    assert "AbyssModRingAmanamuSuffixLifeLeechAmount" not in by_id
    des = repo.mods_for_base("Gold Ring", generation_types=("desecrated",))
    assert {m["pool"] for m in des} == {"desecrated"} and len(des) == 2
    low = repo.mods_for_base("Gold Ring", ilvl=10)
    assert all(m["required_level"] <= 10 for m in low) and "IncreasedLife3" not in {m["id"] for m in low}
    assert repo.mods_for_base("no such base") == []


def test_repo_lookups(repo):
    assert repo.mod("Strength3")["text"] == "+(13-16) to Strength"
    assert repo.gem("fireball")["name"] == "Fireball"
    assert repo.gem("Brutality")["support_category"] == "Brutality"      # via FTS
    assert repo.unique("andvarius")["base_name"] == "Gold Ring"
    assert repo.passive(18684)["name"] == "Avatar of Fire"
    assert repo.passive("avatar of fire")["kind"] == "keystone"
    assert repo.passive("18684")["id"] == 18684
    assert repo.currency("Chaos Orb")["stack_size"] == 20
    assert repo.stat_translation("additional_strength")["ids"] == ["additional_strength"]
    assert repo.meta()["active_version"] == "0.5.5.10"
    assert repo.estimated_weights("Strength1") == []


def test_repo_search_and_weights(repo):
    hits = repo.search("gold ring")
    assert hits[0]["kind"] == "base" and hits[0]["name"] == "Gold Ring"
    assert {h["kind"] for h in repo.search("chaos", kind="currency")} == {"currency"}
    assert repo.search("!!!") == []
    assert fts_query('fire "res') == '"fire"* "res"*'
    with repo.conn:
        repo.conn.execute("INSERT INTO mod_weights_estimated VALUES('Strength1','Ring',500,'poe2db','0.5','estimated','t')")
        repo.conn.execute("INSERT INTO mod_weights_estimated VALUES('Strength1','Amulet',9,'poe2db','0.5','estimated','t')")
    w = repo.weights_for_base(repo.base("Gold Ring"), ["Strength1", "Strength2"])
    assert set(w) == {"Strength1"} and w["Strength1"]["weight"] == 500


def test_reingest_is_idempotent(game_db):
    conn = db.connect(game_db)
    before = pipeline.table_counts(conn)
    pipeline.write_repoe(conn, FX / "repoe", FX / "pob-data", "0.5.5.10", "0.23.1")
    pipeline.write_tree(conn, FX / "tree", "0.5.5@bd87e65")
    assert pipeline.table_counts(conn) == before
    conn.close()


# --- offline end-to-end ingest (mock transport serving the fixtures) ----------------------------

class _NoLimit:
    async def acquire(self):
        return None

    def update_from_headers(self, headers):
        return None

    def penalize(self, seconds):
        return None


def _mock_upstream(repoe_version="0.5.5.10", tree_sha=TREE_SHA, pob_version="0.23.1", pob_down=False):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == fetch.REPOE_BASE:
            return httpx.Response(200, text=f"<title>RePoE - PoE2 version {repoe_version}</title>")
        if url == fetch.POB_DATA_BASE:
            return httpx.Response(200, text=f"<title>PoB data export - Path of Building PoE 2 v{pob_version}</title>")
        if pob_down and url.startswith(fetch.POB_DATA_BASE):
            return httpx.Response(404, text="mirror is being rebuilt")
        if url == fetch.POB_DATA_BASE + "Uniques/":
            return httpx.Response(200, text='<a href="./ring.json">x</a><a href="./ring.min.json">y</a>')
        if url in (fetch.TREE_FEED, fetch.DAT_SCHEMA_FEED):
            return httpx.Response(200, text=f"<feed><entry><id>Commit/{tree_sha}</id><title>0.5.5</title>"
                                            "<updated>2026-09-04T17:12:04Z</updated></entry></feed>")
        for base, root in ((fetch.REPOE_BASE, FX / "repoe"), (fetch.POB_DATA_BASE, FX / "pob-data")):
            if url.startswith(base):
                p = root / url[len(base):]
                if p.is_file():
                    return httpx.Response(200, content=p.read_bytes())
        if url == fetch.TREE_RAW.format(sha=tree_sha):
            return httpx.Response(200, content=(FX / "tree" / "data.json").read_bytes())
        return httpx.Response(404, text="not found")
    return handler


@pytest.fixture
def offline(monkeypatch, tmp_path):
    def install(**kw):
        monkeypatch.setattr(http, "_CLIENT", http.HttpClient(transport=httpx.MockTransport(_mock_upstream(**kw)),
                                                             use_cache=False))
    monkeypatch.setattr(http, "get_limiter", lambda *a, **k: _NoLimit())
    monkeypatch.setattr(config, "SNAPSHOT_DIR", tmp_path / "snapshots")
    install()
    return install


async def test_run_ingest_offline_then_up_to_date_and_patchwatch(offline, tmp_path):
    path = tmp_path / "g.db"
    res = await pipeline.run_ingest(path=path)
    assert res["errors"] == {}, res
    assert res["parts"]["repoe"]["status"] == "ingested" and res["tables"]["mods"] == 15
    assert res["tables"]["passive_nodes"] == 6 and res["tables"]["uniques"] == 3
    remap = res["parts"]["repoe"].get("weights_remap")           # weights package present -> remapped
    assert remap is None or "error" not in remap, remap
    assert (tmp_path / "snapshots" / "repoe" / "0.5.5.10" / "_manifest.json").is_file()
    meta = GameRepo(path).meta()
    assert meta["tree_version"] == "0.5.5@bd87e65" and meta["pob_data_version"] == "0.23.1"
    assert json.loads(meta["sources_json"])["tree"]["commit"] == TREE_SHA

    again = await pipeline.run_ingest(path=path)
    assert {p["status"] for p in again["parts"].values()} == {"up_to_date"}

    check = await patchwatch.check_updates(path)
    assert check["stale"] is False and check["errors"] == {}
    offline(repoe_version="0.5.5.11")
    check = await patchwatch.check_updates(path)
    assert check["stale_parts"] == ["repoe"]
    assert check["sources"]["repoe"] == {"current": "0.5.5.10", "latest": "0.5.5.11", "stale": True}


def _texts(path) -> int:
    return GameRepo(path).conn.execute("SELECT COUNT(*) FROM uniques WHERE mods_text_json != '[]'").fetchone()[0]


async def test_failed_pob_download_keeps_unique_texts_and_version(offline, tmp_path):
    import shutil
    path = tmp_path / "g.db"
    assert (await pipeline.run_ingest(path=path))["errors"] == {}
    before = _texts(path)
    assert before == 2                                           # Andvarius, Blackflame

    # 1. new pob version, mirror broken, previous snapshot on disk -> texts rebuilt from it
    offline(pob_version="0.24.0", pob_down=True)
    res = await pipeline.run_ingest(path=path, force=True)
    assert res["parts"]["repoe"]["status"] == "ingested" and "pob_data" in res["errors"]
    assert "0.23.1" in res["parts"]["repoe"]["pob_data_fallback"]
    assert _texts(path) == before and GameRepo(path).meta()["pob_data_version"] == "0.23.1"

    # 2. same, but no snapshot left -> the uniques table is kept as it is
    shutil.rmtree(tmp_path / "snapshots" / "pob-data")
    res = await pipeline.run_ingest(path=path, force=True)
    assert "kept" in res["parts"]["repoe"]["pob_data_fallback"]
    assert _texts(path) == before and GameRepo(path).meta()["pob_data_version"] == "0.23.1"
    assert GameRepo(path).unique("Andvarius")["base_name"] == "Gold Ring"

    # 3. mirror back: not "up_to_date" (the new version was never recorded) -> retried
    offline(pob_version="0.24.0")
    res = await pipeline.run_ingest(path=path)
    assert res["parts"]["repoe"]["status"] == "ingested" and res["errors"] == {}
    assert GameRepo(path).meta()["pob_data_version"] == "0.24.0" and _texts(path) == before


def test_remap_weights_rematches_every_source_and_keeps_sampled_patch(game_db):
    from poe2mcp.data.weights import craftofexile, store
    pages, _ = craftofexile.parse(craftofexile.decode(
        (Path(__file__).parent / "fixtures" / "weights" / "poec_data_trimmed.json").read_text(encoding="utf-8")))
    conn = db.connect(game_db)
    store.ensure(conn)
    store.save_pages(conn, craftofexile.SOURCE_ID, pages, "2026-12-08T00:00:00+00:00", replace_source=True)
    pipeline.set_meta(conn, {"active_version": "1.0.0.1"})         # a re-ingest of the next patch
    res = pipeline.remap_weights(conn)
    coe = res["sources"][craftofexile.SOURCE_ID]                   # Craft of Exile is re-matched too
    assert coe["match"]["matched"] >= 1 and coe["publish"]["published"] >= 1
    # sampled under 0.5.5.10 (game.db version at save time), not stamped with the new version
    assert coe["publish"]["sampled_patch"] == "0.5.5.10"
    assert res["stale"]["active_version"] == "1.0.0.1" and "only='weights'" in res["stale"]["hint"]
    assert {r[0] for r in conn.execute("SELECT DISTINCT sampled_patch FROM mod_weights_estimated")} == {"0.5.5.10"}
    conn.close()


def test_passive_overrides_listed_under_alternate_ascendancy(tmp_path):
    path = tmp_path / "g.db"
    conn = db.connect(path)
    schema.ensure(conn)
    src = tmp_path / "tree"
    src.mkdir()
    (src / "data.json").write_bytes((FX / "tree" / "overrides.json").read_bytes())
    pipeline.write_tree(conn, src, "0.5.5@x")
    conn.close()
    r = GameRepo(path)
    rows, total = r.passives(ascendancy="Abyssal Lich")
    assert total == 3 and {p["name"] for p in rows} == {"Rupture the Flesh", "Curse Area", "Eldritch Empowerment"}
    assert r.passive("Rupture the Flesh")["extra"]["replaces_name"] == "Rupture the Soul"
    assert r.search("Rupture the Flesh", kind="passive")[0]["ref_id"] == "390"
    r.close()


# --- MCP tools -----------------------------------------------------------------------------------

async def test_tool_game_lookup(tools):
    out = await call("game_lookup", {"query": "Gold Ring"})
    assert out["results"][0]["name"] == "Gold Ring" and out["patch"] == "0.5.5.10"
    assert out["results"][0]["implicits"] == ["(6-15)% increased Rarity of Items found"]
    out = await call("game_lookup", {"query": "strength", "kind": "mod"})
    strength = [r for r in out["results"] if r["id"].startswith("Strength")]
    assert len(strength) == 1 and strength[0]["more_tiers"] == 2       # ladder collapsed
    out = await call("game_lookup", {"query": "x", "kind": "nope"})
    assert "error" in out


async def test_tool_mods_for_base(tools):
    out = await call("mods_for_base", {"base": "Gold Ring"})
    groups = {g["group"]: g for g in out["groups"]}
    assert out["base"]["name"] == "Gold Ring" and out["mods_total"] == 8
    assert groups["IncreasedLife"]["best"]["tier"] == 1 and groups["IncreasedLife"]["tiers"] == 3
    assert groups["IncreasedLife"]["best"]["text"] == "+(30-39) to maximum Life"
    assert "ladder" not in groups["IncreasedLife"] and "id" not in groups["IncreasedLife"]["best"]
    out = await call("mods_for_base", {"base": "Gold Ring", "group": "life", "ilvl": 10})
    assert len(out["groups"]) == 1                                     # only the matching group
    first = out["groups"][0]
    assert first["group"] == "IncreasedLife" and [t["ilvl"] for t in first["ladder"]] == [6, 1]
    out = await call("mods_for_base", {"base": "Gold Ring", "generation_type": "desecrated"})
    assert {g["gen"] for g in out["groups"]} == {"desecrated suffix"}
    out = await call("mods_for_base", {"base": "Golld Rnig"})
    assert "error" in out


async def test_tool_mods_for_base_filters(tools):
    out = await call("mods_for_base", {"base": "Gold Ring", "group": "increasedlife"})   # exact, any case
    assert [g["group"] for g in out["groups"]] == ["IncreasedLife"]
    assert [t["tier"] for t in out["groups"][0]["ladder"]] == [1, 2, 3]
    assert len(json.dumps(out)) < 2000
    out = await call("mods_for_base", {"base": "Gold Ring", "query": "resist"})
    assert [g["group"] for g in out["groups"]] == ["FireResistance"] and "ladder" not in out["groups"][0]
    out = await call("mods_for_base", {"base": "Gold Ring", "query": "fire resistance", "generation_type": "suffix"})
    assert [g["group"] for g in out["groups"]] == ["FireResistance"]
    out = await call("mods_for_base", {"base": "Gold Ring", "group": "nosuchgroup"})
    assert out["groups"] == [] and "IncreasedLife" in out["hint"]
    out = await call("mods_for_base", {"base": "Gold Ring", "group": "IncreasedLife", "detail": True})
    assert out["groups"][0]["ladder"][0]["id"] == "IncreasedLife3" and out["base"]["id"].endswith("FourRing10")
    out = await call("mods_for_base", {"base": "gold rin"})
    assert out["resolved_from"] == "gold rin" and out["base"]["name"] == "Gold Ring"
    with pytest.raises(Exception):                                     # strict args: no silent ignore
        await call("mods_for_base", {"base": "Gold Ring", "filter": "life"})


async def test_tool_details(tools):
    g = await call("gem_info", {"name": "Fireball", "level": 20})
    assert g["levels"]["20"]["costs"] == {"Mana": 104} and g["type"] == "active"
    assert g["matched_by"] == "name" and "requirements" not in g
    assert "requirements" in await call("gem_info", {"name": "Fireball", "detail": True})
    p = await call("passive_info", {"name": "Avatar of Fire"})
    assert p["kind"] == "keystone" and p["neighbours"] == ["Attribute"] and p["matched_by"] == "name"
    p = await call("passive_info", {"name": "18684", "detail": True})
    assert p["matched_by"] == "id" and p["neighbours"] == [{"id": 27296, "name": "Attribute"}]
    u = await call("unique_info", {"name": "Blackflame"})
    assert u["implicits"] == ["+(7-13)% to Chaos Resistance"] and u["meta"]["variant"] == "Current"
    assert u["explicits"][0] == "(15-30)% increased Mana Regeneration Rate" and "base_properties" not in u
    s = await call("data_status", {"check_remote": False})
    assert s["repoe_version"] == "0.5.5.10" and s["counts"]["mods"] == 15 and "hint" not in s


async def test_tool_passive_list(tools):
    out = await call("passive_info", {"kind": "keystone"})
    assert out["total"] == 1 and out["nodes"] == [
        {"name": "Avatar of Fire", "id": 18684, "effect": "75% of Damage Converted to Fire Damage; Deal no Non-Fire Damage"}]
    assert (await call("passive_info", {"name": "keystones"}))["nodes"][0]["name"] == "Avatar of Fire"
    out = await call("passive_info", {"kind": "ascendancy"})
    assert [n["name"] for n in out["nodes"]] == ["Heat of the Forge", "Fire Damage"]
    assert out["nodes"][0]["asc"] == "Smith of Kitava" and out["nodes"][0]["kind"] == "notable"
    out = await call("passive_info", {"kind": "notable"})                 # main tree only
    assert out["total"] == 0
    out = await call("passive_info", {"query": "fire", "ascendancy": "smith", "limit": 1})
    assert out["total"] == 2 and len(out["nodes"]) == 1 and out["truncated"]
    out = await call("passive_info", {"query": "fire damage", "detail": True})
    assert {n["name"] for n in out["nodes"]} == {"Avatar of Fire", "Fire Damage"} and "stats" in out["nodes"][0]
    assert "error" in await call("passive_info", {"kind": "bogus"})
    assert "error" in await call("passive_info", {})
    fuzzy = await call("passive_info", {"name": "Avatar Fire"})
    assert fuzzy["name"] == "Avatar of Fire" and fuzzy["matched_by"] == "fuzzy"


async def test_tool_unique_list_and_cleanup(tools, repo):
    out = await call("unique_info", {"item_class": "Rings"})
    assert out["total"] == 2 and [u["name"] for u in out["uniques"]] == ["Andvarius", "Blackflame"]
    assert out["uniques"][0] == {"name": "Andvarius", "base": "Gold Ring",
                                 "mods": "(50-70)% increased Rarity of Items found; +10 to Dexterity; "
                                         "-20% to all Elemental Resistances"}
    out = await call("unique_info", {"query": "ignite"})
    assert [u["name"] for u in out["uniques"]] == ["Blackflame"] and out["uniques"][0]["class"] == "Ring"
    out = await call("unique_info", {"item_class": "Ring", "detail": True, "limit": 1})
    assert out["uniques"][0]["implicits"] == ["(6-15)% increased Rarity of Items found"] and out["truncated"]
    out = await call("unique_info", {"item_class": "Wand"})
    assert "error" in out and "Ring" in out["classes"]
    assert "error" in await call("unique_info", {})
    with repo.conn:                                    # PoB variant bookkeeping + signed ranges
        repo.conn.execute(
            "UPDATE uniques SET mods_text_json=? WHERE id='Andvarius'",
            (json.dumps(["Variant: Pre 0.4.0", "Variant: Current", "(6-15)% increased Rarity of Items found",
                         "(-25-25)% reduced Rarity of Items found", "+(-40-40)% to Fire Resistance"]),))
    u = await call("unique_info", {"name": "Andvarius"})
    assert u["explicits"] == ["(-25 to 25)% reduced Rarity of Items found", "+(-40 to 40)% to Fire Resistance"]


async def test_tool_game_lookup_miss_points_to_kb(tools, monkeypatch, tmp_path):
    from poe2mcp.kb import index
    kb_path = tmp_path / "kb.db"
    conn = index.connect(kb_path)
    with conn:
        conn.execute("INSERT INTO chunks(id, source_kind, authority_rank, title, section, text, url, patch,"
                     " patch_order, confidence, rev_timestamp, category, tags, entities, doc, extra)"
                     " VALUES('content:boss-x','guide',3,'Arbiter of Ash (Burning Monolith)','boss','t','',"
                     "'0.5',1,'verified','', 'boss','','','content/farming/bosses.yaml','{}')")
    conn.close()
    monkeypatch.setattr(config, "KB_DB", kb_path)
    out = await call("game_lookup", {"query": "Arbiter of Ash"})
    assert out["total"] == 0 and "kb_search" in out["hint"] and "boss_readiness" in out["hint"]
    assert out["kb_matches"] == [{"title": "Arbiter of Ash (Burning Monolith)", "category": "boss", "patch": "0.5"}]
    monkeypatch.setattr(config, "KB_DB", tmp_path / "missing.db")      # no kb -> hint only
    out = await call("game_lookup", {"query": "Arbiter of Ash"})
    assert "kb_matches" not in out and "kb_search" in out["hint"]
    assert not (tmp_path / "missing.db").exists()
    out = await call("game_lookup", {"query": "ring", "limit": 99})
    assert out["note"] == "limit capped at 30"


async def test_tools_on_empty_db_hint_refresh(tmp_path):
    server.load_modules()
    gamedata.set_repo(GameRepo(tmp_path / "empty.db"))
    try:
        assert "data_refresh" in (await call("game_lookup", {"query": "ring"}))["error"]
        assert "data_refresh" in (await call("mods_for_base", {"base": "Gold Ring"}))["error"]
        assert "data_refresh" in (await call("data_status", {"check_remote": False}))["hint"]
        assert "data_refresh()" in (await call("data_refresh", {"only": "weights"}))["error"]
        assert "weights" in (await call("data_refresh", {"only": "bogus"}))["error"]
    finally:
        gamedata.set_repo(None)


def test_readiness_hints_for_other_tools(tmp_path, repo, monkeypatch):
    from poe2mcp.data.repo import EMPTY_HINT, empty_db_hint, weights_hint
    empty = GameRepo(tmp_path / "empty.db")
    assert empty_db_hint(empty) == EMPTY_HINT and weights_hint(empty) is None
    empty.close()
    monkeypatch.setattr(config, "GAME_DB", tmp_path / "missing.db")
    assert empty_db_hint() == EMPTY_HINT and not (tmp_path / "missing.db").exists()
    assert empty_db_hint(repo) is None
    assert "only='weights'" in weights_hint(repo)                    # filled game.db, no weights
    with repo.conn:
        repo.conn.execute("INSERT INTO mod_weights_estimated VALUES('Strength1','Ring',500,'poe2db',"
                          "'0.5.5.10','estimated','t')")
    assert weights_hint(repo) is None
    with repo.conn:
        repo.conn.execute("UPDATE meta SET value='1.0.0.1' WHERE key='active_version'")
    assert "sampled for patch 0.5.5.10" in weights_hint(repo)


async def test_tool_gem_costs_status_weights_and_alt_uniques(tools, repo):
    g = await call("gem_info", {"name": "Brutality I"})
    assert g["costs_all_levels"] == {"cost_multiplier": 120}
    s = await call("data_status", {"check_remote": False})
    assert s["weights"]["published"] == 0 and "only='weights'" in s["weights"]["hint"]
    out = await call("mods_for_base", {"base": "Gold Ring", "group": "IncreasedLife"})
    assert "only='weights'" in out["weights_hint"]
    with repo.conn:
        repo.conn.execute("UPDATE uniques SET meta_json=? WHERE id='Andvarius'", (json.dumps(
            {"alt_variants": ["Life"], "alt_variant_mods": ["+(-40-40)% to Fire Resistance", "x"]}),))
    u = await call("unique_info", {"name": "Andvarius"})
    assert u["alt_variant_mods"] == ["+(-40 to 40)% to Fire Resistance", "x"] and "Life" in u["variable_mods_note"]
    assert "alt_variant_mods" not in u["meta"]


# --- game data older than the official notes of a newer release (1.0 vs 0.5) -----------------

_NOTES_10 = """# Path of Exile 2 patch notes 1.0.0

- Version: 1.0.0
- Source URL: https://pathofexile2.com/community/post/683
- Source: official pathofexile2.com patch notes forum (post 683), parsed by poe2mcp
Thread title: Content Update 1.0.0
Post date (ISO): 2026-12-08T01:14:23Z

---

## New Class: The Shadow

- New Ascendancy: The Assassin
- New Ascendancy: The Infiltrator
- New Skill: Fire Trap.

## Unique Items

- New Unique item: Requiem.
- Rebalanced Unique item: Blackflame.
  - Now has 20-30% increased Mana Regeneration Rate (previously 15-30%).
- Reworked Unique item: Aerisvane's Wings.
  - Has been renamed to Pledge of Absolution.
  - Now grants 8-14% increased Attack Speed (previously 5-10%).
- Rebalanced Unique item: The Last Lament
  - Requiem no longer has a mana cost.

## Skill Changes

- Fireball: Now deals 10% more damage (previously 5%).
- Mirage Archer: Has been renamed to Projected Mirage. Now has 20% Increased Reservation Efficiency (previously 40%).

## Support Gem Changes

- Fire Penetration: Can no longer be obtained, existing items have been converted into the new Elemental Penetration Support.
"""

_SRC = '[{url: "https://pathofexile2.com/community/post/683", kind: patchnotes, date: "2026-12-08"}]'
_CONTENT_10 = f"""- id: g10-skill-new-trap-gems
  title: "Cluster, Concussive, Fire Trap ... (new 1.0 Shadow trap skills; names only)"
  category: build
  patch: "1.0"
  confidence: verified
  sources: {_SRC}
  summary: "Eight new trap skills in 1.0; the notes give names only."
  details: "- Names only."
  aliases: ["Cluster Trap", "Fire Trap", "Poison Trap"]
  tags: [new-trap-gems, shadow, new-skill]
- id: p10c-infiltrator
  title: "Infiltrator ascendancy (Shadow, new in 1.0)"
  category: build
  patch: "1.0"
  confidence: verified
  sources: {_SRC}
  summary: "Official 1.0.0: 'New Ascendancy: The Infiltrator', the second Shadow Ascendancy."
  details: "- Nodes come with the 1.0 tree."
  tags: [infiltrator, shadow, ascendancy, new-ascendancy, "1.0", nodes]
- id: p10u-new-uniques-names-only
  title: "New 1.0 unique items (3): official notes give only their names"
  category: build
  patch: "1.0"
  confidence: verified
  sources: {_SRC}
  summary: "New uniques Requiem, Abyssus and Agnar: names only."
  details: "- Requiem is also the skill of The Last Lament."
  aliases: ["Requiem", "Abyssus", "Agnar", "Aegis Aurora", "Kaom's Roots"]
  tags: [unique, new-unique]
- id: p10u-aerisvanes-wings
  title: "Aerisvane's Wings (1.0 reworked): renamed Pledge of Absolution"
  category: build
  patch: "1.0"
  confidence: verified
  sources: {_SRC}
  summary: "Renamed Pledge of Absolution; 8-14% increased Attack Speed (was 5-10%)."
  details: "- Official lines quoted."
  aliases: ["Aerisvane's Wings", "Pledge of Absolution"]
  tags: [unique, rework, gloves]
"""


def _add_gem(conn, gid: str, name: str, extra: dict, levels: dict | None = None, desc: str = "") -> None:
    conn.execute("INSERT INTO gems(id, name, is_support, tags_json, description, requirements_json, levels_json,"
                 " support_category, game_version, extra_json) VALUES(?,?,0,'[]',?,'{}',?,NULL,'0.5.5.10',?)",
                 (gid, name, desc, json.dumps(levels or {"1": {}, "20": {}}), json.dumps(extra)))
    conn.execute("INSERT INTO game_fts(kind, ref_id, name, text) VALUES('gem',?,?,?)", (gid, name, desc))


def _add_unique(conn, name: str, mods: list[str], cls: str = "Sceptre") -> None:
    conn.execute("INSERT INTO uniques(id, name, base_name, item_class, mods_text_json, game_version,"
                 " implicits_json, meta_json) VALUES(?,?,?,?,?,'0.5.5.10','[]','{}')",
                 (name, name, "Some Base", cls, json.dumps(mods)))
    conn.execute("INSERT INTO game_fts(kind, ref_id, name, text) VALUES('unique',?,?,?)", (name, name, " ".join(mods)))


@pytest.fixture
def tools_10(game_db, tmp_path, monkeypatch):
    """Game data 0.5.5.10 + saved official 1.0.0 notes + curated 1.0 entries in a tmp kb.db."""
    from poe2mcp.kb import index, watch
    conn = db.connect(game_db)
    with conn:
        _add_gem(conn, "PurityOfFire", "Purity of Fire", {"gem_type": "active", "types": [
            "Buff", "HasReservation", "Aura", "Persistent"], "static_costs": None})
        _add_gem(conn, "HeraldOfIce", "Herald of Ice", {"gem_type": "active", "types": ["Buff", "HasReservation"],
                                                         "static_costs": {"reservations": {"spirit": 30}}})
        _add_gem(conn, "SkeletalWarrior", "Skeletal Warrior", {"gem_type": "active", "types": ["Minion", "HasReservation"]},
                 {"1": {"reservations": {"spirit": 60}}, "20": {"reservations": {"spirit": 20}}})
        _add_gem(conn, "RuzhansTrap", "Ruzhan's Trap", {"gem_type": "active", "types": []}, desc="fire trap runes")
        _add_gem(conn, "FirePenetration1", "Fire Penetration I", {"gem_type": "support", "types": [],
                                                                  "static_costs": {"cost_multiplier": 120}})
        _add_gem(conn, "MirageArcher", "Mirage Archer", {"gem_type": "active", "types": ["HasReservation"],
                                                          "static_costs": {"reservations": {"spirit": 60}}})
        _add_unique(conn, "Sacred Flame", ["Grants Skill: Level (1-20) Purity of Fire", "Gain 40% of Damage as Extra Fire"])
        _add_unique(conn, "Guiding Palm of the Heart", ["Grants Skill: Level (1-20) Purity of Fire"])
        _add_unique(conn, "Fire Sigil", ["Grants Skill: Level (1-20) Vaal Impurity of Fire"])
        _add_unique(conn, "The Last Lament", ["Grants Skill: Level 20 Requiem", "Requiem deals cold damage"], "Crossbow")
        _add_unique(conn, "Aerisvane's Wings", ["(5-10)% increased Attack Speed"], "Gloves")
    conn.close()
    c, raw = tmp_path / "content", tmp_path / "raw"
    (c / "patch").mkdir(parents=True)
    (c / "patch" / "1.0_test.yaml").write_text(_CONTENT_10, encoding="utf-8")
    (raw / "patchnotes").mkdir(parents=True)
    (raw / "patchnotes" / "1.0.0.official.md").write_text(_NOTES_10, encoding="utf-8")
    for k, v in (("CONTENT_DIR", c), ("RAW_DIR", raw), ("KB_DB", tmp_path / "kb.db"),
                 ("STATE_DB", tmp_path / "state.db"), ("CACHE_DB", tmp_path / "cache.db")):
        monkeypatch.setattr(config, k, v)
    monkeypatch.setattr(index, "_last_stale_check", 0.0)
    monkeypatch.setattr(watch, "AUTO_CHECK", False)
    index.reindex()
    server.load_modules()
    gamedata.set_repo(GameRepo(game_db))
    yield
    gamedata.set_repo(None)


async def test_gem_info_spirit_reservation_or_why_not(tools_10):
    p = await call("gem_info", {"name": "Purity of Fire"})
    assert "spirit_reservation" not in p and p["granted_by"] == ["Guiding Palm of the Heart", "Sacred Flame"]
    assert "no Spirit reservation value" in p["spirit_note"] and "Sacred Flame" in p["spirit_note"]
    assert (await call("gem_info", {"name": "Herald of Ice"}))["spirit_reservation"] == 30
    assert (await call("gem_info", {"name": "Skeletal Warrior"}))["spirit_reservation"] == {"1": 60, "20": 20}
    assert "spirit_note" not in await call("gem_info", {"name": "Fireball"})       # not a reservation skill


async def test_gem_info_new_removed_renamed_in_1_0(tools_10):
    t = await call("gem_info", {"name": "Fire Trap"})               # not the fuzzy Ruzhan's Trap
    assert t["in_game_data"] is False and t["kb"][0]["id"] == "g10-skill-new-trap-gems"
    assert t["closest_in_game_data"]["name"] == "Ruzhan's Trap" and "different gem" in t["closest_in_game_data"]["note"]
    assert t["official"]["lines"] == ["[New Class: The Shadow] New Skill: Fire Trap."] and t["patch"] == "1.0"
    fp = await call("gem_info", {"name": "Fire Penetration"})
    assert fp["name"] == "Fire Penetration I" and fp["removed_in_1_0"].startswith("Fire Penetration: Can no longer")
    ma = await call("gem_info", {"name": "Mirage Archer"})
    assert ma["renamed_in_1_0"] == "Projected Mirage" and ma["spirit_reservation"] == 60
    assert ma["changed_in_1_0"]["was_now"] == ["20% Increased Reservation Efficiency (was 40%)"]
    fb = await call("gem_info", {"name": "Fireball"})
    assert fb["changed_in_1_0"]["lines"] == ["[Skill Changes] Fireball: Now deals 10% more damage (previously 5%)."]
    assert fb["patch"] == "0.5.5.10" and "0.5.5.10" in fb["changed_in_1_0"]["note"]
    assert (await call("gem_info", {"name": "Brutality I"})).get("changed_in_1_0") is None


async def test_unique_info_1_0_changes_new_and_renamed(tools_10):
    req = await call("unique_info", {"name": "Requiem"})            # was: The Last Lament (fuzzy)
    assert req["in_game_data"] is False and req["kb"][0]["id"] == "p10u-new-uniques-names-only"
    assert req["closest_in_game_data"]["name"] == "The Last Lament"
    assert req["official"]["lines"][0] == "[Unique Items] New Unique item: Requiem."
    bf = await call("unique_info", {"name": "Blackflame"})
    assert bf["explicits"][0] == "(15-30)% increased Mana Regeneration Rate"      # 0.5 data kept
    assert bf["changed_in_1_0"]["lines"][0] == "[Unique Items] Rebalanced Unique item: Blackflame."
    assert bf["changed_in_1_0"]["was_now"] == ["20-30% increased Mana Regeneration Rate (was 15-30%)"]
    assert bf["changed_in_1_0"]["url"] == "https://pathofexile2.com/community/post/683"
    pl = await call("unique_info", {"name": "Pledge of Absolution"})
    assert pl["name"] == "Aerisvane's Wings" and pl["matched_by"] == "renamed"
    assert pl["renamed_in_1_0"] == "Pledge of Absolution" and pl["changed_in_1_0"]["kb"][0]["id"] == "p10u-aerisvanes-wings"
    ll = await call("unique_info", {"name": "The Last Lament"})
    assert ll["changed_in_1_0"]["lines"][1] == "[Unique Items] Requiem no longer has a mana cost."
    assert (await call("unique_info", {"name": "Andvarius"})).get("changed_in_1_0") is None


async def test_passive_info_new_1_0_ascendancy(tools_10):
    inf = await call("passive_info", {"name": "Infiltrator"})
    assert inf["in_game_data"] is False and inf["kb"][0]["id"] == "p10c-infiltrator"
    assert inf["official"]["lines"] == ["[New Class: The Shadow] New Ascendancy: The Infiltrator"]
    lst = await call("passive_info", {"ascendancy": "Infiltrator"})
    assert lst["in_game_data"] is False and "not in the installed game data" in lst["status"]
    asn = await call("passive_info", {"ascendancy": "Assassin"})    # in the notes, no curated entry
    assert asn["in_game_data"] is False and "kb" not in asn
    assert asn["official"]["lines"] == ["[New Class: The Shadow] New Ascendancy: The Assassin"]
    assert (await call("passive_info", {"ascendancy": "Bogus Class"}))["total"] == 0
    ok = await call("passive_info", {"name": "Avatar of Fire"})
    assert ok["kind"] == "keystone" and "changed_in_1_0" not in ok


async def test_data_status_says_game_data_lacks_1_0(tools_10):
    s = await call("data_status", {"check_remote": False})
    m = s["missing_1_0"]
    assert m["game_data"] == "0.5.5.10" and m["official_notes"] == "1.0"
    assert "NOT in game data" in m["note"] and "data_refresh()" in m["when_upstream_updates"]
    assert s["hint"] == "Game data predates 1.0: see missing_1_0."


async def test_no_release_annotations_without_newer_notes(tools):
    assert "missing_1_0" not in await call("data_status", {"check_remote": False})
    g = await call("gem_info", {"name": "Fireball"})
    assert not any(k.startswith(("changed_in", "removed_in")) for k in g)
    t = await call("gem_info", {"name": "Fire Trap"})
    assert "error" in t and t["error"] == "unknown gem 'Fire Trap'"
