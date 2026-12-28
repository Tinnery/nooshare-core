"""G2 Phase 6 — 退出规则单测（可手算 fixture）。

覆盖：止盈触发 / 止损触发 / 最大持有交易日边界（买入日=第1天、到期日、
不可卖延后）/ 同 Bar 双穿歧义选 STOP_LOSS / 阈值可达性（gap|touch 结构
保证）/ 建仓当日不检查 / 停牌日不计持有天数 / T+1 与退出的内核交互。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from nooshare_core.strategy.g2_minute.exit_rules import (
    REASON_MAX_HOLDING,
    REASON_STOP_LOSS,
    REASON_TAKE_PROFIT,
    BarClose,
    MinuteExitConfig,
    evaluate_bar_close_exit,
    holding_trading_days,
)

TZ = timezone(timedelta(hours=8))
CFG = MinuteExitConfig(take_profit=0.10, stop_loss=0.05, max_holding_days=3)
# 可手算：ref=10.00 → sl=9.50 / tp=11.00


def bc(date, hh, mm, o, h, l, c, last=False, symbol="sz000001"):
    ts = datetime(date // 10000, date // 100 % 100, date % 100, hh, mm, tzinfo=TZ)
    return BarClose(symbol=symbol, date=date, ts=ts, open=o, high=h, low=l,
                    close=c, is_last_of_day=last)


D1, D2, D3, D4 = 20240102, 20240103, 20240104, 20240105
ACTIVE = [D1, D2, D3, D4]


class TestHoldingDays:
    def test_entry_day_is_first(self):
        assert holding_trading_days(D1, D1, ACTIVE) == 1

    def test_expiry_third_trading_day(self):
        assert holding_trading_days(D1, D3, ACTIVE) == 3

    def test_suspended_day_not_counted(self):
        # D2 停牌（无 Bar → 不在 active_days）：D1 建仓，D3 = 第 2 天
        assert holding_trading_days(D1, D3, [D1, D3, D4]) == 2

    def test_entry_not_in_active_raises(self):
        with pytest.raises(ValueError):
            holding_trading_days(D1, D3, [D2, D3])


class TestNoExitOnEntryDay:
    def test_entry_day_never_exits_even_if_thresholds_hit(self):
        # 建仓当日盘中双穿也不退出（冻结：对齐 units/decision.py 次日检查）
        e = evaluate_bar_close_exit(
            bc(D1, 10, 0, 10.0, 11.5, 9.0, 9.5, last=True),
            entry_date=D1, active_days=ACTIVE, ref_price=10.0, cfg=CFG)
        assert e is None

    def test_max_holding_1_defers_to_next_day(self):
        # 建仓当日到期（days=1）也不退出；顺延至次交易日日末
        cfg1 = MinuteExitConfig(max_holding_days=1, take_profit=0.10, stop_loss=0.05)
        assert evaluate_bar_close_exit(
            bc(D1, 14, 57, 10.0, 10.1, 9.9, 10.0, last=True),
            entry_date=D1, active_days=ACTIVE, ref_price=10.0, cfg=cfg1) is None
        e = evaluate_bar_close_exit(
            bc(D2, 14, 57, 10.0, 10.1, 9.9, 10.0, last=True),
            entry_date=D1, active_days=ACTIVE, ref_price=10.0, cfg=cfg1)
        assert e is not None and e.reason == REASON_MAX_HOLDING


class TestStopLoss:
    def test_touch_when_open_above_stop(self):
        # open 10.0 > sl 9.5，low 9.4 <= 9.5 → touch，声明价=9.5 ∈ (low,open] 可达
        e = evaluate_bar_close_exit(
            bc(D2, 10, 0, 10.0, 10.1, 9.4, 9.5),
            entry_date=D1, active_days=ACTIVE, ref_price=10.0, cfg=CFG)
        assert e.reason == REASON_STOP_LOSS and e.trigger_type == "touch"
        assert e.stop_price == pytest.approx(9.5)
        assert bc(D2, 10, 0, 10.0, 10.1, 9.4, 9.5).low < e.stop_price < 10.0

    def test_gap_when_open_at_or_below_stop(self):
        e = evaluate_bar_close_exit(
            bc(D2, 9, 30, 9.40, 9.45, 9.30, 9.35),
            entry_date=D1, active_days=ACTIVE, ref_price=10.0, cfg=CFG)
        assert e.reason == REASON_STOP_LOSS and e.trigger_type == "gap"

    def test_no_touch_above_stop(self):
        assert evaluate_bar_close_exit(
            bc(D2, 10, 0, 10.0, 10.2, 9.51, 10.1, last=True),
            entry_date=D1, active_days=ACTIVE, ref_price=10.0, cfg=CFG) is None


class TestTakeProfit:
    def test_touch_when_open_below_take(self):
        e = evaluate_bar_close_exit(
            bc(D2, 10, 0, 10.8, 11.1, 10.7, 11.0),
            entry_date=D1, active_days=ACTIVE, ref_price=10.0, cfg=CFG)
        assert e.reason == REASON_TAKE_PROFIT and e.trigger_type == "touch"
        assert e.take_price == pytest.approx(11.0)
        assert 10.8 < e.take_price <= 11.1  # ∈ (open, high] 可达

    def test_gap_when_open_above_take(self):
        e = evaluate_bar_close_exit(
            bc(D2, 9, 30, 11.2, 11.5, 11.0, 11.3),
            entry_date=D1, active_days=ACTIVE, ref_price=10.0, cfg=CFG)
        assert e.reason == REASON_TAKE_PROFIT and e.trigger_type == "gap"

    def test_strict_equality_boundary(self):
        # 冻结判定式与 units/decision.py 一致：open>=tp / open<=sl 即 gap 命中；
        # low<=sl / high>=tp 即 touch 命中（等号含）
        e = evaluate_bar_close_exit(
            bc(D2, 10, 0, 10.0, 11.0, 10.0, 10.5),
            entry_date=D1, active_days=ACTIVE, ref_price=10.0, cfg=CFG)
        assert e is not None and e.reason == REASON_TAKE_PROFIT  # high == tp → 命中


class TestTieBreak:
    def test_double_hit_same_bar_picks_stop_loss(self):
        # 同 Bar 双穿（low<=9.5 且 high>=11.0，开盘未越过任一阈值）
        bar = bc(D2, 10, 0, 10.2, 11.3, 9.2, 10.5, last=True)
        e = evaluate_bar_close_exit(bar, entry_date=D1, active_days=ACTIVE,
                                    ref_price=10.0, cfg=CFG)
        assert e.reason == REASON_STOP_LOSS  # 保守裁决（任务书 Phase 6 裁决 2）
        assert e.detail["hit_stop"] and e.detail["hit_take"]
        assert e.trigger_type == "touch"
        assert bar.low < e.stop_price < bar.open  # 可达性结构保证

    def test_expiry_beats_take_profit(self):
        # 到期日末根 + take 盘中触及 → 优先级 STOP > 到期 > TAKE
        e = evaluate_bar_close_exit(
            bc(D3, 14, 55, 10.8, 11.2, 10.7, 11.0, last=True),
            entry_date=D1, active_days=ACTIVE, ref_price=10.0, cfg=CFG)
        assert e.reason == REASON_MAX_HOLDING and e.trigger_type == "gap"


class TestMaxHoldingExpiry:
    def test_expiry_fires_only_on_last_bar(self):
        # 第 3 个交易日（max_holding=3）午盘不触发，日末触发
        assert evaluate_bar_close_exit(
            bc(D3, 10, 0, 10.0, 10.1, 9.9, 10.0, last=False),
            entry_date=D1, active_days=ACTIVE, ref_price=10.0, cfg=CFG) is None
        e = evaluate_bar_close_exit(
            bc(D3, 14, 57, 10.0, 10.1, 9.9, 10.0, last=True),
            entry_date=D1, active_days=ACTIVE, ref_price=10.0, cfg=CFG)
        assert e.reason == REASON_MAX_HOLDING
        assert e.detail["holding_days"] == 3

    def test_expiry_deferred_across_suspension(self):
        # D2 全日停牌：D1 建仓，max_holding=3 → D4 才是第 3 个持有交易日
        days = [D1, D3, D4]
        assert evaluate_bar_close_exit(
            bc(D3, 14, 57, 10.0, 10.1, 9.9, 10.0, last=True),
            entry_date=D1, active_days=days, ref_price=10.0, cfg=CFG) is None
        e = evaluate_bar_close_exit(
            bc(D4, 14, 57, 10.0, 10.1, 9.9, 10.0, last=True),
            entry_date=D1, active_days=days, ref_price=10.0, cfg=CFG)
        assert e.reason == REASON_MAX_HOLDING and e.detail["holding_days"] == 3

    def test_exit_signal_tuple_contract(self):
        # (reason, ref, stop, take, trigger_type) 与 TargetPortfolio.exit_signals 对齐
        e = evaluate_bar_close_exit(
            bc(D2, 10, 0, 10.0, 10.1, 9.4, 9.5),
            entry_date=D1, active_days=ACTIVE, ref_price=10.0, cfg=CFG)
        t = e.as_exit_signal_tuple()
        assert len(t) == 5 and t[0] == "STOP_LOSS" and t[4] == "touch"
