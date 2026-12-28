"""跨仓 DTO 契约（Phase 0 冻结）。

权威边界：
- nooshare-strategy 拥有领域数据和 DTO 定义
- Catalog API（本仓库 catalog_api.py）返回 DTO 格式
- nooshare 前端（types.ts）消费 DTO，不猜字段、不补算

symbol 构造规则：f"{exchange}{canonical_id}"（与前端 ChartView 现有用法一致）
"""
from __future__ import annotations

from dataclasses import dataclass, asdict, fields
from typing import Any


# ─────────────────────────────────────────────────────────
# symbol 构造
# ─────────────────────────────────────────────────────────

def make_symbol(exchange: str, canonical_id: str) -> str:
    """构造证券显示符号：exchange + canonical_id（如 sz000001）。"""
    return f"{exchange}{canonical_id}"


# ─────────────────────────────────────────────────────────
# DTO 定义（与前端 types.ts 一一对应）
# ─────────────────────────────────────────────────────────

@dataclass
class SignalDTO:
    signal_id: str
    canonical_id: str
    exchange: str
    symbol: str | None
    signal_date: str
    feature_values: dict[str, float] | None = None
    reason_codes: list[str] | None = None


@dataclass
class OrderDTO:
    order_id: str
    signal_id: str
    decision_date: str
    date: str
    symbol: str
    canonical_id: str
    exchange: str
    side: str  # BUY | SELL
    requested_shares: int
    filled_shares: int
    status: str
    reason: str
    target_weight: float | None = None


@dataclass
class FillDTO:
    fill_id: str
    order_id: str
    date: str
    symbol: str
    side: str  # BUY | SELL（从 order JOIN 获取）
    shares: int
    price: float
    commission: float
    stamp_duty: float
    transfer_fee: float
    slippage: float


@dataclass
class TradeDTO:
    trade_id: str
    symbol: str
    canonical_id: str | None
    exchange: str | None
    initial_signal_id: str | None
    opened_date: str
    closed_date: str | None
    status: str  # OPEN | CLOSED | UNRESOLVED
    entry_qty: int
    exit_qty: int
    open_qty: int  # 计算字段：entry_qty - exit_qty
    avg_entry_price: float
    avg_exit_price: float
    gross_pnl: float
    net_pnl: float
    gross_return: float
    net_return: float
    total_cost: float
    holding_days: int
    exit_reason: str


@dataclass
class TradeFillAllocationDTO:
    trade_id: str
    fill_id: str
    allocation_role: str  # ENTRY | EXIT
    allocated_qty: int


@dataclass
class EquityPointDTO:
    date: str
    cash: float
    market_value: float
    total_asset: float
    nav: float
    cumulative_return: float


@dataclass
class ExitEventDTO:
    exit_event_id: str
    trade_id: str
    decision_date: str
    reason: str
    reference_price: float
    stop_price: float
    take_price: float
    status: str
    created_at: str


# ─────────────────────────────────────────────────────────
# DB Row → DTO 转换
# ─────────────────────────────────────────────────────────

def _str_date(val: Any) -> str:
    """date/datetime/int → str（YYYY-MM-DD 或 YYYYMMDD）。"""
    if val is None:
        return ""
    if hasattr(val, "isoformat"):
        return val.isoformat()
    return str(val)


def _int_val(val: Any) -> int:
    if val is None:
        return 0
    return int(val)


def _float_val(val: Any) -> float:
    if val is None:
        return 0.0
    return float(val)


def signal_from_row(row: dict) -> dict:
    """run_signal row → SignalDTO dict。"""
    exchange = row.get("exchange", "")
    canonical_id = row.get("canonical_id", "")
    return asdict(SignalDTO(
        signal_id=str(row.get("signal_id", "")),
        canonical_id=canonical_id,
        exchange=exchange,
        symbol=make_symbol(exchange, canonical_id) if exchange and canonical_id else None,
        signal_date=_str_date(row.get("signal_date")),
        feature_values=row.get("feature_values"),
        reason_codes=row.get("reason_codes"),
    ))


def order_from_row(row: dict) -> dict:
    """run_order row → OrderDTO dict。"""
    exchange = row.get("exchange", "")
    canonical_id = row.get("canonical_id", "")
    return asdict(OrderDTO(
        order_id=str(row.get("order_id", "")),
        signal_id=str(row.get("signal_id", "")),
        decision_date=_str_date(row.get("decision_date")),
        date=_str_date(row.get("order_date")),  # 改名：order_date → date
        symbol=make_symbol(exchange, canonical_id),
        canonical_id=canonical_id,
        exchange=exchange,
        side=row.get("side", ""),
        requested_shares=_int_val(row.get("requested_qty")),  # 改名
        filled_shares=_int_val(row.get("filled_qty")),  # 改名
        status=row.get("status", ""),
        reason=row.get("reject_reason") or "",  # 改名
        target_weight=_float_val(row.get("target_weight")) if row.get("target_weight") else None,
    ))


