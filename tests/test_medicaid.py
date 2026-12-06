"""Offline tests for formularyone.sources.medicaid.

MedicaidSource turns config/medicaid_states.yaml into Plans and Documents.
These tests read the real registry file (never invent state entries) and
drive `static` / `dated` / `page` source resolution against it, registering
only the HTTP fixtures each source type actually needs -- which, reading the
code, turns out to differ a lot between the three types (see the discrepancy
notes on each test below).
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import pymupdf
import pytest

from formularyone.config import Settings
from formularyone.db import Store
from formularyone.http import Fetcher
from formularyone.models import slugify
from formularyone.sources.medicaid import (
    MedicaidSource, candidate_dates, interpret_pdl_status, render_dated_url,
    score_link,
)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def settings(tmp_path):
    s = Settings(
        dsn="sqlite:///:memory:",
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
    return MedicaidSource(store, fetcher, settings=settings)


def _make_pdf(path, lines) -> None:
    doc = pymupdf.open()
    page = doc.new_page(width=612, height=792)
    y = 60.0
    for line in lines:
        page.insert_text((40, y), line, fontsize=10, fontname="helv")
        y += 16.0
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    doc.close()


# ===========================================================================
# registry: states()
# ===========================================================================
def test_states_parses_real_medicaid_states_yaml(source):
    entries = {e["state"]: e for e in source.states()}

    assert "NY" in entries and "CA" in entries and "OH" in entries

    ny = entries["NY"]
    assert ny["program_code"] == "NYRX"
    assert ny["pdl_scope"] == "statewide"
    assert ny["payer_name"] == "New York State Department of Health"
    types = [s["type"] for s in ny["sources"]]
    assert types == ["page", "dated", "static", "static", "static"]
    dated = next(s for s in ny["sources"] if s["type"] == "dated")
    assert dated["cadence"] == "daily"
    assert dated["lookback"] == 14  # explicit override, not the default of 8
    page = next(s for s in ny["sources"] if s["type"] == "page")
    assert page["max_links"] == 8  # explicit override

    oh = entries["OH"]
    assert oh["pdl_scope"] == "statewide"
    assert len(oh["sources"]) == 1
    assert oh["sources"][0]["type"] == "dated"
    assert oh["sources"][0]["cadence"] == "quarterly"

    md = entries["MD"]
    assert md["pdl_scope"] == "mco"
    assert md["mco_id"] == "UHC_MD"

    # defaults folded in for a source that doesn't override them
    md_src = md["sources"][0]
    assert md_src["role"] == "pdl"
    assert md_src["min_score"] == 0.35


def test_states_filters_to_requested_states(source):
    entries = source._select(["ny", "oh"])
    assert sorted(e["state"] for e in entries) == ["NY", "OH"]


# ===========================================================================
# build_plans()
# ===========================================================================
def test_build_plans_ny_has_medicaid_lob_and_plausible_key(source, store):
    result = source.build_plans(2026, states=["NY"])

    assert result["plans"] == 1
    assert result["states"] == ["NY"]
    assert result["by_scope"] == {"statewide": 1}
    assert len(result["plan_uids"]) == 1

    rows = store.query("SELECT * FROM plans WHERE plan_uid = ?", (result["plan_uids"][0],))
    assert len(rows) == 1
    row = rows[0]
    assert row["lob"] == "medicaid"
    assert row["plan_year"] == 2026
    assert row["state_code"] == "NY"
    assert row["medicaid_program"] == "NYRX"
    assert row["payer_id"] == "ny-medicaid"
    assert row["payer_name"] == "New York State Department of Health"


def test_build_plans_md_mco_scope_uses_mco_slug_as_payer(source, store):
    result = source.build_plans(2026, states=["MD"])
    assert result["by_scope"] == {"mco": 1}

    row = store.one("SELECT * FROM plans WHERE plan_uid = ?", (result["plan_uids"][0],))
    assert row["payer_id"] == slugify("UHC_MD")
    assert row["medicaid_program"] == "HEALTHCHOICE"
    assert row["plan_type"] == "MCO"


def test_build_plans_without_state_filter_covers_full_registry(source):
    all_states = {e["state"] for e in source.states()}
    result = source.build_plans(2026)
    assert set(result["states"]) == all_states
    assert result["plans"] == len(all_states)


# ===========================================================================
# resolve_documents(): static sources
#
# Discrepancy from the high-level spec: `static` sources are NOT fetched or
# verified at all -- `_resolve_static` just registers a FormularyDocument
# row for the literal URL from the YAML and links every plan in that state
# to it at a fixed STATIC_CONFIDENCE (0.90). No Fetcher.get() call happens,
# so no fixture is needed for a static source to "resolve" successfully.
# ===========================================================================
def test_resolve_documents_static_source_needs_no_fetch(source, store):
    stats = source.resolve_documents(2026, states=["MD"])

    assert stats["by_type"]["static"] == 1
    assert stats["documents"] == 1
    assert stats["links"] == 1  # one MD MCO plan
    assert not stats["misses"]

    resolved = stats["resolved"]["MD"][0]
    assert resolved["type"] == "static"
    assert resolved["confidence"] == pytest.approx(0.90)
    assert resolved["url"] == (
        "https://www.uhcprovider.com/content/dam/provider/docs/public/"
        "commplan/md/pharmacy/MD-Preferred-Drug-List.pdf")

    link_rows = store.query(
        "SELECT * FROM plan_documents pd JOIN documents d ON d.doc_id = pd.doc_id")
    assert len(link_rows) == 1
    assert link_rows[0]["method"] == "structured_source"
    assert link_rows[0]["confidence"] == pytest.approx(0.90)
    import json as _json
    ver = _json.loads(link_rows[0]["verification"])
    assert ver["verified"] is True  # STATIC_CONFIDENCE (0.90) clears the 0.7 bar in _link_all


# ===========================================================================
# resolve_documents(): dated sources
# ===========================================================================
def test_resolve_documents_dated_source_probes_newest_first_and_picks_hit(
        source, store, fetcher, tmp_path):
    source.as_of = date(2026, 5, 15)
    # Candidates (quarterly, lookback=6, newest first) are:
    #   2026-04-01, 2026-01-01, 2025-10-01, 2025-07-01, 2025-04-01, 2025-01-01
    # Only the 3rd (2025-10-01) is servable, so the code must try (and miss)
    # the two newer ones before it picks this one.
    hit_date = date(2025, 10, 1)
    url = render_dated_url(
        "https://dam.assets.ohio.gov/image/upload/medicaid.ohio.gov/PHM/"
        "unified-pdl/{YYYYMMDD}_UPDL_FINAL.pdf", hit_date)
    pdf_path = tmp_path / "ohio_updl.pdf"
    _make_pdf(pdf_path, ["Ohio Medicaid Unified Preferred Drug List",
                         f"Effective {hit_date.isoformat()}"])
    fetcher.register_fixture(url, str(pdf_path))

    stats = source.resolve_documents(2026, states=["OH"])

    assert stats["by_type"]["dated"] == 1
    assert not stats["misses"]
    resolved = stats["resolved"]["OH"][0]
    assert resolved["type"] == "dated"
    assert resolved["url"] == url
    assert resolved["effective_date"] == hit_date.isoformat()
    assert resolved["attempts"] == 3
    assert resolved["confidence"] == pytest.approx(0.88)

    doc_row = store.one("SELECT * FROM documents WHERE url = ?", (url,))
    assert doc_row is not None
    assert doc_row["effective_date"] == hit_date.isoformat()


def test_resolve_documents_dated_source_misses_when_nothing_in_lookback(source):
    source.as_of = date(2026, 5, 15)
    # No fixtures registered at all -- every probe is offline_no_fixture.
    stats = source.resolve_documents(2026, states=["OH"])

    assert stats["by_type"]["dated"] == 0
    assert stats["documents"] == 0
    assert len(stats["misses"]) == 1
    miss = stats["misses"][0]
    assert miss["state"] == "OH"
    assert miss["type"] == "dated"
    assert miss["attempts"] == 6  # the full quarterly lookback window
    assert miss["reason"] == "no candidate date resolved within lookback"


def test_render_dated_url_and_candidate_dates_token_substitution():
    tpl = "https://x.example/{YYYY}-{MM}-{DD}_{YYYYMMDD}_{MMDDYYYY}_{YY}{MMDD}.csv"
    url = render_dated_url(tpl, date(2026, 3, 4))
    assert url == "https://x.example/2026-03-04_20260304_03042026_260304.csv"

    monthly = candidate_dates(date(2026, 3, 15), "monthly", 3)
    assert monthly == [date(2026, 3, 1), date(2026, 2, 1), date(2026, 1, 1)]

    quarterly = candidate_dates(date(2026, 5, 15), "quarterly", 2)
    assert quarterly == [date(2026, 4, 1), date(2026, 1, 1)]

    annual = candidate_dates(date(2026, 5, 15), "annual", 2)
    assert annual == [date(2026, 1, 1), date(2025, 1, 1)]


# ===========================================================================
# resolve_documents(): page sources
#
# Discrepancy from the high-level spec: `page` sources are fetched and their
# outgoing links scored, but the winning link(s) are registered as documents
# straight from the score -- there is no follow-up fetch/verify of the PDF
# itself (unlike discovery/resolver.py's site_crawl tier, which does verify
# every candidate it downloads).
# ===========================================================================
def test_resolve_documents_page_source_scores_links_and_skips_negatives(
        source, store, fetcher, tmp_path):
    index_url = "https://pharmacy.example.test/pdl/"
    index_path = tmp_path / "index.html"
    index_path.write_text(f"""<html><body>
