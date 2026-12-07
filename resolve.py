"""
resolve.py — give every organization, person and asset one stable id.

WHY A SURROGATE KEY, given the pipeline already pulls real identifiers down.

Because there is no identifier that spans the sources. Measured on the live
database:

    ClinicalTrials.gov   226 sponsor names, ZERO org identifiers
    openFDA              329 applicants,    ZERO org identifiers (UNII is the
                                            substance, not the company)
    NIH RePORTER         UEI on 685/693 rows, 173 distinct
    SEC EDGAR            CIK on 68/68 hits,   16 distinct
    RSS                  prose

UEI is a US federal contractor registration; CIK is an SEC registrant number. A
university has a UEI and no CIK. A private biotech has neither. A listed pharma
has a CIK and rarely a UEI. Adopting either as the key would leave most rows
unkeyed, and adopting both means two incompatible namespaces.

Three further facts settle it:

  * `org_ueis` is an ARRAY -- one organization legitimately holds several.
  * EDGAR tracks `formerNames`, so the name is not stable either.
  * A company is often a name-only mention for months before its CIK surfaces.
    A key that changes when an identifier arrives is not a key.

So: `org_id` is ours, and every external identifier hangs off it as evidence
rather than replacing it.

WHY TIERS INSTEAD OF A SIMILARITY SCORE.

A single fuzzy score invites a threshold, and a threshold is what produced the
watchlist disaster: eleven universities mapped onto "UNIVERSITY BANCORP INC" at
confidence 0.75, every one emitted with a VERIFY comment, every one pasted in.

Worse, aggressive normalization does not merely fail to match -- it MERGES
things that are not the same. Stripping "university" gives:

    "University of Washington"  ->  "of washington"
    "Washington University"     ->  "of washington"    <- different institutions

which is silent and permanent. So normalization is used for BLOCKING (finding
candidate pairs cheaply) and never for DECIDING. Deciding needs evidence:

    tier 0   same external identifier (UEI=UEI, CIK=CIK)      1.00  auto
    tier 1   identical after case/punctuation only            0.95  auto
    tier 2   identical after LEGAL suffixes only (Inc, Ltd)   0.85  auto
             -- never University, Institute, Hospital, School
    tier 3   token-set match + a corroborating signal         0.60  REVIEW
    tier 4   token overlap alone                              0.40  REVIEW

Tiers 3 and 4 never merge automatically, whatever the number says.

Every merge is logged and reversible. Without that, people become afraid to run
the resolver, and an entity layer nobody dares run is worse than none.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from context import RunContext

log = logging.getLogger("biofetch")

DDL = """
-- ---------------------------------------------------------------------------
-- Organizations
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS org (
    org_id         TEXT PRIMARY KEY,      -- ORG-000001, ours, stable forever
    canonical_name TEXT NOT NULL,
    org_type       TEXT,                  -- company | academic | government | other
    country        TEXT,
    -- Location, carried because trial sites are merged into org rather than
    -- kept as a separate entity. A hospital that is BOTH a trial sponsor and a
    -- recruiting site is then one organization with one id, which is the point
    -- -- but you still need to know where its sites are.
    city           TEXT,
    state          TEXT,
    is_site        INTEGER DEFAULT 0,     -- has ever appeared as a trial site
    n_sites        INTEGER DEFAULT 0,     -- distinct trials it hosted
    n_mentions     INTEGER DEFAULT 0,
    n_sources      INTEGER DEFAULT 0,
    first_seen     TEXT,
    last_seen      TEXT,
    status         TEXT DEFAULT 'active'  -- active | merged
);

-- External identifiers, MANY per org. Accumulate, never replace: learning a
-- company's CIK adds a row and leaves org_id untouched.
CREATE TABLE IF NOT EXISTS org_identifier (
    org_id     TEXT NOT NULL,
    scheme     TEXT NOT NULL,             -- uei | cik | ticker | duns
    value      TEXT NOT NULL,
    source     TEXT,
    first_seen TEXT,
    PRIMARY KEY (scheme, value)
);
CREATE INDEX IF NOT EXISTS ix_orgid_org ON org_identifier(org_id);

