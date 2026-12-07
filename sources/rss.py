"""
sources/rss.py — newswire and trade-press feeds.

The odd one out. Every other source is a queryable archive; a feed is a rolling
window of 10-50 items with no `?since=`, no archive endpoint and no total count.
**If the poller misses a window, those items are gone permanently.** So this
module cannot have a watermark, and instead maintains `feed_health` for gap
detection: if the oldest item still in the window is newer than our last
successful poll, items aged out unseen. That is the only completeness signal RSS
offers.

Five parser traps, all confirmed live 2026-09-01, all silent rather than loud:

  1. **Fierce wraps every `<title>` in an `<a>` tag.** `element.text` returns
     only the text BEFORE the first child, so it comes back None and items parse
     "successfully" with empty headlines. Hence text_of() / itertext().
  2. **GlobeNewswire repeats `<category>` three times.** A dict built with
     setdefault keeps the first and silently drops the rest, so repeated tags
     are collected as lists.
  3. **Fierce pubDate is `Sep 1, 2026 10:17am`** -- parsed by neither
     parsedate_to_datetime nor fromisoformat. Handled in dates.parse_timestamp,
     and timezone-naive, so it is resolved as US Eastern (assumption
     `fierce.naive_timestamp_timezone`).
  4. **`-0000` offsets parse to a NAIVE datetime**, and .astimezone() on a naive
     datetime applies the local machine's zone -- so the same feed would parse
     differently on a laptop and on a server.
  5. **Descriptions are HTML inside CDATA.** Tags must be stripped before entity
     matching or `<a href>` fragments wreck it.

Nothing is filtered at ingest. GlobeNewswire's "biotech" subject feed returned
all-sector, multi-language items (the top one was a Finnish bank, in Swedish),
and filtering at ingest is a decision you cannot undo. Every item is landed;
relevance tagging happens in normalize.

TWO KINDS OF FEED, AND THEY ARE NOT THE SAME PROBLEM
----------------------------------------------------

**Firehose feeds** send what they send. GlobeNewswire, Fierce, any plain
subject feed. There is no query parameter, so "search for kidney fibrosis" is
impossible and every item must be landed and scored locally. On live data that
meant 411 of 420 articles scored off-topic -- not a defect, just the cost of a
source that cannot be asked a question.

**Templated feeds** accept a search term IN THE URL. Google News, bioRxiv,
PubMed saved searches, Europe PMC. These behave like every other source in the
pipeline: they are queried by topic, they rotate through scope terms, and their
precision is high because the server did the filtering.

A feed declares which it is by whether its `url` contains `{term}`. Templated
feeds go through landing.search_terms() and landing.rotate_terms(), exactly
like ctgov and reporter, so a templated feed with 26 terms covers them across
runs rather than hammering the server once per term per morning.

USER-AGENT IS PER-FEED
----------------------

Both Fierce feeds returned HTTP 403 on 20 consecutive requests. The pipeline's
honest default User-Agent -- `biofetch/0.1 (contact@example.com)` -- is exactly
the shape bot protection blocks. Rather than changing it globally (it is
correct, and the APIs that matter want attribution), a feed may override it:

    [[sources.rss.feeds]]
    user_agent = "Mozilla/5.0 (...) Gecko/20100101 Firefox/130.0"

Worth being clear about what that is: presenting as a browser to a site that
chose to block non-browsers. For a public RSS feed polled once a day it is
unremarkable, but it IS a decision, so it lives visibly in config rather than
silently in code.
"""

from __future__ import annotations

import hashlib
import html as _html
import re
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

import dates
import landing
from context import RunContext, SourceResult
from http_client import Session, HttpFailure, DeadlineExceeded

SOURCE = "rss"

TAG_RE = re.compile(r"<[^>]+>")
TRACKING = {"utm_source", "utm_medium", "utm_campaign", "utm_term",
            "utm_content", "ref", "src", "fbclid", "gclid", "mc_cid", "mc_eid"}

# Tags that legitimately repeat within one item and must be kept as lists.
MULTI_TAGS = {"category", "subject", "enclosure"}

