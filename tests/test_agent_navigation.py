"""Offline tests for the LLM-driven navigation brain.

Everything runs against `tests/fixtures/fake_payer_site.py` -- a local,
JavaScript-driven copy of the Humana flow (ZIP -> plan cards; plan type + plan
year -> drug guide table -> PDFs) served from 127.0.0.1. No network, no real
payer domain, and deliberately **no LLM**: `get_llm().available` is False in
CI, so every navigation test here exercises the heuristic fallback. If these
pass, the agent works with the model switched off.
"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from formularyone.agent.browser_session import (
    Action, BrowserSession, BrowserUnavailable,
)
from formularyone.agent.goals import (
    classify_document, evaluate, extract_docs, extract_plans,
)
from formularyone.agent.navigator import Navigator
from formularyone.agent.page_state import Element, PageSnapshot
from formularyone.agent.recipe import NavRecipe, RecipeStore, parameterise
from tests.fixtures.fake_payer_site import PLANS, build_site, serve

CONTRACTS = {plan["id"] for plan in PLANS}          # H5970-031, H3533-035, H5970-016
GROUPS = {plan["group"] for plan in PLANS}          # GRP 02, GRP 03, GRP 06
ZIP = "10001"
YEAR = "2026"
CONTEXT = {"zip": ZIP, "year": YEAR}


# -- fixtures ----------------------------------------------------------------

@pytest.fixture(scope="module")
def site(tmp_path_factory):
    """Build and serve the fake payer site once for the whole module."""
    root = tmp_path_factory.mktemp("payer_site")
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


@pytest.fixture(autouse=True)
def _clean_capture(request):
    """Keep passively-captured documents from leaking between tests."""
    browser = request.getfixturevalue("session") if "session" in request.fixturenames else None
    if browser is not None:
        browser.captured.clear()
    yield


@pytest.fixture()
def store(tmp_path):
    return RecipeStore(tmp_path / "recipes")


def navigator(session, store, max_steps=12):
    # llm=False is a falsy, non-None client: it pins the tests to the heuristic
    # path even if a provider is ever configured in the environment.
    return Navigator(session, llm=False, recipes=store, max_steps=max_steps)


# -- document classification (pure) ------------------------------------------

def test_comprehensive_outranks_criteria_documents():
    base = "https://payer.test/assets/grp02-2026-"
    comp_kind, comp_score = classify_document(base + "comprehensive.pdf",
                                              "Comprehensive - English")
    pa_kind, pa_score = classify_document(base + "pa.pdf",
                                          "Prior Authorization - English")
    st_kind, st_score = classify_document(base + "st.pdf", "Step Therapy - English")

    assert comp_kind == "comprehensive"
    assert pa_kind == "prior_auth"
    assert st_kind == "step_therapy"
    assert comp_score > pa_score
    assert comp_score > st_score


def test_opaque_humana_style_url_still_classified_from_its_label():
    kind, score = classify_document(
        "https://assets.humana.com/is/content/humana/GRP002PDG2680026Cpdf",
        "Comprehensive - English")
    assert kind == "comprehensive"
    assert score > 0.5


def test_non_formulary_documents_score_near_zero():
    for url, label in [
        ("https://payer.test/docs/2026-provider-directory.pdf", "Provider Directory"),
        ("https://payer.test/docs/summary-of-benefits.pdf", "Summary of Benefits"),
        ("https://payer.test/docs/eoc-2026.pdf", "Evidence of Coverage"),
        ("https://payer.test/docs/anoc-2026.pdf", "Annual Notice of Change"),
    ]:
        kind, score = classify_document(url, label)
        assert score <= 0.1, f"{label} scored {score}"
        assert kind != "comprehensive"


def test_formulary_synonyms_are_recognised():
    for url in ("https://payer.test/2026-formulary.pdf",
                "https://payer.test/covered-drug-list.pdf",
                "https://payer.test/drug-guide-2026.pdf"):
        kind, score = classify_document(url, None)
        assert kind == "comprehensive"
        assert score > 0.4


# -- extraction against the live fixture site --------------------------------

def test_extract_plans_reads_the_js_rendered_roster(site, session):
    snapshot = session.goto(f"{site.base}/plans")
    assert extract_plans(snapshot) == []          # nothing before the ZIP is entered

    snapshot = session.act(Action(kind="fill", selector="#zip", value=ZIP), snapshot)
    snapshot = session.act(Action(kind="click", selector="#findplans"), snapshot)

    plans = extract_plans(snapshot)
    assert {p.contract_plan for p in plans} == CONTRACTS
    by_id = {p.contract_plan: p for p in plans}
    assert by_id["H5970-031"].name == "Acme Direct Choice Giveback (PPO)"
    assert by_id["H5970-031"].plan_type == "Medicare Advantage Plan"
    assert by_id["H3533-035"].premium == "$22.00"
    assert by_id["H5970-016"].detail_url.endswith("/plan/H5970-016")


def test_extract_docs_attaches_the_table_row_label(site, session):
    snapshot = session.goto(f"{site.base}/drug-guides")
    snapshot = session.act(Action(kind="select", selector="#plantype",
                                  value="Group Medicare"), snapshot)
    snapshot = session.act(Action(kind="check", selector="#y2026"), snapshot)
    snapshot = session.act(Action(kind="click", selector="#findguide"), snapshot)

    docs = extract_docs(snapshot, session.captured_documents())
    assert len(docs) == 9
    comprehensive = [d for d in docs if d.kind == "comprehensive"]
    assert len(comprehensive) == 3
    # ranked best-first, so the drug lists come before the criteria documents
    assert docs[:3] == comprehensive
    assert {d.group for d in comprehensive} == GROUPS
    for doc in comprehensive:
        slug = doc.group.lower().replace(" ", "")
        assert doc.url.endswith(f"{slug}-{YEAR}-comprehensive.pdf")
        assert doc.label == "Comprehensive - English"


# -- the headline: heuristics drive the whole flow, no LLM -------------------

def test_navigator_reaches_the_drug_guides_without_an_llm(site, session, store):
    nav = navigator(session, store)
    result = nav.run("drug_guide_docs", f"{site.base}/drug-guides", CONTEXT)

    assert result.success, result.transcript
    assert result.used_llm is False
    assert result.used_recipe is False
    assert result.status.satisfied
    assert result.error is None

    comprehensive = [d for d in result.status.docs if d.kind == "comprehensive"]
    assert len(comprehensive) >= 3
    assert all(d.url.endswith(".pdf") for d in comprehensive)

    kinds = [step.kind for step in result.steps_taken]
    assert "select" in kinds and "check" in kinds and "click" in kinds
    # the year radio the context asked for, not the other one
    checks = [s for s in result.steps_taken if s.kind == "check"]
    assert checks and checks[0].selector == "#y2026"
    # the form is completed before the button is pressed
    assert kinds.index("click") > max(kinds.index("select"), kinds.index("check"))


def test_navigator_finds_the_plan_roster(site, session, store):
    nav = navigator(session, store)
    result = nav.run("plan_roster", f"{site.base}/plans", CONTEXT)

    assert result.success, result.transcript
    assert result.used_llm is False
    assert {p.contract_plan for p in result.status.plans} == CONTRACTS
    assert [s.kind for s in result.steps_taken] == ["fill", "click"]
    assert result.steps_taken[0].value == ZIP


def test_navigator_walks_in_from_the_home_page(site, session, store):
    """The drug guide page is two clicks deep -- the agent has to find it."""
    nav = navigator(session, store)
    result = nav.run("drug_guide_docs", f"{site.base}/", CONTEXT)

    assert result.success, result.transcript
    assert result.steps_taken[0].kind == "click"
    assert len([d for d in result.status.docs if d.kind == "comprehensive"]) == 3


# -- recipes -----------------------------------------------------------------

def test_successful_exploration_is_recorded_then_replayed(site, session, store):
    nav = navigator(session, store)
    explored = nav.run("drug_guide_docs", f"{site.base}/", CONTEXT, payer_id="acme")
    assert explored.success and explored.used_recipe is False

    path = store.path_for("acme", "drug_guide_docs")
    assert path.exists()
    recipe = store.load("acme", "drug_guide_docs")
    assert recipe is not None
    assert recipe.payer_id == "acme" and recipe.goal == "drug_guide_docs"
    assert recipe.success_count == 1
    # user input is stored as a placeholder, never as the literal ZIP/year
    values = [s.value for s in recipe.steps if s.value]
    assert "{year}" in values
    assert ZIP not in values and YEAR not in values
    # the leading link-follow collapses into a better entry point
    assert recipe.start_url.endswith("/drug-guides")
    assert len(recipe.steps) < len(explored.steps_taken)

    replayed = nav.run("drug_guide_docs", f"{site.base}/", CONTEXT, payer_id="acme")
    assert replayed.success, replayed.transcript
    assert replayed.used_recipe is True
    assert replayed.used_llm is False
    assert len(replayed.steps_taken) < len(explored.steps_taken)
    assert replayed.status.satisfied
    assert len([d for d in replayed.status.docs if d.kind == "comprehensive"]) == 3

    assert store.load("acme", "drug_guide_docs").success_count == 2
    assert [r.payer_id for r in store.list_recipes()] == ["acme"]


def test_recipe_replays_for_a_different_zip(site, session, store):
    nav = navigator(session, store)
    recorded = nav.run("plan_roster", f"{site.base}/plans", {"zip": ZIP, "year": YEAR},
                       payer_id="acme")
    assert recorded.success
    assert store.load("acme", "plan_roster").steps[0].value == "{zip}"

    replayed = nav.run("plan_roster", f"{site.base}/plans",
                       {"zip": "33101", "year": YEAR}, payer_id="acme")
    assert replayed.success, replayed.transcript
    assert replayed.used_recipe is True
    fills = [s for s in replayed.steps_taken if s.kind == "fill"]
    assert [s.value for s in fills] == ["33101"]          # the rendered action
    assert session.page.input_value("#zip") == "33101"    # and the live page
    assert {p.contract_plan for p in replayed.status.plans} == CONTRACTS


def test_recipe_parameterisation_survives_a_year_swap(site, session, store):
    """The recorded step points at #y2026; a 2025 context must click #y2025."""
    nav = navigator(session, store)
    assert nav.run("drug_guide_docs", f"{site.base}/drug-guides", CONTEXT,
                   payer_id="acme").success

    replayed = nav.run("drug_guide_docs", f"{site.base}/drug-guides",
                       {"zip": ZIP, "year": "2025"}, payer_id="acme")
    assert replayed.used_recipe is True and replayed.success
    checks = [s for s in replayed.steps_taken if s.kind == "check"]
    assert checks and checks[0].selector == "#y2025"
    assert all("-2025-" in d.url for d in replayed.status.docs)


