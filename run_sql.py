#!/usr/bin/env python3
"""run_sql.py — run a .sql file (or a query on the command line) against bio.db.

    python run_sql.py q.sql
    python run_sql.py "SELECT source, COUNT(*) FROM raw_record GROUP BY 1"

Read-only: the database is opened in ro mode, so a stray UPDATE cannot damage
anything. Multiple statements separated by semicolons are all run in order.
"""
import sqlite3, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB = HERE / "data" / "bio.db"

if len(sys.argv) < 2:
    sys.exit(__doc__)
arg = sys.argv[1]


def looks_like_a_file(a: str) -> bool:
    """Path.exists() raises OSError when the argument is longer than the OS
    filename limit, so a multi-line query passed on the command line would
    crash before running. Check the cheap signals first."""
    if "\n" in a or len(a) > 255 or a.lstrip().lower().startswith("select"):
        return False
    try:
        return Path(a).exists()
    except OSError:
        return False


sql = Path(arg).read_text(encoding="utf-8") if looks_like_a_file(arg) else arg

if not DB.exists():
    sys.exit(f"no database at {DB}")
cx = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)

def split_statements(text: str) -> list[str]:
    """Split on statement boundaries, not on every semicolon.

    A naive text.split(";") breaks on any semicolon inside a comment or a
    string literal -- "read-only; run_sql.py opens..." in a -- comment would
    produce two broken fragments. sqlite3.complete_statement() knows where a
    statement actually ends.
    """
    out, buf = [], ""
    for line in text.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            out.append(buf.strip())
            buf = ""
    if buf.strip():
        out.append(buf.strip())
    return out


for stmt in split_statements(sql):
    if all(l.strip().startswith("--") or not l.strip() for l in stmt.splitlines()):
        continue
    # Pick the first comment line that carries actual words, so a
    # "-- =====" separator does not become the label.
    label = next((l.strip() for l in stmt.splitlines()
                  if l.strip().startswith("--")
                  and any(c.isalnum() for c in l.strip("-= \t"))), None)
    if label:
        print(f"\n{label}")
    try:
        cur = cx.execute(stmt)
        rows = cur.fetchall()
    except sqlite3.Error as e:
        print(f"  ERROR: {e}")
        continue
    if cur.description:
        cols = [d[0] for d in cur.description]
        widths = [max(len(c), *(len(str(r[i])[:40]) for r in rows)) if rows
                  else len(c) for i, c in enumerate(cols)]
        print("  " + "  ".join(c.ljust(w) for c, w in zip(cols, widths)))
        print("  " + "  ".join("-" * w for w in widths))
        for r in rows[:50]:
            print("  " + "  ".join(str(v)[:40].ljust(w)
                                    for v, w in zip(r, widths)))
        if len(rows) > 50:
            print(f"  ... {len(rows) - 50} more rows")
    print(f"  ({len(rows)} rows)")
cx.close()
