"""Offline tests for the ACA / QHP marketplace source.

Every byte these tests read is generated here and registered with
``Fetcher.register_fixture``; ``settings.offline = True`` guarantees that a
missing fixture raises instead of silently reaching the network.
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
from formularyone.http import Fetcher, OfflineError
from formularyone.models import PlanKey
from formularyone.sources.marketplace import (
    MarketplaceSource, StreamingJSONArrayReader, parse_tier, as_bool,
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
def source(store, fetcher, settings):
    return MarketplaceSource(store, fetcher, settings=settings,
                             geo=GeoIndex(geo_dir=REPO_ROOT / "data" / "geo"))


PLAN_ATTRIBUTES_CSV = """\
BusinessYear,StateCode,IssuerId,IssuerMarketPlaceMarketingName,StandardComponentId,PlanId,PlanMarketingName,MetalLevel,ServiceAreaId,FormularyId,FormularyURL,PlanType
2026,MN,12345,Acme Health Plan,12345MN0010001,12345MN0010001-00,Acme Bronze 5000,Bronze,SCA001,FRM001,https://acme.example/formulary/2026/bronze.pdf,HMO
2026,MN,12345,Acme Health Plan,12345MN0010001,12345MN0010001-01,Acme Bronze 5000,Bronze,SCA001,FRM001,https://acme.example/formulary/2026/bronze.pdf,HMO
2026,MN,12345,Acme Health Plan,12345MN0020001,12345MN0020001-00,Acme Silver 3000,Silver,SCA001,FRM002,,HMO
2026,TX,67890,Beta Mutual,67890TX0030001,67890TX0030001-00,Beta Gold 1000,Gold,SCA900,FRM003,https://beta.example/rx/list.json,PPO
"""

SERVICE_AREA_CSV = """\
BusinessYear,IssuerId,ServiceAreaId,ServiceAreaName,StateCode,County,CoverEntireState
2026,12345,SCA001,Acme Twin Cities,MN,27053,No
2026,12345,SCA001,Acme Twin Cities,MN,27123,No
2026,67890,SCA900,Beta Statewide,TX,,Yes
"""

MR_PUF_CSV = """\
State,Issuer ID,Issuer Name,URL Submitted,Tech POC Email
MN,12345,,https://acme.example/mrf/index.json,tech@acme.example
MN,12345,,https://acme.example/mrf/index.json,tech@acme.example
TX,67890,,https://beta.example/mrf/idx.json,tech@beta.example
NY,11111,,see attached spreadsheet,tech@gamma.example
"""


def _zip_bytes(name: str, text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, text)
    return buf.getvalue()


def _drugs_payload(plan_ids=("12345MN0010001", "12345MN0020001")):
    tiers = ["PREFERRED-BRAND", "GENERIC", "SPECIALTY-TIER"]
    drugs = []
    for i, (rxcui, name) in enumerate([
            ("310798", "Lisinopril 10 MG Oral Tablet"),
            ("617314", 'Atorvastatin 40 MG "Lipitor" Oral Tablet'),
            ("1547220", "Adalimumab 40 MG/0.8ML Injection")]):
        drugs.append({
            "rxnorm_id": rxcui,
            "drug_name": name,
            "plans": [
                {"plan_id_type": "HIOS-PLAN-ID", "plan_id": pid,
                 "drug_tier": tiers[i],
                 "prior_authorization": (i == 2),
                 "step_therapy": (i == 1 and j == 0),
                 "quantity_limit": (j == 1),
                 "years": [2026]}
                for j, pid in enumerate(plan_ids)
            ],
        })
    return drugs


PLANS_JSON = [
    {
        "plan_id_type": "HIOS-PLAN-ID",
        "plan_id": "12345MN0010001",
        "marketing_name": "Acme Bronze 5000 (MRF)",
        "summary_url": "https://acme.example/sbc/bronze.pdf",
        "marketing_url": "https://acme.example/plans/bronze",
        "formulary_url": "https://acme.example/formulary/2026/bronze.pdf",
        "plan_contact": "rx@acme.example",
        "last_updated_on": "2026-07-15",
        "years": [2026],
        "network": [{"network_tier": "PREFERRED"}],
        "formulary": [
            {"drug_tier": "GENERIC", "mail_order": True,
             "cost_sharing": [
                 {"pharmacy_type": "1-MONTH-IN-RETAIL", "copay_amount": 10.0,
                  "copay_opt": "AFTER-DEDUCTIBLE", "coinsurance_rate": 0.0,
                  "coinsurance_opt": None},
                 {"pharmacy_type": "3-MONTH-IN-MAIL", "copay_amount": 25.0,
                  "copay_opt": "AFTER-DEDUCTIBLE", "coinsurance_rate": 0.0,
                  "coinsurance_opt": None}]},
            {"drug_tier": "SPECIALTY-TIER", "mail_order": False,
             "cost_sharing": [
                 {"pharmacy_type": "1-MONTH-IN-RETAIL", "copay_amount": 0.0,
                  "copay_opt": "NO-CHARGE", "coinsurance_rate": 0.4,
                  "coinsurance_opt": "AFTER-DEDUCTIBLE"}]},
        ],
    },
    {
        "plan_id_type": "HIOS-PLAN-ID",
        "plan_id": "12345MN0020001",
        "marketing_name": "Acme Silver 3000 (MRF)",
        "formulary_url": "https://acme.example/formulary/2026/silver.pdf",
        "years": [2026],
        "formulary": [
            {"drug_tier": "TIER-2", "mail_order": False,
             "cost_sharing": [{"pharmacy_type": "1-MONTH-IN-RETAIL",
                               "copay_amount": 45.0, "copay_opt": "AFTER-DEDUCTIBLE",
                               "coinsurance_rate": 0.0, "coinsurance_opt": None}]},
        ],
    },
]


def _write(tmp_path: Path, name: str, payload) -> Path:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, (bytes, bytearray)):
        path.write_bytes(bytes(payload))
    elif isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload), encoding="utf-8")
    return path


# ===========================================================================
# Plan Attributes PUF
# ===========================================================================
def test_plan_attributes_zip_creates_plans_and_formulary_documents(source, store, tmp_path):
    puf = _write(tmp_path, "plan-attributes-puf.zip",
                 _zip_bytes("Plan_Attributes_PUF.csv", PLAN_ATTRIBUTES_CSV))

    stats = source.ingest_plan_attributes(str(puf), 2026)

    # 4 CSV rows collapse to 3 plans; the CSR variant is not a separate plan.
    assert stats["rows"] == 4
    assert stats["plans"] == 3
    assert stats["issuers"] == 2
    assert stats["with_formulary_url"] == 2
    assert stats["documents"] == 2
    assert stats["links"] == 2
    assert stats["states"] == ["MN", "TX"]

    plans = store.query("SELECT * FROM plans WHERE lob='aca_individual' ORDER BY hios_plan_id")
    assert [p["hios_plan_id"] for p in plans] == [
        "12345MN0010001", "12345MN0020001", "67890TX0030001"]
    bronze = plans[0]
    assert bronze["formulary_id"] == "FRM001"
    assert bronze["payer_name"] == "Acme Health Plan"
    assert bronze["payer_id"] == "acme-health-plan"
    attrs = json.loads(bronze["attrs"])
    assert attrs["metal_level"] == "Bronze"
    assert attrs["service_area_id"] == "SCA001"
    assert attrs["csr_variants"] == ["12345MN0010001-00", "12345MN0010001-01"]

    # The FormularyURL is a real document, linked at the documented confidence.
    bronze_uid = PlanKey(lob="aca_individual", plan_year=2026,
                         hios_plan_id="12345MN0010001", state_code="MN").uid()
    links = store.query("SELECT * FROM plan_documents WHERE plan_uid=?", (bronze_uid,))
    assert len(links) == 1
    assert links[0]["method"] == "structured_source"
    assert links[0]["confidence"] == pytest.approx(0.95)
    doc = store.get_document(links[0]["doc_id"])
    assert doc["url"] == "https://acme.example/formulary/2026/bronze.pdf"
    assert doc["kind"] == "pdf"
    assert doc["plan_year"] == 2026


def test_blank_formulary_url_produces_no_document(source, store, tmp_path):
    puf = _write(tmp_path, "pa.csv", PLAN_ATTRIBUTES_CSV)
    source.ingest_plan_attributes(str(puf), 2026)

    silver_uid = PlanKey(lob="aca_individual", plan_year=2026,
                         hios_plan_id="12345MN0020001", state_code="MN").uid()
    assert store.query("SELECT * FROM plan_documents WHERE plan_uid=?", (silver_uid,)) == []
    # ...and no placeholder document was invented for it either.
    assert store.query("SELECT * FROM documents") and len(
        store.query("SELECT * FROM documents")) == 2


def test_plan_attributes_accepts_raw_bytes_and_records_bad_rows(source):
    broken = PLAN_ATTRIBUTES_CSV + "2026,MN,12345,Acme Health Plan,,,,,,,,\n"
    stats = source.ingest_plan_attributes(broken.encode(), 2026)
    assert stats["plans"] == 3
    assert stats["skipped_rows"] == 1
    assert "row_missing_standard_component_id" in stats["warnings"]


# ===========================================================================
# Service Area PUF
# ===========================================================================
def test_service_area_puf_populates_geo_scope(source, store, tmp_path):
    source.ingest_plan_attributes(_write(tmp_path, "pa.csv", PLAN_ATTRIBUTES_CSV).as_posix(), 2026)
    stats = source.ingest_service_area(
        _zip_bytes("Service_Area_PUF.csv", SERVICE_AREA_CSV), 2026)

    assert stats["service_areas"] == 2
    assert stats["statewide_areas"] == 1
    assert stats["plans_updated"] == 3
    # 2 MN plans x 2 counties + 1 statewide TX row
    assert stats["geo_rows"] == 5

    rows = store.query("SELECT * FROM plan_geo ORDER BY county_fips")
    fips = sorted({r["county_fips"] for r in rows})
    assert fips == ["", "27053", "27123"]
    # County holds FIPS; the SSA code is looked up and stored *alongside*, never
    # substituted for it.
    hennepin = [r for r in rows if r["county_fips"] == "27053"][0]
    assert hennepin["ssa_county_code"] == "24620"
    assert hennepin["county_name"] == "Hennepin"
    statewide = [r for r in rows if r["county_fips"] == ""][0]
    assert statewide["state_code"] == "TX"


# ===========================================================================
# Machine-readable URL PUF
# ===========================================================================
def test_mr_puf_parses_and_dedupes_issuer_index_urls(source):
    rows = source.load_issuer_index(2026, MR_PUF_CSV.encode())

    assert rows == [
        {"state": "MN", "issuer_id": "12345",
         "index_url": "https://acme.example/mrf/index.json",
         "issuer_name": None, "tech_poc_email": "tech@acme.example", "plan_year": 2026},
        {"state": "TX", "issuer_id": "67890",
         "index_url": "https://beta.example/mrf/idx.json",
         "issuer_name": None, "tech_poc_email": "tech@beta.example", "plan_year": 2026},
    ]

    gaps = source.coverage_gaps(rows)
    assert gaps["states_in_puf"] == ["MN", "TX"]
    # SBE states never appear in the PUFs; that gap is reported, not hidden.
    assert "CA" in gaps["sbe_states_missing"]
    assert "NY" in gaps["sbe_states_missing"]


def test_mr_puf_reads_a_zip(source, tmp_path):
    path = _write(tmp_path, "mr.zip", _zip_bytes("machine-readable-url-puf.csv", MR_PUF_CSV))
    assert len(source.load_issuer_index(2026, str(path))) == 2


# ===========================================================================
# index.json
# ===========================================================================
def test_index_json_served_as_html_records_error_without_raising(source, fetcher, tmp_path):
    url = "https://acme.example/mrf/index.json"
    fetcher.register_fixture(url, str(_write(
        tmp_path, "index.html",
        "<!DOCTYPE html>\n<html><head><title>Access Denied</title></head>"
        "<body><h1>403</h1></body></html>")))

    result = source.fetch_index_document(url)

    assert result["errors"] and "html_instead_of_json" in result["errors"]
    assert result["formulary_urls"] == []
    assert result["plan_urls"] == []
    assert result["provider_urls"] == []


def test_index_json_happy_path_and_invalid_utf8(source, fetcher, tmp_path):
    url = "https://acme.example/mrf/index.json"
    body = (b'{"provider_urls": ["https://acme.example/p.json"],'
            b' "formulary_urls": ["https://acme.example/drugs.json",'
            b' "https://acme.example/drugs.json"],'
            b' "plan_urls": ["https://acme.example/plans.json"],'
            b' "note": "caf\xe9"}')          # latin-1 byte in a UTF-8 document
    fetcher.register_fixture(url, str(_write(tmp_path, "index.json", body)))

    result = source.fetch_index_document(url)

    assert result["formulary_urls"] == ["https://acme.example/drugs.json"]  # deduped
    assert result["plan_urls"] == ["https://acme.example/plans.json"]
    assert "invalid_utf8_replaced" in result["errors"]


def test_index_json_missing_formulary_content_is_the_known_error_class(source, fetcher, tmp_path):
    url = "https://gamma.example/index.json"
    fetcher.register_fixture(url, str(_write(
        tmp_path, "index_nofrm.json",
        {"provider_urls": ["https://gamma.example/p.json"],
         "formulary_urls": [], "plan_urls": []})))
    result = source.fetch_index_document(url)
    assert "missing_formulary_content" in result["errors"]


def test_index_json_offline_without_fixture_is_reported_not_raised(source):
    result = source.fetch_index_document("https://never-registered.example/index.json")
    assert result["errors"] and result["errors"][0].startswith("offline")


# ===========================================================================
# Streaming JSON array reader
# ===========================================================================
def test_streaming_reader_handles_nesting_escapes_and_braces_in_strings():
    raw = (
        '[\n'
        '  {"a": {"b": [1, 2, {"c": "}"}]}, '
        '"s": "he said \\"hi\\" {not a brace} [nor this]"},\n'
        '  {"a": "\\\\", "t": "][", "n": {"deep": {"deeper": {"x": 1}}}}\n'
        ']'
    ).encode()

    reader = StreamingJSONArrayReader()
    # One byte at a time: proves the scanner is genuinely incremental.
    objects = list(reader.iter_objects(raw[i:i + 1] for i in range(len(raw))))

    assert len(objects) == 2
    assert objects[0]["a"]["b"][2]["c"] == "}"
    assert objects[0]["s"] == 'he said "hi" {not a brace} [nor this]'
    assert objects[1]["a"] == "\\"
    assert objects[1]["t"] == "]["
    assert objects[1]["n"]["deep"]["deeper"]["x"] == 1
    assert reader.warnings == []
    assert reader.saw_close is True
    assert reader.objects == 2


def test_streaming_reader_flags_html_body():
    reader = StreamingJSONArrayReader()
    assert list(reader.iter_objects([b"<!DOCTYPE html><html></html>"])) == []
    assert "html_instead_of_json" in reader.warnings


def test_streaming_reader_survives_invalid_utf8_mid_stream():
    raw = b'[{"drug_name": "caf\xe9 tablet"}]'
    reader = StreamingJSONArrayReader()
    objects = list(reader.iter_objects([raw]))
    assert len(objects) == 1
    assert "tablet" in objects[0]["drug_name"]
    assert reader.warnings == []


# ===========================================================================
# drugs.json
# ===========================================================================
def test_drugs_json_three_drugs_two_plans(source, store, tmp_path):
    path = _write(tmp_path, "drugs.json", _drugs_payload())

    stats = source.ingest_drugs_json(str(path), 2026, issuer_id="12345")

    assert stats["drugs"] == 3
    assert stats["records"] == 6
    assert stats["formularies"] == 2
    assert stats["truncated"] is False
    assert stats["errors"] == []

    rows = store.query(
        "SELECT * FROM drug_records ORDER BY formulary_key, drug_name_raw")
    assert len(rows) == 6
    assert {r["formulary_key"] for r in rows} == {
        "hios:12345MN0010001", "hios:12345MN0020001"}
    assert {r["source"] for r in rows} == {"aca_mrf"}

    # drug_tier is uppercase-hyphenated free text: preserved verbatim.
    tiers = sorted({r["tier_raw"] for r in rows})
    assert tiers == ["GENERIC", "PREFERRED-BRAND", "SPECIALTY-TIER"]

    specialty = [r for r in rows if r["tier_raw"] == "SPECIALTY-TIER"]
    assert len(specialty) == 2
    assert all(r["prior_auth"] == 1 for r in specialty)      # bool -> 1
    assert all(r["specialty"] == 1 for r in specialty)
    assert all(r["tier"] is None for r in specialty)         # no digit in the label

    generic = sorted([r for r in rows if r["tier_raw"] == "GENERIC"],
                     key=lambda r: r["formulary_key"])
    assert generic[0]["step_therapy"] == 1 and generic[0]["quantity_limit"] == 0
    assert generic[1]["step_therapy"] == 0 and generic[1]["quantity_limit"] == 1
    assert generic[0]["rxcui"] == "617314"
    assert '"Lipitor"' in generic[0]["drug_name_raw"]
    assert json.loads(generic[0]["attrs"])["issuer_id"] == "12345"


def test_drugs_json_truncated_yields_complete_objects_and_warns(source, store, tmp_path):
    full = json.dumps(_drugs_payload())
    cut = full[: full.index('"1547220"') + 40]        # dies inside the third drug
    path = _write(tmp_path, "drugs_truncated.json", cut)

    stats = source.ingest_drugs_json(str(path), 2026)

    assert stats["drugs"] == 2                     # the two complete objects survive
    assert stats["records"] == 4
    assert stats["truncated"] is True
    assert any(w.startswith("truncated_json") for w in stats["warnings"])
    assert store.query("SELECT COUNT(*) AS n FROM drug_records")[0]["n"] == 4


def test_drugs_json_skips_off_year_plan_entries(source, tmp_path):
    payload = _drugs_payload()
    payload[0]["plans"][0]["years"] = [2025]
    path = _write(tmp_path, "drugs_years.json", payload)
    stats = source.ingest_drugs_json(str(path), 2026)
    assert stats["skipped_off_year"] == 1
    assert stats["records"] == 5


def test_drugs_json_streams_from_a_registered_fixture_url(source, fetcher, store, tmp_path):
    url = "https://acme.example/drugs.json"
    fetcher.register_fixture(url, str(_write(tmp_path, "drugs_url.json", _drugs_payload())))

    stats = source.ingest_drugs_json(url, 2026)

    assert stats["records"] == 6
    # The source file itself is registered as a document and attributed on each row.
    doc_ids = {r["doc_id"] for r in store.query("SELECT doc_id FROM drug_records")}
    assert len(doc_ids) == 1 and None not in doc_ids
    assert store.get_document(doc_ids.pop())["url"] == url


def test_drugs_json_max_bytes_stops_early_and_reports(source, tmp_path):
    path = _write(tmp_path, "drugs_big.json", _drugs_payload())
    stats = source.ingest_drugs_json(str(path), 2026, max_bytes=200)
    assert stats["bytes"] <= 200
    assert "stopped_at_max_bytes" in stats["warnings"]
    assert stats["truncated"] is True


def test_drugs_json_offline_without_fixture_reports_error(source):
    stats = source.ingest_drugs_json("https://nope.example/drugs.json", 2026)
    assert stats["records"] == 0
    assert stats["errors"] and stats["errors"][0].startswith("offline")


# ===========================================================================
# plans.json
# ===========================================================================
def test_plans_json_merges_cost_sharing_into_existing_puf_plan(source, store, tmp_path):
    source.ingest_plan_attributes(_write(tmp_path, "pa.csv", PLAN_ATTRIBUTES_CSV).as_posix(), 2026)
    path = _write(tmp_path, "plans.json", PLANS_JSON)

    stats = source.ingest_plans_json(str(path), 2026)

    assert stats["plans"] == 2
    assert stats["tiers"] == 3
    assert stats["cost_sharing_rows"] == 4
    assert stats["with_formulary_url"] == 2
    assert stats["documents"] == 2

    uid = PlanKey(lob="aca_individual", plan_year=2026,
                  hios_plan_id="12345MN0010001", state_code="MN").uid()
    plan = store.one("SELECT * FROM plans WHERE plan_uid=?", (uid,))
    assert plan["plan_name"] == "Acme Bronze 5000 (MRF)"
    # PUF-sourced identity survives the merge.
    assert plan["payer_name"] == "Acme Health Plan"
    assert plan["formulary_id"] == "FRM001"
    attrs = json.loads(plan["attrs"])
    assert attrs["metal_level"] == "Bronze"
    assert attrs["tier_names"] == ["GENERIC", "SPECIALTY-TIER"]
    generic = attrs["cost_sharing"][0]
    assert generic["mail_order"] is True
    assert generic["cost_sharing"][1]["pharmacy_type"] == "3-MONTH-IN-MAIL"
    assert generic["cost_sharing"][1]["copay_amount"] == 25.0
    assert attrs["cost_sharing"][1]["specialty"] is True
    assert attrs["last_updated_on"] == "2026-07-15"

    # The bronze formulary URL is the same one the PUF gave us: one document,
    # two links, and the PUF's higher confidence is not downgraded.
    links = store.query("SELECT * FROM plan_documents WHERE plan_uid=? ORDER BY confidence",
                        (uid,))
    assert len(links) == 1
    assert links[0]["confidence"] == pytest.approx(0.95)


def test_plans_json_creates_plans_when_no_puf_was_loaded(source, store, tmp_path):
    path = _write(tmp_path, "plans.json", PLANS_JSON)
    stats = source.ingest_plans_json(str(path), 2026)
    assert stats["plans"] == 2
    plan = store.one("SELECT * FROM plans WHERE hios_plan_id=?", ("12345MN0020001",))
    assert plan["payer_id"] == "hios-12345"
    assert plan["state_code"] == "MN"          # derived from the SCID layout
    link = store.one("SELECT * FROM plan_documents WHERE plan_uid=?", (plan["plan_uid"],))
    assert link["method"] == "structured_source"
    assert link["confidence"] == pytest.approx(0.90)


# ===========================================================================
# whole-issuer sync
# ===========================================================================
def test_sync_issuer_walks_index_plans_and_drugs(source, fetcher, store, tmp_path):
    index_url = "https://acme.example/mrf/index.json"
    plans_url = "https://acme.example/mrf/plans.json"
    drugs_url = "https://acme.example/mrf/drugs.json"
    fetcher.register_fixture(index_url, str(_write(tmp_path, "idx.json", {
        "provider_urls": ["https://acme.example/mrf/providers.json"],
        "formulary_urls": [drugs_url],
        "plan_urls": [plans_url],
    })))
    fetcher.register_fixture(plans_url, str(_write(tmp_path, "p.json", PLANS_JSON)))
    fetcher.register_fixture(drugs_url, str(_write(tmp_path, "d.json", _drugs_payload())))

    report = source.sync_issuer(index_url, 2026, issuer_id="12345")

    assert report["ok"] is True
    assert report["plans"] == 2
    assert report["records"] == 6
    assert report["formularies"] == 2
    assert report["errors"] == []
    assert store.query("SELECT COUNT(*) AS n FROM drug_records")[0]["n"] == 6


def test_sync_issuer_on_a_broken_issuer_reports_instead_of_raising(source, fetcher, tmp_path):
    index_url = "https://broken.example/index.json"
    fetcher.register_fixture(index_url, str(_write(
        tmp_path, "broken.html", "<html><body>Site under maintenance</body></html>")))

    report = source.sync_issuer(index_url, 2026)

    assert report["ok"] is False
    assert "html_instead_of_json" in report["errors"]
    assert report["records"] == 0


# ===========================================================================
# small helpers
# ===========================================================================
@pytest.mark.parametrize("raw,tier,specialty", [
    ("TIER-1", 1, False),
    ("PREFERRED-BRAND", None, False),
    ("SPECIALTY-TIER", None, True),
    ("NON-PREFERRED-SPECIALTY-4", 4, True),
    (None, None, False),
])
def test_parse_tier_projects_without_losing_the_raw_string(raw, tier, specialty):
    parsed_tier, label, is_specialty = parse_tier(raw)
    assert parsed_tier == tier
    assert is_specialty is specialty
    if raw:
        assert label and label.lower() == raw.replace("-", " ").lower()


@pytest.mark.parametrize("value,expected", [
    (True, True), (False, False), ("true", True), ("Yes", True), ("N", False),
    (1, True), (0, False), (None, None), ("", None), ("maybe", None),
])
def test_as_bool_tolerates_what_issuers_actually_send(value, expected):
    assert as_bool(value) is expected


def test_offline_mode_really_is_offline(fetcher):
    with pytest.raises(OfflineError):
        fetcher.get("https://example.com/definitely-not-a-fixture")
