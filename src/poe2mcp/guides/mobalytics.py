"""Mobalytics PoE2 build page (saved by the player's browser) -> structured guide.

The page is server-rendered with its data in `window.__PRELOADED_STATE__`: a React-Query cache
whose 'ngf-ug-featured-document-page' query holds the build document — tags (class, ascendancy,
patch), `data.buildVariants` (per variant: skillGems, equipment, passiveTree) and `content`
(widgets: rich-text sections in Lexical JSON, the variant list with titles, per-variant
descriptions). Format observed 2026-12-08 on mobalytics.gg/poe-2/builds/*.
"""

from __future__ import annotations

import json
import re

from poe2mcp.guides.catalog import Catalog

_STATE_RE = re.compile(r"window\.__PRELOADED_STATE__\s*=\s*")
_LATE = re.compile(r"end\s*game|endgame|uber|late|final|pinnacle", re.I)


def is_mobalytics_page(html: str) -> bool:
    return "__PRELOADED_STATE__" in html and "buildVariants" in html


def _state(html: str) -> dict | None:
    m = _STATE_RE.search(html)
    if not m:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(html, m.end())
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _find_document(node, depth: int = 0) -> dict | None:
    """The build document: the dict whose `data` holds `buildVariants`."""
    if depth > 14:
        return None
    if isinstance(node, dict):
        d = node.get("data")
        if isinstance(d, dict) and "buildVariants" in d and "content" in node:
            return node
        for v in node.values():
            hit = _find_document(v, depth + 1)
            if hit:
                return hit
    elif isinstance(node, list):
        for v in node:
            hit = _find_document(v, depth + 1)
            if hit:
                return hit
    return None


def lexical_text(node) -> str:
    """Plain text of a Lexical rich-text value (inline game-data widgets -> their label)."""
    parts: list[str] = []

    def walk(n):
        if isinstance(n, list):
            for x in n:
                walk(x)
            return
        if not isinstance(n, dict):
            return
        t = n.get("type")
        if t == "text":
            parts.append(n.get("text") or "")
        elif t == "static-data-widget":
            parts.append(n.get("label") or "")
        elif t == "linebreak":
            parts.append("\n")
        if "root" in n:
            walk(n["root"])
        walk(n.get("children") or [])
        if t in ("paragraph", "heading", "listitem", "quote"):
            parts.append("\n")

    walk(node)
    text = "".join(parts)
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def _widget_text(data: dict) -> str:
    """Text of a widget's description field (descriptionPoe*, simplifiedContent ...)."""
    for k, v in data.items():
        if (k.startswith("description") or k == "simplifiedContent") and isinstance(v, dict):
            return lexical_text(v.get("value"))
    return ""


def _labels(content) -> dict[str, str]:
    """slug -> display name from every inline game-data widget on the page."""
    out: dict[str, str] = {}

    def walk(n):
        if isinstance(n, dict):
            if n.get("type") == "static-data-widget" and n.get("id") and n.get("label"):
                out.setdefault(n["id"], n["label"])
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)

    walk(content)
    return out


def _item_name(entry: dict | None) -> tuple[str | None, bool]:
    ci = (entry or {}).get("commonItem") or {}
    return ci.get("name"), bool(ci.get("isUnique"))


def _variant(v: dict, names, catalog: Catalog, widgets: dict[str, dict]) -> dict:
    sg = v.get("skillGems") or {}
    for pg in sg.get("priorityGems") or []:
        if pg.get("gemSlug") and pg.get("name"):
            names.setdefault(pg["gemSlug"], pg["name"])

    def nm(slug: str) -> str:
        return names.get(slug) or catalog.name_for_slug(slug)

    skills = []
    for g in sg.get("gems") or []:
        act = g.get("activeSkill") or {}
        name = act.get("name") or nm(act.get("gemSlug") or "")
        if not name:
            continue
        subs = g.get("subSkills") or []
        skill = {"name": name,
                 "supports": [nm(s["gemSlug"]) for s in subs if s.get("gemSlug") and s.get("gemType") == "SUPPORT"]}
        socketed = [nm(s["gemSlug"]) for s in subs if s.get("gemSlug") and s.get("gemType") not in ("SUPPORT", None)]
        if socketed:
            skill["socketed"] = socketed
        skills.append(skill)

    uniques: list[str] = []
    for slot, entry in (v.get("equipment") or {}).items():
        if not isinstance(entry, dict):
            continue
        for e in ([entry[k] for k in ("set1", "set2") if isinstance(entry.get(k), dict)] or [entry]):
            n, uniq = _item_name(e)
            if uniq and n and n not in uniques:
                uniques.append(n)
    pt = v.get("passiveTree") or {}
    for j in pt.get("jewels") or []:
        if j.get("isUnique") and j.get("jewelSlug"):
            n = nm(j["jewelSlug"])
            if n not in uniques:
                uniques.append(n)

    main = pt.get("mainTree") or {}
    ids = [int(s.split("-")[1]) for s in main.get("selectedSlugs") or [] if re.fullmatch(r"node-\d+", s)]
    keystones = [catalog.nodes[i][0] for i in ids if i in catalog.nodes and catalog.nodes[i][1] == "keystone"]
    notables = [p["name"] for p in main.get("priorityList") or [] if p.get("name") and p.get("type") != "KEYSTONE"]
    keystones += [p["name"] for p in main.get("priorityList") or [] if p.get("type") == "KEYSTONE" and p.get("name") not in keystones]
    if not notables:
        notables = [catalog.nodes[i][0] for i in ids if i in catalog.nodes and catalog.nodes[i][1] == "notable"]
    asc_nodes = [p["name"] for p in (pt.get("ascendancyTree") or {}).get("priorityList") or [] if p.get("name")]

    out = {"skills": skills, "uniques": uniques, "keystones": keystones, "notables": notables,
           "ascendancy_nodes": asc_nodes}
    for wid in v.get("_widget_ids") or []:
        w = widgets.get(wid)
        if not w:
            continue
        txt = _widget_text(w["data"])
        if not txt:
            continue
        if "PassiveTree" in w["__typename"]:
            out.setdefault("passive_notes", txt)
        elif "Equipment" in w["__typename"]:
            out.setdefault("gear_notes", txt)
        elif "SkillGems" in w["__typename"]:
            out.setdefault("gem_notes", txt)
    return out


