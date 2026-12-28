"""Performance statistics: 组合净值与收益统计（244 交易日年化口径）。"""
import logging

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

TRADING_DAYS_PER_YEAR = 244


def build_equity_curve(pos_ret_by_code: dict[str, pd.Series], calendar: pd.DataFrame) -> pd.DataFrame:
    """逐日等权合成组合收益，产出完整净值曲线。

    Args:
        pos_ret_by_code: 每只股票的持仓期日收益 series（index=date）
        calendar: 交易日历 DataFrame（date 列，升序）

    Returns:
        DataFrame: date, n_open, portfolio_ret, equity
    """
    if pos_ret_by_code:
        wide = pd.DataFrame(pos_ret_by_code)
        port = wide.mean(axis=1)  # 等权均值（无持仓的日自动为 NaN）
    else:
        port = pd.Series(dtype="float64")

    curve = pd.DataFrame({"date": calendar["date"].astype(int)})
    curve = curve.merge(port.rename("portfolio_ret"), left_on="date", right_index=True, how="left")
    curve["portfolio_ret"] = curve["portfolio_ret"].fillna(0.0)
    curve["n_open"] = curve["date"].map(
        lambda d: int(wide.loc[d].notna().sum()) if d in wide.index else 0
    ) if pos_ret_by_code else 0
    curve["equity"] = (1.0 + curve["portfolio_ret"]).cumprod()
    return curve


def summarize(
    curve: pd.DataFrame,
    trades: list[dict],
) -> dict:
    """绩效统计：总收益/年化/夏普/最大回撤/Calmar/胜率。"""
    ret = curve["portfolio_ret"].to_numpy()
    equity = curve["equity"].to_numpy()
    n_days = len(ret)

    total_return = float(equity[-1] - 1.0) if n_days else 0.0
    years = n_days / TRADING_DAYS_PER_YEAR
    annual_return = float(equity[-1] ** (1 / years) - 1.0) if years > 0 and equity[-1] > 0 else 0.0

    if n_days > 1 and np.std(ret, ddof=1) > 0:
        sharpe = float(np.mean(ret) / np.std(ret, ddof=1) * np.sqrt(TRADING_DAYS_PER_YEAR))
    else:
        sharpe = 0.0

    running_max = np.maximum.accumulate(equity)
    mdd = float(np.min(equity / running_max - 1.0)) if n_days else 0.0
    calmar = float(annual_return / abs(mdd)) if mdd < 0 else 0.0

    rets = np.array([t["ret_net"] for t in trades]) if trades else np.array([])
    win_rate = float((rets > 0).mean()) if rets.size else 0.0
    avg_hold = float(np.mean([t["holding_days"] for t in trades])) if trades else 0.0

    return {
        "total_return": total_return,
        "annual_return": annual_return,
        "sharpe": sharpe,
        "max_drawdown": mdd,
        "calmar": calmar,
        "win_rate": win_rate,
        "n_trades": len(trades),
        "avg_holding_days": avg_hold,
    }
