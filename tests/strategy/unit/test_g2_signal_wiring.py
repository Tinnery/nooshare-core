"""G2 Phase 4 — Signal→DecisionEvent 接线 + X5-E pre_closes + universe 收敛单测。

覆盖任务书要求：
- available_at = 真实决策时刻 D（分钟粒度，非日期/Bar ID 替代）
- 空目标 / 缺失 Decision / 零权重 三态语义区分
- 无新信号的标的不得重复执行旧目标（缺失 ≠ 空目标 ≠ 零权重）
- signal_id 确定性可回溯
- pre_closes：正常日 ratio=1；除权日（10 送 10）参考价减半；NaN 保守语义
- universe：36 全 stock、bj 剔除规则、ST 历史段 fixture 剔除（窗口 0 命中）
"""
from __future__ import annotations

import csv
import os
from datetime import datetime, timedelta, timezone

import pytest

from nooshare_core.backtest.domain.models import TargetPortfolio

from nooshare_core.strategy.g2_minute import signals as sg, universe as uv
from nooshare_core.strategy.g2_minute.params import signal_id

TZ = timezone(timedelta(hours=8))


def sig(symbol="sz000001", ts="2024-01-02 13:05:00", rule="MTF-PV-2/4",
        votes=2, eff=3):
    dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
    d = dt.year * 10000 + dt.month * 100 + dt.day
    return sg.PvSignal(symbol=symbol, date=d, decision_at=dt, rule=rule,
                       n_volume_votes=votes, n_effective_tf=eff,
                       id=signal_id(rule, symbol, dt))


class TestSignalIdentity:
    def test_deterministic_id(self):
        ts = datetime(2024, 1, 2, 13, 5, tzinfo=TZ)
        a = signal_id("MTF-PV-2/4", "sz000001", ts)
        b = signal_id("MTF-PV-2/4", "sz000001", ts)
        assert a == b == "g2:MTF-PV-2/4:sz000001:20240102T1305"
        assert signal_id("MTF-PV-2/4", "sz000002", ts) != a

    def test_same_symbol_two_times_distinct(self):
        t1 = datetime(2024, 1, 2, 13, 5, tzinfo=TZ)
        t2 = datetime(2024, 1, 2, 13, 10, tzinfo=TZ)
        assert signal_id("MTF-PV-2/4", "sz000001", t1) != \
               signal_id("MTF-PV-2/4", "sz000001", t2)


class TestDecisionWiring:
    def test_available_at_is_real_minute(self):
        s = sig(ts="2024-01-02 13:05:00")
        (ev,) = sg.decisions_from_triggers([s])
        assert ev.available_at == datetime(2024, 1, 2, 13, 5, tzinfo=TZ)
        assert ev.decision_timestamp == ev.available_at
        # 非日期替代：不是 15:00 / 不是 00:00
        assert (ev.available_at.hour, ev.available_at.minute) == (13, 5)
        assert ev.target_portfolio.decision_date == 20240102

    def test_signal_ids_traceable(self):
        s = sig()
        (ev,) = sg.decisions_from_triggers([s])
        assert ev.source_signal_ids == (s.id,)
        assert ev.target_portfolio.signal_ids[s.symbol] == s.id

    def test_missing_decision_not_generated(self):
        # 缺失 Decision：该时刻无触发 → 事件列表中不存在该时刻（引擎 pending 原样）
        evs = sg.decisions_from_triggers([sig(ts="2024-01-02 13:05:00")])
        times = {e.available_at for e in evs}
        assert datetime(2024, 1, 2, 14, 0, tzinfo=TZ) not in times
        assert len(evs) == 1

    def test_empty_target_is_sell_all_semantics(self):
        # 空目标 = 有效决策对象 + weights 空（TargetPortfolio 契约：
        # None=无新决策；空对象=清仓）。本模块不自动产生空目标——
        # 由调用方显式构造，这里锁定二者可区分性。
        empty = TargetPortfolio(decision_date=20240102, weights={})
        evs = sg.decisions_from_triggers([sig()])
        assert evs[0].target_portfolio.weights != empty.weights
        assert empty.weights == {}

    def test_zero_weight_vs_absent(self):
        # 零权重（显式卖出）由 hold/weights 表达：未被新信号覆盖且不在 hold
        # 的持仓 = 目标权重 0（execution 契约）；hold 的持仓保持。
        s = sig(symbol="sz000001", ts="2024-01-02 13:05:00")
        held = {s.decision_at: frozenset({"sz600000"})}
        (ev,) = sg.decisions_from_triggers([s], held_symbols_at_decision=held)
        tp = ev.target_portfolio
        assert "sz600000" in tp.hold          # 持仓保持（不重复执行旧买入目标）
        assert tp.weights["sz000001"] == 0.10  # 新触发建仓
        # 未列入且不在 hold 的持仓 = 零权重卖出语义（execution.py:100-111）

    def test_no_replay_of_old_targets(self):
        # 13:05 触发 A；13:10 无新触发 → 13:10 不存在事件（不重复执行 13:05 目标）
        evs = sg.decisions_from_triggers([sig(symbol="sz000001", ts="2024-01-02 13:05:00")])
        assert all(e.available_at != datetime(2024, 1, 2, 13, 10, tzinfo=TZ) for e in evs)

    def test_same_time_multi_symbol_grouped(self):
        a = sig(symbol="sz000001", ts="2024-01-02 13:05:00")
        b = sig(symbol="sz000002", ts="2024-01-02 13:05:00")
        (ev,) = sg.decisions_from_triggers([a, b])
        assert set(ev.target_portfolio.weights) == {"sz000001", "sz000002"}
        assert len(ev.source_signal_ids) == 2

    def test_budget_truncation_deterministic(self):
        sigs = [sig(symbol=f"sz00000{i}", ts="2024-01-02 13:05:00") for i in range(1, 10)]
        (ev,) = sg.decisions_from_triggers(sigs, weight=0.10)
        assert len(ev.target_portfolio.weights) == 10 or len(ev.target_portfolio.weights) == 9
        # 确定性：重跑一致
        (ev2,) = sg.decisions_from_triggers(list(reversed(sigs)), weight=0.10)
        assert ev2.decision_id == ev.decision_id
        assert set(ev2.target_portfolio.weights) == set(ev.target_portfolio.weights)

    def test_decision_id_stable(self):
        a = [sig()]
        e1 = sg.decisions_from_triggers(a)
        e2 = sg.decisions_from_triggers(a)
        assert e1[0].decision_id == e2[0].decision_id


