#!/usr/bin/env python3
"""
purge_source.py — remove raw data for a source that was collected out of scope.

The raw archive is immutable BY DEFAULT, and that rule has earned its keep: it
is why wrong extraction paths cost a re-run instead of a refetch. This tool is
the deliberate exception, and it exists because immutability protects data that
should have been collected, not data that should not.

The provoking case: the per-CIK EDGAR submissions fetcher took its CIKs from
organization names in other tables, and stem matching turned Yale University
into "Yale Transaction Finders" and Northwestern University into "NorthWestern
Energy". The pipeline then downloaded 194 filings from a Montana electric
utility. Those filings are not kidney-fibrosis intelligence that we parsed
badly -- they are not kidney-fibrosis intelligence at all, and keeping them
means every org query, every entity count and every API response has to carry
them.

    python purge_source.py --list
    python purge_source.py edgar_company edgar_filing --dry-run
    python purge_source.py edgar_company edgar_filing --yes

Dry run by default. --keep-files leaves the archive on disk and removes only
the database rows.
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB = HERE / "data" / "bio.db"
RAW = HERE / "data" / "raw"


def connect(readonly: bool = True) -> sqlite3.Connection:
    uri = f"file:{DB}?mode=ro" if readonly else f"file:{DB}"
    cx = sqlite3.connect(uri, uri=True)
    cx.row_factory = sqlite3.Row
    return cx


def inventory(cx) -> list[sqlite3.Row]:
    return cx.execute("""
        SELECT r.source,
               COUNT(*)                        AS records,
               COUNT(DISTINCT r.first_page_id) AS pages,
               MIN(r.first_seen_at)            AS first_seen,
               MAX(r.last_seen_at)             AS last_seen
        FROM raw_record r GROUP BY r.source ORDER BY r.source""").fetchall()


def files_for(cx, sources: list[str]) -> list[Path]:
    qs = ",".join("?" * len(sources))
    return [Path(r["raw_path"]) for r in cx.execute(
        f"SELECT DISTINCT raw_path FROM raw_page WHERE source IN ({qs})",
        sources)]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
             formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sources", nargs="*", help="source names to purge")
    ap.add_argument("--list", action="store_true", help="show what is stored")
    ap.add_argument("--yes", action="store_true", help="actually do it")
    ap.add_argument("--keep-files", action="store_true",
                    help="remove database rows but leave the archive on disk")
    a = ap.parse_args()

    if not DB.exists():
        sys.exit(f"no database at {DB}")

    cx = connect(readonly=True)
    if a.list or not a.sources:
        print(f"\n{'source':28}{'records':>9}{'pages':>7}  first seen")
        print("-" * 70)
        for r in inventory(cx):
            print(f"{r['source']:28}{r['records']:>9}{r['pages']:>7}  "
                  f"{(r['first_seen'] or '')[:10]}")
        print("\nPurge with:  python purge_source.py <source> [<source> ...] --yes")
        return 0

    known = {r["source"] for r in inventory(cx)}
    unknown = [s for s in a.sources if s not in known]
    if unknown:
        sys.exit(f"unknown source(s): {', '.join(unknown)}\n"
                 f"known: {', '.join(sorted(known))}")

    qs = ",".join("?" * len(a.sources))
    n_rec = cx.execute(f"SELECT COUNT(*) FROM raw_record WHERE source IN ({qs})",
                       a.sources).fetchone()[0]
    n_page = cx.execute(f"SELECT COUNT(*) FROM raw_page WHERE source IN ({qs})",
                        a.sources).fetchone()[0]
    paths = files_for(cx, a.sources)
    on_disk = [p for p in paths if p.exists()]
    nbytes = sum(p.stat().st_size for p in on_disk)
    cx.close()

    print(f"\nPURGE PLAN")
    print(f"  sources        {', '.join(a.sources)}")
    print(f"  raw_record     {n_rec} rows")
    print(f"  raw_page       {n_page} rows")
    print(f"  fetch_log      kept (it is the request history, not the data)")
    print(f"  archive files  {len(on_disk)} files, {nbytes/1e6:.2f} MB "
          f"{'KEPT' if a.keep_files else 'DELETED'}")
    print(f"  cursors        reset, so a re-fetch would start clean")
    print(f"\n  Derived tables are NOT touched here -- they are rebuilt from raw.")
    print(f"  Run `python run_daily.py --only normalize` afterwards and they")
    print(f"  will come back without this data.")

    if not a.yes:
        print("\n  DRY RUN. Nothing changed. Re-run with --yes to apply.")
        return 0

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = DB.with_name(f"bio.db.before-purge-{stamp}")
    shutil.copy2(DB, backup)
    print(f"\n  backup: {backup.name}")

    cx = connect(readonly=False)
    cx.execute(f"DELETE FROM raw_record WHERE source IN ({qs})", a.sources)
    cx.execute(f"DELETE FROM raw_page   WHERE source IN ({qs})", a.sources)
    cx.execute(f"DELETE FROM source_cursor WHERE source IN ({qs})", a.sources)
    # Record it, so the gap in the archive is explained rather than mysterious.
    try:
        cx.execute(
            "INSERT OR REPLACE INTO assumption(key, value, rationale, "
            "applies_to, consequence, status, decided_at) VALUES "
            "(?,?,?,?,?,?,?)",
            (f"purged.{'+'.join(a.sources)}", stamp,
             "Raw data removed as out of scope. These rows were collected by "
             "the per-CIK EDGAR submissions fetcher, whose CIKs came from "
             "stem-matching organization names -- which produced an electric "
             "utility, a petroleum refiner and three banks. Not kidney "
             "fibrosis intelligence parsed badly; not kidney fibrosis "
             "intelligence at all.",
             "raw_record, raw_page, archive files",
             "The archive has a deliberate gap for these sources. Re-fetching "
             "would require a reviewed watchlist first.",
             "verified", datetime.now(timezone.utc).isoformat()))
    except sqlite3.OperationalError:
        pass
    cx.commit()
    cx.close()

    if not a.keep_files:
        removed = 0
        for p in on_disk:
            try:
                p.unlink(); removed += 1
            except OSError as e:
                print(f"  could not delete {p}: {e}")
        # tidy now-empty source directories
        for d in sorted({p.parent for p in on_disk}, reverse=True):
            try:
                if d.exists() and not any(d.iterdir()):
                    d.rmdir()
            except OSError:
                pass
        print(f"  deleted {removed} archive file(s)")

    print(f"\n  done. Next: python run_daily.py --only normalize")
    return 0


if __name__ == "__main__":
    sys.exit(main())
