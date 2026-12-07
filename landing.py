"""
landing.py — where fetched data comes to rest, and the only module that writes
the raw layer.

Three responsibilities:

  1. **Archive.** Every HTTP response is written to disk as a file under
     data/raw/YYYY/MM/DD/<source>/ before anything else happens. The raw
     archive is the one thing in this system that cannot be re-created, so it
     lives as plain files that survive DB corruption, a botched migration, and
     any bug of mine.

  2. **Land.** Records are split out of the response and stored with two
     identity columns: `natural_key` (which record this is) and
     `content_sha256` (whether it changed). Same key + different hash = the
     record changed, which gives version history and change detection for free.

  3. **Remember.** Cursors, so tomorrow's run only touches the changed tail.
     And an `assumption` table, so every guess this pipeline makes is written
     down where it can be audited rather than buried in a comment.

Ordering rule: **file first, then row.** A file with no row is a harmless
orphan you can detect and clean up. A row pointing at a missing file is broken
data.
"""

from __future__ import annotations

import hashlib
import json
import re
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from context import RunContext

log = logging.getLogger("biofetch")


# ===========================================================================
# Schema
# ===========================================================================

DDL = """
-- One row per HTTP response. `raw_path` points at the archived file; the body
-- is deliberately NOT duplicated into the database.
CREATE TABLE IF NOT EXISTS raw_page (
    page_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id         INTEGER,
    source         TEXT    NOT NULL,
    url            TEXT    NOT NULL,
    request_params TEXT,
    http_status    INTEGER,
    fetched_at     TEXT    NOT NULL,
    content_sha256 TEXT    NOT NULL,
    n_records      INTEGER,
    n_bytes        INTEGER,
    raw_path       TEXT    NOT NULL,
    provenance     TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_page_hash
    ON raw_page(source, content_sha256);
CREATE INDEX IF NOT EXISTS ix_page_run ON raw_page(run_id, source);

-- One row per logical record. Content-addressed: the same record fetched twice
-- stores once and bumps n_observations; a CHANGED record stores a new row, so
-- both versions survive and the diff between them is the event.
CREATE TABLE IF NOT EXISTS raw_record (
    record_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    source         TEXT    NOT NULL,
    natural_key    TEXT,
    content_sha256 TEXT    NOT NULL,
    first_page_id  INTEGER REFERENCES raw_page(page_id),
    first_seen_at  TEXT    NOT NULL,
    last_seen_at   TEXT    NOT NULL,
    n_observations INTEGER NOT NULL DEFAULT 1,
    watermark_value TEXT,
    payload        TEXT    NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_record_hash
    ON raw_record(source, content_sha256);
CREATE INDEX IF NOT EXISTS ix_record_key ON raw_record(source, natural_key);

-- Same natural key, more than one content hash = the record changed over time.
CREATE VIEW IF NOT EXISTS record_versions AS
SELECT source, natural_key, COUNT(*) AS n_versions,
       MIN(first_seen_at) AS first_version,
       MAX(first_seen_at) AS latest_version
FROM   raw_record
WHERE  natural_key IS NOT NULL
GROUP  BY source, natural_key
HAVING COUNT(*) > 1;

-- Where each source got to. Written only after a source succeeds, so a crash
-- redoes work rather than losing an invisible gap.
CREATE TABLE IF NOT EXISTS source_cursor (
    source          TEXT PRIMARY KEY,
    watermark_field TEXT,
    watermark_value TEXT,
    last_run_id     INTEGER,
    last_run_at     TEXT,
    last_status     TEXT,
    note            TEXT,
    total_records   INTEGER DEFAULT 0,
    -- Where the term rotation got to. A source with more query terms than it
    -- can afford per run works through them across successive runs instead of
    -- searching the first N forever. See landing.rotate_terms().
    term_offset     INTEGER DEFAULT 0
);

-- Every guess this pipeline makes, written down. An assumption that lives only
-- in a code comment is one nobody will find when it turns out to be wrong.
CREATE TABLE IF NOT EXISTS assumption (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    rationale   TEXT NOT NULL,
    applies_to  TEXT,
    consequence TEXT,          -- what breaks if this is wrong
    status      TEXT NOT NULL, -- assumed | verified | rejected
    decided_at  TEXT NOT NULL,
    reviewed_at TEXT
);
"""


