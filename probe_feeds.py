#!/usr/bin/env python3
"""
probe_feeds.py — fetch every configured feed once and report what it does.

WHY THIS EXISTS SEPARATELY

Feeds fail differently from APIs. An API returns a structured error; a feed
returns HTTP 403 and a block page, or HTTP 200 and zero items, or valid XML
whose <title> elements are empty. All three look like "it ran" from the
pipeline's point of view, and the last one is the Fierce bug that put empty
headlines in the database for a week.

So this probes each feed and reports the four things that distinguish those
cases: status, item count, how many items have a usable title and link, and
how many have a parseable date.

    python probe_feeds.py                 every feed
    python probe_feeds.py --name fierce   just the matching ones
    python probe_feeds.py --no-ua         ignore configured User-Agents

--no-ua is the diagnostic that matters for a 403: run it both ways. If the
feed works with a browser agent and 403s without, the block is UA-based and
the config override is the right fix. If it 403s both ways, the block is
something else -- IP, TLS fingerprint, Cloudflare -- and no User-Agent will
help, so the feed should come out of config rather than fail quietly.
"""

from __future__ import annotations

import argparse
import sys
import tomllib
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from context import RunContext                      # noqa: E402
from http_client import Session, HttpFailure, DeadlineExceeded  # noqa: E402
import sources.rss as rss                           # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", help="only feeds whose name contains this")
    ap.add_argument("--no-ua", action="store_true",
                    help="ignore configured User-Agents (403 diagnostic)")
    ap.add_argument("--term", default="renal fibrosis",
                    help="term to substitute into templated feeds")
    a = ap.parse_args()

    with open(HERE / "config.toml", "rb") as fh:
        cfg = tomllib.load(fh)
    feeds = cfg.get("sources", {}).get("rss", {}).get("feeds", [])
    if a.name:
        feeds = [f for f in feeds if a.name.lower() in f["name"].lower()]
    if not feeds:
        sys.exit("no matching feeds in config.toml")

    now = datetime.now(timezone.utc)
    ctx = RunContext(run_id=0, started_at=now,
                     deadline=now + timedelta(minutes=10), config=cfg,
                     db_path=HERE / "data" / "probe_feeds.db",
                     raw_dir=HERE / "data" / "raw",
                     cache_dir=HERE / "data" / "cache",
                     use_cache=False, dry_run=False)

    print(f"\nprobing {len(feeds)} feed(s)"
          f"{'  [User-Agent overrides IGNORED]' if a.no_ua else ''}\n")
    print(f"{'feed':26}{'kind':12}{'status':>7}{'items':>7}{'titled':>8}"
          f"{'dated':>7}  note")
    print("-" * 92)

    ok = broken = 0
    with Session(ctx, "rss") as session:
        for f in feeds:
            name, url = f["name"], f["url"]
            if "{term}" in url:
                url = url.replace("{term}", urllib.parse.quote(a.term))
                name = f"{name}[{a.term[:14]}]"
            if not f.get("enabled", True):
                print(f"{name:26}{f.get('kind','?'):12}{'—':>7}{'—':>7}"
                      f"{'—':>8}{'—':>7}  disabled in config")
                continue

            headers = None if a.no_ua else rss._feed_headers(f)
            try:
                r = session.get(url, headers=headers)
            except HttpFailure as e:
                broken += 1
                hint = ""
                if e.status == 403:
                    hint = ("blocked. Re-run with --no-ua to compare: if that "
                            "also 403s, no User-Agent will fix it")
                elif e.status == 404:
                    hint = "feed moved or retired"
                print(f"{name:26}{f.get('kind','?'):12}{e.status or '—':>7}"
                      f"{'—':>7}{'—':>8}{'—':>7}  {hint or e.body_excerpt[:40]}")
                continue
            except (DeadlineExceeded, Exception) as e:   # noqa: BLE001
                broken += 1
                print(f"{name:26}{f.get('kind','?'):12}{'ERR':>7}{'—':>7}"
                      f"{'—':>8}{'—':>7}  {type(e).__name__}: {str(e)[:36]}")
                continue

            try:
                items = rss.parse_feed(r.text, name, f.get("kind", "?"),
                                       ctx.logger)
            except Exception as e:                        # noqa: BLE001
                broken += 1
                print(f"{name:26}{f.get('kind','?'):12}{r.status:>7}{'—':>7}"
                      f"{'—':>8}{'—':>7}  not parseable XML: {str(e)[:30]}")
                continue

            titled = sum(1 for i in items if i["title"] and i["link"])
            dated = sum(1 for i in items if i["published_utc"])
            note = ""
            if not items:
                note = "200 but ZERO items -- moved or retired feed"
                broken += 1
            elif titled < len(items):
                note = (f"{len(items)-titled} item(s) with no title/link -- "
                        "the Fierce <a>-wrapped bug")
                broken += 1
            elif dated < len(items):
                note = f"{len(items)-dated} unparseable date(s)"
                ok += 1
            else:
                note = "healthy"
                ok += 1
            print(f"{name:26}{f.get('kind','?'):12}{r.status:>7}{len(items):>7}"
                  f"{titled:>8}{dated:>7}  {note}")

            if items and items[0]["published_raw"]:
                print(f"{'':26}  newest: {items[0]['published_raw']!r} "
                      f"-> {items[0]['published_utc']}")

    print(f"\n  {ok} usable, {broken} broken")
    print("  A feed that is 200-but-empty or 200-with-no-titles is WORSE than "
          "one that 403s:\n  it reports success and quietly stores nothing.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
