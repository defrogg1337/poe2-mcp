import asyncio

import pytest

from poe2mcp.ratelimit import Limiter
from poe2mcp.sources import SOURCES, Policy


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.t += s


async def test_five_per_ten_seconds_is_enforced():
    clk = FakeClock()
    lim = Limiter("trade", Policy("p", ((5, 10, 60),)), clock=clk, sleep=clk.sleep)
    start = clk.t
    for _ in range(5):
        await lim.acquire()
    assert clk.t == start  # first 5 immediate
    await lim.acquire()      # 6th must wait for the window
    assert clk.t - start >= 10


async def test_headers_only_tighten_and_apply_penalty():
    clk = FakeClock()
    lim = Limiter("trade", Policy("p", ((5, 10, 60),)), clock=clk, sleep=clk.sleep)
    lim.update_from_headers({
        "x-rate-limit-rules": "Ip",
        "x-rate-limit-ip": "8:10:60,3:5:30",          # looser 8/10 ignored, new 3/5 added
        "x-rate-limit-ip-state": "1:10:0,0:5:45",      # active penalty 45s
    })
    periods = {r.period: r.max_hits for r in lim.rules}
    assert periods[10] == 5
    assert periods[5] == 3
    assert lim.blocked_until - clk.t == pytest.approx(45)


def test_trade_search_budget_matches_user_decision():
    rules = SOURCES["trade"].policies["trade-search"].rules
    assert rules[0][:2] == (5, 10)
