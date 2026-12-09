"""Build-guide tools: guide_import (Mobalytics / Maxroll / poe.ninja / any guide -> compact
structured summary) and guide_compare (what the player's PoB build lacks vs the guide).

Guide sites forbid automated access (see poe2mcp.guides.sites), so their URLs are never fetched:
the player saves the page or copies its text / PoB code in a browser and passes that here.
"""

from __future__ import annotations


def register(mcp) -> None:
    @mcp.tool()
    async def guide_import(url_or_text: str, variant: str | None = None, load_pob: bool = True) -> dict:
        """Read a build guide into a compact summary: title, class/ascendancy, main skills,
        supports per skill, key uniques, passive notes (keystones, notables, ascendancy), leveling
        notes, PoB code/link, source, fetched_at, guide_id.

        url_or_text: a guide's visible page text with its URL as the first line (an assistant with
        a browser opens the page the player asked for and reads it), a PoB code / pobb.in link,
        copied guide text, or a saved page path (.html — Mobalytics: every variant, gear, tree).
        This server never fetches mobalytics.gg, maxroll.gg or poe.ninja itself (their terms
        forbid automated access); for such a URL the answer says how to hand the guide over.
        variant: guide variant by name or 1-based number (default: the endgame one).
        load_pob: load a PoB code/link found in the guide into Path of Building (guide_build_id)."""
        from poe2mcp.guides import core   # lazy: keeps server start-up light

        try:
            return await core.import_guide(url_or_text, variant=variant, load_pob=load_pob)
        except (core.GuideError, OSError) as e:
            return {"error": str(e)}
        except Exception as e:  # noqa: BLE001 — an unexpected page format reads as a message
            return {"error": f"could not parse the guide: {type(e).__name__}: {str(e)[:300]}"}

    @mcp.tool()
    async def guide_compare(build_id: str, guide: str, variant: str | None = None) -> dict:
        """What your loaded build lacks compared with a guide: missing skills, missing supports per
        skill (and lower-tier ones), uniques missing, keystones/notables/ascendancy nodes missing,
        class mismatch.

        build_id: your build (build_load). guide: a guide_id from guide_import, or anything
        guide_import accepts. variant: guide variant name/number (default: endgame)."""
        from poe2mcp.guides import core

        try:
            return await core.compare(build_id, guide, variant=variant)
        except (core.GuideError, OSError, KeyError) as e:
            msg = e.args[0] if isinstance(e, KeyError) and e.args else str(e)
            return {"error": str(msg)}
        except Exception as e:  # noqa: BLE001 — PoB/engine errors read as a message, not a crash
            return {"error": f"{type(e).__name__}: {str(e)[:300]}"}
