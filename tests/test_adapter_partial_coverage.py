"""The Humana shape: a payer-API adapter that answers, but not for everyone.

Live evidence, 2026-09-15, against the real database: Humana's Manhattan
roster (`--payer "Humana" --zip 10001`) is 7 real CMS plans. The payer-API
adapter returned 80 documents -- but only 11 carried a contract/PBP id at
all (the other 69 are the Group Medicare table, legitimately keyed by
employer group rather than by individual CMS contract/plan id). Of those
11, only 2 of the roster's 7 plans matched (H3533-027, H3533-034). The old
gate (`not adapter_docs`) treated "the adapter found *anything*, anywhere"
as "this payer is fully handled" and cancelled the browser agent outright --
so the other 5 real plans (H5970-031, H5970-016, H3533-035, H5970-028, plus
one malformed roster row) never appeared in that run's output at all. No
error, no note -- exactly the same disappearance shape
`test_multi_plan_roster_coverage.py` pins for the sitemap/verified-HTML
tier, just one tier over: an adapter's *own* real output being read as
"nothing left to do" for plans it never actually said anything about.

`_adapter_plan_tokens` and `_plan_token` are the fix: only a document or
plan record the adapter tagged with *this* plan's own contract/PBP id
counts as covering it.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from formularyone.adapters.base import AdapterDoc, AdapterPlan  # noqa: E402
from formularyone.models import GeoScope, Plan, PlanKey  # noqa: E402

import formulary_scraper as fs  # noqa: E402


def _plan(contract: str, plan_id: str, payer_id: str = "humana") -> Plan:
    return Plan(
        key=PlanKey(lob="medicare_advantage", plan_year=2026, contract_id=contract,
                    plan_id=plan_id, payer_id=payer_id),
        payer_id=payer_id, payer_name="Humana", plan_name=f"Humana {contract}-{plan_id}",
        geo=[GeoScope(state_code="NY")],
    )


def _pdp_plan(contract: str, plan_id: str) -> Plan:
    return _plan(contract, plan_id)


class TestPlanToken:
    def test_a_plan_with_contract_and_plan_id_tokenises(self):
        assert fs._plan_token(_plan("H3533", "027")) == ("H3533", "027")

    def test_plan_id_is_zero_padded_to_three_digits(self):
        p = _plan("H3533", "027")
        p.key.plan_id = "27"
        assert fs._plan_token(p) == ("H3533", "027")

    def test_a_plan_with_no_contract_id_has_no_token(self):
        p = _plan("H3533", "027")
        p.key.contract_id = None
        assert fs._plan_token(p) is None


class TestAdapterPlanTokens:
    def test_untagged_group_medicare_docs_contribute_no_tokens(self):
        """The 69-document shape: real output, no per-plan id -- must not be
        mistaken for coverage of anything."""
        docs = [AdapterDoc(url="https://humana.test/group1.pdf", group="GRP 02"),
                AdapterDoc(url="https://humana.test/group2.pdf", group="GRP 03")]
        assert fs._adapter_plan_tokens(docs, []) == set()

    def test_tagged_docs_produce_their_own_tokens(self):
        docs = [AdapterDoc(url="https://humana.test/a.pdf", contract_id="H3533", plan_id="027"),
                AdapterDoc(url="https://humana.test/b.pdf", contract_id="H3533", plan_id="34")]
        assert fs._adapter_plan_tokens(docs, []) == {("H3533", "027"), ("H3533", "034")}

    def test_adapter_plans_contribute_tokens_too(self):
        plans = [AdapterPlan(plan_name="x", contract_id="S5884", plan_id="216")]
        assert fs._adapter_plan_tokens([], plans) == {("S5884", "216")}

    def test_a_doc_missing_either_half_of_the_id_contributes_nothing(self):
        docs = [AdapterDoc(url="https://humana.test/c.pdf", contract_id="H3533", plan_id=None),
                AdapterDoc(url="https://humana.test/d.pdf", contract_id=None, plan_id="040")]
        assert fs._adapter_plan_tokens(docs, []) == set()


class TestPartialAdapterCoverageStillNeedsTheAgent:
    def test_the_humana_regression_five_of_seven_plans_are_not_covered(self):
        """The exact live shape: 7-plan roster, adapter tags only 2 of them,
        69 untagged group docs alongside. The other 5 must still need the
        agent -- the old gate would have read `adapter_docs` truthy and
        skipped it for the whole roster."""
        roster = [
            _plan("H5970", "031"), _plan("H5970", "016"), _plan("H3533", "035"),
            _plan("H5970", "028"), _plan("H3533", "027"), _plan("H3533", "034"),
            _pdp_plan("S5884", "216"),
        ]
        adapter_docs = (
            [AdapterDoc(url=f"https://humana.test/group{i}.pdf", group=f"GRP 0{i}")
             for i in range(69)]
            + [AdapterDoc(url="https://humana.test/h3533-027.pdf",
                          contract_id="H3533", plan_id="027"),
               AdapterDoc(url="https://humana.test/h3533-034.pdf",
                          contract_id="H3533", plan_id="034")]
        )
        # Nothing came back from the static resolver in this shape (the
        # adapter ran instead) -- `resolved` is empty, so every plan starts
        # in `still_need` before adapter coverage is subtracted.
        still_need = fs._plans_still_needing_discovery(roster, [])
        tokens = fs._adapter_plan_tokens(adapter_docs, [])
        still_need = [p for p in still_need if fs._plan_token(p) not in tokens]
        assert len(still_need) == 5
        covered = {fs._plan_token(p) for p in roster} - {fs._plan_token(p) for p in still_need}
        assert covered == {("H3533", "027"), ("H3533", "034")}

    def test_full_adapter_coverage_leaves_nothing_for_the_agent(self):
        roster = [_plan("H1111", "001"), _plan("H1111", "002")]
        adapter_docs = [
            AdapterDoc(url="https://x.test/1.pdf", contract_id="H1111", plan_id="001"),
            AdapterDoc(url="https://x.test/2.pdf", contract_id="H1111", plan_id="002"),
        ]
        still_need = fs._plans_still_needing_discovery(roster, [])
        tokens = fs._adapter_plan_tokens(adapter_docs, [])
        still_need = [p for p in still_need if fs._plan_token(p) not in tokens]
        assert still_need == []

    def test_an_adapter_with_zero_tagged_output_covers_nothing(self):
        """A payer whose adapter only ever returns untagged, sitewide-style
        documents must not silently cancel the agent for a roster it never
        actually spoke to."""
        roster = [_plan("H2222", "001")]
        adapter_docs = [AdapterDoc(url="https://x.test/sitewide.pdf")]
        still_need = fs._plans_still_needing_discovery(roster, [])
        tokens = fs._adapter_plan_tokens(adapter_docs, [])
        still_need = [p for p in still_need if fs._plan_token(p) not in tokens]
        assert len(still_need) == 1
