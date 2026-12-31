"""The formal Portfolio Task with a pinned plugin artifact (contract v3).

The Task's own semantics are orchestration: Preflight order (artifact verified
BEFORE any market data is loaded), plugin hand-off to the canonical runner,
artifact bytes embedded in the Evidence Bundle, publication. The PostgreSQL
boundary is replaced with in-memory fakes here; the real-PostgreSQL path is
exercised by the 101 integration profile, never against a shared database.
"""

from __future__ import annotations

import importlib
import sys
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from nooshare_core.backtest.historical_runtime.execution_facts import FactCounts
from nooshare_core.backtest.historical_runtime.kernel_execution import ListingIdentity
from nooshare_core.backtest.historical_runtime.manifest import Replayability
from nooshare_core.backtest.historical_runtime.market_loader import PgListingIdentities
from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction, StrategyRunRef
from nooshare_core.backtest.historical_runtime.pg import RunPublication
from nooshare_core.backtest.historical_runtime.plugin_artifact import (
    ArtifactPreflightError,
    recover_plugin_artifact,
    sha256_file,
)
from nooshare_core.backtest.historical_runtime.signal_dataset import (
    SIGNAL_DATASET_SCHEMA_VERSION_V2,
    Selection,
    SignalDataset,
)
from tests.backtest.builders.b0_market_inputs import (
    B0_LISTING,
    DualSeriesFixture,
    build_dual_series_fixture,
)
from tests.backtest.builders.plugin_wheel import build_wheel
from tests.backtest.builders.validated_test_runners import FixtureCanonicalPortfolioRunner

# tasks/__init__ re-exports the function of the same name; fetch the module.
task_module = importlib.import_module("nooshare_core.backtest.tasks.run_portfolio_backtest")

PACKAGE = "plugin_task_fixture"
SRUN = "srun-task"
JAN02, JAN05 = date(2024, 1, 2), date(2024, 1, 5)

EXIT_ON_JAN05_SOURCE = '''
from datetime import date
from nooshare_core.backtest.historical_runtime.models import IntentType, TradeIntent


class TaskThesis:
    PLUGIN_ID = "task-thesis"
    PLUGIN_VERSION = "0.1.0"

    def __init__(self, strategy_run_id, params):
        self.strategy_run_id = strategy_run_id
        self.params = dict(params)

    def plugin_id(self):
        return self.PLUGIN_ID

    def plugin_version(self):
        return self.PLUGIN_VERSION

    def generate_signals(self, context):
        return []

    def manage_positions(self, context, portfolio_snapshot):
        if context.as_of_date == date(2024, 1, 5) and self.params.get("exit_on") == "2024-01-05":
            return [TradeIntent(IntentType.EXIT, "000001.SZ", "fixture_exit")]
        return []
'''


class _FakeReader:
    """Stands in for PgSignalDatasetReader: same three methods, no database."""

    def __init__(self, dataset: SignalDataset, ref, params: dict) -> None:
        self._dataset, self._ref, self._params = dataset, ref, params

    def read_strategy_run_ref(self, strategy_run_id: str):
        assert strategy_run_id == SRUN
        return self._ref

    def read_strategy_run_params(self, strategy_run_id: str):
        assert strategy_run_id == SRUN
        return self._params

    def read(self, strategy_run_id: str) -> SignalDataset:
        assert strategy_run_id == SRUN
        return self._dataset


