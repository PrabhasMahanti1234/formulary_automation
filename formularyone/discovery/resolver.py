"""Tiered orchestration: turn a `Plan` into a verified formulary document.

Six tiers, tried cheapest first, stopping the moment verification clears
`settings.verify_threshold`:

  0 structured_source  a URL already attached to the plan in the DB
  1 payer_adapter      a YAML recipe: doc_url_template / seeds
  - sibling_document   a URL already verified for a sibling plan of the same
                       payer + year, plus near-miss variants of it. This is
                       what makes 50k plans affordable: one crawl per payer,
                       not one per plan.
  2 sitemap            the payer's own machine-readable index of its own site
  3 site_crawl         bounded best-first crawl of the payer's own hosts
  4 web_search         a search backend (keyless DuckDuckGo by default)
  5 browser_agent      Playwright, for ZIP-gated / JS plan pickers (opt-in)

`sitemap` sits above `site_crawl` deliberately: it costs one or two fetches
against a file the payer regenerates on every deploy, so it is both cheaper
than a crawl and immune to the seed rot that broke 36 of 55 payers in the
ZIP-10001 validation. It needs no seed URL at all -- only a domain.

Two more things keep this working when the hand-written seeds do not:

  * **Self-healing seeds** (`seedstore`). Whatever page a verified document was
    found on is remembered and tried first next time; a seed that 404s three
    times is retired. The seed list repairs itself instead of decaying.
  * **Bot-block fallback.** A 403/406/429 is a CDN refusing *us*, not a missing
    document. Such a candidate is retried once through a real browser context
    (cookies + browser UA) when Playwright is available, and just recorded when
    it is not.

Everything here is idempotent: `resolve` short-circuits on an already-verified
link unless `force=True`, and all writes are upserts.
"""
from __future__ import annotations

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from ..config import Settings, get_settings
from ..deadline import Deadline
from ..db import Store
from ..http import Fetcher, OfflineError, Response, is_blocked
from ..models import (
    Candidate, DiscoveryMethod, FormularyDocument, Plan, PlanDocumentLink,
    Verification, slugify,
)
from .crawler import (
    CrawlStats, SiteCrawler, doc_kind_for_url, is_document_url, normalize_url,
    score_link,
)
from .registry import PayerRecipe, PayerRegistry, get_registry, synthetic_recipe
from .search import SearchBackend, get_backend, search_candidates
from .seedstore import SeedStore, get_seed_store
from .sitemap import find_formulary_urls
from .verify import verify_document

UTC = timezone.utc

DEFAULT_TIERS: List[str] = [
    "structured_source",   # tier 0
    "payer_adapter",       # tier 1
    "sibling_document",    # cheap reuse before any crawling
    "sitemap",             # tier 2: current URLs, no seeds, ~2 fetches
    "site_crawl",          # tier 3
    "web_search",          # tier 4
    "browser_agent",       # tier 5
]

# Sitemaps are cheap but wide; cap how many of a payer's domains we probe.
SITEMAP_MAX_DOMAINS = 2
SITEMAP_CANDIDATE_LIMIT = 40

# How many candidates a single tier may cost us in fetches.
MAX_CANDIDATES_PER_TIER = 12
# Stop early once a candidate is comfortably above threshold.
EXCELLENT = 0.85
# How many per-candidate failure reasons to carry back when nothing resolved.
MAX_REASONS = 6


class ResolveResult(BaseModel):
    plan_uid: str
    document: Optional[FormularyDocument] = None
    verification: Verification = Field(default_factory=Verification)
    method: Optional[DiscoveryMethod] = None
    candidates_considered: int = 0
    tiers_tried: List[str] = Field(default_factory=list)
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        return bool(self.document and self.verification.verified)


def _now() -> datetime:
    return datetime.now(UTC)


def _payer_key(plan: Plan, payer: Optional[PayerRecipe] = None) -> str:
    """The id the seed store files a payer under."""
    if payer is not None and payer.payer_id:
        return payer.payer_id
    return plan.payer_id or slugify(plan.payer_name or "")


def _year_swap(url: str, from_year: Optional[int], to_year: int) -> List[str]:
    out = []
    if from_year and from_year != to_year:
        out.append(url.replace(str(from_year), str(to_year)))
        out.append(url.replace(str(from_year)[-2:], str(to_year)[-2:]))
    return out


