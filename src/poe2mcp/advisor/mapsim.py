"""Map clear simulation: how smoothly a build clears a waystone with its modifiers, Precursor
tablets and league-mechanic juice. Pure functions over (GameData, clear profile, BuildStats) so
they run without PoB or network; tools/advisor.py loads the data.

Everything here is an ESTIMATE and labelled so in the output:

* Monster life = DefaultMonsterStats life at the area level x rarity life factor (game data:
  magic x2.48, rare x8, unique x29) x waystone/tablet "more Monster Life" x (1 + monster ES from
  life). Monster varieties have their own life multipliers (often 100-200%+ for big monsters);
  they are not modelled (x1), so the numbers describe a typical small monster of that rarity.
* Hits to kill = ceil(life / the build's average hit) - PoB's AverageHit of the main skill
  against its configured enemy. "One-shots" = one hit kills. A pack is assumed to sit inside one
  cast (time per pack = hits / hits per second); rares take life / DPS (single target).
* Verdict bands (VERDICT_BANDS, returned as `verdict_basis`): kill power = whites 1 hit smooth /
  2 ok / 3+ slow and rares < 3 s smooth / < 6 s ok (curated guide band); coverage =
  clear_index / (hits to kill a white x density) >= 60 smooth / >= 25 ok (advisor heuristic),
  and coverage can only pull the verdict ONE step below kill power (a build that one-shots
  everything with one arrow is "ok", not "slow"); safety and map-mod conflicts can make it
  "dangerous".
* Safety (always): PoB maximum physical hit vs a reference rare hit (DefaultMonsterStats
  physical_damage x rarity damage factor x increased monster damage), the weakest max-hit layer,
  elemental res vs the cap, character level vs area level, monster speed / crit / extra rare
  modifiers, recovery mods vs the build's pool. Thresholds are heuristics, stricter in hardcore.
* League mechanics: what the curated entries state, per mechanic (Breach: kills extend the bar,
  rares most; Delirium: the fog moves on, pace and tankiness; Expedition: remnant modifiers are
  not modelled...). Their monster life/damage scaling is not published: listed as unknown, never
  filled with PoE1 numbers.
* Map mods given without a number ("-max res", "+pack size") are read as the mid-roll of the
  strongest game-data mod with that stat and labelled "assumed"; lines not understood are listed
  and lower the confidence - never silently dropped.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field

from poe2mcp.advisor import stats as st
from poe2mcp.data.monsters import GameData, ModRow

ELEMENTS = ("fire", "cold", "lightning")
BASE_MAX_RES = 75.0
OUTPUT_BUDGET = 3600
VERDICTS = ("smooth", "ok", "slow", "dangerous")

# --- heuristics (advisor, not GGG data) ---------------------------------------------------------
WHITE_HITS_SMOOTH, WHITE_HITS_OK = 1, 2            # hits to kill a white monster
RARE_TTK_SMOOTH, RARE_TTK_OK = 3.0, 6.0            # seconds, curated guide band (see module doc)
RARE_TTK_SOURCE = "prog-red-waystones-t11-t15 (timesaver 0.5.5: rares <3 s farming band, >6 s scale first)"
# Coverage bands, m^2/s per (hit to kill x density), anchored on AREA skills (the part of the
# clear_index scale the PoB weighting change - sub-effect shards, damage-weighted lanes - did not
# move): smooth >= 60 ~ a 2.5 m radius hitting 3 times/s (pi x 2.5^2 x 3 = 59); ok >= 25 ~ the same
# radius at 1.3/s or 1.6 m at 3/s. A projectile skill reaches them through lanes: 1 arrow at 1.5/s
# = 9 (slow band), Ice Shot with its 12 shards ~119 (smooth). Heuristic, not measured clear times.
COVERAGE_SMOOTH, COVERAGE_OK = 60.0, 25.0
PHYS_HIT_HIGH, PHYS_HIT_CAUTION = 5.0, 10.0        # max phys hit taken / reference rare hit
WEAK_LAYER_RATIO = 2.0                             # phys max hit this far below the best elemental one
HC_MARGIN = 1.5                                    # hardcore: margins x1.5, cautions count as danger
ELE_TAKEN_HIGH, ELE_TAKEN_CAUTION = 1.8, 1.2       # elemental damage taken vs the build's own res
RES_RISKY, RES_NEAR = 50.0, 5.0                    # res below 50% = risky; within 5 of the cap = noted
LEVEL_GAP = {False: (5, 10), True: (3, 7)}         # (caution, risky) levels below the area level
LOW_MOVEMENT_PCT = 15.0                            # below this the walk between packs dominates
LANE_M2, PIERCE_CAP = 6.0, 5                       # clear_index formula (bridge.lua clearIndex)
HEURISTIC = "advisor heuristic, not measured clear times"
VERDICT_BANDS = (f"whites 1 hit smooth / 2 ok / 3+ slow; rares <{RARE_TTK_SMOOTH:g} s smooth / "
                 f"<{RARE_TTK_OK:g} s ok (guide); coverage >={COVERAGE_SMOOTH:g} smooth / "
                 f">={COVERAGE_OK:g} ok m²/s (heuristic anchored on a 2.5 m radius at 3 hits/s = smooth; "
                 "at most one step below kill power); "
                 "safety/map-mod conflicts can make it dangerous")


# --- league mechanics (curated entries; numbers only where an entry states them) ---------------

@dataclass(frozen=True)
class Mechanic:
    name: str
    kb: str                         # curated entry the facts come from
    decides: str                    # what the reward depends on (curated wording)
    judge: str                      # rare_ttk | pace | map | remnants
    facts: tuple[str, ...]
    unknown: str


MECHANICS: dict[str, Mechanic] = {
    "breach": Mechanic("Breach", "farm-breach-catalyst-lavish",
                       "kills extend the decaying bar, rares far more than whites (curated)", "rare_ttk",
                       ("Rising Pyre node: +40% monster density in Breach maps",
                        "0.5.5: Unstable Breach rares spawn in waves of 5"),
                       "Breach monster life/damage vs map monsters is not published"),
    "delirium": Mechanic("Delirium", "farm-delirium-fog-emotions",
                         "the fog moves on: reward needs fast clear AND tankiness (timesaver)", "pace",
                         ("0.5.5: Delirium packs stop scaling beyond 100% Deliriousness",
                          "0.5.5 Recurring Nightmares: +30% Deliriousness for maps in fog"),
                         "how much Deliriousness raises monster life/damage is not published"),
    "ritual": Mechanic("Ritual", "farm-ritual-omens-standard",
                       "no timer; pack size drives Tribute; later altars stack revives (curated risk)", "map",
                       ("pack size drives Tribute",),
                       "Ritual altar monster scaling is not published"),
    "abyss": Mechanic("Abyss", "farm-abyss-pits-and-exiles-basic",
                      "no timer stated in the curated entries: judged as the map", "map",
                      ("0.5.1 lowered Elite Abyss monster damage/life (no numbers)",
                       "Lightless Legions node: +25% Abyss monsters"),
                      "Abyss monster life/damage numbers are not published"),
    "expedition": Mechanic("Expedition", "farm-expedition-tablets-core",
                           "remnant modifiers (monster buffs you accept per detonation) are NOT modelled: "
                           "this result is the map without them", "remnants",
                           ("Expedition tablets stacked: 2 = +35% density, 4 = +70% (0.5.5)",),
                           "Expedition remnant modifiers are not modelled (they stack monster power)"),
    "incursion": Mechanic("Temple (Vaal Beacons)", "farm-vaal-temple-atziri",
                          "judged as the map", "map", (),
                          "Vaal Beacon monster scaling is not published"),
}
# Names a player types (English plurals, Russian with case endings).
_MECH_WORDS: tuple[tuple[str, re.Pattern], ...] = tuple((k, re.compile(p, re.I)) for k, p in (
    ("breach", r"^(?:breach\w*|бр[еи]ч\w*)$"),
    ("delirium", r"^(?:delirium|delirious|делири\w*|делир)$"),
    ("ritual", r"^(?:rituals?|ритуал\w*)$"),
    ("abyss", r"^(?:abyss\w*|бездн\w*|абис\w*|абисс\w*)$"),
    ("expedition", r"^(?:expeditions?|экспедици\w*)$"),
    ("incursion", r"^(?:incursion|temple|vaal\s+beacons?|храм\w*)$"),
))
# Atlas nodes whose effect a curated entry states: name -> (mechanic, kind, pct, entry, text).
NODES: dict[str, tuple[str, str, float, str, str]] = {
    "rising pyre": ("breach", "density", 40, "farm-breach-catalyst-lavish",
                    "Rising Pyre: +40% monster density in Breach maps"),
    "frantic invasion": ("breach", "damage_more", 20, "farm-xesht-breachstone",
                         "Frantic Invasion: Breach monsters deal 20% more damage"),
    "lightless legions": ("abyss", "density", 25, "farm-abyss-pits-and-exiles-basic",
                          "Lightless Legions: +25% Abyss monsters"),
}
EXPEDITION_DENSITY = {2: 35.0, 3: 35.0, 4: 70.0}   # Expedition tablets -> density pct (curated)
IRRADIATED_LEVELS = 1     # curated: "Irradiated (+1 area level)" (farm-abyss-rogue-exile-heart-of-the-well)


# --- effects of map modifiers --------------------------------------------------------------------

# Accumulated numbers: "sum" adds percentages, "prod" multiplies (1 + v/100) terms.
_PROD = {"life_more", "recovery", "cooldown", "pack_more", "mr_more", "effect_more"}


@dataclass
class Effects:
    num: dict[str, float] = field(default_factory=dict)
    prod: dict[str, float] = field(default_factory=dict)
    flags: set[str] = field(default_factory=set)
    mechanics: dict[str, int] = field(default_factory=dict)       # mechanic -> times named
    tablets: dict[str, int] = field(default_factory=dict)         # mechanic -> tablet count
    juice_density: list[tuple[float, str]] = field(default_factory=list)
    juice_damage: list[tuple[float, str]] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)                # what was applied, short
    unparsed: list[str] = field(default_factory=list)
    assumed: list[str] = field(default_factory=list)              # numberless mods read from game data
    tip: dict = field(default_factory=dict)                       # waystone tooltip header values

    def add(self, key: str, v: float) -> None:
        if key in _PROD:
            self.prod[key] = self.prod.get(key, 1.0) * (1 + v / 100)
        else:
            self.num[key] = self.num.get(key, 0.0) + v

    def get(self, key: str) -> float:
        return self.num.get(key, 0.0)

    def mult(self, key: str) -> float:
        return self.prod.get(key, 1.0)

    def mechanic(self, name: str, n: int = 1) -> None:
        self.mechanics[name] = self.mechanics.get(name, 0) + n


# Stat id -> effect key (value as the stat gives it). Drop/reward stats are not listed: they do
# not change how the map plays.
_STAT_KEYS: dict[str, str] = {
    "map_monsters_life_+%": "life_more",
    "map_monsters_damage_+%": "dmg_inc",
    "map_monsters_penetrate_elemental_resistances_%": "pen",
    "map_additional_player_maximum_resistances_%": "max_res",
    "map_player_life_and_es_recovery_speed_+%_final": "recovery",
    "map_player_cooldown_speed_+%_final": "cooldown",
    "map_player_charges_gained_+%": "flask",
    "map_monsters_additional_elemental_resistance": "mon_res",
    "map_monsters_maximum_life_%_to_add_to_maximum_energy_shield": "mon_es",
    "map_monster_attack_cast_and_movement_speed_+%": "mon_speed",
    "map_monsters_critical_strike_chance_+%": "crit_chance",
    "map_monsters_critical_strike_multiplier_+": "crit_bonus",
    "map_monsters_base_self_critical_strike_multiplier_-%": "crit_taken",
    "map_monsters_accuracy_rating_+%": "accuracy",
    "map_monsters_armour_break_physical_damage_%_dealt_as_armour_break": "armour_break",
    "map_monsters_additional_number_of_projecitles": "mon_projectiles",
    "map_monsters_hit_damage_stun_multiplier_+%": "stun",
    "map_monsters_stun_threshold_+%": "thresholds",
    "map_monsters_curse_effect_on_self_+%_final": "curse_on_mon",
    "map_monsters_chance_to_inflict_bleeding_%": "bleed",
    "map_monsters_chance_to_poison_on_hit_%": "poison",
    "map_monsters_elemental_ailment_chance_+%": "ele_ailment",
    "map_pack_size_+%_final_from_map": "pack_more",
    "map_pack_size_+%": "pack_inc",
    "map_number_of_magic_and_rare_packs_+%_final_and_rare_monster_modifiers_chance_+%_final_from_map": "mr_more",
    "map_number_of_magic_and_rare_packs_+%_and_rare_monster_modifiers_chance_%": "mr_inc",
    "map_number_of_magic_packs_+%": "magic_inc",
    "map_number_of_rare_packs_+%": "rare_inc",
    "map_monster_potency_+%_final_from_map": "effect_more",
    "map_monster_potency_+%": "effect_inc",
    "map_number_of_additional_mods": "extra_mods",
    "map_rare_monster_additional_modifier_chance_%_with_rollover": "rare_mod_chance",
}
_STAT_FLAGS = {
    "map_elemental_weakness_curse_zones": "curse:Elemental Weakness",
    "map_enfeeble_curse_zones": "curse:Enfeeble",
    "map_temporal_chains_curse_zones": "curse:Temporal Chains",
    "map_monsters_additional_strength_ratio_%_for_armour": "armoured",
    "map_monsters_additional_dexterity_ratio_%_for_evasion": "evasive",
    "map_base_ground_fire_damage_to_deal_per_10_seconds": "ground:ignited",
    "map_ground_ice_base_magnitude": "ground:chilled",
    "map_ground_lightning": "ground:shocked",
}
_EXTRA_AS = re.compile(r"^map_monsters_%_all_damage_to_gain_as_(fire|cold|lightning|chaos)$")
# Mechanic-only tablet stats that add monsters to that mechanic's encounters.
_MECH_DENSITY = {
    "map_breach_monster_quantity_+%": "breach",
    "map_abyss_monster_spawn_amount_+%": "abyss",
    "map_affliction_pack_size_+%": "delirium",
    "map_incursion_vaal_beacon_pack_size_+%": "incursion",
}
_MECH_PREFIX = re.compile(r"^(?:map_)?(breach|abyss|ritual|expedition|affliction|delirium|incursion|unstable_breach)")
_TOWER_ADD = re.compile(r"^tower_add_(\w+?)_to_x_maps$")
_TOWER_MECH = {"breach": "breach", "expedition": "expedition", "delirium": "delirium", "ritual": "ritual",
               "abyss": "abyss", "incursion": "incursion", "irradiated": "irradiated", "map_bosses": "overseer"}


def apply_stats(fx: Effects, stats, mod_id: str = "") -> int:
    """Add a mod's stats (mid-roll) to fx; returns how many stats changed something."""
    used = 0
    for sid, lo, hi in stats:
        v = (lo + hi) / 2
        if sid in _STAT_KEYS:
            fx.add(_STAT_KEYS[sid], v)
        elif sid in _STAT_FLAGS:
            fx.flags.add(_STAT_FLAGS[sid])
        elif (m := _EXTRA_AS.match(sid)):
            fx.add(f"extra_{m.group(1)}", v)
        elif sid in _MECH_DENSITY:
            mech = _MECH_DENSITY[sid]
            fx.juice_density.append((v, f"{mod_id or sid}: +{v:g}% {MECHANICS[mech].name} monsters"))
            fx.mechanic(mech, 0)
        elif (m := _TOWER_ADD.match(sid.lower())) and m.group(1) in _TOWER_MECH:
            mech = _TOWER_MECH[m.group(1)]
            if mech == "irradiated":
                fx.add("area_level", IRRADIATED_LEVELS)
            elif mech == "overseer":
                fx.flags.add("overseer")
            else:
                fx.mechanic(mech)
                fx.tablets[mech] = fx.tablets.get(mech, 0) + 1
        elif not (_MECH_PREFIX.match(sid) and "additional_core_league_level" not in sid):
            # Mechanic-only tablet stats (rewards, rerolls, rare potency) are shown as the mod's
            # line; anything else (drops, rarity) does not change how the map plays.
            continue
        used += 1
    return used


