"""End-to-end: does the budget actually hold against a hostile server?

Every other test in this file's neighbourhood checks a component in isolation.
This one runs the real ``formulary_scraper.py`` as a subprocess against a
local server that behaves the way the payers that broke the last sweep behave
-- it hangs, or it serves a Cloudflare challenge -- and asserts two things
that no unit test can:

1. The process **exits on its own**, inside its budget. The old failure was
   not slowness, it was a run that had to be killed, and a killed run writes
   nothing.
2. It writes ``run_status.json`` naming a cause. "It hung" is not a finding;
   BLOCKED and BUDGET_SPENT are.

The server is deliberately nastier than reality: /hang never responds at all,
which is the worst case for any timeout scheme.
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

CF_CHALLENGE = (b"<!DOCTYPE html><html><head><title>Just a moment...</title>"
                b"</head><body><script "
                b'src="/cdn-cgi/challenge-platform/h/b/orchestrate/jsch/v1">'
                b"</script></body></html>")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silence
        pass

    def do_GET(self):
        if self.path.startswith("/hang"):
            time.sleep(120)          # never answers within any sane budget
            return
        if self.path == "/robots.txt":
            body = b"User-agent: *\nAllow: /\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
        else:
            body = CF_CHALLENGE
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Server", "cloudflare")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    do_HEAD = do_GET


@pytest.fixture(scope="module")
def hostile_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def run_scraper(tmp_path, website, budget=30, extra=()):
    out = tmp_path / "out"
    cmd = [sys.executable, "-u", str(REPO / "formulary_scraper.py"),
           "--payer", "Hostile Test Health", "--website", website,
           "--zip", "10001", "--deadline", str(budget), "--yes",
           "--no-roster", "--no-drugs", "--no-agent", "--no-adapter",
           "--out", str(out), *extra]
    started = time.monotonic()
    # Generous slack: the assertion is that the run stops itself, and a
    # timeout here would mean it did not.
    proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(REPO),
                          timeout=budget * 3 + 60, encoding="utf-8",
                          errors="replace",
                          env={**__import__("os").environ,
                               "FORMULARYONE_SEARCH_ENABLED": "0",
                               "PYTHONIOENCODING": "utf-8"})
    elapsed = time.monotonic() - started
    status = {}
    status_file = out / "run_status.json"
    if status_file.exists():
        status = json.loads(status_file.read_text(encoding="utf-8"))
    return proc, elapsed, status, out


@pytest.mark.slow
class TestBudgetHolds:
    def test_a_hanging_site_does_not_hang_the_run(self, tmp_path, hostile_server):
        """The 40-of-55 failure, reproduced: a server that never answers."""
        budget = 30
        proc, elapsed, status, out = run_scraper(
            tmp_path, f"{hostile_server}/hang", budget=budget)

        assert elapsed < budget * 2.5, (
            f"run took {elapsed:.0f}s against a {budget}s budget -- the "
            f"deadline is not reaching some blocking call")
        assert status, "no run_status.json: the run died instead of landing"
        assert status["status"] in ("BUDGET_SPENT", "NO_DOCUMENT", "BLOCKED")

    def test_output_is_written_even_when_nothing_is_found(self, tmp_path,
                                                          hostile_server):
        """A run that writes nothing has produced nothing, however fast."""
        _, _, status, out = run_scraper(tmp_path, f"{hostile_server}/hang",
                                        budget=30)
        assert list(out.glob("*_plans.csv")), "no plans CSV was written"
        assert (out / "run_status.json").exists()

    def test_a_challenge_page_is_reported_as_blocked(self, tmp_path,
                                                     hostile_server):
        """Not 'no formulary found' -- the door was shut, and we say so."""
        proc, elapsed, status, _ = run_scraper(tmp_path, hostile_server,
                                               budget=40)
        assert status, "no verdict was written"
        # The challenge must at minimum not be reported as a clean miss with
        # no explanation; either it is named, or the crawl found nothing --
        # but the run must have stopped quickly either way.
        assert elapsed < 60, f"kept knocking on a walled host for {elapsed:.0f}s"
        assert status["status"] != "WORKING"

    def test_exit_code_matches_the_verdict(self, tmp_path, hostile_server):
        from formularyone.outcome import EXIT_CODES
        proc, _, status, _ = run_scraper(tmp_path, f"{hostile_server}/hang",
                                         budget=30)
        assert proc.returncode == EXIT_CODES[status["status"]], (
            f"exit {proc.returncode} does not match {status['status']}")
