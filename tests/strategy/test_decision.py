"""units/decision.py 决策回调单元测试（合成数据，无 DB 依赖）。

覆盖决策语义：建仓日不检查退出、OLHC 触发顺序（止损优先）、
hold 保持未触发持仓、新信号等分空闲权重、持仓期间重复信号不加仓。
"""
from __future__ import annotations

import pytest

from nooshare_core.backtest.execution.engine import DecisionContext
from nooshare_core.backtest.domain.models import Bar, PositionView

from nooshare_core.strategy.trade_decision.decision import ExitRules, make_decision_fn


def _bar(date: int, symbol: str, o: float, h: float, l: float, c: float) -> Bar:
    return Bar(date=date, symbol=symbol, open=o, high=h, low=l, close=c,
               volume=1_000_000.0, canonical_id=symbol[2:], exchange=symbol[:2])


def _pos(symbol: str, entry_date: int, entry_price: float, shares: int = 10_000) -> PositionView:
    return PositionView(
        symbol=symbol, shares=shares,
        avg_cost=entry_price * 1.0008,
        first_entry_price=entry_price,
        first_entry_date=entry_date,
        sellable_shares=shares,
    )


def _ctx(date: int, bars: dict[str, Bar], positions=(), total=1_000_000.0, cash=500_000.0) -> DecisionContext:
    return DecisionContext(date=date, bars=bars, positions=tuple(positions),
                           cash=cash, total_asset=total)


RULES = ExitRules(take_profit=0.10, stop_loss=0.05, per_signal_weight=1.0)  # 无 cap，验证权重分配逻辑
CAP_RULES = ExitRules(take_profit=0.10, stop_loss=0.05, per_signal_weight=0.10)


def test_entry_day_no_exit_check():
    """建仓当日不检查退出（即使当日跌破止损线）。"""
    fn = make_decision_fn({}, RULES)
    # T1 买入 @10.0，当日 low 跌破 9.5（-5%），但建仓日不检查
    ctx = _ctx(20240102, {"sh600001": _bar(20240102, "sh600001", 10.0, 10.1, 9.0, 9.2)},
               positions=[_pos("sh600001", 20240102, 10.0)])
    tp = fn(ctx)
    assert tp is not None
    assert tp.hold == frozenset({"sh600001"})
    assert tp.weights == {}


def test_stop_loss_hit_by_low_excludes_position():
    """持仓日 low 跌破止损线 → 从 targets 排除（引擎生成卖出）。"""
    fn = make_decision_fn({}, RULES)
    # T2（entry=T1）：low 9.4 < stop 9.5
    ctx = _ctx(20240103, {"sh600001": _bar(20240103, "sh600001", 9.8, 9.9, 9.4, 9.5)},
               positions=[_pos("sh600001", 20240102, 10.0)])
    tp = fn(ctx)
    assert tp is not None
    assert "sh600001" not in tp.hold
    assert "sh600001" not in tp.weights


def test_take_profit_hit_by_high_excludes_position():
    """持仓日 high 越过止盈线 → 排除（卖出）。"""
    fn = make_decision_fn({}, RULES)
    # high 11.1 > take 11.0
    ctx = _ctx(20240103, {"sh600001": _bar(20240103, "sh600001", 10.5, 11.1, 10.3, 11.0)},
               positions=[_pos("sh600001", 20240102, 10.0)])
    tp = fn(ctx)
    assert "sh600001" not in tp.hold


def test_stop_loss_priority_over_take_profit():
    """同日开盘同时越过止损与止盈（荒谬跳空）：止损优先，仍卖出。"""
    fn = make_decision_fn({}, RULES)
    # open 8.0 <= stop 9.5（同时 high 12 >= take 11）
    ctx = _ctx(20240103, {"sh600001": _bar(20240103, "sh600001", 8.0, 12.0, 7.9, 9.0)},
               positions=[_pos("sh600001", 20240102, 10.0)])
    tp = fn(ctx)
    assert "sh600001" not in tp.hold


def test_gap_open_below_stop_excludes_position():
    """开盘跳空越过止损线 → 卖出（对齐旧口径跳空处理意图）。"""
    fn = make_decision_fn({}, RULES)
    # open 8.0 <= stop 9.5，low 不低于 open
    ctx = _ctx(20240103, {"sh600001": _bar(20240103, "sh600001", 8.0, 8.5, 7.8, 8.2)},
               positions=[_pos("sh600001", 20240102, 10.0)])
    tp = fn(ctx)
    assert "sh600001" not in tp.hold


