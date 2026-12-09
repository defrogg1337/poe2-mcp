"""A15-patchnotes fixes: pointer posts, official-vs-mirror guard, heading hierarchy, subsystems,
pathofexile2.com handling, calendar dates. No network (respx)."""

from pathlib import Path

import httpx
import pytest
import respx

from poe2mcp import http, ratelimit
from poe2mcp.kb import patchnotes
from poe2mcp.ratelimit import Limiter
from poe2mcp.sources import SOURCES

FIX = Path(__file__).parent / "fixtures" / "kb"
REPO_MIRROR = Path(__file__).parent.parent / "data" / "raw" / "patchnotes" / "1.0.0.md"
POST_URL = "https://pathofexile2.com/community/post/683"

_MIRROR_HEAD = ("# Path of Exile 2 patch notes 1.0.0\n\n- Version: 1.0.0\n"
                "- Date (per mirror): 2026-12-07; launch 2026-12-11\n"
                "- Source URL: https://github.com/example/mirror\n"
                "- Source status: UNOFFICIAL MIRROR.\n\n---\n")


def _mirror(n_sections: int = 30) -> str:
    body = "".join(f"\n## Section {i} Changes\n\n" + "".join(
        f"- Mirror change number {i}-{j} with enough words to count as a real bullet line.\n" for j in range(8))
        for i in range(n_sections))
    return _MIRROR_HEAD + body


_POINTER_MD = ("# Path of Exile 2 patch notes 1.0.0\n\n- Version: 1.0.0\n"
               "- Source URL: https://www.pathofexile.com/forum/view-thread/4023062#p26917640\n"
               "- Source: official pathofexile.com forum (Early Access Patch Notes), parsed by poe2mcp\n"
               "Thread title: Content Update 1.0.0 — Path of Exile 2: Full Release\n"
               "Post date (ISO): 2026-12-08T04:49:05Z\n\n---\n\n"
               "We've just posted the 1.0.0 Full Release Patch Notes on the new Path of Exile 2 Patch Notes Forum!\n\n"
               " You will find all Path of Exile 2 Patch Notes posted at this location going forward.\n")


def _official(name_suffix: str, n: int, source: str = "official pathofexile2.com patch notes forum") -> str:
    url = POST_URL if "pathofexile2" in source else "https://www.pathofexile.com/forum/view-thread/1"
    return (f"# Path of Exile 2 patch notes 1.0.0\n\n- Version: 1.0.0\n- Source URL: {url}\n- Source: {source}\n"
            "Thread title: 1.0.0 Patch Notes\nPost date (ISO): 2026-12-08T05:00:00Z\n\n---\n\n## Skill Changes\n\n"
            + "".join(f"- Official {name_suffix} change {j} with plenty of words in this bullet line.\n"
                      for j in range(n)))


# --- pointer detection ----------------------------------------------------------------------

def test_pointer_thread_is_detected_from_real_page():
    d = patchnotes.parse_thread((FIX / "thread_4023062_pointer.html").read_bytes())
    assert d["title"].startswith("Content Update 1.0.0")
    assert patchnotes.pointer_target(d["markdown"], d["links"]) == POST_URL
    assert f"]({POST_URL})" in d["markdown"]                 # link kept in the saved text
    rich = patchnotes.parse_thread((FIX / "thread_4006357.html").read_bytes())
    assert patchnotes.pointer_target(rich["markdown"], rich["links"]) is None


async def test_fetch_thread_does_not_save_pointer(tmp_path, monkeypatch):
    _fast_limiter(monkeypatch, "ggg-site")
    monkeypatch.setattr(http, "_CLIENT", http.HttpClient(use_cache=False))
    d = tmp_path / "patchnotes"
    d.mkdir()
    (d / "1.0.0.md").write_text(_mirror(), encoding="utf-8")
    with respx.mock(assert_all_mocked=True) as mock:
        mock.get("https://www.pathofexile.com/forum/view-thread/4023062").mock(
            return_value=httpx.Response(200, content=(FIX / "thread_4023062_pointer.html").read_bytes()))
        r = await patchnotes.fetch_thread("4023062", directory=d)
    assert r["pointer"] == POST_URL and r["version"] == "1.0.0" and not r["written"]
    assert sorted(p.name for p in d.iterdir()) == ["1.0.0.md"]