-- Every place a name was seen, VERBATIM. Same principle as the raw archive: a
-- wrong match is recoverable because the original string is still here, and
-- nothing in the derived tables was overwritten.
CREATE TABLE IF NOT EXISTS org_mention (
    mention_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id       TEXT,
    source       TEXT NOT NULL,
    source_table TEXT NOT NULL,
    source_key   TEXT,
    role         TEXT,                    -- sponsor | applicant | grantee | filer | collaborator
    raw_name     TEXT NOT NULL,
    norm_name    TEXT,
    block_key    TEXT,
    match_method TEXT,                    -- identifier | exact | legal_suffix | review | unresolved
    confidence   REAL,
    reviewed     INTEGER DEFAULT 0,
    UNIQUE (source_table, source_key, raw_name, role)
);
CREATE INDEX IF NOT EXISTS ix_mention_org   ON org_mention(org_id);
CREATE INDEX IF NOT EXISTS ix_mention_norm  ON org_mention(norm_name);
CREATE INDEX IF NOT EXISTS ix_mention_block ON org_mention(block_key);

-- Candidate pairs for a human. NOTHING here is applied automatically.
CREATE TABLE IF NOT EXISTS org_review (
    review_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id_a   TEXT NOT NULL,
    org_id_b   TEXT NOT NULL,
    name_a     TEXT,
    name_b     TEXT,
    tier       INTEGER,
    confidence REAL,
    evidence   TEXT,
    decision   TEXT DEFAULT 'pending',    -- pending | same | different
    decided_at TEXT,
    UNIQUE (org_id_a, org_id_b)
);

-- Reversibility. A merge without a log is a decision nobody can undo.
CREATE TABLE IF NOT EXISTS org_merge_log (
    merge_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    kept_id   TEXT NOT NULL,
    merged_id TEXT NOT NULL,
    reason    TEXT,
    tier      INTEGER,
    merged_at TEXT NOT NULL,
    run_id    INTEGER
);

