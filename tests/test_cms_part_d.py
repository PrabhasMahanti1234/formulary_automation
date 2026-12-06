"""Offline tests for formularyone.sources.cms_part_d.

Every byte read by these tests is generated locally (hand-built pipe-delimited
zip members matching the exact layout ``CmsPartDSource`` parses) or registered
with ``Fetcher.register_fixture``; ``settings.offline = True`` guarantees that
a missing fixture raises ``OfflineError`` instead of silently reaching the
network, matching the convention used in ``tests/test_marketplace.py``.
"""
from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest

from formularyone.config import Settings, load_yaml
from formularyone.db import Store
from formularyone.geo import GeoIndex
from formularyone.http import Fetcher, OfflineError
from formularyone.models import PlanKey
from formularyone.sources.cms_part_d import (
    CKAN_ENDPOINT, CKAN_SLUGS, CmsPartDSource, clean_rxcui, lob_for_contract,
    yn_to_bool,
)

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
    (tmp_path / "fixtures").mkdir(parents=True, exist_ok=True)
    return s


@pytest.fixture
def store(settings):
    return Store(settings.dsn)


@pytest.fixture
def fetcher(settings):
    return Fetcher(settings)


@pytest.fixture
def geo():
    # Real (small) crosswalk shipped with the repo: 24620/27053 Hennepin MN,
    # 24000/27123 Ramsey MN, 01000/01073 Jefferson AL, 33000/36061 New York NY.
    return GeoIndex(geo_dir=REPO_ROOT / "data" / "geo")


@pytest.fixture
def source(store, fetcher, settings, geo):
    return CmsPartDSource(store, fetcher, settings=settings, geo=geo)


# ---------------------------------------------------------------------------
# zip building helpers
# ---------------------------------------------------------------------------
def _pipe_table(header, rows) -> str:
    lines = ["|".join(header)]
    for row in rows:
        assert len(row) == len(header), (header, row)
        lines.append("|".join(row))
    return "\n".join(lines) + "\n"


PLAN_INFO_HEADER = [
    "CONTRACT_ID", "PLAN_ID", "SEGMENT_ID", "CONTRACT_NAME", "PLAN_NAME",
    "FORMULARY_ID", "PREMIUM", "DEDUCTIBLE", "ICL", "MA_REGION_CODE",
    "PDP_REGION_CODE", "STATE", "COUNTY_CODE", "SNP", "PLAN_SUPPRESSED_YN",
]
PLAN_INFO_ROWS = [
    # Local MA plan (contract prefix H), SSA county code IS in the crosswalk.
    ["H1234", "001", "000", "Acme Health Plan", "Acme Gold HMO", "F100",
     "45.00", "0", "4430", "", "", "MN", "24620", "", "N"],
    # PDP (contract prefix S) using a PDP region code instead of a county;
    # shares FORMULARY_ID F100 with the plan above.
    ["S5678", "002", "000", "Beta PDP Sponsor", "Beta Value Rx", "F100",
     "30.00", "480", "", "", "34", "", "", "", "N"],
    # PLAN_SUPPRESSED_YN='Y'.
    ["H9999", "003", "000", "Suppressed Health Plan", "Suppressed Plan",
     "F200", "", "", "", "", "", "MN", "24620", "", "Y"],
    # SSA county code NOT in the crosswalk.
    ["H4444", "004", "000", "Gamma Health", "Gamma HMO", "F300", "", "", "",
     "", "", "MN", "99999", "", "N"],
]

GEO_LOCATOR_HEADER = [
    "COUNTY_CODE", "STATENAME", "COUNTY", "MA_REGION_CODE", "MA_REGION",
    "PDP_REGION_CODE", "PDP_REGION",
]
GEO_LOCATOR_ROWS = [
    ["24620", "MINNESOTA", "HENNEPIN", "", "", "34", "MN PDP REGION"],
    ["24000", "MINNESOTA", "RAMSEY", "", "", "34", "MN PDP REGION"],
]

