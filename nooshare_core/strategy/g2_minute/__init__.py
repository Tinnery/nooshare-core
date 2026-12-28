"""G2 first-minute-trading-run 策略层模块（Phase 4 接线 + Phase 6 退出规则）。

- params           冻结常量与 R1/R2/R3 过滤规则（无 IO）
- minute_adapter   market.intraday_bar 导出 CSV → MarketEventEnvelope(TimeBarPayload)
- universe         36 标的 → A 股 stock 收敛（剔除 bj；ST 策略层过滤）
- pre_closes       X5-E 日级涨跌停参考价 {(D_int, symbol): ref}
- signals          MTF-PV-2/4 触发 → DecisionEvent（真实分钟 available_at）
- exit_rules       止盈 / 止损 / 最大持有交易日（Raw 口径、歧义保守裁决）
- experiment_config G2 实验参数冻结 + 权威参数查证结论（文件:行号）
- driver           分钟 Run 驱动（镜像 intraday 推进，唯一执行路径内核零修改）
"""
from .params import AdapterError  # noqa: F401  (包级稳定出口)

__all__ = [
    "params", "minute_adapter", "universe", "pre_closes",
    "signals", "exit_rules", "experiment_config", "driver", "AdapterError",
]
