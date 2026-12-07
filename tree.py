#!/usr/bin/env python3
"""
tree.py — print the project file tree, annotated and grouped by role.

    python tree.py                 the tree
    python tree.py --md            markdown, for pasting into a document
    python tree.py --data          include data/ and logs/ with sizes
    python tree.py --check         flag anything missing or unexpected

`ls` sorts alphabetically, which scatters a pipeline across the page:
api.py next to app.py next to check_all.py, with nothing to say that the first
is the query layer, the second the UI and the third a health tool. This groups
by what a file DOES and says so on the line, so the layout teaches the
architecture instead of hiding it.

--check is the useful one over time. It knows which files SHOULD exist, so it
reports a missing module (did it get deleted, or never copied across?) and an
unexpected one (a stray script, a leftover backup) rather than leaving both for
you to notice.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

# (filename, role, one-line description). Order within a group is deliberate:
# it follows the flow of data, not the alphabet.
GROUPS: list[tuple[str, str, list[tuple[str, str]]]] = [
    ("Entry point", "What Task Scheduler calls, and the contract it dispatches on.", [
        ("run_daily.py", "orchestrates five phases; owns exit codes and the lock"),
        ("run_daily.bat", "Windows wrapper: working dir, venv, exit-code propagation"),
        ("context.py", "RunContext + SourceResult — the only contract between modules"),
        ("config.toml", "every tunable: scope terms, sources, rates, email, nlp"),
    ]),
    ("Shared machinery", "Used by every source; none of it knows about any API.", [
        ("http_client.py", "rate limits, retries, cache, request log. stdlib only"),
        ("landing.py", "raw archive, content hashing, cursors, term rotation"),
        ("dates.py", "raw-beside-parsed dates; precision and timezone provenance"),
    ]),
    ("Sources", "One per API. Each exposes exactly fetch(ctx) -> SourceResult.", [
        ("sources/__init__.py", "makes it a package — required, must not be deleted"),
        ("sources/ctgov.py", "ClinicalTrials.gov v2 — watermark stop"),
        ("sources/reporter.py", "NIH RePORTER — POST body, core-project identity"),
        ("sources/edgar.py", "SEC full-text search — DISCOVERY: topic in, companies out"),
        ("sources/edgar_submissions.py", "SEC per-CIK — MONITORING, disabled by default"),
        ("sources/openfda.py", "openFDA drugsfda — molecule-scoped, no indication field"),
        ("sources/rss.py", "feeds; firehose and templated, per-feed User-Agent"),
    ]),
    ("Transform", "Raw JSON to typed tables, entities, and deduplicated text.", [
        ("normalize.py", "30+ tables, 14 views, entity + claim. Dropped and rebuilt"),
        ("resolve.py", "org/person identity, tiered matching, review queue. STATEFUL"),
        ("textunits.py", "content-hash dedup of text, classification, processing ledger"),
    ]),
    ("Checks", "Run every time; a failure fails the run.", [
        ("verify.py", "~38 post-ingest checks"),
        ("quality.py", "declared column expectations -> data_issue rows"),
    ]),
    ("Access", "The contract everything downstream reads through.", [
        ("api.py", "read functions over the views, plus the few writes"),
        ("nlp.py", "two model layers: triage at ingest, summary before delivery"),
    ]),
    ("Interface", "Streamlit. A separate process with a separate requirements file.", [
        ("app.py", "Today — the cross-source timeline"),
        ("ui_common.py", "cached loaders, error boundary, formatting"),
        ("pages/1_Review_queue.py", "decide organization merges — the page with a real user"),
        ("pages/2_Candidates.py", "EDGAR discovery; prints config, never writes it"),
        ("pages/3_Organizations.py", "what entity resolution bought"),
        ("pages/4_Pipeline_health.py", "cursors, failed checks, changes, text savings"),
        ("pages/5_Ask.py", "chat over the database via api.py tool calls"),
    ]),
    ("Delivery", "", [
        ("send_digest.py", "build and email the briefing; run AFTER run_daily"),
    ]),
    ("Tools", "Run by hand, never by the scheduler.", [
        ("probe_apis.py", "one request per source; report the REAL structure"),
        ("probe_feeds.py", "fetch every feed; distinguish 403 from 200-but-empty"),
        ("check_all.py", "project health: files, syntax, imports, config, database"),
        ("check_schedule.py", "will the UNATTENDED 6am run work? different question"),
        ("explore_raw.py", "explore raw JSON: paths, coverage, values, archive"),
        ("run_sql.py", "read-only SQL runner"),
        ("resolve_ciks.py", "exact company -> CIK. Stem matching deliberately removed"),
        ("purge_source.py", "remove out-of-scope raw. The exception to immutability"),
        ("migrate_paths.py", "archive paths absolute -> relative. One-time, idempotent"),
        ("secrets_loader.py", "credentials from env or secrets.toml, never config"),
        ("test_email.py", "isolate which layer of sending is broken"),
        ("tree.py", "this file"),
    ]),
    ("Tests", "58 tests, all offline against local HTTP servers.", [
        ("test_http.py", "18 — retries, throttling, decoding, cache, deadline"),
        ("test_landing.py", "25 — dates, dedupe, cursors, path resolution"),
        ("test_ctgov.py", "15 — pagination, watermark stop, failure isolation"),
    ]),
    ("Documentation", "", [
        ("README.md", "what it collects and how to run it — start here"),
        ("CODEMAP.md", "architecture, and why each module exists"),
        ("REFERENCE.md", "every file and every function"),
        ("CHECKPOINT.md", "project state, decisions, what is outstanding"),
        ("CLEANING_FRAMEWORK.md", "entity resolution design, measured before built"),
        ("HANDOFF_SQL_TEACHING.md", "for an agent teaching SQL against this database"),
        ("TROUBLESHOOTING.md", "Task Scheduler diagnosis"),
        ("CHECKPOINT_01_sept.md", "superseded; kept for the reasoning behind "
         "decisions that are now just facts"),
        ("CHECKPOINT_08_oct.md", "superseded; same reason"),
        ("queries.sql", "75 tested exploratory queries"),
        (".gitignore", "data/, logs/, venv, and secret patterns. config.toml is NOT ignored"),
        ("requirements.txt", "pipeline deps — effectively none on 3.11+"),
        ("requirements-ui.txt", "Streamlit only. Kept separate on purpose"),
        ("FILETREE.md", "this tree, rendered — regenerate with `python tree.py --md`"),
    ]),
]

GENERATED = [
    ("data/bio.db", "the database"),
    ("data/raw/YYYY/MM/DD/<source>/", "verbatim API responses — the archive"),
    ("data/cache/", "HTTP cache, off for scheduled runs"),
    ("logs/biofetch.log", "rotating run log"),
    ("logs/stdout.log", "what the .bat captured — catches pre-logging failures"),
]


def lines(n: int, p: Path) -> str:
    try:
        return f"{len(p.read_text(encoding='utf-8', errors='replace').splitlines()):>5}"
    except OSError:
        return "    ?"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--md", action="store_true", help="markdown output")
    ap.add_argument("--data", action="store_true", help="include data/ and logs/")
    ap.add_argument("--check", action="store_true", help="flag missing/unexpected")
    a = ap.parse_args()

    known = {f for _, _, items in GROUPS for f, _ in items}
    total_lines = total_files = 0
    missing: list[str] = []

    out: list[str] = []
    if a.md:
        out.append("# Project file tree\n")
        out.append("```")
    out.append(f"{HERE.name}/")

    for title, blurb, items in GROUPS:
        out.append("")
        out.append(f"  {title.upper()}" + (f"  — {blurb}" if blurb else ""))
        for name, desc in items:
            p = HERE / name
            if p.exists():
                n = lines(0, p)
                total_files += 1
                try:
                    total_lines += int(n)
                except ValueError:
                    pass
                mark = " "
            else:
                n, mark = "    —", "!"
                missing.append(name)
            out.append(f"  {mark} {name:30} {n}  {desc}")

    if a.data:
        out.append("")
        out.append("  GENERATED  — not in version control; created by running the pipeline")
        for name, desc in GENERATED:
            p = HERE / name.split("<")[0].rstrip("/")
            exists = p.exists()
            size = ""
            if exists and p.is_file():
                size = f"{p.stat().st_size/1e6:.1f}MB"
            elif exists:
                size = f"{sum(1 for _ in p.rglob('*') if _.is_file())} files"
            out.append(f"    {name:38} {size:>10}  {desc}")

    out.append("")
    out.append(f"  {total_files} files, {total_lines:,} lines")
    if a.md:
        out.append("```")

    print("\n".join(out))

    if a.check:
        print()
        if missing:
            print(f"  MISSING ({len(missing)}):")
            for m in missing:
                print(f"    ! {m}")
        here = {str(p.relative_to(HERE)).replace("\\", "/")
                for p in HERE.rglob("*")
                if p.is_file() and "__pycache__" not in str(p)
                and not str(p.relative_to(HERE)).startswith(("data/", "logs/", "."))}
        extra = sorted(here - known)
        if extra:
            print(f"  NOT IN THE MAP ({len(extra)}) — a stray script, a backup, "
                  f"or something new that belongs in tree.py:")
            for e in extra:
                print(f"    ? {e}")
        if not missing and not extra:
            print("  tree matches the map exactly.")
        return 1 if missing else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