# ===========================================================================
# The assumptions register
# ===========================================================================

# Seeded on every run. Editing an entry here updates the row; the decision and
# its rationale therefore live in version control AND in the database, and
# `SELECT * FROM assumption WHERE status='assumed'` is the list of things that
# could quietly be wrong.
SEED_ASSUMPTIONS: list[dict[str, str]] = [
    {
        "key": "fierce.naive_timestamp_timezone",
        "value": "America/New_York",
        "rationale":
            "Fierce Pharma and Fierce Biotech stamp items as 'Sep 1, 2026 "
            "10:17am' with no timezone or offset. Fierce is US-based trade "
            "press, so publication times are almost certainly US Eastern. The "
            "raw string is stored alongside the parsed UTC value, so this can "
            "be reinterpreted later without refetching.",
        "applies_to": "sources.rss (fiercepharma, fiercebiotech); "
                      "dates.parse_timestamp",
        "consequence":
            "A wrong timezone shifts every Fierce timestamp by 4-5 hours, "
            "which corrupts the wire-vs-trade latency measurement and can put "
            "an article BEFORE the wire release it reports on. Detect it by "
            "checking for negative lead times in the latency query.",
        "status": "assumed",
    },
    {
        "key": "dates.partial_padding",
        "value": "pad for sorting, never present without precision",
        "rationale":
            "ClinicalTrials.gov returns YYYY, YYYY-MM and YYYY-MM-DD in the "
            "same field, sometimes within one record. Values are padded to a "
            "full ISO date so lexical sorting works, and the true precision is "
            "stored in a sibling column.",
        "applies_to": "dates.parse_partial; all *_precision columns",
        "consequence":
            "Presenting a padded value without its precision reports "
            "false schedule slips: a trial listing '2026' completion looks "
            "eleven months early against an actual '2026-11'.",
        "status": "verified",
    },
    {
        "key": "openfda.range_syntax",
        "value": "space, not +TO+",
        "rationale":
            "openFDA range queries use 'field:[A TO B]'. Writing '+TO+' in the "
            "parameter value makes urlencode escape the plus to %2B, so the "
            "server receives literal plus signs and returns HTTP 500 with a "
            "parse_exception. Confirmed live on 2026-09-01.",
        "applies_to": "sources.openfda",
        "consequence": "Every openFDA query fails with a 500.",
        "status": "verified",
    },
    {
        "key": "ctgov.query_cond_expansion",
        "value": "semantic expansion; recall broad, precision low",
        "rationale":
            "query.cond expands via MeSH: searching 'renal fibrosis' returned "
            "238 studies, the top hit being acute kidney injury in cirrhosis "
            "with no fibrosis term anywhere in the record. The expansion is "
            "visible in derivedSection.conditionBrowseModule.",
        "applies_to": "sources.ctgov",
        "consequence":
            "Treating query.cond as an exact filter overstates relevance. Land "
            "everything the query returns and score relevance locally.",
        "status": "verified",
    },
    {
        "key": "reporter.record_identity",
        "value": "(core_project_num, fiscal_year)",
        "rationale":
            "project_num encodes fiscal year and amendment "
            "('2R01DK117913-06A1'); core_project_num is the stable program "
            "('R01DK117913'). Confirmed live.",
        "applies_to": "sources.reporter",
        "consequence":
            "Counting project_num counts every renewal year as a separate "
            "grant, inflating any funding-momentum metric unevenly -- "
            "long-running programs inflate most.",
        "status": "verified",
    },
    {
        "key": "reporter.award_notice_date_tz",
        "value": "UTC",
        "rationale":
            "award_notice_date arrives as '2026-08-25T00:00:00' with no offset. "
            "The time component is always midnight, so it is a date rather than "
            "a timestamp and the zone is immaterial; treated as UTC.",
        "applies_to": "sources.reporter",
        "consequence": "At most a one-day boundary shift in date filtering.",
        "status": "assumed",
    },
]


