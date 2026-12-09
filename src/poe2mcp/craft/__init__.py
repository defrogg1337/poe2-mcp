"""PoE2 crafting engine: rules by patch, weighted mod pools, exact odds, plans, Monte-Carlo checks.

Layout:
  model.py   data model (ModDef/BaseDef/ItemState) + rules loading (data/rules/craft_rules.yaml,
             built-in fallback for the core currencies)
  classes.py item-class phrase matching used by rules ("Martial Weapon", "Jewellery", ...)
  source.py  where mods/bases come from (GameRepo adapter, fixture source)
  pool.py    targets, projections and the candidate pool of one random pick
  engine.py  currency pipelines -> outcome distributions, odds with weight sensitivity,
             MDP plan search, Monte-Carlo validation
  prices.py  optional price provider (poe2mcp.prices if present)
"""
