"""Limiter guards: bounded waits, clock steps, header-rule edge cases, circuit store."""

import sqlite3

import pytest

from poe2mcp import ratelimit
from poe2mcp.ratelimit import Limiter, RateLimited
from poe2mcp.sources import Policy


class FakeClock:
    def __init__(self, t=1_000_000.0):
        self.t = t
        self.slept = []

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.slept.append(s)
        self.t += s


async def test_penalty_longer_than_max_wait_raises_without_sleeping():
    clk = FakeClock()
    lim = Limiter("trade", Policy("p", ((5, 10, 60),)), clock=clk, sleep=clk.sleep)
    lim.penalize(100)
    with pytest.raises(RateLimited) as ei:
        await lim.acquire()                           # default max_wait = 30 s
    assert ei.value.retry_after_s == pytest.approx(100, abs=0.5)
    assert clk.slept == [] and lim.total_requests == 0
    with pytest.raises(RateLimited):
        await lim.acquire(max_wait=99)
    await lim.acquire(max_wait=None)                  # batch callers may opt into waiting
    assert sum(clk.slept) == pytest.approx(100, abs=0.5)
    assert lim.total_requests == 1


async def test_window_wait_within_max_wait_still_sleeps():
    clk = FakeClock()
    lim = Limiter("trade", Policy("p", ((1, 3, 0),)), clock=clk, sleep=clk.sleep)
    await lim.acquire()
    await lim.acquire()
    assert sum(clk.slept) == pytest.approx(3.15)
    with pytest.raises(RateLimited):
        await lim.acquire(max_wait=1)


async def test_backwards_clock_does_not_cause_hour_long_wait(tmp_path):
    clk = FakeClock()
    lim = Limiter("trade", Policy("p", ((5, 10, 60), (30, 300, 1800))), clock=clk,
                  sleep=clk.sleep, store=tmp_path / "rl.db")
    for _ in range(5):
        await lim.acquire()
    clk.t -= 3600                                     # Windows time resync / VM resume
    await lim.acquire(max_wait=None)
    assert sum(clk.slept) <= 10.2                     # at most one window, not 3600 s


async def test_backwards_clock_caps_stored_penalty_to_its_duration(tmp_path):
    clk = FakeClock()
    store = tmp_path / "rl.db"
    lim = Limiter("trade", Policy("p", ((5, 10, 60),)), clock=clk, sleep=clk.sleep, store=store)
    lim.penalize(60)
    clk.t -= 3600
    other = Limiter("trade", Policy("p", ((5, 10, 60),)), clock=clk, sleep=clk.sleep, store=store)
    assert other.status()["blocked_for_s"] <= 60
    assert lim.status()["blocked_for_s"] <= 60
    await other.acquire(max_wait=None)
    assert sum(clk.slept) <= 60.5


def test_circuit_is_shared_and_clock_guarded():
    clk = FakeClock()
    assert not ratelimit.circuit_record("poe2db", True, 3, 300, clock=clk)
    assert not ratelimit.circuit_record("poe2db", True, 3, 300, clock=clk)
    assert ratelimit.circuit_record("poe2db", True, 3, 300, clock=clk)
    assert ratelimit.circuit_remaining("poe2db", clock=clk) == pytest.approx(300)
    clk.t -= 7200
    assert ratelimit.circuit_remaining("poe2db", clock=clk) <= 300
    clk.t += 301
    assert ratelimit.circuit_remaining("poe2db", clock=clk) == 0
    # A success resets the failure count.
    ratelimit.circuit_record("poe2db", True, 3, 300, clock=clk)
    ratelimit.circuit_record("poe2db", False, 3, 300, clock=clk)
    ratelimit.circuit_record("poe2db", True, 3, 300, clock=clk)
    assert not ratelimit.circuit_record("poe2db", True, 3, 300, clock=clk)


async def test_zero_hit_header_rule_does_not_crash():
    clk = FakeClock()
    lim = Limiter("trade", Policy("p", ((5, 10, 60),)), clock=clk, sleep=clk.sleep)
    lim.update_from_headers({"x-rate-limit-rules": "Ip", "x-rate-limit-ip": "0:60:60",
                             "x-rate-limit-ip-state": "0:60:0"})
    await lim.acquire(max_wait=None)


async def test_header_rules_expire_after_a_day(tmp_path):
    clk = FakeClock()
    store = tmp_path / "rl.db"
    a = Limiter("trade", Policy("p", ((5, 10, 60),)), clock=clk, store=store)
    a.update_from_headers({"x-rate-limit-rules": "Ip", "x-rate-limit-ip": "3:10:60",
                           "x-rate-limit-ip-state": "0:10:0"})
    assert Limiter("trade", Policy("p", ((5, 10, 60),)), clock=clk,
                   store=store).status()["rules"][0]["max"] == 3
    clk.t += 86400 + 1
    assert Limiter("trade", Policy("p", ((5, 10, 60),)), clock=clk,
                   store=store).status()["rules"][0]["max"] == 5


def test_old_store_gets_new_columns(tmp_path):
    store = tmp_path / "rl.db"
    conn = sqlite3.connect(store)
    conn.executescript("""
        CREATE TABLE rl_block (source TEXT, policy TEXT, until REAL, PRIMARY KEY(source, policy));
        CREATE TABLE rl_rules (source TEXT, policy TEXT, period REAL, max_hits INTEGER,
                               lockout REAL, PRIMARY KEY(source, policy, period));
        INSERT INTO rl_block VALUES('trade', 'p', 9e12);
    """)
    conn.close()
    lim = Limiter("trade", Policy("p", ((5, 10, 60),)), store=store)
    # A legacy block far in the future (no duration stored) is capped, not honoured for years.
    assert lim.status()["blocked_for_s"] <= ratelimit._LEGACY_BLOCK_CAP_S
    lim.penalize(5)
    lim.update_from_headers({"x-rate-limit-rules": "Ip", "x-rate-limit-ip": "3:10:60",
                             "x-rate-limit-ip-state": "0:10:0"})


def test_locked_store_surfaces_the_real_error(tmp_path, monkeypatch):
    store = tmp_path / "rl.db"
    lim = Limiter("trade", Policy("p", ((5, 10, 60),)), store=store)
    lim.status()                                      # create the schema
    blocker = sqlite3.connect(store, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    orig = ratelimit._connect

    def fast(path):
        conn = orig(path)
        conn.execute("PRAGMA busy_timeout=50")
        return conn

    monkeypatch.setattr(ratelimit, "_connect", fast)
    try:
        # Was: 'cannot rollback - no transaction is active', hiding 'database is locked'.
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            lim._try_take()
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