# --- player text ---------------------------------------------------------------------------------

_N = r"([+-]?\d+(?:\.\d+)?)"
_RU_EL = {"огн": "fire", "холод": "cold", "молни": "lightning", "хаос": "chaos"}
# (pattern, effect key, sign[, value when the pattern has no number]): sign -1 = the number is a
# penalty even if typed without '-'. First match per line wins, so order matters.
_TEXT_RULES: tuple[tuple, ...] = tuple((re.compile(r[0], re.I), *r[1:]) for r in (
    # rares with extra modifiers (before the generic "N additional modifiers")
    (r"rare\s+monsters?\s+(?:have|get|with)\s+" + _N + r"\s+(?:additional|extra)\s+(?:random\s+)?modifiers?",
     "rare_extra", 1),
    (r"rare\s+monsters?\s+(?:have|get|with)\s+an?\s+(?:additional|extra)\s+(?:random\s+)?modifier", "rare_extra", 1, 1),
    (r"редк\w*\s+монстр\w*\s+(?:\w+\s+){0,2}?" + _N + r"\s+доп(?:\.|олнительн\w*)?\s*мод", "rare_extra", 1),
    (r"редк\w*\s+монстр\w*\s+(?:\w+\s+){0,2}?(?:доп(?:\.|олнительн\w*)?|лишн\w*|ещ[её])\s*мод", "rare_extra", 1, 1),
    (_N + r"\s*%\s*(?:of\s+(?:their\s+)?damage\s+as\s+)?extra\s+(fire|cold|lightning|chaos)", "extra", 1),
    (_N + r"\s*%\s*(?:урона\s+)?(?:как\s+|в\s+виде\s+)?доп(?:\.|олнительн\w*)?\s*(?:урон\w*\s+)?"
          r"(огн|холод|молни|хаос)\w*", "extra_ru", 1),
    (r"penetrat\w*\s+" + _N + r"\s*%", "pen", 1),
    (r"пробива\w*\s+(?:\w+\s+){0,3}?" + _N + r"\s*%", "pen", 1),
    (_N + r"\s*%\s*пробити\w*", "pen", 1),
    (_N + r"\s*%\s*(?:to\s+)?(?:all\s+)?max(?:imum)?\.?\s+(?:player\s+)?res", "max_res", -1),
    (_N + r"\s*%\s*(?:к\s+)?(?:всем\s+)?макс(?:\.|имальн\w*)?\s*(?:сопр\w*|рез\w*)", "max_res", -1),
    (_N + r"\s*%\s*(?:less|reduced)\s+(?:\w+\s+){0,2}recovery", "recovery", -1),
    (r"recovery\s+rate[^%\d]*" + _N + r"\s*%", "recovery", -1),
    (_N + r"\s*%\s*(?:меньше|сниж\w*|уменьш\w*|медленн\w*)\s+(?:\w+\s+){0,2}восстановлени", "recovery", -1),
    (_N + r"\s*%\s*(?:less|reduced)\s+cooldown", "cooldown", -1),
    (_N + r"\s*%\s*(?:less|reduced)\s+flask\s+charges", "flask", -1),
    (_N + r"\s*%\s*(?:monster\s+)?(?:to\s+)?(?:all\s+)?elemental\s+resist", "mon_res", 1),
    (_N + r"\s*%\s*of\s+(?:their\s+)?maximum\s+life\s+as\s+extra\s+(?:maximum\s+)?energy\s+shield", "mon_es", 1),
    (_N + r"\s*%\s*(?:increased|more)\s+(?:attack|cast|movement|action)(?:\s*(?:,|and|or)\s*(?:attack|cast|movement))*"
          r"\s+speed", "mon_speed", 1),
    (r"monster\s+(?:movement\s+|attack\s+)?speed\s*\+?" + _N + r"\s*%", "mon_speed", 1),
    (_N + r"\s*%\s*(?:increased|more)\s+monster\s+(?:movement\s+|attack\s+)?speed", "mon_speed", 1),
    (_N + r"\s*%\s*(?:увелич\w*\s+|больше\s+|к\s+)?скорост\w*\s+(?:атак|сотвор|каст|передвиж|движ)", "mon_speed", 1),
    (_N + r"\s*%\s*increased\s+critical\s+(?:hit|strike)\s+chance", "crit_chance", 1),
    (_N + r"\s*%\s*critical\s+damage\s+bonus", "crit_bonus", 1),
    (_N + r"\s*%\s*reduced\s+extra\s+damage\s+from\s+critical", "crit_taken", 1),
    (_N + r"\s*%\s*increased\s+accuracy", "accuracy", 1),
    (r"break\s+armour\s+equal\s+to\s+" + _N + r"\s*%", "armour_break", 1),
    (_N + r"\s+additional\s+projectiles", "mon_projectiles", 1),
    (_N + r"\s*%\s*increased\s+stun\s+buildup", "stun", 1),
    (_N + r"\s*%\s*chance\s+to\s+poison", "poison", 1),
    (_N + r"\s*%\s*chance\s+to\s+(?:inflict\s+)?bleed", "bleed", 1),
    (_N + r"\s*%\s*increased\s+(?:stun|ailment)\s+threshold", "thresholds", 1),
    (_N + r"\s*%\s*less\s+effect\s+of\s+curses\s+on\s+monsters", "curse_on_mon", -1),
    (_N + r"\s*%\s*more\s+pack\s+size", "pack_more", 1),
    (_N + r"\s*%\s*increased\s+(?:monster\s+)?pack\s+size", "pack_inc", 1),
    (r"pack\s+size\s*:?\s*\+?" + _N + r"\s*%", "pack_inc", 1),
    (_N + r"\s*%\s*(?:увелич\w*\s+|больше\s+|к\s+)?размер\w*\s+(?:групп|пач|стай|пак)", "pack_inc", 1),
    (r"^magic\s+monsters\s*:\s*\+?" + _N + r"\s*%", "magic_inc", 1),
    (r"^rare\s+monsters\s*:\s*\+?" + _N + r"\s*%", "rare_inc", 1),
    (_N + r"\s*%\s*more\s+(?:number\s+of\s+)?magic\s+and\s+rare\s+monsters", "mr_more", 1),
    (_N + r"\s*%\s*increased\s+(?:number\s+of\s+)?magic\s+and\s+rare\s+monsters", "mr_inc", 1),
    (_N + r"\s*%\s*increased\s+monster\s+rarity", "mr_inc", 1),
    (_N + r"\s*%\s*increased\s+(?:number\s+of\s+)?magic\s+monsters", "magic_inc", 1),
    (_N + r"\s*%\s*increased\s+(?:number\s+of\s+)?rare\s+monsters", "rare_inc", 1),
    (_N + r"\s*%\s*more\s+(?:monster\s+)?effectiveness", "effect_more", 1),
    (_N + r"\s*%\s*increased\s+(?:monster\s+)?effectiveness", "effect_inc", 1),
    (r"monster\s+effectiveness\s*\+?" + _N + r"\s*%", "effect_inc", 1),
    (_N + r"\s+additional\s+(?:random\s+)?modifiers?", "extra_mods", 1),
    (_N + r"\s*%\s*(?:increased|more)\s+(?:monster\s+)?damage(?!\s+as)", "dmg_inc", 1),
    (r"monsters?\s+deal\s+" + _N + r"\s*%\s*(?:increased|more)\s+damage", "dmg_inc", 1),
    (r"monster\s+damage\s*\+?" + _N + r"\s*%", "dmg_inc", 1),
    (_N + r"\s*%\s*monster\s+damage", "dmg_inc", 1),
    (_N + r"\s*%\s*(?:больше\s+|увелич\w*\s+|к\s+)?урон\w*", "dmg_inc", 1),
    (_N + r"\s*%\s*monster\s+(?:maximum\s+)?life", "life_more", 1),
    (_N + r"\s*%\s*(?:more|increased)\s+(?:monster\s+)?(?:maximum\s+)?life", "life_more", 1),
    (r"monster\s+life\s*\+?" + _N + r"\s*%", "life_more", 1),
    (r"monsters?\s+have\s+" + _N + r"\s*%\s*(?:more|increased)\s+(?:maximum\s+)?life", "life_more", 1),
    (_N + r"\s*%\s*(?:больше\s+|более\s+|увелич\w*\s+|к\s+)?(?:максимальн\w*\s+)?(?:жизн\w*|здоровь\w*|хп|hp|life)",
     "life_more", 1),
))
_TEXT_FLAGS: tuple[tuple[re.Pattern, str], ...] = tuple((re.compile(p, re.I), f) for p, f in (
    (r"elemental\s+weakness|стихийн\w*\s+слабост", "curse:Elemental Weakness"),
    (r"enfeeble|ослаблени", "curse:Enfeeble"),
    (r"temporal\s+chains|(?:темпоральн|временн)\w*\s+цеп", "curse:Temporal Chains"),
    (r"(?:chilled|ice)\s+ground|(?:ледян|охлажд|замерз)\w*\s+земл", "ground:chilled"),
    (r"(?:ignited|burning)\s+ground|(?:горящ|подожж|воспламен|пылающ)\w*\s+земл", "ground:ignited"),
    (r"shocked\s+ground|(?:шокир|наэлектр|электриз)\w*\s+земл", "ground:shocked"),
    (r"monsters\s+are\s+armoured", "armoured"), (r"monsters\s+are\s+evasive", "evasive"),
))
_NEEDS_MONSTER = {"life_more", "dmg_inc", "crit_chance", "accuracy", "mon_speed"}

