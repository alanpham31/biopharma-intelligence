# biofetch — Complete File & Function Reference

Generated from the source on 23 October 2026. Every signature and description
below was extracted from the code itself, not recalled.

**34 Python modules · 12,216 lines · 7 markdown documents · 58 tests**

---

## Contents

| | |
|---|---|
| [1. Entry point & contract](#1-entry-point--contract) | `run_daily.py`, `context.py` |
| [2. Shared machinery](#2-shared-machinery) | `http_client.py`, `landing.py`, `dates.py` |
| [3. Sources](#3-sources) | six modules, one per API |
| [4. Transform](#4-transform) | `normalize.py`, `resolve.py`, `textunits.py` |
| [5. Checks](#5-checks) | `verify.py`, `quality.py` |
| [6. Access](#6-access) | `api.py` |
| [7. User interface](#7-user-interface) | `app.py`, `ui_common.py`, 4 pages |
| [8. Tools](#8-tools) | probe, explore, purge, migrate, resolve_ciks |
| [9. Tests](#9-tests) | three suites |
| [10. Config & docs](#10-config--docs) | |

---

## 1. Entry point & contract

### `run_daily.py` — 644 lines
The only thing Task Scheduler calls. Knows nothing about any API; dispatches to
`sources/<name>.py` by name via `importlib`, so adding a source is a file plus a
config line.

Phases: **fetch → normalize → resolve → quality → verify**.
Exit codes: `0` ok · `1` partial · `2` fatal · `3` already running.

| Function | Does |
|---|---|
| `main(argv)` | Phase orchestration; returns the exit code |
| `parse_args(argv)` | `--source`, `--only`, `--dry-run`, `--use-cache`, `--verbose` |
| `load_config(path)` | Parse `config.toml`; reject the placeholder email |
| `resolve_paths(cfg)` | Every path absolute from the script directory. Returns warnings rather than logging them, because logging isn't configured yet |
| `setup_logging(logs_dir, verbose)` | Rotating file log plus stdout — Task Scheduler discards stdout, so the file is the record |
| `open_db(db_path)` | Connection plus the run-bookkeeping DDL |
| `start_run(cx, argv)` / `finish_run(...)` | Write the `run` row at both ends |
| `record_source(cx, run_id, r)` | One `run_source` row per source per run |
| `enabled_sources(cfg, only)` | Ordered list; a source absent from `SOURCE_ORDER` still runs, last |
| `run_fetch(ctx, names)` | Each source in isolation — a source raising is recorded, and the run continues |
| `run_normalize(ctx)` | Rebuild derived tables from raw. Safe to re-run; touches no raw data |
| `run_resolve(ctx)` | Entity resolution. A separate phase because it is **stateful** |
| `run_quality(ctx)` | Column expectations and structural checks → `data_issue` |
| `run_verify(ctx, cx)` | Run checks and store each. Unattended, a failed check must fail the run |
| `class RunLock` | Exclusive-create lock holding a PID; reclaims locks older than 2× the budget |
| `utcnow()` | — |

### `context.py` — 116 lines
The contract between the runner and every source. **Exists as its own module for
a specific reason:** `run_daily.py` runs as `__main__`, so a source doing
`from run_daily import SourceResult` triggers a second import and produces a
*different class object*. The error reads `returned SourceResult, expected
SourceResult`.

| Member | Does |
|---|---|
| `class SourceResult` | What every `fetch()` returns: ok, pages, records seen/new, cursors, error |
| `class RunContext` | Everything a source needs, **passed in** rather than imported — which is what makes sources testable in isolation |
| `.source_config(name)` · `.scope` · `.fetch_opts` | Config accessors so sources don't dig through dicts |
| `.contact_email` · `.user_agent` | The User-Agent every request carries |
| `.seconds_left()` · `.out_of_time()` | The wall-clock budget |
| `.connect()` | A **fresh** connection per source, so one crashing mid-transaction can't poison another |
| `.raw_path(source, hash, ext)` | Date-partitioned archive path |

---

## 2. Shared machinery

### `http_client.py` — 449 lines
The one HTTP client. Standard library only. Named `http_client.py`, **not**
`http.py` — a local `http.py` shadows the stdlib package and breaks `urllib`.

| Member | Does |
|---|---|
| `class Session` | One per source per run. Holds config, cache location, DB handle |
| `.get(url, params, headers)` · `.post_json(url, body, headers)` | The two verbs any source needs |
| `._request(...)` | Retry loop, cache, logging |
| `._cache_key(method, url, body)` | `sha256(method + url + body)` — RePORTER sends every query to the same URL, so URL-only keying would return the wrong cached result |
| `._log_request(...)` | Every attempt to `fetch_log`, failures included |
| `class _HostLimiter` · `.wait(host, rps, deadline_left)` | Minimum interval per **host**, so two sources sharing a host share a budget |
| `class Response` · `.json()` | Parses, and names the error when a 200 returns HTML |
| `.provenance` | live \| cache |
| `class HttpFailure` | Non-retryable, or retries exhausted. Carries the response body |
| `class DeadlineExceeded` | Run budget gone. Not a source's fault; stop cleanly |
| `_decode(raw, headers)` | gzip plus declared charset — RSS is not reliably UTF-8 |
| `_retry_after(headers)` | `Retry-After` as seconds **or** HTTP-date |

Retries only what can succeed later (429, 5xx, timeouts). A 400/404 raises
immediately *with the body*, because these APIs put the reason in it.
**No fixture fallback** — a scheduled run that silently succeeds on canned data
is worse than one that fails loudly.

### `landing.py` — 632 lines
Where fetched data comes to rest. The only module that writes the raw layer.
**File before row:** a file with no row is a detectable orphan; a row pointing
at a missing file is broken data.

| Function | Does |
|---|---|
| `ensure_schema(ctx)` | Raw tables plus the assumptions register. Idempotent |
| `land_page(ctx, source, url, body, records, key_fn, ...)` | **The core.** Archive the response, then split and store records |
| `strip_paths(obj, paths)` | Remove volatile fields **before hashing** — `versionHolder` ticks daily and made 102 trials re-hash every run; `_score` is per-query |
| `get_cursor` / `set_cursor` | Watermark read/write. `MAX()` so it never rewinds |
| `rotate_terms(ctx, source, terms, batch_size)` | Next batch of query terms, **cycling**. Truncation meant terms past the cap were never searched — RePORTER had 36, searched 4 |
| `search_terms(ctx, source)` | The terms a source should SEARCH, and which are broad. Keeps searched vocabulary separate from matched stems |
| `to_relative(path)` | Archive path as stored: relative, forward slashes |
| `archive_file(ctx, stored)` | Resolve to a real file, accepting legacy absolute paths from either OS |
| `orphan_files(ctx)` | Files with no row. Compares **resolved** paths |
| `record_assumption(cx, a)` | One row per decision, with its consequence |
| `class LandResult` | Counts plus the archive path |

Two columns do the work: **`natural_key`** (which record) and
**`content_sha256`** (whether it changed).

### `dates.py` — 216 lines
Parse dates without discarding what the source said. Every date becomes three
columns: `<field>_raw`, `<field>`, `<field>_precision`.

| Function | Does |
|---|---|
| `parse_partial(raw)` | `2027` / `2026-08` / `2026-08-31` / `20240712` → value **and precision** |
| `parse_timestamp(raw, assume_naive_tz)` | RFC 822, ISO 8601, and Fierce's `Sep 1, 2026 10:17am`. Records how the zone was determined |
| `partial_columns(field, raw)` · `timestamp_columns(...)` | Emit the convention consistently |
| `_eastern()` | zoneinfo, falling back to fixed −04:00 with a loud warning |
| `class PartialDate` | "A date whose precision is part of the data, not an implementation detail" |
| `class Timestamp` | raw, utc, precision, **tz_source** |

Why precision is a column: padding `2027` to `2027-01-01` invents eleven months
and later reads as a schedule slip that never happened. Why `tz_source` is a
column: `parsedate_to_datetime` returns a **naive** datetime for `-0000`, and
`.astimezone()` then applies the local machine's zone — so the same feed would
parse differently on a laptop and a server.

---

## 3. Sources

Every source exposes exactly `fetch(ctx) -> SourceResult`.

| Source | Topic via | Delta via | Natural key |
|---|---|---|---|
| ctgov | `query.cond` | watermark on `lastUpdatePostDate` | `nctId` |
| reporter | `advanced_text_search` | watermark on `award_notice_date` | `core_project_num:fiscal_year` |
| edgar | full-text search of filings | watermark on `file_date` | `hit_id\|term` |
| openfda | molecule names only | date-range window | `application_number` |
| rss | **none possible** | **none possible** | `sha256(canonical_url)` |
| edgar_submissions | per-CIK only | watermark on `filingDate` | accession number |

### `sources/ctgov.py` — 268 lines
`nct_id` · `last_update` · `_dig(obj, path)` (None-safe; every path here is
optional somewhere) · `fetch(ctx)` · `_fetch_term(...)` pages newest-first and
stops at the cutoff · `_cutoff(...)` is deliberately *earlier* than the cursor,
because the watermark has no time component.

`pageSize` defaults to 10 — always sent. `HASH_EXCLUDE` drops `versionHolder`.

### `sources/reporter.py` — 266 lines
`record_key(rec)` is `core_project_num:fiscal_year` — **not** `project_num`,
which encodes year and amendment, so keying on it turns every renewal into a new
grant. `award_date(rec)` takes the date part of a naive ISO timestamp.
`_default_years()` knows the US fiscal year starts 1 October.

### `sources/edgar.py` — 410 lines
**Discovery.** Searches filing *contents* and returns companies as output.

`hit_key(rec)` is `(filing, term)` — the evidence is the **pair**, because a
10-K can mention two of your terms and keying on the filing alone made the
second look like a change. `flatten_hit(hit, term)` extracts CIK, display name,
form, date and **SIC**. `_cursor_field(ctx)` is a migration guard: the name
`edgar` previously belonged to the submissions fetcher with a different
watermark. `forms = []` because sending the filter *reduced* hits 27 → 2.

### `sources/edgar_submissions.py` — 307 lines
**Monitoring**, disabled. `explode_filings(doc, cik10, company)` zips EDGAR's
**parallel columnar arrays** into one dict per filing — mis-alignment silently
attributes the wrong form to the wrong date. `pad_cik(cik)` zero-pads to 10
digits, without which the API 404s.

### `sources/openfda.py` — 258 lines
`_topic_clause(ctx, cfg)` builds the query from `scope.molecules`, because
**drugsfda has no indication field** — a date-only query pulled 324
applications of which 320 were off-topic. `fetch` refuses to run with no topic
terms. `max_submission_date(rec)` is the watermark. Range syntax uses a plain
space: `+TO+` becomes `%2B` and returns HTTP 500.

### `sources/rss.py` — 316 lines
The odd one out: no query, no archive, no cursor. `feed_health` does gap
detection instead.

`local(tag)` strips namespaces (RSS 2.0, RDF, Atom alike) · `text_of(el)` uses
`itertext()` because Fierce wrapped titles in `<a>` and `.text` returned None ·
`strip_html` · `canonical_url(u)` drops tracking params · `parse_feed(...)` ·
`identity(rec)` derives a key by hash · `_record_health(...)` decides whether
items aged out unseen.

---

## 4. Transform

### `normalize.py` — 2,016 lines
Raw JSON → 30+ typed tables and 14 views. **Dropped and rebuilt every run**, so
a wrong extraction path costs `--only normalize`, never a refetch.

| Function | Does |
|---|---|
| `rebuild(ctx)` | Dispatches to each `_rebuild_*`, then views, entity and text units |
| `_rebuild_ctgov` / `_openfda` / `_reporter` / `_rss` / `_edgar` / `_edgar_fts` | One per source |
| `_rebuild_entity(ctx)` | Populate `entity` from every parent table that exists |
| `_latest_per_key(cx, source)` | Latest version per natural key — without it every derived table holds duplicate keys |
| `_build_changes(cx, terms, axes)` | Diff successive versions on the watched fields. **The event stream** |
| `_build_views(ctx)` | The query surface; `v_all` assembled from tables that exist |
| `score_topic(text, kidney, fibrosis, molecules, mode)` | **Two-axis relevance, with the rule matched to what the source can carry** |
| `score_relevance(rec, terms)` | Three-way: direct / mesh / expanded |
| `trial_text(rec)` · `mesh_terms(rec)` | Everything worth matching, including registry MeSH labels |
| `extract_trial` / `extract_children` | One record → one row plus its children |
| `norm_org(name)` · `parse_display_name(display)` | Entity normalization helpers |
| `_dig` · `_arr` | `_arr` **always** returns a list — array presence varies by study type |
| `_insert(cx, table, rows)` · `_table_exists` · `_has_col` | — |

**`score_topic` modes**, and why they exist: the original rule
(`kidney AND (fibrosis OR molecule)`) is right for a source that describes
diseases and impossible for one that names only substances. A drugsfda record
has no disease vocabulary at all, so it scored **0 core out of 325**.

```
disease     kidney AND (fibrosis OR molecule)    ctgov, reporter
substance   molecule OR (kidney AND fibrosis)    openFDA, news
query       always core                          EDGAR FTS
```

### `resolve.py` — 830 lines
Gives every organization, person and asset one stable id. **Stateful** — ids and
review decisions survive the nightly rebuild.

| Function | Does |
|---|---|
| `rebuild(ctx)` | The resolve phase |
| `collect_mentions(ctx)` | Harvest every organization string, **verbatim** |
| `resolve_orgs(ctx)` | Assign `org_id`, tier by tier |
| `merge_orgs_by_key(cx, keyfn, method, tier, run_id, stats)` | Merge **orgs** whose key collides. Fixes a real bug: tier 1 claimed every mention, so tier 2 only ever saw leftovers and never fired |
| `_identifiers_conflict(cx, a, b)` | Two orgs with **different** UEIs are different organizations, whatever the names say |
| `_merge_org(...)` | Move everything and log it reversibly |
| `queue_reviews(ctx, limit)` | Tier 2.5/3/4 candidates. **Never merged automatically** |
| `apply_reviews(ctx)` | Apply human `same` decisions — the only path to a tier-3 merge |
| `resolve_people(ctx)` | `profile_id` is on every PI row, so this is adoption, not inference |
| `link_entities(ctx)` | Exact cross-source links from declared grant and EU registry ids |
| `norm_light(name)` | Case and punctuation only |
| `norm_legal(name)` | Also legal suffixes — **never** `University`, `Institute`, `Hospital` |
| `block_key(name)` | Cheap bucket. Blocking is efficiency, never a decision |
| `guess_type(name)` | company \| academic \| government |

**Why tiers, not a score:** aggressive normalization doesn't just fail to match,
it *merges things that are not the same*. Stripping "university" gives
`"University of Washington"` → `"of washington"` and `"Washington University"`
→ `"of washington"`.

```
tier 0   same external identifier      1.00  auto
tier 1   identical, case/punct only    0.95  auto
tier 2   identical, legal suffix only  0.85  auto
tier 2.5 one name contains the other   0.80  REVIEW
tier 3   token overlap + corroboration 0.60  REVIEW
tier 4   token overlap alone           0.40  REVIEW
```

### `textunits.py` — 332 lines
Deduplicate the text an NLP layer reads, and govern where it may be sent.

| Function | Does |
|---|---|
| `harvest(ctx)` | Collect every text field into deduplicated units |
| `pending(ctx, processed_by, ...)` | Units this model version has not seen |
| `mark_processed(ctx, sha, by, status, n_claims, detail)` | Record that a model saw a unit — `status='empty'` matters as much as `'ok'` |
| `classify(kind, field)` | Default classification by provenance. The single place to change when internal documents arrive |
| `may_send_to_hosted(classification)` | **Fails closed.** Unknown or missing is refused |
| `guard(units)` | Refuse the **whole batch** if any unit is unsendable — silently dropping items would make a prompt missing context look like one that found nothing |
| `savings(ctx)` | What deduplication saved, per field |
| `class ClassificationError` | Raised instead of sending text that must not leave |

Measured: 3,527 rows → 3,098 strings. 16% token saving; 27% on outcome
descriptions. Hashing is over **raw bytes** — normalizing gained 3 strings out
of 591 and would break the character offsets a claim needs.

---

## 5. Checks

### `verify.py` — 396 lines
~38 checks after every ingest. **A failed check fails the run** — at 6am with
nobody watching, a check that only prints does nothing.

| Check | Catches |
|---|---|
| `_c_extraction_complete` | **The one that matters.** Fewer derived rows than raw keys = records failed to parse, invisible everywhere else |
| `_c_archive_intact` | A `raw_page` row pointing at a missing file — the unrecoverable loss |
| `_c_keys_populated` | NULL natural keys → dedup silently broken |
| `_c_no_orphans` | Child rows with no parent |
| `_c_duplicate_keys` | The latest-version filter not working |
| `_c_dates_ordered` | Completion before start, **day-precision only** — comparing a padded `2027` would false-positive on a third of records |
| `_c_enrollment_plausible` | Negative or absurd only. **Zero is legitimate** for a withdrawn study, and the original check wrongly failed on it |
| `_c_feed_health` | RSS gaps and consecutive empty polls |
| `_c_topic_focus` · `_c_relevance_mix` | Measurement: how much of what landed is on-topic |
| `_c_views_present` | The views are the query surface; if they vanish, everything downstream reads nothing |
| `_c_open_assumptions` | Surfaces unverified assumptions every run so they can't be forgotten |
| `_c_orphan_files` | Files with no row — expected residue, not an error |
| `_c_cursor_advanced` · `_c_change_events` · `_c_date_precision` · `_c_raw_present` | — |

### `quality.py` — 294 lines
Null handling as **declarations** rather than guesses. A null rate alone tells
you nothing: `trial.why_stopped` is 91.6% null and correct;
`nih_project.org_uei` is 1.2% null and worth investigating.

| Member | Does |
|---|---|
| `class Expect` | What we expect of one column, and why |
| `run_checks(ctx)` | Evaluate every expectation plus structural checks |
| `summary(ctx, run_id)` | Fatal and warn rows for a run; used by verify |
| `ensure_schema(ctx)` · `_record(...)` | The `data_issue` table |

Kinds: `REQUIRED` · `CONDITIONAL` (required only when another column has a
given value) · `OPTIONAL` (rate tracked, flagged only above a threshold) ·
`MEASURED`. Severity: `fatal` fails the run · `warn` records · `info` trends.

Issues are **rows, not log lines**, because "has this got worse since last
week?" is a SQL question.

---

## 6. Access

### `api.py` — 721 lines
The internal API. A **Python module, not an HTTP service** — the first consumer
is the NLP layer, which runs in this process space.

Three rules: **views only** (base tables are dropped nightly) · **read-only by
default** (`mode=ro`) · **deterministic ordering always** (a unique tiebreaker,
because dates tie constantly here).

**Health & orientation:** `health()` · `counts()`

**Core reads:** `timeline(topic, since, source, org_id, limit, offset)` ·
`trials(...)` · `trial(nct_id)` (children attached) · `grants(...)` (one row per
**programme**) · `drugs(...)` (defaults `topic=None`, because openFDA records
carry no disease vocabulary) · `news(...)`

**Entities:** `orgs(...)` · `org(org_id)` · `people(min_orgs=2)` — the spinout
signal · `links(link_type)` — exact cross-source links

**Provenance:** `provenance(source, natural_key)` → raw payload, request
params, archive file · `versions(...)` · `changes(field, since)`

**Entity & claims:** `entities(kind, topic, with_claims, ...)` ·
`entity(uri)` · `parse_uri(uri)` · `resolve_fragment(uri)` ·
`claims(...)` · `add_claim(subject_uri, predicate, ..., extracted_by)`

**Text:** `pending_text(model, ...)` · `mark_text_processed(...)` ·
`text_savings()` · `text_unit(sha)`

**Writes — the only ones:** `decide_review(review_id, decision)` ·
`add_claim(...)` · `mark_text_processed(...)`

Internal: `_connect(write)` · `_query(sql, params, view)` · `_page(...)` ·
`_topic_clause(...)` · `_ctx()` · `class ApiError`

---

## 7. User interface

Streamlit, in a **separate process** from the pipeline. Everything goes through
`api.py`, never raw SQL — otherwise two implementations of "core trial" drift
apart.

### `ui_common.py` — 220 lines
Eleven `@st.cache_data` loaders, each paired with `clear_caches()`. Streamlit
re-runs the whole script per click, so reads must be cached — but a cached queue
plus a mutating button is how a UI shows a decision that didn't take.

`guard` is the error boundary: for ~20 seconds each morning normalize drops the
derived tables, and this renders the fix instead of a stack trace.
`sidebar_status()` puts pipeline state on every page.
`date_with_precision(value, precision)` never shows a padded date as exact.

### Pages
| File | Does |
|---|---|
| `app.py` (76) | **Today.** `v_all` filtered to core, grouped by source. Landing page is a timeline, not a dashboard of totals |
| `pages/1_Review_queue.py` (115) | **The page that justifies the app.** Side-by-side pairs, evidence always visible, tier order not confidence order. Deciding records; `--only resolve` applies |
| `pages/2_Candidates.py` (60) | EDGAR discovery, SIC-filtered. Prints a config block rather than writing one |
| `pages/3_Organizations.py` (84) | What entity resolution bought. Defaults to cross-source only |
| `pages/4_Pipeline_health.py` (86) | Cursors, failed checks, change events, text-layer savings |

---

## 8. Tools

### `probe_apis.py` — 583 lines
**The most important tool here.** One small request per source, then report the
real structure: envelope keys, identifier paths, pagination, date shapes,
arrays. Every field path was confirmed by this before a fetcher was written —
and the two times that step was skipped (RSS parsing, EDGAR `forms`) cost the
most.

`probe_ctgov` · `probe_openfda` · `probe_reporter` · `probe_sbir` ·
`probe_rss` · `probe_edgar` (the least verified endpoint) · `tree(...)` ·
`envelope_report(data)` · `find_arrays` · `find_dates` · `date_shape`

### `explore_raw.py` — 451 lines
Explore the raw JSON. `cmd_sources` · `cmd_paths` (the key census: what fields
exist and how often) · `cmd_record` · `cmd_field` (enum, free text or mostly
empty?) · `cmd_cat` (pretty-print a minified archive) · `cmd_views` ·
`cmd_tables` · `cmd_sql` · `walk(obj)` · `archive_path(stored)`

### `check_all.py` — 419 lines
Project health: inventory, syntax, imports, config, contracts, DB state, run
history. Exits 1 on problems. Only the **latest** run counts — a run that failed
and was fixed is history.

### `purge_source.py` — 172 lines
Remove raw data collected out of scope. The deliberate exception to archive
immutability, because immutability protects data that *should* have been
collected. Dry run by default; backs up first; records an `assumption` row.

### `migrate_paths.py` — 160 lines
Convert `raw_page.raw_path` from absolute to relative. Matches the **tail**
(`YYYY/MM/DD/source/file`) rather than stripping a prefix, so it works whichever
machine wrote the row. Idempotent.

### `resolve_ciks.py` — 325 lines
Exact company → CIK lookup against SEC's ticker file. **Stem matching removed**
after it mapped eleven universities onto "UNIVERSITY BANCORP INC".
`near_candidates(...)` still shows same-first-word entries for human
recognition, labelled *not a match* and never emitted as config.

### `run_sql.py` — 86 lines
Read-only SQL runner. `split_statements(text)` uses
`sqlite3.complete_statement` — splitting on every semicolon broke on any
semicolon inside a comment.

---

## 9. Tests

58 tests, all offline against local HTTP servers.

| Suite | Tests | Covers |
|---|---|---|
| `test_http.py` (316) | 18 | Retries, 429 with both `Retry-After` forms, 404 immediate, 200-but-HTML, gzip, ISO-8859-1, rate limiting, deadline, cache incl. POST body keying, network failure as real failure, fetch_log |
| `test_landing.py` (313) | 25 | Partial dates, Fierce format, the `-0000` naive trap, assumptions register, idempotency, content dedupe, change detection, derived keys, cursor never rewinds, **legacy absolute paths resolving to the same file**, orphan detection |
| `test_ctgov.py` (279) | 15 | Pagination, watermark stop, idempotency, change detection, multi-term, failure isolation, dry run, deadline, study-type variation |

---

## 10. Config & docs

### `config.toml` — 391 lines
Everything tunable. `[general]` · `[paths]` · `[cache]` · `[scope]` ·
`[fetch]` · `[sources.*]` · `[resolve]`.

**Searched vs matched** is the key distinction: `indications` +
`query_extra` + `broad_terms` go to the APIs; `kidney_terms`,
`fibrosis_terms`, `targets` and `molecules` are local scoring stems. `nephro`
never appears as a whole word, so sending it to a phrase-search API returns
nothing.

### Documents
| File | Covers |
|---|---|
| `README.md` | What the project collects and how to run it |
| `CODEMAP.md` | Architecture and why each module exists |
| `REFERENCE.md` | This file — every function |
| `CHECKPOINT.md` | Project state and open questions |
| `CLEANING_FRAMEWORK.md` | Entity resolution design, measured |
| `HANDOFF_SQL_TEACHING.md` | For an agent teaching SQL against this database |
| `TROUBLESHOOTING.md` | Task Scheduler diagnosis |
| `queries.sql` | 75 tested exploratory queries |

---

## Appendix — ten things that cost real time to find

1. A local `http.py` breaks `urllib`. Hence `http_client.py`.
2. `SourceResult` exists twice if a source imports from `run_daily`. Hence `context.py`.
3. `versionHolder` ticks daily → 6× storage inflation. Hence `strip_paths`.
4. `_score` is per-query → false changes. Same fix.
5. Truncating a term list means the tail is **never** searched. Hence `rotate_terms`.
6. EDGAR's `forms` parameter *reduced* hits 27 → 2. Hence `forms=[]` plus local filtering.
7. `pageSize` defaults to 10 on ClinicalTrials.gov.
8. `+TO+` in an openFDA query becomes `%2B` → HTTP 500.
9. `parsedate_to_datetime` returns naive for `-0000`.
10. An exit code does not prove the script ran — check the code, the log **and** the `run` table, and require all three to agree.
