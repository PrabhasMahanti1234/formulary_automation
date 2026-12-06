"""The printed summary and the printed verdict must always agree.

Live-verified 2026-09-15 against the real Capital Blue Cross site:
25 plans, one seed, one page (`.../enhanced-zero-dollar-drug-list-july`,
a stale $0-drug promotional page, not that year's comprehensive formulary).
The run printed:

    formulary docs found : 25
    ...
    NO_DOCUMENT: Reached the site but found no drug list on it.

Both lines were individually defensible -- 25 candidates were found before
`scrub_unreliable_urls` ran, and 0 survived it -- but printing the PRE-scrub
count in the summary and basing the verdict on the POST-scrub count made the
tool look like it was contradicting itself two lines apart. `formula_scraper
.main` now computes `site_hits`/`rejected` once, before the summary is
printed, and uses that same post-scrub reality for both the "formulary docs
found" line and the `classify()` call that follows it -- this file pins the
two pieces that make that possible: `split_hits` correctly reports zero site
hits once every candidate is scrubbed, and `classify` turns that same
(urls=0, qa_failed=N) shape into QA_FAILED, not NO_DOCUMENT (see
`tests/test_outcome.py` for the classify-level pin; this file is the
scrub -> split_hits -> classify chain as a whole).
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from formulary_scraper import scrub_unreliable_urls, split_hits  # noqa: E402
from formularyone.outcome import Status, classify  # noqa: E402


def _capital_blue_cross_shape(n_plans: int = 25):
    """25 plans, all matching the same stale marketing-page URL -- the exact
    live shape, before `scrub_unreliable_urls` has run on it."""
    return [{
        "payer_name": "Capital Blue Cross", "plan_name": f"Plan {i}",
        "formulary_url": "https://www.capbluecross.com/wps/portal/cap/home/"
                         "find/drug/enhanced-zero-dollar-drug-list-july",
        "url_confidence": 0.61, "url_method": "sibling_document",
        "verified": True, "drug_record_count": 0,
        "document_sha256": "deadbeef", "document_kind": "html",
    } for i in range(n_plans)]


class TestTheCapitalBlueCrossRegression:
    def test_a_fully_scrubbed_roster_has_zero_site_hits(self):
        rows = _capital_blue_cross_shape()
        scrub_unreliable_urls(rows)
        site_hits, gov_hits = split_hits(rows)
        assert site_hits == []
        assert gov_hits == []

    def test_the_rejected_count_matches_the_original_candidate_count(self):
        rows = _capital_blue_cross_shape()
        scrub_unreliable_urls(rows)
        rejected = [r for r in rows if r.get("extract_status", "").startswith("rejected")]
        assert len(rejected) == 25

    def test_the_resulting_verdict_is_qa_failed_not_no_document(self):
        """The end-to-end chain main() runs: scrub -> split_hits -> classify.
        This is the exact shape that used to print "formulary docs found: 25"
        and then verdict NO_DOCUMENT -- it must now be internally consistent:
        the verdict has to explain the 25 rejected candidates, not pretend
        they were never found."""
        rows = _capital_blue_cross_shape()
        scrub_unreliable_urls(rows)
        site_hits, gov_hits = split_hits(rows)
        rejected = [r for r in rows if r.get("extract_status", "").startswith("rejected")]
        outcome = classify(urls=len(site_hits), rows=0, plans=len(rows),
                           plans_resolved=len(site_hits) + len(gov_hits),
                           gov_plans=len(gov_hits), want_drugs=False,
                           qa_failed=len(rejected))
        assert outcome.status == Status.QA_FAILED
        assert outcome.status != Status.NO_DOCUMENT
        assert "25" in outcome.reason

    def test_a_genuinely_empty_run_is_still_no_document(self):
        """The negative case: nothing was ever found (not "found and
        rejected") must still read as NO_DOCUMENT, not QA_FAILED."""
        outcome = classify(urls=0, rows=0, plans=25, qa_failed=0, want_drugs=False)
        assert outcome.status == Status.NO_DOCUMENT

    def test_a_partially_rejected_roster_still_shows_the_survivors(self):
        """Not every plan has to be wrong for the fix to matter -- a roster
        where some candidates are real and some are scrubbed should report
        the real ones as usable, not lump them in with the rejects."""
        rows = _capital_blue_cross_shape(n_plans=10)
        for row in rows[:4]:
            row["document_kind"] = "pdf"
            row["drug_record_count"] = 50  # a real, parsed formulary
        scrub_unreliable_urls(rows)
        site_hits, gov_hits = split_hits(rows)
        assert len(site_hits) == 4, "the 4 real PDFs survive; the 6 html rows are scrubbed"
        rejected = [r for r in rows if r.get("extract_status", "").startswith("rejected")]
        assert len(rejected) == 6