def test_stale_recipe_falls_back_to_exploring(site, session, store):
    store.save(NavRecipe(
        payer_id="acme", goal="drug_guide_docs",
        start_url=f"{site.base}/drug-guides",
        steps=[Action(kind="click", selector="#no-such-button",
                      reason='button "Gone" -- removed in a redesign')]))

    nav = navigator(session, store)
    result = nav.run("drug_guide_docs", f"{site.base}/drug-guides", CONTEXT,
                     payer_id="acme")

    assert result.success, result.transcript
    assert result.used_recipe is False           # replay missed, exploration saved it
    assert any("falling back to exploring" in line for line in result.transcript)
    assert store.load("acme", "drug_guide_docs").success_count == 1  # re-recorded


def test_recipe_store_round_trip(tmp_path):
    store = RecipeStore(tmp_path)
    recipe = NavRecipe(payer_id="Humana Inc.", goal="drug_guide_docs",
                       start_url="https://plans.example.com/drug-guides",
                       steps=[Action(kind="fill", selector="#zip", value="{zip}")])
    path = store.save(recipe)
    assert path == store.path_for("Humana Inc.", "drug_guide_docs")
    assert path.name == "humana-inc__drug-guide-docs.json"

    store.record_outcome(recipe, True)
    store.record_outcome(recipe, False)
    reloaded = store.load("Humana Inc.", "drug_guide_docs")
    assert reloaded.success_count == 1 and reloaded.failure_count == 1
    assert reloaded.last_success is not None
    assert reloaded.steps[0].render({"zip": "33101"}).value == "33101"
    assert store.load("nobody", "drug_guide_docs") is None


