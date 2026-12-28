"""G2 Phase 5 — A 股分钟级执行语义验证（任务书 §7/§8 可手算部分）。

定位：不新增内核行为，而是把 7ccf16a 时间驱动 Driver（intraday.run_timebar_backtest）
在 A 股交易制度下的行为**锁进断言**，作为 G2 第一条真实分钟 Run 的执行语义基线。

覆盖：
1. T+1（当日买入不可当日卖；退出意图被挡时保留、次时刻重试、不得绕过）
2. 涨跌停（开盘涨停拒买 / 开盘跌停拒卖 / 盘中触及涨停≠开盘不可成交 / X5-E 参考价）
3. 停牌与零成交 + ST 注入路径的实际可达性（发现并锁定一个设计缺口）
4. 下一区间 Open 代理成交（不得用决策 Bar close；区间 volume 不当开盘流动性）
5. 止盈/止损同 Bar 歧义（内核按策略声明的 reason 取价，不重建 bar 内路径）
6. 收盘竞价桶与日末决策留痕（含"零长区间被契约拒绝"的实测事实）
7. 时间戳链（Decision→ExitEvent→Order→Fill→Ledger 同一时刻、全 tz-aware）
8. 手数取整、费用与滑点作用于真实 Fill（口径对齐 run_backtest_v2 2.5/5/5bp）
9. PARTIAL Bar 的 raise 契约（端到端，补 test_intraday 只在 slices 层测的缺口）

约定：分钟 Bar 成交价一律是**下一区间 Open**；决策时刻 D 与区间的关系遵循
``available_at == interval_end``（lead 裁决冻结的协议假设，无额外 lag）。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from nooshare_core.backtest.market_data.clock import shanghai_dt
from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.market_data.decision import DecisionEvent
from nooshare_core.backtest.execution.intraday import (
    EXECUTION_MODEL_ID,
    FILL_POLICY,
    UNSUPPORTED_CAPABILITIES,
    TimeBarExecutionError,
    run_timebar_backtest,
    slices_from_events,
)
from nooshare_core.backtest.market_data.marketdata import (
    Completeness,
    DataError,
    MarketEventEnvelope,
    TimeBarPayload,
    envelope_for_time_bar,
)
from nooshare_core.backtest.domain.models import Bar, TargetPortfolio
from nooshare_core.backtest.domain.rules import (
    R_LIMIT_REF_UNKNOWN,
    R_OPEN_LIMIT_DOWN,
    R_OPEN_LIMIT_UP,
    R_T_PLUS_1,
    R_ZERO_VOLUME,
    RuleSet,
)

DATE = 20240102
NEXT_DATE = 20240103
SYM = "600519"
# 主板 10%：pre_close=10.00 → limit_up=11.00 / limit_down=9.00（可手算）
PC = {(DATE, SYM): 10.0}
PC_NEXT = {(NEXT_DATE, SYM): 10.0}
CASH = 1_000_000.0
# 隔离时间戳/成交语义时用（真实 T+1 行为由 §1 单独锁定）
NO_T1 = RuleSet(enable_t_plus_1=False)


def _bar(
    h0: int, m0: int, o: float, h: float, l: float, c: float,
    *, volume: float | None = 1_000_000.0, partial: bool = False,
    symbol: str = SYM, date: int = DATE,
) -> MarketEventEnvelope:
    """一根已完整结束的分钟 Bar（interval_end = interval_start + 1min，跨 hour 安全）。"""
    start = shanghai_dt(date, h0, m0)
    payload = TimeBarPayload(
        interval_start=start,
        interval_end=start + timedelta(minutes=1),
        open=o, high=h, low=l, close=c, volume=volume,
        completeness=Completeness.PARTIAL if partial else Completeness.COMPLETE,
    )
    return envelope_for_time_bar(
        event_id=f"tb:{date}:{symbol}:{h0:02d}{m0:02d}",
        symbol_id=symbol, exchange="sh", payload=payload,
        source_id="g2-fixture", source_version="v1",
    )


def _dec(
    available_at: datetime, weights: dict[str, float],
    *, exit_signals: dict | None = None, decision_id: str = "d",
    date: int = DATE,
) -> DecisionEvent:
    """分钟决策：decision_timestamp == available_at == 所依据区间的收盘时刻。"""
    return DecisionEvent(
        decision_id=decision_id,
        decision_timestamp=available_at,
        available_at=available_at,
        target_portfolio=TargetPortfolio(
            decision_date=date, weights=dict(weights), exit_signals=exit_signals or {},
        ),
        source_id="g2-fixture", source_version="v1",
    )


def _sellable_bars() -> list[MarketEventEnvelope]:
    return [
        _bar(9, 30, 10.0, 10.2, 9.9, 10.1),
        _bar(9, 31, 10.1, 10.3, 10.0, 10.2),
        _bar(9, 32, 10.2, 10.4, 10.1, 10.3),
        _bar(9, 33, 10.3, 10.5, 10.2, 10.4),
    ]


# ---------------------------------------------------------------------------
# 1. T+1
# ---------------------------------------------------------------------------

class TestTPlus1:

    def test_same_day_sell_rejected_with_explicit_t_plus_1_reason(self):
        """09:31 决策买入 → 09:32 成交；09:32 决策清仓 → SELL 订单必被 T_PLUS_1 拒。

        与既有 test_t_plus_1_blocks_same_day_sell（条件断言）的差别：本用例硬断言
        订单**必须生成且 REJECTED reason==T_PLUS_1**——留痕可审计，不得静默。
        """
        out = run_timebar_backtest(
            _sellable_bars(),
            [
                _dec(shanghai_dt(DATE, 9, 31), {SYM: 0.5}, decision_id="buy"),
                _dec(shanghai_dt(DATE, 9, 32), {}, decision_id="sell"),
            ],
            initial_cash=CASH, pre_closes=dict(PC),
        )
        buys = [o for o in out.orders if o.side == "BUY"]
        sells = [o for o in out.orders if o.side == "SELL"]
        assert len(buys) == 1 and buys[0].status == "FILLED"
        assert sells, "清仓决策必须产生 SELL 订单（显式留痕）"
        assert sells[0].status == "REJECTED"
        assert sells[0].reason == R_T_PLUS_1
        assert not [f for f in out.fills if f.side == "SELL"]

    def test_exit_intent_survives_t_plus_1_and_fills_next_session(self):
        """止损触发但当日不可卖 → ExitIntent 保留、次交易日继续检查并成交，不得绕过。

        手算：Day1 09:31 决策买入（09:32 成交，open=10.00 → 50,000 股按 40% 权重
        = 400*100/10=40,000 股）；Day1 09:32 决策带 STOP_LOSS 退出 → Day1 内被
        T+1 拒；Day2 首根区间 [09:30,09:31) open=10.00 以 gap 成交
        → fill 价 = 10.00×(1-5bp) = 9.995。
        """
        bars = [
            _bar(9, 30, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 31, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 32, 10.0, 10.1, 9.8, 9.9),
            _bar(9, 30, 10.0, 10.1, 9.9, 10.0, date=NEXT_DATE),
            _bar(9, 31, 9.5, 9.6, 9.4, 9.5, date=NEXT_DATE),
        ]
        out = run_timebar_backtest(
            bars,
            [
                _dec(shanghai_dt(DATE, 9, 31), {SYM: 0.4}, decision_id="buy"),
                _dec(shanghai_dt(DATE, 9, 32), {},
                     exit_signals={SYM: ("STOP_LOSS", 10.0, 9.6, 9.0, "gap")},
                     decision_id="exit_day1"),
            ],
            initial_cash=CASH, pre_closes={**PC, **PC_NEXT},
        )
        exit_sells = [o for o in out.orders if o.exit_event_id]
        assert exit_sells, "退出信号必须生成带 exit_event_id 的 SELL 订单"
        assert any(o.reason == R_T_PLUS_1 for o in exit_sells)
        assert any(d.reason == R_T_PLUS_1 and d.symbol == SYM for d in out.deviations)
        sell_fills = [f for f in out.fills if f.side == "SELL"]
        assert len(sell_fills) == 1, "意图保留并在次交易日完成成交"
        assert sell_fills[0].date == NEXT_DATE
        assert float(sell_fills[0].price) == pytest.approx(10.0 * (1 - 5e-4), rel=1e-9)
        assert [e.status for e in out.exit_events] == ["complete"]

    def test_exit_intent_marked_abandoned_when_never_executable(self):
        """退出意图始终无法成交（样本内无次日 Bar）→ abandoned 留痕，绝不静默消失。"""
        bars = [
            _bar(9, 30, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 31, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 32, 10.0, 10.1, 9.8, 9.9),
        ]
        out = run_timebar_backtest(
            bars,
            [
                _dec(shanghai_dt(DATE, 9, 31), {SYM: 0.4}, decision_id="buy"),
                _dec(shanghai_dt(DATE, 9, 32), {},
                     exit_signals={SYM: ("STOP_LOSS", 10.0, 9.6, 9.0, "gap")},
                     decision_id="exit"),
            ],
            initial_cash=CASH, pre_closes=dict(PC),
        )
        assert [e.status for e in out.exit_events] == ["abandoned"]
        assert any(d.reason == "PENDING_EXIT_STOP_LOSS_INCOMPLETE" for d in out.deviations)
        assert not [f for f in out.fills if f.side == "SELL"]

    def test_no_max_holding_period_conflict_in_timebar(self):
        """内核无 max-hold 强制（models/rules 均无该概念）→ 跨日持有不得被截断。"""
        bars = [
            _bar(9, 30, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 31, 10.0, 10.1, 9.9, 10.0),
            _bar(14, 59, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 30, 10.2, 10.3, 10.1, 10.2, date=NEXT_DATE),
            _bar(9, 31, 10.4, 10.5, 10.3, 10.4, date=NEXT_DATE),
        ]
        out = run_timebar_backtest(
            bars,
            [_dec(shanghai_dt(DATE, 9, 31), {SYM: 0.3}, decision_id="buy")],
            initial_cash=CASH, pre_closes={**PC, **PC_NEXT},
        )
        assert len(out.fills) == 1 and out.fills[0].side == "BUY"
        assert not [f for f in out.fills if f.side == "SELL"]
        assert out.positions[-1].shares > 0


# ---------------------------------------------------------------------------
# 2. 涨跌停
# ---------------------------------------------------------------------------

class TestPriceLimits:

    def test_open_at_limit_up_blocks_buy(self):
        """一字涨停执行区间（open=11.00 == lu）→ BUY 拒 OPEN_LIMIT_UP，无成交。"""
        bars = [
            _bar(9, 30, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 31, 11.0, 11.0, 11.0, 11.0),
            _bar(9, 32, 11.0, 11.0, 11.0, 11.0),
        ]
        out = run_timebar_backtest(
            bars,
            [_dec(shanghai_dt(DATE, 9, 31), {SYM: 0.5}, decision_id="buy")],
            initial_cash=CASH, pre_closes=dict(PC),
        )
        assert len(out.orders) == 1
        assert out.orders[0].side == "BUY"
        assert out.orders[0].status == "REJECTED"
        assert out.orders[0].reason == R_OPEN_LIMIT_UP
        assert out.fills == []

    def test_open_at_limit_down_blocks_sell(self):
        """次日开盘跌停（open=9.00 == ld=pre10×0.9）→ SELL 拒 OPEN_LIMIT_DOWN。"""
        bars = [
            _bar(9, 30, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 31, 10.0, 10.1, 9.9, 10.0),
            _bar(14, 59, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 30, 9.0, 9.1, 9.0, 9.05, date=NEXT_DATE),
            _bar(9, 31, 9.0, 9.1, 9.0, 9.05, date=NEXT_DATE),
        ]
        out = run_timebar_backtest(
            bars,
            [
                _dec(shanghai_dt(DATE, 9, 31), {SYM: 0.5}, decision_id="buy"),
                _dec(shanghai_dt(NEXT_DATE, 9, 30), {}, decision_id="sell",
                     date=NEXT_DATE),
            ],
            initial_cash=CASH, pre_closes={**PC, **PC_NEXT},
        )
        sells = [o for o in out.orders if o.side == "SELL"]
        assert sells, "清仓决策必须产生 SELL 订单"
        assert sells[0].status == "REJECTED"
        assert sells[0].reason == R_OPEN_LIMIT_DOWN
        assert not [f for f in out.fills if f.side == "SELL"]

    def test_intraday_touch_of_limit_up_does_not_block_open_fill(self):
        """**盘中触及涨停 ≠ 开盘不可成交**：执行区间 High=11.00（触板）但
        Open=10.50 < lu=11.00 → 放行并以 open 成交（NEXT_OPEN 语义，不用收盘标记）。
        """
        bars = [
            _bar(9, 30, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 31, 10.5, 11.0, 10.4, 10.9),   # high 触板，open 未触
        ]
        out = run_timebar_backtest(
            bars,
            [_dec(shanghai_dt(DATE, 9, 31), {SYM: 0.1}, decision_id="buy")],
            initial_cash=CASH, pre_closes=dict(PC),
        )
        assert len(out.fills) == 1
        fill = out.fills[0]
        assert fill.side == "BUY"
        assert float(fill.price) == pytest.approx(10.5 * (1 + 5e-4), rel=1e-12)  # 用 open
        assert [o.status for o in out.orders if o.side == "BUY"] == ["FILLED"]

    def test_missing_pre_close_fails_closed_as_limit_reference_unknown(self):
        """无 pre_close → LIMIT_REFERENCE_UNKNOWN 保守拒绝（fail-closed）。

        这是 Phase 3 pricing-split §4 的可执行依据：适配器必须自己生成日级
        X5-E pre_closes，否则分钟 Run 一单都成交不了——不会静默放行。
        """
        out = run_timebar_backtest(
            _sellable_bars(),
            [_dec(shanghai_dt(DATE, 9, 31), {SYM: 0.5}, decision_id="buy")],
            initial_cash=CASH,   # 故意不传 pre_closes
        )
        assert len(out.orders) == 1
        assert out.orders[0].status == "REJECTED"
        assert out.orders[0].reason == R_LIMIT_REF_UNKNOWN
        assert out.fills == []

    def test_x5e_adjusted_reference_enables_legal_sell_on_ex_div_day(self):
        """X5-E 分钟适用（可手算）：10 送 10 除权日，Raw 前收 10.00。

        除权参考价 = 10.00 × F(t-1)/F(t) = 10.00 × 0.5 = 5.00
        → 跌停 = 4.50，涨停 = 5.50。开盘 5.00：
        (a) 误用未调整前收 10.00 → ld=9.00 → open 5.00 ≤ 9.00 → 合法卖单被误拒
            OPEN_LIMIT_DOWN（X5-E 实验实证的假象，原样复现）；
        (b) 正确注入 X5-E 参考价 5.00 → ld=4.50 → open 5.00 > 4.50 → 放行成交
            fill=5.00×(1-5bp)。
        G2 适配器必须走 (b)。
        """
        bars = [
            _bar(9, 30, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 31, 10.0, 10.1, 9.9, 10.0),
            _bar(14, 59, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 30, 5.0, 5.1, 5.0, 5.05, date=NEXT_DATE),
            _bar(9, 31, 5.0, 5.1, 5.0, 5.05, date=NEXT_DATE),
        ]
        decisions = [
            _dec(shanghai_dt(DATE, 9, 31), {SYM: 0.5}, decision_id="buy"),
            _dec(shanghai_dt(NEXT_DATE, 9, 30), {}, decision_id="sell",
                 date=NEXT_DATE),
        ]
        wrong = run_timebar_backtest(
            bars, decisions, initial_cash=CASH, pre_closes={**PC, **PC_NEXT},
        )
        wrong_sells = [o for o in wrong.orders if o.side == "SELL"]
        assert wrong_sells and wrong_sells[0].reason == R_OPEN_LIMIT_DOWN
        assert not [f for f in wrong.fills if f.side == "SELL"]

        right = run_timebar_backtest(
            bars, decisions, initial_cash=CASH,
            pre_closes={**PC, (NEXT_DATE, SYM): 5.0},
        )
        sell_fills = [f for f in right.fills if f.side == "SELL"]
        assert len(sell_fills) == 1
        assert float(sell_fills[0].price) == pytest.approx(5.0 * (1 - 5e-4), rel=1e-9)
        assert [f for f in right.fills if f.side == "BUY"][0].date == DATE


# ---------------------------------------------------------------------------
# 3. 停牌 / 零成交 / ST 注入可达性
# ---------------------------------------------------------------------------

class TestSuspensionAndST:

    def test_zero_volume_bar_blocks_order(self):
        """volume=0 的执行区间（停牌/无成交分钟）→ ZERO_VOLUME 拒绝。"""
        bars = [
            _bar(9, 30, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 31, 10.0, 10.1, 9.9, 10.0, volume=0.0),
            _bar(9, 32, 10.0, 10.1, 9.9, 10.0, volume=0.0),
        ]
        out = run_timebar_backtest(
            bars,
            [_dec(shanghai_dt(DATE, 9, 31), {SYM: 0.5}, decision_id="buy")],
            initial_cash=CASH, pre_closes=dict(PC),
        )
        assert len(out.orders) == 1
        assert out.orders[0].status == "REJECTED"
        assert out.orders[0].reason == R_ZERO_VOLUME
        assert out.fills == []

    def test_missing_bar_leaves_pending_then_records_deviation(self):
        """决策后无任何下一区间（全天停牌无 Bar）→ 不成交，日末显式留痕。"""
        out = run_timebar_backtest(
            [_bar(9, 30, 10.0, 10.1, 9.9, 10.0)],
            [_dec(shanghai_dt(DATE, 9, 31), {SYM: 0.5}, decision_id="buy")],
            initial_cash=CASH, pre_closes=dict(PC),
        )
        assert out.fills == []
        assert out.orders == []
        assert any(d.reason == "NO_MARKET_DATA_BEFORE_END" for d in out.deviations)

    def test_timebar_path_cannot_inject_is_st__design_gap(self):
        """**设计缺口（锁定实际行为）**：分钟 Driver 的 Bar 由
        IntervalSlice.to_bar（intraday.py:115-128）构造，映射不含 is_st，且
        run_timebar_backtest 无 ST 入参 → rules.can_buy 的 "ST" 过滤在分钟
        路径**当前不可达**。

        含义：G2 的 ST 过滤必须在上游 universe/信号层完成（日级 is_st 判定
        等价——A 股 ST 状态本身日粒度），并写进 Run disclosure。若 Phase 6/7
        需要内核级分钟 ST 过滤，须先提请扩展 to_bar/入参；不得绕出第二套判定。
        """
        bars = [
            _bar(9, 30, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 31, 10.0, 10.1, 9.9, 10.0),
        ]
        out = run_timebar_backtest(
            bars,
            [_dec(shanghai_dt(DATE, 9, 31), {SYM: 0.2}, decision_id="buy")],
            initial_cash=CASH, pre_closes=dict(PC),
        )
        assert len(out.fills) == 1          # 没有任何 ST 拦截发生
        assert not [o for o in out.orders if o.reason == "ST"]
        # 对照组：同一 RuleSet 在带 is_st 的 Bar 上确实拦截 → 缺口只在映射层
        st_bar = Bar(date=DATE, symbol=SYM, open=10.0, high=10.1, low=9.9,
                     close=10.0, volume=1000.0, pre_close=10.0,
                     exchange="sh", canonical_id="600519", is_st=True)
        assert RuleSet().can_buy(st_bar) == "ST"

    def test_daily_path_st_filter_is_the_reference_semantics(self):
        """日线对照：is_st=True → BUY 拒 reason=="ST"（G2 扩样校验基准）。"""
        from nooshare_core.backtest.execution.engine import EngineConfig, run as engine_run

        bars = {
            DATE: {SYM: Bar(date=DATE, symbol=SYM, open=10.0, high=10.1, low=9.9,
                            close=10.0, volume=1000.0, pre_close=10.0,
                            exchange="sh", canonical_id="600519", is_st=True)},
            NEXT_DATE: {SYM: Bar(date=NEXT_DATE, symbol=SYM, open=10.2, high=10.3,
                                 low=10.1, close=10.25, volume=1000.0,
                                 pre_close=10.0, exchange="sh",
                                 canonical_id="600519", is_st=True)},
        }
        result = engine_run(
            bars, {DATE: TargetPortfolio(decision_date=DATE, weights={SYM: 0.5})},
            EngineConfig(initial_cash=CASH),
        )
        assert result.fills == []
        assert result.orders and result.orders[0].reason == "ST"


# ---------------------------------------------------------------------------
# 4. 下一区间 Open 代理成交
# ---------------------------------------------------------------------------

class TestNextIntervalOpenProxy:

    def test_fill_price_is_next_interval_open_not_decision_bar_close(self):
        """D=09:31 决策 → 成交用 [09:31,09:32) 的 Open=10.50，绝非决策 Bar close。

        手算：决策区间 close=10.90（禁用于成交）；执行区间 open=10.50 →
        BUY fill 价 = 10.50×1.0005=10.505250。误用 close 会得到 10.905450。
        """
        bars = [
            _bar(9, 30, 10.0, 10.95, 9.9, 10.9),
            _bar(9, 31, 10.5, 10.6, 10.4, 10.55),
        ]
        out = run_timebar_backtest(
            bars,
            [_dec(shanghai_dt(DATE, 9, 31), {SYM: 0.1}, decision_id="buy")],
            initial_cash=CASH, pre_closes=dict(PC),
        )
        assert len(out.fills) == 1
        assert float(out.fills[0].price) == pytest.approx(10.5 * 1.0005, rel=1e-12)
        assert float(out.fills[0].price) != pytest.approx(10.9 * 1.0005, rel=1e-6)

    def test_decision_bar_own_close_never_used_even_when_only_bar(self):
        """没有下一区间 → 不得用决策 Bar 自身 close 成交；留痕代替造成交。"""
        out = run_timebar_backtest(
            [_bar(9, 30, 10.0, 10.95, 9.9, 10.9)],
            [_dec(shanghai_dt(DATE, 9, 31), {SYM: 0.5}, decision_id="buy")],
            initial_cash=CASH, pre_closes=dict(PC),
        )
        assert out.fills == []
        assert any(d.reason == "NO_MARKET_DATA_BEFORE_END" for d in out.deviations)

    def test_interval_volume_not_treated_as_open_liquidity(self):
        """区间成交量不约束开盘可成交性（只受现金/持仓约束，且声明代理成交）。

        等价性证明：仅把执行区间 volume 从 1,000,000 改为 1，成交股数必须相同。
        """
        dec = [_dec(shanghai_dt(DATE, 9, 31), {SYM: 1.0}, decision_id="buy")]
        a = run_timebar_backtest(
            [_bar(9, 30, 10.0, 10.1, 9.9, 10.0),
             _bar(9, 31, 10.5, 10.6, 10.4, 10.55, volume=1_000_000.0)],
            dec, initial_cash=CASH, pre_closes=dict(PC),
        )
        b = run_timebar_backtest(
            [_bar(9, 30, 10.0, 10.1, 9.9, 10.0),
             _bar(9, 31, 10.5, 10.6, 10.4, 10.55, volume=1.0)],
            dec, initial_cash=CASH, pre_closes=dict(PC),
        )
        assert len(a.fills) == 1 and len(b.fills) == 1
        assert a.fills[0].shares == b.fills[0].shares
        assert a.metadata.config["is_proxy_fill"] is True
        assert FILL_POLICY.startswith("TimeBar next-interval open")
        assert "no intraday queue reconstruction" in FILL_POLICY
        assert a.metadata.config["execution_model_id"] == EXECUTION_MODEL_ID
        assert a.metadata.config["price_convention"] == "timebar_next_interval_open_proxy"
        for cap in ("open_auction_matching", "close_auction_matching",
                    "intraday_queue_priority"):
            assert cap in UNSUPPORTED_CAPABILITIES


# ---------------------------------------------------------------------------
# 5. 止盈 / 止损同 Bar 歧义
# ---------------------------------------------------------------------------

class TestStopTakeAmbiguity:
    """执行区间同时穿越 stop 与 take 阈值时，内核**不重建 bar 内路径**。

    代码事实：
      - execution.py:220-224：trigger_type=="touch" → exec_price = order.trigger_price；
      - kernel.py:121：trigger_price 按 **reason** 选取（STOP_LOSS→stop，否则 take）；
      - 不校验该价格是否落在执行区间 [low, high] 内；
      - TargetPortfolio.exit_signals 每 symbol 只有一个元组 → "先触哪个"
        完全由策略声明决定，内核无 path_ambiguous 概念。
    本类锁定该行为；歧义处理是**策略侧/Phase 6 退出规则冻结**的职责（设计缺口
    已报告 lead）。T+1 关闭仅为隔离取价语义（真实 T+1 由 §1 覆盖）。
    """

    def _bars(self):
        return [
            _bar(9, 30, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 31, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 32, 10.0, 10.1, 9.4, 10.0),    # 执行区间：low 9.4
            _bar(9, 33, 10.0, 10.6, 9.4, 10.2),
        ]

    def _run(self, reason: str, stop: float = 9.6):
        return run_timebar_backtest(
            self._bars(),
            [
                _dec(shanghai_dt(DATE, 9, 31), {SYM: 0.3}, decision_id="buy"),
                _dec(shanghai_dt(DATE, 9, 32), {SYM: 0.3},
                     exit_signals={SYM: (reason, 10.0, stop, 10.5, "touch")},
                     decision_id="exit"),
            ],
            initial_cash=CASH, pre_closes=dict(PC), rules=NO_T1,
        )

    def test_stop_reason_fills_at_stop_price_regardless_of_bar_path(self):
        out = self._run("STOP_LOSS")
        sells = [f for f in out.fills if f.side == "SELL"]
        assert len(sells) == 1
        # 成交价 = stop 9.60×(1-5bp)，而非 open 10.0 / high 10.1 / low 9.4
        assert float(sells[0].price) == pytest.approx(9.6 * (1 - 5e-4), rel=1e-9)

    def test_take_reason_fills_at_take_price_on_identical_bars(self):
        """同一份 Bar 只换 reason → 成交价变 take 10.50×(1-5bp)。

        证明"先触哪个"完全由策略声明决定（内核无路径重建、无先到判定）。
        """
        out = self._run("TAKE_PROFIT")
        sells = [f for f in out.fills if f.side == "SELL"]
        assert len(sells) == 1
        assert float(sells[0].price) == pytest.approx(10.5 * (1 - 5e-4), rel=1e-9)

    def test_touch_price_is_not_validated_against_interval_range(self):
        """**行为锁定（非期望放行）**：touch 价超出执行区间 [low,high] 也照样成交。

        stop=8.00 远低于执行区间 [09:32,09:33) 的 low=9.4 → 内核仍以 8.00×(1-5bp)
        成交。G2 退出规则冻结必须在策略侧保证阈值可达，并 disclosure 该代理语义。
        """
        out = self._run("STOP_LOSS", stop=8.0)
        sells = [f for f in out.fills if f.side == "SELL"]
        assert len(sells) == 1
        assert float(sells[0].price) == pytest.approx(8.0 * (1 - 5e-4), rel=1e-9)
        exec_slice = slices_from_events([self._bars()[2]])[0]
        assert not (exec_slice.low <= float(sells[0].price) <= exec_slice.high)

    def test_gap_type_fills_at_open_even_when_threshold_crossed(self):
        """trigger_type="gap" → 以执行区间 Open 成交（不用阈值价）。与 touch 对照。"""
        out = run_timebar_backtest(
            self._bars(),
            [
                _dec(shanghai_dt(DATE, 9, 31), {SYM: 0.3}, decision_id="buy"),
                _dec(shanghai_dt(DATE, 9, 32), {SYM: 0.3},
                     exit_signals={SYM: ("STOP_LOSS", 10.0, 9.6, 10.5, "gap")},
                     decision_id="exit"),
            ],
            initial_cash=CASH, pre_closes=dict(PC), rules=NO_T1,
        )
        sells = [f for f in out.fills if f.side == "SELL"]
        assert len(sells) == 1
        assert float(sells[0].price) == pytest.approx(10.0 * (1 - 5e-4), rel=1e-9)


# ---------------------------------------------------------------------------
# 6. 收盘竞价桶与日末决策
# ---------------------------------------------------------------------------

class TestClosingAuctionBucket:
    """g4tic 的 15:00 收盘竞价桶在分钟事件流中的表达（实测修正 Phase 0 R3 措辞）。

    **契约事实（实测）**：TimeBarPayload.__post_init__（marketdata.py:185-189）
    要求 interval_end > interval_start —— "start==end 的单点竞价桶"在当前契约
    下**不可表达**。正确构造：[15:00,15:01)、OHLC=竞价价、available_at=15:01。
    """

    def test_zero_length_auction_bucket_is_rejected_by_contract(self):
        with pytest.raises(DataError, match="interval_end > interval_start"):
            TimeBarPayload(
                interval_start=shanghai_dt(DATE, 15, 0),
                interval_end=shanghai_dt(DATE, 15, 0),
                open=1685.01, high=1685.01, low=1685.01, close=1685.01,
                volume=278.0,
            )

    def test_auction_bucket_as_next_minute_enables_15_00_fill(self):
        """15:00 时刻可用的决策（依据 [14:59,15:00) 收盘）→ 用收盘竞价桶 Open 成交。

        R4 实质断言：竞价价 9.90 写入 [15:00,15:01) open → BUY fill=9.90×1.0005，
        timestamp=15:01（该区间收盘）。
        """
        bars = [
            _bar(14, 58, 10.0, 10.1, 9.9, 10.0),
            _bar(14, 59, 10.0, 10.1, 9.9, 10.0),
            _bar(15, 0, 9.9, 9.9, 9.9, 9.9),
        ]
        out = run_timebar_backtest(
            bars,
            [_dec(shanghai_dt(DATE, 15, 0), {SYM: 0.2}, decision_id="buy_at_close")],
            initial_cash=CASH, pre_closes=dict(PC),
        )
        assert len(out.fills) == 1
        assert float(out.fills[0].price) == pytest.approx(9.9 * 1.0005, rel=1e-12)
        assert out.fills[0].timestamp == shanghai_dt(DATE, 15, 1)

    def test_decision_at_last_bucket_records_deviation_with_minute_path_reason(self):
        """最后一根桶收盘后的决策（无下一区间）→ 绝不成交，留痕。

        行为事实：分钟 Driver 用 NO_MARKET_DATA_BEFORE_END（intraday.py:419-427），
        日线 Driver 用 NO_NEXT_SESSION（engine.py:233-240）——命名不一致，
        报 lead 裁决是否统一；本测试锁定当前两种实际 reason。
        """
        out = run_timebar_backtest(
            [_bar(14, 58, 10.0, 10.1, 9.9, 10.0),
             _bar(14, 59, 10.0, 10.1, 9.9, 10.0)],
            [_dec(shanghai_dt(DATE, 15, 0), {SYM: 0.2}, decision_id="late")],
            initial_cash=CASH, pre_closes=dict(PC),
        )
        assert out.fills == []
        reasons = [d.reason for d in out.deviations]
        assert "NO_MARKET_DATA_BEFORE_END" in reasons
        assert "NO_NEXT_SESSION" not in reasons


# ---------------------------------------------------------------------------
# 7. 时间戳链
# ---------------------------------------------------------------------------

class TestTimestampChain:
    """Decision.available_at → ExitIntent → ExitEvent → Order → Fill → Ledger
    全链 tz-aware、口径一致；日线路径 timestamp=None 保持。

    （本类关闭 T+1 以隔离时间戳语义——一次 Run 内同时观测 BUY 与 SELL 成交；
    真实 T+1 拦截行为由 §1 用默认 RuleSet 覆盖。）
    """

    def _run(self):
        bars = [
            _bar(9, 30, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 31, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 32, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 33, 9.5, 9.6, 9.4, 9.5),
        ]
        return run_timebar_backtest(
            bars,
            [
                _dec(shanghai_dt(DATE, 9, 31), {SYM: 0.3}, decision_id="buy"),
                _dec(shanghai_dt(DATE, 9, 32), {SYM: 0.3},
                     exit_signals={SYM: ("STOP_LOSS", 10.0, 9.6, 10.5, "gap")},
                     decision_id="exit"),
            ],
            initial_cash=CASH, pre_closes=dict(PC), rules=NO_T1,
        )

    def test_fill_timestamps_equal_executing_interval_end(self):
        out = self._run()
        assert len(out.fills) == 2
        buy = [f for f in out.fills if f.side == "BUY"][0]
        sell = [f for f in out.fills if f.side == "SELL"][0]
        assert buy.timestamp == shanghai_dt(DATE, 9, 32)    # [09:31,09:32) 收盘
        assert sell.timestamp == shanghai_dt(DATE, 9, 33)   # [09:32,09:33) 收盘
        for f in out.fills:
            assert f.timestamp.utcoffset() is not None      # 全链 aware
        for o in out.orders:
            assert o.timestamp in (shanghai_dt(DATE, 9, 32), shanghai_dt(DATE, 9, 33))

    def test_exit_event_timestamp_is_decision_time_not_fill_time(self):
        out = self._run()
        stop_events = [e for e in out.exit_events if e.reason == "STOP_LOSS"]
        assert len(stop_events) == 1
        assert stop_events[0].timestamp == shanghai_dt(DATE, 9, 32)   # 决策触发时刻
        sells = [f for f in out.fills if f.side == "SELL"]
        assert [f.timestamp for f in sells] == [shanghai_dt(DATE, 9, 33)]  # 成交时刻

    def test_fill_order_exit_ledger_identity_links_consistent(self):
        out = self._run()
        order_ids = {o.order_id for o in out.orders}
        exit_ids = {e.exit_event_id for e in out.exit_events}
        for f in out.fills:
            assert f.order_id in order_ids
            assert f.fill_id
        sell = [f for f in out.fills if f.side == "SELL"][0]
        assert sell.exit_event_id in exit_ids
        trade_entries = [e for e in out.ledger if e.kind in ("BUY", "SELL")]
        assert len(trade_entries) == len(out.fills)
        for entry, fill in zip(trade_entries, out.fills):
            assert entry.symbol == fill.symbol
            assert entry.shares == fill.shares
            assert entry.timestamp == fill.timestamp   # Fill→Ledger 同一时刻
        for p in out.positions:
            assert p is not None                        # 快照链存在

    def test_daily_path_keeps_timestamp_none(self):
        """日线路径不受分钟改动影响：timestamp 必须保持 None。"""
        from nooshare_core.backtest.execution.engine import EngineConfig, run as engine_run

        bars = {
            DATE: {SYM: Bar(date=DATE, symbol=SYM, open=10.0, high=10.1, low=9.9,
                            close=10.0, volume=1000.0, pre_close=10.0,
                            exchange="sh", canonical_id="600519")},
            NEXT_DATE: {SYM: Bar(date=NEXT_DATE, symbol=SYM, open=10.2, high=10.3,
                                 low=10.1, close=10.25, volume=1000.0,
                                 pre_close=10.0, exchange="sh",
                                 canonical_id="600519")},
        }
        result = engine_run(
            bars, {DATE: TargetPortfolio(decision_date=DATE, weights={SYM: 0.5})},
            EngineConfig(initial_cash=CASH),
        )
        assert result.fills
        for f in result.fills:
            assert f.timestamp is None
        for o in result.orders:
            assert o.timestamp is None
        for e in result.ledger:
            assert e.timestamp is None


# ---------------------------------------------------------------------------
# 8. 手数取整、费用与滑点
# ---------------------------------------------------------------------------

class TestLotAndCosts:

    def test_lot_rounding_down_to_hundred_shares(self):
        """100 股一手、向下取整（allow_fractional 固定 False，intraday.py:286）。

        手算：weight=0.3 → 目标市值 300,000；执行区间 open=10.50 →
        want = floor(300000/10.50/100)×100 = floor(285.71…)×100 = 28,500。
        """
        out = run_timebar_backtest(
            [_bar(9, 30, 10.0, 10.1, 9.9, 10.0),
             _bar(9, 31, 10.5, 10.6, 10.4, 10.55)],
            [_dec(shanghai_dt(DATE, 9, 31), {SYM: 0.3}, decision_id="buy")],
            initial_cash=CASH, pre_closes=dict(PC),
        )
        assert len(out.fills) == 1
        shares = out.fills[0].shares
        assert shares % 100 == 0
        assert shares == int(0.3 * CASH / 10.5 // 100) * 100      # 28,500

    def test_cost_model_applied_to_real_fill_values(self):
        """费用/滑点作用于真实 Fill；口径与 run_backtest_v2:43-44 完全对齐。

        手算（BUY open=10.50, shares=100）：
          slip_px    = 10.50×1.0005 = 10.505250
          gross      = 1050.525
          commission = 1050.525×2.5bp = 0.262631（round 6）
          stamp      = 0（买入无印花税）
          transfer   = 0（过户费默认 0）
          slippage   = 0.00525×100 = 0.525
        """
        costs = CostModel(commission_bp=2.5, stamp_bp=5.0, slippage_bp=5.0,
                          transfer_bp=0.0)
        out = run_timebar_backtest(
            [_bar(9, 30, 10.0, 10.1, 9.9, 10.0),
             _bar(9, 31, 10.5, 10.6, 10.4, 10.55)],
            [_dec(shanghai_dt(DATE, 9, 31), {SYM: 0.002}, decision_id="buy")],
            initial_cash=CASH, pre_closes=dict(PC), cost_model=costs,
        )
        assert len(out.fills) == 1
        fill = out.fills[0]
        assert fill.shares == 100
        assert float(fill.price) == pytest.approx(10.505250, abs=1e-9)
        assert float(fill.commission) == pytest.approx(
            round(float(fill.price) * fill.shares * 2.5e-4, 6), rel=0, abs=1e-9)
        assert fill.stamp_duty == 0.0
        assert fill.transfer_fee == 0.0
        assert float(fill.slippage) == pytest.approx(0.525, abs=1e-9)
        cfg = out.metadata.config
        assert (cfg["commission_bp"], cfg["stamp_bp"], cfg["slippage_bp"],
                cfg["transfer_bp"]) == (2.5, 5.0, 5.0, 0.0)

    def test_stamp_duty_only_on_sell_side(self):
        """印花税只在卖出：BUY.stamp_duty==0；SELL.stamp_duty == round(价×量×5bp)。"""
        out = run_timebar_backtest(
            [_bar(9, 30, 10.0, 10.1, 9.9, 10.0),
             _bar(9, 31, 10.0, 10.1, 9.9, 10.0),
             _bar(9, 32, 10.0, 10.1, 9.9, 10.0),
             _bar(9, 30, 10.0, 10.1, 9.9, 10.0, date=NEXT_DATE),
             _bar(9, 31, 10.0, 10.1, 9.9, 10.0, date=NEXT_DATE)],
            [
                _dec(shanghai_dt(DATE, 9, 31), {SYM: 0.1}, decision_id="buy"),
                _dec(shanghai_dt(NEXT_DATE, 9, 30), {}, decision_id="sell",
                     date=NEXT_DATE),
            ],
            initial_cash=CASH, pre_closes={**PC, **PC_NEXT},
        )
        buy = [f for f in out.fills if f.side == "BUY"]
        sell = [f for f in out.fills if f.side == "SELL"]
        assert buy and sell
        assert buy[0].stamp_duty == 0.0
        assert float(sell[0].price) == pytest.approx(10.0 * (1 - 5e-4), rel=1e-12)
        assert float(sell[0].stamp_duty) == pytest.approx(
            round(float(sell[0].price) * sell[0].shares * 5e-4, 6), abs=1e-9)


# ---------------------------------------------------------------------------
# 9. PARTIAL Bar 的 raise 契约（端到端）
# ---------------------------------------------------------------------------

class TestPartialBarEndToEnd:
    """既有 test_intraday.test_partial_bar_rejected 只测 slices_from_events 层；
    G2 适配器把源分钟桶直接喂 run_timebar_backtest，必须确认端到端同样是
    **整 Run raise**——这就是"适配器必须源头过滤 PARTIAL"的契约依据。"""

    def test_partial_bucket_raises_end_to_end(self):
        bars = [
            _bar(9, 30, 10.0, 10.1, 9.9, 10.0),
            _bar(9, 31, 10.2, 10.3, 10.1, 10.25, partial=True),
            _bar(9, 32, 10.3, 10.4, 10.2, 10.35),
        ]
        with pytest.raises(TimeBarExecutionError, match="拒绝 PARTIAL Bar"):
            run_timebar_backtest(
                bars,
                [_dec(shanghai_dt(DATE, 9, 31), {SYM: 0.2}, decision_id="buy")],
                initial_cash=CASH, pre_closes=dict(PC),
            )

    def test_partial_error_message_carries_event_id_for_audit(self):
        with pytest.raises(TimeBarExecutionError) as excinfo:
            slices_from_events([_bar(9, 31, 10.0, 10.1, 9.9, 10.0, partial=True)])
        assert f"tb:{DATE}:{SYM}:0931" in str(excinfo.value)

    def test_unknown_completeness_is_not_rejected_documenting_gap(self):
        """行为锁定：只拦 PARTIAL，UNKNOWN 不会被拒 → 适配器必须把无法确证
        完整的桶显式标 PARTIAL（或在源头丢弃），不得用 UNKNOWN 蒙混。"""
        payload = TimeBarPayload(
            interval_start=shanghai_dt(DATE, 9, 30),
            interval_end=shanghai_dt(DATE, 9, 31),
            open=10.0, high=10.1, low=9.9, close=10.0, volume=1000.0,
            completeness=Completeness.UNKNOWN,
        )
        ev = envelope_for_time_bar(
            event_id="tb-unknown", symbol_id=SYM, exchange="sh", payload=payload,
            source_id="g2-fixture", source_version="v1",
        )
        slices = slices_from_events([ev])          # 不 raise（当前行为）
        assert len(slices) == 1
        assert slices[0].available_at == shanghai_dt(DATE, 9, 31)

    def test_envelope_available_at_before_interval_end_is_rejected(self):
        """前视在契约层即被拒：available_at < interval_end → DataError。"""
        payload = TimeBarPayload(
            interval_start=shanghai_dt(DATE, 9, 30),
            interval_end=shanghai_dt(DATE, 9, 31),
            open=10.0, high=10.1, low=9.9, close=10.0,
        )
        with pytest.raises(DataError, match="构成前视"):
            envelope_for_time_bar(
                event_id="tb-lookahead", symbol_id=SYM, exchange="sh",
                payload=payload, source_id="g2-fixture", source_version="v1",
                available_at=shanghai_dt(DATE, 9, 30, 30),
            )

    def test_fill_never_uses_decision_interval_close(self):
        """决策只能基于已收盘区间；成交只能用下一区间 open——一次 Run 同时验证
        两个方向的隔离：close=10.8 的决策区间不得成为任何成交价。"""
        out = run_timebar_backtest(
            [_bar(9, 30, 10.0, 10.9, 9.9, 10.8),
             _bar(9, 31, 10.2, 10.3, 10.1, 10.25)],
            [_dec(shanghai_dt(DATE, 9, 31), {SYM: 0.1}, decision_id="buy")],
            initial_cash=CASH, pre_closes=dict(PC),
        )
        assert len(out.fills) == 1
        assert float(out.fills[0].price) == pytest.approx(10.2 * 1.0005, rel=1e-12)
        assert all(abs(float(f.price) - 10.8) > 1e-6 for f in out.fills)
