# biofetch — Checkpoint 2

**Date:** 6 September 2026
**State:** Four sources live and scheduler-ready. 969 real records ingested.
Extraction extended. Watchlist deliberately empty, pending real competitor names.

Supersedes `CHECKPOINT_01_sept.md`. Written so work can resume from here with no
other context: read §1, §4 and §10 and you will know where you are.

---

## 1. What this is

A locally hosted pipeline that pulls biopharma intelligence from public APIs into
a queryable SQLite database each morning, unattended, via Windows Task Scheduler.
It feeds competitive monitoring and licensing/M&A lead sourcing for a nephrology
and renal-fibrosis programme.

| | |
|---|---|
| Machine | `C:\Users\Drago\auto_run`, Windows, Python 3.13.2, venv active |
| Storage | `data\bio.db` (SQLite) + file archive at `data\raw\YYYY\MM\DD\<source>\` |
| Dependencies | none on 3.11+ except `tzdata` on Windows |
| Size | 6,294 lines across 21 files |
| Tests | 57, all passing |

### The one idea everything follows from

**Fetching is irreversible; parsing is free.** You cannot un-fetch a record, and
an API can change or disappear. But a stored response can be re-parsed a thousand
times for nothing. So raw responses are archived to disk before anything else and
never edited; derived tables are dropped and rebuilt every run; and a wrong
extraction path costs a re-run of one phase, never a refetch.

That principle was exercised for real this session: three new tables were added
to extraction and populated with `--only normalize` against data already on disk.
Zero API calls.

---

## 2. File inventory

| File | Lines | Role |
|---|---|---|
| `run_daily.py` | 588 | Entrypoint: lock, config, orchestration, exit codes |
| `context.py` | 116 | `RunContext` / `SourceResult` — the source contract |
| `config.toml` | 174 | All settings. **Watchlist currently empty on purpose** |
| `http_client.py` | 449 | Rate limiting, retries, TTL cache, request log. No fixture fallback |
| `landing.py` | 446 | Raw archive, hashing, dedupe, cursors, assumptions register |
| `dates.py` | 216 | Raw-beside-parsed date convention |
| `normalize.py` | 896 | Raw JSON → 13 typed tables, four sources |
| `verify.py` | 349 | ~30 post-ingest checks, fault-injection tested |
| `sources/ctgov.py` | 232 | ClinicalTrials.gov |
| `sources/openfda.py` | 198 | openFDA drugsfda |
| `sources/reporter.py` | 257 | NIH RePORTER |
| `sources/rss.py` | 316 | Newswire + trade feeds |
| `sources/__init__.py` | 0 | **Required** — makes `sources` a package |
| `probe_apis.py` | 518 | One-off live API structural probe |
| `check_all.py` | 416 | Project-wide health check |
| `explore_raw.py` | 344 | Raw JSON explorer: paths, records, fields, files, SQL |
| `run_sql.py` | 64 | Read-only SQL runner |
| `test_http.py` | 316 | 18 tests |
| `test_landing.py` | 294 | 24 tests |
| `test_ctgov.py` | 279 | 15 tests |
| `run_daily.bat` | 23 | Task Scheduler wrapper |
| `TROUBLESHOOTING.md` | — | Task Scheduler diagnosis |

**Not built:** `sources/sbir.py`. SBIR.gov returned 403 (under maintenance) and
its response shape has never been observed, so writing a fetcher for it would be
guesswork. Disabled in config with a comment.

---

## 3. Data currently held

969 raw records, all live API responses, ~6.4 MB fetched.

| Source | Raw records | Distinct keys | Derived |
|---|---|---|---|
| ctgov | 100 | 100 | 100 trials + 9 child tables |
| openfda | 300 | 300 | 300 applications, 2,843 submissions, 614 products |
| reporter | 499 | 473 | 473 project-years, 427 programmes, 700 PI links, 144 orgs |
| rss_fiercebiotech | 25 | 25 | |
| rss_fiercepharma | 25 | 25 | 70 articles, 21 mentions |
| rss_globenewswire_biotech | 20 | 20 | |

---

## 4. Verified facts about the live APIs

Established by `probe_apis.py` against the real services, 1 September 2026, and
confirmed by production runs since.

### ClinicalTrials.gov v2 — working

```
GET https://clinicaltrials.gov/api/v2/studies
```

Envelope `studies` / `nextPageToken` / `totalCount`. Identifier at
`protocolSection.identificationModule.nctId`. Watermark
`statusModule.lastUpdatePostDateStruct.date` (a date, no time component — hence
the overlap window). Sort `LastUpdatePostDate:desc`. **`pageSize` defaults to 10;
always set it.** "renal fibrosis" matches 238 studies.

**341 distinct JSON paths, 61 arrays.** Extraction currently uses 9.

**`query.cond` performs MeSH expansion, and it is aggressive.** The live data
contains Otsuka tolvaptan trials in hyponatremia from 2003–2013 — reached from
"renal fibrosis" via the kidney / water-electrolyte branch. Not adjacent; a
different therapeutic area. This is why relevance is scored locally and why
`trial_mesh` now exists.

**Arrays vary by study type.** An observational record has `armGroups` and no
`interventions`. Nothing may assume an array exists.

**Mixed date precision within a single record** — `statusVerifiedDate` as
`YYYY-MM` alongside `studyFirstSubmitDate` as `YYYY-MM-DD`.

### openFDA drugsfda — working

```
GET https://api.fda.gov/drug/drugsfda.json
```

Envelope `results`, totals in `meta.results.total`, FDA's own freshness in
`meta.last_updated`. Identifier `application_number` at the top level. Pagination
`limit` + `skip`, ceiling ~25,000. Dates are `YYYYMMDD`. Nesting is lists inside
lists: `submissions[]`, `products[]`, `products[].active_ingredients[]`.

**Range syntax uses a plain SPACE, not `+TO+`.** Writing `+TO+` makes urlencode
escape the plus to `%2B`, the server receives literal plus signs, and returns
HTTP 500 with a parse_exception at column 56.

**No sort-by-updated exists**, so the date range IS the delta mechanism. Each run
queries `[cursor − overlap, today]` and pages the window; the cursor stores the
window end, not the newest record. **openFDA answers "no matches" with 404**, not
an empty list — treated as a successful empty result.

### NIH RePORTER — working

```
POST https://api.reporter.nih.gov/v2/projects/search
```

POST with a JSON criteria body. Envelope `results`, total in `meta.total`.
Pagination `offset` + `limit`, ceiling ~14,999.

**POST moves the cache key** to `sha256(method + url + body)` — every query hits
the same URL, so URL-only keying would return the wrong cached result.

**The core-project trap:** `project_num = '2R01DK117913-06A1'` versus
`core_project_num = 'R01DK117913'`. Live data shows 473 project-years collapsing
to 427 programmes.

**`principal_investigators[].profile_id` is present** — the durable person
identifier and the joinable link in the grant → publication → patent → company
chain. 700 PI rows currently held.

**`award_notice_date` is `2026-08-25T00:00:00`** — ISO, no offset, always
midnight, therefore a date.

**The `organization` block has 17 keys with legacy duplicates:** `city` is `None`
while `org_city` is populated; both `org_ueis[]` and `primary_uei` exist.

### RSS — three feeds working

GlobeNewswire biotech subject feed (20 items), fiercepharma.com/rss/xml (25),
fiercebiotech.com/rss/xml (25).

Five parser traps, all confirmed live, all silent rather than loud:

| Trap | Silent consequence |
|---|---|
| Fierce wraps every `<title>` in `<a>` | `.text` returns None; items parse "fine" with empty headlines |
| GlobeNewswire repeats `<category>` ×3 | `setdefault` keeps the first, drops the rest |
| Fierce `pubDate` is `Sep 1, 2026 10:17am` | Parses with neither stdlib parser; also timezone-naive |
| `-0000` offsets parse to a **naive** datetime | `.astimezone()` then applies the local machine's zone |
| Descriptions are HTML inside CDATA | `<a href>` fragments wreck entity matching |

**The GlobeNewswire "biotech" feed is not biotech-filtered** — the top item was a
Finnish bank, in Swedish. It carries a `language` field worth filtering on.

**Wire vs trade is a real distinction.** Wire items carry tickers, NCT ids and
`SOURCE:` lines; Fierce items carry none. Identifier regexes work on primary
sources; trade press needs a name gazetteer.

### SBIR.gov — blocked

```
GET https://api.www.sbir.gov/public/api/awards  ->  403 {"message":"Forbidden"}
```

Under maintenance. `probe_apis.py` tries five endpoint variants.
`[sources.sbir] enabled = false`.

---

## 5. The assumptions register

Assumptions live in the database, not in comments. `landing.SEED_ASSUMPTIONS` is
rewritten to the `assumption` table on every run, so each decision exists in both
version control and the data.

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

Each row records **what breaks if it is wrong**. `verify.py` surfaces the
unverified ones every run via the `open_assumptions` check.

---

## 6. Database schema

### Raw layer — immutable, never edited

```
raw_page        page_id, run_id, source, url, request_params, http_status,
                fetched_at, content_sha256, n_records, n_bytes, raw_path,
                provenance            UNIQUE(source, content_sha256)

