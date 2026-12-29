"""One-time backfill for iwen.limit_up (问财涨停数据).

数据供应裁决（2026-12-29）：一次性回补，非持续生产。缺口窗口：
  G1 2022-01-03..2022-12-30（约 242 交易日）
  G2 2024-09-09 / 2024-12-05 / 2025-05-26（3 天）
  G3 2026-01-02..2026-11-10（约 215 交易日）

输入是人工从问财（iwencai）导出的 limit_up JSONL 文件；问财查询客户端不存在于
任何仓库，采集步骤是外部依赖，本脚本只负责解析、校验和回补写入。

Usage:
    # 只读：列出缺口交易日
    .venv/bin/python scripts/backfill_iwen_limit_up.py gaps

    # 试运行：解析 JSONL，对照缺口校验，不写库
    .venv/bin/python scripts/backfill_iwen_limit_up.py plan --jsonl /path/to/limit_up.jsonl

    # 实际写入 primary（需显式授权环境变量）
    NOOSHARE_PRIMARY_WRITE_AUTHORIZED=1 \
      .venv/bin/python scripts/backfill_iwen_limit_up.py apply --jsonl /path/to/limit_up.jsonl

选项 --db / --user / --host 与 lu01_run.py 一致（默认 host=/tmp socket）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date
from pathlib import Path

import psycopg2
import psycopg2.extras

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

RESEARCH_START = date(2022, 1, 3)
RESEARCH_END = date(2026, 11, 10)

WRITE_GATE = "NOOSHARE_PRIMARY_WRITE_AUTHORIZED"

COLUMNS = [
    "stock_code",
    "trade_date",
    "stock_name",
    "latest_price",
    "change_pct",
    "limit_up_status",
    "limit_up_type",
    "limit_up_seal_amount",
    "limit_up_seal_volume",
    "first_limit_up_time",
    "final_limit_up_time",
    "continuous_days",
    "limit_up_open_count",
    "limit_up_reason",
    "days_boards",
    "market_type",
    "circulating_market_cap",
    "seal_vol_ratio",
    "seal_cap_ratio",
    "limit_up_detail",
]


def connect(db: str, user: str, host: str, readonly: bool):
    conn = psycopg2.connect(dbname=db, user=user, host=host)
    conn.set_session(readonly=readonly, autocommit=True)
    return conn


def trading_days(conn, start: date, end: date) -> list[date]:
    with conn.cursor() as cur:
        cur.execute(
            "select trade_date from market.trading_calendar "
            "where is_trading_day and trade_date between %s and %s order by 1",
            (start, end),
        )
        return [r[0] for r in cur.fetchall()]


def covered_days(conn) -> set[date]:
    try:
        with conn.cursor() as cur:
            cur.execute("select distinct trade_date from iwen.limit_up")
            return {r[0] for r in cur.fetchall()}
    except psycopg2.errors.UndefinedTable:
        conn.rollback()
        return set()


def gaps(conn, start: date, end: date) -> list[date]:
    have = covered_days(conn)
    return [d for d in trading_days(conn, start, end) if d not in have]


def _extract_trade_date(question: str) -> str:
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", question)
    if not m:
        return ""
    y, mo, d = m.groups()
    return f"{y}-{int(mo):02d}-{int(d):02d}"


def _to_float(val, default=None):
    if val is None or val in ("", "-"):
        return default
    if isinstance(val, str) and "%" in val:
        val = val.replace("%", "")
    try:
        return float(val)
    except ValueError:
        return default


def _to_int(val, default=None):
    if val is None or val == "":
        return default
    try:
        return int(float(val))
    except ValueError:
        return default


def parse_record(record: dict) -> list[dict]:
    question = record.get("params", {}).get("question", "")
    trade_date = _extract_trade_date(question)
    if not trade_date:
        return []
    suffix = trade_date.replace("-", "")
    out: list[dict] = []
    try:
        answers = record["data"]["data"]["answer"]
    except (KeyError, TypeError):
        return []
    for ans in answers or []:
        for txt in ans.get("txt", []):
            for comp in txt.get("content", {}).get("components", []):
                for item in comp.get("data", {}).get("datas", []):
                    code = item.get("股票代码") or item.get("code", "")
                    if not code:
                        continue
                    code = code.split(".")[0] if "." in code else code
                    out.append(
                        {
                            "stock_code": code,
                            "trade_date": trade_date,
                            "stock_name": item.get("股票简称", ""),
                            "latest_price": _to_float(item.get("最新价")),
                            "change_pct": _to_float(item.get("最新涨跌幅")),
                            "limit_up_status": item.get(f"涨停[{suffix}]", ""),
                            "limit_up_type": item.get(f"涨停类型[{suffix}]", ""),
                            "limit_up_seal_amount": _to_float(item.get(f"涨停封单额[{suffix}]")),
                            "limit_up_seal_volume": _to_float(item.get(f"涨停封单量[{suffix}]")),
                            "first_limit_up_time": item.get(f"首次涨停时间[{suffix}]", ""),
                            "final_limit_up_time": item.get(f"最终涨停时间[{suffix}]", ""),
                            "continuous_days": _to_int(item.get(f"连续涨停天数[{suffix}]")),
                            "limit_up_open_count": _to_int(item.get(f"涨停开板次数[{suffix}]")),
                            "limit_up_reason": item.get(f"涨停原因类别[{suffix}]", ""),
                            "days_boards": item.get(f"几天几板[{suffix}]", ""),
                            "market_type": item.get("股票市场类型", ""),
                            "circulating_market_cap": _to_float(
                                item.get(f"a股市值(不含限售股)[{suffix}]")
                            ),
                            "seal_vol_ratio": _to_float(item.get(f"涨停封单量占成交量比[{suffix}]")),
                            "seal_cap_ratio": _to_float(item.get(f"涨停封单量占流通a股比[{suffix}]")),
                            "limit_up_detail": item.get(f"涨停明细数据[{suffix}]", ""),
                        }
                    )
    return out


def parse_jsonl(path: Path) -> tuple[list[dict], int]:
    rows: list[dict] = []
    skipped = 0
    with path.open(encoding="utf-8") as f:
        for line_no, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                print(f"  line {line_no}: JSON decode error, skipped")
                skipped += 1
                continue
            parsed = parse_record(record)
            if not parsed:
                skipped += 1
            rows.extend(parsed)
    return rows, skipped


def upsert(conn, rows: list[dict], batch_size: int = 1000) -> int:
    placeholders = ", ".join(["%s"] * len(COLUMNS))
    col_names = ", ".join(COLUMNS)
    update_cols = [c for c in COLUMNS if c not in ("stock_code", "trade_date")]
    update_clause = ", ".join(f"{c} = EXCLUDED.{c}" for c in update_cols)
    sql = (
        f"INSERT INTO iwen.limit_up ({col_names}) VALUES ({placeholders}) "
        f"ON CONFLICT (stock_code, trade_date) DO UPDATE SET {update_clause}, refreshed_at = NOW()"
    )
    total = 0
    with conn.cursor() as cur:
        for i in range(0, len(rows), batch_size):
            batch = [tuple(r.get(c) for c in COLUMNS) for r in rows[i : i + batch_size]]
            psycopg2.extras.execute_batch(cur, sql, batch)
            total += len(batch)
    return total


def summarize_dates(rows: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["trade_date"]] = counts.get(r["trade_date"], 0) + 1
    return counts


def check_rows_against_gaps(rows: list[dict], gap_set: set[date]) -> tuple[list[dict], list[str]]:
    ok: list[dict] = []
    stray: list[str] = []
    for r in rows:
        d = date.fromisoformat(r["trade_date"])
        if d in gap_set:
            ok.append(r)
        else:
            stray.append(r["trade_date"])
    return ok, sorted(set(stray))


def fmt_days(days: list[date]) -> str:
    if not days:
        return "(none)"
    parts = []
    start = prev = days[0]
    for d in days[1:]:
        # 交易日区间压缩仅按日历相邻近似展示，逐日列表在 --verbose 中给出
        if (d - prev).days > 7:
            parts.append(f"{start}..{prev}" if start != prev else f"{start}")
            start = d
        prev = d
    parts.append(f"{start}..{prev}" if start != prev else f"{start}")
    return ", ".join(parts) + f"  ({len(days)} 个交易日)"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["gaps", "plan", "apply"])
    ap.add_argument("--jsonl", type=Path, help="问财导出 limit_up JSONL 文件")
    ap.add_argument("--db", default="nooshare")
    ap.add_argument("--user", default=os.environ.get("USER", "travis"))
    ap.add_argument("--host", default=os.environ.get("BACKFILL_HOST", "/tmp"))
    ap.add_argument("--start", type=date.fromisoformat, default=RESEARCH_START)
    ap.add_argument("--end", type=date.fromisoformat, default=RESEARCH_END)
    ap.add_argument("--verbose", action="store_true", help="逐日列出缺口")
    args = ap.parse_args()

    if args.db != "nooshare":
        print(f"拒绝执行：本脚本只允许写 primary 库 nooshare，收到 --db={args.db}")
        return 2

    ro = connect(args.db, args.user, args.host, readonly=True)
    try:
        gap_list = gaps(ro, args.start, args.end)
    finally:
        ro.close()
    gap_set = set(gap_list)

    print(f"研究窗口 {args.start}..{args.end}")
    print(f"缺口交易日: {fmt_days(gap_list)}")
    if args.verbose:
        for d in gap_list:
            print(f"  {d}")

    if args.mode == "gaps":
        return 0

    if args.jsonl is None:
        print("需要 --jsonl 指定问财导出文件（采集为外部步骤，本仓库无问财 API 客户端）")
        return 2
    if not args.jsonl.exists():
        print(f"文件不存在: {args.jsonl}")
        return 2

    rows, skipped = parse_jsonl(args.jsonl)
    counts = summarize_dates(rows)
    print(f"解析: {len(rows)} 行 / {len(counts)} 个交易日（跳过 {skipped} 条无法解析的记录）")
    for d in sorted(counts):
        mark = "∈缺口" if date.fromisoformat(d) in gap_set else "∉缺口"
        print(f"  {d}: {counts[d]} 行  {mark}")

    ok_rows, stray_dates = check_rows_against_gaps(rows, gap_set)
    if stray_dates:
        print(f"警告: {len(stray_dates)} 个日期不在缺口集合中，将被排除: {', '.join(stray_dates)}")
    print(f"可回补: {len(ok_rows)} 行")

    still_missing = sorted({d for d in gap_list if d.isoformat() not in counts})
    if still_missing:
        print(f"回补后仍缺失: {fmt_days(still_missing)}")

    if args.mode == "plan":
        print("plan 模式：未写入。确认后用 apply + 授权环境变量执行。")
        return 0

    if os.environ.get(WRITE_GATE) != "1":
        print(f"拒绝写入 primary：需要环境变量 {WRITE_GATE}=1")
        return 2
    if not ok_rows:
        print("没有可写入的缺口行。")
        return 0

    rw = connect(args.db, args.user, args.host, readonly=False)
    try:
        n = upsert(rw, ok_rows)
    finally:
        rw.close()
    print(f"已 upsert {n} 行。")

    ro = connect(args.db, args.user, args.host, readonly=True)
    try:
        remaining = gaps(ro, args.start, args.end)
    finally:
        ro.close()
    print(f"回补后剩余缺口: {fmt_days(remaining)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
