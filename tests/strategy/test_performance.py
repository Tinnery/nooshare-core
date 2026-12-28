"""单元测试：performance 模块"""
import pandas as pd
import pytest
import numpy as np

from nooshare_core.strategy.performance_analysis.analyzer import build_equity_curve, summarize


def test_build_equity_curve_basic():
    """基础净值曲线构建"""
    # 两只股票的持仓收益
    pos_ret_by_code = {
        "A": pd.Series([0.01, 0.02, -0.01], index=[20190102, 20190103, 20190104]),
        "B": pd.Series([0.02, -0.01, 0.01], index=[20190102, 20190103, 20190104]),
    }
    calendar = pd.DataFrame({"date": [20190102, 20190103, 20190104]})
    
    curve = build_equity_curve(pos_ret_by_code, calendar)
    
    assert len(curve) == 3
    assert "portfolio_ret" in curve.columns
    assert "equity" in curve.columns
    assert "n_open" in curve.columns
    
    # 等权均值
    assert abs(curve.iloc[0]["portfolio_ret"] - 0.015) < 1e-6  # (0.01 + 0.02) / 2
    assert abs(curve.iloc[1]["portfolio_ret"] - 0.005) < 1e-6  # (0.02 - 0.01) / 2
    assert abs(curve.iloc[2]["portfolio_ret"] - 0.0) < 1e-6    # (-0.01 + 0.01) / 2
    
    # 持仓数量
    assert curve.iloc[0]["n_open"] == 2
    assert curve.iloc[1]["n_open"] == 2
    assert curve.iloc[2]["n_open"] == 2


def test_build_equity_curve_partial():
    """部分日期无持仓"""
    pos_ret_by_code = {
        "A": pd.Series([0.01, 0.02], index=[20190102, 20190103]),
        "B": pd.Series([0.02], index=[20190103]),  # B 只在 date=20190103 有持仓
    }
    calendar = pd.DataFrame({"date": [20190102, 20190103, 20190104]})
    
    curve = build_equity_curve(pos_ret_by_code, calendar)
    
    assert curve.iloc[0]["n_open"] == 1  # 只有 A
    assert curve.iloc[1]["n_open"] == 2  # A 和 B
    assert curve.iloc[2]["n_open"] == 0  # 无持仓


def test_build_equity_curve_empty():
    """空持仓"""
    pos_ret_by_code = {}
    calendar = pd.DataFrame({"date": [20190102, 20190103]})
    
    curve = build_equity_curve(pos_ret_by_code, calendar)
    
    assert len(curve) == 2
    assert curve["portfolio_ret"].sum() == 0.0
    assert curve["n_open"].sum() == 0


def test_summarize_basic():
    """基础绩效统计"""
    # 构造净值曲线
    curve = pd.DataFrame({
        "date": [20190102, 20190103, 20190104, 20190105],
        "portfolio_ret": [0.01, 0.02, -0.01, 0.015],
        "equity": [1.01, 1.0302, 1.019898, 1.035196],
        "n_open": [2, 2, 2, 2],
    })
    
    trades = [
        {"ret_net": 0.05, "holding_days": 3},
        {"ret_net": -0.02, "holding_days": 2},
        {"ret_net": 0.08, "holding_days": 4},
    ]
    
    stats = summarize(curve, trades)
    
    assert "total_return" in stats
    assert "annual_return" in stats
    assert "sharpe" in stats
    assert "max_drawdown" in stats
    assert "win_rate" in stats
    assert "n_trades" in stats
    
    assert stats["n_trades"] == 3
    assert abs(stats["win_rate"] - 2/3) < 1e-6  # 2/3 胜率
    assert stats["total_return"] > 0


def test_summarize_no_trades():
    """无交易时的绩效统计"""
    curve = pd.DataFrame({
        "date": [20190102, 20190103],
        "portfolio_ret": [0.0, 0.0],
        "equity": [1.0, 1.0],
        "n_open": [0, 0],
    })
    
    stats = summarize(curve, [])
    
    assert stats["n_trades"] == 0
    assert stats["win_rate"] == 0.0
    assert stats["total_return"] == 0.0


def test_max_drawdown():
    """最大回撤计算"""
    # 先涨后跌
    curve = pd.DataFrame({
        "date": [1, 2, 3, 4, 5],
        "portfolio_ret": [0.1, 0.1, -0.2, -0.1, 0.05],
        "equity": [1.1, 1.21, 0.968, 0.8712, 0.91476],
        "n_open": [1, 1, 1, 1, 1],
    })
    
    stats = summarize(curve, [])
    
    # 最大回撤应该从 1.21 到 0.8712
    expected_mdd = 0.8712 / 1.21 - 1
    assert abs(stats["max_drawdown"] - expected_mdd) < 1e-6
