"""
sources/ctgov.py — ClinicalTrials.gov API v2.

Every field path here was confirmed against the live API on 2026-09-01 by
probe_apis.py. What that probe established, and why the code looks like this:

  * Envelope keys are `studies`, `nextPageToken`, `totalCount`.
  * The identifier is at protocolSection.identificationModule.nctId.
  * The watermark is protocolSection.statusModule.lastUpdatePostDateStruct.date,
    which is a DATE with no time component. Hence the overlap window: "after
    2026-08-30" is ambiguous about records posted later that same day.
  * `pageSize` defaults to 10. Always set it.
  * `query.cond` performs semantic expansion via MeSH. Searching "renal
    fibrosis" returned 238 studies whose top hit was acute kidney injury in
    cirrhosis, with no fibrosis term anywhere in the record. So the query is a
    coarse net, not a filter: land everything it returns and leave relevance
    scoring to the normalize layer. Recorded as assumption
    `ctgov.query_cond_expansion`.
  * Array presence varies by study type. That record was observational, so it
    had `armGroups` and no `interventions`, plus `stdAges`, `centralContacts`
    and a whole `derivedSection`. Nothing here may assume an array exists.

The delta strategy is a watermark stop: request newest-changed-first and read
pages until we cross the stored cursor. A routine morning therefore touches one
page, not the whole registry.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import landing
from context import RunContext, SourceResult
from http_client import Session, HttpFailure, DeadlineExceeded

SOURCE = "ctgov"

# Confirmed live. Constants so a change is one edit rather than a hunt.
ENVELOPE_KEY = "studies"
TOKEN_KEY = "nextPageToken"
TOTAL_KEY = "totalCount"
ID_PATH = ("protocolSection", "identificationModule", "nctId")
WATERMARK_PATH = ("protocolSection", "statusModule",
                  "lastUpdatePostDateStruct", "date")
SORT = "LastUpdatePostDate:desc"

# Fields that change on every fetch without the trial changing. Excluded from
# the content hash only -- the payload is still stored whole.
#
# versionHolder is a registry-wide date stamp that ticks daily. Hashing it made
# all 102 trials re-hash every run: 600 stored versions of 102 records, and
# trial_change permanently empty because the real signal was buried.
HASH_EXCLUDE = ["derivedSection.miscInfoModule.versionHolder"]


def _dig(obj: Any, path: tuple[str, ...]) -> Any:
    """None-safe path walk. Every path in this API is optional somewhere."""
    cur = obj
    for part in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def nct_id(rec: dict) -> str | None:
    return _dig(rec, ID_PATH)


def last_update(rec: dict) -> str | None:
    return _dig(rec, WATERMARK_PATH)


def fetch(ctx: RunContext) -> SourceResult:
    cfg = ctx.source_config(SOURCE)
    opts = ctx.fetch_opts
    log = ctx.logger

    url = cfg["url"]
    # Per-source overrides fall back to global settings, so widening scope later
    # is a config edit rather than a code change.
    terms, broad = landing.search_terms(ctx, SOURCE)
    max_pages = int(cfg.get("max_pages", opts.get("max_pages_per_source", 20)))
    page_size = int(cfg.get("page_size", opts.get("page_size", 100)))
    overlap_days = int(opts.get("lookback_overlap_days", 2))

    if not terms:
        return SourceResult(name=SOURCE, ok=False,
                            error="no query terms: set scope.indications or "
                                  "sources.ctgov.query_terms")

    # Schema first: rotate_terms persists the offset, and on a fresh
    # database the write was silently dropped because source_cursor did
    # not exist yet -- so run 1 always re-searched terms 1-N.
    landing.ensure_schema(ctx)

    # Rotate rather than truncate. Truncating meant the terms after the cap
    # were never searched at all -- IgA nephropathy, diabetic nephropathy,
    # Alport syndrome and nephrosclerosis had never once been queried.
    terms, _, _ = landing.rotate_terms(ctx, SOURCE, terms,
                                       int(cfg.get("max_terms", 6)))

    cursor = landing.get_cursor(ctx, SOURCE)
    cutoff = _cutoff(cursor, overlap_days, opts)
    # Broad single words match tens of thousands of records. Over the normal
    # lookback the page cap would truncate them arbitrarily; over a week they
    # return a complete, current slice.
    broad_days = int(opts.get("broad_window_days", 7))
    broad_cutoff = (datetime.now(timezone.utc)
                    - timedelta(days=broad_days)).strftime("%Y-%m-%d")

    log.info("%s: %d term(s), max %d pages each, pageSize=%d",
             SOURCE, len(terms), max_pages, page_size)
    log.info("%s: cursor=%s cutoff=%s%s", SOURCE, cursor or "(none)", cutoff,
             "  [first run]" if not cursor else "")

    if ctx.dry_run:
        for t in terms:
            log.info("%s: would GET %s?query.cond=%s&pageSize=%d&sort=%s",
                     SOURCE, url, t, page_size, SORT)
        return SourceResult(name=SOURCE, ok=True, notes="dry run",
                            cursor_before=cursor)

    landing.ensure_schema(ctx)

    result = SourceResult(name=SOURCE, cursor_before=cursor, provenance="live")
    newest_seen = cursor
    errors: list[str] = []

    with Session(ctx, SOURCE) as session:
        for term in terms:
            if ctx.out_of_time():
                errors.append(f"skipped {term!r}: run budget exhausted")
                log.error("%s: %s", SOURCE, errors[-1])
                break
            try:
                is_broad = term in broad
                term_newest = _fetch_term(
                    ctx, session, url, term, page_size, max_pages,
                    broad_cutoff if is_broad else cutoff, result,
                    is_broad=is_broad)
                if term_newest and (newest_seen is None or term_newest > newest_seen):
                    newest_seen = term_newest
            except DeadlineExceeded as e:
                errors.append(f"{term!r}: {e}")
                log.error("%s: deadline during %r: %s", SOURCE, term, e)
                break
            except HttpFailure as e:
                # One bad term must not cost the others. Record and carry on.
                detail = f"{term!r}: HTTP {e.status}: {e.body_excerpt[:160]}"
                errors.append(detail)
                log.error("%s: %s", SOURCE, detail)

    result.cursor_after = newest_seen
    result.ok = result.records_seen > 0 or not errors
    if errors:
        result.error = " | ".join(errors)

    # The cursor advances only on success. A failed run leaves it alone so the
    # next attempt redoes the work rather than skipping an invisible gap.
    if result.ok and newest_seen:
        landing.set_cursor(ctx, SOURCE, "lastUpdatePostDate", newest_seen,
                           "partial" if errors else "ok",
                           f"{len(terms)} terms", result.records_new)
        log.info("%s: cursor %s -> %s", SOURCE, cursor or "(none)", newest_seen)
    elif not result.ok:
        log.warning("%s: cursor left at %s (run failed)", SOURCE, cursor)

    return result


def _fetch_term(ctx: RunContext, session: Session, url: str, term: str,
                page_size: int, max_pages: int, cutoff: str,
                result: SourceResult, is_broad: bool = False) -> str | None:
    """Page through one query term, newest-changed first, stopping at the cutoff."""
    log = ctx.logger
    token: str | None = None
    newest: str | None = None
    pages = 0

    while pages < max_pages:
        if ctx.out_of_time():
            log.error("%s: budget exhausted mid-term %r after %d pages",
                      SOURCE, term, pages)
            break

        params: dict[str, Any] = {
            "format": "json",
            "query.cond": term,
            "pageSize": page_size,          # defaults to 10 if omitted
            "sort": SORT,
            "countTotal": "true",
        }
        if token:
            params["pageToken"] = token

        r = session.get(url, params=params)
        doc = r.json()
        studies = doc.get(ENVELOPE_KEY) or []
        if not studies:
            log.info("%s: %r page %d empty, stopping", SOURCE, term, pages + 1)
            break

        pages += 1
        result.pages += 1

        dates = [d for d in (last_update(s) for s in studies) if d]
        page_newest = max(dates) if dates else None
        page_oldest = min(dates) if dates else None
        if page_newest and (newest is None or page_newest > newest):
            newest = page_newest

        landed = landing.land_page(
            ctx, SOURCE, url, r.text, studies, nct_id,
            params=params, http_status=r.status, provenance=r.provenance,
            watermark_fn=last_update, hash_exclude=ctx.source_config(SOURCE).get(
                "hash_exclude", HASH_EXCLUDE), ext="json")

        result.records_seen += landed.records_seen
        result.records_new += landed.records_new

        log.info("%s: %r%s page %d/%d — %d studies (%d new, %d changed), "
                 "updates %s..%s, total matching %s",
                 SOURCE, term, " [broad]" if is_broad else "",
                 pages, max_pages, landed.records_seen,
                 landed.records_new, landed.records_changed,
                 page_oldest, page_newest, doc.get(TOTAL_KEY))

        # Watermark stop. Sorted descending, so once the oldest item on this
        # page predates the cutoff, everything beyond it is already stored.
        if page_oldest and page_oldest < cutoff:
            log.info("%s: %r crossed cutoff %s — stopping", SOURCE, term, cutoff)
            break

        token = doc.get(TOKEN_KEY)
        if not token:
            log.info("%s: %r no more pages", SOURCE, term)
            break
    else:
        if is_broad:
            log.info("%s: %r (broad) hit the %d-page limit within its %s "
                     "window -- expected for a common word; narrow "
                     "fetch.broad_window_days if this recurs",
                     SOURCE, term, max_pages, cutoff)
        else:
            log.warning("%s: %r hit the %d-page limit; more data remains. Raise "
                        "sources.ctgov.max_pages once the volume is understood.",
                        SOURCE, term, max_pages)

    return newest


def _cutoff(cursor: str | None, overlap_days: int, opts: dict) -> str:
    """The date at which paging stops.

    Deliberately earlier than the cursor. lastUpdatePostDate has no time
    component, so records posted later on the cursor's own day would otherwise
    be missed. Content hashing discards the duplicates this re-reads.
    """
    if cursor:
        try:
            base = datetime.strptime(cursor[:10], "%Y-%m-%d")
        except ValueError:
            base = datetime.now(timezone.utc)
        return (base - timedelta(days=overlap_days)).strftime("%Y-%m-%d")
    days = int(opts.get("initial_lookback_days", 365))
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