FEED_HEALTH_DDL = """
CREATE TABLE IF NOT EXISTS feed_health (
    feed              TEXT PRIMARY KEY,
    kind              TEXT,
    last_poll_at      TEXT,
    last_run_id       INTEGER,
    items_seen        INTEGER,
    items_new         INTEGER,
    oldest_in_window  TEXT,
    newest_in_window  TEXT,
    gap_suspected     INTEGER DEFAULT 0,
    consecutive_empty INTEGER DEFAULT 0,
    last_error        TEXT
);
"""


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------

def local(tag: str) -> str:
    """'{http://www.w3.org/2005/Atom}title' -> 'title'. Namespace-agnostic, so
    the same code handles RSS 2.0, RSS 1.0/RDF and Atom."""
    return tag.split("}", 1)[-1]


def text_of(el) -> str | None:
    """Full text INCLUDING nested elements.

    element.text is the text before the first CHILD, not the text of the
    element. Fierce wraps titles in <a>, so .text is None there.
    """
    if el is None:
        return None
    return "".join(el.itertext()).strip() or None


def strip_html(raw: str | None) -> str | None:
    if not raw:
        return None
    return re.sub(r"\s+", " ", TAG_RE.sub(" ", _html.unescape(raw))).strip() or None


def canonical_url(u: str | None) -> str | None:
    """Drop tracking parameters, so the same article fetched twice hashes the
    same way."""
    if not u:
        return None
    p = urllib.parse.urlsplit(u.strip())
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query) if k not in TRACKING]
    return urllib.parse.urlunsplit(
        (p.scheme, p.netloc, p.path, urllib.parse.urlencode(q), ""))


def parse_feed(xml_text: str, feed_name: str, kind: str,
               logger) -> list[dict[str, Any]]:
    root = ET.fromstring(xml_text)
    entries = [e for e in root.iter() if local(e.tag) in ("item", "entry")]
    items: list[dict[str, Any]] = []

    for it in entries:
        fields: dict[str, Any] = {}
        for child in it:
            name = local(child.tag)
            if name == "link" and not (child.text or "").strip():
                fields.setdefault("link", child.get("href"))   # Atom style
            elif name in MULTI_TAGS:
                fields.setdefault(name, []).append(text_of(child))
            else:
                fields.setdefault(name, text_of(child))

        raw_date = (fields.get("pubDate") or fields.get("published")
                    or fields.get("updated") or fields.get("date"))
        ts = dates.parse_timestamp(raw_date)
        link = fields.get("link")
        canon = canonical_url(link)
        title = fields.get("title")
        desc = strip_html(fields.get("description") or fields.get("summary")
                          or fields.get("encoded") or fields.get("content"))

        items.append({
            "feed": feed_name,
            "feed_kind": kind,                 # wire | trade
            "title": title,
            "link": link,
            "canonical_url": canon,
            "guid": fields.get("guid") or fields.get("id"),
            "categories": fields.get("category") or [],
            "creator": fields.get("creator") or fields.get("author"),
            "language": fields.get("language"),
            "description": desc,
            # raw beside parsed, always -- the timezone is an assumption
            "published_raw": ts.raw,
            "published_utc": ts.utc,
            "published_tz_source": ts.tz_source,
            "identity_key": hashlib.sha256(
                (canon or fields.get("guid") or title or "").encode("utf-8")
            ).hexdigest(),
        })

    bad = [i for i in items if not i["title"] or not i["link"]]
    if bad:
        logger.warning("%s/%s: %d of %d items missing title or link -- the feed "
                       "shape may have changed", SOURCE, feed_name, len(bad),
                       len(items))
    undated = [i for i in items if not i["published_utc"]]
    if undated:
        logger.warning("%s/%s: %d of %d items with unparseable dates: %s",
                       SOURCE, feed_name, len(undated), len(items),
                       [i["published_raw"] for i in undated[:3]])
    return items


def identity(rec: dict) -> str | None:
    """RSS has no publisher-assigned identifier, so one is derived from the
    canonical URL."""
    return rec.get("identity_key")


def published(rec: dict) -> str | None:
    return rec.get("published_utc")


# ---------------------------------------------------------------------------
# fetch
# ---------------------------------------------------------------------------

