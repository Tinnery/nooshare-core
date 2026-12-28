"""RunPackage Producer：把一次 v2 回测的完整产物组装为 RunPackage。

RunPackage 是跨仓契约（消费方 nooshare 产品层，校验器 backend/app/runpackage.py）：
- schema_version = 1
- run（实验元信息）+ signals（策略信号）+ backtest_result（引擎产物）
- 禁止夹带 OHLCV 行情（行情留在上游，按 canonical_id + 日期区间按需取）

引用完整性由 self_check 保证出仓质量：Order→Signal、Fill→Order、
TradeFillAllocation→Trade/Fill 的每条引用都必须可解析。
v0.4 新增交易链关联一致性：Trade→Signal、ExitEvent→Trade、
Order→Trade/ExitEvent、Fill→Trade/ExitEvent。
v0.6 新增重复 ID 显式检测（不得被 Set 静默吸收）+ G2 产物支持。
"""
from __future__ import annotations

from collections import Counter
from typing import Any

from nooshare_core.backtest.domain.models import BacktestResult

SCHEMA_VERSION = 1


def build_run_package(
    run_id: str,
    result: BacktestResult,
    signals: list[dict],
    *,
    experiment_id: str | None = None,
    variant_id: str | None = None,
    strategy_commit: str | None = None,
    backtest_commit: str | None = None,
    data_version: str | None = None,
    exit_events: list[dict] | None = None,
    g2_exit_audit: list[dict] | None = None,
    input_manifest: dict | None = None,
) -> dict[str, Any]:
    """组装 RunPackage dict。

    Args:
        run_id: 与 result.metadata.run_id 一致的运行 ID（UUID）。
        result: 引擎产出的 BacktestResult（schema v2）。
        signals: 完整信号记录（run_backtest_v2.collect_signals 产出）。
        experiment_id / variant_id: 持久化层生成的实验/变体 UUID（可为 None）。
        strategy_commit / backtest_commit / data_version: 版本溯源信息。
        exit_events: 决策层退出事件（STOP_LOSS/TAKE_PROFIT），供消费端
            还原策略层退出语义（引擎 Trade 只表达执行事实 TARGET_WEIGHT）。
        g2_exit_audit: G2 策略侧分钟退出审计轨（G2MinuteRun.exit_audit）。
        input_manifest: 输入文件 SHA-256 清单（minute_csv/daily_csv/trigger_csv）。

    Returns:
        RunPackage dict（不含 OHLCV）。
    """
    if run_id != result.metadata.run_id:
        raise ValueError(
            f"run_id 不一致: 传入 {run_id} != engine metadata {result.metadata.run_id}"
        )

    package: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run": {
            "run_id": run_id,
            "experiment_id": experiment_id,
            "variant_id": variant_id,
            "strategy_commit": strategy_commit,
            "backtest_commit": backtest_commit,
            "data_version": data_version or result.metadata.data_version,
            "input_manifest": input_manifest,
        },
        "signals": list(signals),
        "backtest_result": result.to_dict(),
    }
    if exit_events:
        # 决策层退出语义作为 run 级注解（不属于引擎结果，不进 backtest_result）
        package["run"]["exit_events"] = list(exit_events)
    if g2_exit_audit:
        # G2 策略侧分钟退出审计轨（独立于引擎 exit_events）
        package["g2_exit_audit"] = list(g2_exit_audit)

    # V0.5 Phase E: 明确披露执行成本假设与公司行为支持边界。
    # 固定费率不是历史真实券商成本 PIT；E16 公司行为现金/零碎股仍 BLOCKED。
    cfg = result.metadata.config
    package["run"]["cost_assumption"] = {
        "model": "fixed_rate_not_historical_pit",
        "commission_bp": cfg.get("commission_bp"),
        "stamp_duty_bp": cfg.get("stamp_bp"),
        "slippage_bp": cfg.get("slippage_bp"),
        "transfer_fee_bp": cfg.get("transfer_bp"),
        "min_commission": None,
        "unmodelled": ["最低佣金", "交易所经手费差异化历史", "公司行为现金与税费"],
    }
    package["run"]["execution_disclosure"] = {
        "fill_policy": result.metadata.fill_policy,
        "price_convention": cfg.get("price_convention", "raw_execution_raw_mark"),
        "corporate_action_support": "BLOCKED: E16 skipped; no dividend/fractional-share accounting",
        "identity_key": "exchange + canonical_id (复合身份)",
    }

    problems = self_check(package)
    if problems:
        raise ValueError("RunPackage 引用完整性自检失败: " + "; ".join(problems))
    return package


