"""
normalize.py — raw JSON to typed tables. Drop and rebuild, every run.

The derived layer is disposable by design. Raw is immutable and archived; if an
extraction path here turns out to be wrong you fix the function and re-run
`run_daily.py --only normalize` against data you already hold. No refetching.

Three things this module does that are worth knowing about:

  1. **Dates keep their precision.** Every date becomes three columns -- raw,
     normalized, precision -- via dates.partial_columns(). ClinicalTrials.gov
     mixes YYYY, YYYY-MM and YYYY-MM-DD in the same field, so a bare date
     column would silently claim precision the source never gave.

  2. **Relevance is scored here, not at query time.** query.cond expands
     semantically: "renal fibrosis" returns studies about acute kidney injury
     in cirrhosis. The fetcher lands everything and this layer records whether
     a scope term actually appears in the record (`match_kind = 'direct'`) or
     whether the study arrived only through MeSH expansion (`'expanded'`).
     Nothing is discarded -- an expanded hit may be relevant for a reason the
     term list does not yet capture.

  3. **Only the latest version populates `trial`.** Landing keeps every version
     of a changed record, so a natural key can have several rows in
     raw_record. `trial` holds current state; `trial_change` holds the diffs
     between versions, which is where enrollment cuts and completion-date slips
     actually show up.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from typing import Any, Iterable

import dates
from context import RunContext

log = logging.getLogger("biofetch")

# Fields whose changes between versions are worth recording as events.
WATCHED_FIELDS = ["overall_status", "enrollment", "primary_completion",
                  "start_date", "why_stopped", "study_type"]

DDL = """
DROP TABLE IF EXISTS trial;
CREATE TABLE trial (
    nct_id                   TEXT PRIMARY KEY,
    record_id                INTEGER NOT NULL,   -- provenance: which raw row
    brief_title              TEXT,
    official_title           TEXT,
    study_type               TEXT,
    overall_status           TEXT,
    why_stopped              TEXT,
    lead_sponsor             TEXT,
    lead_sponsor_class       TEXT,
    organization             TEXT,
    enrollment               INTEGER,
    enrollment_type          TEXT,
    -- dates: raw + normalized + precision, never padded silently
    last_update_raw          TEXT,
    last_update              TEXT,
    last_update_precision    TEXT,
    start_date_raw           TEXT,
    start_date               TEXT,
    start_date_precision     TEXT,
    primary_completion_raw   TEXT,
    primary_completion       TEXT,
    primary_completion_precision TEXT,
    completion_date_raw      TEXT,
    completion_date          TEXT,
    completion_date_precision TEXT,
    first_post_raw           TEXT,
    first_post               TEXT,
    first_post_precision     TEXT,
    has_results              INTEGER,
    -- locally computed relevance (see module docstring)
    match_kind               TEXT,               -- direct | mesh | expanded
    matched_terms            TEXT,
    n_matched                INTEGER DEFAULT 0,
    -- two-axis relevance: what the record is ABOUT, as distinct from how the
    -- query reached it (match_kind)
    topic                    TEXT,               -- core | adjacent | off_topic
    topic_basis              TEXT,               -- which rule fired
    kidney_hit               TEXT,
    fibrosis_hit             TEXT,
    molecule_hit             TEXT,
    topic_score              INTEGER DEFAULT 0,
    n_versions               INTEGER DEFAULT 1,
    first_seen_at            TEXT,
    last_seen_at             TEXT
);
CREATE INDEX ix_trial_sponsor ON trial(lead_sponsor);
CREATE INDEX ix_trial_status  ON trial(overall_status);
CREATE INDEX ix_trial_match   ON trial(match_kind);
-- topic is the parameter every API endpoint takes, and v_all is a five-way
-- UNION that would otherwise full-scan all of them.
CREATE INDEX ix_trial_topic   ON trial(topic);
CREATE INDEX ix_trial_updated ON trial(last_update);

DROP TABLE IF EXISTS trial_condition;
CREATE TABLE trial_condition (
    nct_id TEXT NOT NULL, condition TEXT NOT NULL, is_keyword INTEGER DEFAULT 0
);
CREATE INDEX ix_cond_nct ON trial_condition(nct_id);
CREATE INDEX ix_cond_val ON trial_condition(condition);

DROP TABLE IF EXISTS trial_intervention;
CREATE TABLE trial_intervention (
    nct_id TEXT NOT NULL, intervention_type TEXT, intervention_name TEXT
);
CREATE INDEX ix_iv_nct ON trial_intervention(nct_id);

DROP TABLE IF EXISTS trial_phase;
CREATE TABLE trial_phase (nct_id TEXT NOT NULL, phase TEXT NOT NULL);
CREATE INDEX ix_phase_nct ON trial_phase(nct_id);

DROP TABLE IF EXISTS trial_collaborator;
CREATE TABLE trial_collaborator (
    nct_id TEXT NOT NULL, collaborator TEXT, collaborator_class TEXT
);
CREATE INDEX ix_collab_nct   ON trial_collaborator(nct_id);
CREATE INDEX ix_collab_class ON trial_collaborator(collaborator_class);

DROP TABLE IF EXISTS trial_location;
CREATE TABLE trial_location (
    nct_id TEXT NOT NULL, facility TEXT, city TEXT, state TEXT, country TEXT
);
CREATE INDEX ix_loc_nct     ON trial_location(nct_id);
CREATE INDEX ix_loc_country ON trial_location(country);

-- The event stream: what changed between successive versions of a record.
-- Primary and secondary endpoints. 98% coverage. The endpoint IS the
-- programme's thesis: what a sponsor chose to measure says more about the
-- strategy than the indication label does.
DROP TABLE IF EXISTS trial_outcome;
CREATE TABLE trial_outcome (
    nct_id       TEXT NOT NULL,
    outcome_type TEXT NOT NULL,          -- primary | secondary
    measure      TEXT,
    time_frame   TEXT,
    description  TEXT
);
CREATE INDEX ix_out_nct  ON trial_outcome(nct_id);
CREATE INDEX ix_out_type ON trial_outcome(outcome_type);

-- One row per trial. 100% coverage on the criteria text itself.
DROP TABLE IF EXISTS trial_eligibility;
CREATE TABLE trial_eligibility (
    nct_id            TEXT PRIMARY KEY,
    sex               TEXT,
    minimum_age       TEXT,
    maximum_age       TEXT,
    healthy_volunteers INTEGER,
    std_ages          TEXT,
    criteria          TEXT
);

-- The MeSH terms ClinicalTrials.gov itself assigned. 92% coverage.
-- THIS IS THE EXPANSION, MADE VISIBLE. query.cond matches against these, which
-- is how "renal fibrosis" returned Otsuka tolvaptan trials in hyponatremia.
-- With this table the expansion is measurable and filterable instead of
-- mysterious.
DROP TABLE IF EXISTS trial_mesh;
CREATE TABLE trial_mesh (
    nct_id   TEXT NOT NULL,
    browse   TEXT NOT NULL,              -- condition | intervention
    relation TEXT NOT NULL,              -- mesh (direct) | ancestor (broader)
    mesh_id  TEXT,
    term     TEXT
);
CREATE INDEX ix_mesh_nct  ON trial_mesh(nct_id);
CREATE INDEX ix_mesh_term ON trial_mesh(term);

-- Cross-registry and grant identifiers the sponsor declared. 36 of 60 records
-- carry these, and type='NIH' holds real NIH grant numbers -- which makes the
-- ctgov -> RePORTER join EXACT rather than a name match. Also carries
-- EUDRACT_NUMBER and CTIS ids: the same trial's EU registration.
DROP TABLE IF EXISTS trial_secondary_id;
CREATE TABLE trial_secondary_id (
    nct_id   TEXT NOT NULL,
    id_type  TEXT,
    id_value TEXT,
    domain   TEXT
);
CREATE INDEX ix_secid_nct  ON trial_secondary_id(nct_id);
CREATE INDEX ix_secid_val  ON trial_secondary_id(id_value);
CREATE INDEX ix_secid_type ON trial_secondary_id(id_type);

-- Named investigators. Joins to NIH profile_id by name, and is the other half
-- of the grant -> trial chain.
DROP TABLE IF EXISTS trial_official;
CREATE TABLE trial_official (
    nct_id      TEXT NOT NULL,
    name        TEXT,
    role        TEXT,
    affiliation TEXT
);
CREATE INDEX ix_official_nct  ON trial_official(nct_id);
CREATE INDEX ix_official_name ON trial_official(name);

-- ---------------------------------------------------------------------------
-- POSTED RESULTS. Present on 166 of 1270 ctgov records (13%).
--
-- This is the only place in the whole pipeline with actual EFFICACY and SAFETY
-- numbers rather than descriptions of intent -- what a trial measured, in which
-- arm, with what value and confidence interval, and which adverse events
-- occurred at what rate. For an NLP layer it is also the ground truth a model's
-- claims can be checked against.
-- ---------------------------------------------------------------------------

-- One row per reported outcome measure.
DROP TABLE IF EXISTS trial_result_outcome;
CREATE TABLE trial_result_outcome (
    nct_id          TEXT NOT NULL,
    outcome_idx     INTEGER NOT NULL,     -- position, used to join measurements
    outcome_type    TEXT,                 -- PRIMARY | SECONDARY | OTHER_PRE_SPECIFIED
    title           TEXT,
    description     TEXT,
    time_frame      TEXT,
    param_type      TEXT,                 -- MEAN | MEDIAN | NUMBER | COUNT_OF_PARTICIPANTS
    dispersion_type TEXT,                 -- 95% Confidence Interval, Standard Deviation
    unit_of_measure TEXT,
    population_desc TEXT,
    reporting_status TEXT,
    n_analyses      INTEGER DEFAULT 0,
    PRIMARY KEY (nct_id, outcome_idx)
);
CREATE INDEX ix_rout_nct  ON trial_result_outcome(nct_id);
CREATE INDEX ix_rout_type ON trial_result_outcome(outcome_type);

-- The arms a measurement belongs to. Without these a number is meaningless --
-- group_id OG000 is only interpretable as "the drug arm" or "placebo" here.
DROP TABLE IF EXISTS trial_result_group;
CREATE TABLE trial_result_group (
    nct_id      TEXT NOT NULL,
    outcome_idx INTEGER,
    group_id    TEXT,                     -- OG000, EG001 ...
    scope       TEXT,                     -- outcome | adverse_event
    title       TEXT,
    description TEXT
);
CREATE INDEX ix_rgrp_nct ON trial_result_group(nct_id, outcome_idx);

