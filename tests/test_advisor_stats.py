import json
from pathlib import Path

from poe2mcp.advisor import stats as st

FIX = Path(__file__).parent / "fixtures" / "advisor"


def _summary() -> dict:
    return json.loads((FIX / "pob_summary.json").read_text(encoding="utf-8"))


def test_from_pob_summary_maps_tool_result():
    s = st.from_pob_summary(_summary())
    assert s["dps"] == 612345.6                      # FullDPS 0 -> CombinedDPS
    assert s["ehp"] == 7654.3 and s["life"] == 4321 and s["es"] == 120
    assert s["res"] == {"fire": 75, "cold": 75, "lightning": 68, "chaos": -9}
    assert s["max_hit"]["physical"] == 3100 and s["max_hit"]["chaos"] == 2500
    assert s["movement_speed"] == 1.32 and s["spirit_unreserved"] == -15
    assert (s["level"], s["class"], s["ascendancy"], s["main_skill"]) == (
        87, "Mercenary", "Gemling Legionnaire", "Ice Shot")
    assert s["atlas_progress"] is None and s["budget_divine"] is None


def test_from_pob_summary_bare_stats_and_missing_keys():
    s = st.from_pob_summary({"TotalDPS": 1000, "Life": 3000})
    assert s["dps"] == 1000 and s["life"] == 3000
    assert s["ehp"] is None and s["es"] is None and s["max_hit"] is None
    assert s["res"] == {"fire": None, "cold": None, "lightning": None, "chaos": None}
    assert set(st.missing(s)) == {"fire_res", "cold_res", "lightning_res", "chaos_res"}
    minion = st.from_pob_summary({"FullDPS": 0, "Minion": {"TotalDPS": 250000}})
    assert minion["dps"] == 250000
    assert st.from_pob_summary("garbage")["dps"] is None


def test_from_user_aliases_and_units():
    s = st.from_user({"dps": "600k", "EHP": "6,000", "res": 70, "cold_res": 75, "chaos": -10,
                      "ms": 25, "playstyle": "clear", "atlas": "T15", "budget": 20, "lvl": 85})
    assert s["dps"] == 600_000 and s["ehp"] == 6000
    assert s["res"] == {"fire": 70, "cold": 75, "lightning": 70, "chaos": None}  # bare "chaos" only inside res{}
    assert s["movement_speed"] == 1.25 and s["level"] == 85
    assert (s["playstyle_hint"], s["atlas_progress"], s["budget_divine"]) == ("clear", "T15", 20)
    s2 = st.from_user({"res": {"fire": 75, "cold": 75, "lightning": 75, "chaos": 20}, "dps": "3M",
                       "playstyle": "whatever"})
    assert s2["res"]["chaos"] == 20 and s2["dps"] == 3_000_000 and s2["playstyle_hint"] is None
    assert st.from_user({"FireResist": 60})["res"]["fire"] == 60   # PoB names work too


def test_merge_user_overrides_pob():
    pob = st.from_pob_summary(_summary())
    merged = st.merge(pob, st.from_user({"res": {"lightning": 75}, "atlas_progress": "T16"}))
    assert merged["res"]["lightning"] == 75 and merged["res"]["fire"] == 75
    assert merged["dps"] == pob["dps"] and merged["atlas_progress"] == "T16"


def test_parse_number_and_fmt():
    assert st.parse_number("1.5M") == 1_500_000 and st.parse_number("~200k") == 200_000
    assert st.parse_number("75%") == 75 and st.parse_number(True) is None
    assert st.parse_number("lots") is None
    assert st.fmt(1_000_000) == "1M" and st.fmt(612_345) == "612k" and st.fmt(None) == "?"
