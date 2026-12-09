"""readiness_status (R4-S15): one compact patch-day view with a fix per stale component."""

import json
from datetime import date
from pathlib import Path

import pytest

from poe2mcp import db
from poe2mcp import patch as P
from poe2mcp.data import bosses, patchwatch, schema
from poe2mcp.data.ingest import pipeline
from poe2mcp.data.repo import GameRepo
from poe2mcp.kb import patchnotes, state
from poe2mcp.pob import setup
from poe2mcp.prices import api, settings
from poe2mcp.tools import gamedata, meta
from poe2mcp.trade import client as tc

FX = Path(__file__).parent / "fixtures" / "data"


@pytest.fixture
def game_db(tmp_path):
    path = tmp_path / "game.db"
    conn = db.connect(path)
    schema.ensure(conn)
    pipeline.write_repoe(conn, FX / "repoe", FX / "pob-data", "0.5.5.10", "0.23.1")
    pipeline.write_tree(conn, FX / "tree", "0.5.5@bd87e65")
    pipeline.set_meta(conn, {"active_version": "0.5.5.10", "repoe_version": "0.5.5.10",
                             "tree_version": "0.5.5@bd87e65", "pob_data_version": "0.23.1",
                             "ingested_at": "2026-12-08T00:00:00+00:00", "sources_json": "{}"})
    conn.close()
    gamedata.set_repo(GameRepo(path))
    yield path
    gamedata.set_repo(None)


@pytest.fixture
def world(game_db, tmp_path, monkeypatch):
    """Pre-launch state: upstream RePoE has moved, PoB engine has an update, only permanent
    leagues listed, patch check ok 1 h ago."""
    calls = {"remote": 0}

    async def check_updates(path=None):
        calls["remote"] += 1
        return {"sources": {"repoe": {"current": "0.5.5.10", "latest": "1.0.0.1", "stale": True},
                            "pob_data": {"current": "0.23.1", "latest": "0.23.1", "stale": False},
                            "tree": {"current": "0.5.5@bd87e65", "latest": "0.5.5@bd87e65",
                                     "stale": False}},
                "stale_parts": ["repoe"], "errors": {}, "stale": True}

    async def check_pob_update():
        calls["remote"] += 1
        return {"active": "v0.23.1", "latest": "v0.24.0", "update_available": True,
                "installed": ["v0.23.1"]}

    async def ninja_leagues():
        calls["remote"] += 1
        return [{"name": "Standard"}, {"name": "Hardcore", "hardcore": True}]

    async def trade_leagues():
        calls["remote"] += 1
        return [{"id": "Standard"}, {"id": "Hardcore"}]

    kb_state = {"patch_last_check": {"at": "x", "ok": True, "epoch": 0.0, "failures": 0},
                "wiki_last_crawl": None}
    import time
    kb_state["patch_last_check"]["epoch"] = time.time() - 3600
    boss_file = tmp_path / "bosses.yaml"
    boss_file.write_text('- id: boss-x\n  patch: "0.5"\n  life:\n    - monster: "X"\n'
                         '      patch: "0.5.5"\n', encoding="utf-8")

    monkeypatch.setattr(patchwatch, "check_updates", check_updates)
    monkeypatch.setattr(setup, "check_pob_update", check_pob_update)
    monkeypatch.setattr(setup, "active", lambda: {"tag": "v0.23.1"})
    monkeypatch.setattr(api, "leagues", ninja_leagues)
    monkeypatch.setattr(settings, "get", lambda key, default=None: None)
    monkeypatch.setattr(tc, "leagues", trade_leagues)
    monkeypatch.setattr(state, "get", lambda key, default=None: kb_state.get(key, default))
    monkeypatch.setattr(patchnotes, "official_versions", lambda directory=None: ["0.5.5", "1.0.0"])
    monkeypatch.setattr(bosses, "BOSSES_YAML", boss_file)
    monkeypatch.setattr(P, "live_patch", lambda today=None: ("0.5", "2026-05-29"))
    monkeypatch.setattr(meta, "_today", lambda: date(2026, 12, 8))
    return {"calls": calls, "kb_state": kb_state}


def _size(out) -> int:
    return len(json.dumps(out, ensure_ascii=False))


