"""
CLI contract tests: JSON output purity, --version, and usage exit codes.

These exercise the Typer app directly via CliRunner without touching EDS (the
commands used here do not connect to a calendar).
"""

import json

from typer.testing import CliRunner

from eds_calendar_sync import __version__
from eds_calendar_sync.cli import app
from eds_calendar_sync.exit_codes import ExitCode

runner = CliRunner()


def test_version_prints_and_exits_zero():
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == __version__


def test_invalid_output_mode_is_usage_error(tmp_path):
    result = runner.invoke(app, ["--output", "bogus", "--config", str(tmp_path / "c")])
    assert result.exit_code == int(ExitCode.USAGE)


def test_status_json_is_a_single_valid_document(tmp_path):
    cfg = tmp_path / "none.conf"
    db = tmp_path / "state.db"

    result = runner.invoke(
        app,
        ["--config", str(cfg), "--state-db", str(db), "--output", "json", "status"],
    )

    assert result.exit_code == 0, result.stderr
    doc = json.loads(result.stdout)  # exactly one document, no log noise
    assert doc["schema_version"] == 1
    assert doc["command"] == "status"
    assert doc["ok"] is True
    assert doc["exit_code"] == 0
    assert doc["data"]["pairs"] == []


def test_status_json_reports_missing_paths(tmp_path):
    result = runner.invoke(
        app,
        [
            "--config",
            str(tmp_path / "missing.conf"),
            "--state-db",
            str(tmp_path / "missing.db"),
            "--output",
            "json",
            "status",
        ],
    )
    doc = json.loads(result.stdout)
    assert doc["data"]["config_exists"] is False
    assert doc["data"]["state_db_exists"] is False
