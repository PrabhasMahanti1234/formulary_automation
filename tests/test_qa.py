"""QA gate tests: every check is exercised against hand-built record sets.

None of these rely on the parser producing a corrupted output -- each test
constructs `DrugRecord`s directly so the check under test is isolated from
everything else in the pipeline.
"""
from __future__ import annotations

from formularyone.ingest.qa import HARD_CHECKS, run_qa
from formularyone.models import DrugRecord, LayoutTemplate

SOURCE = "payer_site"


def _template(**overrides) -> LayoutTemplate:
    base = dict(
        layout_fp="lf-test", n_blocks_per_page=2, tier_domain=["1", "2", "3", "4", "5"],
        legend={"PA": "Prior Authorization required", "QL": "Quantity Limit applies"},
        first_data_page=1, last_data_page=3, index_page_range=None,
    )
    base.update(overrides)
    return LayoutTemplate(**base)


def _rec(name="DRUGX 10 MG TABLET", tier="2", req=None, cls=None, page=1, **attrs) -> DrugRecord:
    a = {"wrap_count": 0}
    a.update(attrs)
    return DrugRecord(formulary_key="fk", source=SOURCE, drug_name_raw=name, tier_raw=tier,
                      tier=int(tier) if tier and tier.isdigit() else None,
                      requirements_raw=req, therapeutic_class=cls, page_no=page, attrs=a)


def _clean_records(n=20, pages=(1, 2, 3)):
    out = []
    names = [f"DRUG{i:03d} 10 MG TABLET" for i in range(n)]
    names.sort()
    for i, name in enumerate(names):
        out.append(_rec(name=name, tier=str((i % 5) + 1), req="PA" if i % 4 == 0 else None,
                        cls="ANALGESICS", page=pages[i % len(pages)]))
    return out


def test_clean_records_pass_everything():
    records = _clean_records(30)
    qa = run_qa(records, _template(last_data_page=3), doc_meta={"min_rows": 5})
    assert qa.passed
    assert qa.hard_failures == []
    assert qa.row_count == 30


# ---------------------------------------------------------------------------
# HARD checks
# ---------------------------------------------------------------------------
def test_tier_domain_fails_on_out_of_domain_tiers():
    records = _clean_records(20)
    for r in records[:15]:
        r.tier_raw = "9"  # not in the template's tier_domain
    qa = run_qa(records, _template(), doc_meta={"min_rows": 5})
    assert qa.checks["tier_domain"]["passed"] is False
    assert "tier_domain" in qa.hard_failures
    assert not qa.passed


def test_continuation_sanity_fails_on_long_names():
    records = _clean_records(20)
    for r in records[:3]:  # >5% of rows, so the p95 percentile is actually pulled past 120
        r.drug_name_raw = "X" * 200
    qa = run_qa(records, _template(), doc_meta={"min_rows": 5})
    assert qa.checks["continuation_sanity"]["passed"] is False
    assert "continuation_sanity" in qa.hard_failures


def test_continuation_sanity_tolerates_a_few_multi_form_names():
    """One multi-form name in 20 is normal in real formularies, not a defect.

    A production Humana drug list has ~1.3% of rows naming two dosage forms
    (kits, "TABLET, IR, DR, BIPHASIC"), so a zero-tolerance rule rejected
    perfectly good extractions.
    """
    records = _clean_records(20)
    records[0].drug_name_raw = "WEIRDDRUG TABLET 10 MG TABLET"  # "TABLET" twice
    qa = run_qa(records, _template(), doc_meta={"min_rows": 5})
    assert qa.checks["continuation_sanity"]["passed"] is True
    assert qa.checks["continuation_sanity"]["value"]["double_dosage_form_rate"] == 0.05