def record_assumption(cx: sqlite3.Connection, a: dict[str, str]) -> None:
    cx.execute(
        "INSERT INTO assumption(key, value, rationale, applies_to, consequence, "
        "status, decided_at) VALUES (:key,:value,:rationale,:applies_to,"
        ":consequence,:status,:now) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
        "rationale=excluded.rationale, applies_to=excluded.applies_to, "
        "consequence=excluded.consequence, status=excluded.status",
        {**a, "now": _utcnow()})


def ensure_schema(ctx: RunContext) -> None:
    """Create the raw layer and refresh the assumptions register. Idempotent."""
    with ctx.connect() as cx:
        cx.executescript(DDL)
        for a in SEED_ASSUMPTIONS:
            a.setdefault("applies_to", "")
            a.setdefault("consequence", "")
            record_assumption(cx, a)
        cx.commit()
    log.debug("raw schema ensured; %d assumptions registered",
              len(SEED_ASSUMPTIONS))


# ===========================================================================
# Landing
# ===========================================================================

@dataclass
class LandResult:
    page_id: int | None = None
    raw_path: str | None = None
    records_seen: int = 0
    records_new: int = 0
    records_reobserved: int = 0
    records_changed: int = 0        # known key, new content = an event
    page_was_duplicate: bool = False
    max_watermark: str | None = None


def land_page(ctx: RunContext,
              source: str,
              url: str,
              body_text: str,
              records: Iterable[dict[str, Any]],
              key_fn: Callable[[dict], str | None],
              *,
              params: dict[str, Any] | None = None,
              http_status: int = 200,
              provenance: str = "live",
              watermark_fn: Callable[[dict], str | None] | None = None,
              hash_exclude: list[str] | None = None,
              ext: str = "json") -> LandResult:
    """Archive one response, then land its records.

    `key_fn` extracts the natural key. A callable rather than a dotted path
    because RSS has no identifier and must derive one by hashing a canonical URL.

    `watermark_fn` extracts the value the cursor tracks, so the caller doesn't
    have to walk the records twice.

    `hash_exclude` lists dotted paths to drop before hashing -- fields that
    change on every fetch without the record changing. See strip_paths().
    """
    res = LandResult()
    records = list(records)
    res.records_seen = len(records)

    page_hash = _sha256(body_text)
    raw_path = ctx.raw_path(source, page_hash, ext)

    # ---- file first --------------------------------------------------------
    if not raw_path.exists():
        tmp = raw_path.with_suffix(raw_path.suffix + ".tmp")
        tmp.write_text(body_text, encoding="utf-8")
        tmp.replace(raw_path)          # atomic: never a half-written archive
    res.raw_path = to_relative(raw_path)

    with ctx.connect() as cx:
        # ---- then the page row --------------------------------------------
        row = cx.execute("SELECT page_id FROM raw_page "
                         "WHERE source=? AND content_sha256=?",
                         (source, page_hash)).fetchone()
        if row:
            res.page_id = row["page_id"]
            res.page_was_duplicate = True
            log.debug("%s: identical page already stored (page_id=%s)",
                      source, res.page_id)
        else:
            cx.execute(
                "INSERT INTO raw_page(run_id, source, url, request_params, "
                "http_status, fetched_at, content_sha256, n_records, n_bytes, "
                "raw_path, provenance) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (ctx.run_id, source, url[:2000],
                 json.dumps(params, sort_keys=True) if params else None,
                 http_status, _utcnow(), page_hash, len(records),
                 len(body_text), to_relative(raw_path), provenance))
            res.page_id = cx.execute(
                "SELECT page_id FROM raw_page WHERE source=? AND content_sha256=?",
                (source, page_hash)).fetchone()["page_id"]

        # ---- then the records --------------------------------------------
        for rec in records:
            payload = json.dumps(rec, sort_keys=True, separators=(",", ":"))
            # Hash the meaningful part; store the whole thing.
            hashable = (json.dumps(strip_paths(rec, hash_exclude),
                                   sort_keys=True, separators=(",", ":"))
                        if hash_exclude else payload)
            rec_hash = _sha256(hashable)
            nkey = key_fn(rec)
            wm = watermark_fn(rec) if watermark_fn else None
            if wm and (res.max_watermark is None or wm > res.max_watermark):
                res.max_watermark = wm

            existing = cx.execute(
                "SELECT record_id FROM raw_record "
                "WHERE source=? AND content_sha256=?",
                (source, rec_hash)).fetchone()

            if existing:
                cx.execute("UPDATE raw_record SET last_seen_at=?, "
                           "n_observations=n_observations+1 WHERE record_id=?",
                           (_utcnow(), existing["record_id"]))
                res.records_reobserved += 1
                continue

            # New content. Is this a brand new record or a changed one?
            if nkey is not None:
                seen_before = cx.execute(
                    "SELECT 1 FROM raw_record WHERE source=? AND natural_key=? "
                    "LIMIT 1", (source, nkey)).fetchone()
                if seen_before:
                    res.records_changed += 1
                    log.info("%s: %s CHANGED (new version stored)", source, nkey)

            cx.execute(
                "INSERT INTO raw_record(source, natural_key, content_sha256, "
                "first_page_id, first_seen_at, last_seen_at, watermark_value, "
                "payload) VALUES (?,?,?,?,?,?,?,?)",
                (source, nkey, rec_hash, res.page_id, _utcnow(), _utcnow(),
                 wm, payload))
            res.records_new += 1

        cx.commit()

    log.info("%s: landed %d records (%d new, %d changed, %d already had) -> %s",
             source, res.records_seen, res.records_new, res.records_changed,
             res.records_reobserved, raw_path.name)
    return res


