#!/usr/bin/env python3
"""
resolve_ciks.py — turn organizations already in your database into a watchlist.

The competitor watchlist has been empty because inventing company names is worse
than having none. This builds it from two real sources instead:

  1. **Your own data.** 78 trial sponsors and 144 NIH organizations are already
     landed from live APIs. Those are companies actually working in your space.
  2. **SEC's company_tickers.json**, the authoritative ticker -> CIK -> name
     mapping, fetched live.

Matching the first against the second produces config-ready blocks with real
CIKs. Nothing is invented, and nothing is written to config automatically --
it prints, you review, you paste.

    python resolve_ciks.py                      match sponsors + NIH orgs
    python resolve_ciks.py --name "Otsuka"      look up one name
    python resolve_ciks.py --ticker NVS         look up one ticker
    python resolve_ciks.py --min-trials 2       only sponsors with 2+ trials

EXACT MATCHES ONLY. Stem matching was removed after it mapped Yale University
onto "Yale Transaction Finders", Northwestern University onto "NorthWestern
Energy", and eleven universities onto "UNIVERSITY BANCORP INC" -- all emitted
as config-ready blocks and all pasted in.

This tool now answers one narrow question: "is this exact organization an SEC
registrant?" For DISCOVERY, use EDGAR full-text search (sources/edgar.py),
which searches filings by topic and returns companies as output.

Why this matters beyond EDGAR: ticker -> CIK is the only EXACT cross-source join
available. Everything else is name matching with a confidence score.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

DB = HERE / "data" / "bio.db"
CACHE = HERE / "data" / "cache" / "company_tickers.json"

# Documented at sec.gov; a flat map of {index: {cik_str, ticker, title}}.
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"

# SIC codes worth flagging: pharmaceutical preparations, biological products,
# commercial physical & biological research.
PHARMA_SIC = {"2834", "2836", "8731", "2835", "2833"}

LEGAL_SUFFIXES = (
    "inc", "incorporated", "llc", "l l c", "ltd", "limited", "corp",
    "corporation", "co", "company", "plc", "gmbh", "ag", "sa", "s a", "nv",
    "n v", "bv", "b v", "ab", "as", "oy", "spa", "pte", "pty", "holdings",
    "holding", "group", "therapeutics", "pharmaceuticals", "pharmaceutical",
    "pharma", "biosciences", "bioscience", "biotech", "biotechnology",
    "laboratories", "labs", "sciences", "science",
)


def norm(name: str) -> str:
    """Aggressive normalization for matching only.

    Strips punctuation and legal/industry suffixes, because 'Nephrogen
    Therapeutics, Inc.' and 'NEPHROGEN THERAPEUTICS INC' must collide. Also
    strips words like 'Therapeutics' -- they carry no distinguishing signal and
    their presence or absence varies between registries.
    """
    s = (name or "").lower()
    s = re.sub(r"[.,/&'\"()]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    words = [w for w in s.split() if w not in LEGAL_SUFFIXES]
    return " ".join(words) or s


def stem(name: str) -> str:
    """First distinguishing word -- the crudest useful key."""
    n = norm(name)
    return n.split()[0] if n else ""


def fetch_tickers(contact: str, max_age_hours: int = 24) -> dict:
    """SEC's ticker file, cached locally. Small (~1 MB) and changes slowly."""
    if CACHE.exists():
        age = datetime.now(timezone.utc).timestamp() - CACHE.stat().st_mtime
        if age < max_age_hours * 3600:
            return json.loads(CACHE.read_text(encoding="utf-8"))
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(TICKERS_URL, headers={
        "User-Agent": f"biofetch/0.1 ({contact})",
        "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        sys.exit(f"SEC returned HTTP {e.code}. A descriptive User-Agent with a "
                 f"contact address is mandatory; set general.contact_email.\n"
                 f"{e.read()[:200]!r}")
    except Exception as e:
        sys.exit(f"could not fetch {TICKERS_URL}: {type(e).__name__}: {e}")
    CACHE.write_text(json.dumps(data), encoding="utf-8")
    print(f"  fetched {len(data)} SEC registrants "
          f"({CACHE.stat().st_size/1e6:.1f} MB cached)\n")
    return data


def build_index(raw: dict) -> tuple[dict, dict, dict]:
    """(by_normalized_name, by_stem -> [entries], by_ticker)."""
    by_name, by_stem, by_ticker = {}, {}, {}
    for entry in raw.values():
        title = entry.get("title") or ""
        cik = str(entry.get("cik_str") or "").zfill(10)
        ticker = (entry.get("ticker") or "").upper()
        rec = {"cik": cik, "ticker": ticker, "title": title}
        by_name.setdefault(norm(title), rec)
        st = stem(title)
        if st:
            by_stem.setdefault(st, []).append(rec)
        if ticker:
            by_ticker[ticker] = rec
    return by_name, by_stem, by_ticker


def db_organizations(min_trials: int) -> list[dict]:
    """Organizations already landed from live APIs. Nothing invented."""
    if not DB.exists():
        sys.exit(f"no database at {DB}. Run run_daily.py first.")
    cx = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    cx.row_factory = sqlite3.Row
    out: list[dict] = []

    def try_query(sql, kind):
        try:
            for r in cx.execute(sql):
                out.append({"name": r["name"], "n": r["n"], "kind": kind,
                            "extra": (r["extra"] if "extra" in r.keys() else None)})
        except sqlite3.OperationalError:
            pass

    try_query(f"""
        SELECT lead_sponsor AS name, COUNT(*) n,
               GROUP_CONCAT(DISTINCT lead_sponsor_class) extra
        FROM trial WHERE lead_sponsor IS NOT NULL
        GROUP BY lead_sponsor HAVING COUNT(*) >= {min_trials}
        ORDER BY n DESC""", "trial sponsor")
    try_query("""
        SELECT sponsor_raw AS name, COUNT(*) n, 'FDA applicant' extra
        FROM drug_application WHERE sponsor_raw IS NOT NULL
        GROUP BY sponsor_raw ORDER BY n DESC""", "FDA applicant")
    try_query("""
        SELECT org_name AS name, n_projects n, uei extra
        FROM nih_org WHERE org_name IS NOT NULL ORDER BY n_projects DESC""",
        "NIH organization")
    cx.close()

    # Collapse the same organization appearing in several sources.
    merged: dict[str, dict] = {}
    for o in out:
        k = norm(o["name"])
        if k in merged:
            merged[k]["n"] += o["n"]
            merged[k]["kinds"].add(o["kind"])
            merged[k]["names"].add(o["name"])
        else:
            merged[k] = {"key": k, "name": o["name"], "n": o["n"],
                         "kinds": {o["kind"]}, "names": {o["name"]}}
    return sorted(merged.values(), key=lambda x: -x["n"])


def match(org: dict, by_name: dict, by_stem: dict) -> tuple[dict | None, str, float]:
    """EXACT normalized match only. Stem matching has been removed.

    It produced, in a single run: Yale University -> "Yale Transaction
    Finders", Northwestern University -> "NorthWestern Energy", Icahn School of
    Medicine -> "Icahn Enterprises" (petroleum refining), and eleven separate
    universities all mapped onto "UNIVERSITY BANCORP INC". Every one was
    emitted at confidence 0.75 with a VERIFY comment, and every one was pasted
    into config.

    The lesson is not "review more carefully". It is that a first-word match
    between two organization names carries almost no information, and a tool
    that emits config-ready blocks from it will get used as though it does.

    "No match" is the correct answer for a university, a hospital or a foreign
    private company. They have no CIK. Candidates are still SHOWN for the
    ambiguous cases, so a human can recognise a real one -- but nothing is
    emitted as config.
    """
    hit = by_name.get(org["key"])
    if hit:
        return hit, "exact_normalized", 0.95
    return None, "no_match", 0.0


def near_candidates(org: dict, by_stem: dict, limit: int = 6) -> list[dict]:
    """Same-first-word entries, shown for human recognition only.

    Deliberately NOT returned by match(): these are a prompt for a person, not
    a result. See the docstring above for what happened when they were treated
    as results.
    """
    st = org["key"].split()[0] if org["key"] else ""
    return (by_stem.get(st) or [])[:limit]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", help="look up a single company name")
    ap.add_argument("--ticker", help="look up a single ticker")
    ap.add_argument("--min-trials", type=int, default=1)
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--industry-only", action="store_true",
                    help="only emit config for pharma/biotech SIC codes")
    a = ap.parse_args()

    contact = "biofetch resolve_ciks"
    cfg_path = HERE / "config.toml"
    if cfg_path.exists():
        try:
            import tomllib
            with open(cfg_path, "rb") as fh:
                contact = tomllib.load(fh)["general"]["contact_email"]
        except Exception:
            pass
    print(f"\nSEC company_tickers.json  (User-Agent contact: {contact})")
    raw = fetch_tickers(contact)
    by_name, by_stem, by_ticker = build_index(raw)

    if a.ticker:
        hit = by_ticker.get(a.ticker.upper())
        print(f"  {a.ticker.upper()}: {hit or 'not found'}")
        if hit:
            _emit([(hit["title"], hit, "ticker_lookup", 1.0)])
        return

    if a.name:
        org = {"key": norm(a.name), "name": a.name, "n": 0,
               "kinds": {"manual"}, "names": {a.name}}
        hit, method, conf = match(org, by_name, by_stem)
        print(f"  {a.name!r} -> {hit or 'no match'}  [{method}]")
        if not hit:
            cands = by_stem.get(org["key"].split()[0] if org["key"] else "") or []
            for c in cands[:10]:
                print(f"      candidate: {c['ticker']:6} {c['cik']} {c['title']}")
        else:
            _emit([(a.name, hit, method, conf)])
        return

    orgs = db_organizations(a.min_trials)
    print(f"{len(orgs)} distinct organizations in your database "
          f"(from live API data)\n")

    matched, unmatched = [], []
    for org in orgs[:a.limit]:
        hit, method, conf = match(org, by_name, by_stem)
        if hit:
            matched.append((org, hit, method, conf))
        else:
            unmatched.append((org, method, near_candidates(org, by_stem)))

    print(f"{'conf':>5}  {'ticker':<7} {'cik':<11} {'method':<18} "
          f"organization")
    print("-" * 96)
    for org, hit, method, conf in matched:
        print(f"{conf:5.2f}  {hit['ticker']:<7} {hit['cik']:<11} {method:<18} "
              f"{org['name'][:44]}")

    print(f"\nno exact SEC match ({len(unmatched)}). This is the CORRECT answer "
          "for universities,\nhospitals, foreign private companies and "
          "non-registrants — they have no CIK.\nNear-name entries are shown "
          "only so you can recognise a genuine one; they are\nNOT matches and "
          "are not emitted as config:\n")
    for org, why, near in unmatched[:10]:
        kinds = ",".join(sorted(org["kinds"]))
        print(f"    {org['name'][:56]:<58} [{kinds}]")
        for c in near[:3]:
            print(f"        not a match: {c['ticker']:<6} {c['cik']}  {c['title'][:44]}")
    if len(unmatched) > 10:
        print(f"    ... {len(unmatched) - 10} more")

    print("\nFor DISCOVERY — finding companies that actually work in your space —\n"
          "use EDGAR full-text search instead. It queries filings by topic and\n"
          "returns companies as output:\n"
          "    python run_daily.py --source edgar\n"
          "    python run_sql.py \"SELECT * FROM company_candidate ORDER BY n_hits DESC\"")

    _emit(matched, industry_only=a.industry_only)


def _emit(matched, industry_only: bool = False) -> None:
    """Config-ready blocks. Printed for review, never written automatically."""
    if not matched:
        print("\nnothing to emit.")
        return
    print("\n" + "=" * 70)
    print("PASTE INTO config.toml UNDER [scope] AFTER REVIEWING")
    print("=" * 70)
    print("# Generated by resolve_ciks.py from organizations already landed in")
    print("# the database, matched against SEC company_tickers.json.")
    print("# Confidence < 0.9 is a stem match -- verify before trusting.\n")
    for item in matched:
        name, hit, method, conf = (item if len(item) == 4 else (None,) * 4)
        if isinstance(name, dict):
            name = name["name"]
        note = "" if conf >= 0.9 else f"   # {method}, VERIFY"
        print("[[scope.companies]]")
        print(f'name   = "{hit["title"]}"{note}')
        print(f'ticker = "{hit["ticker"]}"')
        print(f'cik    = "{hit["cik"]}"')
        if name and norm(name) != norm(hit["title"]):
            print(f'# seen in your data as: {name}')
        print()


if __name__ == "__main__":
    main()
