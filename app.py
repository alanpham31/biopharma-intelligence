"""
app.py — biofetch. Start here: `streamlit run app.py`

The landing page is TODAY, not a dashboard of totals. The question this system
exists to answer is "what happened in my space", and a row count never answers
it. Totals live on the Pipeline health page, where they belong.

TWO DATE FILTERS, BECAUSE THEY ANSWER DIFFERENT QUESTIONS

  Window    event_date   -- when the thing HAPPENED in the world
  Surfaced  first_seen_at -- when it REACHED US

They diverge more than you would expect. On live data, 80 records surfaced
since 2026-09-20 while only 15 happened since then: the rest are older records
that landed late because their query term came round in the rotation. 26 terms
at 6 per run means a full cycle takes several days, so "new to me" is routinely
not "new in the world".

"Surfaced since yesterday" is the daily-reader question, and selecting it also
reorders the list by first_seen_at -- sorting by event_date while filtering by
arrival would bury today's discoveries under their own older publication
dates.

Defaults to topic='core' because that is the whole point of the two-axis
scoring -- but the filter is visible and switchable, since a silent relevance
filter makes a reader believe the database holds less than it does.
"""

import streamlit as st

import ui_common as ui

ui.page("Today", "🧬")
ui.sidebar_status()

with ui.guard():
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)

    c1, c2, c3, c4 = st.columns([2, 2, 2, 3])
    topic = c1.selectbox("Relevance", ["core", "adjacent", "off_topic", None],
                         format_func=lambda t: t or "everything")
    source = c2.selectbox("Source", [None, "trial", "grant", "drug", "news",
                                      "filing"],
                          format_func=lambda s: s or "all sources")
    days = c3.selectbox("Window", [7, 30, 90, 365, None], index=2,
                        format_func=lambda d: "all time" if d is None
                        else f"last {d} days")
    limit = c4.slider("Rows", 10, 200, 50, step=10)

    # Sits directly under Window, because it is the same shape of control
    # asking a different question: Window is when it happened, Surfaced is
    # when it reached us.
    SURFACED = {
        "any time": None,
        "since yesterday": 1,
        "last 3 days": 3,
        "last 7 days": 7,
        "since the last run": "last_run",
    }
    s1, s2 = st.columns([2, 8])
    surfaced_label = s1.selectbox(
        "Surfaced", list(SURFACED), index=0,
        help="When the record first landed HERE, not when it happened. A "
             "trial updated last week can reach us today, because 26 query "
             "terms rotate across runs.")
    surfaced_choice = SURFACED[surfaced_label]

    surfaced_since = None
    if surfaced_choice == "last_run":
        # Everything the most recent completed run brought in. More precise
        # than "yesterday" when runs are irregular -- and they are, because
        # Task Scheduler skips a morning whenever the laptop is unplugged.
        h = ui.load_health()
        prev = (h.get("last_run") or {}).get("started_at")
        surfaced_since = prev
        if prev:
            s2.caption(f"Records landed by run "
                       f"**{h['last_run']['run_id']}** "
                       f"({prev[:16].replace('T', ' ')} UTC) onwards.")
    elif surfaced_choice:
        surfaced_since = (now - timedelta(days=surfaced_choice)).strftime(
            "%Y-%m-%dT00:00:00Z")

    since = None
    if days:
        since = (now - timedelta(days=days)).strftime("%Y-%m-%d")

    # Sorting by event_date while filtering by arrival would bury today's
    # discoveries under their own older publication dates.
    order_by_surfaced = surfaced_since is not None
    rows = ui.load_timeline(topic, source, since, limit,
                            surfaced_since=surfaced_since,
                            order_by_surfaced=order_by_surfaced)

    if surfaced_since:
        total_window = len(ui.load_timeline(topic, source, since, 999))
        st.caption(f"**{len(rows)}** new to you · {total_window} in the window "
                   f"overall — the difference is records that existed before "
                   f"but only reached us recently.")

    if not rows:
        st.info(
            "Nothing in this window. Two usual reasons, and they look "
            "identical from here:\n\n"
            "- **the window is shorter than the gap since the last fetch** — "
            "check the sidebar cursors against today's date\n"
            "- **the relevance filter is excluding it** — switch to "
            "'everything' to see whether the records exist but scored "
            "differently"
            + ("\n- **nothing has surfaced in that period** — the pipeline "
               "may not have run; check the sidebar" if surfaced_since else ""))
        newest = ui.load_timeline(None, None, None, 1)
        if newest:
            st.caption(f"Most recent record of any kind: "
                       f"**{newest[0]['event_date']}** ({newest[0]['source']})")
        st.stop()

    by_source: dict = {}
    for r in rows:
        by_source[r["source"]] = by_source.get(r["source"], 0) + 1
    cols = st.columns(max(len(by_source), 1))
    for col, (src, n) in zip(cols, sorted(by_source.items())):
        col.metric(f"{ui.SOURCE_ICON.get(src, '')} {src}", n)

    st.divider()

    for r in rows:
        icon = ui.SOURCE_ICON.get(r["source"], "·")
        head, meta = st.columns([8, 2])
        title = ui.truncate(r["title"], 110)
        if r.get("url"):
            head.markdown(f"{icon} [{title}]({r['url']})")
        else:
            head.markdown(f"{icon} {title}")
        head.caption(f"{r['org'] or '—'}  ·  `{r['id']}`"
                     + (f"  ·  {r['status']}" if r.get("status") else ""))
        meta.caption(r["event_date"] or "—")
        if surfaced_since and r.get("first_seen_at"):
            seen = r["first_seen_at"][:10]
            # Show the gap only when there IS one -- a same-day arrival needs
            # no explanation, a three-week-old record arriving today does.
            if seen != (r.get("event_date") or "")[:10]:
                meta.caption(f"↓ landed {seen}")
        if r.get("topic"):
            meta.markdown(ui.topic_badge(r["topic"]))