# ===========================================================================
# Cursors
# ===========================================================================

def get_cursor(ctx: RunContext, source: str) -> str | None:
    """The stored watermark, or None if there isn't one yet.

    Tolerates the table not existing. A source legitimately reads its cursor
    before deciding whether to do any work at all -- including on a dry run,
    which must not create tables -- and on the very first run against a fresh
    database that read would otherwise crash with "no such table". Returning
    None is exactly right there: no cursor means start from the initial
    lookback window.
    """
    try:
        with ctx.connect() as cx:
            row = cx.execute(
                "SELECT watermark_value FROM source_cursor WHERE source=?",
                (source,)).fetchone()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):
            log.debug("%s: no cursor table yet (fresh database)", source)
            return None
        raise
    return row["watermark_value"] if row and row["watermark_value"] else None


def set_cursor(ctx: RunContext, source: str, field: str, value: str | None,
               status: str, note: str = "", records: int = 0) -> None:
    """Advance the cursor. Call ONLY after the source has succeeded.

    The watermark never moves backwards: MAX() against the stored value guards
    against a partial run rewinding progress made by an earlier one.
    """
    with ctx.connect() as cx:
        cx.execute(
            "INSERT INTO source_cursor(source, watermark_field, watermark_value, "
            "last_run_id, last_run_at, last_status, note, total_records) "
            "VALUES (?,?,?,?,?,?,?,?) "
            "ON CONFLICT(source) DO UPDATE SET "
            "  watermark_field = excluded.watermark_field, "
            "  watermark_value = MAX(COALESCE(source_cursor.watermark_value,''), "
            "                        COALESCE(excluded.watermark_value,'')), "
            "  last_run_id     = excluded.last_run_id, "
            "  last_run_at     = excluded.last_run_at, "
            "  last_status     = excluded.last_status, "
            "  note            = excluded.note, "
            "  total_records   = source_cursor.total_records + excluded.total_records",
            (source, field, value or "", ctx.run_id, _utcnow(), status, note,
             records))
        cx.commit()