async def test_one_view_names_each_stale_part_and_its_fix(world):
    out = await meta.readiness(check_remote=True)
    p = out["parts"]
    assert set(p) == {"game_data", "pob_data_mirror", "pob_engine", "weights", "bosses",
                      "kb_patch_notes", "wiki", "leagues", "craft_rules"}
    assert p["game_data"]["status"] == "stale" and p["game_data"]["fix"] == "data_refresh()"
    assert "repoe 1.0.0.1" in p["game_data"]["now"]
    # The two "PoB" things are named apart and give their own verdicts.
    assert p["pob_data_mirror"]["status"] == "ok"
    assert p["pob_data_mirror"]["now"].startswith("PoB data (RePoE mirror) 0.23.1")
    assert p["pob_engine"] == {**p["pob_engine"], "status": "stale",
                               "now": "PoB engine v0.23.1, latest v0.24.0"}
    assert "pob_update(apply=true)" in p["pob_engine"]["fix"]
    assert p["weights"]["status"] == "missing" and "only='weights'" in p["weights"]["fix"]
    # Boss data matches the installed game, but new game data is upstream: refresh after it.
    assert p["bosses"]["status"] == "waiting" and "poe2mcp.data.bosses refresh" in p["bosses"]["fix"]
    assert p["kb_patch_notes"]["status"] == "ok" and "1.0 notes present" in p["kb_patch_notes"]["now"]
    assert p["wiki"]["status"] == "optional" and "crawl-wiki-incremental" in p["wiki"]["fix"]
    assert p["leagues"]["status"] == "waiting"
    assert "poe.ninja lists the new league" in p["leagues"]["note"]
    assert p["craft_rules"]["status"] == "ok" and "1.0: pre-release" in p["craft_rules"]["now"]
    assert out["launch"] == "1.0 launches 2026-12-11 (in 3 d)"
    assert out["summary"] == "3 to fix now: game_data, pob_engine, weights"
    assert _size(out) <= meta.READY_MAX_CHARS


async def test_local_only_makes_no_remote_calls(world):
    out = await meta.readiness(check_remote=False)
    assert world["calls"]["remote"] == 0
    p = out["parts"]
    assert p["game_data"]["status"] == "unchecked"
    assert p["pob_engine"] == {"status": "unchecked", "now": "PoB engine v0.23.1"}
    assert p["leagues"]["status"] == "unchecked"
    assert p["bosses"]["status"] == "ok"                         # game 0.5.5 = boss data 0.5.5


async def test_after_launch_without_a_season_league_is_stale(world, monkeypatch):
    monkeypatch.setattr(meta, "_today", lambda: date(2026, 12, 12))
    out = await meta.readiness(check_remote=True)
    assert out["parts"]["leagues"]["status"] == "stale"
    assert out["launch"] == "no announced launch ahead"


async def test_failed_patch_check_from_blocked_network_is_labelled(world):
    world["kb_state"]["patch_last_check"].update(ok=False, error="audit: network blocked")
    out = await meta.readiness(check_remote=False)
    kb = out["parts"]["kb_patch_notes"]
    assert kb["status"] == "stale" and kb["fix"] == "kb_check_patches()"
    assert "network blocked" in kb["note"]


async def test_one_broken_subsystem_does_not_hide_the_others(world, monkeypatch):
    def boom(directory=None):
        raise OSError("disk gone")
    monkeypatch.setattr(patchnotes, "official_versions", boom)
    out = await meta.readiness(check_remote=True)
    assert out["parts"]["kb_patch_notes"]["status"] == "unknown"
    assert "disk gone" in out["parts"]["kb_patch_notes"]["now"]
    assert out["parts"]["pob_engine"]["status"] == "stale"
    assert "kb_patch_notes" in out["summary"]


def test_weights_rows():
    st = {"active_version": "1.0.0.1", "published": 14000, "by_source": {"poe2db": {"0.5.5.10": 1}},
          "stale": True, "stale_patches": ["0.5.5.10"]}
    assert meta._weights(st, False)["status"] == "stale"
    ok = {"active_version": "0.5.5.10", "published": 10, "by_source": {"poe2db": {"0.5.5.10": 10}},
          "stale": False}
    assert meta._weights(ok, False)["status"] == "ok"
    assert meta._weights(ok, True)["status"] == "waiting"        # re-crawl after the data refresh


def test_fit_keeps_the_view_under_budget():
    long = "x" * 400
    out = {"date": "d", "launch": "l", "summary": "s", "legend": meta.LEGEND, "patch_day_order": "o",
           "parts": {f"p{i}": {"status": "stale", "now": long, "fix": "f", "note": long}
                     for i in range(9)}}
    assert _size(meta._fit(out)) <= meta.READY_MAX_CHARS
    assert all(r["fix"] == "f" for r in out["parts"].values())   # fixes are never dropped


async def test_registered_as_tool(world):
    from poe2mcp import server

    server.load_modules()
    tools = {t.name for t in await server.mcp.list_tools()}
    assert "readiness_status" in tools