-- The numbers themselves.
DROP TABLE IF EXISTS trial_result_measurement;
CREATE TABLE trial_result_measurement (
    nct_id      TEXT NOT NULL,
    outcome_idx INTEGER,
    class_title TEXT,
    category_title TEXT,
    group_id    TEXT,
    value       TEXT,                     -- TEXT: the registry sends "<0.001" etc
    lower_limit TEXT,
    upper_limit TEXT,
    spread      TEXT
);
CREATE INDEX ix_rmeas_nct ON trial_result_measurement(nct_id, outcome_idx);

-- Adverse events by term and arm.
DROP TABLE IF EXISTS trial_adverse_event;
CREATE TABLE trial_adverse_event (
    nct_id        TEXT NOT NULL,
    serious       INTEGER,                -- 1 = serious, 0 = other
    term          TEXT,
    organ_system  TEXT,
    assessment    TEXT,
    group_id      TEXT,
    num_affected  INTEGER,
    num_at_risk   INTEGER,
    num_events    INTEGER,
    notes         TEXT
);
CREATE INDEX ix_ae_nct  ON trial_adverse_event(nct_id);
CREATE INDEX ix_ae_term ON trial_adverse_event(term);

DROP TABLE IF EXISTS trial_change;
CREATE TABLE trial_change (
    nct_id      TEXT NOT NULL,
    field       TEXT NOT NULL,
    old_value   TEXT,
    new_value   TEXT,
    observed_at TEXT,
    old_record_id INTEGER,
    new_record_id INTEGER
);
CREATE INDEX ix_change_nct   ON trial_change(nct_id);
CREATE INDEX ix_change_field ON trial_change(field);
"""


# ---------------------------------------------------------------------------
# extraction
# ---------------------------------------------------------------------------

def _dig(obj: Any, *path: str) -> Any:
    cur = obj
    for p in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
    return cur


def _arr(obj: Any, *path: str) -> list:
    """Always a list. Array presence varies by study type, so nothing here may
    assume a field exists -- an observational record has armGroups and no
    interventions."""
    v = _dig(obj, *path)
    return v if isinstance(v, list) else []


def scope_terms(ctx: RunContext) -> list[str]:
    """Every term used for text matching, across all axes."""
    s = ctx.scope
    terms: list[str] = []
    for key in ("indications", "query_extra", "broad_terms", "targets",
                "molecules", "drugs"):
        terms += [t for t in (s.get(key) or []) if t]
    return terms


def topic_axes(ctx: RunContext) -> tuple[list[str], list[str], list[str]]:
    s = ctx.scope
    return ([t.lower() for t in (s.get("kidney_terms") or []) if t],
            [t.lower() for t in (s.get("fibrosis_terms") or []) if t],
            [t.lower() for t in ((s.get("molecules") or [])
                                 + (s.get("drugs") or [])
                                 + (s.get("targets") or [])) if t])


def score_topic(text: str, kidney: list[str], fibrosis: list[str],
                molecules: list[str], mode: str = "disease") -> dict:
    """Two-axis relevance, with the rule matched to what the SOURCE can carry.

    The original rule was `kidney AND (fibrosis OR molecule)`, which is right
    for a source that describes diseases. Applied everywhere it produced this,
    on live data:

        topic_focus.trials   227 core (100%)
        topic_focus.grants   422 core (61%)
        topic_focus.drugs      0 core, 325 off-topic     <-- wrong
        topic_focus.news       0 core, 411 off-topic     <-- wrong

    Zero core drugs, when openFDA's query is built ENTIRELY from the molecule
    list -- every one of those 329 applications matched a molecule that was
    asked for, and scoring then discarded all of them.

    The cause is structural. A drugsfda record's text is sponsor, brand,
    generic, ingredient and pharmacologic class. It contains no disease
    vocabulary at all, so `kidney` can never match and the AND can never be
    satisfied. The rule was asking a substance record to prove something it has
    no words for.

    So the rule depends on what kind of evidence the source carries:

      mode='disease'    the record describes a condition, so demand a kidney
                        signal. ctgov, reporter.
                            core      kidney AND (fibrosis OR molecule)
                            adjacent  kidney alone
      mode='substance'  the record names substances, not diseases. Naming a
                        watchlist molecule IS the topic evidence, because the
                        query already did the filtering. openFDA, news.
                            core      molecule OR (kidney AND fibrosis)
                            adjacent  kidney or fibrosis alone
      mode='query'      the record exists only because a topic phrase matched
                        in full-text search, so the evidence is the query term
                        itself. EDGAR FTS.
                            core      always

    `topic_basis` records which rule fired, so a surprising classification is
    self-explaining rather than requiring this docstring.
    """
    low = (text or "").lower()
    k = [t for t in kidney if t in low]
    f = [t for t in fibrosis if t in low]
    m = [t for t in molecules if t in low]

    if mode == "query":
        topic, basis = "core", "query_term"
    elif mode == "substance":
        if m:
            topic, basis = "core", "molecule_named"
        elif k and f:
            topic, basis = "core", "kidney+fibrosis"
        elif k or f:
            topic, basis = "adjacent", "kidney_or_fibrosis_only"
        else:
            topic, basis = "off_topic", "no_signal"
    else:                                     # disease
        if k and (f or m):
            topic, basis = "core", "kidney+" + ("fibrosis" if f else "molecule")
        elif k:
            topic, basis = "adjacent", "kidney_only"
        else:
            topic, basis = "off_topic", "no_kidney_signal"

    return {"topic": topic,
            "topic_basis": basis,
            "kidney_hit": ", ".join(k[:4]) or None,
            "fibrosis_hit": ", ".join(f[:4]) or None,
            "molecule_hit": ", ".join(m[:4]) or None,
            "topic_score": len(k) + 2 * len(f) + 3 * len(m)}


def mesh_terms(rec: dict) -> list[str]:
    """Every MeSH term the registry assigned, condition and intervention."""
    out = []
    for module in ("conditionBrowseModule", "interventionBrowseModule"):
        for group in ("meshes", "ancestors"):
            out += [m.get("term") for m in _arr(rec, "derivedSection", module, group)
                    if isinstance(m, dict) and m.get("term")]
    return out


def score_relevance(rec: dict, terms: list[str]) -> tuple[str, str, int]:
    """Three-way, because two was hiding the interesting case.

      direct   -- a scope term appears in the trial's own words
      mesh     -- no term in the text, but a term matches a MeSH label the
                  registry assigned, so the expansion is at least on-topic
      expanded -- neither: query.cond walked the MeSH tree to reach this

    Splitting 'mesh' out of 'expanded' matters because they need different
    handling. A mesh match is worth reviewing; a bare expansion is often another
    disease entirely -- searching renal fibrosis returned tolvaptan trials in
    hyponatremia via the kidney / water-electrolyte branch.

    Nothing is discarded either way. Filtering at ingest cannot be undone.
    """
    haystack = " ".join(filter(None, [
        _dig(rec, "protocolSection", "identificationModule", "briefTitle") or "",
        _dig(rec, "protocolSection", "identificationModule", "officialTitle") or "",
        " ".join(_arr(rec, "protocolSection", "conditionsModule", "conditions")),
        " ".join(_arr(rec, "protocolSection", "conditionsModule", "keywords")),
        _dig(rec, "protocolSection", "descriptionModule", "briefSummary") or "",
    ])).lower()
    hits = [t for t in terms if t.lower() in haystack]
    if hits:
        return "direct", ", ".join(hits), len(hits)
    mesh = " ".join(mesh_terms(rec)).lower()
    mesh_hits = [t for t in terms if t.lower() in mesh]
    if mesh_hits:
        return "mesh", ", ".join(mesh_hits), len(mesh_hits)
    return "expanded", "", 0


def trial_text(rec: dict) -> str:
    """Everything worth matching against, including the registry's own MeSH
    labels -- a trial tagged 'Fibrosis' by ClinicalTrials.gov counts even when
    the word never appears in the sponsor's prose."""
    p = ("protocolSection",)
    return " ".join(filter(None, [
        _dig(rec, *p, "identificationModule", "briefTitle") or "",
        _dig(rec, *p, "identificationModule", "officialTitle") or "",
        " ".join(_arr(rec, *p, "conditionsModule", "conditions")),
        " ".join(_arr(rec, *p, "conditionsModule", "keywords")),
        _dig(rec, *p, "descriptionModule", "briefSummary") or "",
        " ".join(i.get("name") or "" for i in
                 _arr(rec, *p, "armsInterventionsModule", "interventions")
                 if isinstance(i, dict)),
        " ".join(mesh_terms(rec)),
    ]))


def extract_trial(rec: dict, record_id: int, terms: list[str],
                  axes: tuple[list[str], list[str], list[str]] | None = None) -> dict:
    p = ("protocolSection",)
    kind, matched, n = score_relevance(rec, terms)
    row: dict[str, Any] = {
        "nct_id": _dig(rec, *p, "identificationModule", "nctId"),
        "record_id": record_id,
        "brief_title": _dig(rec, *p, "identificationModule", "briefTitle"),
        "official_title": _dig(rec, *p, "identificationModule", "officialTitle"),
        "study_type": _dig(rec, *p, "designModule", "studyType"),
        "overall_status": _dig(rec, *p, "statusModule", "overallStatus"),
        "why_stopped": _dig(rec, *p, "statusModule", "whyStopped"),
        "lead_sponsor": _dig(rec, *p, "sponsorCollaboratorsModule",
                             "leadSponsor", "name"),
        "lead_sponsor_class": _dig(rec, *p, "sponsorCollaboratorsModule",
                                    "leadSponsor", "class"),
        "organization": _dig(rec, *p, "identificationModule", "organization",
                             "fullName"),
        "enrollment": _dig(rec, *p, "designModule", "enrollmentInfo", "count"),
        "enrollment_type": _dig(rec, *p, "designModule", "enrollmentInfo", "type"),
        "match_kind": kind, "matched_terms": matched, "n_matched": n,
    }
    row.update(dates.partial_columns(
        "last_update", _dig(rec, *p, "statusModule",
                            "lastUpdatePostDateStruct", "date")))
    row.update(dates.partial_columns(
        "start_date", _dig(rec, *p, "statusModule", "startDateStruct", "date")))
    row.update(dates.partial_columns(
        "primary_completion", _dig(rec, *p, "statusModule",
                                   "primaryCompletionDateStruct", "date")))
    row.update(dates.partial_columns(
        "completion_date", _dig(rec, *p, "statusModule",
                                "completionDateStruct", "date")))
    row.update(dates.partial_columns(
        "first_post", _dig(rec, *p, "statusModule",
                           "studyFirstPostDateStruct", "date")))
    hr = rec.get("hasResults")
    row["has_results"] = int(hr) if isinstance(hr, bool) else None
    if axes:
        row.update(score_topic(trial_text(rec), *axes))
    else:
        row.update({"topic": None, "kidney_hit": None, "fibrosis_hit": None,
                    "molecule_hit": None, "topic_score": 0})
    return row


