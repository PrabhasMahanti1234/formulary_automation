"""The form-completion engine, without a browser.

`tests/test_payer_patterns.py` proves the engine against five real navigation
shapes in a live Chromium. These are the fast, pure tests underneath it: what
counts as a control that still needs a value, what value gets chosen and why,
and -- with a tiny in-memory session -- that a cascade completes because the
frontier is recomputed after every action rather than derived once.
"""
from __future__ import annotations

from typing import Dict, List, Optional

import pytest

from formularyone.agent.browser_session import Action
from formularyone.agent.forms import (
    choose_value, fill_form, form_frontier, has_cascade_hint,
    option_sweep_candidates, radio_group_key, submit_candidates,
)
from formularyone.agent.page_state import Element, PageSnapshot
from formularyone.agent.run import page_is_dead

CONTEXT = {"zip": "10001", "year": "2026"}


def _snapshot(*elements: Element, text: str = "", url: str = "https://payer.test/f",
              title: str = "Form") -> PageSnapshot:
    return PageSnapshot(url=url, title=title, elements=list(elements), text=text)


def _select(ref: int, name: str, selector: str, options: List[str],
            value: str = "", disabled: bool = False) -> Element:
    return Element(ref=ref, role="select", name=name, tag="select",
                   options=options, value=value, selector=selector,
                   disabled=disabled)


def _radio(ref: int, label: str, selector: str, group: str = "planyear",
           checked: bool = False) -> Element:
    return Element(ref=ref, role="radio", name=label, tag="input", type="radio",
                   value=label, attr_name=group, checked=checked,
                   selector=selector)


def _text(ref: int, name: str, selector: str, value: str = "") -> Element:
    return Element(ref=ref, role="input", name=name, tag="input", type="text",
                   value=value, selector=selector)


def _button(ref: int, name: str, selector: str, type_: Optional[str] = None) -> Element:
    return Element(ref=ref, role="button", name=name, tag="button", type=type_,
                   selector=selector)


# -- what still needs a value ------------------------------------------------

def test_frontier_lists_unfilled_controls_in_ref_order():
    snapshot = _snapshot(
        _button(0, "Find drug guide", "#go"),
        _text(1, "ZIP code", "#zip"),
        _select(2, "Select plan type", "#plantype", ["- Select -", "Medicare"]),
        _select(3, "State", "#state", ["Choose one", "New York"]),
    )
    frontier = form_frontier(snapshot)
    assert [c.element.selector for c in frontier] == ["#zip", "#plantype", "#state"]
    assert [c.kind for c in frontier] == ["text", "select", "select"]


def test_a_select_showing_a_real_value_is_already_filled():
    filled = _select(0, "State", "#state", ["- Select -", "New York"], value="New York")
    placeholder = _select(1, "County", "#county", ["- Select -", "Kings"],
                          value="- Select -")
    frontier = form_frontier(_snapshot(filled, placeholder))
    assert [c.element.selector for c in frontier] == ["#county"]


def test_disabled_and_filled_controls_are_off_the_frontier():
    snapshot = _snapshot(
        _text(0, "ZIP code", "#zip", value="10001"),
        _select(1, "County", "#county", ["- Select -"], disabled=True),
    )
    assert form_frontier(snapshot) == []


def test_a_radio_group_is_one_control_not_one_per_option():
    snapshot = _snapshot(_radio(0, "2025", "#y2025"), _radio(1, "2026", "#y2026"))
    frontier = form_frontier(snapshot)
    assert len(frontier) == 1
    assert frontier[0].kind == "radio"
    assert frontier[0].group == "name:planyear"

    answered = _snapshot(_radio(0, "2025", "#y2025"),
                         _radio(1, "2026", "#y2026", checked=True))
    assert form_frontier(answered) == []


def test_two_radio_groups_on_one_page_stay_separate():
    snapshot = _snapshot(
        _radio(0, "2025", "#y2025", group="planyear"),
        _radio(1, "2026", "#y2026", group="planyear"),
        _radio(2, "English", "#lang-en", group="language"),
    )
    assert {c.group for c in form_frontier(snapshot)} == {"name:planyear",
                                                          "name:language"}


def test_ordinary_checkboxes_are_left_alone_but_gates_are_not():
    optional = Element(ref=0, role="checkbox", name="Email me plan updates",
                       tag="input", type="checkbox", selector="#news")
    gate = Element(ref=1, role="checkbox", name="I agree to the terms",
                   tag="input", type="checkbox", selector="#terms")
    frontier = form_frontier(_snapshot(optional, gate))
    assert [c.element.selector for c in frontier] == ["#terms"]


def test_radio_group_key_prefers_the_dom_name():
    assert radio_group_key(_radio(0, "2026", "#y2026")) == "name:planyear"
    bare = Element(ref=3, role="radio", name="2026", tag="input", type="radio",
                   selector='input[name="pyear"] >> nth=1')
    assert radio_group_key(bare) == "name:pyear"
    anonymous = Element(ref=4, role="radio", name="2026", tag="input",
                        type="radio", selector="#y")
    assert radio_group_key(anonymous) == "ref:4"


