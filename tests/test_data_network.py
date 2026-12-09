"""Real-network smoke test of the full ingest (uv run pytest -m network)."""

import pytest

from poe2mcp.data.ingest import pipeline
from poe2mcp.data.repo import GameRepo


@pytest.mark.network
async def test_full_ingest_real_upstream(tmp_path):
    path = tmp_path / "game.db"
    res = await pipeline.run_ingest(path=path)
    assert res["errors"] == {}, res
    t = res["tables"]
    assert t["mods"] > 10000 and t["base_items"] > 3000 and t["passive_nodes"] > 4000
    assert t["gems"] > 500 and t["uniques"] > 300 and t["currency_items"] > 300
    r = GameRepo(path)
    try:
        assert r.base("Gold Ring")["item_class"] == "Ring"
        assert any(m["group"] == "IncreasedLife" for m in r.mods_for_base("Gold Ring"))
        assert r.meta()["repoe_version"]
    finally:
        r.close()
