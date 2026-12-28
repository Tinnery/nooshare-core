"""G2 Phase 4 — Minute Bar 适配器过滤规则单测（全 fixture，可手算）。

覆盖：
- stock 尾桶 COMPLETE 豁免（含 14:58/14:59 的上卷桶不得 PARTIAL）
- 竞价桶升格 [15:00,15:01) / [09:25,09:26) / [11:30,11:31) + metadata 标 auction
- PARTIAL 不生成 / 输出恒 COMPLETE / UNKNOWN 不出现（内核不拦 UNKNOWN 的蒙混通道封死）
- 盘后 >15:00、午休、pre-09:25、09:26..09:29 排除
- available_at == interval_end（A-3 冻结，无 lag）
- raw4 校验、OHLC 非法 fail-closed、bj 前缀拒绝
"""
from __future__ import annotations

import csv
import os
import tempfile
from datetime import timedelta

import pytest

from nooshare_core.backtest.execution.intraday import TimeBarExecutionError, slices_from_events
from nooshare_core.backtest.market_data.marketdata import Completeness

from nooshare_core.strategy.g2_minute import minute_adapter as ma
from nooshare_core.strategy.g2_minute.params import (
    AdapterError,
    EXPECTED_STOCK_MINUTES,
    EXPECTED_STOCK_MINUTES_TASK,
    classify_label,
)

COLS = [
    "symbol", "date", "time",
    "open_raw4", "high_raw4", "low_raw4", "close_raw4",
    "open", "high", "low", "close",
    "volume", "amount", "source_tick_count", "trade_count",
]


def make_csv(rows: list[dict], path: str) -> str:
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLS)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return path


def bar_row(symbol="sz000001", date=20240102, time="09:30:00",
            o=10.0, h=10.5, l=9.5, c=10.2, vol=1000.0):
    return {
        "symbol": symbol, "date": date, "time": time,
        "open_raw4": int(round(o * 10000)), "high_raw4": int(round(h * 10000)),
        "low_raw4": int(round(l * 10000)), "close_raw4": int(round(c * 10000)),
        "open": f"{o:.4f}", "high": f"{h:.4f}", "low": f"{l:.4f}", "close": f"{c:.4f}",
        "volume": vol, "amount": vol * c, "source_tick_count": 10, "trade_count": 50,
    }


@pytest.fixture()
def tmp_csv(tmp_path):
    return str(tmp_path / "minute.csv")


class TestLabelClassification:
    def test_regular_ranges(self):
        assert classify_label(570) == "regular"        # 09:30
        assert classify_label(689) == "regular"        # 11:29
        assert classify_label(780) == "regular"        # 13:00
        assert classify_label(897) == "regular"        # 14:57（实测 CSV 存在，保留）

    def test_auction_labels(self):
        assert classify_label(565) == "auction"        # 09:25
        assert classify_label(690) == "auction"        # 11:30
        assert classify_label(900) == "auction"        # 15:00

    def test_drop_labels(self):
        assert classify_label(560) == "drop_pre"       # 09:20
        assert classify_label(566) == "drop_pre"       # 09:26
        assert classify_label(569) == "drop_pre"       # 09:29
        assert classify_label(691) == "drop_lunch"     # 11:31
        assert classify_label(779) == "drop_lunch"     # 12:59
        assert classify_label(901) == "drop_after"     # 15:01
        assert classify_label(930) == "drop_after"     # 15:30

    def test_tail_exempt_labels(self):
        # 14:58/14:59：stock 恒无数据（收盘集合竞价），出现即期望集外 → 不生成
        assert classify_label(898) == "tail_exempt"
        assert classify_label(899) == "tail_exempt"

    def test_expected_set_task_vs_impl(self):
        # 任务书逐字 E_task 与实现 E_impl 只差 11:30（真实数据，遗漏非排除）
        assert EXPECTED_STOCK_MINUTES_TASK.isdisjoint({898, 899, 901})
        assert EXPECTED_STOCK_MINUTES == EXPECTED_STOCK_MINUTES_TASK | {690}
        assert len(EXPECTED_STOCK_MINUTES_TASK) == 239  # 09:25+120+117+15:00? 手算：1+120+117+1=239


