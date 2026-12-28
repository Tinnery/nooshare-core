"""Replay Task：重跑同一输入并与已有结果比对输出哈希。

属于 Task 层，只依赖顶层 Unit（api / artifact / models），不依赖 CLI。
"""
from __future__ import annotations

import sys
from pathlib import Path

from nooshare_core.backtest.api.api import run_backtest
from nooshare_core.backtest.api.artifact import compare_runs, fingerprint_of
from nooshare_core.backtest.domain.models import result_from_dict
from .run_local_backtest import _read_json


def replay_local_run(
    input_path: str | Path,
    *,
    result_path: str | Path | None = None,
    output_dir: str | Path = "out",
) -> int:
    """重跑输入并与基准结果比对输出哈希。

    Args:
        input_path: 原始 .json 输入。
        result_path: 基准 result.json；缺省时取 output_dir/result.json。
        output_dir: 缺省基准结果所在目录。

    Returns:
        0 输出完全一致；1 输出不一致；2 找不到基准结果。
    """
    payload = _read_json(input_path)
    expected_path = Path(result_path) if result_path else Path(output_dir) / "result.json"
    if not expected_path.exists():
        print(f"error: 找不到基准结果 {expected_path}", file=sys.stderr)
        return 2

    expected = result_from_dict(_read_json(expected_path))
    rerun = run_backtest(
        payload["bars"],
        payload["decisions"],
        initial_cash=float(payload.get("initial_cash", 1_000_000.0)),
        run_id=str(payload.get("run_id", "run")),
        strategy_version=str(payload.get("strategy_version", "unknown")),
        data_version=str(payload.get("data_version", "unknown")),
    )

    report = compare_runs(
        expected,
        rerun,
        first_fingerprint=fingerprint_of(expected),
        second_fingerprint=fingerprint_of(rerun),
    )
    print(f"expected_hash: {report.first_hash}")
    print(f"replay_hash:   {report.second_hash}")
    if report.identical:
        print("REPLAY OK: 输出完全一致")
        return 0
    print(f"REPLAY MISMATCH: {report.detail}", file=sys.stderr)
    return 1
