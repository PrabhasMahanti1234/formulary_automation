"""End-to-end orchestrator tests: fetch -> classify -> parse -> QA -> persist.

Everything runs against an in-memory Store and a Fetcher whose one URL is
served from a local fixture file -- no network access anywhere in this file.
"""
from __future__ import annotations

from formularyone.config import Settings
from formularyone.db import Store
from formularyone.http import Fetcher
from formularyone.ingest.extract import DocumentExtractor
from formularyone.ingest.fingerprint import layout_fingerprint
from formularyone.ingest.layout import infer_template

from tests.fixtures.make_formulary_pdf import make_formulary_pdf

URL = "https://payer.example.test/formulary/2026-comprehensive.pdf"


def _settings(tmp_path) -> Settings:
    return Settings(
        dsn="sqlite:///:memory:",
        data_dir=tmp_path,
        cache_dir=tmp_path / "cache",
        docs_dir=tmp_path / "docs",
        export_dir=tmp_path / "export",
        fixtures_dir=tmp_path / "fixtures",
    )


def _make_extractor(tmp_path, pdf_path):
    settings = _settings(tmp_path)
    store = Store(dsn="sqlite:///:memory:")
    fetcher = Fetcher(settings=settings)
    fetcher.register_fixture(URL, str(pdf_path))
    return DocumentExtractor(store, fetcher, settings=settings), store


def test_ingest_url_downloads_and_persists_document(tmp_path):
    pdf_path = tmp_path / "src" / "formulary.pdf"
    make_formulary_pdf(str(pdf_path), n_drugs=60, blocks_per_page=2, seed=0)
    extractor, store = _make_extractor(tmp_path, pdf_path)

    doc = extractor.ingest_url(URL, payer_id="healthpartners", plan_year=2026)
    assert doc.kind == "pdf"
    assert doc.local_path is not None
    assert doc.error is None

    row = store.get_document(doc.doc_id)
    assert row is not None
    assert row["url"] == URL
    assert row["payer_id"] == "healthpartners"


def test_extract_persists_records_and_is_idempotent(tmp_path):
    pdf_path = tmp_path / "src" / "formulary.pdf"
    gt = make_formulary_pdf(str(pdf_path), n_drugs=80, blocks_per_page=2, seed=1)
    extractor, store = _make_extractor(tmp_path, pdf_path)

    doc = extractor.ingest_url(URL)
    fk = "healthpartners-h4882-009-2026"

    result = extractor.extract(doc, formulary_key=fk)
    assert result.error is None
    assert result.qa.passed
    assert len(result.records) == len(gt["records"])

    rows = store.query("SELECT * FROM drug_records WHERE formulary_key=?", (fk,))
    assert len(rows) == len(gt["records"])

    # Re-running must be idempotent: same row count, no duplicates accrued.
    result2 = extractor.extract(doc, formulary_key=fk)
    assert result2.qa.passed
    rows2 = store.query("SELECT * FROM drug_records WHERE formulary_key=?", (fk,))
    assert len(rows2) == len(rows)
    assert sorted((r["drug_name_raw"], r["tier_raw"]) for r in rows2) == \
        sorted((r["drug_name_raw"], r["tier_raw"]) for r in rows)


def test_extract_writes_qa_findings(tmp_path):
    pdf_path = tmp_path / "src" / "formulary.pdf"
    make_formulary_pdf(str(pdf_path), n_drugs=50, blocks_per_page=2, seed=2)
    extractor, store = _make_extractor(tmp_path, pdf_path)
    doc = extractor.ingest_url(URL)

    result = extractor.extract(doc, formulary_key="fk-findings")
    assert result.qa.passed
    # A clean fixture should still be allowed to log soft informational
    # findings, but must log nothing that blocked persistence.
    findings = store.query("SELECT * FROM qa_findings WHERE doc_id=?", (doc.doc_id,))
    assert all(f["severity"] != "hard" for f in findings)


def test_extract_does_not_persist_on_hard_qa_failure(tmp_path):
    """A corrupted cached template (impossible tier domain) must make every
    row fail to parse as a drug, trip row_count_floor/tier_domain, and the
    extractor must persist nothing for that formulary_key."""
    pdf_path = tmp_path / "src" / "formulary.pdf"
    make_formulary_pdf(str(pdf_path), n_drugs=60, blocks_per_page=2, seed=3)
    extractor, store = _make_extractor(tmp_path, pdf_path)
    doc = extractor.ingest_url(URL)
    fk = "fk-corrupted"

    # Seed the template cache with a corrupted template under the exact
    # fingerprint extract() will compute, so infer_template's cache hit
    # short-circuits straight to the corrupted recipe.
    layout_fp = layout_fingerprint(doc.local_path)
    good_template = infer_template(doc.local_path, layout_fp)
    bad = good_template.model_copy(update={"tier_domain": ["9"]})
    store.put_template(bad)

    result = extractor.extract(doc, formulary_key=fk)
    assert result.qa.passed is False
    assert result.error is not None
    assert result.records == []

    rows = store.query("SELECT * FROM drug_records WHERE formulary_key=?", (fk,))
    assert rows == []
    findings = store.query("SELECT * FROM qa_findings WHERE doc_id=? AND severity='hard'", (doc.doc_id,))
    assert len(findings) > 0


def test_extract_scanned_pdf_returns_ocr_required_error(tmp_path):
    import pymupdf

    src_path = tmp_path / "src" / "text.pdf"
    make_formulary_pdf(str(src_path), n_drugs=30, blocks_per_page=2, seed=0)
    src = pymupdf.open(str(src_path))
    scan = pymupdf.open()
    for page in src:
        pix = page.get_pixmap(dpi=100)
        p2 = scan.new_page(width=page.rect.width, height=page.rect.height)
        p2.insert_image(p2.rect, pixmap=pix)
    scan_path = tmp_path / "src" / "scanned.pdf"
    scan.save(str(scan_path))
    scan.close()
    src.close()

    extractor, store = _make_extractor(tmp_path, scan_path)
    doc = extractor.ingest_url(URL)
    result = extractor.extract(doc, formulary_key="fk-scanned")
    assert result.error == "scanned: OCR required"
    assert result.records == []
    rows = store.query("SELECT * FROM drug_records WHERE formulary_key=?", ("fk-scanned",))
    assert rows == []