BASIC_DRUGS_HEADER = [
    "FORMULARY_ID", "FORMULARY_VERSION", "CONTRACT_YEAR", "RXCUI", "NDC",
    "TIER_LEVEL_VALUE", "QUANTITY_LIMIT_YN", "QUANTITY_LIMIT_AMOUNT",
    "QUANTITY_LIMIT_DAYS", "PRIOR_AUTHORIZATION_YN", "STEP_THERAPY_YN",
    "IRA_SELECTED_DRUG_YN",
]
BASIC_DRUGS_ROWS = [
    # Zero-padded RXCUI, all flags populated including the "new for CY2026"
    # unrecognized column.
    ["F100", "1", "2026", "00012345", "00000000000", "1", "N", "", "",
     "Y", "N", "Y"],
    # Space+zero padded RXCUI; empty PRIOR_AUTHORIZATION_YN cell -> None.
    ["F100", "1", "2026", " 00000001", "55555-1234-10", "3", "Y", "30",
     "30", "", "N", "N"],
    # All-zero RXCUI -> None (nothing to unpad to).
    ["F100", "1", "2026", "00000000", "12345-6789-01", "2", "N", "", "",
     "N", "N", "N"],
]

EXCLUDED_DRUGS_HEADER = [
    "CONTRACT_ID", "PLAN_ID", "RXCUI", "TIER", "QUANTITY_LIMIT_YN",
    "QUANTITY_LIMIT_AMOUNT", "QUANTITY_LIMIT_DAYS", "PRIOR_AUTH_YN",
    "STEP_THERAPY_YN", "CAPPED_BENEFIT_YN",
]
EXCLUDED_DRUGS_ROWS = [
    ["H1234", "001", "00099999", "2", "N", "", "", "Y", "N", "N"],
]

INDICATIONS_HEADER = ["CONTRACT_ID", "PLAN_ID", "RXCUI", "DISEASE"]
INDICATIONS_ROWS = [
    ["H1234", "001", "00055555", "DIABETES"],
]


def _make_release_zip(tmp_path: Path, name: str = "2026_20260819.zip") -> Path:
    members = {
        "Plan_Information.txt": _pipe_table(PLAN_INFO_HEADER, PLAN_INFO_ROWS),
        "Geographic_Locator.txt": _pipe_table(GEO_LOCATOR_HEADER, GEO_LOCATOR_ROWS),
        "Basic_Drugs_Formulary.txt": _pipe_table(BASIC_DRUGS_HEADER, BASIC_DRUGS_ROWS),
        "Excluded_Drugs_Formulary.txt": _pipe_table(
            EXCLUDED_DRUGS_HEADER, EXCLUDED_DRUGS_ROWS),
        "Indication_Based_Coverage.txt": _pipe_table(
            INDICATIONS_HEADER, INDICATIONS_ROWS),
        # Recognized-but-unloaded members: present, matched, never parsed.
        "Pharmacy_Network.txt": "CONTRACT_ID|PHARMACY_ID\nH1234|999\n",
        "Pricing.txt": "CONTRACT_ID|NDC|PRICE\nH1234|00000000000|1.23\n",
        # Non-tabular attachment: rejected outright by SKIP_SUFFIXES.
        "Record_Layout.pdf": "%PDF-1.4 not a real pdf",
    }
    path = tmp_path / name
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for member, text in members.items():
            zf.writestr(member, text.encode("utf-8"))
    return path


def _uid(contract, plan_id, segment="000", lob=None, plan_year=2026):
    return PlanKey(
        lob=lob or lob_for_contract(contract), plan_year=plan_year,
        contract_id=contract, plan_id=plan_id, segment_id=segment,
    ).uid()


