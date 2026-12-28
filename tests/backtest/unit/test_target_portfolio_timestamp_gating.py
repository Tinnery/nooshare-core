"""目标的时间因果门禁必须覆盖「持仓」，而不只是「目标权重」。

PR #8 Review Thread 的原问题：目标门禁只遍历 ``pending_target.weights``。
两条绕过路径：

1. **空目标清仓** ``weights={}``：循环体为空，门禁恒判定通过，已有持仓
   会提前用「决策可用之前就已开始」的 Bar 开盘价卖出；
2. **目标遗漏持仓**：被遗漏的持仓证券不在 ``weights`` 里，因此不受该证券
   自己的 Bar 起始时间约束，同样会提前成交。

本文件与 ``test_p13_exit_causality.py`` 互补：后者覆盖 ExitIntent
（``exit_signals``）路径的逐证券因果；本文件覆盖**目标组合替换**产生的
常规 SELL 路径。

所有断言都落在 Order / Fill 的真实 timestamp 与成交价上，而不是「最终是否
还有持仓」——终态正确但过程偷走了未来价格，同样不可接受。

时间约定（见 ``run_timebar_backtest`` 推进顺序）：
- 一个「时刻」是 ``interval_end``；该时刻的成交价取同一根 Bar 的 ``open``；
- 决策在时刻 T 收取后，最早只能在该证券**自己**的下一根 Bar 上成交，
  且要求该 Bar 的 ``interval_start >= decision.available_at``。
"""
from __future__ import annotations

from datetime import datetime

import pytest

from nooshare_core.backtest.market_data.clock import shanghai_dt
from nooshare_core.backtest.execution.intraday import (
    EXECUTION_MODEL_ID,
    IntradayDecision,
    run_timebar_backtest,
)
from nooshare_core.backtest.market_data.marketdata import (
    Completeness,
    TimeBarPayload,
    envelope_for_time_bar,
)

DATE_BUILD = 20240102   # 建仓日
DATE_EXIT = 20240103    # 决策 / 执行日
DECISION_AT = shanghai_dt(DATE_EXIT, 9, 31).replace(second=30)  # 09:31:30


def _tb(
    date: int,
    h0: int,
    m0: int,
    h1: int,
    m1: int,
    *,
    symbol: str = "600519",
    o: float = 10.0,
    c: float = 10.1,
):
    """构造一根区间 Bar 事件（1 分钟或跨分钟长 Bar 均可）。"""
    payload = TimeBarPayload(
        interval_start=shanghai_dt(date, h0, m0),
        interval_end=shanghai_dt(date, h1, m1),
        open=o,
        high=max(o, c) + 0.2,
        low=min(o, c) - 0.1,
        close=c,
        volume=10_000.0,
        completeness=Completeness.COMPLETE,
    )
    return envelope_for_time_bar(
        event_id=f"tb:{date}:{symbol}:{h0}{m0:02d}-{h1}{m1:02d}",
        symbol_id=symbol,
        exchange="sh",
        payload=payload,
        source_id="p13-gating",
        source_version="v1",
        available_at=shanghai_dt(date, h1, m1),
    )


def _sell_fills(result, symbol: str) -> list:
    return [f for f in result.fills if f.symbol == symbol and f.side == "SELL"]


def _sell_orders(result, symbol: str) -> list:
    return [o for o in result.orders if o.symbol == symbol and o.side == "SELL"]


#: 成交价含滑点（CostModel 约 5bp），因此价格断言用相对容差而不是精确相等。
#: 容差取 0.2%：足以区分相邻区间 0.5%~1% 的开盘价差，又不会被滑点误伤。
PRICE_REL_TOL = 0.002


def _priced_like(price: object, open_px: float) -> bool:
    """成交价是否「就是」该区间开盘价（容许滑点量级的偏差）。"""
    return abs(float(price) - open_px) / open_px <= PRICE_REL_TOL


def _exit_date():
    """决策 / 执行日对应的 date 对象，用于过滤决定日成交。"""
    return shanghai_dt(DATE_EXIT, 9, 30).date()


# ---------------------------------------------------------------------------
# 场景 1：空目标清仓 + 迟到 Bar
# ---------------------------------------------------------------------------


