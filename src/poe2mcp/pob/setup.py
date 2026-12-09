"""Download and activate the official Path of Building PoE2 sources (MIT).

Only the upstream repository PathOfBuildingCommunity/PathOfBuilding-PoE2 is used, via the
GitHub release tag archive (codeload). Native binaries in the archive (.exe/.dll/...) are not
extracted: PoB runs inside lupa's LuaJIT and every native module it would load is shimmed in
runtime.py. The active version is recorded in VENDOR_DIR/pob/active.json, so after a game patch
`uv run python -m poe2mcp.pob update [tag]` (or the pob_update tool) moves to the new tag without
touching code; `... pob check` compares the active tag with the latest release.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import shutil
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath

from poe2mcp import config
from poe2mcp.http import HttpError, client

REPO = "PathOfBuildingCommunity/PathOfBuilding-PoE2"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
LATEST_HTML = f"https://github.com/{REPO}/releases/latest"
ZIP_URL ="https://codeload.github.com/" + REPO + "/zip/refs/tags/{tag}"

POB_ROOT = config.VENDOR_DIR / "pob"
ACTIVE_FILE = POB_ROOT / "active.json"

# Native code is never unpacked: we neither need nor trust-load it in our process.
# Textures/fonts are skipped too (~360 MB of the ~420 MB archive): headless PoB never draws.
_SKIP_SUFFIXES = {".exe", ".dll", ".so", ".dylib", ".pdb", ".lib",
                  ".zst", ".png", ".jpg", ".jpeg", ".dds", ".tga", ".tgf", ".webp", ".ico"}
# Only these top-level folders are needed to run the calc engine headless.
_KEEP_TOP = {"src", "runtime", "LICENSE.md", "LICENSE", "changelog.txt", "manifest.xml"}


class PobNotInstalled(RuntimeError):
    pass


# One install at a time per process: a retried pob_update, or the engine's first-use
# ensure_pob overlapping pob_update, must not extract into or rename the same directories
# (installs in other processes use their own temp dir and tolerate a lost rename race).
_INSTALL_LOCK = asyncio.Lock()
# A release tag: v0.23.1, 0.24.0-rc1... Never a path (no separators, no drive prefix like 'D:x').
_TAG_RE = re.compile(r"v?\d[\w.+-]*")


def _check_tag(tag: str) -> Path:
    """POB_ROOT/<tag> for a well-formed release tag; ValueError otherwise."""
    if not isinstance(tag, str) or not _TAG_RE.fullmatch(tag):
        raise ValueError(f"suspicious tag {tag!r}: expected a release tag like v0.23.1")
    dest = POB_ROOT / tag
    if dest.resolve().parent != POB_ROOT.resolve():
        raise ValueError(f"suspicious tag {tag!r}: resolves outside the PoB folder")
    return dest


def _recorded() -> dict | None:
    try:
        info = json.loads(ACTIVE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return info if isinstance(info, dict) and info.get("tag") else None


def _checkout_ok(path: Path) -> bool:
    return (path / "src" / "HeadlessWrapper.lua").is_file()


def active() -> dict | None:
    """{'tag', 'path', 'installed_at'} of the active PoB checkout, or None.

    The checkout lives at POB_ROOT/<tag>; the path is re-derived from the tag, so moving the
    repo or POE2MCP_HOME does not orphan an installed checkout (older active.json files hold an
    absolute path, which is used only when the tag folder is missing)."""
    info = _recorded()
    if info is None:
        return None
    for path in (POB_ROOT / str(info["tag"]), Path(info.get("path") or "")):
        if str(path) and _checkout_ok(path):
            return {**info, "path": str(path)}
    return None


def active_dir() -> Path:
    info = active()
    if info is None:
        raise PobNotInstalled("Path of Building is not installed; run `uv run python -m poe2mcp.pob update` "
                              "or the pob_update tool")
    path = Path(info["path"])
    downlevel_checkout(path)
    return path


# --- Lua compatibility ------------------------------------------------------------------------
# PoB-PoE2 ships its own LuaJIT fork, which accepts compound assignment (`x += 1`, `s ..= t`,
# used since v0.24.0). Stock LuaJIT (lupa) rejects it, so checkouts are rewritten once to plain
# Lua: `x += e` → `x = x + (e)`. Strings and comments are never touched; a statement the rewriter
# cannot bound on its line is left alone and reported (the worker then fails loudly on it).

_DOWNLEVEL_MARK = ".poe2mcp-downlevel-1"
_COMPOUND = re.compile(
    r"(?<![^\s;])(?P<lhs>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*|\[[^\[\]\n]*\])*)\s*(?P<op>\.\.|[-+*/%^])=(?!=)")
_STOP_WORDS = re.compile(r"(?:then|do|end|elseif|else)\b")


def _masked(line: str) -> list[bool]:
    """True for characters inside a string literal or a `--` comment."""
    mask, i, quote = [False] * len(line), 0, None
    while i < len(line):
        c = line[i]
        if quote:
            mask[i] = True
            if c == "\\":
                if i + 1 < len(line):
                    mask[i + 1] = True
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in "\"'":
            quote, mask[i] = c, True
        elif line.startswith("--", i):
            for j in range(i, len(line)):
                mask[j] = True
            break
        i += 1
    return mask


def _rhs_end(line: str, start: int, mask: list[bool]) -> int | None:
    """End of the expression starting at `start`: a statement keyword, `;`, a comment or the end
    of the line, at bracket depth 0. None if a bracket is still open at the end of the line."""
    depth, i = 0, start
    while i < len(line):
        if mask[i]:
            if line.startswith("--", i) and depth == 0:
                return i
            i += 1
            continue
        c = line[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth < 0:
                return i
        elif depth == 0 and c == ";":
            return i
        elif depth == 0 and (i == start or not (line[i - 1].isalnum() or line[i - 1] == "_")) \
                and _STOP_WORDS.match(line, i):
            return i
        i += 1
    return len(line) if depth == 0 else None


def downlevel_lua(src: str) -> tuple[str, int, list[int]]:
    """Rewrite compound assignments. Returns (text, rewrites, unbounded line numbers)."""
    out, count, bad = [], 0, []
    for no, line in enumerate(src.split("\n"), 1):
        pos = 0
        while True:
            mask = _masked(line)
            m = _COMPOUND.search(line, pos)
            while m and mask[m.start()]:
                m = _COMPOUND.search(line, m.start() + 1)
            if not m:
                break
            end = _rhs_end(line, m.end(), mask)
            if end is None:
                bad.append(no)
                break
            rhs = line[m.end():end].strip()
            tail = line[end:]
            new = f"{m['lhs']} = {m['lhs']} {m['op']} ({rhs})"
            line = line[:m.start()] + new + (" " + tail.lstrip() if tail.strip() else tail)
            pos = m.start() + len(new)
            count += 1
        out.append(line)
    return "\n".join(out), count, bad


def downlevel_checkout(path: Path) -> dict:
    """Rewrite every .lua file of a checkout once (marker file); returns counts."""
    mark = path / _DOWNLEVEL_MARK
    if mark.is_file():
        return {"skipped": True}
    total, files, bad = 0, 0, {}
    for f in path.rglob("*.lua"):
        text = f.read_bytes().decode("latin-1")     # byte-preserving; the syntax is ASCII
        new, n, unbounded = downlevel_lua(text)
        if unbounded:
            bad[str(f.relative_to(path))] = unbounded
        if n:
            f.write_bytes(new.encode("latin-1"))
            total, files = total + n, files + 1
    info = {"rewrites": total, "files": files, "unbounded": bad}
    mark.write_text(json.dumps(info), encoding="utf-8")
    return info


_COMPAT_FILE = ".poe2mcp-compat.json"


def lua_incompatibilities(path: Path) -> list[str]:
    """Syntax errors stock LuaJIT reports in the checkout's PoB sources after downlevel_checkout
    (e.g. `?.`, `continue`, `|x| -> e` lambdas from PoB's LuaJIT fork). [] = loadable. The result is
    cached next to the checkout. src/Export (data-export scripts PoB never loads) is skipped."""
    cache = path / _COMPAT_FILE
    if cache.is_file():
        try:
            return list(json.loads(cache.read_text(encoding="utf-8")).get("problems") or [])
        except (OSError, ValueError):
            pass
    downlevel_checkout(path)
    import lupa.luajit21 as lj                   # same LuaJIT the PoB worker runs on

    check = lj.LuaRuntime().eval("function(s, n) local f, e = loadstring(s, n); return e end")
    problems = []
    src = path / "src"
    for f in sorted(src.rglob("*.lua")):
        rel = f.relative_to(path)
        if rel.parts[1:2] == ("Export",):
            continue
        err = check(f.read_bytes().decode("latin-1"), "@" + rel.as_posix())
        if err:
            problems.append(str(err))
    cache.write_text(json.dumps({"problems": problems}), encoding="utf-8")
    return problems


async def latest_tag() -> str:
    """Latest release tag. The REST API allows 60 unauthenticated calls/h per IP, so when it
    answers 403 we fall back to the github.com /releases/latest redirect (…/releases/tag/<tag>)."""
    try:
        res = await client().get("github", LATEST_URL, cache_ttl=600)
        tag = res.json().get("tag_name")
        if tag:
            return str(tag)
    except HttpError as e:
        if e.status not in (403, 429):
            raise
    res = await client().get("github", LATEST_HTML, cache_ttl=600)
    marker = "/releases/tag/"
    if marker not in res.url:
        raise RuntimeError(f"cannot resolve latest release tag of {REPO}")
    return res.url.rsplit(marker, 1)[1].strip("/")


def _extract(data: bytes, dest: Path) -> int:
    """Extract the tag archive (single top folder) into dest, skipping native binaries."""
    n = 0
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for info in zf.infolist():
            parts = PurePosixPath(info.filename).parts
            if len(parts) < 2 or info.is_dir():
                continue
            rel = PurePosixPath(*parts[1:])  # drop "PathOfBuilding-PoE2-<tag>/"
            if rel.parts[0] not in _KEEP_TOP or ".." in rel.parts:
                continue
            if rel.suffix.lower() in _SKIP_SUFFIXES:
                continue
            target = dest.joinpath(*rel.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
            n += 1
    return n


async def install(tag: str) -> Path:
    """Download tag archive into POB_ROOT/<tag>. Extraction runs off the event loop into a
    unique temp dir that is renamed into place, so other tools keep working and two installs
    never share a half-extracted tree."""
    dest = _check_tag(tag)
    async with _INSTALL_LOCK:
        if (dest / "src" / "HeadlessWrapper.lua").is_file():
            return dest
        res = await client().get("github", ZIP_URL.format(tag=tag), cache_ttl=0)
        POB_ROOT.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=f"{tag}.", suffix=".partial", dir=POB_ROOT))
        try:
            count = await asyncio.to_thread(_extract, res.content, tmp)
            if not (tmp / "src" / "HeadlessWrapper.lua").is_file():
                raise RuntimeError(f"archive for {tag} has no src/HeadlessWrapper.lua ({count} files)")
            if not (dest / "src" / "HeadlessWrapper.lua").is_file():
                await asyncio.to_thread(shutil.rmtree, dest, True)
                try:
                    tmp.rename(dest)
                except FileExistsError:
                    # another process renamed the same tag into place first
                    if not (dest / "src" / "HeadlessWrapper.lua").is_file():
                        raise
        finally:
            if tmp.exists():
                await asyncio.to_thread(shutil.rmtree, tmp, True)
    return dest


def _set_active(tag: str, path: Path) -> dict:
    info = {"tag": tag, "path": str(path), "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    POB_ROOT.mkdir(parents=True, exist_ok=True)
    ACTIVE_FILE.write_text(json.dumps(info, indent=1), encoding="utf-8")
    return info


async def update_pob(tag: str | None = None) -> dict:
    """Install `tag` (default: latest release) and make it active.

    Returns {'tag', 'path', 'installed_at', 'previous', 'changed'}. Old checkouts are kept so a
    bad upstream release can be rolled back with update_pob(<old tag>). A running PobEngine
    notices the switch on its next call and restarts its worker on the new checkout.
    """
    if tag is not None:
        _check_tag(tag)
    prev = active()
    tag = tag or await latest_tag()
    path = await install(tag)
    problems = await asyncio.to_thread(lua_incompatibilities, path)
    if problems:
        # Activating it would break every build_* call: keep the working engine.
        return {**(prev or {}), "previous": prev["tag"] if prev else None, "changed": False,
                "refused": tag, "problems": problems[:5],
                "reason": f"{tag} uses Lua syntax of PoB's own LuaJIT fork that this MCP's LuaJIT cannot "
                          f"load ({len(problems)} file(s)); staying on "
                          f"{prev['tag'] if prev else 'no engine'} until support is added"}
    info = _set_active(tag, path) if not prev or prev["tag"] != tag else prev
    return {**info, "previous": prev["tag"] if prev else None,
            "changed": not prev or prev["tag"] != tag}


async def check_pob_update() -> dict:
    """{'active', 'latest', 'update_available', 'installed'}: the active PoB-PoE2 release vs the
    latest upstream release (one cached GitHub request), and which tags are on disk."""
    cur = active()
    latest = await latest_tag()
    installed = sorted(p.name for p in POB_ROOT.iterdir() if p.is_dir() and _checkout_ok(p)) \
        if POB_ROOT.is_dir() else []
    out = {"active": cur["tag"] if cur else None, "latest": latest,
           "update_available": cur is None or cur["tag"] != latest, "installed": installed}
    blocked = _blocked(latest)
    if blocked and out["update_available"]:
        out["update_available"] = False
        out["latest_blocked"] = blocked
    return out


def _blocked(tag: str) -> str | None:
    """Why an installed-but-refused tag cannot be activated (cached compat check), else None."""
    try:
        data = json.loads((POB_ROOT / tag / _COMPAT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    probs = data.get("problems") or []
    return (f"{tag} needs PoB's LuaJIT fork syntax ({len(probs)} file(s), e.g. {probs[0]}); "
            "not loadable here yet") if probs else None


# Newest release known to load on stock LuaJIT (golden PoB tests were recorded with it). Used on a
# fresh install when the latest upstream release is refused by the compatibility gate.
KNOWN_GOOD_TAG = "v0.23.1"


async def ensure_pob() -> Path:
    """Active checkout. On first use the latest release is installed — or, if this MCP's LuaJIT
    cannot load it, KNOWN_GOOD_TAG; when active.json names a tag whose checkout is gone, that same
    tag is reinstalled (never silently a newer one)."""
    if active() is None:
        rec = _recorded()
        res = await update_pob(str(rec["tag"]) if rec else None)
        if active() is None and res.get("refused") and res["refused"] != KNOWN_GOOD_TAG:
            await update_pob(KNOWN_GOOD_TAG)
    return active_dir()
