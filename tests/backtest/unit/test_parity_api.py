"""新旧 API 结果一致性（parity）测试 —— 本轮改造的验收核心。

## 这项测试要证明什么

新接口（``BacktestRequest`` + ``MarketDataSource`` + ``DecisionSource``）不是
另起一套引擎。它必须与旧接口 ``engine.run(bars, targets)`` 产出**逐字段相同**
的结果。

如果这条测试失败，说明契约层引入了语义漂移——而语义漂移是最难发现的缺陷：
回测仍会跑完、指标仍会给出数字，只是数字变了，且没人知道为什么变。

## 比较粒度

不只比较最终指标，而是比较每一个可观测的输出：
订单（含 ID、状态、成交数、原因）、成交（含 ID、价格、各项费用）、
账本（顺序与内容）、权益曲线、持仓快照、目标偏差、成本汇总。
"""
from __future__ import annotations

import pytest

from nooshare_core.backtest.market_data.clock import shanghai_dt
from nooshare_core.backtest.market_data.decision import StaticDecisionSource, daily_decision_events
from nooshare_core.backtest.execution.engine import EngineConfig, run
from nooshare_core.backtest.domain.models import Bar, TargetPortfolio
from nooshare_core.backtest.api.request import BacktestRequest, run_from_sources, run_from_targets
from nooshare_core.backtest.domain.capability import RunMode
from nooshare_core.backtest.market_data.sources import DailyBarSourceAdapter


def _bar(date: int, symbol: str, o: float, h: float, l: float, c: float,
         volume: float = 10000, exchange: str = "sh", **kw) -> Bar:
    """构造一个带完整执行侧字段的日线 Bar。

    mark_price 显式传 Raw close（V0.7 口径）；pre_close 供涨跌停判定。
    """
    return Bar(
        date=date, symbol=symbol, open=o, high=h, low=l, close=c,
        volume=volume, mark_price=c, pre_close=kw.pop("pre_close", None),
        exchange=exchange, **kw,
    )


def _fixture() -> tuple[dict, dict]:
    """三只股票、四个交易日的可手算场景。

    600519 稳步上涨（买入后持有）
    000001 先跌后涨（触发止损再观察）
    300750 空仓（目标权重 0，验证不产生订单）
    """
    bars = {
        20240102: {
            "600519": _bar(20240102, "600519", 10.00, 10.20, 9.90, 10.10, pre_close=10.00),
            "000001": _bar(20240102, "000001", 8.00, 8.10, 7.80, 7.90, pre_close=8.00),
            "300750": _bar(20240102, "300750", 20.00, 20.30, 19.80, 20.10, pre_close=20.00),
        },
        20240103: {
            "600519": _bar(20240103, "600519", 10.10, 10.50, 10.05, 10.40, pre_close=10.10),
            "000001": _bar(20240103, "000001", 7.90, 7.95, 7.60, 7.65, pre_close=7.90),
            "300750": _bar(20240103, "300750", 20.10, 20.60, 20.00, 20.50, pre_close=20.10),
        },
        20240104: {
            "600519": _bar(20240104, "600519", 10.40, 10.80, 10.35, 10.70, pre_close=10.40),
            "000001": _bar(20240104, "000001", 7.65, 7.80, 7.50, 7.55, pre_close=7.65),
            "300750": _bar(20240104, "300750", 20.50, 21.00, 20.40, 20.90, pre_close=20.50),
        },
        20240105: {
            "600519": _bar(20240105, "600519", 10.70, 11.00, 10.60, 10.90, pre_close=10.70),
            "000001": _bar(20240105, "000001", 7.55, 7.70, 7.40, 7.60, pre_close=7.55),
            "300750": _bar(20240105, "300750", 20.90, 21.20, 20.80, 21.10, pre_close=20.90),
        },
    }
    targets = {
        20240102: TargetPortfolio(
            decision_date=20240102,
            weights={"600519": 0.5, "000001": 0.3},
            version="v-parity",
            signal_ids={"600519": "sig-a", "000001": "sig-b"},
        ),
        20240103: TargetPortfolio(
            decision_date=20240103,
            weights={"600519": 0.6},
            version="v-parity",
            signal_ids={"600519": "sig-c"},
        ),
        20240104: TargetPortfolio(
            decision_date=20240104,
            weights={},
            version="v-parity",
        ),
    }
    return bars, targets


