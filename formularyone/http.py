"""Polite, cache-backed HTTP layer with an offline fixture mode.

Every network read in the platform goes through Fetcher so that:
  * politeness (per-host concurrency, delay, robots.txt) is enforced in one place
  * responses are content-addressed on disk, making re-runs free
  * tests and air-gapped environments can run the whole pipeline from fixtures
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.robotparser as robotparser
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import httpx

from .config import Settings, get_settings
from .deadline import Deadline


class OfflineError(RuntimeError):
    """Raised when offline mode has no fixture for a URL."""


# Statuses a CDN/WAF returns when it decided we are a bot rather than when the
# document is genuinely absent. These are *retryable through a real browser*:
# the same URL usually succeeds once real browser headers and cookies are
# attached (see FormularyResolver._browser_fetch).
BLOCK_STATUSES = frozenset({403, 406, 429})

# Some blocks arrive as a transport error rather than a status: Akamai and
# Cloudflare will reset the connection, and httpx surfaces that as an exception
# string, not an HTTP code.
_BLOCK_ERROR_RE = re.compile(
    r"forbidden|access denied|not acceptable|captcha|bot[- ]?detect|"
    r"cloudflare|akamai|perimeterx|incapsula|too many requests|"
    r"connectionreset|remoteprotocolerror|ssl(error|zerorerror)",
    re.I)


def is_blocked(resp: Optional["Response"]) -> bool:
    """True when a response looks like a WAF/bot block rather than a 404.

    Kept as a module-level helper (as well as ``Response.blocked``) so callers
    can ask the question about an optional response without a None dance.
    """
    return bool(resp is not None and resp.blocked)


@dataclass
class Response:
    url: str
    final_url: str
    status: int
    content: bytes
    headers: Dict[str, str]
    from_cache: bool = False
    error: Optional[str] = None
    truncated: bool = False

    @property
    def ok(self) -> bool:
        # A response whose body was cut off at max_download_mb is NOT ok: it
        # must never be cached or written to disk as if it were the complete
        # file (this previously caused a real-world 2.3GB CMS Part D PUF to be
        # silently truncated at the old 300MB default and cached as "success",
        # producing a BadZipFile failure downstream with no indication of why).
        return 200 <= self.status < 300 and bool(self.content) and not self.truncated

    @property
    def blocked(self) -> bool:
        """This response is a bot-block, not an answer about the document.

        36 of 55 payers in the ZIP-10001 validation returned 403/406 to plain
        HTTP while serving the same public PDF to a browser. Distinguishing
        "the CDN refused us" from "the document is gone" is what lets the
        resolver retry through a browser session instead of reporting the
        payer as broken.
        """
        if self.status in BLOCK_STATUSES:
            return True
        if self.status == 0 and self.error and _BLOCK_ERROR_RE.search(self.error):
            return True
        # A challenge served as 200 OK is still a block -- and the one that
        # used to cost a whole run, because nothing upstream flagged it.
        return self.challenged

    @property
    def botwall(self):
        """The bot-mitigation vendor behind this response, if any.

        Status codes alone miss the expensive case: a challenge served as
        ``200 OK`` with an interstitial body. That response passes every
        ``ok`` check, gets parsed as if it were the payer's page, yields
        nothing, and the crawler concludes the document is not there. Reading
        the body settles it, and naming the vendor turns an unexplained
        failure into an actionable one.
        """
        from .botwall import detect
        return detect(status=self.status, headers=self.headers,
                      body=self.content[:200_000], url=self.final_url or self.url)

    @property
    def challenged(self) -> bool:
        """A 200 that is really a challenge page. See :attr:`botwall`."""
        wall = self.botwall
        return bool(wall and wall.solid)

    @property
    def missing(self) -> bool:
        """The server affirmatively says this URL is gone -- a dead seed."""
        return self.status in (404, 410)

    @property
    def text(self) -> str:
        ctype = self.headers.get("content-type", "")
        charset = "utf-8"
        if "charset=" in ctype:
            charset = ctype.split("charset=", 1)[1].split(";")[0].strip() or "utf-8"
        return self.content.decode(charset, errors="replace")

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.content).hexdigest()

    def guess_kind(self) -> str:
        ctype = (self.headers.get("content-type") or "").lower()
        path = urlparse(self.final_url or self.url).path.lower()
        if "pdf" in ctype or path.endswith(".pdf") or self.content[:5] == b"%PDF-":
            return "pdf"
        if path.endswith((".xlsx", ".xlsm", ".xls")) or "spreadsheet" in ctype:
            return "xlsx"
        if path.endswith(".csv") or "text/csv" in ctype:
            return "csv"
        if "json" in ctype or path.endswith(".json"):
            return "json"
        if "html" in ctype or path.endswith((".html", ".htm", "/")):
            return "html"
        return "unknown"


class _HostLimiter:
    def __init__(self, per_host: int, min_delay: float = 0.35):
        self.per_host = per_host
        self.min_delay = min_delay
        self._locks: Dict[str, threading.Semaphore] = {}
        self._last: Dict[str, float] = {}
        self._guard = threading.Lock()

    def acquire(self, host: str) -> None:
        with self._guard:
            sem = self._locks.setdefault(host, threading.Semaphore(self.per_host))
        sem.acquire()
        with self._guard:
            last = self._last.get(host, 0.0)
            wait = self.min_delay - (time.time() - last)
        if wait > 0:
            time.sleep(wait)

    def release(self, host: str) -> None:
        with self._guard:
            self._last[host] = time.time()
            sem = self._locks.get(host)
        if sem:
            sem.release()


class Fetcher:
    """Sync fetcher. Safe to share across threads; one httpx client per thread."""

    def __init__(self, settings: Optional[Settings] = None,
                 fixtures: Optional[Dict[str, str]] = None,
                 deadline: Optional["Deadline"] = None):
        self.s = settings or get_settings()
        # The run's wall clock, enforced at the one place every component
        # already funnels through. Threading a budget into the crawler, the
        # sitemap reader, the search backend and each adapter separately would
        # be four chances to forget; binding it here means a stage that has
        # never heard of deadlines still cannot outlive the run.
        self.deadline = deadline or Deadline(None, name="fetcher")
        self.limiter = _HostLimiter(self.s.per_host_concurrency)
        self._local = threading.local()
        self._robots: Dict[str, Optional[robotparser.RobotFileParser]] = {}
        self._robots_guard = threading.Lock()
        self.fixtures = dict(fixtures or {})
        self._load_fixture_manifest()
        self.cache_dir = Path(self.s.cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    # -- fixtures ------------------------------------------------------------
    def _load_fixture_manifest(self) -> None:
        manifest = Path(self.s.fixtures_dir) / "manifest.json"
        if manifest.exists():
            try:
                data = json.loads(manifest.read_text())
                for url, rel in data.items():
                    self.fixtures.setdefault(url, str(Path(self.s.fixtures_dir) / rel))
            except Exception:
                pass

    def register_fixture(self, url: str, path: str) -> None:
        self.fixtures[url] = path

    # -- plumbing ------------------------------------------------------------
    @property
    def client(self) -> httpx.Client:
        client = getattr(self._local, "client", None)
        if client is None:
            client = httpx.Client(
                follow_redirects=True,
                timeout=self.s.request_timeout,
                headers={"User-Agent": self.s.user_agent,
                         "Accept": "*/*",
                         "Accept-Language": "en-US,en;q=0.9"},
                http2=False,
            )
            self._local.client = client
        return client

    def _cache_path(self, url: str) -> Path:
        digest = hashlib.sha256(url.encode()).hexdigest()
        return self.cache_dir / digest[:2] / f"{digest}.bin"

    def _meta_path(self, url: str) -> Path:
        return self._cache_path(url).with_suffix(".json")

    def robots_allows(self, url: str) -> bool:
        if not self.s.respect_robots:
            return True
        parsed = urlparse(url)
        base = f"{parsed.scheme}://{parsed.netloc}"
        with self._robots_guard:
            parser = self._robots.get(base, "missing")
        if parser == "missing":
            parser = robotparser.RobotFileParser()
            try:
                resp = self.client.get(urljoin(base, "/robots.txt"),
                                       timeout=self.deadline.seconds(15, floor=3.0))
                if resp.status_code < 400 and resp.text:
                    parser.parse(resp.text.splitlines())
                else:
                    parser = None
            except Exception:
                parser = None
            with self._robots_guard:
                self._robots[base] = parser
        if parser is None:
            return True
        try:
            return parser.can_fetch(self.s.user_agent, url)
        except Exception:
            return True

    # -- main entry point ----------------------------------------------------
    def get(self, url: str, use_cache: bool = True, method: str = "GET",
            headers: Optional[Dict[str, str]] = None, data=None,
            max_bytes: Optional[int] = None,
            timeout: Optional[float] = None) -> Response:
        """Fetch a URL.

        ``timeout`` overrides the client default for this one call. Callers
        that own a wall-clock budget pass what they can actually afford, and a
        short budget also collapses the retry ladder: three attempts with
        exponential backoff on a URL we have eight seconds for is three
        guaranteed failures instead of one honest one.
        """
        if url in self.fixtures:
            path = Path(self.fixtures[url])
            content = path.read_bytes()
            kind = "application/pdf" if path.suffix == ".pdf" else "text/html"
            return Response(url, url, 200, content, {"content-type": kind},
                            from_cache=True)
        if self.s.offline:
            raise OfflineError(f"offline mode: no fixture registered for {url}")

        cache_file, meta_file = self._cache_path(url), self._meta_path(url)
        if use_cache and cache_file.exists() and meta_file.exists():
            try:
                meta = json.loads(meta_file.read_text())
                return Response(url, meta.get("final_url", url), meta.get("status", 200),
                                cache_file.read_bytes(), meta.get("headers", {}),
                                from_cache=True)
            except Exception:
                pass

        # Out of time: refuse before opening a socket. Cached hits above are
        # still served, because reading a file we already have costs nothing
        # and may be exactly what the output needs.
        if self.deadline.dead:
            return Response(url, url, 0, b"", {},
                            error="run time budget exhausted before this request")

        if not self.robots_allows(url):
            return Response(url, url, 999, b"", {}, error="blocked by robots.txt")

        host = urlparse(url).netloc
        limit = (max_bytes or self.s.max_download_mb * 1024 * 1024)
        attempts = self.s.max_retries
        # No single request may outlive the run, and a request that gets less
        # than half the normal allowance gets one attempt rather than three:
        # retrying inside a budget that barely fit the first try just converts
        # one honest failure into three.
        effective = self.deadline.seconds(
            timeout if timeout is not None else self.s.request_timeout,
            floor=5.0, fraction=0.6)
        stream_kwargs = {}
        if effective < self.s.request_timeout:
            stream_kwargs["timeout"] = effective
            if effective < self.s.request_timeout / 2:
                attempts = 1
        last_error, backoff = None, 1.0
        for attempt in range(max(1, attempts)):
            self.limiter.acquire(host)
            try:
                with self.client.stream(method, url, headers=headers, data=data,
                                        **stream_kwargs) as resp:
                    chunks, total, hit_limit = [], 0, False
                    for chunk in resp.iter_bytes():
                        chunks.append(chunk)
                        total += len(chunk)
                        if total > limit:
                            hit_limit = True
                            break
                    content = b"".join(chunks)
                    out = Response(url, str(resp.url), resp.status_code, content,
                                   {k.lower(): v for k, v in resp.headers.items()},
                                   truncated=hit_limit)
                if hit_limit:
                    limit_mb = limit / (1024 * 1024)
                    out.error = (
                        f"response truncated at {limit_mb:.0f} MB "
                        f"(max_download_mb={self.s.max_download_mb}); the source "
                        f"file is larger than this cap. Raise it via the "
                        f"FORMULARYONE_MAX_MB env var or Settings.max_download_mb "
                        f"if this is a legitimate large file (e.g. a multi-GB "
                        f"CMS/ACA release), not an unbounded/unexpected response.")
                    return out
                if out.status in (429, 500, 502, 503, 504):
                    last_error = f"HTTP {out.status}"
                    time.sleep(backoff); backoff *= 2
                    continue
                if use_cache and out.ok:
                    cache_file.parent.mkdir(parents=True, exist_ok=True)
                    cache_file.write_bytes(out.content)
                    meta_file.write_text(json.dumps({
                        "final_url": out.final_url, "status": out.status,
                        "headers": out.headers,
                        "fetched_at": datetime.now(timezone.utc).isoformat()}))
                return out
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                time.sleep(backoff); backoff *= 2
            finally:
                self.limiter.release(host)
        return Response(url, url, 0, b"", {}, error=last_error or "request failed")

    def head_kind(self, url: str) -> str:
        """Cheap content-type probe used by the link scorer."""
        path = urlparse(url).path.lower()
        for ext, kind in ((".pdf", "pdf"), (".xlsx", "xlsx"), (".xls", "xlsx"),
                          (".csv", "csv"), (".json", "json")):
            if path.endswith(ext):
                return kind
        if url in self.fixtures or self.s.offline:
            return "html"
        try:
            resp = self.client.head(url, timeout=self.deadline.seconds(15, floor=3.0))
            ctype = (resp.headers.get("content-type") or "").lower()
            if "pdf" in ctype:
                return "pdf"
            if "spreadsheet" in ctype or "excel" in ctype:
                return "xlsx"
            if "json" in ctype:
                return "json"
            if "html" in ctype:
                return "html"
        except Exception:
            pass
        return "unknown"

    def download(self, url: str, dest_dir: Path, name_hint: Optional[str] = None) -> Tuple[Response, Optional[Path]]:
        resp = self.get(url)
        if not resp.ok:
            return resp, None
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        digest = resp.sha256
        suffix = {"pdf": ".pdf", "xlsx": ".xlsx", "csv": ".csv",
                  "json": ".json", "html": ".html"}.get(resp.guess_kind(), ".bin")
        path = dest_dir / digest[:2] / f"{digest}{suffix}"
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_bytes(resp.content)
        return resp, path
