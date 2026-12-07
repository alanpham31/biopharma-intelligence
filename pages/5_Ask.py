"""
Ask — a chatbot over the database, scoped to kidney fibrosis.

WHY TOOL CALLS AND NOT GENERATED SQL

Text-to-SQL is the obvious shortcut and the wrong one here. Three reasons, all
specific to this database:

  * Dates are PADDED. `start_date` is always a full ISO date, and a sibling
    `_precision` column says how much of it the source actually gave. A model
    writing `WHERE primary_completion < start_date` gets plausible nonsense on
    the 56 month-precision rows, and no amount of schema reading warns it.

  * `raw_record` has 2,935 rows and `trial` has 227. Counting the wrong one
    answers "how many trials" with the number of stored VERSIONS.

  * Topic scoring is a two-axis rule with per-source modes. It is a column, not
    a comment, and a model will cheerfully filter on `title LIKE '%kidney%'`
    instead -- which is the EGFR/eGFR collision that already ranks a lung
    cancer story as kidney-relevant.

api.py encodes all of that. Letting the model choose a FUNCTION rather than
write a query means those rules apply whether or not it understands them.

EVERY CALL IS SHOWN. The function and its arguments are rendered above each
answer. An answer you cannot audit is worse than no answer, because it is
believable.

READ-ONLY BY CONSTRUCTION. The whitelist below contains no write function, so
there is no prompt that makes this thing change the database.
"""

import json

import streamlit as st

import api
import nlp
import ui_common as ui

ui.page("Ask", "💬")
ui.sidebar_status()

# ---------------------------------------------------------------------------
# The whitelist IS the security boundary. Nothing here writes, and the model
# cannot reach a function that is not in this dict.
# ---------------------------------------------------------------------------
TOOLS = [
    {"name": "search_trials",
     "description": "Clinical trials with phases, conditions, interventions "
                    "and endpoints already joined. topic='core' means kidney "
                    "AND (fibrosis OR a watchlist molecule).",
     "input_schema": {"type": "object", "properties": {
         "topic": {"type": "string", "enum": ["core", "adjacent", "off_topic"],
                   "description": "omit for all"},
         "status": {"type": "string",
                    "description": "RECRUITING, COMPLETED, TERMINATED, UNKNOWN"},
         "sponsor": {"type": "string", "description": "substring match"},
         "phase": {"type": "string", "description": "PHASE1/2/3"},
         "limit": {"type": "integer", "default": 20}}}},

    {"name": "search_grants",
     "description": "NIH grants, ONE ROW PER PROGRAMME rather than per "
                    "project-year. Use this for funding questions; counting "
                    "project-years inflates totals unevenly.",
     "input_schema": {"type": "object", "properties": {
         "topic": {"type": "string", "enum": ["core", "adjacent"]},
         "org": {"type": "string"},
         "min_years": {"type": "integer",
                       "description": "2+ means competitively renewed"},
         "limit": {"type": "integer", "default": 20}}}},

    {"name": "search_news",
     "description": "News articles. NOTE most score off_topic because feeds "
                    "cannot be queried by topic and everything is landed.",
     "input_schema": {"type": "object", "properties": {
         "topic": {"type": "string"}, "feed": {"type": "string"},
         "since": {"type": "string", "description": "YYYY-MM-DD"},
         "limit": {"type": "integer", "default": 20}}}},

    {"name": "search_drugs",
     "description": "FDA applications with marketing status and ingredients.",
     "input_schema": {"type": "object", "properties": {
         "sponsor": {"type": "string"}, "topic": {"type": "string"},
         "limit": {"type": "integer", "default": 20}}}},

    {"name": "timeline",
     "description": "Every source on one timeline. 'since' filters when "
                    "something HAPPENED; 'surfaced_since' filters when it "
                    "reached us -- different questions, often different "
                    "answers.",
     "input_schema": {"type": "object", "properties": {
         "topic": {"type": "string"}, "source": {"type": "string"},
         "since": {"type": "string"}, "surfaced_since": {"type": "string"},
         "limit": {"type": "integer", "default": 25}}}},

    {"name": "find_organizations",
     "description": "Resolved organizations. cross_source_only=true returns "
                    "those appearing in more than one source -- the joins the "
                    "entity layer created.",
     "input_schema": {"type": "object", "properties": {
         "name": {"type": "string"},
         "cross_source_only": {"type": "boolean"},
         "limit": {"type": "integer", "default": 20}}}},

    {"name": "organization_detail",
     "description": "One organization with identifiers, name variants and "
                    "everything it appears in across sources.",
     "input_schema": {"type": "object",
                      "properties": {"org_id": {"type": "string"}},
                      "required": ["org_id"]}},

    {"name": "trial_detail",
     "description": "One trial with conditions, outcomes, sites, secondary "
                    "IDs and posted results.",
     "input_schema": {"type": "object",
                      "properties": {"nct_id": {"type": "string"}},
                      "required": ["nct_id"]}},

    {"name": "find_investigators",
     "description": "Investigators by NIH profile_id. min_orgs=2 finds those "
                    "holding grants at more than one institution -- the "
                    "spinout signal.",
     "input_schema": {"type": "object", "properties": {
         "min_orgs": {"type": "integer"},
         "limit": {"type": "integer", "default": 20}}}},

    {"name": "recent_changes",
     "description": "Registry edits: enrollment cuts, status flips, "
                    "completion-date slips. These exist only as diffs between "
                    "stored versions.",
     "input_schema": {"type": "object", "properties": {
         "field": {"type": "string"}, "limit": {"type": "integer", "default": 20}}}},

    {"name": "pipeline_health",
     "description": "Last run, cursors, failing checks. Use when asked "
                    "whether the data is current.",
     "input_schema": {"type": "object", "properties": {}}},
]

