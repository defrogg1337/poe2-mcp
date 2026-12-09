from pathlib import Path

from poe2mcp.kb import content
from poe2mcp.kb.__main__ import main as cli_main

FIX = Path(__file__).parent / "fixtures" / "kb"


def test_good_content_validates():
    rep = content.validate_content(FIX / "content_good")
    assert rep["ok"], rep["errors"]
    assert rep["entries"] == 4
    assert rep["files"] == 3


def test_broken_content_is_reported_not_fatal():
    res = content.load_content(FIX / "content_bad")
    ids = [e["id"] for e in res.entries]
    # good-one survives the YAML error elsewhere in the file; number-patch is kept with warnings.
    assert ids == ["good-one", "number-patch"]
    num = res.entries[1]
    assert num["patch"] == "1.0" and num["sources"][0]["kind"] == "other" and num["tags"] == ["mixed"]

    errors = {(i.id, i.reason.split(" ")[0]) for i in res.errors}
    reasons = " | ".join(f"{i.id}: {i.reason}" for i in res.errors)
    assert ("Bad_ID", "id") in errors
    assert "weird-category: category 'tips'" in reasons
    assert "weird-category: confidence 'sure'" in reasons
    assert "trap-without-rule: category trap needs field 'wrong_belief'" in reasons
    assert any(i.id == "broken-yaml" and "YAML error at line" in i.reason for i in res.errors)
    assert any("not a mapping" in i.reason for i in res.errors)
    assert any(i.id == "good-one" and "duplicate id" in i.reason for i in res.errors)
    assert all(i.file == "broken.yaml" for i in res.issues)
    warns = " | ".join(i.reason for i in res.warnings)
    assert "quote it" in warns and "salvaging" in warns


def test_trap_chunk_carries_rule_fields():
    res = content.load_content(FIX / "content_good")
    trap = next(e for e in res.entries if e["category"] == "trap")
    ch = content.entry_to_chunk(trap)
    assert ch.id == "content:trap-conversion-order"
    assert ch.extra["correct_rule"].startswith("Converted damage only")
    assert "PoE1 belief (wrong in PoE2)" in ch.text
    assert ch.source_kind == "guide" and ch.authority_rank == 2


def test_validate_cli_exit_code(monkeypatch, capsys):
    from poe2mcp import config
    monkeypatch.setattr(config, "CONTENT_DIR", FIX / "content_bad")
    assert cli_main(["validate"]) == 1
    out = capsys.readouterr().out
    assert "broken.yaml  [Bad_ID]" in out
    monkeypatch.setattr(config, "CONTENT_DIR", FIX / "content_good")
    assert cli_main(["validate"]) == 0
