#!/usr/bin/env python3
"""
check_schedule.py — will the 6am run actually work?

    python check_schedule.py

check_all.py answers "is the code correct". This answers a different and
narrower question: will it work UNATTENDED, under Task Scheduler, as a
different session than the one you are typing in.

Those diverge in ways that are invisible interactively:

  * Task Scheduler runs Windows cmd.exe. If your venv was created inside WSL
    there is no .venv\\Scripts\\python.exe and the .bat has nothing to run.
  * A scheduled task sees USER environment variables (setx), never a WSL
    ~/.bashrc. A credential that works in your terminal can be absent at 6am.
  * The working directory is C:\\Windows\\System32 unless the .bat fixes it.
  * The .bat must propagate the exit code, or every run reports success.

Every check below has actually failed on this project at some point.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib                       # type: ignore[no-redef]

OK, BAD, WARN = "  OK  ", " FAIL ", " WARN "
problems: list[str] = []
warnings_: list[str] = []


def say(status, label, detail=""):
    print(f"[{status}] {label}" + (f"\n         {detail}" if detail else ""))
    if status == BAD:
        problems.append(label)
    elif status == WARN:
        warnings_.append(label)


def main() -> int:
    print("\nwill the scheduled run work?\n" + "-" * 62)

    # --- the wrapper -------------------------------------------------------
    bat = HERE / "run_daily.bat"
    if not bat.exists():
        say(BAD, "run_daily.bat exists", "Task Scheduler has nothing to call")
    else:
        txt = bat.read_text(errors="replace")
        proj = None
        for line in txt.splitlines():
            if line.strip().lower().startswith('set "project='):
                proj = line.split("=", 1)[1].rstrip('"')
        if proj:
            matches = Path(proj).name.lower() == HERE.name.lower()
            say(OK if matches else BAD, "PROJECT path in run_daily.bat",
                f"{proj}"
                + ("" if matches else
                   f"\n         but this project is at {HERE}. The scheduled "
                   f"run would cd somewhere else."))
        else:
            say(WARN, "PROJECT path in run_daily.bat", "could not parse it")
        say(OK if "exit /b %errorlevel%" in txt.lower() or "exit /b %rc%" in txt.lower()
            else BAD, "exit code propagated",
            "without it every run reports success, failures included")

    # --- the interpreter the SCHEDULER will use ----------------------------
    win = HERE / ".venv" / "Scripts" / "python.exe"
    nix = HERE / ".venv" / "bin" / "python"
    if win.exists():
        say(OK, "Windows venv", str(win))
    elif nix.exists():
        say(BAD, "Windows venv",
            f"only a WSL venv exists ({nix}).\n"
            f"         Task Scheduler runs cmd.exe and cannot use it. From a "
            f"WINDOWS terminal:\n"
            f"             py -3.13 -m venv .venv\n"
            f"             .venv\\Scripts\\activate\n"
            f"             pip install -r requirements.txt")
    else:
        say(WARN, "venv", "none found; the run would use system python")

    # --- config ------------------------------------------------------------
    try:
        with open(HERE / "config.toml", "rb") as fh:
            cfg = tomllib.load(fh)
    except Exception as e:                                   # noqa: BLE001
        say(BAD, "config.toml parses", str(e))
        return 2
    say(OK, "config.toml parses", f"{len(cfg)} sections")

    email = (cfg.get("general", {}) or {}).get("contact_email", "")
    say(BAD if (not email or "example.com" in email.lower()) else OK,
        "contact_email is real", email or "(empty)")

    enabled = [k for k, v in (cfg.get("sources", {}) or {}).items()
               if v.get("enabled")]
    say(OK if enabled else BAD, "sources enabled", ", ".join(enabled) or "none")

    # Feeds known to be dead keep the run at exit 1 forever, which is how a
    # partial result stops meaning anything.
    feeds = (cfg.get("sources", {}).get("rss", {}) or {}).get("feeds", [])
    dead = [f["name"] for f in feeds
            if f.get("enabled", True)
            and any(x in f["name"] for x in ("fierce", "biospace"))]
    if dead:
        say(WARN, "known-dead feeds still enabled",
            f"{', '.join(dead)} -- these 403/404 every run and keep the "
            f"result at 'partial'")

    # --- the digest --------------------------------------------------------
    dg = cfg.get("digest", {}) or {}
    if not dg.get("enabled"):
        say(WARN, "digest phase", "[digest] enabled = false -- no email will "
                                  "be sent on schedule")
    elif not dg.get("send"):
        say(WARN, "digest delivery",
            "[digest] send = false -- the briefing is BUILT and logged but "
            "NOT delivered.\n         That is the right setting while you "
            "watch it; flip to true when ready.")
    else:
        say(OK, "digest phase", f"enabled, sending, window {dg.get('days',1)}d")

    # --- credentials, as the SCHEDULER will see them -----------------------
    try:
        import secrets_loader
        # Only the SMTP password is genuinely required, and only when the
        # digest is set to send. A missing model key degrades to keyword
        # scoring and the email says so -- that is a downgrade, not a failure,
        # and marking it FAIL would make a red result mean less.
        for key, env, needed in (("smtp_password", "BIOFETCH_SMTP_PASSWORD",
                                  bool(dg.get("send"))),
                                 ("anthropic_api_key", "ANTHROPIC_API_KEY",
                                  False)):
            v = secrets_loader.get(key, env, required=False)
            src = ("environment" if os.environ.get(env)
                   else "secrets.toml" if v else None)
            if v:
                extra = ""
                if src == "environment" and os.name != "nt":
                    extra = ("\n         NOTE: set in a WSL shell. Task "
                             "Scheduler runs Windows and will NOT see it. "
                             "Use secrets.toml, or setx from a Windows "
                             "terminal.")
                say(OK, f"{key}", f"{len(v)} chars from {src}{extra}")
            elif needed:
                say(BAD, f"{key}",
                    f"needed but not set. Either `setx {env} \"...\"` from a "
                    f"WINDOWS terminal, or put it in secrets.toml "
                    f"(readable from both).")
            elif key == "anthropic_api_key":
                say(WARN, key,
                    "not set -- triage and the summary fall back to keyword "
                    "scoring, and the email says so")
            else:
                say(WARN, key, "not set; only needed when [digest] send = true")
    except Exception as e:                                   # noqa: BLE001
        say(WARN, "credential check", f"{type(e).__name__}: {e}")

    # --- writable paths ----------------------------------------------------
    for sub in ("data", "data/raw", "logs"):
        p = HERE / sub
        try:
            p.mkdir(parents=True, exist_ok=True)
            t = p / ".writetest"
            t.write_text("x")
            t.unlink()
            say(OK, f"{sub}/ writable")
        except OSError as e:
            say(BAD, f"{sub}/ writable", str(e))

    db = HERE / "data" / "bio.db"
    if db.exists():
        low = str(db).lower()
        if any(x in low for x in ("onedrive", "dropbox", "google drive")):
            say(BAD, "database location",
                "it is inside a sync folder. Sync clients break SQLite "
                "locking and WILL corrupt it.")
        else:
            say(OK, "database location", f"{db} ({db.stat().st_size/1e6:.0f} MB)")

    # --- history: is it actually running? ----------------------------------
    if db.exists():
        try:
            cx = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            cx.row_factory = sqlite3.Row
            rows = cx.execute(
                "SELECT started_at, status, exit_code FROM run "
                "ORDER BY run_id DESC LIMIT 10").fetchall()
            cx.close()
            if rows:
                last = rows[0]
                age = (datetime.now(timezone.utc)
                       - datetime.fromisoformat(
                           last["started_at"].replace("Z", "+00:00")))
                say(OK if age < timedelta(days=2) else WARN,
                    "last run recency",
                    f"{last['started_at'][:16]} ({age.days}d ago), "
                    f"status={last['status']}")
                days = {r["started_at"][:10] for r in rows}
                say(OK if len(days) >= 3 else WARN, "runs on distinct days",
                    f"{len(days)} of the last 10 runs"
                    + ("" if len(days) >= 3 else
                       " -- a schedule should spread across days. If the "
                       "laptop sleeps, enable 'Wake the computer' and 'Run "
                       "as soon as possible after a missed start'."))
        except sqlite3.Error as e:
            say(WARN, "run history", str(e))

    print("-" * 62)
    print(f"  {len(problems)} problem(s), {len(warnings_)} warning(s)")
    if problems:
        print("\n  MUST FIX before the schedule is trustworthy:")
        for p_ in problems:
            print(f"    ! {p_}")
    if not problems:
        print("\n  Dry-run the whole thing end to end:")
        print("      python run_daily.py --dry-run")
        print("  Then trigger the task by hand and check logs\\stdout.log.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
