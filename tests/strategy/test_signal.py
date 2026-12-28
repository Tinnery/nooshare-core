"""单元测试：signal 模块"""
import pandas as pd
import pytest

from nooshare_core.strategy.signal_filtering.signal_utils import generate_triggers


def make_panel(data: list[dict]) -> pd.DataFrame:
    """构造测试面板"""
    df = pd.DataFrame(data)
    df = df.sort_values(["code", "date"]).reset_index(drop=True)
    return df


def test_basic_trigger():
    """基础触发：zscore 上穿阈值"""
    panel = make_panel([
        {"code": "A", "date": 1, "zscore": 1.0, "volume": 1000, "is_st": False},
        {"code": "A", "date": 2, "zscore": 1.5, "volume": 1000, "is_st": False},
        {"code": "A", "date": 3, "zscore": 2.1, "volume": 1000, "is_st": False},  # 触发
        {"code": "A", "date": 4, "zscore": 2.5, "volume": 1000, "is_st": False},
        {"code": "A", "date": 5, "zscore": 1.8, "volume": 1000, "is_st": False},
    ])
    
    result = generate_triggers(panel, entry_z=2.0, cooldown_days=0)
    
    assert result["trigger"].sum() == 1
    assert result.loc[result["date"] == 3, "trigger"].iloc[0] == True


def test_no_trigger_below_threshold():
    """zscore 未达阈值不触发"""
    panel = make_panel([
        {"code": "A", "date": 1, "zscore": 1.0, "volume": 1000, "is_st": False},
        {"code": "A", "date": 2, "zscore": 1.8, "volume": 1000, "is_st": False},
        {"code": "A", "date": 3, "zscore": 1.9, "volume": 1000, "is_st": False},
    ])
    
    result = generate_triggers(panel, entry_z=2.0, cooldown_days=0)
    
    assert result["trigger"].sum() == 0


def test_cooldown_period():
    """冷却期过滤：冷却内的上穿刷新冷却窗口"""
    panel = make_panel([
        {"code": "A", "date": 1, "zscore": 1.0, "volume": 1000, "is_st": False},
        {"code": "A", "date": 2, "zscore": 2.1, "volume": 1000, "is_st": False},  # 触发 (idx=1)
        {"code": "A", "date": 3, "zscore": 1.5, "volume": 1000, "is_st": False},
        {"code": "A", "date": 4, "zscore": 2.2, "volume": 1000, "is_st": False},  # 冷却内 cross (idx=3), 刷新 last_idx=3
        {"code": "A", "date": 5, "zscore": 1.5, "volume": 1000, "is_st": False},
        {"code": "A", "date": 6, "zscore": 1.5, "volume": 1000, "is_st": False},
        {"code": "A", "date": 7, "zscore": 2.3, "volume": 1000, "is_st": False},  # idx=6, 6-3=3 >= 3, 触发
    ])
    
    result = generate_triggers(panel, entry_z=2.0, cooldown_days=3)
    
    assert result["trigger"].sum() == 2
    assert result.loc[result["date"] == 2, "trigger"].iloc[0] == True
    assert result.loc[result["date"] == 4, "trigger"].iloc[0] == False
    assert result.loc[result["date"] == 7, "trigger"].iloc[0] == True


def test_st_filter():
    """ST 股票不触发"""
    panel = make_panel([
        {"code": "A", "date": 1, "zscore": 1.0, "volume": 1000, "is_st": False},
        {"code": "A", "date": 2, "zscore": 2.1, "volume": 1000, "is_st": True},  # ST 不触发
        {"code": "A", "date": 3, "zscore": 1.5, "volume": 1000, "is_st": False},
        {"code": "A", "date": 4, "zscore": 2.2, "volume": 1000, "is_st": False},  # 正常触发
    ])
    
    result = generate_triggers(panel, entry_z=2.0, cooldown_days=0)
    
    assert result["trigger"].sum() == 1
    assert result.loc[result["date"] == 4, "trigger"].iloc[0] == True


def test_volume_filter():
    """停牌股票不触发"""
    panel = make_panel([
        {"code": "A", "date": 1, "zscore": 1.0, "volume": 1000, "is_st": False},
        {"code": "A", "date": 2, "zscore": 2.1, "volume": 0, "is_st": False},  # 停牌不触发
        {"code": "A", "date": 3, "zscore": 1.5, "volume": 1000, "is_st": False},
        {"code": "A", "date": 4, "zscore": 2.2, "volume": 1000, "is_st": False},  # 正常触发
    ])
    
    result = generate_triggers(panel, entry_z=2.0, cooldown_days=0)
    
    assert result["trigger"].sum() == 1
    assert result.loc[result["date"] == 4, "trigger"].iloc[0] == True


def test_multiple_stocks():
    """多股票独立触发"""
    panel = make_panel([
        {"code": "A", "date": 1, "zscore": 1.0, "volume": 1000, "is_st": False},
        {"code": "B", "date": 1, "zscore": 1.0, "volume": 1000, "is_st": False},
        {"code": "A", "date": 2, "zscore": 2.1, "volume": 1000, "is_st": False},  # A 触发
        {"code": "B", "date": 2, "zscore": 1.5, "volume": 1000, "is_st": False},
        {"code": "A", "date": 3, "zscore": 1.5, "volume": 1000, "is_st": False},
        {"code": "B", "date": 3, "zscore": 2.2, "volume": 1000, "is_st": False},  # B 触发
    ])
    
    result = generate_triggers(panel, entry_z=2.0, cooldown_days=0)
    
    assert result["trigger"].sum() == 2
    a_trigger = result[result["code"] == "A"]["trigger"].sum()
    b_trigger = result[result["code"] == "B"]["trigger"].sum()
    assert a_trigger == 1
    assert b_trigger == 1


