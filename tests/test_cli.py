"""Offline tests for formularyone.pipeline.cli.

These exercise only the commands guaranteed to work regardless of whether
sibling subsystems (sources.*, discovery.resolver, ingest.extract) are
finished: --help, init-db, status, export. Commands that need those
subsystems are expected to degrade gracefully (a printed message, exit 0)
rather than crash -- covered separately below.
"""
from __future__ import annotations

import csv
import sqlite3

import pytest

from formularyone.pipeline import cli
from formularyone.pipeline.export import PLAN_CSV_COLUMNS


def _dsn(tmp_path) -> str:
    return f"sqlite:///{tmp_path}/x.db"


def test_help_exits_zero(capsys):
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["--help"])
    assert exc_info.value.code == 0


def test_no_command_exits_nonzero():
    with pytest.raises(SystemExit) as exc_info:
        cli.main([])
    assert exc_info.value.code != 0


def test_init_db_creates_schema(tmp_path, capsys):
    db_path = tmp_path / "x.db"
    rc = cli.main(["init-db", "--dsn", f"sqlite:///{db_path}"])
    assert rc == 0
    assert db_path.exists()

    conn = sqlite3.connect(db_path)
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    for expected in ("plans", "documents", "plan_documents", "drug_records",
                     "drug_string_cache", "jobs", "zip_county"):
        assert expected in tables

    out = capsys.readouterr().out
    assert "init-db" in out


def test_status_runs_against_empty_db(tmp_path, capsys):
    rc = cli.main(["status", "--dsn", _dsn(tmp_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "plans: 0" in out
    assert "drug_records: 0" in out


def test_export_produces_csv_with_right_header(tmp_path):
    rc = cli.main(["init-db", "--dsn", _dsn(tmp_path)])
    assert rc == 0
    out_csv = tmp_path / "plans_out.csv"
    rc = cli.main(["export", "--dsn", _dsn(tmp_path), "--out", str(out_csv)])
    assert rc == 0
    assert out_csv.exists()
    with open(out_csv, newline="", encoding="utf-8") as fh:
        header = next(csv.reader(fh))
    assert header == PLAN_CSV_COLUMNS


def test_export_drugs_kind(tmp_path):
    out_csv = tmp_path / "drugs_out.csv"
    rc = cli.main(["export", "--dsn", _dsn(tmp_path), "--kind", "drugs", "--out", str(out_csv)])
    assert rc == 0
    assert out_csv.exists()


def test_coverage_runs_against_empty_db(tmp_path):
    rc = cli.main(["coverage", "--dsn", _dsn(tmp_path)])
    assert rc == 0


def test_plan_lookup_runs_against_empty_db(tmp_path):
    rc = cli.main(["plan-lookup", "--dsn", _dsn(tmp_path), "--zip", "55101"])
    assert rc == 0


def test_load_geo_with_csv_files(tmp_path):
    zip_csv = tmp_path / "zip_county.csv"
    zip_csv.write_text("zip,county_fips,state,city\n55401,27053,MN,Minneapolis\n")
    rc = cli.main(["load-geo", "--dsn", _dsn(tmp_path), "--zip-csv", str(zip_csv)])
    assert rc == 0

    import sqlite3 as _s
    conn = _s.connect(tmp_path / "x.db")
    row = conn.execute("SELECT * FROM zip_county WHERE zip5='55401'").fetchone()
    conn.close()
    assert row is not None


def test_verbose_flag_accepted(tmp_path):
    rc = cli.main(["status", "--dsn", _dsn(tmp_path), "--verbose"])
    assert rc == 0


# ---------------------------------------------------------------------------
# Commands that depend on a sibling subsystem: must degrade gracefully
# (no crash, an informative "skipped" result) rather than raise, regardless
# of whether that subsystem happens to be importable in this environment.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("command", ["discover", "fetch", "extract"])
def test_pipeline_commands_do_not_crash(tmp_path, command, capsys):
    rc = cli.main([command, "--dsn", _dsn(tmp_path)])
    assert rc in (0, 1)
    out = capsys.readouterr().out
    assert f"== {command} ==" in out


def test_normalize_command_does_not_crash(tmp_path):
    rc = cli.main(["normalize", "--dsn", _dsn(tmp_path)])
    assert rc == 0


def test_resolve_url_degrades_gracefully_or_runs(tmp_path, capsys):
    rc = cli.main(["resolve-url", "--dsn", _dsn(tmp_path), "--contract", "H4882",
                   "--plan", "009"])
    assert rc in (0, 1)
    out = capsys.readouterr().out
    assert "resolve-url" in out