# ===========================================================================
# Helpers
# ===========================================================================

def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def strip_paths(obj: Any, paths: list[str]) -> Any:
    """Return a copy of obj with the given dotted paths removed.

    Used to compute the content hash over the MEANINGFUL part of a record.
    Some fields change on every fetch without the record itself changing, and
    hashing them turns every run into a flood of false "CHANGED" events:

      ctgov  derivedSection.miscInfoModule.versionHolder is a registry-wide
             date stamp. It ticks daily, so all 102 trials re-hashed every
             run -- 600 stored versions of 102 records, and trial_change
             empty because nothing real had moved.

      edgar  _score is the search engine's relevance for THAT QUERY. The same
             filing scored differently under "renal fibrosis" than under
             "glomerulosclerosis", so a filing found by two terms looked like
             it had changed.

    The full payload is still stored verbatim. Only the hash input is trimmed,
    so nothing is lost and change detection stops crying wolf.
    """
    if not paths:
        return obj
    import copy
    out = copy.deepcopy(obj)
    for path in paths:
        parts = path.split(".")
        cur = out
        for part in parts[:-1]:
            if not isinstance(cur, dict) or part not in cur:
                cur = None
                break
            cur = cur[part]
        if isinstance(cur, dict):
            cur.pop(parts[-1], None)
    return out


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def orphan_files(ctx: RunContext) -> list[Path]:
    """Archived files with no raw_page row. Harmless -- the file-before-row
    ordering makes these the expected residue of an interrupted run -- but
    worth listing so the archive can be reconciled."""
    # Compare RESOLVED paths. The database stores whatever string was current
    # when the row was written; comparing raw strings reports every file as an
    # orphan the moment raw_dir is expressed differently (relative vs absolute,
    # or with a different drive-letter case on Windows).
    with ctx.connect() as cx:
        known = set()
        for r in cx.execute("SELECT raw_path FROM raw_page"):
            try:
                p = archive_file(ctx, r["raw_path"])
                if p:
                    known.add(p)
            except OSError:
                pass
    on_disk = [p for p in ctx.raw_dir.rglob("*") if p.is_file()
               and not p.name.endswith(".tmp")]
    return [p for p in on_disk if p.resolve() not in known]



# ===========================================================================
# Archive paths
# ===========================================================================

# The archive layout is always YYYY/MM/DD/<source>/<hash>.<ext>. Matching that
# tail is how a legacy ABSOLUTE path gets converted, whatever prefix it carries
# and whichever separator -- which matters because this project has been run
# from both Windows and WSL against the same database, producing rows like
#     C:\Users\Drago\auto_run\data\raw\2026\09\01\ctgov\ab12.json
#     /mnt/c/Users/Drago/auto_run/data/raw/2026/09/01/ctgov/ab12.json
# for the SAME file. Whichever interpreter was running could not resolve the
# other's rows, so archive_intact reported 244 files missing while
# orphan_files reported 290 with no row -- largely the same files, counted
# from both ends.
# The month segment may be a number (09), a name (Sep) or both (09-Sep),
# because paths.month_format is configurable and a switch must not strand the
# archives written under the previous scheme. Accepting all three is one
# character of regex and removes a whole class of migration.
_MONTH = r"(?:\d{2}(?:-[A-Za-z]{3})?|[A-Za-z]{3})"
_ARCHIVE_TAIL = re.compile(
    rf"(\d{{4}})[/\\]({_MONTH})[/\\](\d{{2}})[/\\]([^/\\]+)[/\\]([^/\\]+)$")


def to_relative(path: str | Path) -> str:
    """Archive path as stored: relative to raw_dir, forward slashes.

    Platform-independent and survives moving the project directory, which an
    absolute path does not.
    """
    s = str(path).replace("\\", "/")
    m = _ARCHIVE_TAIL.search(s)
    if m:
        return "/".join(m.groups())
    return s.lstrip("/")


