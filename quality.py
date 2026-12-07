"""
quality.py — null handling and data-quality issues, as declarations rather than
guesses.

A null rate on its own tells you nothing. `trial.why_stopped` is 91.6% null and
that is *correct* -- only terminated trials have a reason. `nih_project.org_uei`
is 1.2% null and that is worth looking at. The difference is not the number, it
is what we expected.

So every column that matters carries a declared expectation, and a check fires
only when reality contradicts the declaration:

    REQUIRED      must always be present; any null is an issue
    CONDITIONAL   required only when another column has a given value
    OPTIONAL      absence is normal; the rate is tracked, never flagged
    MEASURED      no expectation at all; recorded so trends are visible

Issues land in a `data_issue` table rather than the log, for the same reason
`assumption` and `run_check` are tables: "has this got worse since last week?"
is a SQL question, and a log file cannot answer it.

Severity decides what happens to the run:

    fatal   ingestion is corrupt            -> the run fails
    warn    suspicious, worth a look        -> recorded, run continues
    info    measurement over time           -> recorded
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from context import RunContext

log = logging.getLogger("biofetch")

REQUIRED, CONDITIONAL, OPTIONAL, MEASURED = (
    "required", "conditional", "optional", "measured")

DDL = """
CREATE TABLE IF NOT EXISTS data_issue (
    issue_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     INTEGER,
    detected_at TEXT NOT NULL,
    severity   TEXT NOT NULL,          -- fatal | warn | info
    scope      TEXT NOT NULL,          -- table.column, or a check name
    issue      TEXT NOT NULL,          -- short machine-ish label
    n_rows     INTEGER,
    pct        REAL,
    detail     TEXT,
    example    TEXT                    -- a row key, so it can be looked at
);
CREATE INDEX IF NOT EXISTS ix_issue_run   ON data_issue(run_id);
CREATE INDEX IF NOT EXISTS ix_issue_scope ON data_issue(scope, issue);

-- Trend view: is a given issue getting worse?
CREATE VIEW IF NOT EXISTS v_issue_trend AS
SELECT scope, issue, severity,
       COUNT(DISTINCT run_id) AS runs_seen,
       MIN(detected_at)       AS first_seen,
       MAX(detected_at)       AS last_seen,
       MAX(n_rows)            AS worst_n,
       MAX(pct)               AS worst_pct
