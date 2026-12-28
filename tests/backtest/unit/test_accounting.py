import unittest
from decimal import Decimal

from nooshare_core.backtest.accounting.accounting import Portfolio
from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.domain.models import Fill


def make_fill(date, symbol, side, shares, px):
    bd = CostModel().breakdown(px, shares, side)
    return Fill(date, symbol, side, shares, bd["price"], bd["commission"],
                bd["stamp_duty"], bd["transfer_fee"], bd["slippage"])


class TestPortfolio(unittest.TestCase):
    def test_buy_then_sell_updates_cash_position_and_ledger(self):
        p = Portfolio(cash=100_000.0)
        buy = make_fill(20240103, "AAA", "BUY", 1_000, 10.0)
        p.apply_fill(buy)
        self.assertEqual(p.shares_of("AAA"), 1_000)
        self.assertAlmostEqual(float(p.cash), 100_000.0 + float(buy.net_cash), places=6)
        self.assertAlmostEqual(
            float(p.positions["AAA"].avg_cost), float(-buy.net_cash) / 1_000, places=6
        )
        self.assertEqual(p.bought_today("AAA", 20240103), True)
        self.assertEqual(p.bought_today("AAA", 20240104), False)

        sell = make_fill(20240104, "AAA", "SELL", 1_000, 11.0)
        p.apply_fill(sell)
        self.assertNotIn("AAA", p.positions)
        self.assertAlmostEqual(
            float(p.cash), 100_000.0 + float(buy.net_cash) + float(sell.net_cash), places=6
        )
        self.assertEqual(len(p.ledger), 2)

    def test_mark_produces_nav_and_snapshot(self):
        from tests.backtest.builders.sample import sample_bars

        bars = sample_bars()
        p = Portfolio(cash=1_000_000.0)
        point, snaps = p.mark(20240102, bars[20240102], 1_000_000.0)
        self.assertEqual(point.nav, Decimal("1"))
        self.assertEqual(point.cumulative_return, 0.0)
        self.assertEqual(snaps, [])


if __name__ == "__main__":
    unittest.main()


class TestMarkPriceFiniteGuard(unittest.TestCase):
    """mark() 对非有限价格（inf）必须回退，禁止污染 market_value/nav。

    NaN 已被 >0 判断天然排除；inf > 0 为 True，需要 isfinite 显式防护
    （甄别自 Backtest PR #5 0678a21/4e8e12b，按 V0.7 结构实现）。"""

    def _mark_with_mark_price(self, mark_price):
        from nooshare_core.backtest.accounting.accounting import Portfolio
        from nooshare_core.backtest.domain.models import Bar, Fill
        pf = Portfolio(cash=99_000.0)
        pf.apply_fill(Fill(20240102, "sh600519", "BUY", 100, 10.0,
                           commission=5.0, stamp_duty=0.0, transfer_fee=1.0,
                           slippage=0.0, trade_id="t1"))
        bars = {"sh600519": Bar(20240103, "sh600519", 10.0, 10.0, 10.0, 10.0,
                                mark_price=mark_price)}
        return pf.mark(20240103, bars, 100_000.0)

    def test_inf_mark_price_falls_back_to_raw_close(self):
        eq, snaps = self._mark_with_mark_price(float("inf"))
        self.assertTrue(eq.nav == eq.nav, "nav 不得为 NaN")
        self.assertLess(eq.nav, 2.0, "100 股按 Raw close 10 盯市 nav 应接近 1.0 而非 inf")
        self.assertEqual(snaps[-1].last_price, 10.0)

    def test_nan_mark_price_falls_back_to_raw_close(self):
        eq, snaps = self._mark_with_mark_price(float("nan"))
        self.assertTrue(eq.nav == eq.nav, "nav 不得为 NaN")
        self.assertEqual(snaps[-1].last_price, 10.0)


if __name__ == "__main__":
    unittest.main()

