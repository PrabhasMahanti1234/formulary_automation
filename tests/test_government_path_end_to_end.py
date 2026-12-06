"""Can the government path actually fire? End to end, against a real ingest.

This exists because of a finding that made every other government-path test
beside the point. The shipped database at `data/formularyone.db` holds **5,979
plans, every one from `cms_landscape`, and not a single one with a
`formulary_id`** -- and 13,368 drug records, every one from `payer_site`, none
from `cms_part_d_puf`. The Part D PUF has never been ingested.

That matters because both halves of the government path are keyed on
`formulary_id`: round 3's pre-check (`split_puf_satisfied`) and round 4's
post-failure fallback (`govfallback.government_fallback`). On a database in
that state neither can ever return anything, no matter how correct it is --
and both would do so *silently*, looking like "CMS has nothing for this
plan" rather than "CMS has never been asked".

The chain that has to hold is subtle enough to be worth pinning:

1. The CMS **Landscape** file carries contract/plan/segment and premium, but
   **no formulary id** -- `cms_landscape` only ever *preserves* one it finds
   already on the row (`formulary_id=clean(prior.get("formulary_id"))`).
2. It is the **Part D PUF's** plan-information table that supplies
   `FORMULARY_ID`.
3. So the two ingests have to agree on plan identity, or the PUF writes a
   second row and the landscape row keeps its empty `formulary_id` forever.
   They agree because `PlanKey.canonical_id()` is
   `{contract}-{plan:03}-{segment:03}` for Medicare -- independent of payer,
   source and ingest order -- and `upsert_plans` merges with
   `COALESCE(excluded.formulary_id, plans.formulary_id)`.

Every step of that is exercised below against the real ingest code, so a
regression in any of it fails here rather than showing up months later as a
government fallback that quietly returns nothing.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from formularyone.config import Settings  # noqa: E402
from formularyone.db import Store  # noqa: E402
from formularyone.geo import GeoIndex  # noqa: E402
from formularyone.govfallback import government_fallback  # noqa: E402
from formularyone.http import Fetcher  # noqa: E402
from formularyone.models import Plan, PlanKey  # noqa: E402
from formularyone.sources.cms_part_d import CmsPartDSource, lob_for_contract  # noqa: E402

from tests.test_cms_part_d import _make_release_zip  # noqa: E402

#: Straight from the PUF fixture: contract H1234, plan 001, formulary F100.
CONTRACT, PBP, SEGMENT, FORMULARY = "H1234", "001", "000", "F100"


@pytest.fixture
def settings(tmp_path):
    return Settings(
        dsn=f"sqlite:///{tmp_path}/formularyone.db",
        data_dir=tmp_path,
        cache_dir=tmp_path / "cache",
        docs_dir=tmp_path / "documents",
        export_dir=tmp_path / "exports",
        fixtures_dir=tmp_path / "fixtures",
    )


@pytest.fixture
def store(settings):
    store = Store(settings.dsn)
    store.init_schema()
    return store


@pytest.fixture
def source(store, settings):
    return CmsPartDSource(store, Fetcher(settings), settings=settings,
                          geo=GeoIndex(geo_dir=REPO_ROOT / "data" / "geo"))


def landscape_plan() -> Plan:
    """A roster plan exactly as the shipped database holds them.

    Real contract/plan/segment, real payer, and -- the whole point -- **no
    formulary_id**, because the Landscape file does not carry one.
    """
    key = PlanKey(lob=lob_for_contract(CONTRACT), plan_year=2026,
                  contract_id=CONTRACT, plan_id=PBP, segment_id=SEGMENT)
    return Plan(key=key, payer_id="acme", payer_name="Acme Health Plan",
                plan_name="Acme Gold HMO", plan_type="HMO",
                formulary_id=None, source="cms_landscape")


PAYER = NS(name="Acme Health Plan", payer_id="acme")


# -- the precondition this whole file is about -----------------------------

def test_a_landscape_only_roster_has_no_key_to_look_anything_up_by(store):
    """The shipped database's actual state, reproduced."""
    plan = landscape_plan()
    store.upsert_plans([plan])
    assert plan.formulary_id is None

    result = government_fallback(store, [plan], PAYER)
    assert result.covered == 0
    assert result.uncovered == 1
    assert any("formulary_id" in note for note in result.notes), \
        "it must say *why* it found nothing, not just find nothing"


# -- the chain -------------------------------------------------------------

