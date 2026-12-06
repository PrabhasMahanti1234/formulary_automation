"""Offline tests for formularyone.sources.cms_landscape.

Every CSV/zip these tests read is generated locally, matching the exact
comma-delimited, preamble-then-header layout ``CmsLandscapeSource.ingest``
sniffs for. No network access is exercised by any test in this file.
"""
from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest

from formularyone.config import Settings
from formularyone.db import Store
from formularyone.geo import GeoIndex
from formularyone.http import Fetcher
from formularyone.models import GeoScope, Plan, PlanKey
from formularyone.sources.cms_landscape import CmsLandscapeSource

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def settings(tmp_path):
    s = Settings(
        dsn=f"sqlite:///{tmp_path}/formularyone.db",
        data_dir=tmp_path,
        cache_dir=tmp_path / "cache",
        docs_dir=tmp_path / "documents",
        export_dir=tmp_path / "exports",
        fixtures_dir=tmp_path / "fixtures",
        offline=True,
    )
    s.ensure_dirs()
    return s


@pytest.fixture
def store(settings):
    return Store(settings.dsn)


@pytest.fixture
def fetcher(settings):
    return Fetcher(settings)


@pytest.fixture
def geo():
    return GeoIndex(geo_dir=REPO_ROOT / "data" / "geo")


@pytest.fixture
def source(store, fetcher, settings, geo):
    return CmsLandscapeSource(store, fetcher, settings=settings, geo=geo)


# ---------------------------------------------------------------------------
# CSV building helpers
# ---------------------------------------------------------------------------
LANDSCAPE_HEADER = [
    "Contract ID", "Plan ID", "Segment ID", "Contract Year",
    "Parent Organization Name", "Organization Marketing Name", "Plan Name",
    "Plan Type", "SNP Plan Type", "Overall Star Rating", "Premium",
    "Deductible", "State", "County",
]
PREAMBLE = [
    "Medicare Advantage/Part D Landscape Source File",
    "August 2026",
    "",
]


def _table(header, rows, preamble=PREAMBLE) -> str:
    lines = list(preamble)
    lines.append(",".join(header))
    for row in rows:
        assert len(row) == len(header), (header, row)
        lines.append(",".join(row))
    return "\n".join(lines) + "\n"


def _seed_plan(store, contract_id="H4882", plan_id="009", segment_id="000",
              plan_year=2026, formulary_id="F999",
              payer_name="Acme Health Plan (PUF Name)",
              plan_name="Acme Journey Original",
              source_detail="2026_20260819.zip") -> str:
    plan = Plan(
        key=PlanKey(lob="medicare_advantage", plan_year=plan_year,
                   contract_id=contract_id, plan_id=plan_id,
                   segment_id=segment_id),
        payer_id="acme-health-plan-puf", payer_name=payer_name,
        plan_name=plan_name, formulary_id=formulary_id,
        source="cms_part_d_puf", source_detail=source_detail,
        geo=[GeoScope(state_code="MN", county_fips="27053",
                      ssa_county_code="24620", county_name="Hennepin")],
    )
    store.upsert_plans([plan])
    return plan.uid()


def _uid(contract_id, plan_id, segment_id="000", plan_year=2026):
    return PlanKey(lob="medicare_advantage", plan_year=plan_year,
                  contract_id=contract_id, plan_id=plan_id,
                  segment_id=segment_id).uid()


# ===========================================================================
# header sniffing
# ===========================================================================
@pytest.mark.parametrize("n_preamble", [0, 1, 2, 4])
def test_header_sniff_past_variable_preamble(source, tmp_path, n_preamble):
    preamble = PREAMBLE[:n_preamble] if n_preamble <= len(PREAMBLE) else (
        PREAMBLE + ["extra preamble line"] * (n_preamble - len(PREAMBLE)))
    csv_text = _table(LANDSCAPE_HEADER, [
        ["H1111", "001", "000", "2026", "Solo Health", "Solo Plus",
         "Solo HMO", "HMO", "", "3.0", "20.00", "0", "MN", "Ramsey"],
    ], preamble=preamble)
    path = tmp_path / "landscape.csv"
    path.write_text(csv_text, encoding="utf-8")

    stats = source.ingest(str(path))
    assert stats["preamble_lines"] == n_preamble
    assert stats["rows"] == 1
    assert "no header row" not in " ".join(stats["warnings"])