def sibling_url_variants(url: str, source_plan_key: Dict[str, Any],
                         plan: Plan, limit: int = 6) -> List[str]:
    """The same URL, then plausible near misses of it for another plan.

    Payers name documents from a small vocabulary -- year, contract, PBP -- so
    swapping those tokens finds a sibling's document far more cheaply than
    re-crawling the site.
    """
    out: List[str] = [url]
    year_from = source_plan_key.get("plan_year")
    year_to = plan.key.plan_year
    for variant in _year_swap(url, year_from, year_to):
        if variant not in out:
            out.append(variant)

    src_contract = (source_plan_key.get("contract_id") or "").upper()
    src_plan_id = str(source_plan_key.get("plan_id") or "").zfill(3)
    dst_contract = (plan.key.contract_id or "").upper()
    dst_plan_id = str(plan.key.plan_id or "").zfill(3)

    base = list(out)
    if src_contract and dst_contract and src_contract != dst_contract:
        for candidate in base:
            for form in (src_contract, src_contract.lower()):
                if form in candidate:
                    swapped = candidate.replace(
                        form, dst_contract if form.isupper() else dst_contract.lower())
                    if swapped not in out:
                        out.append(swapped)
    if src_plan_id and dst_plan_id and src_plan_id != dst_plan_id:
        for candidate in list(out):
            for sep in ("-", "_", ""):
                token = f"{src_contract}{sep}{src_plan_id}"
                if token and token.lower() in candidate.lower():
                    swapped = re.sub(re.escape(token),
                                     f"{dst_contract}{sep}{dst_plan_id}",
                                     candidate, flags=re.I)
                    if swapped not in out:
                        out.append(swapped)
    return out[:limit]


