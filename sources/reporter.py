"""
sources/reporter.py — NIH RePORTER projects search.

Confirmed live 2026-09-01 by probe_apis.py:

  * **POST with a JSON criteria body**, not GET with query parameters. This is
    why http_client keys its cache on sha256(method + url + body): every query
    hits the same URL, so URL-only keying would return the wrong cached result.
  * Envelope is `results`; total in `meta.total`.
  * Pagination is `offset` + `limit`, ceiling around 14,999. Broad queries must
    be sliced (by fiscal year, or by institute) rather than paged past it.
  * `principal_investigators[].profile_id` is present -- the durable person
    identifier, and the joinable link in the grant -> publication -> patent ->
    company chain.
  * `award_notice_date` is `2026-08-25T00:00:00`: ISO with no offset, therefore
    naive, and always midnight. Treated as a date. Recorded as assumption
    `reporter.award_notice_date_tz`.

**The core-project trap.** `project_num` encodes fiscal year and amendment
(`2R01DK117913-06A1`); `core_project_num` is the stable programme
(`R01DK117913`). Counting project numbers counts every renewal year as a
separate grant, inflating any funding-momentum metric -- and inflating it
unevenly, since long-running programmes inflate most.

So the natural key is `core_project_num:fiscal_year`, which is the record's true
identity. `core_project_num` alone is the ENTITY identity, used downstream to
group a programme's years together. Recorded as `reporter.record_identity`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import landing
from context import RunContext, SourceResult
from http_client import Session, HttpFailure, DeadlineExceeded

SOURCE = "reporter"

ENVELOPE_KEY = "results"

INCLUDE_FIELDS = [
    "ProjectNum", "CoreProjectNum", "FiscalYear", "AwardAmount",
    "ActivityCode", "Organization", "PrincipalInvestigators", "AbstractText",
    "AwardNoticeDate", "AgencyIcAdmin", "ProjectTitle",
]


def record_key(rec: dict) -> str | None:
    """core_project_num:fiscal_year -- the record's true identity.

    NOT project_num: that changes every renewal year for the same programme,
    so keying on it would treat a renewal as a new grant and defeat change
    detection.
    """
    core = rec.get("core_project_num")
    fy = rec.get("fiscal_year")
    if not core:
        return None
    return f"{core}:{fy}" if fy else core


def award_date(rec: dict) -> str | None:
    """YYYY-MM-DD from '2026-08-25T00:00:00'. Always midnight, so the time
    component carries no information and the timezone is immaterial."""
    v = rec.get("award_notice_date")
    return str(v)[:10] if v else None


def fetch(ctx: RunContext) -> SourceResult:
    cfg = ctx.source_config(SOURCE)
    opts = ctx.fetch_opts
    log = ctx.logger

    url = cfg["url"]
    limit = int(cfg.get("page_size", opts.get("page_size", 100)))
    max_pages = int(cfg.get("max_pages", opts.get("max_pages_per_source", 20)))
    offset_ceiling = int(cfg.get("offset_ceiling", 14999))
    overlap_days = int(opts.get("lookback_overlap_days", 2))
    fiscal_years = cfg.get("fiscal_years") or _default_years()

    # targets are MATCHED, not searched -- they are mechanism stems, and this
    # source now uses the same searched vocabulary as the others.
    terms, broad = landing.search_terms(ctx, SOURCE)
    if not terms:
        return SourceResult(name=SOURCE, ok=False,
                            error="no query terms: set scope.indications / "
                                  "scope.targets or sources.reporter.query_terms")

    # Schema first: rotate_terms persists the offset, and on a fresh
    # database the write was silently dropped because source_cursor did
    # not exist yet -- so run 1 always re-searched terms 1-N.
    landing.ensure_schema(ctx)

    # Rotate rather than truncate. This source exists to surface preclinical
    # mechanism work, and truncation meant NOT ONE of the 26 configured targets
    # -- TGF-beta, ALK5, CTGF, APOL1 -- had ever been searched.
    terms, _, _ = landing.rotate_terms(ctx, SOURCE, terms,
                                       int(cfg.get("max_terms", 6)))

    cursor = landing.get_cursor(ctx, SOURCE)
    cutoff = _cutoff(cursor, overlap_days, opts)
    broad_days = int(opts.get("broad_window_days", 7))
    broad_cutoff = (datetime.now(timezone.utc)
                    - timedelta(days=broad_days)).strftime("%Y-%m-%d")

    log.info("%s: %d term(s), FY %s, cutoff=%s (cursor=%s)",
             SOURCE, len(terms), fiscal_years, cutoff, cursor or "(none)")

    if ctx.dry_run:
        for t in terms:
            log.info("%s: would POST %s with search_text=%r", SOURCE, url, t)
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
                t_newest = _fetch_term(
                    ctx, session, url, term, fiscal_years, limit, max_pages,
                    offset_ceiling, broad_cutoff if term in broad else cutoff,
                    result, is_broad=term in broad)
                if t_newest and (newest is None or t_newest > newest):
                    newest = t_newest
            except DeadlineExceeded as e:
                errors.append(f"{term!r}: {e}")
                log.error("%s: deadline during %r", SOURCE, term)
                break
            except HttpFailure as e:
                # A 400 here usually means an include_fields name is wrong. The
                # server says which; surface it rather than swallowing it.
                detail = f"{term!r}: HTTP {e.status}: {e.body_excerpt[:200]}"
                errors.append(detail)
                log.error("%s: %s", SOURCE, detail)

    result.cursor_after = newest
    result.ok = result.records_seen > 0 or not errors
    result.error = " | ".join(errors) if errors else None

    if result.ok and newest:
        landing.set_cursor(ctx, SOURCE, "award_notice_date", newest,
                           "partial" if errors else "ok",
                           f"{len(terms)} terms, FY {fiscal_years}",
                           result.records_new)
        log.info("%s: cursor %s -> %s", SOURCE, cursor or "(none)", newest)
    elif not result.ok:
        log.warning("%s: cursor left at %s (run failed)", SOURCE, cursor)

    return result


def _fetch_term(ctx: RunContext, session: Session, url: str, term: str,
                fiscal_years: list[int], limit: int, max_pages: int,
                offset_ceiling: int, cutoff: str,
                result: SourceResult, is_broad: bool = False) -> str | None:
    log = ctx.logger
    offset = 0
    newest: str | None = None
    pages = 0
    total = None

    while pages < max_pages:
        if ctx.out_of_time():
            log.error("%s: budget exhausted mid-term %r", SOURCE, term)
            break

        body = {
            "criteria": {
                "fiscal_years": fiscal_years,
                "advanced_text_search": {"operator": "and",
                                          "search_field": "abstracttext",
                                          "search_text": term},
            },
            "include_fields": INCLUDE_FIELDS,
            "offset": offset, "limit": limit,
            "sort_field": "award_notice_date", "sort_order": "desc",
        }

        r = session.post_json(url, body)
        doc = r.json()
        records = doc.get(ENVELOPE_KEY) or []
        if not records:
            break

        if total is None:
            total = (doc.get("meta") or {}).get("total")

        pages += 1
        result.pages += 1

        dates = [d for d in (award_date(x) for x in records) if d]
        page_newest = max(dates) if dates else None
        page_oldest = min(dates) if dates else None
        if page_newest and (newest is None or page_newest > newest):
            newest = page_newest

        landed = landing.land_page(
            ctx, SOURCE, url, r.text, records, record_key,
            params={"body": body}, http_status=r.status,
            provenance=r.provenance, watermark_fn=award_date, ext="json")

        result.records_seen += landed.records_seen
        result.records_new += landed.records_new

        log.info("%s: %r offset=%d — %d projects (%d new, %d changed), "
                 "awards %s..%s of %s total",
                 SOURCE, term, offset, landed.records_seen, landed.records_new,
                 landed.records_changed, page_oldest, page_newest, total)

        # Watermark stop: sorted by award date descending, so once the oldest
        # award on this page predates the cutoff, the rest is already stored.
        if page_oldest and page_oldest < cutoff:
            log.info("%s: %r crossed cutoff %s — stopping", SOURCE, term, cutoff)
            break

        offset += limit
        if total is not None and offset >= total:
            break
        if offset >= offset_ceiling:
            log.warning("%s: %r hit the offset ceiling (%d). Slice by fiscal "
                        "year or institute instead of paging deeper.",
                        SOURCE, term, offset_ceiling)
            break
    else:
        log.warning("%s: %r hit the %d-page limit; more data remains",
                    SOURCE, term, max_pages)

    return newest


def _default_years() -> list[int]:
    """Current and previous US federal fiscal year.

    FY starts 1 October, so October-December fall in the NEXT fiscal year --
    the single most common off-by-one in year-over-year grant charts.
    """
    now = datetime.now(timezone.utc)
    fy = now.year + 1 if now.month >= 10 else now.year
    return [fy - 1, fy]


def _cutoff(cursor: str | None, overlap_days: int, opts: dict) -> str:
    if cursor:
        try:
            base = datetime.strptime(cursor[:10], "%Y-%m-%d")
        except ValueError:
            base = datetime.now(timezone.utc)
        return (base - timedelta(days=overlap_days)).strftime("%Y-%m-%d")
    days = int(opts.get("initial_lookback_days", 365))
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
