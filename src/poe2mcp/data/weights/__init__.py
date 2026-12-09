"""Estimated mod spawn weights for PoE2.

PoE2 game files do not ship usable spawn weights (RePoE exports them as 0/1 flags), so the
crafting engine relies on community estimates. This package fetches them, maps each row to a
RePoE mod id in game.db and publishes them into `mod_weights_estimated` (docs/DATA_CONTRACT.md).

  poe2db.py        fetch + parse poe2db.tw "Modifiers Calc" item-class pages
  craftofexile.py  fetch + parse Craft of Exile's poe2 data file
  match.py         map staged rows to RePoE mod ids (game.db `mods`)
  store.py         schema, staging table, publishing, cross-source agreement
  refresh.py       refresh_all(): fetch + match + publish (CLI, data_refresh(only="weights"));
                   rematch_all(conn): no-network re-match of every source (run by the ingest)

The ingest re-matches staged rows after rebuilding `mods` but never fetches: new-patch weights
need refresh_all(), which bypasses the 7-day HTTP cache by itself when the game patch changed.
Usage from other subsystems (async):  `await refresh_all()`; from sync code:
`poe2mcp.http.run(refresh_all())`. After a re-ingest without network: `refresh_all(fetch=False)`.
"""

from poe2mcp.data.weights.refresh import refresh_all

__all__ = ["refresh_all"]
