"""strategy_lab 持久化适配器（Signal Dataset 与 legacy 路径）。

本模块是 strategy_lab.* 中 Signal Dataset 与 legacy 路径的 SQL 写入点，包含两条
互不相干的路径：

1. **当前路径（Provider v1.0）**：``persist_strategy_run()`` 把一次
   GenerateSignalRun 的 StrategyRun 身份与不可变 Signal Dataset 写入
   ``strategy_lab.strategy_run`` / ``strategy_lab.signal_dataset``。数据库驱动层、
   显式 db_url、单事务；校验与规范排序在
   ``infrastructure.signal_dataset_writer`` 完成后才到这里。
2. **Legacy 路径（冻结）**：``persist_run_package()`` 把旧 RunPackage 一次运行
   写入 strategy_lab 的结构化产物表 + run_package 产物表，供旧 Catalog 与
   nooshare 产品层加载。不扩展、不迁移、不删除。

UniverseDataset 的发布不在这里：任务书 G3 把「校验 → Header 组装 → 单事务插入
Header + Membership → 行数确认 → 提交」整体交给
``infrastructure.universe_dataset_writer``，所以该模块自己拥有 Universe 写入
事务；本模块的「唯一写入点」只适用于 Signal Dataset 与 legacy 两条路径。

数据规则（两条路径共同的硬约束）：
1. Run 永远不覆盖——一律 INSERT，run id 冲突直接失败，不使用 ON CONFLICT DO UPDATE；
2. 运行完成后不可修改——只写一次；
3. 不复制上游行情——只写信号与研究证据，不写 OHLCV。

Legacy 路径的 Schema 现状（B+ 共存过渡，用户拍板 2026-11-25）：
experiment / experiment_run 为 T03 草稿表（只按主键新增行，
variant 元数据双写：草稿 variant_key TEXT + v0.1 variant_id UUID 列）；
产物表为 v0.1 结构（sql/strategy_lab_v0.2_compat.sql）。
v0.3 增量（2026-11-26）：run_order 增加 exit_event_id / decision_reason；
新增 run_exit_event 表；事务顺序修正为 experiment → variant → universe →
run_id 冲突检查 → experiment_run 写入 → products → commit；
strategy_commit / backtest_commit 为真实 Git SHA。
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from nooshare_core.backtest.historical_runtime.universe import Universe
from nooshare_core.strategy.signals.validation import (
    SignalDatasetRef,
    StrategyRunRecord,
    signal_id,
)
from nooshare_core.warehouse.repositories.strategy.signal_runs import (
    StrategyRunConflictError,
    publish_strategy_run_rows,
)

log = logging.getLogger(__name__)

EXPERIMENT_KEY = "zscore-v2"


# ---------------------------------------------------------------------------
# 当前路径：StrategyRun + 不可变 Signal Dataset
# ---------------------------------------------------------------------------


def persist_strategy_run(
    db_url: str,
    *,
    record: StrategyRunRecord,
    signals: Sequence[Any],
    dataset: SignalDatasetRef,
    selections: Sequence[Any] = (),
    decision_days: Sequence[Any] = (),
) -> None:
    """Publish one StrategyRun and its Signal Dataset in a single transaction.

    All-or-nothing by design: the run row and every signal row commit together,
    so a crash cannot leave a COMPLETED run with a partial dataset, and there is
    no intermediate RUNNING state to reconcile. Republishing an existing
    ``strategy_run_id`` raises instead of updating — corrections produce a new
    run.
    """
    universe = Universe.of(record.universe_listing_ids)
    if record.universe_dataset_id is None:
        if universe.content_hash() != record.universe_content_hash:
            raise ValueError(
                "universe_content_hash does not match the membership it claims: "
                f"recorded={record.universe_content_hash[:12]} "
                f"recomputed={universe.content_hash()[:12]}"
            )
        universe_payload = record.universe_manifest or {
            "source": "legacy_static",
            "listing_ids": list(universe.listing_ids),
            "content_hash": universe.content_hash(),
            "tag": universe.tag(),
        }
    else:
        # The membership hash covers intervals, not the union, so it cannot be
        # recomputed from the listing list alone. The UniverseDataset Writer
        # verified it when publishing and the Reader re-verified it when this run
        # loaded the dataset; here we only check that the frozen manifest and the
        # record describe the same artifact.
        if record.universe_manifest.get("universe_dataset_id") != record.universe_dataset_id:
            raise ValueError("universe_manifest does not describe the run's dataset")
        if record.universe_manifest.get("membership_content_hash") != (
            record.universe_content_hash
        ):
            raise ValueError("universe_manifest content hash does not match the record")
        universe_payload = record.universe_manifest
    if dataset.row_count != len(signals):
        raise ValueError(
            f"dataset row_count {dataset.row_count} != {len(signals)} signals"
        )
    if dataset.selection_row_count != len(selections):
        raise ValueError(
            f"dataset selection_row_count {dataset.selection_row_count} != "
            f"{len(selections)} selection rows"
        )
    if dataset.decision_day_count != len(decision_days):
        raise ValueError(
            f"dataset decision_day_count {dataset.decision_day_count} != "
            f"{len(decision_days)} decision days"
        )

    started = record.started_at or datetime.now(UTC)
    summary = dict(record.result_summary)
    summary.setdefault("exit_policy", record.exit_policy)
    summary.setdefault("warmup_days", record.warmup_days)

    run_payload: dict[str, Any] = {
        "strategy_run_id": record.strategy_run_id,
        "experiment_id": record.experiment_id,
        "variant_id": record.variant_id,
        "plugin_id": record.plugin_id,
        "plugin_version": record.plugin_version,
        "strategy_repo_commit_hash": record.strategy_repo_commit_hash,
        "plugin_artifact_sha256": record.plugin_artifact_sha256,
        "contract_version": record.contract_version,
        "identity_verification": record.identity_verification,
        "params": record.params,
        "param_schema_version": record.param_schema_version,
        "universe_payload": universe_payload,
        "universe_dataset_id": record.universe_dataset_id,
        "decision_cadence": record.decision_cadence,
        "resolution": record.resolution,
        "price_convention": record.price_convention,
        "backtest_runtime_version": record.backtest_runtime_version,
        "input_fingerprints": record.input_fingerprints,
        "dataset_schema_version": dataset.schema_version,
        "dataset_content_hash": dataset.content_hash,
        "dataset_row_count": dataset.row_count,
        "dataset_ordering": dataset.ordering,
        "summary": summary,
        "started_at": started,
    }
    selection_day_rows = [
        (
            record.strategy_run_id,
            day,
            sum(1 for s in selections if s.signal_date == day),
        )
        for day in decision_days
    ]
    selection_rows = [
        (
            record.strategy_run_id,
            selection.signal_date,
            uuid.UUID(selection.listing_id),
            selection.rank,
            selection.score,
        )
        for selection in selections
    ]
    signal_rows = [
        (
            record.strategy_run_id,
            signal_id(record.strategy_run_id, ordinal),
            uuid.UUID(signal.listing_id),
            signal.signal_date,
            signal.action.value,
            signal.score,
            signal.reason,
            dataset.schema_version,
            ordinal,
        )
        for ordinal, signal in enumerate(signals)
    ]
    publish_strategy_run_rows(
        db_url,
        run=run_payload,
        selection_days=selection_day_rows,
        selections=selection_rows,
        signals=signal_rows,
    )

    log.info(
        "strategy_run %s published: plugin=%s@%s rows=%d hash=%s",
        record.strategy_run_id,
        record.plugin_id,
        record.plugin_version,
        dataset.row_count,
        dataset.content_hash[:12],
    )


publish_strategy_run = persist_strategy_run

__all__ = [
    "StrategyRunConflictError",
    "persist_strategy_run",
    "publish_strategy_run",
]
