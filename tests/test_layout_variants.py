"""Regression tests for the three real-document layout families.

Each test drives the whole heuristic pipeline (fingerprint -> infer_template
-> parse_pdf -> run_qa) over a synthetic fixture that reproduces one
structural trap from a real payer PDF, and compares against ground truth the
fixture itself returns. See ``tests/fixtures/make_layout_variants.py`` for
what each trap is and which production document it was reduced from.
"""
from __future__ import annotations

import pytest

from formularyone.ingest.fingerprint import layout_fingerprint
from formularyone.ingest.layout import infer_template
from formularyone.ingest.parse_list import (
    CODE_GROUP_RE, declares_case_convention, split_codes,
)
from formularyone.ingest.parse_pdf import (
    cluster_rows, effective_header_band, extract_words, find_header_row, parse_pdf,
)
from formularyone.ingest.qa import drop_empty_name_records, run_qa
from formularyone.models import DrugRecord, LayoutTemplate

from tests.fixtures.make_formulary_pdf import make_formulary_pdf
from tests.fixtures.make_layout_variants import (
    make_list_format_pdf, make_long_frontmatter_pdf, make_top_header_pdf,
)


def _run(path):
    template = infer_template(str(path), layout_fingerprint(str(path)))
    records = parse_pdf(str(path), template, doc_id="doc", formulary_key="fk")
    return template, records, run_qa(records, template, doc_meta={})


def _table_rows(records):
    return [{"name": r.drug_name_raw, "tier": r.tier_raw,
             "requirements": r.requirements_raw or "",
             "therapeutic_class": r.therapeutic_class} for r in records]


def _list_rows(records):
    return [{"name": r.drug_name_raw, "requirements": r.requirements_raw,
             "therapeutic_class": r.therapeutic_class,
             "case_convention": r.attrs.get("case_convention")} for r in records]


# ---------------------------------------------------------------------------
# 1. Column header inside the top furniture band (the Aetna trap)
# ---------------------------------------------------------------------------
def test_top_header_exact_recovery(tmp_path):
    path = tmp_path / "top_header.pdf"
    gt = make_top_header_pdf(str(path))
    template, records, qa = _run(path)
    assert _table_rows(records) == gt["records"]
    assert qa.passed, qa.hard_failures


def test_top_header_yields_a_clean_tier_domain(tmp_path):
    """Reading the tier column at the wrong x picks up drug-name fragments and
    produces a domain like ``['2,', '3,', '4,', '5']``."""
    path = tmp_path / "top_header.pdf"
    gt = make_top_header_pdf(str(path))
    template, _, _ = _run(path)
    assert template.tier_domain == gt["tier_domain"]
    assert all(t.isdigit() for t in template.tier_domain)


def test_top_header_row_is_not_suppressed_as_furniture(tmp_path):
    """The band that hides page furniture must be derived from where the
    column header actually is, not from a fixed 40pt guess that swallows it."""
    import pymupdf

    path = tmp_path / "top_header.pdf"
    gt = make_top_header_pdf(str(path))
    doc = pymupdf.open(str(path))
    try:
        page = doc[gt["first_data_page"] - 1]
        rows = cluster_rows(extract_words(page), tol=3.0)
        header = find_header_row(rows, r"drug\s*name")
        assert header is not None
        header_y0 = min(w[1] for w in header)
        # the trap: the header sits inside LayoutTemplate.header_band's default
        assert header_y0 < LayoutTemplate(layout_fp="x").header_band
        band = effective_header_band(rows, r"drug\s*name", 40.0)
        assert band < header_y0
    finally:
        doc.close()


def test_top_header_front_matter_is_not_taken_for_a_data_page(tmp_path):
    """Front-matter prose naming a drug and a tier on different lines must not
    be chosen as first_data_page -- column geometry gets derived from it."""
    path = tmp_path / "top_header.pdf"
    gt = make_top_header_pdf(str(path))
    template, _, _ = _run(path)
    assert template.first_data_page == gt["first_data_page"]
    assert template.last_data_page == gt["last_data_page"]


