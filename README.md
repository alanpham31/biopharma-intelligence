# biofetch

A locally hosted pipeline that collects biopharma competitive intelligence from
public APIs into a queryable SQLite database every morning, unattended — then
resolves entities, scores relevance, and emails a briefing.

Built for a **nephrology and renal-fibrosis** programme. It watches who is
running trials, filing with the FDA, winning NIH grants, telling the SEC about
it, and writing about it — then works out which of that is actually about
kidney fibrosis.

**58 files · 19,356 lines · 58 tests · no dependencies beyond the standard
library** (Streamlit and a model API key are optional).

---

> ### ⚠️ Setting this up on another machine
>
> This project has been bitten by every item on this list. Read it before
> cloning.
>
> **1. The database is not in the repository.** `.gitignore` excludes `data/`
> and `logs/`. A fresh clone has code and config, no data. That is correct —
> `bio.db` is ~47 MB and growing, and everything in it is re-fetchable.
>
> ```cmd
> git clone <your-repo> biofetch && cd biofetch
> py -3.13 -m venv .venv
> .venv\Scripts\activate
> pip install -r requirements.txt
> python run_daily.py          :: first run fetches a year of history
> ```
>
> **2. Create the venv from the environment that will RUN it.** A venv made
> inside WSL has `.venv/bin/python` and no `.venv\Scripts\python.exe`, so
> Windows Task Scheduler cannot use it and the `.bat` will exit 2. If the
> scheduled job runs under Windows, create the venv from a **Windows**
> terminal — even if you do everything else in WSL.
>
> **3. Edit two lines in `config.toml` before the first run.**
> `general.contact_email` goes in the User-Agent on every request; a
> placeholder gets throttled, and `run_daily.py` refuses to start with the
> shipped default. `email.to` is who receives the digest.
>
> **4. Set `PROJECT` in `run_daily.bat`** to the absolute path of the folder.
> It is deliberately not derived from `%~dp0` — an explicit path fails
> obviously when wrong, where a derived one silently works from the wrong
> place.
>
> **5. Credentials never live in `config.toml`.** That file is committed and
> is printed by several tools. Use `secrets.toml` (beside it, already
> gitignored) or environment variables:
>
> ```cmd
> python secrets_loader.py --init     :: then edit secrets.toml
> python secrets_loader.py --check
> ```
>
> **If you use environment variables and run under both WSL and Windows, set
> them in both places.** `~/.bashrc` is invisible to Task Scheduler and `setx`
> is invisible to WSL — a credential that works by hand can be absent at 6am.
> `secrets.toml` avoids the split entirely.
>
> **6. Never put `bio.db` in OneDrive, Dropbox or a network share.** Sync
> clients and SMB break SQLite locking and will corrupt it.
>
> **7. Verify before trusting the schedule:**
>
> ```cmd
> python check_all.py          :: is the code correct?
> python check_schedule.py     :: will it work UNATTENDED? different question
> python tree.py --check       :: is any file missing?
> ```

---

## What it collects

| Source | What you get | Queried by |
|---|---|---|
| **ClinicalTrials.gov** | Trials, phases, sponsors, enrollment, endpoints, eligibility, sites, MeSH terms, posted results, and the *diffs* between fetches | 26 topic terms, rotated |
| **NIH RePORTER** | Grants, funding, renewals, investigators (`profile_id`), institutions. Preclinical work years before trade press | 26 terms, rotated |
| **SEC EDGAR** | Companies whose filings mention your terms. Discovery: topic in, companies out | 26 terms, rotated |
| **openFDA** | Drug applications, submissions, products, marketing status | 14 named molecules |
| **RSS** | Press releases and trade coverage; tickers, NCT ids, patent numbers pulled from prose | firehose feeds: nothing. Templated feeds: by term |

Everything is stored twice: the verbatim API response as a file on disk, and
parsed rows in the database. **The files are the archive** — the one thing that
cannot be re-created — so a parsing mistake costs a re-run, never a refetch.

---

## Daily run