def test_parameterise_only_touches_user_input():
    action = Action(kind="select", selector="#plantype", value="Group Medicare")
    assert parameterise(action, {"zip": "10001"}).value == "Group Medicare"
    zipper = Action(kind="fill", selector="#zip", value="10001")
    assert parameterise(zipper, {"zip": "10001", "year": "2026"}).value == "{zip}"


# -- safety rails ------------------------------------------------------------

def test_unreachable_goal_terminates_without_hanging(site, session, store):
    """There is no plan roster on the drug guide page; the agent must give up."""
    nav = navigator(session, store, max_steps=6)
    started = time.time()
    result = nav.run("plan_roster", f"{site.base}/drug-guides", CONTEXT)
    elapsed = time.time() - started

    assert result.success is False
    assert result.error and "not reached" in result.error
    assert result.status.satisfied is False
    assert len(result.steps_taken) <= 6
    assert elapsed < 60
    # the guard fired: something was tried, produced no change, and was dropped
    assert any("NO CHANGE" in line for line in result.transcript)
    assert any("give_up" in line for line in result.transcript)


def test_no_action_is_repeated_after_it_changes_nothing(site, session, store):
    nav = navigator(session, store, max_steps=8)
    result = nav.run("plan_roster", f"{site.base}/drug-guides", CONTEXT)
    signatures = [(s.kind, s.selector, s.value) for s in result.steps_taken]
    duplicates = [s for s in signatures if signatures.count(s) > 2]
    assert not duplicates, signatures


