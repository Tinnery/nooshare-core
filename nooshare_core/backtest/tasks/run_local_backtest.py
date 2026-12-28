"""Local backtest Task：从本地 JSON / JSONL 输入运行回测并落盘结果。

属于 Trigger→Task→Unit 中的 Task 层：编排顶层 Unit 完成一个完整用例。
只依赖顶层 Unit 模块，不依赖 CLI；所有输出路径由参数传入。
"""
from __future__ import annotations

import json
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

from nooshare_core.backtest.api.api import run_backtest
from nooshare_core.backtest.api.artifact import ValidationError, assert_valid, fingerprint_of, output_hash
from nooshare_core.backtest.market_data.decision import StaticDecisionSource, daily_decision_events
from nooshare_core.backtest.api.request import BacktestRequest, run_from_sources
from nooshare_core.backtest.market_data.sources import JsonlMarketDataSource


def _read_json(path: str | Path) -> dict:
    """读取 UTF-8 JSON 文件并返回字典。"""
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _json_default(obj: Any) -> Any:
    """disclosure 中带 datetime / frozenset / Enum，统一降级为可序列化形态。"""
    from datetime import datetime as _dt
    from enum import Enum as _Enum

    if isinstance(obj, _dt):
        return obj.isoformat()
    if isinstance(obj, (_Enum,)):
        return obj.value
    if isinstance(obj, (frozenset, set, tuple)):
        return sorted(obj, key=str) if not isinstance(obj, tuple) else list(obj)
    return str(obj)


