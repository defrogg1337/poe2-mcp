"""PoB build codes and share links (pure Python, PoB not required).

A PoB code is urlsafe-base64(zlib(XML)) — the same transform PoB applies in
src/Classes/ImportTab.lua (export: base64.encode(Deflate(SaveDB)) with +/ -> -_; import: reverse).
Share-site URL patterns mirror buildSites.websiteList in src/Modules/BuildSiteTools.lua.
"""

from __future__ import annotations

import base64
import re
import zlib
from dataclasses import dataclass
from urllib.parse import urlsplit


class CodecError(ValueError):
    pass


# A real PoE2 build XML is 20-100 KB. Anything far larger is a decompression bomb or not a build:
# a tiny code can inflate to hundreds of MB, so decoding stops at this size instead of failing after.
MAX_XML_BYTES = 5 * 1024 * 1024
_WBITS = (zlib.MAX_WBITS, -zlib.MAX_WBITS, zlib.MAX_WBITS | 32)


class TooLarge(CodecError):
    pass


def inflate(data: bytes, limit: int | None = None) -> bytes:
    """zlib stream (PoB codes), falling back to raw deflate and gzip; b'' if none fits.

    Returning b'' instead of raising matches the contract of PoB's Inflate(): callers check
    for an empty/invalid result themselves. With `limit`, output beyond `limit` bytes is never
    produced: TooLarge is raised instead.
    """
    for wbits in _WBITS:
        d = zlib.decompressobj(wbits)
        try:
            out = d.decompress(data, limit + 1) if limit is not None else d.decompress(data)
        except zlib.error:
            continue
        if limit is not None and (len(out) > limit or d.unconsumed_tail):
            raise TooLarge(f"build data inflates to more than {limit // (1024 * 1024)} MB; not a PoB build")
        if d.eof:
            return out
    return b""


def deflate(data: bytes) -> bytes:
    return zlib.compress(data, 9)


def decode_code(code: str) -> str:
    """PoB build code -> XML text (at most MAX_XML_BYTES once inflated)."""
    if len(code) > MAX_XML_BYTES:
        raise TooLarge(f"build code is {len(code) // 1024} KB; a PoB code is far smaller")
    s = re.sub(r"\s+", "", code).replace("+", "-").replace("/", "_")
    s += "=" * (-len(s) % 4)
    try:
        raw = base64.urlsafe_b64decode(s)
    except (ValueError, TypeError) as e:
        raise CodecError(f"not a PoB code (base64): {e}") from None
    xml = inflate(raw, MAX_XML_BYTES)
    if not xml:
        raise CodecError("not a PoB code (zlib stream did not decode)")
    text = xml.decode("utf-8", errors="replace")
    check_xml(text)
    return text


def encode_xml(xml: str) -> str:
    """XML text -> PoB build code (urlsafe base64, padding kept like PoB does)."""
    return base64.urlsafe_b64encode(deflate(xml.encode("utf-8"))).decode("ascii")


def check_xml(xml: str) -> None:
    """Reject non-PoE2 builds early: PoB-PoE2 needs a <PathOfBuilding2> root
    (Build.lua buildMode:LoadDB), PoE1 PoB writes <PathOfBuilding>."""
    head = xml.lstrip()[:400]
    if "<PathOfBuilding2" in head:
        return
    if "<PathOfBuilding" in head:
        raise CodecError("this is a Path of Exile 1 PoB build (<PathOfBuilding> root), not PoE2")
    raise CodecError("not a PoB build XML (no <PathOfBuilding2> root)")


@dataclass(frozen=True)
class RemoteCode:
    source_id: str   # sources.py id used for the download
    url: str         # raw-code URL
    link: str        # canonical share link (stored as build origin)


# (host regex, path regex, source id, raw url template) — from BuildSiteTools.lua websiteList
_SITES: list[tuple[str, str, str, str]] = [
    (r"pobb\.in", r"^/(?:pob/)?([\w-]+)", "pobb", "https://pobb.in/pob/{id}"),
    (r"poe2db\.tw", r"^/pob/([\w-]+)", "poe2db", "https://poe2db.tw/pob/{id}/raw"),
    (r"pastebin\.com", r"^/(?:raw/)?(\w+)", "pobb", "https://pastebin.com/raw/{id}"),
    (r"rentry\.co", r"^/(?:paste/)?(\w+)", "pobb", "https://rentry.co/paste/{id}/raw"),
]
# Hosts whose terms forbid automated retrieval of builds (same policy and wording as
# poe2mcp.guides.sites.NO_FETCH): never fetched, the player copies the PoB code from the page.
_NO_FETCH: list[tuple[str, str]] = [
    (r"maxroll\.gg", "maxroll.gg (Ziff Davis) prohibits retrieving its content by automated means in robots.txt, "
                     "so this MCP does not fetch maxroll.gg links. Open the link in your browser: in the "
                     "planner click 'Export' -> 'Path of Building', copy the PoB code and pass it to build_load"),
    (r"poe\.ninja", "poe.ninja's API docs state that its builds, character and Path of Building endpoints are "
                    "internal and not available for third-party use, so this MCP does not fetch them. Open the "
                    "link in your browser, click 'Path of Building' -> copy the code and pass it to build_load"),
]
SUPPORTED_HOSTS = "pobb.in, poe2db.tw/pob, pastebin.com, rentry.co (or paste the PoB code itself)"


class NotFetched(CodecError):
    """A build link to a site whose terms forbid automated retrieval."""


def parse_link(url: str) -> RemoteCode:
    parts = urlsplit(url.strip() if "://" in url else "https://" + url.strip())
    host = (parts.hostname or "").lower().removeprefix("www.")
    for host_re, why in _NO_FETCH:
        if re.fullmatch(host_re, host):
            raise NotFetched(why)
    for host_re, path_re, source_id, raw in _SITES:
        if re.fullmatch(host_re, host):
            m = re.match(path_re, parts.path)
            if not m:
                raise CodecError(f"unsupported {host} link path {parts.path!r}: a build link looks like "
                                 f"{raw.format(id='<id>')}; supported: {SUPPORTED_HOSTS}")
            return RemoteCode(source_id, raw.format(id=m.group(1)), url.strip())
    raise CodecError(f"unsupported build link host {host!r}; supported: {SUPPORTED_HOSTS}")


def classify(source: str) -> tuple[str, object]:
    """('xml', xml) | ('url', RemoteCode) | ('code', code)."""
    s = source.strip()
    if len(s) > MAX_XML_BYTES:
        raise TooLarge(f"source is {len(s) // 1024} KB; a PoB build XML or code is far smaller")
    if s.startswith("<"):
        check_xml(s)
        return "xml", s
    if re.match(r"^(https?://)?[\w.-]+\.[a-z]{2,}/", s, re.I):
        return "url", parse_link(s)
    if not re.fullmatch(r"[A-Za-z0-9_\-+/=\s]+", s):
        raise CodecError("source is neither a PoB code, a supported link, nor PoB XML")
    return "code", s
