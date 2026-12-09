"""PobEngine host logic against a fake worker (no PoB runtime, no network): cancellation, parallel
mutations, PoB version switches mid-session, export failures, account import, PoB setup/update."""

from __future__ import annotations

import asyncio
import json
import re
import threading
from pathlib import Path

import pytest

from poe2mcp.pob import engine as engine_mod
from poe2mcp.pob import setup
from poe2mcp.pob.engine import PobEngine
from poe2mcp.pob.runtime import PobError, PobWorker


def xml_of(life: int, extra: str = "") -> str:
    return f'<PathOfBuilding2 life="{life}"{extra}/>'


# What a fresh PoB process holds before any load: PoB's default "Unnamed build" (Main:Init).
DEFAULT_BUILD = "<PathOfBuilding2>UNNAMED</PathOfBuilding2>"


class FakeWorker:
    """Stands in for PobWorker: same locking contract (one round trip at a time), `state` is the
    loaded XML, slow commands sleep in the calling thread and abort() kills them like a dead process.
    A killed process restarts on the next call like the real one: a new generation holding PoB's
    default build (state None), which a pre-fix host would happily summarise and export.
    restart_before: commands before which the process is replaced (crash or version switch)."""

    instances: list[FakeWorker] = []

    def __init__(self, pob_dir, tag=None):
        self.pob_dir = Path(pob_dir)
        self.tag = tag or self.pob_dir.name
        self.loaded_key = None
        self.state: str | None = None
        self.slow: dict[str, float] = {}
        self.fail_once: set[str] = set()
        self.restart_before: set[str] = set()
        self.calls: list[str] = []
        self.stopped = False
        self.generation = 1
        self.abort_gen = 0
        self._mu = threading.Lock()
        self._killed = threading.Event()
        FakeWorker.instances.append(self)

    @property
    def alive(self) -> bool:
        return not self.stopped

    def abort(self) -> None:
        self.loaded_key = None
        self.abort_gen += 1
        self._killed.set()

    def _restart(self) -> None:
        self.generation += 1
        self.state = None
        self.loaded_key = None

    def stop(self) -> None:
        self.stopped = True

    def _summary(self) -> dict:
        life = int(re.search(r'life="(\d+)"', self.state or "").group(1)) if self.state else 0
        cfg = dict(re.findall(r'cfg_(\w+)="(\w+)"', self.state or ""))
        return {"character": {"pobDir": self.pob_dir.name}, "mainSkill": {"name": "X"},
                "stats": {"Life": life}, "config": cfg, "unsupportedCount": 0, "skillGroups": [],
                "pobWarnings": [], "unsupported": []}

    def call(self, cmd, args=None, timeout=90.0, *, abort_gen=None, start_gen=None):
        args = args or {}
        with self._mu:
            if abort_gen is not None and abort_gen != self.abort_gen:
                raise PobError(f"PoB call {cmd!r} was cancelled before it ran", fatal=True)
            if self._killed.is_set():              # the process was killed: a fresh worker starts
                self._killed.clear()
                self._restart()
            if cmd in self.restart_before:
                self.restart_before.discard(cmd)
                self._restart()
            if start_gen is not None and start_gen != self.generation:
                raise PobError("PoB worker restarted during the operation", fatal=True)
            self.calls.append(cmd)
            if cmd in self.slow and self._killed.wait(self.slow[cmd]):
                raise PobError("PoB worker exited during " + cmd, fatal=True)
            if cmd in self.fail_once:
                self.fail_once.discard(cmd)
                raise PobError(f"{cmd} failed")
            if cmd == "load_xml":
                self.state = args["xml"]
            elif cmd == "load_json":
                self.state = xml_of(args["character"]["life"])
                return {**self._summary(), "mainSkillChoice": {"tried": [{"group": 2, "skill": "Fireball", "dps": 10}],
                                                               "method": "m"}}
            elif cmd == "set_config":
                attr = f' cfg_{args["key"]}="{args["value"]}"'
                if self.state and attr not in self.state:        # the same value again changes nothing
                    self.state = re.sub(rf' cfg_{args["key"]}="\w*"', "", self.state).replace("/>", attr + "/>")
            elif cmd == "export_xml":
                return {"xml": self.state or DEFAULT_BUILD}
            elif cmd in ("minion_dps", "clear_alt"):
                return {"groups": []}
            elif cmd == "config_assumptions":
                return {"base": 0, "assumptions": []}
            return self._summary()


