"""Task 层：回测用例编排（CLI→Task→Unit 中的 Task 角色）。

每个 Task 编排 Unit 完成一个完整用例，只依赖 Unit，不依赖 CLI，
杜绝 Task→Trigger 反向依赖。

两类 Task 的输入边界不同，不混用：
  - 本地 Task（run_local_backtest / verify_result / replay_local_run）只读写
    本地 JSON / JSONL，不连接任何外部服务；
  - Host Task（run_portfolio_backtest）消费 PostgreSQL 中已发布的不可变
    Signal Dataset，并把 BacktestRun 完整事实链写回 backtest.*。
"""
from __future__ import annotations

from .evaluate_signal_run import SignalEvaluationOutcome, evaluate_signal_run
from .replay_local_run import replay_local_run
from .run_local_backtest import run_local_backtest
from .run_portfolio_backtest import (
    PortfolioBacktestOutcome,
    parse_allocation,
    run_portfolio_backtest,
)
from .verify_result import verify_result

__all__ = [
    "PortfolioBacktestOutcome",
    "SignalEvaluationOutcome",
    "evaluate_signal_run",
    "parse_allocation",
    "replay_local_run",
    "run_local_backtest",
    "run_portfolio_backtest",
    "verify_result",
]