-- ---------------------------------------------------------------------------
-- People. Far easier: RePORTER's profile_id is populated on 1014/1014 rows,
-- so this is mostly ADOPTION rather than inference.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS person (
    person_id   TEXT PRIMARY KEY,         -- PER-000001
    full_name   TEXT,
    profile_id  INTEGER,                  -- NIH, when known
    n_projects  INTEGER DEFAULT 0,
    n_orgs      INTEGER DEFAULT 0,
    first_seen  TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_person_profile ON person(profile_id)
    WHERE profile_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS person_mention (
    mention_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    person_id    TEXT,
    source       TEXT NOT NULL,
    source_table TEXT NOT NULL,
    source_key   TEXT,
    raw_name     TEXT,
    norm_name    TEXT,
    role         TEXT,
    match_method TEXT,
    confidence   REAL,
    UNIQUE (source_table, source_key, raw_name, role)
);
CREATE INDEX IF NOT EXISTS ix_pmention_person ON person_mention(person_id);
CREATE INDEX IF NOT EXISTS ix_pmention_norm   ON person_mention(norm_name);

-- ---------------------------------------------------------------------------
-- The exact cross-source links. These need no fuzzy matching at all, which is
-- why they are worth far more than any name match.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS entity_link (
    link_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    link_type   TEXT NOT NULL,            -- trial_grant | trial_eu | trial_person
    left_source TEXT, left_key TEXT,
    right_source TEXT, right_key TEXT,
    method      TEXT,                     -- declared_id | profile_id | name
    confidence  REAL,
    evidence    TEXT,
    UNIQUE (link_type, left_key, right_key)
);
CREATE INDEX IF NOT EXISTS ix_link_type ON entity_link(link_type);
"""

# ---------------------------------------------------------------------------
# Normalization. Two levels, deliberately.
# ---------------------------------------------------------------------------

_PUNCT = re.compile(r"[.,/&'\"()\-\u2013\u2014]")
_SPACE = re.compile(r"\s+")

# LEGAL suffixes only. Nothing that distinguishes one institution from another.
# "University", "Institute", "Hospital", "School", "Center" are NOT here, and
# must never be: stripping them collapses "University of Washington" and
# "Washington University" onto the same key.
_LEGAL = re.compile(
    r"\b(inc|incorporated|llc|l\.l\.c|ltd|limited|corp|corporation|co|company|"
    r"plc|gmbh|ag|s\.a|sa|n\.v|nv|b\.v|bv|ab|a\/s|oy|oyj|pte|pty|kk|"
    r"holdings|holding|lp|l\.p|llp)\b")

ACADEMIC_HINTS = ("university", "universite", "universität", "college",
                  "institute", "school", "hospital", "clinic", "medical center",
                  "academy", "foundation", "trust", "nhs", "centre", "center")
GOV_HINTS = ("national institute", "department of", "ministry", "agency",
             "administration", "veterans affairs", "nih", "fda", "cdc")


def norm_light(name: str | None) -> str:
    """Tier 1: case and punctuation only. Loses nothing meaningful."""
    return _SPACE.sub(" ", _PUNCT.sub(" ", (name or "").lower())).strip()


def norm_legal(name: str | None) -> str:
    """Tier 2: also drop legal suffixes. Still never drops a distinguishing word."""
    return _SPACE.sub(" ", _LEGAL.sub(" ", norm_light(name))).strip()


def block_key(name: str | None) -> str:
    """Cheap bucket so we only compare plausible pairs.

    Longest token, which for organizations is usually the distinguishing one
    ('washington' rather than 'of'). Blocking is an efficiency device, not a
    decision -- a wrong bucket costs a missed candidate, never a wrong merge.
    """
    toks = [t for t in norm_legal(name).split() if len(t) > 3]
    return max(toks, key=len)[:12] if toks else norm_light(name)[:12]


def guess_type(name: str | None) -> str:
    low = (name or "").lower()
    if any(h in low for h in GOV_HINTS):
        return "government"
    if any(h in low for h in ACADEMIC_HINTS):
        return "academic"
    return "company"


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Where organization names live. Each row: (source, table, key col, name col,
# role, identifier scheme, identifier col)
# ---------------------------------------------------------------------------
ORG_SOURCES = [
    ("ctgov",    "trial",             "nct_id",             "lead_sponsor",  "sponsor",      None,  None),
    ("ctgov",    "trial_collaborator","nct_id",             "collaborator",  "collaborator", None,  None),
    ("openfda",  "drug_application",  "application_number", "sponsor_raw",   "applicant",    None,  None),
    ("reporter", "nih_org",           "uei",                "org_name",      "grantee",      "uei", "uei"),
    ("edgar",    "sec_fts_hit",       "hit_id",             "company_name",  "filer",        "cik", "cik"),
    ("edgar",    "sec_company",       "cik",                "name",          "filer",        "cik", "cik"),
    # Trial sites. ~2,400 rows, which roughly triples the organization count --
    # most sites appear once and nowhere else. Merged into org (rather than kept
    # as a separate facility entity) so that a hospital which both sponsors a
    # trial and hosts one is a single organization. Location is carried on org.
    ("ctgov",    "trial_location",    "nct_id",             "facility",      "site",         None,  None),
]


def ensure_schema(ctx: RunContext) -> None:
    with ctx.connect() as cx:
        cx.executescript(DDL)
        cx.commit()


def _table_exists(cx, t) -> bool:
    return cx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                      (t,)).fetchone() is not None


def collect_mentions(ctx: RunContext) -> int:
    """Harvest every organization string, verbatim, from every source."""
    n = 0
    with ctx.connect() as cx:
        for source, table, keycol, namecol, role, scheme, idcol in ORG_SOURCES:
            if not _table_exists(cx, table):
                continue
            cols = {c[1] for c in cx.execute(f"PRAGMA table_info({table})")}
            if namecol not in cols or keycol not in cols:
                continue
            sel = f"{keycol}, {namecol}" + (f", {idcol}" if idcol in cols else "")
            for row in cx.execute(f"SELECT DISTINCT {sel} FROM {table} "
                                  f"WHERE {namecol} IS NOT NULL AND {namecol} <> ''"):
                raw = row[namecol]
                cur = cx.execute(
                    "INSERT OR IGNORE INTO org_mention(source, source_table, "
                    "source_key, role, raw_name, norm_name, block_key) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (source, table, str(row[keycol]), role, raw,
                     norm_legal(raw), block_key(raw)))
                n += cur.rowcount
        cx.commit()
    log.info("resolve: %d new organization mentions", n)
    return n


def resolve_orgs(ctx: RunContext) -> dict[str, int]:
    """Assign org_id to every mention, tier by tier."""
    stats = defaultdict(int)
    with ctx.connect() as cx:
        next_num = _next_seq(cx, "org", "org_id", "ORG")

        # ---- tier 0: external identifiers -------------------------------
        # Highest authority. Two mentions sharing a UEI or CIK are the same
        # organization by definition, with no inference involved.
        for source, table, keycol, namecol, role, scheme, idcol in ORG_SOURCES:
            if not scheme or not _table_exists(cx, table):
                continue
            cols = {c[1] for c in cx.execute(f"PRAGMA table_info({table})")}
            if idcol not in cols:
                continue
            for row in cx.execute(
                    f"SELECT DISTINCT {idcol} AS ident, {namecol} AS nm FROM {table} "
                    f"WHERE {idcol} IS NOT NULL AND {namecol} IS NOT NULL"):
                ident, nm = str(row["ident"]), row["nm"]
                existing = cx.execute(
                    "SELECT org_id FROM org_identifier WHERE scheme=? AND value=?",
                    (scheme, ident)).fetchone()
                if existing:
                    org_id = existing["org_id"]
                else:
                    org_id = f"ORG-{next_num:06d}"; next_num += 1
                    cx.execute(
                        "INSERT INTO org(org_id, canonical_name, org_type, "
                        "first_seen, last_seen) VALUES (?,?,?,?,?)",
                        (org_id, nm, guess_type(nm), _utcnow(), _utcnow()))
                    cx.execute(
                        "INSERT OR IGNORE INTO org_identifier(org_id, scheme, "
                        "value, source, first_seen) VALUES (?,?,?,?,?)",
                        (org_id, scheme, ident, source, _utcnow()))
                    stats["tier0_new"] += 1
                cur = cx.execute(
                    "UPDATE org_mention SET org_id=?, match_method='identifier', "
                    "confidence=1.0 WHERE raw_name=? AND org_id IS NULL",
                    (org_id, nm))
                stats["tier0_linked"] += cur.rowcount

        # ---- tiers 1 and 2: name equality, no information discarded ------
        # GROUP the unresolved mentions by key rather than matching them one at
        # a time against already-resolved ones. Matching one-at-a-time meant two
        # unresolved mentions of the identical string each became a separate
        # org -- "Kaneka Medical America LLC" appeared three times as three
        # different organizations.
        for tier, method, conf in ((1, "exact", 0.95), (2, "legal_suffix", 0.85)):
            groups: dict[str, list] = defaultdict(list)
            for r in cx.execute("SELECT mention_id, raw_name FROM org_mention "
                                "WHERE org_id IS NULL").fetchall():
                key = (norm_light(r["raw_name"]) if tier == 1
                       else norm_legal(r["raw_name"]))
                if key:
                    groups[key].append(r)
            if not groups:
                continue

            # Which keys already belong to an org? Compute once, not per row.
            resolved: dict[str, str] = {}
            for r in cx.execute("SELECT org_id, raw_name FROM org_mention "
                                "WHERE org_id IS NOT NULL").fetchall():
                key = (norm_light(r["raw_name"]) if tier == 1
                       else norm_legal(r["raw_name"]))
                resolved.setdefault(key, r["org_id"])

            for key, members in groups.items():
                org_id = resolved.get(key)
                if org_id is None:
                    # No existing org for this key, but several mentions share
                    # it -- create ONE org and give it to all of them.
                    if len(members) < 2:
                        continue
                    org_id = f"ORG-{next_num:06d}"; next_num += 1
                    nm = members[0]["raw_name"]
                    cx.execute("INSERT INTO org(org_id, canonical_name, "
                               "org_type, first_seen, last_seen) VALUES (?,?,?,?,?)",
                               (org_id, nm, guess_type(nm), _utcnow(), _utcnow()))
                    stats[f"tier{tier}_new"] += 1
                for m in members:
                    cx.execute("UPDATE org_mention SET org_id=?, match_method=?, "
                               "confidence=? WHERE mention_id=?",
                               (org_id, method, conf, m["mention_id"]))
                    stats[f"tier{tier}_linked"] += 1
                resolved[key] = org_id

        # ---- anything still unresolved becomes its own org ----------------
        for r in cx.execute("SELECT mention_id, raw_name FROM org_mention "
                            "WHERE org_id IS NULL").fetchall():
            org_id = f"ORG-{next_num:06d}"; next_num += 1
            cx.execute("INSERT INTO org(org_id, canonical_name, org_type, "
                       "first_seen, last_seen) VALUES (?,?,?,?,?)",
                       (org_id, r["raw_name"], guess_type(r["raw_name"]),
                        _utcnow(), _utcnow()))
            cx.execute("UPDATE org_mention SET org_id=?, match_method='new', "
                       "confidence=1.0 WHERE mention_id=?", (org_id, r["mention_id"]))
            stats["new_org"] += 1

        # Org-level merges. Tier 1 created one org per exact string, so the
        # suffix variants are separate orgs by now and only an org-level pass
        # can reunite them.
        merge_orgs_by_key(cx, norm_legal, "legal_suffix", 2, ctx.run_id, stats)

        _refresh_org_stats(cx)
        cx.commit()
    log.info("resolve: orgs %s", dict(stats))
    return dict(stats)


def queue_reviews(ctx: RunContext, limit: int = 400) -> int:
    """Tier 2.5/3/4 candidates for a human. NEVER merged automatically.

    Two filters make this queue worth reading rather than worth ignoring.

    RARE TOKENS. Plain token overlap pairs anything sharing common
    institutional words, which produced "Cathay General Hospital" vs "Toronto
    General Hospital", "BAYLOR RESEARCH INSTITUTE" vs "RESEARCH TRIANGLE
    INSTITUTE", and "GEORGE WASHINGTON UNIVERSITY" vs "WASHINGTON UNIVERSITY".
    All three share only high-frequency words -- hospital, institute,
    university. Requiring at least one shared token that is RARE across the
    whole organization list removes them, while "AUROBINDO" and "CHARTWELL"
    survive easily.

    CONTAINMENT. When one name's tokens are a strict subset of the other's --
    "AUROBINDO PHARMA" inside "AUROBINDO PHARMA USA" -- that is much stronger
    evidence than generic overlap, and it is also the parent/subsidiary case.
    It gets its own tier so a reviewer sees those first and can decide
    deliberately whether a regional subsidiary is the same organization for
    their purposes. It is NOT auto-merged: "Astellas Pharma Inc" and "Astellas
    Pharma Canada, Inc." are one corporate group but two legal entities, and
    which answer is right depends on the question being asked.
    """
    n = 0
    stats_skipped: list[str] = []
    cfg = ctx.config.get("resolve", {}) if isinstance(ctx.config, dict) else {}
    # A token appearing in more than this many organization names is too
    # common to be evidence. Lower it to tighten the queue, raise it to widen.
    rare_max = int(cfg.get("rare_token_max_df", 12))

    with ctx.connect() as cx:
        orgs = [dict(r) for r in cx.execute(
            "SELECT org_id, canonical_name, org_type FROM org "
            "WHERE status='active'")]

        # Document frequency per token across every organization name.
        df: dict[str, int] = defaultdict(int)
        toks: dict[str, set] = {}
        for o in orgs:
            t = {w for w in norm_legal(o["canonical_name"]).split() if len(w) > 2}
            toks[o["org_id"]] = t
            for w in t:
                df[w] += 1

        blocks = defaultdict(list)
        for o in orgs:
            blocks[block_key(o["canonical_name"])].append(o)

        for key, members in blocks.items():
            if len(members) < 2 or len(members) > 40:
                continue
            for i, a in enumerate(members):
                for b in members[i + 1:]:
                    ta, tb = toks[a["org_id"]], toks[b["org_id"]]
                    if not ta or not tb:
                        continue
                    shared = ta & tb
                    if not shared:
                        continue

                    rare = {w for w in shared if df[w] <= rare_max}
                    jac = len(shared) / len(ta | tb)
                    contained = ta < tb or tb < ta

                    if contained and rare:
                        tier, conf = 2.5, 0.80
                        extra = sorted((ta | tb) - shared)
                        ev = (f"one name contains the other; extra token(s) "
                              f"{extra}; shared rare {sorted(rare)}")
                    elif rare and jac >= 0.5:
                        same_type = a["org_type"] == b["org_type"]
                        tier, conf = (3, 0.60) if same_type else (4, 0.40)
                        ev = (f"overlap {jac:.2f}; shared rare "
                              f"{sorted(rare)[:3]}; types "
                              f"{a['org_type']}/{b['org_type']}")
                    else:
                        # Only common words in common. This is the noise.
                        continue

                    # Already settled by hard evidence. Six "VETERANS HEALTH
                    # ADMINISTRATION" pairs were being queued despite holding
                    # DIFFERENT UEIs -- the automatic tiers refuse to merge
                    # those, so asking a human to adjudicate the same pair on
                    # weaker evidence than we already have is just noise.
                    conflict = _identifiers_conflict(cx, a["org_id"], b["org_id"])
                    if conflict:
                        stats_skipped.append(conflict)
                        continue

                    cur = cx.execute(
                        "INSERT OR IGNORE INTO org_review(org_id_a, org_id_b, "
                        "name_a, name_b, tier, confidence, evidence) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (a["org_id"], b["org_id"], a["canonical_name"],
                         b["canonical_name"], tier, conf, ev))
                    n += cur.rowcount
                    if n >= limit:
                        break
        cx.commit()
    if n or stats_skipped:
        log.info("resolve: %d candidate pair(s) queued for review "
                 "(none merged automatically); %d skipped on conflicting "
                 "identifiers", n, len(stats_skipped))
    return n


def apply_reviews(ctx: RunContext) -> int:
    """Apply decisions a human marked 'same'. The only path to a tier-3 merge."""
    n = 0
    with ctx.connect() as cx:
        for r in cx.execute("SELECT * FROM org_review WHERE decision='same'"):
            keep, drop = sorted([r["org_id_a"], r["org_id_b"]])
            cx.execute("UPDATE org_mention SET org_id=?, match_method='review', "
                       "confidence=? WHERE org_id=?",
                       (keep, r["confidence"], drop))
            cx.execute("UPDATE org_identifier SET org_id=? WHERE org_id=?",
                       (keep, drop))
            cx.execute("UPDATE org SET status='merged' WHERE org_id=?", (drop,))
            cx.execute("INSERT INTO org_merge_log(kept_id, merged_id, reason, "
                       "tier, merged_at, run_id) VALUES (?,?,?,?,?,?)",
                       (keep, drop, r["evidence"], r["tier"], _utcnow(),
                        ctx.run_id))
            n += 1
        if n:
            _refresh_org_stats(cx)
        cx.commit()
    if n:
        log.info("resolve: applied %d reviewed merge(s)", n)
    return n


def resolve_people(ctx: RunContext) -> dict[str, int]:
    """profile_id is populated on every RePORTER PI row, so this is adoption.

    Trial officials have names only, so they match by normalized name against a
    person who already has a profile_id -- and are left unresolved otherwise
    rather than guessed at.
    """
    stats = defaultdict(int)
    with ctx.connect() as cx:
        if not _table_exists(cx, "nih_project_pi"):
            return {}
        next_num = _next_seq(cx, "person", "person_id", "PER")

        for r in cx.execute("SELECT DISTINCT profile_id, pi_name FROM "
                            "nih_project_pi WHERE profile_id IS NOT NULL"):
            ex = cx.execute("SELECT person_id FROM person WHERE profile_id=?",
                            (r["profile_id"],)).fetchone()
            if ex:
                pid = ex["person_id"]
            else:
                pid = f"PER-{next_num:06d}"; next_num += 1
                cx.execute("INSERT INTO person(person_id, full_name, profile_id, "
                           "first_seen) VALUES (?,?,?,?)",
                           (pid, r["pi_name"], r["profile_id"], _utcnow()))
                stats["from_profile_id"] += 1
            cx.execute(
                "INSERT OR IGNORE INTO person_mention(person_id, source, "
                "source_table, source_key, raw_name, norm_name, role, "
                "match_method, confidence) VALUES (?,?,?,?,?,?,?,?,?)",
                (pid, "reporter", "nih_project_pi", str(r["profile_id"]),
                 r["pi_name"], norm_light(r["pi_name"]), "investigator",
                 "profile_id", 1.0))

        if _table_exists(cx, "trial_official"):
            for r in cx.execute("SELECT DISTINCT nct_id, name, role FROM "
                                "trial_official WHERE name IS NOT NULL"):
                nm = norm_light(r["name"])
                hit = cx.execute(
                    "SELECT person_id FROM person_mention WHERE norm_name=? "
                    "AND match_method='profile_id' LIMIT 1", (nm,)).fetchone()
                cx.execute(
                    "INSERT OR IGNORE INTO person_mention(person_id, source, "
                    "source_table, source_key, raw_name, norm_name, role, "
                    "match_method, confidence) VALUES (?,?,?,?,?,?,?,?,?)",
                    (hit["person_id"] if hit else None, "ctgov",
                     "trial_official", r["nct_id"], r["name"], nm, r["role"],
                     "name" if hit else "unresolved", 0.70 if hit else None))
                stats["trial_official_matched" if hit else
                      "trial_official_unresolved"] += 1

        # Count GRANTS, not mention rows: source_key for a RePORTER mention is
        # the profile_id itself, so counting those gave every person exactly 1.
        cx.execute("""UPDATE person SET n_projects = (
            SELECT COUNT(DISTINCT pi.core_project_num) FROM nih_project_pi pi
            WHERE pi.profile_id = person.profile_id)""")
        cx.execute("""UPDATE person SET n_orgs = (
            SELECT COUNT(DISTINCT p.org_uei) FROM nih_project_pi pi
            JOIN nih_project p USING (core_project_num, fiscal_year)
            WHERE pi.profile_id = person.profile_id)""")
        cx.commit()
    log.info("resolve: people %s", dict(stats))
    return dict(stats)


def link_entities(ctx: RunContext) -> dict[str, int]:
    """The exact cross-source links. No fuzzy matching involved.

    trial_secondary_id with type='NIH' carries the grant number the sponsor
    declared, so ctgov -> RePORTER is an identifier join at confidence 1.0.
    EUDRACT_NUMBER and CTIS give the same trial's EU registration.
    """
    stats = defaultdict(int)
    with ctx.connect() as cx:
        if not _table_exists(cx, "trial_secondary_id"):
            return {}

        for r in cx.execute("""
                SELECT s.nct_id, s.id_value, p.core_project_num
                FROM trial_secondary_id s
                JOIN nih_project p ON p.core_project_num = s.id_value
                WHERE s.id_type = 'NIH'"""):
            cur = cx.execute(
                "INSERT OR IGNORE INTO entity_link(link_type, left_source, "
                "left_key, right_source, right_key, method, confidence, "
                "evidence) VALUES ('trial_grant','ctgov',?,'reporter',?,"
                "'declared_id',1.0,?)",
                (r["nct_id"], r["core_project_num"],
                 "secondaryIdInfos type=NIH declared by the sponsor"))
            stats["trial_grant"] += cur.rowcount

        for r in cx.execute("SELECT nct_id, id_type, id_value FROM "
                            "trial_secondary_id WHERE id_type IN "
                            "('EUDRACT_NUMBER','CTIS')"):
            cur = cx.execute(
                "INSERT OR IGNORE INTO entity_link(link_type, left_source, "
                "left_key, right_source, right_key, method, confidence, "
                "evidence) VALUES ('trial_eu','ctgov',?,?,?,'declared_id',1.0,?)",
                (r["nct_id"], r["id_type"].lower(), r["id_value"],
                 "EU registry id declared on the ClinicalTrials.gov record"))
            stats["trial_eu"] += cur.rowcount

        cx.commit()
    log.info("resolve: entity links %s", dict(stats))
    return dict(stats)




def _identifiers(cx, org_id: str) -> dict[str, set]:
    out: dict[str, set] = defaultdict(set)
    for r in cx.execute("SELECT scheme, value FROM org_identifier WHERE org_id=?",
                        (org_id,)):
        out[r["scheme"]].add(r["value"])
    return out


def _identifiers_conflict(cx, a: str, b: str) -> str | None:
    """Two orgs holding DIFFERENT values of the same identifier scheme are
    different organizations, whatever their names look like. This is the one
    piece of hard evidence available and it outranks any string similarity."""
    ia, ib = _identifiers(cx, a), _identifiers(cx, b)
    for scheme in set(ia) & set(ib):
        if ia[scheme] != ib[scheme]:
            return (f"{scheme} differs: {sorted(ia[scheme])} vs "
                    f"{sorted(ib[scheme])}")
    return None


def _merge_org(cx, keep: str, drop: str, reason: str, tier: int,
               run_id: int) -> None:
    """Move everything from `drop` onto `keep` and log it reversibly."""
    cx.execute("UPDATE org_mention SET org_id=? WHERE org_id=?", (keep, drop))
    cx.execute("UPDATE org_identifier SET org_id=? WHERE org_id=?", (keep, drop))
    cx.execute("UPDATE org SET status='merged' WHERE org_id=?", (drop,))
    cx.execute("INSERT INTO org_merge_log(kept_id, merged_id, reason, tier, "
               "merged_at, run_id) VALUES (?,?,?,?,?,?)",
               (keep, drop, reason, tier, _utcnow(), run_id))


def merge_orgs_by_key(cx, keyfn, method: str, tier: int, run_id: int,
                      stats) -> None:
    """Merge ORGS whose normalized key collides.

    This exists because of a real bug. Tier 1 groups unresolved MENTIONS by
    exact string, so "AUROBINDO PHARMA", "AUROBINDO PHARMA LTD" and "AUROBINDO
    PHARMA LIMITED" each became their own org. Tier 2 then looked for mentions
    with org_id IS NULL -- and there were none left, because tier 1 had claimed
    them all. Tier 2 could only ever see leftovers, so it never fired on the
    cases it was written for: three orgs, one company, all with
    norm_name='aurobindo pharma'.

    Operating on orgs rather than mentions fixes that. Orgs holding conflicting
    identifiers are never merged, whatever their names look like.
    """
    groups = defaultdict(list)
    for r in cx.execute("SELECT org_id, canonical_name FROM org "
                        "WHERE status='active' ORDER BY org_id"):
        k = keyfn(r["canonical_name"])
        if k:
            groups[k].append(r["org_id"])

    for key, ids in groups.items():
        if len(ids) < 2:
            continue
        keep = ids[0]
        for drop in ids[1:]:
            conflict = _identifiers_conflict(cx, keep, drop)
            if conflict:
                stats["blocked_by_identifier"] += 1
                log.info("resolve: NOT merging %s into %s -- %s",
                         drop, keep, conflict)
                continue
            _merge_org(cx, keep, drop, f"{method}: '{key}'", tier, run_id)
            stats[f"tier{tier}_merged"] += 1


def _next_seq(cx, table: str, col: str, prefix: str) -> int:
    row = cx.execute(f"SELECT MAX(CAST(SUBSTR({col}, {len(prefix)+2}) AS INTEGER)) "
                     f"FROM {table}").fetchone()
    return (row[0] or 0) + 1


def _refresh_org_stats(cx) -> None:
    cx.execute("""UPDATE org SET
        n_mentions = (SELECT COUNT(*) FROM org_mention m WHERE m.org_id=org.org_id),
        n_sources  = (SELECT COUNT(DISTINCT m.source) FROM org_mention m
                      WHERE m.org_id=org.org_id),
        last_seen  = ?""", (_utcnow(),))

    # Site flag and location, from the trial_location rows behind each mention.
    try:
        cx.execute("""UPDATE org SET
            is_site = (SELECT COUNT(*) > 0 FROM org_mention m
                       WHERE m.org_id = org.org_id AND m.role = 'site'),
            n_sites = (SELECT COUNT(DISTINCT m.source_key) FROM org_mention m
                       WHERE m.org_id = org.org_id AND m.role = 'site')""")
        cx.execute("""UPDATE org SET
            city = COALESCE(city, (
                SELECT l.city FROM org_mention m
                JOIN trial_location l ON l.nct_id = m.source_key
                                     AND l.facility = m.raw_name
                WHERE m.org_id = org.org_id AND m.role = 'site'
                  AND l.city IS NOT NULL LIMIT 1)),
            state = COALESCE(state, (
                SELECT l.state FROM org_mention m
                JOIN trial_location l ON l.nct_id = m.source_key
                                     AND l.facility = m.raw_name
                WHERE m.org_id = org.org_id AND m.role = 'site'
                  AND l.state IS NOT NULL LIMIT 1)),
            country = COALESCE(country, (
                SELECT l.country FROM org_mention m
                JOIN trial_location l ON l.nct_id = m.source_key
                                     AND l.facility = m.raw_name
                WHERE m.org_id = org.org_id AND m.role = 'site'
                  AND l.country IS NOT NULL LIMIT 1))
            WHERE is_site = 1""")
    except sqlite3.OperationalError:
        pass            # trial_location absent on a partial build


VIEWS = """
DROP VIEW IF EXISTS v_org;
CREATE VIEW v_org AS
SELECT o.org_id, o.canonical_name, o.org_type, o.city, o.state, o.country,
       o.is_site, o.n_sites, o.n_mentions, o.n_sources,
       (SELECT GROUP_CONCAT(DISTINCT m.source) FROM org_mention m
         WHERE m.org_id=o.org_id)                              AS sources,
       (SELECT GROUP_CONCAT(DISTINCT m.raw_name) FROM org_mention m
         WHERE m.org_id=o.org_id)                              AS spellings,
       (SELECT GROUP_CONCAT(i.scheme || '=' || i.value) FROM org_identifier i
         WHERE i.org_id=o.org_id)                              AS identifiers,
       (SELECT MIN(m.confidence) FROM org_mention m WHERE m.org_id=o.org_id)
                                                               AS weakest_match
FROM org o WHERE o.status='active';

-- Organizations seen in more than one source: the joins that did not exist
-- before this layer.
DROP VIEW IF EXISTS v_org_crosssource;
CREATE VIEW v_org_crosssource AS
SELECT * FROM v_org WHERE n_sources > 1 ORDER BY n_sources DESC, n_mentions DESC;

-- Organizations that both sponsor and host -- the reason sites were merged
-- into org rather than kept separate.
DROP VIEW IF EXISTS v_org_sponsor_and_site;
CREATE VIEW v_org_sponsor_and_site AS
SELECT o.org_id, o.canonical_name, o.city, o.state, o.country, o.n_sites,
       (SELECT COUNT(*) FROM org_mention m WHERE m.org_id=o.org_id
          AND m.role IN ('sponsor','grantee','applicant')) AS n_leading
FROM org o
WHERE o.is_site = 1
  AND EXISTS (SELECT 1 FROM org_mention m WHERE m.org_id=o.org_id
              AND m.role IN ('sponsor','grantee','applicant'));

DROP VIEW IF EXISTS v_review_queue;
CREATE VIEW v_review_queue AS
SELECT review_id, tier, confidence, name_a, name_b, evidence, decision
FROM org_review WHERE decision='pending' ORDER BY tier, confidence DESC;
"""


def rebuild(ctx: RunContext) -> dict[str, Any]:
    """The resolve phase. Stateful -- assignments and reviews survive rebuilds."""
    ensure_schema(ctx)
    out: dict[str, Any] = {}
    out["mentions"] = collect_mentions(ctx)
    out.update(resolve_orgs(ctx))
    out["reviews_applied"] = apply_reviews(ctx)
    out["reviews_queued"] = queue_reviews(ctx)
    out.update(resolve_people(ctx))
    out.update(link_entities(ctx))
    with ctx.connect() as cx:
        cx.executescript(VIEWS)
        cx.commit()
    return out