def test_header_not_found_reports_warning_not_crash(source, tmp_path):
    path = tmp_path / "junk.csv"
    path.write_text("just some text\nwith no header row at all\n", encoding="utf-8")
    stats = source.ingest(str(path))
    assert stats["warnings"]
    assert "Contract ID" in stats["warnings"][0] or "header row" in stats["warnings"][0]
    assert stats["rows"] == 0


# ===========================================================================
# enrichment vs insertion
# ===========================================================================
def test_enrichment_lands_on_same_plan_row_not_a_duplicate(source, store, tmp_path):
    uid = _seed_plan(store)
    csv_text = _table(LANDSCAPE_HEADER, [
        ["H4882", "009", "000", "2026", "Acme Health Corp", "Acme Journey",
         "Acme Journey HMO", "HMO", "", "4.5", "25.00", "0", "MN", "Hennepin"],
    ])
    path = tmp_path / "landscape.csv"
    path.write_text(csv_text, encoding="utf-8")

    stats = source.ingest(str(path))

    assert stats["rows"] == 1
    assert stats["plans"] == 1
    assert stats["plans_enriched"] == 1
    assert stats["plans_inserted"] == 0
    # The PUF's own geography is preserved; the Landscape's county for the
    # same plan is the same FIPS, so it merges into that row (no duplicate).
    assert stats["geo_rows"] == 1

    rows = store.query("SELECT * FROM plans WHERE plan_uid=?", (uid,))
    assert len(rows) == 1             # same row, not duplicated
    row = rows[0]
    attrs = json.loads(row["attrs"])

    # Landscape wins on payer identity / star rating.
    assert row["payer_name"] == "Acme Journey"
    assert row["parent_org"] == "Acme Health Corp"
    assert attrs["overall_star_rating"] == "4.5"
    assert attrs["organization_marketing_name"] == "Acme Journey"
    assert attrs["parent_organization_name"] == "Acme Health Corp"
    assert row["monthly_premium"] == "25.00"
    assert row["plan_type"] == "HMO"

    # PUF-owned fields survive untouched.
    assert row["formulary_id"] == "F999"
    assert row["source"] == "cms_part_d_puf"
    assert row["source_detail"] == "2026_20260819.zip"
    assert row["plan_name"] == "Acme Journey Original"

    geo_rows = store.query("SELECT * FROM plan_geo WHERE plan_uid=?", (uid,))
    assert len(geo_rows) == 1
    assert geo_rows[0]["county_fips"] == "27053"


def test_plan_not_in_store_is_inserted(source, store, tmp_path):
    csv_text = _table(LANDSCAPE_HEADER, [
        ["H7777", "001", "000", "2026", "NewCo Health", "NewCo Plus",
         "NewCo Plus HMO", "HMO", "", "3.5", "10.00", "0", "MN", "Ramsey"],
    ])
    path = tmp_path / "landscape.csv"
    path.write_text(csv_text, encoding="utf-8")

    stats = source.ingest(str(path))
    assert stats["plans_inserted"] == 1
    assert stats["plans_enriched"] == 0
    assert stats["geo_rows"] == 1

    uid = _uid("H7777", "001")
    row = store.one("SELECT * FROM plans WHERE plan_uid=?", (uid,))
    assert row is not None
    assert row["source"] == "cms_landscape"
    assert row["payer_name"] == "NewCo Plus"
    assert row["parent_org"] == "NewCo Health"
    assert row["plan_name"] == "NewCo Plus HMO"

    geo_rows = store.query("SELECT * FROM plan_geo WHERE plan_uid=?", (uid,))
    assert len(geo_rows) == 1
    assert geo_rows[0]["county_fips"] == "27123"   # Ramsey, MN
    assert geo_rows[0]["state_code"] == "MN"


