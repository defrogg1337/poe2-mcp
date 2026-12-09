"""Per-source, per-policy request limiter, shared by every process on this machine.

Why a custom limiter: GGG bans by IP when a client exceeds any window, and the windows are
announced in X-Rate-Limit-* headers. We start from the static rules in sources.py and only
ever *tighten* from headers, so a misconfigured server reply cannot make us more aggressive.
Header-learned rules expire a day after they were last tightened (GGG changes limits on
league launches), falling back to the static rules until the next response re-teaches them.

Why shared state: the IP is shared by the MCP server, CLI calls and test agents running at the
same time. Hit history, penalties, header-tightened rules and the per-source circuit breaker
therefore live in a small SQLite file (config.DB_DIR / ratelimit.db). Each acquire runs one
`BEGIN IMMEDIATE` transaction — SQLite's write lock serialises all processes, so
check-then-record is atomic machine-wide.

Wall-clock time is used for the shared path because monotonic clocks are per-process. A
backwards clock step must not turn into an hour-long wait, so: hits stamped in the future are
re-stamped "now" (they then expire after one window), and every stored penalty carries its
duration — the remaining block is never longer than that duration.

Waits are bounded: acquire(max_wait=...) raises RateLimited (with the seconds left) instead of
sleeping through a long penalty or window, so a tool call never hangs for minutes and never
silently sends a request long after the user asked.

Tests construct Limiter(store=None) to get the same logic purely in memory with a fake clock.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from poe2mcp.sources import SOURCES, Policy

# Server counts a hit when it receives it; we count when we send. Pad each wait a little.
_SAFETY_S = 0.15
# Longest an interactive call may wait for budget before giving up (seconds).
DEFAULT_MAX_WAIT_S = 30.0
# Batch crawls (snapshot downloads, weight / wiki / boss crawls) pace through windows and
# penalties instead of failing mid-crawl; still bounded so a lockout of hours surfaces as an
# error instead of a silently hung refresh. Longer than every configured non-GGG lockout.
BATCH_MAX_WAIT_S = 900.0
_RULE_TTL_S = 86400.0          # header-learned rules expire this long after the last tightening
_CLOCK_SLACK_S = 1.0           # stamps further in the future than this => the clock went back
_LEGACY_BLOCK_CAP_S = 3600.0   # remaining-block cap for rows stored before durations were kept
_DDL = """
CREATE TABLE IF NOT EXISTS rl_hits (source TEXT, policy TEXT, ts REAL);
CREATE INDEX IF NOT EXISTS rl_hits_idx ON rl_hits(source, policy, ts);
CREATE TABLE IF NOT EXISTS rl_block (source TEXT, policy TEXT, until REAL, dur REAL,
                                     PRIMARY KEY(source, policy));
CREATE TABLE IF NOT EXISTS rl_rules (source TEXT, policy TEXT, period REAL, max_hits INTEGER,
                                     lockout REAL, seen_at REAL,
                                     PRIMARY KEY(source, policy, period));
CREATE TABLE IF NOT EXISTS rl_circuit (source TEXT PRIMARY KEY, fails INTEGER NOT NULL DEFAULT 0,
                                       until REAL NOT NULL DEFAULT 0,
                                       dur REAL NOT NULL DEFAULT 0, last_fail REAL);
