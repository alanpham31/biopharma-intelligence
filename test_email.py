#!/usr/bin/env python3
"""
test_email.py — find out WHICH part of sending is broken.

    python test_email.py              check config, DNS, TCP, TLS, login
    python test_email.py --send       also send a one-line test message
    python test_email.py --verbose    full SMTP conversation

send_digest.py does several things at once -- query the database, run a model,
render HTML, then send -- so "it didn't work" has half a dozen possible causes
and the traceback usually names the last one. This walks the layers separately
and stops at the first that fails, so the answer is which layer, not which
line.

    1  config present and complete
    2  password in the environment
    3  DNS resolves the SMTP host
    4  TCP connects on the port
    5  STARTTLS / implicit SSL negotiates
    6  credentials authenticate          <- most failures are here
    7  the server accepts the recipient
    8  a real message is delivered       (--send only)

Nothing here touches the database, so it works even if the pipeline has never
run.
"""

from __future__ import annotations

import argparse
import os
import smtplib
import socket
import ssl
import sys
from email.message import EmailMessage
from pathlib import Path

HERE = Path(__file__).resolve().parent

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib                       # type: ignore[no-redef]

OK, BAD, SKIP = "  OK  ", " FAIL ", " --   "


def step(label: str, status: str, detail: str = "") -> None:
    print(f"[{status}] {label}" + (f"\n         {detail}" if detail else ""))


