"""Offline tests for sitemap discovery.

A sitemap is the payer's own answer to "what URLs do you have?", so the tests
here are about being able to *read* whatever a payer actually serves --
including gzip, namespaces, an index of children, and a file that got
truncated mid-write -- and about scoring what comes back on the same scale the
crawler uses.

Everything runs against fixtures registered on a `Fetcher` in offline mode.
"""
from __future__ import annotations

import gzip

import pytest

from formularyone.config import Settings
from formularyone.http import Fetcher
from formularyone.models import Plan, PlanKey
from formularyone.discovery.registry import PayerRecipe
from formularyone.discovery.sitemap import (
    DEFAULT_SITEMAP_PATHS, find_formulary_urls, iter_sitemap, sitemap_urls_for,
)

DOMAIN = "www.fakepayer.test"
BASE = f"https://{DOMAIN}"

ROBOTS = """User-agent: *
Disallow: /private/

Sitemap: https://www.fakepayer.test/sitemap-index.xml
Sitemap: https://www.fakepayer.test/sitemap-pdfs.xml
"""

# A real sitemap *index*, namespaced, exactly the shape cigna.com serves.
INDEX_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>{BASE}/sitemap-pages.xml</loc><lastmod>2026-01-02</lastmod></sitemap>
  <sitemap><loc>{BASE}/sitemap-pdfs.xml.gz</loc><lastmod>2026-01-02</lastmod></sitemap>
</sitemapindex>
"""

PAGES_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>{BASE}/about-us/leadership</loc></url>
  <url><loc>{BASE}/careers/openings</loc></url>
  <url><loc>{BASE}/medicare/pharmacy/drug-lists/</loc></url>
</urlset>
"""

GOOD_PDF = f"{BASE}/documents/2026-comprehensive-formulary.pdf"
OLD_PDF = f"{BASE}/documents/2024-comprehensive-formulary.pdf"
DIRECTORY_PDF = f"{BASE}/documents/2026-provider-directory.pdf"
ANOC_PDF = f"{BASE}/documents/2026-annual-notice-of-change.pdf"
SOB_PDF = f"{BASE}/documents/2026-summary-of-benefits.pdf"
CLAIM_PDF = f"{BASE}/documents/2026-medical-claim-form.pdf"
NOISE_PAGE = f"{BASE}/newsroom/2026-press-release"

PDFS_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
        xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">
  <url><loc>{GOOD_PDF}</loc></url>
  <url><loc>{OLD_PDF}</loc></url>
  <url><loc>{DIRECTORY_PDF}</loc></url>
  <url><loc>{ANOC_PDF}</loc></url>
  <url><loc>{SOB_PDF}</loc></url>
  <url><loc>{CLAIM_PDF}</loc></url>
  <url><loc>{NOISE_PAGE}</loc></url>
</urlset>
"""

# Truncated mid-element: ElementTree throws away the whole document, so the
# recovery path has to salvage the <loc>s that were written before the cut.
MALFORMED_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>{GOOD_PDF}</loc></url>
  <url><loc>{BASE}/medicare/pharmacy/drug-lists/</loc></url>
  <url><loc>{BASE}/documents/2026-part
"""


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


def _write(tmp_path, name: str, text: str) -> str:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return str(path)


def _write_gz(tmp_path, name: str, text: str) -> str:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(text.encode("utf-8")))
    return str(path)


@pytest.fixture
def fetcher(settings, tmp_path):
    """A fetcher serving the whole fake sitemap tree, gzip child included."""
    f = Fetcher(settings)
    f.register_fixture(f"{BASE}/robots.txt", _write(tmp_path, "robots.txt", ROBOTS))
    f.register_fixture(f"{BASE}/sitemap-index.xml",
                       _write(tmp_path, "sitemap-index.xml", INDEX_XML))
    f.register_fixture(f"{BASE}/sitemap-pages.xml",
                       _write(tmp_path, "sitemap-pages.xml", PAGES_XML))
    f.register_fixture(f"{BASE}/sitemap-pdfs.xml",
                       _write(tmp_path, "sitemap-pdfs.xml", PDFS_XML))
    f.register_fixture(f"{BASE}/sitemap-pdfs.xml.gz",
                       _write_gz(tmp_path, "sitemap-pdfs.xml.gz", PDFS_XML))
    return f


