"""Item and currency prices.

ninja.py     raw poe.ninja PoE2 economy endpoints (leagues, exchange overview, details/history)
exchange.py  GGG public currency-exchange hourly dumps (web.poecdn.com)
match.py     name normalisation and fuzzy matching (Exalted Orb vs Greater Exalted Orb)
settings.py  user overrides (league) in STATE_DB
api.py       what the rest of the code uses: current_league(), overview(), price_of(), convert()
"""
