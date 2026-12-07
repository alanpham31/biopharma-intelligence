#!/usr/bin/env python3
"""
send_digest.py — build the briefing and email it.

    python send_digest.py --dry-run          print it, send nothing
    python send_digest.py --days 7
    python send_digest.py --send

RUN IT AFTER run_daily.py, not instead of it. This reads the database; it does
not fetch.

WHAT IT SENDS

  1. A summary (NLP layer 2, or a labelled count if no model is configured)
  2. Metadata: trials, grants, FDA, filings -- what CHANGED, not what exists
  3. News, sorted by kidney relevance (NLP layer 1 score, descending)

The news section is sorted rather than filtered, deliberately. A hard cutoff
would hide the borderline items, and borderline is where the interesting ones
live -- "Novo's CKD programme advances" has no fibrosis word in it and would
fail any keyword threshold. Sorting puts the judgement in front of a reader
instead of making it for them.

CREDENTIALS COME FROM THE ENVIRONMENT, NEVER CONFIG

config.toml is read by several tools, printed into logs and kept in version
control. An SMTP password there would leak by accident, not by attack.

    set BIOFETCH_SMTP_PASSWORD=...
    set ANTHROPIC_API_KEY=...            (optional; without it, no NLP)

For Gmail this must be an App Password, not the account password.

EXIT CODES match the rest of the pipeline: 0 sent, 1 built but not sent,
2 failed.
"""

from __future__ import annotations

import argparse
import html
import logging
import os
import smtplib
import ssl
import sys
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib                       # type: ignore[no-redef]

from context import RunContext                     # noqa: E402
import api                                         # noqa: E402
import nlp                                         # noqa: E402

log = logging.getLogger("biofetch")

SOURCE_LABEL = {"trial": "Trials", "grant": "Grants", "drug": "FDA",
                "filing": "SEC filings", "news": "News"}


def build_context(cfg: dict) -> RunContext:
    now = datetime.now(timezone.utc)
    return RunContext(run_id=0, started_at=now,
                      deadline=now + timedelta(hours=1), config=cfg,
                      db_path=HERE / "data" / "bio.db",
                      raw_dir=HERE / "data" / "raw",
                      cache_dir=HERE / "data" / "cache",
                      use_cache=False, dry_run=False)


# ---------------------------------------------------------------------------
# gather
# ---------------------------------------------------------------------------

def gather(ctx: RunContext, days: int, model: str,
           use_nlp: bool = True) -> dict:
    since = (datetime.now(timezone.utc)
             - timedelta(days=days)).strftime("%Y-%m-%dT00:00:00Z")

    # Surfaced, not happened. "What is new to me" is the daily question, and
    # with query terms rotating across runs a record can be weeks old in the
    # world and brand new here.
    fresh = api.timeline(topic=None, surfaced_since=since,
                         order_by_surfaced=True, limit=400)

    records = [r for r in fresh if r["source"] != "news"]
    news = [r for r in fresh if r["source"] == "news"]

    # Layer 1 on the news, because that is where keyword scoring fails most:
    # 411 of 420 items scored off_topic, and it cannot distinguish a CKD
    # programme from a Danish bank.
    if news and use_nlp:
        news = nlp.triage(ctx, news, model=model)
    else:
        news = [nlp._fallback_score(ctx, n) for n in news]
    news.sort(key=lambda n: (-n.get("nlp_score", 0), n.get("event_date") or ""))

    core = [r for r in records if r.get("topic") == "core"]

    # Layer 2 over what actually qualified: core records plus news the first
    # layer rated highly. Summarising everything would summarise mostly noise.
    worth = core + [n for n in news if n.get("nlp_score", 0) >= 0.5]
    summary = (nlp.summarize(ctx, worth, model=model) if use_nlp
               else nlp._fallback_summary(worth))

    changes = api.changes(since=None, limit=12)
    return {"since": since, "days": days, "summary": summary,
            "core": core, "records": records, "news": news,
            "changes": changes,
            "counts": {k: sum(1 for r in records if r["source"] == k)
                       for k in ("trial", "grant", "drug", "filing")}}


