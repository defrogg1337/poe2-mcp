"""Server-level tools: request budgets, server health and patch-day readiness.

`context_plan` and `data_status` are owned by the playbook/data workstreams and live in
their own modules; this module only covers what the core owns. readiness_status() reads the
other subsystems' status functions (imported lazily, each check isolated) and condenses them
into one row per component with the exact tool or command that fixes it.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import Counter
from datetime import date, datetime

from poe2mcp import ratelimit

READY_MAX_CHARS = 3000
PATCH_CHECK_STALE_S = 12 * 3600       # forum check older than this: re-check before relying on it
WIKI_STALE_DAYS = 14
_BOSS_PATCH_RE = re.compile(r'^ {6}patch: "?(\d+(?:\.\d+)+)"?\s*$', re.M)

FIX_DATA = "data_refresh()"
FIX_WEIGHTS = "data_refresh(only='weights') (~5 min)"
FIX_POB = "pob_update(apply=true) (~420 MB) or terminal: uv run python -m poe2mcp.pob update"
FIX_BOSSES = "terminal: uv run python -m poe2mcp.data.bosses refresh"
FIX_KB = "kb_check_patches()"
FIX_WIKI = "terminal: uv run python -m poe2mcp.kb crawl-wiki-incremental"
FIX_LEAGUE = "league_info() and trade_leagues(); pass league='<name>' to trade tools until listed"
FIX_CRAFT = "craft_rules_status(patch='1.0', diff_from='0.5')"
LEGEND = ("ok; stale = fix now; missing = never fetched; waiting = nothing to do until the "
          "launch / an earlier step; optional; unchecked = check_remote=false; unknown = check failed")


def _today() -> date:
    return date.today()


def _cut(s, n: int) -> str:
    s = str(s)
    return s if len(s) <= n else s[:n - 1] + "…"


def _row(status: str, now: str, fix: str | None = None, note: str | None = None) -> dict:
    out = {"status": status, "now": _cut(now, 170)}
    if fix:
        out["fix"] = fix
    if note:
        out["note"] = _cut(note, 190)
    return out


def _vt(v: str | None) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v or ""))


def _upcoming(today: date) -> tuple[str, str] | None:
    """(patch, launch date) of the next launch still ahead, else None."""
    from poe2mcp import patch as P

    ahead = [(p, d) for p, d in P.RELEASES.items() if date.fromisoformat(d) > today]
    return min(ahead, key=lambda x: x[1]) if ahead else None


# -- component checks (each returns one row; readiness() isolates their failures) -------------

def _game_data(meta: dict, empty: bool, upd: dict | None) -> tuple[dict, bool]:
    """(row, game data stale or missing)."""
    if empty:
        return _row("missing", "game.db is empty", FIX_DATA), True
    now = (f"RePoE {meta.get('repoe_version')}, tree {meta.get('tree_version')} "
           f"(ingested {str(meta.get('ingested_at') or '?')[:10]})")
    if upd is None:
        return _row("unchecked", now), False
    srcs, errs = upd.get("sources") or {}, upd.get("errors") or {}
    stale = [n for n in ("repoe", "tree") if (srcs.get(n) or {}).get("stale")]
    failed = [n for n in ("repoe", "tree") if n in errs]
    latest = ", ".join(f"{n} {srcs[n]['latest']}" for n in stale)
    if stale:
        fix = "data_refresh(only='tree')" if stale == ["tree"] else FIX_DATA
        return _row("stale", f"{now}; upstream newer: {latest}", fix), True
    if failed:
        return _row("unknown", now, "data_status()",
                    f"upstream check failed: {errs[failed[0]]}"), False
    return _row("ok", f"{now} = upstream"), False


def _pob_data(meta: dict, empty: bool, upd: dict | None) -> dict:
    cur = meta.get("pob_data_version")
    label = f"PoB data (RePoE mirror) {cur}"
    note = "unique-item texts only, ingested with RePoE; the calc engine is pob_engine"
    if empty:
        return _row("missing", "PoB data (RePoE mirror): not ingested", FIX_DATA)
    if upd is None:
        return _row("unchecked", label, note=note)
    src = (upd.get("sources") or {}).get("pob_data")
    if src is None:
        err = (upd.get("errors") or {}).get("pob_data", "no answer")
        return _row("unknown", label, "data_status()", f"upstream check failed: {err}")
    if src.get("stale"):
        return _row("stale", f"{label}, mirror has {src['latest']}", FIX_DATA, note)
    return _row("ok", f"{label} = mirror", note=note)


async def _pob_engine(check_remote: bool) -> dict:
    from poe2mcp.pob import setup

    if not check_remote:
        cur = setup.active()
        return _row("unchecked" if cur else "missing",
                    f"PoB engine {cur['tag'] if cur else 'not installed'}", None if cur else FIX_POB)
    info = await setup.check_pob_update()
    act, latest = info.get("active"), info.get("latest")
    now = f"PoB engine {act or 'not installed'}, latest {latest}"
    if act is None:
        return _row("missing", now, FIX_POB)
    if info.get("update_available"):
        return _row("stale", now, FIX_POB,
                    "build_* use the new engine from their next call; old checkouts stay for rollback; "
                    "a release this MCP's LuaJIT cannot load is refused and the current engine kept")
    if info.get("latest_blocked"):
        return _row("ok", now, note=f"newest release not usable yet: {info['latest_blocked']}")
    return _row("ok", now)


def _weights(st: dict, game_stale: bool) -> dict:
    active = st.get("active_version")
    sampled = sorted({p for v in (st.get("by_source") or {}).values() for p in v})
    now = f"{st.get('published', 0)} estimated weights, sampled {', '.join(sampled) or '-'}; game {active}"
    if not st.get("published"):
        return _row("missing", now, FIX_WEIGHTS, "crafting odds need them")
    if st.get("stale"):
        return _row("stale", now, FIX_WEIGHTS, "sampled for another patch: odds use old weights")
    if game_stale:
        return _row("waiting", now, f"{FIX_WEIGHTS} after {FIX_DATA}",
                    "new game data is upstream; re-crawl weights once it is ingested")
    if any(p != active for p in sampled):
        return _row("ok", now, note="same patch line as the game data; re-crawl optional")
    return _row("ok", now)


def _bosses(game_version: str | None, game_stale: bool) -> dict:
    from poe2mcp.data import bosses

    path = bosses.BOSSES_YAML
    text = path.read_text(encoding="utf-8")
    patches = _BOSS_PATCH_RE.findall(text)
    if not patches:
        return _row("missing", "no boss life records", FIX_BOSSES)
    bp = max(patches, key=_vt)
    mdate = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d")
    game3 = ".".join((game_version or "").split(".")[:3])
    now = f"boss life/hits for patch {bp} (file {mdate}); game {game3 or '?'}"
    if game3 and _vt(game3) > _vt(bp):
        return _row("stale", now, FIX_BOSSES, "boss_readiness numbers are from an older patch")
    if game_stale:
        return _row("waiting", now, f"{FIX_BOSSES} after {FIX_DATA}")
    return _row("ok", now)


def _kb_patch_notes(now_epoch: float) -> dict:
    from poe2mcp.kb import patchnotes, state
    from poe2mcp.kb.model import version_matches

    last = state.get("patch_last_check") or {}
    official = patchnotes.official_versions()
    has_10 = any(version_matches(v, "1.0") for v in official)
    notes = (f"official notes up to {official[-1] if official else '-'}; "
             f"1.0 notes {'present' if has_10 else 'MISSING'}")
    epoch = float(last.get("epoch") or 0)
    if not epoch:
        return _row("stale", f"forum never checked; {notes}", FIX_KB)
    age_h = max(0.0, now_epoch - epoch) / 3600
    ok = bool(last.get("ok"))
    err = str(last.get("error") or "")
    check = f"last forum check {age_h:.0f} h ago {'ok' if ok else 'FAILED'}"
    note = None
    if not ok and "network blocked" in err:
        note = "that failure came from a run with network blocked (tests/audit), not the forum"
    elif not ok:
        note = f"error: {err}"
    if not ok or age_h * 3600 > PATCH_CHECK_STALE_S or not has_10:
        return _row("stale", f"{check}; {notes}", FIX_KB, note)
    return _row("ok", f"{check}; {notes}", note="on launch day re-run kb_check_patches() for hotfix notes")


def _wiki(today: date) -> dict:
    from poe2mcp.kb import state

    last = state.get("wiki_last_crawl")
    if not last:
        return _row("optional", "wiki incremental crawl never run (KB uses wiki pages saved earlier)", FIX_WIKI)
    age = (today - date.fromisoformat(str(last)[:10])).days
    now = f"wiki last crawled {str(last)[:10]} ({age} d ago)"
    return _row("stale", now, FIX_WIKI) if age > WIKI_STALE_DAYS else _row("ok", now)


async def _leagues(check_remote: bool, today: date) -> dict:
    from poe2mcp.prices import api, ninja, settings
    from poe2mcp.trade import client as tc

    pinned = settings.get(api.LEAGUE_KEY)
    if not check_remote:
        return _row("unchecked", f"prices league {'pinned to ' + pinned if pinned else 'auto'}")
    parts, failed, challenge, ninja_names, trade_default = [], [], None, [], None
    try:
        lgs = await api.leagues()
        ninja_names = [lg.get("name") for lg in lgs if not lg.get("private")]
        challenge = ninja.pick_challenge_league(lgs)
        parts.append(f"prices {pinned or challenge or 'Standard'} ({'pinned' if pinned else 'auto'})")
    except Exception as e:  # noqa: BLE001 — one source down still shows the other
        failed.append(f"poe.ninja: {type(e).__name__}")
    try:
        trade_default = tc.pick_default_league(await tc.leagues())
        parts.append(f"trade default {trade_default}")
    except Exception as e:  # noqa: BLE001
        failed.append(f"trade: {type(e).__name__}")
    now = "; ".join(parts + [f"{f} failed" for f in failed]) or "no league source answered"
    if failed and not parts:
        return _row("unknown", now, FIX_LEAGUE)
    if pinned and ninja_names and pinned not in ninja_names:
        return _row("stale", now, "league_info(set_league='auto')",
                    f"pinned league {pinned!r} is not listed any more")
    no_season = challenge is None and trade_default in (None, "Standard")
    up = _upcoming(today)
    if no_season:
        note = ("only permanent leagues are listed. At launch prices switch by themselves once "
                "poe.ninja lists the new league (auto mode); trade_leagues is cached up to 4 h")
        if pinned:
            note = f"pinned to {pinned!r}: league_info(set_league='auto') to follow the new league"
        return _row("waiting" if up else "stale", now, FIX_LEAGUE, note)
    note = "pinned: league_info(set_league='auto') follows new leagues" if pinned else None
    return _row("ok", now, note=note)


def _craft_rules(today: date) -> dict:
    from poe2mcp import patch as P
    from poe2mcp.craft.model import load_rules

    live, _ = P.live_patch(today)
    rules = load_rules(live)
    now = f"{live}: {rules.status}"
    up = _upcoming(today)
    if up and up[0] in P.KNOWN_RULE_PATCHES and up[0] != live:
        nxt = load_rules(up[0])
        conf = Counter(c.confidence for c in nxt.currencies.values())
        now += f"; {up[0]}: {nxt.status} (" + ", ".join(f"{k} {n}" for k, n in conf.most_common()) + ")"
        if rules.status == "live":
            return _row("ok", now, note=f"{up[0]} rules stay {nxt.status} until checked in the live "
                                        f"game: re-check {FIX_CRAFT} after {up[1]}")
    if rules.status != "live":
        return _row("stale", now, FIX_CRAFT,
                    "odds for new or changed currencies are estimates until confirmed in game")
    return _row("ok", now)


# -- assembly ----------------------------------------------------------------------------------

async def _guard(name: str, fn, *args) -> dict:
    try:
        res = fn(*args)
        if asyncio.iscoroutine(res):
            res = await res
        return res
    except Exception as e:  # noqa: BLE001 — one broken subsystem must not hide the others
        return _row("unknown", f"{name} check failed: {type(e).__name__}: {_cut(e, 90)}")


def _fit(out: dict, budget: int = READY_MAX_CHARS) -> dict:
    def size() -> int:
        return len(json.dumps(out, ensure_ascii=False))
    rows = out["parts"].values()
    for keep in (("stale", "missing", "unknown"), ()):          # notes of ok rows go first
        for r in rows:
            if size() <= budget:
                return out
            if r["status"] not in keep:
                r.pop("note", None)
    for n in (110, 70):
        if size() <= budget:
            break
        for r in rows:
            r["now"] = _cut(r["now"], n)
    if size() > budget:
        out.pop("legend", None)
    return out


async def readiness(check_remote: bool = True) -> dict:
    """One compact patch-day view; see readiness_status."""
    from poe2mcp.tools import gamedata

    today = _today()
    meta, empty, wst, repo_err = {}, True, None, None
    try:
        r = gamedata.repo()
        meta = r.meta()
        empty = r.is_empty()
        wst = None if empty else r.weights_status()
    except Exception as e:  # noqa: BLE001
        repo_err = f"{type(e).__name__}: {_cut(e, 90)}"

    async def updates():
        if not check_remote or empty:
            return None
        from poe2mcp.data import patchwatch
        try:
            return await patchwatch.check_updates(gamedata.repo().path)
        except Exception as e:  # noqa: BLE001
            return {"sources": {}, "errors": {n: f"{type(e).__name__}: {e}"
                                              for n in ("repoe", "tree", "pob_data")}}

    upd, engine, leagues = await asyncio.gather(
        updates(), _guard("PoB engine", _pob_engine, check_remote),
        _guard("leagues", _leagues, check_remote, today))

    parts: dict[str, dict] = {}
    if repo_err:
        parts["game_data"] = _row("unknown", f"game.db unreadable: {repo_err}", FIX_DATA)
        game_stale = True
    else:
        parts["game_data"], game_stale = _game_data(meta, empty, upd)
    parts["pob_data_mirror"] = _pob_data(meta, empty or bool(repo_err), upd)
    parts["pob_engine"] = engine
    parts["weights"] = (_row("missing", "no game data to match weights to", f"{FIX_WEIGHTS} after {FIX_DATA}")
                        if wst is None else await _guard("weights", _weights, wst, game_stale))
    parts["bosses"] = await _guard("boss data", _bosses, meta.get("active_version"), game_stale)
    parts["kb_patch_notes"] = await _guard("patch notes", _kb_patch_notes, time.time())
    parts["wiki"] = await _guard("wiki", _wiki, today)
    parts["leagues"] = leagues
    parts["craft_rules"] = await _guard("craft rules", _craft_rules, today)

    todo = [k for k, v in parts.items() if v["status"] in ("stale", "missing", "unknown")]
    up = _upcoming(today)
    out = {
        "date": today.isoformat(),
        "launch": (f"{up[0]} launches {up[1]} (in {(date.fromisoformat(up[1]) - today).days} d)"
                   if up else "no announced launch ahead"),
        "summary": (f"{len(todo)} to fix now: {', '.join(todo)}" if todo else "nothing to fix now"),
        "parts": parts,
        "patch_day_order": ("data_status -> data_refresh() -> data_refresh(only='weights') -> "
                            "bosses refresh -> pob_update -> kb_check_patches -> league_info / "
                            "trade_leagues"),
        "legend": LEGEND,
    }
    return _fit(out)


def register(mcp) -> None:
    @mcp.tool()
    def rate_limits(source: str | None = None, verbose: bool = False) -> dict:
        """Request budgets of external sources (shared machine-wide): limits, live usage, enabled.
        Trade search: 5 per 10 s. source: one source id, e.g. "trade"."""
        rows = [s for s in ratelimit.all_status() if source in (None, s["source"])]
        if verbose:
            return {"sources": rows}
        out = {}
        for s in rows:
            rules = ", ".join(
                f"{r['used']}/{r['max']} per {r['period_s']:g}s" + (f" (lock {r['lockout_s']:g}s)" if r["lockout_s"] else "")
                for r in s["rules"])
            line = rules + (f"; BLOCKED {s['blocked_for_s']}s" if s["blocked_for_s"] else "")
            if s.get("circuit_open_s"):
                line += f"; PAUSED {s['circuit_open_s']}s after repeated errors (403/429/503)"
            if not s["enabled"]:
                line = "DISABLED — " + s["terms"]
            out[f"{s['source']}/{s['policy']}"] = line
        return {"budgets": out, "note": "used/max per window; shared by all processes on this PC"}

    @mcp.tool()
    def server_status() -> dict:
        """Which tool modules loaded and which failed (with the error)."""
        from poe2mcp import server

        return {"loaded": server.LOADED,
                "failed": {k: v.splitlines()[-1] for k, v in server.FAILED.items()}}

    @mcp.tool()
    async def readiness_status(check_remote: bool = True) -> dict:
        """Patch-day / league-launch readiness in one view: game data, PoB data mirror vs PoB
        engine, mod weights, boss data, patch notes, wiki, leagues, craft rules — each ok/stale
        with the exact tool or command that fixes it. check_remote=false: local state only."""
        return await readiness(check_remote)
