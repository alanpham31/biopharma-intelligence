#!/usr/bin/env python3
"""
check_all.py — verify every project file parses, imports, and hangs together.

    python check_all.py

Read-only apart from nothing: it opens the database if present but never writes.
Safe to run at any time, including before anything has been fetched.

Sections:
  1. file inventory        -- is everything present, and what is missing
  2. syntax               -- every .py compiles
  3. imports              -- every module imports (catches shadowing, cycles)
  4. config               -- config.toml parses and has what it needs
  5. contracts            -- source modules expose fetch(ctx)
  6. database             -- schema, row counts, cursors, assumptions
  7. run history          -- what the last runs did, and any failed checks
  8. data quality         -- relevance mix, change events, archive integrity
"""

from __future__ import annotations

import importlib
import sqlite3
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

OK, WARN, BAD = "OK  ", "WARN", "FAIL"
problems: list[str] = []
warnings_: list[str] = []


def line(status: str, label: str, detail: str = "") -> None:
    print(f"  [{status}] {label:34} {detail}")
    if status == BAD:
        problems.append(f"{label}: {detail}")
    elif status == WARN:
        warnings_.append(f"{label}: {detail}")


def head(n: int, title: str) -> None:
    print(f"\n{'=' * 74}\n{n}. {title}\n{'=' * 74}")


# ===========================================================================
head(1, "FILE INVENTORY")

REQUIRED = ["run_daily.py", "run_daily.bat", "context.py", "config.toml",
            "http_client.py", "landing.py", "dates.py", "normalize.py",
            "verify.py", "probe_apis.py", "requirements.txt",
            "sources/__init__.py", "sources/ctgov.py"]
OPTIONAL = ["test_http.py", "test_landing.py", "test_ctgov.py",
            "CHECKPOINT.md", "TROUBLESHOOTING.md"]
FUTURE = ["sources/openfda.py", "sources/rss.py", "sources/reporter.py",
          "sources/sbir.py", "normalize_openfda.py"]

total_lines = 0
for rel in REQUIRED:
    p = HERE / rel
    if p.exists():
        n = len(p.read_text(encoding="utf-8", errors="replace").splitlines())
        total_lines += n
        line(OK, rel, f"{n} lines")
    else:
        line(BAD, rel, "MISSING")

for rel in OPTIONAL:
    p = HERE / rel
    line(OK if p.exists() else WARN, rel,
         f"{len(p.read_text(encoding='utf-8', errors='replace').splitlines())} lines"
         if p.exists() else "absent (optional)")

print()
for rel in FUTURE:
    p = HERE / rel
    if p.exists():
        line(OK, rel, "present (newer than checkpoint)")
    else:
        print(f"  [ -- ] {rel:34} not built yet")

print(f"\n  required files total: {total_lines} lines")

# directories that should exist or be creatable
for d in ("data", "logs", "data/raw", "sources"):
    p = HERE / d
    line(OK if p.exists() else WARN, f"dir {d}",
         "present" if p.exists() else "absent (created on first run)")


# ===========================================================================
head(2, "SYNTAX — every .py compiles")

# Compile in memory. py_compile writing to a NamedTemporaryFile fails on
# Windows with "WinError 5: Access is denied" -- the temp file handle is still
# open, so py_compile's atomic rename onto it cannot proceed. The builtin
# compile() needs no file at all and raises SyntaxError just the same.
py_files = sorted([p for p in HERE.rglob("*.py")
                   if "__pycache__" not in p.parts and ".venv" not in p.parts])
for p in py_files:
    rel = p.relative_to(HERE)
    try:
        src = p.read_text(encoding="utf-8", errors="replace")
        compile(src, str(p), "exec")
        line(OK, str(rel), f"compiles ({len(src.splitlines())} lines)")
    except SyntaxError as e:
        line(BAD, str(rel), f"line {e.lineno}: {e.msg}")
    except Exception as e:
        line(BAD, str(rel), f"{type(e).__name__}: {e}")


# ===========================================================================
head(3, "IMPORTS — modules load cleanly")

