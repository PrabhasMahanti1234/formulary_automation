"""The two guarantees that make a 55-payer sweep finish.

Both are about *not spending time on a channel that cannot win*:

1. Once a CDN has served a challenge page, every further start URL on that
   host is the same challenge page. Continuing is the behaviour that turned
   40 of 55 payers into 150-second timeouts.
2. Once the clock is out, discovery stops so the run can land and write the
   URLs it already has.

These are exercised against the real ``discover_with_browser`` with a stub
session, because the bug was never in the helpers -- it was in the loop that
failed to ask them anything.
"""
from __future__ import annotations

import time

import pytest

from formularyone.agent import run as run_mod
from formularyone.agent.page_state import Element, PageSnapshot
from formularyone.botwall import BotWall, detect_snapshot
from formularyone.config import get_settings
from formularyone.deadline import Deadline
from formularyone.discovery.registry import PayerRecipe

CHALLENGE = PageSnapshot(
    url="https://walled.test/plans",
    title="Just a moment...",
    text="Checking your browser before accessing walled.test",
    elements=[])

ORDINARY = PageSnapshot(
    url="https://open.test/plans",
    title="Find a plan",
    text="Compare Medicare plans in your area",
    elements=[Element(ref=1, role="link", name="2026 drug list",
                      href="https://open.test/formulary.pdf")])


class StubSession:
    """A browser that always lands on the page it is told to."""

    def __init__(self, snapshot):
        self.snapshot_to_return = snapshot
        self.visits = []
        self.botwalls = []
        self.closed = False

    def start(self):
        return self

    def goto(self, url, attempts=2):
        self.visits.append(url)
        snap = self.snapshot_to_return
        self.note_botwall(snap)
        return snap

    def note_botwall(self, snapshot):
        wall = detect_snapshot(snapshot)
        if wall and not any(w.vendor == wall.vendor for w in self.botwalls):
            self.botwalls.append(wall)
        return wall

    @property
    def blocked(self):
        return any(w.solid for w in self.botwalls)

    def close(self):
        self.closed = True


@pytest.fixture
def payer():
    return PayerRecipe(payer_id="walled", name="Walled Health",
                       domains=["walled.test"],
                       seeds=["https://walled.test/plans",
                              "https://walled.test/pharmacy",
                              "https://walled.test/drug-list"])


@pytest.fixture
def stub_everything(monkeypatch):
    """Neutralise the network so only the control flow is under test."""
    def install(snapshot):
        session = StubSession(snapshot)
        monkeypatch.setattr(run_mod, "BrowserSession",
                            lambda **kw: session)
        # Probing is the network; hand back every candidate unchanged.
        monkeypatch.setattr(run_mod, "probe_urls", lambda *a, **k: {})
        monkeypatch.setattr(run_mod, "reachable_urls",
                            lambda urls, limit, **k: list(urls)[:limit])
        return session
    return install


class TestBotWallAbort:
    def test_a_walled_payer_stops_after_the_first_challenge(
            self, payer, stub_everything):
        session = stub_everything(CHALLENGE)
        out = run_mod.discover_with_browser(
            payer, 2026, zip5="10001", download=False, drill=False)
        assert out.blocked, "the challenge page was not recognised"
        assert out.botwalls[0].vendor == "Cloudflare"
        # One probe per goal at most -- not one per start URL, per goal.
        assert len(session.visits) <= 2, (
            f"kept knocking after the wall: visited {session.visits}")

    def test_the_wall_is_reported_rather_than_swallowed(
            self, payer, stub_everything):
        stub_everything(CHALLENGE)
        messages = []
        out = run_mod.discover_with_browser(
            payer, 2026, zip5="10001", download=False, drill=False,
            progress=lambda m, i=1: messages.append(m))
        assert any("refusing automated requests" in m or "blocked by" in m
                   for m in messages), messages
        assert out.botwalls

    def test_abort_can_be_switched_off(self, payer, stub_everything, monkeypatch):
        """Operators who want the old behaviour keep it."""
        settings = get_settings()
        monkeypatch.setattr(settings, "abort_on_botwall", False, raising=False)
        session = stub_everything(CHALLENGE)
        run_mod.discover_with_browser(
            payer, 2026, zip5="10001", settings=settings, download=False,
            drill=False)
        assert len(session.visits) > 2, "abort_on_botwall=False should keep trying"

    def test_an_unwalled_payer_is_not_aborted(self, payer, stub_everything):
        session = stub_everything(ORDINARY)
        out = run_mod.discover_with_browser(
            payer, 2026, zip5="10001", download=False, drill=False)
        assert not out.blocked
        assert session.visits, "an open site should still be explored"


class TestDeadline:
    def test_an_exhausted_budget_stops_discovery_immediately(
            self, payer, stub_everything):
        session = stub_everything(ORDINARY)
        spent = Deadline(30, started=time.monotonic() - 60, name="run")
        assert spent.expired
        out = run_mod.discover_with_browser(
            payer, 2026, zip5="10001", download=False, drill=False,
            deadline=spent)
        assert out.budget_spent
        assert not session.visits, (
            "opened pages with no budget left: " + repr(session.visits))

    def test_the_budget_is_reported(self, payer, stub_everything):
        stub_everything(ORDINARY)
        messages = []
        run_mod.discover_with_browser(
            payer, 2026, zip5="10001", download=False, drill=False,
            deadline=Deadline(30, started=time.monotonic() - 60),
            progress=lambda m, i=1: messages.append(m))
        assert any("budget spent" in m for m in messages), messages

    def test_no_deadline_means_no_restriction(self, payer, stub_everything):
        session = stub_everything(ORDINARY)
        out = run_mod.discover_with_browser(
            payer, 2026, zip5="10001", download=False, drill=False)
        assert not out.budget_spent
        assert session.visits

    def test_the_session_is_always_closed(self, payer, stub_everything):
        session = stub_everything(CHALLENGE)
        run_mod.discover_with_browser(
            payer, 2026, zip5="10001", download=False, drill=False)
        assert session.closed, "a Chromium process was leaked"


class TestStopReason:
    def test_no_reason_when_healthy(self):
        out = run_mod.BrowserDiscovery()
        assert run_mod._stop_reason(out, Deadline(600), get_settings(), "x") is None

    def test_expired_clock_is_a_reason(self):
        out = run_mod.BrowserDiscovery()
        spent = Deadline(1, started=time.monotonic() - 10)
        assert "budget" in run_mod._stop_reason(out, spent, get_settings(), "x")

    def test_a_soft_wall_does_not_stop_the_run(self):
        """Low confidence is a hint, not a verdict -- don't abandon on it."""
        out = run_mod.BrowserDiscovery(botwalls=[BotWall("generic", 0.5, "maybe")])
        assert run_mod._stop_reason(out, Deadline(600), get_settings(), "x") is None