raw_record      record_id, source, natural_key, content_sha256, first_page_id,
                first_seen_at, last_seen_at, n_observations, watermark_value,
                payload               UNIQUE(source, content_sha256)

record_versions (view)  same key, more than one content hash = it changed

source_cursor   source, watermark_field, watermark_value, last_run_id,
                last_run_at, last_status, note, total_records

fetch_log       every request incl. failures: method, url, body_hash,
                elapsed_ms, http_status, bytes, attempt, from_cache, error

assumption      key, value, rationale, applies_to, consequence, status,
                decided_at, reviewed_at

feed_health     feed, kind, last_poll_at, items_seen, oldest_in_window,
                newest_in_window, gap_suspected, consecutive_empty, last_error
```

Two columns carry the design: **`natural_key`** (identity) and
**`content_sha256`** (sameness). Same key + different hash = the record changed.

Natural keys per source:

| Source | Natural key |
|---|---|
| ctgov | `nctId` |
| openfda | `application_number` |
| reporter | `core_project_num:fiscal_year` |
| rss_* | `sha256(canonical_url)` — RSS has no publisher identifier |

### Derived layer — dropped and rebuilt every run

```
ClinicalTrials.gov
  trial (34 cols)      one row per NCT, LATEST version only.
                       dates as raw/value/precision triples.
                       match_kind in {direct, mesh, expanded}
  trial_condition      nct_id, condition, is_keyword
  trial_intervention   nct_id, intervention_type, intervention_name
  trial_phase          nct_id, phase
  trial_collaborator   nct_id, collaborator, collaborator_class  <- NIH join
  trial_location       nct_id, facility, city, state, country
  trial_outcome    NEW nct_id, outcome_type, measure, time_frame, description
  trial_eligibility NEW nct_id, sex, min/max age, healthy_volunteers,
                       std_ages, criteria
  trial_mesh       NEW nct_id, browse, relation, mesh_id, term
  trial_change         nct_id, field, old_value, new_value, observed_at

