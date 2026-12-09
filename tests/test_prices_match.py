"""Name matching against the real poe.ninja Currency/Ritual lists (fixtures, 2026-12-08)."""

import json
from pathlib import Path

import pytest

from poe2mcp.prices import api, match

FX = Path(__file__).parent / "fixtures" / "prices"


def _entries(file: str, category: str):
    data = json.loads((FX / file).read_text(encoding="utf-8"))
    return api.parse_overview(data, "Forbidden Rites", category, None)


@pytest.fixture(scope="module")
def currency():
    return _entries("ninja_currency.json", "Currency")


def _name(query, items):
    m = match.best_match(query, items)
    return (m.item.name, m.confidence) if m else None


def test_normalize():
    assert match.normalize("Kopec's Orb of Sacrifice") == "kopec orb of sacrifice"
    assert match.normalize("Divine  Orbs") == "divine orb"
    assert match.normalize("perfect-exalted-orb") == "perfect exalted orb"


@pytest.mark.parametrize("query, expected", [
    ("Exalted Orb", ("Exalted Orb", "exact")),
    ("exalted orbs", ("Exalted Orb", "exact")),
    ("exalted", ("Exalted Orb", "exact")),
    ("ex", ("Exalted Orb", "exact")),
    ("Greater Exalted Orb", ("Greater Exalted Orb", "exact")),
    ("greater-exalted-orb", ("Greater Exalted Orb", "exact")),
    ("Perfect Exalted Orb", ("Perfect Exalted Orb", "exact")),
    ("greater exalted", ("Greater Exalted Orb", "partial")),
    ("perfect exalt", ("Perfect Exalted Orb", "partial")),
    ("div", ("Divine Orb", "exact")),
    ("Divine Orbs", ("Divine Orb", "exact")),
    ("alch", ("Orb of Alchemy", "exact")),
    ("gcp", ("Gemcutter's Prism", "exact")),
    ("kopecs orb", ("Kopec's Orb of Sacrifice", "partial")),
])
def test_tiers_are_never_confused(currency, query, expected):
    assert _name(query, currency) == expected


def test_typos_are_fuzzy_but_keep_the_tier(currency):
    assert _name("Divne Orb", currency) == ("Divine Orb", "fuzzy")
    assert _name("Greater Exalted Orbb", currency)[0] == "Greater Exalted Orb"
    assert _name("Perfect Exalted Orrb", currency)[0] == "Perfect Exalted Orb"


def test_tier_prefix_does_not_select_tier(currency):
    # "great" must not silently turn into Greater; nothing safe to return.
    assert _name("great exalted", currency) is None


def test_unknown_returns_none(currency):
    assert _name("Headhunter", currency) is None
    assert _name("", currency) is None


def test_ambiguous_is_flagged(currency):
    m = match.best_match("orb", currency)
    assert m.confidence == "ambiguous"
    assert m.alternatives


def test_omens_from_ritual_category():
    ritual = _entries("ninja_ritual.json", "Ritual")
    names = {e.name for e in ritual}
    assert "Omen of Chance" in names
    assert _name("omen of chance", ritual) == ("Omen of Chance", "exact")


class _E:
    def __init__(self, name):
        self.name = name


def test_whole_word_swap_is_not_a_typo():
    essences = [_E(n) for n in ("Perfect Essence of Battle", "Perfect Essence of Ice",
                                "Essence of Haste", "Greater Essence of Haste")]
    assert match.best_match("Perfect Essence of Haste", essences) is None
    assert match.best_match("Perfect Essence of Batle", essences).item.name == "Perfect Essence of Battle"
    sugg = match.suggestions("Perfect Essence of Haste", essences)
    assert {"Perfect Essence of Battle", "Greater Essence of Haste"} <= set(sugg)