"""Shared physical type contracts for the backtest domain.

Single source for the money / price / ratio / quantity column types so every
backtest fact table stores amounts with the same precision and no table drifts
into float. Per the Warehouse numeric type contract: prices, amounts and ratios
are ``Decimal`` over NUMERIC; share counts are ``int``.

Precision: NUMERIC(28,8) for money and prices (matches backtest_run since
revision 0005 and the kernel's 6-decimal rounding boundary with headroom),
NUMERIC(20,8) for dimensionless ratios and weights.
"""

from sqlalchemy import BigInteger, Integer, Numeric
from sqlalchemy.dialects.postgresql import UUID

MONEY = Numeric(28, 8)
PRICE = Numeric(28, 8)
RATIO = Numeric(20, 8)
SHARES = Integer
VOLUME = BigInteger
LISTING_ID = UUID(as_uuid=True)

__all__ = ["LISTING_ID", "MONEY", "PRICE", "RATIO", "SHARES", "VOLUME"]
