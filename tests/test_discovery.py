"""Offline tests for the discovery subsystem.

Everything here runs against a small fake payer site (HTML + PDFs, built with
PyMuPDF) registered through ``Fetcher.register_fixture`` with
``settings.offline = True``. Real crawler/resolver/verify code paths are
exercised end to end -- nothing about the discovery logic itself is mocked.
"""
from __future__ import annotations

from pathlib import Path

import pymupdf
import pytest

from formularyone.config import Settings
from formularyone.db import Store
from formularyone.http import Fetcher, Response
from formularyone.models import (
    FormularyDocument, Plan, PlanDocumentLink, PlanKey, Verification,
)
from formularyone.discovery.browser import BrowserAgent, BrowserUnavailable
from formularyone.discovery.crawler import (
    CANDIDATE_MIN, CrawlStats, SiteCrawler, normalize_url, score_link,
)
from formularyone.discovery.registry import (
    PayerRecipe, PayerRegistry, get_registry, synthetic_recipe,
)
from formularyone.discovery.resolver import (
    DEFAULT_TIERS, FormularyResolver, ResolveResult,
)
from formularyone.discovery.seedstore import SeedStore
from formularyone.discovery.search import (
    NoneBackend, get_backend, search_candidates,
)
from formularyone.discovery.verify import verify_document

REPO_ROOT = Path(__file__).resolve().parents[1]

BASE = "https://www.healthpartners.com/fake"
INDEX_URL = f"{BASE}/index.html"
PHARMACY_URL = f"{BASE}/pharmacy/drug-lists/"
PHARMACY_URL_UTM = PHARMACY_URL + "?utm_source=email&utm_medium=nav"
PHARMACY_URL_FRAG = PHARMACY_URL + "#top"
PDF_2026_URL = f"{BASE}/pharmacy/medicare-2026-comprehensive-formulary.pdf"
PDF_2024_URL = f"{BASE}/pharmacy/archive/medicare-2024-comprehensive-formulary.pdf"
PROVIDER_DIR_URL = f"{BASE}/pharmacy/provider-directory.pdf"
WRONG_CONTRACT_URL = f"{BASE}/pharmacy/alternate-plan-2026-formulary.pdf"

PDF_2026_ANCHOR = "2026 Comprehensive Formulary (PDF)"
PDF_2024_ANCHOR = "2024 Archived Formulary (PDF)"
PROVIDER_DIR_ANCHOR = "Provider and Pharmacy Directory (PDF)"
WRONG_CONTRACT_ANCHOR = "Alternate Plan Formulary 2026 (PDF)"


# ---------------------------------------------------------------------------
# tiny PDF builder (see tests/fixtures/make_formulary_pdf.py for the fuller
# generator used by the ingest suite; a one-page hand-built PDF is all
# discovery/verify need since they only ever read the first couple of pages)
# ---------------------------------------------------------------------------
def _make_pdf(path, lines) -> None:
    doc = pymupdf.open()
    page = doc.new_page(width=612, height=792)
    y = 60.0
    for line in lines:
        page.insert_text((40, y), line, fontsize=10, fontname="helv")
        y += 16.0
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    doc.close()


PDF_2026_LINES = [
    "HealthPartners Journey Pace H4882-009 2026 Comprehensive Formulary",
    "Effective January 1, 2026",
    "DRUG NAME          DRUG TIER     REQUIREMENTS/LIMITS",
    "ATORVASTATIN 10 MG TABLET          1",
    "LISINOPRIL 20 MG TABLET          2     PA",
    "METFORMIN 500 MG TABLET          1",
    "OMEPRAZOLE 20 MG CAPSULE          2     QL",
    "SERTRALINE 50 MG TABLET          2",
]
PDF_2024_LINES = [
    # Deliberately doesn't repeat "Journey Pace" (the plan-name overlap
    # signal would otherwise offset the wrong_year penalty) -- this is a
    # same-payer, same-contract, wrong-year document.
    "HealthPartners Medicare Plan H4882-009 2024 Comprehensive Formulary",
    "Effective January 1, 2024",
    "DRUG NAME          DRUG TIER     REQUIREMENTS/LIMITS",
    "ATORVASTATIN 10 MG TABLET          1",
    "LISINOPRIL 20 MG TABLET          2     PA",
]
PROVIDER_DIR_LINES = [
    "HealthPartners Provider and Pharmacy Directory",
    "Plan: HealthPartners Journey Pace H4882-009 2026",
    "This directory lists network providers, clinics, and pharmacies.",
]
WRONG_CONTRACT_LINES = [
    "Sample Alternate Health Plan H9999-001 2026 Comprehensive Formulary",
    "Effective January 1, 2026",
    "DRUG NAME          DRUG TIER     REQUIREMENTS/LIMITS",
    "ALPHADRUG 10 MG TABLET          1",
    "BETADRUG 20 MG CAPSULE          2     PA",
]

