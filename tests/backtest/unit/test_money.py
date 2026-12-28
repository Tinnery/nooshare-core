"""money.py primitives: exact float conversion, boundary-only quantization."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

import pytest

from nooshare_core.backtest.accounting.money import D, Q2, Q6, q2, q6


def test_d_accepts_all_supported_input_types() -> None:
    """Each supported input path produces the expected exact Decimal."""
    assert D(0.1) == Decimal("0.1")
    assert D("0.1") == Decimal("0.1")
    assert D(7) == Decimal("7")
    assert D(Decimal("2.50")) == Decimal("2.50")
    assert D(True) == Decimal("1")
    assert D(False) == Decimal("0")


def test_float_conversion_uses_str_not_binary_artifact() -> None:
    """The decisive evidence: D(0.1) is not Decimal(0.1)."""
    assert D(0.1) != Decimal(0.1)
    assert Decimal(0.1) == Decimal(
        "0.1000000000000000055511151231257827021181583404541015625"
    )
    assert D(0.1) + D(0.2) == Decimal("0.3")
    assert 0.1 + 0.2 == pytest.approx(0.3) and 0.1 + 0.2 != 0.3


@pytest.mark.parametrize("value", [None, [1], {"x": 1}, object()])
def test_d_rejects_unsupported_types(value: object) -> None:
    """Unsupported inputs fail loudly instead of being coerced."""
    with pytest.raises(TypeError, match="D\\(\\) accepts"):
        D(value)  # type: ignore[arg-type]


def test_d_does_not_quantize_intermediate_values() -> None:
    """D preserves precision; only explicit q6/q2 round at a boundary."""
    assert D("1.23456789") == Decimal("1.23456789")
    running_average = D("2101.575263") / D(200)
    assert running_average == Decimal("10.507876315")
    assert q6(running_average) == Decimal("10.507876")
    # The stage-1 oracle's 6-decimal target is reached only at the output step.
    assert D("10.507876315") != q6(D("10.507876315"))


@pytest.mark.parametrize(
    "value,expected",
    [
        ("2.0000004", "2.000000"),
        ("2.0000005", "2.000001"),
        ("-2.0000005", "-2.000001"),
        (1, "1.000000"),
    ],
)
def test_q6_uses_round_half_up(value: str | int, expected: str) -> None:
    """Half-up at 6 decimals, including the exact half-way case."""
    assert q6(value) == Decimal(expected)
    assert q6(value).as_tuple().exponent == -6


@pytest.mark.parametrize(
    "value,expected",
    [
        ("2.004", "2.00"),
        ("2.005", "2.01"),
        ("-2.005", "-2.01"),
        (7, "7.00"),
    ],
)
def test_q2_uses_round_half_up(value: str | int, expected: str) -> None:
    """Half-up at 2 decimals for price-limit reference prices."""
    assert q2(value) == Decimal(expected)
    assert q2(value).as_tuple().exponent == -2


def test_quantization_constants_match_policy() -> None:
    assert Q6 == Decimal("0.000001")
    assert Q2 == Decimal("0.01")


def test_standard_decimal_edge_semantics_are_preserved() -> None:
    """Negative zero, NaN, Infinity and tiny values follow Decimal semantics."""
    assert str(D(-0.0)) == "-0.0"
    assert D(float("nan")).is_nan()
    assert D(float("inf")).is_infinite()
    assert q6(D(float("nan"))).is_nan()
    with pytest.raises(InvalidOperation):
        q6(D(float("inf")))
    assert q6("1e-30") == Decimal("0.000000")
    assert q6("-1e-30") == Decimal("-0.000000")
