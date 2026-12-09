"""Ingest pipeline: RePoE poe2 + GGG tree export (+ PoB unique texts) -> game.db."""

from poe2mcp.data.ingest.pipeline import PARTS, run_ingest

__all__ = ["PARTS", "run_ingest"]
