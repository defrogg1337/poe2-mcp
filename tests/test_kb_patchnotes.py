from pathlib import Path

import pytest

from poe2mcp.kb import patchnotes
from poe2mcp.kb.model import PatchCalendar, version_matches, version_tuple

FIX = Path(__file__).parent / "fixtures" / "kb"


@pytest.mark.parametrize("title, body, expected", [
    ("0.5.5h Patch Notes", None, "0.5.5h"),
    ("0.5.5 Hotfix 10", None, "0.5.5-hotfix10"),
    ("0.5.5f Hotfix", None, "0.5.5f-hotfix"),
    ("0.5.5e Hotfix 1", None, "0.5.5e-hotfix1"),
    ("0.5.5h Restart", None, "0.5.5h-restart"),
    ("0.5.4e Patch Notes (restartless)", None, "0.5.4e"),
    ("0.5.4e Maintenance", None, "0.5.4e-maintenance"),
    ("Path of Exile 2: 1.0.0 Content Update Patch Notes", None, "1.0.0"),
    ("Path of Exile 2 1.0 Patch Notes", None, "1.0.0"),
    ("Hotfix 3", None, None),
    ("Hotfix 3", "Content Update 1.0.0 follow-up", "1.0.0-hotfix3"),
    ("Path of Exile 2: Conquerors of Wraeclast Patch Notes", "## Content Update 1.0.0 — Full Launch", "1.0.0"),
    ("3.30.0d Hotfix 3", None, None),                     # PoE1
    ("Server Maintenance", None, None),
])
def test_parse_version(title, body, expected):
    assert patchnotes.parse_version(title, body) == expected


def test_version_ordering_and_matching():
    assert version_tuple("0.5.5f") > version_tuple("0.5.5-hotfix10") > version_tuple("0.5.5")
    assert version_tuple("1.0.0") > version_tuple("0.5.5h-restart")
    assert version_matches("1.0.0", "1.0") and version_matches("0.5.5f-hotfix", "0.5.5")
    assert not version_matches("0.5.5", "1.0") and not version_matches("any", "1.0")


def test_forum_list_real_page():
    refs = patchnotes.parse_forum_list((FIX / "forum_2212.html").read_bytes(), patchnotes.FORUMS[0])
    by_id = {r.id: r for r in refs}
    assert by_id["4016665"].title == "0.5.5h Patch Notes" and by_id["4016665"].version == "0.5.5h"
    assert by_id["4002822"].version == "0.5.5-hotfix10"
    assert by_id["4016665"].posted == "2026-11-18T02:23:33Z"
    assert "4011458" not in by_id                       # "Server Maintenance" is not a patch thread
    ann = patchnotes.parse_forum_list((FIX / "forum_2211.html").read_bytes(), patchnotes.FORUMS[1])
    assert [r.id for r in ann] == ["4000871"]           # Forbidden Rites Patch Notes announcement


def test_poe1_threads_filtered_in_shared_forums():
    html = ('<table class="forumTable viewForumTable">'
            '<tr><td class="thread"><div class="title"><a href="/forum/view-thread/1">3.30.0d Hotfix 3</a></div></td></tr>'
            '<tr><td class="thread"><div class="title"><a href="/forum/view-thread/2">Path of Exile 1: Covens Patch Notes</a></div></td></tr>'
            '<tr><td class="thread"><div class="title"><a href="/forum/view-thread/3">Path of Exile 2: Conquerors of Wraeclast Patch Notes</a></div></td></tr>'
            '<tr><td class="thread"><div class="title"><a href="/forum/view-thread/4">1.0.0 Patch Notes</a></div></td></tr>'
            '</table>')
    shared = next(f for f in patchnotes.FORUMS if f["poe2_only"])
    assert [r.id for r in patchnotes.parse_forum_list(html, shared)] == ["3", "4"]


def test_thread_real_page():
    d = patchnotes.parse_thread((FIX / "thread_4012719.html").read_bytes())
    assert d["title"] == "0.5.5f Patch Notes"
    assert d["post_id"] == "p26876143" and d["posted"] == "2026-11-06T04:32:07Z"
    assert "- Added support for the upcoming announcement and new Supporter Packs." in d["markdown"]
    assert "Has any exile" not in d["markdown"] and "Last edited" not in d["markdown"]

    rich = patchnotes.parse_thread((FIX / "thread_4006357.html").read_bytes())
    assert rich["title"] == "0.5.5c Patch Notes"
    assert rich["markdown"].count("\n- ") >= 10


def test_save_does_not_clobber_researcher_file(tmp_path):
    d = patchnotes.parse_thread((FIX / "thread_4012719.html").read_bytes())
    md = patchnotes.render_md("0.5.5f", "4012719", d, "Early Access Patch Notes")
    assert "view-thread/4012719#p26876143" in md
    first = patchnotes.save_thread_md("0.5.5f", md, tmp_path)
    assert first["written"] and first["path"] == "0.5.5f.md"
    assert not patchnotes.save_thread_md("0.5.5f", md, tmp_path)["written"]
    # A researcher file with different content stays untouched; ours goes to .forum.md.
    (tmp_path / "0.5.6.md").write_text("# researcher notes\n\n---\n\n- something else entirely here\n", encoding="utf-8")
    res = patchnotes.save_thread_md("0.5.6", md, tmp_path)
    assert res == {"path": "0.5.6.forum.md", "written": True, "reason": "differs from existing file"}
    assert (tmp_path / "0.5.6.md").read_text(encoding="utf-8").startswith("# researcher notes")


def test_chunk_patchnote_groups_by_subsystem_and_drops_noise():
    meta = patchnotes.read_md(FIX / "raw" / "patchnotes" / "0.5.5.md")
    assert meta["version"] == "0.5.5" and not meta["unofficial"] and meta["thread_id"] == "4000864"
    chunks = patchnotes.chunk_patchnote(meta)
    by_sec = {c.section: c for c in chunks}
    assert set(by_sec) == {"Player Changes", "Bug Fixes"}           # TOC and title headings dropped
    assert by_sec["Player Changes"].extra["subsystem"] == "player"
    assert by_sec["Bug Fixes"].extra["subsystem"] == "bugfix"
    allt = "\n".join(c.text for c in chunks)
    assert "Signature line" not in allt and "Last edited" not in allt and "Forum Index" not in allt
    assert all(c.authority_rank == 5 and c.confidence == "verified" and c.patch == "0.5.5" for c in chunks)

    mirror = patchnotes.read_md(FIX / "raw" / "patchnotes" / "1.0.0.md")
    assert mirror["unofficial"] and mirror["posted"] == "2026-12-07T00:00:00Z"
    mc = patchnotes.chunk_patchnote(mirror)
    assert mc[0].section == "Item Changes > Currency" and mc[0].authority_rank == 3
    assert mc[0].confidence == "likely" and mc[0].extra["subsystem"] == "items"


def test_patch_calendar_from_release_dates():
    cal = PatchCalendar(patchnotes.release_dates(FIX / "raw" / "patchnotes"))
    assert cal.patch_at("2026-10-01T00:00:00Z") == "0.5.5"
    # The mirror's own date (12-07) is not GGG's; its header's launch date (12-11) is used.
    assert cal.patch_at("2026-12-10T00:00:00Z") == "0.5.5"
    assert cal.patch_at("2026-12-12T00:00:00Z") == "1.0.0"
    assert cal.patch_at("2025-01-01T00:00:00Z") == ""