def test_cascade_hint_spots_a_picker_waiting_to_be_populated():
    waiting = _snapshot(
        _select(0, "Select plan type", "#plantype", ["- Select -", "Medicare"]),
        _select(1, "State", "#state", ["- Select -"], disabled=True))
    assert has_cascade_hint(waiting) is True

    plain = _snapshot(_select(0, "State", "#state", ["- Select -", "New York"]))
    assert has_cascade_hint(plain) is False


# -- choosing a value --------------------------------------------------------

def test_context_fills_the_field_that_asks_for_it():
    snapshot = _snapshot(_text(0, "ZIP code", "#zip"))
    value, why = choose_value(form_frontier(snapshot)[0], CONTEXT, snapshot)
    assert value == "10001"
    assert "zip" in why


def test_a_text_field_with_no_context_is_skipped_not_invented():
    snapshot = _snapshot(_text(0, "Member ID number", "#member"))
    value, why = choose_value(form_frontier(snapshot)[0], CONTEXT, snapshot)
    assert value is None
    assert "no context value" in why


def test_a_select_with_no_hint_takes_the_first_real_option():
    snapshot = _snapshot(_select(0, "Select your plan", "#plan",
                                 ["- Select -", "Acme Gold", "Acme Silver"]))
    value, why = choose_value(form_frontier(snapshot)[0], CONTEXT, snapshot)
    assert value == "Acme Gold"
    assert "placeholder" in why


def test_a_county_select_matches_a_fips_code_or_a_name():
    snapshot = _snapshot(_select(0, "County", "#county",
                                 ["- Select -", "36061 - New York",
                                  "36047 - Kings"]))
    control = form_frontier(snapshot)[0]
    assert choose_value(control, {"county": "36047"}, snapshot)[0] == "36047 - Kings"
    assert choose_value(control, {"county": "New York"},
                        snapshot)[0] == "36061 - New York"


def test_a_year_radio_group_answers_from_the_context_year():
    snapshot = _snapshot(_radio(0, "2025", "#y2025"), _radio(1, "2026", "#y2026"))
    control = form_frontier(snapshot)[0]
    assert choose_value(control, {"year": "2025"}, snapshot)[0] == "2025"
    assert choose_value(control, {"year": "2026"}, snapshot)[0] == "2026"


def test_a_required_radio_group_with_no_context_takes_the_newest_year():
    snapshot = _snapshot(_radio(0, "2024", "#y2024"), _radio(1, "2026", "#y2026"),
                         _radio(2, "2025", "#y2025"))
    value, why = choose_value(form_frontier(snapshot)[0], {}, snapshot)
    assert value == "2026"
    assert "newest" in why


def test_a_required_radio_group_that_is_not_years_takes_the_first():
    snapshot = _snapshot(_radio(0, "Individual", "#ind", group="who"),
                         _radio(1, "Group", "#grp", group="who"))
    value, _why = choose_value(form_frontier(snapshot)[0], CONTEXT, snapshot)
    assert value == "Individual"


# -- submit buttons ----------------------------------------------------------

def test_submit_candidates_rank_the_goal_words_highest():
    snapshot = _snapshot(
        _button(0, "Reset", "#reset"),
        _button(1, "Continue", "#continue"),
        _button(2, "Find drug guide", "#findguide"),
        _button(3, "Cancel", "#cancel"),
    )
    ranked = submit_candidates(snapshot, "drug_guide_docs")
    assert [b.selector for b in ranked] == ["#findguide", "#continue"]


def test_submit_candidates_never_offer_a_reset_or_a_login():
    snapshot = _snapshot(_button(0, "Clear all", "#clear"),
                         _button(1, "Sign in", "#login"),
                         _button(2, "Start over", "#again"))
    assert submit_candidates(snapshot, "drug_guide_docs") == []


# -- sweepable category pickers ---------------------------------------------

def test_option_sweep_picks_the_category_select_not_geography_or_years():
    snapshot = _snapshot(
        _select(0, "State", "#state", ["- Select -", "New York", "Texas"]),
        _select(1, "Plan year", "#year", ["- Select -", "2025", "2026"]),
        _select(2, "Select plan type", "#plantype",
                ["- Select -", "Individual", "Medicare", "Medicaid"]),
    )
    candidates = option_sweep_candidates(snapshot)
    assert [el.selector for el, _ in candidates] == ["#plantype"]
    assert candidates[0][1] == ["Individual", "Medicare", "Medicaid"]


def test_option_sweep_ignores_a_select_with_only_one_real_option():
    snapshot = _snapshot(_select(0, "Plan", "#plan", ["- Select -", "Only one"]))
    assert option_sweep_candidates(snapshot) == []


# -- fill_form drives a cascade ----------------------------------------------

