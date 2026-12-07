"""
ui_common.py — the three things every Streamlit page needs, decided once.

1. CACHING, WITH EXPLICIT INVALIDATION

Streamlit re-runs the entire script on every interaction. With 248 queue items
that is 248 rows re-rendered per button click, and an uncached read means a
fresh SQL query each time.

So reads are cached -- but caching a review queue that a button is about to
mutate is how you get a UI that silently shows stale state. Every cached
loader here is paired with `clear_caches()`, and every write path calls it.
That pairing is the whole discipline: if you add a cached reader, add it to
clear_caches() in the same commit.

2. ONE ERROR BOUNDARY

For about twenty seconds each morning, `normalize` drops and recreates the
derived tables. A page querying during that window gets "no such table".
api.ApiError already carries an actionable message, so `guard()` catches it
once and renders an explanation instead of a stack trace.

3. NO RAW SQL IN THE UI

Every page goes through api.py. If the app queried the database directly there
would be two implementations of "what counts as a core trial", and they would
drift. The API is the contract; the UI is a renderer.

The app is also a SEPARATE PROCESS from the pipeline. Streamlit is the first
real dependency in a project that is otherwise standard-library only, and the
6am scheduled job must not acquire it. requirements-ui.txt is deliberately
separate from requirements.txt.
"""

from __future__ import annotations

import sys
from pathlib import Path

import streamlit as st

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import api  # noqa: E402

TTL = 60          # seconds. Short, because the pipeline writes hourly at most.


# ---------------------------------------------------------------------------
# cached readers
# ---------------------------------------------------------------------------

@st.cache_data(ttl=TTL, show_spinner=False)
def load_health() -> dict:
    return api.health()


@st.cache_data(ttl=TTL, show_spinner=False)
def load_timeline(topic, source, since, limit, surfaced_since=None,
                  order_by_surfaced=False) -> list[dict]:
    return api.timeline(topic=topic, source=source, since=since,
                        surfaced_since=surfaced_since,
                        order_by_surfaced=order_by_surfaced, limit=limit)


@st.cache_data(ttl=TTL, show_spinner=False)
def load_review_queue(tier, limit) -> list[dict]:
    return api.review_queue(tier=tier, limit=limit)


@st.cache_data(ttl=TTL, show_spinner=False)
def load_candidates(pharma_only, min_hits, limit) -> list[dict]:
    return api.candidates(pharma_only=pharma_only, min_hits=min_hits,
                          limit=limit)


@st.cache_data(ttl=TTL, show_spinner=False)
def load_orgs(cross_source_only, name, limit) -> list[dict]:
    return api.orgs(cross_source_only=cross_source_only, name=name, limit=limit)


@st.cache_data(ttl=TTL, show_spinner=False)
def load_org(org_id) -> dict | None:
    return api.org(org_id)


@st.cache_data(ttl=TTL, show_spinner=False)
def load_trials(topic, status, sponsor, limit) -> list[dict]:
    return api.trials(topic=topic, status=status, sponsor=sponsor, limit=limit)


@st.cache_data(ttl=TTL, show_spinner=False)
def load_trial(nct_id) -> dict | None:
    return api.trial(nct_id)


@st.cache_data(ttl=TTL, show_spinner=False)
def load_counts() -> list[dict]:
    return api.counts()


@st.cache_data(ttl=TTL, show_spinner=False)
def load_changes(limit) -> list[dict]:
    return api.changes(limit=limit)


@st.cache_data(ttl=TTL, show_spinner=False)
def load_savings() -> list[dict]:
    return api.text_savings()


def clear_caches() -> None:
    """Call after EVERY write. A cached queue plus a mutating button is how a
    UI ends up showing a decision that did not take."""
    for fn in (load_health, load_timeline, load_review_queue, load_candidates,
               load_orgs, load_org, load_trials, load_trial, load_counts,
               load_changes, load_savings):
        fn.clear()


# ---------------------------------------------------------------------------
# error boundary and chrome
# ---------------------------------------------------------------------------

class guard:
    """`with guard():` around a page body.

    Turns the two failures a reader can actually act on into instructions:
    a missing view means a phase has not run; a missing database means the
    pipeline has never run.
    """

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            return False
        if issubclass(exc_type, api.ApiError):
            st.error(str(exc))
            st.info("Most often this means a pipeline phase has not run yet:\n\n"
                    "```\npython run_daily.py --only normalize\n"
                    "python run_daily.py --only resolve\n```")
            return True            # handled; do not propagate
        return False


def page(title: str, icon: str = "") -> None:
    st.set_page_config(page_title=f"biofetch · {title}", page_icon=icon or None,
                       layout="wide")
    st.title(f"{icon} {title}".strip())


def sidebar_status() -> None:
    """Pipeline state on every page. A stale database is the single most
    likely reason a number looks wrong, so it should never be more than a
    glance away."""
    with st.sidebar:
        st.caption("pipeline")
        try:
            h = load_health()
        except api.ApiError as e:
            st.error(str(e)[:120])
            return
        run = h.get("last_run") or {}
        st.metric("last run", str(run.get("run_id", "—")),
                  delta=run.get("status"), delta_color="off")
        st.caption(f"{run.get('started_at', '')[:16]}")
        if h["ok"]:
            st.success("healthy")
        else:
            st.warning(f"{len(h['problems'])} problem(s)")
            for p in h["problems"][:4]:
                st.caption(f"· {p}")
        with st.expander("cursors"):
            for c in h.get("cursors", []):
                st.caption(f"**{c['source']}** {c['watermark_value']}")


# ---------------------------------------------------------------------------
# formatting
# ---------------------------------------------------------------------------

SOURCE_ICON = {"trial": "🧪", "grant": "🔬", "drug": "💊",
               "news": "📰", "filing": "📄"}

TOPIC_COLOR = {"core": "green", "adjacent": "orange", "off_topic": "gray"}


def topic_badge(topic: str | None) -> str:
    if not topic:
        return ""
    return f":{TOPIC_COLOR.get(topic, 'gray')}[{topic}]"


def money(v) -> str:
    try:
        return f"${int(v):,}"
    except (TypeError, ValueError):
        return "—"


def truncate(s, n: int = 70) -> str:
    s = str(s or "")
    return s if len(s) <= n else s[: n - 1] + "…"


def date_with_precision(value, precision) -> str:
    """Never show a padded date as though it were exact.

    `2027-01-01` with precision='year' means the source said "2027". Rendering
    the padded form would invent eleven months, which is the same error the
    three-column date convention exists to prevent -- and it would be worse
    here, because a chart makes it look authoritative.
    """
    if not value:
        return "—"
    if precision == "year":
        return f"{value[:4]} (year only)"
    if precision == "month":
        return f"{value[:7]} (month only)"
    return str(value)[:10]
