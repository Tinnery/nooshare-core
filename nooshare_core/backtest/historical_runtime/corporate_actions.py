"""Load corporate actions from Marketdata facts for a Backtest run window.

The physical model is ``market.corporate_action`` (Warehouse DDL). This module
is a read-only consumer: it converts the stored per-10-share terms into the
per-share events the execution kernel books, exactly once. It never derives
corporate actions from bars or adjustment factors, and it never writes.

Only events inside ``[start_date, end_date]`` for the run universe are loaded;
an event outside the window cannot affect the account.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from nooshare_core.backtest.accounting.money import D, q2
from nooshare_core.warehouse.repositories.backtest.corporate_actions import read_corporate_action_rows
from nooshare_core.backtest.domain.corporate_actions import (
    BONUS_AND_CAPITALIZATION,
    CASH_DIVIDEND,
    RIGHTS_ISSUE,
    SUPPORTED_KINDS,
    CorporateActionEvent,
)

_TEN = Decimal(10)


def events_from_row(
    listing_id: str,
    ex_date: date,
    cash_dividend_per_10: Decimal | None,
    bonus_and_capitalization_per_10: Decimal | None,
    rights_shares_per_10: Decimal | None,
    rights_price: Decimal | None,
) -> list[CorporateActionEvent]:
    """Convert one stored per-10-share row into per-share kernel events.

    Pure and separately tested: the unit conversion happens exactly here, so
    the kernel never has to know the source stores per-10-share terms.
    """
    events: list[CorporateActionEvent] = []
    if cash_dividend_per_10 and cash_dividend_per_10 > 0:
        events.append(CorporateActionEvent(
            listing_id=listing_id,
            ex_date=ex_date,
            kind=CASH_DIVIDEND,
            cash_per_share=Decimal(cash_dividend_per_10) / _TEN,
        ))
    if bonus_and_capitalization_per_10 and bonus_and_capitalization_per_10 > 0:
        events.append(CorporateActionEvent(
            listing_id=listing_id,
            ex_date=ex_date,
            kind=BONUS_AND_CAPITALIZATION,
            shares_per_share=Decimal(bonus_and_capitalization_per_10) / _TEN,
        ))
    if rights_shares_per_10 and rights_shares_per_10 > 0:
        events.append(CorporateActionEvent(
            listing_id=listing_id,
            ex_date=ex_date,
            kind=RIGHTS_ISSUE,
            shares_per_share=Decimal(rights_shares_per_10) / _TEN,
            rights_price=rights_price or Decimal("0"),
        ))
    return events


def load_corporate_actions(
    db_url: str,
    listing_ids: Sequence[str],
    start_date: date,
    end_date: date,
) -> list[CorporateActionEvent]:
    """Return every account-affecting corporate action in the run window."""
    rows = read_corporate_action_rows(db_url, listing_ids, start_date, end_date)

    events: list[CorporateActionEvent] = []
    for listing_id, ex_date, _code, cash, bonus, rights_shares, rights_price in rows:
        events.extend(events_from_row(
            listing_id, ex_date, cash, bonus, rights_shares, rights_price
        ))
    return events


def reference_price_on_ex_date_decimal(
    prev_close: Decimal | float | int,
    events: Sequence[CorporateActionEvent],
) -> Decimal | None:
    """Decimal implementation of the ex-date reference-price formula."""
    price = D(prev_close)
    if not price.is_finite() or price <= 0:
        return None
    cash = Decimal("0")
    bonus = Decimal("0")
    rights_shares = Decimal("0")
    rights_amount = Decimal("0")
    for event in events:
        if event.kind == CASH_DIVIDEND:
            cash += D(event.cash_per_share)
        elif event.kind == BONUS_AND_CAPITALIZATION:
            bonus += D(event.shares_per_share)
        elif event.kind == RIGHTS_ISSUE:
            shares = D(event.shares_per_share)
            rights_shares += shares
            rights_amount += D(event.rights_price) * shares
        else:
            return None
    denominator = Decimal("1") + bonus + rights_shares
    if denominator <= 0:
        return None
    reference = (price - cash + rights_amount) / denominator
    if not reference.is_finite() or reference <= 0:
        return None
    return q2(reference)


def reference_price_on_ex_date(
    prev_close: float,
    events: Sequence[CorporateActionEvent],
) -> float | None:
    """Exchange reference price for an ex-rights/ex-dividend day.

    The band on the ex-date is priced from the exchange's reference price, not
    the previous Raw close: cash dividends reduce it, bonus shares and rights
    shares dilute it. The formula is the inverse of the HFQ step factor:

        (prev_close - cash + rights_price*rights_shares)
        / (1 + bonus_shares + rights_shares)

    Returns ``None`` when the input or result is non-positive/non-finite, so the
    caller can leave the band UNKNOWN instead of pricing it from a fabricated
    reference. The result is rounded to 0.01 with half-up, matching the published
    reference-price convention.
    """
    if not math.isfinite(prev_close):
        return None
    reference = reference_price_on_ex_date_decimal(prev_close, events)
    return None if reference is None else float(reference)


def corporate_action_disclosure(events: Sequence[CorporateActionEvent]) -> dict[str, object]:
    """Manifest disclosure: what policy ran, and what facts it had to consider."""
    unsupported = sorted({
        e.kind for e in events if e.kind not in SUPPORTED_KINDS
    })
    return {
        "cash_dividend": "credited_on_ex_date_at_prior_close_shares",
        "cost_basis_effect": "none_cash_dividends_are_income",
        "events_in_window": len(events),
        "ex_date_reference_price_policy": "previous_raw_close_adjusted_by_ex_date_terms",
        "cash_dividend_events": sum(1 for e in events if e.kind == CASH_DIVIDEND),
        "unsupported_kinds_in_window": unsupported,
        "unsupported_policy": "refuse_run_if_position_held_on_ex_date",
    }


__all__ = [
    "corporate_action_disclosure",
    "events_from_row",
    "load_corporate_actions",
]
