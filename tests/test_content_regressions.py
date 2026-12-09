"""Facts that audits proved wrong must not come back into the curated content."""

from pathlib import Path

import pytest

CONTENT = Path(__file__).resolve().parents[1] / "data" / "content"

# (wrong phrase, audit that removed it)
WRONG = [
    ("Elemental Weakness by 30%", "A20: gem data says -40..-59%"),
    ("Despair -25%", "A20: gem data says -35..-49%"),
    ("Headhunter-adjacent", "A19: not a new 1.0 unique"),
    # Mirror mistranslations / pre-release claims corrected against the official 1.0.0 notes.
    ("Blazing Solvent", "official notes keep the Flux names"),
    ("Poison base duration 3s", "official: 4 seconds"),
    ("Soul Core of Vezoma", "official: Vizoma"),
    ("Legacy of Royal Guard", "mirror mistranslation"),
    ("Whirling Dragon 65", "official: Twister nerf"),
    ("Knight only", "official: Duelist has Knight + Master at Arms"),
    # "Mercenary reworked" is NOT listed: GGG's 1.0 press release announced it and the official
    # notes do change Mercenary ascendancies, so it is a sourced claim, not a regression.
]


@pytest.mark.parametrize("phrase,why", WRONG)
def test_wrong_fact_not_reintroduced(phrase, why):
    hits = [p.relative_to(CONTENT).as_posix() for p in CONTENT.rglob("*.yaml")
            if phrase.lower() in p.read_text(encoding="utf-8").lower()]
    assert not hits, f"{phrase!r} ({why}) found in {hits}"