# ---------------------------------------------------------------------------
# render
# ---------------------------------------------------------------------------

def render_text(d: dict) -> str:
    L: list[str] = []
    s = d["summary"]
    L.append(s.get("headline", "biofetch digest"))
    L.append("=" * min(len(s.get("headline", "")), 70))
    L.append("")
    L.append(s.get("summary", ""))
    if s.get("by") == "keyword-fallback":
        L.append("")
        L.append("[No language model configured -- the summary above is a "
                 "count, and news ranking is keyword-based.]")
    L.append("")
    L.append(f"Window: last {d['days']} day(s), by when records reached us.")
    L.append("")

    c = d["counts"]
    L.append(f"NEW RECORDS   trials {c['trial']} · grants {c['grant']} · "
             f"FDA {c['drug']} · filings {c['filing']}")
    L.append(f"              {len(d['core'])} scored core")
    L.append("")

    for src in ("trial", "grant", "drug", "filing"):
        rows = [r for r in d["core"] if r["source"] == src]
        if not rows:
            continue
        L.append(f"-- {SOURCE_LABEL[src].upper()} ({len(rows)}) " + "-" * 40)
        for r in rows[:10]:
            L.append(f"  {r['event_date'] or '—'}  {(r['title'] or '')[:88]}")
            L.append(f"      {r['org'] or '—'}  [{r['id']}]"
                     + (f"  {r['status']}" if r.get("status") else ""))
        if len(rows) > 10:
            L.append(f"  ... {len(rows)-10} more")
        L.append("")

    if d["changes"]:
        L.append("-- REGISTRY EDITS " + "-" * 44)
        L.append("   (these exist only as diffs between stored versions --")
        L.append("    the registry reports current state and announces nothing)")
        for ch in d["changes"][:8]:
            L.append(f"  {ch['nct_id']}  {ch['field']}: "
                     f"{ch['old_value']} -> {ch['new_value']}")
        L.append("")

    L.append("-- NEWS, BY KIDNEY RELEVANCE " + "-" * 33)
    if not d["news"]:
        L.append("  (none in this window)")
    for n in d["news"][:25]:
        L.append(f"  [{n.get('nlp_score', 0):.2f}] {(n['title'] or '')[:84]}")
        L.append(f"         {n.get('nlp_reason','')}  · {n['org'] or '—'}"
                 f" · {n['event_date'] or '—'}")
        if n.get("url"):
            L.append(f"         {n['url']}")
    L.append("")
    L.append(f"Sorted, not filtered: a cutoff would hide the borderline items, "
             f"and borderline is where the interesting ones are.")
    L.append(f"Scored by: {d['news'][0].get('nlp_by') if d['news'] else '—'}")
    return "\n".join(L)


