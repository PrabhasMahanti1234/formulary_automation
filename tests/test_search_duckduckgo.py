"""Offline tests for the keyless DuckDuckGo search backend.

The live finding this backend exists for: one query,
``UnitedHealthcare 2026 Medicare Part D formulary drug list PDF site:uhc.com``,
returned 8 genuine formulary URLs for the payer whose own site answers our
crawler with 403s. So the parser has to survive DuckDuckGo's real markup --
and, more importantly, has to fail *silently* when that markup changes, since
a search-page redesign must cost us results, never an exception.

No network: the results page is a saved fixture.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from formularyone.config import Settings
from formularyone.http import Fetcher
from formularyone.models import Plan, PlanKey
from formularyone.discovery.registry import PayerRecipe
from formularyone.discovery.search import (
    BACKENDS, DuckDuckGoBackend, NoneBackend, SearchResult, build_queries,
    get_backend, resolve_provider_name, search_candidates,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "duckduckgo_uhc_formulary.html"

ALPHADOG = "https://www.uhc.com/medicare/alphadog/PDEX26PD0348627_003"
UHC_PDF = "https://www.uhc.com/content/dam/uhc/pdf/2026-comprehensive-formulary.pdf"
AARP_PDF = "https://www.aarpmedicareplans.com/health-plans/2026-drug-list.pdf"

QUERY = ("UnitedHealthcare 2026 Medicare Part D formulary drug list PDF "
         "site:uhc.com")


@pytest.fixture
def settings(tmp_path):
    s = Settings(
        dsn="sqlite:///:memory:",
        data_dir=tmp_path,
        cache_dir=tmp_path / "cache",
        docs_dir=tmp_path / "documents",
        export_dir=tmp_path / "exports",
        fixtures_dir=tmp_path / "fixtures",
        seed_store_path=tmp_path / "learned_seeds.json",
        offline=True,
    )
    s.ensure_dirs()
    (tmp_path / "fixtures").mkdir(parents=True, exist_ok=True)
    return s


@pytest.fixture
def html() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def _uhc() -> PayerRecipe:
    return PayerRecipe(payer_id="unitedhealthcare", name="UnitedHealthcare",
                       domains=["uhc.com", "aarpmedicareplans.com"],
                       lobs=["medicare_advantage"])


def _plan() -> Plan:
    return Plan(
        key=PlanKey(lob="medicare_advantage", plan_year=2026,
                    contract_id="H0271", plan_id="001"),
        payer_id="unitedhealthcare", payer_name="UnitedHealthcare",
        plan_name="AARP Medicare Advantage Choice", source="manual")


# ===========================================================================
# parsing a real results page
# ===========================================================================
def test_parses_the_saved_results_page_into_urls(html):
    results = DuckDuckGoBackend.parse_results(html)
    urls = [r.url for r in results]
    assert ALPHADOG in urls
    assert UHC_PDF in urls
    assert AARP_PDF in urls


def test_unwraps_the_uddg_redirect(html):
    results = DuckDuckGoBackend.parse_results(html)
    assert all("duckduckgo.com" not in r.url for r in results)
    assert all(r.url.startswith("https://") for r in results)


def test_keeps_title_and_snippet_with_their_url(html):
    first = DuckDuckGoBackend.parse_results(html)[0]
    assert first.url == ALPHADOG
    assert "Formulary" in (first.title or "")
    assert "drug list" in (first.snippet or "").lower()
    assert first.rank == 0
    assert first.provider == "duckduckgo"


def test_drops_duckduckgo_internal_and_ad_links(html):
    urls = [r.url for r in DuckDuckGoBackend.parse_results(html)]
    assert not any("y.js" in u or "duckduckgo" in u for u in urls)
    assert len(urls) == 3       # the ad and the "Next" nav link are not results


def test_results_are_deduped(html):
    doubled = html + html
    assert len(DuckDuckGoBackend.parse_results(doubled)) == 3


# ===========================================================================
# degrading on empty / changed markup
# ===========================================================================
@pytest.mark.parametrize("markup", [
    "",
    "   ",
    "<html><body><p>No results.</p></body></html>",
    "<html><body><div class='result'><span>redesigned</span></div></body></html>",
    "<<< not html at all >>>",
    "<html><body><a href='javascript:void(0)'>x</a></body></html>",
    "<html><body><a class='result__a' href='//duckduckgo.com/l/?uddg='>x</a></body></html>",
])
def test_empty_or_changed_markup_returns_empty_without_raising(markup):
    assert DuckDuckGoBackend.parse_results(markup) == []


def test_a_layout_change_still_finds_uddg_links():
    """Class names are DuckDuckGo's to change; the redirect shape is the
    part we can still recognise, so it is the fallback."""
    changed = ("<html><body><div class='xyz-new-wrapper'>"
               "<a href='//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.uhc.com%2Fa.pdf'>"
               "2026 formulary</a></div></body></html>")
    results = DuckDuckGoBackend.parse_results(changed)
    assert [r.url for r in results] == ["https://www.uhc.com/a.pdf"]


def test_search_returns_empty_when_the_fetch_fails(settings):
    """Offline, robots-blocked, 403 -- all the same to the caller: no results,
    no exception."""
    backend = DuckDuckGoBackend(fetcher=Fetcher(settings), settings=settings)
    assert backend.available is True
    assert backend.search(QUERY) == []


def test_backend_without_a_fetcher_is_unavailable(settings):
    backend = DuckDuckGoBackend(fetcher=None, settings=settings)
    assert backend.available is False
    assert backend.search(QUERY) == []


# ===========================================================================
# end to end through the real Fetcher + candidate scoring
# ===========================================================================
def test_search_reads_through_the_fetcher_and_scores_candidates(settings):
    fetcher = Fetcher(settings)
    fetcher.register_fixture(
        f"https://html.duckduckgo.com/html/?q={_encoded(QUERY)}", str(FIXTURE))
    backend = DuckDuckGoBackend(fetcher=fetcher, settings=settings)

    results = backend.search(QUERY)
    assert [r.url for r in results][:2] == [ALPHADOG, UHC_PDF]
    assert isinstance(results[0], SearchResult)


def test_search_candidates_filters_to_the_payers_own_hosts(settings, monkeypatch):
    """A third-party aggregator's copy of a formulary is not authoritative."""
    class Canned(DuckDuckGoBackend):
        @property
        def available(self) -> bool:
            return True

        def search(self, query, count=10):
            return [
                SearchResult(url=ALPHADOG, title="2026 formulary", rank=0),
                SearchResult(url="https://q1medicare.example/uhc-2026-formulary.pdf",
                             title="2026 formulary", rank=1),
            ]

    cands = search_candidates(_plan(), _uhc(), backend=Canned(settings=settings),
                              settings=settings)
    urls = [c.url for c in cands]
    assert ALPHADOG in urls
    assert not any("q1medicare" in u for u in urls)
    assert all(c.method == "web_search" for c in cands)


