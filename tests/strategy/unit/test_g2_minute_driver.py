"""G2 Phase 4+6 — 分钟驱动端到端接线测试（run_g2_minute，可手算）。

内核语义基线（Phase 5 实测）：决策 available_at=D 在 ts=D 收取，下一根区间
（interval_start >= D）收盘时刻以该区间 open 成交。

手算锚：
- 建仓：决策 13:05 → 执行区间 [13:05,13:06) open=10.00 → Fill.price=10.005
  （滑点 5bp 含入价，costs.py buy slip_px）→ ref=10.005
- stop = 10.005×0.95 = 9.50475；take = 10.005×1.10 = 11.0055
- touch 卖 fill 价 = 9.50475×0.9995 = 9.499998（round 6）
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from nooshare_core.backtest.market_data.decision import DecisionEvent
from nooshare_core.backtest.market_data.marketdata import (
    BarSemantics,
    Completeness,
    EventType,
    MarketEventEnvelope,
    Precision,
    TimeBarPayload,
)
from nooshare_core.backtest.domain.models import TargetPortfolio

from nooshare_core.strategy.g2_minute.driver import run_g2_minute
from nooshare_core.strategy.g2_minute.exit_rules import (
    REASON_MAX_HOLDING,
    REASON_STOP_LOSS,
    MinuteExitConfig,
)

TZ = timezone(timedelta(hours=8))
SYM = "sz000001"
D1, D2, D3 = 20240102, 20240103, 20240104
PC = {(D1, SYM): 10.0, (D2, SYM): 10.0, (D3, SYM): 9.0}
CFG = MinuteExitConfig(take_profit=0.10, stop_loss=0.05, max_holding_days=3,
                       per_signal_weight=0.10)
REF = 10.005
STOP = round(REF * 0.95, 10)     # 9.50475
TAKE = round(REF * 1.10, 10)     # 11.0055


def T(d, hh, mm):
    return datetime(d // 10000, d // 100 % 100, d % 100, hh, mm, tzinfo=TZ)


def ev(date, hh, mm, o, h, l, c, vol=1e6, symbol=SYM):
    start = T(date, hh, mm)
    end = start + timedelta(minutes=1)
    payload = TimeBarPayload(
        interval_start=start, interval_end=end,
        open=o, high=h, low=l, close=c, volume=vol,
        completeness=Completeness.COMPLETE,
        semantics=BarSemantics.LEFT_CLOSED_RIGHT_OPEN,
    )
    return MarketEventEnvelope(
        event_id=f"tb:{date}:{symbol}:{hh:02d}{mm:02d}",
        event_type=EventType.BAR, symbol_id=symbol, exchange=symbol[:2],
        trading_date=date, event_timestamp=end, available_at=end,
        timestamp_precision=Precision.SECOND,
        source_id="g2-fixture", source_version="v1", payload=payload,
    )


def dec(ts, weights, hold=frozenset(), exit_signals=None, did=None):
    return DecisionEvent(
        decision_id=did or f"fx-{ts.strftime('%m%d%H%M%S')}",
        decision_timestamp=ts, available_at=ts,
        target_portfolio=TargetPortfolio(
            decision_date=ts.year * 10000 + ts.month * 100 + ts.day,
            weights=dict(weights), hold=hold, exit_signals=exit_signals or {}),
        source_id="g2-fixture", source_version="v1",
    )


def entry_events():
    """D1 建仓链：决策 13:05 → BUY @10.005（13:05 区间 open=10.00）。"""
    return [
        ev(D1, 13, 4, 9.99, 10.05, 9.95, 10.00),
        ev(D1, 13, 5, 10.00, 10.10, 9.98, 10.05),   # 执行区间（BUY 发生处）
        ev(D1, 13, 6, 10.05, 10.10, 10.00, 10.02),
    ]


ENTRY_DEC = [dec(T(D1, 13, 5), {SYM: 0.10})]


class TestBuyChain:
    def test_signal_available_at_executes_next_interval_open(self):
        run = run_g2_minute(entry_events(), ENTRY_DEC, CFG, pre_closes=PC,
                            run_id="r1")
        buys = [f for f in run.result.fills if f.side == "BUY"]
        assert len(buys) == 1
        assert float(buys[0].price) == pytest.approx(10.005)      # 10.00×(1+5bp)
        assert buys[0].timestamp == T(D1, 13, 6)           # 执行区间收盘时刻
        # 决策 Bar（[13:04,13:05) close=10.00）绝不成为成交价
        assert float(buys[0].price) != pytest.approx(10.00)

    def test_missing_decision_not_replayed(self):
        events = entry_events() + [ev(D2, 9, 30, 10.0, 10.1, 9.9, 10.0),
                                   ev(D2, 9, 31, 10.0, 10.1, 9.9, 10.0),
                                   ev(D2, 9, 32, 10.0, 10.1, 9.9, 10.0)]
        run = run_g2_minute(events, ENTRY_DEC, CFG, pre_closes=PC, run_id="r2")
        assert len([f for f in run.result.fills if f.side == "BUY"]) == 1


class TestExitChain:
    def test_stop_touch_fills_at_declared_threshold(self):
        events = entry_events() + [
            ev(D2, 9, 30, 9.90, 9.95, 9.40, 9.45),    # 决策 Bar：low<STOP<open → touch
            ev(D2, 9, 31, 9.52, 9.55, 9.50, 9.53),    # 执行区间 open=9.52 > STOP → 保持 touch
        ]
        run = run_g2_minute(events, ENTRY_DEC, CFG, pre_closes=PC, run_id="r3")
        sells = [f for f in run.result.fills if f.side == "SELL"]
        assert len(sells) == 1
        assert float(sells[0].price) == pytest.approx(round(STOP * 0.9995, 6))
        # touch 声明价在执行区间可成交性由策略侧判定式结构保证（∈ 决策 Bar [low,open]）
        assert sells[0].timestamp == T(D2, 9, 32)
        assert len(run.result.exit_events) == 1
        eev = run.result.exit_events[0]
        assert eev.reason == REASON_STOP_LOSS and eev.status == "complete"
        assert run.exit_audit[0]["trigger_type"] == "touch"
        # 一个 Trade，非两个
        assert len(run.result.trades) == 1

    def test_double_hit_same_bar_declares_single_stop(self):
        events = entry_events() + [
            ev(D2, 9, 30, 9.90, 11.60, 9.30, 9.50),   # 同 Bar 双穿（open 未越阈）
            ev(D2, 9, 31, 9.52, 9.60, 9.50, 9.55),
        ]
        run = run_g2_minute(events, ENTRY_DEC, CFG, pre_closes=PC, run_id="r4")
        assert len(run.result.exit_events) == 1
        assert run.result.exit_events[0].reason == REASON_STOP_LOSS
        assert run.exit_audit[0]["hit_stop"] and run.exit_audit[0]["hit_take"]
        assert len(run.result.trades) == 1

    def test_stop_gap_when_open_below_threshold_conservatized(self):
        # 决策 Bar 开盘已越过 stop → gap 意图；执行区间 open 更低 → 按 open 成交
        events = entry_events() + [
            ev(D2, 9, 30, 9.30, 9.40, 9.20, 9.25),    # open 9.30 <= STOP → gap
            ev(D2, 9, 31, 9.20, 9.25, 9.15, 9.20),    # 执行 open=9.20
        ]
        run = run_g2_minute(events, ENTRY_DEC, CFG, pre_closes=PC, run_id="r5")
        sells = [f for f in run.result.fills if f.side == "SELL"]
        assert len(sells) == 1
        assert float(sells[0].price) == pytest.approx(round(9.20 * 0.9995, 6))
        assert run.exit_audit[0]["trigger_type"] == "gap"

    def test_limit_down_blocks_exit_intent_kept_next_day(self):
        # D2 一字跌停（pre_close 10 → ld 9.00，open 9.00）：STOP 意图被拒保留，
        # D3（pre_close 9.00 → ld 8.10）open 9.20 成交，同一 exit_event_id
        events = entry_events() + [
            ev(D2, 9, 30, 9.00, 9.00, 9.00, 9.00),    # 决策 Bar（open<=STOP → gap）
            ev(D2, 9, 31, 9.00, 9.00, 9.00, 9.00),    # 执行区间 → OPEN_LIMIT_DOWN 拒
            ev(D3, 9, 30, 9.20, 9.30, 9.10, 9.25),    # D3 首根（执行位 ts=9:31）
        ]
        run = run_g2_minute(events, ENTRY_DEC, CFG, pre_closes=PC, run_id="r6")
        rejected = [o for o in run.result.orders
                    if o.side == "SELL" and o.status == "REJECTED"]
        assert rejected and rejected[0].reason == "OPEN_LIMIT_DOWN"
        sells = [f for f in run.result.fills if f.side == "SELL"]
        assert len(sells) == 1 and sells[0].date == D3
        assert len(run.result.exit_events) == 1       # 重试复用同一退出身份
        assert run.result.exit_events[0].status == "complete"

    def test_abandoned_when_never_executable(self):
        events = entry_events() + [
            ev(D2, 9, 30, 9.00, 9.00, 9.00, 9.00),
            ev(D2, 9, 31, 9.00, 9.00, 9.00, 9.00),
        ]
        run = run_g2_minute(events, ENTRY_DEC, CFG, pre_closes=PC, run_id="r7")
        assert run.result.exit_events[0].status == "abandoned"
        dev = [d for d in run.result.deviations
               if d.reason == "PENDING_EXIT_STOP_LOSS_INCOMPLETE"]
        assert dev and dev[0].symbol == SYM

    def test_entry_day_no_exit_despite_deep_bar(self):
        # 建仓日深跌 Bar 不评估退出（冻结）：无 SELL 无 ExitEvent
        events = entry_events() + [ev(D1, 13, 7, 8.00, 8.10, 7.90, 8.00)]
        run = run_g2_minute(events, ENTRY_DEC, CFG, pre_closes=PC, run_id="r8")
        assert not [f for f in run.result.fills if f.side == "SELL"]
        assert run.result.exit_events == []

    def test_expiry_fires_last_continuous_bar_auction_execution(self):
        # 持有交易日 D1(1) D2(2) D3(3) → D3 最后一根连续竞价 Bar（14:57 桶收盘
        # 14:58）到期触发；收盘竞价桶 [15:00,15:01) 作执行位
        events = entry_events() + [
            ev(D2, 9, 30, 10.0, 10.1, 9.90, 10.0),
            ev(D3, 14, 57, 10.00, 10.05, 9.95, 10.00),   # 当日末根连续桶 → 到期判定
            ev(D3, 15, 0, 9.80, 9.80, 9.80, 9.80),       # 收盘竞价桶（执行区间）
        ]
        run = run_g2_minute(events, ENTRY_DEC, CFG, pre_closes=PC, run_id="r9")
        assert len(run.result.exit_events) == 1
        eev = run.result.exit_events[0]
        assert eev.reason == REASON_MAX_HOLDING
        sells = [f for f in run.result.fills if f.side == "SELL"]
        assert sells and sells[0].timestamp == T(D3, 15, 1)
        assert run.exit_audit[0]["holding_days"] == 3

    def test_expiry_not_fired_mid_day(self):
        # 到期日午盘 Bar（非当日末根）不触发到期；触发时刻=当日末根收盘
        events = entry_events() + [
            ev(D2, 9, 30, 10.0, 10.1, 9.90, 10.0),
            ev(D3, 10, 0, 10.00, 10.05, 9.95, 10.00),    # 午盘：days=3 但非末根
            ev(D3, 10, 1, 10.00, 10.05, 9.95, 10.00),
            ev(D3, 14, 57, 10.00, 10.05, 9.95, 10.00),   # 末根 → 14:58 触发
        ]
        run = run_g2_minute(events, ENTRY_DEC, CFG, pre_closes=PC, run_id="r10")
        assert len(run.result.exit_events) == 1
        assert run.result.exit_events[0].timestamp == T(D3, 14, 58)

    def test_suspended_days_not_counted_in_holding(self):
        # D2 全日无 Bar（停牌）→ 到期顺延：D3 才是第 2 个持有交易日
        events = entry_events() + [
            ev(D3, 14, 57, 10.0, 10.1, 9.9, 10.0),
            ev(D3, 15, 0, 10.0, 10.0, 10.0, 10.0),
        ]
        run = run_g2_minute(events, ENTRY_DEC, CFG, pre_closes=PC, run_id="r11")
        assert run.result.exit_events == []  # days=2 < 3，未到期

    def test_hold_protects_existing_position(self):
        # 新信号买另一标的（无行情→拒单留痕），既有持仓必须在 hold 不被清仓
        events = entry_events() + [
            ev(D2, 13, 4, 10.0, 10.1, 9.9, 10.0),
            ev(D2, 13, 5, 10.0, 10.1, 9.9, 10.0),
        ]
        d2 = dec(T(D2, 13, 4), {"sz000002": 0.10})
        run = run_g2_minute(events, ENTRY_DEC + [d2], CFG, pre_closes=PC,
                            run_id="r12")
        assert not [f for f in run.result.fills if f.side == "SELL"]
        rejected = [o for o in run.result.orders if o.symbol == "sz000002"]
        assert rejected  # 无行情留痕（NO_MARKET_DATA 路径）


class TestConfigAndArtifact:
    def test_exit_params_frozen_in_metadata(self):
        run = run_g2_minute(entry_events(), ENTRY_DEC, CFG, pre_closes=PC,
                            run_id="r13")
        ep = run.result.metadata.config["exit_params"]
        assert ep["max_holding_days"] == 3 and ep["tie_break"] == "STOP_LOSS"
        assert ep["price_basis"] == "raw"
        assert ep["holding_counting"] == (
            "trading_days; entry_day=1; suspended_not_counted")

    def test_artifact_json_carries_minute_exit_audit(self):
        events = entry_events() + [
            ev(D2, 9, 30, 9.90, 9.95, 9.40, 9.45),
            ev(D2, 9, 31, 9.52, 9.55, 9.50, 9.53),
        ]
        run = run_g2_minute(events, ENTRY_DEC, CFG, pre_closes=PC, run_id="r14")
        art = run.to_artifact_dict()
        assert art["g2_exit_audit"][0]["signal_id"].startswith("g2:exit:STOP_LOSS:")
        assert "20240103T0931" in art["g2_exit_audit"][0]["signal_id"]

    def test_invalid_cfg_rejected(self):
        with pytest.raises(ValueError):
            MinuteExitConfig(max_holding_days=0)
        with pytest.raises(ValueError):
            MinuteExitConfig(take_profit=-0.1)


class TestT1OrderIdentity:
    def test_rejected_exit_generates_unique_order_ids_per_attempt(self):
        """跌停拒单场景：每次退出尝试生成唯一 order_id。

        根因：run_g2_minute() 未传入 exit_attempt_counter，内核每次重新初始化为
        空字典，导致同一 symbol 的 T+1 拒单共享同一 order_id。

        修复后：exit_attempt_counter 在循环外初始化并逐分钟传递/回写，每次退出
        尝试的 attempt_seq 递增，生成唯一 order_id。
        """
        # D2 一字跌停：5 根连续分钟 Bar，全部 9.00
        limit_down_bars = [
            ev(D2, 9, 30 + i, 9.00, 9.00, 9.00, 9.00)
            for i in range(5)
        ]
        events = entry_events() + limit_down_bars

        run = run_g2_minute(events, ENTRY_DEC, CFG, pre_closes=PC, run_id="r-oid")

        # 关键断言 1：所有 REJECTED SELL orders 的 order_id 必须全部唯一
        rejected_sells = [o for o in run.result.orders
                          if o.side == "SELL" and o.status == "REJECTED"]
        assert len(rejected_sells) >= 4, (
            f"Expected >=4 rejected SELL orders, got {len(rejected_sells)}"
        )
        order_ids = [o.order_id for o in rejected_sells]
        assert len(set(order_ids)) == len(order_ids), (
            f"Duplicate order_ids found: {order_ids}"
        )

        # 关键断言 2：REJECTED orders 数量 >= Bar 数量（每根执行 Bar 至少产生一个退出尝试）
        assert len(rejected_sells) >= len(limit_down_bars) - 1, (
            f"Expected >= {len(limit_down_bars) - 1} rejected orders (first bar is decision bar), got {len(rejected_sells)}"
        )

        # 关键断言 3：没有 SELL fill（跌停无法成交）
        sells = [f for f in run.result.fills if f.side == "SELL"]
        assert len(sells) == 0, f"Expected 0 SELL fills, got {len(sells)}"

        # 关键断言 4：exit_event 状态为 abandoned
        assert len(run.result.exit_events) == 1
        eev = run.result.exit_events[0]
        assert eev.status == "abandoned", (
            f"Expected exit_event status 'abandoned', got '{eev.status}'"
        )
        assert eev.reason == REASON_STOP_LOSS
    def test_next_day_sell_succeeds_after_t_plus_1(self):
        """T+1 正确行为：次日卖出成功（lot.bought_date < date）。

        本测试验证 A 股 T+1 结算规则的正确实现：
        - D1 买入（lot.bought_date=D1）
        - D1 同日不触发退出（entry-day freeze）
        - D2 触发止损退出 → 卖出成功（D2 > D1，T+1 通过）

        与跌停场景（OPEN_LIMIT_DOWN）不同，本测试验证正常的 T+1 通过路径。
        """
        # D1 建仓 + D2 触发止损
        events = entry_events() + [
            ev(D2, 9, 30, 9.40, 9.45, 9.35, 9.42),  # 低于止损价 9.50475
            ev(D2, 9, 31, 9.42, 9.45, 9.40, 9.43),
        ]

        run = run_g2_minute(events, ENTRY_DEC, CFG, pre_closes=PC, run_id="r-t1-next-day")

        # 关键断言 1：D1 没有 SELL 订单（entry-day freeze 生效）
        d1_sells = [o for o in run.result.orders if o.side == "SELL" and o.date == D1]
        assert len(d1_sells) == 0, (
            f"Expected 0 SELL orders on D1 (entry-day freeze), got {len(d1_sells)}"
        )

        # 关键断言 2：D2 有 SELL 订单且成功（T+1 通过）
        d2_sells = [o for o in run.result.orders if o.side == "SELL" and o.date == D2]
        assert len(d2_sells) >= 1, (
            f"Expected >=1 SELL orders on D2, got {len(d2_sells)}"
        )
        filled_sells = [o for o in d2_sells if o.status == "FILLED"]
        assert len(filled_sells) >= 1, (
            f"Expected >=1 FILLED SELL orders on D2, got {len(filled_sells)}"
        )

        # 关键断言 3：没有 T_PLUS_1 拒单（D2 卖出应该成功）
        t1_rejected = [o for o in run.result.orders
                       if o.side == "SELL" and o.status == "REJECTED" and o.reason == "T_PLUS_1"]
        assert len(t1_rejected) == 0, (
            f"Expected 0 T+1 rejected orders on D2, got {len(t1_rejected)}"
        )

        # 关键断言 4：exit_event 状态为 complete（成功退出）
        assert len(run.result.exit_events) == 1
        eev = run.result.exit_events[0]
        assert eev.status == "complete", (
            f"Expected exit_event status complete, got {eev.status}"
        )
        assert eev.reason == REASON_STOP_LOSS
