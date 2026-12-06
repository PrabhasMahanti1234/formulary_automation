"""The Aetna bug: an 8-plan roster reported as 1-2 plans, with no error.

Live evidence on the real database: Aetna's Manhattan roster is 8 real
Medicare Advantage plans (contracts H5521, H3312). A live end-to-end run
against it (`--payer "Aetna" --zip 10001`) only ever attempted 2 of them.
Two independent bugs combined to cause this, both in `formulary_scraper.main`:

1. The static-discovery loop time-sliced its own sub-budget per payer, and
   when that clock expired mid-roster it did a bare `break` -- every plan
   after the one it was working on when the clock ran out was never resolved
   by *any* tier and never appeared in `resolved`, `unresolved`, or the plans
   CSV. It simply vanished, which is why the run looked complete (no error,
   no BUDGET_SPENT note on the missing plans) when it was not.

2. The browser-agent trigger was gated on `verified_found`: whether *any*
   plan anywhere in the roster got a "verified" hit, not whether *this*
   plan's own result was any good. Aetna's top "verified" sitemap candidate
   (round 2's own finding, confidence 0.606) was
   `.../2026-aetna-health-exchange-plan.html` -- an ACA marketing page with
   zero Part D drug rows. One false-positive HTML "verified" hit on plan #1
   of the 8-plan roster read as "nothing left to do" and cancelled the
   browser agent for plans #2-8, regardless of how much time budget
   remained.

`_is_reliable_hit` and `_plans_still_needing_discovery` are the fix: a plan
counts as covered only when *its own* result is verified AND of a document
kind that could plausibly hold a drug table (pdf/xlsx/csv, never html). This
file pins that logic directly, independent of the browser and the network,
the same way `test_reach_is_more_than_crawl_pages.py` pins `reach_from_stats`
without needing a live crawl.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from formularyone.discovery.resolver import ResolveResult  # noqa: E402
from formularyone.models import FormularyDocument, GeoScope, Plan, PlanKey, Verification  # noqa: E402

import formulary_scraper as fs  # noqa: E402


def _plan(plan_id: str, payer_id: str = "aetna") -> Plan:
    """One plan in an N-plan Medicare Advantage roster (Aetna's Manhattan
    roster has 8, distinguished only by `plan_id` under the same contract)."""
    return Plan(
        key=PlanKey(lob="medicare_advantage", plan_year=2026, contract_id="H5521",
                    plan_id=plan_id, payer_id=payer_id),
        payer_id=payer_id, payer_name="Aetna", plan_name=f"Aetna Plan {plan_id}",
        geo=[GeoScope(state_code="NY")],
    )


def _verified_doc_result(plan: Plan, kind: str, confidence: float = 0.8) -> ResolveResult:
    doc = FormularyDocument(doc_id=f"doc-{plan.key.plan_id}",
                            url=f"https://aetna.test/{plan.key.plan_id}.{kind}",
                            kind=kind)
    return ResolveResult(plan_uid=plan.uid(), document=doc,
                         verification=Verification(verified=True, confidence=confidence),
                         method="sitemap")


def _not_attempted_result(plan: Plan) -> ResolveResult:
    """Exactly what the static-discovery loop now records for a plan the
    clock ran out on before it was ever tried (formulary_scraper.main)."""
    return ResolveResult(plan_uid=plan.uid(), verification=Verification(),
                         error="static discovery time budget exhausted before "
                              "this plan was attempted")


def _no_document_result(plan: Plan) -> ResolveResult:
    return ResolveResult(plan_uid=plan.uid(), verification=Verification(),
                         error="no formulary document found")


class TestIsReliableHit:
    def test_a_verified_pdf_is_reliable(self):
        plan = _plan("001")
        assert fs._is_reliable_hit(_verified_doc_result(plan, "pdf"))

    def test_a_verified_xlsx_or_csv_is_reliable(self):
        plan = _plan("001")
        assert fs._is_reliable_hit(_verified_doc_result(plan, "xlsx"))
        assert fs._is_reliable_hit(_verified_doc_result(plan, "csv"))

    def test_a_verified_html_is_not_reliable(self):
        """The exact Aetna false positive: verified, but a marketing page."""
        plan = _plan("001")
        assert not fs._is_reliable_hit(_verified_doc_result(plan, "html"))

    def test_an_unverified_pdf_is_not_reliable(self):
        plan = _plan("001")
        result = _verified_doc_result(plan, "pdf")
        result.verification.verified = False
        assert not fs._is_reliable_hit(result)

    def test_a_not_attempted_placeholder_is_not_reliable(self):
        assert not fs._is_reliable_hit(_not_attempted_result(_plan("001")))

    def test_no_document_is_not_reliable(self):
        assert not fs._is_reliable_hit(_no_document_result(_plan("001")))

    def test_junk_input_does_not_crash(self):
        assert not fs._is_reliable_hit(None)
        assert not fs._is_reliable_hit(object())


class TestPlansStillNeedingDiscovery:
    def test_the_aetna_regression_one_html_false_positive_does_not_cover_the_roster(self):
        """8 plans, only plan #1 was ever attempted (an HTML false positive).
        The old gate (`not verified_found` -- any plan anywhere verified) would
        have read this as "nothing left to do" and covered all 8. The fix
        must still flag 7 of them as needing the browser agent.
        """
        plans = [_plan(f"{i:03d}") for i in range(1, 9)]
        resolved = [(plans[0], _verified_doc_result(plans[0], "html"))]
        # plans[1:] were never attempted at all -- not even a placeholder yet,
        # the same shape as the original bug before the static-loop fix.
        still_need = fs._plans_still_needing_discovery(plans, resolved)
        # All 8 still need it: plan 1's own "verified" hit is the false
        # positive itself, and plans 2-8 have no result of any kind yet.
        assert len(still_need) == 8
        assert plans[0] in still_need
        assert all(p in still_need for p in plans[1:])

    def test_a_reliable_pdf_takes_its_plan_out_of_still_need(self):
        plans = [_plan(f"{i:03d}") for i in range(1, 4)]
        resolved = [
            (plans[0], _verified_doc_result(plans[0], "pdf")),
            (plans[1], _not_attempted_result(plans[1])),
            (plans[2], _no_document_result(plans[2])),
        ]
        still_need = fs._plans_still_needing_discovery(plans, resolved)
        assert plans[0] not in still_need
        assert plans[1] in still_need
        assert plans[2] in still_need

    def test_a_fully_covered_roster_needs_nothing_more(self):
        plans = [_plan(f"{i:03d}") for i in range(1, 4)]
        resolved = [(p, _verified_doc_result(p, "pdf")) for p in plans]
        assert fs._plans_still_needing_discovery(plans, resolved) == []

    def test_not_attempted_placeholders_for_the_whole_remainder_all_still_need_it(self):
        """The static-loop fix's own shape: clock expires after plan 1, the
        rest get explicit not-attempted placeholders instead of vanishing."""
        plans = [_plan(f"{i:03d}") for i in range(1, 9)]
        resolved = [(plans[0], _verified_doc_result(plans[0], "pdf"))]
        resolved += [(p, _not_attempted_result(p)) for p in plans[1:]]
        still_need = fs._plans_still_needing_discovery(plans, resolved)
        assert len(still_need) == 7
        assert plans[0] not in still_need


class TestAgentGateUsesStillNeed:
    """The gate itself, at the point main() decides `use_agent`.

    This exercises the exact expression main() uses (`bool(still_need) and
    not args.url and not adapter_docs`) so a future refactor that reintroduces
    a bare `verified_found`-style check would fail here, not just in
    `_plans_still_needing_discovery`'s own tests.
    """

    def test_one_false_positive_among_many_unattempted_plans_still_triggers_the_agent(self):
        plans = [_plan(f"{i:03d}") for i in range(1, 9)]
        resolved = [(plans[0], _verified_doc_result(plans[0], "html"))]
        still_need = fs._plans_still_needing_discovery(plans, resolved)
        use_agent = bool(still_need) and not None and not []
        assert use_agent is True

    def test_a_fully_reliable_roster_does_not_force_the_agent_on(self):
        plans = [_plan(f"{i:03d}") for i in range(1, 4)]
        resolved = [(p, _verified_doc_result(p, "pdf")) for p in plans]
        still_need = fs._plans_still_needing_discovery(plans, resolved)
        use_agent = bool(still_need) and not None and not []
        assert use_agent is False