@pytest.fixture
def pob_dirs(tmp_path, monkeypatch):
    """Two fake PoB checkouts; `active` (mutable) decides which one setup.active() reports."""
    dirs = {"v1": tmp_path / "v1", "v2": tmp_path / "v2"}
    state = {"tag": "v1"}

    def active():
        return {"tag": state["tag"], "path": str(dirs[state["tag"]])}

    async def ensure_pob():
        return dirs[state["tag"]]

    monkeypatch.setattr(setup, "active", active)
    monkeypatch.setattr(setup, "ensure_pob", ensure_pob)
    monkeypatch.setattr(engine_mod, "PobWorker", FakeWorker)
    FakeWorker.instances = []
    return state


@pytest.fixture
async def eng(tmp_path, pob_dirs):
    e = PobEngine(db_path=tmp_path / "state.db")
    # Also what the unfixed engine would use: a worker injected before the first call.
    e._worker = FakeWorker(tmp_path / "v1")
    yield e


async def test_cancelled_call_never_leaks_another_builds_numbers(eng):
    """A07-pob-1: cancelling a call on build B must not leave B loaded under A's key."""
    a = await eng.load(xml_of(1887))
    b = await eng.load(xml_of(2220))
    worker = eng._worker
    assert worker.state == xml_of(2220)
    await eng.summary(a["build_id"])                      # A loaded again
    worker.slow["load_xml"] = 0.3
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(eng.summary(b["build_id"]), 0.05)
    worker.slow.clear()
    for _ in range(3):
        assert (await eng.summary(a["build_id"]))["stats"]["Life"] == 1887
    assert (await eng.summary(b["build_id"]))["stats"]["Life"] == 2220


async def test_parallel_mutations_of_one_build_keep_both(eng):
    """A07-pob-2: two in-flight mutations of one build both survive in the stored XML."""
    bid = (await eng.load(xml_of(1000)))["build_id"]
    r1, r2 = await asyncio.gather(eng.set_config(bid, "conditionMoving", "true"),
                                  eng.set_config(bid, "conditionFullLife", "true"))
    assert "error" not in r1 and "error" not in r2
    final = (await eng.summary(bid))["config"]
    assert final == {"conditionMoving": "true", "conditionFullLife": "true"}
    # undo steps back one change at a time
    assert set((await eng.undo(bid))["config"]) == {"conditionMoving"}
    assert (await eng.undo(bid))["config"] == {}


async def test_pob_switch_mid_session_restarts_worker_and_labels_truthfully(eng, pob_dirs):
    """A07-pob-3: after update_pob, results come from the new checkout and say so."""
    bid = (await eng.load(xml_of(1500)))["build_id"]
    old = eng._worker
    pob_dirs["tag"] = "v2"                                 # update_pob() from another process
    s = await eng.summary(bid)
    computed_by = s["character"]["pobDir"]
    assert computed_by == "v2" and "v2" in s["source"]
    assert old.stopped and eng._worker is not old
    assert s["stats"]["Life"] == 1500                     # the build was reloaded on the new worker
    b2 = await eng.load(xml_of(1600))
    row = eng._get(b2["build_id"])
    assert row["pob_version"] == "v2"


async def test_failed_export_after_mutation_does_not_leak_unsaved_state(eng):
    """A07-pob-6: the worker holds a change that was never stored; the next read must reload."""
    bid = (await eng.load(xml_of(1000)))["build_id"]
    eng._worker.fail_once.add("export_xml")
    with pytest.raises(PobError):
        await eng.set_config(bid, "conditionMoving", "true")
    assert (await eng.summary(bid))["config"] == {}


