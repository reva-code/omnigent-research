#!/usr/bin/env python3
"""Plain CLI search script, invoked via sys_os_shell.

Workaround for an Omnigent 0.7.0 runner bug: declaring this as a
`tools/python/*.py` @tool-decorated local tool on a NESTED sub-agent fails
with "tool file ... not found on disk" — the per-sub-agent runner-spec
staging step drops the file even though it's present in the cached bundle.
Running it as a plain script over os_env's shell sidesteps that staging
path entirely. Same DuckDuckGo-backed search logic as workflow-system's
skills/search.py (this project's sibling, before this bundle was split out
into its own standalone folder).
"""
import argparse
import json
import sys


def search(query: str, max_results: int = 10) -> list[dict]:
    try:
        from ddgs import DDGS

        results = []
        with DDGS() as ddgs:
            for r in ddgs.text(query, max_results=max_results):
                results.append({
                    "title": r.get("title", ""),
                    "url": r.get("href", ""),
                    "snippet": r.get("body", ""),
                })
        return results

    except ImportError:
        return [{"error": "Install ddgs: pip install ddgs"}]
    except Exception as e:
        return [{"error": f"Search failed: {e}"}]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Search the web for a query.")
    parser.add_argument("query", help="The search query string")
    parser.add_argument("--max-results", type=int, default=10)
    args = parser.parse_args()
    print(json.dumps(search(args.query, args.max_results)))
    sys.exit(0)
