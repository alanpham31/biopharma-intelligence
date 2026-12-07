#!/usr/bin/env python3
"""
explore_raw.py — look inside the raw layer.

The derived tables (trial, drug_application, ...) hold only the fields
normalize.py was told to extract. The raw layer holds EVERYTHING the API sent.
This is how you find out what you are not yet using.

    python explore_raw.py sources                  what has been landed
    python explore_raw.py paths ctgov              every JSON path + coverage
    python explore_raw.py paths ctgov --filter date  only paths matching a word
    python explore_raw.py record ctgov             one full record, pretty-printed
    python explore_raw.py record ctgov --key NCT07797114
    python explore_raw.py field ctgov protocolSection.designModule.studyType
    python explore_raw.py files                    the on-disk archive
    python explore_raw.py sql                      ready-to-paste SQL snippets
    python explore_raw.py tables                   every table, with columns

Read-only. Never writes.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB = HERE / "data" / "bio.db"
RAW = HERE / "data" / "raw"


def archive_path(stored: str | None) -> Path | None:
    """Stored raw_path -> a real file here. Mirrors landing.archive_file, kept
    standalone so this tool needs no RunContext."""
    if not stored:
        return None
    import re as _re
    t = str(stored).replace("\\", "/")
    m = _re.search(r"(\d{4})/(\d{2})/(\d{2})/([^/]+)/([^/]+)$", t)
    return (RAW / "/".join(m.groups())).resolve() if m else Path(t)
INDEX_RE = re.compile(r"\[\d+\]")


def connect() -> sqlite3.Connection:
    if not DB.exists():
        sys.exit(f"no database at {DB}. Run run_daily.py first.")
    cx = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    cx.row_factory = sqlite3.Row
    return cx


def walk(obj, path="$", out=None):
    """Every leaf and container in a JSON document, as (path, type, value)."""
    if out is None:
        out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            walk(v, f"{path}.{k}", out)
    elif isinstance(obj, list):
        out.append((path, "array", len(obj)))
        for item in obj:
            walk(item, f"{path}[]", out)
    else:
        t = ("null" if obj is None else "bool" if isinstance(obj, bool)
             else "int" if isinstance(obj, int) else "float"
             if isinstance(obj, float) else "str")
        out.append((path, t, obj))
    return out


# ---------------------------------------------------------------------------

def cmd_sources(cx, a) -> None:
    print(f"\n{'source':22}{'records':>9}{'keys':>7}{'versions':>10}  newest key")
    print("-" * 78)
    for r in cx.execute("""
        SELECT source, COUNT(*) n, COUNT(DISTINCT natural_key) k,
               SUM(n_observations) obs, MAX(watermark_value) wm
        FROM raw_record GROUP BY source ORDER BY source"""):
        print(f"{r['source']:22}{r['n']:>9}{r['k']:>7}{r['obs']:>10}  {r['wm']}")
    print("\npages archived per source:")
    for r in cx.execute("SELECT source, COUNT(*) n, SUM(n_bytes)/1e6 mb "
                        "FROM raw_page GROUP BY source ORDER BY source"):
        print(f"  {r['source']:20} {r['n']:>4} pages, {r['mb']:.2f} MB fetched")


def cmd_paths(cx, a) -> None:
    """The key census: what fields actually exist, and how often.

    Coverage is the number that matters. 100% means safe to treat as required;
    anything less and your extraction must be None-safe.
    """
    rows = cx.execute("SELECT payload FROM raw_record WHERE source=?",
                      (a.source,)).fetchall()
    if not rows:
        sys.exit(f"no records for source {a.source!r}. "
                 f"Try: python explore_raw.py sources")

    stats = defaultdict(lambda: {"recs": 0, "vals": 0, "types": set(),
                                 "samples": set(), "nulls": 0})
    for row in rows:
        seen = set()
        for path, t, v in walk(json.loads(row["payload"])):
            p = INDEX_RE.sub("[]", path)
            s = stats[p]
            s["vals"] += 1
            s["types"].add(t)
            if t == "null":
                s["nulls"] += 1
            elif t != "array" and len(s["samples"]) < 3:
                s["samples"].add(str(v)[:38])
            if p not in seen:
                s["recs"] += 1
                seen.add(p)

    total = len(rows)
    items = sorted(stats.items(), key=lambda kv: (-kv[1]["recs"], kv[0]))
    if a.filter:
        items = [(p, s) for p, s in items if a.filter.lower() in p.lower()]

    print(f"\n{a.source}: {total} records, {len(items)} paths shown")
    print(f"\n{'cover':>6} {'type':<10} path")
    print("-" * 100)
    for p, s in items[:a.limit]:
        pct = 100.0 * s["recs"] / total
        types = "/".join(sorted(s["types"]))
        flag = ""
        if s["recs"] == total and "array" not in s["types"]:
            flag = ""
        elif pct < 100:
            flag = "  <- optional, extraction must be None-safe"
        print(f"{pct:5.0f}% {types:<10} {p.replace('$.','')}{flag}")
        if s["samples"]:
            print(f"{'':6} {'':10}   e.g. {' | '.join(sorted(s['samples']))[:80]}")
    if len(items) > a.limit:
        print(f"\n  ... {len(items) - a.limit} more (raise --limit)")

    arrays = [(p, s) for p, s in stats.items() if "array" in s["types"]]
    if arrays:
        print(f"\narrays ({len(arrays)}) — each of these needs its own table:")
        for p, s in sorted(arrays, key=lambda kv: -kv[1]["recs"])[:20]:
            print(f"  {100.0*s['recs']/total:5.0f}%  {p.replace('$.','')}")


def cmd_record(cx, a) -> None:
    if a.key:
        row = cx.execute("SELECT natural_key, payload, first_seen_at FROM raw_record "
                         "WHERE source=? AND natural_key=? ORDER BY record_id DESC "
                         "LIMIT 1", (a.source, a.key)).fetchone()
    else:
        row = cx.execute("SELECT natural_key, payload, first_seen_at FROM raw_record "
                         "WHERE source=? ORDER BY record_id DESC LIMIT 1",
                         (a.source,)).fetchone()
    if not row:
        sys.exit(f"no record found for {a.source!r}"
                 + (f" key {a.key!r}" if a.key else ""))
    print(f"\n{a.source} / {row['natural_key']}  (landed {row['first_seen_at']})\n")
    text = json.dumps(json.loads(row["payload"]), indent=2, ensure_ascii=False)
    if a.lines:
        print("\n".join(text.splitlines()[:a.lines]))
        print(f"\n... {len(text.splitlines()) - a.lines} more lines "
              "(raise --lines, or omit it for the whole record)")
    else:
        print(text)


def cmd_field(cx, a) -> None:
    """Value distribution for one path. Tells you whether a field is a usable
    enum, free text, or mostly empty."""
    rows = cx.execute("SELECT natural_key, payload FROM raw_record WHERE source=?",
                      (a.source,)).fetchall()
    want = a.path.lstrip("$.")
    counts, missing, examples = Counter(), 0, {}
    for row in rows:
        found = False
        for path, t, v in walk(json.loads(row["payload"])):
            if INDEX_RE.sub("[]", path).lstrip("$.") == want and t != "array":
                counts[str(v)[:60]] += 1
                examples.setdefault(str(v)[:60], row["natural_key"])
                found = True
        if not found:
            missing += 1

    total = len(rows)
    print(f"\n{a.source}  path: {want}")
    print(f"{total} records, {total - missing} have this field "
          f"({100.0*(total-missing)/total:.0f}% coverage), "
          f"{len(counts)} distinct values\n")
    if len(counts) > 40:
        print("  (free text, not an enum — showing the 20 most common)\n")
    for val, n in counts.most_common(20):
        print(f"  {n:>6}  {val:<62} e.g. {examples[val]}")
    if missing:
        print(f"\n  {missing} record(s) lack this path entirely")


def cmd_files(cx, a) -> None:
    print(f"\narchive under data/raw/\n")
    rows = cx.execute("SELECT source, fetched_at, n_records, n_bytes, raw_path "
                      "FROM raw_page ORDER BY page_id DESC LIMIT ?",
                      (a.limit,)).fetchall()
    for r in rows:
        p = archive_path(r["raw_path"]) or Path(r["raw_path"])
        exists = "" if p.exists() else "   *** MISSING ON DISK ***"
        try:
            rel = p.relative_to(HERE)
        except ValueError:
            rel = p
        print(f"  {r['fetched_at']}  {r['source']:16} {r['n_records']:>4} recs  "
              f"{r['n_bytes']/1e3:>8.1f} KB  {rel}{exists}")
    n = cx.execute("SELECT COUNT(*) FROM raw_page").fetchone()[0]
    print(f"\n  {n} pages total. These are the verbatim API responses -- the one")
    print("  thing in this system that cannot be re-created. Open one directly:")
    # RSS archives are XML, so json.tool would choke on them.
    first_json = next((r for r in rows if str(r["raw_path"]).endswith(".json")), None)
    first_xml = next((r for r in rows if str(r["raw_path"]).endswith(".xml")), None)
    if first_json:
        print(f"\n    python -m json.tool \"{archive_path(first_json['raw_path'])}\" | more")
    if first_xml:
        print(f"    type \"{archive_path(first_xml['raw_path'])}\" | more"
              "        (XML: no json.tool)")


def cmd_cat(cx, a) -> None:
    """Pretty-print an archived response.

    The archive stores each response BYTE-IDENTICALLY, which is the point -- it
    is the evidence of what the API actually sent. RePORTER and openFDA both
    minify their JSON onto a single line, so the file is unreadable as stored.
    This reformats a copy for reading and never touches the file.
    """
    if a.page_id:
        row = cx.execute("SELECT raw_path, source, fetched_at, n_records "
                         "FROM raw_page WHERE page_id=?", (a.page_id,)).fetchone()
    elif a.source:
        row = cx.execute("SELECT raw_path, source, fetched_at, n_records "
                         "FROM raw_page WHERE source=? ORDER BY page_id DESC "
                         "LIMIT 1", (a.source,)).fetchone()
    else:
        row = cx.execute("SELECT raw_path, source, fetched_at, n_records "
                         "FROM raw_page ORDER BY page_id DESC LIMIT 1").fetchone()
    if not row:
        sys.exit("no matching archived page. Try: python explore_raw.py files")

    path = archive_path(row["raw_path"]) or Path(row["raw_path"])
    if not path.exists():
        sys.exit(f"archive file missing: {path}")
    text = path.read_text(encoding="utf-8", errors="replace")
    print(f"\n{row['source']}  fetched {row['fetched_at']}  "
          f"{row['n_records']} records  {len(text)/1e3:.1f} KB")
    print(f"{path}\n")

    if path.suffix == ".json":
        try:
            doc = json.loads(text)
        except json.JSONDecodeError as e:
            sys.exit(f"not valid JSON: {e}")
        if a.keys_only:
            def outline(o, prefix="", depth=0):
                if depth > a.depth:
                    return
                if isinstance(o, dict):
                    for k, v in o.items():
                        kind = (f"array[{len(v)}]" if isinstance(v, list)
                                else f"object({len(v)})" if isinstance(v, dict)
                                else type(v).__name__)
                        print(f"  {'  ' * depth}{k}: {kind}")
                        if isinstance(v, dict):
                            outline(v, prefix, depth + 1)
                        elif isinstance(v, list) and v and isinstance(v[0], dict):
                            outline(v[0], prefix, depth + 1)
                elif isinstance(o, list) and o:
                    outline(o[0], prefix, depth)
            outline(doc)
            return
        out = json.dumps(doc, indent=2, ensure_ascii=False)
    else:
        out = text                       # XML: already newline-separated

    lines = out.splitlines()
    if a.lines and len(lines) > a.lines:
        print("\n".join(lines[:a.lines]))
        print(f"\n... {len(lines) - a.lines} more lines. Use --lines 0 for all, "
              "or --keys-only for the structure.")
    else:
        print(out)


def cmd_views(cx, a) -> None:
    """The query views: what to SELECT from instead of joining by hand."""
    views = [r[0] for r in cx.execute(
        "SELECT name FROM sqlite_master WHERE type='view' ORDER BY name")]
    if not views:
        sys.exit("no views yet. Run: python run_daily.py --only normalize")
    print()
    for v in views:
        try:
            n = cx.execute(f"SELECT COUNT(*) FROM {v}").fetchone()[0]
            cols = [d[0] for d in cx.execute(f"SELECT * FROM {v} LIMIT 0").description]
        except sqlite3.Error as e:
            print(f"  {v:18} ERROR {e}")
            continue
        print(f"  {v:18} {n:>6} rows")
        print(f"  {'':18} {', '.join(cols)}\n")
    print("  e.g.  python run_sql.py \"SELECT * FROM v_trial WHERE topic='core' "
          "ORDER BY last_update DESC LIMIT 10\"")


def cmd_tables(cx, a) -> None:
    print()
    for r in cx.execute("SELECT name, type FROM sqlite_master "
                        "WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' "
                        "ORDER BY type, name"):
        try:
            n = cx.execute(f"SELECT COUNT(*) FROM {r['name']}").fetchone()[0]
        except sqlite3.Error:
            n = "?"
        cols = [c[1] for c in cx.execute(f"PRAGMA table_info({r['name']})")]
        print(f"{r['type']:5} {r['name']:22} {str(n):>7} rows")
        print(f"      {', '.join(cols)}\n")


SQL_SNIPPETS = r"""
-- Paste these into any SQLite client (DB Browser for SQLite is a good free
-- GUI), or save one to q.sql and run:
--   python run_sql.py q.sql