def extract_children(rec: dict) -> dict[str, list[dict]]:
    nct = _dig(rec, "protocolSection", "identificationModule", "nctId")
    p = ("protocolSection",)
    out: dict[str, list[dict]] = {}

    out["trial_condition"] = (
        [{"nct_id": nct, "condition": c, "is_keyword": 0}
         for c in _arr(rec, *p, "conditionsModule", "conditions") if c] +
        [{"nct_id": nct, "condition": k, "is_keyword": 1}
         for k in _arr(rec, *p, "conditionsModule", "keywords") if k])

    out["trial_intervention"] = [
        {"nct_id": nct, "intervention_type": i.get("type"),
         "intervention_name": i.get("name")}
        for i in _arr(rec, *p, "armsInterventionsModule", "interventions")
        if isinstance(i, dict)]

    out["trial_phase"] = [{"nct_id": nct, "phase": ph}
                          for ph in _arr(rec, *p, "designModule", "phases") if ph]

    out["trial_collaborator"] = [
        {"nct_id": nct, "collaborator": c.get("name"),
         "collaborator_class": c.get("class")}
        for c in _arr(rec, *p, "sponsorCollaboratorsModule", "collaborators")
        if isinstance(c, dict)]

    out["trial_outcome"] = (
        [{"nct_id": nct, "outcome_type": "primary",
          "measure": o.get("measure"), "time_frame": o.get("timeFrame"),
          "description": o.get("description")}
         for o in _arr(rec, *p, "outcomesModule", "primaryOutcomes")
         if isinstance(o, dict)] +
        [{"nct_id": nct, "outcome_type": "secondary",
          "measure": o.get("measure"), "time_frame": o.get("timeFrame"),
          "description": o.get("description")}
         for o in _arr(rec, *p, "outcomesModule", "secondaryOutcomes")
         if isinstance(o, dict)])

    elig = _dig(rec, *p, "eligibilityModule") or {}
    hv = elig.get("healthyVolunteers")
    out["trial_eligibility"] = [{
        "nct_id": nct,
        "sex": elig.get("sex"),
        "minimum_age": elig.get("minimumAge"),
        "maximum_age": elig.get("maximumAge"),
        "healthy_volunteers": int(hv) if isinstance(hv, bool) else None,
        "std_ages": ", ".join(_arr(rec, *p, "eligibilityModule", "stdAges")) or None,
        "criteria": elig.get("eligibilityCriteria"),
    }] if elig else []

    mesh_rows = []
    for module, browse in (("conditionBrowseModule", "condition"),
                           ("interventionBrowseModule", "intervention")):
        for group, relation in (("meshes", "mesh"), ("ancestors", "ancestor")):
            for m in _arr(rec, "derivedSection", module, group):
                if isinstance(m, dict):
                    mesh_rows.append({"nct_id": nct, "browse": browse,
                                      "relation": relation,
                                      "mesh_id": m.get("id"),
                                      "term": m.get("term")})
    out["trial_mesh"] = mesh_rows

    out["trial_secondary_id"] = [
        {"nct_id": nct, "id_type": x.get("type"), "id_value": x.get("id"),
         "domain": x.get("domain")}
        for x in _arr(rec, *p, "identificationModule", "secondaryIdInfos")
        if isinstance(x, dict) and x.get("id")]

    out["trial_official"] = [
        {"nct_id": nct, "name": o.get("name"), "role": o.get("role"),
         "affiliation": o.get("affiliation")}
        for o in _arr(rec, *p, "contactsLocationsModule", "overallOfficials")
        if isinstance(o, dict) and o.get("name")]

    # ---- posted results ---------------------------------------------------
    rs = rec.get("resultsSection") or {}
    outcomes, groups, meas, aes = [], [], [], []

    for idx, o in enumerate(_arr(rs, "outcomeMeasuresModule", "outcomeMeasures")):
        if not isinstance(o, dict):
            continue
        outcomes.append({
            "nct_id": nct, "outcome_idx": idx,
            "outcome_type": o.get("type"), "title": o.get("title"),
            "description": o.get("description"), "time_frame": o.get("timeFrame"),
            "param_type": o.get("paramType"),
            "dispersion_type": o.get("dispersionType"),
            "unit_of_measure": o.get("unitOfMeasure"),
            "population_desc": o.get("populationDescription"),
            "reporting_status": o.get("reportingStatus"),
            "n_analyses": len(o.get("analyses") or [])})
        for g in o.get("groups") or []:
            if isinstance(g, dict):
                groups.append({"nct_id": nct, "outcome_idx": idx,
                               "group_id": g.get("id"), "scope": "outcome",
                               "title": g.get("title"),
                               "description": g.get("description")})
        for cls in o.get("classes") or []:
            if not isinstance(cls, dict):
                continue
            for cat in cls.get("categories") or []:
                if not isinstance(cat, dict):
                    continue
                for m in cat.get("measurements") or []:
                    if isinstance(m, dict):
                        meas.append({
                            "nct_id": nct, "outcome_idx": idx,
                            "class_title": cls.get("title"),
                            "category_title": cat.get("title"),
                            "group_id": m.get("groupId"),
                            "value": m.get("value"),
                            "lower_limit": m.get("lowerLimit"),
                            "upper_limit": m.get("upperLimit"),
                            "spread": m.get("spread")})

    ae_mod = rs.get("adverseEventsModule") or {}
    for g in ae_mod.get("eventGroups") or []:
        if isinstance(g, dict):
            groups.append({"nct_id": nct, "outcome_idx": None,
                           "group_id": g.get("id"), "scope": "adverse_event",
                           "title": g.get("title"),
                           "description": g.get("description")})
    for serious, key in ((1, "seriousEvents"), (0, "otherEvents")):
        for e in ae_mod.get(key) or []:
            if not isinstance(e, dict):
                continue
            for st in e.get("stats") or []:
                if isinstance(st, dict):
                    aes.append({
                        "nct_id": nct, "serious": serious,
                        "term": e.get("term"),
                        "organ_system": e.get("organSystem"),
                        "assessment": e.get("assessmentType"),
                        "group_id": st.get("groupId"),
                        "num_affected": st.get("numAffected"),
                        "num_at_risk": st.get("numAtRisk"),
                        "num_events": st.get("numEvents"),
                        "notes": e.get("notes")})

    out["trial_result_outcome"] = outcomes
    out["trial_result_group"] = groups
    out["trial_result_measurement"] = meas
    out["trial_adverse_event"] = aes

    out["trial_location"] = [
        {"nct_id": nct, "facility": l.get("facility"), "city": l.get("city"),
         "state": l.get("state"), "country": l.get("country")}
        for l in _arr(rec, *p, "contactsLocationsModule", "locations")
        if isinstance(l, dict)]
    return out


# ---------------------------------------------------------------------------
# rebuild
# ---------------------------------------------------------------------------