async def test_account_character_loads_through_pob_importer(eng, monkeypatch):
    from poe2mcp.account import api as account_api

    async def fake_get_character(name):
        assert name == "MyWitch"
        return {"pob_character": {"name": name, "life": 1234}}

    monkeypatch.setattr(account_api, "get_character", fake_get_character)
    r = await eng.load("account: MyWitch")
    assert r["stats"]["Life"] == 1234 and r["main_skill_choice"]["groups"][0]["skill"] == "Fireball"
    assert "build_set_config" in r["main_skill_choice"]["note"]
    row = eng._get(r["build_id"])
    assert row["origin"] == "account:MyWitch" and row["xml"] == xml_of(1234)
    # stored like any build: later calls reuse it
    assert (await eng.summary(r["build_id"]))["stats"]["Life"] == 1234


async def test_worker_restart_mid_mutation_never_saves_the_default_build(eng):
    """CR2-01: the process is replaced between round trips of one mutation (pob_update from
    another process, a crash): the fresh process holds PoB's default build. The mutation must
    fail and store nothing, instead of saving that blank build over the user's."""
    bid = (await eng.load(xml_of(1000)))["build_id"]
    eng._worker.restart_before.add("export_xml")
    with pytest.raises(PobError, match="restarted"):
        await eng.set_config(bid, "conditionMoving", "true")
    assert eng._get(bid)["xml"] == xml_of(1000)
    assert eng._db().execute("SELECT COUNT(*) FROM pob_undo").fetchone()[0] == 0
    # the next call reloads the stored build explicitly
    s = await eng.summary(bid)
    assert s["stats"]["Life"] == 1000 and eng._worker.state == xml_of(1000)
    # a read on a replaced process fails too, instead of returning the default build's numbers
    eng._worker.restart_before.add("summary")
    with pytest.raises(PobError, match="restarted"):
        await eng.summary(bid)
    assert (await eng.summary(bid))["stats"]["Life"] == 1000


async def test_worker_restart_during_account_import_stores_nothing(eng, monkeypatch):
    from poe2mcp.account import api as account_api

    async def fake_get_character(name):
        return {"pob_character": {"name": name, "life": 1234}}

    monkeypatch.setattr(account_api, "get_character", fake_get_character)
    eng._worker.restart_before.add("export_xml")
    with pytest.raises(PobError):
        await eng.load("account:MyWitch")
    assert eng._db().execute("SELECT COUNT(*) FROM pob_builds").fetchone()[0] == 0


def test_aborted_call_never_starts_a_process(tmp_path, monkeypatch):
    """CR2-04: a call issued before abort() (an orphan still waiting for the lock) must not
    start a fresh process nor run its cancelled command."""
    w = PobWorker(tmp_path)
    started = []
    monkeypatch.setattr(w, "start", lambda *a, **k: started.append(1))
    gen = w.abort_gen
    w.abort()
    with pytest.raises(PobError, match="cancelled"):
        w.call("rank_nodes", {}, abort_gen=gen)
    # a pinned generation that is gone is refused without auto-starting either
    with pytest.raises(PobError, match="restarted"):
        w.call("export_xml", {}, start_gen=w.generation)
    assert started == []


async def test_parallel_mutations_from_two_processes_keep_both(tmp_path, pob_dirs):
    """FX1-8 / R4-S14: two server processes (own engine and worker, one state DB) change one
    build at once. Both changes survive and undo steps back through both, no phantom step."""
    db = tmp_path / "shared.db"
    a, b = PobEngine(db_path=db), PobEngine(db_path=db)
    a._worker, b._worker = FakeWorker(tmp_path / "v1"), FakeWorker(tmp_path / "v1")
    bid = (await a.load(xml_of(1000)))["build_id"]
    await b.summary(bid)                                   # B has the original loaded too
    a._worker.slow["set_config"] = 0.3                     # A reads, then B saves first
    ra, rb = await asyncio.gather(a.set_config(bid, "usePowerCharges", "false"),
                                  b.set_config(bid, "conditionEnemyIsolated", "false"))
    assert ra["config"]["usePowerCharges"] == "false" and rb["config"]["conditionEnemyIsolated"] == "false"
    final = (await b.summary(bid))["config"]
    assert final == {"usePowerCharges": "false", "conditionEnemyIsolated": "false"}
    assert set((await a.undo(bid))["config"]) == {"conditionEnemyIsolated"}
    assert (await b.undo(bid))["config"] == {}
    with pytest.raises(ValueError, match="nothing to undo"):
        await a.undo(bid)


