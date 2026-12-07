"""
sources/openfda.py — openFDA drugsfda endpoint.

Confirmed live 2026-09-01 by probe_apis.py:

  * Envelope is `results`; totals in `meta.results.total`; FDA's own data
    freshness in `meta.last_updated`.
  * Identifier is `application_number` at the TOP level (unlike
    ClinicalTrials.gov, where it sits three levels down).
  * Pagination is `limit` + `skip`, with a ceiling around 25,000. Past it you
    must slice the query rather than page deeper.
  * Dates are `YYYYMMDD` strings, consistently.
  * Nesting is lists inside lists: `submissions[]`, `products[]`, and
    `products[].active_ingredients[]`.

**The range-syntax trap.** openFDA range queries are `field:[A TO B]` with a
plain SPACE. Writing `+TO+` makes urlencode escape the plus to %2B, the server
receives literal plus signs, and it returns HTTP 500 with a parse_exception.
Recorded as assumption `openfda.range_syntax`.

Delta strategy differs from ClinicalTrials.gov. There is no reliable
sort-by-last-updated, so the date range IS the delta mechanism: each run queries
[cursor - overlap, today] on submissions.submission_status_date and pages
through the whole window. The cursor stores the end of the window last covered.

**Topic scoping.** drugsfda has NO indication field -- you cannot ask it for
kidney disease. A date-range-only query therefore pulls the entire FDA
submission firehose: a live run landed 324 applications of which 320 were
off-topic, the top sponsors being Hikma, Apotex, Sandoz and Aurobindo. Generic
manufacturers.

So the topic has to enter through the only fields that carry it: substance and
class names. The query is built from scope.molecules (generic and brand name)
and, optionally, a pharmacologic class clause. That makes this source's RECALL
entirely dependent on the molecule list -- a molecule not listed is a molecule
not seen. It is the one source where the config list is not a filter but the
search itself.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import landing
from context import RunContext, SourceResult
from http_client import Session, HttpFailure, DeadlineExceeded

SOURCE = "openfda"

ENVELOPE_KEY = "results"
ID_FIELD = "application_number"
DATE_FIELD = "submissions.submission_status_date"


def application_number(rec: dict) -> str | None:
    return rec.get(ID_FIELD)


def max_submission_date(rec: dict) -> str | None:
    """Latest submission_status_date in a record, as YYYYMMDD.

    An application has many submissions; the newest one is what makes the
    record current.
    """
    dates = [s.get("submission_status_date")
             for s in (rec.get("submissions") or [])
             if isinstance(s, dict) and s.get("submission_status_date")]
    return max(dates) if dates else None


def fetch(ctx: RunContext) -> SourceResult:
    cfg = ctx.source_config(SOURCE)
    opts = ctx.fetch_opts
    log = ctx.logger

    url = cfg["url"]
    api_key = cfg.get("api_key") or None          # optional; raises rate limits
    limit = int(cfg.get("page_size", opts.get("page_size", 100)))
    max_pages = int(cfg.get("max_pages", opts.get("max_pages_per_source", 20)))
    skip_ceiling = int(cfg.get("skip_ceiling", 25000))
    overlap_days = int(opts.get("lookback_overlap_days", 2))
    extra = (cfg.get("search_extra") or "").strip()
    date_scoped = bool(cfg.get("date_scoped", True))

    cursor = landing.get_cursor(ctx, SOURCE)
    start, end = _window(cursor, overlap_days, opts)

    topic = _topic_clause(ctx, cfg)
    if not topic and not extra:
        # Refuse rather than quietly pull the whole firehose. This is the
        # failure mode that landed 320 off-topic applications.
        return SourceResult(
            name=SOURCE, ok=False,
            error="no topic terms: drugsfda has no indication field, so a "
                  "date-only query returns every FDA submission in the window "
                  "(a live run: 320 of 324 off-topic). Set scope.molecules, or "
                  "sources.openfda.search_extra, or date_scoped=false with an "
                  "explicit search_extra.")

    # A PLAIN SPACE around TO. See the module docstring.
    clauses = []
    if date_scoped:
        clauses.append(f"{DATE_FIELD}:[{start} TO {end}]")
    if topic:
        clauses.append(topic)
    if extra:
        clauses.append(f"({extra})")
    search = " AND ".join(f"({c})" for c in clauses)

    log.info("%s: window %s..%s (cursor=%s), limit=%d max_pages=%d",
             SOURCE, start, end, cursor or "(none)", limit, max_pages)
    log.info("%s: search=%s", SOURCE, search[:300])

    if ctx.dry_run:
        log.info("%s: would GET %s?search=%s&limit=%d", SOURCE, url, search, limit)
        return SourceResult(name=SOURCE, ok=True, notes="dry run",
                            cursor_before=cursor)

    landing.ensure_schema(ctx)
    result = SourceResult(name=SOURCE, cursor_before=cursor, provenance="live")
    newest = None
    skip = 0
    total = None
    errors: list[str] = []

    try:
        with Session(ctx, SOURCE) as session:
            while result.pages < max_pages:
                if ctx.out_of_time():
                    errors.append("run budget exhausted mid-fetch")
                    log.error("%s: %s", SOURCE, errors[-1])
                    break

                params: dict[str, Any] = {"search": search, "limit": limit,
                                          "skip": skip}
                if api_key:
                    params["api_key"] = api_key

                try:
                    r = session.get(url, params=params)
                except HttpFailure as e:
                    # openFDA answers "no matches" with 404 rather than an empty
                    # list. That is a successful empty result, not a failure.
                    if e.status == 404 and result.pages == 0:
                        log.info("%s: no applications in %s..%s (404 = no matches)",
                                 SOURCE, start, end)
                        break
                    raise

                doc = r.json()
                records = doc.get(ENVELOPE_KEY) or []
                if not records:
                    break

                if total is None:
                    total = (doc.get("meta", {}).get("results", {}) or {}).get("total")
                    log.info("%s: %s matching applications, data last updated %s",
                             SOURCE, total,
                             doc.get("meta", {}).get("last_updated"))

                landed = landing.land_page(
                    ctx, SOURCE, url, r.text, records, application_number,
                    params={k: v for k, v in params.items() if k != "api_key"},
                    http_status=r.status, provenance=r.provenance,
                    watermark_fn=max_submission_date, ext="json")

                result.pages += 1
                result.records_seen += landed.records_seen
                result.records_new += landed.records_new
                if landed.max_watermark and (newest is None
                                             or landed.max_watermark > newest):
                    newest = landed.max_watermark

                log.info("%s: skip=%d — %d applications (%d new, %d changed)",
                         SOURCE, skip, landed.records_seen, landed.records_new,
                         landed.records_changed)

                skip += limit
                if total is not None and skip >= total:
                    break
                if skip >= skip_ceiling:
                    errors.append(
                        f"hit the skip ceiling ({skip_ceiling}); slice the query "
                        "by a narrower date window instead of paging deeper")
                    log.warning("%s: %s", SOURCE, errors[-1])
                    break
            else:
                log.warning("%s: hit the %d-page limit; more data remains",
                            SOURCE, max_pages)

    except DeadlineExceeded as e:
        errors.append(str(e))
        log.error("%s: deadline: %s", SOURCE, e)
    except HttpFailure as e:
        errors.append(f"HTTP {e.status}: {e.body_excerpt[:200]}")
        log.error("%s: %s", SOURCE, errors[-1])

    result.ok = not errors
    result.error = " | ".join(errors) if errors else None

    # The cursor is the end of the window we covered, not the newest record
    # seen -- a window can legitimately contain nothing.
    result.cursor_after = end if result.ok else cursor
    if result.ok:
        landing.set_cursor(ctx, SOURCE, DATE_FIELD, end, "ok",
                           f"window {start}..{end}, newest submission {newest}",
                           result.records_new)
        log.info("%s: cursor %s -> %s", SOURCE, cursor or "(none)", end)
    else:
        log.warning("%s: cursor left at %s (run failed)", SOURCE, cursor)

    return result


# Fields that actually carry the topic. drugsfda has no indication, so a drug
# is on-topic only if we can name it or its class.
TOPIC_FIELDS = ["openfda.generic_name", "openfda.brand_name",
                "openfda.substance_name"]


def _topic_clause(ctx: RunContext, cfg: dict) -> str:
    """Build (field:"mol" OR field:"mol" ...) from scope.molecules.

    Quoted for phrase matching: unquoted multi-word names would match each word
    separately. Limited in length because openFDA rejects very long queries.
    """
    mols = [m.strip() for m in (cfg.get("molecules")
                                or ctx.scope.get("molecules")
                                or ctx.scope.get("drugs") or []) if m.strip()]
    if not mols:
        return ""
    max_terms = int(cfg.get("max_molecules", 25))
    if len(mols) > max_terms:
        ctx.logger.info("%s: %d molecules configured, using the first %d "
                        "(raise sources.openfda.max_molecules)",
                        SOURCE, len(mols), max_terms)
        mols = mols[:max_terms]
    fields = cfg.get("topic_fields") or TOPIC_FIELDS
    ors = [f'{f}:"{m}"' for m in mols for f in fields]
    return " OR ".join(ors)


def _window(cursor: str | None, overlap_days: int,
            opts: dict) -> tuple[str, str]:
    """The YYYYMMDD range to query. Overlaps the cursor by a few days because
    FDA backfills submissions after the fact; content hashing discards the
    duplicates that re-reads."""
    today = datetime.now(timezone.utc)
    if cursor:
        try:
            base = datetime.strptime(cursor[:8], "%Y%m%d")
        except ValueError:
            base = today - timedelta(days=int(opts.get("initial_lookback_days", 365)))
        start = base - timedelta(days=overlap_days)
    else:
        start = today - timedelta(days=int(opts.get("initial_lookback_days", 365)))
    return start.strftime("%Y%m%d"), today.strftime("%Y%m%d")
