"""End-to-end parser tests against the synthetic formulary PDF generator.

Every test here compares the parser's output against ground truth returned
by the fixture generator itself -- never against a hand-transcribed
expectation -- so a change to the fixture and a change to the parser can
never silently drift in the same direction and still pass.
"""
from __future__ import annotations

import time

import pymupdf
import pytest

from formularyone.ingest.classify import classify_pdf
from formularyone.ingest.fingerprint import layout_fingerprint
from formularyone.ingest.layout import infer_template, parse_legend
from formularyone.ingest.parse_pdf import parse_pdf, parse_page

from tests.fixtures.make_formulary_pdf import (
    make_boundary_continuation_pdf, make_formulary_pdf, make_gutter_overflow_pdf,
)


def _records_as_dicts(records):
    return [{
        "name": r.drug_name_raw,
        "tier": r.tier_raw,
        "requirements": r.requirements_raw or "",
        "therapeutic_class": r.therapeutic_class,
    } for r in records]


def _parse(path, doc_id="doc", formulary_key="fk"):
    fp = layout_fingerprint(path)
    template = infer_template(path, fp)
    records = parse_pdf(path, template, doc_id=doc_id, formulary_key=formulary_key)
    return template, records


# ---------------------------------------------------------------------------
# Exact recovery
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("n_drugs,blocks_per_page,seed", [
    (150, 2, 0), (150, 2, 7), (400, 2, 3),
])
def test_exact_recovery_two_block(tmp_path, n_drugs, blocks_per_page, seed):
    path = tmp_path / "formulary.pdf"
    gt = make_formulary_pdf(str(path), n_drugs=n_drugs, blocks_per_page=blocks_per_page, seed=seed)
    _, records = _parse(str(path))
    assert _records_as_dicts(records) == gt["records"]


@pytest.mark.parametrize("seed", [0, 4])
def test_exact_recovery_one_block(tmp_path, seed):
    path = tmp_path / "formulary_1block.pdf"
    gt = make_formulary_pdf(str(path), n_drugs=150, blocks_per_page=1, seed=seed)
    _, records = _parse(str(path))
    assert _records_as_dicts(records) == gt["records"]


def test_gutter_overflow_does_not_corrupt_block_assignment(tmp_path):
    """A requirements cell that visually bleeds into the gutter must still
    parse exactly -- this is the case that breaks naive x-projection gutter
    finders (see parse_pdf.density_gutter_blocks' docstring)."""
    path = tmp_path / "gutter.pdf"
    gt = make_gutter_overflow_pdf(str(path), seed=0)
    template, records = _parse(str(path))
    assert template.block_detection == "header_anchor"
    assert _records_as_dicts(records) == gt["records"]


def test_continuation_across_page_boundary(tmp_path):
    """A wrapped drug name whose second line is the first row of the next
    page must still attach to the record it continues."""
    path = tmp_path / "boundary.pdf"
    gt = make_boundary_continuation_pdf(str(path), seed=0)
    template, records = _parse(str(path))
    assert _records_as_dicts(records) == gt["records"]
    # Sanity: the fixture really does span two pages and the joined record
    # really is the one that spans them (not a coincidental single-line match).
    doc = pymupdf.open(str(path))
    assert doc.page_count >= 2
    spanning = [r for r in records if r.drug_name_raw == "BOUNDARYSPAN 10 MG TABLET"]
    assert len(spanning) == 1


# ---------------------------------------------------------------------------
# Class headings & index pages
# ---------------------------------------------------------------------------
def test_class_headings_become_metadata_not_drug_rows(tmp_path):
    path = tmp_path / "classes.pdf"
    gt = make_formulary_pdf(str(path), n_drugs=120, blocks_per_page=2, class_headings=True, seed=1)
    _, records = _parse(str(path))

    expected_classes = {r["therapeutic_class"] for r in gt["records"]}
    got_classes = {r.therapeutic_class for r in records}
    assert got_classes == expected_classes
    assert None not in got_classes  # every drug in this fixture follows a heading

    drug_names = {r.drug_name_raw for r in records}
    assert not (expected_classes & drug_names)  # no heading text ever emitted as a drug name


def test_index_pages_are_excluded_not_double_counted(tmp_path):
    path = tmp_path / "withindex.pdf"
    gt = make_formulary_pdf(str(path), n_drugs=100, blocks_per_page=2, with_index=True, seed=2)
    template, records = _parse(str(path))
    assert template.index_page_range is not None
    assert len(records) == len(gt["records"])  # not 2x from re-reading the index

    path_noidx = tmp_path / "noindex.pdf"
    gt2 = make_formulary_pdf(str(path_noidx), n_drugs=100, blocks_per_page=2, with_index=False, seed=2)
    _, records2 = _parse(str(path_noidx))
    assert len(records2) == len(gt2["records"])