def _payer() -> PayerRecipe:
    return PayerRecipe(payer_id="fakepayer", name="Fake Payer",
                       domains=[DOMAIN], lobs=["medicare_advantage"])


def _plan(plan_year: int = 2026) -> Plan:
    return Plan(
        key=PlanKey(lob="medicare_advantage", plan_year=plan_year,
                    contract_id="H1234", plan_id="001"),
        payer_id="fakepayer", payer_name="Fake Payer",
        plan_name="Fake Payer Medicare Advantage", source="manual")


# ===========================================================================
# sitemap_urls_for
# ===========================================================================
def test_robots_sitemap_lines_come_before_the_conventional_paths(fetcher):
    urls = sitemap_urls_for(DOMAIN, fetcher)
    assert urls[0] == f"{BASE}/sitemap-index.xml"
    assert urls[1] == f"{BASE}/sitemap-pdfs.xml"
    # ...and the well-known locations are still offered as a fallback
    for path in DEFAULT_SITEMAP_PATHS:
        assert f"{BASE}{path}" in urls


def test_sitemap_urls_for_works_without_robots_txt(settings):
    bare = Fetcher(settings)  # no fixtures at all -> every fetch fails
    urls = sitemap_urls_for(DOMAIN, bare)
    assert urls == [f"{BASE}{path}" for path in DEFAULT_SITEMAP_PATHS]


def test_sitemap_urls_for_accepts_a_full_url_or_bare_host(fetcher):
    assert sitemap_urls_for("https://www.fakepayer.test/anything", fetcher)[0] == \
        f"{BASE}/sitemap-index.xml"
    assert sitemap_urls_for("", fetcher) == []


# ===========================================================================
# iter_sitemap
# ===========================================================================
def test_iter_sitemap_follows_index_children_and_extracts_urls(fetcher):
    urls = list(iter_sitemap(fetcher, f"{BASE}/sitemap-index.xml"))
    # from the plain child
    assert f"{BASE}/medicare/pharmacy/drug-lists/" in urls
    # from the GZIPPED child -- decompressed transparently
    assert GOOD_PDF in urls
    assert DIRECTORY_PDF in urls
    # the index's own <loc> entries are children, never yielded as documents
    assert f"{BASE}/sitemap-pages.xml" not in urls
    assert f"{BASE}/sitemap-pdfs.xml.gz" not in urls


def test_iter_sitemap_reads_a_gzipped_sitemap_directly(fetcher):
    urls = list(iter_sitemap(fetcher, f"{BASE}/sitemap-pdfs.xml.gz"))
    assert GOOD_PDF in urls
    assert len(urls) == 7


def test_iter_sitemap_recovers_what_it_can_from_malformed_xml(settings, tmp_path):
    f = Fetcher(settings)
    f.register_fixture(f"{BASE}/broken.xml",
                       _write(tmp_path, "broken.xml", MALFORMED_XML))
    urls = list(iter_sitemap(f, f"{BASE}/broken.xml"))
    # the two complete <loc> elements survive; the truncated one does not
    assert urls == [GOOD_PDF, f"{BASE}/medicare/pharmacy/drug-lists/"]


def test_iter_sitemap_never_raises_on_a_missing_or_junk_sitemap(settings, tmp_path):
    f = Fetcher(settings)
    f.register_fixture(f"{BASE}/junk.xml",
                       _write(tmp_path, "junk.xml", "not xml at all <<<>>>"))
    assert list(iter_sitemap(f, f"{BASE}/junk.xml")) == []
    # nothing registered -> offline Fetcher raises internally, we swallow it
    assert list(iter_sitemap(f, f"{BASE}/does-not-exist.xml")) == []
    assert list(iter_sitemap(f, "")) == []


def test_iter_sitemap_respects_max_docs_cap(fetcher):
    urls = list(iter_sitemap(fetcher, f"{BASE}/sitemap-pdfs.xml", max_docs=3))
    assert len(urls) == 3


