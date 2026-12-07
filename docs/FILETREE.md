# Project file tree

```
biofetch/

  ENTRY POINT  — What Task Scheduler calls, and the contract it dispatches on.
    run_daily.py                     727  orchestrates five phases; owns exit codes and the lock
    run_daily.bat                     65  Windows wrapper: working dir, venv, exit-code propagation
    context.py                       134  RunContext + SourceResult — the only contract between modules
    config.toml                      506  every tunable: scope terms, sources, rates, email, nlp

  SHARED MACHINERY  — Used by every source; none of it knows about any API.
    http_client.py                   449  rate limits, retries, cache, request log. stdlib only
    landing.py                       637  raw archive, content hashing, cursors, term rotation
    dates.py                         216  raw-beside-parsed dates; precision and timezone provenance

  SOURCES  — One per API. Each exposes exactly fetch(ctx) -> SourceResult.
    sources/__init__.py                0  makes it a package — required, must not be deleted
    sources/ctgov.py                 268  ClinicalTrials.gov v2 — watermark stop
    sources/reporter.py              266  NIH RePORTER — POST body, core-project identity
    sources/edgar.py                 410  SEC full-text search — DISCOVERY: topic in, companies out
    sources/edgar_submissions.py     307  SEC per-CIK — MONITORING, disabled by default
    sources/openfda.py               258  openFDA drugsfda — molecule-scoped, no indication field
    sources/rss.py                   426  feeds; firehose and templated, per-feed User-Agent

  TRANSFORM  — Raw JSON to typed tables, entities, and deduplicated text.
    normalize.py                    2024  30+ tables, 14 views, entity + claim. Dropped and rebuilt
    resolve.py                       830  org/person identity, tiered matching, review queue. STATEFUL
    textunits.py                     332  content-hash dedup of text, classification, processing ledger

  CHECKS  — Run every time; a failure fails the run.
    verify.py                        396  ~38 post-ingest checks
    quality.py                       294  declared column expectations -> data_issue rows

  ACCESS  — The contract everything downstream reads through.
    api.py                           751  read functions over the views, plus the few writes
    nlp.py                           405  two model layers: triage at ingest, summary before delivery

  INTERFACE  — Streamlit. A separate process with a separate requirements file.
    app.py                           146  Today — the cross-source timeline
    ui_common.py                     223  cached loaders, error boundary, formatting
    pages/1_Review_queue.py          115  decide organization merges — the page with a real user
    pages/2_Candidates.py             60  EDGAR discovery; prints config, never writes it
    pages/3_Organizations.py          84  what entity resolution bought
    pages/4_Pipeline_health.py        86  cursors, failed checks, changes, text savings
    pages/5_Ask.py                   285  chat over the database via api.py tool calls

  DELIVERY
    send_digest.py                   416  build and email the briefing; run AFTER run_daily

  TOOLS  — Run by hand, never by the scheduler.
    probe_apis.py                    598  one request per source; report the REAL structure
    probe_feeds.py                   162  fetch every feed; distinguish 403 from 200-but-empty
    check_all.py                     430  project health: files, syntax, imports, config, database
    check_schedule.py                235  will the UNATTENDED 6am run work? different question
    explore_raw.py                   451  explore raw JSON: paths, coverage, values, archive
    run_sql.py                        86  read-only SQL runner
    resolve_ciks.py                  328  exact company -> CIK. Stem matching deliberately removed
    purge_source.py                  172  remove out-of-scope raw. The exception to immutability
    migrate_paths.py                 164  archive paths absolute -> relative. One-time, idempotent
    secrets_loader.py                159  credentials from env or secrets.toml, never config
    test_email.py                    233  isolate which layer of sending is broken
    tree.py                          210  this file

  TESTS  — 58 tests, all offline against local HTTP servers.
    test_http.py                     316  18 — retries, throttling, decoding, cache, deadline
    test_landing.py                  313  25 — dates, dedupe, cursors, path resolution
    test_ctgov.py                    279  15 — pagination, watermark stop, failure isolation

  DOCUMENTATION
    README.md                        229  what it collects and how to run it — start here
    CODEMAP.md                       431  architecture, and why each module exists
    REFERENCE.md                     498  every file and every function
    CHECKPOINT.md                    238  project state, decisions, what is outstanding
    CLEANING_FRAMEWORK.md            275  entity resolution design, measured before built
    HANDOFF_SQL_TEACHING.md          299  for an agent teaching SQL against this database
    TROUBLESHOOTING.md               356  Task Scheduler diagnosis
    CHECKPOINT_01_sept.md            477  superseded; kept for the reasoning behind decisions that are now just facts
    CHECKPOINT_08_oct.md             528  superseded; same reason
    queries.sql                      516  75 tested exploratory queries
    .gitignore                        73  data/, logs/, venv, and secret patterns. config.toml is NOT ignored
    requirements.txt                  80  pipeline deps — effectively none on 3.11+
    requirements-ui.txt               17  Streamlit only. Kept separate on purpose
    FILETREE.md                        0  this tree, rendered — regenerate with `python tree.py --md`

  58 files, 19,269 lines
```