class _Harness:
    """Wires the Task to fakes and records what each collaborator was asked."""

    def __init__(self, monkeypatch, dual: DualSeriesFixture, dataset, ref, params, wheel):

        self.loader_calls: list[str] = []
        self.published: list[tuple] = []
        self.dual = dual
        monkeypatch.setattr(
            task_module, "PgSignalDatasetReader", lambda db_url: _FakeReader(dataset, ref, params)
        )
        monkeypatch.setattr(task_module, "load_dual_universe_clocks", self._load_clocks)
        monkeypatch.setattr(task_module, "load_listing_identities", self._identities)
        monkeypatch.setattr(task_module, "load_limit_rules", self._limits)
        monkeypatch.setattr(task_module, "load_trading_status", self._status)
        monkeypatch.setattr(task_module, "load_corporate_actions", self._ca)
        monkeypatch.setattr(task_module, "publish_run", self._publish)
        # Hand-built fixture clocks carry test_fixture seals; the production
        # runner (rightly) only accepts loader-sealed clocks, so the Task is
        # pointed at the test-only subclass that switches that one gate.
        monkeypatch.setattr(
            task_module, "CanonicalPortfolioRunner", FixtureCanonicalPortfolioRunner
        )
        self.wheel = wheel

    def _load_clocks(self, db_url, universe, start, end):
        self.loader_calls.append("clocks")
        return self.dual.research_clock(), self.dual.execution_clock()

    def _identities(self, db_url, listings, start, end):
        self.loader_calls.append("identities")
        return PgListingIdentities(
            identities={B0_LISTING: ListingIdentity(B0_LISTING, "sh", "688001")},
            st_intervals={},
        )

    def _limits(self, *args):
        self.loader_calls.append("limits")
        return None

    def _status(self, *args):
        self.loader_calls.append("status")
        return None

    def _ca(self, *args):
        self.loader_calls.append("corporate_actions")
        return []

    def _publish(self, db_url, run, manifest, result, checks, *, initial_cash=None):
        self.published.append((run, manifest, result, list(checks)))
        return RunPublication(manifest.backtest_run_id, "published", "digest"), FactCounts()

    def run(self, **overrides):
        kwargs = dict(
            db_url="postgresql://unused.invalid/no_db",
            strategy_run_id=SRUN,
            backtest_run_id="bt-task",
            initial_cash=Decimal("100000"),
            allocation="fixed-shares:100",
            end_date=date(2024, 1, 8),  # the dataset's own range is a single day
            plugin_artifact_path=self.wheel,
            plugin_entry_point=f"{PACKAGE}.thesis:TaskThesis",
        )
        kwargs.update(overrides)
        return task_module.run_portfolio_backtest(**kwargs)


def _dataset(*actions) -> SignalDataset:
    return SignalDataset.of(
        [Signal(SRUN, B0_LISTING, day, action) for day, action in actions], strategy_run_id=SRUN
    )


@pytest.fixture(autouse=True)
def _isolate_imports():
    for name in [m for m in sys.modules if m == PACKAGE or m.startswith(PACKAGE + ".")]:
        del sys.modules[name]
    yield
    for name in [m for m in sys.modules if m == PACKAGE or m.startswith(PACKAGE + ".")]:
        del sys.modules[name]
    import zipimport

    zipimport._zip_directory_cache.clear()  # type: ignore[attr-defined]


@pytest.fixture
def setup(monkeypatch, tmp_path: Path):
    dual = build_dual_series_fixture()
    dataset = _dataset((JAN02, SignalAction.ENTRY))
    wheel = build_wheel(tmp_path / "art", EXIT_ON_JAN05_SOURCE, name=PACKAGE)
    ref = StrategyRunRef(
        strategy_run_id=SRUN,
        schema_version=dataset.schema_version,
        content_hash=dataset.content_hash(),
        plugin_artifact_hash=sha256_file(wheel),
        strategy_repo_commit="c" * 40,
        contract_version="3",
        plugin_id="task-thesis",
        plugin_version="0.1.0",
    )
    harness = _Harness(monkeypatch, dual, dataset, ref, {"exit_on": "2024-01-05"}, wheel)
    return harness, dataset, ref, wheel, monkeypatch


