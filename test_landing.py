#!/usr/bin/env python3
"""Tests for dates.py and landing.py. No network required."""
import json, shutil, sqlite3, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from context import RunContext
import dates
import landing

TMP = Path("/tmp/landingtest")
passed = failed = 0


def check(name, fn):
    global passed, failed
    try:
        fn(); print(f"  PASS  {name}"); passed += 1
    except AssertionError as e:
        print(f"  FAIL  {name}: {e}"); failed += 1
    except Exception as e:
        import traceback
        print(f"  ERROR {name}: {type(e).__name__}: {e}")
        traceback.print_exc(); failed += 1


def make_ctx(sub="a"):
    d = TMP / sub
    (d / "raw").mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    return RunContext(run_id=7, started_at=now,
                      deadline=now + timedelta(minutes=10),
                      config={"general": {"contact_email": "t@example.com"}},
                      db_path=d / "test.db", raw_dir=d / "raw",
                      cache_dir=d / "cache", use_cache=False, dry_run=False)


shutil.rmtree(TMP, ignore_errors=True)

# ===================================================================== dates
print("\n--- dates: partial precision (the ClinicalTrials.gov problem) ---")

def t_partial():
    cases = [("2027",       "2027-01-01", "year"),
             ("2026-08",    "2026-08-01", "month"),
             ("2026-08-31", "2026-08-31", "day"),
             ("20240712",   "2024-07-12", "day"),
             ("2026-08-25T00:00:00", "2026-08-25", "day")]
    for raw, val, prec in cases:
        p = dates.parse_partial(raw)
        assert p.raw == raw, f"{raw}: raw not preserved ({p.raw})"
        assert p.value == val, f"{raw}: got {p.value}, want {val}"
        assert p.precision == prec, f"{raw}: got {p.precision}, want {prec}"
check("YYYY / YYYY-MM / YYYY-MM-DD / YYYYMMDD, raw preserved", t_partial)

def t_partial_bad():
    for bad in ["", "not a date", "12500020", "100296574"]:
        p = dates.parse_partial(bad)
        assert p.value is None, f"{bad!r} should not parse (got {p.value})"
    assert dates.parse_partial("12500020").precision in (None, "unknown")
check("8-digit IDs are not dates (RePORTER admin_org_id)", t_partial_bad)

def t_partial_none():
    p = dates.parse_partial(None)
    assert p == (None, None, None)
check("None in, None out", t_partial_none)

def t_sorting():
    # Padding exists so mixed-precision values sort CHRONOLOGICALLY as strings.
    raws = ["2027", "2026-08", "2026-08-31", "2025", "2026-12"]
    pairs = sorted((dates.parse_partial(r).value, r) for r in raws)
    order = [r for _, r in pairs]
    assert order == ["2025", "2026-08", "2026-08-31", "2026-12", "2027"], order
    # And the padded form is what makes it work: '2026-08' < '2026-08-31'
    assert dates.parse_partial("2026-08").value < dates.parse_partial("2026-08-31").value
check("mixed-precision values sort chronologically as strings", t_sorting)

print("\n--- dates: timestamps and the timezone decision ---")

def t_rfc822():
    t = dates.parse_timestamp("Tue, 01 Sep 2026 12:15 GMT")   # GlobeNewswire
    assert t.utc == "2026-09-01T12:15:00Z", t.utc
    assert t.tz_source == "explicit", t.tz_source
check("RFC 822 without seconds (GlobeNewswire)", t_rfc822)

def t_offset():
    t = dates.parse_timestamp("Tue, 18 Aug 2026 14:47:00 -0400")
    assert t.utc == "2026-08-18T18:47:00Z", t.utc
    assert t.tz_source == "explicit"
check("RFC 822 with -0400 offset", t_offset)

def t_naive_0000():
    # The trap: parsedate_to_datetime returns a NAIVE datetime for -0000.
    t = dates.parse_timestamp("Fri, 14 Aug 2026 07:00:00 -0000")
    assert t.utc is not None, "should still parse"
    assert t.tz_source.startswith("assumed:"), \
        f"-0000 is naive and must be recorded as assumed, got {t.tz_source}"
check("'-0000' recorded as assumed, not silently local", t_naive_0000)

def t_fierce():
    t = dates.parse_timestamp("Sep 1, 2026 10:17am")
    assert t.raw == "Sep 1, 2026 10:17am", "raw string must be preserved"
    assert t.utc is not None, "Fierce format must parse (it returned None live)"
    assert "America/New_York" in t.tz_source, t.tz_source
    # 10:17 ET in September = 14:17 UTC
    assert t.utc == "2026-09-01T14:17:00Z", t.utc
