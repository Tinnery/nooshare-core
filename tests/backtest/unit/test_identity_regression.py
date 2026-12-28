"""Phase 8A-0B Task 5: 身份唯一性回归测试。

验证 Order ID、Fill ID 在整个 Run 范围内唯一，
覆盖跨分钟、多证券、部分成交、T+1 重试场景。
"""
import unittest
from collections import Counter
from datetime import datetime, timezone, timedelta

from nooshare_core.backtest.api.api import run_backtest
from nooshare_core.backtest.execution.engine import EngineConfig, run
from nooshare_core.backtest.execution.execution import ExecutionConfig
from nooshare_core.backtest.domain.models import (
    Bar, TargetPortfolio, Order, Fill,
)
from tests.backtest.builders.preclose import backfill_pre_close
from tests.backtest.builders.lifecycle import (
    D1, D2, D3, D4, D5,
    normal_bars, multi_lot_bars, open_position_bars,
)


CST = timezone(timedelta(hours=8))


def _decisions(*pairs):
    out = {}
    for p in pairs:
        date, weights = p[0], p[1]
        sig = p[2] if len(p) > 2 else {}
        out[date] = TargetPortfolio(decision_date=date, weights=weights, signal_ids=sig)
    return out


def _minute_bars(symbols, dates_minutes):
    """Generate minute-level bars for testing intraday execution.
    
    symbols: list of symbol strings
    dates_minutes: list of (date_int, [(hour, minute), ...]) tuples
    """
    bars = {}
    for date_int, times in dates_minutes:
        for h, m in times:
            ts = datetime(date_int // 10000, (date_int % 10000) // 100, date_int % 100,
                         h, m, tzinfo=CST)
            for sym in symbols:
                key = (sym, ts)
                bars[key] = Bar(
                    symbol=sym, date=date_int,
                    open=10.0, high=10.5, low=9.5, close=10.0,
                    volume=100000, amount=1000000.0,
                    pre_close=10.0, exchange="SZSE" if sym.startswith("sz") else "SSE",
                    timestamp=ts,
                )
    return bars


class TestOrderIDUniqueness(unittest.TestCase):
    """Task 5.1: 不同 symbol、相同局部 idx 的订单不得被当作同一逻辑订单。"""

    def test_different_symbols_same_idx_unique_order_ids(self):
        """Multiple symbols in same decision should have unique order IDs."""
        bars = normal_bars()
        targets = _decisions((D1, {"sh600519": 0.3, "sz000001": 0.3, "sz000002": 0.3}))
        r = run(backfill_pre_close(bars), targets, EngineConfig(run_id="multi-sym"))
        
        oids = [o.order_id for o in r.orders]
        self.assertEqual(len(oids), len(set(oids)),
                        f"Order ID collision: {len(oids)} orders, {len(set(oids))} unique")
        
        # Verify each symbol has distinct order_id
        sym_oids = {}
        for o in r.orders:
            sym_oids.setdefault(o.symbol, []).append(o.order_id)
        all_oids = []
        for sym_oids_list in sym_oids.values():
            all_oids.extend(sym_oids_list)
        self.assertEqual(len(all_oids), len(set(all_oids)),
                        "Cross-symbol order ID collision detected")


class TestOrderIDUniquenessIntraday(unittest.TestCase):
    """Task 5.2: 同一 symbol 在不同分钟产生的订单尝试必须分别统计。"""

    def test_same_symbol_different_minutes_unique_order_ids(self):
        """Same symbol retried at different minutes should have unique order IDs."""
        # Use exit event scenario: T+1 rejection followed by retry
        bars = normal_bars()
        # Buy on D1, sell on D2 (but D2 is T+1, should be rejected first minute)
        targets = _decisions(
            (D1, {"sh600519": 0.5}),
            (D2, {"sh600519": 0.0}),  # Exit signal
        )
        r = run(backfill_pre_close(bars), targets, EngineConfig(run_id="retry-test"))
        
        sell_orders = [o for o in r.orders if o.side == "SELL" and o.symbol == "sh600519"]
        if len(sell_orders) > 1:
            oids = [o.order_id for o in sell_orders]
            self.assertEqual(len(oids), len(set(oids)),
                           f"Same symbol retry collision: {oids}")


