"""The government fallback: what it covers, and what it must refuse to.

These run fully offline. The store and the PUF sync are fakes, which is the
point of injecting the sync callable rather than constructing a source inside
the module -- the expensive download is a seam, so its *policy* (at most once
per run, never fatal, never circular) is testable without a network.
"""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from formularyone.govfallback import (GOVERNMENT_DRUG_SOURCES,
                                      government_fallback)


class FakeStore:
    """Records what was asked for, so the tests can assert on the queries."""

    def __init__(self, records=None):
        # {formulary_id: [record, ...]}, only for government sources
        self._records = dict(records or {})
        self.count_calls = []
        self.get_calls = []

    def drug_record_counts(self, keys, sources=()):
        self.count_calls.append((tuple(keys), tuple(sources)))
        return {k: len(self._records.get(k, ())) for k in keys
                if self._records.get(k)}

    def get_drug_records(self, key, sources=()):
        self.get_calls.append((key, tuple(sources)))
        return list(self._records.get(key, ()))


def rec(name, tier=1, source="cms_part_d_puf"):
    return NS(drug_name=name, tier=tier, source_system=source)


def plan(fid, contract="H1234", pbp="001", name="Test Plan"):
    return NS(formulary_id=fid, plan_name=name, plan_type="HMO",
              payer_name="Test Payer",
              key=NS(contract_id=contract, plan_id=pbp, segment_id="",
                     plan_year=2026),
              geo=[NS(state_code="NY", county_name="New York")])


PAYER = NS(name="Test Payer", payer_id="test")


# -- the core case ----------------------------------------------------------

def test_serves_a_blocked_payer_from_data_already_on_file():
    """The whole reason this module exists: no site access, real drug rows."""
    store = FakeStore({"00026001": [rec("metformin"), rec("atorvastatin")]})
    result = government_fallback(store, [plan("00026001")], PAYER,
                                 {"state_code": "NY"}, "10001")

    assert result.covered == 1
    assert result.uncovered == 0
    assert result.drug_rows == 2
    assert result.ingested is False          # nothing needed downloading
    row = result.rows[0]
    assert row["drug_record_count"] == 2
    assert row["verified"] is True
    assert row["formulary_url"] == ""        # there is no document, by design
    assert row["document_kind"] == "structured"
    assert "cms_part_d_puf" in row["url_method"]
    assert "fallback" in row["url_method"]
    assert len(row["_gov_records"]) == 2


def test_only_government_sources_are_consulted():
    """Our own earlier scrape must never count as government coverage.

    Otherwise the fallback becomes circular: a payer we failed to scrape today
    would look 'government-covered' by a stale row we scraped ourselves last
    month, and the run would report GOVERNMENT_DATA having learnt nothing.
    """
    store = FakeStore({"00026001": [rec("metformin")]})
    government_fallback(store, [plan("00026001")], PAYER)

    for _keys, sources in store.count_calls:
        assert sources == GOVERNMENT_DRUG_SOURCES
    for _key, sources in store.get_calls:
        assert sources == GOVERNMENT_DRUG_SOURCES
    assert "payer_site" not in GOVERNMENT_DRUG_SOURCES
    assert "payer_api" not in GOVERNMENT_DRUG_SOURCES


# -- the on-demand sync -----------------------------------------------------

def test_syncs_the_puf_once_when_nothing_is_on_file():
    """The gap round 3 left: the pre-check only fired if the PUF was already in."""
    store = FakeStore()          # empty to begin with
    calls = []

    def fake_sync():
        calls.append(1)
        store._records["00026001"] = [rec("metformin"), rec("lisinopril")]

    result = government_fallback(store, [plan("00026001")], PAYER,
                                 ingest_part_d=fake_sync)

    assert calls == [1]
    assert result.ingested is True
    assert result.covered == 1
    assert result.drug_rows == 2


def test_sync_is_not_attempted_when_data_is_already_present():
    """A multi-hundred-MB download must not happen for nothing."""
    store = FakeStore({"00026001": [rec("metformin")]})
    calls = []
    government_fallback(store, [plan("00026001")], PAYER,
                        ingest_part_d=lambda: calls.append(1))
    assert calls == []


def test_sync_runs_at_most_once_for_many_uncovered_plans():
    store = FakeStore()
    calls = []
    plans = [plan(f"0002600{i}", pbp=f"00{i}") for i in range(1, 6)]
    government_fallback(store, plans, PAYER,
                        ingest_part_d=lambda: calls.append(1))
    assert calls == [1], "one sync per run, not one per plan"


def test_a_failed_sync_is_reported_not_raised():
    """A dead CMS download must not turn a survivable run into a crash."""
    store = FakeStore()

    def boom():
        raise RuntimeError("data.cms.gov returned 503")

    result = government_fallback(store, [plan("00026001")], PAYER,
                                 ingest_part_d=boom)

    assert result.covered == 0
    assert result.uncovered == 1
    assert result.ingested is False
    assert any("503" in n for n in result.notes)