# A mod named without a number ("-max res", "extra cold", "+pack size"): its stat, read from the
# strongest game-data mod that has it (mid-roll), and labelled as assumed.
_SHORTHAND: tuple[tuple[re.Pattern, tuple[str, ...]], ...] = tuple((re.compile(p, re.I), s) for p, s in (
    (r"(?:^|\s)(?:-|−|minus\s+|less\s+|reduced\s+|lower\s+)\s*(?:to\s+)?(?:all\s+)?max(?:imum)?\.?\s*(?:player\s+)?res"
     r"|max(?:imum)?\.?\s*(?:player\s+)?res\w*\s*(?:down|reduc|penalt|minus)"
     r"|(?:-|−|минус\s*)\s*(?:к\s+)?макс\w*\.?\s*(?:сопр|рез)",
     ("map_additional_player_maximum_resistances_%",)),
    (r"extra\s+fire|доп(?:\.|олнительн\w*)?\s*(?:урон\w*\s+)?огн", ("map_monsters_%_all_damage_to_gain_as_fire",)),
    (r"extra\s+cold|доп(?:\.|олнительн\w*)?\s*(?:урон\w*\s+)?холод", ("map_monsters_%_all_damage_to_gain_as_cold",)),
    (r"extra\s+lightning|доп(?:\.|олнительн\w*)?\s*(?:урон\w*\s+)?молни",
     ("map_monsters_%_all_damage_to_gain_as_lightning",)),
    (r"extra\s+chaos|доп(?:\.|олнительн\w*)?\s*(?:урон\w*\s+)?хаос", ("map_monsters_%_all_damage_to_gain_as_chaos",)),
    (r"penetrat|\bpen\b|пробива|пробити", ("map_monsters_penetrate_elemental_resistances_%",)),
    (r"pack\s*size|размер\w*\s+(?:групп|пач|стай)|пак\s*сайз", ("map_pack_size_+%",)),
    (r"recovery|восстановлени", ("map_player_life_and_es_recovery_speed_+%_final",)),
    (r"monster\w*\s+(?:attack\s+|cast\s+|movement\s+)?speed|(?:fast|quick)\w*\s+monster|скорост\w*.*монстр"
     r"|монстр\w*.*скорост", ("map_monster_attack_cast_and_movement_speed_+%",)),
    (r"monster\w*\s+(?:maximum\s+)?life|life\s+(?:of\s+|for\s+)?monster|(?:жизн|здоров|хп)\w*.*монстр"
     r"|монстр\w*.*(?:жизн|здоров|хп)", ("map_monsters_life_+%",)),
    (r"monster\w*\s+(?:deal\s+)?(?:more\s+|increased\s+)?damage|урон\w*.*монстр|монстр\w*.*урон",
     ("map_monsters_damage_+%",)),
    (r"monster\w*\s+crit|крит\w*.*монстр|монстр\w*.*крит", ("map_monsters_critical_strike_chance_+%",)),
))


def _strongest(data: GameData, sid: str, kind: str) -> tuple[ModRow, float, float] | None:
    """The game-data mod with the largest mid-roll of `sid` (same domain as `kind` first)."""
    want = "tablet" if kind == "tablet" else "area"
    best = None
    for row in data.mods.values():
        for s, lo, hi in row.stats:
            if s != sid:
                continue
            key = (row.domain == want, abs(lo + hi))
            if best is None or key > best[0]:
                best = (key, row, lo, hi)
    return (best[1], best[2], best[3]) if best else None


