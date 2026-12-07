# biofetch — Project Checkpoint

**Date:** 1 September 2026
**State:** ClinicalTrials.gov running end to end on a schedule-ready pipeline.
Four sources still to build.

Written so that work can resume from here with no other context. If you are
picking this up cold, read §1, §3 and §9 and you will know where you are.

---

## 1. What this is

A locally hosted pipeline that pulls biopharma intelligence from public APIs
into a queryable database each morning, unattended, via Windows Task Scheduler.
It feeds competitive monitoring and licensing/M&A lead sourcing for a nephrology
and renal-fibrosis programme.

**Machine:** `C:\Users\Drago\auto_run`, Python 3.13.2, Windows, Task Scheduler.
**Storage:** SQLite (`data\bio.db`) plus a plain-file raw archive
(`data\raw\YYYY\MM\DD\<source>\`).
**Runtime dependencies:** none on Python 3.11+ except `tzdata` on Windows.

### The one idea everything follows from

**Fetching is irreversible; parsing is free.** You cannot un-fetch a record, and
an API can change or disappear. But a stored response can be re-parsed a
thousand times for nothing. So:

- Raw responses are archived to disk **before** anything else, and never edited.
- Derived tables are dropped and rebuilt on every run.
- A wrong extraction path costs a re-run of one phase, never a refetch.

Everything else in this document is a consequence of that.

---

## 2. Deliverables inventory

### `biofetch/` — the pipeline (4,538 lines)

| File | Lines | Purpose | State |
|---|---|---|---|
| `run_daily.py` | 588 | Entrypoint: lock, config, orchestration, exit codes | works |
| `context.py` | 116 | `RunContext` / `SourceResult` — the source contract | works |
| `config.toml` | 152 | All settings. Currently narrowed to one term, 2 pages | works |
| `http_client.py` | 449 | Rate limiting, retries, TTL cache, request log | 18 tests pass |
| `landing.py` | 446 | Raw archive, hashing, dedupe, cursors, assumptions | 24 tests pass |
| `dates.py` | 216 | Raw-plus-parsed date convention | covered by test_landing |
| `normalize.py` | 348 | Raw JSON → 7 typed tables, relevance, change events | works |
| `verify.py` | 228 | 20 post-ingest checks | fault-injection tested |
| `probe_apis.py` | 518 | One-off live API structural probe | ran successfully |
| `sources/ctgov.py` | 232 | ClinicalTrials.gov fetcher | 15 tests pass, live-verified |
| `sources/__init__.py` | 0 | Makes `sources` a package — **required** | — |
| `run_daily.bat` | 23 | Task Scheduler wrapper | works |
| `requirements.txt` | — | `tomli` (<3.11), `tzdata` (Windows) | works |
| `TROUBLESHOOTING.md` | 356 | Task Scheduler diagnosis | reference |

**Not yet written:** `sources/openfda.py`, `sources/rss.py`,
`sources/reporter.py`, `sources/sbir.py`.

### Other artifacts in the project

| Path | What |
|---|---|
| `notebook/explore_step_by_step.ipynb` | 155-cell teaching notebook, five sources, all cells execute |
| `notebook/HANDOFF.md` | Notebook handoff plus API/data-structure reference |
| `Tier1_Source_Report_and_Patent_Canvassing.md` | Source audit, Tiers 1–2, patent canvassing architecture |
| `Retrieval_System_Architecture_Overview.md` | Nine-layer system design, per-source mapping, lead recipes |
| `notes_newswires_and_nih.md` | Working notes on RSS and RePORTER/SBIR ingestion |
| `explore/` | Earlier CLI exploration scripts (superseded by the notebook) |

---

## 3. Verified facts about the live APIs

Established by `probe_apis.py` against the real services on 2026-09-01. These
are facts, not guesses — everything below was observed.

### ClinicalTrials.gov v2 — working

```
GET https://clinicaltrials.gov/api/v2/studies
```

| Property | Value |
|---|---|
| Auth | none |
| Envelope | `studies` (list), `nextPageToken` (str), `totalCount` (int) |
| Identifier | `protocolSection.identificationModule.nctId` |
| Watermark | `protocolSection.statusModule.lastUpdatePostDateStruct.date` |
| Sort for delta | `LastUpdatePostDate:desc` |
| `pageSize` | **defaults to 10** — always set explicitly |
| Nesting depth | 5 |
| "renal fibrosis" total | 238 studies |

**`query.cond` performs semantic MeSH expansion.** The top hit for "renal
fibrosis" was acute kidney injury in cirrhosis, with no fibrosis term anywhere
in the record. The expansion is visible in
`derivedSection.conditionBrowseModule`. Consequence: the query is a coarse net,
not a filter. Land everything and score relevance locally.

**Arrays vary by study type.** An observational record has `armGroups` and *no*
`interventions`. Also present: `stdAges`, `secondaryOutcomes`,
`centralContacts`, `conditionBrowseModule.meshes`. Nothing may assume an array
exists.

**Mixed date precision within a single record.** `statusVerifiedDate` and
`startDateStruct.date` were `YYYY-MM` while `studyFirstSubmitDate` was
`YYYY-MM-DD`. This is a per-value property, not a per-field one.

### openFDA drugsfda — working (after a fix)

```
GET https://api.fda.gov/drug/drugsfda.json
```

| Property | Value |
|---|---|
| Auth | optional key, raises limits |
| Envelope | `results`, `meta.results.total`, `meta.last_updated` |
| Identifier | `application_number` (top level) |
| Pagination | `limit` + `skip`, ceiling ~25,000 |
| Nesting | lists inside lists: `submissions[]`, `products[]`, `products[].active_ingredients[]` |
| Dates | `YYYYMMDD` strings, consistent |

**Range syntax uses a SPACE, not `+TO+`.** Writing `+TO+` in a parameter value
makes `urlencode` escape the plus to `%2B`, the server receives literal plus
signs, and it returns HTTP 500 with a `parse_exception` at column 56. This was
my bug, carried over from a hardcoded URL string in the notebook.

```python
# WRONG
{"search": "submissions.submission_status_date:[20260504+TO+20260901]"}
# RIGHT
{"search": "submissions.submission_status_date:[20260504 TO 20260901]"}
```

`meta.last_updated` reports the freshness of FDA's own data and is a better
signal than your fetch clock.

### NIH RePORTER — working

```
POST https://api.reporter.nih.gov/v2/projects/search
```

| Property | Value |
|---|---|
| Method | **POST with a JSON criteria body** |
| Envelope | `results`, `meta.total` |
| Record identity | `(core_project_num, fiscal_year)` |
| Entity identity | `core_project_num` |
| Pagination | `offset` + `limit`, ceiling ~14,999 |
| Watermark | `award_notice_date` |
| Nesting depth | 3 |

**POST moves the cache key.** Every query hits the same URL, so
`sha256(url)` collides across searches. `http_client.post_json` keys on
`sha256(method + url + body)`. A GET-based client would silently return the
wrong cached result.

**The core-project trap, confirmed live:** `project_num = '2R01DK117913-06A1'`
versus `core_project_num = 'R01DK117913'`. Counting the former counts every
renewal year as a separate grant.

**`principal_investigators[].profile_id` is present** (observed: `8682163`) —
the durable person identifier, and the joinable link in the origination chain.

**`award_notice_date` is `2026-08-25T00:00:00`** — ISO with no `Z`, therefore
naive. Always midnight, so it is a date rather than a timestamp.

**The `organization` block has 17 keys with legacy duplicates.** `city` is
`None` while `org_city` is populated; there is both `org_ueis[]` (array) and
`primary_uei` (scalar). Easy to read the wrong one.

### RSS feeds — all three working

| Feed | Entries | Notes |
|---|---|---|
| GlobeNewswire biotech subject feed | 20 | **Not actually biotech-filtered** — top item was Ålandsbanken Abp in Swedish. Has a `language` field worth filtering on |
| fiercepharma.com/rss/xml | 25 | trade |
| fiercebiotech.com/rss/xml | 25 | trade, separate publication |

Five parser traps, all confirmed live:

| Trap | Silent consequence |
|---|---|
| Fierce wraps every `<title>` in an `<a>` tag | `.text` returns `None`; items parse "fine" with empty headlines. Use `itertext()` |
| GlobeNewswire has three repeated `<category>` elements | A dict built with `setdefault` keeps the first and drops the rest |
| Fierce `pubDate` is `Sep 1, 2026 10:17am` | Parses with **neither** `parsedate_to_datetime` nor `fromisoformat`. Needs `strptime("%b %d, %Y %I:%M%p")`, and is timezone-naive |
| GlobeNewswire `pubDate` is `Tue, 01 Sep 2026 12:15 GMT` | No seconds, but RFC 822 parsing handles it |
| `-0000` offsets parse to a **naive** datetime | `.astimezone()` then applies the local machine's zone |

**Wire versus trade, measured:** GlobeNewswire items carry tickers
(`(NASDAQ: NPHG)`), NCT ids and `SOURCE:` lines. Fierce items carry none of
these. Identifier regexes work on primary sources; trade press needs a
watchlist gazetteer.

### SBIR.gov — blocked

```
GET https://api.www.sbir.gov/public/api/awards  ->  403 {"message":"Forbidden"}
```

Under maintenance as of this checkpoint. `probe_apis.py` now tries five
endpoint variants. Set `[sources.sbir] enabled = false` until it returns.

---

## 4. The assumptions register

Assumptions live in the database, not in comments. `landing.SEED_ASSUMPTIONS` is
written to the `assumption` table on every run, so the decision and its
rationale exist in both version control and the data.

```sql
SELECT key, value, status FROM assumption ORDER BY status, key;
SELECT key, consequence FROM assumption WHERE status = 'assumed';
```

| Key | Value | Status |
|---|---|---|
| `fierce.naive_timestamp_timezone` | `America/New_York` | **assumed** |
| `reporter.award_notice_date_tz` | `UTC` | **assumed** |
| `dates.partial_padding` | pad for sorting, never present without precision | verified |
| `openfda.range_syntax` | space, not `+TO+` | verified |
| `ctgov.query_cond_expansion` | semantic expansion; recall broad, precision low | verified |
| `reporter.record_identity` | `(core_project_num, fiscal_year)` | verified |

Each row records **what breaks if it is wrong**. For the Fierce timezone: a
wrong zone shifts every article 4–5 hours and can place a trade article *before*
the wire release it reports on, so it is detectable as negative lead times in
the latency query.

`verify.py` surfaces the unverified ones on every run
(`open_assumptions` check), so they cannot be quietly forgotten.

---

## 5. Design decisions and their reasons

**SQLite plus a file archive, not Postgres, not JSON files.** One nightly writer
and an analyst running queries does not need a server. JSON files are not
queryable. Payloads live as files because the archive is the one thing that
cannot be re-created; the database stays small and fast. Never put `bio.db` in
OneDrive, Dropbox or a network share — sync clients and SMB break SQLite locking
and will corrupt it.

**File before row.** A file with no database row is a harmless orphan you can
detect. A row pointing at a missing file is broken data.

**`context.py` is a separate module.** `run_daily.py` runs as `__main__`, so a
source doing `from run_daily import SourceResult` triggers a second import under
the name `run_daily`, producing a *different* class object. The error reads
`returned SourceResult, expected SourceResult`. Keeping the contract in its own
module means exactly one class.

**One function per source: `fetch(ctx) -> SourceResult`.** `run_daily.py`
dispatches by name via `importlib` and contains no per-source branches. Adding a
source is a new file plus a config line; disabling one is `enabled = false`.

**A source failing is normal, not fatal.** Each runs in its own try/except and
records its own result. openFDA being down must never stop ClinicalTrials.gov
from landing. Unimplemented modules report `module not implemented`.

**Fetch and normalize are separate phases.** Fetching is irreversible and
network-bound; normalizing is local and rebuildable.
`run_daily.py --only normalize` re-derives everything from data you already hold.

**No fixture fallback in production.** The notebook falls back to canned samples
when the network fails; the pipeline does not. A scheduled run that silently
"succeeds" on stale data is worse than one that fails loudly.

**Verification failure fails the run.** Interactively you can eyeball a warning.
At 6am with nobody watching, a check that only prints is a check that does
nothing.

**Dates keep three columns.** `<field>_raw`, `<field>`, `<field>_precision`. A
padded value presented without its precision reports schedule slips that never
happened.

**Relevance is scored locally, never filtered at ingest.** Filtering at ingest
is a decision you cannot undo. Records arriving via MeSH expansion are kept and
tagged `match_kind = 'expanded'`.

**Confidence scores are per join method.** 1.0 for a cited NCT id, 0.95 for
ticker→CIK, 0.70 for a company name stem, 0.40 for a shared institution.
Collapsing these into one number throws away information.

---

## 6. Database schema (current, verified)

### Raw layer — immutable

```
raw_page        page_id, run_id, source, url, request_params, http_status,
                fetched_at, content_sha256, n_records, n_bytes, raw_path,
                provenance
                UNIQUE(source, content_sha256)

raw_record      record_id, source, natural_key, content_sha256, first_page_id,
                first_seen_at, last_seen_at, n_observations, watermark_value,
                payload
                UNIQUE(source, content_sha256)

record_versions (view) source, natural_key, n_versions, first_version,
                       latest_version   -- WHERE COUNT(*) > 1

source_cursor   source, watermark_field, watermark_value, last_run_id,
                last_run_at, last_status, note, total_records

fetch_log       log_id, run_id, source, method, url, body_hash, started_at,
                elapsed_ms, http_status, bytes, attempt, from_cache, error

assumption      key, value, rationale, applies_to, consequence, status,
                decided_at, reviewed_at
```

Two columns carry the design: **`natural_key`** (identity) and
**`content_sha256`** (sameness). Same key + different hash = the record changed.

### Derived layer — dropped and rebuilt every run

```
trial               27 cols. One row per NCT, LATEST version only.
                    Dates as raw/value/precision triples.
                    match_kind, matched_terms, n_matched, n_versions.
trial_condition     nct_id, condition, is_keyword
trial_intervention  nct_id, intervention_type, intervention_name
trial_phase         nct_id, phase
trial_collaborator  nct_id, collaborator, collaborator_class   -- NIH join lives here
trial_location      nct_id, facility, city, state, country
trial_change        nct_id, field, old_value, new_value, observed_at,
                    old_record_id, new_record_id
```

`trial_change` is the event stream. The registry reports current state, so an
enrollment cut exists only as a diff between two stored versions. Watched
fields: `overall_status`, `enrollment`, `primary_completion`, `start_date`,
`why_stopped`, `study_type`.

### Run bookkeeping — owned by `run_daily.py`

```
run          run_id, started_at, finished_at, status, exit_code, host, argv,
             sources_ok, sources_failed, records_new, duration_s, error
run_source   run_id, source, ok, pages, records_seen, records_new,
             cursor_before, cursor_after, provenance, duration_s, error, notes
run_check    run_id, check_name, passed, detail
```

---

## 7. Tests, and how to run everything

```cmd
cd /d C:\Users\Drago\auto_run

python test_http.py                     :: 18 tests, local server, no internet
python test_landing.py                  :: 24 tests
python test_ctgov.py                    :: 15 tests, mock paginated API

python probe_apis.py --save             :: live structural probe, writes probe.db
python run_daily.py --dry-run           :: show the plan, touch nothing
python run_daily.py --source ctgov      :: one source
python run_daily.py --only normalize     :: re-derive from stored raw
python run_daily.py                     :: full run: fetch, normalize, verify
python run_daily.py --verbose            :: with tracebacks
```

**57 tests total, all passing.** All run offline against local HTTP servers.

Exit codes: `0` ok, `1` partial (a source or check failed), `2` fatal (config,
paths, DB), `3` another instance running.

`verify.py` runs 20 checks. The load-bearing one is `extraction_complete`:
fewer `trial` rows than distinct NCT ids means records failed to parse, and
nothing else would tell you. Fault injection confirmed the checks fail when data
is corrupted — deleted rows, moved archive files, nulled keys, negative
enrollment and reversed dates all produce FAIL.

---

## 8. Bugs found and fixed (worth not repeating)

| Bug | How it surfaced | Fix |
|---|---|---|
| Local `http.py` shadows the stdlib `http` package, breaking `urllib` | Tested deliberately | Module named `http_client.py` |
| `SourceResult` existed twice (`__main__` vs `run_daily`) | Contract test failed with a nonsense message | Extracted `context.py` |
| `logging.basicConfig` in `resolve_paths` duplicated every log line | Visible in first run output | `resolve_paths` returns warnings; caller logs them |
| `get_cursor` crashed on a fresh database | `test_ctgov.py` on a clean DB | Tolerates a missing table, returns `None` |
| `orphan_files` compared path strings | Fault-injection run reported false orphans | Compares resolved paths |
| A loop variable named `text` shadowed SQLAlchemy's `text()` | Notebook execution failed five cells downstream | Renamed |
| `+TO+` in an openFDA query became `%2B` | Live probe: HTTP 500 parse_exception | Plain space |
| Fierce titles wrapped in `<a>` made `.text` return `None` | Live feed produced empty headlines | `itertext()` |
| Fierce `pubDate` parsed by neither stdlib parser | Every Fierce date was null | `strptime("%b %d, %Y %I:%M%p")` |
| Escaped newlines written as literal newlines by a build script | Generated notebook cells had syntax errors | Rewrote as `print(); print(...)` |

Environment failures encountered on Windows: `.bat` containing a stale path;
doubled backslash in a batch path; missing `logs\` directory causing cmd to skip
the command and return 1 (a false positive that looked like success); reading
`%errorlevel%` after an intervening command; Python 3.10 lacking `tomllib`.

**The rule that came out of that:** an exit code does not prove the script ran.
Check the result code, the log file and the `run` table, and require all three
to agree.

---

## 9. Where to pick up

### Immediate next step

**`sources/openfda.py`.** Already verified reachable, and its shape — lists
inside lists, three levels deep — tests whether the normalize layer generalizes
before RSS adds prose parsing on top. Pattern to follow: `sources/ctgov.py`,
which is the reference implementation of the contract.

Needs: `application_number` as the natural key, `limit`/`skip` pagination with
the ceiling check, `meta.last_updated` as the cursor value, and three child
tables (`drug_application`, `drug_submission`, `drug_product`).

### Then, in order

1. **`sources/rss.py`** — the parser fixes from §3 are already proven in the
   notebook (`itertext`, namespace-agnostic, `strptime` for Fierce, repeated-tag
   lists). Needs `feed_health` for gap detection, since RSS cannot be
   backfilled. Land every item and tag relevance; do not filter at ingest.
2. **`sources/reporter.py`** — POST body, offset ceiling, and
   `(core_project_num, fiscal_year)` as the record key.
3. **`sources/sbir.py`** — once the API is out of maintenance.
4. **Widen the ctgov scope** — drop `query_terms` from `[sources.ctgov]` to use
   all of `scope.indications`, and raise `max_pages`. Only after eyeballing the
   current 200 records.
5. **Entity resolution** — ticker→CIK from the SEC company-tickers file. Exact,
   free, and half the cross-source value depends on it.
6. **Task Scheduler** — being handled in a separate thread. `TROUBLESHOOTING.md`
   covers diagnosis; enable task history first, it is off by default.

### Open questions

- **openFDA and the Orange Book.** Does openFDA expose the patent and
  exclusivity tables, or only the product/therapeutic-equivalence layer? If
  only the latter, patent listings need a monthly file parser. This gates the
  only authoritative patent-number-to-approved-product join available free.
- **GlobeNewswire feed selection.** The biotech subject feed returns
  all-sector, multi-language items. Either find a genuinely filtered feed or
  filter locally on `language` plus the watchlist.
- **Fierce timezone.** Assumed Eastern, recorded as `assumed`. Verify by
  checking for negative wire-to-trade lead times once both feeds are ingesting.
- **Deployment scale and purpose ranking.** Two of the three questions from the
  architecture phase are still unanswered; the defaults taken are listed in §0
  of `Retrieval_System_Architecture_Overview.md`.

### What is deliberately not built yet

No LLM extraction layer, no entity resolution beyond a name-normalizing stub, no
email alerting, no Postgres, no S3, no scheduling logic inside Python. Task
Scheduler is the scheduler.

---

## 10. Live-verified evidence

For confidence when resuming: these were confirmed against the real world, not
against fixtures.

- `probe_apis.py` reached ClinicalTrials.gov, openFDA (after the `+TO+` fix),
  RePORTER and all three RSS feeds. SBIR returned 403 (maintenance).
- `run_daily.py --source ctgov` completed on the live API.
- **NCT07797114** was opened on clinicaltrials.gov and its sponsor and
  last-update date matched what the pipeline stored.
- A second run reported **0 new records** — idempotency confirmed on live data.
- `test_http.py`, `test_landing.py` and `test_ctgov.py` all pass on the Windows
  machine, not only in development.
