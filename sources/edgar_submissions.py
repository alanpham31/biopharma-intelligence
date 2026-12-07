"""
sources/edgar_submissions.py — SEC EDGAR submissions API. MONITORING, not discovery.

DISABLED BY DEFAULT, and it should stay that way until the watchlist contains
companies you have reviewed.

This module is per-CIK: it answers "what has this company filed", never "who
filed something interesting". That is a fine question to ask about a competitor
you have already identified, and a terrible one to build discovery on. When it
WAS the primary EDGAR source, it forced CIKs to come from organization names in
other tables, and stem matching turned Yale University into Yale Transaction
Finders and Northwestern University into NorthWestern Energy.

Discovery now lives in sources/edgar.py (full-text search, queried by topic
terms like every other source). This module consumes the reviewed output of
that: set scope.companies from the candidates it surfaces, then enable this to
monitor them.

Built against the official data.sec.gov documentation, not inference. What that
documentation establishes:

  * `https://data.sec.gov/submissions/CIK##########.json` -- filing history per
    entity. The CIK is 10 digits, ZERO PADDED. `CIK0000320193.json`, not
    `CIK320193.json`.
  * No authentication and no API key.
  * Updated in real time, typical processing delay under a second.
  * The response carries entity metadata -- current name, former names, stock
    exchanges, tickers -- alongside the filings.
  * Filings arrive in a **compact columnar array**: parallel lists where index i
    of each list belongs to the same filing. Not a list of objects.
  * At least one year, or the 1,000 most recent filings, whichever is more.
    Older history sits in additional files listed under `filings.files`.
  * No CORS, and automated access must comply with SEC.gov's Privacy and
    Security Policy -- which in practice means a descriptive User-Agent with a
    contact address and staying under 10 requests/second. http_client supplies
    the header; config sets the rate.

**This source is per-CIK, so it cannot discover anything.** With no CIKs
configured it does nothing, by design.

Two record streams are landed, because they change at different rates and have
different identities:

  edgar_company  one record per CIK, keyed on CIK. Entity metadata. **This is
                 the ticker -> CIK -> name mapping the rest of the pipeline has
                 been missing.**
  edgar_filing   one record per filing, keyed on accession number. Keying on the
                 filing rather than the company matters: a company's submissions
                 document changes every time it files anything, so landing the
                 whole document as one record would store a new version on every
                 filing and make change detection useless.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import landing
from context import RunContext, SourceResult
from http_client import Session, HttpFailure, DeadlineExceeded

SOURCE = "edgar_submissions"
COMPANY_SOURCE = "edgar_company"
FILING_SOURCE = "edgar_filing"

SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"

# Forms worth keeping for BD and competitive intelligence. Empty list = all.
#   8-K     material events; item 1.01 is a material definitive agreement
#   10-K    annual report; the Intellectual Property section names key patents
#   10-Q    quarterly; license agreements appear as EX-10.x exhibits
#   S-1     IPO registration; competitor pipeline detail
#   D       private placement -- round size and close date, no valuation
#   SC 13D  >5% stake with intent; stake-building before an acquisition
#   DEF 14A merger proxy; the "Background of the Merger" section is negotiation
#           history, and it is public
DEFAULT_FORMS = ["8-K", "10-K", "10-Q", "20-F", "S-1", "S-1/A", "D", "D/A",
                 "SC 13D", "SC 13D/A", "SC 13G", "DEF 14A", "425", "8-K/A"]


def pad_cik(cik: Any) -> str | None:
    """10 digits, zero padded. The API 404s on an unpadded CIK."""
    if cik is None:
        return None
    digits = "".join(ch for ch in str(cik) if ch.isdigit())
    return digits.zfill(10) if digits else None


def company_key(rec: dict) -> str | None:
    return pad_cik(rec.get("cik"))


def filing_key(rec: dict) -> str | None:
    """Accession number: globally unique per filing, and stable forever."""
    return rec.get("accessionNumber")


def filing_date(rec: dict) -> str | None:
    return rec.get("filingDate")


def explode_filings(doc: dict, cik10: str, company: str | None) -> list[dict]:
    """Columnar arrays -> one dict per filing.

    EDGAR returns `filings.recent` as parallel lists: accessionNumber[i],
    form[i] and filingDate[i] all describe the same filing. Zipping them is the
    whole trick, and getting the alignment wrong silently attributes the wrong
    form to the wrong date.
    """
    recent = ((doc.get("filings") or {}).get("recent") or {})
    if not recent:
        return []

    # Every column must be the same length. Take the shortest to stay aligned
    # rather than risk an IndexError or a silent mismatch.
    columns = {k: v for k, v in recent.items() if isinstance(v, list)}
    if not columns:
        return []
    n = min(len(v) for v in columns.values())

    out = []
    for i in range(n):
        row = {k: v[i] for k, v in columns.items()}
        row["cik"] = cik10
        row["company_name"] = company
        acc = row.get("accessionNumber") or ""
        doc_name = row.get("primaryDocument") or ""
        if acc and doc_name:
            row["filing_url"] = (
                "https://www.sec.gov/Archives/edgar/data/"
                f"{int(cik10)}/{acc.replace('-', '')}/{doc_name}")
        out.append(row)
    return out


def fetch(ctx: RunContext) -> SourceResult:
    cfg = ctx.source_config(SOURCE)
    log = ctx.logger

    companies = [c for c in (ctx.scope.get("companies") or [])
                 if pad_cik(c.get("cik"))]
    forms = cfg.get("forms", DEFAULT_FORMS)
    since_days = int(cfg.get("since_days", 730))
    max_companies = int(cfg.get("max_companies", 50))

    if not companies:
        # Not a failure of the fetcher: EDGAR is per-CIK and has nothing to ask
        # for. Say so precisely so it is actionable.
        return SourceResult(
            name=SOURCE, ok=False,
            error="no CIKs in scope.companies. This module MONITORS companies "
                  "you have already identified; it cannot discover them. Run "
                  "the edgar source (full-text search) to find candidates, "
                  "review them, then add CIKs here. Or set enabled = false.")

    if len(companies) > max_companies:
        log.info("%s: %d companies configured, using the first %d "
                 "(raise sources.edgar.max_companies)",
                 SOURCE, len(companies), max_companies)
        companies = companies[:max_companies]

    cursor = landing.get_cursor(ctx, SOURCE)
    cutoff = _cutoff(cursor, since_days, ctx.fetch_opts)

    log.info("%s: %d company/ies, forms=%s, filings since %s (cursor=%s)",
             SOURCE, len(companies),
             ",".join(forms) if forms else "ALL", cutoff, cursor or "(none)")

    if ctx.dry_run:
        for c in companies:
            log.info("%s: would GET %s", SOURCE,
                     SUBMISSIONS_URL.format(cik=pad_cik(c["cik"])))
        return SourceResult(name=SOURCE, ok=True, notes="dry run",
                            cursor_before=cursor)

    landing.ensure_schema(ctx)
    result = SourceResult(name=SOURCE, cursor_before=cursor, provenance="live")
    newest = cursor
    errors: list[str] = []

    with Session(ctx, SOURCE) as session:
        for co in companies:
            cik10 = pad_cik(co["cik"])
            name = co.get("name") or cik10
            if ctx.out_of_time():
                errors.append(f"skipped {name}: run budget exhausted")
                log.error("%s: %s", SOURCE, errors[-1])
                break
            try:
                n = _fetch_company(ctx, session, cik10, name, forms, cutoff,
                                   result)
                if n and (newest is None or n > newest):
                    newest = n
            except DeadlineExceeded as e:
                errors.append(f"{name}: {e}")
                log.error("%s: deadline at %s", SOURCE, name)
                break
            except HttpFailure as e:
                # A 404 here almost always means a wrong or unpadded CIK.
                hint = (" -- check the CIK is correct and 10-digit padded"
                        if e.status == 404 else "")
                detail = f"{name} (CIK {cik10}): HTTP {e.status}{hint}"
                errors.append(detail)
                log.error("%s: %s", SOURCE, detail)

    result.cursor_after = newest
    result.ok = result.records_seen > 0 or not errors
    result.error = " | ".join(errors) if errors else None

    if result.ok and newest:
        landing.set_cursor(ctx, SOURCE, "filingDate", newest,
                           "partial" if errors else "ok",
                           f"{len(companies)} companies", result.records_new)
        log.info("%s: cursor %s -> %s", SOURCE, cursor or "(none)", newest)
    elif not result.ok:
        log.warning("%s: cursor left at %s (run failed)", SOURCE, cursor)

    return result


def _fetch_company(ctx: RunContext, session: Session, cik10: str, name: str,
                   forms: list[str], cutoff: str,
                   result: SourceResult) -> str | None:
    log = ctx.logger
    url = SUBMISSIONS_URL.format(cik=cik10)
    r = session.get(url)
    doc = r.json()
    result.pages += 1

    resolved = doc.get("name") or name

    # --- entity metadata: the ticker -> CIK -> name mapping ------------------
    company_rec = {
        "cik": cik10,
        "name": resolved,
        "entityType": doc.get("entityType"),
        "sic": doc.get("sic"),
        "sicDescription": doc.get("sicDescription"),
        "tickers": doc.get("tickers") or [],
        "exchanges": doc.get("exchanges") or [],
        "formerNames": doc.get("formerNames") or [],
        "fiscalYearEnd": doc.get("fiscalYearEnd"),
        "stateOfIncorporation": doc.get("stateOfIncorporation"),
        "ein": doc.get("ein"),
    }
    landed_co = landing.land_page(
        ctx, COMPANY_SOURCE, url, __import__("json").dumps(company_rec),
        [company_rec], company_key, params={"cik": cik10},
        http_status=r.status, provenance=r.provenance, ext="json")

    # --- filings ------------------------------------------------------------
    all_filings = explode_filings(doc, cik10, resolved)
    kept = [f for f in all_filings
            if (not forms or f.get("form") in forms)
            and (f.get("filingDate") or "") >= cutoff]

    if not kept:
        log.info("%s: %s — %d filings in the document, none matching "
                 "forms/date filter", SOURCE, resolved, len(all_filings))
        result.records_seen += landed_co.records_seen
        result.records_new += landed_co.records_new
        return None

    landed = landing.land_page(
        ctx, FILING_SOURCE, url, r.text, kept, filing_key,
        params={"cik": cik10, "forms": forms, "since": cutoff},
        http_status=r.status, provenance=r.provenance,
        watermark_fn=filing_date, ext="json")

    result.records_seen += landed.records_seen + landed_co.records_seen
    result.records_new += landed.records_new + landed_co.records_new

    dates = [f["filingDate"] for f in kept if f.get("filingDate")]
    forms_seen = {}
    for f in kept:
        forms_seen[f.get("form")] = forms_seen.get(f.get("form"), 0) + 1
    log.info("%s: %s — %d of %d filings kept (%d new), %s..%s, %s",
             SOURCE, resolved, len(kept), len(all_filings), landed.records_new,
             min(dates) if dates else "?", max(dates) if dates else "?",
             ", ".join(f"{k}={v}" for k, v in sorted(forms_seen.items())))

    # Older history lives in additional files; we do not page into them yet.
    extra = ((doc.get("filings") or {}).get("files") or [])
    if extra:
        log.debug("%s: %s has %d additional history file(s) not fetched",
                  SOURCE, resolved, len(extra))

    return max(dates) if dates else None


def _cutoff(cursor: str | None, since_days: int, opts: dict) -> str:
    """Filings on or after this date are kept.

    The submissions document always returns the same recent history, so there
    is no server-side delta to request. Content hashing makes re-reads free;
    this filter just keeps the landed volume sane.
    """
    overlap = int(opts.get("lookback_overlap_days", 2))
    if cursor:
        try:
            base = datetime.strptime(cursor[:10], "%Y-%m-%d")
            return (base - timedelta(days=overlap)).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return (datetime.now(timezone.utc)
            - timedelta(days=since_days)).strftime("%Y-%m-%d")
