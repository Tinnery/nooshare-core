"""Regression tests for the owner-only Pro Backtest trigger."""

from __future__ import annotations

import pytest

from scripts.ci.pro_backtest import (
    ISSUE_TITLE,
    RunnerPreflightError,
    _optional_inventory,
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
