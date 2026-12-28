"""CLI trigger: strategy -> tasks -> units -> adapters."""

import json
import os
import uuid
from dataclasses import replace
from datetime import date
from pathlib import Path

import typer
from nooshare_core.backtest.historical_runtime.api import SOURCE_HFQ
from nooshare_core.backtest.historical_runtime.plugin import PLUGIN_CONTRACT_VERSION
from nooshare_core.backtest.historical_runtime.universe import Universe

from nooshare_core.strategy import __version__
from nooshare_core.strategy.contract.artifact import (
    REPO_ROOT,
    ArtifactError,
    build_plugin_artifact,
)
from nooshare_core.strategy.infrastructure.universe_dataset_writer import (
    UniverseDatasetConflictError,
)
from nooshare_core.strategy.experiments.comparison import (
    EVALUATION_PATHS,
    ComparisonStatus,
    compare_runs,
)
from nooshare_core.strategy.experiments.identity import (
    run_evidence_from_db,
    verify_strategy_run_identity,
)
from nooshare_core.strategy.experiments.persistence import (
    ExperimentConflictError,
    ExperimentNotFoundError,
    create_experiment as persist_experiment_definition,
    create_experiment_variant,
    get_experiment,
    get_experiment_variant,
    list_experiments as list_experiment_definitions,
    list_experiment_variants,
)
from nooshare_core.strategy.experiments.research_plan import (
    ResearchPlanError,
    resolve_plan,
)
from nooshare_core.strategy.infrastructure.universe_source import UniverseSourceError
from nooshare_core.strategy.tasks.generate_signal_run import (
    SignalRunPreflightError,
    SignalRunRequest,
    generate_signal_run,
    plan_signal_run,
)
from nooshare_core.strategy.tasks.generate_universe_dataset import (
    GenerateUniverseDatasetRequest,
    generate_universe_dataset,
)
from nooshare_core.strategy.theses import catalog
from nooshare_core.strategy.universes import catalog as universe_catalog

ARTIFACT_ROOT = REPO_ROOT / ".runtime" / "artifacts"
"""Where Plugin Artifact wheels are built unless --artifact-dir says otherwise."""

app = typer.Typer(help="nooshare-strategy: strategy backtest & performance engine", no_args_is_help=True)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"nooshare-strategy {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False, "--version", "-v", callback=_version_callback, is_eager=True
    ),
) -> None:
    """nooshare-strategy CLI."""


@app.command()
def run(
    indicator: str = typer.Option("volume_zscore_20", help="信号指标，多个用逗号分隔（如 volume_zscore_20,close_hfq_rolling_zscore_20）"),
    entry_z: float = typer.Option(2.0, help="时间序列 zscore 买入阈值"),
    take_profit: float = typer.Option(0.10, help="止盈比例（如 0.10 = +10%）"),
    stop_loss: float = typer.Option(0.05, help="止损比例（正数，如 0.05 = -5%）"),
    cooldown_days: int = typer.Option(14, help="同股信号冷却期（交易日）"),
    start: int = typer.Option(20230101, help="回测起始日（YYYYMMDD）"),
    end: int = typer.Option(None, help="回测结束日（YYYYMMDD，默认最新）"),
    max_stocks: int = typer.Option(None, help="限制股票数（测试用）"),
    codes: str = typer.Option(None, help="指定股票代码（逗号分隔，如 sh600000,sz000001）"),
    persist: bool = typer.Option(False, help="持久化到 strategy_lab（需显式启用）"),
    no_persist: bool = typer.Option(False, help="不持久化（纯计算测试）"),
):
    """[RETIRED] 旧 Z-Score 时间序列突破 + 路径依赖止盈止损回测入口，已停用。

    信号生产改用 `strategy signal generate`；组合回测由 Backtest 的
    `backtest portfolio-run` 消费已发布的 Signal Dataset 产出。
    """
    typer.echo(
        "strategy run 已停用：它走 tasks/run_backtest_v2.py 与 legacy RunPackage 持久化，"
        "与 Provider 契约（StrategyRun + 不可变 Signal Dataset）并存会留下两套研究入口，"
        "且它写入的 strategy_lab 产物表不是新契约的数据来源。\n"
        "信号生产： strategy signal generate --thesis <id> "
        "(--universe-dataset <uuid> | --universe-file <json>) "
        "--start <date> --end <date> --param key=JSON_VALUE\n"
        "组合回测： backtest portfolio-run（消费 Signal Dataset，成交/持仓/账本事实写 backtest.*）\n"
        "可用策略： strategy signal list",
        err=True,
    )
    raise typer.Exit(code=2)


