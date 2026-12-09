"""MCP tools for item text: parse what the player copied in game."""

from __future__ import annotations

import httpx

from poe2mcp.http import CircuitOpen, HttpError, SourceDisabled
from poe2mcp.items import NonEnglishItemText, parse_item
from poe2mcp.trade import client as tc
from poe2mcp.trade.categories import category_for_item_class

_NET_ERRORS = (tc.TradeError, HttpError, CircuitOpen, SourceDisabled, httpx.HTTPError, OSError)


def register(mcp) -> None:
    @mcp.tool()
    async def item_parse(item_text: str, match_stats: bool = True) -> dict:
        """Parse an item copied in game (Ctrl+C; Ctrl+Alt+C adds tiers and affix names) or PoB
        item text. ENGLISH game client text only: other client languages return an error
        (switch the game language to English and copy again). Returns base_type (also for
        identified magic items), item_class (inferred from the base for PoB text), mods.
        match_stats: map mod lines to trade stat ids and pseudo totals (cached trade data)."""
        before = tc.request_counts()
        notes: list[str] = []
        try:
            bases = await tc.base_types()
        except _NET_ERRORS as e:
            bases = None
            notes.append(f"trade base list unavailable ({type(e).__name__}); magic item base "
                         "taken from game data")
        try:
            item = parse_item(item_text, bases)
        except NonEnglishItemText as e:
            return {"error": str(e), "english_client_text_required": True}
        except ValueError as e:
            return {"error": str(e)}
        out = item.to_dict()
        out["trade_category"] = category_for_item_class(item.item_class)
        if match_stats and item.mods:
            try:
                idx = await tc.stat_index()
                matches = idx.match_item(item)
                out["mods"] = [m.to_dict() for m in item.mods]
                pseudo = idx.pseudo_totals(item, matches)
                if pseudo:
                    out["pseudo"] = {k: v["value"] for k, v in pseudo.items()}
                unmatched = [m.text for m, s in zip(item.mods, matches) if s is None]
                if unmatched:
                    out["unmatched_mods"] = unmatched
            except _NET_ERRORS as e:
                notes.append(f"stat ids unavailable ({e})")
        if notes:
            out["notes"] = notes
        out["source"] = "clipboard text; parser logic ported from Exiled-Exchange-2 (MIT)"
        if item.warnings or out.get("unmatched_mods"):
            out["confidence"] = "low (see warnings / unmatched_mods)"
        elif item.pob_format:
            out["confidence"] = "medium (PoB text: no tiers/affix types; item class from base)"
        else:
            out["confidence"] = "high" if item.advanced else "medium (plain Ctrl+C: no tiers/affix types)"
        if tc.budget(before).get("spent"):
            out["budget"] = tc.budget_line(before)
        return out