class TestMissingBarMarking(unittest.TestCase):
    """Round-4 §9.1 手算 Fixture：T-1 有效 Raw close → T 停牌缺失 Bar
    → T+1 复牌。

    合同：缺失行情日的持仓盯市用最近一次有效 Raw close（陈旧但真实），
    绝不回退到持仓成本——成本回退会把估值从真实最后收盘价人为拉回
    建仓成本（10 → 12 的虚假价格跳变）。快照 price_stale 显式区分
    当前有效行情与陈旧盯市价格。"""

    def _portfolio_with_position(self):
        from nooshare_core.backtest.accounting.accounting import Portfolio
        pf = Portfolio(cash=100_000.0)
        # 成本 12 元/股（含费用），1000 股 → cost 12,000
        buy = make_fill(20240101, "AAA", "BUY", 1_000, 12.0)
        pf.apply_fill(buy)
        return pf

    def _bars(self, date, close):
        from nooshare_core.backtest.domain.models import Bar
        return {"AAA": Bar(date, "AAA", close, close, close, close,
                           mark_price=close)}

    def test_suspension_day_marks_at_last_valid_close_not_cost(self):
        pf = self._portfolio_with_position()
        # T-1: 真实 Raw close 10.0（低于成本 12）
        eq1, snaps1 = pf.mark(20240102, self._bars(20240102, 10.0), 100_000.0)
        self.assertEqual(snaps1[-1].last_price, 10.0)
        self.assertFalse(snaps1[-1].price_stale)
        # 手算：market_value = 10 * 1000 = 10,000（不是成本 12,000）
        self.assertAlmostEqual(float(snaps1[-1].market_value), 10_000.0, places=6)

        # T: 停牌，无 Bar
        eq2, snaps2 = pf.mark(20240103, {}, 100_000.0)
        self.assertEqual(snaps2[-1].last_price, 10.0,
                         "停牌日必须盯在最后有效 Raw close，不得回退成本 12")
        self.assertTrue(snaps2[-1].price_stale,
                        "陈旧盯市必须显式标记 price_stale=True")
        # 手算：估值保持 10,000，无虚假跳变
        self.assertAlmostEqual(float(snaps2[-1].market_value), 10_000.0, places=6)
        self.assertAlmostEqual(float(eq2.market_value), 10_000.0, places=6)

        # T+1: 复牌，真实 Raw close 11.0
        eq3, snaps3 = pf.mark(20240104, self._bars(20240104, 11.0), 100_000.0)
        self.assertEqual(snaps3[-1].last_price, 11.0)
        self.assertFalse(snaps3[-1].price_stale,
                         "复牌日恢复真实 Raw close 盯市，不再是陈旧价")
        self.assertAlmostEqual(float(snaps3[-1].market_value), 11_000.0, places=6)

    def test_inf_mark_price_day_treated_as_stale_and_falls_back(self):
        pf = self._portfolio_with_position()
        # T-1 valid close
        pf.mark(20240102, self._bars(20240102, 10.0), 100_000.0)
        # T: bar 存在但 mark_price 与 close 全为 inf（污染数据）
        from nooshare_core.backtest.domain.models import Bar
        bad = {"AAA": Bar(20240103, "AAA", float("inf"), float("inf"),
                          float("inf"), float("inf"),
                          mark_price=float("inf"))}
        eq, snaps = pf.mark(20240103, bad, 100_000.0)
        self.assertEqual(snaps[-1].last_price, 10.0)
        self.assertTrue(snaps[-1].price_stale)
        self.assertAlmostEqual(float(eq.market_value), 10_000.0, places=6)

    def test_never_marked_position_without_bar_raises(self):
        """从未取得有效价格（上游数据损坏）必须显式失败，不得静默按
        成本伪造估值。"""
        pf = self._portfolio_with_position()
        with self.assertRaises(ValueError):
            pf.mark(20240102, {}, 100_000.0)


class TestPriceStaleSemantics(unittest.TestCase):
    """Round-5 纠偏：price_stale 只在真正使用历史 last_valid_mark 时为 True。

    当日 Bar 存在、mark_price 缺失/无效但 Raw close 有效时，
    实际使用的是当日真实价格，不得误标为陈旧。"""

    def _pf(self):
        from nooshare_core.backtest.accounting.accounting import Portfolio
        pf = Portfolio(cash=100_000.0)
        pf.apply_fill(make_fill(20240101, "AAA", "BUY", 1_000, 12.0))
        return pf

    def test_mark_price_none_but_close_valid_is_not_stale(self):
        from nooshare_core.backtest.domain.models import Bar
        pf = self._pf()
        bars = {"AAA": Bar(20240102, "AAA", 11.0, 11.0, 11.0, 11.0,
                           mark_price=None)}
        eq, snaps = pf.mark(20240102, bars, 100_000.0)
        s = snaps[-1]
        self.assertEqual(s.last_price, 11.0, "应用当日 Raw close")
        self.assertFalse(s.price_stale,
                         "当日真实价格盯市不得误标 stale")
        self.assertAlmostEqual(float(s.market_value), 11_000.0, places=6)

    def test_mark_price_nan_but_close_valid_is_not_stale(self):
        from nooshare_core.backtest.domain.models import Bar
        pf = self._pf()
        bars = {"AAA": Bar(20240102, "AAA", 11.0, 11.0, 11.0, 11.0,
                           mark_price=float("nan"))}
        eq, snaps = pf.mark(20240102, bars, 100_000.0)
        self.assertEqual(snaps[-1].last_price, 11.0)
        self.assertFalse(snaps[-1].price_stale)

    def test_consecutive_suspension_days_all_stale_at_last_close(self):
        from nooshare_core.backtest.domain.models import Bar
        pf = self._pf()
        pf.mark(20240102, {"AAA": Bar(20240102, "AAA", 10.0, 10.0, 10.0, 10.0,
                                      mark_price=10.0)}, 100_000.0)
        # 连续 3 天停牌
        for d in (20240103, 20240104, 20240105):
            eq, snaps = pf.mark(d, {}, 100_000.0)
            self.assertEqual(snaps[-1].last_price, 10.0)
            self.assertTrue(snaps[-1].price_stale)
            self.assertAlmostEqual(float(eq.market_value), 10_000.0, places=6)
        # 复牌
        eq, snaps = pf.mark(20240106, {"AAA": Bar(20240106, "AAA", 9.5, 9.5, 9.5, 9.5,
                                                  mark_price=9.5)}, 100_000.0)
        self.assertEqual(snaps[-1].last_price, 9.5)
        self.assertFalse(snaps[-1].price_stale)


