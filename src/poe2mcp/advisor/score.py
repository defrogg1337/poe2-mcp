"""How well a build fits a strategy / boss: per-requirement pass | fail | unknown with margins,
an overall verdict (ready | stretch | not_ready | unknown), the game stage, and a ranking score.

Content thresholds are rough single-guide estimates, so "stretch" is generous on purpose: a
build at half the DPS bar is one or two upgrades away, not "not ready".
"""

from __future__ import annotations

import dataclasses
import math
import re
from dataclasses import dataclass, field

from poe2mcp.advisor.model import CONF_RANK, STAGE_RANK, STAGES, Entry, Requirements, patch_relation
from poe2mcp.advisor.stats import ELEMENTS, BuildStats, fmt

# Elemental resistance cap that `resists_capped: true` means (docs/CONTENT_SCHEMA.md).
RES_CAP = 75.0

# "Close enough" margins for a stretch verdict. Advisor heuristics, not game numbers: DPS grows
# multiplicatively with upgrades (gem levels, weapon), defences additively, so DPS gets the
# widest margin.
NEAR_DPS_RATIO = 0.5
NEAR_EHP_RATIO = 0.75
NEAR_RES_POINTS = 15.0      # total missing fire+cold+lightning points
# Up to this many missing elemental res points is a quick fix (a ring/boot reroll, a res
# node), not a reason to hold a farm back: verdict ready_after_quick_fix (S2: 6 points kept
# every farm at "stretch").
QUICK_FIX_RES_POINTS = 10.0
NEAR_CHAOS_POINTS = 20.0
MAX_STRETCH_FAILS = 2
# Hardcore (one death ends the character in the league): defence bars are raised by this factor
# and a resist gap is never a "quick fix". Advisor heuristic, reported as such in tool output.
HC_POOL_MARGIN = 1.5
VERDICTS = ("ready", "ready_after_quick_fix", "stretch", "not_ready", "unknown")

# Level -> stage, used only when the user gave no atlas progress. A rough heuristic (reported
# as such in tool output), not content data.
_LEVEL_STAGE = ((65, "campaign"), (80, "early_endgame"), (90, "mid_endgame"))


@dataclass
class Check:
    name: str                    # dps | ehp | life_or_es | resists | chaos_res
    status: str                  # pass | fail | unknown
    have: float | None
    need: float | None
    ratio: float | None = None   # have / need (resists: lowest element / cap)
    near: bool = False           # a fail that is within the stretch margin
    detail: str = ""
    points_missing: float | None = None   # resists: total fire+cold+lightning points below cap
    quick_fix: bool = False      # a fail that does not hold the verdict back (small res gap)
    dist: float | None = None    # boss_gate: the gating boss's distance (see distance())
    blocking: bool = False       # an unknown that still rules out a ready verdict (boss_gate)

    def text(self) -> str:
        tag = {"pass": "ok", "fail": "FAIL", "unknown": "unknown"}[self.status]
        near = (" (quick fix)" if self.quick_fix else " (close)") if self.status == "fail" and self.near else ""
        return f"{self.name}: {self.detail} -> {tag}{near}"


def pool(stats: BuildStats) -> tuple[float | None, str]:
    """The defence number content thresholds are written in: the life+ES pool.

    Guide `min_ehp` values (~3000) are life+ES pools, not PoB's TotalEHP (which folds in
    mitigation and is ~10x larger), so PoB TotalEHP is never compared with them. A user-typed
    `ehp` is used only when neither life nor ES is known."""
    life, es = stats.get("life"), stats.get("es")
    if life is not None or es is not None:
        return float((life or 0) + (es or 0)), f"life+ES ({fmt(life or 0)}+{fmt(es or 0)})"
    if stats.get("ehp") is not None:
        return stats["ehp"], "ehp as given (no life/ES known; read as a life+ES pool)"
    return None, "life+ES"


def hardcore_requirements(req: Requirements) -> Requirements:
    """The same requirements with the defence bars (life+ES pool, life/ES) x HC_POOL_MARGIN."""
    def up(v: float | None) -> float | None:
        return None if v is None else v * HC_POOL_MARGIN
    return dataclasses.replace(req, min_ehp=up(req.min_ehp), min_life=up(req.min_life), min_es=up(req.min_es))