# --- official vs mirror guard ---------------------------------------------------------------

def _versions_docs(d: Path) -> tuple[set[str], list[str]]:
    chunks, _ = patchnotes.load_chunks(d)
    return {c.doc.rsplit("/", 1)[-1] for c in chunks if c.patch == "1.0.0"}, patchnotes.official_versions(d)


def test_saved_pointer_never_replaces_mirror(tmp_path):
    (tmp_path / "1.0.0.md").write_text(_mirror(), encoding="utf-8")
    (tmp_path / "1.0.0.forum.md").write_text(_POINTER_MD, encoding="utf-8")   # what the old code wrote
    docs, official = _versions_docs(tmp_path)
    assert docs == {"1.0.0.md"} and official == []
    assert [p["file"] for p in patchnotes.pointer_files(tmp_path)] == ["1.0.0.forum.md"]
    chunks, _ = patchnotes.load_chunks(tmp_path)
    assert len(chunks) >= 30


def test_stub_official_is_indexed_next_to_mirror_not_instead(tmp_path):
    (tmp_path / "1.0.0.md").write_text(_mirror(), encoding="utf-8")
    (tmp_path / "1.0.0.forum.md").write_text(_official("stub", 4, "official pathofexile.com forum"), encoding="utf-8")
    docs, official = _versions_docs(tmp_path)
    assert docs == {"1.0.0.md", "1.0.0.forum.md"} and official == []


def test_full_official_post_wins_over_mirror_and_forum_parse(tmp_path):
    (tmp_path / "1.0.0.md").write_text(_mirror(), encoding="utf-8")
    (tmp_path / "1.0.0.forum.md").write_text(_official("forum", 200, "official pathofexile.com forum"),
                                             encoding="utf-8")
    (tmp_path / "1.0.0.official.md").write_text(_official("site", 200), encoding="utf-8")
    docs, official = _versions_docs(tmp_path)
    assert docs == {"1.0.0.official.md"} and official == ["1.0.0"]
    meta = patchnotes.read_md(tmp_path / "1.0.0.official.md")
    assert not meta["unofficial"] and meta["site_post_id"] == "683" and not meta["pointer"]


def test_release_dates_ignore_mirror_date_and_pointers(tmp_path):
    (tmp_path / "1.0.0.md").write_text(_mirror(), encoding="utf-8")
    (tmp_path / "1.0.0.forum.md").write_text(_POINTER_MD, encoding="utf-8")
    rel = patchnotes.release_dates(tmp_path)
    assert rel["1.0.0"].date().isoformat() == "2026-12-11"           # launch, not the mirror's 12-07
    (tmp_path / "1.0.0.md").write_text(_MIRROR_HEAD.replace("; launch 2026-12-11", "") + "- x\n",
                                       encoding="utf-8")
    assert "1.0.0" not in patchnotes.release_dates(tmp_path)


# --- subsystems and heading hierarchy -------------------------------------------------------

@pytest.mark.parametrize("heading, expected", [
    ("Passive Skill Tree Changes", "passives"),
    ("Gemling Legionnaire — Advanced Thaumaturgy Quality Updates", "ascendancy"),
    ("Oracle", "ascendancy"), ("Acolyte of Chayula", "ascendancy"), ("Blood Mage", "ascendancy"),
    ("Ritualist", "ascendancy"), ("Ascendancy Changes", "ascendancy"),
    ("Support Changes", "supports"), ("Support Gem Changes", "supports"),
    ("Skill Changes", "skills"), ("Unique Item Changes", "uniques"), ("Item Changes", "items"),
    ("Bug Fixes", "bugfix"), ("Player Changes", "player"), ("Endgame Changes", "endgame"),
    ("The Conquerors of Wraeclast League", "league"), ("Ritual Changes", "league"),
])
def test_subsystem_of(heading, expected):
    assert patchnotes.subsystem_of(heading) == expected


