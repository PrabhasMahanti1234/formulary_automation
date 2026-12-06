"""The navigator against a real browser on the page shapes that used to beat it.

Served locally by `tests/fixtures/tricky_payer_site.py` -- no network, no LLM.
Each test is one failure seen on a real payer site, and asserts the agent now
reasons its way through it (and that its transcript says why).
"""
from __future__ import annotations

import pytest

from formularyone.agent.browser_session import BrowserSession, BrowserUnavailable
from formularyone.agent.navigator import Navigator
from formularyone.agent.recipe import RecipeStore
from formularyone.agent.run import agent_context
from tests.fixtures.tricky_payer_site import ALL_PLANS, LISTED, MA_PLANS, serve

CONTEXT = agent_context(2026, "11201", {"state_code": "NY", "county_name": "Kings County",
                                        "city": "Brooklyn"})


@pytest.fixture(scope="module")
def site():
    base, server = serve()
    try:
        yield base
    finally:
        server.shutdown()


@pytest.fixture(scope="module")
def session():
    try:
        browser = BrowserSession(headless=True, timeout_ms=8000).start()
    except BrowserUnavailable as exc:  # pragma: no cover
        pytest.skip(f"browser unavailable: {exc}")
    try:
        yield browser
    finally:
        browser.close()


def _nav(session, tmp_path, steps=16):
    session.captured.clear()
    return Navigator(session, llm=False, recipes=RecipeStore(tmp_path / "r"),
                     max_steps=steps)


def test_whole_roster_is_collected_across_show_more_and_tabs(site, session, tmp_path):
    nav = _nav(session, tmp_path)
    nav.expected_plans = {p["id"] for p in ALL_PLANS}
    result = nav.run("plan_roster", f"{site}/find-plans", CONTEXT, record=False)
    assert result.success, result.transcript
    assert {p.contract_plan for p in result.status.plans} == {p["id"] for p in LISTED}
    text = "\n".join(result.transcript)
    assert "load_more_results" in text and "switch_tab" in text
    assert "never listed on the site" in result.status.note      # H7777-005
    # the site's pre-filled ZIP guess (60000) was replaced with ours
    assert "value='11201'" in text


def test_consent_overlay_then_plan_finder(site, session, tmp_path):
    result = _nav(session, tmp_path).run("plan_roster", f"{site}/", CONTEXT, record=False)
    assert result.success, result.transcript
    text = "\n".join(result.transcript)
    assert "dismiss_overlay" in text and "'Reject all'" in text
    assert len(result.status.plans) == len(LISTED)


def test_formulary_behind_a_lazy_accordion_and_a_signed_url(site, session, tmp_path):
    result = _nav(session, tmp_path).run("plan_documents", f"{site}/plans/2026/H1111-001",
                                         CONTEXT, record=False)
    assert result.success, result.transcript
    best = result.status.docs[0]
    assert "/api/delivery/F1" in best.url                     # no file extension
    assert not any("pharmacy" in d.url for d in result.status.docs)
    assert any("expand_section" in line for line in result.transcript)


def test_cascade_with_hidden_select_and_every_plan_in_the_picker(site, session, tmp_path):
    result = _nav(session, tmp_path).run("drug_guide_docs", f"{site}/drug-lists",
                                         CONTEXT, record=False)
    assert result.success, result.transcript
    text = "\n".join(result.transcript)
    assert "set 'State' = 'New York'" in text and "set 'County' = 'Kings'" in text
    urls = {d.url.rsplit("/", 1)[-1] for d in result.status.docs}
    assert urls == {f"{f}-2026-comprehensive.pdf" for f in ("F1", "F2", "F3", "F4")}
    named = {d.plan_name for d in result.status.docs}
    named |= {n for d in result.status.docs for n in d.also_plans}
    assert named == {p["name"] for p in LISTED}               # every plan accounted for


def test_plan_finder_inside_an_iframe(site, session, tmp_path):
    result = _nav(session, tmp_path).run("plan_roster", f"{site}/embedded", CONTEXT,
                                         record=False)
    assert result.success, result.transcript
    assert len(result.status.plans) == len(LISTED)


def test_custom_combobox_wizard_answers_with_this_zips_place(site, session, tmp_path):
    result = _nav(session, tmp_path).run("plan_roster", f"{site}/wizard", CONTEXT,
                                         record=False)
    assert result.success, result.transcript
    assert {p.contract_plan for p in result.status.plans} == {p["id"] for p in MA_PLANS[:3]}
    text = "\n".join(result.transcript)
    assert "option 'New York'" in text and "option 'Kings'" in text


def test_every_step_is_explained_before_it_is_taken(site, session, tmp_path):
    result = _nav(session, tmp_path).run("plan_roster", f"{site}/find-plans", CONTEXT,
                                         record=False)
    thinks = [line for line in result.transcript if line.startswith("think[")]
    reflects = [line for line in result.transcript if line.startswith("reflect[")]
    assert thinks and len(reflects) == len(thinks)
    assert all("expecting" in line for line in result.transcript
               if line.strip().startswith("decide"))