def test_browser_unavailable_is_reported_not_raised(store):
    class DeadSession:
        def goto(self, url):
            raise BrowserUnavailable("Chromium could not start")

        def snapshot(self):
            raise BrowserUnavailable("Chromium could not start")

        def act(self, action, snapshot=None):
            raise BrowserUnavailable("Chromium could not start")

        def captured_documents(self):
            return []

    nav = Navigator(DeadSession(), llm=False, recipes=store, max_steps=4)
    result = nav.run("drug_guide_docs", "https://payer.test/drug-guides", CONTEXT,
                     payer_id="acme")

    assert result.success is False
    assert result.error and "BrowserUnavailable" in result.error
    assert result.status.satisfied is False
    assert result.steps_taken == []
    assert result.transcript


# -- the decision layer, without a browser -----------------------------------

def _form_snapshot() -> PageSnapshot:
    return PageSnapshot(
        url="https://payer.test/drug-guides", title="Drug guides",
        elements=[
            Element(ref=0, role="button", name="Find Drug Guide", tag="button",
                    selector="#findguide"),
            Element(ref=1, role="radio", name="2025", tag="input", type="radio",
                    value="2025", selector="#y2025"),
            Element(ref=2, role="radio", name="2026", tag="input", type="radio",
                    value="2026", selector="#y2026"),
            Element(ref=3, role="select", name="Select plan type", tag="select",
                    value="", options=["- Select -", "Individual Medicare",
                                       "Group Medicare"], selector="#plantype"),
        ],
        text="Find your drug guide * Required fields")


def test_heuristic_fills_the_form_before_pressing_the_button(store):
    nav = Navigator(None, llm=False, recipes=store)
    snapshot = _form_snapshot()

    first = nav.heuristic_action("drug_guide_docs", snapshot, CONTEXT, [])
    assert first.kind == "check" and first.selector == "#y2026"

    nav._tried.add(nav._signature(first))
    second = nav.heuristic_action("drug_guide_docs", snapshot, CONTEXT, [])
    assert second.kind == "select" and second.selector == "#plantype"
    assert second.value == "Individual Medicare"      # never the "- Select -" option


def test_select_honours_the_plan_type_hint(store):
    nav = Navigator(None, llm=False, recipes=store)
    context = {**CONTEXT, "plan_type_hint": "Group Medicare"}
    action = None
    for _ in range(5):
        action = nav.heuristic_action("drug_guide_docs", _form_snapshot(), context, [])
        if action.kind == "select":
            break
        nav._tried.add(nav._signature(action))
    assert action.kind == "select"
    assert action.value == "Group Medicare"