async def test_no_op_edit_pushes_no_undo_step(eng):
    """FX1-9: the same value again is no change: said so, and no undo step to waste."""
    bid = (await eng.load(xml_of(1000)))["build_id"]
    await eng.set_config(bid, "conditionMoving", "true")
    again = await eng.set_config(bid, "conditionMoving", "true")
    assert again["no_change"].startswith("no change:")
    assert eng._db().execute("SELECT COUNT(*) FROM pob_undo").fetchone()[0] == 1
    assert (await eng.undo(bid))["config"] == {}
    with pytest.raises(ValueError, match="nothing to undo"):
        await eng.undo(bid)


async def test_failed_undo_reload_leaves_the_undo_unapplied(eng):
    """CR2-09: the previous XML is loaded before the undo is committed, so a retry after a failed
    reload undoes one step, not two."""
    bid = (await eng.load(xml_of(1000)))["build_id"]
    await eng.set_config(bid, "a", "1")
    await eng.set_config(bid, "b", "1")
    eng._worker.fail_once.add("load_xml")
    with pytest.raises(PobError):
        await eng.undo(bid)
    assert eng._db().execute("SELECT COUNT(*) FROM pob_undo").fetchone()[0] == 2
    assert eng._get(bid)["xml"] == xml_of(1000, ' cfg_a="1" cfg_b="1"')
    assert (await eng.undo(bid))["config"] == {"a": "1"}


async def test_account_character_errors_are_clear(eng, monkeypatch):
    from poe2mcp.account import api as account_api

    async def not_logged_in(name):
        raise account_api.NotLoggedIn("not logged in: ask the user to run `uv run python -m poe2mcp.cli login`")

    monkeypatch.setattr(account_api, "get_character", not_logged_in)
    with pytest.raises(engine_mod.BuildSourceError, match="not logged in"):
        await eng.load("account:Someone")
    with pytest.raises(ValueError, match="character name"):
        await eng.load("account:  ")


def test_worker_unreadable_reply_is_fatal(tmp_path):
    """A07-pob-1: a torn reply (AssertionError/ValueError from the pipe) restarts the worker."""
    class Conn:
        def poll(self, t):
            return True

        def recv_bytes(self):
            raise AssertionError("two readers")

        def send_bytes(self, b):
            pass

        def close(self):
            pass

    class Proc:
        exitcode = None

        def is_alive(self):
            return True

        def join(self, t):
            pass

        def kill(self):
            pass

    w = PobWorker(tmp_path)
    w._conn, w._proc, w.loaded_key = Conn(), Proc(), "k"
    with pytest.raises(PobError) as ei:
        w._recv(1.0, "summary")
    assert ei.value.fatal and w._conn is None and w.loaded_key is None


# -- setup / update ---------------------------------------------------------------------------

@pytest.fixture
def pob_root(tmp_path, monkeypatch):
    root = tmp_path / "pob"
    monkeypatch.setattr(setup, "POB_ROOT", root)
    monkeypatch.setattr(setup, "ACTIVE_FILE", root / "active.json")
    return root


def _checkout(root: Path, tag: str) -> Path:
    p = root / tag / "src"
    p.mkdir(parents=True)
    (p / "HeadlessWrapper.lua").write_text("--")
    return root / tag


def test_active_survives_a_moved_home(pob_root):
    _checkout(pob_root, "v0.23.1")
    pob_root.joinpath("active.json").write_text(json.dumps(
        {"tag": "v0.23.1", "path": "D:\\old\\place\\vendor\\pob\\v0.23.1"}))
    info = setup.active()
    assert info["tag"] == "v0.23.1" and Path(info["path"]) == pob_root / "v0.23.1"


