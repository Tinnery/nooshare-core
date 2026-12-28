"""Compatibility persistence adapter for Signal Datasets and legacy RunPackage."""

from __future__ import annotations

import hashlib
import json
import logging

from nooshare_core.strategy.signals.publication import (
    StrategyRunConflictError,
    persist_strategy_run,
    publish_strategy_run,
)
from nooshare_core.warehouse.repositories.strategy.legacy_persistence import (
    persist_run_package as _persist_run_package_rows,
)

log = logging.getLogger(__name__)

EXPERIMENT_KEY = "zscore-v2"


def _sha256(canonical: str) -> str:
    return hashlib.sha256(canonical.encode()).hexdigest()


def _canonical_json(obj) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def persist_run_package(
    package: dict,
    *,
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
    """Persist one legacy RunPackage through the Warehouse repository."""
    warmup = start_date if warmup_start_date is None else warmup_start_date
    variant_key = _sha256(_canonical_json(params))[:8]
    config_sha256 = _sha256(_canonical_json(params))
    universe_sha256 = _sha256(
        _canonical_json(
            {
                "rule": universe_rule,
                "members": sorted(universe_members),
                "start_date": str(start_date),
                "end_date": str(end_date),
                "warmup_start_date": str(warmup),
            }
        )
    )
    result = _persist_run_package_rows(
        package,
        experiment_key=EXPERIMENT_KEY,
        variant_key=variant_key,
        config_sha256=config_sha256,
        universe_sha256=universe_sha256,
        params=params,
        input_manifest=input_manifest,
        universe_members=universe_members,
        universe_rule=universe_rule,
        start_date=start_date,
        end_date=end_date,
        warmup_start_date=warmup_start_date,
        strategy_commit=strategy_commit,
        backtest_commit=backtest_commit,
    )
    log.info(
        "run %s 已持久化: signals=%d orders=%d fills=%d trades=%d equity=%d",
        package["run"]["run_id"],
        len(package["signals"]),
        len(package["backtest_result"]["orders"]),
        len(package["backtest_result"]["fills"]),
        len(package["backtest_result"]["trades"]),
        len(package["backtest_result"]["equity_curve"]),
    )
    return result


__all__ = [
    "EXPERIMENT_KEY",
    "StrategyRunConflictError",
    "persist_run_package",
    "persist_strategy_run",
    "publish_strategy_run",
]
