"""Data loading: 只读 market.* 与 indicators.* v2。

数据边界（WP-12 迁移）：
  - market.daily_bar + market.daily_adjustment_factor  后复权 OHLC（实时计算 HFQ）
  - indicators.listing_zscore 时间序列 Z-Score（ddof=1，滚动标准化）
  - market.listing_risk_status + market.listing_price_limit 可行性标记

统一以 listing_id 为主键，symbol（exchange_code + symbol_code）在查询时恢复。
"""
import logging
from datetime import date
from typing import Optional

import numpy as np
import pandas as pd

from nooshare_core.warehouse.database.legacy_strategy import read_sql

log = logging.getLogger(__name__)


def _int_to_date(d: int) -> date:
    """Convert integer date (YYYYMMDD) to date object."""
    s = str(d)
    return date(int(s[:4]), int(s[4:6]), int(s[6:8]))


def assert_factor_set_published(factor_set_id: str) -> str:
    """WP-12 迁移：market.daily_adjustment_factor 无 factor_set_id 维度，
    此函数改为 no-op，返回 'validated' 占位状态。

    旧实现：查询 public.market_adjustment_factor_set 验证版本状态。
    新实现：market.daily_adjustment_factor 无版本维度，所有数据视为 validated。
    """
    log.debug(
        "WP-12: market.daily_adjustment_factor 无 factor_set_id 维度，"
        "跳过版本状态校验（factor_set_id=%s 仅用于 provenance 追溯）",
        factor_set_id,
    )
    return "validated"


def load_hfq(
    start_date: int,
    symbols: Optional[list] = None,
    factor_set_id: Optional[str] = None,
) -> pd.DataFrame:
    """后复权日线（date >= start_date）。

    数据源：market.daily_bar JOIN market.daily_adjustment_factor（WP-12 迁移）。
    HFQ = raw_price * adjustment_factor（实时计算）。
    factor_set_id 参数保留用于接口兼容，但不再用于 SQL 过滤。
    """
    import os

    if factor_set_id is None:
        factor_set_id = os.getenv(
            "MARKET_FACTOR_SET_ID", "11111111-1111-4111-8111-111111111111"
        )

    assert_factor_set_published(factor_set_id)

    start_dt = _int_to_date(start_date)
    sql = """
        SELECT 
            l.exchange_code || l.symbol_code AS symbol,
            db.trade_date AS date,
            db.open_price * af.adjustment_factor AS open_hfq,
            db.high_price * af.adjustment_factor AS high_hfq,
            db.low_price * af.adjustment_factor AS low_hfq,
            db.close_price * af.adjustment_factor AS close_hfq,
            db.volume_quantity AS volume,
            db.turnover_amount AS amount
        FROM market.daily_bar db
        JOIN market.listing l ON db.listing_id = l.listing_id
        JOIN market.daily_adjustment_factor af 
            ON db.listing_id = af.listing_id 
            AND db.trade_date = af.trade_date
            AND af.adjustment_method = 'HFQ'
        WHERE db.trade_date >= %s
    """
    params = [start_dt]
    if symbols:
        sql += " AND (l.exchange_code || l.symbol_code) = ANY(%s)"
        params.append(symbols)
    sql += " ORDER BY symbol, date"
    
    df = read_sql(sql, params=params)
    if df.empty:
        raise RuntimeError(
            f"no adjusted bars found for start_date={start_date}; "
            f"market.daily_bar + market.daily_adjustment_factor 无数据"
        )
    
    df["hfq_return"] = df.groupby("symbol")["close_hfq"].pct_change(
        fill_method=None
    )
    df["hfq_return"] = df["hfq_return"].replace(
        [np.inf, -np.inf], np.nan
    )
    df["code"] = df["symbol"].str[2:]
    return df.rename(columns={
        "open_hfq": "open", "high_hfq": "high",
        "low_hfq": "low", "close_hfq": "close",
    })


def load_ts_zscore(
    indicator_name: str, start_date: int, codes: Optional[list] = None,
) -> pd.DataFrame:
    """时间序列 Z-Score（ddof=1，滚动标准化）。

    读取 indicators.listing_zscore（WP-12 迁移）。

    旧表 indicators.daily_ts_zscore 用 indicator_name 区分，
    新表 indicators.listing_zscore 用 period 区分，有 close_zscore 和 volume_zscore 两列。

    映射规则：
    - volume_zscore_N → indicators.listing_zscore.volume_zscore WHERE period=N
    - close_hfq_rolling_zscore_N → indicators.listing_zscore.close_zscore WHERE period=N

    Args:
        indicator_name: 指标名（如 volume_zscore_20, close_hfq_rolling_zscore_5）
        start_date: 起始日期（int YYYYMMDD）
        codes: 带前缀完整 symbol 列表（如 ["sh600000"]），按完整身份严格过滤

    Returns:
        DataFrame[code, date, zscore]，code 为带前缀完整代码（sh600000）。
    """
    if indicator_name.startswith("volume_zscore_"):
        zscore_col = "volume_zscore"
        period = int(indicator_name.split("_")[-1])
    elif indicator_name.startswith("close_hfq_rolling_zscore_"):
        zscore_col = "close_zscore"
        period = int(indicator_name.split("_")[-1])
    else:
        raise ValueError(
            f"不支持的 indicator_name: {indicator_name}；"
            f"仅支持 volume_zscore_N 和 close_hfq_rolling_zscore_N"
        )

    start_dt = _int_to_date(start_date)
    sql = f"""
        SELECT 
            l.exchange_code || l.symbol_code AS code,
            lz.trade_date AS date,
            lz.{zscore_col} AS zscore
        FROM indicators.listing_zscore lz
        JOIN market.listing l ON lz.listing_id = l.listing_id
        WHERE lz.period = %s AND lz.trade_date >= %s
    """
    params = [period, start_dt]
    
    df = read_sql(sql, params=params)
    if df.empty:
        return pd.DataFrame(columns=["code", "date", "zscore"])
    
    if codes:
        df = df[df["code"].isin(codes)]
    
    return df.groupby(["code", "date"], as_index=False)["zscore"].mean()