"""
# Columns added after the first release (old ratelimit.db files get them via ALTER TABLE).
_ADDED_COLUMNS = (("rl_block", "dur", "REAL"), ("rl_rules", "seen_at", "REAL"),
                  ("rl_circuit", "last_fail", "REAL"))
_MIGRATED: set[str] = set()


class RateLimited(RuntimeError):
    """Nothing was sent: the budget of this source/policy frees up only after retry_after_s,
    which is longer than the caller agreed to wait."""

    def __init__(self, source_id: str, policy: str, retry_after_s: float, reason: str = ""):
        self.source_id = source_id
        self.policy = policy
        self.retry_after_s = round(max(0.0, retry_after_s), 1)
        why = f" ({reason})" if reason else ""
        super().__init__(f"rate limited: {source_id}/{policy} has no budget for "
                         f"{self.retry_after_s:.0f}s{why}; request not sent, retry later")


def _setup(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL")       # persists in the file once set
    conn.executescript(_DDL)
    for table, col, typ in _ADDED_COLUMNS:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if col not in cols:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e):
                    raise                         # else: another process added it first


def _connect(store: Path) -> sqlite3.Connection:
    """Open the shared store. Schema/WAL setup runs once per process and file: when two
    processes open a brand-new file at once, `PRAGMA journal_mode=WAL` fails with 'database is
    locked' immediately (the busy timeout does not apply to it), so it is retried with backoff."""
    store.parent.mkdir(parents=True, exist_ok=True)
    key = str(store)
    if not store.exists():
        _MIGRATED.discard(key)                    # file was (re)created: set it up again
    conn = sqlite3.connect(store, timeout=30, isolation_level=None)
    if key in _MIGRATED:
        return conn
    delay = 0.02
    for attempt in range(12):                     # ~10 s of backoff in total
        try:
            _setup(conn)
            break
        except sqlite3.OperationalError as e:
            transient = "locked" in str(e) or "busy" in str(e)
            if not transient or attempt == 11:
                conn.close()
                raise
            time.sleep(delay)
            delay = min(delay * 2, 2.0)
    _MIGRATED.add(key)
    return conn


@dataclass
class _Rule:
    max_hits: int
    period: float
    lockout: float
    hits: deque[float] = field(default_factory=deque)

    def prune(self, now: float) -> None:
        while self.hits and self.hits[0] <= now - self.period:
            self.hits.popleft()

    def wait_needed(self, now: float) -> float:
        self.prune(now)
        if len(self.hits) < self.max_hits:
            return 0.0
        if not self.hits:                         # max_hits <= 0: nothing may be sent
            return self.period + _SAFETY_S
        return self.hits[0] + self.period - now + _SAFETY_S