-- 1. Pull any field out of raw JSON without normalizing it first.
--    This is how you test an extraction path before writing code for it.
SELECT natural_key,
       json_extract(payload,'$.protocolSection.designModule.studyType') AS study_type,
       json_extract(payload,'$.protocolSection.statusModule.overallStatus') AS status
FROM raw_record WHERE source='ctgov' LIMIT 10;

-- 2. Every JSON path in a source, with occurrence counts. Array indices are
--    NOT collapsed here (that is what explore_raw.py paths does), but it is
--    fast and needs no Python.
SELECT t.fullkey, t.type, COUNT(*) n
FROM raw_record r, json_tree(r.payload) t
WHERE r.source='ctgov' AND t.type NOT IN ('object','array')
GROUP BY t.fullkey, t.type ORDER BY n DESC LIMIT 40;

-- 3. Expand an array into rows -- the raw-layer equivalent of a child table.
SELECT r.natural_key, c.value AS condition
FROM raw_record r,
     json_each(json_extract(r.payload,'$.protocolSection.conditionsModule.conditions')) c
WHERE r.source='ctgov' LIMIT 20;

-- 4. Value distribution for one field: enum, free text, or mostly empty?
SELECT json_extract(payload,'$.protocolSection.statusModule.overallStatus') AS status,
       COUNT(*) n
