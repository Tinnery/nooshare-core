"""Verify Task：校验结果引用的完整性与会计守恒。

属于 Task 层，只依赖顶层 Unit（artifact / models），不依赖 CLI。
"""
from __future__ import annotations

import sys
from pathlib import Path

from nooshare_core.backtest.api.artifact import validate_result
from nooshare_core.backtest.domain.models import result_from_dict
from .run_local_backtest import _read_json, _write_json


def verify_result(
    result_path: str | Path,
    *,
    json_report: str | Path | None = None,
) -> int:
    """校验 result.json 的引用完整性与会计守恒。

    Args:
        result_path: 待校验的 result.json 路径。
        json_report: 可选，另存校验报告为 JSON 的路径。

    Returns:
        0 全部通过；1 存在校验失败项。
    """
    result = result_from_dict(_read_json(result_path))
    report = validate_result(result)
    for check in report.checks:
        mark = "PASS" if check.passed else "FAIL"
        line = f"[{mark}] {check.name}"
        if not check.passed:
            line += f" — {check.detail}"
        print(line)
    if json_report:
        _write_json(report.to_dict(), json_report)
        print(f"report: {json_report}")
    if not report.passed:
        print(f"\n{len(report.failures)} 项校验失败", file=sys.stderr)
        return 1
    print(f"\n{len(report.checks)} 项校验全部通过")
    return 0
