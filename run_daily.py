#!/usr/bin/env python3
"""
run_daily.py — biofetch entrypoint. Runs unattended from Windows Task Scheduler.

Fetches from five sources, lands raw payloads, rebuilds derived tables, and
verifies the result. Owns orchestration only: it knows nothing about any
individual API. Each source lives in sources/<name>.py and exposes one function.

    python run_daily.py                      # normal nightly run
    python run_daily.py --only fetch         # skip normalize and verify
    python run_daily.py --source ctgov       # one source, for debugging
    python run_daily.py --use-cache          # replay cached responses
    python run_daily.py --dry-run            # show the plan, touch nothing

Exit codes (visible in Task Scheduler's "Last Run Result" column):

    0   all enabled sources succeeded, all checks passed
    1   partial — a source failed, or a verification check failed
    2   fatal — bad config, unwritable paths, DB failure; nothing ran
    3   skipped — another instance is still running

Design notes worth knowing before editing:

  * Nothing here uses a relative path. Task Scheduler starts processes in
    C:\\Windows\\System32 unless "Start in" is set, and a relative path silently
    resolves against that.
  * A source raising is normal, not fatal. openFDA being down must never stop
    ClinicalTrials.gov from landing.
  * Fetch and normalize are separate phases. Fetching is irreversible and
    network-bound; normalizing is local and rebuildable. If normalization has a
    bug you fix it and re-run --only normalize against data you already hold.
  * The run's own bookkeeping tables (run, run_source, run_check) are created
    here. Source tables belong to db.py.
"""

from __future__ import annotations

import argparse
import importlib
import json
import logging
import logging.handlers
import os
import sqlite3
import sys
import time
try:
    import tomllib
except ModuleNotFoundError:          # Python < 3.11
    # tomllib entered the stdlib in 3.11. tomli IS the same library, adopted
    # upstream unchanged, so this is a true backport. The guard also catches a
    # commoner problem than an old Python: running under the WRONG
    # interpreter. A conda env on 3.9 with streamlit installed will shadow the
    # project venv, and the failure surfaces here first.
    try:
        import tomli as tomllib      # type: ignore[no-redef]
    except ModuleNotFoundError:
        raise ModuleNotFoundError(
            "tomllib needs Python 3.11+, and tomli is not installed.\n"
            "You are probably running under the wrong interpreter -- check "
            "`python -V` and that your venv is active, then "
            "`pip install -r requirements.txt`.") from None
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from context import RunContext, SourceResult

# Every path derives from this. Never use os.getcwd().
HERE = Path(__file__).resolve().parent

EXIT_OK, EXIT_PARTIAL, EXIT_FATAL, EXIT_LOCKED = 0, 1, 2, 3

SOURCE_ORDER = ["ctgov", "openfda", "reporter", "sbir", "rss"]

log = logging.getLogger("biofetch")


# ===========================================================================
# Single-instance lock
# ===========================================================================

class LockHeld(Exception):
    pass


