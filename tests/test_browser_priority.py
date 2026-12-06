"""Give the budget to the channel that can actually win.

Real evidence from a live 55-payer sweep: UnitedHealthcare, Elevance, Centene,
Kaiser, Clover, SCAN and Allwell all reported BUDGET_SPENT at a 90s deadline,
then succeeded via the browser agent at 600s. Splitting the discovery budget
50/50 between static tiers (sitemap/site_crawl/web_search) and the browser
agent wastes half of a short run on tiers known, for these payers, to find
nothing at all.

Revised 2026-09-10. Two of those seven were misdiagnosed, because the sweep
that produced the original evidence was run against seeds that were dead: a
payer whose seeds 404 looks exactly like a payer whose static tiers cannot
find anything. With live-verified seeds, Kaiser and Clover both turn out to
be reachable statically, so flagging them only starves tiers that work:

* Clover's `cloverhealth.com/members/formulary` is genuinely server-rendered
  and carries real document hrefs.
* Kaiser's "JS gate" was a missing path segment, not JavaScript. The bare
  `/health-wellness/drug-formulary` serves unresolved Angular placeholders
  (literally `{{aocRegion}}`), which is what made it look hopeless;
  `/<region>/health-wellness/drug-formulary` is fully server-rendered.

The flag was always documented as "a hint earned by evidence, not a permanent
classification". This is that hint being re-earned, so the test now guards
both directions.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from formulary_scraper import static_discovery_fraction  # noqa: E402
from formularyone.discovery.registry import PayerRecipe, get_registry  # noqa: E402


class TestStaticDiscoveryFraction:
    def test_default_is_half(self):
        payer = PayerRecipe(payer_id="x", name="X")
        assert static_discovery_fraction(payer) == 0.5

    def test_browser_priority_shrinks_it_sharply(self):
        payer = PayerRecipe(payer_id="x", name="X", browser_priority=True)
        fraction = static_discovery_fraction(payer)
        assert fraction < 0.5
        assert fraction > 0.0, "must not be zero -- cheap tiers still deserve a try"

    def test_a_recipe_missing_the_attribute_entirely_falls_back_safely(self):
        """getattr(..., False) must not raise for a bare/mocked object."""
        class NoAttr:
            pass
        assert static_discovery_fraction(NoAttr()) == 0.5


class TestRealConfigCarriesTheFlag:
    """Guards against the yaml flags or the loader silently regressing."""

    EVIDENCE_BACKED = ["unitedhealthcare", "elevance", "centene", "scan",
                      "allwell"]

    #: Flagged on the original sweep, then cleared by live seed verification
    #: on 2026-09-10 -- see this module's docstring. Listed explicitly rather
    #: than merely dropped, so that re-adding the flag has to be a decision
    #: someone makes on purpose against fresh evidence.
    SUPERSEDED = ["kaiser", "clover"]

    def test_every_evidence_backed_payer_is_flagged(self):
        registry = get_registry(refresh=True)
        missing = [pid for pid in self.EVIDENCE_BACKED
                  if not (registry.get(pid) and registry.get(pid).browser_priority)]
        assert not missing, f"lost browser_priority for: {missing}"

    def test_payers_with_a_server_rendered_page_are_no_longer_flagged(self):
        """The other direction: a hint that stops being true must come off.

        Both of these were flagged from a sweep run against dead seeds, where
        "the static tiers find nothing" was indistinguishable from "the seeds
        404". Now that a server-rendered page is known for each, leaving the
        flag on would hand 85% of the budget to a browser neither needs.
        """
        registry = get_registry(refresh=True)
        still_flagged = [pid for pid in self.SUPERSEDED
                        if registry.get(pid) and registry.get(pid).browser_priority]
        assert not still_flagged, (
            f"browser_priority is back on {still_flagged}; the 2026-09-10 "
            f"seed audit found each of these has a server-rendered drug-list "
            f"page, so the static tiers are not hopeless for them")

    def test_the_two_lists_do_not_overlap(self):
        assert not set(self.EVIDENCE_BACKED) & set(self.SUPERSEDED)

    def test_a_payer_with_a_working_adapter_is_not_flagged(self):
        """Humana and Aetna have real adapters -- they don't need this hint,
        and flagging them would only starve tiers that already work for them."""
        registry = get_registry(refresh=True)
        for pid in ("humana", "aetna"):
            recipe = registry.get(pid)
            assert recipe is not None
            assert not recipe.browser_priority, pid

    def test_flag_defaults_false_for_an_unconfigured_field(self):
        registry = get_registry(refresh=True)
        # Spot check a handful of ordinary payers to make sure the default
        # didn't flip (e.g. via a bad `defaults:` block in payers.yaml).
        for pid in ("cdphp", "mvp", "excellus"):
            recipe = registry.get(pid)
            if recipe is not None:
                assert recipe.browser_priority is False, pid
