"""
Candidates — companies EDGAR full-text search found filing about your terms.

THE DIRECTION THAT MATTERS: topic in, companies out. The predecessor took CIKs
from organization names in other tables and stem-matched them, which produced a
Montana electric utility and three banks. Here the evidence is the filing
itself, and the SIC code separates an actual drug company from a device filer
that happened to use the word.

Promotion is MANUAL and prints a config block rather than writing one. Writing
to config.toml from a web page would be the same automation that caused the
original problem -- a human reads the evidence and pastes.
"""

import streamlit as st

import ui_common as ui

ui.page("Discovery candidates", "🔎")
ui.sidebar_status()

with ui.guard():
    c1, c2, c3 = st.columns([2, 2, 4])
    pharma = c1.toggle("Pharma SIC only", value=True,
                       help="2834 pharmaceutical preparations, 2836 biological "
                            "products, 8731 commercial research")
    min_hits = c2.number_input("Min hits", 1, 50, 1)

    rows = ui.load_candidates(pharma, int(min_hits), 200)
    c3.metric("candidates", len(rows))
    st.caption("Found by searching filing CONTENTS for your terms. Review, "
               "then paste the approved blocks into `config.toml`.")

    if not rows:
        st.info("None yet. Run `python run_daily.py --source edgar`.")
        st.stop()

    chosen = []
    for r in rows:
        c1, c2, c3, c4 = st.columns([4, 2, 2, 1])
        c1.markdown(f"**{r['company_name']}**")
        c1.caption(f"{r.get('industry') or '—'} · {r.get('location') or '—'}")
        c2.caption(f"ticker `{r.get('ticker') or '—'}`\n\nCIK `{r['cik']}`")
        c3.caption(f"{r['n_hits']} hits · {r['n_terms']} terms\n\n"
                   f"{r.get('forms') or ''}")
        c3.caption(f"terms: {ui.truncate(r.get('terms'), 44)}")
        if r.get("example_filing"):
            c4.link_button("filing", r["example_filing"])
        if c4.checkbox("add", key=f"add{r['cik']}"):
            chosen.append(r)
        st.divider()

    if chosen:
        st.subheader("Paste into config.toml under [scope]")
        block = "\n".join(
            f'[[scope.companies]]\nname   = "{c["company_name"]}"\n'
            f'ticker = "{c.get("ticker") or ""}"\ncik    = "{c["cik"]}"\n'
            for c in chosen)
        st.code(block, language="toml")
        st.caption("Then enable `[sources.edgar_submissions]` to monitor them.")