class TestEmptyTargetLiquidationGating:
    """``weights={}`` 的清仓 SELL 必须遵守决策时间因果。

    旧实现遍历 ``pending_target.weights``，空字典使门禁恒通过，持仓会在
    09:31:30 决策之后、用 start=09:31 的 Bar 开盘价立刻卖出。
    """

    def _run(self):
        events = [
            # 建仓日：09:30-09:31 / 09:31-09:32
            _tb(DATE_BUILD, 9, 30, 9, 31, o=10.00, c=10.10),
            _tb(DATE_BUILD, 9, 31, 9, 32, o=10.10, c=10.20),
            # 清仓日：第一根 start=09:31（早于 09:31:30），第二根 start=09:32
            _tb(DATE_EXIT, 9, 31, 9, 32, o=10.20, c=10.30),
            _tb(DATE_EXIT, 9, 32, 9, 33, o=10.30, c=10.40),
        ]
        decisions = [
            IntradayDecision(
                decision_id="buy-519",
                available_at=shanghai_dt(DATE_BUILD, 9, 31),
                weights={"600519": 0.5},
                decision_date=DATE_BUILD,
            ),
            # 空目标 = 清仓；决策可用时刻落在无 Bar 的 09:31:30
            IntradayDecision(
                decision_id="clear-all",
                available_at=DECISION_AT,
                weights={},
                decision_date=DATE_EXIT,
            ),
        ]
        return run_timebar_backtest(
            events,
            decisions,
            initial_cash=100_000,
            run_id="p13-empty-target",
            pre_closes={
                (DATE_BUILD, "600519"): 10.00,
                (DATE_EXIT, "600519"): 10.20,
            },
        )

    def test_liquidation_fill_waits_for_eligible_bar(self):
        """清仓 SELL 只能发生在 start=09:32 的 Bar 上（成交时刻 09:33）。"""
        result = self._run()
        sells = _sell_fills(result, "600519")
        assert sells, "空目标必须最终清仓，不能因门禁永久丢失"

        early_ts = shanghai_dt(DATE_EXIT, 9, 32)     # 迟到 Bar 的区间结束时刻
        eligible_ts = shanghai_dt(DATE_EXIT, 9, 33)  # 合格 Bar 的区间结束时刻
        actual = [f.timestamp for f in sells]

        assert all(ts != early_ts for ts in actual), (
            "09:31:30 的决策不得用 start=09:31 的 Bar 提前清仓；"
            f"实际成交时刻 {actual}"
        )
        assert all(ts == eligible_ts for ts in actual), (
            f"清仓 SELL 应全部发生在 start=09:32 的 Bar 上（{eligible_ts}），实际 {actual}"
        )

    def test_liquidation_price_is_not_the_stale_bar_open(self):
        """成交价必须落在合格 Bar 的 open（10.30）上，不是迟到 Bar 的 open（10.20）。"""
        result = self._run()
        sells = _sell_fills(result, "600519")
        assert sells, "空目标必须最终清仓"
        stale_open, eligible_open = 10.20, 10.30
        assert all(not _priced_like(f.price, stale_open) for f in sells), (
            "不得消费 start=09:31 那根 Bar 的 open=10.20；实际成交价 "
            f"{[f.price for f in sells]}"
        )
        assert all(_priced_like(f.price, eligible_open) for f in sells), (
            f"应以合格 Bar 的 open=10.30 成交；实际 {[f.price for f in sells]}"
        )

    def test_no_sell_order_emitted_on_late_tick(self):
        """迟到的那个时刻不得产生任何 SELL 订单。"""
        result = self._run()
        early_ts = shanghai_dt(DATE_EXIT, 9, 32)
        early_orders = [o for o in _sell_orders(result, "600519") if o.timestamp == early_ts]
        assert not early_orders, (
            "迟到时刻不得生成 SELL 订单；实际 "
            f"{[(o.order_id, o.timestamp) for o in early_orders]}"
        )


# ---------------------------------------------------------------------------
# 场景 2：非空目标遗漏持仓 + 常规 SELL 门禁
# ---------------------------------------------------------------------------