def _shorthand(fx: Effects, line: str, data: GameData | None, kind: str) -> bool:
    if data is None or re.search(r"\d", line):
        return False
    for rx, sids in _SHORTHAND:
        if not rx.search(line):
            continue
        for sid in sids:
            got = _strongest(data, sid, kind)
            if got is None:
                continue
            row, lo, hi = got
            apply_stats(fx, [(sid, lo, hi)], row.id)
            v = (lo + hi) / 2
            fx.assumed.append(f"'{line[:40]}' read as {row.id} mid-roll {v:+g} (no number given)")
            return True
    return False


def apply_text(fx: Effects, text: str, data: GameData | None = None, kind: str = "map",
               unparsed: list[str] | None = None) -> bool:
    """A modifier typed by the player ('+40% monster life', 'Monsters deal 30% extra fire
    damage', '-10% max res', '+40% жизни монстрам'); a numberless one ('-max res') is read from
    game data when `data` is given. Every line is matched; lines not understood go to
    `unparsed` (when given). False when nothing was understood."""
    hit = False
    for line in re.split(r"[\n;]|,\s+(?=[+-]?\d)", text):
        line = _clean(line)
        if not line or _NOISE.match(line):
            continue
        low = line.lower()
        found = False
        for rx, key, sign, *const in _TEXT_RULES:
            m = rx.search(line)
            if not m:
                continue
            if key in _NEEDS_MONSTER and "monster" not in low and "монстр" not in low:
                continue
            num = next((g for g in m.groups() if g and re.fullmatch(r"[+-]?\d+(?:\.\d+)?", g)), None)
            v = float(num) if num is not None else float(const[0] if const else 0)
            if sign < 0:
                v = -abs(v)
            if key == "extra":
                key = f"extra_{m.group(2).lower()}"
            elif key == "extra_ru":
                key = f"extra_{_RU_EL[m.group(2).lower()]}"
            fx.add(key, v)
            found = True
            break
        for rx, flag in _TEXT_FLAGS:
            if rx.search(line):
                fx.flags.add(flag)
                found = True
        if not found:
            found = _shorthand(fx, line, data, kind)
        if not found and unparsed is not None:
            unparsed.append(line[:80])
        hit |= found
    return hit


# --- waystone tooltip (Ctrl+C text) --------------------------------------------------------------

_SEP = re.compile(r"^-{3,}$")
_NOISE = re.compile(r"^(?:item\s+class\s*:|rarity\s*:|requires\b|requirements\s*:|quality\s*:|stack\s+size\s*:|"
                    r"note\s*:|corrupted$|unidentified$|mirrored$|unmodifiable$|split$|can\s+be\s+used\s+in|"
                    r"waystones?\s+can\s+only|place\s+(?:it\s+)?(?:into|in)\b|right\s+click|-{3,}$|\{)", re.I)
_TIP_PROPS: tuple[tuple[re.Pattern, str], ...] = tuple((re.compile(p, re.I), k) for p, k in (
    (r"^(?:waystone|map)\s+tier\s*:\s*(\d+)", "tier"),
    (r"^waystone\s*\(\s*tier\s*(\d+)\s*\)$", "tier"),
    (r"^item\s+level\s*:\s*(\d+)", "item_level"),
    (r"^(?:monster|area)\s+level\s*:\s*(\d+)", "monster_level"),
    (r"^revives?\s+available\s*:\s*(\d+)", "revives"),
    (r"^monster\s+pack\s+size\s*:\s*\+?(-?\d+)\s*%", "pack_size"),
    (r"^magic\s+monsters\s*:\s*\+?(-?\d+)\s*%", "magic"),
    (r"^rare\s+monsters\s*:\s*\+?(-?\d+)\s*%", "rare"),
    (r"^item\s+quantity\s*:\s*\+?(-?\d+)\s*%", "quantity"),
    (r"^item\s+rarity\s*:\s*\+?(-?\d+)\s*%", "rarity"),
    (r"^waystone\s+drop\s+chance\s*:\s*\+?(-?\d+)\s*%", "waystone_drop"),
))
_SUFFIX = re.compile(r"\s*\((?:augmented|implicit|enchant|crafted|fractured|desecrated|rune|unmet)\)\s*$", re.I)


def _clean(line: str) -> str:
    return _SUFFIX.sub("", str(line).strip())


def read_tooltip(items: list[str]) -> tuple[list[str], dict]:
    """(modifier lines, tooltip header values) from map_mods that may hold a pasted waystone
    tooltip: the tier comes from 'Waystone (Tier N)' / 'Waystone Tier: N', the header numbers
    (revives, pack size, magic/rare monsters, quantity/rarity) are read, and header/separator/
    requirement lines and the item name are skipped. Plain mod lists come back unchanged."""
    lines = [_clean(x) for raw in items or [] for x in str(raw).splitlines()]
    lines = [x for x in lines if x]
    is_tip = any(_SEP.match(x) or x.lower().startswith("item class") or any(rx.match(x) for rx, _ in _TIP_PROPS)
                 for x in lines)
    if not is_tip:
        return [str(x) for x in items or [] if str(x).strip()], {}
    info: dict = {}
    mods: list[str] = []
    header = any(x.lower().startswith(("item class", "rarity")) for x in lines)
    in_header = header
    for x in lines:
        if _SEP.match(x):
            in_header = False
            continue
        prop = next(((k, int(m.group(1))) for rx, k in _TIP_PROPS if (m := rx.match(x))), None)
        if prop:
            info.setdefault(prop[0], prop[1])
            continue
        if in_header or _NOISE.match(x):
            continue                      # item class, rarity, the item's name, footer text
        mods.append(x)
    return mods, info


def tooltip_level(items: list[str]) -> bool:
    """True when map_mods hold a tooltip that gives the tier or the monster level."""
    info = read_tooltip(items)[1]
    return bool(info.get("tier") or info.get("monster_level"))


# --- resolving the request -----------------------------------------------------------------------

def _mod_by_id(data: GameData, mid: str) -> ModRow | None:
    m = data.mods.get(mid)
    if m:
        return m
    low = mid.lower()
    return next((r for k, r in data.mods.items() if k.lower() == low), None)


def _tablet_base(data: GameData, name: str) -> ModRow | None:
    """'Breach Tablet' / 'breach' tablet base -> its implicit (TowerAddBreachToMapsImplicit)."""
    key = re.sub(r"\s*(precursor\s+)?tablets?\s*$", "", name.strip(), flags=re.I).lower()
    key = {"temple": "incursion", "overseer": "mapbosses", "irradiated": "irradiated"}.get(key, key).replace(" ", "")
    return next((r for k, r in data.mods.items() if k.lower() == f"toweradd{key}tomapsimplicit"), None)


def _short(text: str, n: int = 60) -> str:
    t = " / ".join(x.strip() for x in text.splitlines() if x.strip() and "Waystones found" not in x
                   and "Rarity of Items" not in x)
    return t if len(t) <= n else t[:n - 1] + "…"


def resolve_mods(data: GameData, fx: Effects, items: list[str], kind: str) -> None:
    """Waystone mods / tablets as ids, tablet base names or text (several lines per item work;
    every line not understood is listed in fx.unparsed)."""
    for raw in items or []:
        s = str(raw).strip()
        if not s or _NOISE.match(s):
            continue
        row = _mod_by_id(data, s) or (_tablet_base(data, s) if kind == "tablet" else None)
        if row and apply_stats(fx, row.stats, row.id):
            ranged = any(lo != hi for _, lo, hi in row.stats)
            fx.lines.append(f"{row.id}: {_short(row.text)}" + (" (mid-roll)" if ranged else ""))
            continue
        if kind == "tablet" and (mech := _mechanic_key(s)):
            fx.mechanic(mech)
            fx.tablets[mech] = fx.tablets.get(mech, 0) + 1
            fx.lines.append(f"{s}: adds {MECHANICS[mech].name}")
            continue
        missed: list[str] = []
        if apply_text(fx, s, data, kind, missed):
            fx.lines.append(_short(s))
        fx.unparsed += missed


def _mechanic_key(s: str) -> str | None:
    low = re.sub(r"\s*(tablets?|juice|планшет\w*|скрижал\w*)\s*$", "", s.strip().lower())
    return next((k for k, rx in _MECH_WORDS if rx.match(low)), None)


def resolve_juice(fx: Effects, juice: list[str], catalog=None) -> list[dict]:
    """Mechanic names (EN/RU), atlas node names and farm strategy ids. Returns the strategy
    `juice` blocks named (their tablets/mods/tier are applied by the caller)."""
    blocks = []
    for raw in juice or []:
        s = str(raw).strip()
        low = s.lower()
        if not s:
            continue
        if (mech := _mechanic_key(s)):
            fx.mechanic(mech)
            continue
        if low in NODES:
            _apply_node(fx, low)
            continue
        e = catalog.find(low) if catalog is not None else None
        if e is not None and isinstance(e.get("juice"), dict):
            blocks.append({"id": e.id, "stage": e.stage, **e.get("juice")})
            continue
        fx.unparsed.append(f"juice {s[:60]}")
    return blocks


def _apply_node(fx: Effects, name: str) -> None:
    mech, kind, pct, kb, text = NODES[name]
    fx.mechanic(mech, 0)
    (fx.juice_density if kind == "density" else fx.juice_damage).append((pct, f"{text} ({kb})"))


