"""Two processes sharing one IP must share one budget."""

import multiprocessing as mp
import queue
import time

import pytest

from poe2mcp.ratelimit import Limiter
from poe2mcp.sources import Policy


def _worker(store, n, q):
    import asyncio

    lim = Limiter("trade", Policy("p", ((5, 2, 0),)), store=store)

    async def run():
        for _ in range(n):
            await lim.acquire()
            q.put(time.time())

    asyncio.run(run())


def _collect(procs, q, n, timeout=60.0):
    """Get n items from q without ever blocking for ever: a dead child fails the test."""
    out = []
    deadline = time.monotonic() + timeout
    try:
        while len(out) < n:
            try:
                out.append(q.get(timeout=1.0))
            except queue.Empty:
                dead = [p.exitcode for p in procs if p.exitcode not in (None, 0)]
                if dead or time.monotonic() > deadline:
                    pytest.fail(f"got {len(out)}/{n} results; child exit codes "
                                f"{[p.exitcode for p in procs]}")
        for p in procs:
            p.join(timeout)
        assert [p.exitcode for p in procs] == [0] * len(procs)
        return out
    finally:
        for p in procs:
            if p.is_alive():
                p.terminate()
                p.join(5)


def test_two_processes_share_one_window(tmp_path):
    store = tmp_path / "rl.db"
    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    procs = [ctx.Process(target=_worker, args=(store, 5, q)) for _ in range(2)]
    for p in procs:
        p.start()
    stamps = sorted(_collect(procs, q, 10))
    # 10 requests at 5 per 2 s: any 2-second window may contain at most 5 of them.
    for i in range(len(stamps) - 5):
        assert stamps[i + 5] - stamps[i] >= 2.0 - 0.05, stamps


def _open_fresh_stores(paths, barrier, q):
    """Open each brand-new store at the same moment as the other process."""
    from poe2mcp import ratelimit

    ok = 0
    for path in paths:
        barrier.wait(30)
        lim = ratelimit.Limiter("trade", Policy("p", ((100, 60, 0),)), store=path)
        lim._try_take()
        ok += 1
    q.put(ok)


def test_fresh_store_opened_by_two_processes_at_once(tmp_path):
    # Was: one child lost 'database is locked' from PRAGMA journal_mode=WAL in ~1 of 10 rounds.
    rounds = 25
    paths = [tmp_path / f"rl{i}.db" for i in range(rounds)]
    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    barrier = ctx.Barrier(2)
    procs = [ctx.Process(target=_open_fresh_stores, args=(paths, barrier, q)) for _ in range(2)]
    for p in procs:
        p.start()
    assert _collect(procs, q, 2, timeout=120) == [rounds, rounds]


async def test_header_tightening_is_persisted(tmp_path):
    store = tmp_path / "rl.db"
    a = Limiter("trade", Policy("p", ((5, 10, 60),)), store=store)
    a.update_from_headers({"x-rate-limit-rules": "Ip", "x-rate-limit-ip": "3:10:60",
                           "x-rate-limit-ip-state": "0:10:0"})
    b = Limiter("trade", Policy("p", ((5, 10, 60),)), store=store)
    st = b.status()
    assert st["rules"][0]["max"] == 3