def test_top_header_wrapped_names_are_joined(tmp_path):
    path = tmp_path / "top_header.pdf"
    make_top_header_pdf(str(path))
    _, records, _ = _run(path)
    wrapped = [r for r in records if (r.attrs or {}).get("wrap_count", 0) >= 2]
    assert wrapped, "fixture must contain names wrapped over three lines"
    assert all(" " in r.drug_name_raw for r in wrapped)


# ---------------------------------------------------------------------------
# 2. List format, no tier column (the Cigna shape)
# ---------------------------------------------------------------------------
def test_list_format_exact_recovery(tmp_path):
    path = tmp_path / "list.pdf"
    gt = make_list_format_pdf(str(path))
    template, records, qa = _run(path)
    assert template.layout_mode == "list"
    assert _list_rows(records) == gt["records"]
    assert qa.passed, qa.hard_failures


def test_list_format_invents_no_tier(tmp_path):
    path = tmp_path / "list.pdf"
    make_list_format_pdf(str(path))
    template, records, qa = _run(path)
    assert template.tier_domain == []
    assert all(r.tier_raw is None and r.tier is None for r in records)
    # a check that cannot apply must be skipped, not failed
    assert qa.checks["tier_domain"]["passed"] is None
    assert "tier_domain" not in qa.hard_failures


def test_list_format_captures_class_headings(tmp_path):
    path = tmp_path / "list.pdf"
    gt = make_list_format_pdf(str(path))
    _, records, _ = _run(path)
    seen = {r.therapeutic_class for r in records}
    assert seen == set(gt["classes"])
    # a "(Cont.)" continuation heading names the same class, not a new one
    assert not any("Cont" in (c or "") for c in seen)
    # a heading that wrapped over two lines is rejoined
    assert "Blood Pressure/Heart Medications" in seen


def test_list_format_captures_codes_and_um_flags(tmp_path):
    path = tmp_path / "list.pdf"
    make_list_format_pdf(str(path))
    _, records, _ = _run(path)
    by_name = {r.drug_name_raw: r for r in records}
    assert by_name["OFEV"].requirements_raw == "PA, QL"
    assert by_name["OFEV"].prior_auth and by_name["OFEV"].quantity_limit
    assert by_name["fenofibrate tablet"].requirements_raw == "ST"
    assert by_name["fenofibrate tablet"].step_therapy
    assert by_name["PAXLOVID"].requirements_raw == "EUA"
    assert by_name["APRETUDE"].requirements_raw is None


def test_list_format_records_the_case_convention(tmp_path):
    path = tmp_path / "list.pdf"
    make_list_format_pdf(str(path))
    template, records, _ = _run(path)
    assert template.case_convention_declared is True
    by_name = {r.drug_name_raw: r for r in records}
    assert by_name["OFEV"].attrs["case_convention"] == "brand"
    assert by_name["atorvastatin"].attrs["case_convention"] == "generic"
    # brand/generic is NOT a tier
    assert by_name["OFEV"].tier is None


def test_list_format_column_grid_and_page_range(tmp_path):
    path = tmp_path / "list.pdf"
    gt = make_list_format_pdf(str(path))
    template, _, _ = _run(path)
    assert template.list_column_starts == gt["column_starts"]
    assert template.n_blocks_per_page == len(gt["column_starts"])
    assert template.first_data_page == gt["first_data_page"]
    assert template.last_data_page == gt["last_data_page"]


def test_list_format_excludes_off_grid_prose(tmp_path):
    """A callout box does not start on the column grid; its prose must never
    become drug records."""
    path = tmp_path / "list.pdf"
    make_list_format_pdf(str(path))
    _, records, _ = _run(path)
    blob = " | ".join(r.drug_name_raw for r in records)
    assert "View your drug list online" not in blob
    assert "up-to-date" not in blob


