# biofetch — Checkpoint 3 (final)

**Date:** 30 October 2026
**State:** Complete pipeline. Five sources, entity resolution, text layer, API,
UI, NLP layers, digest email. 52 files, 18,133 lines, 58 tests passing.

Supersedes `CHECKPOINT_01_sept.md` and `CHECKPOINT_08_oct.md`, both kept
because they hold the reasoning behind decisions that are now just facts.

Written so work resumes from here with nothing else. Read §1, §2 and §3 and you
know where you are.

---

## 1. Do these first

Ordered by consequence. The first four are blocking.

| # | Action | Why |
|---|---|---|
| **1** | **Remove `fiercepharma`, `fiercebiotech`, `biospace` from `config.toml`** | Fierce 403s with *and* without a browser User-Agent — the block is IP or TLS-level and no header fixes it. BioSpace 404s. They fail every run and keep `status=partial` |
| **2** | **Diagnose GlobeNewswire**: `python probe_feeds.py --no-ua --name globe` | It 403'd too, and it previously worked. If it succeeds without the UA, the override broke it. It is the only wire feed — the only one carrying tickers and NCT ids |
| **3** | **Fix the interpreter.** Streamlit ran on a conda Python 3.9 | Activate `.venv` (3.13), then `pip install -r requirements-ui.txt` there. Confirm `python run_daily.py` is not picking up the same env |
| **4** | **`mkdir pages`** and move the five page files in | Streamlit only builds sidebar nav from a folder named exactly `pages` |
| 5 | `python migrate_paths.py --yes` | `raw_page.raw_path` holds three spellings of one directory — `C:\…`, `/mnt/c/…` and relative. `archive_intact` stays red until fixed, hiding a genuine missing file |
| 6 | Work the review queue (`streamlit run app.py` → Review queue) | 248 pairs. Tier 2.5 first; those are the parent/subsidiary calls |
| 7 | Refetch openFDA | All 329 applications are pre-scoping firehose — Hikma, Apotex, Sandoz. Correctly scored off-topic, so the source has no useful data yet |
| 8 | RePORTER cursor stuck at 2026-09-18 | A month behind the other three |

---

## 2. Decisions only you can make

**Confirm the molecule list.** I proposed 14 — finerenone, sparsentan,
atrasentan, pirfenidone, pamrevlumab, iptacopan and others. They are real
molecules in kidney and fibrotic disease, but *I* selected them. openFDA's
entire recall depends on this list, and news scoring leans on it heavily.

**Build the eval set.** 30–50 hand-labelled records before trusting any NLP
output. The 15 terminated trials with `why_stopped` text are a bounded,
checkable starting set. This is the difference between "the prompt seems
better" and "precision went 0.72 to 0.84".

**Raw payload scope.** 27M characters of ClinicalTrials.gov JSON versus 2.7M
extracted. Are detailed descriptions and arm narratives in scope for NLP? If
yes, `textunits.harvest` must read from `raw_record`, not only derived tables.

**Trade press replacement.** With Fierce gone, Endpoints and STAT Pharma are
the working trade sources (24 and 20 items, both healthy). Worth confirming
they cover what Fierce did.

**Set the environment variables** if you want the optional layers:
`ANTHROPIC_API_KEY` for triage, summaries and the Ask page;
`BIOFETCH_SMTP_PASSWORD` (a Gmail App Password) to send the digest.

---

## 3. What exists

### The pipeline

```
fetch → normalize → resolve → quality → verify
```

Five sources live. 45 tables, 16 views. Entity layer with 4,628 addressable
URIs. Text layer deduplicating 3,527 strings into 3,098 units, 16% token
saving. A claim table outside the rebuild cycle. An API of 24 functions. A
five-page Streamlit UI. Two NLP layers and a digest emailer.

### Feed status, measured 2026-10-27

| Feed | Status |
|---|---|
| endpoints | **healthy** — 24 items |
| statnews_pharma | **healthy** — 20 items |
| googlenews (templated) | **healthy** — 9 for "renal fibrosis" |
| biorxiv | 200, but **all 30 dates unparseable** — sends bare `2026-10-27`, which `dates.parse_timestamp` does not handle |
| globenewswire | **403** — was working; check the UA override |
| fiercepharma / fiercebiotech | **403 with and without a browser UA** — remove |
| biospace | **404** — wrong URL |

### Verified facts about the live APIs

**ClinicalTrials.gov v2.** Envelope `studies`/`nextPageToken`/`totalCount`.
`pageSize` **defaults to 10** — always send it. `query.cond` performs
aggressive MeSH expansion: "renal fibrosis" returned Otsuka tolvaptan trials in
hyponatremia. 341 JSON paths, 61 arrays; extraction uses 13.

**NIH RePORTER.** POST with a JSON criteria body, which is why the cache keys
on `sha256(method + url + body)`. `core_project_num` vs `project_num` —
counting the latter turns every renewal into a new grant (1.11× inflation
measured). `profile_id` present on every PI row.

**SEC EDGAR full-text search.** `efts.sec.gov` — verified live. `root_formS` is
a **list**, not `root_form`. Sending the `forms` filter *reduced* hits 27 → 2,
so it is sent empty and filtered locally. SIC code separates drug companies
from device filers.

**openFDA.** No indication field at all. Range syntax uses a plain space;
`+TO+` becomes `%2B` and returns HTTP 500. Answers "no matches" with **404**.

**RSS.** Five parser traps, all silent: `<a>`-wrapped titles, repeated
`<category>`, Fierce's `Sep 1, 2026 10:17am`, `-0000` parsing naive, HTML in
CDATA.

### Assumptions still unverified

```sql
SELECT key, value, consequence FROM assumption WHERE status = 'assumed';
```

