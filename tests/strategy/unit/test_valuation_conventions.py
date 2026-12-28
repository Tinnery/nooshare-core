"""Valuation convention regression tests (experiments X5 / X5-E).

Guards two fixes that closed a magnitude-level accounting error:

1. HFQ mark normalisation
   Bar.mark_price must be the HFQ close NORMALISED to the window's first
   session. Absolute HFQ prices embed the post-IPO adjustment factor
   (sh600000 = 7.69x in 2025, market median 2.02x, p90 6.66x), so using them
   as market value inflated NAV by (F-1)*weight: a 9.4% position produced
   nav 1.735 instead of 1.029 (+70.6pp).

2. Ex-date pre_close adjustment
   On a 10-for-10 split the Raw price halves overnight. An unadjusted previous
   Raw close makes the exchange limit 9.00 while the stock opens at 5.00, so a
   valid SELL is rejected as OPEN_LIMIT_DOWN (experiment X5-E).

Both tests are pure-synthetic: no DB access.
"""
import pandas as pd
import pytest

from nooshare_core.strategy.tasks.run_backtest_v2 import build_bars_by_date


def make_panel(prices, hfq, dates, symbol="sh600000"):
    """prices/hfq are lists of Raw and HFQ closes of equal length."""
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
        "pre_close": [None] + prices[:-1],   # raw shift(1), deliberately unadjusted
        "volume": [1_000_000.0] * n,
        "hfq_return": [0.0] * n,
        "is_st": [False] * n,
        "is_limit_up": [False] * n,
        "is_limit_down": [False] * n,
    })


class TestHfqMarkNormalisation:
    def test_mark_price_normalised_to_first_session(self):
        """F = 7.69 (sh600000-like): mark_price must land back near Raw."""
        dates = [20250102, 20250103, 20250106]
        raw = [10.0, 10.2, 10.1]
        hfq = [76.9, 78.438, 77.669]   # exactly 7.69x raw
        bars = build_bars_by_date(make_panel(raw, hfq, dates))

        for d, raw_px in zip(dates, raw):
            bar = bars[d]["sh600000"]
            assert float(bar.mark_price) == pytest.approx(raw_px, rel=1e-9), (
                f"mark_price at {d} should be normalised to Raw level, "
                f"got {bar.mark_price} vs raw {raw_px}"
            )

    def test_absolute_hfq_would_inflate(self):
        """Sanity: the raw HFQ input is 7.69x - the very factor normalisation removes."""
        dates = [20250102, 20250103]
        raw = [10.0, 10.0]
        hfq = [76.9, 76.9]
        panel = make_panel(raw, hfq, dates)
        assert panel["close_hfq"].iloc[0] / panel["close"].iloc[0] == pytest.approx(7.69)
        bars = build_bars_by_date(panel)
        # normalised mark equals raw (no corporate action inside the window)
        assert bars[dates[0]]["sh600000"].mark_price == pytest.approx(10.0)
        assert bars[dates[1]]["sh600000"].mark_price == pytest.approx(10.0)

    def test_multi_symbol_normalised_independently(self):
        """Different symbols carry different factors; each must normalise on its own."""
        dates = [20250102, 20250103]
        p1 = make_panel([10.0, 10.1], [20.0, 20.2], dates, symbol="sh600000")
        p2 = make_panel([5.0, 5.05], [40.0, 40.4], dates, symbol="sz000001")
        bars = build_bars_by_date(pd.concat([p1, p2], ignore_index=True))
        assert float(bars[dates[1]]["sh600000"].mark_price) == pytest.approx(10.1)
        assert float(bars[dates[1]]["sz000001"].mark_price) == pytest.approx(5.05)


class TestExDatePreCloseAdjustment:
    """build_bars_by_date receives panel['pre_close'] already ex-date adjusted by
    run_backtest_v2; here we assert the Bar carries the adjusted value through
    and that an unadjusted value would produce the wrong limit base."""

    def test_split_pre_close_halved(self):
        dates = [20250715, 20250716]
        raw = [10.0, 5.0]          # 10-for-10 split
        hfq = [76.9, 76.9]         # HFQ continuous
        panel = make_panel(raw, hfq, dates)
        # simulate the adjustment run_backtest_v2 performs:
        f_now = panel["close_hfq"] / panel["close"].replace(0, float("nan"))
        f_prev = f_now.groupby(panel["symbol"]).shift(1)
        ratio = (f_prev / f_now).replace([float("inf"), float("-inf")], float("nan")).fillna(1.0)
        panel["pre_close"] = panel["pre_close"] * ratio

        bars = build_bars_by_date(panel)
        # 20250716 is the ex-date: pre_close must be the ex-rights reference 5.0
        assert float(bars[20250716]["sh600000"].pre_close) == pytest.approx(5.0, rel=1e-9)
        # and the unadjusted value would have been 10.0 (the bug)
        assert panel["pre_close"].iloc[1] * 2 == pytest.approx(10.0)

    def test_dividend_pre_close_slightly_lower(self):
        dates = [20250715, 20250716]
        raw = [10.0, 9.0]          # 1.0 cash dividend
        hfq = [76.9, 76.9]         # HFQ continuous
        panel = make_panel(raw, hfq, dates)
        f_now = panel["close_hfq"] / panel["close"].replace(0, float("nan"))
        f_prev = f_now.groupby(panel["symbol"]).shift(1)
        ratio = (f_prev / f_now).replace([float("inf"), float("-inf")], float("nan")).fillna(1.0)
        panel["pre_close"] = panel["pre_close"] * ratio

        bars = build_bars_by_date(panel)
        # ex-rights reference for a 1.0 dividend on a 10.0 close is 9.0
        assert float(bars[20250716]["sh600000"].pre_close) == pytest.approx(9.0, rel=1e-9)

    def test_no_adjustment_without_corporate_action(self):
        dates = [20250102, 20250103, 20250106]
        raw = [10.0, 10.5, 10.2]
        hfq = [76.9, 80.745, 78.438]   # constant 7.69x -> no CA
        panel = make_panel(raw, hfq, dates)
        f_now = panel["close_hfq"] / panel["close"].replace(0, float("nan"))
        f_prev = f_now.groupby(panel["symbol"]).shift(1)
        ratio = (f_prev / f_now).replace([float("inf"), float("-inf")], float("nan")).fillna(1.0)
        panel["pre_close"] = panel["pre_close"] * ratio

        bars = build_bars_by_date(panel)
        # pre_close must remain the plain previous Raw close
        assert float(bars[20250103]["sh600000"].pre_close) == pytest.approx(10.0)
        assert float(bars[20250106]["sh600000"].pre_close) == pytest.approx(10.5)
