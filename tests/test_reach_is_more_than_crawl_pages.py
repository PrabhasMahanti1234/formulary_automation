"""The BLOCKED repair had a hole, and these tests are the hole's shape.

Round 4b established that BLOCKED must mean "every request to this host was
refused", and keyed that on evidence the run already had: pages fetched by the
crawler. The repair was right and its own tests passed. It still did not hold
in the sweep that followed, because the payers it was written for are the ones
whose verified seeds are *direct document URLs* -- frequently on an
``extra_hosts`` domain. A direct seed is fetched in ``FormularyResolver._evaluate``
and never runs the crawl tier, so ``crawl_pages`` stayed at 0 for runs that had
just successfully downloaded a payer's formulary PDF. One incidental 403 on an
unrelated asset then reproduced exactly the verdict the repair existed to stop.

So the fix is not in ``classify`` -- ``classify`` was already correct -- but in
what the run counts as having reached the site at all.
"""

import pytest

import formulary_scraper as fs
from formularyone.outcome import Status, classify


class FakeResponse:
    def __init__(self, ok=True):
        self.ok = ok


class FakeWall:
    vendor = "Akamai"

    def __str__(self):  # pragma: no cover - cosmetic
        return "Akamai"


# -- what counts as reach ---------------------------------------------------

def test_a_direct_document_fetch_counts_as_reach():
    """The regression in one line: no crawl ran, and the site still answered."""
    assert fs.reach_from_stats({"crawl_pages": 0, "pages_ok": 1}) == 1


def test_crawl_pages_still_count():
    assert fs.reach_from_stats({"crawl_pages": 4, "pages_ok": 0}) == 4


def test_both_kinds_of_reach_are_summed():
    assert fs.reach_from_stats({"crawl_pages": 2, "pages_ok": 3}) == 5


def test_a_run_that_reached_nothing_is_still_zero():
    assert fs.reach_from_stats({}) == 0
    assert fs.reach_from_stats(None) == 0


def test_junk_stats_do_not_crash_a_verdict():
    """A stats dict is diagnostic data; it must never be able to fail a run."""
    assert fs.reach_from_stats({"crawl_pages": None, "pages_ok": "two"}) == 0


def test_every_reach_key_the_resolver_writes_is_counted():
    """Guards the seam itself, not one instance of it.

    If someone adds a third way to fetch a payer's page and does not add its
    stat key here, this is the test that should have caught it.
    """
    assert "crawl_pages" in fs.REACH_STAT_KEYS
    assert "pages_ok" in fs.REACH_STAT_KEYS


# -- the verdict that depends on it -----------------------------------------

def test_direct_seed_success_plus_one_403_is_not_blocked():
    """The exact sweep shape: a wall was seen, the site answered anyway."""
    reach = fs.reach_from_stats({"crawl_pages": 0, "pages_ok": 1})
    outcome = classify(urls=0, rows=0, plans=1, botwalls=[FakeWall()],
                       pages_reached=reach)
    assert outcome.status != Status.BLOCKED
    assert outcome.status == Status.NO_DOCUMENT


def test_the_wall_is_still_recorded_even_when_it_is_not_the_verdict():
    """Dropping the label must not drop the evidence."""
    ev = fs._run_evidence([FakeWall()])
    assert ev and "bot wall" in ev[0]


def test_blocked_survives_when_nothing_was_ever_served():
    """The conservative default: a real wall must still read as one."""
    outcome = classify(urls=0, rows=0, plans=1, botwalls=[FakeWall()],
                       pages_reached=fs.reach_from_stats({}))
    assert outcome.status == Status.BLOCKED


# -- the resolver's half of the wiring --------------------------------------

def test_resolver_records_a_successful_fetch(monkeypatch):
    from formularyone.discovery import resolver as res_mod

    resolver = res_mod.FormularyResolver.__new__(res_mod.FormularyResolver)
    import threading
    resolver._lock = threading.Lock()
    resolver.stats = {}

    resolver._note_reach(FakeResponse(ok=True))
    resolver._note_reach(FakeResponse(ok=True))
    assert resolver.stats["pages_ok"] == 2


def test_resolver_does_not_count_a_refusal_or_a_dead_fetch():
    from formularyone.discovery import resolver as res_mod

    resolver = res_mod.FormularyResolver.__new__(res_mod.FormularyResolver)
    import threading
    resolver._lock = threading.Lock()
    resolver.stats = {}

    resolver._note_reach(FakeResponse(ok=False))
    resolver._note_reach(None)
    assert resolver.stats.get("pages_ok", 0) == 0
