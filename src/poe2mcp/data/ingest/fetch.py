"""Version probes and raw snapshot downloads (all network goes through poe2mcp.http).

Snapshots land in config.SNAPSHOT_DIR/<source>/<version>/ exactly as served, so a re-ingest
of a known version needs no network and two patches can be diffed from disk. A snapshot is
written to "<version>.partial" first and renamed when complete: a half-downloaded patch is
never mistaken for a usable one.

Version sources (checked 2026-12-08):
- RePoE: <title>RePoE - PoE2 version 0.5.5.10</title> on the index page.
- PoB data mirror: <title>PoB data export - Path of Building PoE 2 v0.23.1</title>.
- GGG tree export: latest commit of grindinggear/poe2-skilltree-export (branch main) via the
  commits Atom feed — api.github.com is shared by all agents and hits its 60/h anonymous limit.
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from html import unescape
from pathlib import Path

from poe2mcp import config
from poe2mcp.http import client
from poe2mcp.ratelimit import BATCH_MAX_WAIT_S

SOURCE = "github"

REPOE_BASE = "https://repoe-fork.github.io/poe2/"
POB_DATA_BASE = "https://repoe-fork.github.io/pob-data/poe2/"
TREE_FEED = "https://github.com/grindinggear/poe2-skilltree-export/commits/main.atom"
TREE_RAW = "https://raw.githubusercontent.com/grindinggear/poe2-skilltree-export/{sha}/data.json"
DAT_SCHEMA_FEED = "https://github.com/poe-tool-dev/dat-schema/commits/main.atom"

# Files the ingest reads. Minified variants: same content, ~40% smaller.
REPOE_FILES = (
    "mods.min.json",
    "mods_by_base.min.json",
    "base_items.min.json",
    "skill_gems.min.json",
    "skills.min.json",
    "uniques.min.json",
    "augments.min.json",
    "stat_translations/stat_descriptions.min.json",
)

MANIFEST = "_manifest.json"


@dataclass(frozen=True)
class Commit:
    sha: str
    title: str
    date: str

    @property
    def version(self) -> str:
        """Commit title is the game patch ("0.5.5"); the sha pins the exact export."""
        return f"{self.title}@{self.sha[:7]}"


def _title(html: str) -> str:
    m = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
    return unescape(m.group(1).strip()) if m else ""


async def repoe_version(cache_ttl: float | None = None) -> str:
    res = await client().get(SOURCE, REPOE_BASE, cache_ttl=cache_ttl)
    m = re.search(r"version\s+([0-9][\w.\-]*)", _title(res.text))
    if not m:
        raise ValueError(f"RePoE index title has no version: {_title(res.text)!r}")
    return m.group(1)


async def pob_data_version(cache_ttl: float | None = None) -> str:
    res = await client().get(SOURCE, POB_DATA_BASE, cache_ttl=cache_ttl)
    m = re.search(r"v([0-9][\w.\-]*)", _title(res.text))
    if not m:
        raise ValueError(f"PoB data title has no version: {_title(res.text)!r}")
    return m.group(1)


def parse_atom_latest(xml: str) -> Commit:
    entry = xml.split("<entry>", 1)[1] if "<entry>" in xml else ""
    sha = re.search(r"Commit/([0-9a-f]{40})", entry)
    title = re.search(r"<title>\s*(.*?)\s*</title>", entry, re.S)
    updated = re.search(r"<updated>(.*?)</updated>", entry)
    if not sha:
        raise ValueError("commit feed has no entries")
    return Commit(sha.group(1), unescape(title.group(1)) if title else "",
                  updated.group(1) if updated else "")


async def latest_commit(feed_url: str, cache_ttl: float | None = None) -> Commit:
    res = await client().get(SOURCE, feed_url, cache_ttl=cache_ttl)
    return parse_atom_latest(res.text)


def snapshot_dir(source: str, version: str) -> Path:
    safe = re.sub(r"[^\w.@\-]", "_", version)
    return config.SNAPSHOT_DIR / source / safe


def _complete(d: Path) -> bool:
    return (d / MANIFEST).is_file()


async def _download_all(source: str, version: str, urls: dict[str, str], force: bool,
                        extra_manifest: dict | None = None) -> Path:
    """Download {relative_path: url} into the snapshot dir of (source, version)."""
    final = snapshot_dir(source, version)
    if _complete(final) and not force:
        return final
    partial = final.with_name(final.name + ".partial")
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir(parents=True)
    files = {}
    for rel, url in urls.items():
        # Large static files: never put them in the shared HTTP cache (it is for small API
        # responses); the snapshot directory *is* the cache.
        # A crawl paces through the github budget (shared with pob_update, boss refresh and
        # other processes) instead of failing mid-snapshot after the 30 s interactive wait.
        res = await client().get(SOURCE, url, cache_ttl=None, max_wait=BATCH_MAX_WAIT_S)
        p = partial / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(res.content)
        files[rel] = {"url": url, "bytes": len(res.content)}
    manifest = {"source": source, "version": version,
                "fetched_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "files": files, **(extra_manifest or {})}
    (partial / MANIFEST).write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    shutil.rmtree(final, ignore_errors=True)
    partial.rename(final)
    return final


def read_manifest(d: Path) -> dict:
    return json.loads((d / MANIFEST).read_text(encoding="utf-8"))


def complete_snapshot(source: str, version: str | None = None) -> Path | None:
    """A finished snapshot on disk: of `version` if given, else the most recently fetched one.

    Lets the ingest fall back to data it already has when a download fails, instead of
    writing a part without it.
    """
    if version:
        d = snapshot_dir(source, version)
        return d if _complete(d) else None
    root = config.SNAPSHOT_DIR / source
    done = [d for d in root.iterdir() if d.is_dir() and _complete(d)] if root.is_dir() else []

    def fetched(d: Path) -> str:
        try:
            return str(read_manifest(d).get("fetched_at") or "")
        except (OSError, ValueError):
            return ""
    return max(done, key=fetched, default=None)


async def fetch_repoe(version: str, force: bool = False) -> Path:
    return await _download_all("repoe", version, {f: REPOE_BASE + f for f in REPOE_FILES}, force,
                               {"base_url": REPOE_BASE})


async def fetch_pob_data(version: str, force: bool = False) -> Path:
    """Unique item texts from the PoB data mirror (RePoE's uniques.json has no mods)."""
    final = snapshot_dir("pob-data", version)
    if _complete(final) and not force:
        return final
    listing = await client().get(SOURCE, POB_DATA_BASE + "Uniques/", cache_ttl=None,
                                 max_wait=BATCH_MAX_WAIT_S)
    names = sorted(set(re.findall(r'href="\./([\w\-]+\.min\.json)"', listing.text)))
    if not names:
        raise ValueError("PoB data Uniques/ listing is empty or changed format")
    urls = {f"Uniques/{n}": f"{POB_DATA_BASE}Uniques/{n}" for n in names}
    return await _download_all("pob-data", version, urls, force, {"base_url": POB_DATA_BASE})


async def fetch_tree(commit: Commit, force: bool = False) -> Path:
    return await _download_all("tree", commit.version, {"data.json": TREE_RAW.format(sha=commit.sha)},
                               force, {"commit": commit.sha, "title": commit.title,
                                       "commit_date": commit.date})