# ===========================================================================
# small value helpers
# ===========================================================================
@pytest.mark.parametrize("raw,expected", [
    ("00012345", "12345"),
    (" 00000001", "1"),
    ("00000000", None),
    ("", None),
    (None, None),
    ("ABC123", "ABC123"),  # non-numeric junk: stripped, never dropped
])
def test_clean_rxcui_unpads_char8(raw, expected):
    assert clean_rxcui(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("Y", True), ("N", False), ("", None), (None, None), ("y", True),
    ("maybe", None),
])
def test_yn_to_bool(raw, expected):
    assert yn_to_bool(raw) is expected


@pytest.mark.parametrize("contract,expected", [
    ("H1234", "medicare_advantage"), ("R5678", "medicare_advantage"),
    ("S9999", "medicare_pdp"), ("E0001", "other"), ("", "other"), (None, "other"),
])
def test_lob_for_contract(contract, expected):
    assert lob_for_contract(contract) == expected


# ===========================================================================
# ingest_zip end to end
# ===========================================================================
def test_ingest_zip_stats(source, tmp_path):
    zpath = _make_release_zip(tmp_path)
    stats = source.ingest_zip(zpath, contract_year=2026)

    # keys the docstring promises
    for key in ("plans", "geo_rows", "geo_unmapped", "formularies",
                "drug_rows", "excluded_rows", "indication_rows",
                "suppressed_plans", "files_seen", "warnings"):
        assert key in stats

    assert stats["plans"] == 4
    assert stats["suppressed_plans"] == 1
    assert stats["formularies"] == 1          # F100 only; F200/F300 have no drug rows
    assert stats["drug_rows"] == 3
    assert stats["excluded_rows"] == 1
    assert stats["indication_rows"] == 1
    # geo: H1234(1 mapped) + S5678(2, region-expanded) + H9999(1 mapped)
    #    + H4444(1 unmapped) = 5
    assert stats["geo_rows"] == 5
    assert stats["geo_unmapped"] == 1
    assert stats["regions_expanded"] == 1
    assert stats["regions_unexpanded"] == 0
    assert "Pharmacy_Network.txt" in stats["files_skipped"]
    assert "Pricing.txt" in stats["files_skipped"]
    assert "Record_Layout.pdf" in stats["files_skipped"]
    assert stats["contract_year"] == 2026


def test_local_ma_plan_geo_mapped_through_crosswalk(source, store, tmp_path):
    source.ingest_zip(_make_release_zip(tmp_path), contract_year=2026)
    uid = _uid("H1234", "001")
    rows = store.query("SELECT * FROM plan_geo WHERE plan_uid=?", (uid,))
    assert len(rows) == 1
    assert rows[0]["ssa_county_code"] == "24620"
    assert rows[0]["county_fips"] == "27053"        # Hennepin, MN
    assert rows[0]["state_code"] == "MN"


def test_pdp_region_expands_to_member_counties(source, store, tmp_path):
    source.ingest_zip(_make_release_zip(tmp_path), contract_year=2026)
    uid = _uid("S5678", "002", lob="medicare_pdp")
    rows = store.query("SELECT * FROM plan_geo WHERE plan_uid=?", (uid,))
    assert len(rows) == 2
    fips = sorted(r["county_fips"] for r in rows)
    assert fips == ["27053", "27123"]
    assert all(r["region_code"] == "34" for r in rows)


def test_unmapped_ssa_county_stored_not_dropped(source, store, tmp_path):
    """An SSA code absent from the crosswalk is stored (county_fips empty),
    counted in geo_unmapped, and never silently dropped or mis-mapped."""
    source.ingest_zip(_make_release_zip(tmp_path), contract_year=2026)
    uid = _uid("H4444", "004")
    rows = store.query("SELECT * FROM plan_geo WHERE plan_uid=?", (uid,))
    assert len(rows) == 1
    row = rows[0]
    assert row["ssa_county_code"] == "99999"
    # GeoScope.county_fips=None is stored as '' by Store.upsert_plans; never a
    # guessed FIPS value.
    assert row["county_fips"] in ("", None)
    assert row["state_code"] == "MN"               # falls back to the row's STATE


