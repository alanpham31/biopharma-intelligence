"""
api.py — the internal API. A Python module, not an HTTP service.

WHY A MODULE RATHER THAN A SERVER

The first consumer is the NLP layer, which runs on this machine, in this
process space. Wrapping these calls in HTTP would add serialization, a port, a
process to supervise and a new failure mode, in exchange for nothing. An HTTP
layer becomes worth building when a BROWSER needs it -- specifically the review
queue, where a second person wants buttons rather than
`UPDATE org_review SET decision='same'`. When that happens it should be a thin
wrapper over these functions, not a reimplementation: if the business logic
lives in route handlers, the NLP layer cannot reuse it.

WHAT THIS IS FOR

The view definitions stop being copy-pasted into notebooks. When `v_trial`
gains a column, every consumer gets it.

THREE RULES

1. **Views only, never base tables.** `trial`, `nih_project` and the rest are
   dropped and rebuilt every night by the normalize phase; for about twenty
   seconds they do not exist. The views are the contract.

2. **Read-only by default.** Connections open with `mode=ro`, so nothing here
   can corrupt the database. The only exceptions are the review-decision
   functions, which say so in their names and open a separate writable
   connection.

3. **Deterministic ordering, always.** Every list function sorts by a unique
   tiebreaker as well as its primary key. Paginating `ORDER BY event_date DESC`
   alone re-shows rows at page boundaries whenever dates tie, and in this data
   they tie constantly.

CONNECTIONS ARE SHORT-LIVED, deliberately. WAL mode lets readers run alongside
the nightly writer, but a long-held read transaction prevents WAL checkpointing
and the file grows without bound. Connect per call, close after.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Iterable

HERE = Path(__file__).resolve().parent
DB = HERE / "data" / "bio.db"
RAW = HERE / "data" / "raw"

Row = dict[str, Any]


class ApiError(RuntimeError):
    """Something the caller can act on, rather than a bare sqlite3 error."""


# ---------------------------------------------------------------------------
# foundation
# ---------------------------------------------------------------------------

def _connect(write: bool = False) -> sqlite3.Connection:
    if not DB.exists():
        raise ApiError(f"no database at {DB} -- run run_daily.py first")
    uri = f"file:{DB}" if write else f"file:{DB}?mode=ro"
    cx = sqlite3.connect(uri, uri=True, timeout=15)
    cx.row_factory = sqlite3.Row
    return cx


def _query(sql: str, params: Iterable = (), *, view: str | None = None
           ) -> list[Row]:
    """Run a read query and return plain dicts.

    Plain dicts rather than dataclasses or an ORM: the consumers are an NLP
    layer that will serialize to JSON and a possible HTTP wrapper that will do
    the same. A richer type would be converted back at every boundary.
    """
    cx = _connect()
    try:
        return [dict(r) for r in cx.execute(sql, tuple(params))]
    except sqlite3.OperationalError as e:
        msg = str(e)
        if view and "no such table" in msg:
            # The actionable version of this error. A missing view almost
            # always means a phase has not run, not that anything is broken.
            raise ApiError(
                f"view {view!r} does not exist. It is built by the normalize "
                f"phase (or the resolve phase for org/review views). Run: "
                f"python run_daily.py --only normalize") from e
        raise ApiError(msg) from e
    finally:
        cx.close()


def _page(sql: str, params: list, limit: int, offset: int) -> tuple[str, list]:
    return sql + " LIMIT ? OFFSET ?", params + [int(limit), int(offset)]


def _topic_clause(topic: str | None, col: str = "topic") -> tuple[str, list]:
    """`topic=None` means no filter; 'core' is the usual caller intent.

    Deliberately NOT defaulted to 'core' inside the API. A silent relevance
    filter is the kind of thing that makes a caller believe the database holds
    less than it does.
    """
    if not topic:
        return "", []
    if topic == "any":
        return "", []
    return f" AND {col} = ?", [topic]


# ---------------------------------------------------------------------------
# health and orientation
# ---------------------------------------------------------------------------

def health() -> Row:
    """Is the pipeline current, and did the last run succeed?"""
    out: Row = {"database": str(DB), "ok": True, "problems": []}
    cx = _connect()
    try:
        out["size_mb"] = round(DB.stat().st_size / 1e6, 1)
        r = cx.execute("SELECT run_id, started_at, status, exit_code, "
                       "records_new FROM run ORDER BY run_id DESC "
                       "LIMIT 1").fetchone()
        out["last_run"] = dict(r) if r else None
        if r and r["status"] not in ("ok", "partial"):
            out["ok"] = False
            out["problems"].append(f"last run status={r['status']}")
        out["cursors"] = [dict(x) for x in cx.execute(
            "SELECT source, watermark_value, last_status, last_run_at "
            "FROM source_cursor ORDER BY source")]
        out["views"] = sorted(x[0] for x in cx.execute(
            "SELECT name FROM sqlite_master WHERE type='view'"))
        failed = cx.execute(
            "SELECT check_name, detail FROM run_check WHERE passed=0 AND "
            "run_id=(SELECT MAX(run_id) FROM run_check)").fetchall()
        out["failed_checks"] = [dict(x) for x in failed]
        if failed:
            out["ok"] = False
            out["problems"] += [x["check_name"] for x in failed]
        for v in ("v_trial", "v_all", "v_org"):
            if v not in out["views"]:
                out["ok"] = False
                out["problems"].append(f"missing view {v}")
    finally:
        cx.close()
    return out


def counts() -> list[Row]:
    """Row counts per view. The cheapest orientation call."""
    cx = _connect()
    try:
        views = [r[0] for r in cx.execute(
            "SELECT name FROM sqlite_master WHERE type='view' ORDER BY name")]
        out = []
        for v in views:
            try:
                out.append({"view": v,
                            "rows": cx.execute(f"SELECT COUNT(*) FROM {v}"
                                               ).fetchone()[0]})
            except sqlite3.OperationalError as e:
                out.append({"view": v, "rows": None, "error": str(e)[:60]})
        return out
    finally:
        cx.close()


# ---------------------------------------------------------------------------
# core reads
# ---------------------------------------------------------------------------

def timeline(topic: str | None = "core", since: str | None = None,
             source: str | None = None, org_id: str | None = None,
             surfaced_since: str | None = None,
             order_by_surfaced: bool = False,
             limit: int = 50, offset: int = 0) -> list[Row]:
    """Everything from every source on one timeline.

    TWO DIFFERENT DATES, and conflating them is easy:

      `since`          filters on event_date -- WHEN THE THING HAPPENED. A
                       trial's last update, a grant's award notice, a filing
                       date.
      `surfaced_since` filters on first_seen_at -- WHEN IT REACHED US. A trial
                       updated on 2026-09-16 first landed here on 2026-09-21,
                       five days later, because that is when its term came
                       round in the rotation.

    "What is new to me" is the second question, and it is the one a daily
    reader actually asks. A record can be weeks old in the world and brand new
    here -- that is not a lag to apologise for, it is the normal consequence of
    rotating 26 query terms across runs.

    The sort key is always (date, source, id), never date alone -- ties are
    constant in this data and an unstable sort re-shows rows across pages.
    """
    sql = "SELECT * FROM v_all WHERE 1=1"
    params: list = []
    t, tp = _topic_clause(topic)
    sql += t; params += tp
    if since:
        sql += " AND event_date >= ?"; params.append(since)
    if surfaced_since:
        sql += " AND first_seen_at >= ?"; params.append(surfaced_since)
    if source:
        sql += " AND source = ?"; params.append(source)
    if org_id:
        sql += " AND org_id = ?"; params.append(org_id)
    sql += (" ORDER BY first_seen_at DESC, source, id" if order_by_surfaced
            else " ORDER BY event_date DESC, source, id")
    return _query(*_page(sql, params, limit, offset), view="v_all")


def trials(topic: str | None = "core", status: str | None = None,
           sponsor: str | None = None, phase: str | None = None,
           since: str | None = None, limit: int = 50,
           offset: int = 0) -> list[Row]:
    """Trials with phases, conditions, interventions and endpoints folded in."""
    sql = "SELECT * FROM v_trial WHERE 1=1"
    params: list = []
    t, tp = _topic_clause(topic)
    sql += t; params += tp
    if status:
        sql += " AND overall_status = ?"; params.append(status)
    if sponsor:
        sql += " AND lead_sponsor LIKE ?"; params.append(f"%{sponsor}%")
    if phase:
        sql += " AND phases LIKE ?"; params.append(f"%{phase}%")
    if since:
        sql += " AND last_update >= ?"; params.append(since)
    sql += " ORDER BY last_update DESC, nct_id"
    return _query(*_page(sql, params, limit, offset), view="v_trial")


def trial(nct_id: str) -> Row | None:
    """One trial, with its child rows attached.

    The only function that returns nested structure, because a single-record
    fetch is exactly where a caller does NOT want to issue six more queries.
    """
    rows = _query("SELECT * FROM v_trial WHERE nct_id = ?", [nct_id],
                  view="v_trial")
    if not rows:
        return None
    t = rows[0]
    t["conditions"] = _query(
        "SELECT condition, is_keyword FROM trial_condition WHERE nct_id=? "
        "ORDER BY is_keyword, condition", [nct_id])
    t["outcomes"] = _query(
        "SELECT outcome_type, measure, time_frame FROM trial_outcome "
        "WHERE nct_id=? ORDER BY outcome_type DESC, measure", [nct_id])
    t["locations"] = _query(
        "SELECT facility, city, state, country FROM trial_location "
        "WHERE nct_id=? ORDER BY country, city", [nct_id])
    t["secondary_ids"] = _query(
        "SELECT id_type, id_value FROM trial_secondary_id WHERE nct_id=? "
        "ORDER BY id_type", [nct_id])
    t["results"] = _query(
        "SELECT outcome_idx, outcome_type, title, param_type, unit_of_measure "
        "FROM trial_result_outcome WHERE nct_id=? ORDER BY outcome_idx",
        [nct_id])
    return t


def grants(topic: str | None = "core", org: str | None = None,
           min_years: int | None = None, limit: int = 50,
           offset: int = 0) -> list[Row]:
    """One row per PROGRAMME, not per project-year.

    Counting project-years inflates funding momentum unevenly -- long-running
    programmes inflate most -- which is why v_grant groups on
    core_project_num.
    """
    sql = "SELECT * FROM v_grant WHERE 1=1"
    params: list = []
    t, tp = _topic_clause(topic)
    sql += t; params += tp
    if org:
        sql += " AND org_name LIKE ?"; params.append(f"%{org}%")
    if min_years:
        sql += " AND years_funded >= ?"; params.append(int(min_years))
    sql += " ORDER BY total_awarded DESC, core_project_num"
    return _query(*_page(sql, params, limit, offset), view="v_grant")


def drugs(topic: str | None = None, sponsor: str | None = None,
          limit: int = 50, offset: int = 0) -> list[Row]:
    """FDA applications. `topic` defaults to None here, not 'core'.

    openFDA records carry no disease vocabulary -- sponsor, brand, generic,
    ingredient, class and nothing else -- so they are scored in 'substance'
    mode where naming a watchlist molecule IS the evidence. Filtering to core
    by default would hide most of a corpus the molecule query already filtered.
    """
    sql = "SELECT * FROM v_drug WHERE 1=1"
    params: list = []
    t, tp = _topic_clause(topic)
    sql += t; params += tp
    if sponsor:
        sql += " AND sponsor_raw LIKE ?"; params.append(f"%{sponsor}%")
    sql += " ORDER BY latest_submission DESC, application_number"
    return _query(*_page(sql, params, limit, offset), view="v_drug")


def news(topic: str | None = None, feed: str | None = None,
         since: str | None = None, limit: int = 50,
         offset: int = 0) -> list[Row]:
    sql = "SELECT * FROM v_news WHERE 1=1"
    params: list = []
    t, tp = _topic_clause(topic)
    sql += t; params += tp
    if feed:
        sql += " AND feed = ?"; params.append(feed)
    if since:
        sql += " AND published >= ?"; params.append(since)
    sql += " ORDER BY published DESC, url"
    return _query(*_page(sql, params, limit, offset), view="v_news")


# ---------------------------------------------------------------------------
# entities
# ---------------------------------------------------------------------------

def orgs(cross_source_only: bool = False, org_type: str | None = None,
         name: str | None = None, limit: int = 50,
         offset: int = 0) -> list[Row]:
    sql = "SELECT * FROM v_org WHERE 1=1"
    params: list = []
    if cross_source_only:
        sql += " AND n_sources > 1"
    if org_type:
        sql += " AND org_type = ?"; params.append(org_type)
    if name:
        sql += " AND canonical_name LIKE ?"; params.append(f"%{name}%")
    sql += " ORDER BY n_sources DESC, n_mentions DESC, org_id"
    return _query(*_page(sql, params, limit, offset), view="v_org")


def org(org_id: str) -> Row | None:
    """One organization with its identifiers, name variants, and everything it
    appears in across sources."""
    rows = _query("SELECT * FROM v_org WHERE org_id = ?", [org_id], view="v_org")
    if not rows:
        return None
    o = rows[0]
    o["identifiers"] = _query(
        "SELECT scheme, value, source FROM org_identifier WHERE org_id=? "
        "ORDER BY scheme, value", [org_id])
    o["mentions"] = _query(
        "SELECT source, source_table, role, raw_name, match_method, confidence "
        "FROM org_mention WHERE org_id=? ORDER BY source, role, raw_name",
        [org_id])
    o["activity"] = timeline(topic=None, org_id=org_id, limit=100)
    return o


def people(min_orgs: int | None = None, limit: int = 50,
           offset: int = 0) -> list[Row]:
    """Investigators. `min_orgs=2` is the spinout signal: someone holding
    grants at more than one institution."""
    sql = ("SELECT person_id, full_name, profile_id, n_projects, n_orgs "
           "FROM person WHERE 1=1")
    params: list = []
    if min_orgs:
        sql += " AND n_orgs >= ?"; params.append(int(min_orgs))
    sql += " ORDER BY n_projects DESC, person_id"
    return _query(*_page(sql, params, limit, offset), view="person")


def links(link_type: str | None = None, limit: int = 100,
          offset: int = 0) -> list[Row]:
    """Exact cross-source links -- declared grant numbers, EU registry ids.
    No fuzzy matching involved, so confidence is 1.0."""
    sql = "SELECT * FROM entity_link WHERE 1=1"
    params: list = []
    if link_type:
        sql += " AND link_type = ?"; params.append(link_type)
    sql += " ORDER BY link_type, left_key"
    return _query(*_page(sql, params, limit, offset), view="entity_link")


# ---------------------------------------------------------------------------
# provenance
# ---------------------------------------------------------------------------

def provenance(source: str, natural_key: str) -> Row | None:
    """Trace a record back to the exact API response it came from.

    Returns the raw payload, the request parameters, and the archive file path.
    This is what makes any downstream claim auditable -- including, later, an
    NLP extraction.
    """
    rows = _query("""
        SELECT r.record_id, r.source, r.natural_key, r.content_sha256,
               r.first_seen_at, r.last_seen_at, r.n_observations,
               r.watermark_value, r.payload,
               p.url, p.request_params, p.http_status, p.fetched_at,
               p.raw_path, p.n_records
        FROM raw_record r LEFT JOIN raw_page p ON p.page_id = r.first_page_id
        WHERE r.source = ? AND r.natural_key = ?
        ORDER BY r.record_id DESC LIMIT 1""", [source, natural_key])
    if not rows:
        return None
    row = rows[0]
    if row.get("raw_path"):
        # Resolve through landing, never by concatenation. raw_path may be
        # relative (current) or absolute from either Windows or WSL (legacy),
        # and joining an absolute path onto raw_dir produces nonsense like
        #   /home/.../data/raw/C:\Users\Drago\auto_run\data\raw\2026\...
        # which is exactly what this bug produced on the first test run.
        import landing
        row["archive_file"] = str(RAW / landing.to_relative(row["raw_path"]))
        row["archive_exists"] = (RAW / landing.to_relative(row["raw_path"])).exists()
    return row


def versions(source: str, natural_key: str) -> list[Row]:
    """Every stored version of one record, oldest first. The change history."""
    return _query(
        "SELECT record_id, content_sha256, first_seen_at, watermark_value "
        "FROM raw_record WHERE source=? AND natural_key=? ORDER BY record_id",
        [source, natural_key])


def changes(field: str | None = None, since: str | None = None,
            limit: int = 50, offset: int = 0) -> list[Row]:
    """Registry edits: enrollment cuts, status flips, completion slips.

    These exist only as diffs between stored versions, because the registry
    reports current state and never announces a change.
    """
    sql = "SELECT * FROM v_change WHERE 1=1"
    params: list = []
    if field:
        sql += " AND field = ?"; params.append(field)
    if since:
        sql += " AND observed_at >= ?"; params.append(since)
    sql += " ORDER BY observed_at DESC, nct_id, field"
    return _query(*_page(sql, params, limit, offset), view="v_change")


# ---------------------------------------------------------------------------
# review queue -- the only writes
# ---------------------------------------------------------------------------

def review_queue(tier: float | None = None, limit: int = 100,
                 offset: int = 0) -> list[Row]:
    """Candidate organization merges awaiting a human.

    Nothing here is applied automatically, whatever the confidence says. Tier
    2.5 is containment (also the parent/subsidiary case); tiers 3 and 4 are
    token overlap.
    """
    sql = "SELECT * FROM v_review_queue WHERE 1=1"
    params: list = []
    if tier is not None:
        sql += " AND tier = ?"; params.append(tier)
    sql += " ORDER BY tier, confidence DESC, review_id"
    return _query(*_page(sql, params, limit, offset), view="v_review_queue")


def decide_review(review_id: int, decision: str) -> Row:
    """Record a human decision. The ONLY write path in this module.

    Writes the decision only; it does not merge. Applying it is
    `run_daily.py --only resolve`, which merges inside the same transaction
    that writes org_merge_log -- so a merge and its audit record cannot come
    apart.
    """
    if decision not in ("same", "different", "pending"):
        raise ApiError("decision must be 'same', 'different' or 'pending'")
    cx = _connect(write=True)
    try:
        cur = cx.execute(
            "UPDATE org_review SET decision=?, decided_at=datetime('now') "
            "WHERE review_id=?", (decision, int(review_id)))
        if not cur.rowcount:
            raise ApiError(f"no review with review_id={review_id}")
        cx.commit()
        row = cx.execute("SELECT * FROM org_review WHERE review_id=?",
                         (int(review_id),)).fetchone()
        return dict(row)
    except sqlite3.OperationalError as e:
        raise ApiError(str(e)) from e
    finally:
        cx.close()


def candidates(min_hits: int = 1, pharma_only: bool = False,
               limit: int = 50, offset: int = 0) -> list[Row]:
    """EDGAR discovery output: companies whose filings matched your terms.

    `pharma_only` filters to SIC 2834/2836/8731 and friends, which is what
    separates an actual drug company from a medical-device filer that happened
    to use the word.
    """
    sql = "SELECT * FROM company_candidate WHERE n_hits >= ?"
    params: list = [int(min_hits)]
    if pharma_only:
        sql += " AND sic IN ('2834','2836','8731','2835','2833')"
    sql += " ORDER BY n_hits DESC, n_terms DESC, cik"
    return _query(*_page(sql, params, limit, offset), view="company_candidate")


# ---------------------------------------------------------------------------
# entities and claims -- the attachment point for NLP output
# ---------------------------------------------------------------------------

# A uri is `kind:natural_key`, optionally with a `#fragment` addressing a child
# row BY CONTENT. Fragments are never materialized -- 6,047 mesh rows would
# triple the entity table for no gain -- but they are deterministic, so they
# resolve back to a row at any time and survive the nightly rebuild that
# invalidates every rowid.
FRAGMENT_TABLES = {
    "condition":   ("trial_condition",   "nct_id", "condition"),
    "mesh":        ("trial_mesh",         "nct_id", "mesh_id"),
    "intervention":("trial_intervention", "nct_id", "intervention_name"),
    "phase":       ("trial_phase",        "nct_id", "phase"),
    "outcome":     ("trial_outcome",      "nct_id", None),      # by position
    "location":    ("trial_location",     "nct_id", "facility"),
    "submission":  ("drug_submission",    "application_number", "submission_number"),
    "product":     ("drug_product",       "application_number", "product_number"),
    "pi":          ("nih_project_pi",     "core_project_num", "profile_id"),
}


def parse_uri(uri: str) -> dict:
    """`trial:NCT1#mesh:D005355` -> kind, key, fragment parts."""
    base, _, frag = uri.partition("#")
    kind, _, key = base.partition(":")
    out = {"uri": uri, "base_uri": base, "kind": kind, "natural_key": key,
           "fragment": frag or None, "fragment_kind": None,
           "fragment_value": None}
    if frag:
        fk, _, fv = frag.partition(":")
        out["fragment_kind"], out["fragment_value"] = fk, fv
    return out


def entities(kind: str | None = None, topic: str | None = None,
             org_id: str | None = None, with_claims: bool | None = None,
             since: str | None = None, limit: int = 50,
             offset: int = 0) -> list[Row]:
    """Addressable records, across every source, in one place."""
    sql = "SELECT * FROM v_entity WHERE 1=1"
    params: list = []
    if kind:
        sql += " AND kind = ?"; params.append(kind)
    t, tp = _topic_clause(topic); sql += t; params += tp
    if org_id:
        sql += " AND org_id = ?"; params.append(org_id)
    if since:
        sql += " AND event_date >= ?"; params.append(since)
    if with_claims is True:
        sql += " AND n_claims > 0"
    elif with_claims is False:
        sql += " AND n_claims = 0"
    sql += " ORDER BY event_date DESC, uri"
    return _query(*_page(sql, params, limit, offset), view="v_entity")


def entity(uri: str) -> Row | None:
    """One entity with its claims. Accepts a fragment uri and resolves the
    child row it points at."""
    parts = parse_uri(uri)
    rows = _query("SELECT * FROM v_entity WHERE uri = ?", [parts["base_uri"]],
                  view="v_entity")
    if not rows:
        return None
    e = rows[0]
    e["parsed"] = parts
    e["claims"] = _query(
        "SELECT * FROM v_claim WHERE subject_uri = ? OR subject_uri LIKE ? "
        "ORDER BY extracted_at DESC", [uri, parts["base_uri"] + "#%"])
    if parts["fragment"]:
        e["fragment_row"] = resolve_fragment(uri)
    return e


def resolve_fragment(uri: str) -> Row | None:
    """Walk a `#fragment` back to the child row it addresses.

    By CONTENT, never by rowid: normalize drops and recreates these tables
    nightly, so row 4,127 in trial_mesh is a different fact tomorrow. Matching
    on (parent key, value) is what makes a claim durable.
    """
    p = parse_uri(uri)
    spec = FRAGMENT_TABLES.get(p["fragment_kind"] or "")
    if not spec or not p["fragment_value"]:
        return None
    table, parent_col, value_col = spec
    if value_col is None:                       # positional, e.g. outcome:0
        rows = _query(f"SELECT rowid AS _pos, * FROM {table} WHERE {parent_col}=? "
                      f"LIMIT 1 OFFSET ?", [p["natural_key"],
                                            int(p["fragment_value"])])
    else:
        rows = _query(f"SELECT * FROM {table} WHERE {parent_col}=? AND {value_col}=?",
                      [p["natural_key"], p["fragment_value"]])
    return rows[0] if rows else None


def claims(subject_uri: str | None = None, predicate: str | None = None,
           extracted_by: str | None = None, min_confidence: float | None = None,
           include_superseded: bool = False, limit: int = 100,
           offset: int = 0) -> list[Row]:
    sql = ("SELECT * FROM claim WHERE 1=1" if include_superseded
           else "SELECT * FROM v_claim WHERE 1=1")
    params: list = []
    if subject_uri:
        sql += " AND (subject_uri = ? OR subject_uri LIKE ?)"
        params += [subject_uri, subject_uri + "#%"]
    if predicate:
        sql += " AND predicate = ?"; params.append(predicate)
    if extracted_by:
        sql += " AND extracted_by = ?"; params.append(extracted_by)
    if min_confidence is not None:
        sql += " AND confidence >= ?"; params.append(float(min_confidence))
    sql += " ORDER BY extracted_at DESC, claim_id"
    return _query(*_page(sql, params, limit, offset), view="claim")


def add_claim(subject_uri: str, predicate: str, object_value: str | None = None,
              *, object_uri: str | None = None, object_type: str = "text",
              source_text: str | None = None, char_start: int | None = None,
              char_end: int | None = None, confidence: float | None = None,
              extracted_by: str, supersedes: int | None = None) -> Row:
    """Write one claim. The NLP layer's only write path.

    `extracted_by` is required and should carry a model VERSION, not just a
    name: when output quality shifts you need to know what changed.

    `supersedes` marks an older claim as replaced rather than deleting it.
    Re-extraction ADDS; nothing is overwritten, so a disagreement between two
    model versions stays visible instead of silently resolving.
    """
    if not subject_uri or not predicate:
        raise ApiError("subject_uri and predicate are required")
    if not extracted_by:
        raise ApiError("extracted_by is required -- include a model version")
    cx = _connect(write=True)
    try:
        cur = cx.execute(
            "INSERT INTO claim(subject_uri, predicate, object_value, object_uri,"
            " object_type, source_text, char_start, char_end, confidence,"
            " extracted_by, extracted_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,datetime('now'))",
            (subject_uri, predicate, object_value, object_uri, object_type,
             source_text, char_start, char_end, confidence, extracted_by))
        new_id = cur.lastrowid
        if supersedes:
            cx.execute("UPDATE claim SET superseded_by=? WHERE claim_id=?",
                       (new_id, int(supersedes)))
        cx.commit()
        return dict(cx.execute("SELECT * FROM claim WHERE claim_id=?",
                               (new_id,)).fetchone())
    except sqlite3.OperationalError as e:
        raise ApiError(str(e)) from e
    finally:
        cx.close()


# ---------------------------------------------------------------------------
# text units -- what the NLP layer actually reads
# ---------------------------------------------------------------------------

def _ctx():
    """A minimal RunContext for the textunits helpers, which expect one."""
    from datetime import datetime, timedelta, timezone
    from context import RunContext
    try:
        import tomllib
    except ModuleNotFoundError:      # Python < 3.11, or the wrong interpreter
        try:
            import tomli as tomllib  # type: ignore[no-redef]
        except ModuleNotFoundError:
            tomllib = None           # fall through to the default config
    cfg = {}
    try:
        if tomllib is None:
            raise RuntimeError("no TOML parser")
        with open(HERE / "config.toml", "rb") as fh:
            cfg = tomllib.load(fh)
    except Exception:
        # The textunits helpers only need paths and a contact string, so a
        # missing config degrades rather than crashing the page.
        cfg = {"general": {"contact_email": "api@local"}}
    now = datetime.now(timezone.utc)
    return RunContext(run_id=0, started_at=now,
                      deadline=now + timedelta(hours=1), config=cfg,
                      db_path=DB, raw_dir=RAW, cache_dir=HERE / "data" / "cache",
                      use_cache=False, dry_run=False)


def pending_text(model: str, kind: str | None = None, field: str | None = None,
                 topic: str | None = "core", max_chars: int | None = None,
                 limit: int = 50, guard: bool = True) -> list[Row]:
    """Text this model version has not processed, deduplicated.

    `guard=True` refuses the WHOLE batch if any unit is not sendable to a
    hosted model. Whole batch rather than a silent filter: dropping items
    quietly would make a prompt missing context look like a prompt that found
    nothing.
    """
    import textunits
    units = textunits.pending(_ctx(), model, kind=kind, field=field,
                              topic=topic, max_chars=max_chars, limit=limit)
    return textunits.guard(units) if guard else units


def mark_text_processed(text_sha256: str, model: str, status: str = "ok",
                        n_claims: int = 0, detail: str | None = None) -> None:
    """Record that a model saw this unit. Call it even when nothing was
    extracted -- status='empty' is what stops the unit being re-sent forever."""
    import textunits
    textunits.mark_processed(_ctx(), text_sha256, model, status=status,
                             n_claims=n_claims, detail=detail)


def text_savings() -> list[Row]:
    """What deduplication saved, per field. The justification for this layer."""
    import textunits
    return textunits.savings(_ctx())


def text_unit(text_sha256: str) -> Row | None:
    rows = _query("SELECT * FROM v_text_unit WHERE text_sha256 = ?",
                  [text_sha256], view="v_text_unit")
    if not rows:
        return None
    u = rows[0]
    u["full_text"] = _query("SELECT text FROM text_unit WHERE text_sha256=?",
                            [text_sha256])[0]["text"]
    u["refs"] = _query("SELECT subject_uri, field FROM text_ref "
                       "WHERE text_sha256=? ORDER BY subject_uri",
                       [text_sha256])
    return u


__all__ = [
    "ApiError", "health", "counts",
    "timeline", "trials", "trial", "grants", "drugs", "news",
    "orgs", "org", "people", "links",
    "provenance", "versions", "changes",
    "review_queue", "decide_review", "candidates",
    "entities", "entity", "claims", "add_claim", "parse_uri",
    "resolve_fragment",
    "pending_text", "mark_text_processed", "text_savings", "text_unit",
]
