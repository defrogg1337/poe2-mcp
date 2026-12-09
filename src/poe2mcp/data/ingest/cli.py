"""`uv run poe2mcp-ingest [--force] [--only repoe|tree]` — (re)build game.db from upstream data."""

from __future__ import annotations

import argparse
import json
import sys

from poe2mcp.data.ingest.pipeline import PARTS, run_ingest
from poe2mcp.http import run


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="poe2mcp-ingest", description=__doc__)
    ap.add_argument("--force", action="store_true",
                    help="re-download snapshots and re-ingest even if versions are unchanged")
    ap.add_argument("--only", choices=PARTS, help="ingest only this part")
    args = ap.parse_args(argv)
    result = run(run_ingest(only=args.only, force=args.force))
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 1 if result["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