def _cfg() -> EngineConfig:
    return EngineConfig(initial_cash=1_000_000.0, run_id="parity-run",
                        strategy_version="v-parity", data_version="dv-1")


def _order_sig(o):
    return (o.date, o.symbol, o.side, o.requested_shares, o.status, o.reason,
            o.filled_shares, o.order_id, o.signal_id, o.decision_date,
            o.canonical_id, o.exchange, o.exit_event_id, o.trade_id,
            o.decision_reason, o.trigger_type, o.trigger_price)


def _fill_sig(f):
    return (f.date, f.symbol, f.side, f.shares, f.price, f.commission,
            f.stamp_duty, f.transfer_fee, f.slippage, f.fill_id, f.order_id,
            f.trade_id, f.exit_event_id, f.canonical_id, f.exchange)


def _ledger_sig(e):
    return (e.date, e.kind, e.symbol, e.shares, e.cash_delta, e.note)


def _equity_sig(p):
    return (p.date, p.cash, p.market_value, p.total_asset, p.nav, p.cumulative_return)


def _pos_sig(p):
    return (p.date, p.symbol, p.shares, p.avg_cost, p.last_price,
            p.market_value, p.price_stale)


def _dev_sig(d):
    return (d.date, d.symbol, d.target_weight, d.target_shares,
            d.filled_shares, d.reason)


def _assert_identical(old, new, label: str):
    """逐类比较两套结果。任何差异都打印首个不一致项以便定位。"""
    assert len(old.orders) == len(new.orders), f"{label}: 订单数不同"
    for i, (a, b) in enumerate(zip(old.orders, new.orders)):
        assert _order_sig(a) == _order_sig(b), f"{label}: 第 {i} 笔订单不同\n{a}\n{b}"

    assert len(old.fills) == len(new.fills), f"{label}: 成交数不同"
    for i, (a, b) in enumerate(zip(old.fills, new.fills)):
        assert _fill_sig(a) == _fill_sig(b), f"{label}: 第 {i} 笔成交不同\n{a}\n{b}"

    assert [_ledger_sig(e) for e in old.ledger] == [_ledger_sig(e) for e in new.ledger], \
        f"{label}: 账本不一致"

    assert [_equity_sig(p) for p in old.equity_curve] == \
        [_equity_sig(p) for p in new.equity_curve], f"{label}: 权益曲线不一致"

    assert [_pos_sig(p) for p in old.positions] == [_pos_sig(p) for p in new.positions], \
        f"{label}: 持仓快照不一致"

    assert [_dev_sig(d) for d in old.deviations] == [_dev_sig(d) for d in new.deviations], \
        f"{label}: 目标偏差不一致"

    assert old.costs.total == new.costs.total, f"{label}: 成本汇总不一致"
    assert old.metrics == new.metrics, f"{label}: 绩效指标不一致"

    assert len(old.trades) == len(new.trades), f"{label}: 交易生命周期数不同"
    for a, b in zip(old.trades, new.trades):
        assert a == b, f"{label}: Trade 不一致\n{a}\n{b}"

    assert old.trade_fill_allocations == new.trade_fill_allocations, \
        f"{label}: Trade-Fill 分配不一致"