def _write_json(data: dict, path: str | Path) -> None:
    """以稳定缩进写出 JSON，必要时创建父目录。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, default=_json_default),
        encoding="utf-8",
    )


def _resolution_from_input(payload: dict) -> str:
    """从输入声明判断数据分辨率，避免静默按日线处理分钟数据。"""
    explicit = payload.get("resolution")
    if explicit:
        return str(explicit)
    return "daily"


def _run_jsonl(
    inp: Path,
    out_dir: Path,
    *,
    decisions: str | Path | None = None,
    run_id: str | None = None,
    initial_cash: float | None = None,
    report: bool = False,
) -> int:
    """从 JSONL 事件流运行——验证真流式读取路径可用。"""
    market = JsonlMarketDataSource(path=inp)
    caps = market.get_capabilities()
    dec_path = Path(decisions) if decisions else None
    if dec_path is None or not dec_path.exists():
        print(
            "error: JSONL 输入需要配套决策文件，请用 --decisions 指定 "
            "(JSON: {decision_date: {symbol: weight}})",
            file=sys.stderr,
        )
        return 2

    raw = _read_json(dec_path)
    from ..adapters.strategy import normalize_targets

    targets = normalize_targets(raw)
    decisions_src = StaticDecisionSource(events=tuple(daily_decision_events(targets)))

    manifest = market.get_manifest()
    resolution = manifest.resolution.value
    if resolution in ("tick", "order_event", "order_book"):
        print(
            f"error: 分辨率 {resolution!r} 无回测执行路径；"
            f"仅支持 daily / minute / second",
            file=sys.stderr,
        )
        return 2
    if not caps.supports(manifest.resolution):
        print(
            f"error: JSONL 源未声明所需分辨率 {resolution}",
            file=sys.stderr,
        )
        return 2

    end_ts = manifest.end_timestamp
    if end_ts <= manifest.start_timestamp:
        end_ts = end_ts + (
            timedelta(days=1) if resolution == "daily" else timedelta(microseconds=1)
        )

    request = BacktestRequest(
        run_id=str(run_id or "jsonl-run"),
        start_timestamp=manifest.start_timestamp,
        end_timestamp=end_ts,
        initial_capital=float(initial_cash) if initial_cash is not None else 1_000_000.0,
        resolution=resolution,
    )

    from nooshare_core.backtest.domain.capability import CapabilityReport, RunMode
    from nooshare_core.backtest.execution.engine import run as engine_run
    from nooshare_core.backtest.market_data.marketdata import MarketDataQuery
    from nooshare_core.backtest.api.request import RunOutcome

    if resolution in ("minute", "second"):
        query = MarketDataQuery(
            start_timestamp=request.start_timestamp,
            end_timestamp=request.end_timestamp,
        )
        events = list(market.iter_events(query))
        decision_events = list(decisions_src.iter_decisions())
        result = engine_run(
            resolution=resolution,
            events=events,
            decision_events=decision_events,
            timebar_config={
                "initial_cash": request.initial_capital,
                "run_id": request.run_id,
            },
        )
        capability = CapabilityReport(
            requested_resolution=resolution,
            available_resolutions=tuple(r.value for r in caps.resolutions),
            execution_allowed=True,
            run_mode=RunMode.CONSERVATIVE,
            coverage={"events": len(events), "decisions": len(decision_events)},
        )
        outcome = RunOutcome(
            result=result,
            capability=capability,
            disclosure={
                "execution_model_id": "timebar-open-proxy",
                "resolution": resolution,
                "note": "区间 Bar 执行：下一区间开盘价代理成交，不还原盘中队列",
            },
        )
    else:
        outcome = run_from_sources(request, market, decisions_src)

    result = outcome.result
    try:
        assert_valid(result, initial_cash=request.initial_capital)
    except ValidationError as exc:
        print(f"error: 结果自检失败\n{exc}", file=sys.stderr)
        return 3

    result_path = out_dir / "result.json"
    _write_json(result.to_dict(), result_path)
    _write_json(
        {
            "output_hash": output_hash(result),
            "capability": outcome.capability.to_dict(),
            "disclosure": outcome.disclosure,
        },
        out_dir / "fingerprint.json",
    )
    if report:
        from nooshare_core.backtest.api.reports import write_html_report

        report_path = write_html_report(result, out_dir / "report.html")
        print(f"report: {report_path}")
    print(f"result: {result_path}")
    print(f"output_hash: {output_hash(result)}")
    return 0


def run_local_backtest(
    input_path: str | Path,
    output_dir: str | Path,
    *,
    report: bool = False,
    decisions: str | Path | None = None,
    run_id: str | None = None,
    initial_cash: float | None = None,
) -> int:
    """运行本地回测用例：解析输入、路由分辨率、校验并落盘结果。

    Args:
        input_path: .json（结构化）或 .jsonl（流式事件）输入路径。
        output_dir: 结果输出目录。
        report: 是否额外写出静态 HTML 报告。
        decisions: .jsonl 输入配套的 decisions JSON 路径。
        run_id: .jsonl 输入的 run_id 覆盖值。
        initial_cash: .jsonl 输入的初始现金覆盖值。

    Returns:
        0 成功；2 输入/分辨率不受支持；3 结果自检失败。
    """
    inp = Path(input_path)
    out_dir = Path(output_dir)

    if inp.suffix.lower() == ".jsonl":
        return _run_jsonl(
            inp,
            out_dir,
            decisions=decisions,
            run_id=run_id,
            initial_cash=initial_cash,
            report=report,
        )

    payload = _read_json(inp)
    resolution = _resolution_from_input(payload)
    if resolution != "daily":
        print(
            f"error: JSON 输入的 resolution={resolution!r} 暂不支持；"
            f"分钟/秒线请使用 --input *.jsonl",
            file=sys.stderr,
        )
        return 2

    result = run_backtest(
        payload["bars"],
        payload["decisions"],
        initial_cash=float(payload.get("initial_cash", 1_000_000.0)),
        run_id=str(payload.get("run_id", "run")),
        strategy_version=str(payload.get("strategy_version", "unknown")),
        data_version=str(payload.get("data_version", "unknown")),
    )

    try:
        assert_valid(result, initial_cash=float(payload.get("initial_cash", 1_000_000.0)))
    except ValidationError as exc:
        print(f"error: 结果自检失败\n{exc}", file=sys.stderr)
        return 3

    result_path = out_dir / "result.json"
    _write_json(result.to_dict(), result_path)
    _write_json(
        {
            "output_hash": output_hash(result),
            "fingerprint": fingerprint_of(result).to_dict(),
        },
        out_dir / "fingerprint.json",
    )
    if report:
        from nooshare_core.backtest.api.reports import write_html_report

        report_path = write_html_report(result, out_dir / "report.html")
        print(f"report: {report_path}")
    print(f"result: {result_path}")
    print(f"output_hash: {output_hash(result)}")
    print(json.dumps(result.metrics, ensure_ascii=False, indent=2))
    return 0