class TestOmittedHoldingGating:
    """目标 ``weights`` 非空但遗漏某持仓时，该遗漏证券的常规 SELL 同样受门禁。

    构造上让「在目标里的证券」在同一时刻已经合格，而「被遗漏的证券」迟到。
    旧实现只看 ``weights`` 键，会直接放行，遗漏证券被提前卖出。
    """

    def _run(self):
        events = [
            # 建仓日：两只都建仓
            _tb(DATE_BUILD, 9, 30, 9, 31, symbol="600519", o=10.00, c=10.10),
            _tb(DATE_BUILD, 9, 30, 9, 31, symbol="600520", o=20.00, c=20.10),
            _tb(DATE_BUILD, 9, 31, 9, 32, symbol="600519", o=10.10, c=10.20),
            _tb(DATE_BUILD, 9, 31, 9, 32, symbol="600520", o=20.10, c=20.20),
            # 决策日 600519：start=09:31 迟到，start=09:32 合格
            _tb(DATE_EXIT, 9, 31, 9, 32, symbol="600519", o=10.20, c=10.30),
            _tb(DATE_EXIT, 9, 32, 9, 33, symbol="600519", o=10.30, c=10.40),
            # 决策日 600520（被遗漏的持仓）：第一根是跨 3 分钟的长 Bar，
            # start=09:30 迟到；第二根 start=09:32 合格
            _tb(DATE_EXIT, 9, 30, 9, 33, symbol="600520", o=20.20, c=20.30),
            _tb(DATE_EXIT, 9, 32, 9, 34, symbol="600520", o=20.30, c=20.40),
        ]
        decisions = [
            IntradayDecision(
                decision_id="buy-both",
                available_at=shanghai_dt(DATE_BUILD, 9, 31),
                weights={"600519": 0.3, "600520": 0.3},
                decision_date=DATE_BUILD,
            ),
            # 目标只保留 600519，600520 被遗漏 → 目标权重视为 0 → 应卖出
            IntradayDecision(
                decision_id="keep-519-only",
                available_at=DECISION_AT,
                weights={"600519": 0.5},
                decision_date=DATE_EXIT,
            ),
        ]
        return run_timebar_backtest(
            events,
            decisions,
            initial_cash=200_000,
            run_id="p13-omitted-holding",
            pre_closes={
                (DATE_BUILD, "600519"): 10.00,
                (DATE_BUILD, "600520"): 20.00,
                (DATE_EXIT, "600519"): 10.20,
                (DATE_EXIT, "600520"): 20.20,
            },
        )

    def test_omitted_holding_is_actually_sold(self):
        """被遗漏的持仓最终必须被卖出（门禁只推迟，不得吞掉目标）。"""
        result = self._run()
        assert _sell_fills(result, "600520"), (
            "目标遗漏的持仓 600520 最终必须被卖出；"
            f"deviations={[(d.symbol, d.reason) for d in result.deviations]}"
        )

    def test_omitted_holding_sell_respects_its_own_bar_start(self):
        """600520 的 SELL 必须等到它自己 start>=09:31:30 的 Bar。"""
        result = self._run()
        sells = _sell_fills(result, "600520")
        assert sells, "被遗漏的持仓必须最终卖出"

        blocked_ts = shanghai_dt(DATE_EXIT, 9, 33)   # start=09:30 长 Bar 的结束时刻
        eligible_ts = shanghai_dt(DATE_EXIT, 9, 34)  # start=09:32 Bar 的结束时刻
        actual = [f.timestamp for f in sells]

        assert all(ts != blocked_ts for ts in actual), (
            "09:31:30 的决策不得用 start=09:30 的 Bar 卖出 600520；"
            f"实际成交时刻 {actual}"
        )
        assert all(ts == eligible_ts for ts in actual), (
            f"600520 的 SELL 应发生在 {eligible_ts}，实际 {actual}"
        )

    def test_omitted_holding_price_is_not_the_stale_bar_open(self):
        """价格必须落在合格 Bar 的 open（20.30）上，不是迟到长 Bar 的 open（20.20）。"""
        result = self._run()
        sells = _sell_fills(result, "600520")
        assert sells, "被遗漏的持仓必须最终卖出"
        stale_open, eligible_open = 20.20, 20.30
        assert all(not _priced_like(f.price, stale_open) for f in sells), (
            "不得消费 start=09:30 长 Bar 的 open=20.20；"
            f"实际 {[f.price for f in sells]}"
        )
        assert all(_priced_like(f.price, eligible_open) for f in sells), (
            f"应以合格 Bar 的 open=20.30 成交；实际 {[f.price for f in sells]}"
        )


# ---------------------------------------------------------------------------
# 场景 3：逐证券独立判断，不得用「同一时间组第一根 Bar」代表所有证券
# ---------------------------------------------------------------------------


