"""Payer + ZIP -> EVERY plan that payer sells in that ZIP.

The user-facing contract of the tool. These tests pin the three bugs that
turned a many-plan ZIP into one plan (or into the wrong plans):

1. the ZIP -> county step had a 4-row crosswalk, so almost every ZIP fell back
   to state level (or, offline, to nothing at all);
2. the CMS Landscape ingest collapsed every county of a plan onto ONE
   ``plan_geo`` row (county_fips '' for all of them), so a county query found
   only the plans whose *last-listed* county happened to be this one;
3. a county-level query dropped stand-alone PDPs, whose Landscape rows say
   "All Counties" rather than naming the county.

Fully offline: the Landscape is a small CSV written here, and the ZIP
crosswalk is the one bundled with the package.
"""
from __future__ import annotations

import csv
import io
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
from formularyone.roster import (  # noqa: E402
    forget_landscape_geography, locate_zip, roster_geo_health,
)
from formularyone.sources import cms_landscape  # noqa: E402
from formularyone.sources.cms_landscape import CmsLandscapeSource  # noqa: E402

import formulary_scraper as scraper  # noqa: E402

HEADER = ["Contract ID", "Plan ID", "Segment ID", "Contract Year",
          "Parent Organization Name", "Organization Marketing Name", "Plan Name",
          "Plan Type", "SNP Plan Type", "Overall Star Rating", "Premium",
          "Deductible", "State", "County"]


def _row(contract, pbp, name, ptype, state, county):
    return [contract, pbp, "000", "2026", "Humana Inc.", "Humana", name, ptype, "",
            "4", "0", "0", state, county]


#: Brooklyn (Kings County, 36047) and its neighbours, the way CMS orders the
#: file: by state, then county -- so each plan's counties are far apart.
ROWS = [
    _row("H1036", "101", "Humana Gold Plus (HMO)", "HMO", "New York", "Bronx"),
    _row("H1036", "102", "Humana Choice (PPO)", "PPO", "New York", "Bronx"),
    _row("H1036", "101", "Humana Gold Plus (HMO)", "HMO", "New York", "Kings"),
    _row("H1036", "102", "Humana Choice (PPO)", "PPO", "New York", "Kings"),
    _row("H1036", "103", "Humana Dual (HMO D-SNP)", "HMO D-SNP", "New York", "Kings"),
    _row("H1036", "101", "Humana Gold Plus (HMO)", "HMO", "New York", "New York"),
    _row("H1036", "104", "Humana Manhattan Only (HMO)", "HMO", "New York", "New York"),
    _row("H1036", "102", "Humana Choice (PPO)", "PPO", "New York", "Queens"),
    _row("H1036", "101", "Humana Gold Plus (HMO)", "HMO", "New York", "Westchester"),
    # stand-alone drug plans: listed per state, not per county
    _row("S5884", "116", "Humana Basic Rx Plan (PDP)", "PDP", "New York", "All Counties"),
    _row("S5884", "180", "Humana Premier Rx Plan (PDP)", "PDP", "New York", "All Counties"),
    # another state entirely
    _row("H0028", "001", "Humana Florida Plan (HMO)", "HMO", "Florida", "Miami-Dade"),
]
BROOKLYN = {"H1036-101", "H1036-102", "H1036-103", "S5884-116", "S5884-180"}


@pytest.fixture
def settings(tmp_path):
    s = Settings(dsn=f"sqlite:///{tmp_path}/f1.db", data_dir=tmp_path,
                 cache_dir=tmp_path / "cache", docs_dir=tmp_path / "documents",
                 export_dir=tmp_path / "exports", fixtures_dir=tmp_path / "fixtures",
                 offline=True)
    s.ensure_dirs()
    return s


@pytest.fixture
def store(settings):
    return Store(settings.dsn)


def _landscape(tmp_path: Path) -> Path:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(HEADER)
    w.writerows(ROWS)
    path = tmp_path / "CY2026_Landscape_202608.csv"
    path.write_text(buf.getvalue(), encoding="utf-8")
    return path


def _ingest(store, settings, tmp_path, monkeypatch, batch: int = 3):
    # A tiny batch forces the mid-file flushes that used to overwrite a
    # plan's earlier counties with its later ones.
    monkeypatch.setattr(cms_landscape, "BATCH_SIZE", batch)
    geo = GeoIndex(geo_dir=tmp_path / "no-local-geo")          # bundled only
    src = CmsLandscapeSource(store, Fetcher(settings), settings=settings,
                             geo=geo, registry=get_registry())
    return src.ingest(str(_landscape(tmp_path)))


def _tokens(rows):
    return {f"{r['contract_id']}-{r['plan_id']}" for r in rows}


# -- ZIP -> county ------------------------------------------------------------

def test_zip_resolves_offline_to_its_county():
    area = locate_zip("11201")
    assert area.source == "crosswalk"
    assert area.state_code == "NY"
    assert area.county_fips == "36047"          # Kings County (Brooklyn)
    assert "Kings" in area.county_name


def test_zip_to_geo_needs_no_network(settings):
    fetcher = Fetcher(settings)                 # offline: any request would raise
    info = scraper.zip_to_geo(fetcher, "33101")
    assert info["state_code"] == "FL" and info["county_fips"] == "12086"


# -- ingest keeps every county --------------------------------------------------