TRIG_COLS = ["symbol", "trade_date", "decision_at", "rule", "frozen_flag",
             "strategy_flag", "indicator_flag", "agreement",
             "n_volume_votes_frozen", "n_effective_tf_frozen"]


class TestTriggerCsvLoad:
    def test_fixture_rows(self, tmp_path):
        p = str(tmp_path / "trig.csv")
        with open(p, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=TRIG_COLS)
            w.writeheader()
            w.writerow(dict(zip(TRIG_COLS, ["sz000001", "2024-01-02",
                "2024-01-02 13:05:00", "MTF-PV-2/4", "True", "True", "True",
                "ALL", 2, 3])))
            w.writerow(dict(zip(TRIG_COLS, ["sz000002", "2024-01-02",
                "2024-01-02 13:10:00", "MTF-PV-2/4", "False", "True", "True",
                "ALL", 1, 2])))  # 未触发 → 不取
            w.writerow(dict(zip(TRIG_COLS, ["sz000003", "2024-01-02",
                "2024-01-02 13:15:00", "MTF-P-2/4", "True", "True", "True",
                "ALL", 0, 2])))  # 别的 rule → 不取
        ss = sg.load_pv24_triggers(p, dates=[20240102])
        assert len(ss.signals) == 1
        assert ss.dropped_not_frozen == 1
        assert ss.total_rows_of_rule == 2  # MTF-PV-2/4 的行数（不含 MTF-P-2/4）

    def test_real_csv_74_frozen(self):
        path = os.environ.get("G2_TRIGGER_CSV", "")
        if not os.path.exists(path):
            pytest.skip("trigger_comparison.csv 仅 pro 可用")
        ss = sg.load_pv24_triggers(path)
        assert len(ss.signals) == 74  # 本次实测（universe 剔除 0 → 仍 74）
        assert all(s.rule == "MTF-PV-2/4" for s in ss.signals)