def build_g2_run_package(
    run_id: str,
    artifact_dict: dict,
    signals: list[dict],
    *,
    strategy_commit: str,
    backtest_commit: str,
    input_manifest: dict,
    experiment_id: str | None = None,
    variant_id: str | None = None,
) -> dict[str, Any]:
    """从 G2 artifact dict 构建 RunPackage。

    artifact_dict 是 G2MinuteRun.to_artifact_dict() 的输出，顶层无 backtest_result 包装。
    本函数将其适配为标准 RunPackage 格式（backtest_result = artifact_dict）。

    Args:
        run_id: 运行 ID（必须与 artifact_dict["metadata"]["run_id"] 一致）。
        artifact_dict: G2MinuteRun.to_artifact_dict() 输出。
        signals: 完整信号记录列表。
        strategy_commit: 策略仓 git commit SHA。
        backtest_commit: 回测引擎仓 git commit SHA。
        input_manifest: 输入文件 SHA-256 清单。
        experiment_id / variant_id: 实验/变体 UUID（可为 None）。

    Returns:
        RunPackage dict。
    """
    art_run_id = artifact_dict.get("metadata", {}).get("run_id")
    if art_run_id and run_id != art_run_id:
        raise ValueError(
            f"run_id 不一致: 传入 {run_id} != artifact metadata {art_run_id}"
        )

    g2_exit_audit = artifact_dict.get("g2_exit_audit") or None

    package: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run": {
            "run_id": run_id,
            "experiment_id": experiment_id,
            "variant_id": variant_id,
            "strategy_commit": strategy_commit,
            "backtest_commit": backtest_commit,
            "data_version": artifact_dict.get("metadata", {}).get("data_version"),
            "input_manifest": input_manifest,
        },
        "signals": list(signals),
        "backtest_result": artifact_dict,
    }
    if g2_exit_audit:
        package["g2_exit_audit"] = list(g2_exit_audit)

    # G2 成本披露（沿用引擎 config）
    cfg = artifact_dict.get("metadata", {}).get("config", {})
    package["run"]["cost_assumption"] = {
        "model": "fixed_rate_not_historical_pit",
        "commission_bp": cfg.get("commission_bp"),
        "stamp_duty_bp": cfg.get("stamp_bp"),
        "slippage_bp": cfg.get("slippage_bp"),
        "transfer_fee_bp": cfg.get("transfer_bp"),
        "min_commission": None,
        "unmodelled": ["最低佣金", "交易所经手费差异化历史", "公司行为现金与税费"],
    }
    package["run"]["execution_disclosure"] = {
        "fill_policy": artifact_dict.get("metadata", {}).get("fill_policy"),
        "price_convention": cfg.get("price_convention", "raw_execution_raw_mark"),
        "corporate_action_support": "BLOCKED: E16 skipped; no dividend/fractional-share accounting",
        "identity_key": "exchange + canonical_id (复合身份)",
    }

    problems = self_check(package)
    if problems:
        raise ValueError("RunPackage 引用完整性自检失败: " + "; ".join(problems))
    return package


