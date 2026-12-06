"""The deliberation layer, without a browser: observe -> think -> decide -> reflect.

Each test is a page shape that the old greedy navigator got wrong, built as a
`PageSnapshot` by hand so the decision can be checked exactly.
"""
from __future__ import annotations

from formularyone.agent.browser_session import Action
from formularyone.agent.goals import GoalStatus, classify_document, extract_docs
from formularyone.agent.navigator import Navigator
from formularyone.agent.page_state import Element, PageSnapshot
from formularyone.agent.reasoning import (
    assess, consent_controls, induce_detail_urls, looks_like_plan_picker,
    more_results_controls, token_variants,
)
from formularyone.agent.recipe import RecipeStore

CONTEXT = {"zip": "11201", "year": "2026", "state": "NY", "state_name": "New York",
           "county": "Kings", "county_name": "Kings County"}


def _nav(tmp_path):
    return Navigator(None, llm=False, recipes=RecipeStore(tmp_path / "r"))


def _decide(nav, goal, snapshot):
    status = GoalStatus(goal=goal, satisfied=False, note="not yet")
    action, thought, assessment = nav.planner.deliberate(1, goal, snapshot, CONTEXT, status)
    return action, thought, assessment


# -- 1. finish the page before leaving it -------------------------------------

def _uhc_like_detail() -> PageSnapshot:
    """UHC's plan page: the formulary is inside a collapsed "Plan resources"."""
    return PageSnapshot(
        url="https://payer.test/plans/2026/H1111-001", title="Harbor Value (HMO)",
        elements=[
            Element(ref=0, role="link", name="Pharmacy directory", tag="a",
                    href="https://payer.test/pharmacy-directory", selector="#pd"),
            Element(ref=1, role="link", name="Find a doctor", tag="a",
                    href="https://payer.test/doctors", selector="#doc"),
            Element(ref=2, role="button", name="Plan resources", tag="button",
                    aria_expanded="false", selector="#res"),
        ],
        text="Harbor Value (HMO) Plan ID H1111-001 Plan resources")


def test_a_collapsed_section_is_opened_before_a_drug_word_link_is_followed(tmp_path):
    action, thought, assessment = _decide(_nav(tmp_path), "plan_documents",
                                          _uhc_like_detail())
    assert assessment.kind == "plan_detail"
    assert action.kind == "click" and action.selector == "#res"
    assert thought.strategy == "expand_section"
    assert "new links or documents" in thought.expect
    assert any("follow_drug_link" in line for line in thought.considered)


def test_an_expanded_section_is_not_clicked_again(tmp_path):
    snap = _uhc_like_detail()
    snap.elements[2].aria_expanded = "true"
    action, thought, _ = _decide(_nav(tmp_path), "plan_documents", snap)
    assert action.selector != "#res"


# -- 2. do not stop at the first plan -----------------------------------------

def test_a_partial_roster_loads_more_results_first(tmp_path):
    snap = PageSnapshot(
        url="https://payer.test/find-plans", title="Plans",
        elements=[
            Element(ref=0, role="link", name="View plan details", tag="a",
                    href="https://payer.test/plans/2026/H1111-001", selector="#d1"),
            Element(ref=1, role="button", name="Show more plans", tag="button",
                    selector="#more"),
            Element(ref=2, role="link", name="Compare plans", tag="a",
                    href="https://payer.test/compare", selector="#cmp"),
        ],
        text="Showing 3 of 24 plans H1111-001 Harbor Value H1111-002 Harbor Plus "
             "H1111-003 Harbor Choice")
    action, thought, assessment = _decide(_nav(tmp_path), "plan_roster", snap)
    assert assessment.kind == "plan_roster" and assessment.more_results == 1
    assert action.selector == "#more" and thought.strategy == "load_more_results"


def test_roster_is_not_complete_while_more_results_are_offered(tmp_path):
    from formularyone.agent.goals import evaluate
    nav = _nav(tmp_path)
    snap = PageSnapshot(
        url="https://payer.test/find-plans", title="Plans",
        elements=[Element(ref=0, role="button", name="Load more", tag="button",
                          selector="#more")],
        text="H1111-001 Harbor Value")
    status = evaluate("plan_roster", snap)
    assert status.satisfied                     # the old rule: one plan = done
    roster = {}
    nav._merge_roster(roster, status)
    assert nav._roster_status("plan_roster", snap, status, roster).satisfied is False


def test_roster_with_expected_plans_is_done_once_they_are_all_seen(tmp_path):
    from formularyone.agent.goals import evaluate
    nav = _nav(tmp_path)
    nav.expected_plans = {"H1111-001", "H1111-002"}
    snap = PageSnapshot(url="u", title="t",
                        elements=[Element(ref=0, role="button", name="Show more plans",
                                          selector="#more")],
                        text="H1111-001 Harbor H1111-002 Harbor Plus")
    status = evaluate("plan_roster", snap)
    roster = {}
    nav._merge_roster(roster, status)
    done = nav._roster_status("plan_roster", snap, status, roster)
    assert done.satisfied and "all 2 expected" in done.note