# Errors worth translating, because the SMTP wording rarely says what to do.
HINTS = {
    535: ("Authentication rejected.\n"
          "         Gmail requires an APP PASSWORD, not your account "
          "password:\n"
          "         myaccount.google.com -> Security -> 2-Step Verification "
          "-> App passwords\n"
          "         It is 16 characters. Paste it WITHOUT spaces."),
    534: ("The account wants an application-specific password.\n"
          "         Same fix as 535: create an App Password."),
    530: ("The server demands authentication or STARTTLS first.\n"
          "         Check smtp_port -- 587 for STARTTLS, 465 for implicit SSL."),
    550: ("Recipient rejected. Check the `to` address in config.toml."),
    554: ("The server refused the message, often as suspected spam."),
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--send", action="store_true",
                    help="actually deliver a one-line test message")
    ap.add_argument("--verbose", action="store_true",
                    help="print the full SMTP conversation")
    a = ap.parse_args()

    print("\nemail diagnostic\n" + "-" * 58)

    # --- 1. config ---------------------------------------------------------
    cfg_path = HERE / "config.toml"
    if not cfg_path.exists():
        step("config.toml found", BAD, f"not at {cfg_path}")
        return 2
    with open(cfg_path, "rb") as fh:
        cfg = tomllib.load(fh)
    ec = cfg.get("email") or {}
    if not ec:
        step("[email] section", BAD,
             "missing from config.toml. See the [email] block in the "
             "shipped config for the shape.")
        return 2

    host = ec.get("smtp_host")
    port = int(ec.get("smtp_port", 587))
    user = ec.get("username") or ec.get("from_addr")
    frm = ec.get("from_addr") or user
    to = ec.get("to") or []
    if isinstance(to, str):
        to = [to]
    env_name = ec.get("password_env", "BIOFETCH_SMTP_PASSWORD")

    missing = [k for k, v in (("smtp_host", host), ("username", user),
                              ("from_addr", frm), ("to", to)) if not v]
    if missing:
        step("[email] complete", BAD, f"missing: {', '.join(missing)}")
        return 2
    step("[email] complete", OK, f"{user} -> {', '.join(to)} via {host}:{port}")

    # --- 2. password -------------------------------------------------------
    pw = os.environ.get(env_name)
    if not pw:
        step(f"${env_name} set", BAD,
             f"not in the environment.\n"
             f"         set {env_name}=your-app-password\n"
             f"         `set` lasts for THIS terminal only. Use `setx` to "
             f"persist, then open a new terminal.\n"
             f"         It is read from the environment deliberately -- "
             f"config.toml is logged, shared and version-controlled.")
        return 2
    shape = ""
    if " " in pw:
        shape = ("  NOTE: it contains spaces. Google displays App Passwords "
                 "in groups of four;\n         paste them joined up.")
    step(f"${env_name} set", OK, f"{len(pw)} characters{shape}")

    # --- 3. DNS ------------------------------------------------------------
    try:
        ip = socket.gethostbyname(host)
    except socket.gaierror as e:
        step("DNS resolves the host", BAD, f"{host}: {e}")
        return 2
    step("DNS resolves the host", OK, f"{host} -> {ip}")

    # --- 4. TCP ------------------------------------------------------------
    try:
        with socket.create_connection((host, port), timeout=15):
            pass
    except OSError as e:
        step("TCP connect", BAD,
             f"{host}:{port} -- {e}\n"
             f"         Usually a firewall or an ISP blocking outbound SMTP. "
             f"Try the other port:\n"
             f"         587 = STARTTLS, 465 = implicit SSL. The sender "
             f"switches automatically.")
        return 2
    step("TCP connect", OK, f"{host}:{port}")

    # --- 5/6. TLS and login ------------------------------------------------
    ctx = ssl.create_default_context()
    try:
        if port == 465:
            srv = smtplib.SMTP_SSL(host, port, context=ctx, timeout=25)
            step("implicit SSL", OK, "port 465")
        else:
            srv = smtplib.SMTP(host, port, timeout=25)
            srv.ehlo()
            if not srv.has_extn("starttls"):
                step("STARTTLS offered", BAD,
                     "the server does not advertise STARTTLS on this port")
                srv.quit()
                return 2
            srv.starttls(context=ctx)
            srv.ehlo()
            step("STARTTLS", OK, "negotiated")
    except Exception as e:                                   # noqa: BLE001
        step("TLS", BAD, f"{type(e).__name__}: {e}")
        return 2

    if a.verbose:
        srv.set_debuglevel(1)

    try:
        srv.login(user, pw)
    except smtplib.SMTPAuthenticationError as e:
        hint = HINTS.get(e.smtp_code, "")
        step("authenticate", BAD,
             f"{e.smtp_code} {e.smtp_error.decode('utf-8','replace')[:120]}"
             + (f"\n         {hint}" if hint else ""))
        srv.quit()
        return 2
    except Exception as e:                                   # noqa: BLE001
        step("authenticate", BAD, f"{type(e).__name__}: {e}")
        srv.quit()
        return 2
    step("authenticate", OK, user)

    # --- 7. recipient ------------------------------------------------------
    try:
        code, msg = srv.docmd("MAIL", f"FROM:<{frm}>")
        if code not in (250, 251):
            step("sender accepted", BAD, f"{code} {msg}")
            srv.quit()
            return 2
        for r in to:
            code, msg = srv.docmd("RCPT", f"TO:<{r}>")
            if code not in (250, 251):
                hint = HINTS.get(code, "")
                step(f"recipient {r}", BAD,
                     f"{code} {msg}" + (f"\n         {hint}" if hint else ""))
                srv.quit()
                return 2
        srv.docmd("RSET")
    except Exception as e:                                   # noqa: BLE001
        step("recipient check", BAD, f"{type(e).__name__}: {e}")
        srv.quit()
        return 2
    step("recipients accepted", OK, ", ".join(to))

    # --- 8. real send ------------------------------------------------------
    if not a.send:
        srv.quit()
        print("-" * 58)
        print("Every layer works. Nothing was sent -- add --send to deliver "
              "a test message.")
        print("Then:  python send_digest.py --days 7 --send")
        return 0

    m = EmailMessage()
    m["Subject"] = "[biofetch] test"
    m["From"] = frm
    m["To"] = ", ".join(to)
    m.set_content("If you are reading this, send_digest.py can deliver.\n")
    try:
        srv.send_message(m)
    except Exception as e:                                   # noqa: BLE001
        step("send", BAD, f"{type(e).__name__}: {e}")
        srv.quit()
        return 2
    srv.quit()
    step("send", OK, "delivered")
    print("-" * 58)
    print("Check the inbox, and the spam folder -- a first message from a new "
          "sender often lands there.")
    print("Then:  python send_digest.py --days 7 --send")
    return 0


if __name__ == "__main__":
    sys.exit(main())