class TestFilterRules:
    def test_out_of_session_rows_excluded(self, tmp_csv):
        rows = [
            bar_row(time="09:20:00"),   # pre
            bar_row(time="09:26:00"),   # pre
            bar_row(time="11:31:00"),   # lunch
            bar_row(time="12:00:00"),   # lunch
            bar_row(time="15:05:00"),   # after（盘后固价段 FILTERED_LEGAL_OUT_OF_SCOPE）
            bar_row(time="09:30:00"),   # keep
        ]
        make_csv(rows, tmp_csv)
        loaded = ma.load_minute_rows(tmp_csv)
        st = ma.AdapterStats()
        envs = ma.build_envelopes(loaded, stats=st)
        assert len(envs) == 1
        assert st.dropped_pre == 2 and st.dropped_lunch == 2 and st.dropped_after == 1

    def test_auction_bucket_upgraded(self, tmp_csv):
        rows = [
            bar_row(time="09:25:00"),
            bar_row(time="11:30:00"),
            bar_row(time="15:00:00"),
        ]
        make_csv(rows, tmp_csv)
        loaded = ma.load_minute_rows(tmp_csv)
        st = ma.AdapterStats()
        envs = ma.build_envelopes(loaded, stats=st)
        assert len(envs) == 3 and st.emitted_auction == 3
        by_kind = {e.metadata["auction"]: e for e in envs}
        assert set(by_kind) == {"open", "am_close", "close"}
        close_ev = by_kind["close"]
        # [15:00, 15:01)：任务书冻结构造（零长被契约拒绝，marketdata.py:185-189）
        assert close_ev.payload.interval_start.hour == 15
        assert close_ev.payload.interval_start.minute == 0
        assert close_ev.payload.interval_end == close_ev.payload.interval_start + timedelta(minutes=1)
        assert close_ev.available_at == close_ev.payload.interval_end
        for e in envs:
            assert e.payload.completeness is Completeness.COMPLETE
            assert e.metadata is not None and "auction" in e.metadata

    def test_no_partial_no_unknown_in_output(self, tmp_csv):
        rows = [bar_row(time=f"09:{m:02d}:00") for m in range(30, 40)]
        make_csv(rows, tmp_csv)
        envs = ma.build_envelopes(ma.load_minute_rows(tmp_csv))
        assert all(e.payload.completeness is Completeness.COMPLETE for e in envs)
        # 喂内核 slices：无 raise（PARTIAL 源头不生成的可执行证明）
        slices = slices_from_events(envs)
        assert len(slices) == 10

    def test_zero_volume_not_emitted(self, tmp_csv):
        rows = [bar_row(time="09:30:00", vol=0.0), bar_row(time="09:31:00", vol=100)]
        make_csv(rows, tmp_csv)
        st = ma.AdapterStats()
        envs = ma.build_envelopes(ma.load_minute_rows(tmp_csv), stats=st)
        assert len(envs) == 1 and st.dropped_zero_volume == 1

    def test_available_at_equals_interval_end(self, tmp_csv):
        rows = [bar_row(time="13:00:00"), bar_row(time="14:55:00")]
        make_csv(rows, tmp_csv)
        for e in ma.build_envelopes(ma.load_minute_rows(tmp_csv)):
            assert e.available_at == e.payload.interval_end  # 冻结假设，无 lag

    def test_tail_rows_not_emitted_but_counted(self, tmp_csv):
        # 扩样兜底：若某股票真有 14:58 数据 → 期望集外不生成，计数留痕
        rows = [bar_row(time="14:58:00"), bar_row(time="14:57:00")]
        make_csv(rows, tmp_csv)
        st = ma.AdapterStats()
        envs = ma.build_envelopes(ma.load_minute_rows(tmp_csv), stats=st)
        assert len(envs) == 1 and st.dropped_tail == 1

    def test_bj_symbol_rejected(self, tmp_csv):
        rows = [bar_row(symbol="bj830799", time="09:30:00")]
        make_csv(rows, tmp_csv)
        with pytest.raises(AdapterError):
            ma.build_envelopes(ma.load_minute_rows(tmp_csv))

    def test_raw4_mismatch_fail_closed(self, tmp_csv):
        r = bar_row()
        r["high_raw4"] = int(round(10.5 * 10000)) + 100  # 差 0.01 元 = 100 raw4
        make_csv([r], tmp_csv)
        with pytest.raises(AdapterError, match="raw4"):
            ma.load_minute_rows(tmp_csv)

    def test_illegal_ohlc_fail_closed(self, tmp_csv):
        r = bar_row(o=11.0, h=10.5)  # open > high
        make_csv([r], tmp_csv)
        with pytest.raises(AdapterError, match="非法 OHLC"):
            ma.load_minute_rows(tmp_csv)


class TestRollupTailExemption:
    """尾桶豁免的机械化断言（任务书硬约束）。"""

    def test_5m_tail_bucket_complete_without_1458_59(self):
        present = [895, 896, 897]  # 14:55..14:57（E∩桶区间={14:55,14:56}，14:57 为 extra）
        assert ma.rollup_is_complete(present, 895, 900) is True

    def test_15m_tail_bucket_complete(self):
        present = [885 + i for i in range(12)]  # 14:45..14:56 + 14:57
        present.append(897)
        assert ma.rollup_is_complete(present, 885, 900) is True

    def test_30m_tail_bucket_complete(self):
        present = list(range(870, 898))  # 14:30..14:57
        assert ma.rollup_is_complete(present, 870, 900) is True

    def test_missing_regular_minute_is_partial(self):
        present = [600, 601, 603, 604]  # 10:00,10:01,10:03,10:04 缺 10:02
        assert ma.rollup_is_complete(present, 600, 605) is False

    def test_mechanical_240_check_would_wrongly_fail(self):
        # 对照组：机械「240 连续桶」口径下 stock 尾段必然缺 14:58/14:59；
        # 豁免口径判 COMPLETE——这正是任务书要求采纳豁免的原因
        full_stock_day = set(EXPECTED_STOCK_MINUTES) | {897}
        assert 898 not in full_stock_day and 899 not in full_stock_day
        assert ma.rollup_is_complete(full_stock_day, 895, 900) is True

    def test_real_data_smoke(self):
        # 真实 minute_5d.csv（只读复用）：期望集内每 stock-day 桶数 = 240
        # （E_impl=240 标签；实测 239 常规 + 竞价 09:25/11:30/15:00 −
        #  14:57 属 regular：E 不含 14:57？——14:57 在 [13:00,14:57) 之外！）
        # 精确核对：present ⊇ E_impl 且 14:57 在数据中（extra 允许）
        path = os.environ.get("G2_MINUTE_CSV")
        if not path or not os.path.exists(path):
            pytest.skip("minute_5d.csv 不可用（仅 pro）")
        rows = ma.load_minute_rows(path)
        by_sd: dict[tuple[str, int], set[int]] = {}
        for r in rows:
            by_sd.setdefault((r.symbol, r.date), set()).add(r.minute_of_day)
        assert len(by_sd) == 180  # 36 × 5（universe 收敛后不变）
        missing = {k: sorted(EXPECTED_STOCK_MINUTES - v) for k, v in by_sd.items()
                   if not EXPECTED_STOCK_MINUTES.issubset(v)}
        assert missing == {}
