"""Offline tests for formularyone.pipeline.export."""
from __future__ import annotations

import csv
from datetime import datetime, timezone

import pytest

from formularyone.db import Store
from formularyone.models import (
    DrugRecord, FormularyDocument, GeoScope, Plan, PlanDocumentLink, PlanKey,
    Verification,
)
from formularyone.pipeline.export import (
    DRUG_CSV_COLUMNS, PLAN_CSV_COLUMNS, coverage_report, export_drugs_csv,
    export_parquet, export_plans_csv,
)

UTC = timezone.utc


@pytest.fixture
def store(tmp_path):
    return Store(f"sqlite:///{tmp_path}/formularyone.db")


def _make_plan(payer_id="acme", contract_id="H1234", plan_id="001",
               formulary_id="00012345", plan_year=2026, geo=None) -> Plan:
    return Plan(
        key=PlanKey(lob="medicare_advantage", plan_year=plan_year,
                   contract_id=contract_id, plan_id=plan_id, segment_id="000"),
        payer_id=payer_id, payer_name="Acme Health", plan_name="Acme Gold HMO",
        plan_type="HMO", formulary_id=formulary_id,
        geo=geo or [],
    )


def _link_document(store, plan_uid, doc_id="d1", url="https://example.com/formulary.pdf",
                   sha256="abc123def456", confidence=0.92, method="payer_adapter",
                   verified=True, discovered_at=None):
    doc = FormularyDocument(doc_id=doc_id, url=url, kind="pdf", sha256=sha256)
    store.upsert_document(doc)
    link = PlanDocumentLink(
        plan_uid=plan_uid, doc_id=doc_id, method=method, confidence=confidence,
        verification=Verification(verified=verified, confidence=confidence),
        is_primary=True, discovered_at=discovered_at or datetime(2026, 1, 15, tzinfo=UTC),
    )
    store.link_plan_document(link)
    return doc


# ---------------------------------------------------------------------------
# export_plans_csv
# ---------------------------------------------------------------------------
def test_export_plans_csv_header(store, tmp_path):
    out = tmp_path / "plans.csv"
    n = export_plans_csv(store, out, plan_year=2026)
    assert n == 0
    with open(out, newline="", encoding="utf-8") as fh:
        header = next(csv.reader(fh))
    assert header == PLAN_CSV_COLUMNS


