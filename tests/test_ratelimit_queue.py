"""CR1-01 / CR1-04: queueing counts against max_wait; circuit failure counts decay."""

import asyncio
import sqlite3
import time

import pytest

from poe2mcp import ratelimit
from poe2mcp.ratelimit import Limiter, RateLimited
from poe2mcp.sources import Policy


async def test_queue_behind_a_woken_waiter_is_bounded_by_max_wait():
    """Right after a release, lock.locked() is False while the woken waiter has not run yet.
    The newcomer used to queue behind it without a timeout and then send long after max_wait."""
    lim = Limiter("trade", Policy("p", ((1000, 10, 0),)))          # budget never the limit
    orig, calls = lim._take, {"n": 0}

    async def slow_take():
        calls["n"] += 1
        if calls["n"] <= 2:                                         # B and D: slow store I/O
            await asyncio.sleep(0.3)
        return await orig()

    lim._take = slow_take
    result = {}

    async def b_then_c():
        await lim.acquire(max_wait=None)                            # B: holds the lock 0.3 s
        t0 = time.monotonic()                                       # C starts in the same step
        try:
            await lim.acquire(max_wait=0.05)
            result["c"] = ("sent", time.monotonic() - t0)
        except RateLimited as e:
            result["c"] = ("limited", time.monotonic() - t0, e.retry_after_s)

    tb = asyncio.create_task(b_then_c())
    await asyncio.sleep(0.05)
    td = asyncio.create_task(lim.acquire(max_wait=None))            # D: queued behind B
    await asyncio.gather(tb, td)
    assert result["c"][0] == "limited", result
    assert result["c"][1] < 0.2                                     # gave up at ~max_wait
    assert lim.total_requests == 2                                  # B and D only, C never sent


async def test_free_lock_with_zero_max_wait_still_sends():
    lim = Limiter("trade", Policy("p", ((5, 10, 0),)))
    await lim.acquire(max_wait=0)
    assert lim.total_requests == 1


class FakeClock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def test_circuit_failures_older_than_the_open_window_are_forgotten():
    clk = FakeClock()
    assert not ratelimit.circuit_record("poe2wiki", True, 3, 300, clock=clk)
    assert not ratelimit.circuit_record("poe2wiki", True, 3, 300, clock=clk)
    clk.t += 2 * 86400                                              # days later, another process
    assert not ratelimit.circuit_record("poe2wiki", True, 3, 300, clock=clk)
    assert ratelimit.circuit_remaining("poe2wiki", clock=clk) == 0
    # Failures in quick succession still open it.
    clk.t += 10
    assert not ratelimit.circuit_record("poe2wiki", True, 3, 300, clock=clk)
    clk.t += 10
    assert ratelimit.circuit_record("poe2wiki", True, 3, 300, clock=clk)
    assert ratelimit.circuit_remaining("poe2wiki", clock=clk) == pytest.approx(300)


def test_legacy_circuit_count_without_timestamp_does_not_open(tmp_path):
    store = ratelimit._store_path()                                 # conftest: per-test file
    conn = sqlite3.connect(store)
    conn.executescript("""
        CREATE TABLE rl_circuit (source TEXT PRIMARY KEY, fails INTEGER NOT NULL DEFAULT 0,
                                 until REAL NOT NULL DEFAULT 0, dur REAL NOT NULL DEFAULT 0);
        INSERT INTO rl_circuit(source, fails) VALUES('reddit', 2);
    """)
    conn.close()
    clk = FakeClock()
    # Two failures of unknown age (old store) + one now: not three in a row.
    assert not ratelimit.circuit_record("reddit", True, 3, 300, clock=clk)
    assert ratelimit.circuit_remaining("reddit", clock=clk) == 0
