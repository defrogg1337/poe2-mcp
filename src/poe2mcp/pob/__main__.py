"""PoB engine maintenance from a terminal.

    uv run python -m poe2mcp.pob check          active PoB-PoE2 release vs the latest upstream one
    uv run python -m poe2mcp.pob update [tag]   install and activate `tag` (default: latest release)

update downloads the release archive (~420 MB, ~45 MB kept on disk). Older checkouts stay
installed, so `update <old tag>` rolls back. A running MCP server switches its PoB worker to the
new checkout on its next build_* call.
"""

from __future__ import annotations

import asyncio
import json
import sys

from poe2mcp.pob import setup


async def _main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("check", "update") or len(argv) > 2 or (argv[0] == "check" and len(argv) > 1):
        print(__doc__.strip(), file=sys.stderr)
        return 2
    if argv[0] == "check":
        out = await setup.check_pob_update()
    else:
        out = await setup.update_pob(argv[1] if len(argv) > 1 else None)
    print(json.dumps(out, indent=1))
    return 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_main(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    sys.exit(main())
