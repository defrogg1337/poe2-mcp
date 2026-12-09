"""PoB worker: Path of Building (PoE2) running in lupa's LuaJIT inside a separate process.

Why a process: PoB keeps global state, can hang or corrupt itself on a bad build, and LuaJIT
cannot be interrupted from Python. A spawned process gives us a hard timeout (kill) and a clean
restart, and keeps the 1-2 GB Lua heap out of the MCP server process.

Protocol: the host sends one JSON request ({"cmd", "args"}) as bytes over a Pipe, the worker
answers with one JSON reply ({"ok", "result"} or {"ok": false, "error", "fatal"}). The bridge
(bridge.lua) implements the commands. Warm start: PoB initialises once per worker; a build is
loaded once and reused until the host loads another one.
"""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import sys
import threading
import time
from pathlib import Path

BRIDGE = Path(__file__).with_name("bridge.lua")

START_TIMEOUT_S = 240.0
DEFAULT_TIMEOUT_S = 90.0


class PobError(RuntimeError):
    """A command failed; the worker is still usable unless `fatal`."""

    def __init__(self, msg: str, fatal: bool = False, log: list[str] | None = None):
        super().__init__(msg)
        self.fatal = fatal
        self.log = log or []


class PobTimeout(PobError):
    def __init__(self, msg: str):
        super().__init__(msg, fatal=True)


# --------------------------------------------------------------------------- worker side ----

def _silence_std_streams() -> None:
    """Point fds 0/1 at devnull: LuaJIT/PoB must never read the MCP stdin or write the MCP
    stdout, which the spawned child may otherwise share with the server."""
    try:
        null = os.open(os.devnull, os.O_RDWR)
        os.dup2(null, 0)
        os.dup2(null, 1)
    except OSError:
        pass
    sys.stdout = open(os.devnull, "w")  # noqa: SIM115 — lives for the process


def _worker_main(conn, src_dir: str) -> None:
    _silence_std_streams()
    t0 = time.perf_counter()
    try:
        from lupa import luajit21

        from poe2mcp.pob.codec import deflate, inflate

        os.chdir(src_dir)
        lua = luajit21.LuaRuntime(unpack_returned_tuples=True, encoding=None)
        host = lua.table()
        host[b"inflate"] = lambda data: inflate(bytes(data))
        host[b"deflate"] = lambda data: deflate(bytes(data))
        dispatch = lua.execute(BRIDGE.read_bytes(), host)
        conn.send_bytes(json.dumps({"ready": True, "startup_s": time.perf_counter() - t0}).encode())
    except BaseException as e:  # noqa: BLE001 — report any startup failure to the host
        conn.send_bytes(json.dumps({"ready": False, "error": f"{type(e).__name__}: {e}"}).encode())
        return
    while True:
        try:
            req = conn.recv_bytes()
        except (EOFError, OSError):
            return
        if req == b"exit":
            return
        try:
            reply = dispatch(req)
        except BaseException as e:  # noqa: BLE001 — Lua errors outside the bridge's xpcall
            reply = json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}", "fatal": True}).encode()
        conn.send_bytes(bytes(reply))


# ----------------------------------------------------------------------------- host side ----