check("Fierce '%b %d, %Y %I:%M%p' -> UTC, assumption recorded", t_fierce)

def t_fierce_pm():
    t = dates.parse_timestamp("Sep 1, 2026 1:05pm")
    assert t.utc == "2026-09-01T17:05:00Z", t.utc
check("Fierce pm times", t_fierce_pm)

def t_reporter_naive_iso():
    t = dates.parse_timestamp("2026-08-25T00:00:00", assume_naive_tz=False)
    assert t.utc == "2026-08-25T00:00:00Z", t.utc
    assert t.tz_source == "assumed:UTC", t.tz_source
check("RePORTER naive ISO -> UTC when told to", t_reporter_naive_iso)

def t_columns():
    c = dates.partial_columns("start_date", "2026-08")
    assert c == {"start_date_raw": "2026-08", "start_date": "2026-08-01",
                 "start_date_precision": "month"}, c
    c2 = dates.timestamp_columns("published", "Sep 1, 2026 10:17am")
    assert c2["published_raw"] == "Sep 1, 2026 10:17am"
    assert c2["published"] == "2026-09-01T14:17:00Z"
    assert "America/New_York" in c2["published_tz_source"]
check("column helpers emit raw + value + provenance", t_columns)

# =================================================================== landing
print("\n--- landing: schema and assumptions register ---")
ctx = make_ctx("a")

