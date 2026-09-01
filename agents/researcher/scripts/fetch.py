#!/usr/bin/env python3
"""Plain CLI fetch script, invoked via sys_os_shell.

Workaround for an Omnigent 0.7.0 runner bug: declaring this as a
`tools/python/*.py` @tool-decorated local tool on a NESTED sub-agent fails
with "tool file ... not found on disk" — the per-sub-agent runner-spec
staging step drops the file even though it's present in the cached bundle.
Running it as a plain script over os_env's shell sidesteps that staging
path entirely. Same requests+BeautifulSoup extraction as workflow-system's
skills/fetch.py (this project's sibling, before this bundle was split out
into its own standalone folder).
"""
import argparse
import json
import sys


def fetch(url: str, max_chars: int = 8000) -> dict:
    try:
        import requests
        from bs4 import BeautifulSoup

        headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}
        resp = requests.get(url, headers=headers, timeout=15)
        resp.raise_for_status()

        soup = BeautifulSoup(resp.text, "html.parser")

        for tag in soup(["script", "style", "nav", "footer", "header", "aside", "iframe", "noscript"]):
            tag.decompose()

        title = soup.title.get_text(strip=True) if soup.title else url

        main = soup.find("article") or soup.find("main") or soup.body or soup
        text = main.get_text(separator="\n", strip=True)

        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        content = "\n".join(lines)[:max_chars]

        return {"title": title, "url": url, "content": content}

    except Exception as e:
        return {"title": "", "url": url, "content": f"[Fetch error: {e}]"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Fetch a URL and extract readable text.")
    parser.add_argument("url", help="The URL to fetch")
    parser.add_argument("--max-chars", type=int, default=8000)
    args = parser.parse_args()
    print(json.dumps(fetch(args.url, args.max_chars)))
    sys.exit(0)
