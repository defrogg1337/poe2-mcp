"""build_load / build_rank_supports output: the optimistic-config flag (R3 findings)."""

import json

import pytest

from poe2mcp import server
from poe2mcp.tools import build as build_tools

WARN = "FullDPS rests on optimistic config: demonFormStacks=100 (default 10: -67.5%); see config_assumptions"


class FakeEngine:
    def __init__(self, optimistic: bool, fail_summary: bool = False):
        self.optimistic, self.fail_summary = optimistic, fail_summary

    async def load(self, source, name=None):
        return {"build_id": "b1", "stats": {"FullDPS": 6_650_000}, "warnings": ["Your unreserved Spirit is negative"]}

    async def summary(self, build_id, detail=False):
        if self.fail_summary:
            raise TimeoutError("PoB took too long")
        return {"build_id": build_id, "config_assumptions": {"optimistic_config": self.optimistic},
                "warnings": ["Your unreserved Spirit is negative"] + ([WARN] if self.optimistic else [])}

    async def rank_supports(self, *args):
        return {"build_id": "b1", "metric": "FullDPS", "base": 6_650_000, "ranked": [{"name": "X", "pct": 19.7}]}


async def call(name: str, args: dict) -> dict:
    res = await server.mcp.call_tool(name, args)
    assert not res.is_error, res.content
    sc = res.structured_content
    if sc is None:
        return json.loads(res.content[0].text)
    return sc.get("result", sc) if set(sc) == {"result"} else sc


@pytest.fixture
def fake(monkeypatch):
    server.load_modules()

    def use(**kw):
        monkeypatch.setattr(build_tools, "engine", lambda: FakeEngine(**kw))
    return use


async def test_build_load_flags_optimistic_config(fake):
    fake(optimistic=True)
    out = await call("build_load", {"source": "x"})
    assert out["optimistic_config"] is True
    assert out["warnings"] == ["Your unreserved Spirit is negative", WARN]      # one line, as in build_summary
    fake(optimistic=False)
    out = await call("build_load", {"source": "x"})
    assert out["optimistic_config"] is False and len(out["warnings"]) == 1
    # The config check failing must not fail the load.
    fake(optimistic=True, fail_summary=True)
    out = await call("build_load", {"source": "x"})
    assert out["build_id"] == "b1" and "optimistic_config" not in out


async def test_rank_supports_notes_optimistic_basis(fake):
    fake(optimistic=True)
    out = await call("build_rank_supports", {"build_id": "b1"})
    assert "optimistic config" in out["metric_basis"] and "FullDPS 6650000" in out["metric_basis"]
    fake(optimistic=False)
    assert "metric_basis" not in await call("build_rank_supports", {"build_id": "b1"})


async def test_build_load_account_errors_are_readable(monkeypatch, tmp_path):
    """account:<character> without a login gives the login hint, not a tool crash (A18-goals-1)."""
    from poe2mcp.account import api as account_api
    from poe2mcp.pob.engine import PobEngine

    async def not_logged_in(name):
        raise account_api.NotLoggedIn("not logged in: ask the user to run `uv run python -m poe2mcp.cli login`")

    server.load_modules()
    monkeypatch.setattr(account_api, "get_character", not_logged_in)
    monkeypatch.setattr(build_tools, "engine", lambda: PobEngine(db_path=tmp_path / "s.db"))
    out = await call("build_load", {"source": "account:MyWitch"})
    assert "MyWitch" in out["error"] and "cli login" in out["error"]
    out = await call("build_load", {"source": "account:"})
    assert "character name" in out["error"]


def test_flags_leave_errors_alone():
    assert build_tools.flag_load({"error": "bad"}, True, WARN) == {"error": "bad"}
    assert build_tools.flag_rank_supports({"error": "bad"}, True) == {"error": "bad"}
