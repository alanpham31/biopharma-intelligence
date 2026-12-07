#!/usr/bin/env python3
"""
probe_apis.py — one small request per source, then report the real structure.

Run this ONCE before any fetcher is written. Its job is to replace guesses with
facts: endpoint validity, envelope keys, where the identifier actually lives,
how pagination is expressed, and which fields are dates and in what format.

    python probe_apis.py                 # all five sources
    python probe_apis.py --source ctgov  # just one
    python probe_apis.py --save          # also write raw responses to probe_out/

Deliberately small: a handful of records per source. This is reconnaissance, not
ingestion. It writes to probe.db, not bio.db, so your real database stays clean.

Paste the output back and the fetchers get written against reality.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from context import RunContext                     # noqa: E402
from http_client import Session, HttpFailure, DeadlineExceeded   # noqa: E402

OUT = HERE / "probe_out"

DATE_SHAPES = [
    (re.compile(r"^\d{4}-\d{2}-\d{2}T"), "ISO datetime"),
    (re.compile(r"^\d{4}-\d{2}-\d{2}$"), "YYYY-MM-DD"),
    (re.compile(r"^\d{4}-\d{2}$"), "YYYY-MM"),
    (re.compile(r"^(19|20)\d{2}$"), "YYYY"),
    # Require a plausible year prefix: an 8-digit identifier is not a date.
    # RePORTER's agency_ic_admin.admin_org_id = "12500020" was misreported as
    # YYYYMMDD on the first run.
    (re.compile(r"^(19|20)\d{2}(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])$"), "YYYYMMDD"),
    (re.compile(r"^[A-Z][a-z]{2},\s\d"), "RFC 822"),
    # Fierce: 'Sep 1, 2026 10:17am'. Parsed by NEITHER parsedate_to_datetime nor
    # fromisoformat, so every Fierce date came back null on the first run.
    (re.compile(r"^[A-Z][a-z]{2}\s+\d{1,2},\s+\d{4}\s+\d{1,2}:\d{2}(am|pm)$", re.I),
     "Fierce '%b %d, %Y %I:%M%p' (naive!)"),
]


# ---------------------------------------------------------------------------
# reporting helpers
# ---------------------------------------------------------------------------

def hr(title: str) -> None:
    print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")


def sub(title: str) -> None:
    print(f"\n--- {title} ---")


def date_shape(v) -> str | None:
    if not isinstance(v, str):
        return None
    for rx, name in DATE_SHAPES:
        if rx.match(v):
            return name
    return None


def tree(obj, prefix="", depth=0, max_depth=3, out=None):
    """Compact type tree of a JSON object. Shows shape, not values."""
    if out is None:
        out = []
    if depth > max_depth:
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else k
            if isinstance(v, dict):
                out.append((path, f"object({len(v)} keys)", ""))
                tree(v, path, depth + 1, max_depth, out)
            elif isinstance(v, list):
                inner = type(v[0]).__name__ if v else "empty"
                out.append((path + "[]", f"array({len(v)} x {inner})", ""))
                if v and isinstance(v[0], dict):
                    tree(v[0], path + "[]", depth + 1, max_depth, out)
                elif v:
                    out.append((path + "[]", type(v[0]).__name__, str(v[0])[:40]))
            else:
                shape = date_shape(v)
                note = f"  <- {shape}" if shape else ""
                out.append((path, type(v).__name__ + note, str(v)[:46]))
    return out


def print_tree(obj, label: str, max_depth: int = 3) -> None:
    sub(f"{label} structure")
    rows = tree(obj, max_depth=max_depth)
    for path, kind, sample in rows[:70]:
        print(f"  {path:<62} {kind:<22} {sample}")
    if len(rows) > 70:
        print(f"  ... {len(rows) - 70} more paths")


def find_arrays(obj, prefix="", out=None):
    if out is None:
        out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{prefix}.{k}" if prefix else k
            if isinstance(v, list):
                out.append((p, len(v)))
                if v and isinstance(v[0], dict):
                    find_arrays(v[0], p + "[]", out)
            elif isinstance(v, dict):
                find_arrays(v, p, out)
    return out


def find_dates(obj, prefix="", out=None):
    if out is None:
        out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{prefix}.{k}" if prefix else k
            if isinstance(v, dict):
                find_dates(v, p, out)
            elif isinstance(v, list) and v and isinstance(v[0], dict):
                find_dates(v[0], p + "[]", out)
            else:
                s = date_shape(v)
                if s:
                    out.append((p, s, str(v)))
    return out


def envelope_report(data: dict) -> None:
    sub("envelope")
    for k, v in data.items():
        kind = (f"array({len(v)})" if isinstance(v, list)
                else f"object({len(v)} keys)" if isinstance(v, dict)
                else f"{type(v).__name__} = {str(v)[:50]}")
        flag = "   <-- LIKELY THE RECORD LIST" if isinstance(v, list) and v else ""
        print(f"  {k:<28} {kind}{flag}")


def save(name: str, text: str) -> None:
    OUT.mkdir(exist_ok=True)
    p = OUT / name
    p.write_text(text, encoding="utf-8")
    print(f"\n  raw response saved to {p}")


def ctx_for(cfg: dict) -> RunContext:
    now = datetime.now(timezone.utc)
    return RunContext(
        run_id=0, started_at=now, deadline=now + timedelta(minutes=10),
        config=cfg, db_path=HERE / "probe.db", raw_dir=HERE / "probe_out",
        cache_dir=HERE / "probe_out" / "cache", use_cache=False, dry_run=False)


# ---------------------------------------------------------------------------
# per-source probes
# ---------------------------------------------------------------------------

def probe_ctgov(ctx, cfg, do_save):
    hr("1. ClinicalTrials.gov v2")
    sc = ctx.source_config("ctgov")
    url = sc["url"]
    cond = (ctx.scope.get("indications") or ["renal fibrosis"])[0]
    params = {"format": "json", "query.cond": cond, "pageSize": 3,
              "sort": "LastUpdatePostDate:desc", "countTotal": "true"}
    print(f"GET {url}")
    print(f"    params: {params}")

    with Session(ctx, "ctgov") as s:
        r = s.get(url, params=params)
    print(f"\n  HTTP {r.status} | {len(r.text)} bytes | {r.elapsed_ms}ms | "
          f"content-type: {r.headers.get('content-type','?')}")
    data = r.json()
    envelope_report(data)
    if do_save:
        save("ctgov.json", r.text)

    key = next((k for k, v in data.items() if isinstance(v, list) and v), None)
    if not key:
        print("\n  !! no non-empty array at the top level — envelope key unknown")
        return
    recs = data[key]
    print(f"\n  record list key : {key!r}   ({len(recs)} records)")
    print(f"  pagination keys : "
          f"{[k for k in data if 'token' in k.lower() or 'next' in k.lower()] or 'NONE FOUND'}")
    print(f"  total count key : "
          f"{[k for k in data if 'total' in k.lower() or 'count' in k.lower()] or 'NONE FOUND'}")

    rec = recs[0]
    print_tree(rec, "first record", max_depth=3)

    sub("what the fetcher needs")
    nct = (rec.get("protocolSection", {}).get("identificationModule", {})
              .get("nctId"))
    print(f"  identifier at protocolSection.identificationModule.nctId : {nct!r}")
    print(f"  ASSUMPTION CONFIRMED: {nct is not None}")

    sub("date fields and their formats (mixed precision check)")
    for p, shape, val in find_dates(rec)[:20]:
        print(f"  {p:<62} {shape:<14} {val}")

    sub("arrays (each needs its own table)")
    for p, n in find_arrays(rec)[:20]:
        print(f"  {p:<62} {n} items")


def probe_openfda(ctx, cfg, do_save):
    hr("2. openFDA drugsfda")
    sc = ctx.source_config("openfda")
    url = sc["url"]
    since = (datetime.now(timezone.utc) - timedelta(days=120)).strftime("%Y%m%d")
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    # A PLAIN SPACE, not '+TO+'. urlencode escapes a literal '+' to %2B, so the
    # server received "[20260504+TO+20260901]" and threw a parse_exception at
    # column 56. With a space, urlencode emits '+' which the server decodes back
    # to a space. This is the single most common openFDA query mistake.
    params = {"search": f"submissions.submission_status_date:[{since} TO {today}]",
              "limit": 3}
    print(f"GET {url}")
    print(f"    params: {params}")

    with Session(ctx, "openfda") as s:
        r = s.get(url, params=params)
    print(f"\n  HTTP {r.status} | {len(r.text)} bytes | {r.elapsed_ms}ms")
    data = r.json()
    envelope_report(data)
    if do_save:
        save("openfda.json", r.text)

    meta = data.get("meta", {})
    print(f"\n  meta.last_updated : {meta.get('last_updated')!r}   "
          "<- freshness of FDA's data, better than your clock")
    print(f"  meta.results      : {meta.get('results')}")

    recs = data.get("results") or []
    if not recs:
        print("  !! no results — widen the date window")
        return
    rec = recs[0]
    print(f"\n  identifier application_number : {rec.get('application_number')!r}")
    print_tree(rec, "first record", max_depth=3)

    sub("date fields")
    for p, shape, val in find_dates(rec)[:15]:
        print(f"  {p:<62} {shape:<14} {val}")

    sub("arrays")
    for p, n in find_arrays(rec)[:20]:
        print(f"  {p:<62} {n} items")


def probe_reporter(ctx, cfg, do_save):
    hr("3. NIH RePORTER  (POST with JSON body)")
    sc = ctx.source_config("reporter")
    url = sc["url"]
    term = (ctx.scope.get("indications") or ["renal fibrosis"])[0]
    body = {
        "criteria": {
            "fiscal_years": sc.get("fiscal_years", [2025, 2026]),
            "advanced_text_search": {"operator": "and",
                                      "search_field": "abstracttext",
                                      "search_text": term},
        },
        "include_fields": ["ProjectNum", "CoreProjectNum", "FiscalYear",
                           "AwardAmount", "ActivityCode", "Organization",
                           "PrincipalInvestigators", "AbstractText",
                           "AwardNoticeDate", "AgencyIcAdmin", "ProjectTitle"],
        "offset": 0, "limit": 3,
        "sort_field": "award_notice_date", "sort_order": "desc",
    }
    print(f"POST {url}")
    print(f"     body: {json.dumps(body)[:220]}...")

    with Session(ctx, "reporter") as s:
        r = s.post_json(url, body)
    print(f"\n  HTTP {r.status} | {len(r.text)} bytes | {r.elapsed_ms}ms")
    data = r.json()
    envelope_report(data)
    if do_save:
        save("reporter.json", r.text)

    recs = data.get("results") or []
    if not recs:
        print("  !! no results — the include_fields names or criteria may be wrong")
        return
    rec = recs[0]
    print_tree(rec, "first record", max_depth=3)

    sub("the core-project trap: are these different?")
    print(f"  project_num      : {rec.get('project_num')!r}")
    print(f"  core_project_num : {rec.get('core_project_num')!r}")
    print("  (project_num encodes fiscal year + amendment; core is the program)")

    sub("person anchor")
    pis = rec.get("principal_investigators") or []
    if pis:
        print(f"  principal_investigators[0] keys : {list(pis[0].keys())}")
        print(f"  profile_id : {pis[0].get('profile_id')!r}   "
              "<- the durable person identifier")
    else:
        print("  !! no principal_investigators returned — check include_fields")

    sub("date fields")
    for p, shape, val in find_dates(rec)[:12]:
        print(f"  {p:<62} {shape:<14} {val}")


def probe_sbir(ctx, cfg, do_save):
    """The configured endpoint returned 403 Forbidden. That is a gateway
    rejection, not a bad query, so try several documented shapes and report
    which (if any) answers."""
    hr("4. SBIR.gov awards")
    sc = ctx.source_config("sbir")

    candidates = [
        (sc["url"], {"agency": "HHS", "keyword": "renal fibrosis",
                     "rows": 3, "start": 0}),
        (sc["url"], {"agency": "HHS", "keyword": "renal fibrosis",
                     "rows": 3, "start": 0, "format": "json"}),
        ("https://api.www.sbir.gov/public/api/awards.json",
         {"agency": "HHS", "keyword": "renal fibrosis", "rows": 3}),
        ("https://www.sbir.gov/api/awards.json",
         {"agency": "HHS", "keyword": "renal fibrosis", "rows": 3}),
        ("https://api.www.sbir.gov/public/api/awards",
         {"keyword": "kidney", "rows": 3}),
    ]

    working = None
    for url, params in candidates:
        print(f"\n  trying {url}")
        print(f"          {params}")
        try:
            with Session(ctx, "sbir", max_attempts=2) as s:
                r = s.get(url, params=params)
            print(f"    HTTP {r.status} | {len(r.text)} bytes")
            working = (url, params, r)
            break
        except HttpFailure as e:
            print(f"    {e.status}: {e.body_excerpt[:120]}")
        except DeadlineExceeded as e:
            print(f"    deadline: {e}")
            break

    if working is None:
        print("\n  !! every candidate refused. 403 with {\"message\":\"Forbidden\"} is")
        print("     the signature of an API gateway rejecting the request before it")
        print("     reaches the application. Check current SBIR.gov API docs for the")
        print("     endpoint path and whether a key or a specific Accept header is")
        print("     now required. Disable the source in config.toml until resolved:")
        print("     [sources.sbir] enabled = false")
        raise HttpFailure("no working SBIR endpoint found")

    url, params, r = working
    print(f"\n  WORKING ENDPOINT: {url}")
    print(f"  WORKING PARAMS  : {params}")
    data = r.json()
    if do_save:
        save("sbir.json", r.text)

    if isinstance(data, list):
        print(f"\n  TOP LEVEL IS A BARE ARRAY ({len(data)} items) — no envelope, "
              "no total count")
        recs = data
    else:
        envelope_report(data)
        recs = data.get("results") or data.get("response") or data.get("data") or []
    if not recs:
        print("  !! no results — try a broader keyword")
        return
    rec = recs[0]
    print_tree(rec, "first record", max_depth=2)
    sub("phase transition fields")
    for k in ("firm", "phase", "program", "agency", "branch", "award_year",
              "contract", "uei", "award_amount", "proposal_award_date"):
        print(f"  {k:<22} {rec.get(k)!r}")


def probe_rss(ctx, cfg, do_save):
    hr("5. RSS feeds")
    feeds = ctx.source_config("rss").get("feeds", [])
    for feed in feeds:
        sub(f"{feed['name']}  ({feed['kind']})")
        print(f"  GET {feed['url']}")
        try:
            with Session(ctx, "rss") as s:
                r = s.get(feed["url"])
        except (HttpFailure, DeadlineExceeded) as e:
            print(f"  FAILED: {type(e).__name__}: {e}")
            continue
        print(f"  HTTP {r.status} | {len(r.text)} bytes | "
              f"content-type: {r.headers.get('content-type','?')}")
        if do_save:
            save(f"rss_{feed['name']}.xml", r.text)

        try:
            root = ET.fromstring(r.text)
        except ET.ParseError as e:
            print(f"  !! NOT PARSEABLE XML: {e}")
            print(f"  first 200 chars: {r.text[:200]!r}")
            continue

        def local(t):
            return t.split("}", 1)[-1]

        print(f"  root tag: {root.tag}  (namespaced: {'}' in root.tag})")
        entries = [e for e in root.iter() if local(e.tag) in ("item", "entry")]
        print(f"  entries : {len(entries)}  "
              f"({'Atom' if entries and local(entries[0].tag)=='entry' else 'RSS'})")
        if not entries:
            continue
        it = entries[0]
        tags = [local(c.tag) for c in it]
        print(f"  child tags: {tags}")
        from collections import Counter as _C
        repeated = {t: n for t, n in _C(tags).items() if n > 1}
        if repeated:
            print(f"  REPEATED TAGS: {repeated}")
            print("    -> the parser must collect these as LISTS. A dict built with")
            print("       setdefault keeps only the first and silently drops the rest.")

        # The Fierce trap: is the title text nested inside another element?
        title_el = next((c for c in it if local(c.tag) == "title"), None)
        if title_el is not None:
            direct = (title_el.text or "").strip()
            full = "".join(title_el.itertext()).strip()
            nested = len(list(title_el)) > 0
            print(f"  title has child elements : {nested}"
                  f"{'   <-- .text WILL RETURN EMPTY, use itertext()' if nested else ''}")
            print(f"    .text     : {direct[:60]!r}")
            print(f"    itertext(): {full[:60]!r}")

        link_el = next((c for c in it if local(c.tag) == "link"), None)
        if link_el is not None:
            print(f"  link as text: {(link_el.text or '').strip()[:70]!r}")
            print(f"  link href attr: {link_el.get('href')!r}")

        for tag in ("pubDate", "published", "updated"):
            el = next((c for c in it if local(c.tag) == tag), None)
            if el is not None and el.text:
                v = el.text.strip()
                print(f"  {tag}: {v!r}  shape={date_shape(v)}"
                      f"{'   <-- -0000 parses NAIVE' if v.endswith('-0000') else ''}")

        desc_el = next((c for c in it if local(c.tag) in
                        ("description", "summary", "encoded")), None)
        if desc_el is not None:
            d = "".join(desc_el.itertext())
            print(f"  description: {len(d)} chars, contains HTML: "
                  f"{'<' in d and '>' in d}")
            print(f"    excerpt: {d[:110]!r}")


def probe_edgar(ctx, cfg, do_save):
    """EDGAR full-text search. THE LEAST VERIFIED ENDPOINT IN THE PIPELINE.

    efts.sec.gov is the backend the EDGAR search UI calls, not a documented
    public API -- data.sec.gov's documentation covers submissions and XBRL
    only. Everything sources/edgar.py assumes about it is a guess until this
    probe confirms it.
    """
    hr("6. SEC EDGAR full-text search  (UNVERIFIED ENDPOINT)")
    sc = ctx.source_config("edgar")
    url = sc.get("fts_url", "https://efts.sec.gov/LATEST/search-index")
    term = (ctx.scope.get("indications") or ["renal fibrosis"])[0]
    end = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    start = (datetime.now(timezone.utc) - timedelta(days=365)).strftime("%Y-%m-%d")
    params = {"q": f'"{term}"', "dateRange": "custom", "startdt": start,
              "enddt": end, "forms": "10-K,8-K,S-1", "from": 0, "size": 10}
    print(f"GET {url}")
    print(f"    params: {params}")

    with Session(ctx, "edgar") as s_:
        r = s_.get(url, params=params)
    print(f"\n  HTTP {r.status} | {len(r.text)} bytes | {r.elapsed_ms}ms | "
          f"content-type: {r.headers.get('content-type','?')}")
    data = r.json()
    envelope_report(data)
    if do_save:
        save("edgar_fts.json", r.text)

    hits = (data.get("hits") or {}).get("hits") or []
    total = ((data.get("hits") or {}).get("total") or {})
    print(f"\n  hits.hits          : {len(hits)} records")
    print(f"  hits.total         : {total}")
    if not hits:
        print("  !! no hits -- widen the date range or check the query syntax")
        return

    h = hits[0]
    print(f"\n  _id (natural key)  : {h.get('_id')!r}")
    print_tree(h, "first hit", max_depth=2)

    sub(f"what sources/edgar.py needs from _source")
    src = h.get("_source") or {}
    for field in ("ciks", "display_names", "root_form", "form", "file_date",
                  "file_type", "items", "adsh"):
        present = field in src
        print(f"  {'OK ' if present else '!! '}{field:16} {src.get(field)!r}")

    sub("does display_names carry the ticker?")
    for d in (src.get("display_names") or [])[:3]:
        print(f"  {d!r}")
    print("  (sources/edgar.py parses 'Name (TICKER) (CIK 0001234567)')")

    sub("how many distinct companies in this page?")
    comps = {}
    for x in hits:
        s2 = x.get("_source") or {}
        for c, d in zip(s2.get("ciks") or [], s2.get("display_names") or []):
            comps[c] = d
    for c, d in list(comps.items())[:8]:
        print(f"  {c}  {d}")
    print(f"\n  {len(comps)} companies in {len(hits)} hits -- this is the "
          "discovery output")


PROBES = {"ctgov": probe_ctgov, "openfda": probe_openfda,
          "reporter": probe_reporter, "sbir": probe_sbir, "rss": probe_rss,
          "edgar": probe_edgar}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(HERE / "config.toml"))
    ap.add_argument("--source", choices=list(PROBES))
    ap.add_argument("--save", action="store_true",
                    help="write raw responses to probe_out/ for inspection")
    a = ap.parse_args()

    with open(a.config, "rb") as fh:
        cfg = tomllib.load(fh)
    ctx = ctx_for(cfg)

    print(f"probe_apis.py | python {sys.version.split()[0]} | "
          f"UA: {ctx.user_agent}")
    print("One small request per source. Writes to probe.db, not bio.db.")

    names = [a.source] if a.source else list(PROBES)
    failures = []
    for name in names:
        try:
            PROBES[name](ctx, cfg, a.save)
        except HttpFailure as e:
            print(f"\n  !! HTTP FAILURE: {e}")
            if e.status:
                print(f"     status {e.status}")
            if e.body_excerpt:
                print(f"     server said: {e.body_excerpt[:400]}")
            failures.append(name)
        except DeadlineExceeded as e:
            print(f"\n  !! DEADLINE: {e}")
            failures.append(name)
        except Exception as e:
            import traceback
            print(f"\n  !! UNEXPECTED {type(e).__name__}: {e}")
            traceback.print_exc()
            failures.append(name)

    hr("summary")
    for n in names:
        print(f"  {n:<10} {'FAILED' if n in failures else 'reachable'}")
    if failures:
        print("\nA 404 usually means the endpoint path is wrong; a 400 means a "
              "parameter or field name is. The server's own message is printed "
              "above and normally names the problem.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