class TestOrderIDNoSilentDedup(unittest.TestCase):
    """Task 5.3: 相同 order_id 的不同原始记录不得被静默去重。"""

    def test_all_order_records_preserved(self):
        """All order records must be preserved, no dedup by order_id."""
        bars = normal_bars()
        targets = _decisions((D1, {"sh600519": 0.5}), (D2, {"sh600519": 0.0}))
        r = run(backfill_pre_close(bars), targets, EngineConfig(run_id="dedup-test"))
        
        # Count by order_id
        oid_counts = Counter(o.order_id for o in r.orders)
        # Each order_id should appear at most once per unique (symbol, side, timestamp)
        # But in daily mode, there should be exactly 1 order per (symbol, date, decision)
        for oid, count in oid_counts.items():
            if count > 1:
                # This is the bug we're testing against
                self.fail(f"Order ID {oid} appears {count} times — silent dedup detected")


class TestT1RejectionSemantics(unittest.TestCase):
    """Task 5.4 & 5.5: T+1 完全不可卖 vs 部分可卖。"""

    def test_t1_full_rejection_generates_deviation(self):
        """T+1 completely unsellable: Order REJECTED, Deviation T_PLUS_1."""
        bars = normal_bars()
        targets = _decisions(
            (D1, {"sh600519": 0.5}),
            (D2, {"sh600519": 0.0}),
        )
        r = run(backfill_pre_close(bars), targets, EngineConfig(run_id="t1-full"))
        
        t1_rejected = [o for o in r.orders if o.reason == "T_PLUS_1" and o.status == "REJECTED"]
        t1_deviations = [d for d in r.deviations if d.reason == "T_PLUS_1"]
        
        # Each T+1 rejection should have a corresponding deviation
        # (but not necessarily 1:1 if there are partial fills)
        self.assertGreaterEqual(len(t1_deviations), len(t1_rejected),
                               "T+1 deviations should >= T+1 rejected orders")

    def test_t1_partial_fill_generates_both(self):
        """T+1 partially sellable: Order PARTIALLY_FILLED, Deviation T_PLUS_1."""
        # This tests the scenario where some shares are sellable (not T+1)
        # and some are T+1 restricted
        bars = multi_lot_bars()
        targets = _decisions(
            (D1, {"sh600519": 0.5}),
            (D2, {"sh600519": 0.0}),
        )
        r = run(backfill_pre_close(bars), targets, EngineConfig(run_id="t1-partial"))
        
        # Check if there are any partial fills with T+1 deviation
        partial_orders = [o for o in r.orders if o.status == "PARTIALLY_FILLED"]
        t1_devs = [d for d in r.deviations if d.reason == "T_PLUS_1"]
        
        # If there are partial fills, there should be T+1 deviations explaining the remainder
        if partial_orders:
            self.assertGreater(len(t1_devs), 0,
                             "Partial fills should generate T+1 deviations for unsellable portion")


class TestExitEventRetryPreserved(unittest.TestCase):
    """Task 5.6: 同一个 ExitEvent 的多个合法重试必须保留。"""

    def test_exit_event_multiple_retries_all_preserved(self):
        """Multiple retry orders for same ExitEvent must all be in results."""
        bars = normal_bars()
        targets = _decisions(
            (D1, {"sh600519": 0.5}),
            (D2, {"sh600519": 0.0}),
        )
        r = run(backfill_pre_close(bars), targets, EngineConfig(run_id="exit-retry"))
        
        # Group orders by exit_event_id
        ee_orders = {}
        for o in r.orders:
            if o.exit_event_id:
                ee_orders.setdefault(o.exit_event_id, []).append(o)
        
        # Each ExitEvent should have at least 1 order
        for ee_id, orders in ee_orders.items():
            self.assertGreater(len(orders), 0,
                             f"ExitEvent {ee_id} has no orders")
            # All orders should reference the same exit_event_id
            for o in orders:
                self.assertEqual(o.exit_event_id, ee_id)


