"""Decimal conversion and quantization primitives for the B1 migration.

These are the only sanctioned entry points for turning a numeric input into a
``Decimal`` and for rounding a value at a storage/output boundary.

Critical constraint -- DO NOT QUANTIZE IN ``D()``:
    ``D`` converts representation only; it keeps full Decimal precision.
    Intermediate quantities (e.g. the running weighted ``average_cost`` in a
    ledger) must stay unquantized until the value is finally persisted or
    emitted. Quantizing every intermediate step distorts cumulative results:
    the stage-1 oracle measured a 0.00115 difference between an unquantized
    weighted average and a prematurely quantized one. Call ``q6`` / ``q2`` only
    at the final column or output boundary.

Precision policy (architect ruling):
    money and prices -> 6 decimals (matches ``costs.py`` round(x, 6));
    price-limit reference prices -> 2 decimals (matches ``rules.py`` round(x, 2)).

Float conversion goes through ``str(value)`` -- ``Decimal(0.1)`` would import
the binary-float artifact ``0.1000000000000000055511151231257827021181583404541015625``,
whereas ``Decimal(str(0.1))`` is exactly ``Decimal('0.1')``.

Standard Decimal semantics are preserved rather than masked:
    * negative zero keeps its sign (``D(-0.0)`` -> ``Decimal('-0.0')``);
    * NaN / Infinity propagate through ``D``;
    * quantizing NaN yields NaN; quantizing Infinity raises
      ``decimal.InvalidOperation`` (standard behaviour, not silently clamped);
    * very small values quantize to zero at the selected precision (half-up).

Arithmetic after conversion uses the active decimal context (default 28-digit
precision); each module that migrates should not silently change that context.
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

Q6 = Decimal("0.000001")
Q2 = Decimal("0.01")


def D(value: float | str | int | Decimal) -> Decimal:
    """Convert a supported numeric value to Decimal without quantizing it.

    Args:
        value: float, str, int or Decimal. ``bool`` is accepted as an ``int``
            (True -> 1, False -> 0), consistent with Python's type hierarchy.

    Returns:
        An exact Decimal representation. Floats are routed through ``str``.

    Raises:
        TypeError: for any unsupported input type (including ``None``).
    """
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        return Decimal(int(value))
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, str):
        return Decimal(value)
    raise TypeError(
        f"D() accepts float, str, int or Decimal, got {type(value).__name__}"
    )


def q6(value: float | str | int | Decimal) -> Decimal:
    """Quantize to 6 decimals with ROUND_HALF_UP (money and price columns)."""
    return D(value).quantize(Q6, rounding=ROUND_HALF_UP)


def q2(value: float | str | int | Decimal) -> Decimal:
    """Quantize to 2 decimals with ROUND_HALF_UP (price-limit reference prices)."""
    return D(value).quantize(Q2, rounding=ROUND_HALF_UP)


__all__ = ["D", "Q2", "Q6", "q2", "q6"]
