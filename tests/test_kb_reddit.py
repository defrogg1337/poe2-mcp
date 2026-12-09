import json
from pathlib import Path

from poe2mcp.kb import reddit_import

FIX = Path(__file__).parent / "fixtures" / "kb" / "raw" / "reddit"


def test_listing_json():
    chunks = reddit_import.parse_reddit_json(json.loads((FIX / "top.json").read_text(encoding="utf-8")))
    assert len(chunks) == 2
    c = chunks[0]
    assert c.source_kind == "reddit" and c.authority_rank == 1 and c.confidence == "unverified"
    assert c.url == "https://www.reddit.com/r/PathOfExile2/comments/1nabc12/psa_damage_conversion_in_poe2_is_twostep_tested/"
    assert "two-step & not additive" in c.text                     # html entities decoded
    assert c.rev_timestamp == "2025-09-11T14:13:20Z"
    assert c.section == "r/pathofexile2 [Discussion]"
    assert chunks[1].text == "Link: https://example.com/some-tool"  # removed selftext


def test_thread_json_keeps_top_comments_only():
    data = json.loads((FIX / "thread_1nabc12.json").read_text(encoding="utf-8"))
    (c,) = reddit_import.parse_reddit_json(data)
    assert "(410 pts) Matches the wiki" in c.text
    assert "(95 pts) And over-conversion" in c.text                 # nested reply included
    assert "[deleted]" not in c.text and "first" not in c.text      # deleted / low score dropped


def test_load_dedupes_and_prefers_thread_with_comments(tmp_path):
    chunks, errors = reddit_import.load_chunks(FIX)
    assert not errors
    post = [c for c in chunks if c.id.startswith("reddit:1nabc12")]
    assert len(post) == 1 and "Top comments" in post[0].text
    (tmp_path / "bad.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "other.json").write_text('{"kind": "t2", "data": {}}', encoding="utf-8")
    _, errs = reddit_import.load_chunks(tmp_path)
    assert {e["file"] for e in errs} == {"raw/reddit/bad.json", "raw/reddit/other.json"}