def test_cross_stock_boundary_no_pollution():
    """跨股票边界：A 末行紧邻 B 首行，B 首日不得因 A 的数据误判上穿。

    team-lead 指定数值（多指标）：A 末日 zscore=3.0；B 首日 zscore=2.5；
    B 次日 zscore=2.3。entry_z=2.0。全表 shift(1) 会把 A 末行的
    volume_zscore=1.0 当作 B 首日的「前一日」，与 B 首日的 2.5 拼出
    假上穿 → 误触发；按 code 分组后 B 首日 previous=NaN → 不触发。
    """
    panel = make_panel([
        {"code": "A", "date": 1, "zscore": 1.0, "volume_zscore": 1.0, "volume": 1000, "is_st": False},
        {"code": "A", "date": 2, "zscore": 3.0, "volume_zscore": 1.0, "volume": 1000, "is_st": False},  # A 末日 zscore=3.0
        {"code": "B", "date": 1, "zscore": 2.5, "volume_zscore": 2.5, "volume": 1000, "is_st": False},  # B 首日 zscore=2.5
        {"code": "B", "date": 2, "zscore": 2.3, "volume_zscore": 2.3, "volume": 1000, "is_st": False},
    ])

    result = generate_triggers(
        panel, entry_z=2.0, cooldown_days=0,
        zscore_cols=["zscore", "volume_zscore"],
    )

    b_first = result[(result["code"] == "B") & (result["date"] == 1)]
    assert b_first["trigger"].iloc[0] == False


def test_cross_stock_boundary_single_indicator():
    """单指标边界：A 末行在阈值下方，不得让 B 首日产生假上穿。"""
    panel = make_panel([
        {"code": "A", "date": 1, "zscore": 1.0, "volume": 1000, "is_st": False},
        {"code": "A", "date": 2, "zscore": 1.5, "volume": 1000, "is_st": False},  # A 末行 <= entry_z
        {"code": "B", "date": 1, "zscore": 2.5, "volume": 1000, "is_st": False},  # B 首日 > entry_z
        {"code": "B", "date": 2, "zscore": 2.3, "volume": 1000, "is_st": False},
    ])

    result = generate_triggers(panel, entry_z=2.0, cooldown_days=0)

    b_first = result[(result["code"] == "B") & (result["date"] == 1)]
    assert b_first["trigger"].iloc[0] == False


def test_single_cross_then_plateau_no_repeat():
    """单股 1.5 -> 2.3 上穿触发一次；后续 2.8/3.0 持续在阈值上方不重复触发。"""
    panel = make_panel([
        {"code": "A", "date": 1, "zscore": 1.5, "volume": 1000, "is_st": False},
        {"code": "A", "date": 2, "zscore": 2.3, "volume": 1000, "is_st": False},  # 触发
        {"code": "A", "date": 3, "zscore": 2.8, "volume": 1000, "is_st": False},
        {"code": "A", "date": 4, "zscore": 3.0, "volume": 1000, "is_st": False},
    ])

    result = generate_triggers(panel, entry_z=2.0, cooldown_days=0)

    assert result["trigger"].sum() == 1
    assert result.loc[result["date"] == 2, "trigger"].iloc[0] == True


def test_retrigger_after_cooldown_and_per_stock_independence():
    """跌回阈值下后再次上穿可重触发；冷却期按股票独立计算。"""
    panel = make_panel([
        # A: i=1 触发; i=4 再上穿, 4-1=3 >= cooldown=3 -> 再触发
        {"code": "A", "date": 1, "zscore": 1.5, "volume": 1000, "is_st": False},
        {"code": "A", "date": 2, "zscore": 2.3, "volume": 1000, "is_st": False},
        {"code": "A", "date": 3, "zscore": 1.5, "volume": 1000, "is_st": False},
        {"code": "A", "date": 4, "zscore": 1.6, "volume": 1000, "is_st": False},
        {"code": "A", "date": 5, "zscore": 2.4, "volume": 1000, "is_st": False},
        # B 紧随 A：若冷却未按股重置，B 首次上穿(i=6)距 A 最近触发(i=4)仅 2 日，会被错误抑制
        {"code": "B", "date": 1, "zscore": 1.5, "volume": 1000, "is_st": False},
        {"code": "B", "date": 2, "zscore": 2.4, "volume": 1000, "is_st": False},
    ])

    result = generate_triggers(panel, entry_z=2.0, cooldown_days=3)

    assert result["trigger"].sum() == 3
    assert result[result["code"] == "A"]["trigger"].sum() == 2
    assert result[result["code"] == "B"]["trigger"].sum() == 1


def test_null_zscore_no_false_trigger():
    """NULL 指标不得误触发：前值为 NULL 时不构成上穿。"""
    panel = make_panel([
        {"code": "A", "date": 1, "zscore": 1.0, "volume": 1000, "is_st": False},
        {"code": "A", "date": 2, "zscore": None, "volume": 1000, "is_st": False},
        {"code": "A", "date": 3, "zscore": 2.5, "volume": 1000, "is_st": False},
    ])

    result = generate_triggers(panel, entry_z=2.0, cooldown_days=0)

    assert result["trigger"].sum() == 0

