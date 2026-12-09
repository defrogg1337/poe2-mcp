-- poe2mcp bridge: runs unmodified Path of Building (PoE2) headless inside lupa's LuaJIT.
--
-- Executed once per worker with cwd = <pob>/src and one argument, `host`, a table of Python
-- callbacks: inflate(bytes) / deflate(bytes) (zlib, since PoB's SimpleGraphic C runtime is not
-- available) and log(line). Returns `dispatch(json) -> json`.
--
-- Upstream reuse: the graphics/runtime stubs are taken verbatim from src/HeadlessWrapper.lua
-- (everything before its `dofile("Launch.lua")`), then we override what the stubs leave empty.
-- We do not run the rest of the wrapper because on a startup error it blocks on io.read() and it
-- writes to stdout, which in an MCP server is the protocol channel.
local host = ...

local t_insert, t_sort, t_concat = table.insert, table.sort, table.concat
local s_format = string.format

---------------------------------------------------------------------------------------------
-- Logging (never stdout)
---------------------------------------------------------------------------------------------
local LOG, LOG_MAX = { }, 200
local function logLine(line)
	t_insert(LOG, line)
	if #LOG > LOG_MAX then table.remove(LOG, 1) end
end
function print(...)
	local parts = { }
	for i = 1, select("#", ...) do parts[i] = tostring((select(i, ...))) end
	logLine(t_concat(parts, "\t"))
end