# http_client must NOT be named http.py: a local http.py shadows the stdlib
# http package that urllib.request depends on.
if (HERE / "http.py").exists():
    line(BAD, "http.py present",
         "shadows the stdlib http package and breaks urllib. Rename it.")
else:
    line(OK, "no stdlib shadowing", "http.py correctly absent")

for mod in ["context", "dates", "http_client", "landing", "normalize", "verify"]:
    try:
        m = importlib.import_module(mod)
        importlib.reload(m)
        line(OK, mod, "imported")
    except Exception as e:
        line(BAD, mod, f"{type(e).__name__}: {e}")

# The SourceResult identity trap: exactly one class must exist.
try:
    from context import SourceResult as A
    import context as c
    line(OK if A is c.SourceResult else BAD, "SourceResult identity",
         "single class" if A is c.SourceResult else "TWO classes exist")
except Exception as e:
    line(BAD, "SourceResult identity", str(e))


# ===========================================================================
head(4, "CONFIG — config.toml")

cfg = None
try:
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib      # Python < 3.11
    with open(HERE / "config.toml", "rb") as fh:
        cfg = tomllib.load(fh)
    line(OK, "parses as TOML", f"{len(cfg)} top-level sections")
except Exception as e:
    line(BAD, "parses as TOML", f"{type(e).__name__}: {e}")

if cfg:
    for section in ("general", "paths", "scope", "fetch", "sources"):
        line(OK if section in cfg else BAD, f"[{section}]",
             "present" if section in cfg else "MISSING")

    email = cfg.get("general", {}).get("contact_email", "")
    placeholders = ("your.name@company.com", "example.com", "test@", "@test",
                    "your name", "foo@", "user@user")
    low = email.lower()
    if not email:
        line(BAD, "contact_email", "empty — run_daily will refuse to start")
    elif "your.name@company.com" in low:
        line(BAD, "contact_email", "still the placeholder — run_daily will refuse")
    elif any(ph in low for ph in placeholders):
        line(BAD, "contact_email",
             f"{email!r} looks like a sample address. This goes in the "
             "User-Agent on every request; use a real, monitored address.")
    else:
        line(OK, "contact_email", email)

    enabled = [k for k, v in cfg.get("sources", {}).items()
               if v.get("enabled")]
    disabled = [k for k, v in cfg.get("sources", {}).items()
                if not v.get("enabled")]
    line(OK, "sources enabled", ", ".join(enabled) or "none")
    if disabled:
        line(OK, "sources disabled", ", ".join(disabled))

    ct = cfg.get("sources", {}).get("ctgov", {})
    line(OK, "ctgov scope",
         f"terms={ct.get('query_terms', '(all indications)')} "
         f"max_pages={ct.get('max_pages')} page_size={ct.get('page_size')}")

    for name in enabled:
        mod_path = HERE / "sources" / f"{name}.py"
        line(OK if mod_path.exists() else WARN, f"module for '{name}'",
             "present" if mod_path.exists()
             else "enabled in config but sources/%s.py does not exist" % name)


# ===========================================================================
head(5, "CONTRACTS — source modules expose fetch(ctx)")

import inspect
for p in sorted((HERE / "sources").glob("*.py")):
    if p.name == "__init__.py":
        continue
    name = p.stem
    try:
        m = importlib.import_module(f"sources.{name}")
        fn = getattr(m, "fetch", None)
        if fn is None:
            line(BAD, f"sources.{name}", "no fetch() function")
        else:
            sig = inspect.signature(fn)
            nargs = len(sig.parameters)
            line(OK if nargs == 1 else BAD, f"sources.{name}",
                 f"fetch{sig}" if nargs == 1
                 else f"fetch takes {nargs} args, expected 1 (ctx)")
    except Exception as e:
        line(BAD, f"sources.{name}", f"{type(e).__name__}: {e}")


# ===========================================================================
head(6, "DATABASE")

db = HERE / "data" / "bio.db"
if not db.exists():
    line(WARN, "data/bio.db", "does not exist yet — run run_daily.py first")
    cx = None