def test_unmapped_county_name_counted_not_dropped(source, store, tmp_path):
    csv_text = _table(LANDSCAPE_HEADER, [
        ["H8888", "002", "000", "2026", "Nowhere Health", "Nowhere Plus",
         "Nowhere HMO", "HMO", "", "2.5", "5.00", "0", "MN", "Nowhereville"],
    ])
    path = tmp_path / "landscape.csv"
    path.write_text(csv_text, encoding="utf-8")

    stats = source.ingest(str(path))
    assert stats["plans_inserted"] == 1
    assert stats["geo_rows"] == 1
    assert stats["geo_unmapped"] == 1

    uid = _uid("H8888", "002")
    geo_rows = store.query("SELECT * FROM plan_geo WHERE plan_uid=?", (uid,))
    # No FIPS is ever invented -- the county is kept under its *name*, so it
    # cannot collide with the plan's other unmapped counties (see below).
    assert geo_rows[0]["county_fips"] == "name:nowhereville"
    assert geo_rows[0]["county_name"] == "Nowhereville"


def test_unmapped_counties_of_one_plan_do_not_collapse_onto_one_row(
        source, store, tmp_path):
    """The shipped-database bug: every county of a plan in a state stored as ''.

    plan_geo's key is (plan_uid, state_code, county_fips); writing '' for each
    unresolved county made each row overwrite the last, so a 3-county plan
    ended up listed in only the county the file named last.
    """
    rows = [["H8889", "004", "000", "2026", "Nowhere Health", "Nowhere Plus",
             "Nowhere HMO", "HMO", "", "2.5", "5.00", "0", "MN", county]
            for county in ("Nowhereville", "Elsewhere", "Yonder")]
    path = tmp_path / "landscape.csv"
    path.write_text(_table(LANDSCAPE_HEADER, rows), encoding="utf-8")
    source.ingest(str(path))
    geo_rows = store.query("SELECT county_name FROM plan_geo WHERE plan_uid=?",
                           (_uid("H8889", "004"),))
    assert sorted(r["county_name"] for r in geo_rows) == [
        "Elsewhere", "Nowhereville", "Yonder"]


def test_every_real_county_resolves_to_fips_with_the_bundled_crosswalk(
        store, tmp_path):
    """With the bundled Census county list, real county names get real FIPS."""
    from formularyone.geo import GeoIndex
    geo = GeoIndex(geo_dir=tmp_path / "empty")   # bundled data only
    src = CmsLandscapeSource(store, fetcher=None, geo=geo)
    rows = [["H8890", "001", "000", "2026", "Real Health", "Real Plus",
             "Real HMO", "HMO", "", "4", "0", "0", state, county]
            for state, county in (("AL", "Winston"), ("CA", "Los Angeles"),
                                  ("VA", "Richmond City"), ("LA", "St. Tammany"))]
    path = tmp_path / "landscape.csv"
    path.write_text(_table(LANDSCAPE_HEADER, rows), encoding="utf-8")
    stats = src.ingest(str(path))
    assert stats["geo_unmapped"] == 0
    fips = sorted(r["county_fips"] for r in store.query("SELECT county_fips FROM plan_geo"))
    assert fips == ["01133", "06037", "22103", "51760"]


