"""guide_import / guide_compare.

A guide comes in as: a Mobalytics page the player saved (.html, structured data), any other
saved page or copied guide text (heuristic, names checked against game data), a PoB code /
PoB XML / pobb.in-style share link (loaded into Path of Building), or a guide-site URL — which
is answered with how to hand the guide over, because those sites forbid automated access
(sites.py). Parsed guides are stored in state.db so guide_compare can refer to them by id.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path

from poe2mcp import config, db
from poe2mcp.guides import catalog as _catalog
from poe2mcp.guides import mobalytics, sites, text

MAX_OUT_CHARS = 4000
MAX_FILE_BYTES = 20 * 1024 * 1024
_FILE_SUFFIXES = {".html", ".htm", ".txt", ".md", ".json", ".xml"}
_GUIDE_ID = re.compile(r"^g[0-9a-f]{10}$")
_KEEP_GUIDES = 50
_DDL = """
CREATE TABLE IF NOT EXISTS guides (id TEXT PRIMARY KEY, created REAL, source TEXT, json TEXT);
"""


class GuideError(ValueError):
    pass


def _engine():
    from poe2mcp.pob.engine import engine   # lazy: PoB is only needed for codes/links/compare

    return engine()


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# -- storage -----------------------------------------------------------------------------------
def _db():
    conn = db.connect(config.STATE_DB)
    db.ensure_schema(conn, "guides", 1, _DDL)
    return conn


def _store(guide: dict) -> None:
    conn = _db()
    try:
        conn.execute("INSERT OR REPLACE INTO guides(id, created, source, json) VALUES(?,?,?,?)",
                     (guide["guide_id"], time.time(), guide.get("source"), json.dumps(guide)))
        conn.execute("DELETE FROM guides WHERE id NOT IN (SELECT id FROM guides ORDER BY created DESC LIMIT ?)",
                     (_KEEP_GUIDES,))
        conn.commit()
    finally:
        conn.close()


def load_stored(guide_id: str) -> dict | None:
    conn = _db()
    try:
        row = conn.execute("SELECT json FROM guides WHERE id=?", (guide_id,)).fetchone()
    finally:
        conn.close()
    return json.loads(row["json"]) if row else None


# -- input -------------------------------------------------------------------------------------
def _read_input(src: str) -> tuple[str, str]:
    """(content, source label) for a file path or pasted text."""
    s = src.strip()
    if "\n" not in s and len(s) < 400 and Path(s).suffix.lower() in _FILE_SUFFIXES:
        p = Path(s).expanduser()
        if not p.is_file():
            raise GuideError(f"file not found: {s}")
        if p.stat().st_size > MAX_FILE_BYTES:
            raise GuideError(f"{p.name} is {p.stat().st_size // (1024 * 1024)} MB; a saved guide page is far smaller")
        return p.read_text(encoding="utf-8", errors="replace"), f"file:{p.name}"
    return src, "pasted text"


def _is_html(content: str) -> bool:
    head = content.lstrip()[:2000].lower()
    return head.startswith(("<!doctype html", "<html")) or "<body" in head or "<script" in head


def _single_code(content: str) -> str | None:
    """The input itself is one PoB code (possibly wrapped over several lines)."""
    s = content.strip()
    if " " in s or len(s) < 100:
        return None
    return sites.find_pob_code(re.sub(r"\s+", "", s))


# -- import ------------------------------------------------------------------------------------
async def import_guide(src: str, variant: str | None = None, load_pob: bool = True) -> dict:
    """Parse a guide, store it, return its compact view (see compact())."""
    guide = await parse_guide(src, load_pob=load_pob)
    if guide.get("status") == "needs_input":
        return guide
    _store(guide)
    return compact(guide, variant)


async def parse_guide(src: str, load_pob: bool = True) -> dict:
    s = (src or "").strip()
    if not s:
        raise GuideError("give a guide: a saved page (.html path), copied guide text, a PoB code or a pobb.in link")
    raw_id = "g" + hashlib.sha1(s.encode("utf-8", "replace")).hexdigest()[:10]
    cat = _catalog.load()
    guide: dict = {"guide_id": raw_id, "fetched_at": _now(), "notes": []}

    if sites.looks_like_url(s):
        pol = sites.policy_for(s)
        if pol:
            return {"status": "needs_input", "site": pol.site, "url": s, "fetched": False,
                    "why": pol.why, "how": list(pol.how),
                    "then": "guide_import(<page text with the URL as first line | PoB code | saved .html path>), "
                            "then guide_compare(build_id, guide_id)"}
        if not sites.is_fetchable_pob_link(s):
            raise GuideError(f"unsupported guide link {sites.host_of(s)!r}: save the page in your browser "
                             "(Ctrl+S) and pass the .html path, or paste the guide text / PoB code")
        guide.update(site=sites.host_of(s), source=s, method="pob", pob_links=[s])
        await _attach_pob(guide, s, load_pob, primary=True)
        return guide

    content, label = _read_input(s)
    guide["source"] = label
    if _is_html(content):
        parsed = mobalytics.parse(content, cat) if mobalytics.is_mobalytics_page(content) else None
        if parsed:
            guide.update(parsed, site="mobalytics.gg", method="mobalytics saved page (structured data)",
                         confidence="guide author's data")
        else:
            body = text.html_to_text(content)
            guide.update(_from_text(body, cat), title=text.html_title(content), site="saved page",
                         method="saved page text (heuristic)", confidence="heuristic name match")
            guide["patch"] = text.guess_patch(guide.get("title") or "", body[:3000])
    elif content.lstrip().startswith("<PathOfBuilding") or (code := _single_code(content)):
        guide.update(site="pob", method="pob", title=None, pob_code=None if content.lstrip().startswith("<") else code)
        await _attach_pob(guide, content.strip(), load_pob, primary=True)
        return guide
    else:
        lines = [ln for ln in content.splitlines() if ln.strip()]
        first = lines[0].strip() if lines else ""
        page = first if sites.looks_like_url(first) else None   # text read from the guide page
        guide.update(_from_text(content, cat), site=sites.host_of(page) if page else "pasted text",
                     method="page text (heuristic)" if page else "pasted text (heuristic)",
                     confidence="heuristic name match",
                     title=next((ln.strip()[:150] for ln in lines if not sites.looks_like_url(ln.strip())), None))
        guide["patch"] = text.guess_patch(guide.get("title") or "", content[:3000])
        if page:
            guide["source"] = page
    if cat.empty and guide["method"] != "mobalytics saved page (structured data)":
        guide["notes"].append("game data is not loaded: gems/uniques/passives cannot be recognised in "
                              "text — run data_refresh, or give the PoB code")

    guide["pob_links"] = sites.find_pob_links(content)
    guide["planner_links"] = sites.find_planner_links(content)
    code = guide.get("pob_code") or sites.find_pob_code(content)
    guide["pob_code"] = code
    target = code or next((ln for ln in guide["pob_links"] if sites.is_fetchable_pob_link(ln)), None)
    if target:
        await _attach_pob(guide, target, load_pob, primary=False)
    blocked = [ln for ln in guide["pob_links"] + guide["planner_links"] if sites.policy_for(ln)]
    if blocked and not code:
        guide["notes"].append(f"PoB/planner link on {sites.host_of(blocked[0])} is not fetched (site forbids "
                              "automated access): open it and paste the PoB code to get exact numbers")
    return guide


def _from_text(body: str, cat) -> dict:
    parsed = text.parse_text(body, cat)
    return {
        "class": parsed.pop("class"), "ascendancy": parsed.pop("ascendancy"),
        "leveling_notes": parsed.pop("leveling_notes"),
        "variants": {"guide": parsed}, "default_variant": "guide",
    }


async def _attach_pob(guide: dict, source: str, load_pob: bool, primary: bool) -> None:
    """Load the guide's PoB into Path of Building; its skills/uniques/tree fill what the page
    did not give (everything, for a bare code/link)."""
    if not load_pob:
        guide["notes"].append("PoB found but not loaded (load_pob=false)")
        return
    try:
        eng = _engine()
        res = await eng.load(source, name=(guide.get("title") or "guide")[:60])
        prof = await pob_profile(res["build_id"])
    except Exception as e:  # noqa: BLE001 — a PoB failure must leave the parsed guide usable
        guide["notes"].append(f"could not load the guide's PoB: {str(e)[:200]}")
        if primary:
            guide.setdefault("variants", {})
        return
    guide["guide_build_id"] = res["build_id"]
    ch = res.get("character") or {}
    guide["pob_stats"] = {k: v for k, v in (res.get("stats") or {}).items()
                          if k in ("FullDPS", "CombinedDPS", "Life", "EnergyShield", "TotalEHP")}
    guide["class"] = guide.get("class") or prof.get("class") or ch.get("class")
    guide["ascendancy"] = guide.get("ascendancy") or prof.get("ascendancy") or ch.get("ascendancy")
    if primary or not guide.get("variants"):
        guide["variants"] = {"PoB": {k: prof[k] for k in ("skills", "uniques", "keystones", "notables",
                                                         "ascendancy_nodes")}}
        guide["default_variant"] = "PoB"
        guide["title"] = guide.get("title") or (
            f"PoB build: {guide['ascendancy'] or guide['class'] or '?'} level {ch.get('level', '?')}")
        guide["confidence"] = "pob-calc"
    else:
        guide["variants"]["PoB"] = {k: prof[k] for k in ("skills", "uniques", "keystones", "notables",
                                                        "ascendancy_nodes")}
        if "heuristic" in (guide.get("method") or ""):
            guide["default_variant"] = "PoB"      # the code beats names guessed from prose


# -- PoB profile ---------------------------------------------------------------------------------
# PoB labels a skill granted by an item/node without a gem by its internal id ("ThornsPlayer").
_INTERNAL = re.compile(r"^[A-Z][A-Za-z]*Player$|^$")


def _strip_id(s: str) -> str:
    s = re.sub(r"^\d+:", "", s)
    return re.sub(r"\s*\(weapon set \d\)$", "", s)


async def pob_profile(build_id: str) -> dict:
    """Skills (active gem -> supports of its group), uniques, class/ascendancy and tree of a
    loaded build, from the PoB engine."""
    eng = _engine()
    sk = await eng.skills(build_id)
    skills: dict[str, dict] = {}
    for g in sk.get("groups") or []:
        gems = g.get("gems") or []
        supports = [x["name"] for x in gems if x.get("support")]
        for x in gems:
            if x.get("support") or _INTERNAL.match(x.get("name") or ""):
                continue
            e = skills.setdefault(x["name"], {"name": x["name"], "supports": []})
            e["supports"] += [s for s in supports if s not in e["supports"]]
            if not (g.get("enabled") and x.get("enabled", True)):
                e.setdefault("disabled", True)
            elif e.get("disabled"):
                e.pop("disabled")
    it = await eng.items(build_id)
    uniques = [i["name"] for i in it.get("items") or [] if str(i.get("rarity", "")).upper() == "UNIQUE" and i.get("name")]
    try:
        tr = await eng.tree(build_id)
    except Exception:  # noqa: BLE001 — skills/items still compare without the tree
        tr = {}
    return {"skills": list(skills.values()), "uniques": list(dict.fromkeys(uniques)),
            "class": tr.get("class"), "ascendancy": tr.get("ascendancy"),
            "keystones": [_strip_id(n) for n in tr.get("keystones") or []],
            "notables": [_strip_id(n) for n in tr.get("notables") or []],
            "ascendancy_nodes": [_strip_id(n) for n in tr.get("ascendancy_nodes") or []]}


# -- compact view ------------------------------------------------------------------------------
def pick_variant(guide: dict, variant: str | None) -> tuple[str | None, dict]:
    vs = guide.get("variants") or {}
    if not vs:
        return None, {}
    if variant:
        v = variant.strip().lower()
        if v.isdigit() and 1 <= int(v) <= len(vs):
            name = list(vs)[int(v) - 1]
            return name, vs[name]
        for name in vs:
            if name.lower() == v:
                return name, vs[name]
        for name in vs:
            if v in name.lower():
                return name, vs[name]
        raise GuideError(f"variant {variant!r} not in this guide; variants: {list(vs)}")
    name = guide.get("default_variant") if guide.get("default_variant") in vs else list(vs)[-1]
    return name, vs[name]


def _cut(s: str | None, n: int) -> str | None:
    if not s:
        return None
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def compact(guide: dict, variant: str | None = None) -> dict:
    vname, v = pick_variant(guide, variant)
    skills = v.get("skills") or []
    code = guide.get("pob_code")
    out = {
        "guide_id": guide["guide_id"],
        "title": guide.get("title"),
        "author": guide.get("author"),
        "site": guide.get("site"),
        "source": guide.get("source"),
        "fetched_at": guide.get("fetched_at"),
        "updated_at": guide.get("updated_at"),
        "patch": guide.get("patch"),
        "class": guide.get("class"),
        "ascendancy": guide.get("ascendancy"),
        "variant": vname,
        "variants": list(guide.get("variants") or {}) if len(guide.get("variants") or {}) > 1 else None,
        "main_skills": [s["name"] for s in skills[:3]],
        "skills": [{"name": s["name"], "supports": s.get("supports") or [],
                    **({"socketed": s["socketed"]} if s.get("socketed") else {})} for s in skills[:10]],
        "unassigned_supports": v.get("unassigned_supports"),
        "key_uniques": (v.get("uniques") or [])[:10],
        "passives": {"keystones": v.get("keystones") or [], "notables": (v.get("notables") or [])[:14],
                     "ascendancy": v.get("ascendancy_nodes") or [],
                     "notes": _cut(v.get("passive_notes"), 300)},
        "leveling_notes": _cut(guide.get("leveling_notes"), 350),
        "leveling_links": guide.get("leveling_links") or None,
        "overview": _cut(guide.get("overview"), 300),
        "pob_code": code if code and len(code) <= 1200 else None,
        "pob_code_chars": len(code) if code and len(code) > 1200 else None,
        "pob_links": guide.get("pob_links") or None,
        "planner_links": guide.get("planner_links") or None,
        "guide_build_id": guide.get("guide_build_id"),
        "pob_stats": guide.get("pob_stats") or None,
        "method": guide.get("method"),
        "confidence": guide.get("confidence"),
        "notes": guide.get("notes") or None,
        "next": ("guide_compare(build_id, guide_id='%s'%s) lists what your build lacks"
                 % (guide["guide_id"], f", variant='{vname}'" if vname and len(guide.get("variants") or {}) > 1 else "")
                 + ("; guide_build_id works with every build_* tool" if guide.get("guide_build_id") else "")),
    }
    if out["pob_code_chars"]:
        out["pob_code_hint"] = ("code kept in the stored guide; build_export(guide_build_id) returns it"
                                if guide.get("guide_build_id") else "pass the guide again to build_load to use it")
    out["passives"] = {k: v for k, v in out["passives"].items() if v not in (None, [])}
    out = {k: v for k, v in out.items() if v not in (None, [], {})}
    return _fit(out)


def _fit(out: dict) -> dict:
    """Shrink the least important fields until the JSON is under MAX_OUT_CHARS."""
    steps = [
        lambda o: o.pop("overview", None),
        lambda o: o["passives"].__setitem__("notables", o["passives"]["notables"][:8]) if "passives" in o else None,
        lambda o: o.__setitem__("skills", o["skills"][:7]) if "skills" in o else None,
        lambda o: o["passives"].pop("notes", None) if "passives" in o else None,
        lambda o: o.__setitem__("leveling_notes", _cut(o["leveling_notes"], 160)) if o.get("leveling_notes") else None,
        lambda o: o.__setitem__("skills", [dict(s, supports=s["supports"][:4]) for s in o["skills"][:6]]) if "skills" in o else None,
        lambda o: o.__setitem__("key_uniques", o["key_uniques"][:6]) if "key_uniques" in o else None,
        lambda o: o.pop("pob_code", None),
        lambda o: o.__setitem__("skills", o["skills"][:4]) if "skills" in o else None,
    ]
    for step in steps:
        if len(json.dumps(out, ensure_ascii=False)) <= MAX_OUT_CHARS:
            break
        step(out)
    return out


# -- compare -----------------------------------------------------------------------------------
_ROMAN = re.compile(r"\s+(?:i|ii|iii|iv|v)$")


def _n(s: str) -> str:
    return re.sub(r"\s+", " ", s.replace("’", "'")).strip().lower()


def _fam(s: str) -> str:
    return _ROMAN.sub("", _n(s))


async def compare(build_id: str, guide_ref: str, variant: str | None = None) -> dict:
    ref = (guide_ref or "").strip()
    guide = load_stored(ref) if _GUIDE_ID.match(ref) else None
    if guide is None:
        if _GUIDE_ID.match(ref):
            raise GuideError(f"guide {ref!r} not found (stored guides keep the last {_KEEP_GUIDES}); import it again")
        guide = await parse_guide(ref)
        if guide.get("status") == "needs_input":
            return guide
        _store(guide)
    vname, g = pick_variant(guide, variant)
    if not g.get("skills") and not g.get("uniques"):
        raise GuideError("the guide has no skills or uniques to compare (pasted text without recognisable names?); "
                         "give the saved page or the PoB code")
    me = await pob_profile(build_id)

    my_skills = {_n(s["name"]): s for s in me["skills"]}
    my_fam = {_fam(s["name"]): s for s in me["skills"]}
    skills_missing, supports = [], []
    for gs in g.get("skills") or []:
        names = [gs["name"], *(gs.get("socketed") or [])]
        for extra in gs.get("socketed") or []:
            if _n(extra) not in my_skills and _fam(extra) not in my_fam and extra not in skills_missing:
                skills_missing.append(extra)
        mine = my_skills.get(_n(names[0])) or my_fam.get(_fam(names[0]))
        if mine is None:
            if gs["name"] not in skills_missing:
                skills_missing.append(gs["name"])
            continue
        have = {_n(x): x for x in mine.get("supports") or []}
        have_fam = {_fam(x): x for x in mine.get("supports") or []}
        missing, tier = [], []
        for sup in gs.get("supports") or []:
            if _n(sup) in have:
                continue
            if _fam(sup) in have_fam:
                tier.append(f"{have_fam[_fam(sup)]} -> {sup}")
            else:
                missing.append(sup)
        guide_set = {_fam(x) for x in gs.get("supports") or []}
        extra = [x for x in mine.get("supports") or [] if _fam(x) not in guide_set]
        if missing or tier or mine.get("disabled"):
            row = {"skill": gs["name"], "missing_supports": missing}
            if tier:
                row["different_tier"] = tier
            if extra:
                row["you_use_instead"] = extra[:5]
            if mine.get("disabled"):
                row["note"] = "this skill is disabled in your build"
            supports.append(row)
    guide_skill_fams = {_fam(n) for s in g.get("skills") or [] for n in [s["name"], *(s.get("socketed") or [])]}
    my_extra = [s["name"] for s in me["skills"] if _fam(s["name"]) not in guide_skill_fams][:8]

    my_uniq = {_n(u) for u in me["uniques"]}
    uniques_missing = [u for u in g.get("uniques") or [] if _n(u) not in my_uniq]
    uniques_have = [u for u in g.get("uniques") or [] if _n(u) in my_uniq]

    def missing(key: str) -> list[str]:
        mine = {_n(x) for x in me.get(key) or []}
        return list(dict.fromkeys(x for x in g.get(key) or [] if _n(x) not in mine))

    out = {
        "build_id": build_id,
        "guide": {"guide_id": guide["guide_id"], "title": guide.get("title"), "variant": vname,
                  "variants": list(guide.get("variants") or {}) if len(guide.get("variants") or {}) > 1 else None,
                  "method": guide.get("method")},
        "class": {"guide": guide.get("ascendancy") or guide.get("class"),
                  "yours": me.get("ascendancy") or me.get("class")},
        "skills_missing": skills_missing,
        "supports": supports[:10],
        "your_skills_not_in_guide": my_extra,
        "uniques_missing": uniques_missing[:12],
        "uniques_you_have": uniques_have,
        "keystones_missing": missing("keystones"),
        "notables_missing": missing("notables")[:15],
        "ascendancy_nodes_missing": missing("ascendancy_nodes"),
        "source": "guide: " + (guide.get("method") or "?") + "; your build: Path of Building (calculation)",
    }
    gc, yc = out["class"]["guide"], out["class"]["yours"]
    if gc and yc and _n(gc) != _n(yc) and _n(gc) != _n(me.get("class") or ""):
        out["class"]["warning"] = f"guide is for {gc}, your build is {yc}: skill/tree differences are expected"
    n_sup = sum(len(r["missing_supports"]) for r in supports)
    out["summary"] = (f"{len(skills_missing)} skills, {n_sup} supports, {len(uniques_missing)} uniques, "
                      f"{len(out['keystones_missing'])} keystones, {len(out['notables_missing'])} notables "
                      f"missing vs guide variant {vname!r}")
    if guide.get("guide_build_id"):
        out["hint"] = (f"exact DPS/defence numbers: build_summary on both {build_id} and the guide build "
                       f"{guide['guide_build_id']}")
    out = {k: v for k, v in out.items() if v not in (None, [], {})}
    return _fit_compare(out)


def _fit_compare(out: dict) -> dict:
    while len(json.dumps(out, ensure_ascii=False)) > MAX_OUT_CHARS:
        if len(out.get("notables_missing") or []) > 6:
            out["notables_missing"] = out["notables_missing"][:6]
        elif len(out.get("supports") or []) > 5:
            out["supports"] = out["supports"][:5]
        elif len(out.get("your_skills_not_in_guide") or []) > 4:
            out["your_skills_not_in_guide"] = out["your_skills_not_in_guide"][:4]
        else:
            break
    return out