`fierce.naive_timestamp_timezone = America/New_York` and
`reporter.award_notice_date_tz = UTC`. Both surfaced by `verify` every run.
The Fierce one is now moot unless those feeds return.

---

## 4. Decisions worth not re-litigating

**Surrogate keys for organizations, derived URIs for records.** Only two of
five sources give an organization identifier (UEI, CIK) and they are
incompatible namespaces — so `org_id` is ours. Records already have stable
external keys, so `entity.uri` is *derived* (`trial:NCT06664814`), readable,
and survives rebuilds.

**Fragments address child rows by content.** `trial:NCT1#mesh:D005355`. Child
tables have only `rowid`, and normalize recreates them nightly, so row 4,127 is
a different fact tomorrow. Verified: claims survived a full rebuild.

**Tiers, not a similarity score.** Tiers 0–2 merge automatically; 2.5, 3 and 4
queue for a human and never merge, whatever the number says. A single score
invites a threshold, and a threshold produced eleven universities mapped onto
"UNIVERSITY BANCORP INC".

**Searched vocabulary ≠ matched vocabulary.** `nephro` never appears as a whole
word, so sending it to a phrase-search API returns nothing. Stems are for
local scoring; phrases go to APIs.

**`org_id` is a join, not a stored column.** Derived tables are rebuilt
nightly; `org_id` is stateful. A stored column would vanish on any
`--only normalize`. If the join ever becomes slow, materialize it at the end of
the resolve phase.

**NLP at two points only.** Triage on titles at ingest; summary before
delivery. Nothing between — NCT ids, tickers and patent numbers are already
regex and already exact.

---

## 5. Bugs found and fixed

Worth keeping because several cost real time.

| Bug | How it surfaced | Fix |
|---|---|---|
| Local `http.py` shadows the stdlib package, breaking `urllib` | Tested deliberately | Named `http_client.py` |
| `SourceResult` existed twice (`__main__` vs `run_daily`) | Nonsense error message | Extracted `context.py` |
| `versionHolder` ticks daily → 6× storage inflation | 600 versions of 102 records | `strip_paths` excludes it from the hash |
| EDGAR `_score` is per-query → false changes | A filing found by two terms looked edited | Same fix |
| Truncating terms meant the tail was **never** searched | RePORTER: 36 configured, 4 searched | `rotate_terms` |
| Tier 2 never fired — tier 1 claimed every mention | Aurobindo appeared as 3 orgs with identical keys | Org-level merge pass |
| EDGAR `forms` filter *reduced* hits 27 → 2 | A/B against the live endpoint | `forms=[]`, filter locally |
| `score_topic` scored 0 core of 325 drugs | openFDA has no disease vocabulary | Per-source modes |
| `raw_path` stored absolute → 244 "missing", 290 "orphans" | Windows and WSL rows in one table | Store relative; `migrate_paths.py` |
| `tomllib` unguarded in six modules | Streamlit on conda 3.9 | Guarded, with an actionable message |
| `api.news()` sorted by a column the view lacked | Chat page tool test | Exposed `identity_key` |
| `check_all` referenced an undefined `ctx` | Import test | Resolve against the known raw dir |
| `rotate_terms` offset silently lost on a fresh database | Four-run rotation test | `ensure_schema` before rotation |
| Fictional companies in config | 70 articles → 21 mentions | Watchlist emptied; discovery inverted |

**The rule that came out of the Windows work:** an exit code does not prove the
script ran. Check the code, the log **and** the `run` table, and require all
three to agree.

---

## 6. Measurements worth remembering

| | |
|---|---|
| Relevance, trials | 227 core of 227 after narrowing (was 40 direct / 60 expanded) |
| Relevance, news | 411 off-topic of 420 — the cost of a source you cannot query |
| Grant inflation | 473 project-years → 427 programmes (1.11×) |
| Text deduplication | 3,527 rows → 3,098 units; 16% tokens saved, 27% on outcome descriptions |
| Organizations | 2,259 after the facility merge; 32 cross-source |
| People | 716 from `profile_id`, 100% coverage; 40 span multiple institutions |
| Date precision | 171 day, 56 month — 25% would show false schedule positions without the precision column |
| Entity URIs | 4,628 across seven kinds |
| Keyword scoring failure | `EGFR` (oncology) matches the `eGFR` stem (kidney function) — a lung cancer story ranked equal to the two most relevant items |

---

## 7. Commands

```cmd
:: health
python check_all.py                 python tree.py --check
python test_http.py                 python test_landing.py
python test_ctgov.py

:: running
python run_daily.py                 python run_daily.py --dry-run
python run_daily.py --source ctgov  python run_daily.py --only normalize
python run_daily.py --only resolve  python run_daily.py --only verify

:: probing (before writing any fetcher)
python probe_apis.py --source edgar --save
python probe_feeds.py               python probe_feeds.py --no-ua

:: exploring
python run_sql.py queries.sql       python explore_raw.py paths ctgov
python explore_raw.py views         python explore_raw.py cat reporter --keys-only

:: maintenance
python migrate_paths.py --yes       python purge_source.py --list
python resolve_ciks.py

:: interface and delivery
streamlit run app.py
python send_digest.py --days 1 --dry-run --html-out preview.html
python send_digest.py --days 1 --send
```

---

## 8. Deliberately not built

No Postgres, no Docker, no S3, no authentication, no scheduling logic inside
Python. Task Scheduler is the scheduler, SQLite is adequate for one nightly
writer, and Streamlit on localhost is adequate for one reviewer.

`sources/sbir.py` is not written: SBIR.gov returns 403 and its response shape
has never been observed, so a fetcher would be guesswork.

Each of those becomes right at a specific trigger — a shared server, a second
concurrent writer, a dependency with system-level requirements. None has
happened yet.
