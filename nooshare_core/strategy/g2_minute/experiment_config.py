"""G2 实验退出参数冻结（Phase 6 任务 1「权威参数查证」结论的落盘处）。

## 权威参数查证结论（本次实读，pro 主机，2026-11-30）

| 参数 | 是否存在权威值 | 证据（文件:行号） |
|---|---|---|
| take_profit = 0.10 | **存在**（strategy 生产默认） | nooshare_core.strategy/units/decision.py:38 `take_profit: float = 0.10`；CLI 默认同源 cli.py:29；design 侧 ohlcv-final-closure-20261128.md:355 / ohlcv-mainline-reconciliation-20261128.md:425 / ohlcv-hfq-daily-drop-20261128.md:383 均实测 0.1 |
| stop_loss = 0.05 | **存在**（strategy 生产默认） | units/decision.py:39 `stop_loss: float = 0.05`；cli.py:30；上述 design 三处均实测 0.05 |
| per_signal_weight = 0.10 | **存在**（生产常量） | tasks/run_backtest_v2.py:55 `PER_SIGNAL_WEIGHT = 0.10`（注释：仓位预算≈10 个并发槽位） |
| max_holding_days | **不存在** | strategy 仓 units/decision.py ExitRules 无该字段（:36-40 全量三字段实读）；config.py 无；design implementation-docs 全库 grep `max_hold|holding|hold_days` 在 nooshare-design 无任何已批准定义（实测仅命中 backtest 内核 Trade.holding_days 统计字段）；backtest 内核无 max-hold 概念（Phase 5 G1-4 实测） |

裁决：TP/SL 沿用既有生产默认（有权威来源）；max_holding_days **无历史批准
参数**，本文件为 G2 实验冻结值 **5 个交易日**，明确标注为实验参数而非历史
批准参数。**禁止按结果反复调参只留最好一组**——本文件在 Run 前冻结，Run
Config 与 disclosure 引用此处；同一次 Run 内所有标的共用同一套参数
（driver 层强制单例注入）。

比较组（如后续需要）必须在运行前冻结为多份配置（例如
MAX_HOLDING_DAYS_GROUPS = (3, 5)），不得事后择优。
"""
from __future__ import annotations

from .exit_rules import MinuteExitConfig

# --- G2 实验冻结值（运行前落盘，禁止结果驱动调参） -------------------------
TAKE_PROFIT = 0.10   # 权威来源: units/decision.py:38
STOP_LOSS = 0.05     # 权威来源: units/decision.py:39
PER_SIGNAL_WEIGHT = 0.10  # 权威来源: tasks/run_backtest_v2.py:55
MAX_HOLDING_DAYS = 5      # G2 实验冻结值（无历史批准参数，见模块 docstring）

G2_EXIT_CONFIG = MinuteExitConfig(
    take_profit=TAKE_PROFIT,
    stop_loss=STOP_LOSS,
    max_holding_days=MAX_HOLDING_DAYS,
    per_signal_weight=PER_SIGNAL_WEIGHT,
    authority_note=(
        "TP/SL/per_signal_weight 沿用 strategy 生产默认（units/decision.py:38-39, "
        "run_backtest_v2.py:55）；max_holding_days=5 为 G2 实验冻结值，"
        "非历史批准参数。来源行号见 experiment_config.py docstring。"
    ),
)


def frozen_config_dict() -> dict[str, object]:
    """写进 Run Config 的冻结参数快照（可 JSON 序列化）。"""
    return {
        "take_profit": G2_EXIT_CONFIG.take_profit,
        "stop_loss": G2_EXIT_CONFIG.stop_loss,
        "max_holding_days": G2_EXIT_CONFIG.max_holding_days,
        "per_signal_weight": G2_EXIT_CONFIG.per_signal_weight,
        "holding_counting": "trading_days; entry_day=1; suspended_days_not_counted",
        "expiry_trigger": "symbol's last bar close of the expiry trading day",
        "tie_break": "STOP_LOSS",
        "price_basis": "raw",
        "authority_note": G2_EXIT_CONFIG.authority_note,
    }