def test_suppressed_plan_flagged_not_dropped(source, store, tmp_path):
    source.ingest_zip(_make_release_zip(tmp_path), contract_year=2026)
    uid = _uid("H9999", "003")
    plan = store.one("SELECT * FROM plans WHERE plan_uid=?", (uid,))
    assert plan is not None
    attrs = json.loads(plan["attrs"])
    assert attrs["suppressed"] is True


def test_shared_formulary_id_drug_rows_written_once(source, store, tmp_path):
    """Two plans (H1234-001, S5678-002) share FORMULARY_ID F100; the 3 basic
    drug rows must appear exactly once, not once per plan."""
    source.ingest_zip(_make_release_zip(tmp_path), contract_year=2026)
    rows = store.query(
        "SELECT * FROM drug_records WHERE formulary_key='F100' ORDER BY rec_id")
    assert len(rows) == 3


def test_basic_drugs_rxcui_tier_and_flags(source, store, tmp_path):
    source.ingest_zip(_make_release_zip(tmp_path), contract_year=2026)
    rows = store.query(
        "SELECT * FROM drug_records WHERE formulary_key='F100' ORDER BY rec_id")
    rxcuis = [r["rxcui"] for r in rows]
    assert rxcuis == ["12345", "1", None]
    assert [r["tier"] for r in rows] == [1, 3, 2]

    # Y/N -> real booleans (stored as 0/1/NULL by the db layer, never 'Y'/'N').
    assert rows[0]["quantity_limit"] == 0
    assert rows[1]["quantity_limit"] == 1
    assert rows[0]["prior_auth"] == 1
    assert rows[1]["prior_auth"] is None          # empty flag cell -> None
    assert rows[2]["prior_auth"] == 0
    assert rows[0]["step_therapy"] == 0


def test_basic_drugs_unrecognized_column_lands_in_attrs(source, store, tmp_path):
    """A CY2026-style new column not in the documented layout is preserved
    verbatim in DrugRecord.attrs rather than silently dropped."""
    source.ingest_zip(_make_release_zip(tmp_path), contract_year=2026)
    rows = store.query(
        "SELECT * FROM drug_records WHERE formulary_key='F100' ORDER BY rec_id")
    attrs = [json.loads(r["attrs"]) for r in rows]
    assert attrs[0]["ira_selected_drug_yn"] == "Y"
    assert attrs[1]["ira_selected_drug_yn"] == "N"
    assert attrs[0]["formulary_version"] == "1"
    assert attrs[0]["contract_year"] == 2026


def test_prior_auth_column_name_differs_basic_vs_excluded(source, store, tmp_path):
    """Basic Drugs names the column PRIOR_AUTHORIZATION_YN; Excluded Drugs
    names it PRIOR_AUTH_YN. Both must map to DrugRecord.prior_auth."""
    source.ingest_zip(_make_release_zip(tmp_path), contract_year=2026)
    basic = store.query(
        "SELECT * FROM drug_records WHERE formulary_key='F100' ORDER BY rec_id")
    assert basic[0]["prior_auth"] == 1   # PRIOR_AUTHORIZATION_YN='Y'

    excluded = store.query(
        "SELECT * FROM drug_records WHERE formulary_key='EXCL:H1234-001'")
    assert len(excluded) == 1
    assert excluded[0]["prior_auth"] == 1  # PRIOR_AUTH_YN='Y'
    excl_attrs = json.loads(excluded[0]["attrs"])
    assert excl_attrs["excluded_drug"] is True
    assert excl_attrs["capped_benefit"] is False


def test_indication_rows_stored_under_ind_key(source, store, tmp_path):
    source.ingest_zip(_make_release_zip(tmp_path), contract_year=2026)
    rows = store.query("SELECT * FROM drug_records WHERE formulary_key='IND:H1234-001'")
    assert len(rows) == 1
    assert rows[0]["indication"] == "DIABETES"
    assert rows[0]["rxcui"] == "55555"
    attrs = json.loads(rows[0]["attrs"])
    assert attrs["indication_based"] is True


