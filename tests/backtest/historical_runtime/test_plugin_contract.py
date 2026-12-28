"""Plugin Contract + Stub Plugin tests (Backtest single-repo, no DB)."""

from __future__ import annotations

import ast
from datetime import date
from pathlib import Path

import nooshare_core.backtest
from nooshare_core.backtest.historical_runtime.clock import AsOfContext
from nooshare_core.backtest.historical_runtime.models import SignalAction
from nooshare_core.backtest.historical_runtime.plugin import (
    PLUGIN_CONTRACT_VERSION,
    StrategyPlugin,
)
from nooshare_core.backtest.historical_runtime.stub_plugin import STUB_STRATEGY_RUN_ID, StubPlugin

_PKG_ROOT = Path(nooshare_core.backtest.__file__).resolve().parent


def _generate_signals_call_sites() -> list[str]:
    """Every ``x.generate_signals(...)`` call inside the shipped package."""
    offenders: list[str] = []
    for path in sorted(_PKG_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "generate_signals"
            ):
                offenders.append(f"{path.relative_to(_PKG_ROOT.parent)}:{node.lineno}")
    return offenders


def test_contract_version_is_v3():
    """v2 = ``generate_signals`` speaks the generic DecisionContext.

    The version is a constant a consumer can check, not a guess: Strategy
    records it on every StrategyRun and Preflight rejects a mismatch instead of
    adapting an artifact silently.
    """
    assert PLUGIN_CONTRACT_VERSION == "3"


def test_manage_positions_is_not_part_of_the_contract():
    """The docstring says it is a declared future capability, not a member.

    A claim of "not in the contract" needs the attack case: if someone adds the
    member, this test fails instead of the docstring quietly going stale.
    """
    assert not hasattr(StrategyPlugin, "manage_positions")


def test_backtest_never_calls_generate_signals():
    """Call responsibility, proven rather than documented.

    ``plugin.py`` states that Strategy's GenerateSignalRun Task drives
    ``generate_signals`` while this repo consumes the published Signal Dataset.
    If any production module here started calling it, the statement would be
    false — so assert there is no call site at all.
    """
    assert _generate_signals_call_sites() == []


def _context(clock, listing_id, day) -> AsOfContext:
    return clock.get_context_as_of(listing_id, day)


def test_stub_plugin_satisfies_contract(five_day_clock, listing_id):
    plugin = StubPlugin(entry_interval=2)
    assert isinstance(plugin, StrategyPlugin)
    ctx = _context(five_day_clock, listing_id, date(2024, 1, 3))
    signals = plugin.generate_signals(ctx)
    assert isinstance(signals, (list, tuple))


def test_stub_plugin_emits_on_interval(five_day_clock, listing_id):
    plugin = StubPlugin(entry_interval=2)
    days = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
    emitted = []
    for d in days:
        ctx = _context(five_day_clock, listing_id, d)
        sigs = plugin.generate_signals(ctx)
        if sigs:
            emitted.append((d, sigs[0]))
    # calls 1,2,3 -> emit on call 2 only (interval 2)
    assert len(emitted) == 1
    day, sig = emitted[0]
    assert day == date(2024, 1, 3)
    assert sig.action == SignalAction.ENTRY
    assert sig.listing_id == listing_id
    assert sig.signal_date == date(2024, 1, 3)
    assert sig.strategy_run_id == STUB_STRATEGY_RUN_ID


def test_stub_plugin_is_deterministic(five_day_clock, listing_id):
    days = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 5)]
    runs = []
    for _ in range(2):
        plugin = StubPlugin(entry_interval=2)
        out = []
        for d in days:
            out.extend(plugin.generate_signals(_context(five_day_clock, listing_id, d)))
        runs.append(out)
    assert len(runs[0]) == len(runs[1])
    for a, b in zip(runs[0], runs[1], strict=True):
        assert a.content_hash() == b.content_hash()


def test_stub_plugin_no_signal_without_current_bar(five_day_clock, listing_id):
    plugin = StubPlugin(entry_interval=1)
    # A calendar day with no bar in the store -> no signal (no fabrication).
    ctx = _context(five_day_clock, listing_id, date(2024, 2, 1))
    assert plugin.generate_signals(ctx) == []