One scheduled task does everything:

```
fetch → normalize → resolve → quality → verify → digest
```

```cmd
python run_daily.py                 :: all six phases
python run_daily.py --dry-run       :: show the plan, touch nothing
python run_daily.py --only normalize
python run_daily.py --source ctgov
```

**Exit codes**, the whole monitoring surface in Task Scheduler:

| | |
|---|---|
| `0` | all enabled sources succeeded, all checks passed |
| `1` | partial — a source or a check failed |
| `2` | fatal — bad config, unwritable paths, database failure |
| `3` | another run is still in progress |

The **digest phase runs last and cannot fail the run.** A briefing that cannot
be delivered — SMTP down, a lapsed app password — lost nothing, and a red
result for that would train you to ignore red results.

It ships `send = false`, which builds the briefing and logs the subject line
without delivering. Watch a week of those in `logs/biofetch.log`, then flip
`[digest] send = true`.

### Scheduling it

Point Task Scheduler at `run_daily.bat`, never at `python.exe`. The wrapper
fixes the working directory, selects the venv interpreter, fails loudly if it
is missing, and propagates the exit code — without that last part every run
reports success, failures included. `TROUBLESHOOTING.md` covers the rest.

---

## Optional layers

```cmd
pip install -r requirements-ui.txt
streamlit run app.py                :: 5 pages, incl. the review queue

python test_email.py                :: which layer of sending is broken?
python send_digest.py --days 1 --dry-run --html-out preview.html
```

Both degrade rather than failing. With no `ANTHROPIC_API_KEY` the digest falls
back to keyword scoring and **says so in the email**.

**The UI pages**: Today (cross-source timeline) · Review queue (decide
organization merges) · Candidates (EDGAR discovery) · Organizations · Pipeline
health · Ask (chat over the database via API tool calls).

---

## What relevance means here

Public registries answer broad queries generously. Searching
ClinicalTrials.gov for "renal fibrosis" returns tolvaptan trials in
hyponatremia, because MeSH expansion walks renal fibrosis → kidney →
water/electrolyte disorders.

So nothing is filtered at fetch time. Every record is landed, then scored on
**two independent axes** — with the rule matched to what the source can carry:

```
disease     kidney AND (fibrosis OR molecule)    ctgov, reporter
substance   molecule OR (kidney AND fibrosis)    openFDA, news
query       always core                          EDGAR full-text search
```

That third mode matters. An openFDA record contains sponsor, brand, generic,
ingredient and class — **no disease vocabulary at all** — so the disease rule
scored 0 core out of 325. A rule can only ask a record to prove something it
has words for.

Every row records *which* terms fired (`kidney_hit`, `fibrosis_hit`,
`molecule_hit`, `topic_basis`), so a surprising classification explains itself.
Nothing is discarded: `off_topic` rows stay queryable, and widening later is a
query change rather than a refetch.

---

## What you get to query

45 tables, 16 views. Prefer the views — they fold the child tables in.

| View | One row per | Notable |
|---|---|---|
| `v_trial` | trial | phases, conditions, interventions, endpoints, sites |
| `v_grant` | **programme** | years funded, total awarded, investigators |
| `v_drug` | FDA application | marketing status, ingredients, approval |
| `v_news` | article | extracted tickers, NCT ids, companies |
| `v_all` | **anything, any source** | common date, org, topic, `org_id` |
| `v_org` | organization | identifiers, spellings, sources |
| `company_candidate` | EDGAR discovery hit | terms matched, SIC, industry |
| `v_review_queue` | candidate merge | awaiting a human |

```sql
-- everything on one timeline, on-topic only
SELECT source, event_date, org, title FROM v_all
WHERE topic='core' ORDER BY event_date DESC, source, id LIMIT 30;

-- the spinout signal: investigators spanning institutions
SELECT pi.profile_id, pi.pi_name, COUNT(DISTINCT p.org_uei) orgs
FROM nih_project_pi pi JOIN nih_project p USING (core_project_num, fiscal_year)
GROUP BY pi.profile_id HAVING orgs > 1;

-- enrollment cuts: a distress signal with no press release
SELECT nct_id, lead_sponsor, old_value, new_value FROM v_change
WHERE field='enrollment';
```