class TestPreCloses:
    DAILY_COLS = ["symbol", "date", "open", "high", "low", "close", "volume",
                  "amount", "open_hfq", "high_hfq", "low_hfq", "close_hfq",
                  "factor_cum", "factor_status"]

    def _csv(self, tmp_path, rows):
        p = str(tmp_path / "daily.csv")
        with open(p, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=self.DAILY_COLS)
            w.writeheader()
            w.writerows(rows)
        return p

    def _row(self, symbol, date, close, close_hfq):
        return dict(zip(self.DAILY_COLS, [
            symbol, date, close, close, close, close, 1e6, 1e7,
            close_hfq, close_hfq, close_hfq, close_hfq, close_hfq / close, "valid"]))

    def test_no_exratio_ratio_one(self, tmp_path):
        # F 恒定 → ratio=1 → pre_close = 未调整前收
        p = self._csv(tmp_path, [
            self._row("sz000001", 20231229, 10.0, 20.0),
            self._row("sz000001", 20240102, 10.5, 21.0),
        ])
        rep = __import__("nooshare_core.strategy.g2_minute.pre_closes",
                         fromlist=["build_pre_closes"]).build_pre_closes(
            [20240102], csv_path=p)
        assert rep.values[(20240102, "sz000001")] == 10.0
        assert not rep.nan_keys

    def test_exratio_10_for_10_halves_reference(self, tmp_path):
        # 10 送 10：F 1→2 → ratio=0.5 → Raw 前收 10 → 参考价 5（除权日腰斩）
        p = self._csv(tmp_path, [
            self._row("sz000001", 20231229, 10.0, 10.0),
            self._row("sz000001", 20240102, 5.0, 10.0),   # close_hfq=5*2=10
        ])
        rep = __import__("nooshare_core.strategy.g2_minute.pre_closes",
                         fromlist=["build_pre_closes"]).build_pre_closes(
            [20240102], csv_path=p)
        assert rep.values[(20240102, "sz000001")] == pytest.approx(5.0)

    def test_dividend_ratio_below_one(self, tmp_path):
        # 分红 0.5 元：F 1→? close 10→9.5, hfq 保持连续 10 → F 20/19
        p = self._csv(tmp_path, [
            self._row("sz000001", 20231229, 10.0, 20.0),
            self._row("sz000001", 20240102, 9.5, 20.0),
        ])
        rep = __import__("nooshare_core.strategy.g2_minute.pre_closes",
                         fromlist=["build_pre_closes"]).build_pre_closes(
            [20240102], csv_path=p)
        # F_prev=2, F_now=20/9.5 → ratio=2/(20/9.5)=0.95 → 10*0.95=9.5 ✓
        assert rep.values[(20240102, "sz000001")] == pytest.approx(9.5)

    def test_missing_prev_row_no_injection(self, tmp_path):
        # P6b NaN 语义：日线序列无 D-1 → 不注入（内核 LIMIT_REFERENCE_UNKNOWN 拒）
        p = self._csv(tmp_path, [self._row("sz000001", 20240102, 10.0, 20.0)])
        rep = __import__("nooshare_core.strategy.g2_minute.pre_closes",
                         fromlist=["build_pre_closes"]).build_pre_closes(
            [20240102], csv_path=p)
        assert (20240102, "sz000001") not in rep.values
        assert ("no_prev_row" in str(rep.nan_keys))

    def test_real_daily_window_180_keys(self):
        path = os.environ.get("G2_DAILY_CSV", "")
        if not os.path.exists(path):
            pytest.skip("daily_5d.csv 仅 pro 可用")
        from nooshare_core.strategy.g2_minute.pre_closes import build_pre_closes
        from nooshare_core.strategy.g2_minute.params import DATES
        rep = build_pre_closes(DATES, csv_path=path)
        assert len(rep.values) == 180  # 36 × 5，实测
        assert rep.nan_keys == []
        # 窗口内 0 除权（pricing-split §3c）→ 全 ratio=1 → 等于未调整前收 20231229 close
        d0 = rep.values[(20240102, "sh600256")]
        assert d0 == pytest.approx(7.14)  # 20231229 close 实读值


class TestUniverse:
    def test_bj_dropped(self):
        rep = uv.filter_universe(
            ["sz000001", "bj830799", "sh600000"],
            class_by_symbol={"sz000001": "stock", "bj830799": "stock",
                             "sh600000": "stock"},
        )
        assert rep.kept == ["sz000001", "sh600000"]
        assert rep.dropped_bj == ["bj830799"]

    def test_non_stock_dropped(self):
        rep = uv.filter_universe(["sz159915"], class_by_symbol={"sz159915": "etf"})
        assert rep.kept == [] and rep.dropped_non_stock == ["sz159915"]

    def test_st_window_overlap_dropped(self):
        # 历史段 fixture（st_status_pit 实查）：sz000536 ST 2020-04-29..2021-05-11
        rep = uv.filter_universe(
            ["sz000536"],
            class_by_symbol={"sz000536": "stock"},
            st_segments={"sz000536": [("2020-04-29", "2021-05-11")]},
            window=("2020-06-01", "2020-07-01"),
        )
        assert rep.kept == [] and rep.dropped_st == ["sz000536"]

    def test_st_outside_window_kept(self):
        rep = uv.filter_universe(
            ["sz000536"],
            class_by_symbol={"sz000536": "stock"},
            st_segments={"sz000536": [("2020-04-29", "2021-05-11")]},
            window=("2024-01-02", "2024-01-08"),
        )
        assert rep.kept == ["sz000536"] and rep.dropped_st == []

    def test_real_meta_36_all_stock(self):
        path = os.environ.get("G2_MINUTE_CSV", "")
        if not os.path.exists(path):
            pytest.skip("仅 pro")
        from nooshare_core.strategy.g2_minute import minute_adapter as ma
        syms = uv.symbols_from_csv(path)
        assert len(syms) == 36
        # symbol_meta 实查 36/36 stock（测试环境不连库，注入实测值）
        rep = uv.filter_universe(syms, class_by_symbol={s: "stock" for s in syms})
        assert len(rep.kept) == 36
