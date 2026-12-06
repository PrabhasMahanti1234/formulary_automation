"""The government fallback as the run actually uses it.

`test_govfallback.py` covers the module in isolation. This covers the seams
it is wired into: how its rows are told apart from scraped ones, that the CSV
scrub does not mistake a deliberately URL-less row for a wrong page, that the
verdict comes out as GOVERNMENT_DATA rather than BLOCKED, and that a defunct
payer short-circuits instead of reading as NO_DOCUMENT forever.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from formulary_scraper import (main as scraper_main, scrub_unreliable_urls,  # noqa: E402
                               split_hits)
from formularyone.discovery.registry import get_registry  # noqa: E402
from formularyone.outcome import EXIT_CODES, Status, classify  # noqa: E402


def site_row(url="https://payer.example/formulary.pdf", rows=100, **kw):
    row = {"formulary_url": url, "drug_record_count": rows,
           "document_kind": "pdf", "url_method": "site_crawl",
           "extract_status": "ok", "formulary_id": "00026001"}
    row.update(kw)
    return row


def gov_row(rows=2212, **kw):
    """Shaped exactly as govfallback._row_for builds it."""
    row = {"formulary_url": "", "drug_record_count": rows,
           "document_kind": "structured",
           "url_method": "cms_part_d_puf (fallback)",
           "verified": True, "formulary_id": "00026001",
           "extract_status": "ok -- from CMS's own filing after the payer's "
                             "site yielded nothing; no document to parse"}
    row.update(kw)
    return row


def empty_row(**kw):
    row = {"formulary_url": "", "drug_record_count": 0, "document_kind": "",
           "url_method": "", "extract_status": "", "formulary_id": ""}
    row.update(kw)
    return row


# -- telling the two kinds of answer apart ---------------------------------

class TestSplitHits:
    def test_a_scraped_row_is_a_site_hit(self):
        site, gov = split_hits([site_row()])
        assert len(site) == 1 and gov == []

    def test_a_government_row_is_not_counted_as_a_url(self):
        """The crux: it has no URL, and that is correct, not a failure."""
        site, gov = split_hits([gov_row()])
        assert site == []
        assert len(gov) == 1

    def test_a_row_with_neither_is_neither(self):
        site, gov = split_hits([empty_row()])
        assert site == [] and gov == []

    def test_a_mixed_run_reports_both(self):
        site, gov = split_hits([site_row(), gov_row(), empty_row()])
        assert len(site) == 1 and len(gov) == 1

    def test_a_url_with_zero_rows_still_counts_as_a_site_hit(self):
        """It is a real document we failed to parse -- a different problem."""
        site, gov = split_hits([site_row(rows=0)])
        assert len(site) == 1 and gov == []


# -- the verdict -----------------------------------------------------------

class TestVerdict:
    def test_government_only_run_is_government_data_not_blocked(self):
        class Wall:
            vendor = "Akamai"

        rows = [gov_row()]
        site, gov = split_hits(rows)
        outcome = classify(urls=len(site), rows=2212, plans=len(rows),
                          plans_resolved=len(site) + len(gov),
                          gov_plans=len(gov), botwalls=[Wall()])
        assert outcome.status == Status.GOVERNMENT_DATA
        assert outcome.exit_code == 0
        assert outcome.expected, "a run that got the drug list is not a failure"
        assert "CMS" in outcome.reason

    def test_a_scraped_run_is_still_working(self):
        rows = [site_row()]
        site, gov = split_hits(rows)
        outcome = classify(urls=len(site), rows=100, plans=len(rows),
                          plans_resolved=1, gov_plans=len(gov))
        assert outcome.status == Status.WORKING

    def test_a_mixed_run_prefers_the_scrape_and_still_records_the_rescue(self):
        rows = [site_row(), gov_row()]
        site, gov = split_hits(rows)
        outcome = classify(urls=len(site), rows=2312, plans=len(rows),
                          plans_resolved=2, gov_plans=len(gov))
        assert outcome.status == Status.WORKING
        assert outcome.as_dict()["gov_plans"] == 1

    def test_a_wall_with_no_government_data_is_still_blocked(self):
        """The fallback must not paper over a genuine dead end."""
        class Wall:
            vendor = "Akamai"

        site, gov = split_hits([empty_row()])
        outcome = classify(urls=len(site), rows=0, plans=1,
                          gov_plans=len(gov), botwalls=[Wall()])
        assert outcome.status == Status.BLOCKED

    def test_gov_plans_appears_in_the_machine_readable_status(self):
        """sweep_payers.py tabulates run_status.json, not prose."""
        d = classify(urls=0, rows=2212, gov_plans=3).as_dict()
        assert d["gov_plans"] == 3
        assert d["status"] == Status.GOVERNMENT_DATA
        assert d["exit_code"] == 0


# -- the scrub must leave government rows alone ----------------------------

class TestScrubLeavesGovernmentRowsAlone:
    def test_a_url_less_government_row_survives(self):
        """`no URL` here means `no document by design`, not `wrong page`."""
        rows = [gov_row()]
        scrub_unreliable_urls(rows)
        assert rows[0]["drug_record_count"] == 2212
        assert not rows[0].get("extract_status", "").startswith("rejected")

    def test_the_scrub_still_removes_a_genuinely_wrong_html_page(self):
        """The Aetna case: an HTML landing page with zero rows."""
        rows = [site_row(url="https://www.aetna.com/2026-exchange-plan.html",
                        rows=0, document_kind="html")]
        scrub_unreliable_urls(rows)
        assert not rows[0]["formulary_url"], \
            "an HTML page with no drug rows is the wrong page"


# -- the defunct short-circuit ---------------------------------------------

class TestDefunctPayer:
    def test_bright_is_flagged_defunct_with_evidence(self):
        recipe = get_registry(refresh=True).get("bright")
        assert recipe is not None
        assert recipe.defunct is True
        assert recipe.defunct_since == "2024-12-31"
        assert recipe.defunct_evidence, "a claim this strong needs a source"

    def test_no_ordinary_payer_is_flagged_defunct(self):
        registry = get_registry(refresh=True)
        for pid in ("humana", "aetna", "cigna", "molina", "emblem", "scan"):
            recipe = registry.get(pid)
            assert recipe is not None and recipe.defunct is False, pid

    def test_defunct_has_its_own_exit_code_distinct_from_no_document(self):
        assert EXIT_CODES[Status.DEFUNCT] != EXIT_CODES[Status.NO_DOCUMENT]
        assert EXIT_CODES[Status.DEFUNCT] != EXIT_CODES[Status.NOT_IN_AREA]

    def test_defunct_run_exits_with_that_code(self, tmp_path, capsys):
        """End to end: the run stops before spending any budget."""
        code = scraper_main(["--payer", "Bright HealthCare",
                            "--no-roster", "--no-drugs",
                            "--yes", "--out", str(tmp_path)])
        assert code == EXIT_CODES[Status.DEFUNCT]
        out = capsys.readouterr().out
        assert "no longer sells health plans" in out
        assert "2024-12-31" in out

    def test_ignore_service_area_overrides_the_short_circuit(self, tmp_path):
        """An operator who insists must still be able to look."""
        code = scraper_main(["--payer", "Bright HealthCare", "--no-roster",
                            "--no-drugs", "--ignore-service-area",
                            "--yes", "--deadline", "1",
                            "--out", str(tmp_path)])
        assert code != EXIT_CODES[Status.DEFUNCT]


# -- the opt-out -----------------------------------------------------------

def test_the_fallback_can_be_turned_off():
    """A large PUF download mid-run must always be refusable."""
    import formulary_scraper

    parser_src = Path(formulary_scraper.__file__).read_text(encoding="utf-8")
    assert "--no-gov-fallback" in parser_src