_NESTED = ("# Content Update 1.0.0 — Path of Exile 2 Full Launch\n\n"
           "## Ascendancy Changes\n\n### Oracle\n\n- Oracle's Unseen Path now grants more things to you.\n\n"
           "## Passive Skill Tree Changes\n\n- Added new notable passives around the Templar area.\n\n"
           "## Skill Changes\n\n- Fireball now deals more damage at all gem levels.\n\n"
           "### Gemling Legionnaire — Advanced Thaumaturgy\n\n- Quality now grants attribute bonuses.\n\n"
           "## Item Changes\n\n### Weapon & Base Type Changes\n\n#### Spears\n\n- Spears have higher base damage.\n\n"
           "**Currency**\n\n- Fracturing Orb now requires 4 modifiers on the item.\n")


def test_sub_headings_keep_parent_and_classify():
    meta = {"file": "1.0.0.md", "version": "1.0.0", "body": _NESTED, "unofficial": False,
            "url": "", "posted": "", "thread_title": ""}
    by = {c.section: c for c in patchnotes.chunk_patchnote(meta)}
    assert set(by) == {"Ascendancy Changes > Oracle", "Passive Skill Tree Changes", "Skill Changes",
                       "Skill Changes > Gemling Legionnaire — Advanced Thaumaturgy",
                       "Item Changes > Weapon & Base Type Changes > Spears",
                       "Item Changes > Weapon & Base Type Changes > Spears > Currency"}
    assert by["Ascendancy Changes > Oracle"].extra["subsystem"] == "ascendancy"
    assert by["Passive Skill Tree Changes"].extra["subsystem"] == "passives"
    gem = by["Skill Changes > Gemling Legionnaire — Advanced Thaumaturgy"]
    assert gem.extra["subsystem"] == "skills" and "ascendancy" in gem.tags     # findable under both
    assert by["Item Changes > Weapon & Base Type Changes > Spears"].extra["subsystem"] == "items"


def test_forum_html_keeps_heading_levels():
    html = ('<table class="forumPostListTable"><tr class="staff"><td><div class="content">'
            '<h2>Ascendancy Changes</h2><h3>Oracle</h3><ul><li>Oracle line one is long enough.</li></ul>'
            '</div></td></tr></table>')
    md = patchnotes.parse_thread(html)["markdown"]
    assert "## Ascendancy Changes" in md and "### Oracle" in md


@pytest.mark.skipif(not REPO_MIRROR.exists(), reason="repo 1.0 mirror not present")
def test_real_mirror_passives_and_ascendancy_sections():
    chunks = patchnotes.chunk_patchnote(patchnotes.read_md(REPO_MIRROR))
    subs = {c.section: c.extra["subsystem"] for c in chunks}
    assert any(s.startswith("Ascendancy Changes > Oracle") and v == "ascendancy" for s, v in subs.items())
    assert any(s.startswith("Passive Skill Tree Changes") and v == "passives" for s, v in subs.items())
    assert not any(s.startswith("Content Update") for s in subs)


# --- pathofexile2.com -----------------------------------------------------------------------

def _fast_limiter(monkeypatch, source):
    t = [0.0]

    async def fake_sleep(s):
        t[0] += s

    lim = Limiter(source, SOURCES[source].policies["forum"], clock=lambda: t[0], sleep=fake_sleep)
    monkeypatch.setitem(ratelimit._LIMITERS, (source, "forum"), lim)


API = "https://pathofexile2.com/internal-api/community/posts"
POST_JSON = FIX / "poe2site_post_683.json"           # real JSON, content trimmed to ~20 nodes
LIST_JSON = FIX / "poe2site_list_patch_notes.json"   # real listing shape + 1 synthetic non-staff post