FROM raw_record WHERE source='ctgov' GROUP BY 1 ORDER BY n DESC;

-- 5. Records that CHANGED between fetches. This is the event stream.
SELECT * FROM record_versions ORDER BY n_versions DESC;

-- 6. Diff two versions of one record, field by field.
SELECT record_id, first_seen_at,
       json_extract(payload,'$.protocolSection.statusModule.overallStatus') AS status,
       json_extract(payload,'$.protocolSection.designModule.enrollmentInfo.count') AS enrollment
FROM raw_record WHERE source='ctgov' AND natural_key='NCT07797114'
ORDER BY record_id;

-- 7. openFDA nests lists inside lists. Two json_each calls to reach ingredients.
SELECT json_extract(r.payload,'$.application_number') AS app,
       json_extract(p.value,'$.brand_name')           AS brand,
       json_extract(i.value,'$.name')                 AS ingredient
FROM raw_record r,
     json_each(json_extract(r.payload,'$.products')) p,
     json_each(json_extract(p.value,'$.active_ingredients')) i
WHERE r.source='openfda' LIMIT 20;

-- 8. RePORTER: the person anchor, straight from raw.
SELECT json_extract(r.payload,'$.core_project_num') AS core,
       json_extract(pi.value,'$.profile_id')        AS profile_id,
       json_extract(pi.value,'$.full_name')         AS pi
