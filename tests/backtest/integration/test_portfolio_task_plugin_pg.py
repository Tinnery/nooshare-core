"""The formal plugin-driven Task against a real PostgreSQL — publish and recover.

Every other plugin Task test replaces the database boundary with fakes. This
one runs the production path end to end on the disposable database the gate
resolved: Strategy publishes a StrategyRun + Signal Dataset, the Task verifies
the pinned wheel, executes ``manage_positions`` through the canonical kernel,
publishes the run, and the Evidence Bundle is read back from the
``backtest.run_manifest`` JSONB column. What is read back must verify and
recover everything the run consumed — the artifact bytes (SHA re-checked), the
factory parameters, the dataset and the market inputs — and must equal the
bundle the Task held before publishing.

Never runs against a shared database: ``require_database`` refuses
the shared development / stable databases outright; there is no default DSN.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import sys
import uuid
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

from nooshare_core.backtest.historical_runtime.evidence_bundle import InputEvidenceBundle
from nooshare_core.backtest.historical_runtime.manifest import Replayability
from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.plugin_artifact import (
    recover_plugin_artifact,
    recover_plugin_factory_args,
    sha256_file,
)
from nooshare_core.backtest.historical_runtime.read_api import (
    get_run_manifest,
    get_run_manifest_verified,
)
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from tests.backtest.builders.plugin_wheel import build_wheel
from tests.backtest.integration.conftest import database_ready
from tests.backtest.integration.test_calendar_coverage import _insert_calendar_rows, _insert_listing

task_module = importlib.import_module("nooshare_core.backtest.tasks.run_portfolio_backtest")

PACKAGE = "plugin_pg_task_fixture"
PLUGIN_ID = "pg-task-thesis"
PARAMS: dict[str, object] = {
    "exit_on": "2024-01-05",
    "top_n": 3,
    "nested": {"universe": ["a", "b"]},
}
EXIT_ON_JAN05_SOURCE = f"""
from nooshare_core.backtest.historical_runtime.models import IntentType, TradeIntent


class PgTaskThesis:
    PLUGIN_ID = {PLUGIN_ID!r}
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
        if str(context.as_of_date) == self.params["exit_on"]:
            return [TradeIntent(IntentType.EXIT, self.params["exit_listing"], "pg exit")]
        return []
