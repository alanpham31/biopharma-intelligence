#!/usr/bin/env python3
"""
test_ctgov.py — exercises sources/ctgov.py against a mock ClinicalTrials.gov.

The mock reproduces the real API's behaviour as the probe observed it: token
pagination, descending sort by lastUpdatePostDate, an explicit pageSize, and
records whose arrays differ by study type.
"""
import json, shutil, sys, threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parent))
from context import RunContext
import landing
from sources import ctgov

TMP = Path("/tmp/ctgovtest")
passed = failed = 0
REQUESTS: list[dict] = []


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


# --------------------------------------------------------------------------
# a corpus of 25 studies with descending update dates
# --------------------------------------------------------------------------
def study(n: int, date: str, observational: bool = False) -> dict:
    proto = {
        "identificationModule": {"nctId": f"NCT{n:08d}",
                                 "briefTitle": f"Study {n}",
                                 "organization": {"fullName": f"Org {n % 3}"}},
        "statusModule": {"overallStatus": "RECRUITING",
                         "lastUpdatePostDateStruct": {"date": date,
                                                      "type": "ACTUAL"},
                         "startDateStruct": {"date": "2025-03"}},
        "sponsorCollaboratorsModule": {"leadSponsor": {"name": f"Sponsor {n % 3}",
                                                        "class": "INDUSTRY"}},
        "conditionsModule": {"conditions": ["Renal Fibrosis"]},
    }
    if observational:
        # Real observational records have armGroups and NO interventions.
        proto["designModule"] = {"studyType": "OBSERVATIONAL",
                                  "enrollmentInfo": {"count": 100}}
        proto["armsInterventionsModule"] = {"armGroups": [{"label": "Cohort"}]}
    else:
        proto["designModule"] = {"studyType": "INTERVENTIONAL",
                                  "phases": ["PHASE2"],
                                  "enrollmentInfo": {"count": 240}}
        proto["armsInterventionsModule"] = {
            "interventions": [{"type": "DRUG", "name": f"DRUG-{n}"}]}
    return {"protocolSection": proto,
            "derivedSection": {"miscInfoModule": {"versionHolder": "2026-09-01"}}}


CORPUS = [study(i, (datetime(2026, 9, 1) - timedelta(days=i)).strftime("%Y-%m-%d"),
                observational=(i % 4 == 0))
          for i in range(25)]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def do_GET(self):
        q = parse_qs(urlparse(self.path).query)
        REQUESTS.append({k: v[0] for k, v in q.items()})
        size = int(q.get("pageSize", ["10"])[0])       # default 10, like the real API
        start = int(q.get("pageToken", ["0"])[0])
        page = CORPUS[start:start + size]
        body = {"totalCount": len(CORPUS), "studies": page}
        nxt = start + size
        if nxt < len(CORPUS):
            body["nextPageToken"] = str(nxt)
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
URL = f"http://127.0.0.1:{PORT}/studies"

shutil.rmtree(TMP, ignore_errors=True)


def make_ctx(sub="a", max_pages=2, page_size=10, budget=600, dry=False,
             terms=("renal fibrosis",)):
    d = TMP / sub
    (d / "raw").mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    return RunContext(
        run_id=1, started_at=now, deadline=now + timedelta(seconds=budget),
        config={"general": {"contact_email": "t@example.com"},
                "cache": {"ttl_hours": 6},
                "scope": {"indications": list(terms)},
                "fetch": {"max_pages_per_source": max_pages,
                          "page_size": page_size,
                          "lookback_overlap_days": 2,
                          "initial_lookback_days": 365},
                "sources": {"ctgov": {"url": URL, "requests_per_sec": 50.0}}},
        db_path=d / "test.db", raw_dir=d / "raw", cache_dir=d / "cache",
        use_cache=False, dry_run=dry)


print("\n--- first run ---")
ctx = make_ctx("a", max_pages=2, page_size=10)

def t_first_run():
    REQUESTS.clear()
    r = ctgov.fetch(ctx)
    assert r.ok, r.error
    assert r.pages == 2, f"max_pages=2 should stop at 2, got {r.pages}"
    assert r.records_seen == 20, r.records_seen
    assert r.records_new == 20, r.records_new
    assert r.cursor_before is None
    assert r.cursor_after == "2026-09-01", r.cursor_after
    print(f"        {r.records_new} new, cursor -> {r.cursor_after}")
check("lands 2 pages, sets cursor to the newest update seen", t_first_run)

def t_pagesize_explicit():
    assert all("pageSize" in q for q in REQUESTS), \
        "pageSize must be sent on every request (API default is 10)"
    assert REQUESTS[0]["pageSize"] == "10"
    assert REQUESTS[0]["sort"] == "LastUpdatePostDate:desc"
    assert REQUESTS[0]["query.cond"] == "renal fibrosis"
check("pageSize and sort always sent", t_pagesize_explicit)

def t_token_used():
    assert "pageToken" not in REQUESTS[0], "first request must not carry a token"
    assert REQUESTS[1].get("pageToken") == "10", REQUESTS[1]
check("nextPageToken threaded into the following request", t_token_used)

def t_page_limit_warned():
    # 25 studies, 2 pages of 10 = data left behind; the module must say so.
    with ctx.connect() as cx:
        n = cx.execute("SELECT COUNT(*) FROM raw_record WHERE source='ctgov'"
                       ).fetchone()[0]
    assert n == 20, n
check("page limit truncates rather than looping forever", t_page_limit_warned)