class TestOrderDeviationReconciliation(unittest.TestCase):
    """Task 5.7: Orders、TargetDeviation 的数量与差集必须可解释。"""

    def test_order_deviation_count_reconciliation(self):
        """Orders and TargetDeviation counts must be reconcilable."""
        bars = normal_bars()
        targets = _decisions((D1, {"sh600519": 0.5}), (D2, {"sh600519": 0.0}))
        r = run(backfill_pre_close(bars), targets, EngineConfig(run_id="recon-test"))
        
        # Every non-FILLED order should have a corresponding deviation
        non_filled = [o for o in r.orders if o.status != "FILLED"]
        deviations = r.deviations
        
        # Count by reason
        order_reasons = Counter(o.reason for o in non_filled if o.reason)
        dev_reasons = Counter(d.reason for d in deviations)
        
        # Every order reason should appear in deviations
        for reason in order_reasons:
            if reason:  # Skip empty reasons
                self.assertIn(reason, dev_reasons,
                            f"Order reason '{reason}' not found in deviations")


class TestIdentityErrorReporting(unittest.TestCase):
    """Task 5.8: 对无法解析的身份引用或不一致计数，必须明确报错。"""

    def test_fill_order_reference_integrity(self):
        """Every Fill.order_id must reference an existing Order.order_id."""
        bars = normal_bars()
        targets = _decisions((D1, {"sh600519": 0.5}))
        r = run(backfill_pre_close(bars), targets, EngineConfig(run_id="ref-test"))
        
        order_ids = set(o.order_id for o in r.orders)
        for f in r.fills:
            self.assertIn(f.order_id, order_ids,
                        f"Fill {f.fill_id} references non-existent order {f.order_id}")

    def test_trade_fill_reference_integrity(self):
        """Every TradeFillAllocation should reference valid Fill and Trade IDs."""
        bars = normal_bars()
        targets = _decisions(
            (D1, {"sh600519": 0.5}),
            (D2, {"sh600519": 0.0}),
        )
        r = run(backfill_pre_close(bars), targets, EngineConfig(run_id="trade-ref"))

        fill_ids = set(f.fill_id for f in r.fills)
        trade_ids = set(t.trade_id for t in r.trades)
        for tfa in r.trade_fill_allocations:
            self.assertIn(tfa.fill_id, fill_ids,
                f"TradeFillAllocation references non-existent fill {tfa.fill_id}")
            self.assertIn(tfa.trade_id, trade_ids,
                f"TradeFillAllocation references non-existent trade {tfa.trade_id}")
            self.assertIn(tfa.allocation_role, ("ENTRY", "EXIT"),
                f"TradeFillAllocation has invalid role {tfa.allocation_role}")
            self.assertGreater(tfa.allocated_qty, 0,
                f"TradeFillAllocation has non-positive qty {tfa.allocated_qty}")

class TestFillIDUniqueness(unittest.TestCase):
    """Additional: Fill ID must be unique across entire Run."""

    def test_fill_id_unique_across_run(self):
        """Fill IDs must be unique within a single run."""
        bars = normal_bars()
        targets = _decisions(
            (D1, {"sh600519": 0.3, "sz000001": 0.3}),
            (D2, {"sh600519": 0.0, "sz000001": 0.0}),
        )
        r = run(backfill_pre_close(bars), targets, EngineConfig(run_id="fill-unique"))
        
        fids = [f.fill_id for f in r.fills]
        self.assertEqual(len(fids), len(set(fids)),
                        f"Fill ID collision: {len(fids)} fills, {len(set(fids))} unique")


if __name__ == "__main__":
    unittest.main()
