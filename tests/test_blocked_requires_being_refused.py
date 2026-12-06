"""BLOCKED must mean "we were refused", not "a 403 happened somewhere".

Across two live re-checks, **twelve** payers reported BLOCKED by Akamai or
Cloudflare turned out not to be bot-blocked at all: Molina and EmblemHealth in
round 4, then all ten of essence, johnshopkins, martinspoint, medica, molina,
networkhealth, quartz, selecthealth, viva and emblem in round 4b. Every one
served ordinary content to a plain fetch.

The cause was a rule, not bad luck. `classify` returned BLOCKED whenever the
run had collected *any* bot wall, and a wall is recorded per response -- so one
refusing asset was generalised to the whole run. Medica is the clean example:
medica.com serves fine and only a single PDF asset returns 403.

Two harms, and the second is worse than the wrong label. BLOCKED is checked
ahead of `budget_spent` and NO_DOCUMENT, so an incidental 403 also *masked* the
real cause; and its next-step text sends an operator off to build a payer API
adapter for a site that would have answered a plain GET.

The fix is to ask whether the wall actually kept us out, using evidence the run
already had: how many pages the crawler fetched from the payer's site.
"""
from __future__ import annotations

from formularyone.outcome import Status, classify


class Wall:
    vendor = "Akamai"

    def __str__(self):
        return "Akamai"


class TestAWallOnlyExplainsARunItActuallyStopped:
    def test_a_wall_with_no_page_ever_fetched_is_blocked(self):
        """SCAN: every request to the host is refused. Genuinely blocked."""
        outcome = classify(urls=0, rows=0, botwalls=[Wall()], pages_reached=0)
        assert outcome.status == Status.BLOCKED
        assert "no page" in outcome.reason

    def test_an_incidental_wall_does_not_mask_a_spent_budget(self):
        """Medica: site browsed fine, one asset 403'd, time ran out."""
        outcome = classify(urls=0, rows=0, botwalls=[Wall()],
                          pages_reached=37, budget_spent=True)
        assert outcome.status == Status.BUDGET_SPENT

    def test_an_incidental_wall_does_not_mask_a_missing_document(self):
        outcome = classify(urls=0, rows=0, botwalls=[Wall()], pages_reached=37)
        assert outcome.status == Status.NO_DOCUMENT

    def test_the_wall_is_still_reported_as_evidence(self):
        """Downgrading the verdict must not hide what was seen."""
        outcome = classify(urls=0, rows=0, botwalls=[Wall()], pages_reached=12,
                          evidence=["1 bot wall(s): Akamai"])
        assert outcome.status != Status.BLOCKED
        assert any("Akamai" in line for line in outcome.evidence)

    def test_one_fetched_page_is_enough_to_prove_we_were_not_refused(self):
        assert classify(urls=0, rows=0, botwalls=[Wall()],
                       pages_reached=1).status != Status.BLOCKED


class TestTheOtherVerdictsStillOutrankIt:
    def test_a_successful_scrape_beats_a_wall(self):
        assert classify(urls=1, rows=50, botwalls=[Wall()],
                       pages_reached=0).status == Status.WORKING

    def test_government_data_beats_a_wall(self):
        """The fallback's whole point: refused, but CMS had the drug list."""
        outcome = classify(urls=0, rows=2212, gov_plans=3, botwalls=[Wall()],
                          pages_reached=0)
        assert outcome.status == Status.GOVERNMENT_DATA

    def test_not_in_area_beats_a_wall(self):
        assert classify(urls=0, rows=0, botwalls=[Wall()], not_in_area=True,
                       pages_reached=0).status == Status.NOT_IN_AREA

    def test_defunct_beats_a_wall(self):
        assert classify(urls=0, rows=0, botwalls=[Wall()], defunct=True,
                       pages_reached=0).status == Status.DEFUNCT


def test_the_default_is_the_conservative_one():
    """Callers that do not report page counts keep the old behaviour."""
    assert classify(urls=0, rows=0, botwalls=[Wall()]).status == Status.BLOCKED