def check_requirements(req: Requirements, stats: BuildStats, hc: bool = False) -> list[Check]:
    """hc: hardcore margins (defence bars x HC_POOL_MARGIN, no resist quick fixes)."""
    if hc:
        req = hardcore_requirements(req)
    out: list[Check] = []
    if req.min_dps:
        have = stats.get("dps")
        r = have / req.min_dps if have is not None else None
        detail = f"{fmt(have)} vs {fmt(req.min_dps)}" + (f" (x{r:.2f})" if r is not None else "")
        if r is not None and r >= 1 and stats.get("dps_inflated"):
            # Passing only on an optimistic PoB config: at best "close", never ready by DPS.
            out.append(Check("dps", "fail", have, req.min_dps, r, True,
                             detail + ", optimistic PoB config: not counted as passed"))
        else:
            out.append(Check("dps", "unknown" if r is None else "pass" if r >= 1 else "fail", have,
                             req.min_dps, r, r is not None and r >= NEAR_DPS_RATIO, detail))
    if req.min_ehp:
        have, label = pool(stats)
        r = have / req.min_ehp if have is not None else None
        short = "life+ES" if label.startswith("life+ES") else label
        out.append(Check("ehp", "unknown" if r is None else "pass" if r >= 1 else "fail", have,
                         req.min_ehp, r, r is not None and r >= NEAR_EHP_RATIO,
                         f"{short} {fmt(have)} vs guide pool {fmt(req.min_ehp)}"))
    if req.min_life or req.min_es:
        out.append(_life_or_es(req, stats))
    if req.resists_capped:
        res = stats.get("res") or {}
        known = {el: res.get(el) for el in ELEMENTS if res.get(el) is not None}
        deficit = sum(max(0.0, RES_CAP - v) for v in known.values())
        low = [f"{el} {known[el]:.0f}" for el in ELEMENTS if el in known and known[el] < RES_CAP]
        if deficit > 0:
            status = "fail"
        elif len(known) < len(ELEMENTS):
            status = "unknown"
        else:
            status = "pass"
        detail = (f"{', '.join(low)} below {RES_CAP:.0f}% (missing {deficit:.0f} pts)" if low
                  else f"fire/cold/lightning >= {RES_CAP:.0f}%" if status == "pass"
                  else "elemental res not given")
        complete = len(known) == len(ELEMENTS)
        out.append(Check("resists", status, min(known.values()) if known else None, RES_CAP,
                         min(known.values()) / RES_CAP if known else None,
                         deficit <= NEAR_RES_POINTS and complete, detail, deficit,
                         quick_fix=(not hc and status == "fail" and complete
                                    and deficit <= QUICK_FIX_RES_POINTS)))
    if req.min_chaos_res is not None:
        have = (stats.get("res") or {}).get("chaos")
        gap = req.min_chaos_res - have if have is not None else None
        out.append(Check("chaos_res", "unknown" if gap is None else "pass" if gap <= 0 else "fail",
                         have, req.min_chaos_res, None, gap is not None and gap <= NEAR_CHAOS_POINTS,
                         f"{fmt(have)}% vs {req.min_chaos_res:.0f}%"))
    return out


def _life_or_es(req: Requirements, stats: BuildStats) -> Check:
    """'5000+ life or ~10000 ES' judged on the whole pool. A hybrid is not checked per part
    (1887 life fails 5000, 1738 ES fails 10000, yet both together count): each part covers its
    share of its own bar, life/min_life + ES/min_es >= 1. Pure builds reduce to the plain check.
    With only one bar stated, the life+ES pool is compared with it."""
    life, es = stats.get("life"), stats.get("es")
    if life is None and es is None:
        return Check("life_or_es", "unknown", None, req.min_life or req.min_es, None, False,
                     "life/ES not given")
    lv, ev = float(life or 0), float(es or 0)
    if req.min_life and req.min_es:
        r = lv / req.min_life + ev / req.min_es
        how = (f"life {fmt(life)} + ES {fmt(es)} vs life {fmt(req.min_life)} or ES {fmt(req.min_es)}: "
               f"{r:.0%} of the bar (hybrid = life/{fmt(req.min_life)} + ES/{fmt(req.min_es)})")
    else:
        need = req.min_life or req.min_es
        r = (lv + ev) / need
        how = (f"life+ES {fmt(lv + ev)} vs {'life' if req.min_life else 'ES'} {fmt(need)}: "
               f"{r:.0%} of the bar")
    return Check("life_or_es", "pass" if r >= 1 else "fail", lv + ev, req.min_life or req.min_es,
                 r, r >= NEAR_EHP_RATIO, how)


