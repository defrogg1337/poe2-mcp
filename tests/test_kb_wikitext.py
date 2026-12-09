from pathlib import Path

from poe2mcp.kb import wiki
from poe2mcp.kb.wikitext import split_sections, wikitext_to_text

FIX = Path(__file__).parent / "fixtures" / "kb"


def test_inline_templates_links_and_formatting():
    c = wikitext_to_text("Heft's {{c|mod|#% more '''Maximum''' Physical Damage}} uses "
                         "[[Receiving damage|damage order]] and {{il|Smithing Hammer}}.")
    assert c.text == "Heft's #% more Maximum Physical Damage uses damage order and Smithing Hammer."
    assert c.links == ["Receiving damage"]


def test_math_formula_kept_as_text():
    c = wikitext_to_text("{{math|formula=\nDR(A, D_{raw}) = {A \\over A + 10 * D_{raw} }\n}}")
    assert "[formula: DR(A, D_{raw}) = {A \\over A + 10 * D_{raw} }]" in c.text


def test_noise_templates_dropped_refs_collected_update_flag():
    c = wikitext_to_text("{{Keyword infobox|Armour}}{{update|section|reason=x}}Text.<ref>https://www.pathofexile.com/forum/view-thread/1</ref>"
                         "\n{{Drop enabled unique item table\n|where= a LIKE \"%x%\"\n}}\n[[File:x.png|thumb]][[Category:Damage]]")
    assert c.text == "Text."
    assert c.refs == ["https://www.pathofexile.com/forum/view-thread/1"]
    assert c.needs_update


def test_table_and_lists_and_version_rows():
    wt = ("{| class=\"wikitable\"\n! Step !! Source\n|-\n| 1 || Skill conversion\n|-\n"
          "| 2 || {{il|Avatar of Fire}}\n|}\n* top\n** nested\n"
          "{{Version history table row|0.2.0|\n* Fixed a bug.\n}}")
    t = wikitext_to_text(wt).text
    assert "Step | Source" in t and "1 | Skill conversion" in t and "2 | Avatar of Fire" in t
    assert "- top\n  - nested" in t
    assert "Version 0.2.0:" in t and "- Fixed a bug." in t


def test_sections_have_breadcrumb_paths():
    secs = split_sections("lead\n==A==\na\n===B===\nb\n==C==\nc")
    assert [s.path for s in secs] == [[], ["A"], ["A", "B"], ["C"]]


def test_chunk_real_page_fixture():
    page = wiki.read_raw(FIX / "raw" / "wiki" / "Damage_conversion.wikitext")
    assert page["title"] == "Damage conversion" and page["rev_timestamp"] == "2026-06-18T18:25:51Z"
    chunks = wiki.chunk_page(page)
    sections = [c.section for c in chunks]
    assert "References" not in " ".join(sections) and "Skills" not in sections   # empty query table
    text = "\n".join(c.text for c in chunks)
    assert "no restrictions on order" in text and "[formula:" in text
    assert "{{" not in text and "[[" not in text
    # Small page: lead + sections are merged into one ~300-800 token chunk, headings kept inline.
    mech = next(c for c in chunks if "Mechanics" in c.section)
    assert mech.extra["breadcrumb"].startswith("Damage conversion > Overview + Mechanics")
    assert "## Mechanics > Regular conversion" in mech.text
    assert "Receiving damage" in mech.entities
    assert mech.extra["dev_refs"][0].startswith("https://www.pathofexile.com/forum/")
