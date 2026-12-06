"""What actually happened on this run, said precisely.

The previous sweep reported 55 payers as 4 working / 11 not working / 40 timed
out. That summary is not wrong so much as unusable: it puts "this payer sells
no plans in the ZIP you gave" in the same bucket as "we could not parse the
PDF" and both in the same bucket as "Akamai refused us", and those three
demand completely different responses -- change the ZIP, fix the parser, add
an adapter. A single pass/fail bit cannot carry that, so no amount of staring
at the numbers tells you what to work on next.

So the run classifies itself. Each outcome names a cause, carries the evidence
that decided it, and maps to a distinct exit code that a shell harness can
branch on. The ordering in :func:`classify` is deliberate -- most specific
cause first -- because a run can be several things at once and the *earliest
* explanation is the actionable one: a blocked payer that also produced no
document is a blocked payer, and telling the operator "no document found"
would send them to fix the wrong thing.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, List, Optional

__all__ = ["Outcome", "Status", "classify", "EXIT_CODES"]


class Status:
    """The vocabulary. Strings, so they land in CSV and JSON unchanged."""
    WORKING = "WORKING"                # formulary URL(s) and drug rows
    URL_ONLY = "URL_ONLY"              # URL found, drug rows not requested/parsed
    PARTIAL = "PARTIAL"                # some plans resolved, others did not
    GOVERNMENT_DATA = "GOVERNMENT_DATA"  # payer site gave nothing; CMS's filing did
    NO_DRUG_DATA = "NO_DRUG_DATA"      # document found, extraction produced nothing
    QA_FAILED = "QA_FAILED"            # a candidate was rejected -- either its drug
                                       # rows failed extraction QA, or the document
                                       # itself was the wrong page (a landing/
                                       # marketing page, not that year's formulary)
    NOT_IN_AREA = "NOT_IN_AREA"        # payer does not sell here -- nothing to find
    DEFUNCT = "DEFUNCT"                # payer no longer sells plans anywhere
    NOT_APPLICABLE = "NOT_APPLICABLE"  # this entity has no Part D/MA formulary,
                                       # ever, in any ZIP -- structural, not
                                       # geographic (dental/vision/TPA/etc.)
    BLOCKED = "BLOCKED"                # bot mitigation refused us
    NO_BROWSER = "NO_BROWSER"          # Chromium missing; JS-gated payers unreachable
    NO_DOCUMENT = "NO_DOCUMENT"        # site reached, no drug list located
    BUDGET_SPENT = "BUDGET_SPENT"      # ran out of time; partial results written
    ERROR = "ERROR"                    # unexpected failure


# Distinct exit codes let a batch harness separate "fix this" from "expected".
EXIT_CODES = {
    Status.WORKING: 0,
    Status.URL_ONLY: 0,
    Status.PARTIAL: 0,
    Status.GOVERNMENT_DATA: 0,
    Status.NO_DRUG_DATA: 3,
    Status.QA_FAILED: 4,
    Status.NOT_IN_AREA: 5,
    Status.BLOCKED: 6,
    Status.NO_BROWSER: 7,
    Status.NO_DOCUMENT: 8,
    Status.BUDGET_SPENT: 9,
    Status.DEFUNCT: 10,
    Status.NOT_APPLICABLE: 11,
    Status.ERROR: 2,
}

# Statuses that mean "the software did its job"; anything else is a defect or
# an environment problem worth a human's attention.
EXPECTED = frozenset({Status.WORKING, Status.URL_ONLY, Status.PARTIAL,
                      Status.GOVERNMENT_DATA, Status.NOT_IN_AREA,
                      Status.DEFUNCT, Status.NOT_APPLICABLE})

_HEADLINE = {
    Status.WORKING: "Found the formulary and the drug data.",
    Status.URL_ONLY: "Found the formulary URL (drug extraction was not requested).",
    Status.PARTIAL: "Found formularies for some plans but not all.",
    Status.GOVERNMENT_DATA: "The payer's own site gave nothing, so this came "
                            "from CMS's filing instead.",
    Status.NO_DRUG_DATA: "Found a document, but no drug rows could be read from it.",
    Status.QA_FAILED: "Found a candidate document, but it was rejected -- "
                      "either its drug rows failed the quality checks, or the "
                      "document itself was the wrong page.",
    Status.NOT_IN_AREA: "This payer does not offer plans in this area.",
    Status.DEFUNCT: "This payer no longer sells health plans.",
    Status.NOT_APPLICABLE: "This entity has no Medicare Part D/MA drug "
                           "formulary -- it is not a Medicare health plan "
                           "(dental, vision, supplement, TPA, or similar).",
    Status.BLOCKED: "The payer's site refused every request we made to it.",
    Status.NO_BROWSER: "Chromium is not installed, and this payer needs it.",
    Status.NO_DOCUMENT: "Reached the site but found no drug list on it.",
    Status.BUDGET_SPENT: "Ran out of time; whatever was found has been written.",
    Status.ERROR: "The run failed unexpectedly.",
}

_NEXT_STEP = {
    Status.GOVERNMENT_DATA: "Nothing to fix -- the drug rows are real and come "
                            "from CMS's own monthly filing. Chase the payer's "
                            "own document only if you need its exact wording.",
    Status.DEFUNCT: "Nothing to fix. Remove this payer from the sweep, or "
                    "leave it flagged so it stops reading as a failure.",
    Status.NOT_APPLICABLE: "Nothing to fix. This line of business does not "
                           "carry a Part D/MA formulary in any ZIP; remove "
                           "it from Medicare sweeps or reclassify it.",
    Status.NO_DRUG_DATA: "Re-run with --diagnose, or open the URL in the output "
                         "to see whether it is a real drug list.",
    Status.QA_FAILED: "The rows are in the output with extract_status set; "
                      "check the QA notes to see which rule rejected them.",
    Status.NOT_IN_AREA: "Use a ZIP inside the payer's service area, or pass "
                        "--ignore-service-area to search anyway.",
    Status.BLOCKED: "A payer API adapter is the reliable fix for this site; "
                    "--show-browser sometimes gets through interactively.",
    Status.NO_BROWSER: "Re-run once with --install-browser.",
    Status.NO_DOCUMENT: "Try --website with the payer's drug-list page, or "
                        "pass the URL directly with --url.",
    Status.BUDGET_SPENT: "Raise --deadline, or narrow the run with --max-plans.",
}


@dataclass
class Outcome:
    status: str
    reason: str = ""
    evidence: List[str] = field(default_factory=list)
    urls: int = 0
    rows: int = 0
    plans: int = 0
    gov_plans: int = 0
    elapsed: float = 0.0

    @property
    def exit_code(self) -> int:
        return EXIT_CODES.get(self.status, 2)

    @property
    def expected(self) -> bool:
        return self.status in EXPECTED

    @property
    def headline(self) -> str:
        return _HEADLINE.get(self.status, self.status)

    @property
    def next_step(self) -> str:
        return _NEXT_STEP.get(self.status, "")

    def lines(self) -> List[str]:
        out = [f"{self.status}: {self.headline}"]
        if self.reason:
            out.append(self.reason)
        out.extend(self.evidence)
        if self.next_step:
            out.append(f"Next: {self.next_step}")
        return out

    def as_dict(self) -> dict:
        return {"status": self.status, "headline": self.headline,
                "reason": self.reason, "evidence": list(self.evidence),
                "urls": self.urls, "rows": self.rows, "plans": self.plans,
                "gov_plans": self.gov_plans,
                "elapsed_s": round(self.elapsed, 1),
                "exit_code": self.exit_code}


def classify(*, urls: int = 0, rows: int = 0, plans: int = 0,
             plans_resolved: int = 0, want_drugs: bool = True,
             not_in_area: bool = False, defunct: bool = False,
             gov_plans: int = 0, browser_missing: bool = False,
             pages_reached: int = 0,
             botwalls: Optional[List[Any]] = None,
             budget_spent: bool = False, qa_failed: int = 0,
             error: Optional[str] = None, elapsed: float = 0.0,
             evidence: Optional[List[str]] = None) -> Outcome:
    """Turn the facts of a run into one honest verdict.

    Order is the whole design. Success is checked before every failure mode so
    a run that got the answer is never downgraded by a wall it hit along the
    way; ``not_in_area`` comes next because it is a correct answer wearing a
    failure's clothes; and blocking outranks "no document" because the block
    is *why* there was no document.
    """
    ev = list(evidence or [])
    walls = [w for w in (botwalls or []) if w]

    def out(status: str, reason: str = "") -> Outcome:
        return Outcome(status=status, reason=reason, evidence=ev, urls=urls,
                       rows=rows, plans=plans, gov_plans=gov_plans,
                       elapsed=elapsed)

    # -- success, in decreasing completeness --------------------------------
    if urls and rows:
        if plans and plans_resolved and plans_resolved < plans:
            return out(Status.PARTIAL,
                       f"{plans_resolved} of {plans} plans resolved; "
                       f"{urls} document(s), {rows:,} drug rows.")
        return out(Status.WORKING,
                   f"{urls} document(s), {rows:,} drug rows.")
    if urls and not want_drugs:
        return out(Status.URL_ONLY, f"{urls} document URL(s).")

    # -- correct answers that look like failures ----------------------------
    if defunct:
        return out(Status.DEFUNCT)
    if not_in_area:
        return out(Status.NOT_IN_AREA)

    # The government path is a success, not a consolation prize: the drug rows
    # are the same drug-level data the payer's own PDF carries, filed with CMS
    # and republished monthly. It is checked before every failure mode below
    # so that a wall the run hit on the way -- which is usually *why* the
    # fallback ran at all -- cannot downgrade a run that got the answer.
    if gov_plans and rows:
        return out(Status.GOVERNMENT_DATA,
                   f"{gov_plans} plan(s) served from CMS's own filing; "
                   f"{rows:,} drug rows. The payer's own site yielded nothing.")

    # -- genuine failures, most specific cause first ------------------------
    # `urls and qa_failed` used to gate this -- so a run where EVERY
    # candidate got rejected (urls drops to 0, since a rejected candidate's
    # URL is cleared) fell straight through to NO_DOCUMENT despite having
    # direct, specific evidence of what happened and why. Live-verified
    # 2026-09-15: Capital Blue Cross found a real page for all 25 plans,
    # `scrub_unreliable_urls` correctly identified it as a stale marketing
    # page (not that year's formulary) and rejected all 25, and the run
    # reported NO_DOCUMENT -- indistinguishable from a payer whose site
    # produced no candidate at all, even though this one is much more
    # specific and much more actionable ("open this URL and see why it was
    # rejected" vs. "nothing was ever found"). `qa_failed` alone is enough.
    if qa_failed:
        return out(Status.QA_FAILED,
                   f"{urls} document(s) usable; {qa_failed} candidate(s) "
                   f"rejected (wrong page, or rows that failed extraction QA).")
    if urls and want_drugs:
        return out(Status.NO_DRUG_DATA,
                   f"{urls} document(s) found but nothing parsed out of them.")
    # A bot wall is only the explanation if it actually kept us out.
    #
    # This used to fire on *any* wall seen anywhere in the run, and that was
    # wrong in both directions. A live re-check of the twelve payers reported
    # BLOCKED across two sweeps found that **none of them were bot-blocked**:
    # every site served real content to an ordinary fetch. What produced the
    # verdict was a single refusing response somewhere -- in Medica's case one
    # PDF asset returning 403 while medica.com itself served fine -- being
    # generalised to the whole run.
    #
    # The damage is not just a wrong label. BLOCKED is checked ahead of
    # `budget_spent` and NO_DOCUMENT, so an incidental 403 also *masked* the
    # real cause, and its next-step text sends an operator off to build an API
    # adapter for a site that would have answered a plain GET.
    #
    # So: if the crawler fetched pages from the payer's site, we were not
    # refused, whatever one asset did. The wall stays in the evidence list,
    # but the verdict falls through to whatever actually went wrong.
    if walls and not pages_reached:
        vendors = sorted({getattr(w, "vendor", str(w)) for w in walls})
        return out(Status.BLOCKED, "Refused by " + ", ".join(vendors)
                   + "; no page on this payer's site could be fetched.")
    if browser_missing:
        return out(Status.NO_BROWSER)
    if budget_spent:
        return out(Status.BUDGET_SPENT)
    if error:
        return out(Status.ERROR, error)
    return out(Status.NO_DOCUMENT)