def test_combined_state_county_column_is_split(source, store, tmp_path):
    header = [
        "Contract ID", "Plan ID", "Segment ID", "Contract Year",
        "Parent Organization Name", "Organization Marketing Name",
        "Plan Name", "Plan Type", "SNP Plan Type", "Overall Star Rating",
        "Premium", "Deductible", "State/County Name",
    ]
    csv_text = _table(header, [
        ["H2222", "001", "000", "2026", "Combo Health", "Combo Plus",
         "Combo HMO", "HMO", "", "3.0", "15.00", "0", "MN - Hennepin County"],
    ])
    path = tmp_path / "landscape.csv"
    path.write_text(csv_text, encoding="utf-8")

    stats = source.ingest(str(path))
    assert stats["plans_inserted"] == 1

    uid = _uid("H2222", "001")
    geo_rows = store.query("SELECT * FROM plan_geo WHERE plan_uid=?", (uid,))
    assert len(geo_rows) == 1
    assert geo_rows[0]["state_code"] == "MN"
    assert geo_rows[0]["county_fips"] == "27053"          # "County" suffix stripped for the join
    assert geo_rows[0]["county_name"] == "Hennepin County"  # raw value preserved


# ===========================================================================
# input variants: .csv path / .zip / raw bytes
# ===========================================================================
ONE_ROW = [
    ["H4882", "009", "000", "2026", "Acme Health Corp", "Acme Journey",
     "Acme Journey HMO", "HMO", "", "4.5", "25.00", "0", "MN", "Hennepin"],
]


def test_ingest_accepts_csv_path(source, store, tmp_path):
    _seed_plan(store)
    path = tmp_path / "landscape.csv"
    path.write_text(_table(LANDSCAPE_HEADER, ONE_ROW), encoding="utf-8")
    stats = source.ingest(str(path))
    assert stats["plans_enriched"] == 1


def test_ingest_accepts_zip_path(source, store, tmp_path):
    _seed_plan(store)
    zip_path = tmp_path / "cy2026-landscape-202608.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("cy2026_landscape_202608.csv", _table(LANDSCAPE_HEADER, ONE_ROW))
        zf.writestr("ReadMe.pdf", "%PDF-1.4 not real")  # decoy, must be ignored

    stats = source.ingest(str(zip_path))
    assert stats["plans_enriched"] == 1
    assert stats["input"] == "cy2026_landscape_202608.csv"


def test_ingest_accepts_raw_bytes(source, store, tmp_path):
    _seed_plan(store)
    data = _table(LANDSCAPE_HEADER, ONE_ROW).encode("utf-8")
    stats = source.ingest(data)
    assert stats["plans_enriched"] == 1


def test_ingest_accepts_raw_zip_bytes(source, store, tmp_path):
    _seed_plan(store)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("cy2026_landscape.csv", _table(LANDSCAPE_HEADER, ONE_ROW))
    stats = source.ingest(buf.getvalue())
    assert stats["plans_enriched"] == 1


# ===========================================================================
# contract year resolution
# ===========================================================================
def test_contract_year_from_column(source, tmp_path):
    csv_text = _table(LANDSCAPE_HEADER, [
        ["H3333", "001", "000", "2027", "X Health", "X Plus", "X HMO", "HMO",
         "", "3.0", "5.00", "0", "MN", "Ramsey"],
    ])
    path = tmp_path / "landscape.csv"
    path.write_text(csv_text, encoding="utf-8")
    stats = source.ingest(str(path))
    assert stats["contract_year"] == 2027


def test_contract_year_falls_back_to_filename(source, tmp_path):
    header = [c for c in LANDSCAPE_HEADER if c != "Contract Year"]
    row = [v for c, v in zip(LANDSCAPE_HEADER, [
        "H3334", "001", "000", "2027", "X Health", "X Plus", "X HMO", "HMO",
        "", "3.0", "5.00", "0", "MN", "Ramsey"]) if c != "Contract Year"]
    csv_text = _table(header, [row])
    path = tmp_path / "cy2028-landscape-202609.csv"
    path.write_text(csv_text, encoding="utf-8")
    stats = source.ingest(str(path))
    assert stats["contract_year"] == 2028
