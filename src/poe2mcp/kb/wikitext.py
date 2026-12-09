"""Wikitext -> readable plain text, plus section splitting.

We read raw wikitext instead of TextExtracts because extracts drop {{math}} formulas and inline
mod text ({{c|mod|...}}), which are exactly the facts mechanics questions need. Unknown templates
degrade to their positional arguments rather than vanishing, so text is rarely lost silently.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field

# Templates that never carry article prose (navigation, infoboxes, Cargo query tables, notices).
_DROP = re.compile(
    r"^(?:about|for|distinguish|see also|main|further|sister|reflist|toc|clear|stub|"
    r"keyword infobox|.*infobox|.*navbox|.*\btable(?: header| end)?|query .*|drop enabled .*|"
    r"version history table (?:header|end)|cite.*|anchor|icon|il\s*list|.*gallery|disambig.*|"
    r"defaultsort.*|displaytitle.*|redirect.*|poe1|poe2|wip|construction)$"
)
# Inline templates whose last positional parameter is the visible text ({{il|Heft}} -> Heft).
_LAST_ARG = {"il", "sl", "ii", "item link", "skill link", "c", "color", "colour", "mod", "kw",
             "keyword", "pl", "passive link", "al", "tooltip", "abbr", "nowrap", "small", "sic",
             "em", "hover", "mlink", "ml"}


@dataclass
class Section:
    path: list[str]                 # ["Mechanics", "Regular conversion"]
    raw: str
    level: int = 1


@dataclass
class Cleaned:
    text: str
    links: list[str] = field(default_factory=list)       # [[targets]] -> entities
    refs: list[str] = field(default_factory=list)        # URLs cited in <ref>
    needs_update: bool = False                           # {{update}} notice present


def _find_close(s: str, i: int) -> int:
    """Index just after the `}}` matching the `{{` at s[i]; -1 if unbalanced.

    Counts single braces so LaTeX inside {{math}} ({A \\over B}) and wiki tables stay balanced.
    """
    depth = 0
    n = len(s)
    j = i
    while j < n:
        c = s[j]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return -1


def _split_params(inner: str) -> list[str]:
    """Split on top-level `|` (ignoring pipes inside nested {{ }} and [[ ]])."""
    parts, buf, depth_t, depth_l, i = [], [], 0, 0, 0
    while i < len(inner):
        two = inner[i:i + 2]
        if two == "{{":
            depth_t += 1; buf.append(two); i += 2; continue
        if two == "}}" and depth_t:
            depth_t -= 1; buf.append(two); i += 2; continue
        if two == "[[":
            depth_l += 1; buf.append(two); i += 2; continue
        if two == "]]" and depth_l:
            depth_l -= 1; buf.append(two); i += 2; continue
        c = inner[i]
        if c == "|" and not depth_t and not depth_l:
            parts.append("".join(buf)); buf = []
        else:
            buf.append(c)
        i += 1
    parts.append("".join(buf))
    return parts


def _template(inner: str, out: Cleaned) -> str:
    parts = _split_params(inner)
    name = parts[0].strip().lower().replace("_", " ")
    args = parts[1:]
    if name == "math":
        body = "|".join(args)
        body = re.sub(r"^\s*formula\s*=", "", body).strip()
        return " [formula: " + re.sub(r"\s+", " ", body) + "] "
    if name.startswith("update") or name in ("outdated", "out of date"):
        out.needs_update = True
        return ""
    if name.startswith(":") or name.startswith("#"):          # transclusion / parser function
        return ""
    if name in ("undocumented", "citation needed", "cn", "verify", "unverified"):
        return " (" + name + ") "
    if name == "version history table row":
        pos = [a for a in args if "=" not in a.split("\n", 1)[0] or a.lstrip().startswith("*")]
        ver = pos[0].strip() if pos else ""
        body = "\n".join(a for a in pos[1:])
        return f"\nVersion {ver}:\n{clean_inline(body, out)}\n"
    if name in ("quote", "blockquote", "cquote"):
        pos = [a for a in args if not re.match(r"^\s*\w+\s*=", a)]
        return "\n> " + clean_inline(pos[0] if pos else "", out) + "\n"
    if _DROP.match(name):
        return ""
    pos = [a for a in args if not re.match(r"^\s*[\w ]+\s*=", a)]
    if name in _LAST_ARG:
        return clean_inline(pos[-1], out) if pos else ""
    if not pos:
        return ""
    return " ".join(clean_inline(a, out).strip() for a in pos)


def _expand_templates(s: str, out: Cleaned) -> str:
    res, i = [], 0
    while True:
        j = s.find("{{", i)
        if j < 0:
            res.append(s[i:])
            break
        res.append(s[i:j])
        k = _find_close(s, j)
        if k < 0:                       # unbalanced: drop the opener, keep the rest
            res.append(s[j + 2:])
            break
        res.append(_template(s[j + 2:k - 2], out))
        i = k
    return "".join(res)


def _link(m: re.Match, out: Cleaned) -> str:
    target, _, label = m.group(1).partition("|")
    t = target.strip()
    low = t.lower()
    if low.startswith(("file:", "image:", "category:", "media:")) or re.match(r"^[a-z]{2}(-[a-z]+)?:", low):
        return ""
    page = t.lstrip(":").split("#")[0].strip()
    if page and page not in out.links:
        out.links.append(page)
    if label:
        return label.strip()
    return (t.lstrip("#") if t.startswith("#") else t.lstrip(":")).strip()


def _table(block: str) -> str:
    """Wiki table -> one line per row, cells joined by ' | '."""
    rows, cur = [], []
    for ln in block.splitlines()[1:]:
        s = ln.strip()
        if s.startswith("|}"):
            break
        if s.startswith("|-"):
            if cur:
                rows.append(cur); cur = []
            continue
        if s.startswith("|+"):
            rows.append([s[2:].strip()]); continue
        if s.startswith(("|", "!")):
            for cell in re.split(r"\|\||!!", s[1:]):
                head, sep, rest = cell.partition("|")
                if sep and "=" in head and "{{" not in head and "[[" not in head:
                    cell = rest                                  # drop `style="..." |`
                cur.append(cell.strip())
        elif cur:
            cur[-1] += " " + s
    if cur:
        rows.append(cur)
    return "\n".join(" | ".join(c for c in r if c) for r in rows if any(r))


def clean_inline(s: str, out: Cleaned) -> str:
    s = _expand_templates(s, out)
    s = re.sub(r"\[\[([^\[\]]+)\]\]", lambda m: _link(m, out), s)
    s = re.sub(r"\[(https?://[^\s\]]+)\s+([^\]]+)\]", r"\2", s)
    s = re.sub(r"\[(https?://[^\s\]]+)\]", "", s)
    s = re.sub(r"'''''|'''|''", "", s)
    return s


def wikitext_to_text(wt: str, out: Cleaned | None = None) -> Cleaned:
    out = out or Cleaned("")
    s = re.sub(r"<!--.*?-->", "", wt, flags=re.S)
    for m in re.finditer(r"<ref[^>/]*>(.*?)</ref>", s, flags=re.S | re.I):
        for url in re.findall(r"https?://[^\s<\]|}]+", m.group(1)):
            if url not in out.refs:
                out.refs.append(url)
    s = re.sub(r"<ref[^>/]*/>|<ref[^>]*>.*?</ref>", "", s, flags=re.S | re.I)
    s = re.sub(r"<math[^>]*>(.*?)</math>", lambda m: f" [formula: {m.group(1).strip()}] ", s, flags=re.S | re.I)
    s = re.sub(r"__[A-Z]+__", "", s)
    # Tables are converted before templates expand so their `|` structure is still intact.
    s = re.sub(r"^\{\|.*?^\|\}", lambda m: _table(m.group(0)), s, flags=re.S | re.M)
    s = clean_inline(s, out)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"<sub>(.*?)</sub>", r"_\1", s, flags=re.I | re.S)
    s = re.sub(r"<sup>(.*?)</sup>", r"^\1", s, flags=re.I | re.S)
    s = re.sub(r"</?[a-zA-Z][^>]*>", "", s)
    s = html.unescape(s)
    lines = []
    for ln in s.splitlines():
        m = re.match(r"^([*#:;]+)\s*(.*)$", ln)
        if m:
            depth = len(m.group(1)) - 1
            marker = "-" if m.group(1)[-1] in "*:;" else "1."
            ln = "  " * depth + f"{marker} {m.group(2)}"
        indent = len(ln) - len(ln.lstrip(" "))
        ln = ln[:indent] + re.sub(r"[ \t]+", " ", ln[indent:]).rstrip()
        lines.append(ln)
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    text = re.sub(r"^\s*-\s*$\n?", "", text, flags=re.M)
    out.text = text
    return out


_HEAD = re.compile(r"^(={2,6})\s*(.+?)\s*\1\s*$", re.M)


def split_sections(wt: str) -> list[Section]:
    """Split by headings, keeping the full heading path for breadcrumbs ("Mechanics > Gain")."""
    secs: list[Section] = []
    stack: list[tuple[int, str]] = []
    last, cur_path, cur_level = 0, [], 1
    for m in _HEAD.finditer(wt):
        secs.append(Section(list(cur_path), wt[last:m.start()], cur_level))
        level = len(m.group(1))
        title = re.sub(r"'''|''|\[\[(?:[^|\]]*\|)?([^\]]*)\]\]", r"\1", m.group(2)).strip()
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
        cur_path, cur_level = [t for _, t in stack], level
        last = m.end()
    secs.append(Section(list(cur_path), wt[last:], cur_level))
    return [s for s in secs if s.raw.strip() or s.path]