def expand_feeds(ctx: RunContext, feeds: list[dict]) -> list[dict]:
    """Turn templated feeds into one concrete feed per query term.

    A feed whose url contains {term} is queryable, so it joins the same term
    rotation every other source uses -- 26 terms at 6 per run, cycling. Without
    rotation a templated feed would fire 26 requests every morning at one
    server, which is both rude and slow.
    """
    out: list[dict] = []
    terms, broad = landing.search_terms(ctx, SOURCE)
    per_run = int(ctx.source_config(SOURCE).get("max_terms", 4))
    rotated, _, _ = landing.rotate_terms(ctx, SOURCE, terms, per_run) \
        if terms else ([], 0, 0)

    for f in feeds:
        if "{term}" not in (f.get("url") or ""):
            out.append(f)
            continue
        if not rotated:
            ctx.logger.warning("%s: %s is templated but no query terms are "
                               "configured; skipping", SOURCE, f["name"])
            continue
        for t in rotated:
            g = dict(f)
            g["query_term"] = t
            g["url"] = f["url"].replace("{term}", urllib.parse.quote(t))
            # One feed_health row per (feed, term): a template that returns
            # nothing for "Alport syndrome" but plenty for "renal fibrosis" is
            # healthy, and a single row would average that away.
            g["name"] = f"{f['name']}:{t.replace(' ', '_')[:28]}"
            out.append(g)
    return out


def fetch(ctx: RunContext) -> SourceResult:
    cfg = ctx.source_config(SOURCE)
    log = ctx.logger
    configured = cfg.get("feeds") or []

    if not configured:
        return SourceResult(name=SOURCE, ok=False,
                            error="no feeds configured under [[sources.rss.feeds]]")

    landing.ensure_schema(ctx)
    # Per-feed enabled, so a feed can be parked without deleting its config
    # (and losing the url, the UA that worked, and the reason).
    off = [f["name"] for f in configured if not f.get("enabled", True)]
    configured = [f for f in configured if f.get("enabled", True)]
    if off:
        log.info("%s: %d feed(s) disabled in config: %s",
                 SOURCE, len(off), ", ".join(off))
    feeds = expand_feeds(ctx, configured)

    n_templated = sum(1 for f in feeds if f.get("query_term"))
    log.info("%s: %d feed(s) -> %d request(s) (%d firehose, %d templated): %s",
             SOURCE, len(configured), len(feeds),
             len(feeds) - n_templated, n_templated,
             ", ".join(f"{f['name']}({f.get('kind','?')})" for f in feeds[:6]))

    if ctx.dry_run:
        for f in feeds:
            log.info("%s: would GET %s", SOURCE, f["url"])
        return SourceResult(name=SOURCE, ok=True, notes="dry run")

    landing.ensure_schema(ctx)
    with ctx.connect() as cx:
        cx.executescript(FEED_HEALTH_DDL)
        cx.commit()

    result = SourceResult(name=SOURCE, provenance="live")
    errors: list[str] = []
    gaps: list[str] = []

    with Session(ctx, SOURCE) as session:
        for feed in feeds:
            name, url = feed["name"], feed["url"]
            kind = feed.get("kind", "unknown")
            if ctx.out_of_time():
                errors.append(f"{name}: run budget exhausted")
                log.error("%s: %s", SOURCE, errors[-1])
                break
            try:
                gap = _fetch_feed(ctx, session, name, url, kind, result,
                                  headers=_feed_headers(feed),
                                  query_term=feed.get("query_term"))
                if gap:
                    gaps.append(name)
            except (HttpFailure, DeadlineExceeded) as e:
                msg = f"{name}: {type(e).__name__}: {str(e)[:150]}"
                errors.append(msg)
                log.error("%s: %s", SOURCE, msg)
                _record_health(ctx, name, kind, 0, 0, None, None, 0, str(e)[:200])
            except ET.ParseError as e:
                msg = f"{name}: not parseable XML: {e}"
                errors.append(msg)
                log.error("%s: %s", SOURCE, msg)
                _record_health(ctx, name, kind, 0, 0, None, None, 0, str(e)[:200])

    if gaps:
        # Not an error -- a measurement. Items aged out before we polled, and
        # they cannot be recovered. Poll more often.
        log.warning("%s: GAP SUSPECTED on %s -- items aged out of the window "
                    "before this poll. Increase poll frequency.",
                    SOURCE, ", ".join(gaps))
        result.notes = f"gap suspected: {', '.join(gaps)}"

    result.ok = result.records_seen > 0 or not errors
    result.error = " | ".join(errors) if errors else None
    # No cursor: a feed cannot be re-queried from a point in time.
    result.cursor_after = None
    return result


