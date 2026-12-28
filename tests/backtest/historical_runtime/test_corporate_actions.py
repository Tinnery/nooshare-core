"""Hand-computed corporate-action accounting in the canonical kernel.

The Raw execution price on an ex-date is already ex-dividend; without crediting
the cash, a portfolio's total return would be understated by exactly the
dividend. These tests compute the expected account by hand — they do not call
any production accounting helper to derive the expectation.

Refusal is tested too: a bonus/capitalization or rights event on a *held*
listing aborts the run, because the Host has no share-count or subscription
accounting and must not publish a silently wrong result.
"""

from __future__ import annotations

from datetime import date

import pytest

from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.domain.corporate_actions import (
    BONUS_AND_CAPITALIZATION,
    CASH_DIVIDEND,
    CorporateActionEvent,
    RIGHTS_ISSUE,
    UnsupportedCorporateActionError,
)
from nooshare_core.backtest.domain.models import Bar, TargetPortfolio
from nooshare_core.backtest.execution.engine import EngineConfig, run
from nooshare_core.backtest.historical_runtime.validation import check_cash_reconciliation
from decimal import Decimal

SYM = "listing-a"
D1, D2, D3, D4 = 20240102, 20240103, 20240104, 20240105
ZERO = CostModel(0.0, 0.0, 0.0, 0.0)


def _bar(day: int, price: float) -> Bar:
    return Bar(
        date=day,
        symbol=SYM,
        open=price,
        high=price,
        low=price,
        close=price,
        volume=1_000_000,
        mark_price=price,
        pre_close=price,
    )


def _bars() -> dict[int, dict[str, Bar]]:
    # The ex-date price drops by exactly the dividend: 10.00 -> 9.95.
    return {
        D1: {SYM: _bar(D1, 10.00)},
        D2: {SYM: _bar(D2, 10.00)},
        D3: {SYM: _bar(D3, 9.95)},
        D4: {SYM: _bar(D4, 9.95)},
    }


def _targets() -> dict[int, TargetPortfolio]:
    return {D1: TargetPortfolio(decision_date=D1, weights={}, target_shares={SYM: 1000})}


def test_cash_dividend_is_credited_to_prior_close_shares() -> None:
    result = run(
        _bars(),
        _targets(),
        EngineConfig(initial_cash=100_000.0, run_id="ca-1", cost_model=ZERO),
        corporate_actions=[
            CorporateActionEvent(
                listing_id=SYM, ex_date=date(2024, 1, 4), kind=CASH_DIVIDEND,
                cash_per_share=0.05,
            )
        ],
    )

    # Hand computation: buy 1000 @ 10.00 on D2 (cash 90,000); D3 dividend
    # 0.05 x 1000 = 50 (cash 90,050); mark 1000 @ 9.95 = 9,950; equity 100,000.
    by_date = {p.date: p for p in result.equity_curve}
    assert by_date[D2].cash == pytest.approx(90_000.0)
    assert by_date[D3].cash == pytest.approx(90_050.0)
    assert by_date[D3].total_asset == pytest.approx(100_000.0)
    assert by_date[D4].total_asset == pytest.approx(100_000.0)

    cash_entries = [e for e in result.ledger if e.kind == "CASH"]
    assert len(cash_entries) == 1
    assert cash_entries[0].cash_delta == pytest.approx(50.0)
    assert cash_entries[0].symbol == SYM

    # The independent cash reconciliation must count the dividend exactly once.
    last = result.equity_curve[-1]
    outcome = check_cash_reconciliation(
        result, Decimal("100000"), Decimal(str(last.cash))
    )
    assert outcome.passed, outcome.message


def test_no_dividend_means_the_drop_is_a_real_loss() -> None:
    """Same prices without the event: equity ends 50 lower — the control case."""
    result = run(
        _bars(),
        _targets(),
        EngineConfig(initial_cash=100_000.0, run_id="ca-0", cost_model=ZERO),
    )
    assert result.equity_curve[-1].total_asset == pytest.approx(99_950.0)


def test_dividend_on_unheld_listing_is_inert() -> None:
    result = run(
        _bars(),
        _targets(),
        EngineConfig(initial_cash=100_000.0, run_id="ca-2", cost_model=ZERO),
        corporate_actions=[
            CorporateActionEvent(
                listing_id="not-held", ex_date=date(2024, 1, 4),
                kind=CASH_DIVIDEND, cash_per_share=0.05,
            )
        ],
    )
    assert not [e for e in result.ledger if e.kind == "CASH"]


@pytest.mark.parametrize(
    "kind",
    [RIGHTS_ISSUE],
)
def test_unsupported_action_on_held_listing_refuses_the_run(kind: str) -> None:
    with pytest.raises(UnsupportedCorporateActionError, match="held listing"):
        run(
            _bars(),
            _targets(),
            EngineConfig(initial_cash=100_000.0, run_id="ca-3", cost_model=ZERO),
            corporate_actions=[
                CorporateActionEvent(
                    listing_id=SYM, ex_date=date(2024, 1, 4), kind=kind,
                    shares_per_share=0.1,
                )
            ],
        )


def test_unsupported_action_before_entry_is_inert() -> None:
    """Ex-date before the position exists: no refusal, no booking."""
    result = run(
        _bars(),
        _targets(),
        EngineConfig(initial_cash=100_000.0, run_id="ca-4", cost_model=ZERO),
        corporate_actions=[
            CorporateActionEvent(
                listing_id=SYM, ex_date=date(2023, 12, 29),
                kind=BONUS_AND_CAPITALIZATION, shares_per_share=0.1,
            )
        ],
    )
    assert result.equity_curve[-1].total_asset == pytest.approx(99_950.0)