class Limiter:
    def __init__(self, source_id: str, policy: Policy, clock=None, sleep=asyncio.sleep,
                 store: Path | None = None):
        self.source_id = source_id
        self.policy_name = policy.name
        self._static = tuple(policy.rules)
        self.rules = [_Rule(m, p, l) for (m, p, l) in self._static]
        self.blocked_until = 0.0
        self.block_dur = 0.0                      # length of the penalty behind blocked_until
        self._lock = asyncio.Lock()
        self._lock_loop = None
        self._store = store
        self._clock = clock or (time.time if store else time.monotonic)
        self._sleep = sleep
        self.total_requests = 0
        self.total_wait_s = 0.0

    # -- shared store ------------------------------------------------------------------------
    def _conn(self) -> sqlite3.Connection:
        assert self._store is not None
        return _connect(self._store)

    def _load(self, conn: sqlite3.Connection, now: float) -> None:
        """Replace in-memory state with the machine-wide state (caller holds the write lock,
        or runs in autocommit for a read-only status)."""
        key = (self.source_id, self.policy_name)
        # Clock went back: hits "from the future" would block for the size of the step.
        conn.execute("UPDATE rl_hits SET ts=? WHERE source=? AND policy=? AND ts>?",
                     (now, *key, now + _CLOCK_SLACK_S))
        self.rules = [_Rule(m, p, l) for (m, p, l) in self._static]
        for period, max_hits, lockout in conn.execute(
                "SELECT period, max_hits, lockout FROM rl_rules WHERE source=? AND policy=? "
                "AND seen_at>?", (*key, now - _RULE_TTL_S)).fetchall():
            self._tighten(max_hits, period, lockout)
        horizon = max((r.period for r in self.rules), default=0.0)
        ts = [row[0] for row in conn.execute(
            "SELECT ts FROM rl_hits WHERE source=? AND policy=? AND ts>? ORDER BY ts",
            (*key, now - horizon))]
        for r in self.rules:
            r.hits = deque(t for t in ts if t > now - r.period)
        row = conn.execute("SELECT until, dur FROM rl_block WHERE source=? AND policy=?",
                           key).fetchone()
        if row and row[0] is not None:
            until, dur = float(row[0]), float(row[1] if row[1] is not None else _LEGACY_BLOCK_CAP_S)
            if until - now > dur:                 # clock went back: restart the penalty, no more
                until = now + dur
                conn.execute("UPDATE rl_block SET until=?, dur=? WHERE source=? AND policy=?",
                             (until, dur, *key))
            if until > self.blocked_until:
                self.blocked_until, self.block_dur = until, dur
        self._cap_block(now)

    # -- core logic --------------------------------------------------------------------------
    def _cap_block(self, now: float) -> None:
        if self.blocked_until - now > self.block_dur:
            self.blocked_until = now + self.block_dur

    def _wait_needed(self) -> float:
        now = self._clock()
        self._cap_block(now)
        wait = max(0.0, self.blocked_until - now)
        for r in self.rules:
            # Clock-step guard for in-memory hits as well: a hit can never be newer than now.
            if r.hits and r.hits[-1] > now + _CLOCK_SLACK_S:
                r.hits = deque(min(t, now) for t in r.hits)
            wait = max(wait, r.wait_needed(now))
        return wait

    def _try_take(self) -> float:
        """Record a hit if allowed now; otherwise return seconds to wait."""
        if self._store is None:
            wait = self._wait_needed()
            if wait <= 0:
                now = self._clock()
                for r in self.rules:
                    r.hits.append(now)
            return wait
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            now = self._clock()
            self._load(conn, now)
            wait = self._wait_needed()
            if wait <= 0:
                conn.execute("INSERT INTO rl_hits(source, policy, ts) VALUES(?,?,?)",
                             (self.source_id, self.policy_name, now))
                for r in self.rules:
                    r.hits.append(now)
                # Opportunistic cleanup keeps the table tiny.
                conn.execute("DELETE FROM rl_hits WHERE ts<?", (now - 86400,))
            conn.execute("COMMIT")
            return wait
        except BaseException:
            # BEGIN itself may have failed ('database is locked'): ROLLBACK would then raise
            # 'no transaction is active' and hide the real error.
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    async def _take(self) -> float:
        if self._store is None:
            return self._try_take()
        # The SQLite busy wait is synchronous; keep it off the event loop.
        return await asyncio.to_thread(self._try_take)

    async def acquire(self, max_wait: float | None = DEFAULT_MAX_WAIT_S) -> float:
        """Wait until a request may be sent, then record it. Returns seconds waited.

        max_wait bounds the total wait (queueing behind other calls of this policy included);
        None means unbounded (batch crawls). When the budget frees up later than that, raises
        RateLimited with the seconds left and records nothing."""
        # asyncio.Lock binds to the loop it first waits on; a new loop (CLI call, test) gets a
        # fresh lock. Cross-process exclusion is the SQLite write lock in _try_take.
        loop = asyncio.get_running_loop()
        if self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        t0 = time.monotonic()
        if max_wait is None:
            await self._lock.acquire()
        else:
            # Always bounded: lock.locked() is False right after a release while the woken
            # waiter has not run yet, and a plain acquire() would then queue without a limit.
            # A tiny floor keeps max_wait=0 usable: a free lock is taken without suspending.
            try:
                await asyncio.wait_for(self._lock.acquire(), timeout=max(max_wait, 1e-3))
            except TimeoutError:
                raise RateLimited(self.source_id, self.policy_name, self._queue_retry_after(),
                                  "other requests of this policy are queued") from None
        try:
            queued = time.monotonic() - t0
            if max_wait is not None and queued > max_wait + 1e-3:
                raise RateLimited(self.source_id, self.policy_name, self._queue_retry_after(),
                                  "other requests of this policy were queued")
            waited = 0.0
            while True:
                wait = await self._take()
                if wait <= 0:
                    self.total_requests += 1
                    self.total_wait_s += waited
                    return waited
                if max_wait is not None and queued + waited + wait > max_wait:
                    raise RateLimited(self.source_id, self.policy_name, wait)
                await self._sleep(wait)
                waited += wait
        finally:
            self._lock.release()

    def _queue_retry_after(self) -> float:
        """Rough retry hint for a queue timeout. Read-only: the lock holder may be mutating the
        rules in its worker thread right now, so nothing here prunes or rebuilds state."""
        return max(1.0, self.blocked_until - self._clock())

    def penalize(self, seconds: float) -> None:
        seconds = max(0.0, float(seconds))
        until = self._clock() + seconds
        if until > self.blocked_until:
            self.blocked_until, self.block_dur = until, seconds
        if self._store is not None:
            conn = self._conn()
            try:
                # SET expressions all see the old row, so dur follows whichever until wins.
                conn.execute(
                    "INSERT INTO rl_block(source, policy, until, dur) VALUES(?,?,?,?) "
                    "ON CONFLICT(source, policy) DO UPDATE SET "
                    "dur=CASE WHEN excluded.until>until OR until IS NULL THEN excluded.dur "
                    "ELSE dur END, until=max(coalesce(until, 0), excluded.until)",
                    (self.source_id, self.policy_name, until, seconds))
            finally:
                conn.close()

    def _tighten(self, max_hits: float, period: float, lockout: float) -> bool:
        max_hits = max(1, int(max_hits))          # a 0-hit rule would index an empty window
        rule = self._rule_for_period(period)
        if rule is None:
            self.rules.append(_Rule(max_hits, float(period), float(lockout)))
            return True
        if max_hits < rule.max_hits:
            rule.max_hits = max_hits
            return True
        return False

    def update_from_headers(self, headers) -> None:
        """Tighten rules and sync hit counts from GGG X-Rate-Limit-* headers."""
        names = headers.get("x-rate-limit-rules")
        if not names:
            return
        now = self._clock()
        new_rules: list[tuple[float, float, float]] = []
        extra_hits: dict[float, int] = {}
        penalty = 0.0
        for name in (n.strip() for n in names.split(",") if n.strip()):
            limits = _parse_triples(headers.get(f"x-rate-limit-{name.lower()}"))
            states = _parse_triples(headers.get(f"x-rate-limit-{name.lower()}-state"))
            for idx, (max_hits, period, lockout) in enumerate(limits):
                if self._tighten(max_hits, period, lockout):
                    new_rules.append((period, max(1, int(max_hits)), lockout))
                rule = self._rule_for_period(period)
                if idx < len(states):
                    hits, _, active_penalty = states[idx]
                    rule.prune(now)
                    missing = int(hits) - len(rule.hits)
                    if missing > 0:                  # server saw more than we recorded
                        rule.hits.extend([now] * missing)
                        extra_hits[period] = max(extra_hits.get(period, 0), missing)
                    penalty = max(penalty, active_penalty)
        if self._store is not None and (new_rules or extra_hits):
            conn = self._conn()
            try:
                for period, max_hits, lockout in new_rules:
                    # A stale (expired) row must not keep an old, tighter value alive.
                    conn.execute(
                        "INSERT INTO rl_rules(source, policy, period, max_hits, lockout, seen_at) "
                        "VALUES(?,?,?,?,?,?) ON CONFLICT(source, policy, period) DO UPDATE SET "
                        "max_hits=CASE WHEN coalesce(seen_at, 0)>? "
                        "THEN min(max_hits, excluded.max_hits) ELSE excluded.max_hits END, "
                        "lockout=excluded.lockout, seen_at=excluded.seen_at",
                        (self.source_id, self.policy_name, period, int(max_hits), lockout, now,
                         now - _RULE_TTL_S))
                n = max(extra_hits.values(), default=0)
                conn.executemany("INSERT INTO rl_hits(source, policy, ts) VALUES(?,?,?)",
                                 [(self.source_id, self.policy_name, now)] * n)
            finally:
                conn.close()
        if penalty > 0:
            self.penalize(penalty)

    def _rule_for_period(self, period: float) -> _Rule | None:
        for r in self.rules:
            if abs(r.period - period) < 1e-6:
                return r
        return None

    def status(self) -> dict:
        now = self._clock()
        if self._store is not None:
            conn = self._conn()
            try:
                self._load(conn, now)
            finally:
                conn.close()
        self._cap_block(now)
        return {
            "source": self.source_id,
            "policy": self.policy_name,
            "rules": [
                {"max": r.max_hits, "period_s": r.period, "lockout_s": r.lockout,
                 "used": (r.prune(now), len(r.hits))[1]}
                for r in self.rules
            ],
            "blocked_for_s": round(max(0.0, self.blocked_until - now), 1),
            "requests": self.total_requests,
            "total_wait_s": round(self.total_wait_s, 1),
            "shared_across_processes": self._store is not None,
        }