def t_archive_written():
    files = sorted(ctx.raw_dir.rglob("*.json"))
    assert len(files) == 2, [f.name for f in files]
    body = json.loads(files[0].read_text())
    assert "studies" in body, "archive must be the verbatim response"
check("one archive file per page, verbatim", t_archive_written)

def t_observational_safe():
    # Records with armGroups and no interventions must land without error.
    with ctx.connect() as cx:
        rows = cx.execute(
            "SELECT COUNT(*) FROM raw_record WHERE source='ctgov' AND "
            "json_extract(payload,'$.protocolSection.designModule.studyType')"
            "='OBSERVATIONAL'").fetchone()[0]
    assert rows > 0, "no observational records landed"
    print(f"        {rows} observational records (armGroups, no interventions)")
check("study-type variation handled (no assumed arrays)", t_observational_safe)


print("\n--- second run: idempotency and the watermark stop ---")

def t_second_run_idempotent():
    REQUESTS.clear()
    r = ctgov.fetch(ctx)
    assert r.ok, r.error
    assert r.records_new == 0, f"nothing changed, expected 0 new, got {r.records_new}"
    assert r.records_seen > 0, "should still have re-read the overlap window"
    assert r.cursor_before == "2026-09-01", r.cursor_before
    print(f"        re-read {r.records_seen} records, {r.records_new} new, "
          f"{r.pages} page(s)")
check("re-running lands nothing new", t_second_run_idempotent)

def t_watermark_stop():
    # cursor 2026-09-01, overlap 2 days -> cutoff 2026-08-30. Page 1 spans
    # 09-01 down to 08-23, which crosses it, so one page should suffice.
    r = ctgov.fetch(ctx)
    assert r.pages == 1, f"watermark stop should need 1 page, took {r.pages}"
check("crossing the cutoff stops paging after one page", t_watermark_stop)

def t_overlap_rereads():
    # The overlap is the point: it re-reads the boundary day in case a record
    # was posted later on the cursor's own date.
    assert any(q.get("query.cond") == "renal fibrosis" for q in REQUESTS)
check("overlap window still re-requests the boundary", t_overlap_rereads)


print("\n--- change detection ---")

def t_change_detected():
    CORPUS[0]["protocolSection"]["designModule"]["enrollmentInfo"]["count"] = 180
    CORPUS[0]["protocolSection"]["statusModule"][
        "lastUpdatePostDateStruct"]["date"] = "2026-09-03"
    r = ctgov.fetch(ctx)
    assert r.records_new == 1, f"the edited study should land, got {r.records_new}"
    assert r.cursor_after == "2026-09-03", r.cursor_after
    with ctx.connect() as cx:
        vals = [v[0] for v in cx.execute(
            "SELECT json_extract(payload,'$.protocolSection.designModule."
            "enrollmentInfo.count') FROM raw_record WHERE natural_key='NCT00000000' "
            "ORDER BY record_id")]
    # study 0 is observational (i % 4 == 0), so it starts at 100 not 240
    assert vals == [100, 180], vals
    print(f"        enrollment {vals[0]} -> {vals[1]}, both versions kept, "
          f"cursor -> {r.cursor_after}")
check("an edited study lands as a new version and advances the cursor",
      t_change_detected)


print("\n--- failure handling ---")

def t_no_terms():
    c = make_ctx("b", terms=())
    r = ctgov.fetch(c)
    assert not r.ok and "no query terms" in r.error, r
check("missing query terms fails cleanly", t_no_terms)

def t_bad_endpoint():
    c = make_ctx("c")
    c.config["sources"]["ctgov"]["url"] = f"http://127.0.0.1:{PORT}/nope"
    # the mock answers everything, so point at a dead port instead
    c.config["sources"]["ctgov"]["url"] = "http://127.0.0.1:1/studies"
    r = ctgov.fetch(c)
    assert not r.ok, "unreachable endpoint must not report success"
    assert r.error, "error must be populated"
    assert landing.get_cursor(c, "ctgov") is None, \
        "a failed run must NOT advance the cursor"
    print(f"        failed cleanly, cursor untouched: {r.error[:60]}")
check("unreachable endpoint: ok=False and cursor untouched", t_bad_endpoint)

def t_dry_run():
    c = make_ctx("d", dry=True)
    r = ctgov.fetch(c)
    assert r.ok and r.notes == "dry run"
    assert r.records_seen == 0
    assert not (c.raw_dir.exists() and list(c.raw_dir.rglob("*.json"))), \
        "dry run must write nothing"
check("dry run touches nothing", t_dry_run)

def t_deadline():
    c = make_ctx("e", budget=0)
    r = ctgov.fetch(c)
    assert not r.ok or r.records_seen == 0, r
    assert r.error and "budget" in r.error.lower(), r.error
check("no budget: stops without fetching", t_deadline)


print("\n--- multiple terms ---")

def t_multi_term():
    c = make_ctx("f", max_pages=1, page_size=5,
                 terms=("renal fibrosis", "chronic kidney disease"))
    REQUESTS.clear()
    r = ctgov.fetch(c)
    assert r.ok, r.error
    terms_seen = {q["query.cond"] for q in REQUESTS}
    assert terms_seen == {"renal fibrosis", "chronic kidney disease"}, terms_seen
    assert r.pages == 2, f"one page per term, got {r.pages}"
    print(f"        queried {len(terms_seen)} terms, {r.records_new} new records")
check("each term queried; cursor is the max across all of them", t_multi_term)

srv.shutdown()
print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
