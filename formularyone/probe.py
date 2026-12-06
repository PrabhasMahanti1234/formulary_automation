"""Cheap, parallel, first-contact reconnaissance for a list of candidate URLs.

Why not just navigate them
--------------------------
Discovery starts from ~11 candidate URLs per payer: curated seeds plus guessed
paths (``/pharmacy``, ``/drug-list``, ``/find-a-plan``...). Most of the guesses
404. The old code probed them one at a time through the browser context with a
12s timeout each, then opened the survivors in a real page load -- so a payer
whose seeds had gone stale spent well over a minute establishing that its
guesses were wrong before any real navigation began.

Two changes fix that, and they compose:

* **Parallel.** These are independent requests to (mostly) different hosts.
  Probing them concurrently turns a sum into a maximum. Playwright's sync API
  is single-threaded by contract, so probing runs on plain ``httpx`` in a
  thread pool instead of through the browser -- a decision that costs nothing,
  because a probe only has to answer "does this URL exist", not "can I read
  it".
* **403 is reachable.** A CDN refusing a bare HTTP client says the host and
  path are real; the browser, with cookies and a full TLS fingerprint, may
  well get in. Treating 403 as "dead" would discard exactly the payers that
  need the browser most. So a probe reports ``reachable`` (worth opening) and
  ``blocked`` (a wall was seen) as *separate* facts.

The bot-wall verdict from this stage is the single most valuable thing it
produces: it is available in seconds, before any budget has been spent, and it
lets the run route around a wall instead of into it.
"""
from __future__ import annotations

import concurrent.futures as cf
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence
from urllib.parse import urlsplit

from .botwall import BotWall, detect

__all__ = ["Probe", "probe_urls", "reachable_urls"]

# Enough of the body to see a title and any challenge markup, but not enough
# to pay for downloading a 40 MB formulary by accident.
PEEK_BYTES = 48_000


@dataclass
class Probe:
    url: str
    status: Optional[int] = None
    final_url: Optional[str] = None
    content_type: str = ""
    elapsed: float = 0.0
    error: Optional[str] = None
    botwall: Optional[BotWall] = None
    body_peek: bytes = b""

    @property
    def alive(self) -> bool:
        """Did anything answer at all?"""
        return self.status is not None

    @property
    def reachable(self) -> bool:
        """Worth opening in a real browser.

        Anything that answered and is not a 404/410 qualifies -- including
        403 and 429, because those mean "a server is here and it recognised
        the path", which is precisely what we wanted to know.
        """
        if self.status is None:
            return False
        if self.status in (404, 410):
            return False
        return self.status < 500 or self.status in (503,)

    @property
    def blocked(self) -> bool:
        return bool(self.botwall and self.botwall.solid)

    @property
    def is_document(self) -> bool:
        low = (self.final_url or self.url).lower().split("?")[0]
        return (low.endswith((".pdf", ".xlsx", ".xls", ".csv"))
                or "pdf" in (self.content_type or "").lower()
                or self.body_peek[:5] == b"%PDF-")

    def describe(self) -> str:
        if self.error and self.status is None:
            return f"unreachable ({self.error})"
        bits = [f"HTTP {self.status}"]
        if self.botwall:
            bits.append(str(self.botwall))
        return ", ".join(bits)


def _probe_one(url: str, timeout: float, user_agent: str,
               verify: bool = True) -> Probe:
    import time
    import httpx

    started = time.monotonic()
    headers = {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        with httpx.Client(follow_redirects=True, timeout=timeout,
                          headers=headers, verify=verify) as client:
            with client.stream("GET", url) as resp:
                peek = b""
                try:
                    for chunk in resp.iter_bytes():
                        peek += chunk
                        if len(peek) >= PEEK_BYTES:
                            break
                except Exception:
                    pass
                wall = detect(status=resp.status_code,
                              headers=dict(resp.headers),
                              body=peek, url=str(resp.url))
                return Probe(url=url, status=resp.status_code,
                             final_url=str(resp.url),
                             content_type=resp.headers.get("content-type", ""),
                             elapsed=time.monotonic() - started,
                             botwall=wall, body_peek=peek[:4096])
    except Exception as exc:  # noqa: BLE001
        return Probe(url=url, error=f"{type(exc).__name__}: {exc}"[:160],
                     elapsed=time.monotonic() - started)


def probe_urls(urls: Sequence[str], timeout: float = 8.0, workers: int = 8,
               user_agent: str = "Mozilla/5.0", budget: Optional[float] = None,
               on_result: Optional[Callable[[Probe], None]] = None
               ) -> Dict[str, Probe]:
    """Probe every URL concurrently; return ``{url: Probe}``.

    ``budget`` caps the whole batch in wall-clock seconds. URLs that have not
    answered by then come back as unfinished probes rather than holding the
    run: a slow candidate is not worth more than the payers still queued
    behind it.
    """
    urls = list(dict.fromkeys(u for u in urls if u))
    results: Dict[str, Probe] = {}
    if not urls:
        return results

    workers = max(1, min(int(workers), len(urls)))
    per_call = timeout if budget is None else max(2.0, min(timeout, budget))

    # Deliberately not a `with` block. The context manager joins every worker
    # on exit, which would hand a single hung host the power to block the
    # whole batch past its budget -- the exact failure this function exists to
    # prevent. Stragglers are abandoned instead: they are already out of
    # budget, and their per-call timeout bounds them anyway.
    pool = cf.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="probe")
    try:
        futures = {pool.submit(_probe_one, url, per_call, user_agent): url
                   for url in urls}
        try:
            for future in cf.as_completed(futures, timeout=budget):
                url = futures[future]
                try:
                    probe = future.result()
                except Exception as exc:  # noqa: BLE001
                    probe = Probe(url=url, error=f"{type(exc).__name__}: {exc}"[:160])
                results[url] = probe
                if on_result:
                    try:
                        on_result(probe)
                    except Exception:
                        pass
        except cf.TimeoutError:
            pass
        for future, url in futures.items():
            if url not in results:
                future.cancel()
                results[url] = Probe(url=url, error="probe budget exhausted")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return results


def reachable_urls(urls: Sequence[str], limit: int, timeout: float = 8.0,
                   workers: int = 8, user_agent: str = "Mozilla/5.0",
                   budget: Optional[float] = None,
                   probes: Optional[Dict[str, Probe]] = None) -> List[str]:
    """The first ``limit`` candidates worth opening, original order preserved.

    Order matters: the caller ranked these by how likely they are to be the
    right page, and probing must not reshuffle that ranking -- it only removes
    the dead ones. Documents float to the front, because a candidate that *is*
    the PDF beats one that might link to it.

    When nothing survives, the head of the original list is returned anyway.
    A probe is evidence, not proof: some payers refuse every non-browser
    request, and giving up before the browser has looked would turn a
    solvable payer into a reported failure.
    """
    urls = list(dict.fromkeys(u for u in urls if u))
    if not urls:
        return []
    if probes is None:
        probes = probe_urls(urls, timeout=timeout, workers=workers,
                            user_agent=user_agent, budget=budget)
    alive = [u for u in urls if probes.get(u) and probes[u].reachable]
    docs = [u for u in alive if probes[u].is_document]
    rest = [u for u in alive if u not in set(docs)]
    ordered = docs + rest
    return (ordered or list(urls))[:limit]
