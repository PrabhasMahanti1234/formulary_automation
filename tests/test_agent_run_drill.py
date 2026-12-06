"""`discover_with_browser` end to end: roster -> drill -> plan-level documents.

Lives in its own module because it opens its own BrowserSession: Playwright's
sync API refuses to start a second time inside a thread that already has one
running, so this cannot share a module with the session-fixture tests.

The fake site publishes BOTH shapes a payer can have -- one drug list per plan
on the plan's own page, and one shared table for everybody -- so the same
fixture proves the drill-down and the fallback.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from formularyone.agent.goals import MIN_FORMULARY_SCORE
from formularyone.agent.recipe import RecipeStore
from formularyone.agent.run import discover_with_browser, split_contract_plan
from formularyone.config import get_settings
from formularyone.discovery.registry import PayerRecipe
from tests.fixtures.fake_payer_site import PLANS, build_site, serve

CONTRACTS = {plan["id"] for plan in PLANS}
ZIP = "10001"
YEAR = 2026


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp("run_drill_site")
    meta = build_site(root, drugs_per_doc=4, year=YEAR, seed=3)
    base, server = serve(root)
    try:
        yield SimpleNamespace(base=base, root=root, meta=meta)
    finally:
        server.shutdown()


def test_split_contract_plan():
    assert split_contract_plan("H5970-031") == ("H5970", "031")
    assert split_contract_plan("h3533 035") == ("H3533", "035")
    assert split_contract_plan("Gold Plus (HMO)") == (None, None)
    assert split_contract_plan(None) == (None, None)


def test_discovery_returns_plan_level_documents(site, tmp_path, monkeypatch):
    monkeypatch.setenv("FORMULARYONE_DATA", str(tmp_path))
    settings = get_settings(refresh=True)
    payer = PayerRecipe(payer_id="acme", name="Acme", domains=[],
                        seeds=[f"{site.base}/plans", f"{site.base}/drug-guides"])

    out = discover_with_browser(payer, YEAR, zip5=ZIP, settings=settings,
                                llm=False,
                                recipes=RecipeStore(tmp_path / "recipes"))

    if out.errors and any("browser" in e.lower() for e in out.errors):
        pytest.skip(f"browser unavailable: {out.errors}")
    assert not out.errors, out.errors
    assert {p.contract_plan for p in out.plans} == CONTRACTS

    by_plan = {(d.contract_id, d.plan_id): d for d in out.docs}
    assert set(by_plan) == {("H5970", "031"), ("H3533", "035"), ("H5970", "016")}
    for (contract, pbp), doc in by_plan.items():
        assert doc.url.endswith(f"/assets/{contract}-{pbp}-{YEAR}-comprehensive.pdf")
        assert doc.plan_name and doc.plan_name.startswith("Acme")
        assert doc.downloaded and doc.local_path      # fetched through the browser
        assert doc.score >= MIN_FORMULARY_SCORE
    # the claim form sitting beside each formulary is never downloaded
    assert not [d for d in out.docs if "claim-form" in d.url]


def test_site_wide_sweep_is_still_the_fallback(site, tmp_path, monkeypatch):
    """With drilling off, the shared drug-guide table answers as before.

    Its rows carry no plan identity, which is exactly why drilling exists.
    """
    monkeypatch.setenv("FORMULARYONE_DATA", str(tmp_path))
    settings = get_settings(refresh=True)
    payer = PayerRecipe(payer_id="acme-flat", name="Acme", domains=[],
                        seeds=[f"{site.base}/plans", f"{site.base}/drug-guides"])

    out = discover_with_browser(payer, YEAR, zip5=ZIP, settings=settings,
                                llm=False, drill=False,
                                recipes=RecipeStore(tmp_path / "recipes"))

    if out.errors and any("browser" in e.lower() for e in out.errors):
        pytest.skip(f"browser unavailable: {out.errors}")
    assert out.docs
    assert all(d.contract_id is None and d.plan_id is None for d in out.docs)
    assert all("comprehensive" in d.url for d in out.docs)
    # the prior-auth / step-therapy companions never clear the drug-list bar
    assert all(d.score >= MIN_FORMULARY_SCORE for d in out.docs)


# -- not wasting ten minutes failing -----------------------------------------

def test_dead_start_urls_are_skipped_before_a_navigation_budget_is_spent(
        site, tmp_path, monkeypatch):
    """A start URL that resolves but leads nowhere must not cost a full run.

    Guessed paths are mostly 404s, and `_reachable_starts` already drops those.
    The expensive case is the one that answers 200 with nothing on it: a soft
    404, a maintenance notice, a marketing landing. Each of those used to
    absorb an entire navigation loop before the real page was ever opened.
    """
    monkeypatch.setenv("FORMULARYONE_DATA", str(tmp_path))
    settings = get_settings(refresh=True)

    # Named so the seed ranking puts it FIRST, ahead of the page that works.
    dead = site.root / "pharmacy-drug-guide-prescription.html"
    dead.write_text("<!doctype html><html><head><title>Pharmacy</title></head>"
                    "<body><p>This page is temporarily unavailable.</p></body>"
                    "</html>", encoding="utf-8")

    reports = []
    payer = PayerRecipe(payer_id="acme-dead", name="Acme", domains=[],
                        seeds=[f"{site.base}/{dead.name}",
                               f"{site.base}/drug-guides"])
    out = discover_with_browser(payer, YEAR, zip5=None, settings=settings,
                                llm=False, want_plans=False, drill=False,
                                recipes=RecipeStore(tmp_path / "recipes"),
                                progress=lambda m, i=1: reports.append(m))

    if out.errors and any("browser" in e.lower() for e in out.errors):
        pytest.skip(f"browser unavailable: {out.errors}")
    skipped = [r for r in reports if r.startswith("skipping") and dead.name in r]
    assert skipped, reports
    assert "no form, no documents" in skipped[0]
    # and the real page was still reached
    assert out.docs and all(d.score >= MIN_FORMULARY_SCORE for d in out.docs)


def test_the_run_stops_once_the_total_step_budget_is_spent(site, tmp_path,
                                                           monkeypatch):
    monkeypatch.setenv("FORMULARYONE_DATA", str(tmp_path))
    settings = get_settings(refresh=True)
    reports = []
    payer = PayerRecipe(payer_id="acme-budget", name="Acme", domains=[],
                        seeds=[f"{site.base}/drug-guides"])

    out = discover_with_browser(payer, YEAR, zip5=None, settings=settings,
                                llm=False, want_plans=False, drill=False,
                                max_total_steps=0,
                                recipes=RecipeStore(tmp_path / "recipes"),
                                progress=lambda m, i=1: reports.append(m))

    if out.errors and any("browser" in e.lower() for e in out.errors):
        pytest.skip(f"browser unavailable: {out.errors}")
    assert out.docs == []
    assert any("step budget spent" in r for r in reports), reports


def test_the_cascade_shape_works_end_to_end_through_discover_with_browser(
        tmp_path, monkeypatch):
    """The Aetna shape, through the full pipeline rather than the Navigator.

    Four dependent dropdowns, no LLM, no recipe: the run has to complete the
    form, submit it, keep the comprehensive formulary, drop the claim form and
    download the PDF through the browser context.
    """
    from tests.fixtures.payer_patterns import build_cascade_site, serve

    monkeypatch.setenv("FORMULARYONE_DATA", str(tmp_path))
    settings = get_settings(refresh=True)
    root = tmp_path / "cascade"
    root.mkdir()
    truth = build_cascade_site(root)["truth"]
    base, server = serve(root)
    try:
        payer = PayerRecipe(payer_id="acme-cascade", name="Acme Cascade",
                            domains=[], seeds=[f"{base}/index.html"])
        out = discover_with_browser(payer, YEAR, zip5=None, settings=settings,
                                    llm=False, want_plans=False, drill=False,
                                    recipes=RecipeStore(tmp_path / "recipes"))
    finally:
        server.shutdown()

    if out.errors and any("browser" in e.lower() for e in out.errors):
        pytest.skip(f"browser unavailable: {out.errors}")
    assert not out.errors, out.errors
    assert out.docs, out.transcripts
    assert any(d.url.endswith(truth["default_doc"]) for d in out.docs)
    assert all(d.downloaded for d in out.docs)
    for decoy in truth["decoys"]:
        assert not any(d.url.endswith(decoy) for d in out.docs)