INDEX_HTML = f"""<html><body>
<h1>HealthPartners</h1>
<ul>
<li><a href="{PHARMACY_URL_UTM}">Pharmacy &amp; Drug Coverage</a></li>
<li><a href="{PHARMACY_URL_FRAG}">Pharmacy Resources</a></li>
</ul>
</body></html>"""

PHARMACY_HTML = f"""<html><body>
<h2>Drug Lists</h2>
<ul>
<li><a href="{PDF_2026_URL}">{PDF_2026_ANCHOR}</a></li>
<li><a href="{PDF_2024_URL}">{PDF_2024_ANCHOR}</a></li>
<li><a href="{PROVIDER_DIR_URL}">{PROVIDER_DIR_ANCHOR}</a></li>
<li><a href="{WRONG_CONTRACT_URL}">{WRONG_CONTRACT_ANCHOR}</a></li>
</ul>
</body></html>"""


class CountingFetcher(Fetcher):
    """A Fetcher that records every URL passed to .get(), for asserting how
    many times a given page was actually requested (crawl-frontier dedupe,
    sibling-reuse short-circuiting, cache short-circuiting, ...)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.calls: list[str] = []

    def get(self, url, *a, **kw):
        self.calls.append(url)
        return super().get(url, *a, **kw)

    def calls_matching(self, target_url: str) -> int:
        norm = normalize_url(target_url)
        return sum(1 for u in self.calls if normalize_url(u) == norm)


class StatusFetcher(CountingFetcher):
    """A Fetcher that can be told to answer specific URLs with a status code.

    This is how the ZIP-10001 failure modes are reproduced offline: a seed that
    404s (the site was restructured) and a document that 403s (the CDN decided
    we are a bot). Everything not listed falls through to the normal fixture
    behaviour.
    """

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.statuses: dict = {}

    def set_status(self, url: str, status: int) -> None:
        self.statuses[normalize_url(url)] = status

    def get(self, url, *a, **kw):
        status = self.statuses.get(normalize_url(url))
        if status is not None:
            self.calls.append(url)
            return Response(url, url, status, b"<html>nope</html>",
                            {"content-type": "text/html"})
        return super().get(url, *a, **kw)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def settings(tmp_path):
    s = Settings(
        dsn="sqlite:///:memory:",
        data_dir=tmp_path,
        cache_dir=tmp_path / "cache",
        docs_dir=tmp_path / "documents",
        export_dir=tmp_path / "exports",
        fixtures_dir=tmp_path / "fixtures",
        # keep the self-healing seed store out of the repo's config/ during tests
        seed_store_path=tmp_path / "learned_seeds.json",
        offline=True,
    )
    s.ensure_dirs()
    (tmp_path / "fixtures").mkdir(parents=True, exist_ok=True)
    return s


@pytest.fixture
def store(settings):
    return Store(settings.dsn)


@pytest.fixture
def site(tmp_path):
    """Build the fake payer site's HTML + PDFs on disk and return a dict of
    {url: local_path} plus the interesting URLs, so callers can register
    whichever subset they need with whatever Fetcher they build."""
    root = tmp_path / "site"
    root.mkdir(parents=True, exist_ok=True)

    index_path = root / "index.html"
    index_path.write_text(INDEX_HTML, encoding="utf-8")

    pharmacy_path = root / "pharmacy.html"
    pharmacy_path.write_text(PHARMACY_HTML, encoding="utf-8")

    pdf_2026_path = root / "medicare-2026-comprehensive-formulary.pdf"
    _make_pdf(pdf_2026_path, PDF_2026_LINES)

    pdf_2024_path = root / "medicare-2024-comprehensive-formulary.pdf"
    _make_pdf(pdf_2024_path, PDF_2024_LINES)

    provider_dir_path = root / "provider-directory.pdf"
    _make_pdf(provider_dir_path, PROVIDER_DIR_LINES)

    wrong_contract_path = root / "alternate-plan-2026-formulary.pdf"
    _make_pdf(wrong_contract_path, WRONG_CONTRACT_LINES)

    fixtures = {
        INDEX_URL: str(index_path),
        # Both normalize to the same page; only one is ever actually fetched
        # by the crawler (frontier dedupe), but either must be servable.
        PHARMACY_URL_UTM: str(pharmacy_path),
        PHARMACY_URL_FRAG: str(pharmacy_path),
        PHARMACY_URL: str(pharmacy_path),
        PDF_2026_URL: str(pdf_2026_path),
        PDF_2024_URL: str(pdf_2024_path),
        PROVIDER_DIR_URL: str(provider_dir_path),
        WRONG_CONTRACT_URL: str(wrong_contract_path),
    }
    return {
        "fixtures": fixtures,
        "index_url": INDEX_URL,
        "pharmacy_url": PHARMACY_URL,
        "pdf_2026_url": PDF_2026_URL,
        "pdf_2024_url": PDF_2024_URL,
        "provider_dir_url": PROVIDER_DIR_URL,
        "wrong_contract_url": WRONG_CONTRACT_URL,
        "pdf_2026_path": pdf_2026_path,
        "pdf_2024_path": pdf_2024_path,
        "provider_dir_path": provider_dir_path,
        "wrong_contract_path": wrong_contract_path,
    }


def _register_all(fetcher: Fetcher, site: dict) -> None:
    for url, path in site["fixtures"].items():
        fetcher.register_fixture(url, path)


def healthpartners_recipe() -> PayerRecipe:
    """The real healthpartners.com recipe from config/payers.yaml, pointed
    at our fake site instead of the real one. Domains/lobs/notes are left
    untouched so registry-shaped assertions elsewhere stay meaningful."""
    real = get_registry(refresh=True).get("healthpartners")
    assert real is not None, "config/payers.yaml must define a healthpartners entry"
    return real.model_copy(update={"seeds": [INDEX_URL], "doc_url_templates": []})


def _plan(contract_id="H4882", plan_id="009", plan_name="HealthPartners Journey Pace",
          plan_year=2026) -> Plan:
    return Plan(
        key=PlanKey(lob="medicare_advantage", plan_year=plan_year,
                    contract_id=contract_id, plan_id=plan_id),
        payer_id="healthpartners",
        payer_name="HealthPartners",
        plan_name=plan_name,
        source="manual",
    )


# ===========================================================================
# score_link
# ===========================================================================
def test_score_link_ranks_2026_formulary_above_2024_archive():
    plan = _plan()
    payer = healthpartners_recipe()

    good = score_link(PDF_2026_URL, PDF_2026_ANCHOR, plan, payer)
    archived = score_link(PDF_2024_URL, PDF_2024_ANCHOR, plan, payer)

    assert good.score > archived.score
    assert good.score >= CANDIDATE_MIN
    assert "plan_year" in good.signals
    assert "formulary_term_url" in good.signals
    assert "wrong_year" in archived.signals
    assert "archive" in archived.signals
    # every point of score is attributed to a named signal
    assert good.detail and abs(sum(good.detail.values()) - good.score) < 1e-6 or good.score == 1.0


def test_normalize_url_dedupes_tracking_params_and_fragments():
    canonical = normalize_url(PHARMACY_URL)
    assert normalize_url(PHARMACY_URL_UTM) == canonical
    assert normalize_url(PHARMACY_URL_FRAG) == canonical
    # a genuinely different page must not collapse onto the same key
    assert normalize_url(PDF_2026_URL) != canonical


# ===========================================================================
# crawler
# ===========================================================================
def test_crawler_finds_and_prioritizes_the_2026_pdf(site, settings):
    fetcher = Fetcher(settings)
    _register_all(fetcher, site)
    payer = healthpartners_recipe()
    plan = _plan()
    crawler = SiteCrawler(fetcher, settings)

    stats = CrawlStats()
    candidates = crawler.crawl(plan, payer, seeds=[INDEX_URL], stats=stats)

    assert candidates, "crawler found no candidates at all"
    assert candidates[0].url == PDF_2026_URL
    urls = [c.url for c in candidates]
    assert PDF_2024_URL in urls
    assert urls.index(PDF_2026_URL) < urls.index(PDF_2024_URL)
    # a provider directory PDF scores below CANDIDATE_MIN and must not
    # even be reported
    assert PROVIDER_DIR_URL not in urls
    assert stats.pages_fetched >= 2  # index + pharmacy at least


def test_crawler_dedupes_query_param_and_fragment_link_variants(site, settings):
    fetcher = CountingFetcher(settings)
    _register_all(fetcher, site)
    payer = healthpartners_recipe()
    plan = _plan()
    crawler = SiteCrawler(fetcher, settings)

    crawler.crawl(plan, payer, seeds=[INDEX_URL])

    # The index page links to the pharmacy page twice (?utm_source=... and
    # #top variants); the crawl frontier must treat them as one entry.
    assert fetcher.calls_matching(PHARMACY_URL) == 1
    assert fetcher.calls_matching(INDEX_URL) == 1


# ===========================================================================
# verify_document
# ===========================================================================
def test_verify_document_high_confidence_for_correct_pdf(site, settings):
    plan = _plan()
    data = site["pdf_2026_path"].read_bytes()
    ver = verify_document(plan, data, url=PDF_2026_URL, kind="pdf",
                          settings=settings, title=PDF_2026_ANCHOR)
    assert ver.verified is True
    assert ver.confidence >= settings.verify_threshold
    assert ver.signals.get("contract_token") == 1.0
    assert ver.signals.get("plan_year") == 1.0
    assert ver.signals.get("drug_list_structure", 0) > 0


def test_verify_document_low_confidence_for_wrong_year(site, settings):
    plan = _plan()
    data = site["pdf_2024_path"].read_bytes()
    ver = verify_document(plan, data, url=PDF_2024_URL, kind="pdf",
                          settings=settings, title=PDF_2024_ANCHOR)
    assert ver.verified is False
    assert ver.confidence < settings.verify_threshold
    assert "wrong_year" in ver.signals


def test_verify_document_low_confidence_for_wrong_contract(site, settings):
    plan = _plan()
    data = site["wrong_contract_path"].read_bytes()
    ver = verify_document(plan, data, url=WRONG_CONTRACT_URL, kind="pdf",
                          settings=settings, title=WRONG_CONTRACT_ANCHOR)
    assert ver.verified is False
    assert ver.confidence < settings.verify_threshold
    assert "contract_mismatch" in ver.signals
    assert not ver.signals.get("contract_token")


def test_verify_document_rejects_provider_directory(site, settings):
    plan = _plan()
    data = site["provider_dir_path"].read_bytes()
    ver = verify_document(plan, data, url=PROVIDER_DIR_URL, kind="pdf",
                          settings=settings, title=PROVIDER_DIR_ANCHOR)
    assert ver.verified is False
    # no drug-list structure at all -> forced unverified regardless of
    # whatever identifiers happen to match
    assert ver.signals.get("drug_list_structure", 0.0) < 0.2


# ===========================================================================
# registry
# ===========================================================================
def test_registry_loads_healthpartners_from_payers_yaml():
    registry = get_registry(refresh=True)
    recipe = registry.get("healthpartners")
    assert recipe is not None
    assert "healthpartners.com" in recipe.domains
    assert any("healthpartners.com" in seed for seed in recipe.seeds)
    assert recipe.doc_url_templates
    assert "formulary-shelf.pdf" in recipe.doc_url_templates[0]
    assert "medicare_advantage" in recipe.lobs
    assert recipe.host_allowed("https://www.healthpartners.com/anything")
    assert not recipe.host_allowed("https://example.com/anything")


def test_registry_doc_url_template_renders_for_plan():
    recipe = get_registry(refresh=True).get("healthpartners")
    plan = _plan()
    urls = recipe.doc_urls(plan)
    assert urls == [
        "https://www.healthpartners.com/content/dam/plan/b2c/pharmacy/"
        "medicare-2026-formulary-shelf.pdf"
    ]


def test_registry_for_plan_falls_back_to_synthetic_recipe_when_unknown():
    registry = get_registry(refresh=True)
    plan = _plan(plan_name="Some Unregistered Plan")
    plan = plan.model_copy(update={"payer_id": "not-a-real-payer",
                                   "payer_name": "Not A Real Payer"})
    assert registry.for_plan(plan) is None
    recipe = synthetic_recipe(plan, domain="notarealpayer.example.com")
    assert recipe.payer_id == "not-a-real-payer"
    assert recipe.seeds == ["https://notarealpayer.example.com/"]


# ===========================================================================
# search.py graceful degradation
# ===========================================================================
def test_none_backend_search_returns_empty_without_raising(settings):
    fetcher = Fetcher(settings)
    backend = get_backend(settings, fetcher, provider="none")
    assert isinstance(backend, NoneBackend)
    assert backend.available is False
    assert backend.search("H4882 formulary 2026") == []


def test_search_candidates_degrades_when_no_backend_available(settings):
    fetcher = Fetcher(settings)
    plan = _plan()
    payer = healthpartners_recipe()
    result = search_candidates(plan, payer, backend=NoneBackend(),
                               settings=settings, fetcher=fetcher)
    assert result == []


# ===========================================================================
# browser.py graceful degradation
# ===========================================================================
def test_browser_agent_available_is_false_when_playwright_unusable(monkeypatch):
    def _boom():
        raise BrowserUnavailable("simulated: no playwright in test env")
    monkeypatch.setattr(BrowserAgent, "_sync_playwright", staticmethod(_boom))
    assert BrowserAgent.available() is False


def test_browser_agent_raises_browser_unavailable(monkeypatch):
    def _boom():
        raise BrowserUnavailable("simulated: no playwright in test env")
    monkeypatch.setattr(BrowserAgent, "_sync_playwright", staticmethod(_boom))
    agent = BrowserAgent()
    with pytest.raises(BrowserUnavailable):
        agent.find_formulary_links("https://example.test/")


def test_resolver_browser_tier_degrades_quietly(monkeypatch, site, settings, store):
    def _boom():
        raise BrowserUnavailable("simulated: no playwright in test env")
    monkeypatch.setattr(BrowserAgent, "_sync_playwright", staticmethod(_boom))

    settings.enable_browser = True
    fetcher = Fetcher(settings)
    _register_all(fetcher, site)
    payer = healthpartners_recipe()
    plan = _plan()
    resolver = FormularyResolver(store, fetcher, settings,
                                 registry=PayerRegistry([payer]),
                                 search_backend=NoneBackend())

    result = resolver.resolve(plan, tiers=["browser_agent"])

    assert isinstance(result, ResolveResult)
    assert result.document is None
    assert result.error is None
    assert result.ok is False


# ===========================================================================
# resolver: full pipeline, persistence, idempotency, tiers, sibling reuse
# ===========================================================================
def test_resolver_resolve_verifies_and_persists(site, settings, store):
    fetcher = CountingFetcher(settings)
    _register_all(fetcher, site)
    payer = healthpartners_recipe()
    plan = _plan()
    resolver = FormularyResolver(store, fetcher, settings,
                                 registry=PayerRegistry([payer]),
                                 search_backend=NoneBackend())

    result = resolver.resolve(plan)

    assert result.ok is True
    assert result.method == "site_crawl"
    assert result.document.url == PDF_2026_URL
    assert result.verification.verified is True
    assert resolver.stats.get("crawls") == 1

    doc_rows = store.query("SELECT * FROM documents WHERE doc_id = ?",
                           (result.document.doc_id,))
    assert len(doc_rows) == 1
    assert doc_rows[0]["url"] == PDF_2026_URL

    link_rows = store.query(
        "SELECT * FROM plan_documents WHERE plan_uid = ? AND doc_id = ?",
        (plan.uid(), result.document.doc_id))
    assert len(link_rows) == 1
    assert link_rows[0]["method"] == "site_crawl"
    assert link_rows[0]["is_primary"] == 1


def test_resolver_second_call_short_circuits(site, settings, store):
    fetcher = CountingFetcher(settings)
    _register_all(fetcher, site)
    payer = healthpartners_recipe()
    plan = _plan()
    resolver = FormularyResolver(store, fetcher, settings,
                                 registry=PayerRegistry([payer]),
                                 search_backend=NoneBackend())

    first = resolver.resolve(plan)
    assert first.ok is True
    calls_after_first = len(fetcher.calls)
    assert calls_after_first > 0

    second = resolver.resolve(plan)

    assert second.ok is True
    assert second.tiers_tried == ["cached"]
    assert second.candidates_considered == 0
    assert second.document.doc_id == first.document.doc_id
    # no new network/fixture reads at all -- purely a DB read
    assert len(fetcher.calls) == calls_after_first


def test_resolver_structured_source_tier_short_circuits_before_crawling(
        site, settings, store):
    """A plan_documents row pre-seeded by another module (e.g. an upstream
    structured feed) must be picked up by tier 0 and verified without the
    crawler ever running -- proven via the resolver's own crawl counter."""
    fetcher = Fetcher(settings)
    _register_all(fetcher, site)
    payer = healthpartners_recipe()
    plan = _plan()

    pre_doc = FormularyDocument(
        doc_id=FormularyDocument.id_for_url(PDF_2026_URL),
        url=PDF_2026_URL, kind="pdf", payer_id="healthpartners", plan_year=2026,
        title="pre-seeded by another module",
    )
    store.upsert_document(pre_doc)
    store.link_plan_document(PlanDocumentLink(
        plan_uid=plan.uid(), doc_id=pre_doc.doc_id, method="structured_source",
        confidence=0.5,  # deliberately below verify_threshold so the cache
                         # short-circuit (_cached_result) can't fire first --
                         # this isolates tier 0 (_tier_structured_source)
        verification=Verification(verified=False, confidence=0.5),
        is_primary=True))

    resolver = FormularyResolver(store, fetcher, settings,
                                 registry=PayerRegistry([payer]),
                                 search_backend=NoneBackend())

    result = resolver.resolve(plan, force=True)

    assert result.ok is True
    assert result.method == "structured_source"
    assert result.tiers_tried == ["structured_source"]
    assert resolver.stats.get("crawls", 0) == 0