class TestParity:
    def test_new_api_matches_legacy_run(self):
        """核心验收：新接口与 engine.run 逐字段一致。"""
        bars, targets = _fixture()
        cfg = _cfg()

        legacy = run(bars, targets, cfg)

        request = BacktestRequest(
            run_id=cfg.run_id,
            start_timestamp=shanghai_dt(20240102, 0, 0),
            end_timestamp=shanghai_dt(20240106, 0, 0),
            initial_capital=cfg.initial_cash,
            strategy_version=cfg.strategy_version,
            data_version=cfg.data_version,
            run_mode=RunMode.CONSERVATIVE,
        )
        market = DailyBarSourceAdapter(bars_by_date=bars)
        decisions = StaticDecisionSource(events=tuple(daily_decision_events(targets)))
        outcome = run_from_sources(request, market, decisions, config=cfg)

        _assert_identical(legacy, outcome.result, "legacy vs run_from_sources")

    def test_convenience_wrapper_matches_legacy(self):
        """便捷封装（run_from_targets）也必须与旧路径一致。"""
        bars, targets = _fixture()
        cfg = _cfg()
        legacy = run(bars, targets, cfg)
        request = BacktestRequest(
            run_id=cfg.run_id,
            start_timestamp=shanghai_dt(20240102, 0, 0),
            end_timestamp=shanghai_dt(20240106, 0, 0),
            initial_capital=cfg.initial_cash,
            strategy_version=cfg.strategy_version,
            data_version=cfg.data_version,
        )
        outcome = run_from_targets(request, bars, targets)
        _assert_identical(legacy, outcome.result, "legacy vs run_from_targets")

    def test_parity_on_empty_result(self):
        """无订单场景也必须一致（不是只有"有交易"时才对齐）。"""
        bars = {
            20240102: {"600519": _bar(20240102, "600519", 10, 10, 10, 10, pre_close=10)},
            20240103: {"600519": _bar(20240103, "600519", 10, 10, 10, 10, pre_close=10)},
        }
        targets = {20240102: TargetPortfolio(decision_date=20240102, weights={})}
        cfg = _cfg()
        legacy = run(bars, targets, cfg)
        request = BacktestRequest(
            run_id=cfg.run_id,
            start_timestamp=shanghai_dt(20240102, 0, 0),
            end_timestamp=shanghai_dt(20240104, 0, 0),
            initial_capital=cfg.initial_cash,
        )
        outcome = run_from_targets(request, bars, targets)
        _assert_identical(legacy, outcome.result, "empty")

    def test_parity_preserves_determinism_across_repeats(self):
        """同一输入连跑两次，新接口自身也必须确定。"""
        bars, targets = _fixture()
        request = BacktestRequest(
            run_id="det-run",
            start_timestamp=shanghai_dt(20240102, 0, 0),
            end_timestamp=shanghai_dt(20240106, 0, 0),
        )
        a = run_from_targets(request, bars, targets).result.to_dict()
        b = run_from_targets(request, bars, targets).result.to_dict()
        assert a == b

    def test_parity_survives_dict_ordering(self):
        """输入字典顺序不同、内容相同时结果必须一致（规范排序）。"""
        bars, targets = _fixture()
        reordered = {
            d: dict(reversed(list(day.items()))) for d, day in reversed(list(bars.items()))
        }
        legacy_a = run(bars, targets, _cfg())
        legacy_b = run(reordered, targets, _cfg())
        assert legacy_a.to_dict() == legacy_b.to_dict()


