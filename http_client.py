"""
http.py — the one HTTP client every source uses.

Standard library only. Nothing here is clever; all of it is the part that stops
you getting throttled, blocked, or silently fed stale data.

    from http_client import Session

    s = Session(ctx, "ctgov")
    r = s.get(url, params={"pageSize": 100})
    data = r.json()

What it does, and why each piece exists:

  * **Per-host rate limiting.** Enforced by sleeping. Rates come from
    config.toml per source, so slowing a source down is a config change.
  * **Descriptive User-Agent with a contact address.** Unattributed traffic is
    throttled first and some APIs reject it outright.
  * **Retry with exponential backoff**, honouring `Retry-After`. Retries only
    what can succeed later: 429, 5xx, timeouts, connection resets. A 400 or 404
    will not fix itself, so it raises immediately rather than burning the budget.
  * **Deadline awareness.** Never sleeps past the run's wall-clock budget. A
    source that would need to wait longer than the time remaining fails fast
    instead of running into tomorrow.
  * **Optional TTL cache**, off by default. A permanent cache is what makes
    interactive iteration free, and it is also what would make a nightly job
    re-read yesterday's response forever.
  * **POST support with the cache keyed on method+url+body.** RePORTER puts its
    query in a JSON body, so every request hits the same URL; keying on the URL
    alone would return the wrong cached result.
  * **Every request logged to `fetch_log`**, successes and failures. Without it
    you cannot tell throttling from an outage from a malformed query.

Deliberately absent: any fallback to bundled sample data. A scheduled run that
silently "succeeds" on canned data is worse than one that fails loudly. Network
failure is a real failure and is reported as one.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from context import RunContext

log = logging.getLogger("biofetch")

# Politeness floor applied when a source specifies nothing.
DEFAULT_RPS = 1.0

# Statuses worth retrying. Everything else in 4xx is a client error that will
# fail identically on the next attempt.
RETRY_STATUSES = {408, 425, 429, 500, 502, 503, 504}

FETCH_LOG_DDL = """
CREATE TABLE IF NOT EXISTS fetch_log (
    log_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      INTEGER,
    source      TEXT NOT NULL,
    method      TEXT NOT NULL,
    url         TEXT NOT NULL,
    body_hash   TEXT,
    started_at  TEXT NOT NULL,
    elapsed_ms  INTEGER,
    http_status INTEGER,
    bytes       INTEGER,
    attempt     INTEGER,
    from_cache  INTEGER DEFAULT 0,
    error       TEXT
);
CREATE INDEX IF NOT EXISTS ix_fetch_log_run ON fetch_log(run_id, source);
"""


# ===========================================================================
# Exceptions
# ===========================================================================

class HttpFailure(Exception):
    """A request that cannot be retried, or has exhausted its retries."""

    def __init__(self, message: str, status: int | None = None,
                 url: str = "", body_excerpt: str = ""):
        super().__init__(message)
        self.status = status
        self.url = url
        self.body_excerpt = body_excerpt


class DeadlineExceeded(Exception):
    """The run's wall-clock budget ran out. Not a source's fault; stop cleanly."""


# ===========================================================================
# Rate limiting
# ===========================================================================

class _HostLimiter:
    """Minimum interval between requests, per host.

    Per host rather than per source because two sources can share a host, and
    the host is what enforces limits at the other end.
    """

    def __init__(self) -> None:
        self._last: dict[str, float] = {}

    def wait(self, host: str, rps: float, deadline_left: float) -> None:
        interval = 1.0 / max(rps, 0.01)
        gap = time.monotonic() - self._last.get(host, 0.0)
        need = interval - gap
        if need > 0:
            if need > deadline_left:
                raise DeadlineExceeded(
                    f"rate limit for {host} requires {need:.1f}s but only "
                    f"{deadline_left:.1f}s of budget remains")
            time.sleep(need)
        self._last[host] = time.monotonic()


_limiter = _HostLimiter()


# ===========================================================================
# Response
# ===========================================================================

@dataclass
class Response:
    status: int
    text: str
    url: str
    headers: dict[str, str]
    from_cache: bool
    elapsed_ms: int
    attempts: int

    def json(self) -> Any:
        """Parse as JSON, with a useful error if the body isn't JSON.

        A server returning an HTML error page with status 200 is common enough
        to be worth naming explicitly — the raw JSONDecodeError tells you
        nothing about which request produced it.
        """
        try:
            return json.loads(self.text)
        except json.JSONDecodeError as e:
            raise HttpFailure(
                f"response was not JSON ({e}); first 200 chars: "
                f"{self.text[:200]!r}", status=self.status, url=self.url) from e

    @property
    def provenance(self) -> str:
        return "cache" if self.from_cache else "live"


# ===========================================================================
# Session
# ===========================================================================

class Session:
    """One per source per run. Holds config, cache location and the DB handle
    used for request logging."""

    def __init__(self, ctx: RunContext, source: str,
                 max_attempts: int = 4, timeout: int = 60):
        self.ctx = ctx
        self.source = source
        self.max_attempts = max_attempts
        self.timeout = timeout

        cfg = ctx.source_config(source)
        self.rps = float(cfg.get("requests_per_sec", DEFAULT_RPS))

        cache_cfg = ctx.config.get("cache", {})
        self.cache_enabled = bool(ctx.use_cache)
        self.cache_ttl = float(cache_cfg.get("ttl_hours", 6)) * 3600
        self.cache_dir = ctx.cache_dir / source
        if self.cache_enabled:
            self.cache_dir.mkdir(parents=True, exist_ok=True)

        self._db: sqlite3.Connection | None = None

    # -- public ------------------------------------------------------------

    def get(self, url: str, params: dict[str, Any] | None = None,
            headers: dict[str, str] | None = None) -> Response:
        full = url
        if params:
            # doseq handles list values; None values are dropped rather than
            # sent as the literal string "None".
            clean = {k: v for k, v in params.items() if v is not None}
            full = url + "?" + urllib.parse.urlencode(clean, doseq=True)
        return self._request("GET", full, None, headers)

    def post_json(self, url: str, body: dict[str, Any],
                  headers: dict[str, str] | None = None) -> Response:
        payload = json.dumps(body, sort_keys=True).encode("utf-8")
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        return self._request("POST", url, payload, h)

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- internals ---------------------------------------------------------

    def _request(self, method: str, url: str, body: bytes | None,
                 headers: dict[str, str] | None) -> Response:
        body_hash = hashlib.sha256(body).hexdigest() if body else None
        cache_key = self._cache_key(method, url, body)

        if self.cache_enabled:
            hit = self._cache_read(cache_key)
            if hit is not None:
                self._log_request(method, url, body_hash, 0, hit.status,
                                  len(hit.text), 0, True, None)
                log.debug("%s cache hit: %s", self.source, url)
                return hit

        hdrs = {"User-Agent": self.ctx.user_agent,
                "Accept": "application/json, text/xml, */*"}
        hdrs.update(headers or {})

        host = urllib.parse.urlparse(url).netloc
        backoff = 2.0
        last_error: str | None = None

        for attempt in range(1, self.max_attempts + 1):
            left = self.ctx.seconds_left()
            if left <= 0:
                raise DeadlineExceeded(
                    f"run budget exhausted before requesting {url}")

            _limiter.wait(host, self.rps, left)
            started = time.monotonic()

            try:
                req = urllib.request.Request(url, data=body, headers=hdrs,
                                             method=method)
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read()
                    status = resp.status
                    rheaders = {k.lower(): v for k, v in resp.headers.items()}
                text = _decode(raw, rheaders)
                elapsed = int((time.monotonic() - started) * 1000)

                self._log_request(method, url, body_hash, elapsed, status,
                                  len(text), attempt, False, None)

                r = Response(status=status, text=text, url=url,
                             headers=rheaders, from_cache=False,
                             elapsed_ms=elapsed, attempts=attempt)
                if self.cache_enabled and status == 200:
                    self._cache_write(cache_key, r)
                return r

            except urllib.error.HTTPError as e:
                elapsed = int((time.monotonic() - started) * 1000)
                raw = e.read() or b""
                excerpt = _decode(raw, {k.lower(): v for k, v in
                                        (e.headers or {}).items()})[:500]
                last_error = f"HTTP {e.code}: {excerpt[:200]}"
                self._log_request(method, url, body_hash, elapsed, e.code,
                                  len(raw), attempt, False, last_error)

                if e.code not in RETRY_STATUSES:
                    # A 400 or 404 will fail identically next time. Surface the
                    # body: these APIs put the actual reason in it.
                    raise HttpFailure(
                        f"{method} {url} failed with {e.code} (not retryable)",
                        status=e.code, url=url, body_excerpt=excerpt) from e

                if attempt == self.max_attempts:
                    break

                wait = _retry_after(e.headers) or backoff
                left = self.ctx.seconds_left()
                if wait > left:
                    raise DeadlineExceeded(
                        f"{url} asked us to wait {wait:.0f}s but only "
                        f"{left:.0f}s of budget remains")
                log.warning("%s %s -> %d, retrying in %.0fs (attempt %d/%d)",
                            self.source, host, e.code, wait, attempt,
                            self.max_attempts)
                time.sleep(wait)
                backoff = min(backoff * 2, 60.0)

            except (urllib.error.URLError, TimeoutError, OSError) as e:
                # DNS failure, refused connection, reset, read timeout. All
                # transient in principle, so retry — but report honestly if
                # they persist. No fallback to sample data.
                elapsed = int((time.monotonic() - started) * 1000)
                last_error = f"{type(e).__name__}: {e}"
                self._log_request(method, url, body_hash, elapsed, None, 0,
                                  attempt, False, last_error)
                if attempt == self.max_attempts:
                    break
                left = self.ctx.seconds_left()
                if backoff > left:
                    raise DeadlineExceeded(
                        f"network retry needs {backoff:.0f}s, only {left:.0f}s left")
                log.warning("%s %s: %s — retrying in %.0fs (attempt %d/%d)",
                            self.source, host, last_error, backoff, attempt,
                            self.max_attempts)
                time.sleep(backoff)
                backoff = min(backoff * 2, 60.0)

        raise HttpFailure(
            f"{method} {url} failed after {self.max_attempts} attempts: "
            f"{last_error}", url=url)

    # -- cache -------------------------------------------------------------

    def _cache_key(self, method: str, url: str, body: bytes | None) -> str:
        material = method + "\n" + url
        if body:
            material += "\n" + hashlib.sha256(body).hexdigest()
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def _cache_read(self, key: str) -> Response | None:
        path = self.cache_dir / f"{key}.json"
        if not path.exists():
            return None
        age = time.time() - path.stat().st_mtime
        if age > self.cache_ttl:
            log.debug("%s cache expired (%.0fh old)", self.source, age / 3600)
            return None
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None            # corrupt cache entry: treat as a miss
        return Response(status=d["status"], text=d["text"], url=d["url"],
                        headers=d.get("headers", {}), from_cache=True,
                        elapsed_ms=0, attempts=0)

    def _cache_write(self, key: str, r: Response) -> None:
        path = self.cache_dir / f"{key}.json"
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps({"status": r.status, "text": r.text,
                                       "url": r.url, "headers": r.headers}),
                           encoding="utf-8")
            tmp.replace(path)      # atomic: never leaves a half-written entry
        except OSError as e:
            log.debug("cache write failed (harmless): %s", e)

    # -- request log -------------------------------------------------------

    def _conn(self) -> sqlite3.Connection:
        if self._db is None:
            self._db = self.ctx.connect()
            self._db.executescript(FETCH_LOG_DDL)
            self._db.commit()
        return self._db

    def _log_request(self, method: str, url: str, body_hash: str | None,
                     elapsed_ms: int, status: int | None, nbytes: int,
                     attempt: int, from_cache: bool, error: str | None) -> None:
        try:
            cx = self._conn()
            cx.execute(
                "INSERT INTO fetch_log(run_id, source, method, url, body_hash, "
                "started_at, elapsed_ms, http_status, bytes, attempt, "
                "from_cache, error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.ctx.run_id, self.source, method, url[:2000], body_hash,
                 _utcnow(), elapsed_ms, status, nbytes, attempt,
                 int(from_cache), error))
            cx.commit()
        except sqlite3.Error as e:
            # Logging a request must never be the reason a fetch fails.
            log.debug("could not write fetch_log: %s", e)


# ===========================================================================
# Helpers
# ===========================================================================

def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_CHARSET_RE = re.compile(r"charset=([\w-]+)", re.I)


def _decode(raw: bytes, headers: dict[str, str]) -> str:
    """Decode a body, honouring gzip and the declared charset.

    RSS feeds in particular are not reliably UTF-8 — several publishers still
    serve ISO-8859-1, and guessing wrong turns every accented character into
    mojibake that then breaks entity matching downstream.
    """
    if headers.get("content-encoding", "").lower() == "gzip":
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    charset = "utf-8"
    m = _CHARSET_RE.search(headers.get("content-type", ""))
    if m:
        charset = m.group(1)
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _retry_after(headers: Any) -> float | None:
    """Parse Retry-After, which may be seconds or an HTTP date.

    Honouring this is the difference between being throttled and being blocked.
    """
    if not headers:
        return None
    value = headers.get("Retry-After") or headers.get("retry-after")
    if not value:
        return None
    value = str(value).strip()
    if value.isdigit():
        return min(float(value), 300.0)
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, min((when - datetime.now(timezone.utc)).total_seconds(),
                            300.0))
    except Exception:
        return None
