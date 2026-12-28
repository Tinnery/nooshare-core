"""Configuration & constants (env-driven, same convention as nooshare-indicators)."""

import os

from dotenv import load_dotenv

load_dotenv()

# PostgreSQL (pro 本机免密: 127.0.0.1)
PG_HOST = os.getenv("PG_HOST", "127.0.0.1")
PG_PORT = int(os.getenv("PG_PORT", "5432"))
PG_USER = os.getenv("PG_USER", "travis")
PG_PASSWORD = os.getenv("PG_PASSWORD", "")
PG_DATABASE = os.getenv("PG_DATABASE", "nooshare_dev")
PG_SSLMODE = os.getenv("PG_SSLMODE", "prefer")

# 回测 universe 边界（用户决策 2026-11-19: 只用 year > 2018 的数据）
BACKTEST_START = os.getenv("BACKTEST_START", "20190101")

# 统一行情接口：回测读取 market_daily_adjusted_bar 时固定复权因子版本，
# 与 indicators / candidate event 保持同一 build identity。
MARKET_FACTOR_SET_ID = os.getenv(
    "MARKET_FACTOR_SET_ID", "11111111-1111-4111-8111-111111111111"
)