def test_a_fresh_database_acquires_formulary_ids_after_the_sync():
    """The trap: on an empty DB the roster has no formulary_id at all.

    CMS keys plans by CONTRACT_ID+PLAN_ID+SEGMENT_ID and it is the PUF's own
    plan-information table that supplies FORMULARY_ID. So before the first
    ingest there is no key to look anything up by -- a fallback that only
    queried up front would download the answer and then report nothing.
    """
    store = FakeStore()
    p = plan(None)                       # no formulary_id yet

    def fake_sync():
        store._records["00026001"] = [rec("metformin"), rec("warfarin")]

    def fake_refresh(plans):
        for pl in plans:                 # what ingestion would have supplied
            pl.formulary_id = "00026001"

    result = government_fallback(store, [p], PAYER,
                                 ingest_part_d=fake_sync,
                                 refresh_formulary_ids=fake_refresh)

    assert result.ingested is True
    assert result.covered == 1, "the sync's own data must be usable in-run"
    assert result.drug_rows == 2
    assert result.rows[0]["formulary_id"] == "00026001"


def test_a_failing_id_refresh_is_survivable():
    store = FakeStore()

    def fake_refresh(plans):
        raise RuntimeError("plans table is locked")

    result = government_fallback(store, [plan(None)], PAYER,
                                 ingest_part_d=lambda: None,
                                 refresh_formulary_ids=fake_refresh)
    assert result.covered == 0
    assert any("re-resolve" in n for n in result.notes)


def test_the_no_key_note_names_the_real_structural_gap():
    """EGWP is excluded from the PUF by CMS, so this is not a bug to chase."""
    result = government_fallback(FakeStore(), [plan(None)], PAYER)
    joined = " ".join(result.notes)
    assert "EGWP" in joined or "Employer" in joined or "employer" in joined


def test_no_sync_callable_means_no_download():
    """--no-puf-fetch / offline mode: use what's on file, fetch nothing."""
    store = FakeStore()
    result = government_fallback(store, [plan("00026001")], PAYER)
    assert result.covered == 0
    assert result.ingested is False


# -- partial and empty coverage --------------------------------------------

def test_mixed_roster_reports_both_halves():
    store = FakeStore({"00026001": [rec("metformin")]})
    plans = [plan("00026001", pbp="001"), plan("00026002", pbp="002")]
    result = government_fallback(store, plans, PAYER)

    assert result.covered == 1
    assert result.uncovered == 1
    assert result.rows[0]["plan_id"] == "001"


def test_plans_without_a_formulary_id_are_uncovered_and_explained():
    """Commercial/ACA plans often have no CMS formulary id to look up by."""
    store = FakeStore({"00026001": [rec("metformin")]})
    p = plan(None)
    result = government_fallback(store, [p], PAYER)

    assert result.covered == 0
    assert result.uncovered == 1
    assert any("formulary_id" in n for n in result.notes)
    assert store.count_calls == [], "must not query with no keys"


def test_empty_roster_is_harmless():
    result = government_fallback(FakeStore(), [], PAYER)
    assert result.covered == 0 and result.uncovered == 0
    assert not result.notes
    assert bool(result) is False


def test_a_count_without_records_does_not_emit_a_zero_row():
    """A stale count with no rows behind it must not fabricate a result."""
    store = FakeStore()
    store._records = {}
    store.drug_record_counts = lambda keys, sources=(): {"00026001": 5}
    result = government_fallback(store, [plan("00026001")], PAYER)
    assert result.covered == 0
    assert result.uncovered == 1


def test_result_truthiness_tracks_whether_anything_was_found():
    store = FakeStore({"00026001": [rec("metformin")]})
    assert bool(government_fallback(store, [plan("00026001")], PAYER)) is True
    assert bool(government_fallback(FakeStore(), [plan("00026001")], PAYER)) is False


def test_geo_falls_back_to_run_level_geography():
    """A plan with no geo of its own still gets the run's state/county."""
    store = FakeStore({"00026001": [rec("metformin")]})
    p = plan("00026001")
    p.geo = []
    result = government_fallback(store, [p], PAYER,
                                 {"state_code": "CA", "county_name": "Alameda"},
                                 "94601")
    row = result.rows[0]
    assert row["state"] == "CA"
    assert row["county"] == "Alameda"
    assert row["zip_code"] == "94601"


def test_source_system_is_carried_through_when_it_is_a_marketplace_row():
    """ACA rows come from a different filing; the provenance must not lie."""
    store = FakeStore({"00026001": [rec("metformin", source="aca_mrf")]})
    result = government_fallback(store, [plan("00026001")], PAYER)
    assert "aca_mrf" in result.rows[0]["url_method"]


def test_row_is_shaped_like_a_discovered_row():
    """write_outputs and scrub_unreliable_urls both read these keys."""
    store = FakeStore({"00026001": [rec("metformin")]})
    row = government_fallback(store, [plan("00026001")], PAYER).rows[0]
    for key in ("payer_name", "plan_name", "plan_type", "contract_id",
                "plan_id", "segment_id", "plan_year", "state", "county",
                "zip_code", "formulary_id", "formulary_url", "url_confidence",
                "url_method", "verified", "drug_record_count",
                "document_sha256", "document_kind", "extract_status"):
        assert key in row, f"missing output column {key}"


def test_extract_status_does_not_read_as_a_rejection():
    """`extract_status.startswith('rejected')` decides QA_FAILED upstream."""
    store = FakeStore({"00026001": [rec("metformin")]})
    row = government_fallback(store, [plan("00026001")], PAYER).rows[0]
    assert not row["extract_status"].startswith("rejected")
