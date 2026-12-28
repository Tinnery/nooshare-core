"""Identity wiring: only a real artifact earns VERIFIED.

Regression cover for a real defect — the identity values were once read from the
variable being assigned, so any artifact-backed run raised UnboundLocalError
before touching the database. The session and the persistence layer are
monkeypatched; only identity resolution is under test.

The attack cases matter as much as the happy path: a caller-supplied string must
never be recorded as VERIFIED, and an artifact built against another Plugin
Contract version must be refused rather than adapted.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from nooshare_core.backtest.historical_runtime.plugin import PLUGIN_CONTRACT_VERSION
from nooshare_core.backtest.historical_runtime.universe import Universe

from nooshare_core.strategy.contract.artifact import PluginArtifact
from nooshare_core.strategy.infrastructure.signal_dataset_writer import (
    SignalValidationError,
    validate_identity,
)
from nooshare_core.strategy.tasks import generate_signal_run as task
from nooshare_core.strategy.tasks.generate_signal_run import (
    SignalRunPreflightError,
    SignalRunRequest,
    generate_signal_run,
)

LISTING = str(uuid.UUID("6f1a2b3c-4d5e-4f60-8a7b-9c0d1e2f3a40"))
START, END = date(2024, 1, 2), date(2024, 1, 31)


class _Fingerprint:
    def to_dict(self) -> dict[str, object]:
        return {
            "source_product": "market.daily_bar_hfq",
            "listing_id": LISTING,
            "date_range": ["2024-01-02", "2024-01-31"],
            "row_count": 20,
            "content_hash": "c" * 64,
        }


class _Session:
    start_date = START
    warmup_start_date = START

    def __iter__(self):
        return iter(())

    def input_fingerprint(self) -> _Fingerprint:
        return _Fingerprint()

    def trading_days_between(self, start: date, end: date) -> int:
        return 0


def _artifact(clean: bool = True, sha: str | None = None, contract: str | None = None):
    return PluginArtifact(
        plugin_id="sma-cross",
        plugin_version="0.2.0",
        path=Path("nooshare_strategy-0.1.0-py3-none-any.whl"),
        sha256=sha or "a" * 64,
        strategy_repo_commit_hash="b" * 40,
        contract_version=contract or PLUGIN_CONTRACT_VERSION,
        tree_clean=clean,
        built_at=datetime.now(UTC),
    )


def _capture(monkeypatch) -> dict[str, object]:
    captured: dict[str, object] = {}
    monkeypatch.setattr(task, "open_market_session", lambda *a, **k: _Session())

    def fake_persist(
        db_url, *, record, signals, dataset, selections=(), decision_days=()
    ):
        captured["record"] = record
        captured["signals"] = signals
        captured["dataset"] = dataset
        captured["selections"] = selections
        captured["decision_days"] = decision_days

    monkeypatch.setattr(task, "persist_strategy_run", fake_persist)
    return captured


def _request(**overrides) -> SignalRunRequest:
    kwargs: dict = {
        "thesis_id": "sma-cross",
        "universe": Universe.of([LISTING]),
        "start_date": START,
        "end_date": END,
        "db_url": "postgresql://unused",
        "st_policy": "st-policy-v2:include-control",
        "params": {"short_window": 5, "long_window": 20},
        "strategy_run_id": "srun-identity",
    }
    kwargs.update(overrides)
    return SignalRunRequest(**kwargs)


def test_artifact_backed_run_is_verified(monkeypatch) -> None:
    captured = _capture(monkeypatch)
    result = generate_signal_run(_request(artifact=_artifact()))

    record = captured["record"]
    assert record.identity_verification == "VERIFIED"
    assert record.strategy_repo_commit_hash == "b" * 40
    assert record.plugin_artifact_sha256 == "a" * 64
    assert record.contract_version == PLUGIN_CONTRACT_VERSION
    assert result.identity_verification == "VERIFIED"


def test_dirty_tree_artifact_is_recorded_unverified(monkeypatch) -> None:
    captured = _capture(monkeypatch)
    generate_signal_run(_request(artifact=_artifact(clean=False)))
    assert captured["record"].identity_verification == "UNVERIFIED"


def test_caller_supplied_strings_can_never_be_verified(monkeypatch) -> None:
    captured = _capture(monkeypatch)
    generate_signal_run(
        _request(
            strategy_repo_commit_hash="test-commit",
            plugin_artifact_sha256="test-sha256",
            contract_version=PLUGIN_CONTRACT_VERSION,
        )
    )
    record = captured["record"]
    assert record.identity_verification == "UNVERIFIED"
    assert record.plugin_artifact_sha256 == "test-sha256"


def test_claiming_verified_with_a_placeholder_is_refused() -> None:
    """The attack case: assert VERIFIED while carrying a fake digest."""
    record = _capture_record(
        identity_verification="VERIFIED",
        plugin_artifact_sha256="test-sha256",
        strategy_repo_commit_hash="test-commit",
    )
    with pytest.raises(SignalValidationError, match="64-char lowercase hex"):
        validate_identity(record)


def test_claiming_verified_with_a_short_commit_is_refused() -> None:
    record = _capture_record(
        identity_verification="VERIFIED",
        plugin_artifact_sha256="a" * 64,
        strategy_repo_commit_hash="xyz",
    )
    with pytest.raises(SignalValidationError, match="real git commit hash"):
        validate_identity(record)


def test_a_stale_contract_version_is_refused_not_adapted(monkeypatch) -> None:
    _capture(monkeypatch)
    with pytest.raises(SignalRunPreflightError, match="Plugin Contract"):
        generate_signal_run(_request(artifact=_artifact(contract="1")))


def _capture_record(**overrides):
    from nooshare_core.strategy.infrastructure.signal_dataset_writer import StrategyRunRecord

    kwargs: dict = {
        "strategy_run_id": "srun-identity",
        "plugin_id": "sma-cross",
        "plugin_version": "0.2.0",
        "strategy_repo_commit_hash": "b" * 40,
        "plugin_artifact_sha256": "a" * 64,
        "contract_version": PLUGIN_CONTRACT_VERSION,
        "identity_verification": "UNVERIFIED",
        "params": {"short_window": 5, "long_window": 20},
        "param_schema_version": "1",
        "universe_listing_ids": (LISTING,),
        "universe_content_hash": Universe.of([LISTING]).content_hash(),
        "start_date": START,
        "end_date": END,
    }
    kwargs.update(overrides)
    return StrategyRunRecord(**kwargs)
