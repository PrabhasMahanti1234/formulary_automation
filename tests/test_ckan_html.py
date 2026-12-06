"""Release discovery off the dataset landing page, since the CKAN API 404s.

The fixture HTML below is built from the real release URLs observed on
catalog.data.gov on 2026-09-10, including the detail that matters most: the
posting directory and the data-as-of stamp disagree (2026_20260819.zip sits
under a 2026-08/ directory), so sorting on the wrong one picks the wrong file.
"""
from __future__ import annotations

from formularyone.sources.ckan_html import (DATASET_PAGES, newest_release_link,
                                            parse_release_links,
                                            pinned_is_current, urls)

# Real observed releases, newest first by data date.
MONTHLY_HTML = """
<html><body><ul>
<li><a href="https://data.cms.gov/sites/default/files/2026-08/d8c9b393-66f0-4973-a748-f66742fe0fd2/2026_20260819.zip">2026-08-26</a></li>
<li><a href="https://data.cms.gov/sites/default/files/2026-07/86072516-8629-44d7-9f0e-2d8877ef7fd3/2026_20260722.zip">2026-07-29</a></li>
<li><a href="https://data.cms.gov/sites/default/files/2026-06/72a58ff7-527b-4b6b-a89c-700099d78122/2026_20260610.zip">2026-06-17</a></li>
<li><a href="https://data.cms.gov/sites/default/files/2026-05/4bee93f7-5315-4a25-9f83-b2bc454b82a3/2026_20260513.zip">2026-05-20</a></li>
<li><a href="https://data.cms.gov/sites/default/files/2025-12/a2809440-740b-4e2e-a3da-eb7a590010a5/2026_20251210.zip">2025-12-17</a></li>
</ul></body></html>
"""

QUARTERLY_HTML = """
<html><body><ul>
<li><a href="https://data.cms.gov/sites/default/files/2026-07/64c8d9e1-f350-45e5-88d8-5a2acce2b2d4/SPUF_2026_20260701.zip">Q2 2026</a></li>
<li><a href="https://data.cms.gov/sites/default/files/2026-04/65e8dafd-c42b-4c2a-93c2-551bbc80bef9/SPUF_2026_20260408.zip">Q1 2026</a></li>
<li><a href="https://data.cms.gov/sites/default/files/2026-01/5942aa7e-a0c4-4e65-bd56-32608c33649f/SPUF_2026_20260107.zip">Q4 2025</a></li>
</ul></body></html>
"""

PINNED_MONTHLY = ("https://data.cms.gov/sites/default/files/2026-08/"
                  "d8c9b393-66f0-4973-a748-f66742fe0fd2/2026_20260819.zip")
PINNED_QUARTERLY = ("https://data.cms.gov/sites/default/files/2026-07/"
                    "64c8d9e1-f350-45e5-88d8-5a2acce2b2d4/SPUF_2026_20260701.zip")


def test_finds_every_monthly_release():
    links = parse_release_links(MONTHLY_HTML)
    assert len(links) == 5
    assert all(l.kind == "monthly" for l in links)


def test_newest_is_by_data_date_not_posting_directory():
    """The whole point: 2026_20260819.zip lives under 2026-08/, not 2026-09/."""
    newest = newest_release_link(MONTHLY_HTML)
    assert newest.name == "2026_20260819.zip"
    assert newest.posted == "2026-08"
    assert newest.stamp == "20260819"
    assert newest.url == PINNED_MONTHLY


def test_ordering_is_strictly_descending_by_stamp():
    links = parse_release_links(MONTHLY_HTML)
    stamps = [l.stamp for l in links]
    assert stamps == sorted(stamps, reverse=True)
    assert stamps[0] == "20260819"
    assert stamps[-1] == "20251210"


def test_contract_year_is_read_off_the_filename():
    links = parse_release_links(MONTHLY_HTML)
    assert {l.contract_year for l in links} == {2026}
    # The December 2025 posting is a *2026* contract-year file, which is why
    # the year must come from the name and not from the directory.
    dec = [l for l in links if l.posted == "2025-12"][0]
    assert dec.contract_year == 2026


def test_quarterly_files_are_recognised_and_kept_apart():
    q = parse_release_links(QUARTERLY_HTML, kind="quarterly")
    assert len(q) == 3
    assert all(l.quarterly for l in q)
    assert newest_release_link(QUARTERLY_HTML, kind="quarterly").url == PINNED_QUARTERLY


def test_monthly_parse_excludes_quarterly_files():
    """A page listing both must not hand SPUF files to the monthly path."""
    both = MONTHLY_HTML + QUARTERLY_HTML
    monthly = parse_release_links(both, kind="monthly")
    assert len(monthly) == 5
    assert not any(l.quarterly for l in monthly)

    quarterly = parse_release_links(both, kind="quarterly")
    assert len(quarterly) == 3
    assert all(l.quarterly for l in quarterly)


def test_contract_year_filter():
    assert parse_release_links(MONTHLY_HTML, contract_year=2026)
    assert parse_release_links(MONTHLY_HTML, contract_year=2019) == []


def test_duplicate_links_are_collapsed():
    doubled = MONTHLY_HTML + MONTHLY_HTML
    assert len(parse_release_links(doubled)) == 5


def test_unrelated_zips_are_ignored():
    noise = """
    <a href="https://data.cms.gov/sites/default/files/2026-08/not-a-uuid/thing.zip">x</a>
    <a href="https://example.com/sites/default/files/2026-08/d8c9b393-66f0-4973-a748-f66742fe0fd2/2026_20260819.zip">y</a>
    <a href="https://data.cms.gov/sites/default/files/2026-08/d8c9b393-66f0-4973-a748-f66742fe0fd2/Methodology-PUF-2026.pdf">z</a>
    """
    assert parse_release_links(noise) == []


def test_empty_and_garbage_input_is_safe():
    for bad in ("", None, "<html></html>", "not html at all"):
        assert parse_release_links(bad) == []
        assert newest_release_link(bad) is None


def test_pinned_url_health_check():
    """Catches the silent-rot case: a pin that has fallen behind."""
    assert pinned_is_current(MONTHLY_HTML, PINNED_MONTHLY) is True
    stale = ("https://data.cms.gov/sites/default/files/2026-07/"
             "86072516-8629-44d7-9f0e-2d8877ef7fd3/2026_20260722.zip")
    assert pinned_is_current(MONTHLY_HTML, stale) is False
    assert pinned_is_current("", PINNED_MONTHLY) is False


def test_dataset_pages_match_the_slugs_in_sources_yaml():
    assert "monthly-prescription-drug-plan-formulary-and-pharmacy-network-information" \
        in DATASET_PAGES["monthly"]
    assert "quarterly-prescription-drug-plan-formulary-pharmacy-network-and-pricing-information" \
        in DATASET_PAGES["quarterly"]
    for url in DATASET_PAGES.values():
        assert url.startswith("https://catalog.data.gov/dataset/")


def test_urls_helper():
    assert urls(parse_release_links(MONTHLY_HTML))[0] == PINNED_MONTHLY