def apply_block(data: GameData, fx: Effects, block: dict) -> None:
    """A strategy's curated `juice` block: mechanics, tablets, atlas nodes, waystone mods."""
    for m in block.get("mechanics") or []:
        if (k := _mechanic_key(str(m))):
            fx.mechanic(k)
    resolve_mods(data, fx, [str(t) for t in block.get("tablets") or []], "tablet")
    for n in block.get("nodes") or []:
        if str(n).lower() in NODES:
            _apply_node(fx, str(n).lower())
    resolve_mods(data, fx, [str(t) for t in block.get("map_mods") or []], "map")
    if block.get("area_level_plus"):
        fx.add("area_level", float(block["area_level_plus"]))


def finish_juice(fx: Effects) -> None:
    """Mechanic-level effects that depend on the whole request (Expedition tablet count)."""
    n = fx.tablets.get("expedition", 0)
    if n >= 2:
        pct = EXPEDITION_DENSITY[min(n, 4)]
        fx.juice_density.append((pct, f"{n} Expedition tablets: +{pct:g}% density ({MECHANICS['expedition'].kb})"))


# --- the build's clear profile -------------------------------------------------------------------

FALLBACK_CI_NOTE = ("clear_index computed here: the PoB bridge's formula shape (hits/s x (max(area, projectile "
                    "lanes x 6 m²) + sub-effect projectiles x 6 m² x their damage share)) but WITHOUT PoB's lane "
                    "damage weights (per-pierce/per-chain damage, support 'less damage'): cruder, an upper bound")


def clear_index(c: dict) -> float | None:
    """Fallback when the profile has no PoB clear_index: the same shape as bridge.lua clearIndex -
    hits/s x (max(pi r^2, projectiles x (1 + chains + min(pierce, 5)/2 + fork + split) x 6 m^2)
    + sub-effect coverage) - but with unweighted lanes (PoB's damage weights are only known to the
    bridge), so it is cruder and can only overstate; sub-effect projectiles (Ice Shot's shards)
    count at their `damage_share` when the profile gives one, else at full weight."""
    hits = c.get("hits_per_s")
    if not hits:
        return None
    r = c.get("radius_m") or c.get("radius_secondary_m")
    area = math.pi * r * r if r else 0.0
    p, chains = c.get("projectiles") or 0, c.get("chains") or 0
    proj = 0.0
    if p > 0 or chains > 0:
        proj = max(p, 1) * (1 + chains + min(c.get("pierce") or 0, PIERCE_CAP) / 2
                            + (c.get("fork") or 0) + (c.get("split") or 0)) * LANE_M2
    sec = 0.0
    parts = [x for x in c.get("secondary") or [] if isinstance(x, dict) and x.get("projectiles")]
    if parts:
        sec = sum(float(x["projectiles"]) * LANE_M2 * min(1.0, float(x.get("damage_share") or 1.0)) for x in parts)
    elif c.get("secondary_projectiles"):
        sec = float(c["secondary_projectiles"]) * LANE_M2
    if not area and not proj and not sec:
        return None
    return hits * (max(area, proj) + sec)


# --- simulation ----------------------------------------------------------------------------------

def _worst(*vs: str) -> str:
    return max(vs, key=VERDICTS.index)


def _step_down(v: str) -> str:
    """The verdict one step worse than `v` (coverage can pull kill power down at most this far)."""
    return VERDICTS[min(VERDICTS.index(v) + 1, VERDICTS.index("slow"))]


def _f(v: float | None) -> str:
    return st.fmt(v)


@dataclass
class Finding:
    level: str              # smooth | ok | slow | dangerous
    reason: str
    change: str | None = None
    weight: float = 0.0     # ordering among equal levels
    danger: bool = False    # listed under `danger`


def _density(fx: Effects) -> tuple[float, float, float]:
    """(pack density x, magic monsters x, rare monsters x): mod/tablet pack size and, for a
    pasted tooltip, its header totals (they already include the waystone's own mods)."""
    tip = fx.tip
    pack = fx.mult("pack_more") * (1 + fx.get("pack_inc") / 100) * (1 + tip.get("pack_size", 0) / 100)
    mr = fx.mult("mr_more") * (1 + fx.get("mr_inc") / 100)
    magic = mr * (1 + fx.get("magic_inc") / 100) * (1 + tip.get("magic", 0) / 100)
    rare = mr * (1 + fx.get("rare_inc") / 100) * (1 + tip.get("rare", 0) / 100)
    return pack, magic, rare


def simulate(data: GameData, area_level: int, fx: Effects, build: st.BuildStats,
             hardcore: bool = False, level_note: str = "") -> dict:
    lvl = data.level_stats(area_level)
    if not lvl:
        return {"error": f"no monster stats for area level {area_level}"}
    c = dict(build.get("clear") or {})
    if c.get("clear_index") is None and (ci := clear_index(c)) is not None:
        c["clear_index"] = round(ci, 1)
        c["notes"] = [*(c.get("notes") or []), FALLBACK_CI_NOTE]
        c["basis"] = (c.get("basis") or "stats") + "; clear_index: fallback formula (cruder)"
    findings: list[Finding] = []
    unknown: list[str] = []

    # monster life per rarity
    life_mult = fx.mult("life_more") * (1 + fx.get("mon_es") / 100)
    rows = []
    avg_hit, hps, dps = c.get("avg_hit"), c.get("hits_per_s"), c.get("dps") or build.get("dps")
    factors = {"white": 1.0, **{r: (data.rarity.get(r) or {}).get("life") for r in ("magic", "rare")}}
    for rarity, f in factors.items():
        if f is None:
            unknown.append(f"{rarity} life factor not in game data")
            continue
        life = lvl["life"] * f * life_mult
        row: dict = {"rarity": rarity, "life": _f(life)}
        if avg_hit:
            hits = max(1, math.ceil(life / avg_hit))
            row["hits"] = hits
            if hps and rarity != "rare":
                row["pack_s"] = round(hits / hps, 2)      # the whole pack inside one cast
        if rarity == "rare" and (dps or (avg_hit and hps)):
            row["ttk_s"] = round(life / dps if dps else row["hits"] / hps, 2)
        row["_life"] = life
        rows.append(row)
    by = {r["rarity"]: r for r in rows}
    pack_x, magic_x, rare_x = _density(fx)

    offence_known = bool(avg_hit or dps)
    if not offence_known:
        unknown.append("no clear profile (average hit / DPS): load a build or pass stats.clear")
    # kill power: whites (hits) and rares (time)
    kill: list[str] = []
    white = by.get("white", {})
    lvl_w = None
    if white.get("hits") is not None:
        h = white["hits"]
        lvl_w = "smooth" if h <= WHITE_HITS_SMOOTH else "ok" if h <= WHITE_HITS_OK else "slow"
        if lvl_w != "smooth":
            findings.append(Finding(lvl_w, f"whites take {h} hits (avg hit {_f(avg_hit)} vs ~{white['life']} life)",
                                    "more average hit" + (" or drop the more-monster-life mod"
                                                          if fx.mult("life_more") > 1 else ""), h))
    elif dps and white:
        t = white["_life"] / dps
        white["ttk_s"] = round(t, 2)
        lvl_w = "smooth" if t <= 0.5 else "ok" if t <= 1.5 else "slow"
        if lvl_w != "smooth":
            findings.append(Finding(lvl_w, f"whites ~{t:.1f} s each at {_f(dps)} DPS "
                                    "(no average hit: DoT/minion, AoE overlap not modelled)", "more DPS", t))
    if lvl_w:
        kill.append(lvl_w)
    rare = by.get("rare", {})
    lvl_r = None
    if rare.get("ttk_s") is not None:
        t = rare["ttk_s"]
        lvl_r = "smooth" if t <= RARE_TTK_SMOOTH else "ok" if t <= RARE_TTK_OK else "slow"
        kill.append(lvl_r)
        if lvl_r != "smooth":
            more = f"; +{(rare_x - 1) * 100:.0f}% rare monsters: x{rare_x:.2f} rare time per map" if rare_x > 1.005 else ""
            findings.append(Finding(lvl_r, f"rares ~{t:.1f} s each (guide band: under {RARE_TTK_SMOOTH:g} s){more}",
                                    "more single-target DPS before this tier", t * rare_x))
    kill_level = _worst("smooth", *kill) if kill else None

    # density and coverage (capped: at most one step below kill power)
    jd = sum(p for p, _ in fx.juice_density)
    density_all = pack_x * (1 + jd / 100)
    cov, lvl_c = None, None
    ci = c.get("clear_index")
    if ci and white.get("hits"):
        cov = ci / (white["hits"] * density_all)
        raw = "smooth" if cov >= COVERAGE_SMOOTH else "ok" if cov >= COVERAGE_OK else "slow"
        lvl_c = min(raw, _step_down(kill_level or "smooth"), key=VERDICTS.index)
        if lvl_c != "smooth":
            more = " for this juice" if jd else ""
            capped = f"; capped at '{lvl_c}': kill power is {kill_level}" if lvl_c != raw else ""
            findings.append(Finding(lvl_c, f"coverage {cov:.0f} m²/s per density unit (clear_index {ci:g}, "
                                    f"density x{density_all:.2f}){capped}", f"more area/projectiles{more}"
                                    + (" or less density juice" if jd else ""), 1 / max(cov, 1)))
    elif offence_known:
        # Without area/projectile numbers the clear cannot be called smooth.
        lvl_c = "ok"
        findings.append(Finding("ok", "coverage not judged: no radius/projectile data in the clear profile",
                                "load the build (build_load) for PoB's clear block, or pass stats.clear.radius_m", 0.1))
    ms = c.get("movement_speed_pct")
    if ms is not None and ms < LOW_MOVEMENT_PCT and offence_known:
        findings.append(Finding("ok", f"movement speed +{ms:.0f}%: walking between packs dominates",
                                "more movement speed", 0.5))

    danger = _dangers(fx, build, hardcore)
    safety_f, safety = _safety(fx, build, lvl, data, area_level, hardcore)
    findings += danger + safety_f + _slowers(fx, c)
    juice_lines, juice_f = _juice(fx, by, cov, lvl_w, lvl_r, lvl_c, safety["level"], hardcore)
    findings += juice_f

    for m in fx.mechanics:
        unknown.append(MECHANICS[m].unknown)
    if fx.get("effect_inc") or fx.mult("effect_more") > 1:
        unknown.append("'monster effectiveness' is not quantified in game data: not applied")
    if fx.get("extra_mods"):
        unknown.append(f"{fx.get('extra_mods'):g} extra random map mod(s): which ones is unknown")
    if fx.get("rare_extra") or fx.get("rare_mod_chance"):
        unknown.append("extra rare-monster modifiers are random: not modelled (rare life/ttk unchanged)")

    if not offence_known:
        verdict = "dangerous" if any(f.level == "dangerous" for f in findings) else "unknown"
    else:
        verdict = _worst("smooth", *(f.level for f in findings))
    findings.sort(key=lambda f: (-VERDICTS.index(f.level), -f.weight))
    top = [f for f in findings if f.level != "smooth"][:3]
    out: dict = {
        "verdict": verdict,
        "reasons": [f.reason for f in top] or (["whites one-shot, rares within the guide band, no conflicting mod"]
                                               if offence_known else []),
        "change": list(dict.fromkeys(f.change for f in top if f.change))[:3],
        "monsters": [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows],
    }
    parts = []
    if kill_level:
        parts.append(f"kill power {kill_level}")
    if lvl_c:
        parts.append(f"coverage {lvl_c}" + (f" ({cov:.0f} m²/s)" if cov is not None else ""))
    parts.append(f"safety {safety['level']}")
    out["verdict_basis"] = "; ".join(parts) + f". Bands: {VERDICT_BANDS}"
    one = [r["rarity"] for r in rows if r.get("hits") == 1 and r["rarity"] in ("white", "magic")]
    if avg_hit:
        out["one_shots"] = " and ".join(one) + " packs" if one else "no (whites need more than one hit)"
    out["density"] = {"x": round(density_all, 2)} | ({"juice_pct": round(jd)} if jd else {}) \
        | ({"coverage": round(cov)} if cov is not None else {}) \
        | ({"magic_x": round(magic_x, 2)} if abs(magic_x - 1) > 0.005 else {}) \
        | ({"rare_x": round(rare_x, 2)} if abs(rare_x - 1) > 0.005 else {})
    out["danger"] = [f.reason for f in findings if f.danger]
    out["safety"] = safety
    if juice_lines:
        out["juice"] = juice_lines
    out["build"] = {k: c[k] for k in ("skill", "avg_hit", "hits_per_s", "dps", "dps_basis", "radius_m", "projectiles",
                                      "secondary_projectiles", "chains", "pierce", "clear_index",
                                      "movement_speed_pct", "basis")
                    if c.get(k) not in (None, "")}
    for k in ("avg_hit", "dps"):
        if k in out["build"]:
            out["build"][k] = _f(out["build"][k])
    if "dps" in out["build"] and "dps_basis" not in out["build"]:
        out["build"]["dps_basis"] = (f"main skill DPS from the clear profile ({c.get('basis') or '?'})"
                                     if c.get("dps") else "build DPS (FullDPS or typed; no per-skill DPS known)")
    scaled = [n for n in c.get("notes") or [] if n.startswith("hit/DPS x")]
    if scaled and "basis" in out["build"]:
        out["build"]["basis"] += "; " + scaled[0]
    out["unknown"] = list(dict.fromkeys(unknown))
    out["confidence"] = _confidence(fx, offence_known)
    if fx.unparsed:
        # First in `unknown` (fit() trims from the end): never silently dropped.
        out["unknown"].insert(0, f"{len(fx.unparsed)} mod(s) not understood, the verdict ignores them: "
                                 + "; ".join(fx.unparsed[:3]))
    out["level"] = {"area_level": area_level, "how": level_note,
                    "monster_base": {"life": lvl["life"], "physical_damage": round(lvl.get("physical_damage") or 0)}}
    return out


