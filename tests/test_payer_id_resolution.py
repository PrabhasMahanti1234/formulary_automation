"""A CMS source's own text does not get to invent a payer's identity.

Real evidence, pulled from a live validation run: CMS's own CY2026 Landscape
file lists CDPHP's actual Medicare contract (H3388) with
``Parent Organization Name = "Lifetime Healthcare, Inc."`` -- the holding
company name Excellus BlueCross BlueShield uses as one of its own configured
aliases (``config/payers.yaml``: ``excellus.aliases`` includes
"Lifetime Healthcare"). Before this fix, ingestion did
``payer_id = slugify(parent_org)``, so CDPHP's own plans were tagged
``payer_id="lifetime-healthcare-inc"``, and the resolver's alias-matching
fallback then let a query for **Excellus** pull CDPHP's plans in and crawl
CDPHP's own site under Excellus's name -- while CDPHP's own run, querying by
its own name, still had to fight through a fuzzy LIKE clause rather than a
clean payer_id match.

The fix has two layers, and both are tested here:

1. **Ingestion** (``cms_landscape.py``, ``cms_part_d.py``, ``marketplace.py``)
   now resolves ``payer_id`` through the registry -- preferring the more
   specific marketing/contract/issuer name over a shared parent-org string --
   before ever falling back to inventing an id from raw CMS text.
2. **Querying** (``formulary_scraper.py::_query_plans``) treats the
   alias-LIKE fallback as a rescue net for plans no payer claimed, not a
   second identity check: it never returns a row whose ``payer_id`` already
   belongs to a *different* configured payer.

Either layer alone would have closed this specific collision; both are
tested because either could regress independently.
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
from formularyone.geo import GeoIndex  # noqa: E402
from formularyone.http import Fetcher  # noqa: E402
from formularyone.sources.cms_landscape import CmsLandscapeSource  # noqa: E402

import formulary_scraper as scraper  # noqa: E402

LANDSCAPE_HEADER = [
    "Contract ID", "Plan ID", "Segment ID", "Contract Year",
    "Parent Organization Name", "Organization Marketing Name", "Plan Name",
    "Plan Type", "SNP Plan Type", "Overall Star Rating", "Premium",
    "Deductible", "State", "County",
]
PREAMBLE = ["Medicare Advantage/Part D Landscape Source File", "August 2026", ""]


def _table(rows) -> str:
    import csv
    import io
    buf = io.StringIO()
    for line in PREAMBLE:
        buf.write(line + "\n")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(LANDSCAPE_HEADER)
    for row in rows:
        assert len(row) == len(LANDSCAPE_HEADER)
        writer.writerow(row)
    return buf.getvalue()


# The exact real-world row: CDPHP's own Medicare Advantage contract, as CMS
# itself publishes it -- "Parent Organization Name" says Excellus's holding
# company, "Organization Marketing Name" says CDPHP.
CDPHP_ROW = ["H3388", "014", "000", "2026", "Lifetime Healthcare, Inc.",
            "CDPHP Medicare Advantage", "CDPHP $0 Medicare Rx (HMO)",
            "HMO", "", "4.0", "0.00", "0", "NY", "Albany"]

# A genuine Excellus contract, for contrast -- must still resolve correctly.
EXCELLUS_ROW = ["H1234", "001", "000", "2026", "Excellus Health Plan, Inc.",
               "Excellus BlueCross BlueShield Medicare", "Excellus Journey (HMO)",
               "HMO", "", "4.0", "0.00", "0", "NY", "Monroe"]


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


@pytest.fixture
def fetcher(settings):
    return Fetcher(settings)


@pytest.fixture
def geo():
    return GeoIndex(geo_dir=REPO_ROOT / "data" / "geo")


@pytest.fixture
def registry():
    # The real, shipped config -- this is what makes the test a genuine
    # regression guard for the actual CDPHP/Excellus entries, not a stand-in.
    return get_registry(refresh=True)


class TestIngestionResolvesThroughTheRegistry:
    def test_cdphps_own_contract_is_tagged_cdphp_not_its_parent_org_string(
            self, store, fetcher, settings, geo, registry, tmp_path):
        source = CmsLandscapeSource(store, fetcher, settings=settings, geo=geo,
                                    registry=registry)
        path = tmp_path / "landscape.csv"
        path.write_text(_table([CDPHP_ROW]), encoding="utf-8")

        source.ingest(str(path))

        rows = store.query(
            "SELECT payer_id, payer_name, parent_org FROM plans "
            "WHERE contract_id = ? AND plan_id = ?", ("H3388", "014"))
        assert rows, "the row was not ingested at all"
        assert rows[0]["payer_id"] == "cdphp", (
            f"CDPHP's own contract was tagged {rows[0]['payer_id']!r} -- "
            f"CMS's 'Parent Organization Name' text ({rows[0]['parent_org']!r}) "
            f"was used as an identity key instead of resolving through the "
            f"registry via the more specific marketing name")

    def test_a_genuine_excellus_contract_still_resolves_to_excellus(
            self, store, fetcher, settings, geo, registry, tmp_path):
        """The fix must not just stop matching CDPHP -- Excellus itself must
        still work when it is genuinely Excellus's own contract."""
        source = CmsLandscapeSource(store, fetcher, settings=settings, geo=geo,
                                    registry=registry)
        path = tmp_path / "landscape.csv"
        path.write_text(_table([EXCELLUS_ROW]), encoding="utf-8")
        source.ingest(str(path))

        rows = store.query(
            "SELECT payer_id FROM plans WHERE contract_id = ? AND plan_id = ?",
            ("H1234", "001"))
        assert rows and rows[0]["payer_id"] == "excellus"

    def test_an_unconfigured_payer_still_gets_an_invented_id(
            self, store, fetcher, settings, geo, registry, tmp_path):
        """Payers we have not curated must keep working exactly as before --
        this fix must not make ingestion parent_org-blind, only registry-first."""
        source = CmsLandscapeSource(store, fetcher, settings=settings, geo=geo,
                                    registry=registry)
        row = ["H9999", "001", "000", "2026", "Totally Unknown Parent Co",
              "Totally Unknown Marketing Name", "Mystery Plan", "HMO", "",
              "3.0", "0.00", "0", "WY", "Laramie"]
        path = tmp_path / "landscape.csv"
        path.write_text(_table([row]), encoding="utf-8")
        source.ingest(str(path))

        rows = store.query(
            "SELECT payer_id FROM plans WHERE contract_id = ?", ("H9999",))
        assert rows and rows[0]["payer_id"] not in ("", None)
        assert "unknown-marketing-name" in rows[0]["payer_id"] or \
               "unknown-parent-co" in rows[0]["payer_id"]