@app.command()
def event_study(
    indicator: str = typer.Option("rsi_20", help="信号指标"),
    z_thresholds: str = typer.Option("1.5,2.0,2.5,3.0", help="Z-score 阈值（逗号分隔）"),
    windows: str = typer.Option("1,2,3,5,10", help="前向窗口（逗号分隔）"),
    cooldown_days: int = typer.Option(14, help="同股信号冷却期（交易日）"),
    start: int = typer.Option(20190101, help="回测起始日（YYYYMMDD）"),
    max_stocks: int = typer.Option(None, help="限制股票数（测试用）"),
    codes: str = typer.Option(None, help="指定股票代码（逗号分隔，如 sh600000,sz000001）"),
):
    """执行 Z-score 事件研究（信号有效性分析，不做组合回测）。"""
    from nooshare_core.strategy.tasks.event_study import (
        EventStudyConfig,
        run_event_study,
        print_event_study_report,
    )

    thresholds = [float(x.strip()) for x in z_thresholds.split(",")]
    window_list = [int(x.strip()) for x in windows.split(",")]

    config = EventStudyConfig(
        indicator_name=indicator,
        entry_z_thresholds=thresholds,
        forward_windows=window_list,
        start_date=start,
        cooldown_days=cooldown_days,
    )

    results = run_event_study(config, max_stocks=max_stocks)
    print_event_study_report(results)


@app.command()
def create_experiment(
    name: str = typer.Argument(..., help="实验名称"),
    description: str = typer.Option("", help="实验描述"),
):
    """创建新实验"""
    import uuid
    from datetime import datetime
    from nooshare_core.warehouse.repositories.strategy import legacy_catalog

    experiment_id = str(uuid.uuid4())
    experiment_key = f"{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
    legacy_catalog.insert_legacy_experiment(
        experiment_id, experiment_key, name, description
    )

    typer.echo(f"Created experiment: {experiment_id}")
    typer.echo(f"Key: {experiment_key}")
    return experiment_id


@app.command()
def run_experiment(
    experiment_id: str = typer.Argument(..., help="实验 ID"),
    feature_name: str = typer.Option(..., help="特征名 (volume_zscore 或 close_hfq_rolling_zscore)"),
    period: int = typer.Option(20, help="滚动窗口周期"),
    threshold: float = typer.Option(2.0, help="Z-score 阈值"),
    start_date: str = typer.Option("2023-01-01", help="起始日期 (YYYY-MM-DD)"),
    end_date: str = typer.Option("2025-12-31", help="结束日期 (YYYY-MM-DD)"),
):
    """[RETIRED] 旧信号扫描器会写入不完整的 canonical Run，已停用。

    完整回测请使用 `strategy run --persist`，其结果通过 nooshare-backtest
    唯一执行内核和 canonical RunPackage persister 写入。
    """
    typer.echo(
        "run-experiment 已停用：该命令只生成 Signal，不能产出完整 Backtest RunPackage。"
        "请改用 strategy run --persist。",
        err=True,
    )
    raise typer.Exit(code=2)