def test_continuation_sanity_fails_when_double_dosage_forms_are_systematic():
    """A column boundary error welds rows together across the whole document."""
    records = _clean_records(20)
    for r in records[:6]:  # 30% -- far above the 5% tolerance
        r.drug_name_raw = f"{r.drug_name_raw} EXTRA 5 MG TABLET"
    qa = run_qa(records, _template(), doc_meta={"min_rows": 5})
    assert qa.checks["continuation_sanity"]["passed"] is False
    assert "continuation_sanity" in qa.hard_failures


def test_continuation_sanity_fails_on_high_wrap_rate():
    records = _clean_records(10)
    for r in records[:8]:
        r.attrs["wrap_count"] = 5  # way more continuation lines than new rows
    qa = run_qa(records, _template(), doc_meta={"min_rows": 5})
    assert qa.checks["continuation_sanity"]["passed"] is False
    assert qa.checks["continuation_sanity"]["value"]["continuation_rate"] > 0.40


def test_page_coverage_tolerates_an_isolated_empty_page():
    """A section divider inside the data range holds no drug rows. That must
    not fail the document."""
    records = _clean_records(9, pages=(1, 3))  # page 2 of 1..3 never appears
    qa = run_qa(records, _template(last_data_page=3), doc_meta={"min_rows": 5})
    assert qa.checks["page_coverage"]["passed"] is True
    assert qa.checks["page_coverage"]["value"]["missing"] == [2]
    assert qa.checks["page_coverage"]["value"]["data_range"] == [1, 3]


def test_page_coverage_tolerates_trailing_front_or_back_matter():
    """first/last data page are inferred, so pages of front/back matter
    routinely fall inside the declared range and produce no rows. The data
    range is derived from where rows actually appear, so those are not
    counted as missing (see qa._observed_data_range)."""
    records = _clean_records(9, pages=(1, 2))  # page 3 of 1..3 is back matter
    qa = run_qa(records, _template(last_data_page=3), doc_meta={"min_rows": 5})
    assert qa.checks["page_coverage"]["passed"] is True
    assert qa.checks["page_coverage"]["value"]["data_range"] == [1, 2]
    assert qa.checks["page_coverage"]["value"]["missing"] == []


def test_page_coverage_fails_on_a_run_of_empty_pages():
    """A long run of empty pages *between* pages that did produce rows is a
    real parsing gap; deriving the data range from the rows must not let the
    document pass by silently keeping only the half that worked."""
    records = _clean_records(12, pages=(1, 2, 3, 8, 9, 10))
    qa = run_qa(records, _template(last_data_page=10), doc_meta={"min_rows": 5})
    assert qa.checks["page_coverage"]["passed"] is False
    assert qa.checks["page_coverage"]["value"]["stray_page_rate"] > 0.10
    assert "page_coverage" in qa.hard_failures


def test_row_count_floor_fails_below_minimum():
    records = _clean_records(3)
    qa = run_qa(records, _template(last_data_page=1), doc_meta={"min_rows": 10})
    assert qa.checks["row_count_floor"]["passed"] is False
    assert "row_count_floor" in qa.hard_failures


def test_empty_names_fails_on_blank_name():
    records = _clean_records(10)
    records[3].drug_name_raw = "   "
    qa = run_qa(records, _template(last_data_page=1), doc_meta={"min_rows": 5})
    assert qa.checks["empty_names"]["passed"] is False
    assert "empty_names" in qa.hard_failures


def test_index_reconciliation_fails_on_large_discrepancy():
    records = _clean_records(50)
    qa = run_qa(records, _template(last_data_page=1), doc_meta={"index_count": 200, "min_rows": 5})
    assert qa.checks["index_reconciliation"]["passed"] is False
    assert "index_reconciliation" in qa.hard_failures


def test_index_reconciliation_skipped_without_index_count():
    records = _clean_records(50)
    qa = run_qa(records, _template(last_data_page=1), doc_meta={"min_rows": 5})
    assert qa.checks["index_reconciliation"]["passed"] is None
    assert "index_reconciliation" not in qa.hard_failures


def test_index_reconciliation_passes_within_tolerance():
    records = _clean_records(100)
    qa = run_qa(records, _template(last_data_page=1), doc_meta={"index_count": 101, "min_rows": 5})
    assert qa.checks["index_reconciliation"]["passed"] is True