def render_html(d: dict) -> str:
    e = html.escape
    s = d["summary"]
    c = d["counts"]

    def rows_for(src):
        rows = [r for r in d["core"] if r["source"] == src]
        if not rows:
            return ""
        out = [f'<h3 style="margin:18px 0 6px;font-size:14px;'
               f'text-transform:uppercase;letter-spacing:.4px;color:#555">'
               f'{SOURCE_LABEL[src]} ({len(rows)})</h3>']
        for r in rows[:10]:
            link = (f'<a href="{e(r["url"])}" style="color:#1a4f8b;'
                    f'text-decoration:none">{e(r["title"] or "")[:110]}</a>'
                    if r.get("url") else e(r["title"] or "")[:110])
            out.append(
                f'<div style="margin:0 0 10px;padding-left:10px;'
                f'border-left:2px solid #e3e3e3">{link}<br>'
                f'<span style="color:#666;font-size:12px">'
                f'{e(str(r["org"] or "—"))} · <code>{e(str(r["id"]))}</code>'
                + (f' · {e(str(r["status"]))}' if r.get("status") else "")
                + f' · {e(str(r["event_date"] or "—"))}</span></div>')
        if len(rows) > 10:
            out.append(f'<div style="color:#888;font-size:12px">'
                       f'… {len(rows)-10} more</div>')
        return "".join(out)

    news_rows = []
    for n in d["news"][:25]:
        sc = n.get("nlp_score", 0)
        # Colour carries the score so a reader can scan rather than read.
        col = "#1a7f37" if sc >= 0.7 else "#9a6700" if sc >= 0.4 else "#999"
        link = (f'<a href="{e(n["url"])}" style="color:#1a4f8b;'
                f'text-decoration:none">{e(n["title"] or "")[:110]}</a>'
                if n.get("url") else e(n["title"] or "")[:110])
        news_rows.append(
            f'<tr><td style="padding:6px 10px 6px 0;vertical-align:top;'
            f'white-space:nowrap"><b style="color:{col}">{sc:.2f}</b></td>'
            f'<td style="padding:6px 0">{link}<br>'
            f'<span style="color:#666;font-size:12px">'
            f'{e(str(n.get("nlp_reason","")))} · {e(str(n["org"] or "—"))} · '
            f'{e(str(n["event_date"] or "—"))}</span></td></tr>')

    fallback_note = ""
    if s.get("by") == "keyword-fallback":
        fallback_note = ('<div style="background:#fff8e1;border:1px solid '
                         '#ffe08a;padding:8px 10px;margin:10px 0;font-size:12px;'
                         'color:#6b5200">No language model configured — the '
                         'summary is a count and news ranking is keyword-based.'
                         '</div>')

    changes = ""
    if d["changes"]:
        items = "".join(
            f'<li><code>{e(str(ch["nct_id"]))}</code> <b>{e(str(ch["field"]))}</b>: '
            f'{e(str(ch["old_value"]))} → {e(str(ch["new_value"]))}</li>'
            for ch in d["changes"][:8])
        changes = (f'<h3 style="margin:18px 0 6px;font-size:14px;'
                   f'text-transform:uppercase;letter-spacing:.4px;color:#555">'
                   f'Registry edits</h3>'
                   f'<div style="color:#888;font-size:12px;margin-bottom:6px">'
                   f'These exist only as diffs between stored versions — the '
                   f'registry reports current state and announces nothing.</div>'
                   f'<ul style="margin:0;padding-left:18px;font-size:13px">'
                   f'{items}</ul>')

    return f"""<!doctype html><html><body style="margin:0;padding:0;
background:#f6f7f8;font-family:-apple-system,Segoe UI,Roboto,Helvetica,sans-serif">
<div style="max-width:720px;margin:0 auto;background:#fff;padding:26px 30px">
  <div style="font-size:12px;color:#999;letter-spacing:1px;
       text-transform:uppercase">biofetch · kidney fibrosis</div>
  <h1 style="margin:6px 0 2px;font-size:21px;line-height:1.3;color:#111">
       {e(s.get('headline','Digest'))}</h1>
  <div style="color:#888;font-size:12px;margin-bottom:14px">
       Last {d['days']} day(s), by when records reached us ·
       {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')} UTC</div>
  {fallback_note}
  <p style="font-size:15px;line-height:1.55;color:#222">
       {e(s.get('summary',''))}</p>

  <table style="width:100%;margin:18px 0;border-top:1px solid #eee;
         border-bottom:1px solid #eee"><tr>
    <td style="padding:12px 0;text-align:center">
      <div style="font-size:22px;font-weight:600">{c['trial']}</div>
      <div style="font-size:11px;color:#888;text-transform:uppercase">trials</div></td>
    <td style="padding:12px 0;text-align:center">
      <div style="font-size:22px;font-weight:600">{c['grant']}</div>
      <div style="font-size:11px;color:#888;text-transform:uppercase">grants</div></td>
    <td style="padding:12px 0;text-align:center">
      <div style="font-size:22px;font-weight:600">{c['drug']}</div>
      <div style="font-size:11px;color:#888;text-transform:uppercase">fda</div></td>
    <td style="padding:12px 0;text-align:center">
      <div style="font-size:22px;font-weight:600">{c['filing']}</div>
      <div style="font-size:11px;color:#888;text-transform:uppercase">filings</div></td>
    <td style="padding:12px 0;text-align:center;background:#f0f7f0">
      <div style="font-size:22px;font-weight:600;color:#1a7f37">{len(d['core'])}</div>
      <div style="font-size:11px;color:#888;text-transform:uppercase">core</div></td>
  </tr></table>

  {rows_for('trial')}{rows_for('grant')}{rows_for('drug')}{rows_for('filing')}
  {changes}

  <h3 style="margin:22px 0 4px;font-size:14px;text-transform:uppercase;
       letter-spacing:.4px;color:#555">News, by kidney relevance</h3>
  <div style="color:#888;font-size:12px;margin-bottom:8px">
       Sorted, not filtered — a cutoff would hide the borderline items, and
       borderline is where the interesting ones are.</div>
  <table style="width:100%;border-collapse:collapse;font-size:13px">
       {''.join(news_rows) or '<tr><td style="color:#888">None in this window.</td></tr>'}
  </table>

  <div style="margin-top:24px;padding-top:12px;border-top:1px solid #eee;
       color:#aaa;font-size:11px">
       Scored by {e(str(d['news'][0].get('nlp_by') if d['news'] else '—'))} ·
       biofetch</div>
</div></body></html>"""


