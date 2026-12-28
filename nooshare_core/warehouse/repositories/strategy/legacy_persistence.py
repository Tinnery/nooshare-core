"""PostgreSQL persistence for frozen legacy RunPackage artifacts."""

from __future__ import annotations

import json
import logging
from datetime import date as date_cls
from typing import Any

from nooshare_core.warehouse.database.legacy_strategy import get_connection

log = logging.getLogger(__name__)


def _d(v: int | str | None) -> date_cls | None:
    """int YYYYMMDD / str → PostgreSQL DATE 参数。"""
    if v is None or v == "":
        return None
    s = str(v)
    return date_cls(int(s[:4]), int(s[4:6]), int(s[6:8]))


def _u(v: str | None) -> str | None:
    """事件 ID 字符串 → UUID 参数（空串转 NULL）。"""
    return v if v else None


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def persist_run_package(
    package: dict,
    *,
    experiment_key: str,
    variant_key: str,
    config_sha256: str,
    universe_sha256: str,
    params: dict,
    input_manifest: dict,
    universe_members: list[tuple[str, str]],
    universe_rule: dict,
    start_date: int,
    end_date: int,
    warmup_start_date: int | None = None,
    strategy_commit: str | None = None,
    backtest_commit: str | None = None,
) -> dict:
    """把一次运行的 RunPackage 持久化到 strategy_lab（单事务）。

    Args:
        package: build_run_package 产出（含 run/signals/backtest_result）。
        params: 策略参数（variant config）。
        input_manifest: 数据来源与覆盖范围（写入 experiment_run.input_manifest）。
        universe_members: 本次回测实际使用的标的 [(exchange, canonical_id), ...]。
        universe_rule: 股票池规则（写入 universe_snapshot.universe_rule）。
        start_date / end_date: 回测窗口（universe_snapshot 边界）。
        warmup_start_date: 指标预热起点（<= start_date；缺省时等于 start_date）。
        strategy_commit: nooshare-strategy 仓库的 Git SHA（真实提交哈希）。
        backtest_commit: nooshare-backtest 仓库的 Git SHA（真实提交哈希）。

    Returns:
        {experiment_id, variant_id, run_id, universe_id}（写入的标识）。

    Raises:
        RuntimeError: 当 run_id 已存在时（重复持久化视为错误）。
    """
    run_id = package["run"]["run_id"]
    warmup = start_date if warmup_start_date is None else warmup_start_date
    br = package["backtest_result"]
    signals = package["signals"]
    orders = br["orders"]
    fills = br["fills"]
    trades = br["trades"]
    allocations = br["trade_fill_allocations"]
    equity = br["equity_curve"]
    metrics = br["metrics"]
    # exit_events 可能存在于 run（决策层注解）或 backtest_result（引擎产物）
    # 优先从 backtest_result 读取（v0.4+ 引擎直接输出）
    exits = (
        br.get("exit_events")
        or package.get("run", {}).get("exit_events")
        or []
    )


    with get_connection() as conn:
        cur = conn.cursor()

        # ── Step 1: experiment（按 experiment_key upsert，取 id）────────────────
        cur.execute(
            "INSERT INTO strategy_lab.experiment (experiment_id, experiment_key, name, description) "
            "VALUES (gen_random_uuid(), %s, %s, %s) "
            "ON CONFLICT (experiment_key) DO NOTHING",
            (experiment_key, "Z-Score 统一回测（v2）",
             "generate_triggers 决策层 + nooshare-backtest 唯一执行内核"),
        )
        cur.execute(
            "SELECT experiment_id FROM strategy_lab.experiment WHERE experiment_key = %s",
            (experiment_key,),
        )
        experiment_id = cur.fetchone()[0]

        # ── Step 2: variant（按 config_sha256 幂等，取 id）──────────────────────
        cur.execute(
            "INSERT INTO strategy_lab.experiment_variant "
            "(variant_id, experiment_id, variant_key, config, config_sha256) "
            "VALUES (gen_random_uuid(), %s, %s, %s, %s) "
            "ON CONFLICT (experiment_id, config_sha256) DO NOTHING",
            (experiment_id, variant_key, json.dumps(params, ensure_ascii=False), config_sha256),
        )
        cur.execute(
            "SELECT variant_id FROM strategy_lab.experiment_variant "
            "WHERE experiment_id = %s AND config_sha256 = %s",
            (experiment_id, config_sha256),
        )
        variant_id = cur.fetchone()[0]

        # ── Step 3: universe（按 sha256 幂等复用）───────────────────────────────
        cur.execute(
            "SELECT universe_id FROM strategy_lab.universe_snapshot WHERE universe_sha256 = %s",
            (universe_sha256,),
        )
        row = cur.fetchone()
        if row:
            universe_id = row[0]
        else:
            universe_id = None  # 占位，下面 INSERT 后取回
        if universe_id is None:
            cur.execute(
                "INSERT INTO strategy_lab.universe_snapshot "
                "(universe_id, name, start_date, end_date, warmup_start_date, "
                " universe_mode, universe_rule, universe_sha256, member_count) "
                "VALUES (gen_random_uuid(), %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (universe_sha256) DO NOTHING RETURNING universe_id",
                (f"zscore-v2@{start_date}-{end_date}", _d(start_date), _d(end_date),
                 _d(warmup), "explicit_list",
                 json.dumps(universe_rule, ensure_ascii=False), universe_sha256,
                 len(universe_members)),
            )
            result = cur.fetchone()
            if result:
                universe_id = result[0]
            else:
                # 并发冲突：另一事务已插入，重新查询
                cur.execute(
                    "SELECT universe_id FROM strategy_lab.universe_snapshot WHERE universe_sha256 = %s",
                    (universe_sha256,),
                )
                universe_id = cur.fetchone()[0]
            cur.executemany(
                "INSERT INTO strategy_lab.universe_member "
                "(universe_id, exchange, canonical_id) VALUES (%s, %s, %s) "
                "ON CONFLICT (universe_id, exchange, canonical_id) DO NOTHING",
                [(universe_id, ex, cid) for ex, cid in sorted(set(universe_members))],
            )

        # ── Step 4: run_id 冲突检查（INSERT-only，重复持久化视为错误）─────────────
        cur.execute(
            "SELECT 1 FROM strategy_lab.experiment_run WHERE run_id = %s", (run_id,)
        )
        if cur.fetchone() is not None:
            raise RuntimeError(f"run {run_id} 已存在，重复持久化被拒绝")

        # ── Step 5: experiment_run INSERT ─────────────────────────────────────────
        # execution_policy 仅含引擎配置（不含 backtest_commit）
        execution_policy = {
            "fill_policy": br["metadata"].get("fill_policy"),
            "engine_version": br["metadata"].get("engine_version"),
            "engine_config": br["metadata"].get("config"),
        }
        cur.execute(
            "INSERT INTO strategy_lab.experiment_run "
            "(run_id, experiment_id, variant_key, config, status, "
            " started_at, finished_at, variant_id, input_manifest, execution_policy, "
            " strategy_commit, backtest_commit) "
            "VALUES (%s, %s, %s, %s, %s, now(), now(), %s, %s, %s, %s, %s)",
            (run_id, experiment_id, variant_key,
             json.dumps(params, ensure_ascii=False), "succeeded",
             variant_id,
             json.dumps(input_manifest, ensure_ascii=False),
             json.dumps(execution_policy, ensure_ascii=False),
             strategy_commit,
             backtest_commit),
        )

        # ── Step 5a: run_signal ───────────────────────────────────────────────────
        rule_values = {
            k: params[k] for k in
            ("indicator_name", "entry_z", "cooldown_days", "take_profit",
             "stop_loss", "start_date", "end_date", "per_signal_weight")
            if k in params
        }
        if signals:
            cur.executemany(
                "INSERT INTO strategy_lab.run_signal "
                "(signal_id, run_id, exchange, canonical_id, signal_date, "
                " signal_type, decision_status, target_weight, feature_values, rule_values, "
                " reason_codes) "
                "VALUES (%s, %s, %s, %s, %s, 'trigger', %s, %s, %s, %s, %s)",
                [(
                    s["signal_id"], run_id, s["exchange"], s["canonical_id"],
                    _d(s["signal_date"]),
                    s.get("decision_status", "emitted"),
                    s.get("target_weight", 0.0),
                    json.dumps(s.get("feature_values") or {}, ensure_ascii=False),
                    json.dumps(rule_values, ensure_ascii=False),
                    list(s.get("reason_codes") or []),
                ) for s in signals],
            )

        # ── Step 5b: run_trade ────────────────────────────────────────────────────
        if trades:
            cur.executemany(
                "INSERT INTO strategy_lab.run_trade "
                "(trade_id, run_id, exchange, canonical_id, initial_signal_id, "
                " opened_date, closed_date, status, entry_qty, exit_qty, "
                " avg_entry_price, avg_exit_price, gross_pnl, net_pnl, "
                " gross_return, net_return, total_cost, holding_days, exit_reason) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [(
                    t["trade_id"], run_id, t["exchange"], t["canonical_id"],
                    _u(t.get("initial_signal_id")),
                    _d(t["opened_date"]), _d(t.get("closed_date")),
                    t["status"], t["entry_qty"], t.get("exit_qty", 0),
                    t.get("avg_entry_price"), t.get("avg_exit_price"),
                    t.get("gross_pnl"), t.get("net_pnl"),
                    t.get("gross_return"), t.get("net_return"),
                    t.get("total_cost"), t.get("holding_days"),
                    t.get("exit_reason"),
                ) for t in trades],
            )

        # ── Step 5c: run_exit_event（退出事件结构化记录）──────────────────────────
        if exits:
            cur.executemany(
                "INSERT INTO strategy_lab.run_exit_event "
                "(exit_event_id, run_id, trade_id, decision_date, reason, "
                " reference_price, stop_price, take_price, status, trigger_type) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [(
                    e["exit_event_id"], run_id, e["trade_id"],
                    e["decision_date"], e["reason"],
                    e.get("reference_price"), e.get("stop_price"),
                    e.get("take_price"), e.get("status", "executed"),
                    e.get("trigger_type", "gap"),
                ) for e in exits],
            )

        # ── Step 5d: run_order（含 trade_id / exit_event_id / decision_reason）────
        if orders:
            cur.executemany(
                "INSERT INTO strategy_lab.run_order "
                "(order_id, run_id, signal_id, trade_id, exchange, canonical_id, "
                " decision_date, order_date, side, requested_qty, filled_qty, "
                " status, reject_reason, exit_event_id, decision_reason) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [(
                    o["order_id"], run_id, _u(o.get("signal_id")), _u(o.get("trade_id")),
                    o["exchange"], o["canonical_id"],
                    _d(o.get("decision_date")), _d(o["date"]),
                    o["side"], o["requested_shares"], o.get("filled_shares", 0),
                    o["status"], o.get("reason") or None,
                    _u(o.get("exit_event_id")), o.get("decision_reason") or None,
                ) for o in orders],
            )

        # ── Step 5e: run_fill ─────────────────────────────────────────────────────
        if fills:
            cur.executemany(
                "INSERT INTO strategy_lab.run_fill "
                "(fill_id, run_id, order_id, fill_date, filled_qty, fill_price, "
                " commission, stamp_duty, transfer_fee, slippage_cost) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [(
                    f["fill_id"], run_id, f["order_id"], _d(f["date"]),
                    f["shares"], f["price"],
                    f.get("commission", 0), f.get("stamp_duty", 0),
                    f.get("transfer_fee", 0), f.get("slippage", 0),
                ) for f in fills],
            )

        # ── Step 5f: run_trade_fill ───────────────────────────────────────────────
        if allocations:
            cur.executemany(
                "INSERT INTO strategy_lab.run_trade_fill "
                "(run_id, trade_id, fill_id, allocation_role, allocated_qty) "
                "VALUES (%s, %s, %s, %s, %s)",
                [(
                    run_id, a["trade_id"], a["fill_id"],
                    a["allocation_role"], a["allocated_qty"],
                ) for a in allocations],
            )

        # ── Step 5g: run_equity_point ─────────────────────────────────────────────
        if equity:
            cur.executemany(
                "INSERT INTO strategy_lab.run_equity_point "
                "(run_id, date, cash, market_value, total_asset, nav, cumulative_return) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                [(
                    run_id, _d(p["date"]), p["cash"], p["market_value"],
                    p["total_asset"], p["nav"], p["cumulative_return"],
                ) for p in equity],
            )

        # ── Step 5h: run_summary ──────────────────────────────────────────────────
        closed = [t for t in trades if t.get("status") == "CLOSED"]
        win_rate = (
            sum(1 for t in closed if (t.get("net_return") or 0) > 0) / len(closed)
            if closed else None
        )
        avg_hold = (
            sum(t["holding_days"] for t in trades if t.get("holding_days")) / len(trades)
            if trades else None
        )
        cur.execute(
            "INSERT INTO strategy_lab.run_summary "
            "(run_id, total_return, annual_return, sharpe, max_drawdown, "
            " win_rate, n_signals, n_orders, n_fills, n_trades, "
            " avg_holding_days, metrics_extra) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (run_id, metrics.get("total_return"), metrics.get("annualized_return"),
             metrics.get("sharpe_ratio"), metrics.get("max_drawdown"),
             win_rate,
             len(signals), len(orders), len(fills), len(trades),
             avg_hold,
             json.dumps(metrics, ensure_ascii=False)),
        )

        # ── Step 5h-extra: 回填 experiment_id / variant_id 到 package[run] ────────
        # 在 INSERT run_package 之前回填，保证 JSONB 包含完整身份（原子事务）
        package["run"]["experiment_id"] = str(experiment_id)
        package["run"]["variant_id"] = str(variant_id)

        # ── Step 5i: run_package（完整包 JSONB，初始写入）────────────────────────
        cur.execute(
            "INSERT INTO strategy_lab.run_package "
            "(run_id, schema_version, package) VALUES (%s, %s, %s)",
            (run_id, package["schema_version"],
             json.dumps(package, ensure_ascii=False)),
        )

        # ── Step 6: commit（事务边界）─────────────────────────────────────────────
        conn.commit()

    log.info(
        "run %s 已持久化: signals=%d orders=%d fills=%d trades=%d equity=%d exits=%d",
        run_id, len(signals), len(orders), len(fills), len(trades),
        len(equity), len(exits),
    )
    return {
        "experiment_id": str(experiment_id),
        "variant_id": str(variant_id),
        "run_id": run_id,
        "universe_id": str(universe_id),
    }