# A plugin whose manage_positions fails the test if the Host ever calls it.
_MANAGE_SIGNATURE = "    def manage_positions(self, context, portfolio_snapshot):\n"
_EXPLODE_LINE = (
    "        raise AssertionError("
    "'manage_positions was called under a policy that never calls it')\n"
)
EXPLODE_IF_CALLED_SOURCE = EXIT_ON_JAN05_SOURCE.replace(
    _MANAGE_SIGNATURE, _MANAGE_SIGNATURE + _EXPLODE_LINE
)


def _wire(monkeypatch, tmp_path: Path, dataset: SignalDataset, source: str, params: dict):
    """A harness whose StrategyRun pins a wheel built from ``source``."""
    wheel = build_wheel(tmp_path / "art", source, name=PACKAGE)
    ref = StrategyRunRef(
        strategy_run_id=SRUN,
        schema_version=dataset.schema_version,
        content_hash=dataset.content_hash(),
        plugin_artifact_hash=sha256_file(wheel),
        strategy_repo_commit="c" * 40,
        contract_version="3",
        plugin_id="task-thesis",
        plugin_version="0.1.0",
    )
    harness = _Harness(monkeypatch, build_dual_series_fixture(), dataset, ref, params, wheel)
    return harness, wheel, ref


def _snapshot(*days: date) -> SignalDataset:
    """A v2 selection snapshot: every day selects the listing at rank 1."""
    return SignalDataset.of(
        [],
        strategy_run_id=SRUN,
        schema_version=SIGNAL_DATASET_SCHEMA_VERSION_V2,
        selections=[Selection(day, B0_LISTING, 1) for day in days],
        decision_days=list(days),
    )


def _assert_plugin_drove(manifest, *, snapshot: bool = False) -> None:
    semantics = manifest.execution_semantics
    assert semantics["exit_policy"] == "manage_positions"
    assert semantics["decision_model"].endswith("+manage_positions")
    assert semantics["plugin"]["plugin_id"] == "task-thesis"
    if snapshot:
        # Jan05 is also a snapshot decision day that re-selects the listing:
        # the plugin's EXIT displaces that re-selection, disclosed as such.
        assert semantics["plugin"]["intents"] == {"exit_exit_overrides_entry": 1}
    else:
        assert semantics["plugin"]["intents"] == {"exit_exit": 1}
    assert manifest.exit_event_count == 1
    assert manifest.final_positions == {}


def _assert_plugin_never_ran(manifest, *, decision_model: str) -> None:
    semantics = manifest.execution_semantics
    assert "plugin" not in semantics
    assert semantics["decision_model"] == decision_model
    # The ENTRY is still open at the end: nothing but the dataset acted, and
    # the dataset here has no EXIT.
    assert manifest.exit_event_count == 0
    assert list(manifest.final_positions) == [B0_LISTING]
    # An artifact that was loaded but not called is not a consumed input: it is
    # neither disclosed nor required, and the run is still fully replayable.
    names = {item["name"] for item in manifest.input_evidence_bundle["items"]}
    assert "plugin_artifact" not in names and "strategy_run_params" not in names
    assert manifest.replayability == Replayability.FULL


# --- exit policy decides whether the plugin is called (both dataset kinds) ----


def test_event_dataset_manage_positions_without_plugin_is_rejected(setup) -> None:
    harness, *_ = setup
    with pytest.raises(task_module.ExitPolicyError, match="requires a verified"):
        harness.run(
            plugin_artifact_path=None, plugin_entry_point=None, exit_policy="manage_positions"
        )


def test_snapshot_manage_positions_without_plugin_is_rejected(setup, monkeypatch, tmp_path) -> None:
    harness, *_ = _wire(
        monkeypatch, tmp_path, _snapshot(JAN02, JAN05), EXPLODE_IF_CALLED_SOURCE, {}
    )
    # The snapshot branch used to bypass the exit-policy Preflight entirely.
    with pytest.raises(task_module.ExitPolicyError, match="requires a verified"):
        harness.run(
            allocation=None, plugin_artifact_path=None, plugin_entry_point=None,
            exit_policy="manage_positions",
        )