@pytest.mark.parametrize("builder", ["table", "top_header"])
def test_list_mode_does_not_trigger_on_table_layouts(tmp_path, builder):
    path = tmp_path / f"{builder}.pdf"
    if builder == "table":
        make_formulary_pdf(str(path), n_drugs=120, blocks_per_page=2, seed=1)
    else:
        make_top_header_pdf(str(path))
    template, _, _ = _run(path)
    assert template.layout_mode == "table"


def test_code_group_regex_ignores_name_parentheticals():
    """Only an all-uppercase, comma-separated group is a code group."""
    assert split_codes("OFEV (PA, QL)") == ("OFEV", "PA, QL")
    assert split_codes("Cancer (Cont.)") == ("Cancer (Cont.)", None)
    assert split_codes("OMNIPOD 5 (G6-LIBRE 2 PLUS)") == ("OMNIPOD 5 (G6-LIBRE 2 PLUS)", None)
    assert split_codes("x (by MYLAN SPECIALTY, TEVA USA)")[1] is None
    assert not CODE_GROUP_RE.search("(GEN 5)")


def test_case_convention_declaration_detection():
    assert declares_case_convention(
        "Generic medications are listed in all lowercase letters and brand-name "
        "medications are listed in all CAPITAL letters.")
    assert not declares_case_convention("Drugs are listed in alphabetical order.")


# ---------------------------------------------------------------------------
# 3. Long front matter + back-matter index (the CDPHP trap)
# ---------------------------------------------------------------------------
def test_long_frontmatter_exact_recovery(tmp_path):
    path = tmp_path / "frontmatter.pdf"
    gt = make_long_frontmatter_pdf(str(path))
    template, records, qa = _run(path)
    assert _table_rows(records) == gt["records"]
    assert qa.passed, qa.hard_failures


def test_long_frontmatter_page_coverage_uses_the_observed_range(tmp_path):
    """Front and back matter inside the inferred range are not holes."""
    path = tmp_path / "frontmatter.pdf"
    gt = make_long_frontmatter_pdf(str(path))
    _, records, qa = _run(path)
    cov = qa.checks["page_coverage"]
    assert cov["passed"] is True, cov["detail"]
    assert cov["value"]["data_range"] == [gt["first_data_page"], gt["last_data_page"]]
    assert cov["value"]["missing"] == []
    # the index really is long enough to have been a 20+ page "gap"
    assert gt["n_pages"] - gt["last_data_page"] >= 20


def test_long_frontmatter_index_pages_produce_no_rows(tmp_path):
    path = tmp_path / "frontmatter.pdf"
    gt = make_long_frontmatter_pdf(str(path))
    _, records, _ = _run(path)
    assert max(r.page_no for r in records) <= gt["last_data_page"]
    assert min(r.page_no for r in records) >= gt["first_data_page"]


# ---------------------------------------------------------------------------
# Empty-name rows: a rate, and dropped from the output
# ---------------------------------------------------------------------------
def _rec(name, page_no=1):
    return DrugRecord(formulary_key="fk", source="payer_site", drug_name_raw=name,
                      tier_raw="1", tier=1, page_no=page_no, attrs={"wrap_count": 0})


def test_empty_names_tolerates_a_low_rate_and_fails_a_high_one():
    template = LayoutTemplate(layout_fp="x", first_data_page=1, last_data_page=1,
                              tier_domain=["1"])
    low = [_rec(f"DRUG {i}") for i in range(99)] + [_rec("")]
    qa = run_qa(low, template, doc_meta={"min_rows": 5})
    assert qa.checks["empty_names"]["passed"] is True
    assert "empty_names" not in qa.hard_failures

    high = [_rec(f"DRUG {i}") for i in range(90)] + [_rec("") for _ in range(10)]
    qa = run_qa(high, template, doc_meta={"min_rows": 5})
    assert qa.checks["empty_names"]["passed"] is False
    assert "empty_names" in qa.hard_failures


def test_drop_empty_name_records_removes_only_nameless_rows():
    records = [_rec("A"), _rec(""), _rec("  "), _rec("B")]
    kept = drop_empty_name_records(records)
    assert [r.drug_name_raw for r in kept] == ["A", "B"]
