"""Sitemap discovery: the payer's own index of its own site.

Hand-written seed URLs rot. In the ZIP-10001 validation 36 of 55 payers
returned 404/403/406/timeout on every configured seed, because the seeds were
*guessed* and because payer sites restructure every plan year. A sitemap is the
opposite of a guess: it is a machine-readable list of URLs the payer publishes
about itself, it is regenerated whenever the site changes, and it costs one or
two fetches to read.

`https://www.cigna.com/sitemap.xml` is a real sitemap *index* pointing at child
sitemaps, and that shape is the norm, so this module follows one level of
children.

Design notes:
  * Nothing here raises. A missing, gzipped, truncated, namespaced or outright
    malformed sitemap must degrade to "fewer URLs", never to an exception --
    this runs inside a discovery tier whose whole job is to be cheap and safe.
  * Scoring is delegated to `crawler.score_link` so a sitemap URL and a crawled
    link are judged on exactly the same scale, with the same negative patterns
    (provider directory, SoB, ANOC, claim forms) rejecting the same things.
"""
from __future__ import annotations

import gzip
import io
import re
import xml.etree.ElementTree as ET
from typing import Iterator, List, Optional, Sequence, Set
from urllib.parse import urljoin, urlparse

from ..models import Candidate, Plan
from .crawler import (
    NEGATIVE_DOC_RE, is_document_url, normalize_url, score_link,
)
from .registry import PayerRecipe

# Well-known locations, tried after robots.txt (which is authoritative).
DEFAULT_SITEMAP_PATHS: Sequence[str] = (
    "/sitemap.xml",
    "/sitemap_index.xml",
    "/sitemap-index.xml",
    "/sitemap1.xml",
)

# Hard caps. A payer sitemap index can reference hundreds of children with
# 50k URLs each; discovery must never turn into a full-site download.
MAX_SITEMAP_BYTES = 40 * 1024 * 1024
MAX_ROBOTS_SITEMAPS = 10
# How many candidate sitemap locations to actually try before giving up.
MAX_SITEMAP_PROBES = 4

_LOC_RE = re.compile(r"<\s*loc\s*>(.*?)<\s*/\s*loc\s*>", re.I | re.S)
_SITEMAPINDEX_RE = re.compile(r"<\s*sitemapindex", re.I)
_CDATA_RE = re.compile(r"^\s*<!\[CDATA\[(.*?)\]\]>\s*$", re.S)

# Sitemap candidates below this are noise; the crawler's own CANDIDATE_MIN is
# tuned for links that came with anchor text, and a sitemap gives us none.
SITEMAP_CANDIDATE_MIN = 0.15


def _localname(tag: str) -> str:
    """`{http://www.sitemaps.org/schemas/sitemap/0.9}loc` -> `loc`."""
    return tag.rsplit("}", 1)[-1].lower() if tag else ""


def _clean_loc(raw: str) -> str:
    if not raw:
        return ""
    match = _CDATA_RE.match(raw)
    if match:
        raw = match.group(1)
    return " ".join(raw.split())


def _maybe_gunzip(data: bytes) -> bytes:
    """Transparently decompress .xml.gz payloads (and mislabelled ones)."""
    if not data[:2] == b"\x1f\x8b":
        return data
    try:
        return gzip.GzipFile(fileobj=io.BytesIO(data)).read(MAX_SITEMAP_BYTES)
    except Exception:
        # A truncated gzip stream still has a readable prefix; take it.
        try:
            decompressor = __import__("zlib").decompressobj(16 + 15)
            return decompressor.decompress(data, MAX_SITEMAP_BYTES)
        except Exception:
            return b""


def _fetch(fetcher, url: str) -> Optional[bytes]:
    """One polite fetch through the shared Fetcher; None on any failure."""
    try:
        resp = fetcher.get(url, use_cache=True, max_bytes=MAX_SITEMAP_BYTES)
    except Exception:
        return None
    if resp is None or not getattr(resp, "ok", False):
        return None
    return _maybe_gunzip(resp.content or b"")