def test_every_county_of_a_plan_survives_ingest(store, settings, tmp_path, monkeypatch):
    stats = _ingest(store, settings, tmp_path, monkeypatch)
    assert stats["geo_unmapped"] == 0
    rows = store.query(
        "SELECT g.county_fips FROM plan_geo g JOIN plans p USING(plan_uid) "
        "WHERE p.contract_id='H1036' AND p.plan_id='101'")
    # Bronx, Kings, New York, Westchester -- not just the last one listed.
    assert sorted(r["county_fips"] for r in rows) == ["36005", "36047", "36061", "36119"]


# -- the query -------------------------------------------------------------------

def test_brooklyn_gets_every_plan_sold_there_and_nothing_else(
        store, settings, tmp_path, monkeypatch):
    _ingest(store, settings, tmp_path, monkeypatch)
    registry = get_registry()
    humana = registry.find("Humana")
    geo = scraper.zip_to_geo(Fetcher(settings), "11201")
    rows = scraper._query_plans(store, humana, 2026, geo, registry=registry)
    assert _tokens(rows) == BROOKLYN
    assert rows[0]["_roster_scope"] == "county"
    # Manhattan-only and Florida plans are not sold in Brooklyn.
    assert "H1036-104" not in _tokens(rows) and "H0028-001" not in _tokens(rows)


def test_statewide_pdps_are_not_dropped_at_county_level(
        store, settings, tmp_path, monkeypatch):
    _ingest(store, settings, tmp_path, monkeypatch)
    registry = get_registry()
    geo = scraper.zip_to_geo(Fetcher(settings), "10001")       # Manhattan
    rows = scraper._query_plans(store, registry.find("Humana"), 2026, geo,
                                registry=registry)
    assert {"S5884-116", "S5884-180", "H1036-101", "H1036-104"} <= _tokens(rows)


def test_unknown_county_falls_back_to_state_and_says_so(
        store, settings, tmp_path, monkeypatch):
    _ingest(store, settings, tmp_path, monkeypatch)
    registry = get_registry()
    geo = {"zip": None, "state_code": "NY", "county_fips": None, "county_name": None}
    rows = scraper._query_plans(store, registry.find("Humana"), 2026, geo,
                                registry=registry)
    assert rows and rows[0]["_roster_scope"] == "state"
    assert "STATE level" in scraper._scope_note(rows)


# -- a database built before the fix is detected, not trusted -------------------

def test_collapsed_geography_is_detected_as_degraded(store, monkeypatch):
    from formularyone import roster
    monkeypatch.setattr(roster, "MIN_PLANS_TO_JUDGE", 3)
    monkeypatch.setattr(roster, "MIN_HEALTHY_COUNTIES", 2)
    store.executemany(
        "INSERT INTO plans (plan_uid, lob, plan_year, contract_id, plan_id, segment_id, "
        "payer_id, payer_name, plan_name, source, updated_at) "
        "VALUES (?, 'medicare_advantage', 2026, 'H9', ?, '000', 'x', 'X', 'p', "
        "'cms_landscape', '')", [(f"u{i}", f"{i:03d}") for i in range(4)])
    store.executemany(
        "INSERT INTO plan_geo (plan_uid, state_code, county_fips, county_name) "
        "VALUES (?, 'NY', '', 'Wyoming')", [(f"u{i}",) for i in range(4)])
    health = roster_geo_health(store, 2026)
    assert health["degraded"] is True
    assert forget_landscape_geography(store, 2026) == 4
    assert store.query("SELECT COUNT(*) AS n FROM plan_geo")[0]["n"] == 0


def test_healthy_geography_is_not_flagged(store, settings, tmp_path, monkeypatch):
    _ingest(store, settings, tmp_path, monkeypatch)
    assert roster_geo_health(store, 2026)["degraded"] is False


def test_a_payer_with_no_plan_in_the_county_gets_none_not_the_whole_state(
        store, settings, tmp_path, monkeypatch):
    """Capital Blue Cross in Philadelphia came back as 30 central-PA plans."""
    _ingest(store, settings, tmp_path, monkeypatch)
    registry = get_registry()
    geo = scraper.zip_to_geo(Fetcher(settings), "33101")        # Miami-Dade
    humana = registry.find("Humana")
    geo_ny = {**geo, "state_code": "NY", "county_fips": "36029",   # Erie County, NY
              "county_fips_all": ["36029"], "county_name": "Erie",
              "county_names_all": ["Erie"]}
    rows = scraper._query_plans(store, humana, 2026, geo_ny, registry=registry)
    # only the state-wide PDPs are sold in Erie County; no MA plan is
    assert _tokens(rows) == {"S5884-116", "S5884-180"}


def test_placeholder_plans_from_old_document_only_runs_are_not_listed(
        store, settings, tmp_path, monkeypatch):
    _ingest(store, settings, tmp_path, monkeypatch)
    store.execute(
        "INSERT INTO plans (plan_uid, lob, plan_year, payer_id, payer_name, plan_name, "
        "source, updated_at) VALUES ('synthetic', 'medicare_advantage', 2026, 'humana', "
        "'Humana', 'Humana 2026 formulary', 'manual', '')")
    store.execute("INSERT INTO plan_geo (plan_uid, state_code, county_fips, county_name) "
                  "VALUES ('synthetic', 'NY', '36047', 'Kings')")
    registry = get_registry()
    geo = scraper.zip_to_geo(Fetcher(settings), "11201")
    rows = scraper._query_plans(store, registry.find("Humana"), 2026, geo, registry=registry)
    assert "synthetic" not in {r["plan_uid"] for r in rows}
    assert _tokens(rows) == BROOKLYN
