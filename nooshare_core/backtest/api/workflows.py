"""Convenience business entry points for Backtest Host operations."""

from __future__ import annotations

import os
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from nooshare_core.backtest.historical_runtime.signal_evaluation import DEFAULT_HORIZONS
from nooshare_core.backtest.historical_runtime.market_loader import SOURCE_HFQ
from nooshare_core.backtest.tasks.evaluate_signal_run import (
    SignalEvaluationOutcome,
    evaluate_signal_run,
)
from nooshare_core.backtest.tasks.run_portfolio_backtest import (
    PortfolioBacktestOutcome,
    run_portfolio_backtest,
)


def _default_db_url(db_url: str | None) -> str:
    return db_url or os.environ.get(
        "DATABASE_URL", "postgresql://travis@127.0.0.1:5432/nooshare_dev"
    )


def _as_date(value: date | str | None) -> date | None:
    if value is None or isinstance(value, date):
        return value
    return date.fromisoformat(value)


def evaluate_signals(
    *,
    strategy_run_id: str,
    db_url: str | None = None,
    horizons: tuple[int, ...] = DEFAULT_HORIZONS,
    listing_ids: tuple[str, ...] | None = None,
    start_date: date | str | None = None,
    end_date: date | str | None = None,
    evaluation_run_id: str | None = None,
    source_product: str = SOURCE_HFQ,
) -> SignalEvaluationOutcome:
    """Evaluate a published Signal Dataset (research only, no account/ledger)."""
    return evaluate_signal_run(
        _default_db_url(db_url),
        strategy_run_id,
        evaluation_run_id=evaluation_run_id or f"eval-{uuid.uuid4().hex[:12]}",
        horizons=tuple(horizons),
        listing_ids=listing_ids,
        start_date=_as_date(start_date),
        end_date=_as_date(end_date),
        source_product=source_product,
    )


def run_portfolio(
    *,
    strategy_run_id: str,
    db_url: str | None = None,
    backtest_run_id: str | None = None,
    initial_cash: Decimal | str | int = Decimal("100000"),
    allocation: Any = None,
    allocation_policy: Any = None,
    start_date: date | str | None = None,
    end_date: date | str | None = None,
    listing_ids: tuple[str, ...] | None = None,
    cost_model: Any = None,
    rules: Any = None,
    exit_policy: str | None = None,
    limit_rule_policy: str = "strict",
    max_gap_up_pct: float | None = None,
    plugin_artifact_path: str | Path | None = None,
    plugin_entry_point: str | None = None,
) -> PortfolioBacktestOutcome:
    """Run one portfolio backtest and publish immutable Backtest facts."""
    if allocation is not None and allocation_policy is not None:
        raise ValueError("pass only one of allocation / allocation_policy")
    return run_portfolio_backtest(
        _default_db_url(db_url),
        strategy_run_id,
        backtest_run_id=backtest_run_id or f"btrun-{uuid.uuid4().hex[:12]}",
        initial_cash=Decimal(initial_cash),
        allocation=allocation if allocation is not None else allocation_policy,
        start_date=_as_date(start_date),
        end_date=_as_date(end_date),
        listing_ids=listing_ids,
        cost_model=cost_model,
        rules=rules,
        exit_policy=exit_policy,
        limit_rule_policy=limit_rule_policy,
        max_gap_up_pct=max_gap_up_pct,
        plugin_artifact_path=plugin_artifact_path,
        plugin_entry_point=plugin_entry_point,
    )


__all__ = ["evaluate_signals", "run_portfolio"]