`queries.sql` has 75 more. `python run_sql.py queries.sql` runs them all.

---

## How it works

```
run_daily.py        lock · config · logging · orchestration · exit code
   │
   ├── sources/*.py    one per API, each exposing fetch(ctx) -> SourceResult
   │      ├── http_client.py   rate limits, retries, request log
   │      └── landing.py       archive to disk, hash, dedupe, cursors
   │
   ├── normalize.py    raw JSON -> typed tables + views   (drop and rebuild)
   ├── resolve.py      organization and person identity    (STATEFUL)
   ├── quality.py      declared column expectations -> data_issue
   ├── verify.py       ~38 checks; a failure fails the run
   └── send_digest.py  the briefing                       (cannot fail the run)

api.py  ──  app.py (Streamlit)  ·  nlp.py  ·  textunits.py
```

Six ideas carry the design.

**Fetching is irreversible; parsing is free.** Raw responses are archived
before anything else and never edited. Derived tables are dropped and rebuilt
every run, so a wrong extraction path costs `--only normalize`, not a refetch.

**Two columns give you change detection.** `natural_key` says which record this
is; `content_sha256` says whether it changed. Registries only report *current*
state, so an enrollment cut exists only as a diff between stored versions.

**Volatile fields are excluded from the hash.** ClinicalTrials.gov's
`versionHolder` ticks daily and made all 227 trials re-hash every run — 600
stored versions of 102 records, and a permanently empty change table.

**Terms rotate, never truncate.** Capping a term list by truncation meant the
tail was *never searched*: RePORTER had 36 terms, searched 4, and had never
once looked for TGF-beta or ALK5.

**Identity is tiered, and the weak tiers never merge.** Aggressive
normalization doesn't just fail to match — it merges things that aren't the
same. Stripping "university" makes *University of Washington* and *Washington
University* the same key.

**A source failing is normal.** Each runs isolated; openFDA being down never
stops ClinicalTrials.gov from landing.

---

## Two things to know before trusting it

**Assumptions are stored in the database, not in comments.** Every guess — a
timezone, a record identity, a query syntax — is a row with its rationale and
what breaks if it's wrong:

```sql
SELECT key, value, consequence FROM assumption WHERE status = 'assumed';
```

`verify.py` surfaces the unverified ones on every run, so they can't be quietly
forgotten.

**Dates keep their precision.** ClinicalTrials.gov returns `2027`, `2026-08`
and `2026-08-31` in the same field. Every date is three columns — raw,
normalized, precision — because padding `2027` to `2027-01-01` invents eleven
months and later reads as a schedule slip that never happened.

---

## Documentation

| | |
|---|---|
| `CHECKPOINT.md` | **current state, open questions, what to do next** |
| `CODEMAP.md` | architecture, and why each module exists |
| `REFERENCE.md` | every file and every function |
| `FILETREE.md` | the annotated tree — `python tree.py --md` regenerates it |
| `CLEANING_FRAMEWORK.md` | entity resolution design, measured before built |
| `HANDOFF_SQL_TEACHING.md` | for an agent teaching SQL against this database |
| `TROUBLESHOOTING.md` | Task Scheduler diagnosis |

---

## Current state

Working: ClinicalTrials.gov, NIH RePORTER, openFDA, SEC EDGAR full-text search,
GlobeNewswire, Endpoints, STAT Pharma, Google News. Entity resolution, text
deduplication, the claim layer, a six-page UI, two NLP layers, and a digest
emailer running as a pipeline phase.

**Before the next scheduled run** — `CHECKPOINT.md` has the full list:

- Three feeds are dead (`fiercepharma`, `fiercebiotech`, `biospace`) and keep
  every run at `partial`
- 248 organization pairs await review
- The archive path migration has not been run
- `[digest] send` is still `false`