# ---------------------------------------------------------------------------
# SOFT checks (do not fail qa.passed on their own)
# ---------------------------------------------------------------------------
def test_alphabetical_monotonicity_soft_failure_does_not_block_passed():
    records = _clean_records(20)
    # Scramble within the single class group to create many violations.
    records_rev = list(reversed(records))
    for r, orig in zip(records_rev, records):
        r.page_no = orig.page_no
    qa = run_qa(records_rev, _template(last_data_page=3), doc_meta={"min_rows": 5})
    assert qa.checks["alphabetical_monotonicity"]["passed"] is False
    assert "alphabetical_monotonicity" not in HARD_CHECKS
    assert "alphabetical_monotonicity" in qa.soft_warnings
    assert qa.passed  # a soft failure alone must not flip qa.passed


def test_requirement_code_closure_fails_on_unknown_code():
    records = _clean_records(10)
    records[0].requirements_raw = "ZZ"  # not in the template's legend
    qa = run_qa(records, _template(last_data_page=1), doc_meta={"min_rows": 5})
    assert qa.checks["requirement_code_closure"]["passed"] is False
    assert "ZZ" in qa.checks["requirement_code_closure"]["value"]
    assert "requirement_code_closure" not in HARD_CHECKS
    assert qa.passed


def test_duplicate_rows_detected():
    records = _clean_records(10)
    dup = _rec(name=records[0].drug_name_raw, tier=records[0].tier_raw,
              req=records[0].requirements_raw, page=1)
    records.append(dup)
    qa = run_qa(records, _template(last_data_page=1), doc_meta={"min_rows": 5})
    assert qa.checks["duplicate_rows"]["value"] > 0
    assert "duplicate_rows" not in HARD_CHECKS


def test_cms_cross_check_skipped_when_no_reference():
    records = _clean_records(10)
    qa = run_qa(records, _template(last_data_page=1), doc_meta={"min_rows": 5}, cms_reference=None)
    assert qa.checks["cms_cross_check"]["passed"] is None


def test_cms_cross_check_fails_on_low_tier_agreement():
    records = _clean_records(10)
    for r in records:
        r.rxcui = f"rx{r.drug_name_raw}"
    cms_reference = [
        {"drug_name_raw": r.drug_name_raw, "rxcui": r.rxcui,
        "tier": (int(r.tier_raw) % 5) + 1,  # deliberately wrong tier every time
        "prior_auth": bool(r.prior_auth), "step_therapy": False, "quantity_limit": False}
        for r in records
    ]
    qa = run_qa(records, _template(last_data_page=1), doc_meta={"min_rows": 5},
               cms_reference=cms_reference)
    assert qa.checks["cms_cross_check"]["passed"] is False
    assert "cms_cross_check" not in HARD_CHECKS
    assert qa.passed


def test_cms_cross_check_passes_on_full_agreement():
    records = _clean_records(10)
    for r in records:
        r.rxcui = f"rx{r.drug_name_raw}"
    cms_reference = [
        {"drug_name_raw": r.drug_name_raw, "rxcui": r.rxcui, "tier": r.tier,
        "prior_auth": bool(r.prior_auth), "step_therapy": bool(r.step_therapy),
        "quantity_limit": bool(r.quantity_limit)}
        for r in records
    ]
    qa = run_qa(records, _template(last_data_page=1), doc_meta={"min_rows": 5},
               cms_reference=cms_reference)
    assert qa.checks["cms_cross_check"]["passed"] is True


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------
def test_hard_and_soft_partition_matches_declared_set():
    records = _clean_records(10)
    qa = run_qa(records, _template(last_data_page=1), doc_meta={"min_rows": 5})
    for name in qa.checks:
        if name in HARD_CHECKS:
            assert name not in qa.soft_warnings or qa.checks[name]["passed"] is False
    assert set(qa.checks) >= HARD_CHECKS
