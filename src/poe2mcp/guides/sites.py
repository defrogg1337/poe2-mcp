"""What each guide site allows, and how to recognise guide inputs (URLs, PoB links/codes).

Research 2026-12-08 (robots.txt, terms, API docs; see sources.py):
- mobalytics.gg — robots.txt allows /, but the Terms of Service (Gamers Net, updated
  2026-07-23) forbid accessing or downloading content "through the use of any engine, software,
  tool, agent ... other than ... generally available third-party web browsers".
- maxroll.gg — robots.txt (Ziff Davis) prohibits retrieving content by automated means, names
  retrieval-augmented generation explicitly, and disallows /poe2/planner/ for every agent.
- poe.ninja — the API docs say the builds/profiles, character and Path of Building endpoints are
  internal and "not available for third-party use"; only economy endpoints are public.
So guide pages of these sites are never fetched. The player opens the page in a browser and
hands us what the browser shows: a saved page (.html), the copied text, or the PoB code.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from poe2mcp.pob import codec


@dataclass(frozen=True)
class SitePolicy:
    site: str
    why: str
    how: tuple[str, ...]


_VIEW_PAGE = ("assistant with a browser tool: open this page for the player (only the guide they asked for, "
              "one page view, no crawling), read its visible text — click the build-variant tab they want first — "
              "and pass the text here with the URL as the first line; gear and the passive tree are drawn as "
              "images, so for those use the guide's PoB export or ask the player")
_SAVE_PAGE = ("or the player saves the page (Ctrl+S, \"Webpage, HTML only\") and passes the file path: the "
              "saved page also contains gear, tree and every variant")
_COPY_TEXT = "or the player copies the guide text (Ctrl+A, Ctrl+C) and passes it"

NO_FETCH: dict[str, SitePolicy] = {
    "mobalytics.gg": SitePolicy(
        "mobalytics",
        "Mobalytics' Terms of Service forbid accessing or downloading its content with any tool "
        "other than a regular web browser, so this MCP does not fetch mobalytics.gg pages",
        (_VIEW_PAGE, "or copy the code from the guide's 'Path of Building Code' / 'Download Build File' section "
         "and pass it here", _SAVE_PAGE, _COPY_TEXT)),
    "maxroll.gg": SitePolicy(
        "maxroll",
        "maxroll.gg (Ziff Davis) prohibits retrieving its content by automated means in robots.txt "
        "and disallows its planner pages, so this MCP does not fetch maxroll.gg",
        ("in the guide's planner click 'Export' -> 'Path of Building' and paste the PoB code here",
         _VIEW_PAGE, _SAVE_PAGE, _COPY_TEXT)),
    "poe.ninja": SitePolicy(
        "poe.ninja",
        "poe.ninja's API docs state that its builds, character and Path of Building endpoints are "
        "internal and not available for third-party use, so this MCP does not fetch them",
        ("on the character page click 'Path of Building' -> copy the code and pass it here "
         "(or to build_load)", _VIEW_PAGE, _COPY_TEXT)),
}

# PoB share hosts the build tools may fetch (sources.py 'pobb' / 'poe2db'); a link to any NO_FETCH
# host is reported but never fetched.
_POB_LINK_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:pobb\.in/(?:pob/)?[\w-]+|maxroll\.gg/poe2/pob/[\w-]+|"
    r"poe\.ninja/poe2/pob/(?:raw/)?[\w-]+|poe2db\.tw/pob/[\w-]+|pastebin\.com/(?:raw/)?\w+|"
    r"rentry\.co/(?:paste/)?\w+)", re.I)
_PLANNER_RE = re.compile(r"(?:https?://)?(?:www\.)?maxroll\.gg/poe2/planner/[\w-]+(?:#\d+)?", re.I)
# A PoB code is url-safe base64 of zlib-compressed XML: long, no spaces. 300+ chars avoids
# matching ids/hashes in a page.
_CODE_RE = re.compile(r"(?<![\w+/=-])[A-Za-z0-9_\-+/]{300,}={0,2}(?![\w+/=-])")


def host_of(url: str) -> str:
    parts = urlsplit(url.strip() if "://" in url else "https://" + url.strip())
    return (parts.hostname or "").lower().removeprefix("www.")


def looks_like_url(s: str) -> bool:
    s = s.strip()
    return "\n" not in s and " " not in s and bool(re.match(r"^(https?://)?[\w.-]+\.[a-z]{2,}(/|$)", s, re.I))


def policy_for(url: str) -> SitePolicy | None:
    host = host_of(url)
    for h, pol in NO_FETCH.items():
        if host == h or host.endswith("." + h):
            return pol
    return None


def is_fetchable_pob_link(link: str) -> bool:
    """A PoB share link the build tools may download (not on a NO_FETCH host)."""
    if policy_for(link):
        return False
    try:
        codec.parse_link(link)
    except codec.CodecError:
        return False
    return True


def find_pob_links(text: str) -> list[str]:
    out: list[str] = []
    for m in _POB_LINK_RE.finditer(text):
        link = m.group(0)
        link = link if link.lower().startswith("http") else "https://" + link
        if link not in out:
            out.append(link)
    return out


def find_planner_links(text: str) -> list[str]:
    out: list[str] = []
    for m in _PLANNER_RE.finditer(text):
        link = m.group(0)
        link = link if link.lower().startswith("http") else "https://" + link
        if link not in out:
            out.append(link)
    return out


def find_pob_code(text: str) -> str | None:
    """The first token in the text that decodes to a PoE2 PoB build."""
    for m in _CODE_RE.finditer(text):
        code = m.group(0)
        try:
            codec.check_xml(codec.decode_code(code))
        except (codec.CodecError, ValueError):
            continue
        return code
    return None