def test_iter_sitemap_respects_max_depth_and_max_children_caps(fetcher):
    # depth 1 == "read this document only", so an index yields nothing
    assert list(iter_sitemap(fetcher, f"{BASE}/sitemap-index.xml", max_depth=1)) == []
    # only the first child is followed
    one_child = list(iter_sitemap(fetcher, f"{BASE}/sitemap-index.xml",
                                  max_children=1))
    assert f"{BASE}/medicare/pharmacy/drug-lists/" in one_child
    assert GOOD_PDF not in one_child


def test_iter_sitemap_dedupes_repeated_locs(settings, tmp_path):
    dupe = f"""<?xml version="1.0"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>{GOOD_PDF}</loc></url>
      <url><loc>{GOOD_PDF}</loc></url>
      <url><loc>{GOOD_PDF}?utm_source=email</loc></url>
    </urlset>"""
    f = Fetcher(settings)
    f.register_fixture(f"{BASE}/dupe.xml", _write(tmp_path, "dupe.xml", dupe))
    assert list(iter_sitemap(f, f"{BASE}/dupe.xml")) == [GOOD_PDF]


# ===========================================================================
# find_formulary_urls
# ===========================================================================
def test_find_formulary_urls_ranks_the_right_pdf_first(fetcher):
    cands = find_formulary_urls(DOMAIN, fetcher, plan_year=2026, plan=_plan(),
                                payer=_payer())
    assert cands, "sitemap produced no candidates"
    assert cands[0].url == GOOD_PDF
    assert cands[0].method == "sitemap"
    assert cands[0].prior > 0


def test_find_formulary_urls_drops_what_the_negative_patterns_reject(fetcher):
    urls = [c.url for c in find_formulary_urls(DOMAIN, fetcher, plan_year=2026,
                                               plan=_plan(), payer=_payer())]
    for rejected in (DIRECTORY_PDF, ANOC_PDF, SOB_PDF):
        assert rejected not in urls, f"{rejected} should have been rejected"


def test_find_formulary_urls_scores_formulary_above_noise(fetcher):
    cands = find_formulary_urls(DOMAIN, fetcher, plan_year=2026, plan=_plan(),
                                payer=_payer())
    by_url = {c.url: c.prior for c in cands}
    assert by_url.get(GOOD_PDF, 0) > by_url.get(NOISE_PAGE, 0.0)
    # the right year outranks the wrong year for otherwise identical documents
    assert by_url.get(GOOD_PDF, 0) > by_url.get(OLD_PDF, 0.0)


def test_find_formulary_urls_prefers_the_plan_year_without_a_plan(fetcher):
    """The signature must work with only a domain + year, no Plan object."""
    cands = find_formulary_urls(DOMAIN, fetcher, plan_year=2026)
    urls = [c.url for c in cands]
    assert GOOD_PDF in urls
    assert urls.index(GOOD_PDF) < urls.index(OLD_PDF)


def test_find_formulary_urls_respects_the_limit(fetcher):
    assert len(find_formulary_urls(DOMAIN, fetcher, plan_year=2026, limit=2)) == 2
    assert find_formulary_urls(DOMAIN, fetcher, plan_year=2026, limit=0) == []


def test_find_formulary_urls_stays_on_the_payers_hosts(settings, tmp_path):
    foreign = "https://aggregator.example.com/2026-comprehensive-formulary.pdf"
    xml = f"""<?xml version="1.0"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>{GOOD_PDF}</loc></url>
      <url><loc>{foreign}</loc></url>
    </urlset>"""
    f = Fetcher(settings)
    f.register_fixture(f"{BASE}/sitemap.xml", _write(tmp_path, "sm.xml", xml))
    urls = [c.url for c in find_formulary_urls(DOMAIN, f, plan_year=2026,
                                               payer=_payer())]
    assert GOOD_PDF in urls
    assert foreign not in urls


def test_find_formulary_urls_returns_empty_for_a_domain_with_no_sitemap(settings):
    assert find_formulary_urls("nothing.test", Fetcher(settings),
                               plan_year=2026) == []
