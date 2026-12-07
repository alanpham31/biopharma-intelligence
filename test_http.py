#!/usr/bin/env python3
"""Exercises http_client.Session against a deliberately misbehaving local server."""
import gzip, json, threading, time, sys, shutil
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from context import RunContext
from http_client import Session, HttpFailure, DeadlineExceeded

STATE = {"flaky_hits": 0, "throttle_hits": 0}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # silence
        pass

    def _send(self, code, body: bytes, ctype="application/json", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/ok":
            self._send(200, json.dumps({"studies": [{"nctId": "NCT1"}],
                                        "query": self.path}).encode())
        elif p == "/flaky":                      # 500 twice, then succeed
            STATE["flaky_hits"] += 1
            if STATE["flaky_hits"] < 3:
                self._send(500, b'{"error":"transient"}')
            else:
                self._send(200, json.dumps({"ok": True,
                                            "hits": STATE["flaky_hits"]}).encode())
        elif p == "/throttle":                   # 429 with Retry-After: 1
            STATE["throttle_hits"] += 1
            if STATE["throttle_hits"] < 2:
                self._send(429, b'{"error":"slow down"}', extra={"Retry-After": "1"})
            else:
                self._send(200, b'{"ok":true}')
        elif p == "/throttle-date":               # 429 with an HTTP-date
            when = (datetime.now(timezone.utc) + timedelta(seconds=1))
            self._send(429, b'{"e":1}', extra={
                "Retry-After": when.strftime("%a, %d %b %Y %H:%M:%S GMT")})
        elif p == "/notfound":
            self._send(404, b'{"error":"no such endpoint","hint":"check the path"}')
        elif p == "/badrequest":
            self._send(400, b'{"error":"unknown field: pageSyze"}')
        elif p == "/html":                        # 200 but not JSON
            self._send(200, b"<html><body>Service Unavailable</body></html>",
                       ctype="text/html")
        elif p == "/gzip":
            body = gzip.compress(json.dumps({"gzipped": True}).encode())
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif p == "/latin1":
            body = "<rss><title>Café Ünïcode</title></rss>".encode("iso-8859-1")
            self._send(200, body, ctype="text/xml; charset=ISO-8859-1")
        elif p == "/slow":
            time.sleep(3)
            self._send(200, b'{"slow":true}')
        elif p == "/ua":
            self._send(200, json.dumps(
                {"ua": self.headers.get("User-Agent")}).encode())
        else:
            self._send(404, b'{}')

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or b"{}")
        self._send(200, json.dumps({"echo": body,
                                    "results": [{"core_project_num": "R01X"}]}).encode())