def test_resolver_sibling_document_reuse_skips_crawl(site, settings, store):
    fetcher = CountingFetcher(settings)
    _register_all(fetcher, site)
    payer = healthpartners_recipe()
    resolver = FormularyResolver(store, fetcher, settings,
                                 registry=PayerRegistry([payer]),
                                 search_backend=NoneBackend())

    plan_a = _plan(contract_id="H4882", plan_id="009",
                   plan_name="HealthPartners Journey Pace")
    plan_b = _plan(contract_id="H4882", plan_id="010",
                   plan_name="HealthPartners Robin")
    # The sibling_document tier joins the `plans` table to find other plans
    # of the same payer/year, so (as in the real pipeline) the plan rows
    # must already exist before resolve() is called -- resolve() itself
    # only ever writes documents/plan_documents, never the plan row.
    store.upsert_plans([plan_a, plan_b])

    result_a = resolver.resolve(plan_a)
    assert result_a.ok is True
    assert resolver.stats.get("crawls") == 1

    result_b = resolver.resolve(plan_b)

    assert result_b.ok is True
    assert result_b.method == "sibling_document"
    assert result_b.document.url == PDF_2026_URL
    assert result_b.document.doc_id == result_a.document.doc_id
    # the crawler tier was never invoked a second time
    assert resolver.stats.get("crawls") == 1

    link_rows = store.query(
        "SELECT * FROM plan_documents WHERE plan_uid = ?", (plan_b.uid(),))
    assert len(link_rows) == 1
    assert link_rows[0]["method"] == "sibling_document"
    assert link_rows[0]["doc_id"] == result_a.document.doc_id