"""


def _weekdays(start: date, count: int) -> list[date]:
    days: list[date] = []
    current = start
    while len(days) < count:
        if current.isoweekday() <= 5:
            days.append(current)
        current += timedelta(days=1)
    return days


TRADING_DAYS = _weekdays(date(2024, 1, 2), 5)  # Jan 02, 03, 04, 05, 08
START, EXIT_DAY, END = TRADING_DAYS[0], TRADING_DAYS[3], TRADING_DAYS[-1]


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
def published_plugin_run(require_database: str, tmp_path: Path):
    """Strategy's publication + the market, then the Task, then readback rows."""
    db_url = require_database
    assert database_ready(db_url)
    srun = f"srun-pg-plugin-{uuid.uuid4().hex[:8]}"
    run_id = f"bt-pg-plugin-{uuid.uuid4().hex[:8]}"
    listing_id = uuid.uuid4()
    wheel = build_wheel(tmp_path / "art", EXIT_ON_JAN05_SOURCE, name=PACKAGE)
    # The listing is a Marketdata UUID on this path; the StrategyRun's params are
    # how the plugin learns which listing to exit — and what the bundle must
    # recover for the factory to be rebuilt identically.
    params = {**PARAMS, "exit_listing": str(listing_id)}
    dataset = SignalDataset.of(
        [Signal(srun, str(listing_id), START, SignalAction.ENTRY)], strategy_run_id=srun
    )

    with psycopg.connect(db_url) as conn:
        symbol_code = _insert_listing(conn, listing_id, START)
        calendar_inserted = _insert_calendar_rows(conn, [(d, True) for d in TRADING_DAYS])
        # Raw execution bars at 10 and HFQ research bars at 20 (factor 2): the
        # two clocks must be distinguishable, as in the dual-series fixture.
        with conn.cursor() as cur:
            # The HFQ bar's factor row is a foreign-key prerequisite (factor 2).
            cur.executemany(
                "INSERT INTO market.daily_adjustment_factor "
                "(listing_id, trade_date, adjustment_method, adjustment_factor) "
                "VALUES (%s, %s, 'HFQ', '2')",
                [(listing_id, d) for d in TRADING_DAYS],
            )
            cur.executemany(
                "INSERT INTO market.daily_bar "
                "(listing_id, trade_date, open_price, high_price, low_price, close_price, "
                "volume_quantity, turnover_amount, prev_close_price) "
                "VALUES (%s, %s, '10', '11', '9', '10', 1000, 10000, NULL)",
                [(listing_id, d) for d in TRADING_DAYS],
            )
            cur.executemany(
                "INSERT INTO market.daily_bar_hfq "
                "(listing_id, trade_date, adjustment_method, open_price, high_price, "
                "low_price, close_price, volume_quantity, turnover_amount) "
                "VALUES (%s, %s, 'HFQ', '20', '22', '18', '20', 1000, 10000)",
                [(listing_id, d) for d in TRADING_DAYS],
            )
        # The exchange applied no price limit on these days (a new listing's
        # first days): an explicit PIT fact, not a derived 10% band.
        conn.execute(
            "INSERT INTO market.listing_price_limit "
            "(listing_id, asset_class, effective_from, effective_to, limit_applies, limit_ratio) "
            "VALUES (%s, 'stock', %s, NULL, FALSE, NULL)",
            (listing_id, START),
        )
        conn.execute(
            "INSERT INTO strategy_lab.strategy_run "
            "(strategy_run_id, plugin_id, plugin_version, strategy_repo_commit_hash, "
            "plugin_artifact_sha256, contract_version, params, signal_dataset_schema_version, "
            "signal_dataset_content_hash, signal_dataset_row_count, started_at, "
            "identity_verification) "
            "VALUES (%s, %s, '0.1.0', %s, %s, '3', %s, %s, %s, %s, now(), 'VERIFIED')",
            (
                srun,
                PLUGIN_ID,
                "d" * 40,
                sha256_file(wheel),
                Jsonb(params),
                dataset.schema_version,
                dataset.content_hash(),
                len(dataset.signals),
            ),
        )
        conn.execute(
            "INSERT INTO strategy_lab.signal_dataset "
            "(strategy_run_id, signal_id, listing_id, signal_date, signal_type, score, reason, "
            "schema_version, ordinal) VALUES (%s, 'sig-0', %s, %s, 'ENTRY', NULL, NULL, %s, 0)",
            (srun, listing_id, START, dataset.schema_version),
        )
        conn.commit()

    try:
        yield db_url, srun, run_id, listing_id, wheel, params, calendar_inserted, symbol_code
    finally:
        with psycopg.connect(db_url) as conn:
            conn.execute("DELETE FROM backtest.backtest_run WHERE backtest_run_id = %s", (run_id,))
            conn.execute(
                "DELETE FROM strategy_lab.signal_dataset WHERE strategy_run_id = %s", (srun,)
            )
            conn.execute(
                "DELETE FROM strategy_lab.strategy_run WHERE strategy_run_id = %s", (srun,)
            )
            conn.execute(
                "DELETE FROM market.listing_price_limit WHERE listing_id = %s", (listing_id,)
            )
            conn.execute("DELETE FROM market.daily_bar_hfq WHERE listing_id = %s", (listing_id,))
            conn.execute(
                "DELETE FROM market.daily_adjustment_factor WHERE listing_id = %s", (listing_id,)
            )
            conn.execute("DELETE FROM market.daily_bar WHERE listing_id = %s", (listing_id,))
            conn.execute("DELETE FROM market.listing WHERE listing_id = %s", (listing_id,))
            conn.execute(
                "DELETE FROM market.trading_calendar WHERE trade_date = ANY(%s)",
                (sorted(calendar_inserted),),
            )
            conn.commit()


