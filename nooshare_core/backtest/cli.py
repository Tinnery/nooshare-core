"""CLI：运行回测、查看结果、校验、重放、生成静态报告。

## 职责

本 CLI 是 backtest 独立运行的唯一入口（Trigger 层）：只负责解析命令行
参数、把用例委托给 Task 层（tasks/）、并把结果映射为退出码。

命令分两类，外部依赖边界不同：

| 命令 | 作用 | 外部依赖 |
|---|---|---|
| ``run`` | 从 JSON 或 JSONL 输入运行回测，产出 result.json | 无（本地文件） |
| ``show`` | 展示 result.json 的摘要与指标 | 无 |
| ``verify`` | 校验引用的完整性与会计守恒 | 无 |
| ``replay`` | 重跑同一输入并比对输出哈希 | 无 |
| ``report`` | 由 result.json 生成静态 HTML 报告 | 无 |
| ``portfolio-run`` | 消费已发布 Signal Dataset，跑组合回测，事实链写入 backtest.* | PostgreSQL |
| ``evaluate`` | 消费已发布 Signal Dataset，计算前向收益（研究模式，无账户/账本） | PostgreSQL |

``verify`` 与 ``replay`` 是本地自我闭环能力：没有它们，"结果可复现"
就只是声明；有了它们，任一方可以在本地独立复核。

``portfolio-run`` 是 Host 的正式运行入口：它读取 Strategy 发布的不可变
Signal Dataset（跨仓交接物只存在于 PostgreSQL），执行 Preflight 身份/哈希校验，
经唯一执行内核产出订单/成交/交易/账本/净值事实，独立会计校验后一次性发布。
已发布的 Run 不可覆盖：相同内容重复发布报告 duplicate，不同内容直接拒绝。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from nooshare_core.backtest.api.artifact import output_hash
from nooshare_core.backtest.api.reports import write_html_report
from nooshare_core.backtest.domain.models import result_from_dict

from .tasks import replay_local_run, run_local_backtest, verify_result


def _read_json(path: str | Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def cmd_run(args: argparse.Namespace) -> int:
    """运行回测：解析参数后委托给 run_local_backtest Task。"""
    return run_local_backtest(
        args.input,
        args.output_dir,
        report=args.report,
        decisions=getattr(args, "decisions", None),
        run_id=getattr(args, "run_id", None),
        initial_cash=getattr(args, "initial_cash", None),
    )


def cmd_show(args: argparse.Namespace) -> int:
    result = result_from_dict(_read_json(args.result))
    print(f"run_id: {result.metadata.run_id}")
    print(f"engine: {result.metadata.engine_version}  schema: {result.schema_version}")
    print(f"fill_policy: {result.metadata.fill_policy}")
    print(
        f"orders={len(result.orders)} fills={len(result.fills)} "
        f"trades={len(result.trades)} deviations={len(result.deviations)} "
        f"equity_points={len(result.equity_curve)}"
    )
    print(f"output_hash: {output_hash(result)}")
    print(json.dumps(result.metrics, ensure_ascii=False, indent=2))
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    """校验结果引用的完整性与会计守恒（委托 verify_result Task）。"""
    return verify_result(args.result, json_report=args.json)


def cmd_replay(args: argparse.Namespace) -> int:
    """重跑同一输入并与已有结果比对输出哈希（委托 replay_local_run Task）。"""
    return replay_local_run(
        args.input,
        result_path=args.result,
        output_dir=args.output_dir,
    )


def cmd_report(args: argparse.Namespace) -> int:
    result = result_from_dict(_read_json(args.result))
    path = write_html_report(result, args.output)
    print(f"report: {path}")
    return 0


def cmd_portfolio_run(args: argparse.Namespace) -> int:
    """消费已发布 Signal Dataset 并运行组合回测（委托 run_portfolio_backtest Task）。

    退出码：0 成功；2 参数/分配策略错误；3 Preflight 拒绝（身份或哈希不匹配、
    空数据集）；4 已发布但独立会计校验存在失败项；5 run id 冲突（已存在不同内容）。
    """
    from datetime import date as _date
    from decimal import Decimal, InvalidOperation

    from nooshare_core.backtest.historical_runtime.pg import RunConflictError
    from nooshare_core.backtest.historical_runtime.runner import PreflightError

    from .tasks.run_portfolio_backtest import (
        AllocationSpecError,
        ExitPolicyError,
        LimitPolicyError,
        PluginArtifactSpecError,
        PreflightErrorLocal,
        run_portfolio_backtest,
    )

    db_url = args.db_url or os.environ.get("DATABASE_URL")
    if not db_url:
        print("error: 需要 --db-url 或 DATABASE_URL", file=sys.stderr)
        return 2
    try:
        initial_cash = Decimal(str(args.initial_cash))
    except InvalidOperation:
        print(f"error: --initial-cash {args.initial_cash!r} 不是合法金额", file=sys.stderr)
        return 2

    def _day(value: str | None) -> _date | None:
        return _date.fromisoformat(value) if value else None

    try:
        outcome = run_portfolio_backtest(
            db_url,
            args.strategy_run_id,
            backtest_run_id=args.backtest_run_id,
            initial_cash=initial_cash,
            allocation=args.allocation,
            start_date=_day(args.start),
            end_date=_day(args.end),
            listing_ids=tuple(args.listing) if args.listing else None,
            exit_policy=args.exit_policy,
            limit_rule_policy=args.limit_rule_policy,
            max_gap_up_pct=args.max_gap_up_pct,
            plugin_artifact_path=args.plugin_artifact,
            plugin_entry_point=args.plugin_entry_point,
        )
    except (
        AllocationSpecError,
        ExitPolicyError,
        LimitPolicyError,
        PluginArtifactSpecError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except PreflightErrorLocal as exc:
        print(f"error: preflight rejected: {exc}", file=sys.stderr)
        return 3
    except PreflightError as exc:
        print(f"error: preflight rejected: {exc}", file=sys.stderr)
        return 3
    except RunConflictError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 5

    print(outcome.summary())
    if not outcome.validation_passed:
        print(
            "error: 独立会计校验未全部通过；结果已发布并标记为 FAIL，"
            "不得作为可信结论使用",
            file=sys.stderr,
        )
        return 4
    return 0


def cmd_evaluate(args: argparse.Namespace) -> int:
    """消费已发布 Signal Dataset 计算前向收益（委托 evaluate_signal_run Task）。

    Signal Evaluation 是研究模式：不创建账户、现金、持仓、订单、成交或净值，
    运行身份是 evaluation_run_id，绝不伪装成 BacktestRun。
    退出码：0 成功；2 参数错误；3 Preflight 拒绝；5 evaluation_run_id 冲突。
    """
    from datetime import date as _date

    from nooshare_core.backtest.historical_runtime.evaluation_store import (
        EvaluationConflictError,
    )
    from nooshare_core.backtest.historical_runtime.runner import PreflightError

    from .tasks.evaluate_signal_run import evaluate_signal_run
    from .tasks.run_portfolio_backtest import PreflightErrorLocal

    db_url = args.db_url or os.environ.get("DATABASE_URL")
    if not db_url:
        print("error: 需要 --db-url 或 DATABASE_URL", file=sys.stderr)
        return 2
    try:
        horizons = tuple(int(part) for part in args.horizons.split(",") if part.strip())
    except ValueError:
        print(f"error: --horizons {args.horizons!r} 不是逗号分隔的正整数", file=sys.stderr)
        return 2
    if not horizons or any(h <= 0 for h in horizons):
        print("error: --horizons 至少需要一个正整数（交易日数）", file=sys.stderr)
        return 2

    try:
        outcome = evaluate_signal_run(
            db_url,
            args.strategy_run_id,
            evaluation_run_id=args.evaluation_run_id,
            horizons=horizons,
            listing_ids=tuple(args.listing) if args.listing else None,
            start_date=_date.fromisoformat(args.start) if args.start else None,
            end_date=_date.fromisoformat(args.end) if args.end else None,
        )
    except (PreflightError, PreflightErrorLocal, ValueError) as exc:
        print(f"error: preflight rejected: {exc}", file=sys.stderr)
        return 3
    except EvaluationConflictError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 5

    print(outcome.summary())
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backtest",
        description="A-share backtest engine (daily + interval bars; local only)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run a backtest from a local input file")
    run.add_argument("--input", required=True, help="input .json or .jsonl")
    run.add_argument("--output-dir", default="out")
    run.add_argument("--report", action="store_true", help="also write static HTML report")
    run.add_argument("--decisions", help="decisions JSON (required for .jsonl input)")
    run.add_argument("--run-id", help="override run_id for .jsonl input")
    run.add_argument("--initial-cash", type=float, help="override initial cash for .jsonl")
    run.set_defaults(func=cmd_run)

    show = sub.add_parser("show", help="show metrics from result.json")
    show.add_argument("--result", required=True)
    show.set_defaults(func=cmd_show)

    verify = sub.add_parser("verify", help="validate references and accounting identities")
    verify.add_argument("--result", required=True)
    verify.add_argument("--json", help="also write the validation report as JSON")
    verify.set_defaults(func=cmd_verify)

    replay = sub.add_parser("replay", help="re-run the same input and compare output hash")
    replay.add_argument("--input", required=True, help="the original .json input")
    replay.add_argument("--result", help="baseline result.json (default: <output-dir>/result.json)")
    replay.add_argument("--output-dir", default="out")
    replay.set_defaults(func=cmd_replay)

    report = sub.add_parser("report", help="render static HTML report from result.json")
    report.add_argument("--result", required=True)
    report.add_argument("--output", required=True)
    report.set_defaults(func=cmd_report)

    portfolio = sub.add_parser(
        "portfolio-run",
        help="consume a published Signal Dataset from PostgreSQL and run a portfolio backtest",
    )
    portfolio.add_argument("--db-url", help="PostgreSQL DSN (default: $DATABASE_URL)")
    portfolio.add_argument("--strategy-run-id", required=True)
    portfolio.add_argument("--backtest-run-id", required=True)
    portfolio.add_argument(
        "--initial-cash", required=True,
        help="explicit initial cash; there is no hidden default",
    )
    portfolio.add_argument(
        "--allocation", required=False,
        help="fixed-shares:100 | fixed-fraction:0.05 | fixed-cash:20000",
    )
    portfolio.add_argument("--start", help="ISO date; default: dataset range start")
    portfolio.add_argument("--end", help="ISO date; default: dataset range end")
    portfolio.add_argument(
        "--listing", action="append",
        help="restrict the universe (repeatable); default: every listing in the dataset",
    )
    portfolio.add_argument(
        "--exit-policy", choices=("signal-exits", "hold-to-end", "manage_positions"),
        help=(
            "required when the dataset has no EXIT signal: signal-exits uses the "
            "frozen EXIT signals; hold-to-end is an explicit buy-and-hold run; "
            "manage_positions makes the pinned plugin's EXIT intents the exit rule"
        ),
    )
    portfolio.add_argument(
        "--plugin-artifact",
        help=(
            "path to the pinned plugin wheel recorded on the StrategyRun "
            "(plugin_artifact_sha256); enables manage_positions (contract v3)"
        ),
    )
    portfolio.add_argument(
        "--plugin-entry-point",
        help="plugin location inside the artifact: 'package.module:Attribute' "
        "(an instance, or a (strategy_run_id, params) factory)",
    )
    portfolio.add_argument(
        "--limit-rule-policy", choices=("strict", "derived_authorized"), default="strict",
        help=(
            "what to do when market.listing_price_limit has no interval covering a "
            "security-day: strict (default) treats the band as UNKNOWN and refuses "
            "the trade (LIMIT_RULE_MISSING); derived_authorized approximates it from "
            "the board prefix and discloses limit_rule_source=derived in the manifest"
        ),
    )
    portfolio.add_argument(
        "--max-gap-up-pct", type=float, default=None,
        help=(
            "reject next-day BUY when Raw open > Raw pre_close * (1 + pct); "
            "default None disables the rule (e.g. 0.05 rejects gaps above 5%%)"
        ),
    )
    portfolio.set_defaults(func=cmd_portfolio_run)

    evaluate = sub.add_parser(
        "evaluate",
        help="compute signal forward returns from a published Signal Dataset (research mode)",
    )
    evaluate.add_argument("--db-url", help="PostgreSQL DSN (default: $DATABASE_URL)")
    evaluate.add_argument("--strategy-run-id", required=True)
    evaluate.add_argument("--evaluation-run-id", required=True)
    evaluate.add_argument("--horizons", default="1,5,10,20", help="comma-separated trading days")
    evaluate.add_argument("--start", help="ISO date; default: dataset range start")
    evaluate.add_argument("--end", help="ISO date; default: dataset range end")
    evaluate.add_argument(
        "--listing", action="append",
        help="restrict the universe (repeatable); default: every listing in the dataset",
    )
    evaluate.set_defaults(func=cmd_evaluate)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