def make_ctx(tmp: Path, use_cache=False, budget_s=600, rps=50.0):
    tmp.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    return RunContext(
        run_id=1, started_at=now,
        deadline=now + timedelta(seconds=budget_s),
        config={"general": {"contact_email": "Test User test@example.com"},
                "cache": {"ttl_hours": 6},
                "sources": {"t": {"requests_per_sec": rps}}},
        db_path=tmp / "test.db", raw_dir=tmp / "raw",
        cache_dir=tmp / "cache", use_cache=use_cache, dry_run=False)


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    tmp = Path("/tmp/httptest")
    shutil.rmtree(tmp, ignore_errors=True)

    passed = failed = 0

    def check(name, fn):
        nonlocal passed, failed
        try:
            fn()
            print(f"  PASS  {name}")
            passed += 1
        except AssertionError as e:
            print(f"  FAIL  {name}: {e}")
            failed += 1
        except Exception as e:
            print(f"  ERROR {name}: {type(e).__name__}: {e}")
            failed += 1

    print("\n--- basics ---")
    ctx = make_ctx(tmp)
    s = Session(ctx, "t")

    def t_get():
        r = s.get(f"{base}/ok", params={"pageSize": 100, "empty": None})
        assert r.status == 200, r.status
        d = r.json()
        assert d["studies"][0]["nctId"] == "NCT1"
        assert "pageSize=100" in d["query"], d["query"]
        assert "empty" not in d["query"], "None params must be dropped"
    check("GET, params encoded, None dropped", t_get)

    def t_ua():
        r = s.get(f"{base}/ua")
        ua = r.json()["ua"]
        assert "biofetch" in ua and "test@example.com" in ua, ua
    check("User-Agent carries contact address", t_ua)

    def t_post():
        r = s.post_json(f"{base}/search", {"criteria": {"fiscal_years": [2026]}})
        assert r.json()["echo"]["criteria"]["fiscal_years"] == [2026]
    check("POST with JSON body", t_post)

    print("\n--- retries ---")

    def t_flaky():
        r = s.get(f"{base}/flaky")
        assert r.status == 200 and r.attempts == 3, (r.status, r.attempts)
        assert r.json()["hits"] == 3
    check("retries 500 then succeeds (3 attempts)", t_flaky)

    def t_throttle():
        t0 = time.monotonic()
        r = s.get(f"{base}/throttle")
        waited = time.monotonic() - t0
        assert r.status == 200, r.status
        assert waited >= 1.0, f"did not honour Retry-After (waited {waited:.2f}s)"
    check("honours Retry-After: 1 on 429", t_throttle)

    def t_retry_date():
        try:
            s.get(f"{base}/throttle-date")
            raise AssertionError("should have exhausted retries")
        except HttpFailure as e:
            assert e.status == 429 or "429" in str(e), e
    check("parses Retry-After as HTTP-date", t_retry_date)

    print("\n--- non-retryable ---")

    def t_404():
        t0 = time.monotonic()
        try:
            s.get(f"{base}/notfound")
            raise AssertionError("404 should raise")
        except HttpFailure as e:
            assert e.status == 404, e.status
            assert "no such endpoint" in e.body_excerpt, e.body_excerpt
            assert time.monotonic() - t0 < 1.0, "404 must not be retried"
    check("404 raises immediately with body excerpt", t_404)

    def t_400():
        try:
            s.get(f"{base}/badrequest")
            raise AssertionError("400 should raise")
        except HttpFailure as e:
            assert "pageSyze" in e.body_excerpt, e.body_excerpt
    check("400 surfaces the API's own error message", t_400)

    def t_html():
        r = s.get(f"{base}/html")
        try:
            r.json()
            raise AssertionError("should have raised on non-JSON")
        except HttpFailure as e:
            assert "not JSON" in str(e), e
            assert "Service Unavailable" in str(e), "excerpt should be included"
    check("200-but-HTML gives a useful error", t_html)

    print("\n--- decoding ---")

    def t_gzip():
        assert s.get(f"{base}/gzip").json()["gzipped"] is True
    check("gzip body decompressed", t_gzip)

    def t_latin1():
        r = s.get(f"{base}/latin1")
        assert "Café Ünïcode" in r.text, repr(r.text)
    check("ISO-8859-1 charset honoured", t_latin1)

    print("\n--- rate limiting ---")

    def t_rate():
        ctx2 = make_ctx(tmp / "rate", rps=2.0)
        s2 = Session(ctx2, "t")
        t0 = time.monotonic()
        for _ in range(3):
            s2.get(f"{base}/ok")
        span = time.monotonic() - t0
        assert span >= 1.0, f"3 requests at 2/s should take >=1s, took {span:.2f}s"
        s2.close()
    check("2 req/sec enforced by sleeping", t_rate)

    print("\n--- deadline ---")

    def t_deadline():
        ctx3 = make_ctx(tmp / "dl", budget_s=0, rps=50.0)
        s3 = Session(ctx3, "t")
        try:
            s3.get(f"{base}/ok")
            raise AssertionError("should have raised DeadlineExceeded")
        except DeadlineExceeded:
            pass
        s3.close()
    check("refuses to start with no budget left", t_deadline)

    def t_deadline_sleep():
        # The limiter is process-global per host, deliberately: the server does
        # not care which Session is calling it. So a previous test's timestamp
        # can force even the first request here to wait -- which is exactly the
        # behaviour under test.
        ctx4 = make_ctx(tmp / "dl2", budget_s=1, rps=0.1)   # 10s interval
        s4 = Session(ctx4, "t")
        raised = False
        try:
            s4.get(f"{base}/ok")
            s4.get(f"{base}/ok")        # one of these must need to sleep 10s
        except DeadlineExceeded as e:
            raised = True
            assert "budget" in str(e).lower(), e
        assert raised, "should refuse to sleep past the deadline"
        s4.close()
    check("refuses to sleep past the deadline", t_deadline_sleep)

    print("\n--- cache ---")

    def t_cache():
        ctxc = make_ctx(tmp / "c", use_cache=True)
        sc = Session(ctxc, "t")
        r1 = sc.get(f"{base}/ok")
        r2 = sc.get(f"{base}/ok")
        assert not r1.from_cache and r2.from_cache, (r1.from_cache, r2.from_cache)
        assert r1.text == r2.text
        # POST bodies must produce distinct cache entries
        a = sc.post_json(f"{base}/s", {"q": "alpha"})
        b = sc.post_json(f"{base}/s", {"q": "beta"})
        assert a.json()["echo"]["q"] == "alpha"
        assert b.json()["echo"]["q"] == "beta", "POST cache keyed on URL only!"
        sc.close()
    check("cache hit on repeat; POST keyed on url+body", t_cache)

    def t_nocache():
        ctxn = make_ctx(tmp / "n", use_cache=False)
        sn = Session(ctxn, "t")
        sn.get(f"{base}/ok")
        r2 = sn.get(f"{base}/ok")
        assert not r2.from_cache, "cache must be off by default"
        sn.close()
    check("cache off by default", t_nocache)

    print("\n--- network failure is a real failure ---")

    def t_unreachable():
        try:
            s2 = Session(make_ctx(tmp / "u", budget_s=30), "t", max_attempts=2)
            s2.get("http://127.0.0.1:1/nothing")
            raise AssertionError("should have raised, not fallen back to samples")
        except HttpFailure as e:
            assert "failed after 2 attempts" in str(e), e
        except DeadlineExceeded:
            pass
    check("unreachable host raises HttpFailure", t_unreachable)

    print("\n--- fetch_log ---")

    def t_log():
        import sqlite3
        cx = sqlite3.connect(ctx.db_path)
        rows = cx.execute("SELECT method, http_status, attempt, from_cache, "
                          "error FROM fetch_log ORDER BY log_id").fetchall()
        assert len(rows) > 10, f"only {len(rows)} rows logged"
        statuses = [r[1] for r in rows]
        assert 500 in statuses, "retried failures must be logged too"
        assert 404 in statuses, "non-retryable failures must be logged"
        assert any(r[4] for r in rows), "errors must be recorded"
        print(f"        {len(rows)} requests logged, statuses seen: "
              f"{sorted({s for s in statuses if s})}")
    check("every attempt logged, failures included", t_log)

    s.close()
    srv.shutdown()
    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