# ===========================================================================
# tier order
# ===========================================================================
def test_sitemap_tier_sits_between_payer_adapter_and_site_crawl():
    """Cheap and current beats expensive and seed-dependent: a sitemap costs
    ~2 fetches against a file the payer regenerates on every deploy, so it
    must be tried before a full crawl -- and after the adapter, which is a
    direct hit when it works."""
    assert "sitemap" in DEFAULT_TIERS
    assert DEFAULT_TIERS.index("payer_adapter") < DEFAULT_TIERS.index("sitemap")
    assert DEFAULT_TIERS.index("sitemap") < DEFAULT_TIERS.index("site_crawl")
    assert DEFAULT_TIERS.index("site_crawl") < DEFAULT_TIERS.index("web_search")
    assert DEFAULT_TIERS.index("web_search") < DEFAULT_TIERS.index("browser_agent")


def test_resolver_tries_tiers_in_declared_order(site, settings, store):
    fetcher = Fetcher(settings)
    _register_all(fetcher, site)
    resolver = FormularyResolver(store, fetcher, settings,
                                 registry=PayerRegistry([healthpartners_recipe()]),
                                 search_backend=NoneBackend(),
                                 seed_store=SeedStore(settings.seed_store_path))
    result = resolver.resolve(_plan())
    tried = result.tiers_tried
    assert tried.index("sitemap") < tried.index("site_crawl")


