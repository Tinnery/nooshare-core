"""Phase 0 Contract Test：验证 DTO 契约与前端 types.ts 一致。

验收标准：
1. DTO 字段与前端 types.ts 接口字段一一对应
2. symbol 构造规则一致（exchange + canonical_id）
3. DB row → DTO 转换函数正确处理字段改名
4. 不依赖数据库，纯 schema 校验
"""
import pytest
from datetime import date, datetime
from decimal import Decimal

from nooshare_core.strategy.contract.dto import (
    make_symbol,
    signal_from_row,
    order_from_row,
    fill_from_row,
    trade_from_row,
    allocation_from_row,
    equity_from_row,
    exit_event_from_row,
    DTO_FIELD_NAMES,
    SignalDTO,
    OrderDTO,
    FillDTO,
    TradeDTO,
    TradeFillAllocationDTO,
    EquityPointDTO,
    ExitEventDTO,
)


# ─────────────────────────────────────────────────────────
# 1. symbol 构造规则
# ─────────────────────────────────────────────────────────

class TestSymbolConstruction:
    def test_make_symbol_basic(self):
        """symbol = exchange + canonical_id"""
        assert make_symbol("sz", "000001") == "sz000001"
        assert make_symbol("sh", "600000") == "sh600000"
        assert make_symbol("bj", "430047") == "bj430047"

    def test_make_symbol_empty(self):
        """空值处理"""
        assert make_symbol("", "000001") == "000001"
        assert make_symbol("sz", "") == "sz"
        assert make_symbol("", "") == ""


# ─────────────────────────────────────────────────────────
# 2. DTO 字段与前端 types.ts 对齐
# ─────────────────────────────────────────────────────────

class TestDTOFieldAlignment:
    """验证 DTO 字段覆盖前端 types.ts 的所有必需字段。"""

    def test_order_dto_has_frontend_fields(self):
        """OrderDTO 必须包含前端 Order 接口的所有字段"""
        expected = {
            "order_id", "signal_id", "decision_date", "date", "symbol",
            "canonical_id", "exchange", "side", "requested_shares",
            "filled_shares", "status", "reason",
        }
        actual = DTO_FIELD_NAMES["Order"]
        # target_weight 是可选字段
        assert expected.issubset(actual), f"Missing: {expected - actual}"

    def test_fill_dto_has_frontend_fields(self):
        """FillDTO 必须包含前端 Fill 接口的所有字段"""
        expected = {
            "fill_id", "order_id", "date", "symbol", "side", "shares",
            "price", "commission", "stamp_duty", "transfer_fee", "slippage",
        }
        actual = DTO_FIELD_NAMES["Fill"]
        assert expected.issubset(actual), f"Missing: {expected - actual}"

    def test_trade_dto_has_frontend_fields(self):
        """TradeDTO 必须包含前端 Trade 接口的所有字段"""
        expected = {
            "trade_id", "symbol", "canonical_id", "exchange",
            "initial_signal_id", "opened_date", "closed_date", "status",
            "entry_qty", "exit_qty", "open_qty", "avg_entry_price",
            "avg_exit_price", "gross_pnl", "net_pnl", "gross_return",
            "net_return", "total_cost", "holding_days", "exit_reason",
        }
        actual = DTO_FIELD_NAMES["Trade"]
        assert expected.issubset(actual), f"Missing: {expected - actual}"

    def test_allocation_dto_has_frontend_fields(self):
        """TradeFillAllocationDTO 必须包含前端接口字段"""
        expected = {"trade_id", "fill_id", "allocation_role", "allocated_qty"}
        actual = DTO_FIELD_NAMES["TradeFillAllocation"]
        assert expected.issubset(actual), f"Missing: {expected - actual}"

    def test_signal_dto_has_symbol(self):
        """SignalDTO 必须包含 symbol（前端可选但应提供）"""
        assert "symbol" in DTO_FIELD_NAMES["Signal"]


# ─────────────────────────────────────────────────────────
# 3. DB Row → DTO 转换
# ─────────────────────────────────────────────────────────