class PobWorker:
    """Synchronous handle to one worker process.

    call() holds a lock for the whole round trip: a host thread orphaned by a cancelled async
    caller (asyncio.to_thread cannot stop it) keeps the pipe until its reply is read, so the next
    call never reads that reply as its own. abort() is the one lock-free entry: it kills the
    process and bumps `abort_gen`; a call made before the abort (passed its abort_gen) refuses to
    run once it gets the lock, so an orphan still waiting for the lock or not yet started never
    starts a process or runs its cancelled command.

    `generation` counts process starts. A fresh process holds PoB's default build, not the
    host's, so a multi-step operation pins the generation it loaded its build in (start_gen):
    a call under another generation fails instead of auto-starting a process and running on
    (or exporting) the default build."""

    def __init__(self, pob_dir: Path, tag: str | None = None):
        self.pob_dir = Path(pob_dir)
        self.tag = tag or self.pob_dir.name   # PoB release this worker runs (results carry it)
        self._proc: mp.Process | None = None
        self._conn = None
        self._mu = threading.RLock()
        self.startup_s: float | None = None
        self.loaded_key: str | None = None   # which build XML is currently loaded (host-defined)
        self.generation = 0
        self.abort_gen = 0

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.is_alive()

    def start(self, timeout: float = START_TIMEOUT_S) -> float:
        if self.alive:
            return self.startup_s or 0.0
        ctx = mp.get_context("spawn")
        parent, child = ctx.Pipe()
        proc = ctx.Process(target=_worker_main, args=(child, str(self.pob_dir / "src")),
                           name="poe2mcp-pob", daemon=True)
        t0 = time.perf_counter()
        proc.start()
        child.close()
        self._proc, self._conn = proc, parent
        msg = self._recv(timeout, "PoB startup")
        if not msg.get("ready"):
            self.stop()
            raise PobError(f"PoB worker failed to start: {msg.get('error')}", fatal=True)
        self.startup_s = time.perf_counter() - t0
        self.loaded_key = None
        self.generation += 1
        return self.startup_s

    def stop(self) -> None:
        with self._mu:
            self._stop()

    def _stop(self) -> None:
        proc, conn = self._proc, self._conn
        self._proc = self._conn = None
        self.loaded_key = None
        if conn is not None:
            try:
                conn.send_bytes(b"exit")
            except (OSError, ValueError):
                pass
        if proc is not None:
            proc.join(2)
            if proc.is_alive():
                proc.kill()
                proc.join(2)
        if conn is not None:
            conn.close()

    def abort(self) -> None:
        """Kill the process now, without waiting for a running call (see the class docstring).
        The call in flight then fails as fatal and the next call starts a fresh worker."""
        self.loaded_key = None
        self.abort_gen += 1
        proc = self._proc
        if proc is not None and proc.is_alive():
            proc.kill()

    def _recv(self, timeout: float, what: str) -> dict:
        conn, proc = self._conn, self._proc
        if conn is None or proc is None:
            raise PobError(f"PoB worker stopped during {what}", fatal=True)
        deadline = time.monotonic() + timeout
        try:
            # Poll in slices so a crashed or aborted worker is noticed at once, not at the deadline.
            while not conn.poll(0.25):
                if not proc.is_alive():
                    code = proc.exitcode
                    self.stop()
                    raise PobError(f"PoB worker exited (code {code}) during {what}", fatal=True)
                if time.monotonic() > deadline:
                    self.stop()
                    raise PobTimeout(f"{what} timed out after {timeout:.0f}s; worker restarted")
            return json.loads(conn.recv_bytes())
        except PobError:
            raise
        except Exception as e:  # noqa: BLE001 — a torn or foreign message: the pipe state is unknown
            self.stop()
            raise PobError(f"PoB worker reply unreadable during {what} ({type(e).__name__}: {e}); "
                           "worker restarted", fatal=True) from None

    def call(self, cmd: str, args: dict | None = None, timeout: float = DEFAULT_TIMEOUT_S, *,
             abort_gen: int | None = None, start_gen: int | None = None) -> dict:
        """Run one bridge command. Fatal errors (PoB error prompt, Lua crash, timeout) stop the
        worker so the next call starts a fresh one.
        abort_gen: the caller's view of abort_gen; an abort since then cancels this call.
        start_gen: the process generation the caller's build lives in; no auto-start then."""
        with self._mu:
            if abort_gen is not None and abort_gen != self.abort_gen:
                raise PobError(f"PoB call {cmd!r} was cancelled before it ran", fatal=True)
            if start_gen is not None and (not self.alive or self.generation != start_gen):
                raise PobError(f"PoB worker restarted during the operation (before {cmd!r}): the build it had "
                               "loaded is gone; nothing was saved — retry the call", fatal=True)
            if not self.alive:
                self.start()
            conn = self._conn
            if conn is None:
                raise PobError("PoB worker is not running", fatal=True)
            try:
                conn.send_bytes(json.dumps({"cmd": cmd, "args": args or {}}).encode())
            except (OSError, ValueError) as e:
                self.stop()
                raise PobError(f"PoB worker pipe broken: {e}", fatal=True) from None
            msg = self._recv(timeout, cmd)
            if msg.get("ok"):
                return msg["result"]
            fatal = bool(msg.get("fatal"))
            if fatal:
                self.stop()
            raise PobError(str(msg.get("error")), fatal=fatal, log=msg.get("log") or [])