DISPATCH = {
    "search_trials": lambda **k: api.trials(**k),
    "search_grants": lambda **k: api.grants(**k),
    "search_news": lambda **k: api.news(**k),
    "search_drugs": lambda **k: api.drugs(**k),
    "timeline": lambda **k: api.timeline(**k),
    "find_organizations": lambda **k: api.orgs(**k),
    "organization_detail": lambda **k: api.org(**k),
    "trial_detail": lambda **k: api.trial(**k),
    "find_investigators": lambda **k: api.people(**k),
    "recent_changes": lambda **k: api.changes(**k),
    "pipeline_health": lambda **k: api.health(),
}

SYSTEM = """You answer questions about a kidney-fibrosis competitive
intelligence database by calling the provided tools. You cannot write SQL and
do not need to.

WHAT IS IN HERE: clinical trials (ClinicalTrials.gov), NIH grants (RePORTER),
FDA drug applications (openFDA), SEC filings found by full-text search, and
news from RSS feeds. Plus a resolved organization and person layer.

RULES THAT MATTER:

- Never invent a number. If a tool returns nothing, say it returned nothing.
  "No results" is a real and useful answer.
- Dates have a precision sibling. If a result shows precision 'month' or
  'year', say the date is approximate rather than quoting it as exact.
- Grants are ONE ROW PER PROGRAMME. Do not describe a programme's total as an
  annual figure.
- Most news scores off_topic because RSS feeds cannot be queried by subject.
  That is expected, not a data problem -- say so if it comes up.
- Prefer one good tool call over three speculative ones.
- Be brief. Lead with the answer. Name organizations and NCT ids explicitly.
- If asked something the database cannot answer, say which source would have
  it rather than guessing."""

MAX_ROWS = 25          # per tool result, to keep the context affordable


def run_tool(name: str, args: dict):
    fn = DISPATCH.get(name)
    if not fn:
        return {"error": f"unknown tool {name}"}
    try:
        out = fn(**args)
    except TypeError as e:
        return {"error": f"bad arguments: {e}"}
    except api.ApiError as e:
        return {"error": str(e)}
    if isinstance(out, list):
        return {"n": len(out), "rows": out[:MAX_ROWS],
                "truncated": len(out) > MAX_ROWS}
    return out if out is not None else {"n": 0, "rows": []}


# ---------------------------------------------------------------------------

with ui.guard():
    if not nlp.available():
        st.warning("**ANTHROPIC_API_KEY is not set.** This page needs a model "
                   "to interpret questions and choose a query.")
        st.code("set ANTHROPIC_API_KEY=sk-ant-...\nstreamlit run app.py",
                language="bat")
        st.caption("Everything else in the app works without it — only this "
                   "page and the digest's summary need a model.")
        st.stop()

    st.caption("Ask in plain language. Every query this runs is shown, so you "
               "can check the answer against the data rather than trusting it.")

    EXAMPLES = ["Which sponsors are running recruiting phase 3 kidney fibrosis trials?",
                "Which investigators hold grants at more than one institution?",
                "What changed in the registry recently?",
                "Show me Travere Therapeutics across every source",
                "Is the pipeline data current?"]
    cols = st.columns(len(EXAMPLES))
    picked = None
    for c, ex in zip(cols, EXAMPLES):
        if c.button(ex[:26] + "…", key=ex, help=ex):
            picked = ex

    if "msgs" not in st.session_state:
        st.session_state.msgs = []

    for m in st.session_state.msgs:
        if m["role"] == "user":
            st.chat_message("user").markdown(m["display"])
        else:
            with st.chat_message("assistant"):
                for call in m.get("calls", []):
                    st.caption(f"`{call['name']}({json.dumps(call['args'])})` "
                               f"→ {call['n']} row(s)")
                st.markdown(m["display"])

    q = st.chat_input("Ask about trials, grants, companies, filings…") or picked

    if q:
        st.chat_message("user").markdown(q)
        st.session_state.msgs.append({"role": "user", "display": q})

        convo = [{"role": "user", "content": q}]
        calls: list[dict] = []
        answer = ""

        with st.chat_message("assistant"):
            holder = st.container()
            try:
                # Up to four rounds: enough for "find the org, then its
                # activity", not enough to loop.
                for _ in range(4):
                    resp = nlp.call_with_tools(convo, TOOLS, system=SYSTEM)
                    blocks = resp.get("content", [])
                    convo.append({"role": "assistant", "content": blocks})

                    uses = [b for b in blocks if b.get("type") == "tool_use"]
                    answer = "".join(b.get("text", "") for b in blocks
                                     if b.get("type") == "text").strip()
                    if not uses:
                        break

                    results = []
                    for u in uses:
                        out = run_tool(u["name"], u.get("input") or {})
                        n = out.get("n", 0) if isinstance(out, dict) else 0
                        calls.append({"name": u["name"],
                                      "args": u.get("input") or {}, "n": n})
                        holder.caption(
                            f"`{u['name']}({json.dumps(u.get('input') or {})})`"
                            f" → {n} row(s)")
                        results.append({"type": "tool_result",
                                        "tool_use_id": u["id"],
                                        "content": json.dumps(out, default=str)[:12000]})
                    convo.append({"role": "user", "content": results})
            except nlp.ModelUnavailable as e:
                answer = f"Model unavailable: {e}"

            st.markdown(answer or "_no answer_")

        st.session_state.msgs.append({"role": "assistant", "display": answer,
                                      "calls": calls})

    if st.session_state.msgs and st.button("Clear"):
        st.session_state.msgs = []
        st.rerun()