---------------------------------------------------------------------------------------------
-- lua-utf8 shim. PoB only uses reverse/gsub/find/sub/match/next on number formatting and edit
-- boxes; patterns there are ASCII, so byte-level string functions are exact for them, while
-- reverse/sub/len/next are implemented codepoint-aware.
---------------------------------------------------------------------------------------------
local utf8shim = { }
do
	local charpattern = "[%z\1-\127\194-\244][\128-\191]*"
	utf8shim.charpattern = charpattern
	local function chars(s)
		local out = { }
		for ch in s:gmatch(charpattern) do out[#out + 1] = ch end
		return out
	end
	function utf8shim.len(s) return #chars(s) end
	function utf8shim.reverse(s)
		local c = chars(s)
		local out = { }
		for i = #c, 1, -1 do out[#out + 1] = c[i] end
		return t_concat(out)
	end
	function utf8shim.sub(s, i, j)
		local c = chars(s)
		local n = #c
		i = i or 1
		j = j or -1
		if i < 0 then i = n + i + 1 end
		if j < 0 then j = n + j + 1 end
		if i < 1 then i = 1 end
		if j > n then j = n end
		if i > j then return "" end
		return t_concat(c, "", i, j)
	end
	-- Byte offset of the next (dir=1) / previous (dir=-1) codepoint start after/before byte i.
	function utf8shim.next(s, i, dir)
		dir = dir or 1
		i = i or 0
		local n = #s
		repeat
			i = i + dir
		until i < 1 or i > n or not s:sub(i, i):match("[\128-\191]")
		if i < 1 or i > n then return nil end
		return i
	end
	function utf8shim.char(...)
		local out = { }
		for i = 1, select("#", ...) do
			local cp = select(i, ...)
			if cp < 0x80 then out[#out + 1] = string.char(cp)
			elseif cp < 0x800 then out[#out + 1] = string.char(0xC0 + math.floor(cp / 0x40), 0x80 + cp % 0x40)
			elseif cp < 0x10000 then out[#out + 1] = string.char(0xE0 + math.floor(cp / 0x1000), 0x80 + math.floor(cp / 0x40) % 0x40, 0x80 + cp % 0x40)
			else out[#out + 1] = string.char(0xF0 + math.floor(cp / 0x40000), 0x80 + math.floor(cp / 0x1000) % 0x40, 0x80 + math.floor(cp / 0x40) % 0x40, 0x80 + cp % 0x40) end
		end
		return t_concat(out)
	end
	utf8shim.find = string.find
	utf8shim.match = string.match
	utf8shim.gmatch = string.gmatch
	utf8shim.gsub = string.gsub
	utf8shim.lower = string.lower
	utf8shim.upper = string.upper
	utf8shim.format = string.format
	utf8shim.byte = string.byte
end

---------------------------------------------------------------------------------------------
-- Bootstrap PoB
---------------------------------------------------------------------------------------------
arg = { }
package.path = "../runtime/lua/?.lua;../runtime/lua/?/init.lua;" .. package.path
package.preload["lua-utf8"] = function() return utf8shim end

do
	local f = assert(io.open("HeadlessWrapper.lua", "rb"))
	local src = f:read("*a")
	f:close()
	local cut = src:find('dofile("Launch.lua")', 1, true)
	assert(cut, "HeadlessWrapper.lua layout changed: no dofile(\"Launch.lua\")")
	-- loadstring() does not skip a leading '#' line the way loadfile() does
	local head = src:sub(1, cut - 1):gsub("^#[^\n]*", "")
	assert(loadstring(head, "=HeadlessWrapper.lua"))()
end

-- Overrides of stubs HeadlessWrapper leaves empty
function Inflate(data) return host.inflate(data) end
function Deflate(data) return host.deflate(data) end
function GetScriptPath() return "." end   -- user path becomes ./ (src); nothing is written there

dofile("Launch.lua")
mainObject = launch                       -- name used by HeadlessWrapper helpers
launch.continuousIntegrationMode = false
runCallback("OnInit")
runCallback("OnFrame")
if launch.promptMsg then
	error("PoB startup failed: " .. StripEscapes(launch.promptMsg))
end

local json = require("dkjson")
local configOptions = LoadModule("Modules/ConfigOptions")
local configByVar = { }
for _, varData in ipairs(configOptions) do
	if varData.var then configByVar[varData.var] = varData end
end

---------------------------------------------------------------------------------------------
-- Helpers
---------------------------------------------------------------------------------------------
local function B()
	return launch.main.modes["BUILD"]
end

local Fatal = { }   -- marker metatable: worker state is suspect, host must restart it
local function fatal(msg) error(setmetatable({ msg = msg }, Fatal), 0) end
local function fail(msg) error({ msg = msg }, 0) end

local function frame()
	runCallback("OnFrame")
	launch.main.popups = { }
	if launch.promptMsg then
		local m = StripEscapes(launch.promptMsg)
		launch.promptMsg = nil
		fatal(m)
	end
end

-- Set only by a successful load_xml / load_json. A fresh worker is not empty: Main:Init opens
-- PoB's default "Unnamed build", which must never be computed, mutated or exported as the user's.
local hostLoaded = false

local function requireBuild()
	local build = B()
	if not hostLoaded or launch.main.mode ~= "BUILD" or not build.calcsTab or not build.calcsTab.mainOutput then
		fail("no build loaded in worker")
	end
	return build
end

local function rebuild(build)
	build.buildFlag = true
	frame()
end

-- dkjson encodes empty tables as [] unless marked as objects
local OBJ = { __jsontype = "object" }
local function obj(t) return setmetatable(t, OBJ) end

local function finite(v)
	if type(v) == "number" and v == v and v ~= math.huge and v ~= -math.huge then return v end
	return nil
end

local function _round(v)
	if type(v) ~= "number" then return v end
	if math.abs(v) >= 100 then return math.floor(v + 0.5) end
	return math.floor(v * 100 + 0.5) / 100
end

local function clean(s)
	if type(s) ~= "string" then return s end
	return (StripEscapes(s):gsub("%^x%x%x%x%x%x%x", ""))
end

-- Whitelisted output stats (names are PoB output keys; see Modules/BuildDisplayStats.lua)
local STATS = {
	"FullDPS", "FullDotDPS", "CombinedDPS", "TotalDPS", "TotalDot", "TotalDotDPS", "AverageHit", "AverageDamage",
	"Speed", "HitChance", "CritChance", "CritMultiplier",
	"Life", "LifeUnreserved", "LifeRecoverable", "EnergyShield", "EnergyShieldRecoveryCap", "Mana", "ManaUnreserved",
	"Spirit", "SpiritUnreserved",
	"TotalEHP", "PhysicalMaximumHitTaken", "FireMaximumHitTaken", "ColdMaximumHitTaken",
	"LightningMaximumHitTaken", "ChaosMaximumHitTaken",
	"FireResist", "FireResistOverCap", "MissingFireResist", "ColdResist", "ColdResistOverCap", "MissingColdResist",
	"LightningResist", "LightningResistOverCap", "MissingLightningResist",
	"ChaosResist", "ChaosResistOverCap", "MissingChaosResist",
	"Armour", "PhysicalDamageReduction", "Evasion", "EvadeChance", "DeflectionRating", "DeflectChance",
	"EffectiveBlockChance", "BlockChance", "EffectiveSpellBlockChance",
	"LifeRegenRecovery", "ManaRegenRecovery", "EnergyShieldRegenRecovery",
	"EffectiveMovementSpeedMod",
	"Str", "Dex", "Int", "ReqStr", "ReqDex", "ReqInt",
}

-- Clear-speed outputs of the main skill (Modules/CalcOffence.lua). Radii are PoB distance units:
-- CalcOffence sets AreaOfEffectRadiusMetres = AreaOfEffectRadius / 10 and CalcSections shows that
-- as "{...Metres}m", so 10 units = 1 metre. ProjectileCount/ForkCountMax/SplitCount/PierceCount
-- exist only for projectile skills, ChainMax for chaining ones (PierceCount 100 = all targets).
local CLEAR_STATS = { "AreaOfEffectRadius", "AreaOfEffectRadiusSecondary", "AreaOfEffectRadiusTertiary",
	"AreaOfEffectMod", "ProjectileCount", "ChainMax", "PierceCount", "ForkCountMax", "SplitCount",
	"HitSpeed", "Duration", "Cooldown" }
for _, k in ipairs(CLEAR_STATS) do t_insert(STATS, k) end

-- ClearIndex: an estimate of ground covered per second (m^2/s), the same formula as
-- engine.clear_index in Python (keep both in step):
--   hits_per_s x (coverage(main stat set) + sum over sub-effect stat sets of coverage x damage weight)
--   coverage = max(area, projectile coverage); area = pi x r^2 (r = primary radius in metres, else
--     the secondary one)
--   projectile coverage = projectiles x (1 + chain lanes + pierce lanes / 2 + fork + split)
--     x support damage x 6 m^2 (a 1 m wide, 6 m long lane per projectile segment; a chaining
--     non-projectile skill counts 1 projectile)
--   Lanes are weighted by the damage they still carry, from PoB's own mods of the skill:
--     chain lanes  = sum over chains k = 1..ChainMax of the hit's damage after k chains / before
--     pierce lanes = sum over pierces k = 1..min(PierceCount, 5) of the same for k enemies pierced
--       (PoB's PerStat/StatThreshold mods on Chain, ChainRemaining, PiercedCount: Pierce III's
--       "20% less damage per enemy pierced" gives 0.8, 0.6, 0.4, 0.2, 0)
--     support damage = product of the "more/less Damage" mods from the sources that add
--       projectiles, chains, pierce, fork or split (Chain II x0.5, Multishot II x0.75), at most 1
--     each weight is clamped to 0..1: a lane never counts more than once.
--   Sub-effect stat sets: the main skill's other stat sets that PoB marks as part of the same use
--     (display_statset_hide_usage_stats, e.g. Ice Shot's Shards; variants such as "Vs Frozen" or
--     "Cold-Infused" are not sub-effects), computed with that stat set selected; damage weight =
--     its average hit / the main set's, at most 1. One volley per main hit is assumed.
--   hits_per_s = HitSpeed when PoB has it, else Speed. 0 when PoB has neither area nor projectile data.
local CLEAR_LANE_M2 = 6
local CLEAR_PIERCE_CAP = 5
local CLEAR_CHAIN_CAP = 20     -- loop bound for the per-chain weights only
-- Mods that add projectile segments: their sources' damage penalties weight the lanes.
local CLEAR_COUNT_MODS = { "ProjectileCount", "TwoAdditionalProjectilesChance", "SurpassingProjectileChance",
	"ChainCountMax", "ChainChance", "PierceCount", "PierceChance", "ForkCountMax", "SplitCount" }
local CLEAR_COUNT_FLAGS = { "PierceAllTargets", "ForkOnce", "ForkTwice" }
-- Stat-set labels of skill variants (another way to use the skill), never sub-effects.
local CLEAR_VARIANT_LABELS = { "^Vs ", "Infused", "Charged", "Empowered", "Enraged", "Perfect", "Strikes?$",
	"Dash$", "Improved" }

-- Env of a calc output. PoB's misc calculator returns only the output table, while the clear
-- numbers need the main skill (its mods and stat sets), so calcs.perform is wrapped to remember
-- the env of the last few outputs (strong refs in a small ring: LuaJIT's weak keys are not
-- ephemerons, and env.player.output points back at the key).
local ENV_RING = 64
local envRing, envRingPos = { }, 0
local function hookCalcs(calcs)
	if type(calcs) ~= "table" or type(calcs.perform) ~= "function" or calcs.bridgePerform then return end
	local perform = calcs.perform
	calcs.bridgePerform = perform
	local function remember(env, ...)
		if type(env) == "table" and env.player and env.player.output then
			envRingPos = envRingPos % ENV_RING + 1
			envRing[envRingPos] = { output = env.player.output, env = env }
		end
		return ...
	end
	calcs.perform = function(env, ...) return remember(env, perform(env, ...)) end
end
do
	-- every CalcsTab loads its own Modules/Calcs (LoadModule does not cache)
	local loadModule = LoadModule
	local function loaded(name, ...)
		if name == "Modules/Calcs" then hookCalcs((...)) end
		return ...
	end
	LoadModule = function(name, ...) return loaded(name, loadModule(name, ...)) end
end
local function envOf(output)
	for _, e in pairs(envRing) do
		if e.output == output then return e.env end
	end
	-- outputs computed before the hook: the build's main env has the same main skill
	local tab = B() and B().calcsTab
	return tab and tab.mainEnv or nil
end

local function hitCfg(skill)
	local cfg = copyTable(skill.weapon1Cfg or skill.skillCfg or { }, true)
	cfg.flags = (OR64 or bit.bor)(cfg.flags or 0, ModFlag.Hit)
	return cfg
end

-- Damage carried after k chains/pierces relative to k = 0, summed over k = 1..n (the last one
-- by its fraction): PoB's damage mods of the skill evaluated with the target-count stats set.
local function targetLanes(skill, n, cap, names, statsAt)
	n = math.min(n or 0, cap)
	if n <= 0 then return 0 end
	local ml = skill.skillModList
	local out = ml and ml.actor and ml.actor.output
	if not out then return n end
	local cfg = hitCfg(skill)
	local saved = { }
	for i, name in ipairs(names) do saved[i] = out[name] end
	local function damageAt(k)
		for name, v in pairs(statsAt(k)) do out[name] = v end
		return (1 + ml:Sum("INC", cfg, "Damage") / 100) * ml:More(cfg, "Damage")
	end
	local ok, total = pcall(function()
		local base, sum = damageAt(0), 0
		for k = 1, math.ceil(n - 1e-9) do
			local w = base > 0 and math.max(0, math.min(1, damageAt(k) / base)) or 1
			sum = sum + w * math.min(1, n - (k - 1))
		end
		return sum
	end)
	for i, name in ipairs(names) do out[name] = saved[i] end
	return ok and finite(total) or n
end

-- "More/less Damage" of the sources (supports, items, nodes) that add projectile segments,
-- the skill's own stat set excluded; at most 1.
local function supportLaneMult(skill)
	local ml = skill.skillModList
	if not ml then return 1 end
	local cfg = hitCfg(skill)
	local own = "Skill:" .. tostring(skill.activeEffect and skill.activeEffect.grantedEffect and skill.activeEffect.grantedEffect.id)
	local sources = { }
	for _, e in ipairs(ml:Tabulate("BASE", cfg, unpack(CLEAR_COUNT_MODS))) do sources[e.mod.source or "?"] = true end
	for _, e in ipairs(ml:Tabulate("FLAG", cfg, unpack(CLEAR_COUNT_FLAGS))) do sources[e.mod.source or "?"] = true end
	sources[own] = nil
	local m = 1
	for _, e in ipairs(ml:Tabulate("MORE", cfg, "Damage")) do
		if e.mod.source and sources[e.mod.source] and type(e.value) == "number" then m = m * (1 + e.value / 100) end
	end
	return math.max(0, math.min(1, finite(m) or 1))
end

-- Coverage (m^2 per hit) of one calc output's main stat set, with its lane weights.
local function setProfile(o)
	local env = envOf(o)
	local skill = env and env.player and env.player.mainSkill
	local r = finite(o.AreaOfEffectRadius) or finite(o.AreaOfEffectRadiusSecondary)
	local p, chains = finite(o.ProjectileCount), finite(o.ChainMax) or 0
	local pierce = math.min(finite(o.PierceCount) or 0, CLEAR_PIERCE_CAP)
	local prof = { area = r and math.pi * (r / 10) ^ 2 or 0, lanes = 0, laneMult = 1, chainLanes = chains,
		pierceLanes = pierce, hit = finite(o.AverageHit) or finite(o.AverageDamage) or 0 }
	if (p and p > 0) or chains > 0 then
		if skill then
			local ok, m = pcall(supportLaneMult, skill)
			prof.laneMult = ok and m or 1
			prof.chainLanes = targetLanes(skill, chains, CLEAR_CHAIN_CAP, { "Chain", "ChainRemaining" },
				function(k) return { Chain = k, ChainRemaining = math.max(0, chains - k) } end)
			prof.pierceLanes = targetLanes(skill, pierce, CLEAR_PIERCE_CAP, { "PiercedCount" },
				function(k) return { PiercedCount = k } end)
		end
		p = (p and p > 0) and p or 1
		prof.lanes = p * (1 + prof.chainLanes + prof.pierceLanes / 2 + (finite(o.ForkCountMax) or 0)
			+ (finite(o.SplitCount) or 0)) * prof.laneMult
	end
	prof.coverage = math.max(prof.area, prof.lanes * CLEAR_LANE_M2)
	return prof, skill, env
end

-- Stat sets of the main skill that are sub-effects of the same use (see ClearIndex above); only
-- while the first stat set is the selected one.
local function subEffectSets(skill)
	local ae = skill and skill.activeEffect
	local ge = ae and ae.grantedEffect
	if not ge or not ge.statSets or #ge.statSets < 2 or not ae.srcInstance then return { } end
	if ((ae.statSet and ae.statSet.index) or 1) ~= 1 then return { } end
	local list = { }
	for i = 2, #ge.statSets do
		local set = ge.statSets[i]
		local sub = false
		for _, s in ipairs(set.stats or { }) do
			if s == "display_statset_hide_usage_stats" then sub = true end
		end
		for _, pat in ipairs(CLEAR_VARIANT_LABELS) do
			if (set.label or ""):find(pat) then sub = false end
		end
		if sub then t_insert(list, i) end
	end
	return list
end

-- Run fn with stat set `idx` of the skill's gem selected (as PoB's sidebar stat-set dropdown).
local function withStatSet(skill, idx, fn)
	local src, id = skill.activeEffect.srcInstance, skill.activeEffect.grantedEffect.id
	local hadTable = src.statSet ~= nil
	src.statSet = src.statSet or { }
	local saved = src.statSet[id]
	src.statSet[id] = idx
	local ok, res = pcall(fn)
	src.statSet[id] = saved
	if not hadTable then src.statSet = nil end
	if not ok then error(res, 0) end
	return res
end

-- ClearIndex of a calc output and its parts. recalc() recomputes the same build state (it
-- returns a new output); with it the main skill's sub-effect stat sets are measured too.
local function clearStats(o, recalc)
	local hits = finite(o.HitSpeed) or finite(o.Speed) or 0
	local prof, skill, env = setProfile(o)
	local res = { ClearLaneMult = prof.laneMult, ClearChainLanes = prof.chainLanes,
		ClearPierceLanes = prof.pierceLanes, ClearSecondaryCoverage = 0 }
	local sets = (recalc and skill) and subEffectSets(skill) or { }
	if #sets > 0 then
		-- PoB caches each main skill's output for mirage/trigger lookups (cacheData): keep the
		-- main stat set's entry, not the sub-effect's computed here
		local cache = GlobalCache and GlobalCache.cachedData and GlobalCache.cachedData.CALCULATOR
		local okU, uuid = pcall(cacheSkillUUID, skill, env)
		local savedEntry = (cache and okU) and cache[uuid] or nil
		local secondary = { }
		for _, idx in ipairs(sets) do
			local ok, entry = pcall(withStatSet, skill, idx, function()
				local so = recalc()
				local sp = setProfile(so)
				local w = prof.hit > 0 and math.min(1, sp.hit / prof.hit) or (sp.hit > 0 and 1 or 0)
				return { label = skill.activeEffect.grantedEffect.statSets[idx].label, statSet = idx,
					ProjectileCount = finite(so.ProjectileCount), ChainMax = finite(so.ChainMax),
					PierceCount = finite(so.PierceCount), AreaOfEffectRadius = finite(so.AreaOfEffectRadius),
					AverageHit = sp.hit, weight = finite(w) or 0, coverage = finite(sp.coverage * w) or 0 }
			end)
			if ok and entry and entry.coverage > 0 then
				t_insert(secondary, entry)
				res.ClearSecondaryCoverage = res.ClearSecondaryCoverage + entry.coverage
			end
		end
		if cache and okU then cache[uuid] = savedEntry end
		if #secondary > 0 then res.ClearSecondary = secondary end
	end
	local total = prof.coverage + res.ClearSecondaryCoverage
	res.ClearIndex = hits > 0 and finite(hits * total) or 0
	return res
end
local function clearIndex(o, recalc) return clearStats(o, recalc).ClearIndex end

local function pickStats(output, recalc)
	local out = obj({ })
	for _, k in ipairs(STATS) do
		local v = finite(output[k])
		if v ~= nil then out[k] = v end
	end
	for k, v in pairs(clearStats(output, recalc)) do out[k] = v end
	if output.Minion then
		local m = obj({ })
		for _, k in ipairs({ "FullDPS", "CombinedDPS", "TotalDPS", "Life", "EnergyShield", "TotalEHP" }) do
			local v = finite(output.Minion[k])
			if v ~= nil then m[k] = v end
		end
		out.Minion = m
	end
	return out
end

-- Power stats PoB inherited from PoE1 that do not exist in PoE2; hidden from the metric list.
local POE1_METRICS = { Ward = true, SpellSuppressionChance = true, SpellBlockChance = true }
-- Minion damage metrics. Modules/Data.lua derives "Minion<stat>" power stats but skips every
-- *DPS stat (the loop after powerStatList), while powerStatList.GetFromOutput reads any
-- "Minion<stat>" from output.Minion. These are the minion sidebar's damage stats
-- (Modules/BuildDisplayStats.lua minionDisplayStats: TotalDPS "Hit DPS", CombinedDPS).
local MINION_METRICS = { "MinionCombinedDPS", "MinionTotalDPS" }
local METRIC_ALIASES = { miniondps = "MinionCombinedDPS", minionfulldps = "MinionCombinedDPS" }

-- Metrics computed from several outputs rather than read from one (see statValue).
local COMPUTED_METRICS = { clearindex = { stat = "ClearIndex", label = "Clear index (estimate, m^2/s)", compute = clearIndex } }
-- Clear metrics: the rank tools also report the boss-damage change (the ranked skill's own
-- CombinedDPS, CLEAR_DAMAGE_STAT) of the same recalculation, so a clear gain is never shown
-- without its damage cost.
local CLEAR_METRIC_SET = { AreaOfEffectRadius = true, ProjectileCount = true, ChainMax = true, PierceCount = true,
	ClearIndex = true }
local CLEAR_DAMAGE_STAT = "CombinedDPS"

-- Value of a metric in a calc output: PoB's own reader, or the computed metric's formula.
-- recalc: see clearStats (a computed clear metric measures the sub-effect stat sets with it).
local function statValue(output, stat, recalc)
	if stat.compute then return stat.compute(output, recalc) end
	return data.powerStatList.GetFromOutput(output, stat)
end

local function findPowerStat(name)
	local want = tostring(name):lower():gsub("^minion[%.%s_]+", "minion")
	want = (METRIC_ALIASES[want] or want):lower()
	if COMPUTED_METRICS[want] then return COMPUTED_METRICS[want] end
	for _, entry in ipairs(data.powerStatList) do
		if entry.stat and entry.stat:lower() == want and not POE1_METRICS[entry.stat] then return entry end
	end
	-- Any stat the summary itself reports (e.g. PhysicalMaximumHitTaken) is a valid metric too.
	for _, k in ipairs(STATS) do
		if k:lower() == want then return { stat = k, label = k } end
	end
	for _, k in ipairs(MINION_METRICS) do
		if k:lower() == want then return { stat = k, label = k } end
	end
	local names, seen = { }, { }
	for _, entry in ipairs(data.powerStatList) do
		if entry.stat and not entry.stat:match("^Minion") and not POE1_METRICS[entry.stat] then
			t_insert(names, entry.stat); seen[entry.stat] = true
		end
	end
	for _, k in ipairs(STATS) do
		if not seen[k] then t_insert(names, k) end
	end
	for _, k in ipairs(MINION_METRICS) do t_insert(names, k) end
	for _, m in pairs(COMPUTED_METRICS) do t_insert(names, m.stat) end
	fail("unknown metric '" .. tostring(name) .. "'; known: " .. t_concat(names, ", "))
end

-- Stats whose value needs PoB's EHP pass (the fast gem calc may skip it for damage metrics).
local function needsEHP(stat)
	return stat:match("EHP") or stat:match("MaximumHit") or stat:match("TakenHit") or false
end

local NUMERIC_CONFIG = { count = true, integer = true, countAllowZero = true, float = true }
-- Config numbers are levels, stacks, percentages, counts and enemy armour/damage; beyond this a
-- value is a typo that PoB would happily compute with.
local CONFIG_NUMBER_MAX = 10000000

-- Effective value of a config option, the way ConfigTab:BuildModList reads it: explicit input,
-- else PoB's placeholder, else the default. A "count" option at 0 is skipped by BuildModList in
-- favour of its placeholder, so an explicit 0 is stored in both (see cmd.set_config).
local function configValue(build, var)
	local ct = build.configTab
	local varData = configByVar[var]
	local v, p = ct.input[var], ct.placeholder[var]
	if varData and NUMERIC_CONFIG[varData.type] then
		local isCount = varData.type == "count"
		if v ~= nil and (v ~= 0 or not isCount) then return v end
		if p ~= nil and (p ~= 0 or not isCount) then return p end
		if v ~= nil then return v end
		if p ~= nil then return p end
		return ct.defaultState[var]
	end
	if v == nil then v = p end
	if v == nil then v = ct.defaultState[var] end
	return v
end

-- Value a fresh PoB build has for the option (ConfigTab: defaultState / defaultIndex /
-- defaultPlaceholderState); nil when PoB derives it (e.g. enemy level from character level).
local function configDefault(varData)
	if varData.type == "list" then
		local e = varData.list and varData.list[varData.defaultIndex or 1]
		return e and e.val
	elseif varData.type == "check" then
		return varData.defaultState or false
	elseif NUMERIC_CONFIG[varData.type] then
		if varData.defaultState ~= nil then return varData.defaultState end
		return varData.defaultPlaceholderState
	end
	return varData.defaultState
end

-- Put an option back to a fresh build's state (input and placeholder, as ConfigTab sets them).
local function resetConfig(build, varData)
	local ct = build.configTab
	ct.input[varData.var] = varData.defaultIndex and configDefault(varData) or varData.defaultState
	ct.placeholder[varData.var] = varData.defaultPlaceholderState
end

-- Run fn with skill group `index` as PoB's main skill. CalcSetup.initEnv reads
-- build.mainSocketGroup on every calc, so a group's own CombinedDPS and its minions' output are
-- only computed while it is the main group. Use a fresh calculator inside: CalcsTab caches one
-- built for the real main group (CalcsTab:BuildOutput -> self.miscCalculator).
local function withMainGroup(build, index, fn)
	local saved = build.mainSocketGroup
	build.mainSocketGroup = index
	local ok, res = pcall(fn)
	build.mainSocketGroup = saved
	if not ok then error(res, 0) end
	return res
end

local function groupActiveSkill(group)
	local list = group.displaySkillList
	return list and (list[group.mainActiveSkill or 1] or list[1])
end

local function createsMinion(skill)
	return skill ~= nil and (skill.minion ~= nil or (skill.skillTypes ~= nil and skill.skillTypes[SkillType.CreatesMinion] == true))
end

-- PoB-PoE2 still ships the PoE1 boss-skill presets (Shaper, Sirus, Maven, Exarch, Eater...).
local BOSS_PRESET_NOTE = "PoB-PoE2 inherited these boss-skill presets from PoE1 (Atziri, Shaper, Sirus, " ..
	"Maven, Exarch, Eater, Cortex): they are not PoE2 bosses, do not use them for PoE2 encounters"

-- Passive point budget the way PoB's EstimatePlayerProgress counts it (level + quest points +
-- extra points; weapon-set points are not counted as spent). An estimate: PoB has no "unspent" field.
local ASCENDANCY_POINTS_MAX = 8
local function pointBudget(build)
	local used, ascUsed, _, _, ws1, ws2 = build.spec:CountAllocNodes()
	local output = build.calcsTab.mainOutput or { }
	local level = build.characterLevel or 1
	local quest = 0
	for _, act in ipairs(build.acts or { }) do
		if act.level <= level then quest = math.max(quest, act.questPoints or 0) end
	end
	local available = level - 1 + quest + (output.ExtraPoints or 0)
	local spent = used - math.min(ws1 or 0, ws2 or 0)
	return { used = spent, available = available, free = available - spent,
		ascendancyUsed = ascUsed, ascendancyMax = ASCENDANCY_POINTS_MAX,
		ascendancyFree = math.max(ASCENDANCY_POINTS_MAX - ascUsed, 0) }
end

local function gemLabel(g)
	return g.nameSpec ~= "" and g.nameSpec or (g.gemData and g.gemData.name) or g.skillId or "?"
end

local function isSupport(g)
	local ge = g.gemData and g.gemData.grantedEffect or g.grantedEffect
	return ge and ge.support or false
end

local function groupInfo(build, i, group, withGems)
	local info = {
		index = i,
		label = clean(group.displayLabel or group.label or ""),
		enabled = group.enabled and true or false,
		slot = group.slot,
		source = group.source,
		main = (i == build.mainSocketGroup) or nil,
		includeInFullDPS = group.includeInFullDPS or nil,
	}
	local active = groupActiveSkill(group)
	if active and active.skillTypes and active.skillTypes[SkillType.Channel] then info.channelled = true end
	if withGems then
		local gems = { }
		for gi, g in ipairs(group.gemList) do
			t_insert(gems, { index = gi, name = gemLabel(g), level = g.level, quality = g.quality,
				enabled = g.enabled and true or false, support = isSupport(g) })
		end
		info.gems = gems
	end
	return info
end

local function mainSkillInfo(build)
	local env = build.calcsTab.mainEnv
	local ms = env and env.player and env.player.mainSkill
	local info = { group = build.mainSocketGroup }
	local group = build.skillsTab.socketGroupList[build.mainSocketGroup]
	if group then info.groupLabel = clean(group.displayLabel or group.label) end
	if ms and ms.activeEffect and ms.activeEffect.grantedEffect then
		info.name = ms.activeEffect.grantedEffect.name
		if ms.skillPartName then info.part = ms.skillPartName end
		if ms.activeEffect.srcInstance and ms.activeEffect.srcInstance.skillPart then
			info.partIndex = ms.activeEffect.srcInstance.skillPart
		end
		if ms.activeEffect.statSet and ms.activeEffect.statSet.skillFlags and ms.activeEffect.statSet.skillFlags.disable then
			info.disabled = clean(ms.disableReason or "disabled")
		end
	end
	if env and env.minion then info.minion = true end
	return info
end

local function equippedItems(build)
	local items, seen = { }, { }
	for _, slot in pairs(build.itemsTab.slots) do
		local id = slot.selItemId
		if id and id > 0 and not seen[id] and build.itemsTab.items[id] then
			local inactive = slot.nodeId and not build.spec.allocNodes[slot.nodeId]
			if not inactive then
				seen[id] = true
				t_insert(items, { slot = slot.slotName, item = build.itemsTab.items[id] })
			end
		end
	end
	t_sort(items, function(a, b) return a.slot < b.slot end)
	return items
end

-- "Red lines": mods PoB parsed but cannot model (modLine.extra), on equipped items and allocated nodes.
local function unsupportedMods(build)
	local list = { }
	for _, e in ipairs(equippedItems(build)) do
		for key, lines in pairs(e.item) do
			if type(key) == "string" and key:match("ModLines$") and type(lines) == "table" then
				for _, modLine in ipairs(lines) do
					if type(modLine) == "table" and modLine.extra and e.item:CheckModLineVariant(modLine) then
						t_insert(list, { where = e.slot, line = clean(modLine.line) })
					end
				end
			end
		end
	end
	for _, node in pairs(build.spec.allocNodes) do
		-- node.mods[i] is parsed from node.sd[i] (PassiveTreeView.lua addModInfoToTooltip)
		for i, mod in ipairs(node.mods or { }) do
			if mod.extra then
				local line = node.sd and node.sd[i] or mod.extra
				t_insert(list, { where = "node " .. tostring(node.dn or node.id), line = clean(line) })
			end
		end
	end
	return list
end

local function configState(build)
	local out = obj({ })
	local ct = build.configTab
	for k, v in pairs(ct.input) do
		if v ~= ct:GetDefaultState(k, type(v)) then out[k] = configValue(build, k) end
	end
	-- a "count" zeroed through its placeholder (how an explicit 0 is kept, see cmd.set_config)
	-- equals PoB's GetDefaultState but not what a fresh build uses
	for var, varData in pairs(configByVar) do
		if varData.type == "count" and (varData.defaultPlaceholderState or 0) ~= 0 and ct.placeholder[var] == 0
			and (ct.input[var] or 0) == 0 then
			out[var] = 0
		end
	end
	-- Shown even at its default: it drives every DPS number (enemy resistances, armour, DR).
	out.enemyIsBoss = configValue(build, "enemyIsBoss")
	return out
end

-- What FullDPS adds up (CalcsTab: output.SkillDPS): one entry per skill/minion/ailment source.
local function fullDpsParts(output)
	local parts = { }
	for _, e in ipairs(output.SkillDPS or { }) do
		local dps = finite(e.dps)
		if dps and dps > 0 then
			t_insert(parts, { name = clean(e.name), dps = dps * (e.count or 1), count = e.count,
				trigger = e.trigger and clean(tostring(e.trigger)) or nil })
		end
	end
	return parts
end

local function summary()
	local build = requireBuild()
	local output = build.calcsTab.mainOutput
	local unsupported = unsupportedMods(build)
	local warnings = { }
	local _, _, _, _, ws1, ws2 = build.spec:CountAllocNodes()
	for _, line in pairs(build.controls.warnings.lines or { }) do
		line = clean(line)
		-- PoB names weapon set 2 whichever set has fewer passives (Build.lua EstimatePlayerProgress)
		if line:match("^You have %d+ Weapon set 2 passives available$") and ws1 ~= ws2 then
			local fewer, more = ws1 < ws2 and 1 or 2, ws1 < ws2 and 2 or 1
			line = s_format("Weapon set %d has %d passive(s) allocated, %d fewer than weapon set %d (%d)",
				fewer, math.min(ws1, ws2), math.abs(ws1 - ws2), more, math.max(ws1, ws2))
		end
		t_insert(warnings, line)
	end
	local groups = { }
	for i, group in ipairs(build.skillsTab.socketGroupList) do
		t_insert(groups, groupInfo(build, i, group, false))
	end
	local used, ascUsed = build.spec:CountAllocNodes()
	local budget = pointBudget(build)
	local items = { }
	for _, e in ipairs(equippedItems(build)) do
		t_insert(items, { slot = e.slot, name = e.item.title or e.item.name, base = e.item.baseName,
			rarity = e.item.rarity })
	end
	return {
		character = {
			class = build.spec.curClassName, ascendancy = build.spec.curAscendClassName,
			level = build.characterLevel, passivesUsed = used, ascendancyUsed = ascUsed,
			passivesFree = budget.free, ascendancyFree = budget.ascendancyFree,
			treeVersion = build.spec.treeVersion,
		},
		mainSkill = mainSkillInfo(build),
		stats = pickStats(output, function()
			local calcs = build.calcsTab.calcs
			local env = calcs.initEnv(build, "CALCULATOR")
			calcs.perform(env)
			return env.player.output
		end),
		config = configState(build),
		skillGroups = groups,
		items = items,
		unsupportedCount = #unsupported,
		unsupported = unsupported,
		pobWarnings = warnings,
		fullDpsParts = fullDpsParts(output),
	}
end

local function resolveNode(build, ref)
	local spec = build.spec
	local id = tonumber(ref)
	if id then
		local node = spec.nodes[id]
		if not node then fail("unknown passive node id " .. tostring(ref)) end
		return node
	end
	local name = tostring(ref):lower()
	local node = spec.tree.notableMap and spec.tree.notableMap[name] or (spec.tree.keystoneMap and spec.tree.keystoneMap[name])
	if node then return spec.nodes[node.id] or node end
	local found
	for _, n in pairs(spec.nodes) do
		if n.dn and n.dn:lower() == name then
			if found and found.id ~= n.id then fail("ambiguous node name '" .. tostring(ref) .. "'; use the node id") end
			found = n
		end
	end
	if not found then fail("unknown passive node '" .. tostring(ref) .. "'") end
	return found
end

local function nodeInfo(node)
	local mode = node.allocMode or 0
	return { id = node.id, name = node.dn, type = node.type, ascendancy = node.ascendancyName,
		weaponSet = mode > 0 and mode or nil }
end

-- Every allocated node PoB drops when `roots` are deallocated, in removal order. DeallocNode
-- drops each root's node.depends, then BuildAllDependsAndPaths prunes nodes left with no path to
-- a class start. node.depends only follows nodes the root can path through
-- (CanPathThroughAllocMode), so weapon-set nodes (allocMode 1/2) hanging off a main-tree node
-- are not in it: PoB prunes them on the rebuild. The prune is found with PoB's own
-- FindStartFromNode while the removed nodes are flagged unallocated (restored afterwards).
-- Nodes held by an Intuitive Leap-like jewel are kept, as PoB holds off pruning them.
local function removalSet(spec, roots)
	local set, list = { }, { }
	local function add(n)
		if n.alloc and not set[n] and n.type ~= "ClassStart" and n.type ~= "AscendClassStart" then
			set[n] = true
			t_insert(list, n)
			for _, d in ipairs(n.depends or { }) do add(d) end
		end
	end
	for _, r in ipairs(roots) do add(r) end
	if #list == 0 then return set, list end
	local alt = { }
	for socketId, itemId in pairs(spec.jewels or { }) do
		local socket = spec.allocNodes[socketId]
		local item = socket and not set[socket] and spec:GetJewel(itemId)
		local className = item and item.jewelData and item.jewelData.alternateClassStart
		local startId = className and spec.tree.classStartNodeNameMap and spec.tree.classStartNodeNameMap[className]
		if startId and spec.nodes[startId] then alt[startId] = spec.nodes[startId] end
	end
	local ok, err = pcall(function()
		local grew = true
		while grew do
			grew = false
			for n in pairs(set) do n.alloc = false end
			local visited, orphans = { }, { }
			for _, node in pairs(spec.allocNodes) do
				if node.alloc and node.type ~= "ClassStart" and node.type ~= "AscendClassStart" and not node.isFreeAllocate
					and #(node.intuitiveLeapLikesAffecting or { }) == 0 then
					local found = spec:FindStartFromNode(node, visited, nil, node.allocMode or 0, alt)
					for i, v in ipairs(visited) do v.visited = false; visited[i] = nil end
					if not found then t_insert(orphans, node) end
				end
			end
			for n in pairs(set) do n.alloc = true end
			t_sort(orphans, function(x, y) return x.id < y.id end)
			for _, n in ipairs(orphans) do
				if not set[n] then add(n); grew = true end
			end
		end
	end)
	for n in pairs(set) do n.alloc = true end
	if not ok then error(err, 0) end
	return set, list
end

local ITEM_FORMAT_HINT = "Expected item text (in-game Ctrl+C format): 'Rarity: Rare', then the item name " ..
	"and the base type (e.g. 'Sapphire Ring') each on its own line, then '--------' and one mod per line " ..
	"(implicits marked '(implicit)', runes '(rune)'). build_items(slot=..., with_text=true) gives a ready " ..
	"item_text for an equipped item to edit."

local function trim(s) return (s:gsub("^%s+", ""):gsub("%s+$", "")) end

-- Longest PoB base type contained in `line` at word boundaries: base, text before, text after.
local function findBaseIn(line)
	if data.itemBases[line] then return line, "", "" end
	local best, bs, be
	for name in pairs(data.itemBases) do
		if not best or #name > #best then
			local s, e = line:find(name, 1, true)
			if s and (s == 1 or line:sub(s - 1, s - 1) == " ") and (e == #line or line:sub(e + 1, e + 1) == " ") then
				best, bs, be = name, s, e
			end
		end
	end
	if best then return best, trim(line:sub(1, bs - 1)), trim(line:sub(be + 1)) end
end

-- Rewrite item text PoB cannot read into its game format. Handles trade-listing text (name and
-- base on one line, no Rarity/Item Class header) and a missing rarity. Returns text, parsed header.
local function normaliseItemText(text)
	local lines = { }
	for line in text:gmatch("[^\r\n]+") do
		line = trim(line)
		if line ~= "" then t_insert(lines, line) end
	end
	local i, rarity = 1, nil
	while lines[i] and (lines[i]:match("^Item Class:") or lines[i]:match("^Rarity:") or lines[i] == "--------") do
		rarity = rarity or lines[i]:match("^Rarity:%s*(%a+)")
		i = i + 1
	end
	if not lines[i] then return nil end
	local name, base, baseLine, headerEnd
	local second = lines[i + 1] and lines[i + 1]:gsub("^Superior ", "")
	if second and data.itemBases[second] then
		-- "<name>" / "<base>" on two lines (a Ctrl+C body without the Rarity header)
		name, base, baseLine, headerEnd = lines[i], second, second, i + 1
	else
		local first = lines[i]:gsub("^Superior ", "")
		local pre, post
		base, pre, post = findBaseIn(first)
		if not base then return nil end
		headerEnd = i
		if pre ~= "" and post == "" and (rarity or ""):upper() ~= "MAGIC" then
			name, baseLine = pre, base                   -- trade listing: "<name> <base>"
		else
			baseLine = first                             -- normal or magic: affixes around the base
			if not rarity then rarity = (pre ~= "" or post ~= "") and "Magic" or "Normal" end
		end
	end
	if name and not rarity then
		local unique = main.uniqueDB and main.uniqueDB.list and main.uniqueDB.list[name .. ", " .. base]
		rarity = unique and "Unique" or "Rare"
	end
	local out = { "Rarity: " .. rarity }
	if name then t_insert(out, name) end
	t_insert(out, baseLine)
	if lines[headerEnd + 1] ~= "--------" then t_insert(out, "--------") end
	for j = headerEnd + 1, #lines do t_insert(out, lines[j]) end
	return t_concat(out, "\n"), { rarity = rarity:upper(), name = name, base = base }
end

local function itemHeader(item)
	return { rarity = item.rarity, name = item.title or item.name, base = item.baseName }
end

-- Parse item text; on failure retry with the normalised form. Returns item, normalised(bool).
local function newItem(text)
	-- Without a Rarity line PoB reads text as a wiki-format unique; normalise such text first.
	local hasRarity = text:find("^%s*Rarity:") or text:find("\n%s*Rarity:")
	local item = hasRarity and new("Item", text)
	local normalised = false
	if not (item and item.base) then
		local fixed = normaliseItemText(text)
		if fixed then
			item = new("Item", fixed)
			normalised = true
		elseif not item then
			item = new("Item", text)
		end
	end
	if not item.base then
		fail("PoB could not parse the item text: no known base type in its first lines. " .. ITEM_FORMAT_HINT)
	end
	item:BuildModList()
	return item, normalised
end

local function resolveSlot(build, slotName)
	local slot = build.itemsTab.slots[slotName]
	if not slot then
		local names = { }
		for name in pairs(build.itemsTab.slots) do t_insert(names, name) end
		t_sort(names)
		fail("unknown slot '" .. tostring(slotName) .. "'; known: " .. t_concat(names, ", "))
	end
	return slot
end

local function resolveGroup(build, index)
	local list = build.skillsTab.socketGroupList
	local i = tonumber(index) or build.mainSocketGroup
	local group = list[i]
	if not group then fail("no skill group #" .. tostring(index) .. " (have " .. #list .. ")") end
	return group, i
end

local function findGem(build, name)
	local err, gemData = build.skillsTab:FindSkillGem(name)
	if err or not gemData then fail(err or ("unknown gem '" .. tostring(name) .. "'")) end
	return gemData
end

---------------------------------------------------------------------------------------------
-- Commands
---------------------------------------------------------------------------------------------
local cmd = { }

function cmd.ping() return { ok = true, version = launch.versionNumber } end

-- Enabled skill group with the highest damage as PoB's main skill: its own CombinedDPS, or its
-- minions' for a minion skill. A character import carries no main-skill choice of its own.
local function pickMainGroup(build)
	local calcs = build.calcsTab.calcs
	local best, bestDps, tried = nil, 0, { }
	for i, group in ipairs(build.skillsTab.socketGroupList) do
		local skill = groupActiveSkill(group)
		if group.enabled ~= false and skill and skill.activeEffect then
			local ok, dps = pcall(withMainGroup, build, i, function()
				local env = calcs.initEnv(build, "CALCULATOR")
				calcs.perform(env)
				local d = finite(env.player.output.CombinedDPS) or 0
				if env.minion then d = math.max(d, finite(env.minion.output.CombinedDPS) or 0) end
				return d
			end)
			dps = ok and dps or 0
			t_insert(tried, { group = i, skill = skill.activeEffect.grantedEffect.name, dps = dps })
			if dps > bestDps then best, bestDps = i, dps end
		end
	end
	return best, tried
end

-- A movement or utility skill (Rake, Blink...) exported as the main skill makes every DPS
-- verdict meaningless. Groups whose skill PoB tags Movement/Travel/Blink count as utility.
local MAIN_SKILL_MIN_SHARE = 0.1
local function isUtilitySkill(skill)
	local t = skill and skill.skillTypes or { }
	return (t[SkillType.Movement] or t[SkillType.Travel] or t[SkillType.Blink]) and true or false
end

-- build_load's check of the exported main skill: each enabled group's own CombinedDPS (as
-- pickMainGroup), and a switch to the highest-DPS group when the main one is a movement/utility
-- skill out-damaged by another group, or deals under MAIN_SKILL_MIN_SHARE of the best group.
local function mainSkillSanity(build)
	local main = build.mainSocketGroup
	local best, tried = pickMainGroup(build)
	local mainDps, bestDps = 0, 0
	for _, t in ipairs(tried) do
		if t.group == main then mainDps = t.dps end
		if t.group == best then bestDps = t.dps end
	end
	local mainGroup = build.skillsTab.socketGroupList[main]
	local utility = mainGroup and isUtilitySkill(groupActiveSkill(mainGroup)) or false
	for _, t in ipairs(tried) do
		local g = build.skillsTab.socketGroupList[t.group]
		t.utility = (g and isUtilitySkill(groupActiveSkill(g))) or nil
	end
	local out = { tried = tried, mainGroup = main, mainDps = mainDps, mainUtility = utility or nil }
	if best and best ~= main and bestDps > 0 and (mainDps < bestDps * MAIN_SKILL_MIN_SHARE or (utility and mainDps < bestDps)) then
		out.switchedFrom = main
		out.switchedTo = best
		out.reason = utility and "the exported main skill is a movement/utility skill and another group deals more damage"
			or s_format("the exported main skill deals under %d%% of the best group's CombinedDPS", MAIN_SKILL_MIN_SHARE * 100)
		build.mainSocketGroup = best
		rebuild(build)
	end
	return out
end

function cmd.load_xml(a)
	hostLoaded = false
	if GlobalCache and GlobalCache.cachedData then wipeGlobalCache() end
	launch.main:SetMode("BUILD", false, a.name or "Imported build", a.xml)
	frame()
	local build = B()
	if launch.main.mode ~= "BUILD" then fail("PoB rejected the build XML") end
	if not build.targetVersion then fail("build targets an old game version and needs conversion in PoB") end
	if not build.calcsTab or not build.calcsTab.mainOutput then fail("build failed to initialise") end
	hostLoaded = true
	local choice = a.check_main == true and mainSkillSanity(build) or nil
	local s = summary()
	s.mainSkillChoice = choice
	return s
end

function cmd.load_json(a)
	-- Same steps as HeadlessWrapper.loadBuildFromJSON. Both import steps read the whole official
	-- character object (ImportTab: charData.passives/.jewels/.class/.level, .equipment/.skills).
	local char = a.character
	if type(char) ~= "table" then fail("load_json needs the character object") end
	hostLoaded = false
	if GlobalCache and GlobalCache.cachedData then wipeGlobalCache() end
	launch.main:SetMode("BUILD", false, a.name or "Imported character")
	frame()
	local build = B()
	build.importTab:ImportPassiveTreeAndJewels(char)
	build.calcsTab:BuildOutput()
	build.importTab:ImportItemsAndSkills(char)
	rebuild(build)
	if not build.calcsTab or not build.calcsTab.mainOutput then fail("imported character failed to initialise") end
	hostLoaded = true
	local best, tried = pickMainGroup(build)
	if best then
		build.mainSocketGroup = best
		rebuild(build)
	end
	local s = summary()
	s.mainSkillChoice = { group = best, tried = tried,
		method = "highest CombinedDPS (minion CombinedDPS for minion skills) of each enabled skill group as main skill" }
	return s
end

function cmd.summary() return summary() end

function cmd.export_xml()
	local build = requireBuild()
	local xml = build:SaveDB("code")
	if not xml then fail("PoB failed to serialise the build") end
	return { xml = xml }
end

function cmd.skills(a)
	local build = requireBuild()
	local groups = { }
	for i, group in ipairs(build.skillsTab.socketGroupList) do
		t_insert(groups, groupInfo(build, i, group, true))
	end
	return { groups = groups, mainSkill = mainSkillInfo(build) }
end

function cmd.what_if_item(a)
	local build = requireBuild()
	local slot = resolveSlot(build, a.slot)
	local item, normalised = newItem(a.item_text)
	if not build.itemsTab:IsItemValidForSlot(item, slot.slotName) then
		fail("item '" .. tostring(item.name) .. "' (" .. tostring(item.type) .. ") cannot go in slot " .. slot.slotName)
	end
	local calcFunc, calcBase = build.calcsTab:GetMiscCalculator()
	local override = { repSlotName = slot.slotName, repItem = item }
	local out = calcFunc(override)
	local current = build.itemsTab.items[slot.selItemId]
	return { base = pickStats(calcBase, function() return calcFunc({ }, false) end),
		new = pickStats(out, function() return calcFunc(override, false) end), item = item.name,
		parsed = itemHeader(item), normalised = normalised or nil,
		replaced = current and current.name or nil,
		inactiveSocket = (slot.nodeId and not build.spec.allocNodes[slot.nodeId]) and slot.nodeId or nil }
end

function cmd.what_if_nodes(a)
	local build = requireBuild()
	local add, remove, added, removed = { }, { }, { }, { }
	local already, notAlloc = { }, { }
	for _, ref in ipairs(a.add or { }) do
		local node = resolveNode(build, ref)
		if node.alloc then t_insert(already, node.id .. ":" .. tostring(node.dn)) end
		if not node.alloc then
			if a.with_path ~= false and node.path then
				for _, pn in ipairs(node.path) do
					if not add[pn] then add[pn] = true; t_insert(added, nodeInfo(pn)) end
				end
			elseif not add[node] then
				add[node] = true; t_insert(added, nodeInfo(node))
			end
		end
	end
	local roots, requested = { }, { }
	for _, ref in ipairs(a.remove or { }) do
		local node = resolveNode(build, ref)
		if node.alloc then t_insert(roots, node); requested[node] = true
		else t_insert(notAlloc, node.id .. ":" .. tostring(node.dn)) end
	end
	-- removing a node drops everything PoB's own deallocation drops with it (incl. weapon-set
	-- nodes that only connect through it); with_path=false removes the listed nodes alone
	local _, cascade = removalSet(build.spec, roots)
	local orphaned = { }
	for _, dn in ipairs(cascade) do
		if a.with_path ~= false or requested[dn] then
			remove[dn] = true
			local info = nodeInfo(dn)
			info.cascade = (not requested[dn]) or nil
			t_insert(removed, info)
		else
			t_insert(orphaned, nodeInfo(dn))
		end
	end
	local calcFunc, calcBase = build.calcsTab:GetMiscCalculator()
	local override = { addNodes = next(add) and add or nil, removeNodes = next(remove) and remove or nil }
	local out = calcFunc(override)
	return { base = pickStats(calcBase, function() return calcFunc({ }, false) end),
		new = pickStats(out, function() return calcFunc(override, false) end), added = added, removed = removed, orphaned = orphaned,
		alreadyAllocated = #already > 0 and already or nil, notAllocated = #notAlloc > 0 and notAlloc or nil }
end

-- Node kinds accepted by rank_nodes: PassiveTree node types, plus "Ascendancy" for any node of
-- an ascendancy (those are typed Normal/Notable in the tree data).
local NODE_KINDS = { normal = "Normal", notable = "Notable", keystone = "Keystone", socket = "Socket",
	ascendancy = "Ascendancy" }

local function isSocketNode(node)
	return node.type == "Socket" or (node.containJewelSocket and true or false)
end

-- config options keyed by the condition/multiplier they control. Enemy conditions (ifEnemyCond:
-- "Frozen" -> conditionEnemyFrozen) and the player's own (ifCond: "Frozen" -> conditionFrozen)
-- share names, so a mod tag's actor picks the map.
local configByCond
local function configForCondition(var, actor)
	if not configByCond then
		configByCond = { enemy = { }, self = { } }
		local fields = { self = { "ifCond", "ifMult", "ifMinionCond" }, enemy = { "ifEnemyCond", "ifEnemyMult" } }
		for _, varData in ipairs(configOptions) do
			if varData.var then
				for who, list in pairs(fields) do
					for _, field in ipairs(list) do
						local v = varData[field]
						for _, name in ipairs(type(v) == "table" and v or { v }) do
							if name and not configByCond[who][name] then configByCond[who][name] = varData end
						end
					end
				end
			end
		end
	end
	if actor == "enemy" then return configByCond.enemy[var] or configByCond.self[var] end
	return configByCond.self[var] or configByCond.enemy[var]
end

-- Why a node may be worth more in game than PoB counts now: lines PoB does not model, and mods
-- gated by a condition/multiplier that is off in the config (or that PoB derives and finds false).
local function nodeCaveats(build, node)
	local why, seen = { }, { }
	for i, mod in ipairs(node.mods or { }) do
		if mod.extra and #why < 4 then
			t_insert(why, "PoB does not model: " .. clean(node.sd and node.sd[i] or tostring(mod.extra)))
		end
	end
	for _, mod in ipairs(node.modList or { }) do
		for _, tag in ipairs(mod) do
			if type(tag) == "table" and (tag.type == "Condition" or tag.type == "ActorCondition"
				or tag.type == "Multiplier" or tag.type == "MultiplierThreshold") then
				for _, var in ipairs(tag.varList or { tag.var }) do
					local key = (tag.actor and tag.actor .. ":" or "") .. (tag.neg and "not " or "") .. tostring(var)
					if not seen[key] and #why < 4 then
						seen[key] = true
						local opt = configForCondition(var, tag.actor)
						local value = opt and configValue(build, opt.var)
						local on = opt and not tag.neg and value ~= nil and value ~= false and value ~= 0 and value ~= ""
						if not opt then
							t_insert(why, "depends on " .. key .. " (PoB derives it; it adds nothing in this calculation)")
						elseif not on then
							t_insert(why, s_format("depends on %s, off in config (%s=%s): set it to measure the node",
								key, opt.var, tostring(value)))
						end
					end
				end
			end
		end
	end
	return why
end

-- Stats a refund may not lower for the node to count as free: damage, pools, EHP, max hits,
-- resists, defences, recovery and movement. Attributes count only when a requirement breaks.
local RESPEC_STATS = { "FullDPS", "CombinedDPS", "TotalDPS", "TotalDotDPS", "Life", "EnergyShield", "Mana", "Spirit",
	"TotalEHP", "PhysicalMaximumHitTaken", "FireMaximumHitTaken", "ColdMaximumHitTaken", "LightningMaximumHitTaken",
	"ChaosMaximumHitTaken", "FireResist", "ColdResist", "LightningResist", "ChaosResist", "Armour", "Evasion",
	"DeflectionRating", "EffectiveBlockChance", "EffectiveSpellBlockChance", "LifeRegenRecovery", "ManaRegenRecovery",
	"EnergyShieldRegenRecovery", "EffectiveMovementSpeedMod" }
local RESPEC_MINION_STATS = { "CombinedDPS", "Life", "EnergyShield" }
local RESPEC_FREE = 0.001   -- relative loss treated as float noise

-- Largest relative loss over RESPEC_STATS from base to new output, the stat, and a broken
-- attribute requirement if any.
local function worstLoss(base, new)
	local worst, worstStat = 0, nil
	local function cmp(name, b, n)
		b, n = finite(b) or 0, finite(n) or 0
		if b > 0 and n < b and (b - n) / b > worst then worst, worstStat = (b - n) / b, name end
	end
	for _, k in ipairs(RESPEC_STATS) do cmp(k, base[k], new[k]) end
	if base.Minion then
		for _, k in ipairs(RESPEC_MINION_STATS) do cmp("Minion" .. k, base.Minion[k], new.Minion and new.Minion[k]) end
	end
	local breaks
	for _, at in ipairs({ "Str", "Dex", "Int" }) do
		local req = finite(new["Req" .. at]) or 0
		if (finite(new[at]) or 0) < req and (finite(base[at]) or 0) >= req then
			breaks = s_format("%s requirement %d no longer met (%d left)", at, math.floor(req),
				math.floor(finite(new[at]) or 0))
		end
	end
	return worst, worstStat, breaks
end

-- Output keys a refund may change at no cost of its own: attributes (a broken requirement is
-- caught by worstLoss) and requirement bookkeeping.
local RESPEC_IGNORE = { Str = true, Dex = true, Int = true, TotalAttr = true, LowestAttribute = true }

-- Every other finite numeric output key (and minion output key) that moved by more than
-- RESPEC_FREE: whatever a node adds there is real value the checked stats do not show
-- (leech rates, stun/ailment thresholds, reservation, cost, cooldown, flask/charm numbers...).
local function otherChanges(base, new, max)
	local changed = { }
	local function scan(b, n, prefix)
		local keys = { }
		for k in pairs(b) do if type(k) == "string" then keys[k] = true end end
		for k in pairs(n or { }) do if type(k) == "string" then keys[k] = true end end
		for k in pairs(keys) do
			local bv, nv = b[k], n and n[k]
			if not RESPEC_IGNORE[k] and not k:match("^Req") and (type(bv) == "number" or type(nv) == "number") then
				bv, nv = finite(bv) or 0, finite(nv) or 0
				local d = math.abs(nv - bv)
				if d > 1e-6 and d > RESPEC_FREE * math.max(math.abs(bv), math.abs(nv)) then
					t_insert(changed, { key = prefix .. k, base = bv, new = nv })
				end
			end
		end
	end
	scan(base, new, "")
	if type(base.Minion) == "table" then scan(base.Minion, type(new.Minion) == "table" and new.Minion or { }, "Minion.") end
	t_sort(changed, function(x, y) return x.key < y.key end)
	local out = { }
	for i = 1, math.min(#changed, max or 4) do
		local c = changed[i]
		t_insert(out, s_format("changes %s (%s -> %s)", c.key, tostring(_round(c.base)), tostring(_round(c.new))))
	end
	return out, #changed
end

-- Mod text whose value the compared stats may not capture even when nothing moves now (a leech,
-- stun, flask or reservation line on a build that does not use it as configured). Such a node
-- is never called free.
local RESPEC_UNMEASURED = { "leech", "recoup", "stun", "threshold", "flask", "charm", "reserv", "cooldown",
	"totem", "cost", "on kill", "killed", "slain", "dies", "on hit", "when hit", "recover", "regenerat",
	"presence", "aura", "curse", "mark", "herald", "minion", "companion", "duration", "rage", "glory",
	"infernal", "spirit", "block", "dodge", "deflect", "ailment", "freeze", "ignite", "shock", "bleed",
	"poison", "chill", "electrocut", "pin", "daze", "break", "fortif", "endurance", "frenzy", "power charge",
	"weapon set", "swap" }
local function unmeasuredLines(node)
	local out = { }
	for _, line in ipairs(node.sd or { }) do
		local l = clean(line):lower()
		for _, kw in ipairs(RESPEC_UNMEASURED) do
			if l:find(kw, 1, true) then
				t_insert(out, "value not measured by the compared stats: " .. clean(line))
				break
			end
		end
		if #out >= 2 then break end
	end
	return out
end

-- Allocated nodes whose refund removes only themselves (PoB's own cascade, removalSet, incl.
-- weapon-set nodes hanging off them), each checked with the same calculation as
-- what_if_nodes(remove) under the current config. free: no RESPEC_STATS drop, no other output
-- key moves, no requirement breaks, no caveat; check: no drop now but a caveat (unmodelled line,
-- condition off in config, an unchecked output key moved, a mod line whose value no compared
-- stat captures); least: the smallest real losses. The free set is then removed together once:
-- jointlyFree is the largest prefix-greedy subset that is still free as a whole.
local function respecCandidates(build, calcFunc, granted, limit, deadline)
	local spec = build.spec
	local nodes, withDependents = { }, 0
	for id, node in pairs(spec.allocNodes) do
		if node.type ~= "ClassStart" and node.type ~= "AscendClassStart" and not isSocketNode(node)
			and not node.ascendancyName and not granted[id] and (node.allocMode or 0) == 0
			and node.depends and #node.depends == 1 then
			local _, cascade = removalSet(spec, { node })
			if #cascade == 1 then t_insert(nodes, node) else withDependents = withDependents + 1 end
		end
	end
	t_sort(nodes, function(x, y) return x.id < y.id end)
	local base = calcFunc({ }, true)
	local function judge(removeSet)
		local new = calcFunc({ removeNodes = removeSet }, true)
		local worst, stat, breaks = worstLoss(base, new)
		local other = { }
		if worst <= RESPEC_FREE and not breaks then other = otherChanges(base, new, 3) end
		return { loss = worst, stat = stat, breaks = breaks, other = other }
	end
	local cache, free, check, least, skipped = { }, { }, { }, { }, 0
	for _, node in ipairs(nodes) do
		local key = (node.modKey and node.modKey ~= "") and node.modKey or ("#" .. node.id)
		local r = cache[key]
		if r == nil and os.clock() > deadline then
			skipped = skipped + 1
		else
			if r == nil then
				r = judge({ [node] = true })
				cache[key] = r
			end
			local info = nodeInfo(node)
			info.loss, info.worstStat, info.breaks = r.loss, r.stat, r.breaks
			if r.loss <= RESPEC_FREE and not r.breaks then
				local why = nodeCaveats(build, node)
				for _, w in ipairs(r.other) do if #why < 4 then t_insert(why, w) end end
				if #why == 0 then why = unmeasuredLines(node) end
				if #why > 0 then info.why = why; t_insert(check, info) else info.node = node; t_insert(free, info) end
			else
				t_insert(least, info)
			end
		end
	end
	local byType = { Normal = 1, Notable = 2, Keystone = 3 }
	local function order(x, y)
		if x.loss ~= y.loss then return x.loss < y.loss end
		local tx, ty = byType[x.type] or 4, byType[y.type] or 4
		if tx ~= ty then return tx < ty end
		return x.id < y.id
	end
	t_sort(free, order); t_sort(check, order)
	t_sort(least, function(x, y)
		if (x.breaks ~= nil) ~= (y.breaks ~= nil) then return y.breaks ~= nil end
		return order(x, y)
	end)
	local function head(list, n)
		local out = { }
		for i = 1, math.min(#list, n) do t_insert(out, list[i]) end
		return out
	end
	local shown = head(free, limit)
	-- Each entry was refunded alone; small losses and attribute margins add up when several are
	-- refunded together, so check the shown set as a whole (greedy: keep each node only if the
	-- set stays free).
	local joint, jointChecked = { }, false
	if #shown > 1 then
		local function isFree(set)
			local r = judge(set)
			return r.loss <= RESPEC_FREE and not r.breaks and #r.other == 0
		end
		local all = { }
		for _, info in ipairs(shown) do all[info.node] = true end
		if os.clock() <= deadline + 2 then
			jointChecked = true
			if isFree(all) then
				for _, info in ipairs(shown) do t_insert(joint, info.id) end
			else
				local set = { }
				for _, info in ipairs(shown) do
					set[info.node] = true
					if os.clock() <= deadline + 2 and isFree(set) then t_insert(joint, info.id) else set[info.node] = nil end
				end
			end
		end
	end
	for _, info in ipairs(free) do info.node = nil end
	return { free = shown, freeTotal = #free, check = head(check, limit), checkTotal = #check,
		least = head(least, 3), candidates = #nodes, skipped = skipped, withDependents = withDependents,
		jointlyFree = jointChecked and joint or nil }
end

-- Calcs per second of max_seconds in rank_nodes (a fixed rate, so results do not depend on load).
local RANK_CALCS_PER_S = 60

-- Rank unallocated passives by the change of one PoB power stat (CalcsTab:PowerBuilder logic):
-- single-node delta for every reachable candidate (cached by modKey like PoB, nearest first),
-- then the full-path delta for the best `limit * 3` candidates so per-point value accounts for
-- travel nodes. Stops evaluating at `max_seconds` (the rest is counted as skipped). Empty jewel
-- sockets (kinds Socket) add nothing by themselves: they are listed nearest first.
-- With no free points, also refund suggestions (respecCandidates, own time budget).
function cmd.rank_nodes(a)
	local build = requireBuild()
	local spec = build.spec
	local stat = findPowerStat(a.metric or "FullDPS")
	local useFullDPS = stat.stat == "FullDPS"
	local maxDist = tonumber(a.max_distance) or 6
	local limit = tonumber(a.limit) or 10
	local maxSeconds = tonumber(a.max_seconds) or 12
	-- The budget is a calc count, not a clock: identical calls evaluate the identical node set
	-- (a clock cut differs run to run). The clock only caps pathological slowness.
	local calcBudget = math.max(20, math.floor(maxSeconds * RANK_CALCS_PER_S))
	local hardDeadline = os.clock() + maxSeconds * 3
	local kinds = { }
	for _, k in ipairs(a.kinds or { }) do
		local kind = NODE_KINDS[tostring(k):lower()]
		if not kind then fail("unknown node kind '" .. tostring(k) .. "'; known: Normal, Notable, Keystone, Socket, Ascendancy") end
		kinds[kind] = true
	end
	local nKinds = 0
	for _ in pairs(kinds) do nKinds = nKinds + 1 end
	local socketsOnly = kinds.Socket and nKinds == 1
	local function kindOk(node)
		if not next(kinds) then return true end
		return kinds[node.type] or (kinds.Ascendancy and node.ascendancyName ~= nil)
			or (kinds.Socket and isSocketNode(node)) or false
	end
	local budget = pointBudget(build)
	local granted = build.calcsTab.mainEnv.grantedPassives or { }
	local calcFunc, calcBase = build.calcsTab:GetMiscCalculator()
	local savedView = build.viewMode
	build.viewMode = "CALCS"   -- "TREE" forces FullDPS on every calc (Calcs.lua getMiscCalculator)
	local clearMetric = CLEAR_METRIC_SET[stat.stat] or false
	local baseVal = statValue(calcBase, stat, function() return calcFunc({ }, useFullDPS) end)
	local dpsBase = clearMetric and (finite(calcBase[CLEAR_DAMAGE_STAT]) or 0) or nil
	local cache, cands, evaluated, skippedAsc = { }, { }, 0, 0
	local respec
	-- Ascendancy nodes only of the build's own ascendancy, and only within the points left.
	local function ascendancyOk(node)
		if not node.ascendancyName then return true end
		if node.ascendancyName ~= spec.curAscendClassName or node.isMultipleChoiceOption then return false end
		local cost = 0
		for _, pn in ipairs(node.path) do
			if pn.ascendancyName and not pn.isMultipleChoiceOption then cost = cost + 1 end
		end
		if cost > budget.ascendancyFree then skippedAsc = skippedAsc + 1; return false end
		return true
	end
	local skipped, pathEstimated = 0, 0
	local reserve = limit * 3      -- full-path calcs kept for the shortlist
	-- metric delta and, for a clear metric, the damage delta of the same calculation; a clear
	-- metric that measures sub-effect stat sets costs one calc more each (counted in `evaluated`)
	local function measure(set)
		local function calc()
			evaluated = evaluated + 1
			return calcFunc({ addNodes = set }, useFullDPS)
		end
		local o = calc()
		local dd = clearMetric and ((finite(o[CLEAR_DAMAGE_STAT]) or 0) - dpsBase) or nil
		return finite(statValue(o, stat, calc) - baseVal) or 0, dd
	end
	local ok, err = pcall(function()
		local eligible = { }
		for id, node in pairs(spec.nodes) do
			local dist = node.pathDist or 1000
			local hasMods = node.modKey and node.modKey ~= ""
			if not node.alloc and node.path and (hasMods or (kinds.Socket and isSocketNode(node))) and not granted[id]
				and node.type ~= "ClassStart" and node.type ~= "AscendClassStart"
				and dist <= maxDist and kindOk(node) and ascendancyOk(node) then
				t_insert(eligible, { node = node, dist = dist, hasMods = hasMods })
			end
		end
		-- nearest first, so a run cut off by the time budget has ranked the closest nodes
		t_sort(eligible, function(x, y)
			if x.dist ~= y.dist then return x.dist < y.dist end
			return x.node.id < y.node.id
		end)
		for _, c in ipairs(eligible) do
			if not c.hasMods then
				c.delta = 0                    -- an empty socket: its value is the jewel put in it
				t_insert(cands, c)
			else
				local v = cache[c.node.modKey]
				if v == nil and (evaluated >= calcBudget - reserve or os.clock() > hardDeadline) then
					skipped = skipped + 1
				else
					if v == nil then
						local d, dd = measure({ [c.node] = true })
						v = { d, dd }
						cache[c.node.modKey] = v
					end
					c.delta, c.dpsDelta = v[1], v[2]
					t_insert(cands, c)
				end
			end
		end
		t_sort(cands, function(x, y)
			if x.delta ~= y.delta then return x.delta > y.delta end
			if x.dist ~= y.dist then return x.dist < y.dist end
			return x.node.id < y.node.id
		end)
		-- full-path deltas: always for the best `limit` (the ones shown), then the rest of the
		-- shortlist while the calc budget lasts
		for i = 1, math.min(#cands, limit * 3) do
			local c = cands[i]
			if #c.node.path > 1 and os.clock() <= hardDeadline and (i <= limit or evaluated < calcBudget) then
				local set = { }
				for _, pn in ipairs(c.node.path) do set[pn] = true end
				c.pathDelta, c.dpsPathDelta = measure(set)
			else
				if #c.node.path > 1 then c.estimated = true; pathEstimated = pathEstimated + 1 end
				c.pathDelta, c.dpsPathDelta = c.delta, c.dpsDelta
			end
		end
		if budget.free <= 0 and a.respec ~= false then
			respec = respecCandidates(build, calcFunc, granted, limit, os.clock() + math.max(2, maxSeconds / 2))
		end
	end)
	build.viewMode = savedView
	if not ok then error(err, 0) end
	local top = { }
	for i = 1, math.min(#cands, limit * 3) do t_insert(top, cands[i]) end
	t_sort(top, function(x, y)
		local dx, dy = #x.node.path, #y.node.path
		if socketsOnly then
			if dx ~= dy then return dx < dy end
			if x.pathDelta ~= y.pathDelta then return x.pathDelta > y.pathDelta end
		else
			local px, py = x.pathDelta / dx, y.pathDelta / dy
			if px ~= py then return px > py end
			if dx ~= dy then return dx < dy end
		end
		return x.node.id < y.node.id
	end)
	local res = { }
	for i = 1, math.min(#top, limit) do
		local c = top[i]
		local info = nodeInfo(c.node)
		info.distance = #c.node.path
		info.delta = finite(c.delta) or 0
		info.pathDelta = finite(c.pathDelta) or 0
		info.perPoint = finite(c.pathDelta / #c.node.path) or 0
		info.estimated = c.estimated or nil
		info.socket = isSocketNode(c.node) or nil
		if clearMetric then
			info.dpsDelta = finite(c.dpsDelta) or 0
			info.dpsPathDelta = finite(c.dpsPathDelta) or 0
		end
		-- node.path runs from the target back to the tree; show it in allocation order
		info.path = { }
		for i = #c.node.path, 1, -1 do
			local pn = c.node.path[i]
			t_insert(info.path, { id = pn.id, name = pn.dn })
		end
		t_insert(res, info)
	end
	return { metric = stat.stat, base = finite(baseVal) or 0, candidates = #cands, calcs = evaluated, results = res,
		dpsMetric = clearMetric and CLEAR_DAMAGE_STAT or nil, dpsBase = dpsBase,
		points = budget, skippedAscendancy = skippedAsc, respec = respec, skipped = skipped,
		pathEstimated = pathEstimated, maxSeconds = maxSeconds, calcBudget = calcBudget }
end

-- PoE2 skill gems hold at most this many supports; PoB does not track a gem's socket count.
local MAX_SUPPORTS = 5

local function buildHasMinions(build)
	for _, g in ipairs(build.skillsTab.socketGroupList) do
		if g.enabled ~= false then
			for _, s in ipairs(g.displaySkillList or { }) do
				if s.minion or (s.skillTypes and (s.skillTypes[SkillType.CreatesMinion] or s.skillTypes[SkillType.Minion])) then
					return (s.activeEffect and s.activeEffect.grantedEffect and s.activeEffect.grantedEffect.name) or "a minion skill"
				end
			end
		end
	end
	return nil
end

-- A support whose effect needs an enemy to die (on-kill / on-death explosions, Bounty, Culling):
-- worth nothing against a single boss, whatever PoB adds for it to FullDPS.
local ON_KILL_PATTERNS = { "%f[%a]kills?%f[%A]", "%f[%a]killing%f[%A]", "%f[%a]killed%f[%A]", "on death",
	"%f[%a]dies%f[%A]", "%f[%a]slain%f[%A]", "%f[%a]culling", "on%-kill" }
local function onKillEffect(text)
	local l = (text or ""):lower()
	for _, p in ipairs(ON_KILL_PATTERNS) do
		if l:find(p) then return true end
	end
	return false
end

-- Distance to the enemy assumed by rank_supports: the config value when the user set it, else
-- PoB's default (2 m) for melee and RANGED_DISTANCE for a ranged/projectile skill: PoB's 2 m is
-- melee range, and distance-scaling supports (Close Combat, Longshot) swing on it.
local RANGED_DISTANCE = 50     -- PoB units (10 = 1 metre)
local function distanceAssumption(build, skill)
	local ct = build.configTab
	local t = skill and skill.skillTypes or { }
	local ranged = (t[SkillType.RangedAttack] or t[SkillType.Projectile]) and not t[SkillType.Melee] and true or false
	local current = tonumber(configValue(build, "enemyDistance")) or 20
	if ct.input.enemyDistance ~= nil then
		return { enemyDistance = current, source = "set in config", ranged = ranged }
	end
	if ranged then
		return { enemyDistance = RANGED_DISTANCE, ranged = true, override = true,
			source = s_format("assumed for a ranged skill (PoB's default %g = %g m is melee range)", current, current / 10) }
	end
	return { enemyDistance = current, source = "PoB default (melee range)", ranged = false }
end

-- What a support's PoB delta depends on: a usage condition PoB does not model (Hit and Run),
-- mods gated by conditions/multipliers (with the config option that sets them), minions.
local function supportCaveats(build, gemData, hasMinions)
	local ge = gemData.grantedEffect
	local f = { }
	for _, t in ipairs(ge.addSkillTypes or { }) do
		if t == SkillType.HasUsageCondition then
			f.usage = "has a usage condition PoB does not model: " .. clean(ge.description or "")
		end
	end
	local seen, conds, needsMinion = { }, { }, false
	for _, set in pairs(ge.statSets or { }) do
		for _, entry in pairs(type(set) == "table" and set.statMap or { }) do
			for _, m in ipairs(type(entry) == "table" and entry or { }) do
				for _, tag in ipairs(type(m) == "table" and m or { }) do
					if type(tag) == "table" and tag.type == "DistanceRamp" then f.distance = true end
					if type(tag) == "table" and (tag.type == "Condition" or tag.type == "ActorCondition"
						or tag.type == "MultiplierThreshold" or tag.type == "Multiplier") then
						for _, var in ipairs(tag.varList or { tag.var }) do
							if var:match("Minion") then needsMinion = true end
							local key = (tag.actor and tag.actor .. ":" or "") .. (tag.neg and "not " or "") .. var
							if not seen[key] and #conds < 4 then
								seen[key] = true
								local c = { condition = key }
								local opt = configForCondition(var, tag.actor)
								if opt then
									c.config = opt.var
									c.value = configValue(build, opt.var)
									-- the config option is on, so the PoB gain assumes the condition holds
									c.active = (not tag.neg and c.value ~= nil and c.value ~= false and c.value ~= 0
										and c.value ~= "") or nil
								end
								t_insert(conds, c)
							end
						end
					end
				end
			end
		end
	end
	if #conds > 0 then f.conditions = conds end
	if onKillEffect(ge.description) then f.onKill = true end
	if needsMinion or (ge.description or ""):find("your Minion", 1, true) then
		f.needsMinion = hasMinions or true
		if not hasMinions then f.notApplicable = "only works with a Minion; the build has none" end
	end
	return f
end

local function gemFamily(gemData)
	return gemData.gemFamily or gemData.name
end

-- Rank support gems for a skill group by PoB delta of one power stat
-- (GemSelectControl:CalcOutputWithThisGem logic: the gem list is edited in place for each calc).
--   add:     each compatible, unused support in an extra slot;
--   replace: each candidate swapped in for every current support (or only gem `index`); the best
--            swap per candidate is reported with the per-slot deltas. Candidates for replace are
--            the best `limit * 3` (min 20) by add-delta, since a support that loses as an extra
--            gem does not win as a swap.
--   auto:    replace when the group already holds MAX_SUPPORTS supports, else add.
-- Supports that need minions the build lacks are dropped; non-positive deltas are dropped.
-- The group is made PoB's main skill for the run (withMainGroup), so its own and its minions'
-- output is what changes. Metric "auto": minion skill -> its minions' CombinedDPS; a group in
-- Full DPS (or no Full DPS at all) -> FullDPS; otherwise the group's own CombinedDPS.
-- Calcs use PoB's fast gem-sorting options (GemSelectControl:UpdateSortCache) and stop at
-- `max_seconds`; candidates are tried in name order so a cut-off run is deterministic.
function cmd.rank_supports(a)
	local build = requireBuild()
	local group, groupIndex = resolveGroup(build, a.group)
	local limit = tonumber(a.limit) or 10
	local deadline = os.clock() + (tonumber(a.max_seconds) or 12)
	if not group.displaySkillList or not group.displaySkillList[1] then
		fail("skill group #" .. groupIndex .. " has no active skill PoB can evaluate")
	end
	local gemList = group.gemList
	local current, families = { }, { }
	for gi, gem in ipairs(gemList) do
		if gem.gemData and isSupport(gem) then
			t_insert(current, { index = gi, name = gemLabel(gem), gem = gem, wasEnabled = gem.enabled ~= false })
			families[gemFamily(gem.gemData)] = gi
		end
	end
	local replaceIndex = tonumber(a.index)
	local mode = a.mode or "auto"
	if replaceIndex then
		local found = false
		for _, c in ipairs(current) do if c.index == replaceIndex then found = true end end
		if not found then
			local names = { }
			for _, c in ipairs(current) do t_insert(names, c.index .. ":" .. c.name) end
			fail("gem #" .. replaceIndex .. " of group #" .. groupIndex .. " is not a support; supports: " .. t_concat(names, ", "))
		end
		mode = "replace"
	end
	if mode == "auto" then mode = #current >= MAX_SUPPORTS and "replace" or "add" end
	if mode ~= "add" and mode ~= "replace" then fail("mode must be auto, add or replace") end
	if mode == "replace" and #current == 0 then fail("skill group #" .. groupIndex .. " has no supports to replace; use mode=add") end

	local used = { }
	for _, g in ipairs(build.skillsTab.socketGroupList) do
		for _, gem in ipairs(g.gemList) do
			if gem.gemData then used[gem.gemData.grantedEffectId or gem.gemData.id] = true end
		end
	end
	local hasMinions = buildHasMinions(build)
	local isMain = groupIndex == build.mainSocketGroup
	-- supports of a minion skill act on its own minions: "needs a Minion" is no caveat there
	local minionGroup = createsMinion(groupActiveSkill(group))
	local distance = distanceAssumption(build, groupActiveSkill(group))
	-- compatible, unused supports in name order
	local pool = { }
	for gemId, gemData in pairs(build.data.gems) do
		local ge = gemData.grantedEffect
		if ge and ge.support and not used[gemData.grantedEffectId or gemId] then
			for _, activeSkill in ipairs(group.displaySkillList) do
				if calcLib.canGrantedEffectSupportActiveSkill(ge, activeSkill) then t_insert(pool, gemData); break end
			end
		end
	end
	t_sort(pool, function(x, y) return x.name < y.name end)
	local function run()
		local calcFunc, calcBase
		if isMain then
			calcFunc, calcBase = build.calcsTab:GetMiscCalculator()
		else
			calcFunc, calcBase = build.calcsTab.calcs.getMiscCalculator(build)
		end
		local metric, metricReason = a.metric, nil
		if metric == nil or tostring(metric):lower() == "auto" then
			if calcBase.Minion and minionGroup then
				metric, metricReason = "MinionCombinedDPS", "minion skill: its minions' CombinedDPS"
			elseif group.includeInFullDPS or calcBase.FullDPS == nil then
				metric, metricReason = "FullDPS", "skill counted in Full DPS"
			else
				metric, metricReason = "CombinedDPS", "group not included in Full DPS: its own CombinedDPS"
			end
		end
		local stat = findPowerStat(metric)
		local useFullDPS = stat.stat == "FullDPS"
		local clearMetric = CLEAR_METRIC_SET[stat.stat] or false
		local fast = { nodeAlloc = true, requirementsItems = true, requirementsGems = true,
			skipEHP = not needsEHP(stat.stat), fullDPSOnly = useFullDPS }
		local function recalc() return calcFunc(nil, useFullDPS, fast) end
		local baseVal = statValue(calcBase, stat, recalc)
		local dpsBase = clearMetric and (finite(calcBase[CLEAR_DAMAGE_STAT]) or 0) or nil
		local tieEps = math.max(math.abs(baseVal) * 1e-4, 1e-6)
		local savedView = build.viewMode
		build.viewMode = "CALCS"
		local slotIndex = #gemList + 1
		local displayGemList = group.displayGemList
		local function makeGem(gemData)
			return {
				level = build.skillsTab:ProcessGemLevel(gemData), quality = 0, count = 1,
				enabled = true, enableGlobal1 = true, enableGlobal2 = true,
				gemId = gemData.id, nameSpec = gemData.name, skillId = gemData.grantedEffectId,
				gemData = gemData,
			}
		end
		-- metric delta and, for a clear metric, the damage delta of the same calculation
		local function delta()
			local o = recalc()
			local dps = clearMetric and ((finite(o[CLEAR_DAMAGE_STAT]) or 0) - dpsBase) or nil
			return finite(statValue(o, stat, recalc) - baseVal) or 0, dps
		end
		local cands, dropped, tried, skipped = { }, { }, 0, 0
		local saved = { }
		local ok, err = pcall(function()
			-- what each current support is worth: the loss when it is disabled
			for _, c in ipairs(current) do
				if c.gem.enabled ~= false then
					c.gem.enabled = false
					local d, dd = delta()
					c.value, c.dpsValue = -d, dd and -dd
					c.gem.enabled = true
					tried = tried + 1
				else
					c.value = 0
					c.disabled = true
				end
			end
			for _, gemData in ipairs(pool) do
				local famIdx = families[gemFamily(gemData)]
				-- two gems of one family cannot share a skill: add is illegal, replace only that gem
				if not (famIdx and mode == "add") and not (famIdx and replaceIndex and famIdx ~= replaceIndex) then
					local caveats = supportCaveats(build, gemData, hasMinions)
					if minionGroup then caveats.needsMinion = nil end
					if caveats.notApplicable then
						t_insert(dropped, { name = gemData.name, reason = caveats.notApplicable })
					elseif os.clock() > deadline then
						skipped = skipped + 1
					else
						gemList[slotIndex] = makeGem(gemData)
						local d, dd = delta()
						gemList[slotIndex] = nil
						tried = tried + 1
						t_insert(cands, { gemData = gemData, addDelta = d, addDps = dd, famIdx = famIdx, caveats = caveats })
					end
				end
			end
			t_sort(cands, function(x, y)
				if x.addDelta ~= y.addDelta then return x.addDelta > y.addDelta end
				return x.gemData.name < y.gemData.name
			end)
			if mode == "replace" then
				local evaluated = { }
				for i = 1, math.min(#cands, math.max(limit * 3, 20)) do
					local c = cands[i]
					local targets = { }
					for _, cur in ipairs(current) do
						if (c.famIdx and cur.index == c.famIdx) or (not c.famIdx and (not replaceIndex or cur.index == replaceIndex)) then
							t_insert(targets, cur)
						end
					end
					c.bySlot = { }
					for _, cur in ipairs(targets) do
						if os.clock() > deadline then
							skipped = skipped + 1
						else
							saved[cur.index] = gemList[cur.index]
							gemList[cur.index] = makeGem(c.gemData)
							local d, dd = delta()
							gemList[cur.index] = saved[cur.index]
							saved[cur.index] = nil
							tried = tried + 1
							t_insert(c.bySlot, { index = cur.index, name = cur.name, delta = d, dps = dd })
							-- best metric gain; for a clear metric an equal gain goes to the slot whose
							-- removal costs the least damage (not the first slot)
							if not c.delta or d > c.delta + (clearMetric and tieEps or 0)
								or (clearMetric and d >= c.delta - tieEps and (dd or 0) > (c.dps or 0)) then
								c.delta, c.dps, c.replace = d, dd, cur
							end
						end
					end
					if c.delta then t_insert(evaluated, c) end
				end
				cands = evaluated
			else
				for _, c in ipairs(cands) do c.delta, c.dps = c.addDelta, c.addDps end
			end
		end)
		gemList[slotIndex] = nil
		for idx, gem in pairs(saved) do gemList[idx] = gem end
		for _, c in ipairs(current) do if c.wasEnabled then c.gem.enabled = true end end
		group.displayGemList = displayGemList
		build.viewMode = savedView
		if not ok then error(err, 0) end
		t_sort(cands, function(x, y)
			if x.delta ~= y.delta then return x.delta > y.delta end
			return x.gemData.name < y.gemData.name
		end)
		local eps = math.max(math.abs(baseVal) * 1e-4, 1e-6)
		local res, nonPositive = { }, 0
		for _, c in ipairs(cands) do
			if c.delta > eps then
				if #res < 60 then
					local r = { name = c.gemData.name, id = c.gemData.id, delta = c.delta, dpsDelta = c.dps,
						level = build.skillsTab:ProcessGemLevel(c.gemData),
						lineage = (c.gemData.tags and c.gemData.tags.lineage) and true or nil }
					for k, v in pairs(c.caveats) do r[k] = v end
					if c.replace then
						r.replace = { index = c.replace.index, name = c.replace.name }
						if #c.bySlot > 1 or clearMetric then r.bySlot = c.bySlot end
					end
					t_insert(res, r)
				end
			else
				nonPositive = nonPositive + 1
			end
		end
		local cur = { }
		for _, c in ipairs(current) do
			t_insert(cur, { index = c.index, name = c.name, value = finite(c.value) or 0, disabled = c.disabled,
				dpsValue = clearMetric and (finite(c.dpsValue) or 0) or nil })
		end
		local skillName = group.displaySkillList[1].activeEffect and group.displaySkillList[1].activeEffect.grantedEffect.name
		local fullDpsGroups = { }
		for _, g in ipairs(build.skillsTab.socketGroupList) do
			if g.enabled ~= false and g.includeInFullDPS then t_insert(fullDpsGroups, clean(g.displayLabel or g.label or "?")) end
		end
		return { metric = stat.stat, metricReason = metricReason, group = groupIndex, skill = skillName,
			fullDpsGroups = fullDpsGroups, dpsMetric = clearMetric and CLEAR_DAMAGE_STAT or nil, dpsBase = dpsBase,
			base = finite(baseVal) or 0, mode = mode, supports = #current, maxSupports = MAX_SUPPORTS, current = cur,
			tried = tried, skipped = skipped, results = res, droppedNonPositive = nonPositive, droppedNotApplicable = dropped }
	end
	-- a full rebuild (as set_config does): PoB's GlobalCache and the cached misc calculator
	-- hold results computed at the old distance
	local ct = build.configTab
	if distance.override then
		ct.input.enemyDistance = distance.enemyDistance
		ct:BuildModList()
		rebuild(build)
	end
	local ok, res = pcall(function()
		if isMain then return run() end
		return withMainGroup(build, groupIndex, run)
	end)
	if distance.override then
		ct.input.enemyDistance = nil
		ct:BuildModList()
		rebuild(build)
	end
	if not ok then error(res, 0) end
	res.distance = { enemyDistance = distance.enemyDistance, metres = distance.enemyDistance / 10,
		source = distance.source, ranged = distance.ranged, assumed = distance.override }
	return res
end

-- Mutations: each returns the new summary; the host snapshots XML for undo.
function cmd.set_main_skill(a)
	local build = requireBuild()
	local group, i = resolveGroup(build, a.group)
	build.mainSocketGroup = i
	if a.skill then group.mainActiveSkill = tonumber(a.skill) end
	if a.part then
		rebuild(build)
		local active = group.displaySkillList and group.displaySkillList[group.mainActiveSkill or 1]
		if active and active.activeEffect and active.activeEffect.srcInstance then
			active.activeEffect.srcInstance.skillPart = tonumber(a.part)
		end
	end
	rebuild(build)
	return summary()
end

function cmd.set_config(a)
	local build = requireBuild()
	local varData = configByVar[a.key]
	if not varData then fail("unknown config option '" .. tostring(a.key) .. "'") end
	local ct = build.configTab
	local v = a.value
	local before = configValue(build, a.key)
	local savedInput, savedPlaceholder = ct.input[a.key], ct.placeholder[a.key]
	if v == nil then
		-- JSON null resets to what a new build has: input and placeholder as ConfigTab sets them
		-- (list options with a default index are stored explicitly, else apply() never runs).
		resetConfig(build, varData)
		v = ct.input[a.key]
	elseif varData.type == "check" then
		v = (v == true or v == "true" or v == 1 or v == "1")
	elseif NUMERIC_CONFIG[varData.type] then
		if v == false then v = 0 elseif v == true then v = 1 end
		v = tonumber(v)
		if v == nil or v ~= v then fail("config '" .. a.key .. "' needs a number") end
		if math.abs(v) > CONFIG_NUMBER_MAX then
			fail("config '" .. a.key .. "' = " .. tostring(v) .. " is out of range (|value| <= " .. CONFIG_NUMBER_MAX .. ")")
		end
		if (varData.type == "count" or varData.type == "countAllowZero") and v < 0 then
			fail("config '" .. a.key .. "' counts stacks/uses and cannot be negative")
		end
		if v == 0 and varData.type == "count" then
			-- BuildModList skips a "count" at 0 and applies the placeholder instead (e.g. 20 stacks
			-- of Critical Weakness), so an explicit 0 must zero the placeholder too.
			ct.placeholder[a.key] = 0
		end
	elseif varData.type == "list" then
		local okv, vals = false, { }
		for _, entry in ipairs(varData.list or { }) do
			t_insert(vals, tostring(entry.val))
			if tostring(entry.val) == tostring(v) then v = entry.val; okv = true end
		end
		if not okv then fail("config '" .. a.key .. "' must be one of: " .. t_concat(vals, ", ")) end
	elseif varData.type == "text" then
		v = tostring(v)
	end
	ct.input[a.key] = v
	ct:BuildModList()
	local after = configValue(build, a.key)
	if after == before then
		-- same effective value: leave the build exactly as it was (no undo step, no XML change)
		ct.input[a.key], ct.placeholder[a.key] = savedInput, savedPlaceholder
		ct:BuildModList()
		local s = summary()
		s.configChange = { key = a.key, before = before, after = after, default = configDefault(varData) }
		s.noChange = "config " .. a.key .. " already has the value " .. tostring(after)
		return s
	end
	rebuild(build)
	local s = summary()
	s.configChange = { key = a.key, before = before, after = after, default = configDefault(varData) }
	if a.key == "presetBossSkills" then s.configChange.note = BOSS_PRESET_NOTE end
	return s
end

function cmd.config_options(a)
	local build = requireBuild()
	local filter = a.filter and a.filter:lower()
	local res = { }
	for _, varData in ipairs(configOptions) do
		if varData.var and varData.label then
			local label = clean(varData.label)
			if not filter or varData.var:lower():find(filter, 1, true) or label:lower():find(filter, 1, true) then
				local e = { key = varData.var, label = label, type = varData.type,
					value = configValue(build, varData.var), default = configDefault(varData) }
				if varData.list then
					e.values = { }
					for _, entry in ipairs(varData.list) do t_insert(e.values, entry.val) end
				end
				if varData.var == "presetBossSkills" then e.note = BOSS_PRESET_NOTE end
				t_insert(res, e)
			end
		end
	end
	return { options = res }
end

-- Config options the build sets away from a fresh build's value, with the FullDPS each one
-- would give at its default (one option reset at a time, everything else as configured).
-- Stack counts are tried first, then on/off conditions, then lists; at most `max_calcs`
-- recalcs within `max_seconds`. Options PoB hides for this build (ConfigTab control `shown`:
-- ifSkill/ifNode/ifOption...) cannot change the numbers and are skipped.
local ASSUMPTION_ORDER = { count = 1, integer = 1, countAllowZero = 1, float = 1, check = 2, list = 3 }

function cmd.config_assumptions(a)
	local build = requireBuild()
	local ct = build.configTab
	local deadline = os.clock() + (tonumber(a.max_seconds) or 8)
	local maxCalcs = tonumber(a.max_calcs) or 10
	local metric = { stat = "FullDPS" }
	local calcs = build.calcsTab.calcs
	local function dps()
		local _, out = calcs.getMiscCalculator(build)
		return data.powerStatList.GetFromOutput(out, metric)
	end
	-- Options the player set with build_set_config ({key = value set}): still listed, but kept as
	-- set in the all-defaults recalculation while the build has that value.
	local userSet = { }
	for k, v in pairs(type(a.user_config) == "table" and a.user_config or { }) do
		if configByVar[k] and tostring(configValue(build, k)) == tostring(v) then userSet[k] = true end
	end
	local cands = { }
	for var, varData in pairs(configByVar) do
		local order = ASSUMPTION_ORDER[varData.type]
		local control = ct.varControls and ct.varControls[var]
		local okShown, shown = true, true
		if control then okShown, shown = pcall(function() return control:GetProperty("shown") end) end
		if order and varData.apply and not var:match("^quest") and (not okShown or shown) then
			local value, default = configValue(build, var), configDefault(varData)
			if varData.type == "check" then value, default = value or false, default or false end
			-- an unset "count" applies nothing, i.e. 0 stacks
			if varData.type == "count" then value, default = value or 0, default or 0 end
			if default ~= nil and value ~= nil and value ~= default then
				t_insert(cands, { varData = varData, value = value, default = default, order = order })
			end
		end
	end
	t_sort(cands, function(x, y)
		if x.order ~= y.order then return x.order < y.order end
		return x.varData.var < y.varData.var
	end)
	local base = dps()
	local minLoss = (tonumber(a.threshold_pct) or 10) / 100
	-- Reset the given options, compute, put them back.
	local function dpsWithDefaults(list)
		local saved = { }
		for i, varData in ipairs(list) do
			saved[i] = { ct.input[varData.var], ct.placeholder[varData.var] }
			resetConfig(build, varData)
		end
		ct:BuildModList()
		local okCalc, v = pcall(dps)
		for i, varData in ipairs(list) do
			ct.input[varData.var], ct.placeholder[varData.var] = saved[i][1], saved[i][2]
		end
		ct:BuildModList()
		if not okCalc then error(v, 0) end
		return finite(v) or 0
	end
	local res, skipped, losers, combined = { }, 0, { }, nil
	local ok, err = pcall(function()
		for _, c in ipairs(cands) do
			if #res >= maxCalcs or os.clock() > deadline then
				skipped = skipped + 1
			else
				local v = dpsWithDefaults({ c.varData })
				if base > 0 and v < base * (1 - minLoss) and not userSet[c.varData.var] then
					t_insert(losers, { varData = c.varData, dps = v })
				end
				t_insert(res, { key = c.varData.var, label = clean(c.varData.label), type = c.varData.type,
					value = c.value, default = c.default, dps = v, userSet = userSet[c.varData.var] })
			end
		end
		-- all DPS-inflating options the player did not set, at their defaults together (they often multiply)
		if #losers == 1 then
			combined = losers[1].dps
		elseif #losers > 1 then
			local list = { }
			for _, l in ipairs(losers) do t_insert(list, l.varData) end
			combined = dpsWithDefaults(list)
		end
	end)
	ct:BuildModList()
	if not ok then error(err, 0) end
	local combinedKeys
	if combined then
		combinedKeys = { }
		for _, l in ipairs(losers) do t_insert(combinedKeys, l.varData.var) end
	end
	local userSetKeys = { }
	for k in pairs(userSet) do t_insert(userSetKeys, k) end
	t_sort(userSetKeys)
	return { metric = metric.stat, base = finite(base) or 0, assumptions = res, candidates = #cands, skipped = skipped,
		combinedDps = combined, combinedKeys = combinedKeys, userSetKeys = userSetKeys }
end

-- Minion damage of every enabled skill group that summons minions (the main group's minions are
-- already in summary.stats.Minion), each computed with that group as PoB's main skill.
function cmd.minion_dps(a)
	local build = requireBuild()
	local calcs = build.calcsTab.calcs
	local res = { }
	for i, group in ipairs(build.skillsTab.socketGroupList) do
		local skill = groupActiveSkill(group)
		if group.enabled and i ~= build.mainSocketGroup and createsMinion(skill) then
			local entry = withMainGroup(build, i, function()
				local env = calcs.initEnv(build, "CALCULATOR")
				calcs.perform(env)
				local m = env.minion
				if not m then return nil end
				local out = m.output
				return { group = i, skill = skill.activeEffect.grantedEffect.name,
					minion = m.minionData and m.minionData.name, CombinedDPS = finite(out.CombinedDPS) or 0,
					TotalDPS = finite(out.TotalDPS) or 0, Life = finite(out.Life) }
			end)
			if entry then t_insert(res, entry) end
		end
	end
	return { groups = res }
end

-- Clear numbers of the other damaging skill groups (not the main one, minion and movement/
-- utility skills left out): each enabled group computed as PoB's main skill, as minion_dps does.
function cmd.clear_alt(a)
	local build = requireBuild()
	local calcs = build.calcsTab.calcs
	local res = { }
	for i, group in ipairs(build.skillsTab.socketGroupList) do
		local skill = groupActiveSkill(group)
		if group.enabled ~= false and i ~= build.mainSocketGroup and skill and skill.activeEffect
			and not createsMinion(skill) and not isUtilitySkill(skill) then
			local ok, entry = pcall(withMainGroup, build, i, function()
				local function calc()
					local env = calcs.initEnv(build, "CALCULATOR")
					calcs.perform(env)
					return env.player.output
				end
				local o = calc()
				local dps = finite(o.CombinedDPS) or 0
				if dps < 1 then return nil end   -- herald/buff groups with a token number
				local cs = clearStats(o, calc)
				local secondary = 0
				for _, s in ipairs(cs.ClearSecondary or { }) do secondary = secondary + (s.ProjectileCount or 0) end
				return { group = i, skill = skill.activeEffect.grantedEffect.name, dps = dps,
					AreaOfEffectRadius = finite(o.AreaOfEffectRadius),
					AreaOfEffectRadiusSecondary = finite(o.AreaOfEffectRadiusSecondary),
					ProjectileCount = finite(o.ProjectileCount), ChainMax = finite(o.ChainMax),
					SecondaryProjectiles = secondary > 0 and secondary or nil, ClearIndex = cs.ClearIndex }
			end)
			if ok and entry then t_insert(res, entry) end
		end
	end
	return { groups = res }
end

-- Readable mod line of an item: ranged lines resolved to their rolled value, unmodelled ones tagged.
local function modLineText(modLine)
	local line = modLine.line
	if modLine.range and line:match("%(%-?[%d%.]+%-%-?[%d%.]+%)") then
		line = itemLib.applyRange(line, modLine.range, modLine.valueScalar, modLine.corruptedRange)
	end
	line = clean(line):gsub("\n", " / ")
	return modLine.extra and (line .. " [not modelled by PoB]") or line
end

-- Equipped items with their mods by group, and (with_text) PoB item text that
-- what_if_item/equip_item accept unchanged.
function cmd.items(a)
	local build = requireBuild()
	local want
	if a.slot then want = resolveSlot(build, a.slot).slotName end
	local res = { }
	for _, e in ipairs(equippedItems(build)) do
		if not want or e.slot == want then
			local it = e.item
			local function lines(list)
				local out = { }
				for _, ml in ipairs(list or { }) do
					if it:CheckModLineVariant(ml) then t_insert(out, modLineText(ml)) end
				end
				return out
			end
			local entry = { slot = e.slot, rarity = it.rarity, name = it.title or it.name, base = it.baseName,
				ilvl = it.itemLevel, quality = it.quality, corrupted = it.corrupted or nil,
				implicit = lines(it.implicitModLines), explicit = lines(it.explicitModLines),
				rune = lines(it.runeModLines), enchant = lines(it.enchantModLines) }
			if it.armourData then
				local d = obj({ })
				for _, k in ipairs({ "Armour", "Evasion", "EnergyShield", "Ward" }) do
					if (it.armourData[k] or 0) > 0 then d[k] = it.armourData[k] end
				end
				if next(d) then entry.defences = d end
			end
			if a.with_text then entry.item_text = it:BuildRaw() end
			t_insert(res, entry)
		end
	end
	return { items = res }
end

-- The allocated tree: keystones, notables, ascendancy nodes, lines PoB does not model, small-node
-- counts by name, every jewel socket of the tree with its status (filled + jewel mods, empty, or
-- unallocated with the path to it) and the point budget incl. weapon-set points.
function cmd.tree(a)
	local build = requireBuild()
	local spec = build.spec
	local nearest = tonumber(a.sockets) or 5
	local keystones, notables, asc, small, unmodelled = { }, { }, { }, obj({ }), { }
	local smallTotal, weaponSet = 0, { 0, 0 }
	for _, node in pairs(spec.allocNodes) do
		local mode = node.allocMode or 0
		local info = { id = node.id, name = node.dn }
		if mode == 1 or mode == 2 then
			weaponSet[mode] = weaponSet[mode] + 1
			info.weaponSet = mode
		end
		if node.type == "ClassStart" or node.type == "AscendClassStart" or isSocketNode(node) then
			-- start nodes carry nothing; sockets are listed below
		elseif node.ascendancyName then
			info.ascendancy = node.ascendancyName
			t_insert(asc, info)
		elseif node.type == "Keystone" then
			t_insert(keystones, info)
		elseif node.type == "Notable" then
			t_insert(notables, info)
		else
			smallTotal = smallTotal + 1
			small[node.dn or "?"] = (small[node.dn or "?"] or 0) + 1
		end
		for i, mod in ipairs(node.mods or { }) do
			if mod.extra then
				t_insert(unmodelled, { id = node.id, name = node.dn, line = clean(node.sd and node.sd[i] or tostring(mod.extra)) })
			end
		end
	end
	local byId = function(x, y) return x.id < y.id end
	t_sort(keystones, byId); t_sort(notables, byId); t_sort(asc, byId); t_sort(unmodelled, byId)
	local sockets, open, unreachable = { }, { }, 0
	for id, node in pairs(spec.nodes) do
		if isSocketNode(node) and (not node.ascendancyName or node.ascendancyName == spec.curAscendClassName) then
			-- the jewel in the socket, allocated or not (a refunded path leaves its jewel in place)
			local itemId = spec.jewels and spec.jewels[id]
			local slot = build.itemsTab.sockets and build.itemsTab.sockets[id]
			if (not itemId or itemId == 0) and slot then itemId = slot.selItemId end
			local socketItem = itemId and itemId > 0 and build.itemsTab.items[itemId] or nil
			if node.alloc then
				local item = socketItem
				local e = { id = id, name = node.dn, slot = "Jewel " .. id, status = item and "filled" or "empty" }
				if item then
					e.jewel = item.title or item.name
					e.base = item.baseName
					e.rarity = item.rarity
					e.mods = { }
					for _, key in ipairs({ "implicitModLines", "explicitModLines", "enchantModLines", "runeModLines" }) do
						for _, ml in ipairs(item[key] or { }) do
							if item:CheckModLineVariant(ml) then t_insert(e.mods, modLineText(ml)) end
						end
					end
				end
				t_insert(sockets, e)
			elseif node.path then
				local path = { }
				for i = #node.path, 1, -1 do t_insert(path, node.path[i].id .. ":" .. tostring(node.path[i].dn)) end
				local e = { id = id, name = node.dn, slot = "Jewel " .. id, status = "unallocated",
					distance = #node.path, path = path }
				if socketItem then
					-- inactive until the socket is allocated again; never "empty"
					e.status = "unallocated_with_jewel"
					e.jewel = socketItem.title or socketItem.name
					t_insert(sockets, { id = id, name = node.dn, slot = e.slot, status = e.status, jewel = e.jewel,
						distance = e.distance, path = path })
				end
				t_insert(open, e)
			else
				unreachable = unreachable + 1
			end
		end
	end
	t_sort(sockets, byId)
	t_sort(open, function(x, y)
		if x.distance ~= y.distance then return x.distance < y.distance end
		return x.id < y.id
	end)
	local nearestEmpty
	for _, s in ipairs(sockets) do
		if s.status == "empty" then nearestEmpty = { id = s.id, distance = 0, slot = s.slot }; break end
	end
	if not nearestEmpty then
		for _, o in ipairs(open) do
			if o.status == "unallocated" then
				nearestEmpty = { id = o.id, distance = o.distance, slot = o.slot, path = o.path }
				break
			end
		end
	end
	local reachable = { }
	for i = 1, math.min(#open, nearest) do t_insert(reachable, open[i]) end
	local budget = pointBudget(build)
	budget.weaponSet1, budget.weaponSet2 = weaponSet[1], weaponSet[2]
	return { class = spec.curClassName, ascendancy = spec.curAscendClassName, points = budget,
		keystones = keystones, notables = notables, ascendancyNodes = asc, small = small, smallTotal = smallTotal,
		unmodelled = unmodelled, sockets = sockets, nearestUnallocatedSockets = reachable,
		unallocatedSockets = #open, unreachableSockets = unreachable, nearestEmptySocket = nearestEmpty }
end

function cmd.equip_item(a)
	local build = requireBuild()
	local slot = resolveSlot(build, a.slot)
	local item, normalised = newItem(a.item_text)
	if not build.itemsTab:IsItemValidForSlot(item, slot.slotName) then
		fail("item '" .. tostring(item.name) .. "' cannot go in slot " .. slot.slotName)
	end
	build.itemsTab:AddItem(item, true)
	slot:SetSelItemId(item.id)
	build.itemsTab:PopulateSlots()
	rebuild(build)
	local s = summary()
	s.equipped = itemHeader(item)
	s.equipped.normalised = normalised or nil
	return s
end

-- Allocated nodes by id with their info (taken while allocated: attribute nodes show their chosen
-- attribute, and the weapon set they belong to).
local function allocSnapshot(spec)
	local snap = { }
	for id, node in pairs(spec.allocNodes) do
		if node.type ~= "ClassStart" and node.type ~= "AscendClassStart" then snap[id] = nodeInfo(node) end
	end
	return snap
end

local function snapshotDiff(before, after)
	local out = { }
	for id, info in pairs(before) do if not after[id] then t_insert(out, info) end end
	t_sort(out, function(x, y) return x.id < y.id end)
	return out
end

-- PoB's level "Auto" mode (Build.lua EstimatePlayerProgress) re-derives the character level from
-- the points spent on every rebuild, so a respec would silently move the level and with it life,
-- mana, attributes and the enemy level. The level is kept and the mode set to Manual, as PoB's
-- own level box does when a level is typed in.
local function keepLevel(build, level)
	if build.characterLevel == level then return nil end
	local derived = build.characterLevel
	build.characterLevel = level
	build.characterLevelAutoMode = false
	if build.controls.levelScalingButton then build.controls.levelScalingButton.label = "Manual" end
	if build.controls.characterLevel then build.controls.characterLevel:SetText(level) end
	build.configTab:BuildModList()
	rebuild(build)
	return { kept = level, pobAutoLevel = derived }
end

function cmd.alloc_nodes(a)
	local build = requireBuild()
	local spec = build.spec
	local level, before = build.characterLevel, allocSnapshot(spec)
	local requested, already = { }, { }
	for _, ref in ipairs(a.nodes or { }) do
		local node = resolveNode(build, ref)
		if node.alloc then
			t_insert(already, nodeInfo(node))
		else
			if not node.path then fail("node " .. tostring(node.dn) .. " cannot be connected to the tree") end
			spec:AllocNode(node)
			t_insert(requested, node.id)
		end
	end
	if #requested == 0 then
		local names = { }
		for _, n in ipairs(already) do t_insert(names, n.id .. ":" .. tostring(n.name)) end
		local s = summary()
		s.noChange = "already allocated: " .. t_concat(names, ", ")
		return s
	end
	spec:SetWindowTitleWithBuildClass()
	rebuild(build)
	local levelKept = keepLevel(build, level)
	local after = allocSnapshot(spec)
	local added = { }
	for id in pairs(after) do
		if not before[id] then
			local info = after[id]
			info.path = true
			for _, rid in ipairs(requested) do if rid == id then info.path = nil end end
			t_insert(added, info)
		end
	end
	t_sort(added, function(x, y) return x.id < y.id end)
	local s = summary()
	s.allocated = added
	s.alreadyAllocated = #already > 0 and already or nil
	s.levelKept = levelKept
	return s
end

function cmd.dealloc_nodes(a)
	local build = requireBuild()
	local spec = build.spec
	local level, before = build.characterLevel, allocSnapshot(spec)
	local requested, notAlloc = { }, { }
	for _, ref in ipairs(a.nodes or { }) do
		local node = resolveNode(build, ref)
		if node.alloc then
			requested[node.id] = true
			spec:DeallocNode(node)
		else
			t_insert(notAlloc, node.id .. ":" .. tostring(node.dn))
		end
	end
	if not next(requested) then
		local s = summary()
		s.noChange = "not allocated: " .. t_concat(notAlloc, ", ")
		return s
	end
	rebuild(build)
	local levelKept = keepLevel(build, level)
	local removed = snapshotDiff(before, allocSnapshot(spec))
	local done, cascade = { }, { }
	for _, info in ipairs(removed) do
		if requested[info.id] then t_insert(done, info) else t_insert(cascade, info) end
	end
	local s = summary()
	s.deallocated = done
	s.alsoDeallocated = cascade
	s.levelKept = levelKept
	return s
end

function cmd.add_gem(a)
	local build = requireBuild()
	local group
	if a.group == "new" then
		group = { label = a.label or "", enabled = true, gemList = { } }
		t_insert(build.skillsTab.socketGroupList, group)
	else
		group = resolveGroup(build, a.group)
	end
	local gemData = findGem(build, a.name)
	t_insert(group.gemList, {
		nameSpec = gemData.name, gemId = gemData.id, skillId = gemData.grantedEffectId,
		level = tonumber(a.level) or build.skillsTab:ProcessGemLevel(gemData),
		quality = tonumber(a.quality) or 0, count = 1,
		enabled = true, enableGlobal1 = true, enableGlobal2 = true,
	})
	build.skillsTab:ProcessSocketGroup(group)
	rebuild(build)
	return summary()
end

function cmd.set_gem(a)
	local build = requireBuild()
	local group = resolveGroup(build, a.group)
	local idx = tonumber(a.index)
	local gem = idx and group.gemList[idx]
	if not gem then fail("no gem #" .. tostring(a.index) .. " in that group") end
	if a.remove then
		table.remove(group.gemList, idx)
	else
		if a.name then
			local gemData = findGem(build, a.name)
			gem.nameSpec, gem.gemId, gem.skillId, gem.gemData = gemData.name, gemData.id, gemData.grantedEffectId, nil
			if not a.level then gem.level = build.skillsTab:ProcessGemLevel(gemData) end
		end
		if a.level then gem.level = tonumber(a.level) end
		if a.quality then gem.quality = tonumber(a.quality) end
		if a.enabled ~= nil then gem.enabled = a.enabled and true or false end
	end
	build.skillsTab:ProcessSocketGroup(group)
	rebuild(build)
	return summary()
end

---------------------------------------------------------------------------------------------
-- Dispatcher: JSON in, JSON out. {ok=true,result=...} | {ok=false,error=...,fatal=bool,log=[...]}
---------------------------------------------------------------------------------------------
return function(request)
	local req = json.decode(request)
	local handler = req and cmd[req.cmd]
	if not handler then
		return json.encode({ ok = false, error = "unknown command " .. tostring(req and req.cmd) })
	end
	local logStart = #LOG
	local ok, res = xpcall(function() return handler(req.args or { }) end, function(e)
		if type(e) == "table" then return e end
		return { msg = tostring(e), trace = debug.traceback("", 2), fatal = true }
	end)
	if ok then
		return json.encode({ ok = true, result = res })
	end
	local tail = { }
	for i = math.max(logStart + 1, #LOG - 10), #LOG do t_insert(tail, LOG[i]) end
	return json.encode({
		ok = false, error = clean(tostring(res.msg)), trace = res.trace,
		fatal = (getmetatable(res) == Fatal) or res.fatal or false, log = tail,
	})
end