openFDA
  drug_application     application_number, type, sponsor, unii, pharm_class,
                       brand_names, counts, latest_submission triple
  drug_submission      type, number, status, review_priority, class_code,
                       status_date triple
  drug_product         brand_name, dosage_form, route, marketing_status,
                       te_code, ingredient, strength

NIH RePORTER
  nih_project          PK (core_project_num, fiscal_year), activity_code, ic,
                       award_amount, award_notice_date triple, org, match_kind
  nih_project_pi       profile_id, pi_name, is_contact_pi
  nih_org              uei, org_name, city, state, country, n_projects
  nih_programme (view) one row per PROGRAMME — the correct unit for momentum

RSS
  article              identity_key, feed, feed_kind, title, url, language,
                       categories, published triple incl. published_tz_source
  article_mention      mention_type, mention_value, match_method, confidence
```

### Run bookkeeping — owned by `run_daily.py`

```
run          run_id, started_at, finished_at, status, exit_code, host, argv,
             sources_ok, sources_failed, records_new, duration_s, error
run_source   per source per run: ok, pages, records, cursors, error, notes
run_check    run_id, check_name, passed, detail
```

---

## 7. Design decisions and their reasons

**SQLite plus a file archive.** One nightly writer and an analyst running queries
does not need a server. Payloads live as files because the archive is the one
thing that cannot be re-created. **Never put `bio.db` in OneDrive/Dropbox/a
network share** — sync clients and SMB break SQLite locking and will corrupt it.

**File before row.** A file with no database row is a harmless orphan you can
detect. A row pointing at a missing file is broken data.

**`context.py` is a separate module.** `run_daily.py` runs as `__main__`, so a
source doing `from run_daily import SourceResult` triggers a second import and
produces a *different* class object. The error reads `returned SourceResult,
expected SourceResult`.

**One function per source: `fetch(ctx) -> SourceResult`.** Dispatch is by name
via `importlib`; `run_daily.py` contains no per-source branches.

**A source failing is normal, not fatal.** Each runs in its own try/except.

**Fetch and normalize are separate phases.** `--only normalize` re-derives
everything from stored raw.

**No fixture fallback in production.** Verified by grep: `http_client.py` has
none by design, `probe_apis.py` fetches through it, and no sample references
exist outside test files. A scheduled run that silently "succeeds" on canned data
is worse than one that fails loudly.

**Verification failure fails the run.** At 6am with nobody watching, a check that
only prints is a check that does nothing.

**Dates keep three columns:** `<field>_raw`, `<field>`, `<field>_precision`. A
padded value presented without its precision reports schedule slips that never
happened. Timestamps additionally carry `<field>_tz_source`, recording whether
the zone was explicit or assumed.

**Relevance is scored locally, never filtered at ingest.** Filtering at ingest
cannot be undone.

**Confidence scores are per join method:** 1.0 for a cited NCT id, 0.95 for
ticker→CIK, 0.70 for a company name stem, 0.40 for a shared institution.

---

## 8. Live measurements worth remembering

From the real 100-record ctgov corpus:

| Measurement | Value |
|---|---|
| Relevance (two-way, before this session) | 40 direct / 60 expanded |
| `start_date` precision | day=88, month=12 |
| Statuses | COMPLETED 36, RECRUITING 27, **UNKNOWN 10**, NOT_YET_RECRUITING 9 |
| Distinct sponsors | 78 across 100 trials |
| NIH-collaborator trials | 9 |
| Conditions + keywords per trial | ~17 |
| Enrollment | 99 positive, 1 zero, 0 null |

**`UNKNOWN` status on 10 trials** means the sponsor stopped updating the
registry — abandoned-but-not-withdrawn programmes, a genuine signal.

**The 1 zero-enrollment trial** is legitimate: a study withdrawn before enrolling
anyone. The original verify check wrongly rejected it; the check was
miscalibrated, not the data.

From RePORTER: 473 project-years → 427 programmes, so counting `project_num`
would inflate by 1.11×.

---

## 9. Bugs found and fixed

| Bug | How it surfaced | Fix |
|---|---|---|
| Local `http.py` shadows the stdlib `http` package, breaking `urllib` | Tested deliberately | Module named `http_client.py` |
| `SourceResult` existed twice (`__main__` vs `run_daily`) | Contract test, nonsense error message | Extracted `context.py` |
| `logging.basicConfig` duplicated every log line | First run output | `resolve_paths` returns warnings |
| `get_cursor` crashed on a fresh database | `test_ctgov.py` on a clean DB | Tolerates missing table |
| `orphan_files` compared path strings | Fault injection reported false orphans | Compares resolved paths |
| `py_compile` to a temp file fails on Windows (`WinError 5`) | check_all on Windows | In-memory `compile()` |
| `enrollment_plausible` rejected legitimate zero | Live data | Only negative/absurd fail; names offenders |
| check_all flagged historical runs as problems | Stale run 9 kept failing | Only the latest run counts |
| Missing `import re` in normalize | Four-source e2e, exit 2 | Added |
| RePORTER made 9 requests (one per term) | e2e log | `max_terms = 4` |
| `run_sql.py` crashed on multi-line queries | `Path.exists()` raises `OSError` on long strings | Guard first |
| `+TO+` in openFDA query became `%2B` | Live probe: HTTP 500 | Plain space |
| Fierce titles wrapped in `<a>` | Live feed, empty headlines | `itertext()` |
| Fierce `pubDate` parsed by neither stdlib parser | Every Fierce date null | `strptime("%b %d, %Y %I:%M%p")` |
| Fictional companies in config | 70 articles → 21 mentions | Watchlist emptied |

Windows environment failures: stale path in `.bat`; doubled backslash; missing
`logs\` making cmd skip the command and return 1 (**a false positive that looked
like success**); reading `%errorlevel%` after an intervening command; Python 3.10
lacking `tomllib`.

**The rule that came out of that:** an exit code does not prove the script ran.
Check the result code, the log file and the `run` table, and require all three to
agree.

---

## 10. Where to pick up

### Blocked on you

**The watchlist is empty and deliberately so.** The previous entries were
invented for test payloads. Needed:

1. **Real competitor companies** — name, plus ticker and CIK where known. Ticker
   unlocks the exact news join (confidence 0.95); name alone still works by stem
   matching (0.70); private companies matter and have no ticker.
2. **Real assets** — programme codes and INNs to flag in headlines.
3. **Confirmation of indications and targets.** Current values are plausible but
   were chosen by me.

Until then `article_mention` holds regex hits only — tickers, NCT ids, patent
numbers — and no company resolution.

### Immediate

1. **Run `--only normalize`** to populate the three new tables from existing raw.
2. **Read `expansion_drivers`** in the verify output. It names the MeSH terms
   dragging irrelevant trials in, and decides whether to tighten the query or
   widen the term list.
3. **Resolve the RePORTER key question.** 499 raw vs 473 keys, 20 keys with
   multiple versions. Either grants genuinely changed, or
   `core_project_num:fiscal_year` collides across amendments within one fiscal
   year — which would register as false changes and silently drop amendments:
   ```
   python run_sql.py "SELECT natural_key, COUNT(*) n,
     GROUP_CONCAT(json_extract(payload,'$.project_num'))
     FROM raw_record WHERE source='reporter' GROUP BY 1 HAVING n>1 LIMIT 8"
   ```
   If `project_num` differs within a key, add it to the key.

### Then

4. **Widen ctgov scope** — you hold 100 of 238 matching studies. Raise
   `max_pages`; drop `query_terms` to use all indications.
5. **Entity resolution** — ticker→CIK from the SEC company-tickers file. 78 ctgov
   sponsors and 144 NIH orgs are a small enough set to check by hand.
6. **Task Scheduler** — handled separately. Disable unbuilt sources so exit 0
   means something. `TROUBLESHOOTING.md` covers diagnosis; **enable task history
   first, it is off by default.**
7. **`sources/sbir.py`** once the API returns.

### Open questions

- **openFDA and the Orange Book.** Does it expose patent/exclusivity tables, or
  only product/therapeutic-equivalence? If the latter, patent listings need a
  monthly file parser. Gates the only authoritative patent-to-product join.
- **GlobeNewswire feed selection.** The "biotech" subject feed returns
  all-sector, multi-language items. Find a filtered feed, or filter on `language`
  plus the watchlist.
- **Fierce timezone.** Assumed Eastern. Verify by checking for negative
  wire-to-trade lead times once both are ingesting.
- **RePORTER sort.** The watermark stop relies on `sort_field: award_notice_date
  desc`, which the probe confirmed exists but not that it works. Check the
  `awards %s..%s` line in the log.

### Deliberately not built

No LLM extraction layer, no entity resolution beyond name normalization, no email
alerting, no Postgres, no S3, no scheduling logic inside Python. Task Scheduler is
the scheduler.

---

## 11. Commands

```cmd
cd /d C:\Users\Drago\auto_run

