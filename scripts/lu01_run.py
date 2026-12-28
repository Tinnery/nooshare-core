"""LU-01 runner: read-only extraction from the primary database, then the pure pipeline.

Usage: .venv/bin/python scripts/lu01_run.py [--out DIR] [--db nooshare] [--user travis]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import psycopg2

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nooshare_core.strategy.experiments.limitup_lu01 import lu01  # noqa: E402

BAR_START, BAR_END = date(2022, 10, 1), date(2026, 1, 31)
PREFIX_EXCHANGE = {"00": "sz", "30": "sz", "60": "sh", "68": "sh"}


def extract(db: str, user: str) -> dict:
    conn = psycopg2.connect(dbname=db, user=user, host=os.environ.get("LU01_HOST", "/tmp"))
    conn.set_session(readonly=True, autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                select stock_code, stock_name, trade_date, limit_up_seal_amount, limit_up_seal_volume,
                       limit_up_open_count, continuous_days, first_limit_up_time, circulating_market_cap,
                       change_pct, seal_vol_ratio, seal_cap_ratio
                from iwen.limit_up order by trade_date, stock_code
                """
            )
            limit_up = pd.DataFrame(cur.fetchall(), columns=[d[0] for d in cur.description])

            cur.execute("select listing_id, exchange_code, symbol_code from market.listing")
            listing = pd.DataFrame(cur.fetchall(), columns=["listing_id", "exchange_code", "symbol_code"])

            cur.execute(
                "select trade_date from market.trading_calendar where is_trading_day and trade_date between %s and %s order by 1",
                (BAR_START, BAR_END),
            )
            cal_df = pd.DataFrame(cur.fetchall(), columns=["trade_date"])

            key = {(e, s): lid for lid, e, s in listing[["listing_id", "exchange_code", "symbol_code"]].itertuples(index=False)}
            code_to_listing = {
                c: key[(PREFIX_EXCHANGE[c[:2]], c)]
                for c in limit_up["stock_code"].unique()
                if (PREFIX_EXCHANGE.get(c[:2]), c) in key
            }

            cur.execute(
                """
                select listing_id, trade_date, open_price, close_price, volume_quantity, turnover_amount
                from market.daily_bar
                where trade_date between %s and %s and listing_id = any(%s::uuid[])
                """,
                (BAR_START, BAR_END, list(code_to_listing.values())),
            )
            bars_raw = pd.DataFrame(
                cur.fetchall(), columns=["listing_id", "trade_date", "open", "close", "volume", "amount"]
            )

            cur.execute(
                """
                with b as (
                  select trade_date, close_price, turnover_amount,
                         lag(close_price) over (partition by listing_id order by trade_date) as prev_close,
                         percent_rank() over (partition by trade_date order by turnover_amount desc) as pr
                  from market.daily_bar
                  where trade_date between %s and %s
                )
                select trade_date,
                       count(prev_close) as n,
                       sum((close_price > prev_close)::int) as up_count,
                       sum(close_price / prev_close - 1) filter (where prev_close > 0) as sum_ret,
                       sum((close_price / prev_close - 1)^2) filter (where prev_close > 0) as sum_ret2,
                       sum(turnover_amount) as sum_amount,
                       sum(case when pr < 0.05 then turnover_amount else 0 end) as top5_amount
                from b group by trade_date order by trade_date
                """,
                (BAR_START, BAR_END),
            )
            market = pd.DataFrame(
                cur.fetchall(), columns=["trade_date", "n", "up_count", "sum_ret", "sum_ret2", "sum_amount", "top5_amount"]
            )
            cur.execute(
                """
                select trade_date, percentile_cont(0.95) within group (order by turnover_amount) as p95_amount
                from market.daily_bar where trade_date between %s and %s group by trade_date
                """,
                (BAR_START, BAR_END),
            )
            p95 = pd.DataFrame(cur.fetchall(), columns=["trade_date", "p95_amount"])
            market = market.merge(p95, on="trade_date", how="left")
    finally:
        conn.close()
    return {"limit_up": limit_up, "bars_raw": bars_raw, "cal_df": cal_df, "market": market, "code_to_listing": code_to_listing}


def build_bar_arrays(bars_raw: pd.DataFrame, listing_to_code: dict, cal: list[date], cal_pos: dict[date, int]) -> dict:
    n = len(cal)
    b = bars_raw.copy()
    b["stock_code"] = b["listing_id"].map(listing_to_code)
    b["pos"] = b["trade_date"].map(cal_pos)
    out: dict[str, dict[str, np.ndarray]] = {}
    for code, g in b.groupby("stock_code"):
        arrs = {k: np.zeros(n) for k in ("has", "open", "close", "volume", "amount")}
        arrs["open"].fill(np.nan)
        arrs["close"].fill(np.nan)
        p = g["pos"].to_numpy(dtype=int)
        arrs["has"][p] = 1
        arrs["open"][p] = g["open"].to_numpy(dtype=float)
        arrs["close"][p] = g["close"].to_numpy(dtype=float)
        arrs["volume"][p] = g["volume"].to_numpy(dtype=float)
        arrs["amount"][p] = g["amount"].to_numpy(dtype=float)
        out[code] = arrs
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/opencode/lu01_out")
    ap.add_argument("--db", default=os.environ.get("LU01_DB", "nooshare"))
    ap.add_argument("--user", default=os.environ.get("LU01_USER", "travis"))
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    cfg = lu01.Lu01Config()
    manifest = lu01.Manifest()
    data = extract(args.db, args.user)

    cal = sorted(d.date() if isinstance(d, datetime) else d for d in data["cal_df"]["trade_date"])
    cal_pos = {d: i for i, d in enumerate(cal)}
    bars = build_bar_arrays(data["bars_raw"], {v: k for k, v in data["code_to_listing"].items()}, cal, cal_pos)
    manifest.add("codes_mapped_to_listing", len(data["code_to_listing"]))
    manifest.add("codes_unmapped", int(data["limit_up"]["stock_code"].nunique() - len(data["code_to_listing"])))

    df = lu01.build_samples(data["limit_up"], bars, cal, cal_pos, cfg, manifest)
    df = lu01.add_b1a(df, data["limit_up"], cal_pos)
    df = lu01.add_b1b(df, bars, cfg)
    df = lu01.add_b2(df, data["limit_up"], bars, data["market"], cal)
    df = lu01.assign_segments(df, cal, cfg, manifest)
    df = lu01.complete_cases(df, manifest)

    res = lu01.run(df, cal, cfg)
    res["manifest"] = manifest.counts
    res["config"] = {k: ([str(x) for x in v] if isinstance(v, tuple) else str(v)) for k, v in cfg.__dict__.items()}
    (out / "results.json").write_text(json.dumps(res, indent=2, ensure_ascii=False, default=str))
    df.to_csv(out / "samples.csv", index=False)
    print(json.dumps({k: v for k, v in res.items() if k not in ("fits", "config")}, indent=2, ensure_ascii=False, default=str))
    print("fits:", json.dumps(res["fits"], indent=2, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
