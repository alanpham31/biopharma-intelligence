"""
nlp.py — two language-model layers, at the two points where they are worth it.

WHY TWO, AND WHY HERE

A model is expensive per token and cheap per decision, so it belongs where a
decision is hard and the text is short. That is true at exactly two points in
this pipeline, and false everywhere between them.

  LAYER 1 — TRIAGE, at ingest
      Input: a title plus metadata. ~70 characters.
      Question: is this about kidney fibrosis, and how confidently?
      Why a model: the two-axis keyword rule scores 411 of 420 news items
      off-topic, and it is right about most of them -- but it cannot tell
      "Novo's CKD programme advances" (relevant, no fibrosis word) from
      "Danish bank reports Q3" (not relevant, no fibrosis word). Both score
      off_topic for the same reason. A title is short enough to classify for a
      fraction of a cent.

  LAYER 2 — SUMMARY, before delivery
      Input: the handful of items that survived triage.
      Question: what does a reader need to know in three sentences?
      Why a model: ranking is deterministic, prose is not.

Between those two points there is nothing a model should touch. Extraction of
NCT ids, tickers, patent numbers and money figures is already regex and already
exact; replacing that with inference would make it slower, dearer and less
reliable.

IT MUST WORK WITH NO MODEL CONFIGURED

Every function here falls back to a deterministic path when no API key is set.
The pipeline runs unattended at 6am and must not acquire a new way to fail --
so a missing key produces a keyword-scored digest, not a crash. The fallback is
labelled in the output, because a reader should know whether a ranking was
reasoned or counted.

EVERY CALL IS GUARDED AND RECORDED

Text goes through textunits.guard() first, which fails closed on anything not
classified public_external. Results are written as claims with the model
version in `extracted_by`, and the unit is marked processed so the same text is
never paid for twice.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone

import textunits
from context import RunContext

log = logging.getLogger("biofetch")

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
DEFAULT_MODEL = "claude-sonnet-4-6"

# Predicates written to the claim table. Namespaced so a later layer cannot
# collide with these, and so "what did triage decide" is one WHERE clause.
P_RELEVANCE = "triage.relevance"
P_REASON = "triage.reason"
P_SUMMARY = "digest.summary"
P_HEADLINE = "digest.headline"


class ModelUnavailable(RuntimeError):
    """No API key, or the endpoint refused. Callers fall back rather than fail."""


# ---------------------------------------------------------------------------
# transport — stdlib only, like the rest of the pipeline
# ---------------------------------------------------------------------------

def available() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def _call(prompt: str, model: str = DEFAULT_MODEL, max_tokens: int = 1024,
          system: str | None = None, timeout: int = 60) -> str:
    """One request. Raises ModelUnavailable rather than returning junk.

    The key comes from the environment, never from config.toml -- config is
    read by several tools, printed in logs, and lives in version control.
    """
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise ModelUnavailable(
            "ANTHROPIC_API_KEY is not set. Falling back to keyword scoring.")

    body = {"model": model, "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}]}
    if system:
        body["system"] = system

    req = urllib.request.Request(
        API_URL, data=json.dumps(body).encode("utf-8"),
        headers={"content-type": "application/json",
                 "x-api-key": key,
                 "anthropic-version": API_VERSION})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            doc = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise ModelUnavailable(
            f"HTTP {e.code}: {e.read()[:200].decode('utf-8', 'replace')}") from e
    except Exception as e:                                  # noqa: BLE001
        raise ModelUnavailable(f"{type(e).__name__}: {e}") from e

    parts = [b.get("text", "") for b in doc.get("content", [])
             if b.get("type") == "text"]
    return "".join(parts).strip()


def call_with_tools(messages: list[dict], tools: list[dict],
                    model: str = DEFAULT_MODEL, system: str | None = None,
                    max_tokens: int = 1500, timeout: int = 90) -> dict:
    """One turn of a tool-using conversation. Returns the raw response.

    Tool use rather than generated SQL, deliberately. This database has ~45
    tables, dates that are PADDED with a sibling precision column, and topic
    semantics that are invisible to anything reading the schema. A model
    writing SQL against that produces answers that are confidently wrong --
    comparing a padded '2027-01-01' as though the source said January, or
    counting raw_record rows as though they were trials.

    api.py already encodes those rules. Letting the model choose a function
    means the hard-won semantics apply whether or not it understands them.
    """
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise ModelUnavailable("ANTHROPIC_API_KEY is not set.")
    body = {"model": model, "max_tokens": max_tokens,
            "messages": messages, "tools": tools}
    if system:
        body["system"] = system
    req = urllib.request.Request(
        API_URL, data=json.dumps(body).encode("utf-8"),
        headers={"content-type": "application/json", "x-api-key": key,
                 "anthropic-version": API_VERSION})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise ModelUnavailable(
            f"HTTP {e.code}: {e.read()[:300].decode('utf-8','replace')}") from e
    except Exception as e:                                  # noqa: BLE001
        raise ModelUnavailable(f"{type(e).__name__}: {e}") from e


def _json_from(text: str):
    """Models wrap JSON in prose and fences however firmly you ask them not to."""
    t = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        m = re.search(r"[\[{].*[\]}]", t, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
    return None


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# LAYER 1 — triage
# ---------------------------------------------------------------------------

TRIAGE_SYSTEM = (
    "You triage biomedical items for a kidney-fibrosis competitive "
    "intelligence pipeline. You see only a title and small metadata, which is "
    "deliberate: the job is a fast relevance call, not an analysis.\n\n"
    "Relevant means: kidney or renal disease, fibrosis or scarring of any "
    "organ where a kidney link is plausible, CKD progression, glomerular or "
    "tubulointerstitial disease, nephrology drug development, or a named "
    "kidney-relevant molecule.\n\n"
    "NOT relevant: other therapeutic areas, general corporate news, "
    "non-biomedical items, and devices with no renal indication.\n\n"
    "Return ONLY a JSON array, one object per item, same order as given:\n"
    '[{"i": 0, "score": 0.0-1.0, "reason": "<=12 words"}]\n'
    "Score 0.8+ only when the kidney relevance is explicit. Score 0.4-0.7 when "
    "plausible but unstated. Score below 0.2 when clearly unrelated."
)


def triage(ctx: RunContext, items: list[dict], model: str = DEFAULT_MODEL,
           batch_size: int = 25) -> list[dict]:
    """Score items for kidney relevance from title and metadata alone.

    `items` need `id`, `title`, and optionally `source`, `org`, `event_date`.
    Returns the same list with `nlp_score`, `nlp_reason` and `nlp_by` added.

    Batched because one request per title would be slow and dear, and because
    a model given twenty-five titles at once produces more consistent
    thresholds than twenty-five separate calls do.
    """
    if not items:
        return items

    if not available():
        log.info("nlp: no API key; triage falling back to keyword scoring")
        return [_fallback_score(ctx, i) for i in items]

    out: list[dict] = []
    for start in range(0, len(items), batch_size):
        batch = items[start:start + batch_size]
        listing = "\n".join(
            f'{n}. [{i.get("source","?")}] {i.get("title","")!r}'
            f' — {i.get("org") or "unknown org"}'
            for n, i in enumerate(batch))
        try:
            raw = _call(f"Triage these {len(batch)} items:\n\n{listing}",
                        model=model, system=TRIAGE_SYSTEM,
                        max_tokens=100 * len(batch) + 200)
            scored = _json_from(raw)
            if not isinstance(scored, list):
                raise ModelUnavailable("response was not a JSON array")
            by_i = {int(s.get("i", -1)): s for s in scored if isinstance(s, dict)}
            for n, item in enumerate(batch):
                s = by_i.get(n)
                if s:
                    item["nlp_score"] = max(0.0, min(1.0, float(s.get("score", 0))))
                    item["nlp_reason"] = str(s.get("reason", ""))[:120]
                    item["nlp_by"] = model
                else:
                    item = _fallback_score(ctx, item)
                out.append(item)
        except ModelUnavailable as e:
            # One bad batch must not lose the rest. Fall back for this batch
            # only, and say so -- a silently keyword-scored batch mixed into
            # model-scored ones would be invisible in the output.
            log.warning("nlp: triage batch %d fell back (%s)", start, e)
            out += [_fallback_score(ctx, i) for i in batch]
    return out


def _fallback_score(ctx: RunContext, item: dict) -> dict:
    """Deterministic keyword scoring, used when no model is available.

    Deliberately simple and deliberately labelled. It cannot tell "Novo's CKD
    programme advances" from "Danish bank reports Q3" any better than the
    two-axis rule can -- that is the gap the model fills, and pretending
    otherwise would be worse than the gap itself.
    """
    scope = ctx.scope
    text = f"{item.get('title','')} {item.get('org','')}".lower()
    k = [t for t in (scope.get("kidney_terms") or []) if t.lower() in text]
    f = [t for t in (scope.get("fibrosis_terms") or []) if t.lower() in text]
    m = [t for t in (scope.get("molecules") or []) if t.lower() in text]
    if k and (f or m):
        score, why = 0.85, "kidney + " + ("fibrosis" if f else "molecule")
    elif k:
        score, why = 0.5, "kidney term only"
    elif f or m:
        score, why = 0.3, "fibrosis or molecule, no kidney term"
    else:
        score, why = 0.05, "no scope term"
    item["nlp_score"] = score
    item["nlp_reason"] = why
    item["nlp_by"] = "keyword-fallback"
    return item


def triage_pending(ctx: RunContext, model: str = DEFAULT_MODEL,
                   limit: int = 100, kind: str | None = None) -> dict:
    """Triage unprocessed TITLES and record the result as claims.

    Titles specifically: they are the shortest text that carries the decision,
    and `field='title'` units are already deduplicated, so a headline shared by
    two feeds is scored once.
    """
    units = textunits.pending(ctx, f"{model}/triage", kind=kind, field="title",
                              topic=None, limit=limit)
    if not units:
        return {"scored": 0, "note": "nothing pending"}

    textunits.guard(units)          # fails closed on non-public text

    items = [{"id": u["text_sha256"], "title": u["text"],
              "source": u.get("kind"), "subjects": u.get("subjects")}
             for u in units]
    scored = triage(ctx, items, model=model)

    n_claims = 0
    with ctx.connect() as cx:
        for it in scored:
            subj = (it.get("subjects") or "").split(",")[0]
            if not subj:
                continue
            for pred, val, typ in ((P_RELEVANCE, f"{it['nlp_score']:.2f}", "number"),
                                   (P_REASON, it["nlp_reason"], "text")):
                cx.execute(
                    "INSERT INTO claim(subject_uri, predicate, object_value, "
                    "object_type, source_text, confidence, extracted_by, "
                    "extracted_at) VALUES (?,?,?,?,?,?,?,?)",
                    (subj, pred, val, typ, it["title"][:400],
                     it["nlp_score"], it["nlp_by"], _utcnow()))
                n_claims += 1
        cx.commit()

    for it in scored:
        textunits.mark_processed(ctx, it["id"], f"{model}/triage",
                                 status="ok", n_claims=2)

    by_model = {}
    for it in scored:
        by_model[it["nlp_by"]] = by_model.get(it["nlp_by"], 0) + 1
    log.info("nlp: triaged %d title(s) -> %d claims %s",
             len(scored), n_claims, by_model)
    return {"scored": len(scored), "claims": n_claims, "by": by_model}


# ---------------------------------------------------------------------------
# LAYER 2 — summary
# ---------------------------------------------------------------------------

SUMMARY_SYSTEM = (
    "You write a short morning briefing for a nephrology competitive "
    "intelligence team working on renal fibrosis.\n\n"
    "Rules:\n"
    "- Lead with what CHANGED, not what exists.\n"
    "- Name organizations and assets explicitly.\n"
    "- Say plainly when something is early, preclinical or unconfirmed.\n"
    "- No hype, no adjectives that carry no information, no 'exciting'.\n"
    "- If nothing material happened, say so in one sentence rather than "
    "inflating routine registry updates into news.\n\n"
    'Return ONLY JSON: {"headline": "<=90 chars", "summary": "2-4 sentences", '
    '"themes": ["..."]}'
)


def summarize(ctx: RunContext, items: list[dict],
              model: str = DEFAULT_MODEL) -> dict:
    """Three sentences over the items that survived triage.

    Ranking is deterministic and stays that way; only the prose is generated.
    """
    if not items:
        return {"headline": "Nothing new",
                "summary": "No qualifying activity in this period.",
                "themes": [], "by": "none"}

    if not available():
        return _fallback_summary(items)

    listing = "\n".join(
        f"- [{i.get('source','?')}] {i.get('title','')} "
        f"({i.get('org') or 'unknown'}, {i.get('event_date') or 'undated'})"
        for i in items[:40])
    try:
        raw = _call(f"{len(items)} items from the last period:\n\n{listing}",
                    model=model, system=SUMMARY_SYSTEM, max_tokens=700)
        doc = _json_from(raw)
        if isinstance(doc, dict) and doc.get("summary"):
            doc["by"] = model
            return doc
        raise ModelUnavailable("response was not the expected JSON object")
    except ModelUnavailable as e:
        log.warning("nlp: summary fell back (%s)", e)
        return _fallback_summary(items)


def _fallback_summary(items: list[dict]) -> dict:
    """Counts, not prose. Honest about being counts."""
    by_source: dict = {}
    for i in items:
        by_source[i.get("source", "?")] = by_source.get(i.get("source", "?"), 0) + 1
    orgs = [i.get("org") for i in items if i.get("org")]
    top = sorted({o: orgs.count(o) for o in orgs}.items(),
                 key=lambda x: -x[1])[:3]
    parts = ", ".join(f"{n} {s}" for s, n in sorted(by_source.items()))
    return {
        "headline": f"{len(items)} items: {parts}",
        "summary": (f"{len(items)} items qualified. By source: {parts}."
                    + (f" Most active: {', '.join(o for o, _ in top)}." if top else "")
                    + " Generated without a language model, so this is a count "
                      "rather than an assessment."),
        "themes": [o for o, _ in top],
        "by": "keyword-fallback"}


def store_summary(ctx: RunContext, summary: dict, scope_uri: str) -> None:
    """Keep the digest text, so what was sent is auditable later."""
    with ctx.connect() as cx:
        for pred, val in ((P_HEADLINE, summary.get("headline")),
                          (P_SUMMARY, summary.get("summary"))):
            if val:
                cx.execute(
                    "INSERT INTO claim(subject_uri, predicate, object_value, "
                    "object_type, extracted_by, extracted_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (scope_uri, pred, val, "text",
                     summary.get("by", "unknown"), _utcnow()))
        cx.commit()
