"""Parallel candidate probing.

Two behaviours are load-bearing and easy to regress:

* **403 counts as reachable.** The payers that most need the browser are
  exactly the ones a bare HTTP client cannot read, so treating their 403 as
  "dead" would delete them from discovery entirely.
* **Never return an empty list when the input was non-empty.** A probe is
  evidence, not proof; giving up before the browser has looked converts a
  solvable payer into a reported failure.
"""
from __future__ import annotations

import time

import pytest

from formularyone import probe as probe_mod
from formularyone.botwall import BotWall
from formularyone.probe import Probe, probe_urls, reachable_urls


def fake(url, status=None, error=None, ctype="text/html", wall=None):
    return Probe(url=url, status=status, final_url=url, content_type=ctype,
                 error=error, botwall=wall)


class TestProbeSemantics:
    @pytest.mark.parametrize("status,expected", [
        (200, True), (301, True), (403, True), (429, True), (503, True),
        (404, False), (410, False), (500, False),
    ])
    def test_reachable(self, status, expected):
        assert fake("https://x/", status).reachable is expected

    def test_403_is_reachable_because_the_browser_may_still_get_in(self):
        p = fake("https://payer.com/drug-list", 403)
        assert p.reachable, "a CDN refusing us proves the path exists"
        assert p.alive

    def test_a_transport_failure_is_not_reachable(self):
        p = fake("https://nope.invalid/", None, error="ConnectError: dns")
        assert not p.reachable and not p.alive
        assert "unreachable" in p.describe()

    def test_blocked_requires_a_solid_wall(self):
        assert fake("https://x/", 403, wall=BotWall("Cloudflare", 0.95, "t")).blocked
        assert not fake("https://x/", 403, wall=BotWall("generic", 0.5, "t")).blocked

    def test_document_detection(self):
        assert fake("https://x/formulary.pdf", 200).is_document
        assert fake("https://x/a", 200, ctype="application/pdf").is_document
        assert not fake("https://x/plans", 200).is_document


class TestReachableUrls:
    def _probes(self, mapping):
        return {u: fake(u, st) for u, st in mapping.items()}

    def test_dead_urls_are_dropped(self):
        urls = ["https://a/x", "https://a/y", "https://a/z"]
        probes = self._probes({urls[0]: 404, urls[1]: 200, urls[2]: 200})
        assert reachable_urls(urls, 5, probes=probes) == [urls[1], urls[2]]

    def test_ranking_order_is_preserved(self):
        """The caller ranked these; probing removes, it does not reshuffle."""
        urls = [f"https://a/{n}" for n in "abcd"]
        probes = self._probes({u: 200 for u in urls})
        assert reachable_urls(urls, 4, probes=probes) == urls

    def test_documents_float_to_the_front(self):
        urls = ["https://a/plans", "https://a/2026-formulary.pdf"]
        probes = {urls[0]: fake(urls[0], 200),
                  urls[1]: fake(urls[1], 200, ctype="application/pdf")}
        assert reachable_urls(urls, 2, probes=probes)[0] == urls[1]

    def test_limit_is_honoured(self):
        urls = [f"https://a/{i}" for i in range(10)]
        probes = self._probes({u: 200 for u in urls})
        assert len(reachable_urls(urls, 3, probes=probes)) == 3

    def test_all_dead_still_returns_candidates(self):
        """Some payers refuse every non-browser request. Let the browser look."""
        urls = ["https://a/x", "https://a/y"]
        probes = self._probes({u: 404 for u in urls})
        assert reachable_urls(urls, 2, probes=probes) == urls

    def test_empty_input_gives_empty_output(self):
        assert reachable_urls([], 5, probes={}) == []

    def test_duplicates_are_collapsed(self):
        urls = ["https://a/x", "https://a/x", "https://a/y"]
        probes = self._probes({"https://a/x": 200, "https://a/y": 200})
        assert reachable_urls(urls, 5, probes=probes) == ["https://a/x", "https://a/y"]


class TestParallelism:
    def test_probes_run_concurrently(self, monkeypatch):
        """Ten 0.3s probes must take ~0.3s, not 3s -- this is the whole point."""
        def slow(url, timeout, user_agent, verify=True):
            time.sleep(0.3)
            return fake(url, 200)
        monkeypatch.setattr(probe_mod, "_probe_one", slow)
        urls = [f"https://host{i}.test/" for i in range(10)]
        started = time.monotonic()
        results = probe_urls(urls, workers=10)
        elapsed = time.monotonic() - started
        assert len(results) == 10
        assert elapsed < 1.5, f"probes serialised ({elapsed:.1f}s for 10 x 0.3s)"

    def test_batch_budget_is_respected(self, monkeypatch):
        def slow(url, timeout, user_agent, verify=True):
            time.sleep(5)
            return fake(url, 200)
        monkeypatch.setattr(probe_mod, "_probe_one", slow)
        urls = [f"https://host{i}.test/" for i in range(4)]
        started = time.monotonic()
        results = probe_urls(urls, workers=4, budget=0.5)
        assert time.monotonic() - started < 3.0
        assert len(results) == 4
        assert any(p.error for p in results.values())

    def test_a_crashing_probe_does_not_take_the_batch_down(self, monkeypatch):
        def flaky(url, timeout, user_agent, verify=True):
            if "host2" in url:
                raise RuntimeError("boom")
            return fake(url, 200)
        monkeypatch.setattr(probe_mod, "_probe_one", flaky)
        urls = [f"https://host{i}.test/" for i in range(4)]
        results = probe_urls(urls, workers=4)
        assert len(results) == 4
        assert results["https://host2.test/"].error
        assert results["https://host0.test/"].reachable

    def test_on_result_callback_fires(self, monkeypatch):
        monkeypatch.setattr(probe_mod, "_probe_one",
                            lambda url, t, ua, verify=True: fake(url, 200))
        seen = []
        probe_urls(["https://a/", "https://b/"], on_result=seen.append)
        assert len(seen) == 2