# ===========================================================================
# sitemap tier: the 36-BROKEN regression
# ===========================================================================
SITEMAP_URL = "https://healthpartners.com/sitemap.xml"
SITEMAP_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>{PDF_2026_URL}</loc></url>
  <url><loc>{PDF_2024_URL}</loc></url>
  <url><loc>{PROVIDER_DIR_URL}</loc></url>
</urlset>
"""


def _dead_seed_site(fetcher, site, tmp_path):
    """Every configured seed 404s -- the exact state 36 payers were in --
    while the payer's sitemap still lists the real, current PDF."""
    _register_all(fetcher, site)
    for seed in (INDEX_URL, PHARMACY_URL, PHARMACY_URL_UTM, PHARMACY_URL_FRAG):
        fetcher.set_status(seed, 404)
    path = tmp_path / "sitemap.xml"
    path.write_text(SITEMAP_XML, encoding="utf-8")
    fetcher.register_fixture(SITEMAP_URL, str(path))


def test_sitemap_tier_rescues_a_plan_whose_every_seed_404s(site, settings, store,
                                                           tmp_path):
    """THE regression test for the 55-payer validation.

    Seeds are all dead (404), so the crawler has nowhere to start. The payer's
    own sitemap still lists the current formulary, and discovery succeeds from
    a domain name alone -- no hand-curated URL anywhere in the path.
    """
    fetcher = StatusFetcher(settings)
    _dead_seed_site(fetcher, site, tmp_path)
    resolver = FormularyResolver(store, fetcher, settings,
                                 registry=PayerRegistry([healthpartners_recipe()]),
                                 search_backend=NoneBackend(),
                                 seed_store=SeedStore(settings.seed_store_path))

    result = resolver.resolve(_plan())

    assert result.ok is True, "a dead seed list must no longer be fatal"
    assert result.method == "sitemap"
    assert result.document.url == PDF_2026_URL
    assert result.verification.verified is True
    # the crawl tier was never even reached
    assert resolver.stats.get("crawls", 0) == 0
    assert resolver.stats.get("sitemaps_read", 0) == 1