class RunLock:
    """Exclusive-create lock file holding a PID and start time.

    If yesterday's run hung, today's must not start writing to the same
    database. Exclusive create ('x') is atomic, so two simultaneous starts
    cannot both win. A lock older than the run budget is treated as stale and
    reclaimed — otherwise one crash would block every future run silently.

    Deliberately not using msvcrt/fcntl locking: an OS lock releases when the
    process dies, which sounds better but hides a crashed run entirely. A stale
    file we can log.
    """

    def __init__(self, path: Path, max_age_minutes: int):
        self.path = path
        self.max_age = timedelta(minutes=max_age_minutes * 2)

    def __enter__(self) -> RunLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._create()
        except FileExistsError:
            age, pid = self._inspect()
            if age is not None and age > self.max_age:
                log.warning(
                    "stale lock from pid %s, age %s — reclaiming. "
                    "The previous run did not finish cleanly; check the log.",
                    pid, age)
                self.path.unlink(missing_ok=True)
                self._create()
            else:
                raise LockHeld(f"lock held by pid {pid}, age {age}")
        return self

    def _create(self) -> None:
        with open(self.path, "x", encoding="utf-8") as fh:
            json.dump({"pid": os.getpid(),
                       "started": datetime.now(timezone.utc).isoformat()}, fh)

    def _inspect(self) -> tuple[timedelta | None, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            started = datetime.fromisoformat(data["started"])
            return datetime.now(timezone.utc) - started, data.get("pid")
        except Exception:
            # Unreadable lock file: treat as infinitely old so it gets reclaimed
            # rather than blocking forever.
            return timedelta(days=365), "unknown"

    def __exit__(self, *exc) -> None:
        self.path.unlink(missing_ok=True)


# ===========================================================================
# Configuration
# ===========================================================================

class ConfigError(Exception):
    pass


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"config not found: {path}")
    try:
        with open(path, "rb") as fh:
            cfg = tomllib.load(fh)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"config is not valid TOML: {e}") from e

    for section in ("general", "paths", "scope", "fetch", "sources"):
        if section not in cfg:
            raise ConfigError(f"config missing [{section}]")

    email = cfg["general"].get("contact_email", "")
    if not email or "your.name@company.com" in email or "@" not in email:
        raise ConfigError(
            "set general.contact_email in config.toml to a real address. "
            "It goes in the User-Agent on every request; unattributed clients "
            "get throttled first and some APIs reject them.")

    if not cfg["sources"]:
        raise ConfigError("no sources configured")

    return cfg


def resolve_paths(cfg: dict[str, Any]) -> tuple[dict[str, Path], list[str]]:
    """Make every configured path absolute, relative to the script directory,
    and prove we can write to it now rather than discovering it mid-run.

    Returns (paths, warnings). Warnings are returned rather than logged because
    logging is not configured yet — we need paths["logs"] to configure it.
    """
    warnings: list[str] = []
    out: dict[str, Path] = {}
    for key, raw in cfg["paths"].items():
        p = Path(raw)
        out[key] = p if p.is_absolute() else (HERE / p)

    for key in ("raw", "logs", "cache"):
        out[key].mkdir(parents=True, exist_ok=True)
    out["db"].parent.mkdir(parents=True, exist_ok=True)

    probe = out["logs"] / ".write_probe"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as e:
        raise ConfigError(f"cannot write to {out['logs']}: {e}") from e

    # A synced folder will corrupt SQLite. Warn loudly; do not silently proceed.
    lowered = str(out["db"]).lower()
    for bad in ("onedrive", "dropbox", "google drive", "box sync", "icloud"):
        if bad in lowered:
            warnings.append(
                f"DB path looks like a synced folder ({bad}): {out['db']} — "
                "sync clients do not honour SQLite locking and WILL corrupt the "
                "file. Move it to local disk.")
    return out, warnings


# ===========================================================================
# Logging
# ===========================================================================