def test_event_dataset_hold_to_end_never_calls_the_plugin(setup, monkeypatch, tmp_path) -> None:
    harness, *_ = _wire(monkeypatch, tmp_path, _dataset((JAN02, SignalAction.ENTRY)),
                        EXPLODE_IF_CALLED_SOURCE, {})
    outcome = harness.run(exit_policy="hold-to-end")  # artifact loaded, must not be called
    _assert_plugin_never_ran(outcome.manifest, decision_model="signal_events")
    assert outcome.manifest.execution_semantics["exit_policy"] == "hold-to-end"


def test_event_dataset_signal_exits_executes_only_dataset_exits(
    setup, monkeypatch, tmp_path
) -> None:
    dataset = _dataset((JAN02, SignalAction.ENTRY), (JAN05, SignalAction.EXIT))
    harness, *_ = _wire(monkeypatch, tmp_path, dataset, EXPLODE_IF_CALLED_SOURCE, {})
    outcome = harness.run(exit_policy="signal-exits")
    manifest = outcome.manifest
    semantics = manifest.execution_semantics
    assert "plugin" not in semantics
    assert semantics["decision_model"] == "signal_events"
    assert semantics["exit_policy"] == "signal-exits"
    assert manifest.exit_event_count == 1  # the dataset's own EXIT on Jan05
    assert manifest.final_positions == {}
    assert manifest.replayability == Replayability.FULL


def test_snapshot_manage_positions_calls_the_real_plugin_adapter(
    setup, monkeypatch, tmp_path
) -> None:
    harness, wheel, ref = _wire(
        monkeypatch,
        tmp_path,
        _snapshot(JAN02, JAN05),
        EXIT_ON_JAN05_SOURCE,
        {"exit_on": "2024-01-05"},
    )
    outcome = harness.run(allocation=None, exit_policy="manage_positions")
    _assert_plugin_drove(outcome.manifest, snapshot=True)
    assert (
        outcome.manifest.execution_semantics["decision_model"]
        == "selection_snapshot+manage_positions"
    )
    raw, row = recover_plugin_artifact(outcome.manifest.input_evidence_bundle)
    assert row["wheel_sha256"] == ref.plugin_artifact_hash == sha256_file(wheel)
    assert outcome.manifest.replayability == Replayability.FULL
    assert outcome.manifest.input_evidence_bundle["plugin_driven"] is True


def test_event_dataset_manage_positions_calls_the_real_plugin_adapter(setup) -> None:
    harness, *_ = setup
    _assert_plugin_drove(harness.run(exit_policy="manage_positions").manifest)


def test_snapshot_with_a_pinned_plugin_and_no_policy_calls_it(setup, monkeypatch, tmp_path) -> None:
    harness, *_ = _wire(
        monkeypatch, tmp_path, _snapshot(JAN02, JAN05), EXPLODE_IF_CALLED_SOURCE, {}
    )
    # Pinning a portfolio-aware artifact without stating a policy resolves to
    # manage_positions — the only policy that may call it — so the exploding
    # plugin proves the call happened (and fails the run loudly if it should not).
    with pytest.raises(AssertionError, match="manage_positions was called"):
        harness.run(allocation=None)


def test_snapshot_hold_to_end_never_calls_the_plugin(setup, monkeypatch, tmp_path) -> None:
    harness, *_ = _wire(
        monkeypatch, tmp_path, _snapshot(JAN02, JAN05), EXPLODE_IF_CALLED_SOURCE, {}
    )
    outcome = harness.run(allocation=None, exit_policy="hold-to-end")
    _assert_plugin_never_ran(outcome.manifest, decision_model="selection_snapshot")
    assert outcome.manifest.execution_semantics["exit_policy"] == "hold-to-end"


