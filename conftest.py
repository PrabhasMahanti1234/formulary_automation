"""Pytest configuration for the repo.

`slow` marks the end-to-end tests that spawn a subprocess and a local server.
They are the only tests that can prove the run's time budget actually holds
against a server that never answers, so they are NOT skipped by default --
deselect them with `-m "not slow"` when iterating.
"""


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "slow: end-to-end tests that spawn subprocesses and a local server")
