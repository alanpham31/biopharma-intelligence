"""
verify.py — the checks that run after every ingest, unattended.

run_daily calls run_checks(ctx) and stores each result in `run_check`. If any
check fails and general.fail_on_verify is true, the run exits 1.

That severity is deliberate. Interactively you can eyeball a warning; at 6am
with nobody watching, a check that only prints is a check that does nothing.
Silent bad data is worse than a visible failure.

Contract: returns a list of (name, passed, detail) tuples. Checks that measure
rather than assert always pass, and put the number in `detail` -- the point of
those is the trend across runs, queryable from run_check.

The most important check here is `extraction_complete`. If the derived tables
hold fewer rows than there are distinct records in raw, something failed to
parse and the loss is invisible everywhere else.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from context import RunContext

log = logging.getLogger("biofetch")

Check = tuple[str, bool, str]


def _scalar(cx: sqlite3.Connection, sql: str, *args) -> int:
    try:
        row = cx.execute(sql, args).fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    except sqlite3.OperationalError as e:
        raise _Missing(str(e)) from e


class _Missing(Exception):
    """A table this check needs does not exist yet."""


def run_checks(ctx: RunContext) -> list[Check]:
    checks: list[Check] = []
    with ctx.connect() as cx:
        for fn in (_c_raw_present, _c_extraction_complete, _c_keys_populated,
                   _c_no_orphans, _c_archive_intact, _c_orphan_files,
                   _c_date_precision, _c_feed_health, _c_enrollment_plausible,
                   _c_dates_ordered, _c_duplicate_keys, _c_cursor_advanced,
                   _c_relevance_mix, _c_topic_focus, _c_views_present,
                   _c_change_events, _c_open_assumptions):
            try:
                checks.extend(fn(ctx, cx))
            except _Missing as e:
                checks.append((fn.__name__[3:], True,
                               f"skipped: {str(e)[:70]}"))
            except Exception as e:                     # a broken check must not
                checks.append((fn.__name__[3:], False,  # break the run silently
                               f"check itself errored: {type(e).__name__}: {e}"))
    return checks


# ---------------------------------------------------------------------------
# integrity
# ---------------------------------------------------------------------------

def _c_raw_present(ctx, cx) -> list[Check]:
    n = _scalar(cx, "SELECT COUNT(*) FROM raw_record")
    return [("raw_records_present", n > 0, f"{n} raw records")]


# source -> the derived table that must hold one row per raw natural key
EXTRACTION_TARGETS = {
    "ctgov": "trial",
    "openfda": "drug_application",
    "reporter": "nih_project",
}


def _c_extraction_complete(ctx, cx) -> list[Check]:
    """The check that matters most: did every raw record survive extraction?

    Fewer derived rows than distinct raw keys means records failed to parse,
    and nothing else in the system would tell you.

    Checked per source. A source with no raw records is skipped rather than
    reported as failing -- an unbuilt or disabled source is not an error.
    """
    out: list[Check] = []
    targets = dict(EXTRACTION_TARGETS)
    # RSS lands under rss_<feedname>, all feeding one article table
    rss_keys = _scalar(cx, "SELECT COUNT(DISTINCT natural_key) FROM raw_record "
                           "WHERE source LIKE 'rss_%' AND natural_key IS NOT NULL")

    for source, table in targets.items():
        keys = _scalar(cx, "SELECT COUNT(DISTINCT natural_key) FROM raw_record "
                           "WHERE source=? AND natural_key IS NOT NULL", source)
        if keys == 0:
            continue
        try:
            rows = _scalar(cx, f"SELECT COUNT(*) FROM {table}")
        except _Missing:
            out.append((f"extraction_complete.{source}", False,
                        f"{keys} raw records but {table} does not exist -- "
                        "normalize did not run for this source"))
            continue
        ok = rows == keys
        out.append((f"extraction_complete.{source}", ok,
                    f"{rows} {table} rows vs {keys} distinct keys"
                    + ("" if ok else f" -- {keys - rows} LOST IN EXTRACTION")))

    if rss_keys:
        try:
            rows = _scalar(cx, "SELECT COUNT(*) FROM article")
            ok = rows == rss_keys
            out.append(("extraction_complete.rss", ok,
                        f"{rows} article rows vs {rss_keys} distinct items"
                        + ("" if ok else f" -- {rss_keys - rows} LOST")))
        except _Missing:
            out.append(("extraction_complete.rss", False,
                        f"{rss_keys} raw items but no article table"))

    if not out:
        out.append(("extraction_complete", True, "no raw records to extract yet"))
    return out


def _c_feed_health(ctx, cx) -> list[Check]:
    """RSS cannot be verified for completeness, only continuity.

    A feed has no total count and no archive, so the question is not "did I get
    everything" but "did I miss a window". gap_suspected = 1 means items aged
    out before we polled, and they are unrecoverable.
    """
    try:
        rows = cx.execute("SELECT feed, items_seen, gap_suspected, "
                          "consecutive_empty, last_error FROM feed_health"
                          ).fetchall()
    except sqlite3.OperationalError:
        return []
    if not rows:
        return []
    out: list[Check] = []
    for r in rows:
        problems = []
        if r["gap_suspected"]:
            problems.append("GAP: items aged out before this poll")
        if r["consecutive_empty"] >= 3:
            problems.append(f"{r['consecutive_empty']} consecutive empty polls "
                            "-- feed may be retired")
        if r["last_error"]:
            problems.append(f"error: {r['last_error'][:40]}")
        out.append((f"feed.{r['feed']}", not problems,
                    "; ".join(problems) if problems
                    else f"{r['items_seen']} items, healthy"))
    return out


def _c_keys_populated(ctx, cx) -> list[Check]:
    nulls = _scalar(cx, "SELECT COUNT(*) FROM raw_record "
                        "WHERE source='ctgov' AND natural_key IS NULL")
    return [("natural_keys_populated", nulls == 0,
             "all records keyed" if nulls == 0
             else f"{nulls} records with NULL natural_key -- dedup is broken "
                  "for these; the id path is probably wrong")]


def _c_no_orphans(ctx, cx) -> list[Check]:
    out: list[Check] = []
    for table in ("trial_condition", "trial_intervention", "trial_phase",
                  "trial_collaborator", "trial_location", "trial_change",
                  "trial_outcome", "trial_eligibility", "trial_mesh"):
        n = _scalar(cx, f"SELECT COUNT(*) FROM {table} "
                        "WHERE nct_id NOT IN (SELECT nct_id FROM trial)")
        out.append((f"no_orphans.{table}", n == 0,
                    "clean" if n == 0 else f"{n} rows with no parent trial"))
    return out


def _c_archive_intact(ctx, cx) -> list[Check]:
    """Every raw_page row must point at a file that exists.

    Landing writes the file before the row, so a missing file means something
    deleted or moved the archive -- the one loss that cannot be recovered by
    re-running anything.
    """
    paths = [r[0] for r in cx.execute("SELECT raw_path FROM raw_page")]
    missing = [p for p in paths if not Path(p).exists()]
    return [("archive_intact", not missing,
             f"{len(paths)} archived responses, all present" if not missing
             else f"{len(missing)} MISSING archive files, e.g. {missing[0]}")]


def _c_orphan_files(ctx, cx) -> list[Check]:
    """Files with no row. Expected residue of an interrupted run, not an error."""
    import landing
    orphans = landing.orphan_files(ctx)
    return [("orphan_archive_files", True,
             "none" if not orphans
             else f"{len(orphans)} file(s) with no raw_page row "
                  "(harmless; file-before-row ordering)")]


# ---------------------------------------------------------------------------
# data quality
# ---------------------------------------------------------------------------

def _c_date_precision(ctx, cx) -> list[Check]:
    unknown = _scalar(cx, "SELECT COUNT(*) FROM trial "
                          "WHERE start_date_raw IS NOT NULL "
                          "AND start_date_precision = 'unknown'")
    dist = cx.execute("SELECT start_date_precision p, COUNT(*) n FROM trial "
                      "WHERE start_date_precision IS NOT NULL "
                      "GROUP BY p ORDER BY n DESC").fetchall()
    summary = ", ".join(f"{r['p']}={r['n']}" for r in dist) or "no dates"
    return [("date_precision_parsed", unknown == 0,
             summary if unknown == 0
             else f"{unknown} unparseable start dates; {summary}"),
            ("date_precision_mixed", True,
             f"{len(dist)} distinct precisions present -- "
             "never present a date without its precision column")]


def _c_enrollment_plausible(ctx, cx) -> list[Check]:
    """Only NEGATIVE or absurd enrollments are errors.

    Zero is legitimate registry data, not a defect: a study withdrawn before
    enrolling anyone reports enrollment 0. The first live run failed this check
    on exactly that, which is the check being miscalibrated rather than the data
    being wrong. Zero is now reported separately as a count, because a rising
    number of zero-enrollment studies in your indication IS a signal -- it means
    programmes are being withdrawn.

    The detail names the offending records, so a failure explains itself without
    a follow-up query.
    """
    bad = cx.execute(
        "SELECT nct_id, enrollment, overall_status FROM trial "
        "WHERE enrollment IS NOT NULL AND (enrollment < 0 OR enrollment > 1000000) "
        "ORDER BY enrollment LIMIT 5").fetchall()
    zeros = _scalar(cx, "SELECT COUNT(*) FROM trial WHERE enrollment = 0")
    nulls = _scalar(cx, "SELECT COUNT(*) FROM trial WHERE enrollment IS NULL")
    total = _scalar(cx, "SELECT COUNT(*) FROM trial")

    detail = f"{total - zeros - nulls} positive, {zeros} zero, {nulls} null"
    if bad:
        detail = ("impossible: " +
                  "; ".join(f"{r['nct_id']}={r['enrollment']} ({r['overall_status']})"
                            for r in bad) + f" | {detail}")
    return [("enrollment_plausible", not bad, detail),
            ("enrollment_zero_count", True,
             f"{zeros} trial(s) with enrollment 0 -- legitimate for withdrawn "
             "studies, and worth watching as a signal")]


def _c_dates_ordered(ctx, cx) -> list[Check]:
    """Completion before start. Only meaningful where both are day-precision --
    comparing a padded YYYY against a real date produces false positives."""
    bad = _scalar(cx, """
        SELECT COUNT(*) FROM trial
        WHERE start_date IS NOT NULL AND primary_completion IS NOT NULL
          AND start_date_precision = 'day' AND primary_completion_precision = 'day'
          AND primary_completion < start_date""")
    return [("dates_ordered", bad == 0,
             "ok" if bad == 0
             else f"{bad} trials completing before they start (day-precision only)")]


def _c_duplicate_keys(ctx, cx) -> list[Check]:
    dupes = _scalar(cx, "SELECT COUNT(*) FROM (SELECT nct_id FROM trial "
                        "GROUP BY nct_id HAVING COUNT(*) > 1)")
    return [("trial_unique_per_nct", dupes == 0,
             "one row per NCT id" if dupes == 0
             else f"{dupes} NCT ids with multiple rows -- the latest-version "
                  "filter in normalize is not working")]


# ---------------------------------------------------------------------------
# freshness and measurement
# ---------------------------------------------------------------------------

def _c_cursor_advanced(ctx, cx) -> list[Check]:
    rows = cx.execute("SELECT source, watermark_value, last_status, last_run_at "
                      "FROM source_cursor").fetchall()
    if not rows:
        return [("cursor_present", False, "no cursor rows -- no source has "
                                          "successfully completed")]
    out = []
    for r in rows:
        ok = bool(r["watermark_value"]) and r["last_status"] in ("ok", "partial")
        out.append((f"cursor.{r['source']}", ok,
                    f"watermark={r['watermark_value']} status={r['last_status']} "
                    f"at {r['last_run_at']}"))
    return out


def _c_relevance_mix(ctx, cx) -> list[Check]:
    """Measurement, not assertion, but the number that most affects usefulness.

    Three buckets now, because 'expanded' was hiding two different situations:
    a trial the registry tagged with one of your MeSH terms is worth reviewing,
    while a bare expansion is often a different disease reached by walking the
    MeSH tree.
    """
    direct = _scalar(cx, "SELECT COUNT(*) FROM trial WHERE match_kind='direct'")
    mesh = _scalar(cx, "SELECT COUNT(*) FROM trial WHERE match_kind='mesh'")
    expanded = _scalar(cx, "SELECT COUNT(*) FROM trial WHERE match_kind='expanded'")
    total = direct + mesh + expanded
    if not total:
        return [("relevance_mix", True, "no trials yet")]
    pct = 100.0 * (direct + mesh) / total
    out = [("relevance_mix", True,
            f"{direct} direct, {mesh} MeSH-tagged, {expanded} tree-expanded "
            f"({pct:.0f}% on topic)")]

    # What the expansion actually dragged in. If these terms are unrelated to
    # your indication, the query is too broad.
    try:
        top = cx.execute("""
            SELECT m.term, COUNT(DISTINCT m.nct_id) n
            FROM trial_mesh m JOIN trial t USING(nct_id)
            WHERE t.match_kind='expanded' AND m.relation='mesh'
            GROUP BY m.term ORDER BY n DESC LIMIT 5""").fetchall()
        if top:
            out.append(("expansion_drivers", True,
                        "top MeSH terms among expanded hits: " +
                        ", ".join(f"{r['term']}({r['n']})" for r in top)))
    except sqlite3.OperationalError:
        pass
    return out


def _c_change_events(ctx, cx) -> list[Check]:
    n = _scalar(cx, "SELECT COUNT(*) FROM trial_change")
    if n == 0:
        return [("change_events", True, "none yet (expected on a first run)")]
    top = cx.execute("SELECT field, COUNT(*) n FROM trial_change "
                     "GROUP BY field ORDER BY n DESC LIMIT 4").fetchall()
    return [("change_events", True,
             f"{n} field changes: " + ", ".join(f"{r['field']}={r['n']}" for r in top))]


def _c_topic_focus(ctx, cx) -> list[Check]:
    """How much of what we landed is actually about kidney fibrosis.

    Measurement, not assertion -- but the number that most determines whether
    the daily output is worth reading. A low core share means the query terms
    are recall-heavy and the views are doing all the filtering.
    """
    out: list[Check] = []
    for table, label in (("trial", "trials"), ("drug_application", "drugs"),
                         ("nih_project", "grants"), ("article", "news")):
        try:
            rows = cx.execute(
                f"SELECT topic, COUNT(*) n FROM {table} "
                "WHERE topic IS NOT NULL GROUP BY topic").fetchall()
        except sqlite3.OperationalError:
            continue
        if not rows:
            continue
        d = {r["topic"]: r["n"] for r in rows}
        total = sum(d.values())
        core = d.get("core", 0)
        out.append((f"topic_focus.{label}", True,
                    f"{core} core, {d.get('adjacent',0)} adjacent, "
                    f"{d.get('off_topic',0)} off-topic "
                    f"({100.0*core/total:.0f}% core of {total})"))
    return out


def _c_views_present(ctx, cx) -> list[Check]:
    """The views are the query surface. If they vanish, everything downstream
    silently queries nothing."""
    views = {r[0] for r in cx.execute(
        "SELECT name FROM sqlite_master WHERE type='view'")}
    expected = {"v_trial", "v_all"}
    missing = expected - views
    return [("views_present", not missing,
             f"{len(views)} views" if not missing
             else f"missing: {', '.join(sorted(missing))}")]


def _c_open_assumptions(ctx, cx) -> list[Check]:
    """Surface unverified assumptions on every run so they cannot be forgotten."""
    rows = [r[0] for r in cx.execute(
        "SELECT key FROM assumption WHERE status='assumed' ORDER BY key")]
    return [("open_assumptions", True,
             "none" if not rows else f"{len(rows)} unverified: {', '.join(rows)}")]