def load_zscore(
    indicator_name: str, start_date: int, codes: Optional[list] = None,
    table: str = "indicators.listing_momentum",
) -> pd.DataFrame:
    """截面 zscore 长表 → 宽列 zscore（WP-12 迁移）。

    旧表 indicators.daily_momentum / indicators.daily_volume_indicators 用
    indicator_name 区分，新表 indicators.listing_momentum / indicators.listing_volume
    用 period 区分，有多列指标。

    映射规则：
    - rsi_N → indicators.listing_momentum.rsi WHERE period=N
    - roc_N → indicators.listing_momentum.roc WHERE period=N
    - volume_ratio_N → indicators.listing_volume.volume_ratio WHERE period=N
    - vwap_N → indicators.listing_volume.vwap WHERE period=N
    """
    parts = indicator_name.rsplit("_", 1)
    if len(parts) != 2:
        raise ValueError(
            f"indicator_name 格式错误: {indicator_name}，期望 <name>_<period>"
        )
    
    col_name = parts[0]
    period = int(parts[1])
    
    valid_cols = {
        "indicators.listing_momentum": ["sma", "ema", "dema", "kama", "rsi", "roc"],
        "indicators.listing_volume": ["vwap", "volume_ratio"],
    }
    if table not in valid_cols or col_name not in valid_cols[table]:
        raise ValueError(
            f"不支持的指标: {indicator_name} (table={table})；"
            f"合法列: {valid_cols.get(table, [])}"
        )

    start_dt = _int_to_date(start_date)
    sql = f"""
        SELECT 
            l.exchange_code || l.symbol_code AS code,
            im.trade_date AS date,
            im.{col_name} AS zscore
        FROM {table} im
        JOIN market.listing l ON im.listing_id = l.listing_id
        WHERE im.period = %s AND im.trade_date >= %s
    """
    params = [period, start_dt]
    if codes:
        sql += " AND (l.exchange_code || l.symbol_code) = ANY(%s)"
        params.append(codes)
    
    df = read_sql(sql, params=params)
    if df.empty:
        return pd.DataFrame(columns=["code", "date", "zscore"])
    
    return df.groupby(["code", "date"], as_index=False)["zscore"].mean()


def _infer_table(indicator_name: str) -> str:
    """根据指标名推断所属表（WP-12 迁移）。"""
    if indicator_name.startswith("volume_ratio_") or indicator_name.startswith("vwap_"):
        return "indicators.listing_volume"
    return "indicators.listing_momentum"


def load_feasibility(
    start_date: int, codes: Optional[list] = None,
) -> pd.DataFrame:
    """可行性过滤列 + volume（停牌判定 volume=0）。

    WP-12 迁移：从 market.daily_bar + market.listing_risk_status +
    market.listing_price_limit 组合。

    - is_st: 从 market.listing_risk_status WHERE risk_status_code='ST'
    - is_limit_up/down: close_price 与 prev_close * (1 ± limit_ratio) 比较
    - is_censored: 无直接对应（保留为 False）
    - volume: 从 market.daily_bar.volume_quantity

    注意：market.daily_bar.prev_close_price 当前全为 NULL，
    因此用 LAG(close_price) 计算前收盘价。
    """
    start_dt = _int_to_date(start_date)
    sql = """
        WITH base AS (
            SELECT 
                db.listing_id,
                l.symbol_code,
                l.exchange_code,
                l.asset_class,
                db.trade_date,
                db.close_price,
                db.volume_quantity,
                LAG(db.close_price) OVER (
                    PARTITION BY db.listing_id ORDER BY db.trade_date
                ) AS prev_close
            FROM market.daily_bar db
            JOIN market.listing l ON db.listing_id = l.listing_id
            WHERE db.trade_date >= %s
        )
        SELECT 
            b.symbol_code AS code,
            b.exchange_code AS exchange,
            b.trade_date AS date,
            CASE WHEN lrs.listing_id IS NOT NULL
                 THEN true ELSE false END AS is_st,
            CASE WHEN pl.limit_ratio IS NOT NULL
                      AND b.prev_close IS NOT NULL 
                      AND b.close_price >= ROUND(
                          b.prev_close * (1 + pl.limit_ratio / 100.0), 2
                      )
                 THEN true ELSE false END AS is_limit_up,
            CASE WHEN pl.limit_ratio IS NOT NULL
                      AND b.prev_close IS NOT NULL 
                      AND b.close_price <= ROUND(
                          b.prev_close * (1 - pl.limit_ratio / 100.0), 2
                      )
                 THEN true ELSE false END AS is_limit_down,
            false AS is_censored,
            b.volume_quantity AS volume
        FROM base b
        LEFT JOIN market.listing_risk_status lrs 
            ON b.listing_id = lrs.listing_id
            AND b.trade_date >= lrs.effective_from
            AND (lrs.effective_to IS NULL
                 OR b.trade_date <= lrs.effective_to)
            AND lrs.risk_status_code = 'ST'
        LEFT JOIN market.listing_price_limit pl
            ON b.listing_id = pl.listing_id
            AND b.trade_date >= pl.effective_from
            AND (pl.effective_to IS NULL
                 OR b.trade_date <= pl.effective_to)
            AND pl.limit_applies = true
    """
    params = [start_dt]
    if codes:
        sql += " WHERE b.symbol_code = ANY(%s)"
        pure = [
            c[2:] if isinstance(c, str) and len(c) > 6
            and c[:2] in ("sh", "sz", "bj") else c
            for c in codes
        ]
        params.append(pure)
    
    df = read_sql(sql, params=params)
    return df


