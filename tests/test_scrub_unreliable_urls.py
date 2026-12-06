"""`verified=True` is a text/URL confidence score, not proof of a drug table.

Real evidence: in a live validation run, Aetna's top "verified" candidate
(confidence 0.61) for an HMO C-SNP plan was
``.../find-a-medication/2026-aetna-health-exchange-plan.html`` -- an ACA
MARKETPLACE exchange-plan landing page, not a Medicare formulary -- with zero
extracted drug rows. The old scrub rule explicitly skipped any row where
``verified is True``, so that wrong URL sat in the output CSV looking like a
real answer, silently, right alongside the payer's actual, correct formulary
rows for other plans.

The fix keys off document *kind*, not the verification flag: an HTML page
with zero rows is almost always the wrong page entirely (a real formulary is
a PDF/XLSX/CSV table); a PDF/XLSX/CSV with zero rows is the right kind of
artifact that the parser failed to read, so its URL survives -- flagged, not
silently presented as clean.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from formulary_scraper import scrub_unreliable_urls  # noqa: E402


def _row(**over):
    base = {
        "payer_name": "Test Payer", "plan_name": "Test Plan",
        "formulary_url": "https://example.com/doc", "url_confidence": 0.6,
        "url_method": "sitemap", "verified": True, "drug_record_count": 0,
        "document_sha256": "abc123", "document_kind": "pdf",
    }
    base.update(over)
    return base


class TestTheRealAetnaCase:
    def test_a_verified_html_landing_page_with_zero_rows_is_scrubbed(self):
        """The exact bug: verified=True used to be an automatic exemption."""
        row = _row(
            formulary_url="https://www.aetna.com/individuals-families/"
                          "find-a-medication/2026-aetna-health-exchange-plan.html",
            url_confidence=0.606, url_method="sitemap", verified=True,
            drug_record_count=0, document_kind="html")
        rows = [row]
        scrub_unreliable_urls(rows)
        assert rows[0]["formulary_url"] == "", (
            "a verified HTML landing page with 0 drug rows was NOT scrubbed "
            "-- the exact bug this test guards against")
        assert rows[0]["url_confidence"] == ""
        assert rows[0]["url_method"] == ""
        assert rows[0]["document_sha256"] == ""
        assert "landing/marketing page" in rows[0]["extract_status"]

    def test_an_unverified_html_page_with_zero_rows_is_also_scrubbed(self):
        """The pre-existing case must keep working."""
        row = _row(verified=False, document_kind="html", drug_record_count=0)
        rows = [row]
        scrub_unreliable_urls(rows)
        assert rows[0]["formulary_url"] == ""


class TestARealDocumentTheParserFailedOn:
    def test_a_verified_pdf_with_zero_rows_keeps_its_url(self):
        """Devoted's case: a real PDF, just not one our parser can read yet."""
        row = _row(document_kind="pdf", drug_record_count=0, verified=True,
                   formulary_url="https://www.devoted.com/.../2026-pa-list.pdf")
        rows = [row]
        scrub_unreliable_urls(rows)
        assert rows[0]["formulary_url"] != "", (
            "a real PDF that merely failed to parse should not be scrubbed "
            "the same way as a wrong-page HTML result")
        assert "extracted 0 drug rows" in rows[0]["extract_status"]
        assert "PDF" in rows[0]["extract_status"]

    def test_an_unverified_pdf_with_zero_rows_also_keeps_its_url(self):
        row = _row(document_kind="pdf", drug_record_count=0, verified=False)
        rows = [row]
        scrub_unreliable_urls(rows)
        assert rows[0]["formulary_url"] != ""

    def test_xlsx_and_csv_get_the_same_treatment_as_pdf(self):
        for kind in ("xlsx", "csv"):
            rows = [_row(document_kind=kind, drug_record_count=0)]
            scrub_unreliable_urls(rows)
            assert rows[0]["formulary_url"] != "", kind
            assert kind.upper() in rows[0]["extract_status"]


class TestUntouchedCases:
    def test_a_row_with_real_drug_rows_is_left_completely_alone(self):
        row = _row(drug_record_count=6347, document_kind="pdf")
        original = dict(row)
        rows = [row]
        scrub_unreliable_urls(rows)
        assert rows[0] == original

    def test_a_row_with_no_url_is_skipped(self):
        row = _row(formulary_url="", drug_record_count=0)
        rows = [row]
        scrub_unreliable_urls(rows)  # must not raise
        assert rows[0]["formulary_url"] == ""
        assert "extract_status" not in rows[0]

    def test_an_unknown_document_kind_is_treated_as_a_landing_page(self):
        """Absent/unrecognised kind is the conservative default: scrub it."""
        row = _row(document_kind="", drug_record_count=0)
        rows = [row]
        scrub_unreliable_urls(rows)
        assert rows[0]["formulary_url"] == ""

    def test_empty_list_does_nothing(self):
        scrub_unreliable_urls([])  # must not raise