class TestRowToDTOConversion:
    """验证 DB row → DTO 转换正确处理字段改名和类型转换。"""

    def test_signal_from_row(self):
        """run_signal row → SignalDTO"""
        row = {
            "signal_id": "123e4567-e89b-12d3-a456-426614174000",
            "exchange": "sz",
            "canonical_id": "000001",
            "signal_date": date(2025, 1, 15),
            "feature_values": {"zscore_5": 2.5},
            "reason_codes": ["PRICE_ZSCORE_5_HIGH"],
        }
        dto = signal_from_row(row)
        assert dto["signal_id"] == "123e4567-e89b-12d3-a456-426614174000"
        assert dto["exchange"] == "sz"
        assert dto["canonical_id"] == "000001"
        assert dto["symbol"] == "sz000001"
        assert dto["signal_date"] == "2025-01-15"
        assert dto["feature_values"] == {"zscore_5": 2.5}
        assert dto["reason_codes"] == ["PRICE_ZSCORE_5_HIGH"]

    def test_order_from_row_field_rename(self):
        """run_order row → OrderDTO：字段改名验证"""
        row = {
            "order_id": "aaa",
            "signal_id": "bbb",
            "exchange": "sh",
            "canonical_id": "600000",
            "decision_date": date(2025, 1, 10),
            "order_date": date(2025, 1, 11),  # DB: order_date → DTO: date
            "side": "BUY",
            "requested_qty": 1000,  # DB: requested_qty → DTO: requested_shares
            "filled_qty": 1000,  # DB: filled_qty → DTO: filled_shares
            "status": "FILLED",
            "reject_reason": None,  # DB: reject_reason → DTO: reason
        }
        dto = order_from_row(row)
        assert dto["date"] == "2025-01-11"  # 改名
        assert dto["symbol"] == "sh600000"  # 构造
        assert dto["requested_shares"] == 1000  # 改名
        assert dto["filled_shares"] == 1000  # 改名
        assert dto["reason"] == ""  # 改名 + None → ""

    def test_fill_from_row_join_order(self):
        """run_fill row + order row → FillDTO：从 order JOIN 获取 side/身份"""
        fill_row = {
            "fill_id": "fff",
            "order_id": "aaa",
            "fill_date": date(2025, 1, 11),  # DB: fill_date → DTO: date
            "filled_qty": 1000,  # DB: filled_qty → DTO: shares
            "fill_price": 10.5,  # DB: fill_price → DTO: price
            "commission": 5.0,
            "stamp_duty": 0.0,
            "transfer_fee": 0.1,
            "slippage_cost": 0.5,  # DB: slippage_cost → DTO: slippage
        }
        order_row = {
            "order_id": "aaa",
            "exchange": "sz",
            "canonical_id": "000001",
            "side": "BUY",
        }
        dto = fill_from_row(fill_row, order_row)
        assert dto["date"] == "2025-01-11"  # 改名
        assert dto["symbol"] == "sz000001"  # 从 order 构造
        assert dto["side"] == "BUY"  # 从 order JOIN
        assert dto["shares"] == 1000  # 改名
        assert dto["price"] == 10.5  # 改名
        assert dto["slippage"] == 0.5  # 改名

    def test_trade_from_row_open_qty_calculation(self):
        """run_trade row → TradeDTO：open_qty = entry_qty - exit_qty"""
        row = {
            "trade_id": "ttt",
            "exchange": "sz",
            "canonical_id": "000001",
            "initial_signal_id": "sss",
            "opened_date": date(2025, 1, 11),
            "closed_date": None,
            "status": "OPEN",
            "entry_qty": 1000,
            "exit_qty": 0,
            "avg_entry_price": 10.5,
            "avg_exit_price": 0.0,
            "gross_pnl": 0.0,
            "net_pnl": 0.0,
            "gross_return": 0.0,
            "net_return": 0.0,
            "total_cost": 5.6,
            "holding_days": 5,
            "exit_reason": None,
        }
        dto = trade_from_row(row)
        assert dto["symbol"] == "sz000001"  # 构造
        assert dto["open_qty"] == 1000  # 计算：1000 - 0
        assert dto["closed_date"] is None
        assert dto["exit_reason"] == ""  # None → ""

    def test_trade_from_row_closed(self):
        """CLOSED Trade：open_qty = 0"""
        row = {
            "trade_id": "ttt",
            "exchange": "sh",
            "canonical_id": "600000",
            "initial_signal_id": "sss",
            "opened_date": date(2025, 1, 11),
            "closed_date": date(2025, 1, 20),
            "status": "CLOSED",
            "entry_qty": 1000,
            "exit_qty": 1000,
            "avg_entry_price": 10.5,
            "avg_exit_price": 11.0,
            "gross_pnl": 500.0,
            "net_pnl": 490.0,
            "gross_return": 0.0476,
            "net_return": 0.0467,
            "total_cost": 10.0,
            "holding_days": 9,
            "exit_reason": "TAKE_PROFIT",
        }
        dto = trade_from_row(row)
        assert dto["open_qty"] == 0  # 计算：1000 - 1000
        assert dto["closed_date"] == "2025-01-20"
        assert dto["exit_reason"] == "TAKE_PROFIT"

    def test_allocation_from_row(self):
        """run_trade_fill row → TradeFillAllocationDTO"""
        row = {
            "trade_id": "ttt",
            "fill_id": "fff",
            "allocation_role": "ENTRY",
            "allocated_qty": 1000,
        }
        dto = allocation_from_row(row)
        assert dto["trade_id"] == "ttt"
        assert dto["fill_id"] == "fff"
        assert dto["allocation_role"] == "ENTRY"
        assert dto["allocated_qty"] == 1000

    def test_equity_from_row(self):
        """run_equity_point row → EquityPointDTO"""
        row = {
            "date": date(2025, 1, 15),
            "cash": 100000.0,
            "market_value": 50000.0,
            "total_asset": 150000.0,
            "nav": 1.5,
            "cumulative_return": 0.5,
        }
        dto = equity_from_row(row)
        assert dto["date"] == "2025-01-15"
        assert dto["cash"] == 100000.0
        assert dto["nav"] == 1.5

    def test_exit_event_from_row(self):
        """run_exit_event row → ExitEventDTO"""
        row = {
            "exit_event_id": "eee",
            "trade_id": "ttt",
            "decision_date": date(2025, 1, 15),
            "reason": "STOP_LOSS",
            "reference_price": 10.0,
            "stop_price": 9.5,
            "take_price": 12.0,
            "status": "complete",
            "created_at": datetime(2025, 1, 15, 15, 30, 0),
        }
        dto = exit_event_from_row(row)
        assert dto["exit_event_id"] == "eee"
        assert dto["trade_id"] == "ttt"
        assert dto["decision_date"] == "2025-01-15"
        assert dto["reason"] == "STOP_LOSS"


