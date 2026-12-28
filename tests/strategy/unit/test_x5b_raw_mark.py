"""X5-B 回归测试：mark_price 必须用 Raw close（账户盯市真实价）。

X5-B 实验（V0.7 Phase 3）实证：面板首日 HFQ 归一化在"买入前发生
公司行为"场景下，把 F_entry/F_panel_start 因子差计入持仓估值——
买入日 Raw 10（F=3）买入、收盘 Raw 10，归一化 mark = 15（虚假 50%）。

修复（方案 A）：mark_price = Raw close。
- CA-free 持仓期：Raw 连续，盯市完全正确；
- 持仓期含 CA：超出 MVP 验收区间（CA-free scope），由 RunPackage
  corporate_action_support=BLOCKED 披露。
"""
import pandas as pd
import pytest

from nooshare_core.strategy.tasks.run_backtest_v2 import build_bars_by_date


def make_panel(prices, hfq, dates, symbol="sh600000"):
    n = len(dates)
    return pd.DataFrame({
        "symbol": [symbol] * n,
        "code": [symbol[2:]] * n,
        "date": dates,
        "open": prices,
        "high": prices,
        "low": prices,
        "close": prices,
        "close_hfq": hfq,
        "pre_close": [None] + prices[:-1],
        "volume": [1_000_000.0] * n,
        "hfq_return": [0.0] * n,
        "is_st": [False] * n,
        "is_limit_up": [False] * n,
        "is_limit_down": [False] * n,
    })


class TestX5BRawMark:
    def test_mark_equals_raw_when_ca_before_entry(self):
        """X5-B 核心场景：买入前 F 2->3，买入日 mark 必须等于 Raw，不得虚假 50%"""
        dates = [20250102, 20250103, 20250106, 20250107]
        raw = [10.0, 10.0, 10.0, 10.0]
        hfq = [20.0, 30.0, 30.0, 30.0]  # F: 2 -> 3 (D2 除权) -> 3 -> 3
        bars = build_bars_by_date(make_panel(raw, hfq, dates))

        buy_day = bars[20250107]["sh600000"]
        assert float(buy_day.mark_price) == pytest.approx(10.0), (
            f"买入日 mark_price 必须等于 Raw close 10.0，"
            f"got {buy_day.mark_price}（面板首日归一化会给出 15.0 = 虚假 50%）"
        )

    def test_mark_equals_raw_all_days_ca_free(self):
        """CA-free 窗口：所有日期 mark = Raw（与旧归一化结果一致但机制不同）"""
        dates = [20250102, 20250103, 20250106]
        raw = [10.0, 10.2, 10.1]
        hfq = [76.9, 78.438, 77.669]  # F 恒定 7.69
        bars = build_bars_by_date(make_panel(raw, hfq, dates))

        for d, raw_px in zip(dates, raw):
            assert float(bars[d]["sh600000"].mark_price) == pytest.approx(raw_px)

    def test_absolute_hfq_never_enters_mark(self):
        """绝对 HFQ（7.69x）绝不进入账户估值——无论窗口内是否有 CA"""
        dates = [20250102, 20250103]
        raw = [10.0, 10.0]
        hfq = [76.9, 115.35]  # D2 除权 F: 7.69 -> 11.535
        bars = build_bars_by_date(make_panel(raw, hfq, dates))

        for d in dates:
            assert float(bars[d]["sh600000"].mark_price) == pytest.approx(10.0), (
                "mark_price 是账户估值价，必须始终等于 Raw，绝不携带 HFQ 因子"
            )

    def test_intraday_gain_visibility(self):
        """Raw 上涨时 mark 跟随真实涨幅：10 -> 11 涨幅 10% 不得放大"""
        dates = [20250102, 20250103]
        raw = [10.0, 11.0]
        hfq = [20.0, 22.0]  # F 恒定 2
        bars = build_bars_by_date(make_panel(raw, hfq, dates))

        gain = bars[20250103]["sh600000"].mark_price / bars[20250102]["sh600000"].mark_price - 1
        assert float(gain) == pytest.approx(0.10), (
            f"真实涨幅 10%，账户盯市涨幅 {gain:.4f}"
        )


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
