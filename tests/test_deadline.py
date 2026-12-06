"""The run's wall clock: arithmetic, and the guarantees built on it.

The property that matters most is the reserve. A run that finds 80 formulary
URLs and is then killed before writing the CSV has produced nothing, so the
budget must be structurally incapable of being spent down to zero by
discovery.
"""
from __future__ import annotations

import time

import pytest

from formularyone.deadline import Deadline, DeadlineExceeded


class TestBasics:
    def test_no_budget_is_infinite(self):
        d = Deadline(None)
        assert d.infinite
        assert d.remaining == float("inf")
        assert d.spendable == float("inf")
        assert not d.expired and not d.dead

    def test_remaining_counts_down(self):
        d = Deadline(10, started=time.monotonic() - 4)
        assert 5.5 < d.remaining < 6.5

    def test_a_spent_budget_is_expired_and_dead(self):
        d = Deadline(10, started=time.monotonic() - 20)
        assert d.expired and d.dead
        assert d.remaining == 0.0


class TestReserve:
    def test_reserve_is_withheld_from_discovery(self):
        d = Deadline(100, reserve=30)
        assert d.spendable == pytest.approx(70, abs=1)
        assert d.remaining == pytest.approx(100, abs=1)

    def test_discovery_expires_while_output_time_remains(self):
        """The whole point: stop crawling, still write the file."""
        d = Deadline(100, reserve=30, started=time.monotonic() - 75)
        assert d.expired, "discovery should be over"
        assert not d.dead, "there must still be time to write the output"
        assert d.remaining > 0

    def test_releasing_the_reserve_hands_it_to_extraction(self):
        d = Deadline(100, reserve=30, started=time.monotonic() - 75)
        assert d.expired
        d.release_reserve()
        assert not d.expired
        assert d.spendable == pytest.approx(25, abs=1)


class TestHandingOutTimeouts:
    def test_a_call_never_gets_more_than_is_left(self):
        d = Deadline(10, started=time.monotonic() - 6)
        assert d.seconds(45) <= 4.1

    def test_a_call_gets_what_it_asked_for_when_there_is_room(self):
        d = Deadline(600)
        assert d.seconds(30) == 30

    def test_floor_prevents_a_useless_timeout(self):
        """A 0.05s timeout turns a slow success into a certain failure."""
        d = Deadline(10, started=time.monotonic() - 9.99)
        assert d.seconds(30, floor=3.0) == 3.0

    def test_unlimited_deadline_passes_the_request_through(self):
        assert Deadline(None).seconds(45) == 45
        assert Deadline(None).ms(30000) == 30000

    def test_ms_converts(self):
        d = Deadline(600)
        assert d.ms(20000) == 20000

    def test_fraction_caps_one_call_to_a_share(self):
        d = Deadline(100)
        assert d.seconds(100, fraction=0.2) == pytest.approx(20, abs=1)


class TestChildren:
    def test_child_gets_a_share_of_what_is_left(self):
        d = Deadline(100)
        child = d.child(0.5, name="static")
        assert child.budget == pytest.approx(50, abs=1)

    def test_child_of_an_unlimited_deadline_is_unlimited(self):
        assert Deadline(None).child(0.5).infinite

    def test_slice_for_divides_among_items(self):
        d = Deadline(100)
        assert d.slice_for(10) == pytest.approx(10, abs=1)

    def test_slice_for_has_a_floor(self):
        d = Deadline(10)
        assert d.slice_for(100, floor=2.0) == 2.0


class TestCheckAndReport:
    def test_check_raises_only_when_expired(self):
        Deadline(600).check("discovery")  # does not raise
        with pytest.raises(DeadlineExceeded):
            Deadline(1, started=time.monotonic() - 5).check("discovery")

    def test_phases_are_recorded(self):
        d = Deadline(600)
        with d.phase("roster"):
            pass
        with d.phase("agent"):
            pass
        assert [p.name for p in d.phases] == ["roster", "agent"]
        assert any("total" in line for line in d.report())


class TestFetcherIsBound:
    """The clock lives in the Fetcher so no component can escape it.

    This is the structural claim of the fix: rather than threading a budget
    into the crawler, the sitemap reader, the search backend and each adapter
    -- four chances to forget -- it is enforced at the one chokepoint they all
    already go through.
    """

    def test_an_exhausted_run_refuses_before_opening_a_socket(self, tmp_path,
                                                              monkeypatch):
        from formularyone.config import Settings
        from formularyone.http import Fetcher

        settings = Settings(data_dir=tmp_path, cache_dir=tmp_path / "c",
                            docs_dir=tmp_path / "d", export_dir=tmp_path / "e")
        spent = Deadline(1, started=time.monotonic() - 30)
        fetcher = Fetcher(settings, deadline=spent)

        def explode(*a, **k):  # pragma: no cover - must never run
            raise AssertionError("a request was made with no budget left")
        monkeypatch.setattr(type(fetcher), "client",
                            property(lambda self: _Boom(explode)))

        resp = fetcher.get("https://payer.test/formulary.pdf")
        assert not resp.ok
        assert "budget" in (resp.error or "")

    def test_a_healthy_run_is_not_impeded(self, tmp_path):
        from formularyone.config import Settings
        from formularyone.http import Fetcher

        settings = Settings(data_dir=tmp_path, cache_dir=tmp_path / "c",
                            docs_dir=tmp_path / "d", export_dir=tmp_path / "e")
        fetcher = Fetcher(settings, deadline=Deadline(600))
        assert not fetcher.deadline.dead

    def test_default_fetcher_is_unbounded(self, tmp_path):
        from formularyone.config import Settings
        from formularyone.http import Fetcher

        settings = Settings(data_dir=tmp_path, cache_dir=tmp_path / "c",
                            docs_dir=tmp_path / "d", export_dir=tmp_path / "e")
        assert Fetcher(settings).deadline.infinite


class _Boom:
    def __init__(self, fn):
        self._fn = fn

    def __getattr__(self, name):
        return self._fn
