"""CLI: `uv run python -m poe2mcp.kb <command>`.

  validate                      check data/content YAML (exit 1 if any entry is skipped)
  reindex                       rebuild kb.db from data/content + data/raw
  status                        counts per source / category
  search "<query>"              ranked results (debugging the ranking)
  crawl-wiki [Category:Name]    fetch a wiki category into data/raw/wiki (network)
  crawl-wiki-incremental        refetch pages changed since the last crawl (network)
  check-patches                 look for new official patch-note threads (network)
  bootstrap                     fresh clone: fetch the official patch notes listed in
                                data/patchnotes_sources.txt and the poe2wiki pages listed in
                                data/wiki_pages.txt into data/raw (not in the repository),
                                check for newer notes, reindex. Network, ~5 min at the request
                                budgets; resumable (existing files are skipped), safe to rerun.
"""

from __future__ import annotations

import json
import sys

from poe2mcp.http import run


def main(argv: list[str]) -> int:
    # Windows consoles default to a legacy code page; content has em-dashes and non-ASCII names.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cmd, args = argv[0], argv[1:]
    if cmd == "validate":
        from poe2mcp.kb.content import format_report, validate_content
        rep = validate_content()
        print(format_report(rep))
        return 0 if rep["ok"] else 1
    if cmd == "reindex":
        from poe2mcp.kb.index import reindex
        print(json.dumps(reindex(), indent=2, ensure_ascii=False))
        return 0
    if cmd == "status":
        from poe2mcp.kb.index import counts, ensure_fresh
        ensure_fresh(force_check=True)
        print(json.dumps(counts(), indent=2, ensure_ascii=False))
        return 0
    if cmd == "search":
        from poe2mcp.kb.index import ensure_fresh, excerpt, search
        ensure_fresh(force_check=True)
        q = " ".join(args)
        for r in search(q, limit=10):
            print(f"{r['score']:.3f}  [{r['source_kind']}/{r['category']}] patch={r['patch']} "
                  f"{r['confidence']}  {r['title']} > {r['section']}\n        {r['url']}\n"
                  f"        {excerpt(r['text'], q, 200)!r}")
        return 0
    if cmd == "crawl-wiki":
        from poe2mcp.kb.wiki import crawl_category
        print(json.dumps(run(crawl_category(*(args[:1] or ["Category:Game_mechanics"]))), indent=2))
        return 0
    if cmd == "crawl-wiki-incremental":
        from poe2mcp.kb.wiki import crawl_incremental
        print(json.dumps(run(crawl_incremental()), indent=2))
        return 0
    if cmd == "bootstrap":
        from poe2mcp.kb.bootstrap import bootstrap
        res = run(bootstrap(lambda m: print(m, flush=True)))
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res["ok"] else 1
    if cmd == "check-patches":
        from poe2mcp.kb.watch import check_new_patches
        print(json.dumps(run(check_new_patches()), indent=2, ensure_ascii=False))
        return 0
    print(f"unknown command {cmd!r}\n{__doc__}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