# ---------------------------------------------------------------------------
# Where the sitemaps are
# ---------------------------------------------------------------------------
def sitemap_urls_for(domain: str, fetcher) -> List[str]:
    """Candidate sitemap locations for a domain, best source first.

    robots.txt `Sitemap:` lines are authoritative -- they are the payer telling
    us where its index actually lives, which is frequently *not* /sitemap.xml
    -- so they lead, followed by the four conventional paths as a fallback.
    """
    host = (domain or "").strip().lower()
    if not host:
        return []
    if "//" in host:
        host = urlparse(host).netloc or host.split("//", 1)[-1]
    host = host.strip("/").split("/")[0]
    if not host:
        return []
    base = f"https://{host}"

    out: List[str] = []
    seen: Set[str] = set()

    def push(url: str) -> None:
        if not url:
            return
        url = url.strip()
        if not url.lower().startswith(("http://", "https://")):
            url = urljoin(base + "/", url)
        key = normalize_url(url)
        if key and key not in seen:
            seen.add(key)
            out.append(url)

    robots = _fetch(fetcher, f"{base}/robots.txt")
    if robots:
        try:
            text = robots.decode("utf-8", "replace")
        except Exception:
            text = ""
        found = 0
        for line in text.splitlines():
            if ":" not in line:
                continue
            field, _, value = line.partition(":")
            if field.strip().lower() != "sitemap":
                continue
            push(value.strip())
            found += 1
            if found >= MAX_ROBOTS_SITEMAPS:
                break

    for path in DEFAULT_SITEMAP_PATHS:
        push(base + path)
    return out


# ---------------------------------------------------------------------------
# Reading a sitemap
# ---------------------------------------------------------------------------
def _locs_and_kind(data: bytes) -> tuple:
    """(list_of_loc_urls, is_index). Recovers what it can from broken XML.

    ElementTree is tried first because it handles namespaces and entities
    correctly; a malformed document makes it throw away *everything*, so the
    regex path is the recovery mode -- it extracts every well-formed <loc>
    that appeared before the corruption.
    """
    if not data:
        return [], False
    try:
        text = data.decode("utf-8", "replace")
    except Exception:
        return [], False

    locs: List[str] = []
    is_index = bool(_SITEMAPINDEX_RE.search(text))
    try:
        root = ET.fromstring(text)
    except Exception:
        root = None

    if root is not None:
        is_index = _localname(root.tag) == "sitemapindex" or is_index
        for element in root.iter():
            if _localname(element.tag) == "loc":
                value = _clean_loc(element.text or "")
                if value:
                    locs.append(value)
    else:
        for match in _LOC_RE.finditer(text):
            value = _clean_loc(match.group(1))
            if value:
                locs.append(value)
    return locs, is_index


def iter_sitemap(fetcher, url: str, max_docs: int = 50_000, max_depth: int = 2,
                 max_children: int = 25) -> Iterator[str]:
    """Yield every URL in a sitemap, following `<sitemapindex>` children.

    `max_depth` counts sitemap documents, not links: depth 2 means "this
    sitemap and its children", which is the shape every real payer index uses.
    Caps are hard -- a huge sitemap is truncated, never streamed in full.

    Never raises: a dead URL, a gzip bomb, a namespace we have not seen and a
    half-written XML file all just produce fewer URLs.
    """
    if not url or max_docs <= 0 or max_depth <= 0:
        return

    yielded: Set[str] = set()
    visited: Set[str] = set()
    # (url, depth); depth 1 == the sitemap we were handed
    queue: List[tuple] = [(url, 1)]
    children_followed = 0

    while queue:
        current, depth = queue.pop(0)
        key = normalize_url(current)
        if not key or key in visited:
            continue
        visited.add(key)

        data = _fetch(fetcher, current)
        if not data:
            continue
        try:
            locs, is_index = _locs_and_kind(data)
        except Exception:  # pragma: no cover - _locs_and_kind is already total
            continue

        for loc in locs:
            if not loc.lower().startswith(("http://", "https://")):
                loc = urljoin(current, loc)
            if is_index:
                if depth >= max_depth or children_followed >= max_children:
                    continue
                children_followed += 1
                queue.append((loc, depth + 1))
                continue
            norm = normalize_url(loc)
            if not norm or norm in yielded:
                continue
            yielded.add(norm)
            yield loc
            if len(yielded) >= max_docs:
                return


