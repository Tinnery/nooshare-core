"""Trusted ``test_fixture`` seal issuer (B1 stage 0).

This module is explicitly whitelisted by
``nooshare_core.backtest.historical_runtime.provenance`` to mint test_fixture seals.
Test code must route fixture clocks through :func:`seal_test_clock` instead of
writing source labels by hand: a hand-labeled clock has no seal and is rejected
by the execution gate.
"""

from __future__ import annotations

from nooshare_core.backtest.historical_runtime.clock import DailyClock
from nooshare_core.backtest.historical_runtime.provenance import ProvenanceSeal, issue_clock_seal


def issue_test_seal(
    *,
    source_product: str,
    calendar_source: str,
    bar_store: object,
    calendar: object,
) -> ProvenanceSeal:
    """Mint a test_fixture seal for a fully specified fixture clock."""
    return issue_clock_seal(
        source_product=source_product,
        calendar_source=calendar_source,
        bar_store=bar_store,
        calendar=calendar,
        trust_domain="test_fixture",
    )


def seal_test_clock(
    clock: DailyClock,
    *,
    source_product: str | None = None,
    calendar_source: str | None = None,
) -> DailyClock:
    """Attach a valid test_fixture seal to ``clock`` and return the same clock.

    When labels are omitted the clock's current bare values are used, so the
    seal is always consistent with the content it binds.
    """
    product = clock.source_product if source_product is None else source_product
    calendar_source_value = (
        clock.calendar_source if calendar_source is None else calendar_source
    )
    product_value = "unknown" if product is None else str(product)
    calendar_value = "unknown" if calendar_source_value is None else str(calendar_source_value)
    seal = issue_test_seal(
        source_product=product_value,
        calendar_source=calendar_value,
        bar_store=clock.bar_store,
        calendar=clock.calendar,
    )
    clock.source_product = product_value
    clock.calendar_source = calendar_value
    clock.seal = seal
    return clock