def _feed_headers(feed: dict) -> dict[str, str] | None:
    """Per-feed header overrides, chiefly User-Agent.

    Fierce returned 403 on every request with the pipeline's default agent.
    Overriding it per feed keeps the honest attribution on the APIs that want
    it (ClinicalTrials.gov, SEC, NIH all do) while letting one blocked feed
    present differently.
    """
    h: dict[str, str] = {}
    if feed.get("user_agent"):
        h["User-Agent"] = feed["user_agent"]
    h.update(feed.get("headers") or {})
    # Some CDNs reject a request with no Accept header as non-browser traffic.
    h.setdefault("Accept", "application/rss+xml, application/xml, text/xml, */*")
    return h or None


def _fetch_feed(ctx: RunContext, session: Session, name: str, url: str,
                kind: str, result: SourceResult,
                headers: dict | None = None,
                query_term: str | None = None) -> bool:
    log = ctx.logger
    r = session.get(url, headers=headers)
    items = parse_feed(r.text, name, kind, log)
    if not items:
        log.warning("%s/%s: feed returned no items. A 200 with zero items is "
                    "the signature of a moved or retired feed.", SOURCE, name)
        _record_health(ctx, name, kind, 0, 0, None, None, 0, "empty feed")
        return False

    # The term that found it travels with the record, so a reviewer can tell a
    # templated hit from a firehose item that happened to match locally.
    if query_term:
        for i in items:
            i["query_term"] = query_term

    landed = landing.land_page(
        ctx, f"rss_{name}", url, r.text, items, identity,
        params={"feed": name, "kind": kind, "query_term": query_term},
        http_status=r.status, provenance=r.provenance,
        watermark_fn=published, ext="xml")

    result.pages += 1
    result.records_seen += landed.records_seen
    result.records_new += landed.records_new

    stamps = sorted(i["published_utc"] for i in items if i["published_utc"])
    oldest = stamps[0] if stamps else None
    newest = stamps[-1] if stamps else None

    gap = _record_health(ctx, name, kind, landed.records_seen,
                         landed.records_new, oldest, newest, 0, None)

    log.info("%s/%s: %d items (%d new), window %s..%s%s",
             SOURCE, name, landed.records_seen, landed.records_new,
             oldest, newest, "  GAP SUSPECTED" if gap else "")
    return gap


def _record_health(ctx: RunContext, feed: str, kind: str, seen: int, new: int,
                   oldest: str | None, newest: str | None, empty: int,
                   error: str | None) -> bool:
    """Update feed_health and decide whether a gap occurred.

    The gap test: if the OLDEST item still in the window is newer than our last
    successful poll, then items existed between those two points and have since
    aged out unseen. This is the closest RSS gets to a completeness guarantee.
    """
    gap = False
    with ctx.connect() as cx:
        prev = cx.execute("SELECT last_poll_at, consecutive_empty FROM feed_health "
                          "WHERE feed=?", (feed,)).fetchone()
        if prev and oldest and prev["last_poll_at"]:
            gap = oldest > prev["last_poll_at"]
        empties = ((prev["consecutive_empty"] if prev else 0) + 1) if seen == 0 else 0
        cx.execute(
            "INSERT INTO feed_health(feed, kind, last_poll_at, last_run_id, "
            "items_seen, items_new, oldest_in_window, newest_in_window, "
            "gap_suspected, consecutive_empty, last_error) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(feed) DO UPDATE SET kind=excluded.kind, "
            "last_poll_at=excluded.last_poll_at, last_run_id=excluded.last_run_id, "
            "items_seen=excluded.items_seen, items_new=excluded.items_new, "
            "oldest_in_window=excluded.oldest_in_window, "
            "newest_in_window=excluded.newest_in_window, "
            "gap_suspected=excluded.gap_suspected, "
            "consecutive_empty=excluded.consecutive_empty, "
            "last_error=excluded.last_error",
            (feed, kind, landing._utcnow(), ctx.run_id, seen, new, oldest,
             newest, int(gap), empties, error))
        cx.commit()
    return gap