class TestOrphanBuyFillAfterCorporateAction(unittest.TestCase):
    """BugFix 回归：送股 + T+1 部分成交留下 UNRESOLVED trade 后再次买入。

    事故证据：listing 0becf366 在 2024-05-13 10送3，05-13 卖 120、
    05-14 卖 400（accounting 只见 400 建仓、剩 280），Trade 被标为
    UNRESOLVED 并残留；2025-04-02 再买入 100 股时引擎分配了新 trade_id，
    但旧 Trade 被复用，导致新 BUY Fill 成为孤儿，trade_traceability FAIL。
    """

    def _fill(self, date: int, side: str, shares: int, trade_id: str = "") -> Fill:
        return Fill(
            date=date,
            symbol="listing-A",
            side=side,
            shares=shares,
            price=Decimal("10"),
            commission=Decimal("0"),
            stamp_duty=Decimal("0"),
            transfer_fee=Decimal("0"),
            slippage=Decimal("0"),
            fill_id=f"{date}-{side}-{shares}",
            trade_id=trade_id,
        )

    def test_rebuy_after_unresolved_trade_keeps_its_own_trade_id(self) -> None:
        from nooshare_core.backtest.accounting.trades import build_trades
        from nooshare_core.backtest.domain.models import BacktestResult, RunMetadata
        from nooshare_core.backtest.historical_runtime.validation import (
            CHECK_TRADE_TRACEABILITY,
            PASS,
            check_trade_traceability,
        )

        fills = [
            self._fill(20240510, "BUY", 400, "trade-old"),
            self._fill(20240513, "SELL", 120),
            self._fill(20240514, "SELL", 400),
            self._fill(20250402, "BUY", 100, "trade-new"),
            self._fill(20250403, "SELL", 100),
        ]
        # 账本侧复现：10送3 后实际持仓 520 股；accounting 只能从 Fill 看到
        # 400 股，05-14 的 400 股卖出超过其剩余 280 股，旧 Trade 残留为
        # UNRESOLVED（exit_qty=400、open_qty=0）。
        pf = Portfolio(cash=Decimal("100000"))
        pf.apply_fill(fills[0])
        pf.apply_bonus_and_capitalization("listing-A", Decimal("0.3"), 20240513)
        for fill in fills[1:]:
            pf.apply_fill(fill)
        self.assertEqual(pf.shares_of("listing-A"), 0)

        dates = [20240510, 20240513, 20240514, 20250402, 20250403]
        trades, allocations = build_trades(fills, dates, run_id="bugfix")

        trade_ids = {t.trade_id for t in trades}
        self.assertTrue(
            all(f.trade_id in trade_ids for f in fills if f.side == "BUY"),
            f"存在孤儿 BUY Fill；trades={sorted(trade_ids)}",
        )
        old = next(t for t in trades if t.trade_id == "trade-old")
        new = next(t for t in trades if t.trade_id == "trade-new")
        self.assertEqual(
            (old.entry_qty, old.exit_qty, old.open_qty, old.status),
            (400, 400, 0, "UNRESOLVED"),
        )
        self.assertEqual(
            (new.entry_qty, new.exit_qty, new.open_qty, new.status),
            (100, 100, 0, "CLOSED"),
        )
        self.assertEqual(
            [a.trade_id for a in allocations if a.fill_id == fills[3].fill_id],
            ["trade-new"],
        )

        result = BacktestResult(
            metadata=RunMetadata(
                run_id="bugfix",
                engine_version="test",
                config={"initial_cash": Decimal("100000")},
            ),
            fills=fills,
            trades=trades,
            trade_fill_allocations=allocations,
        )
        check = check_trade_traceability(result)
        self.assertEqual(check.check_id, CHECK_TRADE_TRACEABILITY)
        self.assertEqual(check.status, PASS, check.message)


if __name__ == "__main__":
    unittest.main()