class FakeCascadeSession:
    """A three-level dependent picker, in memory.

    The point it proves is the one that matters on Aetna: the county select
    does not exist as something answerable until the state above it has been
    answered, so an engine that computes the frontier once can never reach it.
    """

    TREE = {"Medicare": {"New York": ["Acme MA PPO", "Acme MA HMO"],
                         "Texas": ["Acme Value HMO"]}}

    def __init__(self):
        self.chosen: Dict[str, str] = {}
        self.calls: List[Action] = []

    def snapshot(self) -> PageSnapshot:
        plan_types = list(self.TREE)
        states = list(self.TREE.get(self.chosen.get("#plantype", ""), {}))
        plans = self.TREE.get(self.chosen.get("#plantype", ""), {}).get(
            self.chosen.get("#state", ""), [])
        return _snapshot(
            _button(0, "Find drug guide", "#go"),
            _select(1, "Select plan type", "#plantype",
                    ["- Select -"] + plan_types,
                    value=self.chosen.get("#plantype", "")),
            _select(2, "State", "#state", ["- Select -"] + states,
                    value=self.chosen.get("#state", ""), disabled=not states),
            _select(3, "Plan name", "#planname", ["- Select -"] + plans,
                    value=self.chosen.get("#planname", ""), disabled=not plans),
        )

    def act(self, action: Action, snapshot: PageSnapshot) -> PageSnapshot:
        self.calls.append(action)
        if action.kind == "select":
            self.chosen[action.selector] = action.value or ""
            # choosing a level invalidates everything below it
            order = ["#plantype", "#state", "#planname"]
            for lower in order[order.index(action.selector) + 1:]:
                self.chosen.pop(lower, None)
        return self.snapshot()


def test_fill_form_completes_a_cascade_one_level_at_a_time():
    session = FakeCascadeSession()
    snapshot = session.snapshot()
    assert len(form_frontier(snapshot)) == 1        # only plan type is answerable

    snapshot, actions, notes = fill_form(session, snapshot, {"state": "Texas"})

    assert [a.selector for a in actions] == ["#plantype", "#state", "#planname"]
    assert session.chosen == {"#plantype": "Medicare", "#state": "Texas",
                              "#planname": "Acme Value HMO"}
    assert form_frontier(snapshot) == []
    assert any("Texas" in note for note in notes)


def test_fill_form_reports_every_step_it_took():
    session = FakeCascadeSession()
    seen: List[str] = []
    fill_form(session, session.snapshot(), {},
              on_step=lambda action, snap: seen.append(action.selector))
    assert seen == ["#plantype", "#state", "#planname"]


class StubbornSession:
    """A select that swallows every value it is given."""

    def __init__(self):
        self.calls = 0

    def snapshot(self) -> PageSnapshot:
        return _snapshot(_select(0, "Plan", "#plan", ["- Select -", "Acme Gold"]))

    def act(self, action: Action, snapshot: PageSnapshot) -> PageSnapshot:
        self.calls += 1
        return self.snapshot()


def test_fill_form_gives_up_on_a_control_that_refuses_a_value():
    session = StubbornSession()
    snapshot, actions, notes = fill_form(session, session.snapshot(), {},
                                         max_controls=12)
    assert session.calls == 2                     # tried twice, then stopped
    assert len(actions) == 2
    assert any("refused a value twice" in note for note in notes)


class ExplodingSession:
    def snapshot(self) -> PageSnapshot:
        return _snapshot(_select(0, "Plan", "#plan", ["- Select -", "Acme Gold"]),
                         _text(1, "ZIP code", "#zip"))

    def act(self, action: Action, snapshot: PageSnapshot) -> PageSnapshot:
        if action.selector == "#plan":
            raise RuntimeError("element detached")
        return _snapshot(_select(0, "Plan", "#plan", ["- Select -", "Acme Gold"]),
                         _text(1, "ZIP code", "#zip", value="10001"))


def test_one_broken_control_does_not_stop_the_rest_of_the_form():
    session = ExplodingSession()
    _snap, actions, notes = fill_form(session, session.snapshot(), CONTEXT)
    assert [a.selector for a in actions] == ["#zip"]
    assert any("element detached" in note for note in notes)


# -- the dead-page guard -----------------------------------------------------

def test_a_page_with_nothing_on_it_is_dead():
    empty = _snapshot(text="We could not find that page.", title="404")
    dead, why = page_is_dead(empty, "drug_guide_docs")
    assert dead is True
    assert "no form" in why


@pytest.mark.parametrize("element,expected_reason", [
    (_select(0, "Select plan type", "#plantype", ["- Select -", "Medicare"]),
     "form"),
    (Element(ref=0, role="link", name="2026 Comprehensive Formulary", tag="a",
             href="https://payer.test/2026-formulary.pdf"), "document"),
    (Element(ref=0, role="link", name="Shop Medicare plans", tag="a",
             href="https://payer.test/medicare/plans"), "links"),
    (_button(0, "Find drug guide", "#go"), "submit"),
])
def test_a_page_with_anything_worth_trying_is_alive(element, expected_reason):
    dead, why = page_is_dead(_snapshot(element), "drug_guide_docs")
    assert dead is False
    assert expected_reason in why
