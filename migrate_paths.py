#!/usr/bin/env python3
"""
migrate_paths.py — convert raw_page.raw_path from absolute to relative.

WHY

`raw_path` stored an absolute, platform-specific path. This project has been
run from both Windows and WSL against the same database, so the same archive
file ended up recorded two different ways:

    C:\\Users\\Drago\\auto_run\\data\\raw\\2026\\09\\01\\ctgov\\ab12.json
    /mnt/c/Users/Drago/auto_run/data/raw/2026/09/01/ctgov/ab12.json

Whichever interpreter was running could not resolve the other's rows. The
symptom was a verify check reporting 244 archive files MISSING while the orphan
check reported 290 files with NO ROW -- largely the same files, counted from
both ends. A genuine missing file would have been invisible in that noise.

Storing the path RELATIVE to raw_dir fixes it permanently, and also survives
moving the project directory, which an absolute path never did.

WHY A SCRIPT RATHER THAN SELF-HEALING ON WRITE

landing.archive_file() already reads both forms, so nothing is broken while
legacy rows remain -- the pipeline works either way, which is what makes this
migration optional in timing rather than urgent. But leaving mixed formats in
the table means every future reader has to keep handling both, and the next
person has to work out why. One pass now, and the column has one meaning.

    python migrate_paths.py              dry run: show what would change
    python migrate_paths.py --yes        apply, after backing up the database

Idempotent: rows already relative are left alone, so re-running is harmless.
"""

from __future__ import annotations

import argparse
import re
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB = HERE / "data" / "bio.db"
RAW = HERE / "data" / "raw"

# YYYY/MM/DD/<source>/<file>, either separator. Matching the TAIL rather than
# stripping a known prefix is what makes this work regardless of which machine
# wrote the row.
# Month may be 09, Sep or 09-Sep -- see context.raw_path and
# paths.month_format. All three must convert, or a switch strands archives.
_MONTH = r"(?:\d{2}(?:-[A-Za-z]{3})?|[A-Za-z]{3})"
TAIL = re.compile(
    rf"(\d{{4}})[/\\]({_MONTH})[/\\](\d{{2}})[/\\]([^/\\]+)[/\\]([^/\\]+)$")


def to_relative(stored: str) -> str | None:
    m = TAIL.search(str(stored).replace("\\", "/"))
    return "/".join(m.groups()) if m else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--yes", action="store_true", help="apply the change")
    a = ap.parse_args()

    if not DB.exists():
        sys.exit(f"no database at {DB}")

    cx = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    cx.row_factory = sqlite3.Row
    rows = cx.execute("SELECT page_id, raw_path FROM raw_page").fetchall()
    cx.close()

    already, convert, unparseable = [], [], []
    for r in rows:
        stored = r["raw_path"] or ""
        rel = to_relative(stored)
        if rel is None:
            unparseable.append((r["page_id"], stored))
        elif stored == rel:
            already.append(r["page_id"])
        else:
            convert.append((r["page_id"], stored, rel))

    print(f"\nraw_page rows        {len(rows)}")
    print(f"  already relative   {len(already)}")
    print(f"  to convert         {len(convert)}")
    print(f"  unparseable        {len(unparseable)}")

    # Which prefixes are present? This is the evidence for the whole exercise.
    prefixes: dict[str, int] = {}
    for _, stored, rel in convert:
        head = stored[:-len(rel)] if stored.endswith(rel) else \
               stored.replace("\\", "/")[:-len(rel)]
        prefixes[head] = prefixes.get(head, 0) + 1
    if prefixes:
        print("\n  distinct absolute prefixes found:")
        for head, n in sorted(prefixes.items(), key=lambda x: -x[1]):
            print(f"    {n:>5}  {head}")

    # Does the file actually exist at the relative location? If not, the
    # migration is correct but the archive really is incomplete -- and that is
    # worth knowing BEFORE the check stops crying wolf.
    missing = [rel for _, _, rel in convert if not (RAW / rel).exists()]
    missing += [to_relative(r["raw_path"]) for r in rows
                if to_relative(r["raw_path"]) and r["raw_path"] == to_relative(r["raw_path"])
                and not (RAW / to_relative(r["raw_path"])).exists()]
    print(f"\n  after conversion, files NOT found on disk: {len(missing)}")
    for m in missing[:5]:
        print(f"    {m}")
    if missing:
        print("    ^ these are genuinely absent, not a path-format artefact")

    if unparseable:
        print("\n  unparseable rows (left untouched):")
        for pid, stored in unparseable[:5]:
            print(f"    page_id={pid}  {stored[:70]}")

    if not a.yes:
        print("\n  DRY RUN. Nothing changed. Re-run with --yes to apply.")
        return 0
    if not convert:
        print("\n  nothing to convert.")
        return 0

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = DB.with_name(f"bio.db.before-pathmigrate-{stamp}")
    shutil.copy2(DB, backup)
    print(f"\n  backup: {backup.name}")

    cx = sqlite3.connect(DB)
    cx.executemany("UPDATE raw_page SET raw_path=? WHERE page_id=?",
                   [(rel, pid) for pid, _, rel in convert])
    try:
        cx.execute(
            "INSERT OR REPLACE INTO assumption(key, value, rationale, "
            "applies_to, consequence, status, decided_at) VALUES (?,?,?,?,?,?,?)",
            ("archive.path_storage", "relative to raw_dir",
             "raw_path was absolute and platform-specific. Running from both "
             "Windows and WSL against one database produced two spellings of "
             "the same file, so each interpreter saw the other's rows as "
             "missing: 244 'missing' against 290 'orphans', largely the same "
             "files counted from both ends.",
             "raw_page.raw_path",
             "Readers must resolve through landing.archive_file(), which "
             "accepts both forms. Relative storage also survives moving the "
             "project directory.",
             "verified", datetime.now(timezone.utc).isoformat()))
    except sqlite3.OperationalError:
        pass
    cx.commit()
    cx.close()

    print(f"  converted {len(convert)} row(s)")
    print("\n  Next: python run_daily.py --only verify")
    return 0


if __name__ == "__main__":
    sys.exit(main())