def test_export_plans_csv_one_populated_row_field_by_field(store, tmp_path):
    plan = _make_plan(geo=[GeoScope(state_code="MN", county_fips="27053",
                                     county_name="Hennepin")])
    store.upsert_plans([plan])
    store.upsert_zip_county([{
        "zip5": "55401", "county_fips": "27053", "state_code": "MN",
        "city": "Minneapolis", "county_name": "Hennepin",
    }])
    discovered = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    _link_document(store, plan.uid(), discovered_at=discovered)
    store.insert_drug_records([
        DrugRecord(formulary_key="00012345", source="cms_part_d_puf",
                  drug_name_raw=f"DRUG {i}")
        for i in range(3)
    ])

    out = tmp_path / "plans.csv"
    n = export_plans_csv(store, out, plan_year=2026)
    assert n == 1

    with open(out, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    row = rows[0]
    assert row["payer_name"] == "Acme Health"
    assert row["line_of_business"] == "medicare_advantage"
    assert row["plan_name"] == "Acme Gold HMO"
    assert row["plan_type"] == "HMO"
    assert row["contract_id"] == "H1234"
    assert row["plan_id"] == "001"
    assert row["segment_id"] == "000"
    assert row["plan_year"] == "2026"
    assert row["state"] == "MN"
    assert row["county"] == "Hennepin"
    assert row["zip_code"] == "55401"
    assert row["formulary_id"] == "00012345"
    assert row["formulary_url"] == "https://example.com/formulary.pdf"
    assert float(row["url_confidence"]) == pytest.approx(0.92)
    assert row["url_method"] == "payer_adapter"
    assert row["drug_record_count"] == "3"
    assert row["document_sha256"] == "abc123def456"
    assert row["last_verified"] == discovered.isoformat()


def test_export_plans_csv_zip_expansion(store, tmp_path):
    plan = _make_plan(geo=[GeoScope(state_code="MN", county_fips="27053",
                                     county_name="Hennepin")])
    store.upsert_plans([plan])
    # A county can map to more than one ZIP; each should become its own row.
    store.upsert_zip_county([
        {"zip5": "55401", "county_fips": "27053", "state_code": "MN"},
        {"zip5": "55402", "county_fips": "27053", "state_code": "MN"},
    ])

    out = tmp_path / "plans.csv"
    n = export_plans_csv(store, out, plan_year=2026)
    assert n == 2
    with open(out, newline="", encoding="utf-8") as fh:
        zips = sorted(r["zip_code"] for r in csv.DictReader(fh))
    assert zips == ["55401", "55402"]


def test_export_plans_csv_no_geo_match_blank_county_zip(store, tmp_path):
    # plan_geo present but no zip_county row for that FIPS -> one row,
    # county from plan_geo, zip blank.
    plan = _make_plan(geo=[GeoScope(state_code="TX", county_fips="48201",
                                     county_name="Harris")])
    store.upsert_plans([plan])

    out = tmp_path / "plans.csv"
    n = export_plans_csv(store, out, plan_year=2026)
    assert n == 1
    with open(out, newline="", encoding="utf-8") as fh:
        row = next(csv.DictReader(fh))
    assert row["state"] == "TX"
    assert row["county"] == "Harris"
    assert row["zip_code"] == ""
    assert row["formulary_url"] == ""
    assert row["drug_record_count"] == "0"


def test_export_plans_csv_no_geo_at_all_one_row(store, tmp_path):
    plan = _make_plan(geo=[])
    store.upsert_plans([plan])
    out = tmp_path / "plans.csv"
    n = export_plans_csv(store, out, plan_year=2026)
    assert n == 1
    with open(out, newline="", encoding="utf-8") as fh:
        row = next(csv.DictReader(fh))
    assert row["state"] == ""
    assert row["county"] == ""
    assert row["zip_code"] == ""


def test_export_plans_csv_lob_filter(store, tmp_path):
    ma_plan = _make_plan(contract_id="H1111", plan_id="001")
    pdp_plan = Plan(
        key=PlanKey(lob="medicare_pdp", plan_year=2026, contract_id="S1111", plan_id="002"),
        payer_id="acme", payer_name="Acme Health", plan_name="Acme PDP",
    )
    store.upsert_plans([ma_plan, pdp_plan])
    out = tmp_path / "plans.csv"
    n = export_plans_csv(store, out, plan_year=2026, lob="medicare_pdp")
    assert n == 1
    with open(out, newline="", encoding="utf-8") as fh:
        row = next(csv.DictReader(fh))
    assert row["line_of_business"] == "medicare_pdp"


# ---------------------------------------------------------------------------
# export_drugs_csv
# ---------------------------------------------------------------------------
def test_export_drugs_csv_header_and_rows(store, tmp_path):
    store.insert_drug_records([
        DrugRecord(formulary_key="F1", source="manual", drug_name_raw="DRUG A", tier=1),
        DrugRecord(formulary_key="F2", source="manual", drug_name_raw="DRUG B", tier=2),
    ])
    out = tmp_path / "drugs.csv"
    n = export_drugs_csv(store, out)
    assert n == 2
    with open(out, newline="", encoding="utf-8") as fh:
        reader = csv.reader(fh)
        header = next(reader)
        assert header == DRUG_CSV_COLUMNS
        assert sum(1 for _ in reader) == 2


def test_export_drugs_csv_formulary_key_filter(store, tmp_path):
    store.insert_drug_records([
        DrugRecord(formulary_key="F1", source="manual", drug_name_raw="DRUG A"),
        DrugRecord(formulary_key="F2", source="manual", drug_name_raw="DRUG B"),
    ])
    out = tmp_path / "drugs.csv"
    n = export_drugs_csv(store, out, formulary_key="F1")
    assert n == 1
    with open(out, newline="", encoding="utf-8") as fh:
        row = next(csv.DictReader(fh))
    assert row["formulary_key"] == "F1"


def test_export_drugs_csv_empty(store, tmp_path):
    out = tmp_path / "drugs.csv"
    n = export_drugs_csv(store, out)
    assert n == 0
    with open(out, newline="", encoding="utf-8") as fh:
        header = next(csv.reader(fh))
    assert header == DRUG_CSV_COLUMNS


# ---------------------------------------------------------------------------
# export_parquet (pyarrow/fastparquet unavailable in this offline sandbox ->
# exercises the documented CSV fallback path)
# ---------------------------------------------------------------------------
def test_export_parquet_falls_back_to_csv_without_engine(store, tmp_path):
    plan = _make_plan()
    store.upsert_plans([plan])
    out_dir = tmp_path / "parquet_out"
    result = export_parquet(store, out_dir, plan_year=2026)
    assert result["rows"] == 1
    assert result["partitions"] == 1
    if result["fallback"]:
        assert result["format"] == "csv"
        found = list(out_dir.rglob("part.csv"))
        assert len(found) == 1
    else:
        found = list(out_dir.rglob("part.parquet"))
        assert len(found) == 1


def test_export_parquet_empty_db(store, tmp_path):
    out_dir = tmp_path / "parquet_out"
    result = export_parquet(store, out_dir, plan_year=2026)
    assert result["rows"] == 0
    assert result["partitions"] == 0


# ---------------------------------------------------------------------------
# coverage_report
# ---------------------------------------------------------------------------
def test_coverage_report_arithmetic(store):
    resolved_plan = _make_plan(contract_id="H1111", plan_id="001", formulary_id="F-RESOLVED")
    unresolved_plan = _make_plan(contract_id="H2222", plan_id="002", formulary_id="F-UNRESOLVED")
    store.upsert_plans([resolved_plan, unresolved_plan])
    _link_document(store, resolved_plan.uid(), doc_id="d-resolved", verified=True)
    _link_document(store, unresolved_plan.uid(), doc_id="d-unresolved", verified=False)
    store.insert_drug_records([
        DrugRecord(formulary_key="F-RESOLVED", source="manual", drug_name_raw="DRUG A"),
    ])

    report = coverage_report(store, plan_year=2026)
    assert report["plans_total"] == 2
    assert report["plans_with_verified_url"] == 1
    assert report["plans_with_drug_records"] == 1
    assert report["by_lob"]["medicare_advantage"] == {"total": 2, "with_url": 1, "with_drugs": 1}
    assert report["by_payer"]["acme"] == {"total": 2, "with_url": 1, "with_drugs": 1}
    assert report["top_unresolved_payers"] == [{"payer_id": "acme", "unresolved_plans": 1}]


def test_coverage_report_empty_db(store):
    report = coverage_report(store)
    assert report["plans_total"] == 0
    assert report["plans_with_verified_url"] == 0
    assert report["plans_with_drug_records"] == 0
    assert report["by_lob"] == {}
    assert report["top_unresolved_payers"] == []