def test_the_puf_supplies_the_formulary_id_the_landscape_row_lacks(
        source, store, tmp_path):
    """Step 1-3: ingest order must not matter, and identity must match."""
    plan = landscape_plan()
    store.upsert_plans([plan])

    before = store.one("SELECT formulary_id FROM plans WHERE plan_uid = ?",
                       [plan.uid()])
    assert not (before or {}).get("formulary_id")

    source.ingest_zip(_make_release_zip(tmp_path), contract_year=2026)

    after = store.one("SELECT formulary_id FROM plans WHERE plan_uid = ?",
                      [plan.uid()])
    assert after is not None, (
        "the PUF wrote a different plan_uid than the landscape row -- the two "
        "ingests disagree about plan identity, and the government path can "
        "never resolve a formulary id")
    assert after["formulary_id"] == FORMULARY


def test_identity_holds_in_the_other_ingest_order_too(source, store, tmp_path):
    """PUF first, roster second: the landscape upsert must not erase the id."""
    source.ingest_zip(_make_release_zip(tmp_path), contract_year=2026)
    plan = landscape_plan()
    store.upsert_plans([plan])

    row = store.one("SELECT formulary_id FROM plans WHERE plan_uid = ?",
                    [plan.uid()])
    assert row["formulary_id"] == FORMULARY, \
        "COALESCE should have preserved the PUF's id against a null"


def test_the_puf_lands_drug_rows_under_a_government_source(source, store,
                                                          tmp_path):
    source.ingest_zip(_make_release_zip(tmp_path), contract_year=2026)
    counts = store.drug_record_counts(
        [FORMULARY], sources=("cms_part_d_puf", "cms_marketplace_puf", "aca_mrf"))
    assert counts.get(FORMULARY), (
        "drug rows must be attributed to a government source, or the "
        "fallback will refuse to count them")


# -- the payoff ------------------------------------------------------------

def test_the_fallback_rescues_a_plan_once_the_puf_is_on_file(source, store,
                                                            tmp_path):
    """The case the whole feature exists for, proven against real ingests."""
    plan = landscape_plan()
    store.upsert_plans([plan])
    source.ingest_zip(_make_release_zip(tmp_path), contract_year=2026)

    # Refresh the id the way formulary_scraper's `_refresh_ids` does.
    row = store.one("SELECT formulary_id FROM plans WHERE plan_uid = ?",
                    [plan.uid()])
    plan.formulary_id = row["formulary_id"]

    result = government_fallback(store, [plan], PAYER,
                                 {"state_code": "MN"}, "55101")
    assert result.covered == 1
    assert result.drug_rows > 0
    out = result.rows[0]
    assert out["formulary_id"] == FORMULARY
    assert out["formulary_url"] == ""        # no document, by design
    assert out["document_kind"] == "structured"
    assert out["drug_record_count"] == result.drug_rows


def test_the_sync_seam_repairs_a_cold_database_by_itself(source, store,
                                                         tmp_path):
    """The real end-to-end shape: empty DB, roster with no ids, one sync.

    This is the sequence a live run performs, with only the network replaced:
    the fallback finds no key, triggers the ingest, re-resolves the ids the
    ingest just supplied, and serves the plan. If `refresh_formulary_ids` were
    missing, this run would download the entire PUF and still report nothing.
    """
    plan = landscape_plan()
    store.upsert_plans([plan])
    synced = []

    def fake_sync():
        synced.append(1)
        source.ingest_zip(_make_release_zip(tmp_path), contract_year=2026)

    def refresh_ids(plans):
        uids = [p.uid() for p in plans]
        marks = ",".join("?" for _ in uids)
        rows = store.query(
            f"SELECT plan_uid, formulary_id FROM plans WHERE plan_uid IN ({marks})",
            uids)
        by_uid = {r["plan_uid"]: r.get("formulary_id") for r in rows}
        for p in plans:
            if not p.formulary_id and by_uid.get(p.uid()):
                p.formulary_id = by_uid[p.uid()]

    result = government_fallback(store, [plan], PAYER,
                                 ingest_part_d=fake_sync,
                                 refresh_formulary_ids=refresh_ids)

    assert synced == [1], "exactly one sync"
    assert result.ingested is True
    assert result.covered == 1, (
        "the fallback ingested the PUF and then failed to use it -- this is "
        "the silent no-op `refresh_formulary_ids` exists to prevent")
    assert result.drug_rows > 0


def test_without_the_refresh_seam_the_download_is_wasted(source, store,
                                                         tmp_path):
    """Pins the failure mode, so nobody 'simplifies' the seam away later."""
    plan = landscape_plan()
    store.upsert_plans([plan])

    result = government_fallback(
        store, [plan], PAYER,
        ingest_part_d=lambda: source.ingest_zip(
            _make_release_zip(tmp_path), contract_year=2026),
        refresh_formulary_ids=None)

    assert result.ingested is True
    assert result.covered == 0, \
        "expected the documented failure: ingested, but no key to look up by"