async def test_missing_checkout_reinstalls_the_recorded_tag(pob_root, monkeypatch):
    """A07-pob-7: never a silent jump to the latest release."""
    pob_root.mkdir()
    pob_root.joinpath("active.json").write_text(json.dumps({"tag": "v0.23.1", "path": "gone"}))
    installed = []

    async def fake_install(tag):
        installed.append(tag)
        return _checkout(pob_root, tag)

    async def no_latest():
        raise AssertionError("latest_tag must not be consulted")

    monkeypatch.setattr(setup, "install", fake_install)
    monkeypatch.setattr(setup, "latest_tag", no_latest)
    assert await setup.ensure_pob() == pob_root / "v0.23.1"
    assert installed == ["v0.23.1"]


async def test_check_update_and_cli(pob_root, monkeypatch, capsys):
    from poe2mcp.pob import __main__ as cli

    _checkout(pob_root, "v0.23.1")
    setup._set_active("v0.23.1", pob_root / "v0.23.1")

    async def latest():
        return "v0.24.0"

    async def fake_install(tag):
        return _checkout(pob_root, tag)

    monkeypatch.setattr(setup, "latest_tag", latest)
    monkeypatch.setattr(setup, "install", fake_install)
    st = await setup.check_pob_update()
    assert st == {"active": "v0.23.1", "latest": "v0.24.0", "update_available": True, "installed": ["v0.23.1"]}
    assert await cli._main(["check"]) == 0
    assert json.loads(capsys.readouterr().out)["latest"] == "v0.24.0"
    assert await cli._main(["update"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["tag"] == "v0.24.0" and out["previous"] == "v0.23.1" and out["changed"] is True
    assert setup.active()["tag"] == "v0.24.0"
    assert await cli._main(["bogus"]) == 2


def test_downlevel_rewrites_compound_assignment_only_outside_strings():
    """PoB v0.24.0 uses `x += 1` (its own LuaJIT fork); stock LuaJIT needs `x = x + (1)`."""
    src = "\n".join([
        "\t\t\t\tcount += 1",
        '\tif c == "{" then depth += 1 elseif c == "}" then depth -= 1 end',
        '\turl ..= "/" .. encodedLeague',
        "\ty += self.controls.x:IsShown() and 24 or 0",
        "\tt[k] -= 1",
        "\tq.n += 1 -- x += 2",
        '\tlocal a = s:match("^(%d+)%s*=%s*(%d+)$")',
        "\tif x <= 3 and y ~= 2 and z == 1 then end",
        '\tlocal s = "a += b"',
    ])
    out, n, bad = setup.downlevel_lua(src)
    assert n == 7 and bad == []
    assert out.split("\n") == [
        "\t\t\t\tcount = count + (1)",
        '\tif c == "{" then depth = depth + (1) elseif c == "}" then depth = depth - (1) end',
        '\turl = url .. ("/" .. encodedLeague)',
        "\ty = y + (self.controls.x:IsShown() and 24 or 0)",
        "\tt[k] = t[k] - (1)",
        "\tq.n = q.n + (1) -- x += 2",
        '\tlocal a = s:match("^(%d+)%s*=%s*(%d+)$")',
        "\tif x <= 3 and y ~= 2 and z == 1 then end",
        '\tlocal s = "a += b"',
    ]


async def test_update_refuses_a_release_stock_luajit_cannot_load(pob_root, monkeypatch):
    """v0.24.0 also uses `?.`, `continue` and `|x| -> e` lambdas: activating it broke every build_*
    call. The update must keep the working engine and say why; check must not keep offering it."""
    _checkout(pob_root, "v0.23.1")
    setup._set_active("v0.23.1", pob_root / "v0.23.1")

    async def latest():
        return "v0.24.0"

    async def fake_install(tag):
        if (pob_root / tag).is_dir():          # already on disk: install() reuses it
            return pob_root / tag
        p = _checkout(pob_root, tag)
        (p / "src" / "Main.lua").write_text("local x = a?.b\ncount += 1\n")
        return p

    monkeypatch.setattr(setup, "latest_tag", latest)
    monkeypatch.setattr(setup, "install", fake_install)
    res = await setup.update_pob()
    assert res["changed"] is False and res["refused"] == "v0.24.0" and "src/Main.lua:1" in res["problems"][0]
    assert setup.active()["tag"] == "v0.23.1"
    st = await setup.check_pob_update()
    assert st["update_available"] is False and "v0.24.0" in st["latest_blocked"]
    # compound assignment alone is fine: it is rewritten
    (pob_root / "v0.24.0" / "src" / "Main.lua").write_text("count += 1\n")
    for f in (".poe2mcp-compat.json", ".poe2mcp-downlevel-1"):
        (pob_root / "v0.24.0" / f).unlink()
    res = await setup.update_pob()
    assert res["changed"] is True and setup.active()["tag"] == "v0.24.0"
    assert (pob_root / "v0.24.0" / "src" / "Main.lua").read_text() == "count = count + (1)\n"


async def test_fresh_install_falls_back_to_known_good_when_latest_is_refused(pob_root, monkeypatch):
    """Clean clone: ensure_pob() installed v0.24.0, the gate refused it and no engine was left."""
    installed = []

    async def latest():
        return "v0.24.0"

    async def fake_install(tag):
        installed.append(tag)
        if (pob_root / tag).is_dir():
            return pob_root / tag
        p = _checkout(pob_root, tag)
        if tag == "v0.24.0":
            (p / "src" / "Main.lua").write_text("local x = a?.b\n")
        return p

    monkeypatch.setattr(setup, "latest_tag", latest)
    monkeypatch.setattr(setup, "install", fake_install)
    assert await setup.ensure_pob() == pob_root / setup.KNOWN_GOOD_TAG
    assert installed == ["v0.24.0", setup.KNOWN_GOOD_TAG] and setup.active()["tag"] == setup.KNOWN_GOOD_TAG


async def test_pob_update_tool(pob_root, monkeypatch):
    from poe2mcp import server

    _checkout(pob_root, "v0.23.1")
    setup._set_active("v0.23.1", pob_root / "v0.23.1")

    async def latest():
        return "v0.23.1"

    monkeypatch.setattr(setup, "latest_tag", latest)
    server.load_modules()
    res = await server.mcp.call_tool("pob_update", {})
    text = res.content[0].text
    assert '"update_available": false' in text and "apply=true" in text
    res = await server.mcp.call_tool("pob_update", {"apply": True, "tag": "../evil"})
    assert "PoB update failed" in res.content[0].text and "suspicious tag" in res.content[0].text


def test_pob_update_rejects_drive_relative_tag(pob_root):
    """CR2-06: on Windows POB_ROOT / 'D:foo' is 'D:foo', outside POB_ROOT."""
    for tag in ("D:foo", "../evil", "v1/../../x", ".hidden", "C:\\x"):
        with pytest.raises(ValueError, match="suspicious tag"):
            setup._check_tag(tag)
    assert setup._check_tag("v0.23.1") == pob_root / "v0.23.1"


async def test_concurrent_installs_extract_off_loop_into_separate_dirs(pob_root, monkeypatch):
    """CR2-05: extraction runs in a worker thread (the event loop keeps serving tools), and two
    installs of one tag never share a temp dir; no .partial dir is left behind."""
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("PathOfBuilding-PoE2-v9/src/HeadlessWrapper.lua", "--")
    data = buf.getvalue()

    class Res:
        content = data

    class Client:
        async def get(self, *a, **k):
            await asyncio.sleep(0)
            return Res()

    threads, dests = [], []
    real_extract = setup._extract

    def extract(blob, dest):
        threads.append(threading.current_thread() is threading.main_thread())
        dests.append(dest)
        return real_extract(blob, dest)

    monkeypatch.setattr(setup, "client", lambda: Client())
    monkeypatch.setattr(setup, "_extract", extract)
    monkeypatch.setattr(setup, "_checkout_ok", lambda p: (p / "src" / "HeadlessWrapper.lua").is_file())
    r1, r2 = await asyncio.gather(setup.install("v9"), setup.install("v9"))
    assert r1 == r2 == pob_root / "v9" and (r1 / "src" / "HeadlessWrapper.lua").is_file()
    assert threads and not any(threads)
    assert len(set(dests)) == len(dests)
    assert not [p for p in pob_root.iterdir() if p.name.endswith(".partial")]