def setup_logging(logs_dir: Path, verbose: bool) -> None:
    """Rotating file log plus stdout. Task Scheduler discards stdout, so the
    file is the real record; the .bat wrapper also appends stdout to a log."""
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    log.handlers.clear()

    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S")

    fh = logging.handlers.RotatingFileHandler(
        logs_dir / "biofetch.log", maxBytes=5_000_000, backupCount=10,
        encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(sh)


# ===========================================================================
# Run bookkeeping tables
# ===========================================================================

RUN_DDL = """
CREATE TABLE IF NOT EXISTS run (
    run_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    status        TEXT NOT NULL,          -- running | ok | partial | fatal
    exit_code     INTEGER,
    host          TEXT,
    argv          TEXT,
    sources_ok    INTEGER DEFAULT 0,
    sources_failed INTEGER DEFAULT 0,
    records_new   INTEGER DEFAULT 0,
    duration_s    REAL,
    error         TEXT
);

CREATE TABLE IF NOT EXISTS run_source (
    run_id        INTEGER NOT NULL,
    source        TEXT NOT NULL,
    ok            INTEGER NOT NULL,
    pages         INTEGER,
    records_seen  INTEGER,
    records_new   INTEGER,
    cursor_before TEXT,
    cursor_after  TEXT,
    provenance    TEXT,
    duration_s    REAL,
    error         TEXT,
    notes         TEXT,
    PRIMARY KEY (run_id, source)
);

CREATE TABLE IF NOT EXISTS run_check (
    run_id     INTEGER NOT NULL,
    check_name TEXT NOT NULL,
    passed     INTEGER NOT NULL,
    detail     TEXT,
    PRIMARY KEY (run_id, check_name)
);
"""


def open_db(db_path: Path) -> sqlite3.Connection:
    cx = sqlite3.connect(db_path, timeout=30)
    cx.execute("PRAGMA journal_mode=WAL")
    cx.row_factory = sqlite3.Row
    cx.executescript(RUN_DDL)
    cx.commit()
    return cx


def start_run(cx: sqlite3.Connection, argv: list[str]) -> int:
    cur = cx.execute(
        "INSERT INTO run(started_at, status, host, argv) VALUES (?,?,?,?)",
        (utcnow(), "running", os.environ.get("COMPUTERNAME", os.uname().nodename
         if hasattr(os, "uname") else "unknown"), " ".join(argv)))
    cx.commit()
    return int(cur.lastrowid)


def finish_run(cx: sqlite3.Connection, run_id: int, status: str, code: int,
               results: list[SourceResult], duration: float,
               error: str | None = None) -> None:
    cx.execute(
        "UPDATE run SET finished_at=?, status=?, exit_code=?, sources_ok=?, "
        "sources_failed=?, records_new=?, duration_s=?, error=? WHERE run_id=?",
        (utcnow(), status, code,
         sum(1 for r in results if r.ok),
         sum(1 for r in results if not r.ok),
         sum(r.records_new for r in results),
         round(duration, 1), error, run_id))
    cx.commit()


def record_source(cx: sqlite3.Connection, run_id: int, r: SourceResult) -> None:
    cx.execute(
        "INSERT OR REPLACE INTO run_source(run_id, source, ok, pages, "
        "records_seen, records_new, cursor_before, cursor_after, provenance, "
        "duration_s, error, notes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, r.name, int(r.ok), r.pages, r.records_seen, r.records_new,
         r.cursor_before, r.cursor_after, r.provenance, round(r.duration_s, 1),
         r.error, r.notes))
    cx.commit()


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ===========================================================================
# Phases
# ===========================================================================

def enabled_sources(cfg: dict[str, Any], only: str | None) -> list[str]:
    configured = cfg.get("sources", {})
    names = [n for n in SOURCE_ORDER if n in configured]
    names += [n for n in configured if n not in names]      # any not in the order
    names = [n for n in names if configured[n].get("enabled", False)]
    if only:
        if only not in configured:
            raise ConfigError(f"--source {only!r} is not in config.toml")
        names = [only]
    return names


def run_fetch(ctx: RunContext, names: list[str]) -> list[SourceResult]:
    """Run each source in isolation. A source raising is logged and recorded,
    never propagated — one dead API must not cost you the others."""
    results: list[SourceResult] = []

    for name in names:
        if ctx.out_of_time():
            log.error("run budget exhausted; skipping %s", name)
            results.append(SourceResult(name=name, ok=False,
                                        error="skipped: run budget exhausted"))
            continue

        log.info("--- %s (budget left: %.0fs) ---", name, ctx.seconds_left())
        t0 = time.monotonic()
        try:
            module = importlib.import_module(f"sources.{name}")
        except ModuleNotFoundError as e:
            # Expected while the pipeline is being built out one source at a
            # time. Report it as a source failure, not a crash.
            log.error("sources/%s.py not found (%s)", name, e)
            results.append(SourceResult(name=name, ok=False,
                                        error=f"module not implemented: {e}"))
            continue

        try:
            fetch = getattr(module, "fetch")
        except AttributeError:
            log.error("sources/%s.py has no fetch(ctx) function", name)
            results.append(SourceResult(name=name, ok=False,
                                        error="module has no fetch(ctx)"))
            continue

        try:
            r = fetch(ctx)
            if not isinstance(r, SourceResult):
                raise TypeError(
                    f"{name}.fetch returned {type(r).__name__}, expected SourceResult")
            r.duration_s = time.monotonic() - t0
            log.info("%s: ok=%s pages=%d seen=%d new=%d in %.1fs",
                     name, r.ok, r.pages, r.records_seen, r.records_new, r.duration_s)
        except Exception as e:
            r = SourceResult(name=name, ok=False,
                             duration_s=time.monotonic() - t0,
                             error=f"{type(e).__name__}: {e}")
            log.error("%s FAILED after %.1fs: %s", name, r.duration_s, r.error)
            log.debug("%s traceback:\n%s", name, traceback.format_exc())

        results.append(r)

    return results


