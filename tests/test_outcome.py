"""The status taxonomy: does a run describe itself correctly?

Each test here corresponds to a row that was previously reported as either
"NOT_WORKING" or "TIMEOUT" in a 55-payer sweep, and each one now has to come
back with a cause an operator can act on.
"""
from __future__ import annotations

from formularyone.botwall import BotWall
from formularyone.outcome import EXIT_CODES, Status, classify


class TestSuccess:
    def test_urls_and_rows_is_working(self):
        o = classify(urls=3, rows=5446, plans=3, plans_resolved=3)
        assert o.status == Status.WORKING
        assert o.exit_code == 0 and o.expected

    def test_some_plans_resolved_is_partial(self):
        o = classify(urls=2, rows=900, plans=10, plans_resolved=2)
        assert o.status == Status.PARTIAL
        assert "2 of 10" in o.reason
        assert o.exit_code == 0

    def test_urls_only_when_drugs_were_not_wanted(self):
        o = classify(urls=80, rows=0, want_drugs=False)
        assert o.status == Status.URL_ONLY
        assert o.exit_code == 0

    def test_success_survives_a_wall_hit_along_the_way(self):
        """A wall on one channel must not downgrade a run that got the answer."""
        o = classify(urls=1, rows=1984,
                     botwalls=[BotWall("Akamai", 0.9, "test")])
        assert o.status == Status.WORKING


class TestCorrectAnswersThatLookLikeFailures:
    def test_not_in_area_is_its_own_status(self):
        o = classify(urls=0, rows=0, not_in_area=True)
        assert o.status == Status.NOT_IN_AREA
        assert o.expected, "a regional payer outside its area is not a defect"
        assert o.exit_code == EXIT_CODES[Status.NOT_IN_AREA]

    def test_not_in_area_beats_a_wall(self):
        """Nothing to find here -- the wall is irrelevant."""
        o = classify(not_in_area=True, botwalls=[BotWall("Cloudflare", 0.95, "t")])
        assert o.status == Status.NOT_IN_AREA


class TestFailures:
    def test_a_wall_is_reported_as_blocked_not_as_missing(self):
        o = classify(urls=0, rows=0,
                     botwalls=[BotWall("Cloudflare", 0.95, "challenge")])
        assert o.status == Status.BLOCKED
        assert "Cloudflare" in o.reason
        assert o.exit_code != EXIT_CODES[Status.NO_DOCUMENT]

    def test_blocked_beats_no_document(self):
        """The block is *why* there was no document; say the cause."""
        o = classify(urls=0, rows=0, botwalls=[BotWall("DataDome", 0.9, "t")])
        assert o.status == Status.BLOCKED

    def test_document_found_but_unparsed(self):
        o = classify(urls=1, rows=0, want_drugs=True)
        assert o.status == Status.NO_DRUG_DATA

    def test_qa_rejection_is_distinct_from_a_parse_failure(self):
        o = classify(urls=1, rows=0, qa_failed=1)
        assert o.status == Status.QA_FAILED

    def test_qa_rejection_survives_every_candidate_being_scrubbed_to_zero(self):
        """The Capital Blue Cross regression, live-verified 2026-09-15: 25
        plans all matched the same stale marketing page; `scrub_unreliable_urls`
        correctly rejected all 25 (a rejected row's URL is cleared), so `urls`
        drops to 0 -- and the old gate (`urls and qa_failed`) then read that as
        indistinguishable from a payer whose site produced no candidate AT
        ALL, printing NO_DOCUMENT two lines under a summary that had just said
        "formulary docs found : 25". `qa_failed` alone must be enough: a run
        that found 25 candidates and rejected all 25 is not the same as a run
        that found nothing, and needs a different next step (open the
        rejected URL and see why) than NO_DOCUMENT's ("try --website")."""
        o = classify(urls=0, rows=0, plans=25, qa_failed=25, want_drugs=False)
        assert o.status == Status.QA_FAILED
        assert o.status != Status.NO_DOCUMENT
        assert "25" in o.reason

    def test_qa_failed_is_not_silently_expected(self):
        o = classify(urls=0, rows=0, qa_failed=3)
        assert not o.expected, "a run where every candidate was rejected is a defect to look at"

    def test_missing_browser_is_named(self):
        o = classify(urls=0, rows=0, browser_missing=True)
        assert o.status == Status.NO_BROWSER
        assert "--install-browser" in o.next_step

    def test_budget_spent_is_not_the_same_as_no_document(self):
        o = classify(urls=0, rows=0, budget_spent=True)
        assert o.status == Status.BUDGET_SPENT
        assert "--deadline" in o.next_step

    def test_nothing_at_all_is_no_document(self):
        o = classify(urls=0, rows=0)
        assert o.status == Status.NO_DOCUMENT
        assert not o.expected

    def test_error_is_reported_when_nothing_else_explains_it(self):
        o = classify(urls=0, rows=0, error="ValueError: boom")
        assert o.status == Status.ERROR
        assert o.exit_code == 2


class TestPresentation:
    def test_every_status_has_an_exit_code(self):
        for name in dir(Status):
            if name.startswith("_"):
                continue
            value = getattr(Status, name)
            if isinstance(value, str):
                assert value in EXIT_CODES, f"{value} has no exit code"

    def test_exit_codes_are_distinct_per_failure(self):
        failures = {v for k, v in EXIT_CODES.items() if v != 0}
        assert len(failures) == len([v for v in EXIT_CODES.values() if v != 0])

    def test_lines_and_dict_round_trip(self):
        o = classify(urls=1, rows=10, elapsed=42.5)
        assert o.lines()[0].startswith(Status.WORKING)
        d = o.as_dict()
        assert d["status"] == Status.WORKING
        assert d["elapsed_s"] == 42.5
        assert d["exit_code"] == 0