def _confidence(fx: Effects, offence_known: bool) -> dict:
    why = []
    if fx.unparsed:
        why.append(f"{len(fx.unparsed)} mod(s) not understood")
    if not offence_known:
        why.append("no clear profile")
    if fx.assumed:
        why.append(f"{len(fx.assumed)} mod(s) without a number: game-data mid-roll assumed")
    hidden = [MECHANICS[m].name for m in fx.mechanics if MECHANICS[m].judge != "remnants"]
    if hidden:
        why.append(f"{'/'.join(hidden)} monster scaling not published")
    if "expedition" in fx.mechanics:
        why.append("Expedition remnant modifiers not modelled")
    level = "low" if fx.unparsed or not offence_known else "reduced" if why else "normal"
    return {"level": level, "why": why[:4]} if why else {"level": level}


def _res_view(build: st.BuildStats, el: str) -> float | None:
    return (build.get("res") or {}).get(el)


def _pool(build: st.BuildStats) -> str:
    life, es = build.get("life") or 0, build.get("es") or 0
    if not life and not es:
        return "pool unknown"
    kind = "ES-heavy" if es > life else "life-based" if es < life * 0.3 else "hybrid life/ES"
    return f"{kind} pool ({_f(es)} ES / {_f(life)} life)"


def _dangers(fx: Effects, build: st.BuildStats, hc: bool) -> list[Finding]:
    """Map mods that conflict with the build's defences (verdict 'dangerous' when severe)."""
    out: list[Finding] = []
    high = "dangerous"
    caution = "dangerous" if hc else "ok"     # a warning that keeps the verdict off "smooth"
    # Elemental: -max res lowers the cap the build sits at; penetration lowers it at hit time.
    max_mod, pen = fx.get("max_res"), fx.get("pen")
    extra = {el: fx.get(f"extra_{el}") for el in (*ELEMENTS, "chaos")}
    weak = "curse:Elemental Weakness" in fx.flags
    worst, effs = None, {}
    for el in ELEMENTS:
        r = _res_view(build, el)
        if r is None:
            continue
        cap = max(BASE_MAX_RES, r) + max_mod
        eff = min(r, cap) - pen
        effs[el] = eff
        taken = (100 - eff) / max(100 - r, 1)
        if worst is None or taken > worst[1]:
            worst = (el, taken, r, eff)
    if worst is None and (max_mod or pen):
        out.append(Finding("ok", "elemental res unknown: -max res / penetration not judged",
                           "load the build or pass res", 0.2, True))
    if worst and (max_mod or pen or any(extra[e] for e in ELEMENTS)):
        el, taken, r, eff = worst
        parts = [f"{max_mod:+.0f}% max res" if max_mod else "", f"{pen:g}% penetration" if pen else ""]
        why = " and ".join(p for p in parts if p) or "extra elemental damage"
        added = sum(extra[e] for e in ELEMENTS)
        others = [f"{e} {effs[e]:.0f}%" for e in ELEMENTS if e != el and e in effs]
        txt = (f"{el} res {r:.0f}% -> effective {eff:.0f}% ({why}): elemental hits x{taken:.2f}"
               + (f"; also {', '.join(others)}" if others and (max_mod or pen) else "")
               + (f"; monsters add {added:g}% extra elemental" if added else ""))
        fix = ("drop the -max res mod" if max_mod and (not pen or -max_mod >= pen) else
               "drop the penetration mod" if pen else "cap elemental res")
        thr = ELE_TAKEN_HIGH / (HC_MARGIN ** 0.5 if hc else 1)
        if taken >= thr or eff < 50:
            out.append(Finding(high, txt, fix, taken, True))
        elif taken >= ELE_TAKEN_CAUTION or eff < BASE_MAX_RES - 10:
            out.append(Finding(caution, txt, fix, taken, True))
    # Only the element the monsters add matters: extra fire does not hit through uncapped cold res.
    uncapped = [el for el in ELEMENTS if extra[el] and (_res_view(build, el) or BASE_MAX_RES) < BASE_MAX_RES]
    if uncapped:
        res_txt = ", ".join(f"{el} {_res_view(build, el):.0f}%" for el in uncapped)
        out.append(Finding(high if hc else caution,
                           f"uncapped {'/'.join(uncapped)} res while monsters add extra {'/'.join(uncapped)} damage "
                           f"({res_txt}; +{sum(extra[e] for e in uncapped):g}% of their damage)",
                           f"cap {'/'.join(uncapped)} res first", 2, True))
    if weak:
        out.append(Finding("ok", "players periodically cursed with Elemental Weakness (curse magnitude not modelled)",
                           "curse immunity/duration or drop that mod", 0.4, True))
    chaos = _res_view(build, "chaos")
    if extra["chaos"] and not build.get("chaos_immune") and (chaos is None or chaos < 0):
        lvl_c = high if hc and extra["chaos"] >= 15 else caution
        have = "unknown" if chaos is None else f"{chaos:.0f}%"
        out.append(Finding(lvl_c, f"monsters add {extra['chaos']:g}% extra chaos vs chaos res {have}",
                           "more chaos res or drop that mod", 1.5, True))
    if fx.get("crit_chance") > 100:
        out.append(Finding(caution, f"monsters +{fx.get('crit_chance'):.0f}% crit chance: "
                           "spiky hits beyond the reference", "drop the monster crit mod", 0.8, True))
    rec = fx.mult("recovery")
    if rec < 1:
        out.append(Finding(caution, f"{(1 - rec) * 100:.0f}% less life/ES recovery rate vs your {_pool(build)}: "
                                    "slows regen, leech and recovery over time (wiki Recovery); PoB's summary has "
                                    "no regen/leech/recharge rates, so the loss is not weighed",
                           "drop the reduced-recovery mod", 1.2, True))
    if fx.get("flask") < 0:
        out.append(Finding("ok", f"{-fx.get('flask'):.0f}% reduced flask charges: hurts flask-reliant recovery "
                                 "(the build's flask use is not known)", "drop the flask-charge mod", 0.5, True))
    return out