<a href="{index_url}ny_pdl_2026.pdf">NY Medicaid Preferred Drug List 2026</a>
<a href="{index_url}statewide_pdl.pdf">Statewide PDL</a>
<a href="{index_url}pa_form.pdf">Prior Authorization Form</a>
<a href="{index_url}archived_formulary_2020.pdf">Archived Formulary 2020</a>
</body></html>""", encoding="utf-8")
    fetcher.register_fixture(index_url, str(index_path))

    # Isolate a single synthetic `page` state so NY's other four sources
    # (which need their own fixtures) don't interfere with this assertion.
    source._registry = {
        "defaults": {"lookback": 8, "page_max_links": 6, "min_link_score": 0.35,
                     "format": ["pdf"]},
        "states": [{
            "state": "ZZ", "program": "Test Pharmacy Program",
            "program_code": "TESTPDL", "pdl_scope": "statewide",
            "payer_name": "Test State Medicaid",
            "sources": [{"type": "page", "name": "test_index", "url": index_url,
                        "role": "pdl", "max_links": 8}],
        }],
    }
    # ZZ isn't a real USPS code recognized by state_code_from_any, so patch
    # state resolution for this synthetic fixture only.
    import formularyone.sources.medicaid as medicaid_module
    orig = medicaid_module.state_code_from_any
    medicaid_module.state_code_from_any = lambda v: "ZZ" if v == "ZZ" else orig(v)
    try:
        stats = source.resolve_documents(2026, states=["ZZ"])
    finally:
        medicaid_module.state_code_from_any = orig

    assert stats["by_type"]["page"] == 2
    urls = {r["url"] for r in stats["resolved"]["ZZ"]}
    assert urls == {f"{index_url}ny_pdl_2026.pdf", f"{index_url}statewide_pdl.pdf"}
    for resolved in stats["resolved"]["ZZ"]:
        assert resolved["confidence"] == pytest.approx(0.80)  # PAGE_CONFIDENCE_CEIL
        assert resolved["score"] == pytest.approx(1.0)

    link_rows = store.query(
        "SELECT * FROM plan_documents WHERE method = 'site_crawl'")
    assert len(link_rows) == 2  # one plan in ZZ, linked to both winning docs


def test_score_link_rejects_prior_auth_form_and_favors_pdl_phrases():
    assert score_link("https://x.example/pa_form.pdf", "Prior Authorization Form") == 0.0
    good = score_link("https://x.example/pdl.pdf", "Preferred Drug List", plan_year=2026)
    bad = score_link("https://x.example/pdl.pdf", "Archived Preferred Drug List 2019",
                     plan_year=2026)
    assert good > bad
    assert good == pytest.approx(1.0)  # 1.00 base + 0.20 pdf bonus, clipped


# ===========================================================================
# PDL semantics: preferred != covered
# ===========================================================================
def test_interpret_pdl_status_non_preferred_is_still_covered():
    status = interpret_pdl_status("Non-Preferred")
    assert status["preferred"] is False
    assert status["covered"] is True
    assert status["prior_auth"] is True


def test_interpret_pdl_status_excluded_is_not_covered():
    status = interpret_pdl_status("Not Covered")
    assert status == {"preferred": False, "covered": False, "prior_auth": None}


def test_interpret_pdl_status_preferred_is_covered_no_pa():
    status = interpret_pdl_status("Preferred")
    assert status == {"preferred": True, "covered": True, "prior_auth": False}


def test_interpret_pdl_status_unknown_label_is_all_none():
    assert interpret_pdl_status(None) == {"preferred": None, "covered": None, "prior_auth": None}
    assert interpret_pdl_status("") == {"preferred": None, "covered": None, "prior_auth": None}
