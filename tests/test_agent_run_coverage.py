"""`discover_with_browser` told which plans CMS lists: find each one's document.

Own module: it starts its own BrowserSession (see test_agent_run_drill.py).
The site lists 7 of the 8 plans; the 8th (H7777-005) is found by learning the
site's plan-detail URL pattern, and kept only because its page names it.
"""
from __future__ import annotations

import pytest

from formularyone.agent.recipe import RecipeStore
from formularyone.agent.run import agent_context, discover_with_browser
from formularyone.config import get_settings
from formularyone.discovery.registry import PayerRecipe
from tests.fixtures.tricky_payer_site import ALL_PLANS, serve


@pytest.fixture(scope="module")
def site():
    base, server = serve()
    try:
        yield base
    finally:
        server.shutdown()


def test_agent_context_carries_the_zips_place():
    ctx = agent_context(2026, "11201", {"state_code": "NY", "county_name": "Kings County",
                                        "county_fips": "36047", "city": "Brooklyn"})
    assert ctx == {"year": "2026", "zip": "11201", "state": "NY",
                   "state_name": "New York", "county": "Kings",
                   "county_name": "Kings County", "county_fips": "36047",
                   "city": "Brooklyn"}


def test_every_expected_plan_gets_its_own_document(site, tmp_path, monkeypatch):
    monkeypatch.setenv("FORMULARYONE_DATA", str(tmp_path))
    settings = get_settings(refresh=True)
    payer = PayerRecipe(payer_id="harbor", name="Harbor", domains=[],
                        seeds=[f"{site}/find-plans"])
    out = discover_with_browser(
        payer, 2026, zip5="11201", settings=settings, llm=False,
        recipes=RecipeStore(tmp_path / "recipes"),
        geo={"state_code": "NY", "county_name": "Kings County"},
        expected_plans=[p["id"] for p in ALL_PLANS],
        expected_names={p["id"]: p["name"] for p in ALL_PLANS})
    if out.errors and any("browser" in e.lower() for e in out.errors):
        pytest.skip(f"browser unavailable: {out.errors}")
    assert set(out.covered) == {p["id"] for p in ALL_PLANS}
    inferred = [p for p in out.plans if p.inferred]
    assert [p.contract_plan for p in inferred] == ["H7777-005"]
    assert out.inferred_urls == 1
    # plans sharing a formulary share the document, not lose it
    shared = {d.url.split("?")[0].rsplit("/", 1)[-1]: sorted([f"{d.contract_id}-{d.plan_id}",
                                                              *d.also_for])
              for d in out.docs}
    assert shared["F1"] == ["H1111-001", "H1111-002"]
    assert all(d.downloaded for d in out.docs)