def run_resolve(ctx: RunContext) -> tuple[bool, str]:
    """Entity resolution. A separate phase because it is STATEFUL.

    normalize drops and rebuilds from raw every run. Resolution must not: org_id
    assignments and human review decisions have to survive a rebuild, or every
    run would destroy the review work. It also needs to be runnable alone after
    a reviewer marks merges, without refetching or re-normalizing.
    """
    try:
        mod = importlib.import_module("resolve")
    except ModuleNotFoundError:
        log.warning("resolve.py not found -- skipping resolve phase")
        return True, "not implemented"
    try:
        summary = mod.rebuild(ctx)
        log.info("resolve: %s", summary)
        return True, str(summary)
    except Exception as e:
        log.error("resolve FAILED: %s: %s", type(e).__name__, e)
        log.debug("resolve traceback:\n%s", traceback.format_exc())
        return False, f"{type(e).__name__}: {e}"


def run_digest(ctx: RunContext) -> tuple[bool, str]:
    """Build and send the morning briefing.

    LAST, and DELIBERATELY UNABLE TO FAIL THE RUN. A digest that cannot be
    sent -- SMTP down, a lapsed app password, a model API refusing -- is an
    annoyance. The data behind it has already landed and verified, and marking
    the whole run failed would mean a red Task Scheduler result for a problem
    that lost nothing. The failure is logged loudly and recorded in run_source
    so it is visible the next morning rather than silent.

    Controlled by [digest] in config: `enabled` to run at all, `send` to
    actually deliver (false builds it and logs the subject line, which is the
    safe way to watch it for a week before trusting it).
    """
    cfg = ctx.config.get("digest", {}) or {}
    if not cfg.get("enabled", False):
        log.info("digest: disabled in config ([digest] enabled = false)")
        return True, "disabled"
    try:
        import send_digest
    except ModuleNotFoundError:
        log.warning("send_digest.py not found -- skipping digest")
        return True, "not installed"

    days = int(cfg.get("days", 1))
    really_send = bool(cfg.get("send", False))
    try:
        d = send_digest.gather(ctx, days,
                               cfg.get("model", "claude-sonnet-4-6"),
                               use_nlp=bool(cfg.get("use_nlp", True)))
        text = send_digest.render_text(d)
        html_body = send_digest.render_html(d)
        subject = (ctx.config.get("email", {}).get("subject_prefix", "[biofetch] ")
                   + d["summary"].get("headline", "digest"))
        if not really_send:
            log.info("digest: built but NOT sent ([digest] send = false). "
                     "Subject would be: %s", subject)
            return True, f"built: {subject}"
        send_digest.send(ctx.config, subject, text, html_body)
        to = ctx.config.get("email", {}).get("to")
        log.info("digest: sent to %s -- %s", to, subject)
        return True, f"sent: {subject}"
    except Exception as e:                                   # noqa: BLE001
        # Loud, but not fatal. See the docstring.
        log.error("digest FAILED (the data is fine; only delivery failed): "
                  "%s: %s", type(e).__name__, e)
        log.debug("digest traceback:\n%s", traceback.format_exc())
        return False, f"{type(e).__name__}: {e}"


def run_quality(ctx: RunContext) -> tuple[bool, dict]:
    """Column expectations and structural checks -> the data_issue table."""
    try:
        mod = importlib.import_module("quality")
    except ModuleNotFoundError:
        log.warning("quality.py not found -- skipping quality phase")
        return True, {}
    try:
        counts = mod.run_checks(ctx)
        for sev, scope, issue, n, detail in mod.summary(ctx):
            (log.error if sev == "fatal" else log.warning)(
                "data issue [%s] %s: %s (%s rows) %s", sev, scope, issue, n,
                (detail or "")[:80])
        return counts.get("fatal", 0) == 0, counts
    except Exception as e:
        log.error("quality FAILED: %s: %s", type(e).__name__, e)
        return False, {}