def parse(html: str, catalog: Catalog) -> dict | None:
    """Guide dict (all variants under `variants`), or None when the page holds no build document."""
    state = _state(html)
    doc = _find_document(state) if state else None
    if not doc:
        return None
    data = doc["data"]
    content = doc.get("content") or []
    widgets = {w.get("id"): w for w in content if isinstance(w, dict) and w.get("id")}
    names = _labels(content)

    titles: dict[str, str] = {}
    members: dict[str, list[str]] = {}
    for w in content:
        if w.get("__typename", "").startswith("NgfDocumentCmWidgetContentVariants"):
            for cv in (w.get("data") or {}).get("childrenVariants") or []:
                titles[cv["id"]] = (cv.get("title") or cv["id"]).strip()
                members[cv["id"]] = cv.get("childrenIds") or []

    variants: dict[str, dict] = {}
    for i, v in enumerate((data.get("buildVariants") or {}).get("values") or []):
        title = titles.get(v.get("id"), f"variant {i + 1}")
        v = dict(v, _widget_ids=members.get(v.get("id"), []))
        variants[title] = _variant(v, names, catalog, widgets)

    tags: dict[str, list[str]] = {}
    for t in (doc.get("tags") or {}).get("data") or []:
        tags.setdefault(t.get("groupSlug"), []).append(t.get("name"))

    sections: dict[str, str] = {}
    leveling_links: list[str] = []
    for w in content:
        tn = w.get("__typename", "")
        d = w.get("data") or {}
        if "RichText" in tn and d.get("title"):
            txt = _widget_text(d)
            if txt:
                sections[d["title"]] = txt
        for m in re.finditer(r'"url":\s*"(/poe-2/[^"]*level[^"]*)"', json.dumps(d)):
            link = "https://mobalytics.gg" + m.group(1)
            if link not in leveling_links:
                leveling_links.append(link)

    leveling = next((t for k, t in sections.items() if re.search(r"level|campaign", k, re.I)), None)
    if leveling is None:
        para = [p for t in sections.values() for p in t.split("\n") if re.search(r"\blevel(?:l)?ing\b", p, re.I)]
        leveling = " ".join(para) or None
    overview = next((t for k, t in sections.items() if re.search(r"overview|introduction|about", k, re.I)), None)
    pob = data.get("pobCode")
    if isinstance(pob, dict):
        pob = pob.get("value") or pob.get("code")
    asc = (tags.get("ascendancy") or [None])[0]
    patch = (tags.get("patch") or [None])[0]
    if patch:
        m = re.match(r"\d\.\d+(?:\.\d+)?", patch)
        patch = m.group(0) if m else patch
    return {
        "title": data.get("name") or doc.get("slugifiedName"),
        "author": (doc.get("author") or {}).get("name"),
        "updated_at": doc.get("updatedAt"),
        "patch": patch,
        "class": (tags.get("class") or [None])[0],
        "ascendancy": asc,
        "variants": variants,
        "default_variant": default_variant(list(variants)),
        "overview": overview,
        "leveling_notes": leveling,
        "leveling_links": leveling_links,
        "pob_code": pob if isinstance(pob, str) and pob.strip() else None,
        "video": next((w["data"].get("videoUrl") for w in content
                       if "Video" in w.get("__typename", "") and (w.get("data") or {}).get("videoUrl")), None),
    }


def default_variant(titles: list[str]) -> str | None:
    """The endgame variant if one is named so, else the last one that is not a 'live gear' copy."""
    if not titles:
        return None
    late = [t for t in titles if _LATE.search(t)]
    if late:
        return late[-1]
    rest = [t for t in titles if not re.search(r"\blive\b", t, re.I)]
    return (rest or titles)[-1]