def verdict(checks: list[Check]) -> str:
    """ready: every known check passes | ready_after_quick_fix: the only fails are quick fixes
    (a few res points) | stretch: <=2 close fails besides quick fixes | not_ready | unknown:
    nothing could be checked, or a blocking check (a boss kill nobody can judge) is unknown. No
    numeric requirement at all counts as ready (said so)."""
    known = [c for c in checks if c.status != "unknown"]
    if checks and not known:
        return "unknown"
    fails = [c for c in known if c.status == "fail" and not c.quick_fix]
    if not fails:
        if any(c.status == "unknown" and c.blocking for c in checks):
            return "unknown"
        return "ready_after_quick_fix" if any(c.status == "fail" for c in known) else "ready"
    if len(fails) <= MAX_STRETCH_FAILS and all(c.near for c in fails):
        return "stretch"
    return "not_ready"


def is_ready(v: str) -> bool:
    return v in ("ready", "ready_after_quick_fix")


# --- stage -------------------------------------------------------------------------------------

_PIN = r"(?:pinnacl|uber|пиннакл|убер)\w*"
# "пиннаклов не убивал", "no pinnacles yet", "haven't killed pinnacles": says the player is
# NOT at the pinnacle stage; removed before the words below are matched.
_NEGATED_PIN = re.compile(
    rf"(?:\b(?:no|not|never|haven'?t|didn'?t|without|zero)\b|\bне\b|\bни\b)[^,.;]{{0,25}}?{_PIN}"
    rf"|{_PIN}[^,.;]{{0,15}}?\b(?:не|not|never|yet|ещё|еще)\b[^,.;]*")
_NOT_CAMPAIGN = r"(?!\w*\s+(?:the\s+)?(?:campaign|кампани))"     # "started the campaign" is campaign
_DONE_EN = r"(?:done|finished|complete[d]?|over|beaten|cleared)\b"
_DONE_RU = r"(?:пройден\w*|законч\w*|прош[её]л\w*|прошла|прошли|закрыт\w*|закрыл\w*|добит\w*|позади)"
_STAGE_WORDS = (   # checked in order: most specific first
    ("pinnacle", _PIN),
    ("late_endgame", r"\blate\b|corrupted|full atlas|whole atlas|atlas (?:done|complete)|completed? (?:the )?atlas"
                     r"|поздн|весь атлас|полн\w* атлас|закрыл\w* атлас"),
    ("mid_endgame", r"\bmid\b|\bred (?:maps|waystones)|half|halfway|красн|середин|средн|половин"),
    ("early_endgame", r"\bearly|first maps|\bwhite|\byellow|\bnew to (?:the )?atlas"
                      rf"|\bstart(?:ed|ing)?\b{_NOT_CAMPAIGN}|\bbegin\w*{_NOT_CAMPAIGN}"
                      r"|just (?:got|reached) maps|ранн|\bбел|ж[её]лт|перв\w* карт"
                      rf"|начал\w*{_NOT_CAMPAIGN}"
                      # past the campaign: "beat the campaign", "прошёл кампанию"
                      r"|(?:finish\w*|beat|complet\w*|done with|after|past)\s+(?:the\s+)?(?:campaign|acts|interludes?)"
                      r"|(?:прош[её]л\w*|закончил\w*|после|добил\w*)\s+(?:вс[её]\s+)?(?:кампани|акт(?:ы|ов)\b|интерлюди)"
                      # the verb after the noun (CR6-3): "campaign done", "кампания пройдена",
                      # "кампанию прошёл", "acts finished", "interludes done"
                      rf"|(?:campaign|acts|interludes?)\s+(?:is\s+|are\s+|was\s+|were\s+|now\s+)?{_DONE_EN}"
                      rf"|(?:кампани\w*|акты|интерлюди\w*)\s+(?:уже\s+)?{_DONE_RU}"),
    ("campaign", r"campaign|\bact\s*\d|\bacts?\b|interlude|кампан|\bакт(?:е|у|а|ы|ах|ов|ом)?\b"),
)
# A stage phrase with a negation right before it ("не закрыл атлас", "haven't done the full atlas")
# or right after it ("весь атлас ещё не закрыл") does not mean that stage.
_NEG_BEFORE = re.compile(r"(?:\b(?:no|not|never|haven'?t|hasn'?t|didn'?t|without|yet to)\b|\bне\b|\bни\b)"
                         r"[^,.;]{0,25}$")