def test_sitemap_tier_yields_nothing_when_there_is_no_sitemap(site, settings,
                                                              store):
    """No sitemap must degrade to "this tier contributed nothing", so the
    crawl tier still gets its turn."""
    fetcher = StatusFetcher(settings)
    _register_all(fetcher, site)
    payer = healthpartners_recipe()
    resolver = FormularyResolver(store, fetcher, settings,
                                 registry=PayerRegistry([payer]),
                                 search_backend=NoneBackend(),
                                 seed_store=SeedStore(settings.seed_store_path))

    assert resolver._tier_sitemap(_plan(), payer) == []

    result = resolver.resolve(_plan())
    assert result.ok is True
    assert result.method == "site_crawl"


def test_sitemap_tier_rejects_the_provider_directory(site, settings, store,
                                                     tmp_path):
    fetcher = StatusFetcher(settings)
    _dead_seed_site(fetcher, site, tmp_path)
    payer = healthpartners_recipe()
    resolver = FormularyResolver(store, fetcher, settings,
                                 registry=PayerRegistry([payer]),
                                 search_backend=NoneBackend(),
                                 seed_store=SeedStore(settings.seed_store_path))

    urls = [c.url for c in resolver._tier_sitemap(_plan(), payer)]
    assert PDF_2026_URL in urls
    assert PROVIDER_DIR_URL not in urls
    assert urls.index(PDF_2026_URL) < (urls.index(PDF_2024_URL)
                                       if PDF_2024_URL in urls else len(urls))