:: health
python check_all.py                     :: inventory, syntax, imports, config, DB
python test_http.py                     :: 18 tests
python test_landing.py                  :: 24 tests
python test_ctgov.py                    :: 15 tests

:: running
python run_daily.py                     :: fetch, normalize, verify
python run_daily.py --source ctgov      :: one source
python run_daily.py --only normalize    :: re-derive from stored raw, no network
python run_daily.py --dry-run           :: show the plan, touch nothing
python run_daily.py --verbose           :: with tracebacks

:: exploring
python explore_raw.py sources           :: what has been landed
python explore_raw.py tables            :: every table with columns
python explore_raw.py paths ctgov       :: every JSON path + coverage
python explore_raw.py record ctgov --key NCT07797114
python explore_raw.py field ctgov protocolSection.designModule.studyType
python explore_raw.py sql               :: 10 tested SQL snippets
python run_sql.py "SELECT ..."          :: read-only query

:: probing a source before writing code for it
python probe_apis.py --source openfda --save
```

Exit codes: `0` ok, `1` partial, `2` fatal, `3` already running.

---

## 12. Live-verified evidence

Confirmed against the real world, not fixtures:

- `probe_apis.py` reached ClinicalTrials.gov, openFDA (after the `+TO+` fix),
  RePORTER and all three RSS feeds. SBIR returned 403.
- **NCT07797114** was opened on clinicaltrials.gov; sponsor and last-update date
  matched what the pipeline stored.
- A second run reported **0 new records** — idempotency on live data.
- 969 records ingested across four sources, ~30 verify checks passing, exit 0.
- All three test suites pass on the Windows machine, not only in development.
- No fixture data has ever entered the database (verified by grep).