_NEG_AFTER = re.compile(r"^[^,.;]{0,12}?\b(?:не|not)\b")
# Waystone tier: "T15", "tier 10", "т16", "тир 16", "15 tier", "карты 15 тира", "мапы 16+".
_TIER_RES = (re.compile(r"\b(?:t|tier|т|тир)\s*-?(\d{1,2})\b"),
             re.compile(r"\b(\d{1,2})(?:-?(?:го|й|ый|th))?\s*(?:tier|тир)"),
             re.compile(r"(?:\bmaps?|\bwaystones?|карт\w*|мап\w*|вейстоун\w*)\s*(\d{1,2})\b"))
_MAX_TIER = 20


def _tier(p: str) -> int | None:
    for rx in _TIER_RES:
        for m in rx.finditer(p):
            t = int(m.group(1))
            if 1 <= t <= _MAX_TIER:
                return t
    return None


def _stage_word(q: str) -> str | None:
    for stage, pat in _STAGE_WORDS:
        for m in re.finditer(pat, q):
            # "campaign not done" / "кампания не пройдена" is still the campaign: a negation after
            # the word only cancels the later stages.
            if not (_NEG_BEFORE.search(q[max(0, m.start() - 30):m.start()])
                    or (stage != "campaign" and _NEG_AFTER.search(q[m.end():m.end() + 15]))):
                return stage
    return None
ACCEPTED_PROGRESS = ("T1-T16 / 'tier 10', campaign, early_endgame / 'first maps' / 'just started atlas', "
                     "mid_endgame / 'half atlas', late_endgame / 'full atlas', pinnacle")


def infer_stage(atlas_progress: str | None, level: int | None) -> tuple[str | None, str]:
    """(stage, how it was decided). Atlas progress wins over level; level is a rough guess.
    Free text is parsed ('Прошёл половину атласа, T15, пиннаклов не убивал' -> mid_endgame by
    the waystone tier; a negated 'pinnacle' never means the pinnacle stage). Text that says
    nothing recognisable is reported as such, and the level guess is used."""
    unread = None
    if atlas_progress:
        p = atlas_progress.strip().lower()
        if p in STAGE_RANK:
            return p, "atlas_progress"
        if (t := _tier(p)) is not None:
            return ("early_endgame" if t <= 10 else "mid_endgame" if t <= 15 else "late_endgame",
                    f"atlas_progress (waystone tier {t})")
        q = _NEGATED_PIN.sub(" ", p)
        if stage := _stage_word(q):
            return stage, f"atlas_progress ({atlas_progress.strip()[:60]!r})"
        unread = (f"atlas_progress {atlas_progress.strip()[:60]!r} not recognised (accepted: "
                  f"{ACCEPTED_PROGRESS})")
    if level is not None:
        how = f"level {level} (rough heuristic; pass atlas_progress for accuracy)"
        if unread:
            how = f"{unread}; guessed from level {level} instead"
        for cap, stage in _LEVEL_STAGE:
            if level < cap:
                return stage, how
        return "late_endgame", how
    return None, unread or "unknown (pass atlas_progress or level)"