FROM data_issue GROUP BY scope, issue, severity;
"""


@dataclass
class Expect:
    """What we expect of one column, and why."""
    table: str
    column: str
    kind: str                       # REQUIRED | CONDITIONAL | OPTIONAL | MEASURED
    note: str = ""
    when: str | None = None         # CONDITIONAL: SQL predicate the row must match
    max_null_pct: float | None = None   # OPTIONAL: warn only above this
    severity: str = "warn"


# ---------------------------------------------------------------------------
# The declarations. Every rate below was measured on the live database, and the
# verdict is recorded so the next person does not have to re-derive it.
# ---------------------------------------------------------------------------
EXPECTATIONS: list[Expect] = [
    # ---- trial ------------------------------------------------------------
    Expect("trial", "nct_id", REQUIRED, "the natural key", severity="fatal"),
    Expect("trial", "brief_title", REQUIRED, "every registered study has one"),
    Expect("trial", "overall_status", REQUIRED, "registry always sets a status"),
    Expect("trial", "lead_sponsor", REQUIRED, "every trial has a sponsor"),
    Expect("trial", "why_stopped", CONDITIONAL,
           "only stopped trials give a reason; 91.6% null overall is correct",
           when="overall_status IN ('TERMINATED','WITHDRAWN','SUSPENDED')"),
    Expect("trial", "enrollment", OPTIONAL,
           "absent on some not-yet-recruiting records", max_null_pct=10.0),
    Expect("trial", "start_date", OPTIONAL, "", max_null_pct=10.0),
    Expect("trial", "primary_completion", OPTIONAL,
           "3.5% measured; observational records often omit it",
           max_null_pct=15.0),
    Expect("trial", "molecule_hit", MEASURED,
           "91.6% null: most trials do not name a watchlist molecule. This is "
           "a RECALL signal for the molecule list, not a data defect"),
    Expect("trial", "topic", REQUIRED, "scoring must classify every row"),

    # ---- nih_project ------------------------------------------------------
    Expect("nih_project", "core_project_num", REQUIRED, "", severity="fatal"),
    Expect("nih_project", "fiscal_year", REQUIRED, "half the natural key",
           severity="fatal"),
    Expect("nih_project", "award_amount", OPTIONAL,
           "6.5% null measured -- subprojects and some mechanisms carry no "
           "dollar figure. Above 10% suggests include_fields changed",
           max_null_pct=10.0),
    Expect("nih_project", "org_uei", OPTIONAL,
           "1.2% null measured. UEI is the org identifier, so every null is a "
           "row that cannot be resolved by identifier", max_null_pct=5.0),
    Expect("nih_project", "award_notice_date", OPTIONAL, "", max_null_pct=5.0),

    # ---- nih_project_pi ---------------------------------------------------
    Expect("nih_project_pi", "profile_id", REQUIRED,
           "1014/1014 populated. This is the durable person identifier and the "
           "whole basis of person resolution -- if it starts going null, say so "
           "loudly", severity="fatal"),

    # ---- drug_application -------------------------------------------------
    Expect("drug_application", "application_number", REQUIRED, "", severity="fatal"),
    Expect("drug_application", "sponsor_raw", REQUIRED, ""),
    Expect("drug_application", "unii", OPTIONAL,
           "27% null measured. UNII is the substance identifier; nulls cannot "
           "be asset-resolved", max_null_pct=40.0),
    Expect("drug_application", "pharm_class", MEASURED,
           "66% null: FDA does not classify everything"),

    # ---- article ----------------------------------------------------------
    Expect("article", "identity_key", REQUIRED, "", severity="fatal"),
    Expect("article", "title", REQUIRED,
           "a null title means the feed shape changed -- this is how the Fierce "
           "<a>-wrapped title bug would present"),
    Expect("article", "url", REQUIRED, "identity is derived from it"),
    Expect("article", "published", OPTIONAL,
           "a rising null rate means a feed changed its date format",
           max_null_pct=10.0),
    Expect("article", "language", MEASURED, "70.6% null: feed-dependent"),

    # ---- sec_fts_hit ------------------------------------------------------
    Expect("sec_fts_hit", "hit_id", REQUIRED, "", severity="fatal"),
    Expect("sec_fts_hit", "cik", REQUIRED, "discovery is worthless without it"),
    Expect("sec_fts_hit", "matched_term", REQUIRED,
           "the evidence for why this company is a candidate"),
    Expect("sec_fts_hit", "ticker", MEASURED,
           "26.5% null: private and non-listed filers. Not a defect"),
]


# ---------------------------------------------------------------------------
# Structural checks -- things no column declaration can express
# ---------------------------------------------------------------------------

STRUCTURAL = [
    ("trial", "enrollment_impossible", "warn",
     "SELECT nct_id FROM trial WHERE enrollment < 0 OR enrollment > 1000000",
     "negative or absurd enrollment"),
    ("trial", "completion_before_start", "warn",
     "SELECT nct_id FROM trial WHERE start_date_precision='day' "
     "AND primary_completion_precision='day' AND primary_completion < start_date",
     "completes before it starts (day-precision only, so padded partial dates "
     "cannot false-positive)"),
    ("trial", "date_unparseable", "warn",
     "SELECT nct_id FROM trial WHERE start_date_raw IS NOT NULL "
     "AND start_date_precision='unknown'",
     "a date arrived in a shape dates.py does not know"),
    ("nih_project", "award_negative", "warn",
     "SELECT core_project_num FROM nih_project WHERE award_amount < 0",
     "negative award amount"),
    ("article", "future_publication", "warn",
     "SELECT identity_key FROM article WHERE published > "
     "strftime('%Y-%m-%dT%H:%M:%SZ','now','+2 day')",
     "published more than two days in the future -- usually a timezone error"),
    ("trial_condition", "orphan_rows", "warn",
     "SELECT nct_id FROM trial_condition WHERE nct_id NOT IN "
     "(SELECT nct_id FROM trial)",
     "child rows with no parent trial"),
    ("drug_submission", "orphan_rows", "warn",
     "SELECT application_number FROM drug_submission WHERE application_number "
     "NOT IN (SELECT application_number FROM drug_application)",
     "child rows with no parent application"),
]


# ---------------------------------------------------------------------------

def ensure_schema(ctx: RunContext) -> None:
    with ctx.connect() as cx:
        cx.executescript(DDL)
        cx.commit()


def _table_exists(cx: sqlite3.Connection, table: str) -> bool:
    return cx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                      (table,)).fetchone() is not None


def _record(cx, run_id, severity, scope, issue, n, pct, detail, example=None):
    cx.execute(
        "INSERT INTO data_issue(run_id, detected_at, severity, scope, issue, "
        "n_rows, pct, detail, example) VALUES (?,?,?,?,?,?,?,?,?)",
        (run_id, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
         severity, scope, issue, n, pct, detail, example))


def run_checks(ctx: RunContext) -> dict[str, int]:
    """Evaluate every expectation and structural check. Returns severity counts."""
    ensure_schema(ctx)
    counts = {"fatal": 0, "warn": 0, "info": 0}

    with ctx.connect() as cx:
        # --- column expectations -------------------------------------------
        for e in EXPECTATIONS:
            if not _table_exists(cx, e.table):
                continue
            total = cx.execute(f"SELECT COUNT(*) FROM {e.table}").fetchone()[0]
            if not total:
                continue
            try:
                if e.kind == CONDITIONAL and e.when:
                    # Only rows meeting the predicate are required to have it.
                    n = cx.execute(
                        f"SELECT COUNT(*) FROM {e.table} "
                        f"WHERE ({e.when}) AND {e.column} IS NULL").fetchone()[0]
                    scope_total = cx.execute(
                        f"SELECT COUNT(*) FROM {e.table} WHERE ({e.when})"
                    ).fetchone()[0]
                else:
                    n = cx.execute(f"SELECT COUNT(*) FROM {e.table} "
                                   f"WHERE {e.column} IS NULL").fetchone()[0]
                    scope_total = total
            except sqlite3.OperationalError:
                continue                      # column not present in this build

            pct = 100.0 * n / scope_total if scope_total else 0.0
            scope = f"{e.table}.{e.column}"

            if e.kind in (REQUIRED, CONDITIONAL) and n:
                ex = cx.execute(
                    f"SELECT * FROM {e.table} WHERE {e.column} IS NULL LIMIT 1"
                ).fetchone()
                _record(cx, ctx.run_id, e.severity, scope, "unexpected_null",
                        n, round(pct, 2),
                        f"{e.kind}: {e.note}" if e.note else e.kind,
                        str(ex[0]) if ex else None)
                counts[e.severity] += 1
            elif e.kind == OPTIONAL and e.max_null_pct is not None \
                    and pct > e.max_null_pct:
                _record(cx, ctx.run_id, "warn", scope, "null_rate_above_expected",
                        n, round(pct, 2),
                        f"{pct:.1f}% null, expected <= {e.max_null_pct}%. {e.note}")
                counts["warn"] += 1
            elif e.kind == MEASURED or e.kind == OPTIONAL:
                _record(cx, ctx.run_id, "info", scope, "null_rate", n,
                        round(pct, 2), e.note)
                counts["info"] += 1

        # --- structural checks ---------------------------------------------
        for table, issue, severity, sql, detail in STRUCTURAL:
            if not _table_exists(cx, table):
                continue
            try:
                rows = cx.execute(sql).fetchall()
            except sqlite3.OperationalError:
                continue
            if rows:
                _record(cx, ctx.run_id, severity, table, issue, len(rows),
                        None, detail, str(rows[0][0]))
                counts[severity] += 1

        cx.commit()

    log.info("quality: %d fatal, %d warn, %d info",
             counts["fatal"], counts["warn"], counts["info"])
    return counts


def summary(ctx: RunContext, run_id: int | None = None) -> list[tuple]:
    """(severity, scope, issue, n_rows, detail) for a run. Used by verify."""
    with ctx.connect() as cx:
        if not _table_exists(cx, "data_issue"):
            return []
        rid = run_id if run_id is not None else ctx.run_id
        return [tuple(r) for r in cx.execute(
            "SELECT severity, scope, issue, n_rows, detail FROM data_issue "
            "WHERE run_id=? AND severity IN ('fatal','warn') "
            "ORDER BY severity, scope", (rid,))]
