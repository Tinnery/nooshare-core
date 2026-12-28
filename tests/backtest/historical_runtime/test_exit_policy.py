"""Exit-policy resolution: an un-exited position has no implicit default.

A dataset with ENTRY-only signals cannot silently "hold to the end" — that
would be an un-reviewed exit rule. Under contract v3 the third honest answer is
``manage_positions``: a verified portfolio-aware plugin artifact owns the exit.
These tests pin the outcomes (the plugin-provided case lives in
``test_portfolio_task_plugin.py``).
"""

from __future__ import annotations

from datetime import date

import pytest

from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from nooshare_core.backtest.tasks.run_portfolio_backtest import (
    ExitPolicyError,
    resolve_exit_policy,
)

LISTING = "listing-a"
DAY = date(2024, 1, 2)


def _dataset(*actions: SignalAction) -> SignalDataset:
    return SignalDataset.of(
        [
            Signal(
                strategy_run_id="srun-x",
                listing_id=LISTING,
                signal_date=DAY,
                action=action,
            )
            for action in actions
        ],
        strategy_run_id="srun-x",
    )


def test_entry_only_dataset_without_policy_is_rejected() -> None:
    with pytest.raises(ExitPolicyError, match="hold-to-end"):
        resolve_exit_policy(_dataset(SignalAction.ENTRY), None)


def test_explicit_hold_to_end_is_allowed() -> None:
    assert resolve_exit_policy(_dataset(SignalAction.ENTRY), "hold-to-end") == "hold-to-end"


def test_dataset_with_exits_resolves_to_signal_exits() -> None:
    dataset = _dataset(SignalAction.ENTRY, SignalAction.EXIT)
    assert resolve_exit_policy(dataset, None) == "signal-exits"


def test_signal_exits_requires_an_exit_signal() -> None:
    with pytest.raises(ExitPolicyError, match="requires at least one EXIT"):
        resolve_exit_policy(_dataset(SignalAction.ENTRY), "signal-exits")


def test_manage_positions_requires_a_loaded_plugin() -> None:
    with pytest.raises(ExitPolicyError, match="requires a verified"):
        resolve_exit_policy(_dataset(SignalAction.ENTRY), "manage_positions")


def test_pinned_plugin_without_a_policy_resolves_to_manage_positions() -> None:
    # Pinning a portfolio-aware artifact is an explicit act; with no policy
    # given, the resolved policy is the only one that may call it — even when
    # the dataset also has EXIT signals (which would otherwise pick signal-exits).
    assert resolve_exit_policy(_dataset(SignalAction.ENTRY), None, plugin_loaded=True) == (
        "manage_positions"
    )
    assert resolve_exit_policy(
        _dataset(SignalAction.ENTRY, SignalAction.EXIT), None, plugin_loaded=True
    ) == "manage_positions"


def test_explicit_signal_exits_or_hold_to_end_win_over_a_loaded_plugin() -> None:
    dataset = _dataset(SignalAction.ENTRY, SignalAction.EXIT)
    assert resolve_exit_policy(dataset, "signal-exits", plugin_loaded=True) == "signal-exits"
    assert resolve_exit_policy(dataset, "hold-to-end", plugin_loaded=True) == "hold-to-end"


def test_default_applies_only_without_plugin_or_exit_signals() -> None:
    entry_only = _dataset(SignalAction.ENTRY)
    with_exits = _dataset(SignalAction.ENTRY, SignalAction.EXIT)
    # A dataset-type default (selection snapshots) is honoured only when nothing
    # more specific applies; it never overrides a pinned plugin or dataset EXITs.
    assert resolve_exit_policy(entry_only, None, default="hold-to-end") == "hold-to-end"
    assert resolve_exit_policy(with_exits, None, default="hold-to-end") == "signal-exits"
    assert resolve_exit_policy(entry_only, None, default="hold-to-end", plugin_loaded=True) == (
        "manage_positions"
    )
    # An explicit policy still wins over the default and is still validated.
    assert resolve_exit_policy(entry_only, "hold-to-end", default="signal-exits") == "hold-to-end"
    with pytest.raises(ExitPolicyError, match="requires a verified"):
        resolve_exit_policy(entry_only, "manage_positions", default="hold-to-end")
    with pytest.raises(ExitPolicyError, match="unknown exit policy"):
        resolve_exit_policy(entry_only, "yolo", default="hold-to-end")


def test_unknown_policy_is_an_error() -> None:
    with pytest.raises(ExitPolicyError, match="unknown exit policy"):
        resolve_exit_policy(_dataset(SignalAction.EXIT), "do-nothing")