def load_calendar(start_date: int) -> pd.DataFrame:
    """交易日历（market.trading_calendar，升序）。"""
    start_dt = _int_to_date(start_date)
    sql = """
        SELECT trade_date AS date 
        FROM market.trading_calendar 
        WHERE is_trading_day = true AND trade_date >= %s 
        ORDER BY trade_date
    """
    return read_sql(sql, params=[start_dt])


def load_trading_calendar() -> pd.DataFrame:
    """全历史交易日历（market.trading_calendar，升序）。"""
    sql = """
        SELECT trade_date AS cal_date 
        FROM market.trading_calendar 
        WHERE is_trading_day = true
        ORDER BY trade_date
    """
    return read_sql(sql)


def load_canonical_list_dates() -> pd.DataFrame:
    """market.listing 上市日（code, exchange, list_date），code 为 6 位。

    注意（Phase 0 记录）：market.listing 包含 BSE 条目（bj），
    与旧 public.canonical_symbol 不同（旧表无 BSE）。
    """
    sql = """
        SELECT symbol_code AS code, exchange_code AS exchange, list_date 
        FROM market.listing 
        WHERE asset_class = 'stock'
    """
    return read_sql(sql)


def load_limit_rule_pit() -> dict:
    """market.listing_price_limit → {(exchange, security_type): (ratio, eff_from)}。

    WP-12 迁移：market.listing_price_limit 是逐 listing 区间表，
    需要聚合出类型级规则。策略：按 exchange_code + asset_class 分组，
    取每个组合最早的 effective_from 和对应的 limit_ratio。
    """
    sql = """
        SELECT 
            l.exchange_code AS exchange,
            l.asset_class AS security_type,
            pl.limit_ratio,
            MIN(pl.effective_from) AS effective_from
        FROM market.listing_price_limit pl
        JOIN market.listing l ON pl.listing_id = l.listing_id
        WHERE pl.limit_applies = true
        GROUP BY l.exchange_code, l.asset_class, pl.limit_ratio
        ORDER BY l.exchange_code, l.asset_class, effective_from
    """
    df = read_sql(sql)
    out: dict = {}
    for r in df.itertuples(index=False):
        key = (str(r.exchange), str(r.security_type))
        eff = int(pd.Timestamp(r.effective_from).strftime("%Y%m%d"))
        out[key] = (float(r.limit_ratio), eff)
    return out


def load_backtest_bars(
    start_date: int,
    end_date: Optional[int] = None,
    codes: Optional[list] = None,
) -> pd.DataFrame:
    """Legacy run_backtest_v2 panel read (Raw + HFQ + amount)."""
    start_dt = _int_to_date(start_date)
    sql = """
        SELECT (l.exchange_code || l.symbol_code) AS symbol, db.trade_date AS date,
               db.open_price AS open, db.high_price AS high, db.low_price AS low, db.close_price AS close,
               (db.close_price * af.adjustment_factor) AS close_hfq,
               db.volume_quantity AS volume, db.turnover_amount AS amount, af.adjustment_factor,
               NULL AS market_source_id
        FROM market.daily_bar db
        JOIN market.listing l ON db.listing_id = l.listing_id
        JOIN market.daily_adjustment_factor af
          ON db.listing_id = af.listing_id AND db.trade_date = af.trade_date
        WHERE db.trade_date >= %s
    """
    params: list = [start_dt]
    if end_date is not None:
        sql += " AND db.trade_date <= %s"
        params.append(_int_to_date(end_date))
    if codes:
        sql += " AND (l.exchange_code || l.symbol_code) = ANY(%s)"
        params.append(sorted(codes))
    return read_sql(sql, params=params)