def rebuild(ctx: RunContext) -> dict[str, int]:
    """Rebuild every derived table from raw, for every source that has data.

    Called by run_daily's normalize phase. Sources with no raw records are
    skipped silently -- a disabled or unbuilt source is not an error here.
    """
    counts = _rebuild_ctgov(ctx)
    counts.update(_rebuild_openfda(ctx))
    counts.update(_rebuild_reporter(ctx))
    counts.update(_rebuild_rss(ctx))
    counts.update(_rebuild_edgar(ctx))
    counts.update(_rebuild_edgar_fts(ctx))
    counts.update(_rebuild_entity(ctx))
    counts.update(_build_views(ctx))
    # Text units last: they harvest FROM the derived tables, so everything
    # they read must already exist. Safe to re-run -- units are keyed by
    # content hash, so a rebuild recreates identical rows and the
    # text_processed ledger stays valid.
    try:
        import textunits
        counts.update({f"text_{k}": v for k, v in textunits.harvest(ctx).items()})
    except Exception as e:
        log.warning("textunits harvest skipped: %s: %s", type(e).__name__, e)
    log.info("normalize: %s",
             ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    return counts


def _rebuild_ctgov(ctx: RunContext) -> dict[str, int]:
    terms = scope_terms(ctx)
    axes = topic_axes(ctx)
    counts: dict[str, int] = {}

    with ctx.connect() as cx:
        try:
            cx.execute("SELECT 1 FROM raw_record LIMIT 1")
        except sqlite3.OperationalError:
            log.warning("normalize: no raw_record table yet, nothing to do")
            return {"trial": 0}

        cx.executescript(DDL)

        # Latest version per natural key. Landing stores every version of a
        # changed record, so without this `trial` would have duplicate NCT ids.
        latest = cx.execute("""
            SELECT r.record_id, r.natural_key, r.payload, r.first_seen_at,
                   r.last_seen_at, v.n_versions
            FROM raw_record r
            JOIN (SELECT natural_key, MAX(record_id) AS rid,
                         COUNT(*) AS n_versions
                  FROM raw_record WHERE source='ctgov' AND natural_key IS NOT NULL
                  GROUP BY natural_key) v
              ON v.rid = r.record_id
            WHERE r.source='ctgov'
        """).fetchall()

        trials: list[dict] = []
        children: dict[str, list[dict]] = {}
        for row in latest:
            rec = json.loads(row["payload"])
            t = extract_trial(rec, row["record_id"], terms, axes)
            if not t["nct_id"]:
                log.warning("normalize: record_id %s has no nctId, skipped",
                            row["record_id"])
                continue
            t["n_versions"] = row["n_versions"]
            t["first_seen_at"] = row["first_seen_at"]
            t["last_seen_at"] = row["last_seen_at"]
            trials.append(t)
            for table, rows in extract_children(rec).items():
                children.setdefault(table, []).extend(rows)

        counts["trial"] = _insert(cx, "trial", trials)
        for table, rows in children.items():
            counts[table] = _insert(cx, table, rows)

        counts["trial_change"] = _build_changes(cx, terms, axes)
        cx.commit()

    return counts


def _insert(cx: sqlite3.Connection, table: str, rows: Iterable[dict]) -> int:
    rows = list(rows)
    if not rows:
        return 0
    cols = list(rows[0].keys())
    sql = (f"INSERT INTO {table}({','.join(cols)}) "
           f"VALUES ({','.join('?' * len(cols))})")
    cx.executemany(sql, [tuple(r.get(c) for c in cols) for r in rows])
    return len(rows)


def _build_changes(cx: sqlite3.Connection, terms: list[str],
                   axes: tuple[list[str], list[str], list[str]]) -> int:
    """Diff successive versions of each record on the watched fields.

    This is the actual signal: the registry reports current state, so an
    enrollment cut or a completion-date slip exists only as the difference
    between two versions we happened to store.
    """
    keys = [r[0] for r in cx.execute(
        "SELECT natural_key FROM raw_record WHERE source='ctgov' "
        "AND natural_key IS NOT NULL GROUP BY natural_key HAVING COUNT(*) > 1")]
    if not keys:
        return 0

    inserted = 0
    for key in keys:
        versions = cx.execute(
            "SELECT record_id, payload, first_seen_at FROM raw_record "
            "WHERE source='ctgov' AND natural_key=? ORDER BY record_id", (key,)
        ).fetchall()
        prev = None
        for v in versions:
            cur = extract_trial(json.loads(v["payload"]), v["record_id"],
                                terms, axes)
            if prev is not None:
                for field in WATCHED_FIELDS:
                    a, b = prev[0].get(field), cur.get(field)
                    if a != b:
                        cx.execute(
                            "INSERT INTO trial_change(nct_id, field, old_value, "
                            "new_value, observed_at, old_record_id, new_record_id) "
                            "VALUES (?,?,?,?,?,?,?)",
                            (key, field, str(a) if a is not None else None,
                             str(b) if b is not None else None,
                             v["first_seen_at"], prev[1], v["record_id"]))
                        inserted += 1
            prev = (cur, v["record_id"])
    return inserted


# ===========================================================================
# openFDA
# ===========================================================================

OPENFDA_DDL = """
DROP TABLE IF EXISTS drug_application;
CREATE TABLE drug_application (
    application_number TEXT PRIMARY KEY,
    record_id        INTEGER NOT NULL,
    application_type TEXT,               -- NDA | ANDA | BLA
    sponsor_raw      TEXT,
    unii             TEXT,
    pharm_class      TEXT,
    brand_names      TEXT,
    n_submissions    INTEGER DEFAULT 0,
    n_products       INTEGER DEFAULT 0,
    latest_submission_raw TEXT,
    latest_submission     TEXT,
    latest_submission_precision TEXT,
    n_versions       INTEGER DEFAULT 1,
    topic            TEXT,
    topic_basis      TEXT,
    kidney_hit       TEXT,
    fibrosis_hit     TEXT,
    molecule_hit     TEXT,
    topic_score      INTEGER DEFAULT 0,
    first_seen_at    TEXT,
    last_seen_at     TEXT
);
CREATE INDEX ix_app_sponsor ON drug_application(sponsor_raw);
CREATE INDEX ix_app_type  ON drug_application(application_type);
CREATE INDEX ix_app_topic ON drug_application(topic);
CREATE INDEX ix_app_date  ON drug_application(latest_submission);

DROP TABLE IF EXISTS drug_submission;
CREATE TABLE drug_submission (
    application_number TEXT NOT NULL,
    submission_type    TEXT,
    submission_number  TEXT,
    status             TEXT,
    review_priority    TEXT,
    class_code         TEXT,
    status_date_raw    TEXT,
    status_date        TEXT,
    status_date_precision TEXT
);
CREATE INDEX ix_sub_app  ON drug_submission(application_number);
CREATE INDEX ix_sub_date ON drug_submission(status_date);

DROP TABLE IF EXISTS drug_product;
CREATE TABLE drug_product (
    application_number TEXT NOT NULL,
    product_number     TEXT,
    brand_name         TEXT,
    dosage_form        TEXT,
    route              TEXT,
    marketing_status   TEXT,
    te_code            TEXT,
    reference_drug     TEXT,
    ingredient         TEXT,
    strength           TEXT
);
CREATE INDEX ix_prod_app    ON drug_product(application_number);
CREATE INDEX ix_prod_status ON drug_product(marketing_status);
"""


def _app_type(app_no: str | None) -> str | None:
    if not app_no:
        return None
    for prefix in ("ANDA", "NDA", "BLA"):
        if app_no.upper().startswith(prefix):
            return prefix
    return None


def _rebuild_openfda(ctx: RunContext) -> dict[str, int]:
    counts: dict[str, int] = {}
    axes = topic_axes(ctx)
    with ctx.connect() as cx:
        rows = _latest_per_key(cx, "openfda")
        if rows is None:
            return counts
        cx.executescript(OPENFDA_DDL)

        apps, subs, prods = [], [], []
        for row in rows:
            rec = json.loads(row["payload"])
            app = rec.get("application_number")
            if not app:
                continue
            sub_rows = [s for s in (rec.get("submissions") or [])
                        if isinstance(s, dict)]
            prod_rows = [p for p in (rec.get("products") or [])
                         if isinstance(p, dict)]
            of = rec.get("openfda") or {}

            latest = max((s.get("submission_status_date") for s in sub_rows
                          if s.get("submission_status_date")), default=None)
            a = {"application_number": app, "record_id": row["record_id"],
                 "application_type": _app_type(app),
                 "sponsor_raw": rec.get("sponsor_name"),
                 # every openfda.* field is an array even when single-valued
                 "unii": (of.get("unii") or [None])[0],
                 "pharm_class": (of.get("pharm_class_epc") or [None])[0],
                 "brand_names": ", ".join(of.get("brand_name") or []) or None,
                 "n_submissions": len(sub_rows), "n_products": len(prod_rows),
                 "n_versions": row["n_versions"]}
            # openFDA has no indication field, so the matchable text is the
            # sponsor, brand and ingredient names plus the EPC pharm class.
            a["first_seen_at"] = row["first_seen_at"]
            a["last_seen_at"] = row["last_seen_at"]
            a.update(score_topic(" ".join(filter(None, [
                rec.get("sponsor_name"),
                " ".join(of.get("brand_name") or []),
                " ".join(of.get("generic_name") or []),
                " ".join(of.get("pharm_class_epc") or []),
                " ".join(i.get("name") or "" for p_ in prod_rows
                         for i in (p_.get("active_ingredients") or [])
                         if isinstance(i, dict)),
            ])), *axes, mode="substance"))
            a.update(dates.partial_columns("latest_submission", latest))
            apps.append(a)

            for s in sub_rows:
                d = {"application_number": app,
                     "submission_type": s.get("submission_type"),
                     "submission_number": s.get("submission_number"),
                     "status": s.get("submission_status"),
                     "review_priority": s.get("review_priority"),
                     "class_code": s.get("submission_class_code")}
                d.update(dates.partial_columns(
                    "status_date", s.get("submission_status_date")))
                subs.append(d)

            for p in prod_rows:
                ings = [i for i in (p.get("active_ingredients") or [])
                        if isinstance(i, dict)]
                prods.append({
                    "application_number": app,
                    "product_number": p.get("product_number"),
                    "brand_name": p.get("brand_name"),
                    "dosage_form": p.get("dosage_form"),
                    "route": p.get("route"),
                    "marketing_status": p.get("marketing_status"),
                    "te_code": p.get("te_code"),
                    "reference_drug": p.get("reference_drug"),
                    "ingredient": ings[0].get("name") if ings else None,
                    "strength": ings[0].get("strength") if ings else None})

        counts["drug_application"] = _insert(cx, "drug_application", apps)
        counts["drug_submission"] = _insert(cx, "drug_submission", subs)
        counts["drug_product"] = _insert(cx, "drug_product", prods)
        cx.commit()
    return counts


# ===========================================================================
# NIH RePORTER
# ===========================================================================

REPORTER_DDL = """
DROP TABLE IF EXISTS nih_project;
CREATE TABLE nih_project (
    core_project_num TEXT NOT NULL,      -- the PROGRAMME (stable across years)
    fiscal_year      INTEGER,
    project_num      TEXT,               -- year + amendment; NOT the identity
    record_id        INTEGER NOT NULL,
    activity_code    TEXT,
    ic_code          TEXT,
    ic_name          TEXT,
    award_amount     INTEGER,
    award_notice_date_raw TEXT,
    award_notice_date     TEXT,
    award_notice_date_precision TEXT,
    project_title    TEXT,
    abstract         TEXT,
    org_uei          TEXT,
    org_name         TEXT,
    match_kind       TEXT,
    matched_terms    TEXT,
    topic            TEXT,
    topic_basis      TEXT,
    kidney_hit       TEXT,
    fibrosis_hit     TEXT,
    molecule_hit     TEXT,
    topic_score      INTEGER DEFAULT 0,
    first_seen_at    TEXT,
    last_seen_at     TEXT,
    PRIMARY KEY (core_project_num, fiscal_year)
);
CREATE INDEX ix_proj_core ON nih_project(core_project_num);
CREATE INDEX ix_proj_fy    ON nih_project(fiscal_year);
CREATE INDEX ix_proj_topic ON nih_project(topic);
CREATE INDEX ix_proj_date  ON nih_project(award_notice_date);
CREATE INDEX ix_proj_uei   ON nih_project(org_uei);

DROP TABLE IF EXISTS nih_project_pi;
CREATE TABLE nih_project_pi (
    core_project_num TEXT NOT NULL,
    fiscal_year      INTEGER,
    profile_id       INTEGER,            -- the durable PERSON identifier
    pi_name          TEXT,
    is_contact_pi    INTEGER DEFAULT 0
);
CREATE INDEX ix_pi_profile ON nih_project_pi(profile_id);
CREATE INDEX ix_pi_core    ON nih_project_pi(core_project_num);

DROP TABLE IF EXISTS nih_org;
CREATE TABLE nih_org (
    uei      TEXT PRIMARY KEY,
    org_name TEXT,
    city     TEXT,
    state    TEXT,
    country  TEXT,
    n_projects INTEGER DEFAULT 0
);

-- One row per programme: the correct unit for funding momentum. Counting
-- project_num instead would count every renewal year as a separate grant.
DROP VIEW IF EXISTS nih_programme;
CREATE VIEW nih_programme AS
SELECT core_project_num,
       COUNT(*)                AS years_funded,
       MIN(fiscal_year)        AS first_fy,
       MAX(fiscal_year)        AS last_fy,
       SUM(award_amount)       AS total_awarded,
       MAX(award_amount)       AS latest_award,
       MIN(project_title)      AS title,
       MIN(org_name)           AS org_name
FROM nih_project GROUP BY core_project_num;
"""


def _rebuild_reporter(ctx: RunContext) -> dict[str, int]:
    counts: dict[str, int] = {}
    terms = scope_terms(ctx)
    axes = topic_axes(ctx)
    with ctx.connect() as cx:
        rows = _latest_per_key(cx, "reporter")
        if rows is None:
            return counts
        cx.executescript(REPORTER_DDL)

        projects, pis, orgs = [], [], {}
        for row in rows:
            rec = json.loads(row["payload"])
            core = rec.get("core_project_num")
            if not core:
                continue
            org = rec.get("organization") or {}
            ic = rec.get("agency_ic_admin") or {}
            # org_city is populated while the legacy `city` key is None
            uei = org.get("primary_uei") or (org.get("org_ueis") or [None])[0]
            haystack = " ".join(filter(None, [rec.get("project_title"),
                                              rec.get("abstract_text")])).lower()
            hits = [t for t in terms if t.lower() in haystack]

            p = {"core_project_num": core, "fiscal_year": rec.get("fiscal_year"),
                 "project_num": rec.get("project_num"),
                 "record_id": row["record_id"],
                 "activity_code": rec.get("activity_code"),
                 "ic_code": ic.get("code"), "ic_name": ic.get("name"),
                 "award_amount": rec.get("award_amount"),
                 "project_title": rec.get("project_title"),
                 "abstract": rec.get("abstract_text"),
                 "org_uei": uei, "org_name": org.get("org_name"),
                 "match_kind": "direct" if hits else "expanded",
                 "matched_terms": ", ".join(hits)}
            p.update(score_topic(haystack, *axes))
            p["first_seen_at"] = row["first_seen_at"]
            p["last_seen_at"] = row["last_seen_at"]
            p.update(dates.partial_columns("award_notice_date",
                                            rec.get("award_notice_date")))
            projects.append(p)

            for pi in (rec.get("principal_investigators") or []):
                if isinstance(pi, dict):
                    pis.append({"core_project_num": core,
                                "fiscal_year": rec.get("fiscal_year"),
                                "profile_id": pi.get("profile_id"),
                                "pi_name": pi.get("full_name"),
                                "is_contact_pi": int(bool(pi.get("is_contact_pi")))})
            if uei:
                orgs[uei] = {"uei": uei, "org_name": org.get("org_name"),
                             "city": org.get("org_city"),
                             "state": org.get("org_state"),
                             "country": org.get("org_country"),
                             "n_projects": 0}

        counts["nih_project"] = _insert(cx, "nih_project", projects)
        counts["nih_project_pi"] = _insert(cx, "nih_project_pi", pis)
        counts["nih_org"] = _insert(cx, "nih_org", list(orgs.values()))
        cx.execute("UPDATE nih_org SET n_projects = (SELECT COUNT(*) FROM "
                   "nih_project p WHERE p.org_uei = nih_org.uei)")
        cx.commit()
    return counts


# ===========================================================================
# RSS
# ===========================================================================

RSS_DDL = """
DROP TABLE IF EXISTS article;
CREATE TABLE article (
    identity_key  TEXT PRIMARY KEY,
    record_id     INTEGER NOT NULL,
    feed          TEXT,
    feed_kind     TEXT,                  -- wire | trade
    title         TEXT,
    url           TEXT,
    creator       TEXT,
    language      TEXT,
    categories    TEXT,
    has_full_text INTEGER DEFAULT 0,
    published_raw TEXT,
    published     TEXT,
    published_tz_source TEXT,            -- explicit | assumed:<tz>
    match_kind    TEXT,
    matched_terms TEXT,
    topic         TEXT,
    topic_basis   TEXT,
    kidney_hit    TEXT,
    fibrosis_hit  TEXT,
    molecule_hit  TEXT,
    topic_score   INTEGER DEFAULT 0,
    n_versions    INTEGER DEFAULT 1,
    first_seen_at TEXT,
    last_seen_at  TEXT
);
CREATE INDEX ix_art_feed ON article(feed);
CREATE INDEX ix_art_pub  ON article(published);
CREATE INDEX ix_art_match ON article(match_kind);
CREATE INDEX ix_art_topic ON article(topic);

DROP TABLE IF EXISTS article_mention;
CREATE TABLE article_mention (
    identity_key  TEXT NOT NULL,
    mention_type  TEXT NOT NULL,         -- ticker|nct|us_patent|money|phase|company
    mention_value TEXT NOT NULL,
    match_method  TEXT,                  -- regex | regex_ticker | name_stem
    confidence    REAL
);
CREATE INDEX ix_mention_key  ON article_mention(identity_key);
CREATE INDEX ix_mention_type ON article_mention(mention_type, mention_value);
"""

# Layer 1: deterministic. Free, high precision, and it resolves a surprising
# share of the work before any language model is involved.
PATTERNS = {
    "ticker": re.compile(
        r"\((?:NASDAQ|NYSE|NYSE American|OTCQB|OTCQX|TSX|AMEX)[:\s]+([A-Z.]{1,6})\)"),
    "nct": re.compile(r"\b(NCT\d{8})\b", re.I),
    "us_patent": re.compile(r"U\.?S\.?\s?Patent\s?(?:No\.?)?\s?([\d,]{7,12})", re.I),
    "money": re.compile(r"\$\s?([\d,.]+)\s?(million|billion|M\b|B\b)", re.I),
    # re.I matters: trade press writes "phase 3" in lowercase constantly
    "phase": re.compile(r"\bPhase\s?(1/2|I/II|1|2|3|4|I{1,3})\b", re.I),
}


def _rebuild_rss(ctx: RunContext) -> dict[str, int]:
    counts: dict[str, int] = {}
    terms = scope_terms(ctx)
    axes = topic_axes(ctx)
    companies = ctx.scope.get("companies") or []

    with ctx.connect() as cx:
        sources = [r[0] for r in cx.execute(
            "SELECT DISTINCT source FROM raw_record WHERE source LIKE 'rss_%'")]
        if not sources:
            return counts
        cx.executescript(RSS_DDL)

        articles, mentions = [], []
        for src in sources:
            rows = _latest_per_key(cx, src) or []
            for row in rows:
                rec = json.loads(row["payload"])
                key = rec.get("identity_key")
                if not key:
                    continue
                blob = " ".join(filter(None, [rec.get("title"),
                                              rec.get("description")]))
                low = blob.lower()
                hits = [t for t in terms if t.lower() in low]
                desc = rec.get("description") or ""

                articles.append({
                    "identity_key": key, "record_id": row["record_id"],
                    "feed": rec.get("feed"), "feed_kind": rec.get("feed_kind"),
                    "title": rec.get("title"),
                    "url": rec.get("canonical_url") or rec.get("link"),
                    "creator": rec.get("creator"),
                    "language": rec.get("language"),
                    "categories": ", ".join(
                        [c for c in (rec.get("categories") or []) if c]) or None,
                    "has_full_text": int(len(desc) > 400),
                    "published_raw": rec.get("published_raw"),
                    "published": rec.get("published_utc"),
                    "published_tz_source": rec.get("published_tz_source"),
                    "match_kind": "direct" if hits else "unmatched",
                    "matched_terms": ", ".join(hits),
                    **score_topic(blob, *axes, mode="substance"),
                    "n_versions": row["n_versions"],
                    "first_seen_at": row["first_seen_at"],
                    "last_seen_at": row["last_seen_at"]})

                for kind, rx in PATTERNS.items():
                    for m in set(rx.findall(blob)):
                        val = m if isinstance(m, str) else " ".join(m)
                        mentions.append({"identity_key": key,
                                          "mention_type": kind,
                                          "mention_value": val,
                                          "match_method": "regex",
                                          "confidence": 0.95})

                # Identifier regexes only fire on primary sources. Trade press
                # names companies in prose, so a gazetteer does what no regex
                # can -- and it is the ONLY way to resolve private companies,
                # which have no ticker at all.
                tickers = set(PATTERNS["ticker"].findall(blob))
                for co in companies:
                    name = co.get("name") or ""
                    stem = name.split()[0].lower() if name else ""
                    if stem and stem in low:
                        by_ticker = bool(co.get("ticker")) and co["ticker"] in tickers
                        mentions.append({
                            "identity_key": key, "mention_type": "company",
                            "mention_value": name,
                            "match_method": "regex_ticker" if by_ticker
                                            else "name_stem",
                            "confidence": 0.95 if by_ticker else 0.70})

        counts["article"] = _insert(cx, "article", articles)
        counts["article_mention"] = _insert(cx, "article_mention", mentions)
        cx.commit()
    return counts


# ===========================================================================
# shared
# ===========================================================================

def _latest_per_key(cx: sqlite3.Connection, source: str):
    """Latest version per natural key, or None if the source has no raw records.

    Landing keeps every version of a changed record, so without this the
    derived tables would hold duplicate keys.
    """
    try:
        cx.execute("SELECT 1 FROM raw_record LIMIT 1")
    except sqlite3.OperationalError:
        return None
    n = cx.execute("SELECT COUNT(*) FROM raw_record WHERE source=?",
                   (source,)).fetchone()[0]
    if not n:
        return None
    return cx.execute("""
        SELECT r.record_id, r.natural_key, r.payload, r.first_seen_at,
               r.last_seen_at, v.n_versions
        FROM raw_record r
        JOIN (SELECT natural_key, MAX(record_id) AS rid, COUNT(*) AS n_versions
              FROM raw_record WHERE source=? AND natural_key IS NOT NULL
              GROUP BY natural_key) v ON v.rid = r.record_id
        WHERE r.source=?
    """, (source, source)).fetchall()


# ===========================================================================
# Query views
# ===========================================================================

# Built last, over whatever tables exist. These are the intended query surface:
# flat, one row per thing, no JSON, no manual joins. Every one filters to
# topic='core' by default -- the underlying tables keep everything, so widening
# is a query change, never a refetch.
VIEWS_SQL = {

# One row per kidney-fibrosis trial, with the child tables folded in. This is
# the view to query instead of assembling six joins by hand every time.
"v_trial": """
CREATE VIEW v_trial AS
SELECT t.nct_id, t.topic, t.topic_score, t.overall_status, t.study_type,
       t.lead_sponsor, t.lead_sponsor_class,
       t.enrollment, t.enrollment_type,
       t.start_date, t.start_date_precision,
       t.primary_completion, t.primary_completion_precision,
       t.last_update, t.why_stopped, t.has_results,
       t.kidney_hit, t.fibrosis_hit, t.molecule_hit,
       t.match_kind, t.brief_title,
       (SELECT GROUP_CONCAT(ph.phase, ' / ') FROM trial_phase ph
         WHERE ph.nct_id = t.nct_id)                        AS phases,
       (SELECT GROUP_CONCAT(c.condition, '; ') FROM trial_condition c
         WHERE c.nct_id = t.nct_id AND c.is_keyword = 0)     AS conditions,
       (SELECT GROUP_CONCAT(i.intervention_name, '; ') FROM trial_intervention i
         WHERE i.nct_id = t.nct_id)                          AS interventions,
       (SELECT o.measure FROM trial_outcome o
         WHERE o.nct_id = t.nct_id AND o.outcome_type = 'primary' LIMIT 1)
                                                             AS primary_endpoint,
       (SELECT COUNT(*) FROM trial_location l WHERE l.nct_id = t.nct_id)
                                                             AS n_sites,
       (SELECT GROUP_CONCAT(DISTINCT l.country) FROM trial_location l
         WHERE l.nct_id = t.nct_id)                           AS countries,
       (SELECT COUNT(*) FROM trial_collaborator co
         WHERE co.nct_id = t.nct_id AND co.collaborator_class = 'NIH')
                                                             AS nih_collaborators,
       (SELECT m.org_id FROM org_mention m
         WHERE m.source_table='trial' AND m.source_key=t.nct_id
           AND m.role='sponsor' LIMIT 1)                      AS org_id
FROM trial t
""",

# Competitive rollup. 78 distinct sponsors in 100 trials, so this is also where
# the entity resolution problem becomes visible.
"v_sponsor": """
CREATE VIEW v_sponsor AS
SELECT lead_sponsor, lead_sponsor_class,
       COUNT(*)                                              AS trials,
       SUM(topic = 'core')                                    AS core_trials,
       SUM(overall_status = 'RECRUITING')                     AS recruiting,
       SUM(overall_status = 'TERMINATED')                     AS terminated,
       SUM(overall_status = 'UNKNOWN')                        AS stale_records,
       SUM(enrollment)                                        AS total_enrollment,
       MAX(last_update)                                       AS last_activity
FROM trial WHERE lead_sponsor IS NOT NULL
GROUP BY lead_sponsor, lead_sponsor_class
""",

# What MeSH expansion actually dragged in. If these terms are unrelated to
# kidney fibrosis, the query terms are too broad.
"v_expansion": """
CREATE VIEW v_expansion AS
SELECT m.term, m.relation, COUNT(DISTINCT m.nct_id) AS trials
FROM trial_mesh m JOIN trial t USING (nct_id)
WHERE t.topic = 'off_topic'
GROUP BY m.term, m.relation
""",

# Registry edits: enrollment cuts, status flips, completion-date slips. The
# registry reports current state, so these exist only as diffs between versions.
"v_change": """
CREATE VIEW v_change AS
SELECT c.observed_at, c.nct_id, t.lead_sponsor, t.topic, c.field,
       c.old_value, c.new_value, t.brief_title
FROM trial_change c LEFT JOIN trial t USING (nct_id)
""",

# FDA applications whose sponsor, brand, ingredient or EPC class touches the
# kidney/fibrosis space.
"v_drug": """
CREATE VIEW v_drug AS
SELECT a.application_number, a.application_type, a.topic, a.sponsor_raw,
       a.pharm_class, a.unii, a.brand_names,
       a.latest_submission, a.latest_submission_precision,
       a.n_submissions, a.n_products,
       a.kidney_hit, a.fibrosis_hit, a.molecule_hit,
       (SELECT GROUP_CONCAT(DISTINCT p.marketing_status) FROM drug_product p
         WHERE p.application_number = a.application_number) AS marketing_status,
       (SELECT GROUP_CONCAT(DISTINCT p.ingredient) FROM drug_product p
         WHERE p.application_number = a.application_number) AS ingredients,
       (SELECT MIN(s.status_date) FROM drug_submission s
         WHERE s.application_number = a.application_number
           AND s.submission_type = 'ORIG')                  AS original_approval
FROM drug_application a
""",

# One row per NIH programme, not per project-year. Counting project_num would
# inflate momentum unevenly -- long-running programmes inflate most.
"v_grant": """
CREATE VIEW v_grant AS
SELECT p.core_project_num, MIN(p.project_title) AS title,
       MAX(p.topic) AS topic, MAX(p.topic_score) AS topic_score,
       COUNT(*) AS years_funded,
       MIN(p.fiscal_year) AS first_fy, MAX(p.fiscal_year) AS last_fy,
       SUM(p.award_amount) AS total_awarded,
       MAX(p.award_amount) AS latest_award,
       MIN(p.activity_code) AS activity_code, MIN(p.ic_code) AS ic,
       MIN(p.org_name) AS org_name, MIN(p.org_uei) AS org_uei,
       MAX(p.award_notice_date) AS latest_award_date,
       (SELECT GROUP_CONCAT(DISTINCT pi.pi_name) FROM nih_project_pi pi
         WHERE pi.core_project_num = p.core_project_num)      AS investigators,
       (SELECT GROUP_CONCAT(DISTINCT pi.profile_id) FROM nih_project_pi pi
         WHERE pi.core_project_num = p.core_project_num)      AS profile_ids
FROM nih_project p GROUP BY p.core_project_num
""",

# News with what was extracted from it.
"v_news": """
CREATE VIEW v_news AS
SELECT a.identity_key, a.published, a.published_tz_source, a.feed,
       a.feed_kind, a.topic,
       a.title, a.url, a.language,
       a.kidney_hit, a.fibrosis_hit, a.molecule_hit,
       (SELECT GROUP_CONCAT(m.mention_value) FROM article_mention m
         WHERE m.identity_key = a.identity_key AND m.mention_type = 'ticker')
                                                              AS tickers,
       (SELECT GROUP_CONCAT(m.mention_value) FROM article_mention m
         WHERE m.identity_key = a.identity_key AND m.mention_type = 'nct')
                                                              AS nct_ids,
       (SELECT GROUP_CONCAT(m.mention_value) FROM article_mention m
         WHERE m.identity_key = a.identity_key AND m.mention_type = 'company')
                                                              AS companies
FROM article a
""",

}


# THE cross-source view, assembled per source so it works with whatever is
# present. One row per thing from every source, with a common date, title and
# topic -- so "what happened in my space this month" is one query instead of
# four. Built dynamically because a UNION over a missing table fails whole.
# THE cross-source view, assembled per source so it works with whatever is
# present. One row per thing from every source, with a common date, title and
# topic -- so "what happened in my space this month" is one query, not five.
#
# Three decisions are baked in here:
#
#   org_id comes from a JOIN against org_mention, not a stored column. The
#   derived tables are dropped and rebuilt every night while org_id is
#   STATEFUL, so a stored column would vanish on any `--only normalize` and
#   reappear only after `resolve` ran. Joining keeps the two layers properly
#   separated. If this join ever becomes a performance problem, the fix is a
#   materialized org_id column refreshed at the end of the resolve phase --
#   recorded here so the reasoning is not lost.
#
#   Rows with no event_date are EXCLUDED. Paginating by a nullable column
#   silently drops or repeats rows at page boundaries, and 8 grants currently
#   have no award_notice_date.
#
#   The sort key is (event_date, source, id), never event_date alone. Ties are
#   common and an unstable sort makes page 2 re-show page 1.
V_ALL_PARTS = {
"trial": """
SELECT 'trial' AS source, t.nct_id AS id, t.last_update AS event_date, t.topic,
       t.topic_score, t.lead_sponsor AS org, t.brief_title AS title,
       t.overall_status AS status,
       'https://clinicaltrials.gov/study/' || t.nct_id AS url,
       t.first_seen_at,
       (SELECT m.org_id FROM org_mention m
         WHERE m.source_table='trial' AND m.source_key=t.nct_id
           AND m.role='sponsor' LIMIT 1) AS org_id
FROM trial t WHERE t.last_update IS NOT NULL""",

"drug_application": """
SELECT 'drug', a.application_number, a.latest_submission, a.topic, a.topic_score,
       a.sponsor_raw, COALESCE(a.brand_names, a.application_number),
       a.application_type, NULL, a.first_seen_at,
       (SELECT m.org_id FROM org_mention m
         WHERE m.source_table='drug_application'
           AND m.source_key=a.application_number LIMIT 1)
FROM drug_application a WHERE a.latest_submission IS NOT NULL""",

"nih_project": """
SELECT 'grant', p.core_project_num || ':' || p.fiscal_year, p.award_notice_date,
       p.topic, p.topic_score, p.org_name, p.project_title, p.activity_code, NULL,
       p.first_seen_at,
       (SELECT m.org_id FROM org_mention m
         WHERE m.source_table='nih_org' AND m.source_key=p.org_uei LIMIT 1)
FROM nih_project p WHERE p.award_notice_date IS NOT NULL""",

"article": """
SELECT 'news', a.identity_key, SUBSTR(a.published, 1, 10), a.topic, a.topic_score,
       a.feed, a.title, a.feed_kind, a.url, a.first_seen_at, NULL
FROM article a WHERE a.published IS NOT NULL""",

"sec_fts_hit": """
SELECT 'filing', h.hit_id, h.file_date, NULL, 0,
       h.company_name, COALESCE(h.form, 'filing'), h.form, h.filing_url,
       h.first_seen_at,
       (SELECT m.org_id FROM org_mention m
         WHERE m.source_table='sec_fts_hit' AND m.source_key=h.hit_id LIMIT 1)
FROM sec_fts_hit h WHERE h.file_date IS NOT NULL""",
}


def _build_views(ctx: RunContext) -> dict[str, int]:
    """Create the query views, skipping any whose base tables are absent."""
    made, skipped = [], []
    with ctx.connect() as cx:
        # v_all joins org_mention for org_id, but resolve runs AFTER normalize
        # and owns that table. On a fresh database it would not exist yet and
        # the view would be silently skipped, so make sure an empty one is
        # there. resolve owns the real schema; this is only a placeholder.
        cx.execute("""CREATE TABLE IF NOT EXISTS org_mention (
            mention_id INTEGER PRIMARY KEY AUTOINCREMENT, org_id TEXT,
            source TEXT, source_table TEXT, source_key TEXT, role TEXT,
            raw_name TEXT, norm_name TEXT, block_key TEXT,
            match_method TEXT, confidence REAL, reviewed INTEGER DEFAULT 0)""")

        # v_all first, over the tables that actually exist
        present = {r[0] for r in cx.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        parts = [sql for t, sql in V_ALL_PARTS.items() if t in present]
        cx.execute("DROP VIEW IF EXISTS v_all")
        if parts:
            cx.execute("CREATE VIEW v_all AS" + "\nUNION ALL".join(parts))
            made.append(f"v_all({len(parts)} sources)")
        for name, sql in VIEWS_SQL.items():
            cx.execute(f"DROP VIEW IF EXISTS {name}")
            try:
                cx.execute(sql)
                cx.execute(f"SELECT * FROM {name} LIMIT 1")   # prove it resolves
                made.append(name)
            except sqlite3.OperationalError as e:
                # A view over a source with no data yet is expected, not an error.
                cx.execute(f"DROP VIEW IF EXISTS {name}")
                skipped.append(f"{name} ({str(e)[:40]})")
        cx.commit()
        try:
            cx.executescript(ENTITY_VIEWS)
            made.append("v_entity")
            made.append("v_claim")
        except sqlite3.OperationalError as e:
            skipped.append(f"entity views ({str(e)[:40]})")

    if made:
        log.info("normalize: views %s", ", ".join(made))
    if skipped:
        log.debug("normalize: views skipped: %s", "; ".join(skipped))
    return {"_views": len(made)}


# ===========================================================================
# SEC EDGAR
# ===========================================================================

EDGAR_DDL = """
-- The entity table. This is the ticker -> CIK -> name mapping the rest of the
-- pipeline has been missing: the only EXACT cross-source join available.
DROP TABLE IF EXISTS sec_company;
CREATE TABLE sec_company (
    cik            TEXT PRIMARY KEY,
    record_id      INTEGER NOT NULL,
    name           TEXT,
    name_norm      TEXT,               -- for joining to unresolved sponsor names
    tickers        TEXT,
    primary_ticker TEXT,
    exchanges      TEXT,
    entity_type    TEXT,
    sic            TEXT,
    sic_description TEXT,
    state_of_incorporation TEXT,
    fiscal_year_end TEXT,
    former_names   TEXT
);
CREATE INDEX ix_sec_ticker ON sec_company(primary_ticker);
CREATE INDEX ix_sec_norm   ON sec_company(name_norm);

DROP TABLE IF EXISTS sec_filing;
CREATE TABLE sec_filing (
    accession_number TEXT PRIMARY KEY,
    record_id      INTEGER NOT NULL,
    cik            TEXT,
    company_name   TEXT,
    form           TEXT,
    items          TEXT,               -- 8-K item numbers: the cheap classifier
    filing_date_raw TEXT,
    filing_date    TEXT,
    filing_date_precision TEXT,
    report_date_raw TEXT,
    report_date    TEXT,
    report_date_precision TEXT,
    accepted_at    TEXT,
    primary_document TEXT,
    doc_description TEXT,
    size_bytes     INTEGER,
    is_xbrl        INTEGER,
    filing_url     TEXT,
    n_versions     INTEGER DEFAULT 1
);
CREATE INDEX ix_filing_cik  ON sec_filing(cik);
CREATE INDEX ix_filing_form ON sec_filing(form);
CREATE INDEX ix_filing_date ON sec_filing(filing_date);

-- 8-K item 1.01 is a material definitive agreement -- the licensing and
-- collaboration signal. 2.01 is a completed acquisition. Surfacing them as a
-- view means you never have to remember the item numbers.
DROP VIEW IF EXISTS v_sec_material;
CREATE VIEW v_sec_material AS
SELECT f.filing_date, f.company_name, f.cik, c.primary_ticker, f.form,
       f.items, f.doc_description, f.filing_url,
       CASE
         WHEN f.items LIKE '%1.01%' THEN 'material definitive agreement'
         WHEN f.items LIKE '%2.01%' THEN 'completed acquisition/disposition'
         WHEN f.items LIKE '%1.02%' THEN 'termination of a material agreement'
         WHEN f.items LIKE '%5.02%' THEN 'officer/director change'
         WHEN f.items LIKE '%8.01%' THEN 'other event'
         WHEN f.form IN ('SC 13D','SC 13D/A') THEN 'activist/strategic stake'
         WHEN f.form IN ('D','D/A') THEN 'private placement'
         WHEN f.form = 'DEF 14A' THEN 'proxy (merger background if applicable)'
       END AS signal
FROM sec_filing f LEFT JOIN sec_company c USING (cik)
WHERE f.items LIKE '%1.01%' OR f.items LIKE '%2.01%' OR f.items LIKE '%1.02%'
   OR f.items LIKE '%5.02%' OR f.form IN ('SC 13D','SC 13D/A','D','D/A','DEF 14A')
"""


def _rebuild_edgar(ctx: RunContext) -> dict[str, int]:
    counts: dict[str, int] = {}
    with ctx.connect() as cx:
        co_rows = _latest_per_key(cx, "edgar_company")
        fi_rows = _latest_per_key(cx, "edgar_filing")
        if co_rows is None and fi_rows is None:
            return counts
        cx.executescript(EDGAR_DDL)

        companies = []
        for row in (co_rows or []):
            rec = json.loads(row["payload"])
            tickers = rec.get("tickers") or []
            companies.append({
                "cik": rec.get("cik"), "record_id": row["record_id"],
                "name": rec.get("name"),
                "name_norm": norm_org(rec.get("name")),
                "tickers": ", ".join(tickers) or None,
                "primary_ticker": tickers[0] if tickers else None,
                "exchanges": ", ".join(rec.get("exchanges") or []) or None,
                "entity_type": rec.get("entityType"),
                "sic": rec.get("sic"),
                "sic_description": rec.get("sicDescription"),
                "state_of_incorporation": rec.get("stateOfIncorporation"),
                "fiscal_year_end": rec.get("fiscalYearEnd"),
                "former_names": ", ".join(
                    f.get("name") or "" for f in (rec.get("formerNames") or [])
                    if isinstance(f, dict)) or None,
            })

        filings = []
        for row in (fi_rows or []):
            rec = json.loads(row["payload"])
            f = {
                "accession_number": rec.get("accessionNumber"),
                "record_id": row["record_id"],
                "cik": rec.get("cik"),
                "company_name": rec.get("company_name"),
                "form": rec.get("form"),
                "items": rec.get("items") or None,
                "accepted_at": rec.get("acceptanceDateTime"),
                "primary_document": rec.get("primaryDocument"),
                "doc_description": rec.get("primaryDocDescription"),
                "size_bytes": rec.get("size"),
                "is_xbrl": rec.get("isXBRL"),
                "filing_url": rec.get("filing_url"),
                "n_versions": row["n_versions"],
            }
            f.update(dates.partial_columns("filing_date", rec.get("filingDate")))
            f.update(dates.partial_columns("report_date", rec.get("reportDate")))
            filings.append(f)

        counts["sec_company"] = _insert(cx, "sec_company", companies)
        counts["sec_filing"] = _insert(cx, "sec_filing", filings)
        cx.commit()
    return counts


_ORG_PUNCT = re.compile(r"[.,/&'\"()]")
_ORG_SUFFIX = re.compile(
    r"\b(inc|incorporated|llc|ltd|limited|corp|corporation|co|company|plc|"
    r"gmbh|ag|sa|nv|bv|ab|oy|pte|pty|holdings|holding|group)\b")
_ORG_SPACE = re.compile(r"\s+")


def norm_org(name: str | None) -> str:
    """Crude organization normalization, shared so the sponsor -> CIK join is
    computed identically everywhere.

    Its job is to make the entity resolution problem visible, not to solve it.
    78 trial sponsors and 144 NIH organizations are already in the database, and
    this is what collapses 'Otsuka Pharmaceutical Development & Co., Inc.' onto
    'otsuka pharmaceutical development'.
    """
    s = _ORG_PUNCT.sub(" ", (name or "").lower())
    s = _ORG_SUFFIX.sub(" ", s)
    return _ORG_SPACE.sub(" ", s).strip()


# ===========================================================================
# SEC EDGAR full-text search — DISCOVERY output
# ===========================================================================

EDGAR_FTS_DDL = """
DROP TABLE IF EXISTS sec_fts_hit;
CREATE TABLE sec_fts_hit (
    hit_id        TEXT PRIMARY KEY,      -- accession:document|matched_term
    record_id     INTEGER NOT NULL,
    first_seen_at TEXT,
    last_seen_at  TEXT,
    matched_term  TEXT,                  -- WHY this filing surfaced
    cik           TEXT,
    display_name  TEXT,
    company_name  TEXT,                  -- name with the ticker/CIK suffix cut
    ticker        TEXT,                  -- parsed out of display_name if present
    accession     TEXT,
    form          TEXT,
    topic         TEXT,                  -- always 'core': see mode='query'
    topic_basis   TEXT,
    sic           TEXT,                  -- 2834 pharma prep, 2836 biologics
    biz_location  TEXT,
    inc_state     TEXT,
    period_ending TEXT,
    score         REAL,                  -- relevance, from the search engine
    file_date_raw TEXT,
    file_date     TEXT,
    file_date_precision TEXT,
    filing_url    TEXT
);
CREATE INDEX ix_fts_cik  ON sec_fts_hit(cik);
CREATE INDEX ix_fts_term ON sec_fts_hit(matched_term);
CREATE INDEX ix_fts_date ON sec_fts_hit(file_date);

-- The review queue. One row per company EDGAR full-text search found filing
-- about your terms, with the evidence attached.
--
-- NOTHING HERE IS PROMOTED AUTOMATICALLY. The previous approach guessed CIKs
-- by stem-matching organization names and put a Montana electric utility on
-- the watchlist. You read this table, decide, and paste into config.toml.
DROP VIEW IF EXISTS company_candidate;
CREATE VIEW company_candidate AS
SELECT cik,
       MIN(company_name)                      AS company_name,
       MIN(ticker)                            AS ticker,
       MIN(sic)                               AS sic,
       CASE MIN(sic)
         WHEN '2834' THEN 'pharmaceutical preparations'
         WHEN '2836' THEN 'biological products'
         WHEN '8731' THEN 'commercial physical & biological research'
         WHEN '2835' THEN 'in vitro & in vivo diagnostics'
         WHEN '2833' THEN 'medicinal chemicals'
         ELSE 'other / non-pharma'
       END                                    AS industry,
       MIN(biz_location)                      AS location,
       COUNT(*)                               AS n_hits,
       COUNT(DISTINCT matched_term)           AS n_terms,
       GROUP_CONCAT(DISTINCT matched_term)    AS terms,
       COUNT(DISTINCT form)                   AS n_forms,
       GROUP_CONCAT(DISTINCT form)            AS forms,
       MIN(file_date)                         AS first_filing,
       MAX(file_date)                         AS last_filing,
       ROUND(MAX(score), 1)                   AS best_score,
       MIN(filing_url)                        AS example_filing
FROM sec_fts_hit
WHERE cik IS NOT NULL
GROUP BY cik;
"""

# display_name looks like "Acme Therapeutics Inc (ACME) (CIK 0001234567)"
_DISPLAY_RE = re.compile(r"^(?P<name>.+?)\s*(?:\((?P<ticker>[A-Z.\-]{1,6})\))?"
                         r"\s*\(CIK\s*(?P<cik>\d{6,10})\)\s*$")


def parse_display_name(display: str | None) -> tuple[str | None, str | None]:
    """Split 'Acme Inc (ACME) (CIK 0001234567)' into (name, ticker).

    A ticker here is worth extracting: it is the only exact join key to the
    news layer, and EDGAR hands it over for free.
    """
    if not display:
        return None, None
    m = _DISPLAY_RE.match(display.strip())
    if not m:
        return display.strip(), None
    return (m.group("name") or "").strip() or None, m.group("ticker")


def _rebuild_edgar_fts(ctx: RunContext) -> dict[str, int]:
    counts: dict[str, int] = {}
    with ctx.connect() as cx:
        rows = _latest_per_key(cx, "edgar")
        if rows is None:
            return counts
        cx.executescript(EDGAR_FTS_DDL)

        hits = []
        for row in rows:
            rec = json.loads(row["payload"])
            name, ticker = parse_display_name(rec.get("display_name"))
            # natural_key is hit_id|term; hit_id alone is the filing
            # Every FTS hit exists because a topic phrase matched inside the
            # filing. The query IS the evidence -- there is nothing further to
            # prove, and no disease vocabulary to prove it with.
            h = {"hit_id": row["natural_key"], "record_id": row["record_id"],
                 "topic": "core", "topic_basis": "query_term",
                 "first_seen_at": row["first_seen_at"],
                 "last_seen_at": row["last_seen_at"],
                 "matched_term": rec.get("matched_term"),
                 "cik": rec.get("cik"),
                 "display_name": rec.get("display_name"),
                 "company_name": name, "ticker": ticker,
                 "accession": rec.get("accession"), "form": rec.get("form"),
                 "sic": rec.get("sic"),
                 "biz_location": rec.get("biz_location"),
                 "inc_state": rec.get("inc_state"),
                 "period_ending": rec.get("period_ending"),
                 "score": rec.get("score"),
                 "filing_url": rec.get("filing_url")}
            h.update(dates.partial_columns("file_date", rec.get("file_date")))
            hits.append(h)

        counts["sec_fts_hit"] = _insert(cx, "sec_fts_hit", hits)
        cx.commit()
    return counts


# ===========================================================================
# Entity — the addressable identity layer
# ===========================================================================
"""
One row per thing a claim, annotation or NLP extraction can point at.

WHY THIS EXISTS

Every parent table has a good key, but they are heterogeneous -- NCT06664814,
NDA214990, R01DK117913:2026, a 64-char SHA. There was no single column to
reference, so anything wanting to attach data to "a record" had nowhere to
point.

Child tables were worse: trial_mesh, trial_condition and the rest have only
SQLite's implicit rowid, and normalize DROPS AND RECREATES them every night. A
claim pointing at trial_mesh row 4127 would reference a different fact
tomorrow. Nothing durable could be attached to them at all.

THE IDENTIFIER IS A URI, NOT A SURROGATE

    trial:NCT06664814
    grant:R01DK117913:2026
    drug:NDA214990
    org:ORG-000179

Unlike org_id and person_id -- which had to be invented because no stable
external identifier existed -- these records already carry keys the source
guarantees. So the URI is DERIVED, not allocated, which means:

  * it is readable, and a claim row says what it is about without a join
  * it survives the nightly rebuild, because it depends on the natural key
    rather than on insertion order
  * it needs no allocation step, so a claim can be written before the entity
    row exists and still resolve later

FRAGMENTS ADDRESS CHILD ROWS

Child rows are addressed by CONTENT, never by rowid:

    trial:NCT06664814#condition:Renal Fibrosis
    trial:NCT06664814#mesh:D005355
    trial:NCT06664814#outcome:0

Fragments are not materialized -- 6,047 mesh rows would triple this table for
no gain -- but they are deterministic, so api.resolve_uri() can walk one back
to its row at any time. That is what makes "attach a claim to any row" work
without storing an id for every row.
"""

ENTITY_DDL = """
DROP TABLE IF EXISTS entity;
CREATE TABLE entity (
    uri          TEXT PRIMARY KEY,      -- kind:natural_key. Derived, not allocated.
    kind         TEXT NOT NULL,         -- trial|grant|drug|article|filing|org|person
    source       TEXT,                  -- which API it came from
    natural_key  TEXT NOT NULL,
    label        TEXT,                  -- what to show a human
    event_date   TEXT,
    topic        TEXT,
    org_id       TEXT,                  -- resolved organization, where known
    record_id    INTEGER,               -- provenance: back to raw_record
    first_seen_at TEXT,
    last_seen_at  TEXT
);
CREATE INDEX ix_entity_kind  ON entity(kind);
CREATE INDEX ix_entity_org   ON entity(org_id);
CREATE INDEX ix_entity_date  ON entity(event_date);
CREATE INDEX ix_entity_topic ON entity(topic);
CREATE INDEX ix_entity_nk    ON entity(source, natural_key);
"""

# Claims are NOT dropped and rebuilt -- they are model output and human
# annotation, and regenerating them is expensive or impossible. Hence
# CREATE TABLE IF NOT EXISTS, and hence this table living outside the
# drop-and-rebuild cycle that governs everything else in this module.
CLAIM_DDL = """
CREATE TABLE IF NOT EXISTS claim (
    claim_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_uri  TEXT NOT NULL,         -- entity.uri, possibly with a #fragment
    predicate    TEXT NOT NULL,         -- what is being asserted
    object_value TEXT,
    object_uri   TEXT,                  -- when the object is another entity
    object_type  TEXT,                  -- text|number|date|uri|money
    -- WHERE in the text this came from. Without a span a wrong extraction
    -- cannot be audited, only disbelieved.
    source_text  TEXT,
    char_start   INTEGER,
    char_end     INTEGER,
    confidence   REAL,
    extracted_by TEXT NOT NULL,         -- model name + version, or 'human'
    extracted_at TEXT NOT NULL,
    superseded_by INTEGER,              -- re-extraction ADDS, never overwrites
    FOREIGN KEY (superseded_by) REFERENCES claim(claim_id)
);
CREATE INDEX IF NOT EXISTS ix_claim_subject ON claim(subject_uri);
CREATE INDEX IF NOT EXISTS ix_claim_pred    ON claim(predicate);
CREATE INDEX IF NOT EXISTS ix_claim_by      ON claim(extracted_by);
CREATE INDEX IF NOT EXISTS ix_claim_live    ON claim(subject_uri)
    WHERE superseded_by IS NULL;
"""


def _rebuild_entity(ctx: RunContext) -> dict[str, int]:
    """Populate entity from every parent table that exists.

    Rebuilt rather than stateful, which is safe precisely BECAUSE the uri is
    derived: dropping and recreating this table cannot orphan a claim, since
    the claim's subject_uri will resolve again as soon as the row returns.
    """
    counts: dict[str, int] = {}
    with ctx.connect() as cx:
        cx.executescript(ENTITY_DDL)
        cx.executescript(CLAIM_DDL)

        specs = [
            ("trial", "trial", "ctgov", "nct_id", "brief_title",
             "last_update", "topic", "record_id"),
            ("drug", "drug_application", "openfda", "application_number",
             "COALESCE(brand_names, application_number)", "latest_submission",
             "topic", "record_id"),
            ("article", "article", "rss", "identity_key", "title",
             "SUBSTR(published,1,10)", "topic", "record_id"),
            ("filing", "sec_fts_hit", "edgar", "hit_id", "company_name",
             "file_date", "topic", "record_id"),
        ]
        n = 0
        for kind, table, source, key, label, date, topic, rec in specs:
            if not _table_exists(cx, table):
                continue
            seen = "first_seen_at" if _has_col(cx, table, "first_seen_at") else "NULL"
            last = "last_seen_at" if _has_col(cx, table, "last_seen_at") else "NULL"
            cur = cx.execute(f"""
                INSERT OR REPLACE INTO entity
                  (uri, kind, source, natural_key, label, event_date, topic,
                   record_id, first_seen_at, last_seen_at)
                SELECT '{kind}:' || {key}, '{kind}', '{source}', {key},
                       {label}, {date}, {topic}, {rec}, {seen}, {last}
                FROM {table}""")
            counts[f"entity.{kind}"] = cur.rowcount
            n += cur.rowcount

        # Grants are composite-keyed, so the uri carries both parts.
        if _table_exists(cx, "nih_project"):
            cur = cx.execute("""
                INSERT OR REPLACE INTO entity
                  (uri, kind, source, natural_key, label, event_date, topic,
                   record_id, first_seen_at, last_seen_at)
                SELECT 'grant:' || core_project_num || ':' || fiscal_year,
                       'grant', 'reporter',
                       core_project_num || ':' || fiscal_year,
                       project_title, award_notice_date, topic, record_id,
                       first_seen_at, last_seen_at
                FROM nih_project""")
            counts["entity.grant"] = cur.rowcount
            n += cur.rowcount

        # Organizations and people are already surrogate-keyed by resolve;
        # they get entity rows so a claim can point at them the same way.
        for kind, table, key, label in (("org", "org", "org_id", "canonical_name"),
                                        ("person", "person", "person_id", "full_name")):
            if not _table_exists(cx, table):
                continue
            where = " WHERE status='active'" if kind == "org" else ""
            cur = cx.execute(f"""
                INSERT OR REPLACE INTO entity
                  (uri, kind, source, natural_key, label, org_id)
                SELECT '{kind}:' || {key}, '{kind}', 'resolve', {key},
                       {label}, {'org_id' if kind == 'org' else 'NULL'}
                FROM {table}{where}""")
            counts[f"entity.{kind}"] = cur.rowcount
            n += cur.rowcount

        # Attach the resolved organization to each record entity, through
        # org_mention rather than a stored column -- same reasoning as v_all.
        cx.execute("""
            UPDATE entity SET org_id = (
                SELECT m.org_id FROM org_mention m
                WHERE m.source_table = CASE entity.kind
                        WHEN 'trial' THEN 'trial'
                        WHEN 'drug'  THEN 'drug_application'
                        WHEN 'filing' THEN 'sec_fts_hit' END
                  AND m.source_key = entity.natural_key LIMIT 1)
            WHERE kind IN ('trial','drug','filing') AND org_id IS NULL""")

        counts["entity"] = n
        cx.commit()
    return counts


def _has_col(cx, table: str, col: str) -> bool:
    return any(c[1] == col for c in cx.execute(f"PRAGMA table_info({table})"))


def _table_exists(cx, table: str) -> bool:
    return cx.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') "
                      "AND name=?", (table,)).fetchone() is not None


ENTITY_VIEWS = """
DROP VIEW IF EXISTS v_entity;
CREATE VIEW v_entity AS
SELECT e.*, o.canonical_name AS org_name,
       (SELECT COUNT(*) FROM claim c
         WHERE c.subject_uri = e.uri OR c.subject_uri LIKE e.uri || '#%')
                                                      AS n_claims
FROM entity e LEFT JOIN org o ON o.org_id = e.org_id;

-- Live claims only: a superseded claim is history, not current belief.
DROP VIEW IF EXISTS v_claim;
CREATE VIEW v_claim AS
SELECT c.*, e.kind, e.label AS subject_label, e.event_date
FROM claim c
LEFT JOIN entity e ON e.uri = SUBSTR(c.subject_uri, 1,
    CASE WHEN INSTR(c.subject_uri,'#') > 0
         THEN INSTR(c.subject_uri,'#') - 1 ELSE LENGTH(c.subject_uri) END)
WHERE c.superseded_by IS NULL;
"""