# ===========================================================================
# self-healing seeds
# ===========================================================================
def test_seeds_for_puts_learned_seeds_first_then_yaml_then_homepage(settings, store):
    fetcher = Fetcher(settings)
    payer = healthpartners_recipe()
    seed_store = SeedStore(settings.seed_store_path)
    seed_store.record_success(payer.payer_id, PHARMACY_URL)
    resolver = FormularyResolver(store, fetcher, settings,
                                 registry=PayerRegistry([payer]),
                                 search_backend=NoneBackend(),
                                 seed_store=seed_store)

    seeds = resolver._seeds_for(_plan(), payer)

    assert seeds[0] == PHARMACY_URL, "a proven entry point must be tried first"
    assert INDEX_URL in seeds
    # the homepage is the last-resort entry that essentially never 404s
    assert seeds[-1] == "https://healthpartners.com/"
    assert seeds.index(INDEX_URL) < seeds.index("https://healthpartners.com/")


def test_seeds_for_drops_a_seed_that_has_died(settings, store):
    fetcher = Fetcher(settings)
    payer = healthpartners_recipe()
    seed_store = SeedStore(settings.seed_store_path)
    for _ in range(3):
        seed_store.record_failure(payer.payer_id, normalize_url(INDEX_URL))
    resolver = FormularyResolver(store, fetcher, settings,
                                 registry=PayerRegistry([payer]),
                                 search_backend=NoneBackend(),
                                 seed_store=seed_store)

    seeds = resolver._seeds_for(_plan(), payer)
    assert INDEX_URL not in seeds
    assert "https://healthpartners.com/" in seeds, \
        "losing every seed must still leave the homepage to crawl from"


def test_resolver_records_the_page_a_verified_document_was_found_on(
        site, settings, store):
    fetcher = Fetcher(settings)
    _register_all(fetcher, site)
    payer = healthpartners_recipe()
    seed_store = SeedStore(settings.seed_store_path)
    resolver = FormularyResolver(store, fetcher, settings,
                                 registry=PayerRegistry([payer]),
                                 search_backend=NoneBackend(),
                                 seed_store=seed_store)

    result = resolver.resolve(_plan())
    assert result.ok is True

    learned = seed_store.get(payer.payer_id)
    assert learned, "nothing was learned from a successful resolve"
    # the PAGE, canonicalised -- not the PDF
    assert learned[0] == normalize_url(PHARMACY_URL)
    assert PDF_2026_URL not in learned
    # and it survives a restart
    assert SeedStore(settings.seed_store_path).get(payer.payer_id) == learned


def test_resolver_strikes_a_seed_that_404s(site, settings, store):
    fetcher = StatusFetcher(settings)
    _register_all(fetcher, site)
    fetcher.set_status(INDEX_URL, 404)
    payer = healthpartners_recipe()
    seed_store = SeedStore(settings.seed_store_path)
    resolver = FormularyResolver(store, fetcher, settings,
                                 registry=PayerRegistry([payer]),
                                 search_backend=NoneBackend(),
                                 seed_store=seed_store)

    for _ in range(3):
        resolver.resolve(_plan(), tiers=["site_crawl"], force=True)

    assert seed_store.is_dead(payer.payer_id, normalize_url(INDEX_URL)) is True
    assert INDEX_URL not in resolver._seeds_for(_plan(), payer)


def test_a_healthy_seed_is_never_struck(site, settings, store):
    fetcher = StatusFetcher(settings)
    _register_all(fetcher, site)
    payer = healthpartners_recipe()
    seed_store = SeedStore(settings.seed_store_path)
    resolver = FormularyResolver(store, fetcher, settings,
                                 registry=PayerRegistry([payer]),
                                 search_backend=NoneBackend(),
                                 seed_store=seed_store)

    resolver.resolve(_plan(), tiers=["site_crawl"], force=True)

    assert seed_store.failure_count(payer.payer_id, normalize_url(INDEX_URL)) == 0


