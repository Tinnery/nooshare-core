"""§9.2 复牌日涨跌停参考价测试证据（OHLCV Data Correctness Closure）。

真实数据形状（DEV 实证，2026-11-28）：
- sz002623 于 20261106/20261109 停牌、20261110 复牌；
- indicators.daily_base_aligned 停牌日有行（volume=0，全表 34,498 行）；
- public.market_daily_adjusted_bar（Raw 行情 VIEW）停牌日无行
  （volume=0 行数 = 0），LEFT JOIN 后停牌日 open/close 为 NaN。

面板语义链（run_backtest_v2 真实代码路径，全程无 fillna）：
1. feas（日历行，含停牌日 volume=0）LEFT JOIN hfq bars（仅交易日有行）
   → 停牌日 open/close = NaN；
2. pre_close = groupby(symbol)["close"].shift(1) → 复牌日 pre_close
   取停牌日 NaN close → NaN；除权比例 ratio 同为 NaN（P6b 无
   fillna(1.0)），pre_close 保持 NaN；
3. build_bars_by_date 对 open/close dropna → 停牌日不进 bars（整日缺失），
   复牌日 Bar 保留且 pre_close=None；
4. 引擎在停牌日整日缺失时按挂单语义顺延（E21b），复牌日执行开盘单
   → RuleSet._open_limit 因 pre_close=None 判定涨跌停不可判定
   → LIMIT_REFERENCE_UNKNOWN 保守拒绝。

本测试用 mock 数据（形状与真实数据一致）走真实 run_backtest_v2 →
build_bars_by_date → 真实引擎，断言：复牌日开盘单被保守拒绝、
无成交、无 Trade。宁可放弃一次复牌日入场，不得以不复核限价的
价格成交（宁可不交易，不可假交易）。
"""
from datetime import date as _date
from unittest.mock import patch

import pandas as pd

from nooshare_core.strategy.tasks.run_backtest_v2 import run_backtest_v2

SYM = "sh600000"
SUSPENDED = {20240103, 20240104}
RESUMPTION = 20240105
ALL_DATES = [20231201, 20240102, 20240103, 20240104, 20240105]


@patch("nooshare_core.strategy.tasks.run_backtest_v2._backtest_git_commit",
       return_value="def5678")
@patch("nooshare_core.strategy.tasks.run_backtest_v2._git_commit",
       return_value="abc1234")
@patch("nooshare_core.strategy.tasks.run_backtest_v2.build_run_package")
@patch("nooshare_core.strategy.tasks.run_backtest_v2.generate_triggers")
@patch("nooshare_core.strategy.tasks.run_backtest_v2.dl.load_limit_rule_pit")
@patch("nooshare_core.strategy.tasks.run_backtest_v2.dl.load_trading_calendar")
@patch("nooshare_core.strategy.tasks.run_backtest_v2.dl.load_canonical_list_dates")
@patch("nooshare_core.strategy.tasks.run_backtest_v2.dl.load_feasibility")
@patch("nooshare_core.strategy.tasks.run_backtest_v2.dl.load_ts_zscore")
@patch("nooshare_core.strategy.tasks.run_backtest_v2.dl.load_calendar")
@patch("nooshare_core.strategy.infrastructure.data_loader.load_backtest_bars")
def test_resumption_open_order_conservatively_rejected(
    mock_read_sql, mock_calendar, mock_load_zs, mock_load_feas,
    mock_canon, mock_cal, mock_pit, mock_triggers, mock_build_pkg,
    mock_git, mock_bt_git,
):
    """停牌跨日顺延后，复牌日 pre_close=None → LIMIT_REFERENCE_UNKNOWN。"""
    mock_calendar.return_value = pd.DataFrame({"date": ALL_DATES})

    # Raw 行情：仅交易日有行（停牌日无行，与 Raw VIEW 真实形状一致）
    mock_read_sql.return_value = pd.DataFrame({
        "symbol": [SYM, SYM],
        "date": [20240102, RESUMPTION],
        "open": [10.0, 10.0], "high": [10.2, 10.2], "low": [9.8, 9.8],
        "close": [10.0, 10.0],
        "close_hfq": [10.0, 10.0],
    })

    mock_canon.return_value = pd.DataFrame({
        "code": ["600000"], "list_date": [_date(2019, 11, 1)],
    })
    mock_cal.return_value = pd.DataFrame({
        "cal_date": [_date(2019, 11, 1), _date(2023, 12, 1),
                     _date(2024, 1, 2), _date(2024, 1, 3),
                     _date(2024, 1, 4), _date(2024, 1, 5)],
    })
    mock_pit.return_value = {("sh", "main_board"): (0.10, 20080228)}

    mock_load_zs.return_value = pd.DataFrame({
        "code": ["600000"] * len(ALL_DATES), "date": ALL_DATES,
        "zscore": [1.0, 2.5, 1.0, 1.0, 1.0],
    })

    # feasibility：日历行含停牌日（volume=0），与 daily_base_aligned 一致
    mock_load_feas.return_value = pd.DataFrame({
        "code": ["600000"] * len(ALL_DATES), "date": ALL_DATES,
        "is_st": [False] * len(ALL_DATES),
        "is_limit_up": [False] * len(ALL_DATES),
        "is_limit_down": [False] * len(ALL_DATES),
        "is_censored": [False] * len(ALL_DATES),
        "volume": [1_000_000.0 if d not in SUSPENDED else 0.0
                   for d in ALL_DATES],
    })

    # 20240102 触发买入（决策日）；执行日 20240103 停牌整日缺失，
    # 订单按挂单语义顺延到复牌日 20240105
    def fake_generate(panel, **kwargs):
        panel = panel.copy()
        panel["trigger"] = panel["date"] == 20240102
        return panel
    mock_triggers.side_effect = fake_generate

    mock_build_pkg.return_value = {
        "schema_version": 1, "run": {"run_id": "s92-resumption"},
        "signals": [], "backtest_result": {},
    }

    result = run_backtest_v2(
        indicator_name="volume_zscore_20",
        entry_z=2.0, cooldown_days=5, take_profit=0.1, stop_loss=0.05,
        start_date=20240102, end_date=20240105,
        run_id="s92-resumption", persist=False,
    )

    engine = result["result"]
    orders, fills, trades = engine.orders, engine.fills, engine.trades

    # 决策日 20240102 有信号
    assert result["n_signals"] == 1
    assert 20240102 in {s["signal_date"] for s in result["signals"]}

    # 复牌日开盘单被保守拒绝：LIMIT_REFERENCE_UNKNOWN
    rejected = [o for o in orders if o.status == "REJECTED"]
    resumption_rejects = [o for o in rejected
                          if o.reason == "LIMIT_REFERENCE_UNKNOWN"]
    assert resumption_rejects, (
        "复牌日 pre_close=None（shift(1) 取停牌日 NaN）必须被保守拒绝，"
        f"实际订单: {[(o.status, o.reason, o.date) for o in orders]}"
    )
    assert resumption_rejects[0].date == RESUMPTION, (
        f"拒绝必须发生在复牌日 {RESUMPTION}（跨停牌顺延后），"
        f"实际 {resumption_rejects[0].date}"
    )
    assert resumption_rejects[0].decision_date == 20240102

    # 无成交、无 Trade：宁可不交易，不可假交易
    assert len(fills) == 0, f"复牌日参考价缺失不得成交: {fills}"
    assert len(trades) == 0