# ---------------------------------------------------------------------------
# Scoring sitemap URLs as formulary candidates
# ---------------------------------------------------------------------------
def find_formulary_urls(domain: str, fetcher, plan_year: Optional[int] = None,
                        limit: int = 40, plan: Optional[Plan] = None,
                        payer: Optional[PayerRecipe] = None,
                        max_urls: int = 50_000) -> List[Candidate]:
    """Sitemap URLs for `domain`, scored as formulary candidates, best first.

    Scoring is `crawler.score_link` verbatim so a sitemap hit and a crawled
    link land on one scale, with one set of negative patterns. On top of that:
      * documents (.pdf/.xlsx/.csv) get a small bump -- a sitemap entry has no
        anchor text to help it, and the drug list is nearly always a PDF;
      * the target plan year is preferred and a different plausible plan year
        is demoted (score_link already does this when a `plan` is supplied;
        `plan_year` covers the plan-less call in the signature);
      * anything the negative patterns reject (provider directory, SoB, ANOC,
        claim/enrollment forms) is dropped outright rather than ranked low.
    """
    if plan_year is None and plan is not None:
        plan_year = plan.key.plan_year

    scored: List[tuple] = []
    seen: Set[str] = set()
    # Enough headroom to rank well without walking a 50k-URL sitemap dry.
    enough = max(8, limit * 4)

    for probe, sitemap_url in enumerate(sitemap_urls_for(domain, fetcher)):
        if probe >= MAX_SITEMAP_PROBES:
            break
        found_any = False
        for url in iter_sitemap(fetcher, sitemap_url, max_docs=max_urls):
            found_any = True
            if len(scored) >= enough:
                break
            norm = normalize_url(url)
            if not norm or norm in seen:
                continue
            seen.add(norm)

            if payer is not None and not payer.host_allowed(url):
                continue
            # Cheap reject before the (more expensive) scorer runs.
            if NEGATIVE_DOC_RE.search(url):
                continue

            link = score_link(url, "", plan, payer)
            if "negative_doc_type" in link.signals or "excluded_topic" in link.signals:
                continue
            score = link.score
            if is_document_url(url):
                score = min(1.0, score + 0.05)
            if plan_year is not None:
                if re.search(rf"(?<!\d){plan_year}(?!\d)", url):
                    score = min(1.0, score + 0.06)
                else:
                    other = [int(m.group(0)) for m in
                             re.finditer(r"(?<!\d)(?:19|20)\d{2}(?!\d)", url)]
                    if other and all(2000 <= y <= plan_year + 3 and y != plan_year
                                     for y in other):
                        score = max(0.0, score - 0.10)
            if score < SITEMAP_CANDIDATE_MIN:
                continue
            scored.append((round(score, 4), url, link.signals))
        # One healthy sitemap is plenty. Probing the remaining conventional
        # paths after a location has already answered just burns fetches on
        # /sitemap_index.xml, /sitemap1.xml and friends that mirror it.
        if found_any and scored:
            break
        if len(scored) >= enough:
            break

    scored.sort(key=lambda row: (-row[0], row[1]))
    out: List[Candidate] = []
    for score, url, signals in scored[:max(0, limit)]:
        out.append(Candidate(
            url=url, method="sitemap", prior=score,
            notes=f"sitemap({domain}) signals: " + ",".join(signals)))
    return out
