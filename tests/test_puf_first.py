"""The compliant, no-bypass-needed fix: use the government's own filing first.

CMS requires every Part D plan to file its drug-level formulary content
(``sources/cms_part_d.py`` already ingests it into ``drug_records``, keyed by
``FORMULARY_ID`` -- the same value ``plans.formulary_id`` carries once a
plan's CMS Landscape row is ingested). That is the *same* drug list a payer's
own PDF would contain, published free, monthly, with no login and nothing to
scrape. Before this fix, a run still crawled the payer's website for every
plan even when its drug data was already sitting in this database -- wasting
budget, and for a bot-walled payer, wasting attempts, on a document that
brought nothing a government filing didn't already have.

``formulary_scraper.split_puf_satisfied()`` is the fix: it separates plans
whose ``formulary_id`` already has government-sourced rows on file from
those that still need discovery, so the crawler/adapter/browser-agent stages
never even run for the former.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from formularyone.config import Settings  # noqa: E402
from formularyone.db import Store  # noqa: E402
from formularyone.discovery.registry import get_registry  # noqa: E402
from formularyone.models import DrugRecord, GeoScope, Plan, PlanKey  # noqa: E402

import formulary_scraper as scraper  # noqa: E402


@pytest.fixture
def settings(tmp_path):
    s = Settings(dsn=f"sqlite:///{tmp_path}/formularyone.db", data_dir=tmp_path,
                cache_dir=tmp_path / "cache", docs_dir=tmp_path / "documents",
                export_dir=tmp_path / "exports", fixtures_dir=tmp_path / "fixtures",
                offline=True)
    s.ensure_dirs()
    return s


@pytest.fixture
def store(settings):
    return Store(settings.dsn)


def _plan(payer_id: str, formulary_id: str | None, plan_name: str = "Test Plan") -> Plan:
    return Plan(
        key=PlanKey(lob="medicare_pdp", plan_year=2026, contract_id="S1234",
                    plan_id="001", payer_id=payer_id),
        payer_id=payer_id, payer_name=payer_id.title(), plan_name=plan_name,
        formulary_id=formulary_id, geo=[GeoScope(state_code="NY")],
    )


def _drug(formulary_key: str, source: str, name: str = "Atorvastatin") -> DrugRecord:
    return DrugRecord(formulary_key=formulary_key, source=source,
                      drug_name_raw=name, tier=2)


class TestStoreDrugRecordAccess:
    """The two new Store methods `split_puf_satisfied` is built on."""

    def test_counts_only_the_requested_sources(self, store):
        store.insert_drug_records([
            _drug("FRM001", "cms_part_d_puf", "A"),
            _drug("FRM001", "cms_part_d_puf", "B"),
            _drug("FRM001", "payer_site", "C"),   # this tool's own earlier scrape
            _drug("FRM002", "payer_site", "D"),
        ])
        counts = store.drug_record_counts(["FRM001", "FRM002", "FRM999"],
                                          sources=("cms_part_d_puf",))
        assert counts == {"FRM001": 2}, (
            "a prior scrape of our own must not count as government coverage")

    def test_counts_with_no_source_filter_counts_everything(self, store):
        store.insert_drug_records([_drug("FRM001", "payer_site")])
        assert store.drug_record_counts(["FRM001"]) == {"FRM001": 1}

    def test_empty_key_list_returns_empty_dict_without_querying(self, store):
        assert store.drug_record_counts([]) == {}

    def test_get_drug_records_round_trips_the_real_fields(self, store):
        store.insert_drug_records([DrugRecord(
            formulary_key="FRM001", source="cms_part_d_puf",
            drug_name_raw="Metformin HCl", tier=1, tier_label="Generic",
            prior_auth=False, step_therapy=True, rxcui="6809")])
        records = store.get_drug_records("FRM001", sources=("cms_part_d_puf",))
        assert len(records) == 1
        rec = records[0]
        assert rec.drug_name_raw == "Metformin HCl"
        assert rec.tier == 1
        assert rec.step_therapy is True
        assert rec.prior_auth is False
        assert rec.rxcui == "6809"

    def test_get_drug_records_respects_the_source_filter(self, store):
        store.insert_drug_records([
            _drug("FRM001", "cms_part_d_puf", "Gov Drug"),
            _drug("FRM001", "payer_site", "Scraped Drug"),
        ])
        gov_only = store.get_drug_records("FRM001", sources=("cms_part_d_puf",))
        assert [r.drug_name_raw for r in gov_only] == ["Gov Drug"]


class TestSplitPufSatisfied:
    def test_a_plan_with_government_drug_data_is_pulled_out(self, store):
        payer = get_registry().get("humana")
        store.insert_drug_records([
            _drug("FRM001", "cms_part_d_puf", "Lisinopril"),
            _drug("FRM001", "cms_part_d_puf", "Amlodipine"),
        ])
        plan = _plan("humana", "FRM001")
        remaining, rows = scraper.split_puf_satisfied(
            store, [plan], payer, {"state_code": "NY"}, "10001")

        assert remaining == [], "a plan CMS already answered should need no discovery"
        assert len(rows) == 1
        row = rows[0]
        assert row["drug_record_count"] == 2
        assert row["url_method"] == "cms_part_d_puf"
        assert row["verified"] is True
        assert row["formulary_url"] == "", (
            "no payer document was fetched -- there must be no URL claimed for one")
        assert len(row["_puf_records"]) == 2

    def test_a_plan_with_only_our_own_prior_scrape_still_needs_discovery(self, store):
        """The whole point of restricting to GOVERNMENT_DRUG_SOURCES: a plan
        this tool already scraped from the payer's own site in an earlier
        run must not look "already covered" by that scrape -- otherwise the
        check is circular and never actually verifies anything against CMS."""
        payer = get_registry().get("humana")
        store.insert_drug_records([_drug("FRM002", "payer_site", "Whatever")])
        plan = _plan("humana", "FRM002")
        remaining, rows = scraper.split_puf_satisfied(
            store, [plan], payer, {"state_code": "NY"}, "10001")
        assert remaining == [plan]
        assert rows == []

    def test_a_plan_with_no_formulary_id_still_needs_discovery(self, store):
        payer = get_registry().get("humana")
        plan = _plan("humana", None)
        remaining, rows = scraper.split_puf_satisfied(
            store, [plan], payer, {"state_code": "NY"}, "10001")
        assert remaining == [plan]
        assert rows == []

    def test_a_plan_with_no_matching_drug_data_still_needs_discovery(self, store):
        payer = get_registry().get("humana")
        plan = _plan("humana", "FRM-UNKNOWN")
        remaining, rows = scraper.split_puf_satisfied(
            store, [plan], payer, {"state_code": "NY"}, "10001")
        assert remaining == [plan]
        assert rows == []

    def test_mixed_roster_splits_correctly(self, store):
        """The realistic case: some of a payer's plans share a formulary CMS
        already has on file, others don't -- only the covered ones skip
        discovery."""
        payer = get_registry().get("humana")
        store.insert_drug_records([_drug("FRM-COVERED", "cms_part_d_puf")])
        covered = _plan("humana", "FRM-COVERED", "Covered Plan")
        uncovered = _plan("humana", "FRM-NOT-COVERED", "Uncovered Plan")
        remaining, rows = scraper.split_puf_satisfied(
            store, [covered, uncovered], payer, {"state_code": "NY"}, "10001")
        assert remaining == [uncovered]
        assert len(rows) == 1
        assert rows[0]["plan_name"] == "Covered Plan"

    def test_one_query_per_call_not_per_plan(self, store, monkeypatch):
        """`drug_record_counts` must be called once for the whole roster, not
        once per plan -- otherwise a large roster turns this cheap check
        into N queries."""
        payer = get_registry().get("humana")
        store.insert_drug_records([_drug("FRM-A", "cms_part_d_puf"),
                                   _drug("FRM-B", "cms_part_d_puf")])
        plans = [_plan("humana", "FRM-A", "A"), _plan("humana", "FRM-B", "B")]
        calls = []
        original = store.drug_record_counts
        def spy(*a, **kw):
            calls.append(1)
            return original(*a, **kw)
        monkeypatch.setattr(store, "drug_record_counts", spy)
        scraper.split_puf_satisfied(store, plans, payer, {"state_code": "NY"}, "10001")
        assert len(calls) == 1


class TestScrubLeavesPufRowsAlone:
    """A PUF-satisfied row has no URL by design -- the scrub logic must not
    mistake "no URL" for "wrong page"; it must key off drug_record_count."""

    def test_an_empty_url_with_real_drug_rows_is_left_alone(self):
        row = {"formulary_url": "", "drug_record_count": 6347,
              "document_kind": "structured", "verified": True}
        rows = [row]
        scraper.scrub_unreliable_urls(rows)
        assert rows[0] == row
