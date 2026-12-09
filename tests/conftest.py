import pytest

from poe2mcp import ratelimit


@pytest.fixture(autouse=True)
def _isolated_rate_limit_store(request, tmp_path, monkeypatch):
    """Mocked requests must not consume the machine-wide budget in .poe2mcp/db/ratelimit.db.
    Real-network tests keep the shared store so they respect what other processes used."""
    if request.node.get_closest_marker("network"):
        yield
        return
    monkeypatch.setattr(ratelimit, "_store_path", lambda: tmp_path / "ratelimit.db")
    saved = dict(ratelimit._LIMITERS)
    ratelimit._LIMITERS.clear()
    yield
    ratelimit._LIMITERS.clear()
    ratelimit._LIMITERS.update(saved)