def test_task_runs_plugin_and_publishes_with_full_replayability(setup) -> None:
    harness, dataset, ref, wheel, _ = setup
    outcome = harness.run()

    assert outcome.publication == "published"
    assert outcome.validation_passed, outcome.failed_checks
    manifest = outcome.manifest
    assert manifest.execution_semantics["decision_model"] == "signal_events+manage_positions"
    assert manifest.execution_semantics["exit_policy"] == "manage_positions"  # ENTRY-only dataset
    assert manifest.execution_semantics["plugin"]["plugin_id"] == "task-thesis"
    assert manifest.execution_semantics["plugin"]["intents"] == {"exit_exit": 1}
    assert manifest.fill_count == 2  # ENTRY (dataset) + EXIT (plugin), both via the kernel
    assert manifest.exit_event_count == 1
    assert manifest.final_positions == {}

    # The formal Portfolio Task exposes the canonical engine's complete
    # performance summary, not only the final cash/equity values.
    metrics = dict(outcome.performance_metrics)
    assert metrics["final_nav"] > 0
    assert metrics["total_return"] == pytest.approx(metrics["final_nav"] - 1.0)
    assert metrics["trading_days"] > 0
    assert metrics["equity_samples"] == metrics["trading_days"]
    summary = outcome.summary()
    assert "performance_metrics:" in summary
    assert "max_drawdown=" in summary
    assert "sharpe_ratio=" in summary
    assert "trading_days=" in summary

    # Artifact bytes were embedded before publication -> every input recoverable.
    assert manifest.replayability == Replayability.FULL
    assert manifest.input_evidence_bundle["limitations"] == []
    run, published_manifest, _, _ = harness.published[0]
    assert published_manifest is manifest
    raw, row = recover_plugin_artifact(manifest.input_evidence_bundle)
    assert zipfile.is_zipfile(wheel)
    assert row["wheel_sha256"] == ref.plugin_artifact_hash == sha256_file(wheel)
    assert len(raw) == wheel.stat().st_size
    assert run.strategy_run_ref.contract_version == "3"
    assert outcome.summary().count("\n") >= 8


def test_artifact_is_verified_before_any_market_data_is_loaded(setup) -> None:
    harness, dataset, ref, wheel, monkeypatch = setup
    object.__setattr__(ref, "plugin_artifact_hash", "0" * 64)  # stale digest on the StrategyRun
    with pytest.raises(ArtifactPreflightError, match="digest mismatch"):
        harness.run()
    assert harness.loader_calls == []  # nothing loaded, nothing published
    assert harness.published == []


def test_artifact_without_entry_point_is_a_spec_error(setup) -> None:
    harness, *_ = setup
    with pytest.raises(task_module.PluginArtifactSpecError, match="together"):
        harness.run(plugin_entry_point=None)
    with pytest.raises(task_module.PluginArtifactSpecError, match="together"):
        harness.run(plugin_artifact_path=None)


def test_signal_only_task_path_is_unchanged(setup) -> None:
    harness, *_ = setup
    outcome = harness.run(
        plugin_artifact_path=None, plugin_entry_point=None, exit_policy="hold-to-end"
    )
    manifest = outcome.manifest
    assert manifest.execution_semantics["decision_model"] == "signal_events"
    assert "plugin" not in manifest.execution_semantics
    assert manifest.fill_count == 1
    # No plugin code ran, so no artifact is a required input: the frozen market
    # inputs, dataset and config alone make the run fully replayable.
    assert manifest.replayability == Replayability.FULL


def test_manage_positions_exit_policy_requires_a_plugin(setup) -> None:
    harness, *_ = setup
    with pytest.raises(task_module.ExitPolicyError, match="requires a verified"):
        harness.run(
            plugin_artifact_path=None, plugin_entry_point=None, exit_policy="manage_positions"
        )


def test_entry_only_dataset_without_plugin_or_policy_is_still_rejected(setup) -> None:
    harness, *_ = setup
    with pytest.raises(task_module.ExitPolicyError, match="hold-to-end"):
        harness.run(plugin_artifact_path=None, plugin_entry_point=None)
