"""
Organizations — what entity resolution actually bought you.

Before this layer, "show me everything Travere Therapeutics is doing" was
impossible: the name appears differently in every source and nothing joined
them. 2,259 organizations now resolve, 32 of them across more than one source.

MOST VALUABLE DEFAULT: cross-source only. An organization seen in ONE source
is just a row you already had. One seen in two or more is a join that did not
exist, and that is the thing worth looking at.

Match method and confidence are shown per mention, because they are not
equivalent. An identifier match (UEI, CIK) is a fact; a legal-suffix match is
a safe inference; anything weaker was queued for a human and never applied
automatically.
"""

import streamlit as st

import ui_common as ui

ui.page("Organizations", "🏢")
ui.sidebar_status()

with ui.guard():
    c1, c2, c3 = st.columns([3, 2, 3])
    name = c1.text_input("Search name", placeholder="Travere, Otsuka, Duke…")
    cross = c2.toggle("Cross-source only", value=True,
                      help="Seen in more than one source — the joins the "
                           "entity layer created")
    rows = ui.load_orgs(cross, name or None, 200)
    c3.metric("organizations", len(rows))

    if not rows:
        st.info("None match. Run `python run_daily.py --only resolve` if the "
                "entity layer has not been built.")
        st.stop()

    labels = {f"{r['canonical_name']}  ({r['n_sources']} src)": r["org_id"]
              for r in rows}
    pick = st.selectbox("Organization", list(labels))
    org = ui.load_org(labels[pick])
    if not org:
        st.stop()

    st.divider()
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("sources", org["n_sources"])
    m2.metric("mentions", org["n_mentions"])
    m3.metric("type", org.get("org_type") or "—")
    m4.metric("sites", org.get("n_sites") or 0)

    if org.get("identifiers"):
        st.caption("**identifiers** — the only exact cross-source join keys")
        st.caption(" · ".join(f"`{i['scheme']}={i['value']}`"
                              for i in org["identifiers"]))

    tab1, tab2, tab3 = st.tabs(["Activity", "Name variants", "Mentions"])

    with tab1:
        acts = org.get("activity") or []
        if not acts:
            st.caption("No dated activity linked yet.")
        for a in acts[:60]:
            c1, c2 = st.columns([8, 2])
            c1.markdown(f"{ui.SOURCE_ICON.get(a['source'],'·')} "
                        f"{ui.truncate(a['title'], 95)}")
            c1.caption(f"`{a['id']}`")
            c2.caption(a["event_date"] or "—")

    with tab2:
        # The spellings that were collapsed. This is the evidence that a merge
        # was right, and the fastest way to spot one that was not.
        for v in sorted(set((org.get("spellings") or "").split(","))):
            if v.strip():
                st.caption(f"· {v.strip()}")

    with tab3:
        for m in org.get("mentions", [])[:80]:
            conf = m.get("confidence")
            st.caption(f"**{m['source']}** / {m['source_table']} · "
                       f"{m.get('role') or '—'} · `{m['match_method']}` "
                       f"{conf if conf is None else f'({conf:.2f})'} — "
                       f"{ui.truncate(m['raw_name'], 50)}")