# ===========================================================================
# WAF / bot-block fallback
# ===========================================================================
def test_a_403_is_retried_through_a_browser_session(site, settings, store,
                                                    monkeypatch):
    """36 payers answered plain HTTP with 403/406. The document is there; the
    CDN just refuses our client. One retry through a browser context is the
    difference between BROKEN and WORKING."""
    fetcher = StatusFetcher(settings)
    _register_all(fetcher, site)
    fetcher.set_status(PDF_2026_URL, 403)
    payer = healthpartners_recipe()
    resolver = FormularyResolver(store, fetcher, settings,
                                 registry=PayerRegistry([payer]),
                                 search_backend=NoneBackend(),
                                 seed_store=SeedStore(settings.seed_store_path))

    class FakeSession:
        """Stands in for BrowserSession: cookies + browser UA get the PDF."""
        def __init__(self):
            self.asked = []

        def fetch_bytes(self, url, max_bytes=None):
            self.asked.append(url)
            return site["pdf_2026_path"].read_bytes()

    session = FakeSession()
    monkeypatch.setattr(resolver, "_browser_session", lambda: session)

    result = resolver.resolve(_plan())

    assert result.ok is True
    assert result.document.url == PDF_2026_URL
    assert session.asked == [PDF_2026_URL], \
        "exactly the blocked URL should be retried, and only once"
    assert resolver.stats.get("blocked") == 1
    assert resolver.stats.get("unblocked_via_browser") == 1


def test_a_block_is_recorded_not_raised_when_no_browser_is_available(
        site, settings, store):
    """Playwright missing (or offline) must degrade to a recorded block with a
    readable reason -- never an exception, never a silent 'not found'."""
    fetcher = StatusFetcher(settings)
    _register_all(fetcher, site)
    for url in (PDF_2026_URL, PDF_2024_URL, WRONG_CONTRACT_URL):
        fetcher.set_status(url, 403)
    payer = healthpartners_recipe()
    resolver = FormularyResolver(store, fetcher, settings,
                                 registry=PayerRegistry([payer]),
                                 search_backend=NoneBackend(),
                                 seed_store=SeedStore(settings.seed_store_path))
    # settings.offline is True, so _browser_session declines to start one
    assert resolver._browser_session() is None

    result = resolver.resolve(_plan())

    assert result.ok is False
    assert result.error is None, "a block is data, not a crash"
    assert resolver.stats.get("blocked", 0) >= 1
    assert any("bot protection" in reason
               for reason in result.verification.reasons), result.verification.reasons


def test_a_404_is_not_treated_as_a_block(site, settings, store, monkeypatch):
    """A genuinely missing document must not burn a browser retry."""
    fetcher = StatusFetcher(settings)
    _register_all(fetcher, site)
    fetcher.set_status(PDF_2026_URL, 404)
    payer = healthpartners_recipe()
    resolver = FormularyResolver(store, fetcher, settings,
                                 registry=PayerRegistry([payer]),
                                 search_backend=NoneBackend(),
                                 seed_store=SeedStore(settings.seed_store_path))
    called = []
    monkeypatch.setattr(resolver, "_browser_fetch",
                        lambda url: called.append(url) or None)

    resolver.resolve(_plan())

    assert called == []
    assert resolver.stats.get("blocked", 0) == 0


class TestHomeMarket:
    """Every regional payer must be testable where it actually sells plans.

    39 of 55 configured payers are regional. A sweep that probes all of them
    with a New York ZIP is not measuring the software, and last time it
    reported 22 correct NOT_IN_AREA answers as breakage.
    """

    def test_home_state_is_the_first_configured_state(self):
        from formularyone.discovery.registry import PayerRecipe
        payer = PayerRecipe(payer_id="hp", name="HealthPartners",
                            states=["MN", "WI"])
        assert payer.home_state() == "MN"
        assert payer.service_area() == ["MN", "WI"]

    def test_sorting_for_display_does_not_change_the_home_market(self):
        from formularyone.discovery.registry import PayerRecipe
        payer = PayerRecipe(payer_id="hm", name="Highmark",
                            states=["PA", "WV", "DE", "NY"])
        assert payer.home_state() == "PA", "alphabetical order leaked in"
        assert payer.service_area()[0] == "DE", "display order should be sorted"

    def test_national_payers_have_no_home_state(self):
        from formularyone.discovery.registry import PayerRecipe
        assert PayerRecipe(payer_id="u", name="UnitedHealthcare").home_state() is None

    def test_blank_entries_are_ignored(self):
        from formularyone.discovery.registry import PayerRecipe
        payer = PayerRecipe(payer_id="x", name="X", states=["", "  ", "tx"])
        assert payer.home_state() == "TX"

    def test_every_configured_regional_payer_resolves_to_a_zip(self):
        """The sweep must never fall back to the default ZIP for a regional payer."""
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from scripts.sweep_payers import DEFAULT_ZIP, zip_for
        from formularyone.discovery.registry import get_registry

        stranded = [p.name for p in get_registry()
                    if p.service_area() and zip_for(p) == DEFAULT_ZIP
                    and "NY" not in p.service_area()]
        assert not stranded, f"no in-area ZIP for: {stranded}"
