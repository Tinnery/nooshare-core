"""Corporate actions as *execution inputs* (not a second market-fact model).

The market facts live in ``market.corporate_action`` (Warehouse DDL, Marketdata
semantics). This module only carries the account-affecting projection of those
facts into the execution kernel, so the kernel never parses source units and
never invents a corporate-action calendar of its own.

Supported today
---------------
``CASH_DIVIDEND``
    Cash credited on the ex-date to the shares held at the previous close:
    ``shares × cash_per_share``. The Raw execution price on the ex-date is
    already ex-dividend, so crediting the cash is what keeps total return
    honest. Cost basis is deliberately NOT reduced: cash dividends are income,
    not a return of the purchase price (exit ``net_pnl`` therefore excludes
    dividends; portfolio equity includes them).

Refused on holdings
-------------------
``BONUS_AND_CAPITALIZATION`` (送股/转增) and ``RIGHTS_ISSUE`` (配股)
    Both change the share count and/or require a subscription decision the Host
    has no authority to make. They are refused with
    :class:`UnsupportedCorporateActionError` **when a position is actually
    held** on the ex-date, which aborts the run before publication. Runs whose
    holdings are unaffected are not blocked, and no result is ever produced
    with silently ignored share-count changes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from nooshare_core.backtest.accounting.money import D

CASH_DIVIDEND = "cash_dividend"
BONUS_AND_CAPITALIZATION = "bonus_and_capitalization"
RIGHTS_ISSUE = "rights_issue"

SUPPORTED_KINDS = (CASH_DIVIDEND, BONUS_AND_CAPITALIZATION)
KNOWN_KINDS = (CASH_DIVIDEND, BONUS_AND_CAPITALIZATION, RIGHTS_ISSUE)


class UnsupportedCorporateActionError(RuntimeError):
    """A held position is affected by a corporate action the Host cannot book."""


@dataclass(frozen=True)
class CorporateActionEvent:
    """One account-affecting event, already converted to per-share units.

    ``cash_per_share`` and ``shares_per_share`` are per one held share. The
    source stores per-10-share terms; the loader divides exactly once, so the
    kernel never re-derives units.
    """

    listing_id: str
    ex_date: date
    kind: str
    cash_per_share: Decimal = Decimal("0")
    shares_per_share: Decimal = Decimal("0")
    rights_price: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        if self.kind not in KNOWN_KINDS:
            raise ValueError(
                f"unknown corporate action kind {self.kind!r}; "
                f"expected one of {', '.join(KNOWN_KINDS)}"
            )
        for name in ("cash_per_share", "shares_per_share", "rights_price"):
            object.__setattr__(self, name, D(getattr(self, name)))
        if not self.cash_per_share.is_finite() or self.cash_per_share < 0:
            raise ValueError(
                f"cash_per_share must be finite and non-negative, "
                f"got {self.cash_per_share!r}"
            )