# ─────────────────────────────────────────────────────────
# 4. 类型转换边界
# ─────────────────────────────────────────────────────────

class TestTypeConversion:
    """验证类型转换的边界情况。"""

    def test_date_to_string(self):
        """date/datetime/int → str"""
        row = {
            "signal_id": "s",
            "exchange": "sz",
            "canonical_id": "000001",
            "signal_date": date(2025, 1, 15),
        }
        dto = signal_from_row(row)
        assert isinstance(dto["signal_date"], str)
        assert dto["signal_date"] == "2025-01-15"

    def test_decimal_to_float(self):
        """Decimal → float（PG NUMERIC 类型）"""
        row = {
            "trade_id": "t",
            "exchange": "sz",
            "canonical_id": "000001",
            "initial_signal_id": None,
            "opened_date": date(2025, 1, 11),
            "closed_date": None,
            "status": "OPEN",
            "entry_qty": 1000,
            "exit_qty": 0,
            "avg_entry_price": Decimal("10.5"),  # PG NUMERIC
            "avg_exit_price": Decimal("0.0"),
            "gross_pnl": Decimal("0.0"),
            "net_pnl": Decimal("0.0"),
            "gross_return": Decimal("0.0"),
            "net_return": Decimal("0.0"),
            "total_cost": Decimal("5.6"),
            "holding_days": 5,
            "exit_reason": None,
        }
        dto = trade_from_row(row)
        assert isinstance(dto["avg_entry_price"], float)
        assert dto["avg_entry_price"] == 10.5

    def test_none_to_zero(self):
        """None 数值 → 0"""
        row = {
            "trade_id": "t",
            "exchange": "sz",
            "canonical_id": "000001",
            "initial_signal_id": None,
            "opened_date": date(2025, 1, 11),
            "closed_date": None,
            "status": "OPEN",
            "entry_qty": None,  # None → 0
            "exit_qty": None,
            "avg_entry_price": None,
            "avg_exit_price": None,
            "gross_pnl": None,
            "net_pnl": None,
            "gross_return": None,
            "net_return": None,
            "total_cost": None,
            "holding_days": None,
            "exit_reason": None,
        }
        dto = trade_from_row(row)
        assert dto["entry_qty"] == 0
        assert dto["exit_qty"] == 0
        assert dto["open_qty"] == 0  # 0 - 0
        assert dto["avg_entry_price"] == 0.0


# ─────────────────────────────────────────────────────────
# 5. 契约完整性
# ─────────────────────────────────────────────────────────

class TestContractCompleteness:
    """验证 DTO 契约覆盖所有前端需要的实体。"""

    def test_all_dto_types_defined(self):
        """所有前端需要的 DTO 类型都已定义"""
        assert "Signal" in DTO_FIELD_NAMES
        assert "Order" in DTO_FIELD_NAMES
        assert "Fill" in DTO_FIELD_NAMES
        assert "Trade" in DTO_FIELD_NAMES
        assert "TradeFillAllocation" in DTO_FIELD_NAMES
        assert "EquityPoint" in DTO_FIELD_NAMES
        assert "ExitEvent" in DTO_FIELD_NAMES

    def test_symbol_present_in_key_entities(self):
        """Order/Fill/Trade 都必须有 symbol 字段（前端 ChartView 用）"""
        assert "symbol" in DTO_FIELD_NAMES["Order"]
        assert "symbol" in DTO_FIELD_NAMES["Fill"]
        assert "symbol" in DTO_FIELD_NAMES["Trade"]

    def test_side_present_in_order_and_fill(self):
        """Order 和 Fill 都必须有 side 字段"""
        assert "side" in DTO_FIELD_NAMES["Order"]
        assert "side" in DTO_FIELD_NAMES["Fill"]
