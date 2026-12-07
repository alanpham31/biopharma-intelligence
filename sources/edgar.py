"""
sources/edgar.py — SEC EDGAR full-text search. A DISCOVERY source.

This replaces the per-CIK submissions fetcher as the primary EDGAR module, and
the reason is structural rather than cosmetic.

The submissions API (`data.sec.gov/submissions/CIK##########.json`) is per
entity. It answers "what has this company filed", never "who filed something
interesting". Building on it forced the pipeline to get CIKs from somewhere, and
the somewhere was organization names already sitting in other tables -- which
inverted the dependency. Stem matching then turned universities into banks: Yale
University became Yale Transaction Finders, Northwestern University became
NorthWestern Energy, and the pipeline spent a week downloading filings from a
Montana electric utility.

Full-text search inverts it back. It searches the CONTENTS of filings by term,
exactly like every other source here, and returns CIKs as OUTPUT:

    config terms -> EDGAR FTS -> companies filing about kidney fibrosis
                              -> (human review) -> watchlist
                              -> edgar_submissions monitors the approved set

Discovery first, monitoring second. Companies found here land with their
evidence -- which filing, which term matched -- and nothing is promoted to the
watchlist automatically.

    [VERIFY] Everything about this endpoint is unconfirmed. It is the backend
    the EDGAR full-text search UI calls, not a documented public API; the
    data.sec.gov documentation covers submissions and XBRL only. Run
    `python probe_apis.py --source edgar` before enabling, and correct the
    constants below against what it reports. Full text covers filings from
    2001 onward.

Courtesy is the same as the rest of SEC: a descriptive User-Agent with a contact
address, well under 10 requests/second. http_client supplies the header, config
sets the rate.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import landing
from context import RunContext, SourceResult
from http_client import Session, HttpFailure, DeadlineExceeded

SOURCE = "edgar"

# [VERIFY] all of these against probe_apis.py before trusting a run.
FTS_URL = "https://efts.sec.gov/LATEST/search-index"
ENVELOPE_PATH = ("hits", "hits")          # Elasticsearch-shaped response
TOTAL_PATH = ("hits", "total", "value")
ID_FIELD = "_id"                           # "0000320193-24-000123:doc.htm"
SOURCE_FIELD = "_source"

# Forms worth searching. Narrower than the submissions module's list, because
# these are where a company describes its programmes in prose.
#   10-K / 20-F  business and IP sections -- the pipeline in its own words
#   8-K          material events, incl. item 1.01 licensing agreements
#   S-1          registration; the most detailed pipeline description a
#                pre-IPO company ever publishes
#   DEF 14A      proxy, incl. the background-of-the-merger section
# EMPTY BY DEFAULT -- search all forms, filter locally.
#
# Measured 2026-09-14, same term and date window:
#     forms="10-K,10-Q,8-K,20-F,S-1,S-1/A,DEF 14A,425"  ->   2 hits, 1 company
#     forms=[] (no filter)                              ->  27 hits, 12 companies
#
# More forms returned FEWER hits, which a working OR filter cannot do. The
# likely culprits are values I chose: "S-1/A" contains a slash and "DEF 14A" a
# space, and EDGAR filters on ROOT forms, so amendments are not valid filter
# values at all. Rather than guess which, the source now asks for everything
# and drops unwanted forms after landing -- the same "land broad, filter
# locally" rule the rest of the pipeline follows.
DEFAULT_FORMS: list[str] = []

# Applied AFTER the response arrives. Empty = keep everything.
KEEP_FORMS = ["10-K", "10-Q", "8-K", "20-F", "S-1", "DEF 14A", "425", "6-K"]

# _score is the search engine's relevance for THAT query, not a property of the
# filing: the same document scores differently under "renal fibrosis" than
# under "glomerulosclerosis". Hashing it made filings look CHANGED when only
# the query had changed.
HASH_EXCLUDE = ["score"]


def hit_key(rec: dict) -> str | None:
    """(filing, term) -- because the evidence is the PAIR, not the filing.

    A 10-K can legitimately mention both "renal fibrosis" and "IgA nephropathy".
    Keying on the filing alone would make the second term look like the first
    record CHANGED, since matched_term is part of the payload. Keying on the
    pair makes it what it actually is: two independent pieces of evidence that
    this company is working in your space -- which is exactly what a reviewer
    wants to see in company_candidate.
    """
    hid = rec.get("hit_id")
    term = rec.get("matched_term")
    if not hid:
        return None
    return f"{hid}|{term}" if term else hid


def hit_date(rec: dict) -> str | None:
    return rec.get("file_date")


def _dig(obj: Any, path: tuple[str, ...]) -> Any:
    cur = obj
    for p in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
    return cur


def flatten_hit(hit: dict, term: str) -> dict:
    """One search hit -> a flat record, carrying the term that found it.

    Keeping `matched_term` is the point. It is the evidence for why a company
    is a candidate, and without it a reviewer cannot tell a real hit from a
    coincidence -- which is exactly the check that was missing when stem
    matching put a bank on the watchlist.
    """
    src = hit.get(SOURCE_FIELD) or {}
    ciks = [c for c in (src.get("ciks") or []) if c]
    display = [d for d in (src.get("display_names") or []) if d]
    # Confirmed by probe 2026-09-14: it is root_formS (a LIST), not root_form.
    # The old fallback to `form` masked this -- it happened to give the right
    # answer, which is the worst kind of wrong.
    root_forms = [f for f in (src.get("root_forms") or []) if f]
    sics = [x for x in (src.get("sics") or []) if x]
    hid = hit.get(ID_FIELD) or ""
    adsh = hid.split(":")[0] if hid else None
    doc = hid.split(":")[-1] if ":" in hid else None
    url = None
    if ciks and adsh and doc:
        try:
            url = ("https://www.sec.gov/Archives/edgar/data/"
                   f"{int(ciks[0])}/{adsh.replace('-', '')}/{doc}")
        except (TypeError, ValueError):
            url = None
    return {
        "hit_id": hid or None,
        "matched_term": term,
        "accession": adsh,
        "document": doc,
        "ciks": ciks,
        "cik": ciks[0] if ciks else None,
        "display_names": display,
        "display_name": display[0] if display else None,
        "form": (root_forms[0] if root_forms else src.get("form")),
        "file_date": src.get("file_date"),
        "file_type": src.get("file_type"),
        "file_description": src.get("file_description"),
        "period_ending": src.get("period_ending"),
        # SIC is the single most useful field the probe turned up. 2834 is
        # Pharmaceutical Preparations, 2836 Biological Products, 8731
        # Commercial Physical & Biological Research. It lets a reviewer filter
        # candidates to actual drug companies instead of reading every hit.
        "sics": sics,
        "sic": sics[0] if sics else None,
        "biz_location": (src.get("biz_locations") or [None])[0],
        "inc_state": (src.get("inc_states") or [None])[0],
        "score": hit.get("_score"),
        # items is a LIST here (it is a string in the submissions API)
        "items": ", ".join(str(i) for i in (src.get("items") or [])) or None,
        "filing_url": url,
    }


def fetch(ctx: RunContext) -> SourceResult:
    cfg = ctx.source_config(SOURCE)
    opts = ctx.fetch_opts
    log = ctx.logger

    url = cfg.get("fts_url", FTS_URL)
    forms = cfg.get("forms", DEFAULT_FORMS)
    page_size = int(cfg.get("page_size", 100))
    max_pages = int(cfg.get("max_pages", opts.get("max_pages_per_source", 5)))
    max_terms = int(cfg.get("max_terms", 6))
    since_days = int(cfg.get("since_days", 365))
    overlap_days = int(opts.get("lookback_overlap_days", 2))

    # The point of the rewrite: the query comes from the topic config, exactly
    # like every other source. Indications describe the disease; molecules
    # catch a company naming an asset without naming the indication.
    # molecules are searched by openFDA only -- drugsfda has no indication
    # field, so that list is its entire recall. EDGAR uses the shared searched
    # vocabulary like the other sources.
    terms, broad = landing.search_terms(ctx, SOURCE)
    if not terms:
        return SourceResult(
            name=SOURCE, ok=False,
            error="no query terms: set scope.indications / scope.molecules "
                  "or sources.edgar.query_terms")

    # Schema first: rotate_terms persists the offset, and on a fresh
    # database the write was silently dropped because source_cursor did
    # not exist yet -- so run 1 always re-searched terms 1-N.
    landing.ensure_schema(ctx)

    # Rotate rather than truncate: truncation meant no molecule was ever
    # searched, only the first six indications.
    terms, _, _ = landing.rotate_terms(ctx, SOURCE, terms, max_terms)

    cursor = landing.get_cursor(ctx, SOURCE)

    # MIGRATION GUARD. The source name "edgar" previously belonged to the
    # per-CIK submissions fetcher, whose watermark was a filingDate from a
    # completely different query. Inheriting it makes the first FTS run start
    # a few days ago instead of a year ago, and it silently finds nothing --
    # which is exactly what happened on 2026-09-14: cursor 2026-09-09 gave a
    # 7-day window and 0 hits across all six terms.
    #
    # Detect it by asking what field the stored cursor tracks. If it is not
    # ours, ignore it and start from since_days.
    prior_field = _cursor_field(ctx)
    if cursor and prior_field and prior_field != "file_date":
        log.warning(
            "%s: ignoring a cursor left by a previous source definition "
            "(watermark_field=%r, value=%r). Full-text search tracks "
            "file_date. Starting from since_days instead. Clear it with:\n"
            "    python run_sql.py \"SELECT * FROM source_cursor\"   then "
            "DELETE the row, or run --reset-cursor.",
            SOURCE, prior_field, cursor)
        cursor = None

    start = _start_date(cursor, since_days, overlap_days)
    end = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    # "fibrosis" appears in a great many 10-Ks. Over a year the paging ceiling
    # truncates arbitrarily; over a week the slice is complete.
    broad_days = int(opts.get("broad_window_days", 7))
    broad_start = (datetime.now(timezone.utc)
                   - timedelta(days=broad_days)).strftime("%Y-%m-%d")

    log.info("%s: full-text search, %d term(s), forms=%s, %s..%s (cursor=%s)",
             SOURCE, len(terms), ",".join(forms) if forms else "ALL",
             start, end, cursor or "(none)")

    if ctx.dry_run:
        for t in terms:
            log.info('%s: would GET %s?q="%s"&forms=%s&startdt=%s&enddt=%s',
                     SOURCE, url, t, ",".join(forms), start, end)
        return SourceResult(name=SOURCE, ok=True, notes="dry run",
                            cursor_before=cursor)

    landing.ensure_schema(ctx)
    result = SourceResult(name=SOURCE, cursor_before=cursor, provenance="live")
    newest = cursor
    errors: list[str] = []

    with Session(ctx, SOURCE) as session:
        for term in terms:
            if ctx.out_of_time():
                errors.append(f"skipped {term!r}: run budget exhausted")
                log.error("%s: %s", SOURCE, errors[-1])
                break
            try:
                is_broad = term in broad
                t_newest = _search_term(
                    ctx, session, url, term, forms,
                    broad_start if is_broad else start, end,
                    page_size, max_pages, result, is_broad=is_broad)
                if t_newest and (newest is None or t_newest > newest):
                    newest = t_newest
            except DeadlineExceeded as e:
                errors.append(f"{term!r}: {e}")
                log.error("%s: deadline during %r", SOURCE, term)
                break
            except HttpFailure as e:
                # A 400/404 here most likely means the endpoint shape changed.
                detail = (f"{term!r}: HTTP {e.status}: {e.body_excerpt[:150]} "
                          "-- run probe_apis.py --source edgar to re-verify")
                errors.append(detail)
                log.error("%s: %s", SOURCE, detail)

    result.cursor_after = newest
    result.ok = result.records_seen > 0 or not errors
    result.error = " | ".join(errors) if errors else None

    if result.ok and newest:
        landing.set_cursor(ctx, SOURCE, "file_date", newest,
                           "partial" if errors else "ok",
                           f"FTS, {len(terms)} terms", result.records_new)
        log.info("%s: cursor %s -> %s", SOURCE, cursor or "(none)", newest)
    elif not result.ok:
        log.warning("%s: cursor left at %s (run failed)", SOURCE, cursor)

    return result


def _search_term(ctx: RunContext, session: Session, url: str, term: str,
                 forms: list[str], start: str, end: str, page_size: int,
                 max_pages: int, result: SourceResult,
                 is_broad: bool = False) -> str | None:
    log = ctx.logger
    newest: str | None = None
    pages = frm = 0
    total = None
    ceiling = int(ctx.source_config(SOURCE).get("from_ceiling", 10000))

    while pages < max_pages:
        if ctx.out_of_time():
            log.error("%s: budget exhausted mid-term %r", SOURCE, term)
            break

        params: dict[str, Any] = {
            # Quoted for a PHRASE match. Unquoted, "renal fibrosis" matches any
            # filing containing both words anywhere, which for a 10-K is very
            # nearly all of them.
            "q": f'"{term}"',
            "dateRange": "custom",
            "startdt": start,
            "enddt": end,
            "from": frm,
            "size": page_size,
        }
        if forms:
            params["forms"] = ",".join(forms)

        r = session.get(url, params=params)
        doc = r.json()
        hits = _dig(doc, ENVELOPE_PATH) or []
        if not hits:
            log.info("%s: %r%s no hits in %s..%s", SOURCE, term,
                 " [broad]" if is_broad else "", start, end)
            break

        if total is None:
            total = _dig(doc, TOTAL_PATH)

        records = [flatten_hit(h, term) for h in hits]

        # Local form filter. See DEFAULT_FORMS for why this is not done
        # server-side.
        keep = ctx.source_config(SOURCE).get("keep_forms", KEEP_FORMS)
        if keep:
            before = len(records)
            records = [x for x in records if x.get("form") in keep]
            if before != len(records):
                log.debug("%s: %r dropped %d hit(s) by local form filter",
                          SOURCE, term, before - len(records))
            if not records:
                frm += page_size
                if total is not None and frm >= total:
                    break
                continue

        pages += 1
        result.pages += 1

        dates = [d for d in (x["file_date"] for x in records) if d]
        if dates:
            page_newest = max(dates)
            if newest is None or page_newest > newest:
                newest = page_newest

        landed = landing.land_page(
            ctx, SOURCE, url, r.text, records, hit_key, params=params,
            http_status=r.status, provenance=r.provenance,
            watermark_fn=hit_date, ext="json")

        result.records_seen += landed.records_seen
        result.records_new += landed.records_new

        companies = {x["display_name"] for x in records if x.get("display_name")}
        log.info("%s: %r%s from=%d — %d hits (%d new) across %d companies, "
                 "%s..%s of %s total", SOURCE, term,
                 " [broad]" if is_broad else "", frm, landed.records_seen,
                 landed.records_new, len(companies),
                 min(dates) if dates else "?", max(dates) if dates else "?",
                 total)

        frm += page_size
        if total is not None and frm >= total:
            break
        if frm >= ceiling:
            log.warning("%s: %r hit the paging ceiling (%d); narrow the date "
                        "range instead of paging deeper", SOURCE, term, ceiling)
            break
    else:
        log.warning("%s: %r hit the %d-page limit; more hits remain",
                    SOURCE, term, max_pages)

    return newest


def _cursor_field(ctx: RunContext) -> str | None:
    """Which field the stored cursor claims to track, if any."""
    import sqlite3
    try:
        with ctx.connect() as cx:
            row = cx.execute("SELECT watermark_field FROM source_cursor "
                             "WHERE source=?", (SOURCE,)).fetchone()
        return row["watermark_field"] if row else None
    except sqlite3.OperationalError:
        return None


def _start_date(cursor: str | None, since_days: int, overlap_days: int) -> str:
    if cursor:
        try:
            base = datetime.strptime(cursor[:10], "%Y-%m-%d")
            return (base - timedelta(days=overlap_days)).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return (datetime.now(timezone.utc)
            - timedelta(days=since_days)).strftime("%Y-%m-%d")