class FormularyResolver:
    """Resolve plans to verified formulary documents, cheapest tier first."""

    def __init__(self, store: Store, fetcher: Fetcher,
                 settings: Optional[Settings] = None,
                 registry: Optional[PayerRegistry] = None,
                 llm: Optional[Any] = None,
                 search_backend: Optional[SearchBackend] = None,
                 seed_store: Optional[SeedStore] = None,
                 deadline: Optional["Deadline"] = None) -> None:
        self.store = store
        self.fetcher = fetcher
        # The run's wall clock. Without it the tier ladder is unbounded:
        # seven tiers x 12 candidates x a 45s fetch timeout is measured in
        # hours, and a single synthetic plan (--no-roster) walks the whole
        # ladder with nothing to stop it.
        self.deadline = deadline or Deadline(None, name="resolver")
        self.s = settings or getattr(fetcher, "s", None) or get_settings()
        self.registry = registry if registry is not None else get_registry()
        self.llm = llm
        self.crawler = SiteCrawler(fetcher, self.s)
        self.search = search_backend if search_backend is not None else \
            get_backend(self.s, fetcher)
        self.seeds = (seed_store if seed_store is not None
                      else get_seed_store(settings=self.s))
        self._doc_cache: Dict[str, Optional[Tuple[bytes, str, str]]] = {}
        # Every bot-mitigation vendor that refused us, so the caller can
        # report BLOCKED instead of the misleading "no formulary found".
        self.botwalls: List[Any] = []
        self._lock = threading.Lock()
        # Playwright's sync API is per-thread, so the unblock session is too.
        # `_browser_all` additionally tracks every session opened by any worker
        # thread, so `close()` can reclaim them -- a leaked Chromium per thread
        # is not acceptable in a 50k-plan run.
        self._browser_local = threading.local()
        self._browser_all: List[Any] = []
        self._browser_disabled = False
        self.stats: Dict[str, int] = {}

    # ------------------------------------------------------------------ API
    def resolve(self, plan: Plan, tiers: Optional[List[str]] = None,
                force: bool = False) -> ResolveResult:
        plan_uid = plan.uid()
        result = ResolveResult(plan_uid=plan_uid)
        tiers = list(tiers) if tiers else list(DEFAULT_TIERS)

        if not force:
            cached = self._cached_result(plan)
            if cached is not None:
                return cached

        payer = self.registry.for_plan(plan) or synthetic_recipe(plan)

        best_doc: Optional[FormularyDocument] = None
        best_ver = Verification()
        best_method: Optional[DiscoveryMethod] = None
        failures: List[str] = []

        try:
            for tier in tiers:
                producer = getattr(self, f"_tier_{tier}", None)
                if producer is None:
                    continue
                if self.deadline.expired:
                    # Stop at a tier boundary rather than mid-fetch: whatever
                    # the earlier tiers found is already in `best_doc` and is
                    # about to be written.
                    failures.append(
                        f"time budget spent after {len(result.tiers_tried)} "
                        f"tier(s); {tier} and later were not tried")
                    break
                result.tiers_tried.append(tier)
                try:
                    candidates = producer(plan, payer) or []
                except OfflineError as exc:
                    result.error = str(exc)
                    candidates = []
                except Exception as exc:  # a broken tier must not kill the run
                    result.error = f"{tier}: {type(exc).__name__}: {exc}"
                    candidates = []
                if not candidates:
                    continue
                candidates = self._dedupe(candidates)[:MAX_CANDIDATES_PER_TIER]
                for cand in candidates:
                    if self.deadline.expired:
                        failures.append("time budget spent while checking "
                                        f"{tier} candidates")
                        break
                    result.candidates_considered += 1
                    doc, ver = self._evaluate(plan, cand, payer)
                    if doc is None:
                        # Keep WHY. "Every candidate 403'd" and "we found
                        # nothing to try" are the same empty result to a
                        # caller unless the reasons survive, and telling those
                        # two apart is the whole point of the block detection.
                        failures.extend(ver.reasons)
                        continue
                    if ver.confidence > best_ver.confidence:
                        best_doc, best_ver, best_method = doc, ver, cand.method
                    if ver.verified and ver.confidence >= EXCELLENT:
                        break
                if best_ver.verified:
                    break
        except Exception as exc:  # pragma: no cover - defensive
            result.error = f"{type(exc).__name__}: {exc}"

        if best_doc is None and failures:
            # Nothing was fetchable at all -- report the reasons rather than a
            # bare "not found", which is what made 36 blocked payers
            # indistinguishable from 36 payers with no formulary.
            best_ver = best_ver.model_copy(update={
                "reasons": (list(best_ver.reasons) + failures)[:MAX_REASONS]})

        result.document = best_doc
        result.verification = best_ver
        result.method = best_method
        if best_doc is not None:
            self._persist(plan, best_doc, best_ver, best_method or "site_crawl")
        return result

    def resolve_many(self, plans: List[Plan], workers: int = 8,
                     tiers: Optional[List[str]] = None,
                     force: bool = False) -> List[ResolveResult]:
        """Resolve a batch. Plans are grouped by (payer, year) and each group
        is processed on one worker so that the first crawl in a group feeds
        `sibling_document` for the rest instead of every plan crawling."""
        if not plans:
            return []
        groups: Dict[Tuple[str, int], List[Tuple[int, Plan]]] = {}
        for i, plan in enumerate(plans):
            groups.setdefault((plan.payer_id or "", plan.key.plan_year), []).append((i, plan))

        out: List[Optional[ResolveResult]] = [None] * len(plans)

        def run_group(group: List[Tuple[int, Plan]]) -> None:
            for idx, plan in group:
                try:
                    out[idx] = self.resolve(plan, tiers=tiers, force=force)
                except Exception as exc:  # pragma: no cover - defensive
                    out[idx] = ResolveResult(plan_uid=plan.uid(),
                                             error=f"{type(exc).__name__}: {exc}")

        workers = max(1, min(workers, len(groups)))
        if workers == 1:
            for group in groups.values():
                run_group(group)
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(run_group, list(groups.values())))
        return [r or ResolveResult(plan_uid=p.uid(), error="not resolved")
                for r, p in zip(out, plans)]

    def __del__(self) -> None:  # pragma: no cover - interpreter teardown
        try:
            self.close()
        except Exception:
            pass

    # ----------------------------------------------------------------- tiers
    def _tier_structured_source(self, plan: Plan, payer: PayerRecipe) -> List[Candidate]:
        """Tier 0: a document already linked to this plan by an upstream
        structured feed (ACA `FormularyURL`, a payer API, a manual load)."""
        out: List[Candidate] = []
        rows = self.store.query(
            """SELECT d.url AS url, d.final_url AS final_url, d.title AS title,
                      pd.method AS method, pd.confidence AS confidence
               FROM plan_documents pd JOIN documents d ON d.doc_id = pd.doc_id
               WHERE pd.plan_uid = ?
               ORDER BY pd.confidence DESC""", (plan.uid(),))
        for row in rows:
            url = row.get("url") or row.get("final_url")
            if not url:
                continue
            out.append(Candidate(url=url, method="structured_source",
                                 anchor_text=row.get("title"),
                                 prior=max(0.9, float(row.get("confidence") or 0.0)),
                                 notes=f"already linked (method={row.get('method')})"))
        # Structured feeds often ride along on the plan itself.
        for field in ("formulary_url", "FormularyURL", "drug_list_url",
                      "formulary_pdf", "DrugFormularyURL"):
            url = plan.attrs.get(field)
            if isinstance(url, str) and url.lower().startswith("http"):
                out.append(Candidate(url=url, method="structured_source",
                                     prior=0.9, notes=f"plan.attrs[{field}]"))
        return out

    def _tier_payer_adapter(self, plan: Plan, payer: PayerRecipe) -> List[Candidate]:
        """Tier 1: the YAML recipe. Direct URL templates first, then the
        payer's own seed pages treated as one-hop document sources."""
        out: List[Candidate] = []
        for url in payer.doc_urls(plan):
            out.append(Candidate(url=url, method="payer_adapter", prior=0.95,
                                 notes="doc_url_template"))
        # A seed that is itself a document (some payers link the PDF directly).
        for seed in payer.seeds:
            if is_document_url(seed):
                scored = score_link(seed, "", plan, payer)
                out.append(Candidate(url=seed, method="payer_adapter",
                                     prior=max(0.5, scored.score),
                                     notes="seed is a document"))
        return out

    def _tier_sibling_document(self, plan: Plan, payer: PayerRecipe) -> List[Candidate]:
        """Reuse a URL already verified for a sibling plan of the same payer
        and year, plus near-miss variants of it."""
        rows = self.store.query(
            """SELECT DISTINCT d.url AS url, d.title AS title,
                      p.contract_id AS contract_id, p.plan_id AS plan_id,
                      p.plan_year AS plan_year, pd.confidence AS confidence
               FROM plan_documents pd
               JOIN documents d ON d.doc_id = pd.doc_id
               JOIN plans p ON p.plan_uid = pd.plan_uid
               WHERE p.payer_id = ? AND p.plan_year = ? AND pd.confidence >= ?
                 AND pd.plan_uid <> ?
               ORDER BY pd.confidence DESC""",
            (plan.payer_id, plan.key.plan_year, self.s.verify_threshold, plan.uid()))
        out: List[Candidate] = []
        for row in rows[:6]:
            url = row.get("url")
            if not url:
                continue
            src = {"plan_year": row.get("plan_year"),
                   "contract_id": row.get("contract_id"),
                   "plan_id": row.get("plan_id")}
            for i, variant in enumerate(sibling_url_variants(url, src, plan)):
                out.append(Candidate(
                    url=variant, method="sibling_document",
                    anchor_text=row.get("title"),
                    prior=round(max(0.2, 0.9 - 0.08 * i), 3),
                    notes=("exact sibling url" if i == 0 else "sibling url variant")))
        return out

    def _tier_sitemap(self, plan: Plan, payer: PayerRecipe) -> List[Candidate]:
        """Tier 2: read the payer's own sitemap.

        This tier needs no seed URL -- only a domain -- which is exactly why it
        rescues a payer whose every configured seed has 404'd. A sitemap is
        regenerated whenever the site is rebuilt, so it lists the URLs that
        exist *today* rather than the ones someone wrote down last year.
        """
        out: List[Candidate] = []
        seen: set = set()
        domains = [d for d in payer.domains if d]
        if not domains:
            domains = [urlparse(s).netloc for s in payer.seeds[:2]]
        for domain in [d for d in domains if d][:SITEMAP_MAX_DOMAINS]:
            try:
                found = find_formulary_urls(
                    domain, self.fetcher, plan_year=plan.key.plan_year,
                    limit=SITEMAP_CANDIDATE_LIMIT, plan=plan, payer=payer)
            except OfflineError:
                continue
            except Exception:
                continue  # a broken sitemap is not a broken payer
            for cand in found:
                key = normalize_url(cand.url)
                if key and key not in seen:
                    seen.add(key)
                    out.append(cand)
        with self._lock:
            self.stats["sitemap_candidates"] = \
                self.stats.get("sitemap_candidates", 0) + len(out)
            if out:
                self.stats["sitemaps_read"] = self.stats.get("sitemaps_read", 0) + 1
        return sorted(out, key=lambda c: -c.prior)

    def _tier_site_crawl(self, plan: Plan, payer: PayerRecipe) -> List[Candidate]:
        """Tier 3: the workhorse. Bounded best-first crawl of payer hosts."""
        stats = CrawlStats()
        seeds = self._seeds_for(plan, payer)
        payer_id = payer.payer_id

        def watch(url: str, depth: int, resp: Response) -> None:
            # A seed the server says is gone is the failure mode this whole
            # change exists for: strike it so it eventually stops being tried.
            if depth == 0 and resp.missing:
                self.seeds.record_failure(payer_id, normalize_url(url) or url)

        cands = self.crawler.crawl(plan, payer, seeds=seeds, stats=stats,
                                   on_response=watch)
        with self._lock:
            self.stats["crawl_pages"] = self.stats.get("crawl_pages", 0) + stats.pages_fetched
            self.stats["crawls"] = self.stats.get("crawls", 0) + 1
        return cands

    def _tier_web_search(self, plan: Plan, payer: PayerRecipe) -> List[Candidate]:
        """Tier 4: a search engine already crawled what blocks us.

        Runs by default now -- the DuckDuckGo backend needs no API key. Set
        FORMULARYONE_SEARCH=none to make it a no-op again.
        """
        if self.search is None or not self.search.available:
            return []
        if not payer.hosts():
            # With no known host for this payer, `search_candidates` discards
            # every result it gets (a third-party aggregator's copy of a
            # formulary is not authoritative), so the queries would be pure
            # cost. Don't send them.
            return []
        return search_candidates(plan, payer, backend=self.search,
                                 settings=self.s, fetcher=self.fetcher)

    def _tier_browser_agent(self, plan: Plan, payer: PayerRecipe) -> List[Candidate]:
        """Tier 5: opt-in Playwright. Absent Playwright is not an error."""
        if not self.s.enable_browser:
            return []
        # The navigation agent (formularyone/agent) -- the same one the CLI
        # runs: form cascades, accordions, plan-picker sweeps, per-plan drill
        # down, and a reasoning trace. The older single-form BrowserAgent in
        # discovery/browser.py stays only as a fallback if it cannot load.
        via_agent = self._tier_navigation_agent(plan, payer)
        if via_agent is not None:
            return via_agent
        try:
            from .browser import BrowserAgent, BrowserUnavailable
        except Exception:
            return []
        zip_code = None
        for geo in plan.geo:
            zip_code = plan.attrs.get("zip5") or plan.attrs.get("zip")
            break
        zip_code = zip_code or plan.attrs.get("zip5")
        agent = BrowserAgent(settings=self.s)
        out: List[Candidate] = []
        for seed in self._seeds_for(plan, payer)[:2]:
            try:
                out.extend(agent.find_formulary_links(
                    seed, zip_code=zip_code, plan_hint=plan.plan_name))
            except BrowserUnavailable:
                return out  # degrade quietly: the tier simply contributes nothing
            except Exception:
                continue
        return out

    def _tier_navigation_agent(self, plan: Plan,
                               payer: PayerRecipe) -> Optional[List[Candidate]]:
        """Tier 5 via `agent.run.discover_with_browser`, scoped to this plan.

        Returns None when the agent itself is unavailable (so the caller can
        fall back), or the candidate list -- possibly empty -- when it ran.
        """
        try:
            from ..agent.run import discover_with_browser
        except Exception:  # noqa: BLE001
            return None
        zip5 = plan.attrs.get("zip5") or plan.attrs.get("zip")
        geo = {}
        for g in plan.geo:
            geo = {"state_code": g.state_code, "county_fips": g.county_fips,
                   "county_name": g.county_name}
            break
        token = None
        if plan.key.contract_id and plan.key.plan_id:
            token = f"{plan.key.contract_id}-{str(plan.key.plan_id).zfill(3)}"
        try:
            found = discover_with_browser(
                payer, int(plan.key.plan_year or self.s.plan_year), zip5=zip5,
                settings=self.s, llm=None, deadline=getattr(self, "deadline", None),
                geo=geo, expected_plans=[token] if token else None,
                expected_names={token: plan.plan_name or ""} if token else None,
                want_plans=bool(zip5), download=False)
        except Exception:  # noqa: BLE001
            return None
        if found.errors and not found.docs and any(
                "playwright" in e.lower() or "chromium" in e.lower() for e in found.errors):
            return None
        out: List[Candidate] = []
        for doc in found.docs:
            mine = bool(token) and token in ([f"{doc.contract_id}-{doc.plan_id}"]
                                             + list(doc.also_for))
            out.append(Candidate(
                url=doc.url, method="browser_agent", anchor_text=doc.label,
                prior=min(0.95, doc.score + (0.2 if mine else 0.0)),
                notes=("found on this plan's own page" if mine
                       else "site-wide drug list document")))
        return out

    # --------------------------------------------------------------- helpers
    def _seeds_for(self, plan: Plan, payer: PayerRecipe) -> List[str]:
        """Where to start crawling, most trustworthy source first.

        Order matters more than the ranking below:

        1. **Learned seeds** -- pages that actually produced a verified
           document on a previous run. These are the only entries backed by
           evidence rather than by someone's memory of the site.
        2. **YAML seeds that are not dead** -- the curated hints, minus any
           that have 404'd three times. A retired seed is never retried.
        3. **The payer's homepage**, one per domain. This is the safety net
           that makes the 36-BROKEN case recoverable: `https://{domain}/`
           essentially never 404s, and it is the reliable entry point into the
           site's own navigation, so the crawler can find today's drug-list
           page even when every hand-written deep link has rotted away.

        Within the YAML tier, seeds whose path matches the plan's state
        (HCSC-style multi-state payers) and line of business come first.
        """
        payer_id = payer.payer_id
        learned = [u for u in self.seeds.get(payer_id) if u]
        seeds = [u for u in payer.seeds
                 if u and not self.seeds.is_dead(payer_id, normalize_url(u) or u)]
        homepages = [f"https://{d.strip().lstrip('.')}/"
                     for d in payer.domains if d and d.strip()]
        states = {g.state_code.lower() for g in plan.geo if g.state_code}
        if plan.key.state_code:
            states.add(plan.key.state_code.lower())
        medicare = plan.key.lob.startswith("medicare")

        def rank(url: str) -> float:
            low = url.lower()
            score = 0.0
            if states and any(re.search(rf"[/.\-]{st}[/.\-]", low) or
                              f"bcbs{st}" in low or f"/{st}/" in low for st in states):
                score += 2.0
            if medicare and "medicare" in low:
                score += 1.0
            if not medicare and "medicare" in low:
                score -= 0.5
            if re.search(r"drug|formular|pharmac", low):
                score += 0.5
            return -score

        ordered = learned + sorted(seeds, key=rank) + homepages
        out: List[str] = []
        seen: set = set()
        for url in ordered:
            key = normalize_url(url)
            if key and key not in seen:
                seen.add(key)
                out.append(url)
        return out

    @staticmethod
    def _dedupe(candidates: Iterable[Candidate]) -> List[Candidate]:
        best: Dict[str, Candidate] = {}
        for cand in candidates:
            key = normalize_url(cand.url)
            if not key:
                continue
            current = best.get(key)
            if current is None or cand.prior > current.prior:
                best[key] = cand
        return sorted(best.values(), key=lambda c: -c.prior)

    def _note_reach(self, resp: Optional[Response]) -> None:
        """Record that this payer's site actually served us something.

        ``crawl_pages`` alone is not a sufficient record of reach, and that
        gap is what let the BLOCKED misdiagnosis survive its own fix. The
        round-4b repair keyed "were we refused?" on pages fetched by the
        *crawler* -- but the payers it was written for are precisely the ones
        whose verified seeds are direct document URLs, frequently on an
        ``extra_hosts`` domain. Those are fetched here in ``_evaluate`` and
        never touch the crawl tier at all, so a run could download a payer's
        formulary PDF successfully, meet one incidental 403 on some other
        asset, and still report ``BLOCKED`` with ``pages_reached == 0``.

        Any non-refused response from this payer is proof we were not walled
        out, whatever a single asset did. Counted separately from
        ``crawl_pages`` so the two kinds of evidence stay legible in
        ``run_status.json``.
        """
        if resp is None or not getattr(resp, "ok", False):
            return
        with self._lock:
            self.stats["pages_ok"] = self.stats.get("pages_ok", 0) + 1

    def _fetch(self, url: str) -> Optional[Response]:
        try:
            # One fetch must never be able to outlive the run that owns it.
            # The 45s default is right for a 2GB CMS download and absurd for
            # the 30th candidate URL of a payer we have 20s left for.
            timeout = self.deadline.seconds(self.s.request_timeout, floor=5.0,
                                            fraction=0.5)
            if timeout < self.s.request_timeout:
                return self.fetcher.get(url, timeout=timeout)
            return self.fetcher.get(url)
        except OfflineError:
            return None
        except Exception:
            return None

    # -- bot-block fallback --------------------------------------------------
    def _browser_session(self) -> Optional[Any]:
        """A lazily-created, per-thread browser session, or None.

        Never required. If Playwright or Chromium is missing we set a flag and
        stop asking, so a machine without a browser pays one failed import for
        the whole run instead of one per blocked URL.
        """
        if self._browser_disabled or self.s.offline:
            return None
        session = getattr(self._browser_local, "session", None)
        if session is not None:
            return session
        try:
            from ..agent.browser_session import BrowserSession, BrowserUnavailable
        except Exception:
            self._browser_disabled = True
            return None
        try:
            session = BrowserSession(settings=self.s, headless=True).start()
        except BrowserUnavailable:
            self._browser_disabled = True
            return None
        except Exception:
            self._browser_disabled = True
            return None
        self._browser_local.session = session
        with self._lock:
            self._browser_all.append(session)
        return session

    def _browser_fetch(self, url: str) -> Optional[Response]:
        """Retry ONE blocked URL through a real browser context.

        `BrowserSession.fetch_bytes` issues the request from inside Chromium,
        so the CDN sees browser headers and whatever cookies the session
        already holds -- which is the difference between a 403 and the PDF for
        the majority of the payers that appeared "broken".
        """
        session = self._browser_session()
        if session is None:
            return None
        try:
            body = session.fetch_bytes(url)
        except Exception:
            return None
        if not body:
            return None
        ctype = "application/pdf" if body[:5] == b"%PDF-" else "text/html"
        return Response(url, url, 200, body, {"content-type": ctype},
                        error=None)

    def close(self) -> None:
        """Release every browser session this resolver opened.

        Best-effort by design: Playwright objects belong to the thread that
        made them, so closing from another thread can fail -- and a failure to
        close must not be the thing that breaks a completed run.
        """
        with self._lock:
            sessions, self._browser_all = list(self._browser_all), []
        for session in sessions:
            try:
                session.close()
            except Exception:
                pass
        self._browser_local.session = None

    def __enter__(self) -> "FormularyResolver":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def _evaluate(self, plan: Plan, cand: Candidate,
                  payer: Optional[PayerRecipe] = None
                  ) -> Tuple[Optional[FormularyDocument], Verification]:
        """Fetch a candidate once, verify it, and build its document row."""
        resp = self._fetch(cand.url)
        self._note_reach(resp)

        # A 403/406/429 is the CDN refusing *us*, not the payer withdrawing the
        # document. Retry that one URL through a browser before believing it.
        if is_blocked(resp):
            with self._lock:
                self.stats["blocked"] = self.stats.get("blocked", 0) + 1
                wall = resp.botwall if resp is not None else None
                if wall and not any(w.vendor == wall.vendor for w in self.botwalls):
                    self.botwalls.append(wall)
            unblocked = self._browser_fetch(cand.url)
            if unblocked is not None and unblocked.ok:
                with self._lock:
                    self.stats["unblocked_via_browser"] = \
                        self.stats.get("unblocked_via_browser", 0) + 1
                resp = unblocked
                self._note_reach(resp)

        if resp is not None and resp.missing and payer is not None:
            # A configured seed that is served as a document (some payers link
            # the PDF straight from YAML) and is now gone: strike it here,
            # since the crawler never sees it.
            if any(normalize_url(seed) == normalize_url(cand.url)
                   for seed in payer.seeds):
                self.seeds.record_failure(_payer_key(plan, payer),
                                          normalize_url(cand.url) or cand.url)

        if resp is None or not resp.ok:
            blocked_note = " (blocked by the site's bot protection; a browser " \
                           "session was unavailable or also refused)" \
                           if is_blocked(resp) else ""
            return None, Verification(
                verified=False, confidence=0.0,
                reasons=[f"fetch failed for {cand.url}"
                         + (f": HTTP {resp.status}" if resp is not None and resp.status else "")
                         + (f": {resp.error}" if resp is not None and resp.error else "")
                         + blocked_note])
        kind = resp.guess_kind()
        if kind == "unknown":
            kind = doc_kind_for_url(cand.url)
        ver = verify_document(plan, resp.content, url=resp.final_url or cand.url,
                              kind=kind, settings=self.s, title=cand.anchor_text)
        page_count = None
        if kind == "pdf":
            from .verify import pdf_pages_text
            _, page_count = pdf_pages_text(resp.content, max_pages=1)
            page_count = page_count or None
        doc = FormularyDocument(
            doc_id=resp.sha256 if resp.content else FormularyDocument.id_for_url(cand.url),
            url=cand.url,
            final_url=resp.final_url or cand.url,
            kind=kind,
            payer_id=plan.payer_id,
            plan_year=plan.key.plan_year,
            title=cand.anchor_text,
            byte_size=len(resp.content),
            page_count=page_count,
            sha256=resp.sha256,
            fetched_at=_now(),
            http_status=resp.status,
        )
        if ver.verified and cand.referrer:
            # Remember the PAGE this document was found on, not the PDF: the
            # entry point is what we need next year, and it is what keeps
            # working when the document's filename changes.
            # Canonicalised, so `?utm_source=...` variants of one page do not
            # each burn a slot in the store's twelve.
            self.seeds.record_success(_payer_key(plan, payer),
                                      normalize_url(cand.referrer) or cand.referrer)
        return doc, ver

    def _persist(self, plan: Plan, doc: FormularyDocument, ver: Verification,
                 method: DiscoveryMethod) -> None:
        self.store.upsert_document(doc)
        self.store.link_plan_document(PlanDocumentLink(
            plan_uid=plan.uid(), doc_id=doc.doc_id, method=method,
            confidence=ver.confidence, verification=ver,
            is_primary=True, discovered_at=_now()))

    def _cached_result(self, plan: Plan) -> Optional[ResolveResult]:
        """Return an already-verified link without touching the network."""
        row = self.store.one(
            """SELECT d.*, pd.method AS link_method, pd.confidence AS link_confidence,
                      pd.verification AS link_verification
               FROM plan_documents pd JOIN documents d ON d.doc_id = pd.doc_id
               WHERE pd.plan_uid = ? AND pd.confidence >= ?
               ORDER BY pd.is_primary DESC, pd.confidence DESC LIMIT 1""",
            (plan.uid(), self.s.verify_threshold))
        if not row:
            return None
        try:
            ver = Verification.model_validate(json.loads(row.get("link_verification") or "{}"))
        except Exception:
            ver = Verification(verified=True, confidence=float(row.get("link_confidence") or 0.0))
        if not ver.verified:
            return None
        doc = FormularyDocument(
            doc_id=row["doc_id"], url=row["url"], final_url=row.get("final_url"),
            kind=row.get("kind") or "unknown", payer_id=row.get("payer_id"),
            plan_year=row.get("plan_year"), title=row.get("title"),
            byte_size=row.get("byte_size"), page_count=row.get("page_count"),
            sha256=row.get("sha256"), http_status=row.get("http_status"))
        return ResolveResult(
            plan_uid=plan.uid(), document=doc, verification=ver,
            method=row.get("link_method") or "structured_source",
            candidates_considered=0, tiers_tried=["cached"])