def _safety(fx: Effects, build: st.BuildStats, lvl: dict, data: GameData, area_level: int,
            hc: bool) -> tuple[list[Finding], dict]:
    """Survival checks that run on every map (stricter in hardcore): physical max hit vs a
    reference rare hit, weakest max-hit layer, res vs the cap, level gap, speed/crit/rare mods.
    Returns (findings for the verdict, {"level", "checks"}); 'risky' findings are dangers."""
    checks: list[tuple[str, str]] = []        # (status, short line)
    out: list[Finding] = []
    k = HC_MARGIN if hc else 1.0
    speed, inc, crit = fx.get("mon_speed"), fx.get("dmg_inc"), fx.get("crit_chance")
    # Physical: PoB max hit taken vs a reference rare hit at this level.
    base = (lvl.get("physical_damage") or 0) * ((data.rarity.get("rare") or {}).get("damage") or 1.0)
    ref = base * (1 + inc / 100)
    mhs = build.get("max_hit") or {}
    mh, basis = mhs.get("physical"), "PoB max physical hit"
    if mh is None and (build.get("life") or build.get("es")):
        mh, basis = float((build.get("life") or 0) + (build.get("es") or 0)), "life+ES (no armour known)"
    if mh and ref:
        ratio = mh / ref
        hi, ca = PHYS_HIT_HIGH * k, PHYS_HIT_CAUTION * k
        status = "risky" if ratio < hi else "caution" if ratio < ca else "ok"
        ele = {t: v for t, v in mhs.items() if t in ELEMENTS and v}
        best = max(ele.items(), key=lambda kv: kv[1]) if ele else None
        weak = basis.startswith("PoB") and best is not None and mh * WEAK_LAYER_RATIO <= best[1]
        pressure = speed > 0 or inc > 0 or crit > 0
        if weak and status == "ok":
            status = "caution" if hc or pressure else "info"
        if weak and hc and pressure and status == "caution":
            status = "risky"
        more = [f"monsters +{speed:g}% attack/cast speed: more hits per second" if speed else "",
                f"+{inc:g}% monster damage" if inc else ""]
        txt = (f"{basis} {_f(mh)} = {ratio:.1f}x a reference rare hit ~{_f(ref)} (level base x rarity"
               + (f" x{1 + inc / 100:.2f} monster damage" if inc else "")
               + f"; heuristic: slams hit several times it; risky <{hi:g}x, caution <{ca:g}x"
               + (" hardcore)" if hc else ")")
               + (f"; physical is your weakest layer ({_f(mh)} vs {best[0]} {_f(best[1])})" if weak else "")
               + "".join(f"; {m}" for m in more if m))
        checks.append((status, f"phys max hit {_f(mh)} = {ratio:.1f}x ref rare hit {_f(ref)}"
                               + (" (weakest layer)" if weak else "") + (f", monsters +{speed:g}% speed" if speed else "")))
        fix = ("drop the increased-monster-damage mod" if inc else
               "drop the monster speed mod or raise armour/life" if speed and weak else "more life/armour")
        if status in ("risky", "caution"):
            out.append(Finding("dangerous" if status == "risky" else "ok", txt, fix, 3 if status == "risky" else 1,
                               status == "risky"))
    elif speed:
        checks.append(("caution" if hc else "info", f"monsters +{speed:g}% attack/cast/movement speed (max hit unknown)"))
    # Resistances vs the cap (with or without elemental map mods).
    res_bits, worst = [], None
    for el in ELEMENTS:
        r = _res_view(build, el)
        if r is None:
            continue
        d = BASE_MAX_RES - r
        status = ("risky" if r < RES_RISKY else "caution" if d > RES_NEAR
                  else ("caution" if hc else "info") if d > 0 else "ok")
        if status != "ok":
            res_bits.append(f"{el} {r:.0f}% ({-d:+.0f})")
            taken = (100 - r) / (100 - BASE_MAX_RES)
            if worst is None or _RANK[status] > _RANK[worst[0]] or (status == worst[0] and taken > worst[2]):
                worst = (status, el, taken, r)
    if worst:
        status, el, taken, r = worst
        checks.append((status, "uncapped res: " + ", ".join(res_bits)))
        if status != "info":
            out.append(Finding("dangerous" if status == "risky" else "ok",
                               f"uncapped res {', '.join(res_bits)}: {el} hits x{taken:.2f} vs a capped build",
                               "cap elemental res (" + ", ".join(b.split(' (')[0].split()[0] for b in res_bits)
                               + ")", 2.5 if status == "risky" else 0.9, status == "risky"))
    elif any(_res_view(build, el) is not None for el in ELEMENTS):
        checks.append(("ok", "elemental res capped"))
    chaos = _res_view(build, "chaos")
    if chaos is not None and chaos < 0 and not build.get("chaos_immune"):
        checks.append(("info", f"chaos res {chaos:.0f}%"))
    # Character level vs area level.
    char = build.get("level")
    if char:
        gap = area_level - int(char)
        ca, hi = LEVEL_GAP[hc]
        status = "risky" if gap >= hi else "caution" if gap >= ca else "ok"
        if gap > 0:
            checks.append((status, f"character level {char} vs area level {area_level} ({gap} below)"))
        if status != "ok":
            out.append(Finding("dangerous" if status == "risky" else "ok",
                               f"character level {char} is {gap} below area level {area_level}: monsters out-level "
                               "your gems/gear and XP is penalised", "level up on lower tiers first",
                               2 if status == "risky" else 0.8, status == "risky"))
    if fx.mult("recovery") < 1:
        checks.append(("caution", f"{(1 - fx.mult('recovery')) * 100:.0f}% less recovery vs {_pool(build)}"))
    if crit > 0:
        checks.append(("caution" if crit > 100 or hc else "info", f"monsters +{crit:.0f}% crit chance"))
    rx = fx.get("rare_extra")
    if rx or fx.get("rare_mod_chance"):
        what = f"+{rx:g} extra modifier" if rx else f"+{fx.get('rare_mod_chance'):g}% chance of an extra modifier"
        status = "caution" if hc else "info"
        checks.append((status, f"rares {what} (random, not modelled)"))
        if hc:
            out.append(Finding("ok", f"rares get {what}: which one is random (not modelled); in hardcore "
                                     "treat rares as stronger than shown", None, 0.6))
    if "revives" in fx.tip and not hc:
        n = fx.tip["revives"]
        checks.append(("info", f"revives available: {n}" + (" (one death ends the map)" if n == 0 else "")))
    level = max((s for s, _ in checks), key=lambda s: _RANK[s], default="ok")
    lines = [line if s in ("ok", "info") else f"{s}: {line}" for s, line in
             sorted(checks, key=lambda x: -_RANK[x[0]])]
    return out, {"level": {"info": "ok"}.get(level, level), "checks": lines}


_RANK = {"ok": 0, "info": 1, "caution": 2, "risky": 3}


def _juice(fx: Effects, by: dict, cov: float | None, lvl_w: str | None, lvl_r: str | None,
           lvl_c: str | None, safety: str, hc: bool) -> tuple[list[str], list[Finding]]:
    """One line per league mechanic: what decides its reward (curated) and how this build does
    on that, plus a verdict finding for the timed ones (Breach, Delirium)."""
    lines, out = [], []
    white, rare = by.get("white", {}), by.get("rare", {})
    for key in fx.mechanics:
        m = MECHANICS[key]
        line = f"{m.name}: {m.decides}"
        level = None
        if m.judge == "rare_ttk" and rare.get("ttk_s") is not None:
            level = lvl_r or "smooth"
            if (white.get("hits") or 1) > WHITE_HITS_OK:
                level = _worst(level, "slow")
            line += f" -> rares ~{rare['ttk_s']:.1f} s, whites {white.get('hits', '?')} hit(s): {level}"
        elif m.judge == "pace" and (lvl_w or lvl_c):
            level = _worst("smooth", *(x for x in (lvl_w, lvl_c) if x),
                           {"caution": "ok", "risky": "dangerous"}.get(safety, "smooth"))
            line += (f" -> whites {white.get('hits', '?')} hit(s)"
                     + (f", coverage {cov:.0f} m²/s" if cov is not None else "") + f", safety {safety}: {level}")
        elif m.judge == "map" and key == "ritual" and hc:
            level = "ok"
            line += " -> hardcore: caution"
        lines.append(line)
        if level and level != "smooth":
            out.append(Finding(level, line, f"faster {'rare kills' if m.judge == 'rare_ttk' else 'clear'} "
                                            f"or lighter {m.name} juice", 5 if level == "slow" else 0.7))
    return lines, out


def _slowers(fx: Effects, clear: dict) -> list[Finding]:
    """Map mods that slow the clear without being a survival risk (magnitudes not modelled)."""
    out: list[Finding] = []
    cd = fx.mult("cooldown")
    if cd < 1 and clear.get("cooldown_s"):
        out.append(Finding("slow", f"main skill has a {clear['cooldown_s']:g} s cooldown; map: "
                                   f"{(1 - cd) * 100:.0f}% less cooldown recovery", "drop the cooldown mod", 1))
    if "curse:Temporal Chains" in fx.flags:
        out.append(Finding("ok", "players periodically cursed with Temporal Chains: slower actions (not modelled)",
                           "drop the Temporal Chains mod", 0.6))
    if "curse:Enfeeble" in fx.flags:
        out.append(Finding("ok", "players periodically cursed with Enfeeble (magnitude not modelled)", None, 0.3))
    if fx.get("mon_res"):
        out.append(Finding("ok", f"monsters +{fx.get('mon_res'):g}% elemental res: an elemental build without "
                                 f"penetration deals ~x{1 - fx.get('mon_res') / 100:.2f} "
                                 "(not applied: damage type unknown)",
                           "penetration/exposure or drop the monster-res mod", 0.7))
    return out