# ---------------------------------------------------------------------------
# Legend parsing
# ---------------------------------------------------------------------------
def test_parse_legend_maps_codes_to_descriptions():
    text = (
        "REQUIREMENTS AND LIMITATIONS LEGEND\n"
        "PA - Prior Authorization required\n"
        "QL - Quantity Limit applies\n"
        "ST - Step Therapy required\n"
        "B/D - Part B versus Part D coverage determination required\n"
        "LA - Limited Access - available only through certain pharmacies\n"
    )
    legend = parse_legend(text)
    assert legend["PA"] == "Prior Authorization required"
    assert legend["QL"] == "Quantity Limit applies"
    assert legend["ST"] == "Step Therapy required"
    assert legend["B/D"].startswith("Part B versus Part D")
    assert legend["LA"].startswith("Limited Access")


def test_legend_resolves_to_booleans_on_records(tmp_path):
    path = tmp_path / "legend.pdf"
    make_formulary_pdf(str(path), n_drugs=150, blocks_per_page=2, with_legend=True, seed=5)
    template, records = _parse(str(path))
    assert template.legend.get("PA", "").lower().count("prior auth") == 1

    by_code = {"PA": "prior_auth", "QL": "quantity_limit", "ST": "step_therapy",
              "B/D": "part_b_vs_d", "LA": "limited_access"}
    checked = 0
    for r in records:
        if not r.requirements_raw:
            continue
        codes = [c.strip() for c in r.requirements_raw.split(",")]
        for code, flag_name in by_code.items():
            if code in codes:
                assert getattr(r, flag_name) is True, f"{code} should set {flag_name} on {r.drug_name_raw!r}"
                checked += 1
    assert checked > 0  # the fixture actually exercises at least one code


# ---------------------------------------------------------------------------
# classify_pdf
# ---------------------------------------------------------------------------
def test_classify_pdf_text(tmp_path):
    path = tmp_path / "text.pdf"
    make_formulary_pdf(str(path), n_drugs=60, blocks_per_page=2, seed=0)
    result = classify_pdf(str(path))
    assert result["doc_class"] == "TEXT"
    assert result["chars_per_page"] > 600
    assert result["page_count"] > 0


def test_classify_pdf_scanned(tmp_path):
    src_path = tmp_path / "text.pdf"
    make_formulary_pdf(str(src_path), n_drugs=60, blocks_per_page=2, seed=0)
    src = pymupdf.open(str(src_path))
    scan = pymupdf.open()
    for page in src:
        pix = page.get_pixmap(dpi=100)
        p2 = scan.new_page(width=page.rect.width, height=page.rect.height)
        p2.insert_image(p2.rect, pixmap=pix)
    scan_path = tmp_path / "scanned.pdf"
    scan.save(str(scan_path))
    scan.close()
    src.close()

    result = classify_pdf(str(scan_path))
    assert result["doc_class"] == "SCANNED"
    assert result["image_coverage"] > 0.5
    assert result["chars_per_page"] < 100


# ---------------------------------------------------------------------------
# layout_fingerprint
# ---------------------------------------------------------------------------
def test_fingerprint_stable_across_renders(tmp_path):
    p1 = tmp_path / "a1.pdf"
    p2 = tmp_path / "a2.pdf"
    make_formulary_pdf(str(p1), n_drugs=60, blocks_per_page=2, seed=9)
    make_formulary_pdf(str(p2), n_drugs=60, blocks_per_page=2, seed=9)
    assert layout_fingerprint(str(p1)) == layout_fingerprint(str(p2))


def test_fingerprint_differs_for_different_layout(tmp_path):
    p1 = tmp_path / "two_block.pdf"
    p2 = tmp_path / "one_block.pdf"
    make_formulary_pdf(str(p1), n_drugs=60, blocks_per_page=2, seed=9)
    make_formulary_pdf(str(p2), n_drugs=60, blocks_per_page=1, seed=9)
    assert layout_fingerprint(str(p1)) != layout_fingerprint(str(p2))


# ---------------------------------------------------------------------------
# Performance sanity (informational, generous bound to avoid CI flakiness)
# ---------------------------------------------------------------------------
def test_parse_page_is_fast(tmp_path):
    path = tmp_path / "perf.pdf"
    gt = make_formulary_pdf(str(path), n_drugs=400, blocks_per_page=2, seed=0)
    fp = layout_fingerprint(str(path))
    template = infer_template(str(path), fp)
    doc = pymupdf.open(str(path))
    state = {"last_class": None, "last_record": None, "last_blocks": None,
            "doc_id": "d", "formulary_key": "f"}
    idx = set()
    if template.index_page_range:
        idx = set(range(template.index_page_range[0], template.index_page_range[1] + 1))
    pages = [p for p in range(template.first_data_page, template.last_data_page + 1) if p not in idx]

    t0 = time.time()
    for _ in range(3):
        for p in pages:
            parse_page(doc[p - 1], template, dict(state))
    elapsed = time.time() - t0
    ms_per_page = elapsed / (3 * len(pages)) * 1000
    assert ms_per_page < 100  # generously above the ~5-8ms/page measured locally