class TestCapabilityGate:
    """能力门禁测试。

    注意：不能用「close=0」制造无效 Bar —— 那会让持仓无法盯市，引擎会
    在账务层正确抛错，测不到门禁本身。改用 high<low 这种价格结构矛盾：
    它使 Bar 不可信，但 close 仍可盯市。
    """

    def _broken_bars(self):
        bars, targets = _fixture()
        bars[20240103]["600519"] = _bar(
            20240103, "600519", 10.40, 9.00, 10.35, 10.40, pre_close=10.10
        )
        return bars, targets

    def test_strict_mode_rejects_invalid_bar(self):
        bars, targets = self._broken_bars()
        request = BacktestRequest(
            run_id="strict",
            start_timestamp=shanghai_dt(20240102, 0, 0),
            end_timestamp=shanghai_dt(20240106, 0, 0),
            run_mode=RunMode.STRICT,
        )
        market = DailyBarSourceAdapter(bars_by_date=bars)
        decisions = StaticDecisionSource(events=tuple(daily_decision_events(targets)))
        from nooshare_core.backtest.api.request import RequestError
        with pytest.raises(RequestError, match="能力评估拒绝执行"):
            run_from_sources(request, market, decisions, config=_cfg())

    def test_conservative_mode_runs_and_discloses(self):
        bars, targets = self._broken_bars()
        request = BacktestRequest(
            run_id="cons",
            start_timestamp=shanghai_dt(20240102, 0, 0),
            end_timestamp=shanghai_dt(20240106, 0, 0),
            run_mode=RunMode.CONSERVATIVE,
        )
        market = DailyBarSourceAdapter(bars_by_date=bars)
        decisions = StaticDecisionSource(events=tuple(daily_decision_events(targets)))
        outcome = run_from_sources(request, market, decisions, config=_cfg())
        codes = {i.code for i in outcome.capability.issues}
        assert "INVALID_BAR" in codes
        assert outcome.capability.execution_allowed
        # 披露里必须带能力报告
        assert outcome.disclosure["capability"]["run_mode"] == "conservative"

    def test_strict_mode_allows_clean_data(self):
        """STRICT 在数据干净时必须放行——否则门禁等于永久拒绝。"""
        bars, targets = _fixture()
        request = BacktestRequest(
            run_id="strict-ok",
            start_timestamp=shanghai_dt(20240102, 0, 0),
            end_timestamp=shanghai_dt(20240106, 0, 0),
            run_mode=RunMode.STRICT,
        )
        market = DailyBarSourceAdapter(bars_by_date=bars)
        decisions = StaticDecisionSource(events=tuple(daily_decision_events(targets)))
        outcome = run_from_sources(request, market, decisions, config=_cfg())
        assert outcome.capability.execution_allowed
        assert outcome.capability.blocking_issues == ()


class TestRequestValidation:
    def test_inverted_range_rejected(self):
        from nooshare_core.backtest.api.request import RequestError
        with pytest.raises(RequestError, match="必须晚于"):
            BacktestRequest(
                run_id="r",
                start_timestamp=shanghai_dt(20240106, 0, 0),
                end_timestamp=shanghai_dt(20240102, 0, 0),
            )

    def test_empty_run_id_rejected(self):
        from nooshare_core.backtest.api.request import RequestError
        with pytest.raises(RequestError, match="run_id 不可为空"):
            BacktestRequest(
                run_id="",
                start_timestamp=shanghai_dt(20240102, 0, 0),
                end_timestamp=shanghai_dt(20240106, 0, 0),
            )

    def test_naive_timestamp_rejected(self):
        from datetime import datetime
        from nooshare_core.backtest.api.request import RequestError
        with pytest.raises(Exception):
            BacktestRequest(
                run_id="r",
                start_timestamp=datetime(2024, 1, 2),
                end_timestamp=shanghai_dt(20240106, 0, 0),
            )


class TestRunOutcomeDisclosure:
    def test_disclosure_contains_manifests(self):
        bars, targets = _fixture()
        request = BacktestRequest(
            run_id="disc",
            start_timestamp=shanghai_dt(20240102, 0, 0),
            end_timestamp=shanghai_dt(20240106, 0, 0),
        )
        outcome = run_from_targets(request, bars, targets)
        d = outcome.disclosure
        assert d["request"]["run_id"] == "disc"
        assert d["market"]["source_id"] == "daily-bars"
        assert d["decisions"]["source_id"] == "static-decisions"
        assert "note" in d and "模拟" in d["note"]

    def test_disclosure_states_execution_model(self):
        bars, targets = _fixture()
        request = BacktestRequest(
            run_id="em",
            start_timestamp=shanghai_dt(20240102, 0, 0),
            end_timestamp=shanghai_dt(20240106, 0, 0),
            execution_model_id="daily-bar",
            execution_model_version="1",
        )
        outcome = run_from_targets(request, bars, targets)
        assert outcome.disclosure["request"]["execution_model_id"] == "daily-bar"