class TestPerSymbolBarStartIndependentlyChecked:
    """同一时刻（``interval_end`` 相同）的两根 Bar 可以有不同的 ``interval_start``。

    因此「取时间组里第一根 Bar 的起始时间」或「只看目标权重里的证券」都是错的：
    必须逐个证券查它自己的 ``interval_start``。
    """

    def _run(self):
        events = [
            # 建仓日
            _tb(DATE_BUILD, 9, 30, 9, 31, symbol="600036", o=20.00, c=20.10),
            _tb(DATE_BUILD, 9, 30, 9, 31, symbol="600519", o=10.00, c=10.10),
            _tb(DATE_BUILD, 9, 31, 9, 32, symbol="600036", o=20.10, c=20.20),
            _tb(DATE_BUILD, 9, 31, 9, 32, symbol="600519", o=10.10, c=10.20),
            # 决策日 09:32 时刻：600036 是 1 分钟 Bar（start=09:31，迟到）
            _tb(DATE_EXIT, 9, 31, 9, 32, symbol="600036", o=20.20, c=20.30),
            # 决策日 09:33 时刻：600036 start=09:32（合格）；600519 是跨 3 分钟
            # 长 Bar，start=09:30（迟到）→ 不得用 600036 的起始时间代表 600519
            _tb(DATE_EXIT, 9, 32, 9, 33, symbol="600036", o=20.30, c=20.40),
            _tb(DATE_EXIT, 9, 30, 9, 33, symbol="600519", o=10.20, c=10.30),
            # 决策日 09:34 时刻：两支都合格
            _tb(DATE_EXIT, 9, 33, 9, 34, symbol="600036", o=20.40, c=20.50),
            _tb(DATE_EXIT, 9, 33, 9, 34, symbol="600519", o=10.30, c=10.40),
        ]
        decisions = [
            IntradayDecision(
                decision_id="buy-both",
                available_at=shanghai_dt(DATE_BUILD, 9, 31),
                weights={"600036": 0.3, "600519": 0.3},
                decision_date=DATE_BUILD,
            ),
            IntradayDecision(
                decision_id="clear-all",
                available_at=DECISION_AT,
                weights={},
                decision_date=DATE_EXIT,
            ),
        ]
        return run_timebar_backtest(
            events,
            decisions,
            initial_cash=200_000,
            run_id="p13-per-symbol",
            pre_closes={
                (DATE_BUILD, "600036"): 20.00,
                (DATE_BUILD, "600519"): 10.00,
                (DATE_EXIT, "600036"): 20.20,
                (DATE_EXIT, "600519"): 10.20,
            },
        )

    def test_first_bar_in_group_cannot_stand_for_all_symbols(self):
        """09:33 时刻：600036 已合格，但 600519 的 Bar 迟到 → 该时刻不得成交。

        若实现取「时间组第一根 Bar 的起始时间」（本例 600036 的 09:32），
        就会误判 600519 也合格并提前卖出。
        """
        result = self._run()
        blocked_ts = shanghai_dt(DATE_EXIT, 9, 33)
        early = [f for f in result.fills if f.timestamp == blocked_ts]
        assert not early, (
            "09:33 时刻 600519 的 Bar start=09:30 迟到，不得用 600036 的 09:32 代表它；"
            f"实际成交 {[(f.symbol, f.side, f.price) for f in early]}"
        )

    def test_no_fill_before_every_affected_symbol_is_eligible(self):
        """决策日 09:32 / 09:33 两个时刻都不得清仓，最早只能是 09:34。"""
        result = self._run()
        eligible_ts = shanghai_dt(DATE_EXIT, 9, 34)
        early = [f for f in result.fills if f.timestamp.date() == _exit_date() and
                 f.timestamp != eligible_ts]
        assert not early, (
            "清仓不得早于 09:34；实际 "
            f"{[(f.symbol, f.side, f.timestamp, f.price) for f in early]}"
        )

    def test_both_symbols_liquidated_once_eligible(self):
        """门禁只推迟，不得吞掉目标：两支证券在 09:34 都必须被清仓。"""
        result = self._run()
        for symbol in ("600036", "600519"):
            sells = _sell_fills(result, symbol)
            assert sells, (
                f"{symbol} 最终必须被清仓；deviations="
                f"{[(d.symbol, d.reason) for d in result.deviations]}"
            )
            assert all(f.timestamp == shanghai_dt(DATE_EXIT, 9, 34) for f in sells), (
                f"{symbol} 应在 09:34 清仓；实际 {[f.timestamp for f in sells]}"
            )

    def test_execution_model_is_disclosed(self):
        """这些断言成立的前提：确实是区间 Bar 代理成交模型。"""
        result = self._run()
        assert result.metadata.config["execution_model_id"] == EXECUTION_MODEL_ID