else:
    size_mb = db.stat().st_size / 1e6
    line(OK, "data/bio.db", f"{size_mb:.2f} MB")
    cx = sqlite3.connect(str(db))
    cx.row_factory = sqlite3.Row

if cx:
    EXPECTED = ["assumption", "fetch_log", "raw_page", "raw_record", "run",
                "run_check", "run_source", "source_cursor", "trial",
                "trial_change", "trial_collaborator", "trial_condition",
                "trial_intervention", "trial_location", "trial_phase"]
    present = {r[0] for r in cx.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
    for t in EXPECTED:
        if t in present:
            n = cx.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            line(OK, f"table {t}", f"{n} rows")
        else:
            line(WARN, f"table {t}", "absent (phase may not have run yet)")

    extra = sorted(present - set(EXPECTED) - {"record_versions", "sqlite_sequence"})
    if extra:
        line(OK, "extra tables", ", ".join(extra))

    print()
    for r in cx.execute("SELECT * FROM source_cursor"):
        line(OK, f"cursor {r['source']}",
             f"{r['watermark_field']}={r['watermark_value']} "
             f"status={r['last_status']} total={r['total_records']}")

    print()
    for r in cx.execute("SELECT key, value, status FROM assumption "
                        "ORDER BY status DESC, key"):
        line(OK if r["status"] == "verified" else WARN,
             f"assumption {r['key']}", f"{r['value']} [{r['status']}]")


# ===========================================================================
head(7, "RUN HISTORY")

if cx and "run" in present:
    runs = cx.execute("SELECT run_id, started_at, status, exit_code, sources_ok, "
                      "sources_failed, records_new, ROUND(duration_s,1) d "
                      "FROM run ORDER BY run_id DESC LIMIT 8").fetchall()
    if not runs:
        line(WARN, "run rows", "none")
    # Only the MOST RECENT run reflects current state. A run that failed three
    # hours ago and has since been fixed is history, not a problem -- flagging
    # it forever would train you to ignore this section.
    for i, r in enumerate(runs):
        detail = (f"status={r['status']} exit={r['exit_code']} "
                  f"sources {r['sources_ok']}ok/{r['sources_failed']}fail "
                  f"new={r['records_new']} {r['d']}s")
        if i == 0:
            st = OK if r["status"] == "ok" else (WARN if r["status"] == "partial"
                                                 else BAD)
            line(st, f"run {r['run_id']} {r['started_at'][:16]} (latest)", detail)
        else:
            print(f"  [ -- ] run {r['run_id']} {r['started_at'][:16]:22} "
                  f"{detail}   (history)")

    print()
    fails = cx.execute("SELECT run_id, source, error FROM run_source "
                       "WHERE ok=0 ORDER BY run_id DESC LIMIT 6").fetchall()
    if fails:
        latest_run = runs[0]["run_id"] if runs else None
        for r in fails:
            msg = (r["error"] or "")[:56]
            if r["run_id"] == latest_run:
                line(WARN, f"source failure {r['source']}", msg)
            else:
                print(f"  [ -- ] run {r['run_id']} {r['source']:22} {msg}   (history)")
    else:
        line(OK, "source failures", "none")

    print()
    last = cx.execute("SELECT MAX(run_id) FROM run_check").fetchone()[0]
    if last:
        checks = cx.execute("SELECT check_name, passed, detail FROM run_check "
                            "WHERE run_id=? ORDER BY passed, check_name",
                            (last,)).fetchall()
        n_fail = sum(1 for c in checks if not c["passed"])
        when = cx.execute("SELECT started_at FROM run WHERE run_id=?",
                          (last,)).fetchone()
        stamp = when[0][:16] if when else "?"
        print(f"  verify checks from run {last} ({stamp}): {len(checks)} checks, "
              f"{n_fail} failed")
        if n_fail:
            print("  NOTE: these are STORED results. If you have changed "
                  "verify.py since\n        this run, re-run run_daily.py to "
                  "refresh them.\n")
        else:
            print()
        for c in checks:
            line(OK if c["passed"] else BAD, c["check_name"],
                 (c["detail"] or "")[:62])
    else:
        line(WARN, "run_check", "no verify phase has completed")


# ===========================================================================
head(8, "DATA QUALITY")

if cx and "trial" in present:
    n = cx.execute("SELECT COUNT(*) FROM trial").fetchone()[0]
    if n:
        r = cx.execute(
            "SELECT SUM(match_kind='direct') d, SUM(match_kind='expanded') e "
            "FROM trial").fetchone()
        pct = 100.0 * (r["d"] or 0) / n
        line(OK, "relevance mix",
             f"{r['d']} direct / {r['e']} via MeSH expansion ({pct:.0f}% direct)")

        prec = cx.execute("SELECT start_date_precision p, COUNT(*) n FROM trial "
                          "WHERE start_date_precision IS NOT NULL "
                          "GROUP BY p ORDER BY n DESC").fetchall()
        line(OK, "start_date precision",
             ", ".join(f"{x['p']}={x['n']}" for x in prec) or "none")

        st = cx.execute("SELECT overall_status s, COUNT(*) n FROM trial "
                        "GROUP BY s ORDER BY n DESC LIMIT 5").fetchall()
        line(OK, "top statuses", ", ".join(f"{x['s']}={x['n']}" for x in st))

        sp = cx.execute("SELECT COUNT(DISTINCT lead_sponsor) FROM trial").fetchone()[0]
        line(OK, "distinct sponsors", str(sp))

        ch = cx.execute("SELECT field, COUNT(*) n FROM trial_change "
                        "GROUP BY field ORDER BY n DESC").fetchall()
        line(OK, "change events",
             ", ".join(f"{x['field']}={x['n']}" for x in ch) or
             "none yet (expected until a record changes upstream)")

        nih = cx.execute("SELECT COUNT(DISTINCT nct_id) FROM trial_collaborator "
                         "WHERE collaborator_class='NIH'").fetchone()[0]
        line(OK, "NIH-collaborator trials", f"{nih} (the RePORTER join target)")

if cx and "raw_page" in present:
    paths = [r[0] for r in cx.execute("SELECT raw_path FROM raw_page")]
    missing = [p for p in paths if not Path(p).exists()]
    line(OK if not missing else BAD, "archive integrity",
         f"{len(paths)} archived responses, all present" if not missing
         else f"{len(missing)} MISSING, e.g. {missing[0][:50]}")

    try:
        from context import RunContext
        import landing
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        ctx = RunContext(run_id=0, started_at=now,
                         deadline=now + timedelta(minutes=1),
                         config=cfg or {"general": {"contact_email": "x@y.z"}},
                         db_path=db, raw_dir=HERE / "data" / "raw",
                         cache_dir=HERE / "data" / "cache",
                         use_cache=False, dry_run=True)
        orphans = landing.orphan_files(ctx)
        line(OK, "orphan archive files",
             "none" if not orphans else
             f"{len(orphans)} file(s) with no DB row (harmless)")
    except Exception as e:
        line(WARN, "orphan check", f"{type(e).__name__}: {e}")

if cx:
    fl = cx.execute("SELECT http_status, COUNT(*) n, SUM(bytes) b FROM fetch_log "
                    "GROUP BY http_status ORDER BY n DESC").fetchall()
    for r in fl:
        st = OK if r["http_status"] == 200 else WARN
        line(st, f"fetch_log HTTP {r['http_status']}",
             f"{r['n']} requests, {(r['b'] or 0)/1e6:.2f} MB")
    cx.close()


# ===========================================================================
print(f"\n{'=' * 74}\nSUMMARY\n{'=' * 74}")
print(f"  python           {sys.version.split()[0]}")
print(f"  project dir      {HERE}")
print(f"  files checked    {len(py_files)} python files")
print(f"  problems         {len(problems)}")
print(f"  warnings         {len(warnings_)}")
if problems:
    print("\n  PROBLEMS:")
    for p in problems:
        print(f"    - {p}")
if warnings_:
    print("\n  warnings (usually expected at this stage):")
    for w in warnings_:
        print(f"    - {w}")
print()
sys.exit(1 if problems else 0)
