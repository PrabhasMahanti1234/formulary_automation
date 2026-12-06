"""The pattern suite: one test per real-world navigation SHAPE, not per payer.

Fixing payers one at a time does not scale. What scales is proving the
navigator clears each *shape* a payer site can have, because a few shapes cover
almost all of them. Each site in `tests/fixtures/payer_patterns.py` reproduces
one shape -- Aetna's four dependent dropdowns, Humana's ZIP-then-cards plan
finder, a plain PDF list, a plan-type + plan-year form, a multi-page wizard --
and this module drives the real headless `Navigator` at each of them with the
LLM switched off.

Adding a sixth shape is one entry in `PATTERNS`.

Everything is local: `127.0.0.1`, real PDFs, no network, no payer domain.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Dict, List

import pytest

from formularyone.agent.browser_session import BrowserSession, BrowserUnavailable
from formularyone.agent.goals import MIN_FORMULARY_SCORE
from formularyone.agent.navigator import Navigator
from formularyone.agent.recipe import RecipeStore
from tests.fixtures.payer_patterns import BUILDERS, CASCADE, serve

ZIP = "10001"
YEAR = "2026"
CONTEXT = {"zip": ZIP, "year": YEAR}


# -- fixtures: one server per pattern, ONE browser for the module ------------
# Two simultaneous sync Playwright instances in one thread will not start, so
# every test in this module shares a single session.

@pytest.fixture(scope="module")
def sites(tmp_path_factory):
    built: Dict[str, SimpleNamespace] = {}
    servers = []
    try:
        for name, builder in BUILDERS.items():
            root = tmp_path_factory.mktemp(f"pattern_{name}")
            meta = builder(root)
            base, server = serve(root)
            servers.append(server)
            built[name] = SimpleNamespace(name=name, base=base, root=root,
                                          truth=meta["truth"])
        yield built
    finally:
        for server in servers:
            server.shutdown()


@pytest.fixture(scope="module")
def session():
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
    """Passively captured documents must not leak between patterns."""
    if "session" in request.fixturenames:
        request.getfixturevalue("session").captured.clear()
    yield


def _navigator(session, tmp_path_factory, max_steps: int = 14) -> Navigator:
    # llm=False is a falsy, non-None client: it pins these tests to the
    # no-model path even if a provider is configured in the environment.
    store = RecipeStore(tmp_path_factory.mktemp("pattern_recipes"))
    return Navigator(session, llm=False, recipes=store, max_steps=max_steps)


# -- how each shape is driven and what proves it worked ----------------------

def _run_goal(goal: str):
    """The usual case: one `run()` of one goal; its documents are the answer."""
    def runner(nav: Navigator, site) -> SimpleNamespace:
        result = nav.run(goal, site.base + site.truth["start"], CONTEXT)
        return SimpleNamespace(success=result.success, docs=result.status.docs,
                               transcript=result.transcript, extra=result)
    return runner


def _run_roster_then_drill(nav: Navigator, site) -> SimpleNamespace:
    """The plan-finder shape: the roster is not the answer, the drill-down is."""
    roster = nav.run("plan_roster", site.base + site.truth["start"], CONTEXT)
    assert roster.success, roster.transcript
    found = set(p.contract_plan for p in roster.status.plans if p.contract_plan)
    assert found == set(site.truth["contracts"]), sorted(found)

    per_plan = nav.drill_plans(list(roster.status.plans), CONTEXT)
    docs: List = []
    for plan_docs in per_plan.values():
        docs.extend(plan_docs)
    return SimpleNamespace(success=bool(docs), docs=docs,
                           transcript=roster.transcript + nav.drill_transcript,
                           extra=per_plan)


def _expect_default(site) -> List[str]:
    return [site.truth["default_doc"]]


def _expect_all_formularies(site) -> List[str]:
    return list(site.truth["formularies"].values())


def _expect_year_doc(site) -> List[str]:
    key = f"{site.truth['default_type']}|{YEAR}"
    return [site.truth["formularies"][key]]


# name -> (runner, expected document paths, why this shape exists)
PATTERNS = {
    "cascade": (_run_goal("drug_guide_docs"), _expect_default,
                "Aetna: plan type -> state -> county -> plan name"),
    "zip_then_cards": (_run_roster_then_drill, _expect_all_formularies,
                       "Humana: ZIP -> plan cards -> per-plan formulary"),
    "direct_list": (_run_goal("drug_guide_docs"), _expect_all_formularies,
                    "a plain server-rendered list of drug lists"),
    "year_radio": (_run_goal("drug_guide_docs"), _expect_year_doc,
                   "plan type + a required plan-year radio group"),
    "two_step": (_run_goal("drug_guide_docs"), _expect_default,
                 "a multi-page wizard: state -> plan -> drug list"),
}


@pytest.mark.parametrize("pattern", sorted(PATTERNS))
def test_pattern_reaches_the_right_formulary(pattern, sites, session,
                                             tmp_path_factory):
    """The regression net for 'works for all payers'.

    One shape per case: drive the real navigator with no LLM and require that
    it comes back with the *correct* drug list and never with the decoy that
    sits beside it.
    """
    runner, expected_for, why = PATTERNS[pattern]
    site = sites[pattern]
    nav = _navigator(session, tmp_path_factory)

    outcome = runner(nav, site)
    assert outcome.success, f"{pattern} ({why}) failed:\n" + "\n".join(
        outcome.transcript)

    credible = [d for d in outcome.docs if d.score >= MIN_FORMULARY_SCORE]
    assert credible, f"{pattern}: no document cleared the drug-list bar"
    found = {d.url for d in credible}

    for path in expected_for(site):
        assert any(url.endswith(path) for url in found), (
            f"{pattern} ({why}) missed {path}; found {sorted(found)}")

    # The decoys are the point of the exercise: a claim form, a provider
    # directory, a prior-authorization sheet. Reaching a document is only
    # correct if the wrong document was left alone.
    for decoy in site.truth["decoys"]:
        assert not any(url.endswith(decoy) for url in found), (
            f"{pattern} ({why}) treated the decoy {decoy} as a drug list")


def test_cascade_is_completed_control_by_control(sites, session, tmp_path_factory):
    """The Aetna shape specifically: all four dependent selects get answered.

    The old single-action navigator filled the one select whose label it
    recognised and then pressed submit forever. The recorded steps have to show
    four selects, in cascade order, before the click.
    """
    site = sites["cascade"]
    nav = _navigator(session, tmp_path_factory)
    result = nav.run("drug_guide_docs", site.base + site.truth["start"], CONTEXT)

    assert result.success, result.transcript
    assert result.used_llm is False

    selects = [s for s in result.steps_taken if s.kind == "select"]
    assert [s.selector for s in selects] == ["#plantype", "#state", "#county",
                                             "#planname"], result.transcript
    kinds = [s.kind for s in result.steps_taken]
    assert kinds[-1] == "click"                       # submitted last, not first


def test_cascade_follows_the_context_instead_of_the_first_option(
        sites, session, tmp_path_factory):
    """Given a state and county, the cascade goes there, not to option one."""
    site = sites["cascade"]
    nav = _navigator(session, tmp_path_factory)
    context = {**CONTEXT, **site.truth["texas_context"]}
    result = nav.run("drug_guide_docs", site.base + site.truth["start"], context)

    assert result.success, result.transcript
    urls = {d.url for d in result.status.docs if d.score >= MIN_FORMULARY_SCORE}
    assert any(u.endswith(site.truth["texas_doc"]) for u in urls), sorted(urls)
    assert not any(u.endswith(site.truth["default_doc"]) for u in urls)


def test_sweep_collects_more_than_the_first_plan_type(sites, session,
                                                      tmp_path_factory):
    """One pass down a cascade returns ONE plan type's formularies.

    Aetna publishes a different document set behind each plan type, so stopping
    at the first option silently returns a fraction of the payer's drug lists.
    The sweep has to come back with documents from more than one of them.
    """
    site = sites["cascade"]
    nav = _navigator(session, tmp_path_factory)

    status = nav.sweep_options("drug_guide_docs",
                               site.base + site.truth["start"], CONTEXT)

    assert status.satisfied, nav.sweep_transcript
    urls = {d.url for d in status.docs if d.score >= MIN_FORMULARY_SCORE}
    assert len(urls) >= 2, sorted(urls)

    hit_types = {plan_type
                 for plan_type, paths in site.truth["by_plan_type"].items()
                 if any(url.endswith(path) for path in paths for url in urls)}
    assert len(hit_types) >= 2, (
        f"the sweep only reached {sorted(hit_types)} of {sorted(CASCADE)}; "
        f"documents: {sorted(urls)}\n" + "\n".join(nav.sweep_transcript))

    # and still no decoy
    for decoy in site.truth["decoys"]:
        assert not any(url.endswith(decoy) for url in urls)


def test_year_radio_switches_the_document_set(sites, session, tmp_path_factory):
    """The plan-year radio is answered from context, so 2025 gives 2025 PDFs."""
    site = sites["year_radio"]
    nav = _navigator(session, tmp_path_factory)
    result = nav.run("drug_guide_docs", site.base + site.truth["start"],
                     {"zip": ZIP, "year": "2025"})

    assert result.success, result.transcript
    urls = {d.url for d in result.status.docs if d.score >= MIN_FORMULARY_SCORE}
    assert urls
    assert all("-2025-" in url for url in urls), sorted(urls)
    expected = site.truth["formularies"][f"{site.truth['default_type']}|2025"]
    assert any(url.endswith(expected) for url in urls), sorted(urls)


def test_every_pattern_is_covered(sites):
    """A new fixture site without a test entry is a hole in the net."""
    assert set(PATTERNS) == set(BUILDERS) == set(sites)