def test_heuristic_gives_up_when_the_page_offers_nothing(store):
    nav = Navigator(None, llm=False, recipes=store)
    empty = PageSnapshot(url="https://payer.test/legal", title="Legal", elements=[],
                         text="Nothing here.")
    nav._scrolls = 2       # scrolling already exhausted
    action = nav.heuristic_action("drug_guide_docs", empty, CONTEXT, [])
    assert action.kind == "give_up"


def test_llm_failure_degrades_to_the_heuristic(store):
    class ExplodingLLM:
        available = True

        def structured(self, *args, **kwargs):
            raise RuntimeError("bedrock is having a day")

    nav = Navigator(None, llm=ExplodingLLM(), recipes=store)
    action = nav.decide("drug_guide_docs", _form_snapshot(), CONTEXT, [])
    assert action.kind == "check"          # the heuristic answered instead
    assert nav._used_llm is False


def test_llm_action_is_used_when_it_names_a_real_element(store):
    class StubLLM:
        available = True

        def structured(self, system, user, schema, **kwargs):
            assert "GOAL: drug_guide_docs" in user
            assert "Find Drug Guide" in user          # the snapshot reached the model
            return Action(kind="click", ref=0, reason="submit")

    nav = Navigator(None, llm=StubLLM(), recipes=store)
    action = nav.decide("drug_guide_docs", _form_snapshot(), CONTEXT, [])
    assert action.kind == "click" and action.ref == 0
    assert action.selector == "#findguide"            # filled in from the snapshot
    assert nav._used_llm is True


def test_llm_hallucinated_ref_is_discarded(store):
    class HallucinatingLLM:
        available = True

        def structured(self, *args, **kwargs):
            return Action(kind="click", ref=99, reason="click the thing")

    nav = Navigator(None, llm=HallucinatingLLM(), recipes=store)
    action = nav.decide("drug_guide_docs", _form_snapshot(), CONTEXT, [])
    assert action.ref != 99
    assert action.kind == "check"
    assert nav._used_llm is False


# -- goal evaluation ---------------------------------------------------------

def test_evaluate_is_not_satisfied_by_criteria_documents_alone():
    snapshot = PageSnapshot(
        url="https://payer.test/guides", title="Guides",
        elements=[Element(ref=0, role="link", name="Prior Authorization - English",
                          tag="a", href="https://payer.test/grp02-pa.pdf")],
        text="GRP 02 Prior Authorization - English")
    status = evaluate("drug_guide_docs", snapshot)
    assert status.satisfied is False
    assert status.docs and status.docs[0].kind == "prior_auth"


def test_evaluate_rejects_an_unknown_goal():
    status = evaluate("world_peace", PageSnapshot(url="", title=""))
    assert status.satisfied is False
    assert "unknown goal" in status.note


def test_recipe_with_dead_start_url_falls_back_to_exploring(site, session, tmp_path):
    """A payer reorganising their site leaves recipes pointing at dead URLs.

    Regression: the dead `goto` raised out of _replay and aborted the whole
    run, so the agent reported "nothing found" instead of simply re-exploring
    from the caller's start_url. Chromium's own error-page navigation then
    interrupted the next goto, which is why BrowserSession.goto retries.
    """
    from formularyone.agent.browser_session import Action
    from formularyone.agent.navigator import Navigator
    from formularyone.agent.recipe import NavRecipe, RecipeStore

    store = RecipeStore(tmp_path / "recipes")
    store.save(NavRecipe(
        payer_id="deadhost", goal="drug_guide_docs",
        start_url="http://127.0.0.1:9/drug-guides",   # nothing answers here
        steps=[Action(kind="click", selector="#nope", reason='button "gone"')],
        created_at="2026-01-01T00:00:00+00:00"))

    nav = Navigator(session, llm=False, recipes=store, max_steps=8)
    result = nav.run("drug_guide_docs", f"{site.base}/drug-guides",
                     {"zip": "10001", "year": "2026"}, payer_id="deadhost")

    assert result.success, result.transcript
    assert result.status.satisfied
    assert not result.used_recipe
    assert any("re-exploring" in line for line in result.transcript), result.transcript
    assert len([d for d in result.status.docs if d.kind == "comprehensive"]) >= 3
