"""Independent accounting validation of a canonical BacktestResult.

Every invariant here is recomputed from the raw event lists (orders, fills,
trades, allocations, ledger, snapshots, equity points). The engine and its ledger
are never asked whether they agree with themselves — that would be a self-test,
not a validation. Each check produces a persisted outcome, so a reader can see
*which* invariants were verified for a run and which failed; a failed check is
stored as FAIL, never omitted.

Tolerance: the canonical kernel computes money in float and rounds at 6 decimals,
so recomputed sums are compared within one quantum (1e-6). Results that differ by
more than that are real accounting errors, not representation noise.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from nooshare_core.backtest.accounting.money import D, q6
from nooshare_core.backtest.domain.models import BacktestResult

TOLERANCE = Decimal("0.000001")

PASS = "PASS"
FAIL = "FAIL"

CHECK_CASH_RECONCILIATION = "cash_reconciliation"
CHECK_EQUITY_IDENTITY = "equity_identity"
CHECK_FILL_REFERENCES_ORDER = "fill_references_order"
CHECK_NO_OVERFILL = "no_overfill"
CHECK_ORDER_STATUS_CONSISTENCY = "order_status_consistency"
CHECK_POSITION_CONSISTENCY = "position_consistency"
CHECK_TRADE_TRACEABILITY = "trade_traceability"
CHECK_ALLOCATION_WITHIN_FILL = "allocation_within_fill"
CHECK_UNEXECUTED_HAS_REASON = "unexecuted_has_reason"


@dataclass(frozen=True)
class CheckOutcome:
    """One validation check outcome (persisted to backtest.validation_result)."""

    check_id: str
    status: str
    expected: str
    actual: str
    message: str = ""

    @property
    def passed(self) -> bool:
        return self.status == PASS


def _outcome(
    check_id: str, expected: object, actual: object, problems: list[str]
) -> CheckOutcome:
    return CheckOutcome(
        check_id=check_id,
        status=PASS if not problems else FAIL,
        expected=str(expected),
        actual=str(actual),
        message="; ".join(problems),
    )


def _close_enough(left: Decimal, right: Decimal) -> bool:
    return abs(q6(left) - q6(right)) <= TOLERANCE


def check_cash_reconciliation(
    result: BacktestResult, initial_cash: Decimal, final_cash: Decimal
) -> CheckOutcome:
    """initial cash + every fill's net cash + non-trade cash == final cash.

    Non-trade cash movements are the ledger's ``CASH`` rows (ex-date cash
    dividends). BUY/SELL/MARK rows mirror fills and marking and must NOT be
    added again — that would double count.
    """
    non_trade_cash = sum(
        (D(entry.cash_delta) for entry in result.ledger if entry.kind == "CASH"),
        Decimal("0"),
    )
    total = (
        D(initial_cash)
        + sum((D(f.net_cash) for f in result.fills), Decimal("0"))
        + non_trade_cash
    )
    problems = [] if _close_enough(total, D(final_cash)) else [
        f"initial+fills+non_trade_cash={q6(total)} != final_cash={q6(final_cash)}"
    ]
    return _outcome(CHECK_CASH_RECONCILIATION, q6(total), q6(final_cash), problems)


def check_equity_identity(result: BacktestResult, final_equity: Decimal) -> CheckOutcome:
    """last equity point: cash + sum(position market value) == total asset."""
    if not result.equity_curve:
        return _outcome(
            CHECK_EQUITY_IDENTITY, q6(final_equity), q6(final_equity),
            ["no equity curve produced"],
        )
    last = result.equity_curve[-1]
    market_value = sum(
        (
            D(s.market_value)
            for s in result.positions
            if s.date == last.date and s.shares > 0
        ),
        Decimal("0"),
    )
    recomputed = D(last.cash) + market_value
    problems: list[str] = []
    if not _close_enough(recomputed, D(last.total_asset)):
        problems.append(
            f"cash+market_value={q6(recomputed)} != total_asset={q6(D(last.total_asset))}"
        )
    if not _close_enough(D(last.total_asset), D(final_equity)):
        problems.append(
            f"last total_asset={q6(D(last.total_asset))} != final_equity={q6(final_equity)}"
        )
    return _outcome(CHECK_EQUITY_IDENTITY, q6(recomputed), q6(D(last.total_asset)), problems)


def check_fill_references_order(result: BacktestResult) -> CheckOutcome:
    """every Fill points at an existing Order and never exceeds its request."""
    orders = {o.order_id: o for o in result.orders}
    filled_by_order: dict[str, int] = defaultdict(int)
    problems: list[str] = []
    for fill in result.fills:
        order = orders.get(fill.order_id)
        if order is None:
            problems.append(f"fill {fill.fill_id} references unknown order {fill.order_id}")
            continue
        filled_by_order[fill.order_id] += fill.shares
    for order_id, filled in sorted(filled_by_order.items()):
        order = orders[order_id]
        if filled > order.requested_shares:
            problems.append(
                f"order {order_id} filled {filled} > requested {order.requested_shares}"
            )
        if order.filled_shares != filled:
            problems.append(
                f"order {order_id} reports filled_shares={order.filled_shares} "
                f"but its fills sum to {filled}"
            )
    return _outcome(
        CHECK_FILL_REFERENCES_ORDER,
        f"{len(result.fills)} fills linked",
        f"{len(problems)} problem(s)",
        problems,
    )


def check_no_overfill(result: BacktestResult) -> CheckOutcome:
    """per-order cumulative fill quantity never exceeds the requested quantity."""
    requested = {o.order_id: o.requested_shares for o in result.orders}
    filled: dict[str, int] = defaultdict(int)
    for fill in result.fills:
        filled[fill.order_id] += fill.shares
    problems = [
        f"order {order_id} overfilled {qty} > {requested.get(order_id, 0)}"
        for order_id, qty in sorted(filled.items())
        if qty > requested.get(order_id, 0)
    ]
    return _outcome(CHECK_NO_OVERFILL, "0 overfilled orders", len(problems), problems)


def check_order_status_consistency(result: BacktestResult) -> CheckOutcome:
    """order status agrees with its filled quantity; blocked orders carry a reason."""
    problems: list[str] = []
    for order in result.orders:
        if order.status == "FILLED" and not (
            order.filled_shares == order.requested_shares and order.filled_shares > 0
        ):
            problems.append(f"order {order.order_id} FILLED with {order.filled_shares}")
        elif order.status == "PARTIALLY_FILLED" and not (
            0 < order.filled_shares < order.requested_shares
        ):
            problems.append(
                f"order {order.order_id} PARTIALLY_FILLED with {order.filled_shares}"
                f"/{order.requested_shares}"
            )
        elif order.status in ("REJECTED", "SKIPPED", "CANCELLED"):
            if order.filled_shares != 0:
                problems.append(
                    f"order {order.order_id} {order.status} but filled {order.filled_shares}"
                )
            if not order.reason:
                problems.append(f"order {order.order_id} {order.status} without a reason")
    return _outcome(
        CHECK_ORDER_STATUS_CONSISTENCY,
        f"{len(result.orders)} orders consistent",
        len(problems),
        problems,
    )


def check_position_consistency(result: BacktestResult) -> CheckOutcome:
    """final holdings equal buys minus sells per listing, derived from fills only."""
    net: dict[str, int] = defaultdict(int)
    for fill in result.fills:
        net[fill.symbol] += fill.shares if fill.side == "BUY" else -fill.shares
    if not result.equity_curve:
        return _outcome(CHECK_POSITION_CONSISTENCY, "no equity curve", "unchecked", [])
    last_date = result.equity_curve[-1].date
    held = {
        s.symbol: s.shares
        for s in result.positions
        if s.date == last_date and s.shares > 0
    }
    expected = {symbol: qty for symbol, qty in net.items() if qty > 0}
    problems = [] if expected == held else [f"derived={expected} snapshots={held}"]
    return _outcome(CHECK_POSITION_CONSISTENCY, expected, held, problems)


def check_trade_traceability(result: BacktestResult) -> CheckOutcome:
    """trade ids on fills exist as Trades, and an OPEN trade is not faked closed."""
    trades = {t.trade_id: t for t in result.trades}
    problems: list[str] = []
    for fill in result.fills:
        if fill.trade_id and fill.trade_id not in trades:
            problems.append(f"fill {fill.fill_id} references unknown trade {fill.trade_id}")
    for trade in result.trades:
        if trade.status == "CLOSED" and trade.open_qty != 0:
            problems.append(f"trade {trade.trade_id} CLOSED with open_qty={trade.open_qty}")
        if trade.status == "OPEN" and trade.closed_date is not None:
            problems.append(f"trade {trade.trade_id} OPEN but closed_date is set")
    return _outcome(
        CHECK_TRADE_TRACEABILITY,
        f"{len(trades)} trades",
        len(problems),
        problems,
    )


def check_allocation_within_fill(result: BacktestResult) -> CheckOutcome:
    """a fill's allocated quantity (entry+exit) never exceeds what it filled."""
    fill_shares = {f.fill_id: f.shares for f in result.fills}
    allocated: dict[str, int] = defaultdict(int)
    problems: list[str] = []
    for allocation in result.trade_fill_allocations:
        shares = fill_shares.get(allocation.fill_id)
        if shares is None:
            problems.append(
                f"allocation for unknown fill {allocation.fill_id} (trade {allocation.trade_id})"
            )
            continue
        allocated[allocation.fill_id] += allocation.allocated_qty
    for fill_id, qty in sorted(allocated.items()):
        if qty > fill_shares[fill_id]:
            problems.append(
                f"fill {fill_id} allocated {qty} > filled {fill_shares[fill_id]}"
            )
    return _outcome(
        CHECK_ALLOCATION_WITHIN_FILL,
        f"{len(result.trade_fill_allocations)} allocations",
        len(problems),
        problems,
    )


def check_unexecuted_has_reason(result: BacktestResult) -> CheckOutcome:
    """nothing unexecuted is silent: every deviation carries a reason."""
    problems = [
        f"deviation on {d.date}/{d.symbol} has no reason"
        for d in result.deviations
        if not d.reason
    ]
    return _outcome(
        CHECK_UNEXECUTED_HAS_REASON,
        f"{len(result.deviations)} deviations, all reasoned",
        len(problems),
        problems,
    )


def validate_result(
    result: BacktestResult,
    *,
    initial_cash: Decimal,
    final_cash: Decimal,
    final_equity: Decimal,
) -> list[CheckOutcome]:
    """Run every accounting check and return the outcomes in a stable order."""
    return [
        check_cash_reconciliation(result, initial_cash, final_cash),
        check_equity_identity(result, final_equity),
        check_fill_references_order(result),
        check_no_overfill(result),
        check_order_status_consistency(result),
        check_position_consistency(result),
        check_trade_traceability(result),
        check_allocation_within_fill(result),
        check_unexecuted_has_reason(result),
    ]


__all__ = [
    "CheckOutcome",
    "FAIL",
    "PASS",
    "TOLERANCE",
    "validate_result",
]
