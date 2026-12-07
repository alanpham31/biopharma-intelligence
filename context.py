"""
context.py — the contract between run_daily.py and every source module.

This lives in its own module for a specific reason. run_daily.py is executed as
a script, so Python imports it as `__main__`. If a source module then does
`from run_daily import SourceResult`, Python imports the file a SECOND time
under the name `run_daily` — and `run_daily.SourceResult` is a different class
object from `__main__.SourceResult`. isinstance() fails, and the error message
reads "returned SourceResult, expected SourceResult", which is maddening.

Keeping the shared types here means there is exactly one class, imported the
same way by everyone, with no circular import.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("biofetch")


@dataclass
class SourceResult:
    """What every source module returns. The only contract between them.

    A source should set ok=False and populate `error` for a soft failure it can
    describe, or simply raise — run_daily catches, records and continues either
    way. Raising loses the partial counts, so prefer returning when you can.
    """
    name: str
    ok: bool = False
    pages: int = 0
    records_seen: int = 0
    records_new: int = 0
    cursor_before: str | None = None
    cursor_after: str | None = None
    provenance: str = ""          # live | cache | sample | mixed
    error: str | None = None
    duration_s: float = 0.0
    notes: str = ""


@dataclass
class RunContext:
    """Everything a source needs, passed in rather than imported.

    Sources never reach for global state, read config files, or open their own
    logger. That is what makes them testable in isolation: build a RunContext
    pointing at a temp directory and call fetch().
    """
    run_id: int
    started_at: datetime
    deadline: datetime
    config: dict[str, Any]
    db_path: Path
    raw_dir: Path
    cache_dir: Path
    use_cache: bool
    dry_run: bool
    logger: logging.Logger = field(default_factory=lambda: log)

    # -- convenience accessors, so sources don't dig through raw dicts --------

    def source_config(self, name: str) -> dict[str, Any]:
        return self.config.get("sources", {}).get(name, {})

    @property
    def scope(self) -> dict[str, Any]:
        return self.config.get("scope", {})

    @property
    def fetch_opts(self) -> dict[str, Any]:
        return self.config.get("fetch", {})

    @property
    def contact_email(self) -> str:
        return self.config["general"]["contact_email"]

    @property
    def user_agent(self) -> str:
        return f"biofetch/0.1 ({self.contact_email})"

    # -- time budget ---------------------------------------------------------

    def seconds_left(self) -> float:
        return max(0.0, (self.deadline - datetime.now(timezone.utc)).total_seconds())

    def out_of_time(self) -> bool:
        return self.seconds_left() <= 0

    # -- database ------------------------------------------------------------

    def connect(self) -> sqlite3.Connection:
        """A fresh connection per source, so one crashing mid-transaction
        cannot poison another's."""
        cx = sqlite3.connect(self.db_path, timeout=30)
        cx.execute("PRAGMA journal_mode=WAL")
        cx.execute("PRAGMA foreign_keys=ON")
        cx.row_factory = sqlite3.Row
        return cx

    # -- raw payload location ------------------------------------------------

    def raw_path(self, source: str, content_hash: str, ext: str) -> Path:
        """Date-partitioned path for a raw payload. Partitioning by day keeps
        directory sizes sane and makes 'delete everything before X' trivial.

        The month segment is configurable via paths.month_format:

            "name"    Sep        readable, but sorts Apr/Aug/Dec/Feb...
            "number"  09         sorts correctly, reads poorly (the original)
            "both"    09-Sep     sorts correctly AND reads correctly

        Changing this does NOT break existing archives: landing.to_relative()
        accepts all three forms, so files written under one scheme stay
        resolvable after a switch. The directory just becomes mixed, which is
        cosmetic rather than a fault.
        """
        d = datetime.now(timezone.utc)
        fmt = (self.config.get("paths", {}) or {}).get("month_format", "name")
        if fmt == "number":
            month = d.strftime("%m")
        elif fmt == "both":
            month = d.strftime("%m-%b")
        else:
            month = d.strftime("%b")
        p = self.raw_dir / d.strftime("%Y") / month / d.strftime("%d") / source
        p.mkdir(parents=True, exist_ok=True)
        return p / f"{content_hash[:16]}.{ext.lstrip('.')}"