def test_plugin_driven_task_publishes_a_recoverable_full_bundle(published_plugin_run):
    db_url, srun, run_id, listing_id, wheel, params, _, symbol_code = published_plugin_run
    outcome = task_module.run_portfolio_backtest(
        db_url,
        srun,
        backtest_run_id=run_id,
        initial_cash=Decimal("100000"),
        allocation="fixed-shares:100",
        end_date=END,
        exit_policy="manage_positions",
        plugin_artifact_path=wheel,
        plugin_entry_point=f"{PACKAGE}.thesis:PgTaskThesis",
    )
    assert outcome.publication == "published", outcome.summary()
    assert outcome.validation_passed, outcome.failed_checks
    pre = InputEvidenceBundle.from_dict(outcome.manifest.input_evidence_bundle)
    assert pre.plugin_driven is True
    assert pre.replayability() == Replayability.FULL, pre.limitations()
    assert outcome.manifest.execution_semantics["plugin"]["plugin_id"] == PLUGIN_ID
    assert outcome.manifest.exit_event_count == 1  # the plugin's Jan05 EXIT

    # --- read back exactly what the database holds ---------------------------------
    raw = get_run_manifest(db_url, run_id)
    assert raw is not None
    post = InputEvidenceBundle.from_dict(raw["manifest"]["input_evidence_bundle"])
    assert post == pre  # publication round-trips the bundle unchanged
    assert raw["manifest"]["replayability"] == "FULL"
    assert all(post.verify().values())

    # --- pinned artifact: SHA re-verified against every recorded digest ----------
    wheel_bytes, row = recover_plugin_artifact(post)
    actual = hashlib.sha256(wheel_bytes).hexdigest()
    assert actual == row["wheel_sha256"] == sha256_file(wheel)
    with psycopg.connect(db_url) as conn:
        pinned = conn.execute(
            "SELECT plugin_artifact_sha256, params FROM strategy_lab.strategy_run "
            "WHERE strategy_run_id = %s",
            (srun,),
        ).fetchone()
    assert pinned[0] == actual
    assert post.item("strategy_run_ref").decode()[0]["plugin_artifact_hash"] == actual

    # --- the plugin can be rebuilt from the bundle alone --------------------------
    run_id_from_bundle, params = recover_plugin_factory_args(post)
    assert run_id_from_bundle == srun
    assert params == {**PARAMS, "exit_listing": str(listing_id)} == pinned[1]

    # --- every consumed input is explicit and recoverable -------------------------
    names = {item.name for item in post.items}
    assert {
        "signal_dataset",
        "research_bars_hfq",
        "execution_bars_raw",
        "trading_calendar",
        "listing_identities",
        "limit_rules",
        "trading_status",
        "corporate_actions",
        "execution_config",
        "strategy_run_ref",
        "strategy_run_params",
        "plugin_artifact",
        "plugin_intents",
    } <= names
    signals = post.recover("signal_dataset")
    assert [(s["listing_id"], s["signal_date"], s["action"]) for s in signals] == [
        (str(listing_id), START.isoformat(), "ENTRY")
    ]
    assert len(post.recover("execution_bars_raw")) == len(TRADING_DAYS)
    assert len(post.recover("research_bars_hfq")) == len(TRADING_DAYS)
    assert [r["trade_date"] for r in post.recover("trading_calendar")] == [
        d.isoformat() for d in TRADING_DAYS
    ]
    identities = post.recover("listing_identities")
    assert any(r.get("fact", {}).get("symbol_code") == symbol_code for r in identities)
    # Facts the database had none of are recorded as loaded-and-empty, which is
    # explicit content (distinct from "not provided") and still fully replayable.
    assert post.recover("trading_status")[0]["status"] == "loaded"
    assert post.recover("corporate_actions")[0]["status"] == "empty"

    # --- fingerprints: content recomputed from the frozen rows ----------------------
    verified, issues = get_run_manifest_verified(db_url, run_id)
    assert issues == []
    assert verified["fingerprints_content_verified"] is True
    assert len(verified["input_fingerprints"]) == 2
    assert json.dumps(verified["manifest"]["input_evidence_bundle"], sort_keys=True) == json.dumps(
        raw["manifest"]["input_evidence_bundle"], sort_keys=True
    )


def test_task_refuses_to_run_when_the_pinned_digest_is_not_the_wheel(published_plugin_run):
    db_url, srun, run_id, listing_id, wheel, *_ = published_plugin_run
    other = wheel.with_name("other.whl")
    other.write_bytes(wheel.read_bytes() + b"\n# not the pinned artifact")
    with pytest.raises(task_module.ArtifactPreflightError, match="digest"):
        task_module.run_portfolio_backtest(
            db_url,
            srun,
            backtest_run_id=run_id,
            initial_cash=Decimal("100000"),
            allocation="fixed-shares:100",
            exit_policy="manage_positions",
            plugin_artifact_path=other,
            plugin_entry_point=f"{PACKAGE}.thesis:PgTaskThesis",
        )
    # Nothing was published for the refused run.
    assert get_run_manifest(db_url, run_id) is None
