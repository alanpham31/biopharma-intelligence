"""
dates.py — parse dates without ever throwing away what the source actually said.

One convention, applied everywhere:

    every parsed date is stored as THREE columns
        <field>_raw        exactly what the API returned, untouched
        <field>            the normalized value
        <field>_precision  how much of it is real: day | month | year | second

Why. Two failures we hit during exploration, both silent:

  1. ClinicalTrials.gov returns 'YYYY', 'YYYY-MM' and 'YYYY-MM-DD' in the SAME
     field, and sometimes in the same record. Padding '2027' to '2027-01-01'
     invents eleven months of precision, and later reads as a schedule slip
     that never happened.
  2. Fierce Pharma stamps 'Sep 1, 2026 10:17am' with no timezone. Neither
     parsedate_to_datetime nor fromisoformat parses it at all, so every article
     date came back null on the first live run. Once parsed, the timezone is
     still a guess -- and a four-hour error destroys the wire-vs-trade latency
     measurement that is half the reason for having both feeds.

Keeping the raw string means a wrong parse is always recoverable, and the
assumption is always auditable. See landing.record_assumption().
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import NamedTuple

log = logging.getLogger("biofetch")

# ---------------------------------------------------------------------------
# The timezone we assume for sources that publish local time with no offset.
# Recorded in the `assumption` table on every run; see landing.SEED_ASSUMPTIONS.
# ---------------------------------------------------------------------------
NAIVE_SOURCE_TZ = "America/New_York"

# Fixed-offset fallback for when the tz database is unavailable. Windows ships
# no system tz database, so zoneinfo needs the `tzdata` package; without it,
# ZoneInfo() raises. -4h is US Eastern Daylight Time, correct Mar-Nov and one
# hour off in winter. We record which path was taken rather than pretend.
_EASTERN_DST_FALLBACK = timezone(timedelta(hours=-4), "ET-fallback")


def _eastern():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(NAIVE_SOURCE_TZ), "zoneinfo"
    except Exception as e:                       # ZoneInfoNotFoundError, ImportError
        log.warning(
            "tz database unavailable (%s). Falling back to a fixed -04:00 offset "
            "for %s, which is one hour off between November and March. "
            "Fix with: pip install tzdata", type(e).__name__, NAIVE_SOURCE_TZ)
        return _EASTERN_DST_FALLBACK, "fixed-offset-fallback"


class PartialDate(NamedTuple):
    """A date whose precision is part of the data, not an implementation detail."""
    raw: str | None          # exactly what the source sent
    value: str | None        # normalized, padded ONLY for sorting; see precision
    precision: str | None    # day | month | year | second | unknown


class Timestamp(NamedTuple):
    raw: str | None
    utc: str | None          # ISO 8601 with Z
    precision: str | None
    tz_source: str | None    # explicit | assumed:<tz> | none


# ---------------------------------------------------------------------------
# Partial dates (registry-style: 2026, 2026-08, 2026-08-31)
# ---------------------------------------------------------------------------

_YMD = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_YM = re.compile(r"^(\d{4})-(\d{2})$")
_Y = re.compile(r"^(19|20)\d{2}$")
_YYYYMMDD = re.compile(r"^(19|20)\d{2}(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])$")


def parse_partial(raw: str | None) -> PartialDate:
    """Normalize a registry date, keeping its true precision.

    'value' is padded to a full ISO date so that lexical sorting works, but
    'precision' tells you how much of it to trust. NEVER present value alone.

        parse_partial('2027')       -> ('2027', '2027-01-01', 'year')
        parse_partial('2026-08')    -> ('2026-08', '2026-08-01', 'month')
        parse_partial('2026-08-31') -> ('2026-08-31', '2026-08-31', 'day')
        parse_partial('20240712')   -> ('20240712', '2024-07-12', 'day')
    """
    if raw is None:
        return PartialDate(None, None, None)
    s = str(raw).strip()
    if not s:
        return PartialDate(raw, None, None)

    if _YMD.match(s):
        return PartialDate(s, s, "day")
    if _YM.match(s):
        return PartialDate(s, f"{s}-01", "month")
    if _Y.match(s):
        return PartialDate(s, f"{s}-01-01", "year")
    if _YYYYMMDD.match(s):
        return PartialDate(s, f"{s[0:4]}-{s[4:6]}-{s[6:8]}", "day")
    if "T" in s:                                  # ISO datetime: take the date part
        ts = parse_timestamp(s)
        if ts.utc:
            return PartialDate(s, ts.utc[:10], "day")
    log.debug("unparseable partial date: %r", raw)
    return PartialDate(s, None, "unknown")


# ---------------------------------------------------------------------------
# Timestamps (news, award notices, anything with a clock)
# ---------------------------------------------------------------------------

# Fierce Pharma / Fierce Biotech: 'Sep 1, 2026 10:17am'. No timezone.
_FIERCE = re.compile(r"^([A-Z][a-z]{2})\s+(\d{1,2}),\s+(\d{4})\s+"
                     r"(\d{1,2}):(\d{2})\s*(am|pm)$", re.I)
_FIERCE_FMT = "%b %d, %Y %I:%M%p"


def parse_timestamp(raw: str | None, assume_naive_tz: bool = True) -> Timestamp:
    """Parse a timestamp to UTC, recording how the timezone was determined.

    Handles, in order:
      * RFC 822 with an offset or zone name  -> tz_source='explicit'
      * RFC 822 with '-0000'                 -> NAIVE; see below
      * ISO 8601 with or without an offset
      * Fierce's '%b %d, %Y %I:%M%p'         -> naive, assumed Eastern

    The '-0000' case is a real trap: parsedate_to_datetime returns a NAIVE
    datetime for it, and calling .astimezone() on a naive datetime silently
    applies the local machine's timezone. That would make the same feed parse
    differently on your laptop and on the server.
    """
    if raw is None:
        return Timestamp(None, None, None, None)
    s = str(raw).strip()
    if not s:
        return Timestamp(raw, None, None, None)

    dt = None
    tz_source = None

    # 1. RFC 822 (GlobeNewswire: 'Tue, 01 Sep 2026 12:15 GMT' -- note: no seconds,
    #    which parsedate_to_datetime handles fine)
    if re.match(r"^[A-Z][a-z]{2},\s+\d", s):
        try:
            dt = parsedate_to_datetime(s)
            tz_source = "explicit" if dt.tzinfo else "none"
        except (TypeError, ValueError):
            dt = None

    # 2. ISO 8601 (RePORTER: '2026-08-25T00:00:00' -- no Z, therefore naive)
    if dt is None and "T" in s:
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            tz_source = "explicit" if dt.tzinfo else "none"
        except ValueError:
            dt = None

    # 3. Fierce's format
    if dt is None and _FIERCE.match(s):
        try:
            dt = datetime.strptime(s.replace("AM", "am").replace("PM", "pm"),
                                    _FIERCE_FMT)
            tz_source = "none"
        except ValueError:
            dt = None

    if dt is None:
        log.debug("unparseable timestamp: %r", raw)
        return Timestamp(s, None, "unknown", None)

    if dt.tzinfo is None:
        # The decision point. Never call .astimezone() here -- on a naive
        # datetime it applies the LOCAL machine's zone, so the same feed would
        # parse differently on a laptop and on the server.
        if assume_naive_tz:
            tz, how = _eastern()
            dt = dt.replace(tzinfo=tz)
            tz_source = f"assumed:{NAIVE_SOURCE_TZ}({how})"
        else:
            dt = dt.replace(tzinfo=timezone.utc)
            tz_source = "assumed:UTC"

    utc = dt.astimezone(timezone.utc)
    return Timestamp(raw=s,
                     utc=utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     precision="second",
                     tz_source=tz_source)


# ---------------------------------------------------------------------------
# Column helpers -- keeps the three-column convention consistent
# ---------------------------------------------------------------------------

def partial_columns(field: str, raw: str | None) -> dict[str, str | None]:
    """Expand one source value into the three columns we always store."""
    p = parse_partial(raw)
    return {f"{field}_raw": p.raw, field: p.value,
            f"{field}_precision": p.precision}


def timestamp_columns(field: str, raw: str | None,
                      assume_naive_tz: bool = True) -> dict[str, str | None]:
    t = parse_timestamp(raw, assume_naive_tz)
    return {f"{field}_raw": t.raw, field: t.utc,
            f"{field}_tz_source": t.tz_source}