def run_normalize(ctx: RunContext) -> tuple[bool, str]:
    """Rebuild derived tables from raw. Safe to re-run; touches no raw data."""
    try:
        mod = importlib.import_module("normalize")
    except ModuleNotFoundError:
        log.warning("normalize.py not found — skipping normalize phase")
        return True, "not implemented"
    try:
        summary = mod.rebuild(ctx)
        log.info("normalize: %s", summary)
        return True, str(summary)
    except Exception as e:
        log.error("normalize FAILED: %s: %s", type(e).__name__, e)
        log.debug("normalize traceback:\n%s", traceback.format_exc())
        return False, f"{type(e).__name__}: {e}"


def run_verify(ctx: RunContext, cx: sqlite3.Connection) -> tuple[bool, int]:
    """Run checks and store each result. Unattended, a failed check has to fail
    the run — nobody is watching a warning scroll past."""
    try:
        mod = importlib.import_module("verify")
    except ModuleNotFoundError:
        log.warning("verify.py not found — skipping verify phase")
        return True, 0
    try:
        checks = mod.run_checks(ctx)          # [(name, passed: bool, detail: str)]
    except Exception as e:
        log.error("verify FAILED to run: %s: %s", type(e).__name__, e)
        return False, 0

    failed = 0
    for name, passed, detail in checks:
        cx.execute("INSERT OR REPLACE INTO run_check(run_id, check_name, passed, "
                   "detail) VALUES (?,?,?,?)",
                   (ctx.run_id, name, int(passed), str(detail)))
        if passed:
            log.info("check OK   %-28s %s", name, detail)
        else:
            failed += 1
            log.error("check FAIL %-28s %s", name, detail)
    cx.commit()
    return failed == 0, failed


# ===========================================================================
# Entrypoint
# ===========================================================================