def test_ingest_zip_is_idempotent_for_plans_and_drugs(source, store, tmp_path):
    zpath = _make_release_zip(tmp_path)
    stats1 = source.ingest_zip(zpath, contract_year=2026)
    stats2 = source.ingest_zip(zpath, contract_year=2026)

    assert stats1["plans"] == stats2["plans"] == 4
    n_plans = store.one("SELECT COUNT(*) AS n FROM plans")["n"]
    assert n_plans == 4                            # upsert, never doubled

    # Drug rows: the source purges its own prior rows for a formulary_key
    # exactly once per run before reinserting, so re-ingesting the same
    # release does not double drug_records either.
    n_basic = store.one(
        "SELECT COUNT(*) AS n FROM drug_records WHERE formulary_key='F100'")["n"]
    assert n_basic == 3
    n_excl = store.one(
        "SELECT COUNT(*) AS n FROM drug_records "
        "WHERE formulary_key='EXCL:H1234-001'")["n"]
    assert n_excl == 1
    n_ind = store.one(
        "SELECT COUNT(*) AS n FROM drug_records WHERE formulary_key='IND:H1234-001'")["n"]
    assert n_ind == 1


# ===========================================================================
# release discovery
# ===========================================================================
def test_discover_releases_picks_newest_from_ckan(source, fetcher):
    url = "{0}?id={1}".format(CKAN_ENDPOINT, CKAN_SLUGS["monthly"])
    payload = {
        "success": True,
        "result": {
            "resources": [
                {"url": "https://data.cms.gov/x/2026_20260701.zip",
                 "name": "2026_20260701.zip", "created": "2026-07-01"},
                {"url": "https://data.cms.gov/y/2026_20260819.zip",
                 "name": "2026_20260819.zip", "created": "2026-08-19"},
                {"url": "https://data.cms.gov/z/record_layout.pdf",
                 "name": "record_layout.pdf"},  # not a .zip: ignored
            ]
        },
    }
    fixture_path = _write_json(fetcher.s.fixtures_dir, "ckan_monthly.json", payload)
    fetcher.register_fixture(url, str(fixture_path))

    releases = source.discover_releases("monthly")
    assert [r.name for r in releases] == ["2026_20260819.zip", "2026_20260701.zip"]
    assert releases[0].posted == "20260819"
    assert releases[0].kind == "monthly"

    latest = source.latest_release("monthly")
    assert latest.name == "2026_20260819.zip"


def test_discover_releases_falls_back_to_config_when_offline(source, fetcher):
    """No CKAN fixture registered + offline=True -> OfflineError is caught
    internally and the pinned fallback_urls from config/sources.yaml are used."""
    real_cfg = load_yaml("sources.yaml")["cms_part_d"]
    expected_monthly = next(
        e["url"] for e in real_cfg["fallback_urls"] if e.get("kind") == "monthly")
    expected_quarterly = next(
        e["url"] for e in real_cfg["fallback_urls"] if e.get("kind") == "quarterly")

    monthly = source.discover_releases("monthly")
    assert monthly and monthly[0].url == expected_monthly
    assert monthly[0].kind == "monthly"

    quarterly = source.discover_releases("quarterly")
    assert quarterly and quarterly[0].url == expected_quarterly
    assert quarterly[0].kind == "quarterly"


def test_discover_releases_unknown_kind_raises(source):
    with pytest.raises(ValueError):
        source.discover_releases("weekly")


def test_sync_offline_without_fixtures_fails_cleanly(source):
    """Offline, no CKAN fixture and no zip fixture registered: discover_releases
    resolves to the pinned (but unfetchable) fallback release, and the
    download step then raises OfflineError -- a clean, known exception, never
    an uncaught crash or a hang."""
    with pytest.raises(OfflineError):
        source.sync(kind="monthly")


def _write_json(directory, name, payload) -> Path:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path