FROM raw_record r,
     json_each(json_extract(r.payload,'$.principal_investigators')) pi
WHERE r.source='reporter' LIMIT 20;

-- 9. Which raw fields are we NOT extracting? Compare a census against the
--    columns in the derived table and the gap is your unused data.
SELECT DISTINCT t.fullkey FROM raw_record r, json_tree(r.payload) t
WHERE r.source='ctgov' AND t.type NOT IN ('object','array')
  AND t.fullkey NOT LIKE '%DateStruct%' ORDER BY 1;

-- 10. Link a derived row back to the exact raw record it came from.
SELECT t.nct_id, t.overall_status, r.first_seen_at, p.raw_path
FROM trial t
JOIN raw_record r ON r.record_id = t.record_id
JOIN raw_page   p ON p.page_id   = r.first_page_id
LIMIT 10;
"""


def cmd_sql(cx, a) -> None:
    print(SQL_SNIPPETS)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
             formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("sources", help="what has been landed")

    p = sub.add_parser("paths", help="every JSON path with coverage")
    p.add_argument("source")
    p.add_argument("--filter", help="only paths containing this word")
    p.add_argument("--limit", type=int, default=60)

    p = sub.add_parser("record", help="one full record")
    p.add_argument("source")
    p.add_argument("--key", help="natural key, e.g. NCT07797114")
    p.add_argument("--lines", type=int, help="truncate output")

    p = sub.add_parser("field", help="value distribution for one path")
    p.add_argument("source")
    p.add_argument("path")

    p = sub.add_parser("files", help="the on-disk archive")
    p.add_argument("--limit", type=int, default=20)

    p = sub.add_parser("cat", help="pretty-print an archived response")
    p.add_argument("source", nargs="?", help="latest page for this source")
    p.add_argument("--page-id", type=int, help="a specific raw_page.page_id")
    p.add_argument("--lines", type=int, default=60,
                   help="truncate output (0 = all)")
    p.add_argument("--keys-only", action="store_true",
                   help="structure outline instead of values")
    p.add_argument("--depth", type=int, default=3)

    sub.add_parser("views", help="the query views and their columns")
    sub.add_parser("tables", help="every table with its columns")
    sub.add_parser("sql", help="ready-to-paste SQL snippets")

    a = ap.parse_args()
    cx = connect()
    {"sources": cmd_sources, "paths": cmd_paths, "record": cmd_record,
     "field": cmd_field, "files": cmd_files, "tables": cmd_tables,
     "cat": cmd_cat, "views": cmd_views, "sql": cmd_sql}[a.cmd](cx, a)
    cx.close()


if __name__ == "__main__":
    main()
