"""CLI contract: ``strategy universe list`` / ``strategy universe build``.

The CLI parses, constructs and reports. These tests drive it through Typer's
runner and assert that refusals happen before any connection, and that a build
is delegated to the Task with the parsed request rather than implemented in the
CLI.
"""

from __future__ import annotations

import json
import re
from datetime import date

from typer.testing import CliRunner

from nooshare_core.strategy import cli
from nooshare_core.strategy.cli import app
from nooshare_core.strategy.tasks.generate_universe_dataset import (
    GenerateUniverseDatasetResult,
)
from nooshare_core.strategy.universes import catalog

runner = CliRunner()
UNREACHABLE = "postgresql://nouser@127.0.0.1:1/none"


def _result() -> GenerateUniverseDatasetResult:
    return GenerateUniverseDatasetResult(
        universe_dataset_id="00000000-0000-0000-0000-00000000002a",
        definition_id="a-share-common-stocks",
        definition_version="1",
        definition_sha256="a" * 64,
        start_date=date(2015, 1, 1),
        end_date=date(2025, 12, 31),
        temporal_semantics="valid_time",
        membership_content_hash="b" * 64,
        member_interval_count=4,
        distinct_listing_count=4,
        considered_listing_count=7,
        builder_semantics_version="1",
        exclusion_summary={"exchange_not_in_definition": 1},
        source_fingerprints=({"content_hash": "c" * 64, "row_count": 7},),
        strategy_repo_commit_hash="d" * 40,
    )


def test_universe_list_reports_the_static_catalog():
    result = runner.invoke(app, ["universe", "list"])
    assert result.exit_code == 0, result.stdout
    described = json.loads(result.stdout)
    assert [item["definition_id"] for item in described] == list(
        catalog.definition_ids()
    )
    assert described[0]["exchanges"] == ["sh", "sz"]
    assert described[0]["definition_sha256"] == (
        catalog.A_SHARE_COMMON_STOCKS.definition_sha256()
    )


def _plain(text: str) -> str:
    """Strip Typer/Rich ANSI styling so help assertions are terminal-independent."""
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def test_universe_build_help_documents_the_contract():
    result = runner.invoke(app, ["universe", "build", "--help"])
    assert result.exit_code == 0
    output = _plain(result.stdout)
    for flag in ("--definition", "--start", "--end", "--db-url", "--strategy-commit"):
        assert flag in output


def test_an_unknown_definition_is_a_usage_error_before_any_database_access():
    result = runner.invoke(
        app,
        [
            "universe",
            "build",
            "--definition",
            "not-a-definition",
            "--start",
            "2015-01-01",
            "--end",
            "2025-12-31",
            "--db-url",
            UNREACHABLE,
        ],
    )
    assert result.exit_code == 2
    assert "unknown universe definition" in result.stderr


def test_a_non_iso_date_is_a_usage_error():
    result = runner.invoke(
        app,
        [
            "universe",
            "build",
            "--definition",
            "a-share-common-stocks",
            "--start",
            "2015/01/01",
            "--end",
            "2025-12-31",
            "--db-url",
            UNREACHABLE,
        ],
    )
    assert result.exit_code == 2


def test_an_inverted_range_is_a_preflight_error_before_any_database_access():
    result = runner.invoke(
        app,
        [
            "universe",
            "build",
            "--definition",
            "a-share-common-stocks",
            "--start",
            "2025-01-01",
            "--end",
            "2015-01-01",
            "--db-url",
            UNREACHABLE,
        ],
    )
    assert result.exit_code == 3
    assert "after end_date" in result.stderr


def test_a_build_is_delegated_to_the_task_with_the_parsed_request(monkeypatch):
    captured: list = []

    def fake_task(request):
        captured.append(request)
        return _result()

    monkeypatch.setattr(cli, "generate_universe_dataset", fake_task)
    result = runner.invoke(
        app,
        [
            "universe",
            "build",
            "--definition",
            "a-share-common-stocks",
            "--start",
            "2015-01-01",
            "--end",
            "2025-12-31",
            "--db-url",
            UNREACHABLE,
            "--strategy-commit",
            "d" * 40,
        ],
    )

    assert result.exit_code == 0, result.stderr
    assert len(captured) == 1
    request = captured[0]
    assert request.definition_id == "a-share-common-stocks"
    assert request.start_date.isoformat() == "2015-01-01"
    assert request.end_date.isoformat() == "2025-12-31"
    assert request.db_url == UNREACHABLE
    assert request.strategy_repo_commit_hash == "d" * 40

    payload = json.loads(result.stdout)
    assert payload["universe_dataset_id"] == _result().universe_dataset_id
    assert payload["membership_content_hash"] == "b" * 64