def fill_from_row(fill_row: dict, order_row: dict) -> dict:
    """run_fill row + 对应 order row → FillDTO dict。

    fill 表无 exchange/canonical_id/side，需从 order JOIN 获取。
    """
    exchange = order_row.get("exchange", "")
    canonical_id = order_row.get("canonical_id", "")
    return asdict(FillDTO(
        fill_id=str(fill_row.get("fill_id", "")),
        order_id=str(fill_row.get("order_id", "")),
        date=_str_date(fill_row.get("fill_date")),  # 改名
        symbol=make_symbol(exchange, canonical_id),  # 从 order 构造
        side=order_row.get("side", ""),  # 从 order JOIN
        shares=_int_val(fill_row.get("filled_qty")),  # 改名
        price=_float_val(fill_row.get("fill_price")),  # 改名
        commission=_float_val(fill_row.get("commission")),
        stamp_duty=_float_val(fill_row.get("stamp_duty")),
        transfer_fee=_float_val(fill_row.get("transfer_fee")),
        slippage=_float_val(fill_row.get("slippage_cost")),  # 改名
    ))


def trade_from_row(row: dict) -> dict:
    """run_trade row → TradeDTO dict。"""
    exchange = row.get("exchange", "") or ""
    canonical_id = row.get("canonical_id", "") or ""
    entry_qty = _int_val(row.get("entry_qty"))
    exit_qty = _int_val(row.get("exit_qty"))
    return asdict(TradeDTO(
        trade_id=str(row.get("trade_id", "")),
        symbol=make_symbol(exchange, canonical_id) if exchange and canonical_id else "",
        canonical_id=canonical_id or None,
        exchange=exchange or None,
        initial_signal_id=str(row["initial_signal_id"]) if row.get("initial_signal_id") else None,
        opened_date=_str_date(row.get("opened_date")),
        closed_date=_str_date(row.get("closed_date")) if row.get("closed_date") else None,
        status=row.get("status", ""),
        entry_qty=entry_qty,
        exit_qty=exit_qty,
        open_qty=entry_qty - exit_qty,  # 计算字段
        avg_entry_price=_float_val(row.get("avg_entry_price")),
        avg_exit_price=_float_val(row.get("avg_exit_price")),
        gross_pnl=_float_val(row.get("gross_pnl")),
        net_pnl=_float_val(row.get("net_pnl")),
        gross_return=_float_val(row.get("gross_return")),
        net_return=_float_val(row.get("net_return")),
        total_cost=_float_val(row.get("total_cost")),
        holding_days=_int_val(row.get("holding_days")),
        exit_reason=row.get("exit_reason") or "",
    ))


def allocation_from_row(row: dict) -> dict:
    """run_trade_fill row → TradeFillAllocationDTO dict。"""
    return asdict(TradeFillAllocationDTO(
        trade_id=str(row.get("trade_id", "")),
        fill_id=str(row.get("fill_id", "")),
        allocation_role=row.get("allocation_role", ""),
        allocated_qty=_int_val(row.get("allocated_qty")),
    ))


def equity_from_row(row: dict) -> dict:
    """run_equity_point row → EquityPointDTO dict。"""
    return asdict(EquityPointDTO(
        date=_str_date(row.get("date")),
        cash=_float_val(row.get("cash")),
        market_value=_float_val(row.get("market_value")),
        total_asset=_float_val(row.get("total_asset")),
        nav=_float_val(row.get("nav")),
        cumulative_return=_float_val(row.get("cumulative_return")),
    ))


def exit_event_from_row(row: dict) -> dict:
    """run_exit_event row → ExitEventDTO dict。"""
    return asdict(ExitEventDTO(
        exit_event_id=str(row.get("exit_event_id", "")),
        trade_id=str(row.get("trade_id", "")),
        decision_date=_str_date(row.get("decision_date")),
        reason=row.get("reason", ""),
        reference_price=_float_val(row.get("reference_price")),
        stop_price=_float_val(row.get("stop_price")),
        take_price=_float_val(row.get("take_price")),
        status=row.get("status", ""),
        created_at=_str_date(row.get("created_at")),
    ))


# ─────────────────────────────────────────────────────────
# DTO 字段清单（供 Contract Test 使用）
# ─────────────────────────────────────────────────────────

DTO_FIELD_NAMES = {
    "Signal": {f.name for f in fields(SignalDTO)},
    "Order": {f.name for f in fields(OrderDTO)},
    "Fill": {f.name for f in fields(FillDTO)},
    "Trade": {f.name for f in fields(TradeDTO)},
    "TradeFillAllocation": {f.name for f in fields(TradeFillAllocationDTO)},
    "EquityPoint": {f.name for f in fields(EquityPointDTO)},
    "ExitEvent": {f.name for f in fields(ExitEventDTO)},
}