@app.command()
def list_experiments():
    """列出所有实验"""
    from nooshare_core.warehouse.repositories.strategy import legacy_catalog

    rows = legacy_catalog.list_experiments_for_cli()
    if not rows:
        typer.echo("No experiments found")
        return

    typer.echo("\nExperiments:")
    typer.echo("-" * 80)
    for row in rows:
        typer.echo(f"ID: {row['experiment_id']}")
        typer.echo(f"Key: {row['experiment_key']}")
        typer.echo(f"Name: {row['name']}")
        typer.echo(f"Description: {row['description'] or '-'}")
        typer.echo(f"Runs: {row['run_count']}")
        typer.echo(f"Created: {row['created_at']}")
        typer.echo("-" * 80)


@app.command()
def list_runs(
    experiment_id: str = typer.Argument(..., help="实验 ID"),
):
    """列出实验的所有运行"""
    from nooshare_core.warehouse.repositories.strategy import legacy_catalog

    rows = legacy_catalog.list_runs_for_cli(experiment_id)
    if not rows:
        typer.echo("No runs found")
        return

    typer.echo(f"\nRuns for experiment {experiment_id}:")
    typer.echo("-" * 80)
    for row in rows:
        typer.echo(f"Run ID: {row['run_id']}")
        typer.echo(f"Variant: {row['variant_key']}")
        typer.echo(f"Status: {row['status']}")
        typer.echo(f"Created: {row['created_at']}")
        typer.echo(f"Started: {row['started_at'] or '-'}")
        typer.echo(f"Finished: {row['finished_at'] or '-'}")
        typer.echo("-" * 80)


# === Signal production (Provider v1.0) =====================================
# The CLI only parses, constructs, calls and reports. The run itself is the
# GenerateSignalRun Task; everything it needs is resolved before anything is
# written, and --dry-run reports that resolution without writing a row.
#
# This replaces the former `strategy signal-run`, whose per-plugin flags
# (--plugin/--listing/--universe/--short-window/...) could not express a thesis
# catalog, a universe input, typed parameters or a dry run. The old command is
# removed rather than kept as a second vocabulary for the same job.

signal_app = typer.Typer(
    help="Signal production: one StrategyRun -> one immutable Signal Dataset.",
    no_args_is_help=True,
)
app.add_typer(signal_app, name="signal")

EXIT_USAGE = 2
EXIT_PREFLIGHT = 3
EXIT_RUNTIME = 4


def _fail(message: str, code: int) -> typer.Exit:
    typer.echo(message, err=True)
    return typer.Exit(code)


def _parse_params(raw: list[str] | None) -> dict:
    """Parse repeated ``--param key=JSON_VALUE`` pairs, strictly.

    Values are JSON, so ``5`` is an int, ``"close"`` is a string and ``true`` is
    a bool. A duplicate key or a non-JSON value is a usage error: silently
    coercing would let a typo run with a default nobody asked for.
    """
    params: dict = {}
    for item in raw or []:
        key, separator, value = item.partition("=")
        if not separator or not key.strip():
            raise ValueError(f"--param expects key=JSON_VALUE, got {item!r}")
        key = key.strip()
        if key in params:
            raise ValueError(f"--param {key!r} was given twice")
        try:
            params[key] = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"--param {key!r} value is not valid JSON ({value!r}): {exc}"
            ) from None
    return params


