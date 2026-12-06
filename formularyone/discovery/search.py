"""Pluggable web-search backends for discovery tier 3.

Search turned out to be the *strongest* channel we have for payers whose own
site defeats a crawler: one query,
``UnitedHealthcare 2026 Medicare Part D formulary drug list PDF site:uhc.com``,
returned 8 genuine formulary URLs for the payer that answers our crawler with
403s and SPA bot protection. A search engine already crawled what we are
blocked from.

So the default is no longer "off". `DuckDuckGoBackend` needs no API key and is
selected automatically, while every keyed backend (Brave/Serper/Bing/Google
CSE) stays available for operators who want higher quality or higher volume.

Operators who must not make outbound search requests set
``FORMULARYONE_SEARCH=none`` (or ``search_enabled: false`` in
``config/settings.yaml``); `NoneBackend` then makes the tier a no-op.

Every backend returns the same `SearchResult` shape.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence
from urllib.parse import parse_qsl, quote_plus, unquote, urlparse

from pydantic import BaseModel

from ..config import Settings, get_settings
from ..http import Fetcher, OfflineError
from ..models import Candidate, Plan
from .crawler import is_document_url, normalize_url, score_link
from .registry import PayerRecipe

MAX_QUERIES_PER_PLAN = 6


class SearchResult(BaseModel):
    url: str
    title: Optional[str] = None
    snippet: Optional[str] = None
    rank: int = 0
    provider: str = "none"


class SearchBackend:
    """Interface. `available` gates whether the resolver even tries tier 3."""

    name = "none"

    def __init__(self, fetcher: Optional[Fetcher] = None,
                 settings: Optional[Settings] = None):
        self.fetcher = fetcher
        self.s = settings or (getattr(fetcher, "s", None) or get_settings())

    @property
    def available(self) -> bool:
        return False

    def search(self, query: str, count: int = 10) -> List[SearchResult]:
        return []

    # -- shared plumbing -----------------------------------------------------
    def _json(self, url: str, headers: Optional[Dict[str, str]] = None,
              method: str = "GET", data: Any = None) -> Optional[Any]:
        if self.fetcher is None:
            return None
        try:
            resp = self.fetcher.get(url, use_cache=True, method=method,
                                    headers=headers, data=data)
        except OfflineError:
            return None
        except Exception:
            return None
        if not resp.ok:
            return None
        try:
            return json.loads(resp.content.decode("utf-8", "replace"))
        except Exception:
            return None

    @staticmethod
    def _pack(items: Iterable[Dict[str, Any]], provider: str,
              url_key: str = "url", title_key: str = "title",
              snippet_key: str = "description") -> List[SearchResult]:
        out: List[SearchResult] = []
        for i, item in enumerate(items or []):
            url = item.get(url_key) or item.get("link") or item.get("href")
            if not url:
                continue
            out.append(SearchResult(
                url=url, title=item.get(title_key) or item.get("name"),
                snippet=item.get(snippet_key) or item.get("snippet"),
                rank=i, provider=provider))
        return out


class NoneBackend(SearchBackend):
    """Default. Explicitly does nothing so callers degrade instead of crash."""
    name = "none"


class BraveBackend(SearchBackend):
    name = "brave"
    endpoint = "https://api.search.brave.com/res/v1/web/search"

    @property
    def available(self) -> bool:
        return bool(self.s.search_api_key and self.fetcher is not None)

    def search(self, query: str, count: int = 10) -> List[SearchResult]:
        if not self.available:
            return []
        url = f"{self.endpoint}?q={quote_plus(query)}&count={max(1, min(count, 20))}"
        payload = self._json(url, headers={
            "Accept": "application/json",
            "X-Subscription-Token": self.s.search_api_key or ""})
        results = ((payload or {}).get("web") or {}).get("results") or []
        return self._pack(results, self.name)


class SerperBackend(SearchBackend):
    name = "serper"
    endpoint = "https://google.serper.dev/search"

    @property
    def available(self) -> bool:
        return bool(self.s.search_api_key and self.fetcher is not None)

    def search(self, query: str, count: int = 10) -> List[SearchResult]:
        if not self.available:
            return []
        payload = self._json(
            self.endpoint, method="POST",
            headers={"X-API-KEY": self.s.search_api_key or "",
                     "Content-Type": "application/json"},
            data=json.dumps({"q": query, "num": max(1, min(count, 20))}))
        results = (payload or {}).get("organic") or []
        return self._pack(results, self.name, url_key="link", snippet_key="snippet")


class BingBackend(SearchBackend):
    name = "bing"
    endpoint = "https://api.bing.microsoft.com/v7.0/search"

    @property
    def available(self) -> bool:
        return bool(self.s.search_api_key and self.fetcher is not None)

    def search(self, query: str, count: int = 10) -> List[SearchResult]:
        if not self.available:
            return []
        url = f"{self.endpoint}?q={quote_plus(query)}&count={max(1, min(count, 50))}"
        payload = self._json(url, headers={
            "Ocp-Apim-Subscription-Key": self.s.search_api_key or ""})
        results = ((payload or {}).get("webPages") or {}).get("value") or []
        return self._pack(results, self.name, url_key="url", snippet_key="snippet")


class GoogleCSEBackend(SearchBackend):
    name = "google_cse"
    endpoint = "https://www.googleapis.com/customsearch/v1"

    @property
    def cx(self) -> Optional[str]:
        import os
        return os.getenv("FORMULARYONE_SEARCH_CX") or self.s.extra.get("search_cx")

    @property
    def available(self) -> bool:
        return bool(self.s.search_api_key and self.cx and self.fetcher is not None)

    def search(self, query: str, count: int = 10) -> List[SearchResult]:
        if not self.available:
            return []
        url = (f"{self.endpoint}?key={quote_plus(self.s.search_api_key or '')}"
               f"&cx={quote_plus(self.cx or '')}&q={quote_plus(query)}"
               f"&num={max(1, min(count, 10))}")
        payload = self._json(url)
        results = (payload or {}).get("items") or []
        return self._pack(results, self.name, url_key="link", snippet_key="snippet")



class DuckDuckGoBackend(SearchBackend):
    """DuckDuckGo's no-JavaScript HTML endpoint. No API key, no account.

    This is the backend that makes tier 3 real: the keyed backends all sit
    behind a credential nobody has configured, so before this existed the
    search tier never ran once in production.

    Being a good citizen is not optional here:
      * exactly one request per query, through the shared `Fetcher`, so its
        per-host delay, concurrency cap and on-disk cache all apply (a repeated
        query costs zero requests);
      * `Fetcher` honours robots.txt. If DuckDuckGo disallows this path for our
        UA the fetch is refused upstream and this backend simply returns no
        results -- the tier degrades to nothing rather than sneaking past.
      * every parse is defensive: DuckDuckGo's markup is not an API and will
        change, and a markup change must cost us results, never an exception.
    """

    name = "duckduckgo"
    endpoint = "https://html.duckduckgo.com/html/"

    @property
    def available(self) -> bool:
        return self.fetcher is not None

    # -- fetching ------------------------------------------------------------
    def _html(self, query: str) -> Optional[str]:
        if self.fetcher is None:
            return None
        url = f"{self.endpoint}?q={quote_plus(query)}"
        try:
            resp = self.fetcher.get(url, use_cache=True, headers={
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.9",
            })
        except OfflineError:
            return None
        except Exception:
            return None
        if resp is None or not resp.ok:
            return None
        try:
            return resp.text
        except Exception:
            return None

    # -- parsing -------------------------------------------------------------
    @staticmethod
    def _unwrap(href: str) -> Optional[str]:
        """DuckDuckGo wraps results as /l/?uddg=<percent-encoded target>."""
        if not href:
            return None
        href = href.strip()
        if href.startswith("//"):
            href = "https:" + href
        low = href.lower()
        if "uddg=" in low:
            try:
                query = urlparse(href).query
                target = dict(parse_qsl(query)).get("uddg")
                if target:
                    href = unquote(target)
                    low = href.lower()
            except Exception:
                return None
        if not low.startswith(("http://", "https://")):
            return None
        host = (urlparse(href).netloc or "").lower()
        if "duckduckgo.com" in host or not host:
            return None
        return href

    @classmethod
    def parse_results(cls, html: str, provider: str = "duckduckgo") -> List[SearchResult]:
        """Extract (url, title, snippet) triples from a results page.

        Tolerates the two markups DuckDuckGo serves (direct hrefs and
        /l/?uddg= redirects) and returns [] for empty or unrecognised HTML.
        """
        if not html:
            return []
        try:
            from bs4 import BeautifulSoup
        except Exception:  # pragma: no cover - bs4 is a hard dep
            return []
        try:
            soup = BeautifulSoup(html, "lxml")
        except Exception:
            try:
                soup = BeautifulSoup(html, "html.parser")
            except Exception:
                return []

        out: List[SearchResult] = []
        seen: set = set()

        def push(url: Optional[str], title: str, snippet: str) -> None:
            if not url or url in seen:
                return
            seen.add(url)
            out.append(SearchResult(
                url=url, title=(title or "").strip() or None,
                snippet=(snippet or "").strip() or None,
                rank=len(out), provider=provider))

        # Preferred path: one result block at a time, so title/snippet stay
        # attached to their URL.
        blocks = soup.select("div.result, div.web-result, div.results_links")
        for block in blocks:
            try:
                anchor = block.select_one("a.result__a") or block.select_one("a[href]")
                if anchor is None:
                    continue
                url = cls._unwrap(anchor.get("href") or "")
                snippet_tag = block.select_one(".result__snippet")
                push(url, anchor.get_text(" ", strip=True),
                     snippet_tag.get_text(" ", strip=True) if snippet_tag else "")
            except Exception:
                continue

        # Fallback for a changed layout: any anchor that unwraps to an
        # off-DuckDuckGo http(s) URL. Costs nothing when the path above worked.
        if not out:
            for anchor in soup.find_all("a", href=True):
                try:
                    classes = " ".join(anchor.get("class") or [])
                    if "result__a" not in classes and "uddg=" not in (anchor.get("href") or ""):
                        continue
                    push(cls._unwrap(anchor.get("href") or ""),
                         anchor.get_text(" ", strip=True), "")
                except Exception:
                    continue
        return out

    def search(self, query: str, count: int = 10) -> List[SearchResult]:
        if not self.available:
            return []
        html = self._html(query)
        if not html:
            return []
        try:
            results = self.parse_results(html, self.name)
        except Exception:
            return []
        return results[:max(1, count)]


BACKENDS: Dict[str, type] = {
    "none": NoneBackend,
    "duckduckgo": DuckDuckGoBackend,
    "ddg": DuckDuckGoBackend,
    "brave": BraveBackend,
    "serper": SerperBackend,
    "bing": BingBackend,
    "google_cse": GoogleCSEBackend,
}


DEFAULT_KEYLESS_BACKEND = "duckduckgo"


def resolve_provider_name(settings: Optional[Settings] = None,
                          provider: Optional[str] = None) -> str:
    """Turn the configured provider into a concrete backend name.

    `auto` (the default, i.e. FORMULARYONE_SEARCH unset) means "use the
    keyless backend so the tier actually runs", unless `search_enabled` has
    been turned off -- the single switch an operator flips to stop all
    outbound search traffic. An explicit FORMULARYONE_SEARCH always wins, so
    `FORMULARYONE_SEARCH=none` disables search regardless.
    """
    settings = settings or get_settings()
    name = (provider or settings.search_provider or "auto").strip().lower()
    if name in ("", "auto", "default"):
        name = (DEFAULT_KEYLESS_BACKEND
                if getattr(settings, "search_enabled", True) else "none")
    return name


def get_backend(settings: Optional[Settings] = None,
                fetcher: Optional[Fetcher] = None,
                provider: Optional[str] = None) -> SearchBackend:
    settings = settings or get_settings()
    name = resolve_provider_name(settings, provider)
    cls = BACKENDS.get(name, NoneBackend)
    return cls(fetcher=fetcher, settings=settings)


# --------------------------------------------------------------------------
# Query construction
# --------------------------------------------------------------------------
def _clean_plan_name(plan: Plan) -> str:
    name = plan.plan_name or ""
    # strip the embedded contract-plan-segment id and the plan type suffix
    name = re.sub(r"[-–]?\s*[HRSE]\d{4}[-\s]?\d{3}([-\s]?\d{3})?", " ", name, flags=re.I)
    name = re.sub(r"\b(HMO|PPO|PDP|POS|HMO-POS|SNP|C-SNP|D-SNP|I-SNP)\b", " ", name, flags=re.I)
    return " ".join(name.split())


# How a line of business is spelled in the phrases payers and search engines
# actually use. `site:` + these words is what returned 8 genuine UHC formulary
# URLs in the live check.
LOB_PHRASE: Dict[str, str] = {
    "medicare_advantage": "Medicare Advantage Part D",
    "medicare_pdp": "Medicare Part D",
    "aca_individual": "individual marketplace",
    "medicaid": "Medicaid preferred drug list",
    "commercial_group": "employer group",
    "other": "",
}


def build_queries(plan: Plan, payer: Optional[PayerRecipe] = None,
                  limit: int = MAX_QUERIES_PER_PLAN) -> List[str]:
    """Cheapest, most specific queries first.

    The tail of the ladder is deliberately payer-level rather than plan-level:
    a payer that blocks our crawler usually publishes one comprehensive drug
    list per LOB, and the payer+year+LOB query is the one that was verified
    live to return real formulary PDFs.
    """
    year = plan.key.plan_year
    cp = plan.key.medicare_contract_plan()
    domain = (payer.domains[0] if payer and payer.domains else None)
    site = f"site:{domain} " if domain else ""
    name = _clean_plan_name(plan)
    payer_name = (payer.name if payer else plan.payer_name) or ""
    states = sorted({g.state_code for g in plan.geo if g.state_code})
    state = states[0] if states else (plan.key.state_code or "")

    queries: List[str] = []

    def add(q: str) -> None:
        q = " ".join(q.split())
        if q and q not in queries:
            queries.append(q)

    if cp:
        add(f"{site}{cp} formulary {year} filetype:pdf")
        add(f'{site}"{cp}" comprehensive formulary {year}')
    if name:
        add(f"{site}{name} {year} formulary filetype:pdf")
    if plan.formulary_id:
        add(f"{site}formulary {plan.formulary_id} {year} filetype:pdf")
    if plan.key.lob == "aca_individual" and plan.key.hios_plan_id:
        add(f"{site}{plan.key.hios_plan_id} drug list {year} filetype:pdf")
    if plan.key.lob == "medicaid":
        add(f"{payer_name} {state} medicaid preferred drug list {year} filetype:pdf")
    add(f"{site}{year} comprehensive formulary filetype:pdf")

    # Payer-level fallbacks. `site:` is a suffix here because that is the exact
    # shape proven live:
    #   UnitedHealthcare 2026 Medicare Part D formulary drug list PDF site:uhc.com
    lob_phrase = LOB_PHRASE.get(plan.key.lob, "")
    site_suffix = f" site:{domain}" if domain else ""
    if payer_name:
        add(f"{payer_name} {year} {lob_phrase} formulary drug list PDF{site_suffix}")
        add(f"{payer_name} {year} {lob_phrase} formulary drug list "
            f"filetype:pdf{site_suffix}")
    if not domain:
        add(f"{payer_name} {name} {year} formulary pdf")
    return queries[:limit]


def search_candidates(plan: Plan, payer: Optional[PayerRecipe] = None,
                      backend: Optional[SearchBackend] = None,
                      settings: Optional[Settings] = None,
                      fetcher: Optional[Fetcher] = None,
                      per_query: int = 10,
                      max_candidates: int = 25) -> List[Candidate]:
    """Run the query ladder and turn hits into scored candidates.

    Results are filtered to the payer's own hosts when a recipe is known:
    a third-party aggregator's copy of a formulary is not authoritative.
    """
    backend = backend or get_backend(settings, fetcher)
    if not backend.available:
        return []
    seen: Dict[str, Candidate] = {}
    for query in build_queries(plan, payer):
        try:
            results = backend.search(query, count=per_query)
        except Exception:
            continue
        for result in results:
            url = result.url
            if payer is not None and not payer.host_allowed(url):
                continue
            if not urlparse(url).scheme.startswith("http"):
                continue
            norm = normalize_url(url)
            if norm in seen:
                continue
            anchor = result.title or ""
            scored = score_link(url, f"{anchor} {result.snippet or ''}", plan, payer)
            prior = scored.score
            if is_document_url(url):
                prior = min(1.0, prior + 0.05)
            prior = max(0.0, prior - 0.01 * result.rank)
            seen[norm] = Candidate(
                url=url, method="web_search", anchor_text=anchor or None,
                prior=round(prior, 4),
                notes=f"{backend.name} q={query!r} signals: " + ",".join(scored.signals),
            )
        if len(seen) >= max_candidates:
            break
    return sorted(seen.values(), key=lambda c: -c.prior)[:max_candidates]