# ===========================================================================
# selection: keyless by default, disableable
# ===========================================================================
def test_duckduckgo_is_registered_as_a_backend():
    assert BACKENDS["duckduckgo"] is DuckDuckGoBackend


def test_default_provider_is_duckduckgo_so_the_tier_actually_runs(settings):
    settings.search_provider = "auto"
    settings.search_enabled = True
    assert resolve_provider_name(settings) == "duckduckgo"
    assert isinstance(get_backend(settings, Fetcher(settings)), DuckDuckGoBackend)


def test_search_enabled_false_turns_the_tier_off(settings):
    settings.search_provider = "auto"
    settings.search_enabled = False
    assert resolve_provider_name(settings) == "none"
    assert isinstance(get_backend(settings, Fetcher(settings)), NoneBackend)


def test_explicit_none_wins_over_search_enabled(settings):
    """FORMULARYONE_SEARCH=none is the documented off switch."""
    settings.search_provider = "none"
    settings.search_enabled = True
    assert resolve_provider_name(settings) == "none"
    assert isinstance(get_backend(settings, Fetcher(settings)), NoneBackend)


def test_an_explicit_keyed_provider_still_wins(settings):
    settings.search_provider = "brave"
    assert resolve_provider_name(settings) == "brave"


# ===========================================================================
# query construction
# ===========================================================================
def test_queries_include_the_shape_proven_live(settings):
    queries = build_queries(_plan(), _uhc())
    assert any(q == ("UnitedHealthcare 2026 Medicare Advantage Part D formulary "
                     "drug list PDF site:uhc.com") for q in queries), queries
    assert any("filetype:pdf" in q for q in queries)


def test_queries_are_scoped_to_the_payer_domain(settings):
    for query in build_queries(_plan(), _uhc()):
        assert "uhc.com" in query


def test_queries_use_the_lob_wording(settings):
    plan = _plan().model_copy(update={
        "key": PlanKey(lob="medicaid", plan_year=2026, state_code="NY",
                       medicaid_program="Medicaid Managed Care")})
    assert any("preferred drug list" in q.lower()
               for q in build_queries(plan, _uhc()))


def _encoded(query: str) -> str:
    from urllib.parse import quote_plus
    return quote_plus(query)
