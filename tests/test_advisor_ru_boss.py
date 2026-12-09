"""Russian boss names must resolve (final smoke: boss_readiness('Арбитр') found nothing)."""

import pytest

from poe2mcp.advisor import advise
from poe2mcp.advisor.model import load_catalog


@pytest.mark.parametrize("name,expected", [
    ("Арбитр пепла", "boss-arbiter-of-ash"),
    ("Ксешт", "boss-xesht-we-that-are-one"),
])
def test_russian_boss_alias_resolves(name, expected):
    found = advise.find_boss(load_catalog(), name)
    entry = found[0] if isinstance(found, tuple) else found
    assert entry is not None and getattr(entry, "id", None) == expected
