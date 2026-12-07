"""
textunits.py — deduplicate the text an NLP layer will read, and govern where it
may be sent.

THE MEASUREMENT THAT SHAPED THIS

Across every text field in the database: 3,527 rows holding 3,098 distinct
strings. 12% duplication overall, and 15% among grant abstracts, which are the
bulk of the corpus at 2 MB.

Crucially, 590 of the 591 duplicate groups are the SAME programme repeated
across fiscal years -- RePORTER returns the abstract again, unchanged, each
renewal. Sending those per-row means paying 15% extra forever AND getting 15%
of extractions as near-duplicates that look like corroborating evidence but are
one observation counted several times.

WHY THE HASH IS OVER RAW BYTES

Tested on the real corpus:

    unique, raw bytes          591
    unique, whitespace-normed  588   (+3)
    unique, also lowercased    587   (+4)

Normalizing buys three strings out of 591 and costs character offsets, because
a claim's char_start/char_end must index the string the model actually saw. Not
a trade worth making. Hash the raw text.

THREE TABLES, THREE JOBS

    text_unit       one row per DISTINCT string. Deduplication.
    text_ref        where that string appears. Many-to-many, so one abstract
                    shared by three fiscal years is one unit, three refs.
    text_processed  which model has seen which unit. Idempotency.

The third is the one that is easy to skip and painful to add later. Without it,
"has this been processed" has to be inferred from whether claims exist -- and a
unit that legitimately yielded NO claims then looks unprocessed forever and is
re-sent on every run. An empty result is a RESULT.

CLASSIFICATION IS A COLUMN, NOT A CONVENTION

Everything currently harvested is public: government registries and
company-issued releases. The column exists for what comes next, and it is
enforced in one place -- may_send_to_hosted() -- which fails CLOSED on anything
it does not recognise.

The realistic leak is not someone pasting a confidential deck into a prompt. It
is "summarize this paper and relate it to our programme" quietly pulling
internal context into a hosted request. A column the send path checks is the
only thing that catches that.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from datetime import datetime, timezone

from context import RunContext

log = logging.getLogger("biofetch")

PUBLIC_EXTERNAL = "public_external"
LICENSED_EXTERNAL = "licensed_external"
INTERNAL_CONFIDENTIAL = "internal_confidential"

# Only this may leave the machine. Anything else -- including an unrecognised
# value, including NULL -- is refused.
HOSTED_ALLOWED = {PUBLIC_EXTERNAL}

DDL = """
CREATE TABLE IF NOT EXISTS text_unit (
    text_sha256   TEXT PRIMARY KEY,      -- sha256 of the RAW string
    text          TEXT NOT NULL,
    n_chars       INTEGER,
    est_tokens    INTEGER,               -- chars/4, for budgeting only
    field         TEXT,                  -- abstract | title | eligibility | ...
    kind          TEXT,                  -- trial | grant | drug | article
    classification TEXT NOT NULL DEFAULT 'public_external',
    n_refs        INTEGER DEFAULT 0,     -- how many records share this string
    first_seen_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_tu_field ON text_unit(field);
CREATE INDEX IF NOT EXISTS ix_tu_class ON text_unit(classification);
CREATE INDEX IF NOT EXISTS ix_tu_kind  ON text_unit(kind);

-- Where a string appears. One abstract repeated across three fiscal years is
-- ONE unit and THREE refs, which is what makes the dedup lossless: you can
-- always get back to every record a claim should apply to.
CREATE TABLE IF NOT EXISTS text_ref (
    text_sha256 TEXT NOT NULL,
    subject_uri TEXT NOT NULL,           -- entity.uri, with optional #fragment
    field       TEXT NOT NULL,
    PRIMARY KEY (text_sha256, subject_uri, field)
);
CREATE INDEX IF NOT EXISTS ix_tref_uri ON text_ref(subject_uri);

-- The idempotency ledger. NOT dropped on rebuild: it records work that cost
-- money and time.
CREATE TABLE IF NOT EXISTS text_processed (
    text_sha256  TEXT NOT NULL,
    processed_by TEXT NOT NULL,          -- model name + VERSION
    processed_at TEXT NOT NULL,
    status       TEXT NOT NULL,          -- ok | empty | error | refused
    n_claims     INTEGER DEFAULT 0,
    detail       TEXT,
    PRIMARY KEY (text_sha256, processed_by)
);
CREATE INDEX IF NOT EXISTS ix_tp_by ON text_processed(processed_by);
"""

VIEWS = """
DROP VIEW IF EXISTS v_text_unit;
CREATE VIEW v_text_unit AS
SELECT u.text_sha256, u.kind, u.field, u.classification, u.n_chars,
       u.est_tokens, u.n_refs,
       SUBSTR(u.text, 1, 120)                               AS preview,
       (SELECT GROUP_CONCAT(r.subject_uri) FROM text_ref r
         WHERE r.text_sha256 = u.text_sha256)               AS subjects,
       (SELECT GROUP_CONCAT(DISTINCT p.processed_by) FROM text_processed p
         WHERE p.text_sha256 = u.text_sha256)               AS processed_by
FROM text_unit u;

-- What deduplication actually saved, per field.
DROP VIEW IF EXISTS v_text_savings;
CREATE VIEW v_text_savings AS
SELECT u.kind, u.field,
       COUNT(*)                          AS units,
       SUM(u.n_refs)                     AS occurrences,
       SUM(u.n_refs) - COUNT(*)          AS duplicates_avoided,
       SUM(u.est_tokens)                 AS tokens_once,
       SUM(u.est_tokens * u.n_refs)      AS tokens_if_naive
FROM text_unit u GROUP BY u.kind, u.field;
"""

# Where text lives. (kind, table, uri_expr, field_column, field_label)
#
# uri_expr must produce the SAME uri the entity table holds, so a claim about a
# text unit lands on a resolvable subject.
HARVEST = [
    ("grant", "nih_project",
     "'grant:' || core_project_num || ':' || fiscal_year",
     "abstract", "abstract"),
    ("grant", "nih_project",
     "'grant:' || core_project_num || ':' || fiscal_year",
     "project_title", "title"),
    ("trial", "trial", "'trial:' || nct_id", "official_title", "title"),
    ("trial", "trial", "'trial:' || nct_id", "brief_title", "brief_title"),
    ("trial", "trial_eligibility", "'trial:' || nct_id", "criteria",
     "eligibility"),
    ("trial", "trial_outcome", "'trial:' || nct_id", "description",
     "outcome_desc"),
    ("trial", "trial_result_outcome", "'trial:' || nct_id", "description",
     "result_desc"),
    ("article", "article", "'article:' || identity_key", "title", "title"),
    ("drug", "drug_application", "'drug:' || application_number",
     "pharm_class", "pharm_class"),
]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _table_exists(cx, t) -> bool:
    return cx.execute("SELECT 1 FROM sqlite_master WHERE type IN "
                      "('table','view') AND name=?", (t,)).fetchone() is not None


def ensure_schema(ctx: RunContext) -> None:
    with ctx.connect() as cx:
        cx.executescript(DDL)
        cx.commit()


def harvest(ctx: RunContext) -> dict[str, int]:
    """Collect every text field into deduplicated units.

    Safe to re-run: units are keyed by content hash, so a rebuild recreates
    exactly the same rows and text_processed stays valid. That is the same
    property that lets the entity table be rebuilt without orphaning claims.
    """
    ensure_schema(ctx)
    stats = {"units": 0, "refs": 0, "occurrences": 0}
    now = _utcnow()

    with ctx.connect() as cx:
        for kind, table, uri_expr, col, field in HARVEST:
            if not _table_exists(cx, table):
                continue
            cols = {c[1] for c in cx.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                continue
            rows = cx.execute(
                f"SELECT {uri_expr} AS uri, {col} AS txt FROM {table} "
                f"WHERE {col} IS NOT NULL AND LENGTH({col}) > 0").fetchall()
            for r in rows:
                txt = r["txt"]
                h = _sha(txt)
                cx.execute(
                    "INSERT OR IGNORE INTO text_unit(text_sha256, text, "
                    "n_chars, est_tokens, field, kind, classification, "
                    "first_seen_at) VALUES (?,?,?,?,?,?,?,?)",
                    (h, txt, len(txt), max(1, len(txt) // 4), field, kind,
                     classify(kind, field), now))
                stats["units"] += cx.total_changes and 0  # counted below
                cx.execute(
                    "INSERT OR IGNORE INTO text_ref(text_sha256, subject_uri, "
                    "field) VALUES (?,?,?)", (h, r["uri"], field))
                stats["occurrences"] += 1

        cx.execute("""UPDATE text_unit SET n_refs = (
            SELECT COUNT(*) FROM text_ref r
            WHERE r.text_sha256 = text_unit.text_sha256)""")
        stats["units"] = cx.execute("SELECT COUNT(*) FROM text_unit").fetchone()[0]
        stats["refs"] = cx.execute("SELECT COUNT(*) FROM text_ref").fetchone()[0]
        cx.executescript(VIEWS)
        cx.commit()

    saved = stats["refs"] - stats["units"]
    log.info("textunits: %d units from %d occurrences (%d duplicates avoided, "
             "%.0f%%)", stats["units"], stats["refs"], saved,
             100.0 * saved / stats["refs"] if stats["refs"] else 0)
    return stats


def classify(kind: str, field: str) -> str:
    """Default classification by provenance.

    Everything currently harvested comes from a government registry or a
    company-issued release, so it is public. This function is the single place
    that changes when internal documents arrive -- and it defaults to the
    PERMISSIVE value only because every current source genuinely is public. A
    new source must be classified here deliberately, not inherit public by
    accident.
    """
    return PUBLIC_EXTERNAL


def may_send_to_hosted(classification: str | None) -> bool:
    """Fail CLOSED. An unknown or missing classification is refused."""
    return classification in HOSTED_ALLOWED


class ClassificationError(RuntimeError):
    """Raised instead of sending text that must not leave the machine."""


def guard(units: list[dict]) -> list[dict]:
    """Refuse the whole batch if any unit is not sendable.

    Whole batch, not a silent filter: quietly dropping items would make a
    prompt that is missing context look like a prompt that found nothing, and
    the caller would never know the difference.
    """
    bad = [u for u in units if not may_send_to_hosted(u.get("classification"))]
    if bad:
        kinds = sorted({str(u.get("classification")) for u in bad})
        raise ClassificationError(
            f"{len(bad)} of {len(units)} text units are not sendable to a "
            f"hosted model (classification: {', '.join(kinds)}). Process these "
            f"locally, or reclassify deliberately -- this check fails closed.")
    return units


def mark_processed(ctx: RunContext, text_sha256: str, processed_by: str,
                   status: str = "ok", n_claims: int = 0,
                   detail: str | None = None) -> None:
    """Record that a model has seen this unit.

    `status='empty'` matters as much as 'ok'. A unit that yielded no claims has
    been processed; without recording that, it looks unprocessed forever and is
    re-sent on every run.
    """
    with ctx.connect() as cx:
        cx.execute(
            "INSERT OR REPLACE INTO text_processed(text_sha256, processed_by, "
            "processed_at, status, n_claims, detail) VALUES (?,?,?,?,?,?)",
            (text_sha256, processed_by, _utcnow(), status, n_claims, detail))
        cx.commit()


def pending(ctx: RunContext, processed_by: str, kind: str | None = None,
            field: str | None = None, topic: str | None = "core",
            max_chars: int | None = None, limit: int = 50) -> list[dict]:
    """Units this model version has not yet seen.

    Joining to entity via text_ref is what lets `topic` filter work: the text
    itself has no topic, but the records it belongs to do.
    """
    sql = """
        SELECT u.text_sha256, u.text, u.n_chars, u.est_tokens, u.kind,
               u.field, u.classification, u.n_refs,
               (SELECT GROUP_CONCAT(r.subject_uri) FROM text_ref r
                 WHERE r.text_sha256 = u.text_sha256) AS subjects
        FROM text_unit u
        WHERE NOT EXISTS (SELECT 1 FROM text_processed p
                          WHERE p.text_sha256 = u.text_sha256
                            AND p.processed_by = ?)"""
    params: list = [processed_by]
    if kind:
        sql += " AND u.kind = ?"; params.append(kind)
    if field:
        sql += " AND u.field = ?"; params.append(field)
    if max_chars:
        sql += " AND u.n_chars <= ?"; params.append(int(max_chars))
    if topic:
        sql += """ AND EXISTS (
            SELECT 1 FROM text_ref r JOIN entity e ON e.uri = r.subject_uri
            WHERE r.text_sha256 = u.text_sha256 AND e.topic = ?)"""
        params.append(topic)
    # Most-shared first: deduplication pays off most on the text that the
    # largest number of records point at.
    sql += " ORDER BY u.n_refs DESC, u.n_chars DESC, u.text_sha256 LIMIT ?"
    params.append(int(limit))

    with ctx.connect() as cx:
        return [dict(r) for r in cx.execute(sql, tuple(params))]


def savings(ctx: RunContext) -> list[dict]:
    with ctx.connect() as cx:
        if not _table_exists(cx, "v_text_savings"):
            return []
        return [dict(r) for r in cx.execute(
            "SELECT * FROM v_text_savings ORDER BY tokens_if_naive DESC")]
