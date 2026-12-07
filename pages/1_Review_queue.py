"""
Review queue — decide whether two organization names are the same company.

THE PAGE THAT JUSTIFIES THE WHOLE APP. 248 pairs currently sit in org_review,
and the alternative to this screen is
`UPDATE org_review SET decision='same' WHERE review_id=12` in a SQL client.

DESIGN DECISIONS

*Tier order, not confidence order.* Tier 2.5 is containment -- one name
contains the other -- and it is both the highest-signal group and the one
needing real judgement, because it is also the parent/subsidiary case.
"Astellas Pharma Inc" and "Astellas Pharma Canada, Inc." are one corporate
group and two legal entities; which answer is right depends on the question
being asked. Those go first while attention is fresh.

*Evidence is always visible.* Every pair shows which rare tokens matched and
why it was queued. The predecessor of this system emitted config-ready blocks
at confidence 0.75 with a VERIFY comment, and eleven universities got pasted in
as "UNIVERSITY BANCORP INC" because the evidence was a number rather than a
reason.

*Deciding does not merge.* The button writes a decision; `--only resolve`
applies it, merging inside the same transaction that writes org_merge_log so a
merge and its audit record cannot come apart. The page says so, because a
reviewer who thinks they merged and did not will lose work.

*A page size, not infinite scroll.* Streamlit re-runs the whole script per
click. Rendering 248 rows to click one button is slow and wasteful.
"""

import streamlit as st

import api
import ui_common as ui

ui.page("Review queue", "⚖️")
ui.sidebar_status()

with ui.guard():
    c1, c2, c3 = st.columns([2, 2, 3])
    tier = c1.selectbox(
        "Tier", [None, 2.5, 3.0, 4.0],
        format_func=lambda t: "All tiers" if t is None else {
            2.5: "2.5 — one name contains the other",
            3.0: "3 — token overlap + same type",
            4.0: "4 — token overlap only"}[t])
    page_size = c2.selectbox("Show", [10, 25, 50], index=1)

    queue = ui.load_review_queue(tier, 500)

    c3.metric("pending", len(queue))
    st.caption(
        "Nothing here is merged automatically, whatever the confidence says. "
        "A decision is recorded now and **applied** by "
        "`python run_daily.py --only resolve`.")

    if not queue:
        st.success("Queue empty. Either everything is decided, or resolve has "
                   "not generated candidates yet.")
        st.stop()

    # Tier distribution, so a reviewer knows what they are in for.
    counts: dict = {}
    for r in queue:
        counts[r["tier"]] = counts.get(r["tier"], 0) + 1
    st.caption(" · ".join(f"tier {k}: {v}" for k, v in sorted(counts.items())))
    st.divider()

    for r in queue[:page_size]:
        left, right, act = st.columns([4, 4, 2])

        left.markdown(f"**{r['name_a']}**")
        right.markdown(f"**{r['name_b']}**")

        # Identifiers are the strongest evidence available and outrank any
        # string similarity -- two orgs with DIFFERENT UEIs are different
        # organizations whatever the names look like. (Those pairs are already
        # excluded upstream, but showing identifiers lets a reviewer confirm
        # the reasoning rather than trust it.)
        for col, oid in ((left, r.get("org_id_a")), (right, r.get("org_id_b"))):
            if not oid:
                continue
            o = ui.load_org(oid)
            if not o:
                continue
            bits = []
            if o.get("identifiers"):
                bits += [f"`{i['scheme']}={i['value']}`" for i in o["identifiers"][:2]]
            if o.get("org_type"):
                bits.append(o["org_type"])
            if o.get("n_sources"):
                bits.append(f"{o['n_sources']} source(s)")
            col.caption(" · ".join(bits) if bits else "no identifiers")

        act.caption(f"tier {r['tier']} · conf {r['confidence']:.2f}")
        b1, b2 = act.columns(2)

        if b1.button("Same", key=f"same{r['review_id']}",
                     width='stretch'):
            api.decide_review(r["review_id"], "same")
            ui.clear_caches()              # paired with every write
            st.rerun()
        if b2.button("Differ", key=f"diff{r['review_id']}",
                     width='stretch'):
            api.decide_review(r["review_id"], "different")
            ui.clear_caches()
            st.rerun()

        st.caption(f"↳ {r['evidence']}")
        st.divider()

    if len(queue) > page_size:
        st.caption(f"{len(queue) - page_size} more. Decide these first, or "
                   f"raise the page size.")