# --- the tool result -----------------------------------------------------------------------------

def realistic(build: st.BuildStats) -> st.BuildStats:
    """The build as verdicts judge it: an optimistic PoB config's DPS is replaced by
    dps_basis()'s realistic estimate, and the clear profile's hit/DPS scaled by the same ratio."""
    pob_dps = build.get("dps")
    out, _info = st.dps_basis(build)
    c = dict(out.get("clear") or {})
    real = out.get("dps")
    if c and pob_dps and real and abs(real - pob_dps) > 1e-6 * pob_dps:
        k = real / pob_dps
        for f in ("avg_hit", "dps"):
            if c.get(f):
                c[f] = c[f] * k
        c["notes"] = [*(c.get("notes") or []),
                      f"hit/DPS x{k:.2f} for PoB config defaults (PoB as configured: {_f(pob_dps)} DPS)"]
    if c:
        out = {**out, "clear": c}  # type: ignore[typeddict-item]
    return out


def run(data: GameData, build: st.BuildStats, *, tier: int | None = None, area_level: int | None = None,
        map_mods: list | None = None, tablets: list | None = None, juice: list | None = None,
        hardcore: bool = False, catalog=None) -> dict:
    """map_clear: resolve the level and modifiers, simulate, fit the output."""
    fx = Effects()
    mods, tip = read_tooltip([str(m) for m in map_mods or []])
    fx.tip = tip
    tab_lines, _tab_tip = read_tooltip([str(t) for t in tablets or []])
    blocks = resolve_juice(fx, list(juice or []), catalog)
    for b in blocks:
        apply_block(data, fx, b)
        if tier is None and area_level is None and not tip:
            tier = b.get("waystone_tier") or STAGE_TIER.get(b.get("stage") or "") or None
    resolve_mods(data, fx, mods, "map")
    resolve_mods(data, fx, tab_lines, "tablet")
    finish_juice(fx)
    if area_level is None and tier is None:
        if tip.get("monster_level"):
            area_level = tip["monster_level"]
        elif tip.get("tier"):
            tier = tip["tier"]
    if area_level is not None:
        level = int(area_level)
        how = "monster level from the tooltip" if tip.get("monster_level") == area_level else "area_level given"
    elif tier is not None:
        al = data.area_level(int(tier))
        if not al:
            return {"error": f"unknown waystone tier {tier}: use 1-{max(data.waystones or {16: 0})} or area_level"}
        level, how = al
        if tip.get("tier") == tier:
            how = f"tier {tier} from the waystone tooltip; " + how
    else:
        return {"error": "give tier (waystone tier, e.g. 15) or area_level (e.g. 79)"}
    if fx.get("area_level"):
        level += int(fx.get("area_level"))
        how += f"; +{fx.get('area_level'):g} (Irradiated tablet / Grand Expedition, curated)"
    res = simulate(data, level, fx, build, hardcore, how)
    if "error" in res:
        return res
    out = {"verdict": res.pop("verdict"), "estimate": True, **res}
    out["map"] = {"mods": fx.lines[:8]} | ({"unparsed": fx.unparsed[:4]} if fx.unparsed else {}) \
        | ({"assumed": fx.assumed[:3]} if fx.assumed else {})         | ({"juice": [MECHANICS[m].name for m in fx.mechanics]} if fx.mechanics else {}) \
        | ({"juice_density": [w for _, w in fx.juice_density][:3]} if fx.juice_density else {}) \
        | ({"juice_damage": [w for _, w in fx.juice_damage][:2]} if fx.juice_damage else {})
    if tip:
        rewards = {k: tip[k] for k in ("quantity", "rarity", "waystone_drop") if k in tip}
        out["map"]["tooltip"] = {k: tip[k] for k in ("tier", "monster_level", "item_level", "revives",
                                                     "pack_size", "magic", "rare") if k in tip} \
            | ({"rewards_pct": rewards} if rewards else {})
    if fx.juice_damage:
        out["unknown"].append("juice damage (e.g. Frantic Invasion) is listed, not added to the reference hit")
    if blocks:
        out["map"]["strategies"] = [b["id"] for b in blocks]
    facts = [f for m in fx.mechanics for f in MECHANICS[m].facts]
    if facts:
        out["map"]["juice_facts"] = facts[:3]
    if hardcore:
        out["hardcore"] = (f"margins x{HC_MARGIN:g} (phys hit, level gap; res within {RES_NEAR:g} of cap counts); "
                           "map-mod cautions count as dangerous")
    out["basis"] = (f"monster numbers: {data.source} ({data.version}); variety life multipliers not modelled (x1); "
                    f"hit/coverage bands: {HEURISTIC}; rare band: {RARE_TTK_SOURCE}")
    out["patch"] = data.version
    return fit(out)


_FIT_DROP = (("map", "juice_facts"), ("level", "monster_base"), ("map", "juice_damage"), (None, "basis"),
             ("map", "mods"), ("map", "assumed"))


def fit(out: dict, budget: int = OUTPUT_BUDGET) -> dict:
    """Keep the result under `budget` characters: secondary fields go first, then list tails.
    The unparsed-mods line (first in `unknown`), the confidence and the worst safety checks stay."""
    def size() -> int:
        return len(json.dumps(out, ensure_ascii=False, default=str))
    for parent, key in _FIT_DROP:
        if size() <= budget:
            return out
        holder = out.get(parent) if parent else out
        if isinstance(holder, dict):
            holder.pop(key, None)
    if size() > budget and isinstance(out.get("verdict_basis"), str):
        out["verdict_basis"] = out["verdict_basis"].split(". Bands:")[0]
    for key in ("unknown", "danger", "reasons"):
        while size() > budget and len(out.get(key) or []) > 1:
            out[key].pop()
    checks = (out.get("safety") or {}).get("checks") or []
    while size() > budget and len(checks) > 2:
        checks.pop()
    return out


# --- farm_advice integration ---------------------------------------------------------------------

STAGE_TIER = {"early_endgame": 1, "mid_endgame": 11, "late_endgame": 16, "pinnacle": 16}


def player_tier(atlas_progress: str | None) -> int | None:
    """The waystone tier the player said ('T12', 'T8-T12' -> 12, 'тир 15'): the highest named."""
    if not atlas_progress:
        return None
    from poe2mcp.advisor.score import _TIER_RES
    tiers = [int(m.group(1)) for rx in _TIER_RES for m in rx.finditer(str(atlas_progress).lower())]
    tiers = [t for t in tiers if 1 <= t <= 16]
    return max(tiers) if tiers else None


def has_profile(build: st.BuildStats) -> bool:
    """A clear profile beyond a bare DPS number (average hit or area/projectile coverage):
    farm_advice only annotates strategies then; map_clear works with whatever is known."""
    c = build.get("clear") or {}
    area = c.get("radius_m") or c.get("projectiles")
    return bool(c.get("avg_hit") or c.get("clear_index") or (c.get("hits_per_s") and area))


def strategy_clear(data: GameData, entry, build: st.BuildStats, hardcore: bool = False,
                   tier: int | None = None) -> str | None:
    """One line for a farm strategy: verdict + the deciding reason, on its curated juice block at
    the player's tier when known (else the block's tier, else the stage's first tier)."""
    if entry.playstyle == "bossing":
        return None
    block = entry.get("juice") if isinstance(entry.get("juice"), dict) else {}
    yours = tier is not None
    tier = tier or block.get("waystone_tier") or STAGE_TIER.get(entry.stage or "")
    if not tier:
        return None
    fx = Effects()
    apply_block(data, fx, block)
    finish_juice(fx)
    al = data.area_level(int(tier))
    if not al:
        return None
    level = al[0] + int(fx.get("area_level"))
    res = simulate(data, level, fx, build, hardcore, al[1])
    if "error" in res:
        return None
    rows = {r["rarity"]: r for r in res["monsters"]}
    bits = []
    if rows.get("white", {}).get("hits"):
        bits.append(f"whites {rows['white']['hits']} hit{'s' if rows['white']['hits'] > 1 else ''}")
    if rows.get("rare", {}).get("ttk_s") is not None:
        bits.append(f"rares ~{rows['rare']['ttk_s']:.1f} s")
    why = res["reasons"][0] if res["verdict"] not in ("smooth", "unknown") and res["reasons"] else ""
    where = f"at your T{tier}" if yours else f"at T{tier}"
    line = f"{res['verdict']} {where}" + (f" ({', '.join(bits)})" if bits else "") + (f": {why}" if why else "")
    return _cut(line + " [estimate, map_clear for detail]", 170)


def _cut(s: str, n: int) -> str:
    return s if len(s) <= n else s[:n - 1] + "…"


def annotate(out: dict, catalog, build: st.BuildStats, data: GameData, hardcore: bool = False,
             atlas_progress: str | None = None) -> None:
    """Adds a short `clear` verdict to each strategy farm_advice shows (when the build's clear
    profile is known), at the player's waystone tier when atlas_progress names one."""
    if not has_profile(build):
        return
    tier = player_tier(atlas_progress or build.get("atlas_progress"))
    for key in ("farm_now", "almost_ready", "next_tier"):
        for item in out.get(key) or []:
            e = catalog.find(item.get("id", ""))
            if e is None:
                continue
            line = strategy_clear(data, e, build, hardcore, tier)
            if line:
                item["clear"] = line