def test_parse_site_json_real_post():
    import json
    p = patchnotes.parse_site_json(json.loads(POST_JSON.read_text(encoding="utf-8"))["data"])
    assert p["id"] == "683" and p["type"] == "patch_notes" and p["staff"] and p["tags"] == ["patch-notes"]
    assert p["title"] == "Content Update 1.0.0 — Path of Exile 2: Full Release"
    assert p["posted"] == "2026-12-08T01:14:23Z" and patchnotes.is_site_patch_post(p)
    md = p["markdown"]
    assert md.startswith("# Content Update 1.0.0 — Path of Exile 2: Full Release")
    assert "\n## Ascendancy Changes\n" in md and "\n### Oracle\n" in md
    assert "\n- The Harmony Within Ascendancy Passive Skill" in md
    assert "\n**Unique Items**\n" in md                    # spoiler's bold-only line -> sub-heading
    assert "poecdn.com" not in md and "**" not in md.split("\n", 1)[0]   # images dropped, clean title
    meta = {"file": "1.0.0.official.md", "version": "1.0.0", "body": md, "unofficial": False, "url": "",
            "posted": p["posted"], "thread_title": p["title"]}
    by = {c.section: c for c in patchnotes.chunk_patchnote(meta)}
    assert by["Ascendancy Changes > Oracle"].extra["subsystem"] == "ascendancy"
    assert "The Complete Six-Act Campaign" in by and not any(s.startswith("Content Update") for s in by)


async def test_list_and_fetch_site_posts(tmp_path, monkeypatch):
    _fast_limiter(monkeypatch, "poe2site")
    monkeypatch.setattr(http, "_CLIENT", http.HttpClient(use_cache=False))
    d = tmp_path / "patchnotes"
    d.mkdir()
    (d / "1.0.0.md").write_text(_mirror(), encoding="utf-8")
    with respx.mock(assert_all_mocked=True) as mock:
        lst = mock.get(API, params={"tags[]": "patch-notes", "sort": "new"}).mock(
            return_value=httpx.Response(200, content=LIST_JSON.read_bytes()))
        one = mock.get(f"{API}/683").mock(return_value=httpx.Response(200, content=POST_JSON.read_bytes()))
        posts = await patchnotes.list_site_posts()
        r = await patchnotes.fetch_site_post(POST_URL, directory=d)
        with pytest.raises(patchnotes.SiteUnsupported):          # not a post URL: no request
            await patchnotes.fetch_site_post("https://pathofexile2.com/fullrelease", directory=d)
    assert lst.call_count == 1 and one.call_count == 1
    assert [p["id"] for p in posts] == ["683"]                   # non-staff post filtered out
    assert r["version"] == "1.0.0" and r["path"] == "1.0.0.official.md" and r["written"]
    assert r["url"] == POST_URL
    assert (d / "1.0.0.md").read_text(encoding="utf-8").startswith(_MIRROR_HEAD[:40])   # mirror kept
    meta = patchnotes.read_md(d / "1.0.0.official.md")
    assert meta["site_post_id"] == "683" and not meta["unofficial"] and meta["posted"] == "2026-12-08T01:14:23Z"
    docs, official = _versions_docs(d)
    assert docs == {"1.0.0.official.md"} and official == ["1.0.0"]
    # Same post again (the feed is re-read every check): nothing rewritten.
    assert not patchnotes.save_site_post(posts[0], d)["written"]


@pytest.mark.skipif(not (REPO_MIRROR.parent / "1.0.0.official.md").exists(), reason="official notes not saved")
def test_repo_prefers_official_1_0_notes():
    chunks, _ = patchnotes.load_chunks(REPO_MIRROR.parent)
    docs = {c.doc for c in chunks if c.patch == "1.0.0"}
    assert docs == {"raw/patchnotes/1.0.0.official.md"}
    assert "1.0.0" in patchnotes.official_versions(REPO_MIRROR.parent)
    assert REPO_MIRROR.exists()                                  # mirror stays on disk