def archive_file(ctx: RunContext, stored: str | None) -> Path | None:
    """Resolve a stored raw_path to a real file on THIS machine.

    Accepts both the new relative form and the legacy absolute form, so the
    migration can be run whenever rather than being a hard cutover.
    """
    if not stored:
        return None
    rel = to_relative(stored)
    return (ctx.raw_dir / rel).resolve()


# ===========================================================================
# Term rotation
# ===========================================================================

def rotate_terms(ctx: RunContext, source: str, terms: list[str],
                 batch_size: int) -> tuple[list[str], int, int]:
    """Take the next batch of query terms, cycling across runs.

    One request per term per page, so the term count directly multiplies round
    trips -- which is why every source caps it. But capping by TRUNCATION means
    the terms after the cap are never searched at all. On the live pipeline
    that meant NIH RePORTER had 36 terms configured, searched 4, and had never
    once looked for TGF-beta, ALK5, CTGF or APOL1 -- the mechanism terms that
    are the entire reason that source exists.

    Rotating instead: run 1 takes terms 1-4, run 2 takes 5-8, and so on,
    wrapping at the end. Same cost per run, full coverage across a cycle. With
    a daily schedule and 36 terms at 4 per run, the whole list is covered every
    nine days, and the watermark means each term still only fetches its own
    delta.

    Returns (batch, offset_used, runs_to_complete_a_cycle).
    """
    if not terms:
        return [], 0, 0
    if batch_size <= 0 or batch_size >= len(terms):
        return terms, 0, 1

    offset = _get_term_offset(ctx, source) % len(terms)
    batch = [terms[(offset + i) % len(terms)] for i in range(batch_size)]
    _set_term_offset(ctx, source, (offset + batch_size) % len(terms))
    cycles = -(-len(terms) // batch_size)          # ceil
    ctx.logger.info(
        "%s: term rotation %d-%d of %d (%s) -- full cycle every %d runs",
        source, offset + 1, offset + batch_size, len(terms),
        ", ".join(t[:22] for t in batch), cycles)
    return batch, offset, cycles


def _get_term_offset(ctx: RunContext, source: str) -> int:
    try:
        with ctx.connect() as cx:
            row = cx.execute("SELECT term_offset FROM source_cursor WHERE source=?",
                             (source,)).fetchone()
        return int(row["term_offset"] or 0) if row else 0
    except sqlite3.OperationalError:
        return 0


def _set_term_offset(ctx: RunContext, source: str, offset: int) -> None:
    """Advance immediately, not at the end of the run.

    If the run dies mid-source the offset has still moved, so the next run
    tries DIFFERENT terms rather than retrying the ones that just failed. For
    rotation that is the behaviour you want: coverage over retry.
    """
    try:
        with ctx.connect() as cx:
            cx.execute(
                "INSERT INTO source_cursor(source, term_offset) VALUES (?,?) "
                "ON CONFLICT(source) DO UPDATE SET term_offset=excluded.term_offset",
                (source, offset))
            cx.commit()
    except sqlite3.OperationalError as e:
        ctx.logger.debug("could not store term offset: %s", e)


def search_terms(ctx: RunContext, source: str) -> tuple[list[str], set[str]]:
    """The terms this source should SEARCH, and which of them are broad.

    Returns (terms, broad_set). Config may override per source with
    sources.<name>.query_terms, in which case nothing is treated as broad.

    Searched vocabulary is deliberately separate from the matched vocabulary:
    kidney_terms and fibrosis_terms are substring STEMS for scoring ("nephro"
    never appears as a whole word) and would return zero hits on a phrase-search
    API. Breadth comes from more specific disease phrases plus a small set of
    broad words given their own short date window.
    """
    cfg = ctx.source_config(source)
    override = cfg.get("query_terms")
    if override:
        return list(override), set()
    scope = ctx.scope
    specific = [t for t in (scope.get("indications") or []) if t]
    specific += [t for t in (scope.get("query_extra") or []) if t]
    broad = [t for t in (scope.get("broad_terms") or []) if t]
    return specific + broad, set(broad)
