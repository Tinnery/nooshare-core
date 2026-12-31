"""Regression tests for the owner-only Pro Backtest trigger."""

from __future__ import annotations

from datetime import date

import pytest

from nooshare_core.strategy.universes.catalog import resolve as resolve_universe_definition
from scripts.ci.pro_backtest import (
    ISSUE_TITLE,
    SIGNAL_END,
    SIGNAL_START,
    UNIVERSE_END,
    UNIVERSE_START,
    WARMUP_SESSIONS,
    RunnerPreflightError,
    _optional_inventory,
    universe_source_issue_number,
    validate_owner_issue,
)


def _event(*, actor: str = "Tinnery", issue_user: str = "Tinnery", title: str = ISSUE_TITLE):
    return {
        "action": "opened",
        "issue": {
            "number": 123,
            "title": title,
            "user": {"login": issue_user},
        },
    }


def test_optional_inventory_records_permission_failure_without_raising():
    def unavailable():
        raise RunnerPreflightError(
            "read-only PostgreSQL query failed for iwen.limit_up: SQLSTATE 42501"
        )

    result = _optional_inventory(unavailable)

    assert result["status"] == "unavailable"
    assert "42501" in result["error"]


def test_optional_inventory_keeps_successful_diagnostics():
    result = _optional_inventory(lambda: {"row_count": 42})

    assert result == {"status": "available", "data": {"row_count": 42}}


def test_exact_owner_issue_is_accepted():
    assert validate_owner_issue(_event(), "Tinnery") == 123


def test_historical_signal_sample_is_limited_and_uses_immutable_universe_envelope():
    assert (SIGNAL_START, SIGNAL_END) == (date(2024, 1, 2), date(2024, 6, 28))
    assert (UNIVERSE_START, UNIVERSE_END) == (date(2021, 1, 4), date(2025, 12, 31))
    assert UNIVERSE_START <= SIGNAL_START <= SIGNAL_END <= UNIVERSE_END
    assert WARMUP_SESSIONS == 250


def test_universe_resume_definition_uses_universe_catalog():
    definition = resolve_universe_definition("a-share-common-stocks")

    assert definition.definition_id == "a-share-common-stocks"
    assert definition.version == "1"


def test_resume_issue_reuses_source_universe_issue_number():
    event = _event(title="[pro-pg-backtest:resume-70]")

    assert validate_owner_issue(event, "Tinnery") == 123
    assert universe_source_issue_number(event, 123) == 70


@pytest.mark.parametrize("title", ["[pro-pg-backtest:resume-x]", "[pro-pg-backtest:resume-123]"])
def test_invalid_or_non_prior_resume_source_is_rejected(title):
    event = _event(title=title)

    with pytest.raises(RunnerPreflightError):
        issue_number = validate_owner_issue(event, "Tinnery")
        universe_source_issue_number(event, issue_number)


@pytest.mark.parametrize(
    ("event", "actor"),
    [
        (_event(actor="other"), "other"),
        (_event(issue_user="other"), "Tinnery"),
        (_event(title="[pro-pg-execute] SELECT 1"), "Tinnery"),
        (_event(title=ISSUE_TITLE + " extra"), "Tinnery"),
        ({**_event(), "action": "closed"}, "Tinnery"),
    ],
)
def test_non_owner_or_non_exact_request_is_rejected(event, actor):
    with pytest.raises(RunnerPreflightError):
        validate_owner_issue(event, actor)