def t_schema():
    landing.ensure_schema(ctx)
    with ctx.connect() as cx:
        names = {r[0] for r in cx.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
    for t in ("raw_page", "raw_record", "source_cursor", "assumption",
              "record_versions"):
        assert t in names, f"{t} missing (have {sorted(names)})"
check("schema created, idempotent", t_schema)

def t_idempotent_schema():
    landing.ensure_schema(ctx)      # twice must be safe
    with ctx.connect() as cx:
        n = cx.execute("SELECT COUNT(*) FROM assumption").fetchone()[0]
    assert n == len(landing.SEED_ASSUMPTIONS), n
check("re-running does not duplicate assumptions", t_idempotent_schema)

def t_assumption_stored():
    with ctx.connect() as cx:
        row = cx.execute("SELECT * FROM assumption WHERE key=?",
                         ("fierce.naive_timestamp_timezone",)).fetchone()
    assert row is not None, "the Fierce timezone decision must be recorded"
    assert row["value"] == "America/New_York", row["value"]
    assert row["status"] == "assumed"
    assert "latency" in row["consequence"].lower(), \
        "consequence should say what breaks"
    print(f"        recorded: {row['key']} = {row['value']} [{row['status']}]")
check("the timezone decision is queryable, with its consequence", t_assumption_stored)

def t_unverified_list():
    with ctx.connect() as cx:
        rows = cx.execute("SELECT key FROM assumption WHERE status='assumed'"
                          ).fetchall()
    keys = [r[0] for r in rows]
    assert "fierce.naive_timestamp_timezone" in keys
    print(f"        still unverified: {keys}")
check("SELECT WHERE status='assumed' lists what could be wrong", t_unverified_list)

print("\n--- landing: archive and dedupe ---")

STUDY_A = {"protocolSection": {"identificationModule": {"nctId": "NCT001"},
                               "statusModule": {"overallStatus": "RECRUITING",
                                                "lastUpdatePostDateStruct": {"date": "2026-08-09"}},
                               "designModule": {"enrollmentInfo": {"count": 240}}}}
STUDY_B = {"protocolSection": {"identificationModule": {"nctId": "NCT002"},
                               "statusModule": {"overallStatus": "COMPLETED",
                                                "lastUpdatePostDateStruct": {"date": "2026-08-11"}}}}

def key_fn(r):
    return r.get("protocolSection", {}).get("identificationModule", {}).get("nctId")

def wm_fn(r):
    return (r.get("protocolSection", {}).get("statusModule", {})
             .get("lastUpdatePostDateStruct", {}).get("date"))

def page_of(recs):
    return json.dumps({"studies": recs, "totalCount": len(recs)}, sort_keys=True)

def t_land():
    body = page_of([STUDY_A, STUDY_B])
    r = landing.land_page(ctx, "ctgov", "http://x/studies", body,
                          [STUDY_A, STUDY_B], key_fn, watermark_fn=wm_fn)
    assert r.records_new == 2, r
    assert r.records_seen == 2
    assert r.max_watermark == "2026-08-11", r.max_watermark
    assert Path(r.raw_path).exists(), "archive file must exist"
    assert Path(r.raw_path).read_text() == body, "archive must be byte-identical"
    print(f"        archived to {Path(r.raw_path).relative_to(ctx.raw_dir)}")
check("lands records, archives the response verbatim", t_land)

def t_file_partitioned():
    files = list(ctx.raw_dir.rglob("*.json"))
    assert files, "no archive files"
    rel = files[0].relative_to(ctx.raw_dir).parts
    assert len(rel) == 5, f"expected YYYY/MM/DD/source/file, got {rel}"
    assert rel[3] == "ctgov", rel
check("archive is date-partitioned by source", t_file_partitioned)

def t_idempotent_land():
    body = page_of([STUDY_A, STUDY_B])
    r = landing.land_page(ctx, "ctgov", "http://x/studies", body,
                          [STUDY_A, STUDY_B], key_fn, watermark_fn=wm_fn)
    assert r.records_new == 0, f"re-landing must add nothing, got {r.records_new}"
    assert r.records_reobserved == 2, r
    assert r.page_was_duplicate, "identical page should be recognised"
    with ctx.connect() as cx:
        n = cx.execute("SELECT COUNT(*) FROM raw_record").fetchone()[0]
        obs = cx.execute("SELECT SUM(n_observations) FROM raw_record").fetchone()[0]
    assert n == 2 and obs == 4, (n, obs)
check("re-landing identical data changes nothing (idempotent)", t_idempotent_land)

def t_change_detection():
    changed = json.loads(json.dumps(STUDY_A))
    changed["protocolSection"]["designModule"]["enrollmentInfo"]["count"] = 180
    changed["protocolSection"]["statusModule"]["lastUpdatePostDateStruct"]["date"] = "2026-08-20"
    body = page_of([changed])
    r = landing.land_page(ctx, "ctgov", "http://x/studies", body, [changed],
                          key_fn, watermark_fn=wm_fn)
    assert r.records_new == 1, r
    assert r.records_changed == 1, f"should be flagged as CHANGED, got {r}"
    with ctx.connect() as cx:
        rows = cx.execute("SELECT * FROM record_versions").fetchall()
        vals = cx.execute("SELECT json_extract(payload,"
                          "'$.protocolSection.designModule.enrollmentInfo.count') "
                          "FROM raw_record WHERE natural_key='NCT001' "
                          "ORDER BY record_id").fetchall()
    assert len(rows) == 1 and rows[0]["n_versions"] == 2, rows
    assert [v[0] for v in vals] == [240, 180], vals
    print("        enrollment 240 -> 180, both versions retained")
check("changed record stored as a new version, old one kept", t_change_detection)

def t_no_key():
    # RSS has no identifier; key_fn returns a derived hash instead.
    item = {"title": "X", "link": "http://e/a"}
    body = json.dumps({"items": [item]})
    r = landing.land_page(ctx, "rss_test", "http://e/feed", body, [item],
                          lambda x: landing._sha256(x["link"]), ext="xml")
    assert r.records_new == 1
    with ctx.connect() as cx:
        k = cx.execute("SELECT natural_key FROM raw_record WHERE source='rss_test'"
                       ).fetchone()[0]
    assert len(k) == 64, "derived key should be a hash"
check("derived natural key (RSS has no identifier)", t_no_key)

print("\n--- landing: cursors ---")

def t_cursor_roundtrip():
    assert landing.get_cursor(ctx, "ctgov") is None, "should start empty"
    landing.set_cursor(ctx, "ctgov", "lastUpdatePostDate", "2026-08-20", "ok",
                       "first run", records=3)
    assert landing.get_cursor(ctx, "ctgov") == "2026-08-20"
check("cursor round-trips", t_cursor_roundtrip)

def t_cursor_never_rewinds():
    landing.set_cursor(ctx, "ctgov", "lastUpdatePostDate", "2026-08-01",
                       "partial", "a partial run", records=1)
    got = landing.get_cursor(ctx, "ctgov")
    assert got == "2026-08-20", f"watermark must not rewind, got {got}"
check("a partial run cannot rewind the watermark", t_cursor_never_rewinds)

def t_cursor_totals():
    with ctx.connect() as cx:
        row = cx.execute("SELECT total_records, last_status FROM source_cursor "
                         "WHERE source='ctgov'").fetchone()
    assert row["total_records"] == 4, row["total_records"]
check("cursor accumulates record totals", t_cursor_totals)

print("\n--- landing: orphan detection ---")

def t_orphans():
    stray = ctx.raw_dir / "2026" / "01" / "01" / "ctgov" / "deadbeef.json"
    stray.parent.mkdir(parents=True, exist_ok=True)
    stray.write_text("{}")
    orphans = landing.orphan_files(ctx)
    assert stray in orphans, "stray archive file should be detected"
    assert len(orphans) == 1, [str(o) for o in orphans]
check("files with no DB row are detectable", t_orphans)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