def test_more_results_detection_ignores_carousels_and_steps():
    snap = PageSnapshot(url="u", title="t", elements=[
        Element(ref=0, role="button", name="Next slide", selector="#a"),
        Element(ref=1, role="button", name="Next step", selector="#b"),
        Element(ref=2, role="button", name="View all 34 plans", selector="#c"),
        Element(ref=3, role="link", name="Next", href="https://x/p?page=2", selector="#d"),
    ])
    assert [el.selector for el in more_results_controls(snap)] == ["#c", "#d"]


# -- 3. overlays: answer with the least-permissive choice ----------------------

def test_consent_overlay_is_dismissed_with_reject_not_accept(tmp_path):
    snap = PageSnapshot(
        url="https://payer.test/", title="Home",
        elements=[
            Element(ref=0, role="button", name="Accept all cookies", selector="#acc"),
            Element(ref=1, role="button", name="Reject all", selector="#rej"),
            Element(ref=2, role="link", name="Find plans", href="https://payer.test/p",
                    selector="#fp"),
        ],
        text="We use cookies to improve your experience. Manage privacy preferences.")
    assert [el.selector for el in consent_controls(snap)] == ["#rej"]
    action, thought, assessment = _decide(_nav(tmp_path), "plan_roster", snap)
    assert assessment.kind == "consent_wall"
    assert action.selector == "#rej" and thought.strategy == "dismiss_overlay"


# -- 4. custom dropdowns answer with THIS ZIP's place ---------------------------

def test_open_county_box_picks_the_county_not_the_state(tmp_path):
    snap = PageSnapshot(url="u", title="t", elements=[
        Element(ref=0, role="combobox", name="County", aria_expanded="true", selector="#cb"),
        Element(ref=1, role="button", aria_role="option", name="New York", selector="#o1"),
        Element(ref=2, role="button", aria_role="option", name="Kings", selector="#o2"),
    ])
    action, thought, _ = _decide(_nav(tmp_path), "plan_roster", snap)
    assert action.selector == "#o2" and thought.strategy == "choose_option"


# -- 5. reflection: an unmet expectation lowers that strategy here -------------

def test_reflection_penalises_a_strategy_that_did_nothing(tmp_path):
    nav = _nav(tmp_path)
    snap = _uhc_like_detail()
    status = GoalStatus(goal="plan_documents", satisfied=False, note="none")
    action, thought, assessment = nav.planner.deliberate(1, "plan_documents", snap,
                                                         CONTEXT, status)
    nav.planner.reflect(thought, assessment, snap, snap, status, status,
                        progressed=False)
    assert "NOT met" in thought.outcome and thought.lesson
    assert nav.planner.memory.failures[("plan_detail", "expand_section")] == 1


# -- 6. plan pickers and URL templates -----------------------------------------

def test_plan_picker_is_told_apart_from_category_and_geography():
    plans = Element(ref=0, role="select", name="Plan name", selector="#pl",
                    options=["Select a plan", "Harbor Value (HMO)", "Harbor Plus (HMO)",
                             "Anchor Rx (PDP)"])
    category = Element(ref=1, role="select", name="Plan type", selector="#pt",
                       options=["Select", "Medicare", "Medicaid", "Individual & Family"])
    state = Element(ref=2, role="select", name="State", selector="#st",
                    options=["Select", "New York", "New Jersey"])
    assert looks_like_plan_picker(plans)
    assert not looks_like_plan_picker(category)
    assert not looks_like_plan_picker(state)


def test_detail_url_pattern_is_learned_from_listed_plans():
    known = [("H1111-001", "https://payer.test/details.html/11201/NY-Kings/H1111-001/2026")]
    guessed = induce_detail_urls(known, ["H7777-005"])
    assert guessed == {"H7777-005":
                       "https://payer.test/details.html/11201/NY-Kings/H7777-005/2026"}
    scan_like = [("H5425-125", "https://payer.test/plans/2026H5425125000")]
    assert induce_detail_urls(scan_like, ["H5425-006"]) == {
        "H5425-006": "https://payer.test/plans/2026H5425006000"}
    assert induce_detail_urls([("H1-1", "https://x/y")], ["H2222-002"]) == {}
    assert token_variants("H1234-001")[0] == "H1234-001-000"


# -- 7. round-7 regressions: signed download URLs are documents -----------------

def test_signed_download_url_without_extension_is_a_document():
    link = Element(ref=0, role="link", name="Formulary",
                   href="https://dam.payer.test/api/delivery/abc?intent=Download"
                        "&rendition=downloadOriginal&signature=x",
                   selector="#f")
    anchor = Element(ref=1, role="link", name="Formulary FAQ",
                     href="https://payer.test/pharmacy#formulary-faq", selector="#g")
    assert link.is_document()
    assert not anchor.is_document()
    snap = PageSnapshot(url="u", title="t", elements=[link, anchor])
    docs = extract_docs(snap)
    assert [d.url for d in docs] == [link.href]
    assert classify_document(link.href, "2026 Plan - Formulary - English Download")[0] \
        == "comprehensive"