def test_untriggered_position_held():
    """未触发退出 → hold 保持，不产生权重与订单。"""
    fn = make_decision_fn({}, RULES)
    ctx = _ctx(20240103, {"sh600001": _bar(20240103, "sh600001", 10.0, 10.3, 9.7, 10.1)},
               positions=[_pos("sh600001", 20240102, 10.0)])
    tp = fn(ctx)
    assert tp.hold == frozenset({"sh600001"})
    assert tp.weights == {}


def test_missing_bar_keeps_position():
    """当日无行情（停牌）→ 保持持有。"""
    fn = make_decision_fn({}, RULES)
    ctx = _ctx(20240103, {}, positions=[_pos("sh600001", 20240102, 10.0)])
    tp = fn(ctx)
    assert tp.hold == frozenset({"sh600001"})


def test_new_signal_equal_split_free_weight():
    """无持仓 + 2 个新信号 → 等分全部空闲权重。"""
    signals = {20240101: [("sh600001", "sig-a"), ("sz000002", "sig-b")]}
    fn = make_decision_fn(signals, RULES)
    ctx = _ctx(20240101, {}, positions=())
    tp = fn(ctx)
    assert {k: float(v) for k, v in tp.weights.items()} == {"sh600001": pytest.approx(0.5), "sz000002": pytest.approx(0.5)}
    assert tp.signal_ids == {"sh600001": "sig-a", "sz000002": "sig-b"}
    assert tp.hold == frozenset()


def test_per_signal_weight_cap():
    """单信号权重受 per_signal_weight 上限约束（仓位预算）。"""
    signals = {20240101: [("sh600001", "sig-a"), ("sz000002", "sig-b")]}
    fn = make_decision_fn(signals, CAP_RULES)
    tp = fn(_ctx(20240101, {}, positions=()))
    assert {k: float(v) for k, v in tp.weights.items()} == {"sh600001": pytest.approx(0.10), "sz000002": pytest.approx(0.10)}


def test_new_signal_weight_accounts_for_held_value():
    """有持仓（hold）+ 1 个新信号 → 新信号权重 = 空闲资金比例。"""
    signals = {20240103: [("sz000002", "sig-b")]}
    fn = make_decision_fn(signals, RULES)
    # 持仓市值 40 万 / 总资产 100 万 → free 0.6
    ctx = _ctx(20240103, {"sh600001": _bar(20240103, "sh600001", 10.0, 10.3, 9.7, 10.0)},
               positions=[_pos("sh600001", 20240102, 10.0, shares=40_000)],
               total=1_000_000.0)
    tp = fn(ctx)
    assert tp.hold == frozenset({"sh600001"})
    assert {k: float(v) for k, v in tp.weights.items()} == {"sz000002": pytest.approx(0.6)}


def test_duplicate_signal_while_holding_not_added():
    """持仓期间同标的重复信号不加仓（对齐旧语义）。"""
    signals = {20240103: [("sh600001", "sig-dup")]}
    fn = make_decision_fn(signals, RULES)
    ctx = _ctx(20240103, {"sh600001": _bar(20240103, "sh600001", 10.0, 10.3, 9.7, 10.1)},
               positions=[_pos("sh600001", 20240102, 10.0)])
    tp = fn(ctx)
    # 信号被过滤（持仓中）→ 无新权重，纯 hold
    assert tp.weights == {}
    assert tp.hold == frozenset({"sh600001"})


def test_exit_day_new_signal_allows_reentry():
    """触发退出的持仓同日出现新信号：卖出旧仓、建立新仓。"""
    signals = {20240103: [("sh600001", "sig-re")]}
    fn = make_decision_fn(signals, RULES)
    # 持仓触发止损（low 9.4 < 9.5）
    ctx = _ctx(20240103, {"sh600001": _bar(20240103, "sh600001", 9.8, 9.9, 9.4, 9.5)},
               positions=[_pos("sh600001", 20240102, 10.0)])
    tp = fn(ctx)
    # 旧仓被排除（不在 hold），同日新信号建仓（symbol 不在 keep → 允许）
    assert "sh600001" not in tp.hold
    assert {k: float(v) for k, v in tp.weights.items()} == {"sh600001": pytest.approx(1.0 - 0.0)}


def test_no_positions_no_signal_returns_none():
    """空仓且无信号 → None（无决策）。"""
    fn = make_decision_fn({}, RULES)
    assert fn(_ctx(20240101, {})) is None
