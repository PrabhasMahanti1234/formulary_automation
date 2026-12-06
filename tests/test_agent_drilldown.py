"""Plan -> that plan's own formulary: the drill-down sweep, offline.

`plan_roster` finds "there are three plans here". That is not an answer to
"what does H5970-031 cover" -- for that you have to open each plan and take
the drug list *it* links. These tests run the real headless browser against
`tests/fixtures/fake_payer_site.py`, whose plan pages each publish their own
comprehensive formulary next to a prescription-drug claim form: a PDF that
says "prescription drug" and is not a drug list. No LLM anywhere.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from formularyone.agent.browser_session import BrowserSession, BrowserUnavailable
from formularyone.agent.goals import (
    MIN_FORMULARY_SCORE, DiscoveredPlan, classify_document, evaluate,
)
from formularyone.agent.navigator import Navigator
from formularyone.agent.page_state import Element, PageSnapshot
from formularyone.agent.recipe import RecipeStore
from tests.fixtures.fake_payer_site import PLANS, build_site, serve

CONTRACTS = {plan["id"] for plan in PLANS}          # H5970-031, H3533-035, H5970-016
ZIP = "10001"
YEAR = "2026"
CONTEXT = {"zip": ZIP, "year": YEAR}


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp("drilldown_site")
    meta = build_site(root, drugs_per_doc=4, year=int(YEAR), seed=3)
    base, server = serve(root)
    try:
        yield SimpleNamespace(base=base, root=root, meta=meta)
    finally:
        server.shutdown()


@pytest.fixture(scope="module")
def session():
    """One headless Chromium for the module -- starting one per test is slow."""
    try:
        browser = BrowserSession(headless=True, timeout_ms=8000).start()
    except BrowserUnavailable as exc:  # pragma: no cover - env without chromium
        pytest.skip(f"browser unavailable: {exc}")
    try:
        yield browser
    finally:
        browser.close()


@pytest.fixture(scope="module")
def drilled(site, session, tmp_path_factory):
    """Roster, then drill -- once for the module; the assertions are cheap."""
    store = RecipeStore(tmp_path_factory.mktemp("recipes"))
    nav = Navigator(session, llm=False, recipes=store, max_steps=12)
    roster = nav.run("plan_roster", f"{site.base}/plans", CONTEXT)
    assert roster.success, roster.transcript

    # One plan whose detail page does not exist. A dead link is the normal
    # state of a payer roster, not an exceptional one.
    broken = DiscoveredPlan(contract_plan="H9999-999", name="Retired plan",
                            detail_url=f"{site.base}/plan/H9999-999")
    found = nav.drill_plans(list(roster.status.plans) + [broken], CONTEXT)
    return SimpleNamespace(nav=nav, roster=roster, found=found)


# -- the headline ------------------------------------------------------------

def test_drill_returns_each_plans_own_formulary(site, drilled):
    found = drilled.found
    assert set(found) == CONTRACTS, sorted(found)

    for plan_id, docs in found.items():
        assert docs, plan_id
        best = docs[0]
        # THIS plan's drug list, not the one next door and not the shared table
        assert best.url.endswith(f"/assets/{plan_id}-{YEAR}-comprehensive.pdf"), best.url
        assert best.kind == "comprehensive"
        assert best.score >= MIN_FORMULARY_SCORE
        # the plan's identity travels with the document
        assert best.contract_plan == plan_id
        assert best.plan_name and "Acme" in best.plan_name


def test_the_claim_form_decoy_is_never_chosen(site, drilled):
    """Every plan page offers a "prescription drug claim form" PDF too."""
    urls = [doc.url for docs in drilled.found.values() for doc in docs]
    assert urls
    assert not [u for u in urls if "claim-form" in u], urls
    # and it was seen and rejected on merit, not simply missed
    kind, score = classify_document(
        f"{site.base}/assets/H5970-031-claim-form.pdf",
        "Prescription drug claim form")
    assert score < MIN_FORMULARY_SCORE and kind != "comprehensive"


def test_one_dead_plan_link_does_not_abort_the_sweep(drilled):
    """The broken plan is last-but-one in the list; the rest still came back."""
    assert "H9999-999" not in drilled.found
    assert set(drilled.found) == CONTRACTS
    assert any("H9999-999" in line for line in drilled.nav.drill_transcript)


def test_sweep_restores_the_navigators_own_step_budget(drilled):
    assert drilled.nav.max_steps == 12


def test_drill_records_progress_in_the_transcript(drilled):
    transcript = drilled.nav.drill_transcript
    assert transcript
    assert any("drilling" in line for line in transcript)
    for plan_id in CONTRACTS:
        assert any(line.startswith(plan_id) for line in transcript), plan_id


def test_max_plans_caps_the_sweep(session, drilled, tmp_path):
    # a private navigator so this sweep cannot disturb the module-scoped one
    nav = Navigator(session, llm=False, recipes=RecipeStore(tmp_path), max_steps=8)
    found = nav.drill_plans(list(drilled.roster.status.plans), CONTEXT, max_plans=1)
    assert len(found) == 1


def test_plans_without_a_detail_url_are_skipped(session, tmp_path):
    nav = Navigator(session, llm=False, recipes=RecipeStore(tmp_path), max_steps=8)
    assert nav.drill_plans([DiscoveredPlan(contract_plan="H1111-001")], CONTEXT) == {}


# -- the goal itself, without a browser --------------------------------------

def _link(name: str, href: str, ref: int = 0) -> Element:
    return Element(ref=ref, role="link", name=name, tag="a", href=href)


def test_plan_documents_goal_needs_a_credible_drug_list():
    page = PageSnapshot(
        url="https://payer.test/plan/H5970-031", title="Plan details",
        elements=[_link("Prescription drug claim form",
                        "https://payer.test/docs/claim-form.pdf", 0),
                  _link("Enrollment form",
                        "https://payer.test/docs/enrollment.pdf", 1)],
        text="H5970-031 plan documents")
    status = evaluate("plan_documents", page)
    assert status.satisfied is False
    assert status.docs and all(d.score < MIN_FORMULARY_SCORE for d in status.docs)
    assert "none look like a drug list" in status.note

    page.elements.append(_link("2026 Comprehensive Formulary (drug list)",
                               "https://payer.test/docs/form-2026.pdf", 2))
    status = evaluate("plan_documents", page)
    assert status.satisfied is True
    assert status.docs[0].kind == "comprehensive"


def test_drug_guide_goal_is_not_satisfied_by_two_weak_documents():
    """The Aetna pharmacy-page case: two PDFs are not evidence of a drug list.

    `drug_guide_docs` accepts "two credible documents" as a stand-in for a
    table of drug lists. Both of these are prescription-drug-ish PDFs that
    score far below the bar, so the pair must still not end the search.
    """
    page = PageSnapshot(
        url="https://www.aetna.com/pharmacy", title="Pharmacy",
        elements=[_link("Prescription drug claim form",
                        "https://www.aetna.com/docs/rx-claim-form.pdf", 0),
                  _link("Prior authorization metrics report",
                        "https://www.aetna.com/docs/pa-metrics-2026.pdf", 1)],
        text="Pharmacy forms and resources")
    status = evaluate("drug_guide_docs", page)
    assert status.satisfied is False
    assert len(status.docs) == 2
    assert max(d.score for d in status.docs) < MIN_FORMULARY_SCORE
    assert "none look like a drug list" in status.note

    one_real = PageSnapshot(
        url="https://www.aetna.com/pharmacy", title="Pharmacy",
        elements=[_link("2026 Comprehensive Formulary",
                        "https://www.aetna.com/medicare/documents/individual/2026/"
                        "formularies/FORM_2026_26010B29zHMO_EN.pdf", 0)],
        text="Pharmacy forms and resources")
    status = evaluate("drug_guide_docs", one_real)
    assert status.satisfied is True
    assert status.docs[0].kind == "comprehensive"