# ---------------------------------------------------------------------------
# Source-unit conversion: market.corporate_action stores terms per 10 shares.
# ---------------------------------------------------------------------------


from nooshare_core.backtest.historical_runtime.corporate_actions import (  # noqa: E402
    corporate_action_disclosure,
    events_from_row,
)


def test_per_ten_terms_are_divided_exactly_once() -> None:
    events = events_from_row(
        SYM, date(2024, 8, 9),
        cash_dividend_per_10=Decimal("0.7470"),
        bonus_and_capitalization_per_10=Decimal("3.0000"),
        rights_shares_per_10=Decimal("0"),
        rights_price=Decimal("0"),
    )
    by_kind = {e.kind: e for e in events}
    assert float(by_kind[CASH_DIVIDEND].cash_per_share) == pytest.approx(0.0747)
    assert float(by_kind[BONUS_AND_CAPITALIZATION].shares_per_share) == pytest.approx(0.3)
    assert RIGHTS_ISSUE not in by_kind


def test_rights_event_carries_its_subscription_price() -> None:
    events = events_from_row(
        SYM, date(2024, 5, 6),
        cash_dividend_per_10=None,
        bonus_and_capitalization_per_10=None,
        rights_shares_per_10=Decimal("3.0"),
        rights_price=Decimal("6.50"),
    )
    (event,) = events
    assert event.kind == RIGHTS_ISSUE
    assert float(event.shares_per_share) == pytest.approx(0.3)
    assert float(event.rights_price) == pytest.approx(6.5)


def test_disclosure_separates_applied_and_refused_kinds() -> None:
    events = events_from_row(
        SYM, date(2024, 8, 9),
        cash_dividend_per_10=Decimal("1.0"),
        bonus_and_capitalization_per_10=Decimal("2.0"),
        rights_shares_per_10=None,
        rights_price=None,
    )
    disclosure = corporate_action_disclosure(events)
    assert disclosure["cash_dividend_events"] == 1
    # BONUS_AND_CAPITALIZATION is now supported, so unsupported list should be empty
    assert disclosure["unsupported_kinds_in_window"] == []
    assert disclosure["unsupported_policy"] == "refuse_run_if_position_held_on_ex_date"

# ---------------------------------------------------------------------------
# Ex-date reference price: the limit band must not use the unadjusted close.
# ---------------------------------------------------------------------------

from nooshare_core.backtest.historical_runtime.corporate_actions import (  # noqa: E402
    reference_price_on_ex_date,
)


def test_ex_date_reference_price_cash_dividend() -> None:
    events = [CorporateActionEvent(SYM, date(2024, 1, 4), CASH_DIVIDEND, cash_per_share=0.5)]
    assert reference_price_on_ex_date(10.0, events) == 9.5


def test_ex_date_reference_price_combines_cash_bonus_and_rights() -> None:
    events = [
        CorporateActionEvent(SYM, date(2024, 1, 4), CASH_DIVIDEND, cash_per_share=0.5),
        CorporateActionEvent(
            SYM, date(2024, 1, 4), BONUS_AND_CAPITALIZATION, shares_per_share=0.1
        ),
        CorporateActionEvent(
            SYM, date(2024, 1, 4), RIGHTS_ISSUE,
            shares_per_share=0.2, rights_price=5.0,
        ),
    ]
    # (10 - 0.5 + 5*0.2) / (1 + 0.1 + 0.2) = 10.5 / 1.3 = 8.0769 -> 8.08
    assert reference_price_on_ex_date(10.0, events) == 8.08


def test_ex_date_reference_price_refuses_invalid_inputs() -> None:
    cash = [CorporateActionEvent(SYM, date(2024, 1, 4), CASH_DIVIDEND, cash_per_share=0.5)]
    assert reference_price_on_ex_date(0.0, cash) is None
    assert reference_price_on_ex_date(-1.0, cash) is None
    # Cash larger than the prior close cannot produce a trading reference.
    assert reference_price_on_ex_date(0.2, cash) is None


def test_bonus_and_capitalization_increases_shares() -> None:
    """Test that bonus/capitalization increases share count while keeping cost unchanged."""
    result = run(
        _bars(),
        _targets(),
        EngineConfig(initial_cash=100_000.0, run_id="ca-bonus", cost_model=ZERO),
        corporate_actions=[
            CorporateActionEvent(
                listing_id=SYM, ex_date=date(2024, 1, 4),
                kind=BONUS_AND_CAPITALIZATION,
                shares_per_share=0.3,  # 10-for-3 bonus
            )
        ],
    )
    # Find the BONUS ledger entry
    bonus_entries = [e for e in result.ledger if e.kind == "ADJUSTMENT"]
    assert len(bonus_entries) == 1
    entry = bonus_entries[0]
    assert entry.symbol == SYM
    assert entry.shares > 0  # Should have received bonus shares
    assert entry.cash_delta == 0  # No cash impact
    
    # Verify final position has more shares
    final_positions = [p for p in result.positions if p.symbol == SYM]
    assert len(final_positions) > 0
    # Check the last position snapshot
    final_position = final_positions[-1]
    # Original target was 1000 shares, after 0.3 bonus should be 1300
    assert final_position.shares == 1300
