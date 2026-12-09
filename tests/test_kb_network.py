"""Real-network smoke tests (deselected by default; run with `uv run pytest -m network`).
One request to the wiki api.php and one to the patch-notes forum, within their budgets."""

import pytest

from poe2mcp.kb import patchnotes, wiki


@pytest.mark.network
async def test_wiki_api_returns_wikitext():
    data = await wiki._api({"action": "query", "prop": "revisions", "rvprop": "content|timestamp",
                            "rvslots": "main", "titles": "Armour"}, cache_ttl=0)
    rev = data["query"]["pages"][0]["revisions"][0]
    assert rev["timestamp"].startswith("20") and "armour" in rev["slots"]["main"]["content"].lower()


@pytest.mark.network
async def test_forum_lists_patch_threads():
    threads = await patchnotes.list_threads(pages=1, forums=patchnotes.FORUMS[:1])
    assert threads and any(t.version for t in threads)