def self_check(package: dict[str, Any]) -> list[str]:
    """出仓自检：引用完整性与基本结构。返回问题列表（空 = 通过）。

    这不是 nooshare 校验器的复制——消费端校验以 nooshare 为准；
    此处只保证 Producer 不发出明显破损的包。

    校验项（v0.6）：
    - 基本结构：schema_version、run_id 一致性
    - 重复 ID 检测（order_id / fill_id / trade_id / exit_event_id）
    - Order → Signal 引用
    - Fill → Order 引用
    - TradeFillAllocation → Trade/Fill 引用
    - Trade → Signal（initial_signal_id）
    - ExitEvent → Trade（trade_id）
    - Order → Trade（trade_id，非空时）
    - Order → ExitEvent（exit_event_id，非空时）
    - Fill → Trade（trade_id，非空时）
    - Fill → ExitEvent（exit_event_id，非空时）
    - Trade.initial_signal_id 必须匹配首笔 ENTRY Fill 对应 BUY Order 的 signal_id（存在时）
    - 每个 SELL Order 必须携带 Trade ID
    - OHLCV 数据禁止
    """
    problems: list[str] = []
    br = package.get("backtest_result") or {}
    run = package.get("run") or {}

    # ── 基本结构 ──
    if package.get("schema_version") != SCHEMA_VERSION:
        problems.append(f"schema_version 必须为 {SCHEMA_VERSION}")
    if run.get("run_id") != br.get("metadata", {}).get("run_id"):
        problems.append("run.run_id 与 backtest_result.metadata.run_id 不一致")

    # ── 重复 ID 检测（v0.6：不得被 Set 静默吸收） ──
    order_id_list = [o.get("order_id") for o in br.get("orders") or [] if o.get("order_id")]
    if len(order_id_list) != len(set(order_id_list)):
        dups = [oid for oid, cnt in Counter(order_id_list).items() if cnt > 1]
        problems.append(f"DUPLICATE_ORDER_ID: {dups[:5]}")

    fill_id_list = [f.get("fill_id") for f in br.get("fills") or [] if f.get("fill_id")]
    if len(fill_id_list) != len(set(fill_id_list)):
        dups = [fid for fid, cnt in Counter(fill_id_list).items() if cnt > 1]
        problems.append(f"DUPLICATE_FILL_ID: {dups[:5]}")

    trade_id_list = [t.get("trade_id") for t in br.get("trades") or [] if t.get("trade_id")]
    if len(trade_id_list) != len(set(trade_id_list)):
        dups = [tid for tid, cnt in Counter(trade_id_list).items() if cnt > 1]
        problems.append(f"DUPLICATE_TRADE_ID: {dups[:5]}")

    # exit_event_id 重复检测（合并 run 级和 br 级）
    exit_event_id_list: list[str] = []
    for ee in (run.get("exit_events") or []):
        eid = ee.get("exit_event_id")
        if eid:
            exit_event_id_list.append(eid)
    for ee in (br.get("exit_events") or []):
        eid = ee.get("exit_event_id")
        if eid:
            exit_event_id_list.append(eid)
    if len(exit_event_id_list) != len(set(exit_event_id_list)):
        dups = [eid for eid, cnt in Counter(exit_event_id_list).items() if cnt > 1]
        problems.append(f"DUPLICATE_EXIT_EVENT_ID: {dups[:5]}")

    # signal_id 重复检测（v0.7: 五类身份唯一性完整覆盖）
    signal_id_list = [
        s.get('signal_id')
        for s in package.get('signals') or []
        if s.get('signal_id')
    ]
    if len(signal_id_list) != len(set(signal_id_list)):
        dups = [sid for sid, cnt in Counter(signal_id_list).items() if cnt > 1]
        problems.append(f'DUPLICATE_SIGNAL_ID: {dups[:5]}')

    # ── 收集各实体 ID 集合 ──
    signal_ids = {s.get("signal_id") for s in package.get("signals") or []}
    order_ids = {o.get("order_id") for o in br.get("orders") or []}
    fill_ids = {f.get("fill_id") for f in br.get("fills") or []}
    trade_ids = {t.get("trade_id") for t in br.get("trades") or []}
    orders_by_id = {
        o.get("order_id"): o
        for o in br.get("orders") or []
        if o.get("order_id")
    }
    fills_by_id = {
        f.get("fill_id"): f
        for f in br.get("fills") or []
        if f.get("fill_id")
    }

    # exit_events 可能存在于 run（决策层注解）或 backtest_result（引擎产物）
    exit_events_run = run.get("exit_events") or []
    exit_events_br = br.get("exit_events") or []
    exit_event_ids: set[str] = set()
    for ee in exit_events_run:
        eid = ee.get("exit_event_id")
        if eid:
            exit_event_ids.add(eid)
    for ee in exit_events_br:
        eid = ee.get("exit_event_id")
        if eid:
            exit_event_ids.add(eid)

    # ── Order → Signal ──
    for o in br.get("orders") or []:
        sid = o.get("signal_id")
        if sid and sid not in signal_ids:
            problems.append(f"order {o.get('order_id')} 引用不存在的 signal {sid}")

    # ── Fill → Order ──
    for f in br.get("fills") or []:
        oid = f.get("order_id")
        if oid and oid not in order_ids:
            problems.append(f"fill {f.get('fill_id')} 引用不存在的 order {oid}")

    # ── TradeFillAllocation → Trade/Fill ──
    for a in br.get("trade_fill_allocations") or []:
        if a.get("trade_id") not in trade_ids:
            problems.append(f"allocation 引用不存在的 trade {a.get('trade_id')}")
        if a.get("fill_id") not in fill_ids:
            problems.append(f"allocation 引用不存在的 fill {a.get('fill_id')}")

    # ── v0.4 新增：交易链关联一致性 ──

    # 1. Trade → Signal：每个 trade 的 initial_signal_id 必须引用存在的 signal
    for t in br.get("trades") or []:
        sid = t.get("initial_signal_id")
        if sid and sid not in signal_ids:
            problems.append(
                f"trade {t.get('trade_id')} 引用不存在的 signal {sid}"
            )

    # 1a. Derive initial_signal_id from the earliest ENTRY Fill by timestamp.
    # G2 minute-level data may have multiple ENTRY fills on the same date;
    # use timestamp (not just date) to determine chronological order.
    entries_by_trade: dict[str, list[tuple[str, str, str]]] = {}
    seen_entry_fills: dict[str, set[str]] = {}
    for allocation in br.get("trade_fill_allocations") or []:
        trade_id = allocation.get("trade_id")
        role = str(allocation.get("allocation_role") or "").upper()
        fill_id = allocation.get("fill_id")
        if not trade_id or role != "ENTRY" or not fill_id:
            continue
        if fill_id in seen_entry_fills.setdefault(trade_id, set()):
            continue
        seen_entry_fills[trade_id].add(fill_id)

        fill = fills_by_id.get(fill_id)
        if not fill:
            continue

        # Use timestamp for ordering (falls back to date if timestamp missing)
        fill_timestamp = fill.get("timestamp") or ""
        if not fill_timestamp:
            try:
                fill_timestamp = str(int(fill["date"]))
            except (KeyError, TypeError, ValueError):
                problems.append(
                    f"trade {trade_id} ENTRY fill {fill_id} 缺少有效成交时间戳或日期"
                )
                continue

        order_id = fill.get("order_id")
        order = orders_by_id.get(order_id)
        if not order:
            continue
        if str(order.get("side") or "").upper() != "BUY":
            problems.append(
                f"trade {trade_id} ENTRY fill {fill_id} 未关联 BUY Order"
            )
            continue
        entries_by_trade.setdefault(trade_id, []).append(
            (fill_timestamp, fill_id, str(order.get("signal_id") or ""))
        )

    for t in br.get("trades") or []:
        trade_id = t.get("trade_id")
        entries = entries_by_trade.get(trade_id) or []
        if not entries:
            continue
        # Sort by timestamp and take the earliest
        entries_sorted = sorted(entries, key=lambda x: x[0])
        expected_signal_id = entries_sorted[0][2]
        actual_signal_id = str(t.get("initial_signal_id") or "")
        if actual_signal_id != expected_signal_id:
            problems.append(
                f"trade {trade_id} initial_signal_id 与最早 ENTRY Fill 的 BUY Order signal_id 不一致"
            )

    # 2. ExitEvent → Trade：每个 exit_event 的 trade_id 必须引用存在的 trade
    for ee in exit_events_run:
        tid = ee.get("trade_id")
        if tid and tid not in trade_ids:
            problems.append(
                f"exit_event {ee.get('exit_event_id')} 引用不存在的 trade {tid}"
            )
    for ee in exit_events_br:
        tid = ee.get("trade_id")
        if tid and tid not in trade_ids:
            problems.append(
                f"exit_event {ee.get('exit_event_id')} 引用不存在的 trade {tid}"
            )

    # 3. Order → Trade：非空 trade_id 必须引用存在的 trade；SELL 必须有 trade_id
    for o in br.get("orders") or []:
        tid = o.get("trade_id")
        if str(o.get("side") or "").upper() == "SELL" and not tid:
            problems.append(f"sell order {o.get('order_id')} 缺少 trade_id")
        if tid and tid not in trade_ids:
            problems.append(
                f"order {o.get('order_id')} 引用不存在的 trade {tid}"
            )

    # 4. Order → ExitEvent：每个 order 的 exit_event_id（非空时）必须引用存在的 exit_event
    for o in br.get("orders") or []:
        eid = o.get("exit_event_id")
        if eid and eid not in exit_event_ids:
            problems.append(
                f"order {o.get('order_id')} 引用不存在的 exit_event {eid}"
            )

    # 5. Fill → Trade：每个 fill 的 trade_id（非空时）必须引用存在的 trade
    for f in br.get("fills") or []:
        tid = f.get("trade_id")
        if tid and tid not in trade_ids:
            problems.append(
                f"fill {f.get('fill_id')} 引用不存在的 trade {tid}"
            )

    # 6. Fill → ExitEvent：每个 fill 的 exit_event_id（非空时）必须引用存在的 exit_event
    for f in br.get("fills") or []:
        eid = f.get("exit_event_id")
        if eid and eid not in exit_event_ids:
            problems.append(
                f"fill {f.get('fill_id')} 引用不存在的 exit_event {eid}"
            )

    # ── OHLCV 禁止 ──
    for key in ("bars", "kline", "ohlcv", "kline_data"):
        if key in package or key in br:
            problems.append(f"RunPackage 禁止携带行情数据字段 {key}")
    return problems