def next_stage(stage: str | None) -> str | None:
    if stage is None:
        return None
    i = STAGE_RANK[stage]
    return STAGES[i + 1] if i + 1 < len(STAGES) else None


# --- ranking -----------------------------------------------------------------------------------

_VERDICT_W = {"ready": 1.0, "ready_after_quick_fix": 0.95, "stretch": 0.6, "unknown": 0.4, "not_ready": 0.0}
_PATCH_W = {"current": 0.6, "any": 0.4, "older": 0.0, "newer": 0.0, "unknown": 0.1}
_CONF_W = {2: 0.3, 1: 0.2, 0: 0.0}
NO_CHECKS_PENALTY = -0.5
EVIDENCE_PER_PASS = 0.1


@dataclass
class Scored:
    entry: Entry
    checks: list[Check]
    verdict: str
    score: float
    patch_relation: str
    flags: list[str] = field(default_factory=list)


def _stage_fit(entry_stage: str | None, stage: str | None) -> float:
    if entry_stage is None or stage is None:
        return 0.5
    d = STAGE_RANK[entry_stage] - STAGE_RANK[stage]
    return {0: 1.0, 1: 0.7, -1: 0.6}.get(d, 0.3 if d < 0 else 0.1)


def _play_fit(entry_play: str | None, playstyle: str | None) -> float:
    if not playstyle or entry_play not in ("clear", "bossing"):
        return 0.0
    if entry_play == playstyle:
        return 0.2
    return -0.8 if playstyle == "clear" else -0.4     # clear builds suffer more on bossing farms


def score_entry(entry: Entry, stats: BuildStats, *, stage: str | None = None,
                playstyle: str | None = None, active: str | None = None,
                gates: dict[str, list[Check]] | None = None, hc: bool = False) -> Scored:
    """gates: extra checks per entry id (boss kills a strategy depends on, see advise).
    hc: hardcore margins (see check_requirements)."""
    checks = check_requirements(entry.requirements, stats, hc) + list((gates or {}).get(entry.id, ()))
    v = verdict(checks)
    rel = patch_relation(entry.patch, active)
    flags = []
    if not checks:
        flags.append("no numeric requirements in source")
    if rel == "older":
        flags.append(f"written for {entry.patch}, advising for patch {active}: verify it still works")
    elif rel == "newer":
        flags.append(f"pre-release info for {entry.patch}")
    if playstyle and entry.playstyle in ("clear", "bossing") and entry.playstyle != playstyle:
        flags.append(f"{entry.playstyle} content, your build is {playstyle}")
    # Evidence: "ready" against stated bars beats "ready" because the source states no bar.
    evidence = NO_CHECKS_PENALTY if not checks else EVIDENCE_PER_PASS * sum(c.status == "pass" for c in checks)
    s = (3 * _VERDICT_W[v] + _stage_fit(entry.stage, stage) + _PATCH_W[rel]
         + _CONF_W[CONF_RANK.get(entry.confidence, 0)] + _play_fit(entry.playstyle, playstyle) + evidence)
    return Scored(entry, checks, v, round(s, 3), rel, flags)


UNKNOWN_DISTANCE = 0.5


def distance(checks: list[Check]) -> float:
    """How far a build is from passing every check, in comparable units: doublings for ratio
    checks (DPS x4 short = 2.0), stretch margins for resist points. Orders the next-tier list
    so the cheapest-to-reach strategies come first; 0 means nothing fails."""
    d = 0.0
    for c in checks:
        if c.status == "unknown":
            d += UNKNOWN_DISTANCE
        elif c.status == "fail":
            if c.dist is not None:
                d += c.dist
            elif c.name == "resists":
                d += (c.points_missing or 0) / NEAR_RES_POINTS
            elif c.name == "chaos_res":
                d += ((c.need or 0) - (c.have or 0)) / NEAR_CHAOS_POINTS
            else:
                d += math.log2(1 / c.ratio) if c.ratio else 3.0
    return round(d, 3)


def rank(entries: list[Entry], stats: BuildStats, **kw) -> list[Scored]:
    return sorted((score_entry(e, stats, **kw) for e in entries), key=lambda s: -s.score)
