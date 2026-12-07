"""
Pipeline health — replaces squinting at check_all.py output.

Four questions, in the order they get asked when something looks wrong:
  did the last run succeed, are the cursors advancing, what failed its checks,
  and is anything drifting over time?

The data_issue trend view is the one that cannot be answered from a log file,
which is why those checks write rows instead of printing.
"""

import streamlit as st

import api
import ui_common as ui

ui.page("Pipeline health", "🩺")
ui.sidebar_status()

with ui.guard():
    h = ui.load_health()
    run = h.get("last_run") or {}

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("last run", run.get("run_id", "—"), run.get("status"),
              delta_color="off")
    c2.metric("exit code", run.get("exit_code", "—"))
    c3.metric("new records", run.get("records_new", "—"))
    c4.metric("database", f"{h.get('size_mb','?')} MB")

    if h["problems"]:
        st.warning("**Problems:** " + " · ".join(h["problems"][:8]))
    else:
        st.success("No failing checks on the last run.")

    st.divider()
    t1, t2, t3, t4 = st.tabs(["Cursors", "Failed checks", "Changes",
                              "Text layer"])

    with t1:
        st.caption("A cursor that stops advancing means the delta job is "
                   "stuck, even when the run reports success.")
        for c in h.get("cursors", []):
            a, b, d = st.columns([2, 3, 3])
            a.markdown(f"**{c['source']}**")
            b.caption(f"watermark `{c['watermark_value']}`")
            d.caption(f"{c['last_status']} · {(c['last_run_at'] or '')[:16]}")

    with t2:
        fails = h.get("failed_checks") or []
        if not fails:
            st.success("All checks passed.")
        for f in fails:
            st.error(f"**{f['check_name']}** — {f['detail']}")

    with t3:
        # Registry edits exist ONLY as diffs between stored versions: the
        # registry reports current state and never announces a change.
        changes = ui.load_changes(40)
        if not changes:
            st.caption("No change events yet. These accumulate over days of "
                       "daily runs.")
        for ch in changes:
            st.caption(f"`{ch['nct_id']}` **{ch['field']}** "
                       f"{ch['old_value']} → {ch['new_value']}  "
                       f"· {(ch['observed_at'] or '')[:10]} · {ch.get('lead_sponsor') or ''}")

    with t4:
        rows = ui.load_savings()
        if not rows:
            st.caption("No text units yet. Run `--only normalize`.")
        else:
            total_once = sum(r["tokens_once"] for r in rows)
            total_naive = sum(r["tokens_if_naive"] for r in rows)
            a, b, c = st.columns(3)
            a.metric("tokens, deduplicated", f"{total_once:,}")
            b.metric("tokens, naive", f"{total_naive:,}")
            c.metric("saved", f"{100*(total_naive-total_once)/total_naive:.0f}%")
            st.caption("Deduplication is by content hash over the RAW string: "
                       "normalizing first would gain 0.5% and break the "
                       "character offsets a claim needs.")
            st.dataframe(rows, width='stretch', hide_index=True)

    with st.expander("Row counts by view"):
        st.dataframe(ui.load_counts(), width='stretch',
                     hide_index=True)