def _parse_triples(value: str | None) -> list[tuple[float, float, float]]:
    out: list[tuple[float, float, float]] = []
    if not value:
        return out
    for part in value.split(","):
        bits = part.strip().split(":")
        if len(bits) == 3:
            try:
                out.append((float(bits[0]), float(bits[1]), float(bits[2])))
            except ValueError:
                continue
    return out


# -- circuit breaker (per source, machine-wide) ------------------------------------------------
def circuit_remaining(source_id: str, clock=time.time) -> float:
    """Seconds the source stays paused after repeated 403/429/503 answers (0 = closed)."""
    conn = _connect(_store_path())
    try:
        row = conn.execute("SELECT until, dur FROM rl_circuit WHERE source=?",
                           (source_id,)).fetchone()
        if not row:
            return 0.0
        now = clock()
        until, dur = float(row[0]), float(row[1])
        if until - now > dur:                     # clock went back
            until = now + dur
            conn.execute("UPDATE rl_circuit SET until=? WHERE source=?", (until, source_id))
        return max(0.0, until - now)
    finally:
        conn.close()


def circuit_record(source_id: str, failed: bool, threshold: int, open_s: float,
                   clock=time.time) -> bool:
    """Count a blocking answer (failed=True) or a success (resets the count). Returns True when
    this failure opened the circuit for open_s seconds.

    The count decays: failures only add up while each follows the previous one within open_s
    (a failure older than that, or of unknown age from an old store, starts a new count), so
    two 403s from days ago plus one today never pause the whole source."""
    conn = _connect(_store_path())
    try:
        if not failed:
            row = conn.execute("SELECT fails FROM rl_circuit WHERE source=?",
                               (source_id,)).fetchone()
            if row and row[0]:
                conn.execute("UPDATE rl_circuit SET fails=0 WHERE source=?", (source_id,))
            return False
        conn.execute("BEGIN IMMEDIATE")
        try:
            now = clock()
            row = conn.execute("SELECT fails, last_fail FROM rl_circuit WHERE source=?",
                               (source_id,)).fetchone()
            prev, last = (int(row[0] or 0), row[1]) if row else (0, None)
            # Unknown age (legacy row), too old, or from the future (clock went back): stale.
            if last is None or not (now - open_s <= float(last) <= now + _CLOCK_SLACK_S):
                prev = 0
            n = prev + 1
            opened = n >= threshold
            if opened:
                conn.execute(
                    "INSERT INTO rl_circuit(source, fails, until, dur, last_fail) "
                    "VALUES(?,0,?,?,?) ON CONFLICT(source) DO UPDATE SET fails=0, "
                    "until=excluded.until, dur=excluded.dur, last_fail=excluded.last_fail",
                    (source_id, now + open_s, open_s, now))
            else:
                conn.execute("INSERT INTO rl_circuit(source, fails, last_fail) VALUES(?,?,?) "
                             "ON CONFLICT(source) DO UPDATE SET fails=excluded.fails, "
                             "last_fail=excluded.last_fail",
                             (source_id, n, now))
            conn.execute("COMMIT")
            return opened
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


_LIMITERS: dict[tuple[str, str], Limiter] = {}


def _store_path() -> Path:
    from poe2mcp import config

    return config.DB_DIR / "ratelimit.db"


def get_limiter(source_id: str, policy: str | None = None) -> Limiter:
    src = SOURCES[source_id]
    pname = policy or src.default_policy
    key = (source_id, pname)
    lim = _LIMITERS.get(key)
    if lim is None:
        lim = Limiter(source_id, src.policies[pname], store=_store_path())
        _LIMITERS[key] = lim
    return lim


def all_status() -> list[dict]:
    """Configured budgets for every source plus live machine-wide usage."""
    out = []
    for src in SOURCES.values():
        circuit = round(circuit_remaining(src.id), 1)
        for pname, pol in src.policies.items():
            entry = get_limiter(src.id, pname).status()
            entry["enabled"] = src.enabled
            entry["note"] = pol.note
            entry["terms"] = src.terms
            entry["circuit_open_s"] = circuit
            out.append(entry)
    return out