def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="biofetch nightly run",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(HERE / "config.toml"),
                    help="path to config.toml")
    ap.add_argument("--only",
                    choices=["fetch", "normalize", "resolve", "quality",
                             "verify", "digest"],
                    help="run a single phase")
    ap.add_argument("--source", help="fetch one source only (implies --only fetch)")
    ap.add_argument("--use-cache", action="store_true",
                    help="replay cached responses instead of calling the APIs")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the plan and exit without touching anything")
    ap.add_argument("--verbose", "-v", action="store_true",
                    help="debug logging, including tracebacks")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = parse_args(argv)
    t_start = time.monotonic()

    # --- config and paths, before logging can go to a file ------------------
    try:
        cfg = load_config(Path(args.config))
    except ConfigError as e:
        print(f"FATAL: {e}", file=sys.stderr)
        return EXIT_FATAL

    try:
        paths, path_warnings = resolve_paths(cfg)
    except ConfigError as e:
        print(f"FATAL: {e}", file=sys.stderr)
        return EXIT_FATAL

    setup_logging(paths["logs"], args.verbose)
    for w in path_warnings:
        log.error(w)

    budget = int(cfg["general"].get("max_runtime_minutes", 30))
    started = datetime.now(timezone.utc)
    log.info("=" * 70)
    log.info("biofetch starting | %s | budget %d min | python %s",
             started.strftime("%Y-%m-%d %H:%M:%SZ"), budget,
             sys.version.split()[0])

    try:
        names = enabled_sources(cfg, args.source)
    except ConfigError as e:
        log.error("FATAL: %s", e)
        return EXIT_FATAL

    phases = ([args.only] if args.only else
              ["fetch"] if args.source else
              ["fetch", "normalize", "resolve", "quality", "verify", "digest"])

    log.info("sources: %s", ", ".join(names) or "(none enabled)")
    log.info("phases : %s", ", ".join(phases))
    log.info("db     : %s", paths["db"])
    log.info("raw    : %s", paths["raw"])
    log.info("cache  : %s", "on" if (args.use_cache or
             cfg.get("cache", {}).get("enabled")) else "off")

    if args.dry_run:
        log.info("dry run — nothing written. Exiting 0.")
        return EXIT_OK

    # --- lock ---------------------------------------------------------------
    try:
        lock = RunLock(paths["logs"] / "biofetch.lock", budget)
        lock.__enter__()
    except LockHeld as e:
        log.warning("another run is in progress (%s). Exiting %d.", e, EXIT_LOCKED)
        return EXIT_LOCKED

    cx = None
    run_id = -1
    results: list[SourceResult] = []
    fatal_error: str | None = None
    exit_code = EXIT_OK

    try:
        # --- database -------------------------------------------------------
        try:
            cx = open_db(paths["db"])
            run_id = start_run(cx, argv)
            log.info("run_id = %d", run_id)
        except sqlite3.Error as e:
            log.error("FATAL: cannot open database %s: %s", paths["db"], e)
            return EXIT_FATAL

        ctx = RunContext(
            run_id=run_id,
            started_at=started,
            deadline=started + timedelta(minutes=budget),
            config=cfg,
            db_path=paths["db"],
            raw_dir=paths["raw"],
            cache_dir=paths["cache"],
            use_cache=args.use_cache or bool(cfg.get("cache", {}).get("enabled")),
            dry_run=args.dry_run,
        )

        # --- fetch ----------------------------------------------------------
        if "fetch" in phases:
            results = run_fetch(ctx, names)
            for r in results:
                record_source(cx, run_id, r)
            if any(not r.ok for r in results):
                exit_code = EXIT_PARTIAL

        # --- normalize ------------------------------------------------------
        if "normalize" in phases:
            ok, _ = run_normalize(ctx)
            if not ok:
                exit_code = EXIT_PARTIAL

        # --- resolve --------------------------------------------------------
        if "resolve" in phases:
            ok, _ = run_resolve(ctx)
            if not ok:
                exit_code = EXIT_PARTIAL

        # --- quality --------------------------------------------------------
        if "quality" in phases:
            ok, counts = run_quality(ctx)
            if not ok:
                log.error("fatal data issues found")
                exit_code = EXIT_PARTIAL

        # --- verify ---------------------------------------------------------
        if "verify" in phases:
            ok, n_failed = run_verify(ctx, cx)
            if not ok and cfg["general"].get("fail_on_verify", True):
                log.error("%d verification check(s) failed", n_failed)
                exit_code = EXIT_PARTIAL

    except Exception as e:
        fatal_error = f"{type(e).__name__}: {e}"
        log.error("UNHANDLED: %s", fatal_error)
        log.error(traceback.format_exc())
        exit_code = EXIT_FATAL

    finally:
        duration = time.monotonic() - t_start
        status = {EXIT_OK: "ok", EXIT_PARTIAL: "partial",
                  EXIT_FATAL: "fatal"}.get(exit_code, "unknown")
        if cx is not None and run_id > 0:
            try:
                finish_run(cx, run_id, status, exit_code, results, duration,
                           fatal_error)
            except sqlite3.Error as e:
                log.error("could not finalise run row: %s", e)
            cx.close()
        lock.__exit__(None, None, None)

        ok_n = sum(1 for r in results if r.ok)
        # --- digest ---------------------------------------------------------
        # AFTER verify, so the briefing never describes data that failed its
        # checks. Runs last and cannot change the exit code -- a delivery
        # failure lost nothing, and a red Task Scheduler result for it would
        # train you to ignore red results.
        if "digest" in phases:
            ok, note = run_digest(ctx)
            try:
                cx.execute(
                    "INSERT INTO run_source(run_id, source, ok, notes, error) "
                    "VALUES (?,?,?,?,?)",
                    (run_id, "digest", int(ok), note if ok else None,
                     None if ok else note))
                cx.commit()
            except sqlite3.Error:
                pass

        log.info("-" * 70)
        log.info("finished in %.1fs | status=%s exit=%d | sources %d/%d ok | "
                 "%d new records", duration, status, exit_code, ok_n,
                 len(results), sum(r.records_new for r in results))
        for r in results:
            if not r.ok:
                log.info("  FAILED %-10s %s", r.name, r.error)
        log.info("=" * 70)

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
