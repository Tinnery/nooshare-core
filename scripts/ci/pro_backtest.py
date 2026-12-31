"""Owner-only, fixed-scope historical backtest against nooshare_dev.

This is not a general SQL runner. It ignores Issue body content, accepts one exact
owner-created Issue title, pins all study parameters in code, and refuses every
database target except nooshare_dev through the existing CI stunnel.
All persisted rows are created by the public Core Strategy and Backtest Tasks.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import uuid
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from nooshare_core.backtest.historical_runtime.plugin import PLUGIN_CONTRACT_VERSION
from nooshare_core.backtest.tasks.evaluate_signal_run import evaluate_signal_run
from nooshare_core.backtest.tasks.run_portfolio_backtest import run_portfolio_backtest
from nooshare_core.config import DEV_DATABASE, EXPECTED_USER, load_settings
from nooshare_core.strategy.contract.artifact import build_plugin_artifact
from nooshare_core.strategy.tasks.generate_signal_run import (
    SignalRunRequest,
    generate_signal_run,
    plan_signal_run,
)
from nooshare_core.strategy.tasks.generate_universe_dataset import (
    GenerateUniverseDatasetRequest,
    generate_universe_dataset,
)
from nooshare_core.strategy.theses.catalog import resolve
from nooshare_core.strategy.theses.zscore_topn.params import ZScoreTopNParams
from nooshare_core.strategy.universes.catalog import resolve as resolve_universe_definition
from nooshare_core.strategy.universes.reader import (
    UniverseDatasetIntegrityError,
    UniverseDatasetNotFoundError,
    UniverseDatasetReader,
)
from nooshare_core.warehouse.database import Database

ISSUE_TITLE = "[pro-pg-backtest]"
RESUME_TITLE_RE = re.compile(r"^\[pro-pg-backtest:resume-(\d+)\]$")
# Reuse the immutable Issue #70 UniverseDataset envelope. The actual
# Strategy/Backtest sample is intentionally limited to the six-month window
# shown by the Strategy Provider's documented signal-generation example.
UNIVERSE_START = date(2021, 1, 4)
UNIVERSE_END = date(2025, 12, 31)
SIGNAL_START = date(2024, 1, 2)
SIGNAL_END = date(2024, 6, 28)
WARMUP_SESSIONS = 250
INITIAL_CASH = Decimal("1000000")
FALLBACK_ALLOCATION = "fixed-fraction:0.10"
HORIZONS = (1, 5, 10, 20)


class RunnerPreflightError(RuntimeError):
    """The owner request, tunnel target, or input coverage failed preflight."""


def _jsonable(value: Any) -> Any:
    if is_dataclass(value):
        return _jsonable(asdict(value))
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list, set, frozenset)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Path):
        return str(value)
    return value


def _write_summary(summary: dict[str, Any]) -> Path:
    root = Path(os.environ.get("RUNNER_TEMP", tempfile.gettempdir()))
    output = root / "nooshare-pro-backtest"
    output.mkdir(parents=True, exist_ok=True)
    path = output / "summary.json"
    path.write_text(
        json.dumps(_jsonable(summary), ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return path


def validate_owner_issue(event: dict[str, Any], actor: str) -> int:
    """Only a newly opened, exact-title Issue by the repository owner is valid."""
    if event.get("action") != "opened":
        raise RunnerPreflightError("only a newly opened owner Issue can start a backtest")
    issue = event.get("issue")
    if not isinstance(issue, dict):
        raise RunnerPreflightError("GitHub Issue event payload is missing")
    title = str(issue.get("title", ""))
    if title != ISSUE_TITLE and RESUME_TITLE_RE.fullmatch(title) is None:
        raise RunnerPreflightError("Issue title is not an authorized Pro Backtest or resume trigger")
    if actor != "Tinnery" or issue.get("user", {}).get("login") != "Tinnery":
        raise RunnerPreflightError("backtest request must be created by the repository owner")
    number = issue.get("number")
    if not isinstance(number, int) or number <= 0:
        raise RunnerPreflightError("GitHub Issue number is invalid")
    return number


def universe_source_issue_number(event: dict[str, Any], run_issue_number: int) -> int:
    """Resolve the immutable UniverseDataset source Issue for a resume request."""
    issue = event.get("issue")
    if not isinstance(issue, dict):
        raise RunnerPreflightError("GitHub Issue event payload is missing")
    title = str(issue.get("title", ""))
    match = RESUME_TITLE_RE.fullmatch(title)
    if match is None:
        return run_issue_number
    source_issue_number = int(match.group(1))
    if source_issue_number <= 0 or source_issue_number >= run_issue_number:
        raise RunnerPreflightError("resume source Issue must be a positive earlier Issue number")
    return source_issue_number


def _database_url(config: Any) -> str:
    """Build the internal task DSN; never print or persist it."""
    user = quote(config.user, safe="")
    password = quote(config.password, safe="")
    auth = f"{user}:{password}" if password else user
    timeout = f"?connect_timeout={config.connect_timeout}" if config.connect_timeout else ""
    return f"postgresql://{auth}@{config.host}:{config.port}/{config.database}{timeout}"


def _validate_dev_tunnel(config: Any) -> None:
    if config.environment != "dev" or config.database != DEV_DATABASE:
        raise RunnerPreflightError("Pro Backtest is restricted to NOOSHARE_ENV=dev / nooshare_dev")
    if config.user != EXPECTED_USER:
        raise RunnerPreflightError("unexpected PostgreSQL session role")
    if config.host != "127.0.0.1" or config.port != 15432:
        raise RunnerPreflightError("database connection must use the existing CI stunnel endpoint")
    if not config.password:
        raise RunnerPreflightError("Pro PostgreSQL password secret is missing")
    if config.primary_write_is_authorized:
        raise RunnerPreflightError("primary write authorization is forbidden in this runner")


def _row_dict(db: Database, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        row = db.query(sql, params).first()
    except Exception as exc:
        match = re.search(r"\bFROM\s+([A-Za-z_][A-Za-z0-9_$.]*)", sql, re.IGNORECASE)
        target = match.group(1) if match else "database identity check"
        detail = _scrub_error(exc, os.environ.get("PGPASSWORD", ""))
        raise RunnerPreflightError(f"read-only PostgreSQL query failed for {target}: {detail}") from None
    if row is None:
        raise RunnerPreflightError("read-only PostgreSQL preflight returned no row")
    return dict(row)


def _table_range(db: Database, table: str, where: str | None = None) -> dict[str, Any]:
    # Identifiers/predicates are fixed constants; no Issue value enters this SQL.
    predicate = f" WHERE {where}" if where else ""
    return _jsonable(
        _row_dict(
            db,
            f"""
            SELECT min(trade_date)::date AS first_date,
                   max(trade_date)::date AS last_date
            FROM {table}{predicate}
            """,
        )
    )


def _optional_inventory(read: Callable[[], Any]) -> dict[str, Any]:
    """Record diagnostic inventory failures without blocking the actual backtest."""
    try:
        return {"status": "available", "data": _jsonable(read())}
    except RunnerPreflightError as exc:
        return {"status": "unavailable", "error": str(exc)}


def _read_data_inventory(db: Database) -> dict[str, Any]:
    identity = _row_dict(
        db,
        """
        SELECT current_database() AS database,
               current_user AS current_user,
               session_user AS session_user,
               current_setting('transaction_read_only') AS transaction_read_only,
               COALESCE((SELECT rolsuper FROM pg_roles WHERE rolname = current_user), true)
                   AS is_superuser,
               current_setting('server_version') AS server_version
        """,
    )
    if identity["database"] != DEV_DATABASE:
        raise RunnerPreflightError("connected PostgreSQL database is not nooshare_dev")
    if identity["current_user"] != EXPECTED_USER or identity["session_user"] != EXPECTED_USER:
        raise RunnerPreflightError("PostgreSQL session identity does not match the expected role")
    if identity["transaction_read_only"] != "on":
        raise RunnerPreflightError("input inventory must use a read-only transaction")
    if identity["is_superuser"]:
        raise RunnerPreflightError("Pro Backtest refuses a superuser database role")

    inventory = {
        "identity": _jsonable(identity),
        "market.daily_bar": _table_range(db, "market.daily_bar"),
        "market.daily_bar_hfq": _table_range(db, "market.daily_bar_hfq"),
        "market.trading_calendar": _table_range(db, "market.trading_calendar"),
        "market.listing": _row_dict(
            db, "SELECT EXISTS(SELECT 1 FROM market.listing) AS has_rows"
        ),
        "indicators.listing_zscore.period_20": _table_range(
            db, "indicators.listing_zscore", "period = 20"
        ),
        # These relations are useful context, but are not inputs to zscore-topn.
        # Missing read grants on them must not prevent the core historical simulation.
        "optional_diagnostics": {
            "indicators.listing_change_point_features": _optional_inventory(
                lambda: _table_range(db, "indicators.listing_change_point_features")
            ),
            "iwen.limit_up": _optional_inventory(
                lambda: _table_range(db, "iwen.limit_up")
            ),
            "strategy_lab.strategy_run": _optional_inventory(
                lambda: _row_dict(
                    db, "SELECT count(*)::bigint AS row_count FROM strategy_lab.strategy_run"
                )
            ),
            "strategy_lab.signal_dataset": _optional_inventory(
                lambda: _row_dict(
                    db, "SELECT count(*)::bigint AS row_count FROM strategy_lab.signal_dataset"
                )
            ),
            "strategy_lab.universe_dataset": _optional_inventory(
                lambda: _row_dict(
                    db, "SELECT count(*)::bigint AS row_count FROM strategy_lab.universe_dataset"
                )
            ),
            "backtest.backtest_run": _optional_inventory(
                lambda: _row_dict(
                    db, "SELECT count(*)::bigint AS row_count FROM backtest.backtest_run"
                )
            ),
            "backtest.run_manifest": _optional_inventory(
                lambda: _row_dict(
                    db, "SELECT count(*)::bigint AS row_count FROM backtest.run_manifest"
                )
            ),
        },
    }

    for name in ("market.daily_bar", "market.daily_bar_hfq", "market.trading_calendar"):
        if inventory[name]["first_date"] is None or inventory[name]["last_date"] is None:
            raise RunnerPreflightError(
                f"required data product is empty or date coverage is unavailable: {name}"
            )
    if not inventory["market.listing"]["has_rows"]:
        raise RunnerPreflightError("market.listing is empty")

    for name in ("market.daily_bar", "market.daily_bar_hfq"):
        if inventory[name]["last_date"] < SIGNAL_END.isoformat():
            raise RunnerPreflightError(f"{name} does not cover the frozen signal period")

    zscore = inventory["indicators.listing_zscore.period_20"]
    if zscore["first_date"] is None or zscore["last_date"] is None:
        raise RunnerPreflightError("period-20 Close ZScore is empty")
    if zscore["first_date"] > SIGNAL_START.isoformat() or zscore["last_date"] < SIGNAL_END.isoformat():
        raise RunnerPreflightError("period-20 Close ZScore does not cover the frozen signal period")

    calendar = inventory["market.trading_calendar"]
    if calendar["first_date"] > UNIVERSE_START.isoformat():
        raise RunnerPreflightError("official trading calendar does not cover Universe warm-up")
    if calendar["last_date"] < SIGNAL_END.isoformat():
        raise RunnerPreflightError("official trading calendar does not cover the signal period")
    return inventory


def _readback(db: Database, backtest_run_id: str) -> dict[str, Any] | None:
    params = {"backtest_run_id": backtest_run_id}
    header = db.query(
        """
        SELECT backtest_run_id, strategy_run_id, start_date::text AS start_date,
               end_date::text AS end_date, initial_cash::text AS initial_cash,
               final_cash::text AS final_cash, final_equity::text AS final_equity,
               total_return::text AS total_return, replayability
        FROM backtest.backtest_run
        WHERE backtest_run_id = :backtest_run_id
        """,
        params,
    ).first()
    if header is None:
        return None

    manifest = db.query(
        """
        SELECT signal_count, order_count, fill_count, rejected_count, trade_count,
               exit_event_count, deviation_count, equity_point_count,
               ledger_entry_count, execution_engine, execution_semantics,
               result_content_hash, finished_at::text AS finished_at,
               published_at::text AS published_at
        FROM backtest.run_manifest
        WHERE backtest_run_id = :backtest_run_id
        """,
        params,
    ).first()
    if manifest is None:
        raise RunnerPreflightError("BacktestRun exists but its immutable RunManifest is missing")

    relation_names = (
        "backtest.order_event",
        "backtest.fill_event",
        "backtest.trade_lifecycle",
        "backtest.equity_point",
        "backtest.cash_ledger",
        "backtest.position_snapshot",
        "backtest.validation_result",
    )
    facts: dict[str, int] = {}
    for relation in relation_names:
        row = _row_dict(
            db,
            f"SELECT count(*)::bigint AS row_count FROM {relation} WHERE backtest_run_id = :backtest_run_id",
            params,
        )
        facts[relation] = int(row["row_count"])

    expected = {
        "backtest.order_event": int(manifest["order_count"]),
        "backtest.fill_event": int(manifest["fill_count"]),
        "backtest.trade_lifecycle": int(manifest["trade_count"]),
        "backtest.equity_point": int(manifest["equity_point_count"]),
        "backtest.cash_ledger": int(manifest["ledger_entry_count"]),
    }
    mismatches = {
        table: {"manifest": count, "readback": facts[table]}
        for table, count in expected.items()
        if count != facts[table]
    }
    if mismatches:
        raise RunnerPreflightError(f"BacktestRun manifest/readback count mismatch: {mismatches}")
    digest = manifest["result_content_hash"]
    if not digest or len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
        raise RunnerPreflightError("published BacktestRun has no canonical result SHA-256")

    strategy_run = _row_dict(
        db,
        """
        SELECT strategy_run_id, plugin_id, plugin_version, identity_verification, status,
               signal_dataset_schema_version AS schema_version,
               signal_dataset_content_hash AS content_hash,
               signal_dataset_row_count AS signal_row_count,
               finished_at::text AS finished_at
        FROM strategy_lab.strategy_run
        WHERE strategy_run_id = :strategy_run_id
        """,
        {"strategy_run_id": str(header["strategy_run_id"])},
    )
    signal_dataset = _row_dict(
        db,
        """
        SELECT strategy_run_id, count(*)::bigint AS row_count,
               min(schema_version) AS schema_version,
               count(DISTINCT schema_version)::integer AS schema_version_count
        FROM strategy_lab.signal_dataset
        WHERE strategy_run_id = :strategy_run_id
        GROUP BY strategy_run_id
        """,
        {"strategy_run_id": str(header["strategy_run_id"])},
    )
    if int(signal_dataset["row_count"]) != int(strategy_run["signal_row_count"]):
        raise RunnerPreflightError("StrategyRun signal row count differs from SignalDataset readback")
    if int(signal_dataset["schema_version_count"]) != 1 or signal_dataset["schema_version"] != strategy_run["schema_version"]:
        raise RunnerPreflightError("StrategyRun and SignalDataset schema versions do not match")

    return {
        "backtest_run": _jsonable(dict(header)),
        "run_manifest": _jsonable(dict(manifest)),
        "fact_rows": facts,
        "strategy_run": _jsonable(strategy_run),
        "signal_dataset": _jsonable(signal_dataset),
        "manifest_readback_counts_match": True,
    }


def _stage(name: str) -> None:
    """Emit a durable stage marker before long-running database work."""
    print(f"PRO_BACKTEST_STAGE={name}", flush=True)


def _reuse_universe_dataset(
    db_url: str,
    dataset_id: str,
) -> dict[str, Any] | None:
    """Load and verify an immutable UniverseDataset left by an interrupted run.

    A resume may reuse an earlier publication only when its definition, range,
    source product fingerprint, and membership hash are all independently
    verifiable. A conflicting or corrupt publication is never overwritten.
    """
    reader = UniverseDatasetReader(db_url)
    try:
        header = reader.header(dataset_id)
    except UniverseDatasetNotFoundError:
        return None

    try:
        dataset = reader.get(dataset_id)
    except UniverseDatasetIntegrityError as exc:
        raise RunnerPreflightError(
            f"existing UniverseDataset failed integrity verification: {exc}"
        ) from None

    definition = resolve_universe_definition("a-share-common-stocks")
    if (
        header.definition_id != definition.definition_id
        or header.definition_version != definition.version
        or header.definition_sha256 != definition.definition_sha256()
        or header.start_date != UNIVERSE_START
        or header.end_date != UNIVERSE_END
        or header.temporal_semantics != "valid_time"
    ):
        raise RunnerPreflightError(
            "existing UniverseDataset does not match the fixed Pro Backtest definition and date window"
        )

    listing_fingerprints = [
        item for item in header.source_fingerprints
        if item.get("source_product") == "market.listing"
        and item.get("requested_start") == UNIVERSE_START.isoformat()
        and item.get("requested_end") == UNIVERSE_END.isoformat()
    ]
    if len(listing_fingerprints) != 1:
        raise RunnerPreflightError(
            "existing UniverseDataset does not contain one matching market.listing source fingerprint"
        )

    return {
        "universe_dataset_id": header.universe_dataset_id,
        "definition_id": header.definition_id,
        "definition_version": header.definition_version,
        "definition_sha256": header.definition_sha256,
        "start_date": header.start_date.isoformat(),
        "end_date": header.end_date.isoformat(),
        "temporal_semantics": header.temporal_semantics,
        "membership_content_hash": header.membership_content_hash,
        "member_interval_count": dataset.member_interval_count,
        "distinct_listing_count": dataset.distinct_listing_count,
        "considered_listing_count": None,
        "builder_semantics_version": header.builder_semantics_version,
        "exclusion_summary": dict(header.exclusion_summary),
        "source_fingerprints": list(header.source_fingerprints),
        "strategy_repo_commit_hash": header.strategy_repo_commit_hash,
        "reused_existing_publication": True,
    }


def _scrub_error(exc: Exception, password: str) -> str:
    message = str(exc)
    if password:
        message = message.replace(password, "[REDACTED]")
    message = re.sub(
        r"postgresql(?:\+psycopg)?://[^\s'\"<>]+",
        "[DATABASE_URL_REDACTED]",
        message,
        flags=re.IGNORECASE,
    )
    return message[:3000]


def run_backtest(event: dict[str, Any], actor: str) -> dict[str, Any]:
    issue_number = validate_owner_issue(event, actor)
    universe_source_issue = universe_source_issue_number(event, issue_number)
    config = load_settings().postgres
    _validate_dev_tunnel(config)
    db_url = _database_url(config)

    strategy_run_id = f"srun-pro-backtest-{issue_number}"
    evaluation_run_id = f"seval-pro-backtest-{issue_number}"
    backtest_run_id = f"bt-pro-backtest-{issue_number}"
    universe_dataset_id = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"nooshare-core:pro-backtest:{universe_source_issue}:universe",
        )
    )

    params = ZScoreTopNParams(
        zscore_type="close",
        period=20,
        entry_threshold=2.0,
        top_n=10,
        cooldown_days=21,
        stop_loss_pct=None,
        max_positions=3,
        hold_days=5,
        verification_window_days=7,
    )
    result: dict[str, Any] = {
        "status": "running",
        "issue_number": issue_number,
        "universe_source_issue_number": universe_source_issue,
        "database": DEV_DATABASE,
        "database_role": EXPECTED_USER,
        "execution_mode": "historical-simulation-only",
        "live_order_routing": False,
        "universe_window": [UNIVERSE_START.isoformat(), UNIVERSE_END.isoformat()],
        "signal_window": [SIGNAL_START.isoformat(), SIGNAL_END.isoformat()],
        "warmup_sessions": WARMUP_SESSIONS,
        "strategy": "zscore-topn",
        "parameters": params.canonical(),
        "initial_cash": str(INITIAL_CASH),
        "strategy_run_id": strategy_run_id,
        "evaluation_run_id": evaluation_run_id,
        "backtest_run_id": backtest_run_id,
        "universe_dataset_id": universe_dataset_id,
    }

    _stage("input_inventory")
    with Database(config) as db:
        result["input_inventory"] = _read_data_inventory(db)
        _stage("existing_backtest_readback")
        existing = _readback(db, backtest_run_id)
        if existing is not None:
            result["backtest_readback"] = existing
            result["status"] = "already-published"
            return result

    spec = resolve("zscore-topn")
    with tempfile.TemporaryDirectory(prefix="nooshare-pro-backtest-") as temp_dir:
        _stage("plugin_artifact_build")
        artifact = build_plugin_artifact(
            "zscore-topn",
            spec.plugin_version,
            contract_version=PLUGIN_CONTRACT_VERSION,
            output_dir=Path(temp_dir),
            require_clean_tree=True,
        )
        if not artifact.identity_is_verifiable:
            raise RunnerPreflightError("Strategy plugin artifact identity is not verifiable")
        result["plugin_artifact"] = {
            "plugin_id": artifact.plugin_id,
            "plugin_version": artifact.plugin_version,
            "sha256": artifact.sha256,
            "strategy_repo_commit_hash": artifact.strategy_repo_commit_hash,
            "contract_version": artifact.contract_version,
            "tree_clean": artifact.tree_clean,
        }

        _stage("universe_dataset_lookup")
        reused_universe = _reuse_universe_dataset(db_url, universe_dataset_id)
        if reused_universe is None and universe_source_issue < issue_number:
            raise RunnerPreflightError(
                "resume source UniverseDataset is missing; refusing to generate a replacement"
            )
        if reused_universe is None:
            _stage("universe_dataset_generation")
            universe = generate_universe_dataset(
                GenerateUniverseDatasetRequest(
                    definition_id="a-share-common-stocks",
                    start_date=UNIVERSE_START,
                    end_date=UNIVERSE_END,
                    db_url=db_url,
                    dataset_id=universe_dataset_id,
                    strategy_repo_commit_hash=artifact.strategy_repo_commit_hash,
                )
            )
            result["universe_dataset"] = universe.to_dict()
            result["universe_dataset_reused"] = False
        else:
            result["universe_dataset"] = reused_universe
            result["universe_dataset_reused"] = True

        request = SignalRunRequest(
            thesis_id="zscore-topn",
            start_date=SIGNAL_START,
            end_date=SIGNAL_END,
            db_url=db_url,
            params=params.canonical(),
            universe_dataset_id=universe_dataset_id,
            strategy_run_id=strategy_run_id,
            warmup_days=WARMUP_SESSIONS,
            exit_policy="signal-exits",
            st_policy="st-policy-v2:include-control",
            artifact=artifact,
            strategy_repo_commit_hash=artifact.strategy_repo_commit_hash,
            plugin_artifact_sha256=artifact.sha256,
            contract_version=artifact.contract_version,
        )
        _stage("signal_run_plan")
        plan = plan_signal_run(request)
        result["strategy_plan"] = plan.to_dict()
        _stage("signal_run_generation")
        signal_run = generate_signal_run(request)
        result["strategy_run"] = signal_run.to_dict()

    if signal_run.entry_count <= 0 or signal_run.signal_count <= 0:
        raise RunnerPreflightError("ZScore Top-N produced no ENTRY signals; backtest was not started")

    _stage("signal_evaluation")
    try:
        evaluation = evaluate_signal_run(
            db_url,
            strategy_run_id,
            evaluation_run_id=evaluation_run_id,
            horizons=HORIZONS,
        )
        result["signal_evaluation"] = {
            "status": "published",
            "summary": evaluation.summary(),
            "result_content_hash": evaluation.result_content_hash,
            "publication": evaluation.publication,
        }
    except Exception as exc:  # noqa: BLE001 - separate Evaluation is not Portfolio PnL
        result["signal_evaluation"] = {
            "status": "failed",
            "error_type": type(exc).__name__,
            "error": _scrub_error(exc, config.password),
        }

    _stage("portfolio_backtest")
    allocation = None if signal_run.selection_row_count > 0 else FALLBACK_ALLOCATION
    outcome = run_portfolio_backtest(
        db_url,
        strategy_run_id,
        backtest_run_id=backtest_run_id,
        initial_cash=INITIAL_CASH,
        allocation=allocation,
        start_date=SIGNAL_START,
        end_date=SIGNAL_END,
        exit_policy="signal-exits",
        limit_rule_policy="strict",
    )
    result["portfolio_backtest"] = {
        "summary": outcome.summary(),
        "publication": outcome.publication,
        "validation_passed": outcome.validation_passed,
        "failed_checks": list(outcome.failed_checks),
        "counts": _jsonable(asdict(outcome.counts)),
        "execution": {
            "engine": outcome.manifest.execution_engine,
            "replayability": outcome.manifest.replayability.value,
            "universe_size": outcome.manifest.universe_size,
            "signal_count": outcome.manifest.signal_count,
            "order_count": outcome.manifest.order_count,
            "fill_count": outcome.manifest.fill_count,
            "trade_count": outcome.manifest.trade_count,
            "rejected_count": outcome.manifest.rejected_count,
            "final_cash": str(outcome.manifest.final_cash),
            "final_equity": str(outcome.manifest.final_equity),
            "result_content_hash": outcome.manifest.result_content_hash,
        },
        "allocation": "equal-weight selection snapshots" if allocation is None else allocation,
    }

    _stage("backtest_readback")
    with Database(config) as db:
        readback = _readback(db, backtest_run_id)
    if readback is None:
        raise RunnerPreflightError("BacktestRun publication did not survive database readback")
    result["backtest_readback"] = readback
    if not outcome.validation_passed:
        raise RunnerPreflightError(
            "Backtest result failed canonical validation: " + ", ".join(outcome.failed_checks)
        )
    result["status"] = "succeeded"
    _stage("completed")
    return result


def main() -> int:
    summary: dict[str, Any] = {
        "status": "failed",
        "started_at_utc": datetime.utcnow().replace(microsecond=0).isoformat() + "Z",
    }
    password = os.environ.get("PGPASSWORD", "")
    try:
        event_path = os.environ.get("GITHUB_EVENT_PATH", "")
        if not event_path:
            raise RunnerPreflightError("GITHUB_EVENT_PATH is missing")
        event = json.loads(Path(event_path).read_text(encoding="utf-8"))
        summary.update(run_backtest(event, os.environ.get("GITHUB_ACTOR", "")))
        print(json.dumps(_jsonable(summary), ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    except Exception as exc:  # noqa: BLE001 - failure summary is sanitized
        summary.update(
            {
                "status": "failed",
                "error_type": type(exc).__name__,
                "error": _scrub_error(exc, password),
            }
        )
        print(
            json.dumps(_jsonable(summary), ensure_ascii=False, indent=2, sort_keys=True),
            file=sys.stderr,
        )
        return 1
    finally:
        summary["finished_at_utc"] = datetime.utcnow().replace(microsecond=0).isoformat() + "Z"
        _write_summary(summary)


if __name__ == "__main__":
    raise SystemExit(main())