class TestQueryPlansNeverCrossesPayerLines:
    """Belt-and-suspenders: even a row ingestion mis-tags must never leak
    into a sibling payer's query."""

    def _ingest_both(self, store, fetcher, settings, geo, registry, tmp_path,
                     resolving_registry=None):
        # Ingest using a registry that CANNOT resolve either name (simulating
        # a still-unpatched or unknown-payer ingestion) so the row keeps the
        # dangerous payer_id CMS's raw text would produce on its own -- this
        # isolates the query-layer guard from the ingestion-layer fix.
        from formularyone.discovery.registry import PayerRegistry
        blind = resolving_registry or PayerRegistry()  # empty: .find() always None
        source = CmsLandscapeSource(store, fetcher, settings=settings, geo=geo,
                                    registry=blind)
        path = tmp_path / "landscape.csv"
        path.write_text(_table([CDPHP_ROW]), encoding="utf-8")
        source.ingest(str(path))

    def test_a_mis_tagged_row_still_does_not_leak_to_the_sibling_payer(
            self, store, fetcher, settings, geo, registry, tmp_path):
        self._ingest_both(store, fetcher, settings, geo, registry, tmp_path)
        # Confirm the row really did land with the dangerous tag, so this
        # test is exercising the guard and not a no-op.
        rows = store.query("SELECT payer_id FROM plans WHERE contract_id = ?",
                           ("H3388",))
        assert rows[0]["payer_id"] == "lifetime-healthcare-inc"

        excellus = registry.get("excellus")
        geo_info = {"county_fips": None, "state_code": "NY"}
        found = scraper._query_plans(store, excellus, 2026, geo_info,
                                     registry=registry)
        assert not any(r["contract_id"] == "H3388" for r in found), (
            "CDPHP's contract leaked into an Excellus query via the alias "
            "LIKE fallback, even though it carries an unrecognised payer_id")

    def test_the_rescue_net_still_finds_genuinely_unattributed_plans(
            self, store, fetcher, settings, geo, registry, tmp_path):
        """The guard must not become so strict that legitimate alias-based
        rescue (a plan ingested before its payer_id could be resolved) stops
        working -- only cross-payer leaks are meant to be blocked."""
        self._ingest_both(store, fetcher, settings, geo, registry, tmp_path)
        cdphp = registry.get("cdphp")
        geo_info = {"county_fips": None, "state_code": "NY"}
        found = scraper._query_plans(store, cdphp, 2026, geo_info,
                                     registry=registry)
        assert any(r["contract_id"] == "H3388" for r in found), (
            "the alias rescue net no longer finds CDPHP's own mis-tagged row"
        )

    def test_without_a_registry_argument_the_guard_is_skipped_gracefully(
            self, store, fetcher, settings, geo, registry, tmp_path):
        """Callers that do not pass `registry` (old call sites, ad-hoc
        scripts) must not crash -- they just don't get the cross-payer
        guard, same as before this fix existed."""
        self._ingest_both(store, fetcher, settings, geo, registry, tmp_path)
        excellus = registry.get("excellus")
        geo_info = {"county_fips": None, "state_code": "NY"}
        # Must not raise.
        scraper._query_plans(store, excellus, 2026, geo_info, registry=None)
