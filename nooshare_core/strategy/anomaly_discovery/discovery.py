"""Market anomaly discovery orchestration (SQL delegated to Warehouse repositories)."""

from __future__ import annotations

import logging
import uuid
from datetime import date
from typing import Optional

import pandas as pd

from nooshare_core.strategy import config
from nooshare_core.warehouse.repositories.strategy import anomaly_discovery as repository

log = logging.getLogger(__name__)

_PREFIX_MAP = {
    "volume_zscore_5": ("volume_zscore", 5),
    "volume_zscore_10": ("volume_zscore", 10),
    "volume_zscore_20": ("volume_zscore", 20),
    "close_hfq_rolling_zscore_5": ("close_hfq_rolling_zscore", 5),
    "close_hfq_rolling_zscore_10": ("close_hfq_rolling_zscore", 10),
    "close_hfq_rolling_zscore_20": ("close_hfq_rolling_zscore", 20),
}
MARKET_FACTOR_SET_ID = config.MARKET_FACTOR_SET_ID


def discover_anomalies(
    start_date: int,
    end_date: int,
    threshold: float = 2.0,
    indicator_prefix: str = "volume_zscore_20",
    direction: str = "high",
    limit: Optional[int] = None,
) -> pd.DataFrame:
    if indicator_prefix not in _PREFIX_MAP:
        raise ValueError(f"unsupported indicator_prefix: {indicator_prefix}")
    if direction not in ("high", "low"):
        raise ValueError("direction must be high/low")
    feature, period = _PREFIX_MAP[indicator_prefix]
    zscore_col = "volume_zscore" if "volume" in indicator_prefix else "close_zscore"
    df = repository.read_indicator_anomalies(
        period=period,
        zscore_col=zscore_col,
        comparison=">" if direction == "high" else "<",
        threshold=threshold,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
    )
    if df.empty:
        return pd.DataFrame(
            columns=[
                "symbol", "signal_date", "feature_name", "period",
                "zscore_value", "threshold", "direction",
            ]
        )
    df["feature_name"] = feature
    df["period"] = period
    df["threshold"] = threshold
    df["direction"] = direction
    return df[
        ["symbol", "signal_date", "feature_name", "period", "zscore_value", "threshold", "direction"]
    ]


def persist_candidate_events(anomalies: pd.DataFrame) -> int:
    if anomalies.empty:
        return 0
    rows = []
    for _, row in anomalies.iterrows():
        d = row["signal_date"]
        if hasattr(d, "date"):
            signal_date = d.date()
        elif isinstance(d, int) or str(d).isdigit():
            ds = str(int(d))
            signal_date = date(int(ds[:4]), int(ds[4:6]), int(ds[6:8]))
        else:
            signal_date = d
        rows.append(
            (
                str(uuid.uuid4()),
                row["symbol"],
                signal_date,
                "equity",
                row["feature_name"],
                int(row["period"]),
                float(row["zscore_value"]),
                float(row["threshold"]),
                row["direction"],
                MARKET_FACTOR_SET_ID,
                "tdx",
                None,
                signal_date,
            )
        )
    repository.upsert_candidate_event_rows(rows)
    log.info("Persisted %d candidate events", len(rows))
    return len(rows)


def load_candidate_events(
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    status: Optional[str] = None,
) -> pd.DataFrame:
    return repository.read_candidate_events(
        start_date=start_date, end_date=end_date, status=status
    )