# ---------------------------------------------------------------------------
# send
# ---------------------------------------------------------------------------

def send(cfg: dict, subject: str, text: str, html_body: str) -> None:
    ec = cfg.get("email", {})
    host = ec.get("smtp_host")
    to = ec.get("to") or []
    if isinstance(to, str):
        to = [to]
    if not host or not to:
        raise RuntimeError(
            "email not configured. Add [email] smtp_host, from_addr and to "
            "to config.toml.")

    password = os.environ.get(ec.get("password_env", "BIOFETCH_SMTP_PASSWORD"))
    if not password:
        raise RuntimeError(
            f"{ec.get('password_env', 'BIOFETCH_SMTP_PASSWORD')} is not set. "
            "The password is read from the environment, never from "
            "config.toml -- config is logged, shared and version-controlled.")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = ec.get("from_addr") or ec.get("username")
    msg["To"] = ", ".join(to)
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")

    port = int(ec.get("smtp_port", 587))
    ctx_ssl = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx_ssl, timeout=30) as s:
            s.login(ec.get("username") or msg["From"], password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.starttls(context=ctx_ssl)
            s.login(ec.get("username") or msg["From"], password)
            s.send_message(msg)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=1)
    ap.add_argument("--send", action="store_true", help="actually send")
    ap.add_argument("--dry-run", action="store_true", help="print the text")
    ap.add_argument("--html-out", help="write the HTML to a file to preview")
    ap.add_argument("--no-nlp", action="store_true",
                    help="force keyword scoring even if a key is set")
    ap.add_argument("--model", default=nlp.DEFAULT_MODEL)
    a = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    with open(HERE / "config.toml", "rb") as fh:
        cfg = tomllib.load(fh)
    ctx = build_context(cfg)

    if not nlp.available() and not a.no_nlp:
        log.warning("ANTHROPIC_API_KEY not set -- summary and ranking will be "
                    "keyword-based, and the email says so.")

    try:
        d = gather(ctx, a.days, a.model, use_nlp=not a.no_nlp)
    except api.ApiError as e:
        print(f"could not build the digest: {e}", file=sys.stderr)
        return 2

    text = render_text(d)
    html_body = render_html(d)
    subject = (cfg.get("email", {}).get("subject_prefix", "[biofetch] ")
               + d["summary"].get("headline", "digest"))

    if a.html_out:
        Path(a.html_out).write_text(html_body, encoding="utf-8")
        print(f"wrote {a.html_out}")

    if a.dry_run or not a.send:
        print("\n" + "=" * 72)
        print(f"SUBJECT: {subject}")
        print("=" * 72)
        print(text)
        print("=" * 72)
        print("\nDRY RUN — nothing sent. Use --send to deliver.")
        return 1

    try:
        send(cfg, subject, text, html_body)
    except Exception as e:                                   # noqa: BLE001
        print(f"send failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 2

    nlp.store_summary(ctx, d["summary"],
                      f"digest:{datetime.now(timezone.utc):%Y-%m-%d}")
    log.info("sent to %s", cfg["email"]["to"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