def _read_universe_file(path: Path) -> Universe:
    """Load ``{"listing_ids": [...]}`` and reduce it through Backtest's Universe.

    ``Universe.of`` owns de-duplication, canonical ordering and the content
    hash, so the CLI never reimplements set semantics. Identities must be
    Marketdata Listing UUIDs; a bare stock code is refused.
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"universe file not found: {path}") from None
    except json.JSONDecodeError as exc:
        raise ValueError(f"universe file is not valid JSON: {exc}") from None
    if not isinstance(payload, dict) or set(payload) != {"listing_ids"}:
        raise ValueError('universe file must be exactly {"listing_ids": [...]}')
    listing_ids = payload["listing_ids"]
    if not isinstance(listing_ids, list) or not listing_ids:
        raise ValueError("universe listing_ids must be a non-empty list")
    for listing_id in listing_ids:
        if not isinstance(listing_id, str):
            raise ValueError(f"listing_id must be a string, got {listing_id!r}")
        try:
            uuid.UUID(listing_id)
        except ValueError:
            raise ValueError(
                f"listing_id {listing_id!r} is not a Marketdata Listing UUID"
            ) from None
    return Universe.of(listing_ids)


@signal_app.command("list")
def signal_list() -> None:
    """列出静态 Thesis Catalog（id、版本、输入模式、参数名）。"""
    typer.echo(json.dumps(list(catalog.describe()), ensure_ascii=False, indent=2))


@signal_app.command("generate")
def signal_generate(
    thesis: str = typer.Option(None, "--thesis", help="Thesis PLUGIN_ID（见 strategy signal list）；Variant 模式可省略"),
    universe_file: Path = typer.Option(
        None,
        "--universe-file",
        help='Legacy 静态股票池 JSON：{"listing_ids": ["<listing uuid>", ...]}；与 --universe-dataset 互斥',
    ),
    universe_dataset: str = typer.Option(
        None,
        "--universe-dataset",
        help="已发布的 Universe Dataset UUID（含逐日成员）；与 --universe-file 互斥",
    ),
    variant_id: str = typer.Option(
        None, "--variant-id", help="正式 ExperimentVariant ID；参数从 Variant 固定快照读取"
    ),
    history_strategy_run: str = typer.Option(
        None,
        "--history-strategy-run",
        help="显式历史 Signal Dataset 的 StrategyRun ID；用于跨 Run 冷却续算",
    ),
    start: str = typer.Option(..., "--start", help="输出窗口起始日 YYYY-MM-DD（含）"),
    end: str = typer.Option(..., "--end", help="输出窗口结束日 YYYY-MM-DD（含）"),
    param: list[str] = typer.Option(
        None, "--param", help="策略参数 key=JSON_VALUE，可重复（如 --param top_n=10）"
    ),
    warmup_days: int = typer.Option(
        0, "--warmup-days", help="输出窗口之前额外驱动的交易日数（不进入发布结果）"
    ),
    exit_policy: str = typer.Option(
        None, "--exit-policy", help="signal-exits | hold-to-end；ENTRY-only 策略必填"
    ),
    st_policy: str = typer.Option(
        ...,
        "--st-policy",
        help=(
            "显式版本化 ST 研究政策："
            "st-policy-v2:exclude-on-signal-date | st-policy-v2:include-control"
        ),
    ),
    run_id: str = typer.Option(None, "--run-id", help="显式 StrategyRun ID（默认自动生成）"),
    feature_producer_run_id: str = typer.Option(None, "--feature-producer-run-id", help="CPO: exact completed Indicators ProducerRun UUID"),
    feature_version: str = typer.Option(None, "--feature-version", help="CPO: exact feature contract version (for example cpo-feature-v1)"),
    feature_source_fingerprint: str = typer.Option(None, "--feature-source-fingerprint", help="CPO: exact source fingerprint SHA-256"),
    db_url: str = typer.Option(None, "--db-url", help="PostgreSQL URL（默认 DATABASE_URL）"),
    source_product: str = typer.Option(
        SOURCE_HFQ, "--source-product", help="行情口径：market.daily_bar_hfq | market.daily_bar"
    ),
    artifact_dir: Path = typer.Option(
        None, "--artifact-dir", help="Plugin Artifact 输出目录（默认 .runtime/artifacts/<id>-<version>）"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="只做 Preflight 与运行清单冻结，不建制品、不写库"
    ),
) -> None:
    """跑一次 GenerateSignalRun，发布不可变 Signal Dataset 并打印运行证据。

    正式运行要求干净工作树：StrategyRun 的 commit 必须能指向真实已提交源码，
    Plugin Artifact SHA-256 必须来自真实构建的制品。
    """
    try:
        params = _parse_params(param)
        if (universe_file is None) == (universe_dataset is None):
            raise ValueError(
                "exactly one universe input is required: --universe-file <json> "
                "or --universe-dataset <uuid>"
            )
        if universe_file is not None:
            universe = _read_universe_file(universe_file)
            dataset_id = None
        else:
            universe = None
            try:
                dataset_id = str(uuid.UUID(universe_dataset))
            except ValueError:
                raise ValueError(
                    f"--universe-dataset {universe_dataset!r} is not a UUID"
                ) from None
        start_date = date.fromisoformat(start)
        end_date = date.fromisoformat(end)
        spec = catalog.resolve(thesis) if thesis else None
        if variant_id is not None and params:
            raise ValueError("--variant-id 不允许与 --param 同时使用；Variant 参数不可覆盖")
        if variant_id is None and spec is None:
            raise ValueError("必须提供 --thesis 或 --variant-id")
    except ValueError as exc:
        raise _fail(str(exc), EXIT_USAGE)

    url = db_url or os.environ.get(
        "DATABASE_URL", "postgresql://travis@127.0.0.1:5432/nooshare_dev"
    )
    request = SignalRunRequest(
        thesis_id=None if spec is None else spec.plugin_id,
        variant_id=variant_id,
        universe=universe,
        universe_dataset_id=dataset_id,
        historical_signal_run_id=history_strategy_run,
        start_date=start_date,
        end_date=end_date,
        db_url=url,
        params=params,
        strategy_run_id=run_id,
        warmup_days=warmup_days,
        exit_policy=exit_policy,
        st_policy=st_policy,
        source_product=source_product,
        feature_producer_run_id=feature_producer_run_id,
        feature_version=feature_version,
        feature_source_fingerprint=feature_source_fingerprint,
    )

    try:
        plan = plan_signal_run(request)
        if dry_run:
            typer.echo(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2))
            return

        artifact = build_plugin_artifact(
            plan.thesis["plugin_id"],
            plan.thesis["plugin_version"],
            contract_version=PLUGIN_CONTRACT_VERSION,
            output_dir=(
                artifact_dir
                if artifact_dir is not None
                else ARTIFACT_ROOT / f"{plan.thesis['plugin_id']}-{plan.thesis['plugin_version']}"
            ),
        )
        result = generate_signal_run(replace(request, artifact=artifact))
    except SignalRunPreflightError as exc:
        raise _fail(f"preflight refused the run: {exc}", EXIT_PREFLIGHT)
    except ArtifactError as exc:
        raise _fail(f"plugin artifact: {exc}", EXIT_PREFLIGHT)
    except ValueError as exc:
        # Parameter/thesis resolution errors: the caller's input is wrong, the
        # run never started.
        raise _fail(str(exc), EXIT_USAGE)

    typer.echo(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))


# === Universe Datasets ======================================================
# New commands use ISO-8601 dates. The CLI only resolves input, calls the
# GenerateUniverseDataset Task and reports its result; source reading, scope,
# membership and persistence all happen inside the Task/Writer.

universe_app = typer.Typer(
    help="Universe datasets: an immutable historical research sample.",
    no_args_is_help=True,
)
app.add_typer(universe_app, name="universe")


@universe_app.command("list")
def universe_list() -> None:
    """列出内置 Universe Definition（id、版本、范围、排除项、Definition Hash）。"""
    typer.echo(
        json.dumps(list(universe_catalog.describe()), ensure_ascii=False, indent=2)
    )


@universe_app.command("build")
def universe_build(
    definition: str = typer.Option(
        ..., "--definition", help="Universe Definition ID（见 strategy universe list）"
    ),
    start: str = typer.Option(..., "--start", help="数据集起始日 YYYY-MM-DD（含）"),
    end: str = typer.Option(..., "--end", help="数据集结束日 YYYY-MM-DD（含）"),
    db_url: str = typer.Option(None, "--db-url", help="PostgreSQL URL（默认 DATABASE_URL）"),
    strategy_commit: str = typer.Option(
        None,
        "--strategy-commit",
        help=(
            "记录生成代码的 Commit；默认从当前 checkout 读取并要求干净工作树。"
            "Source Export 无 .git 时显式传入固定 Commit。"
        ),
    ),
) -> None:
    """生成并发布一个不可变 UniverseDataset，打印身份、内容哈希与来源证据。"""
    try:
        start_date = date.fromisoformat(start)
        end_date = date.fromisoformat(end)
        universe_catalog.resolve(definition)
    except ValueError as exc:
        raise _fail(str(exc), EXIT_USAGE)

    url = db_url or os.environ.get(
        "DATABASE_URL", "postgresql://travis@127.0.0.1:5432/nooshare_dev"
    )
    request = GenerateUniverseDatasetRequest(
        definition_id=definition,
        start_date=start_date,
        end_date=end_date,
        db_url=url,
        strategy_repo_commit_hash=strategy_commit,
    )

    try:
        result = generate_universe_dataset(request)
    except (UniverseSourceError, UniverseDatasetConflictError) as exc:
        raise _fail(str(exc), EXIT_RUNTIME)
    except ValueError as exc:
        # Definition/range/validation failures: the request is wrong and nothing
        # was published (all validation happens before the transaction).
        raise _fail(str(exc), EXIT_PREFLIGHT)

    typer.echo(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))


# === Formal Experiment / Variant definitions ===============================
# This namespace owns only the new immutable *_definition tables. The old
# root command `strategy create-experiment` deliberately remains Legacy.

experiment_app = typer.Typer(
    help="Formal immutable research Experiments and Plugin Variants.",
    no_args_is_help=True,
)
app.add_typer(experiment_app, name="experiment")

variant_app = typer.Typer(
    help="Immutable Plugin / parameter variants within one Experiment.",
    no_args_is_help=True,
)
experiment_app.add_typer(variant_app, name="variant")


@experiment_app.command("create")
def experiment_create(
    key: str = typer.Option(..., "--key", help="Experiment key; unique across formal definitions"),
    name: str = typer.Option(..., "--name", help="Research experiment name"),
    research_question: str = typer.Option(..., "--research-question", help="Research question"),
    hypothesis: str = typer.Option(..., "--hypothesis", help="Falsifiable hypothesis"),
    description: str = typer.Option(None, "--description"),
    comparison_dimension: list[str] = typer.Option(None, "--comparison-dimension"),
    research_scope: str = typer.Option("{}", "--research-scope", help="JSON object describing research scope"),
    definition_version: str = typer.Option("1", "--definition-version"),
    created_source: str = typer.Option("nooshare-strategy-cli", "--created-source"),
    db_url: str = typer.Option(None, "--db-url"),
) -> None:
    """Create one immutable formal Experiment definition."""
    try:
        scope = json.loads(research_scope)
        if not isinstance(scope, dict):
            raise ValueError("--research-scope must decode to a JSON object")
        url = db_url or os.environ.get(
            "DATABASE_URL", "postgresql://travis@127.0.0.1:5432/nooshare_dev"
        )
        result = persist_experiment_definition(
            url,
            experiment_key=key,
            name=name,
            research_question=research_question,
            hypothesis=hypothesis,
            description=description,
            comparison_dimensions=tuple(comparison_dimension or ()),
            research_scope=scope,
            definition_version=definition_version,
            created_source=created_source,
        )
    except (ValueError, ExperimentConflictError) as exc:
        raise _fail(str(exc), EXIT_USAGE)
    typer.echo(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))


@experiment_app.command("list")
def experiment_list(
    limit: int = typer.Option(100, "--limit", min=1, max=1000),
    offset: int = typer.Option(0, "--offset", min=0),
    db_url: str = typer.Option(None, "--db-url"),
) -> None:
    """List formal definitions, including Experiments with no Variants or Runs."""
    url = db_url or os.environ.get(
        "DATABASE_URL", "postgresql://travis@127.0.0.1:5432/nooshare_dev"
    )
    try:
        rows = list_experiment_definitions(url, limit=limit, offset=offset)
    except ValueError as exc:
        raise _fail(str(exc), EXIT_USAGE)
    typer.echo(json.dumps([row.to_dict() for row in rows], ensure_ascii=False, indent=2))


@experiment_app.command("show")
def experiment_show(
    experiment_id: str = typer.Argument(...),
    db_url: str = typer.Option(None, "--db-url"),
) -> None:
    """Show one formal Experiment and its Variants."""
    url = db_url or os.environ.get(
        "DATABASE_URL", "postgresql://travis@127.0.0.1:5432/nooshare_dev"
    )
    try:
        experiment = get_experiment(url, experiment_id)
        variants = list_experiment_variants(url, experiment_id)
    except ExperimentNotFoundError as exc:
        raise _fail(str(exc), EXIT_RUNTIME)
    typer.echo(json.dumps({
        "experiment": experiment.to_dict(),
        "variants": [row.to_dict() for row in variants],
    }, ensure_ascii=False, indent=2))


@variant_app.command("create")
def experiment_variant_create(
    experiment_id: str = typer.Option(..., "--experiment-id"),
    key: str = typer.Option(..., "--key"),
    name: str = typer.Option(..., "--name"),
    plugin: str = typer.Option(..., "--plugin", help="Thesis PLUGIN_ID from strategy signal list"),
    param: list[str] = typer.Option(None, "--param", help="Normalized Plugin parameter key=JSON_VALUE"),
    change_description: str = typer.Option(..., "--change-description"),
    db_url: str = typer.Option(None, "--db-url"),
) -> None:
    """Create one immutable Variant with catalog-validated parameters."""
    try:
        params = _parse_params(param)
        url = db_url or os.environ.get(
            "DATABASE_URL", "postgresql://travis@127.0.0.1:5432/nooshare_dev"
        )
        result = create_experiment_variant(
            url,
            experiment_id=experiment_id,
            variant_key=key,
            name=name,
            plugin_id=plugin,
            params=params,
            change_description=change_description,
        )
    except (ValueError, ExperimentConflictError, ExperimentNotFoundError) as exc:
        raise _fail(str(exc), EXIT_USAGE)
    typer.echo(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))


@variant_app.command("list")
def experiment_variant_list(
    experiment_id: str = typer.Option(..., "--experiment-id"),
    db_url: str = typer.Option(None, "--db-url"),
) -> None:
    """List immutable Variants belonging to one Experiment."""
    url = db_url or os.environ.get(
        "DATABASE_URL", "postgresql://travis@127.0.0.1:5432/nooshare_dev"
    )
    try:
        rows = list_experiment_variants(url, experiment_id)
    except ExperimentNotFoundError as exc:
        raise _fail(str(exc), EXIT_RUNTIME)
    typer.echo(json.dumps([row.to_dict() for row in rows], ensure_ascii=False, indent=2))


@variant_app.command("show")
def experiment_variant_show(
    variant_id: str = typer.Argument(...),
    db_url: str = typer.Option(None, "--db-url"),
) -> None:
    """Show one immutable Variant after verifying its Plugin contract and hash."""
    url = db_url or os.environ.get(
        "DATABASE_URL", "postgresql://travis@127.0.0.1:5432/nooshare_dev"
    )
    try:
        row = get_experiment_variant(url, variant_id)
    except ExperimentNotFoundError as exc:
        raise _fail(str(exc), EXIT_RUNTIME)
    typer.echo(json.dumps(row.to_dict(), ensure_ascii=False, indent=2))


@experiment_app.command("plan")
def experiment_plan(
    experiment_id: str = typer.Argument(...),
    db_url: str = typer.Option(None, "--db-url"),
) -> None:
    """Resolve one Experiment's versioned ResearchPlan and print its hash.

    A legacy free-form ``research_scope`` is reported as identity-incomplete
    instead of being reinterpreted; nothing is written.
    """
    url = db_url or os.environ.get(
        "DATABASE_URL", "postgresql://travis@127.0.0.1:5432/nooshare_dev"
    )
    try:
        experiment = get_experiment(url, experiment_id)
        plan, completeness = resolve_plan(experiment_scope=experiment.research_scope)
    except ExperimentNotFoundError as exc:
        raise _fail(str(exc), EXIT_RUNTIME)
    except ResearchPlanError as exc:
        raise _fail(f"ResearchPlan contract violation: {exc}", EXIT_USAGE)
    if plan is None:
        typer.echo(json.dumps({
            "experiment_id": experiment_id,
            "identity_completeness": completeness,
            "research_plan": None,
            "research_plan_sha256": None,
            "reason": (
                "the stored research_scope is legacy free-form or absent; historical "
                "rows are preserved and are not comparable until a versioned plan exists"
            ),
        }, ensure_ascii=False, indent=2))
        raise typer.Exit(EXIT_RUNTIME)
    typer.echo(json.dumps({
        "experiment_id": experiment_id,
        "identity_completeness": completeness,
        "research_plan": json.loads(plan.canonical_json()),
        "research_plan_sha256": plan.sha256(),
        "identity_gaps": list(plan.identity_gaps()),
        "digest_fields": list(plan.digest_fields()),
    }, ensure_ascii=False, indent=2))


@experiment_app.command("compare")
def experiment_compare(
    left: str = typer.Option(..., "--left", help="Baseline strategy_run_id"),
    right: str = typer.Option(..., "--right", help="Candidate strategy_run_id"),
    path: str = typer.Option(
        "signal_evaluation", "--path", help="signal_evaluation | portfolio_backtest"
    ),
    verify: bool = typer.Option(
        False, "--verify-identity", help="Also read back and re-verify both runs' identities"
    ),
    db_url: str = typer.Option(None, "--db-url"),
) -> None:
    """Compare two persisted runs under the Experiment Comparison Contract.

    Evidence is read back from the database; the verdict is one of COMPARABLE /
    NOT_COMPARABLE / INCOMPLETE_EVIDENCE / BLOCKED, with every difference
    located by field. Exit is non-zero unless the pair is comparable.
    """
    url = db_url or os.environ.get(
        "DATABASE_URL", "postgresql://travis@127.0.0.1:5432/nooshare_dev"
    )
    if path not in EVALUATION_PATHS:
        raise _fail(f"--path must be one of {EVALUATION_PATHS}", EXIT_USAGE)
    # Identity verification is mandatory, not an option: --verify-identity only
    # decides whether the per-check report is printed. A run whose persisted
    # identity does not re-verify can never enter a comparison group.
    reports = [
        verify_strategy_run_identity(url, left),
        verify_strategy_run_identity(url, right),
    ]
    left_evidence = run_evidence_from_db(url, left)
    right_evidence = run_evidence_from_db(url, right)
    verdict = compare_runs(left_evidence, right_evidence, path=path)
    unverified = [report for report in reports if not report.verified]
    if unverified and verdict.allowed_into_comparison:
        verdict = replace(verdict, status=ComparisonStatus.INCOMPLETE_EVIDENCE)
    payload: dict = {"verdict": verdict.report()}
    payload["identity_verified"] = {
        report.strategy_run_id: report.verified for report in reports
    }
    if verify:
        payload["identity_verification"] = [report.report() for report in reports]
    typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
    if not verdict.allowed_into_comparison or unverified:
        raise typer.Exit(EXIT_RUNTIME)


if __name__ == "__main__":
    app()
