"""Provider Catalog contract: the new StrategyRun / Signal Dataset read API.

Runs against a real PostgreSQL (the strategy_lab tables are the contract's data
source). With ``STRATEGY_REQUIRE_DB=1`` (CI) an unavailable database fails the
test instead of skipping it, so a green job always means the endpoints really
served real rows.

Rows are created through the production writer with a clearly identifiable test
identity and deleted in teardown; no existing research data is touched.
"""

from __future__ import annotations

import os
import pathlib
import uuid
from datetime import UTC, date, datetime

import psycopg
import pytest
from fastapi.testclient import TestClient
from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.plugin import PLUGIN_CONTRACT_VERSION
from nooshare_core.backtest.historical_runtime.signal_dataset import Selection
from nooshare_core.backtest.historical_runtime.universe import Universe

from nooshare_core.strategy.contract import provider_api
from nooshare_core.strategy.contract.catalog_api import app
from nooshare_core.strategy.infrastructure.lab_persistence import persist_strategy_run
from nooshare_core.strategy.infrastructure.signal_dataset_writer import (
    StrategyRunRecord,
    build_dataset_ref,
    validate_identity,
    validate_signals,
)

DB_URL = os.environ.get("DATABASE_URL")
REQUIRE_DB = os.environ.get("STRATEGY_REQUIRE_DB") == "1"
LISTING = str(uuid.uuid5(uuid.NAMESPACE_URL, "provider-catalog-test-listing"))
EXPERIMENT = f"exp-catalog-{uuid.uuid4().hex[:6]}"


def _db_ready() -> bool:
    if not DB_URL:
        return False
    if DB_URL.rstrip("/").rsplit("/", 1)[-1] in {
        "nooshare_dev", "nooshare_stable", "nooshare", "postgres", "template1"
    }:
        return False
    try:
        with psycopg.connect(DB_URL, connect_timeout=3) as conn:
            found = conn.execute(
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema = 'strategy_lab' "
                "AND table_name IN ('strategy_run', 'signal_dataset', 'signal_selection_day', 'signal_selection')"
            ).fetchone()[0]
            return int(found) == 4
    except Exception:  # noqa: BLE001 - connectivity probe
        return False


@pytest.fixture(scope="module")
def client():
    if not _db_ready():
        reason = "PostgreSQL with strategy_lab.strategy_run / signal_dataset unavailable"
        if REQUIRE_DB:
            pytest.fail(f"STRATEGY_REQUIRE_DB=1 but {reason}; must not pass by skipping")
        pytest.skip(reason)
    return TestClient(app)


@pytest.fixture
def published_run(client):
    """One real StrategyRun with two signals, written through the production path."""
    strategy_run_id = f"srun-catalog-{uuid.uuid4().hex[:10]}"
    decision_days = [date(2024, 1, 2), date(2024, 1, 5)]
    selections = [Selection(date(2024, 1, 2), LISTING, 1, 1.0)]
    signals = [
        Signal(strategy_run_id, LISTING, date(2024, 1, 2), SignalAction.ENTRY, None, "golden"),
        Signal(strategy_run_id, LISTING, date(2024, 1, 5), SignalAction.EXIT, None, "death"),
    ]
    universe = Universe.of([LISTING])
    record = StrategyRunRecord(
        strategy_run_id=strategy_run_id,
        plugin_id="sma-cross",
        plugin_version="0.2.0",
        strategy_repo_commit_hash="a" * 40,
        plugin_artifact_sha256="b" * 64,
        contract_version=PLUGIN_CONTRACT_VERSION,
        identity_verification="UNVERIFIED",
        params={"short_window": 5, "long_window": 20},
        param_schema_version="1",
        universe_listing_ids=universe.listing_ids,
        universe_content_hash=universe.content_hash(),
        start_date=date(2024, 1, 2),
        end_date=date(2024, 1, 5),
        input_fingerprints=(
            {"kind": "market", "source_product": "market.daily_bar_hfq", "row_count": 2},
        ),
        started_at=datetime(2024, 1, 2, tzinfo=UTC),
    )
    validate_identity(record)
    ordered = validate_signals(
        signals, record, selections=selections, decision_days=decision_days
    )
    dataset = build_dataset_ref(
        ordered, record, selections=selections, decision_days=decision_days
    )
    persist_strategy_run(
        DB_URL,
        record=record,
        signals=ordered,
        dataset=dataset,
        selections=selections,
        decision_days=decision_days,
    )
    content_hash, schema_version, row_count = (
        dataset.content_hash,
        dataset.schema_version,
        dataset.row_count,
    )
    try:
        yield strategy_run_id, content_hash, schema_version, row_count
    finally:
        with psycopg.connect(DB_URL) as conn:
            conn.execute(
                "DELETE FROM strategy_lab.signal_selection WHERE strategy_run_id = %s",
                (strategy_run_id,),
            )
            conn.execute(
                "DELETE FROM strategy_lab.signal_selection_day WHERE strategy_run_id = %s",
                (strategy_run_id,),
            )
            conn.execute(
                "DELETE FROM strategy_lab.signal_dataset WHERE strategy_run_id = %s",
                (strategy_run_id,),
            )
            conn.execute(
                "DELETE FROM strategy_lab.strategy_run WHERE strategy_run_id = %s",
                (strategy_run_id,),
            )
            conn.commit()


def test_health_reports_state(client) -> None:
    body = client.get("/provider/health").json()
    assert body["state"] == "ok"
    assert isinstance(body["strategy_runs"], int)


def test_strategy_run_detail_pins_the_contract(client, published_run) -> None:
    strategy_run_id, content_hash, schema_version, row_count = published_run
    response = client.get(f"/provider/strategy-runs/{strategy_run_id}")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == set(provider_api.RUN_COLUMNS)
    assert body["strategy_run_id"] == strategy_run_id
    assert body["plugin_id"] == "sma-cross" and body["plugin_version"] == "0.2.0"
    assert body["strategy_repo_commit_hash"] == "a" * 40
    assert body["plugin_artifact_sha256"] == "b" * 64
    assert body["contract_version"] == PLUGIN_CONTRACT_VERSION
    # caller-supplied identity is published as UNVERIFIED, never laundered
    assert body["identity_verification"] == "UNVERIFIED"
    assert body["params"] == {"short_window": 5, "long_window": 20}
    # the universe payload carries its content hash and tag, not just membership
    assert body["universe"]["listing_ids"] == [LISTING]
    assert body["universe"]["content_hash"] == Universe.of([LISTING]).content_hash()
    assert body["universe"]["tag"] == Universe.of([LISTING]).tag()
    assert body["signal_dataset_content_hash"] == content_hash
    assert body["signal_dataset_schema_version"] == schema_version
    assert body["signal_dataset_row_count"] == row_count == 2
    assert body["status"] == "COMPLETED"

    missing = client.get("/provider/strategy-runs/srun-does-not-exist")
    assert missing.status_code == 404


def test_strategy_run_list_filters_and_pages(client, published_run) -> None:
    strategy_run_id, *_ = published_run
    body = client.get(
        "/provider/strategy-runs", params={"limit": 100, "plugin_id": "sma-cross"}
    ).json()
    assert body["limit"] == 100 and body["returned"] >= 1
    assert any(item["strategy_run_id"] == strategy_run_id for item in body["items"])
    assert all(set(item) == set(provider_api.RUN_COLUMNS) for item in body["items"])

    unverified = client.get(
        "/provider/strategy-runs",
        params={"identity_verification": "UNVERIFIED", "limit": 1000},
    ).json()
    assert any(item["strategy_run_id"] == strategy_run_id for item in unverified["items"])
    verified = client.get(
        "/provider/strategy-runs",
        params={"identity_verification": "VERIFIED", "limit": 1000},
    ).json()
    assert all(item["strategy_run_id"] != strategy_run_id for item in verified["items"])

    empty = client.get(
        "/provider/strategy-runs", params={"plugin_id": "no-such-plugin"}
    ).json()
    assert empty["items"] == [] and empty["returned"] == 0  # empty, not fabricated


def test_signal_dataset_endpoint_keeps_dataset_identity(client, published_run) -> None:
    strategy_run_id, content_hash, schema_version, row_count = published_run
    body = client.get(f"/provider/strategy-runs/{strategy_run_id}/signals").json()
    assert body["dataset"] == {
        "schema_version": schema_version,
        "content_hash": content_hash,
        "row_count": row_count,
        "ordering": "signal_date,listing_id,action",
    }
    assert body["returned"] == 2
    assert all(set(item) == set(provider_api.SIGNAL_COLUMNS) for item in body["items"])
    # stored deterministic order is preserved, not re-sorted by the API
    assert [item["ordinal"] for item in body["items"]] == [0, 1]
    assert [item["signal_type"] for item in body["items"]] == ["ENTRY", "EXIT"]
    assert [item["signal_date"] for item in body["items"]] == ["2024-01-02", "2024-01-05"]
    assert all(item["listing_id"] == LISTING for item in body["items"])

    exits = client.get(
        f"/provider/strategy-runs/{strategy_run_id}/signals", params={"signal_type": "EXIT"}
    ).json()
    assert exits["returned"] == 1 and exits["items"][0]["reason"] == "death"

    paging = client.get(
        f"/provider/strategy-runs/{strategy_run_id}/signals",
        params={"limit": 1, "offset": 1},
    ).json()
    assert paging["returned"] == 1 and paging["items"][0]["ordinal"] == 1

    assert client.get("/provider/strategy-runs/srun-nope/signals").status_code == 404




def test_p0_v2_selections_preserve_explicit_empty_decision_days(client, published_run) -> None:
    strategy_run_id, content_hash, schema_version, row_count = published_run
    response = client.get(f"/provider/strategy-runs/{strategy_run_id}/selections")
    assert response.status_code == 200
    body = response.json()
    assert body["dataset"] == {
        "schema_version": "p0.v2",
        "content_hash": content_hash,
        "signal_row_count": row_count,
        "snapshot_available": True,
        "decision_day_count": 2,
        "selection_row_count": 1,
    }
    assert body["returned"] == 2
    assert body["items"][0] == {
        "signal_date": "2024-01-02",
        "selection_count": 1,
        "selections": [{"listing_id": LISTING, "rank": 1, "score": "1.00000000"}],
    }
    assert body["items"][1] == {
        "signal_date": "2024-01-05",
        "selection_count": 0,
        "selections": [],
    }

    paging = client.get(
        f"/provider/strategy-runs/{strategy_run_id}/selections",
        params={"limit": 1, "offset": 1},
    ).json()
    assert paging["returned"] == 1
    assert paging["items"][0]["selection_count"] == 0
    assert paging["items"][0]["selections"] == []
    assert client.get("/provider/strategy-runs/srun-nope/selections").status_code == 404


def test_provider_experiments_are_formal_definitions_and_variants(
    client, monkeypatch
) -> None:
    """Provider exposes immutable definitions, even before any Run exists."""
    experiment_id = "exp-provider-contract"
    definition = {
        "experiment_id": experiment_id,
        "experiment_key": "provider-contract",
        "name": "Provider API formal experiment",
        "description": None,
        "research_question": "Does the Provider return persisted definitions?",
        "hypothesis": "An Experiment exists independently of StrategyRun rows.",
        "comparison_dimensions": ["plugin_id", "params"],
        "research_scope": {"fixture": "provider-api"},
        "definition_version": "1",
        "created_source": "provider-api-test",
        "created_at": datetime(2026, 12, 16, tzinfo=UTC),
    }
    variant = {
        "variant_id": "var-provider-contract",
        "experiment_id": experiment_id,
        "variant_key": "sma-baseline",
        "name": "SMA baseline",
        "plugin_id": "sma-cross",
        "plugin_version": "0.2.0",
        "param_schema_version": "1",
        "params": {"short_window": 5, "long_window": 20},
        "params_sha256": "a" * 64,
        "change_description": "Provider contract test Variant.",
        "created_at": datetime(2026, 12, 16, tzinfo=UTC),
    }

    def fake_fetch(sql, params=()):
        if "count(*) AS total" in sql:
            return [{"total": 1}]
        if "FROM strategy_lab.experiment_variant_definition" in sql:
            return [variant] if params == (experiment_id,) else []
        if "FROM strategy_lab.experiment_definition" in sql and "WHERE experiment_id" in sql:
            return [definition] if params == (experiment_id,) else []
        if "FROM strategy_lab.experiment_definition" in sql:
            return [definition]
        raise AssertionError(f"unexpected Provider SQL: {sql}")

    from nooshare_core.warehouse.repositories.strategy import provider_queries

    monkeypatch.setattr(provider_queries, "_fetch", fake_fetch)

    index = client.get("/provider/experiments", params={"limit": 100, "offset": 0})
    assert index.status_code == 200
    body = index.json()
    assert body["returned"] == 1 and body["total"] == 1
    assert body["items"][0]["experiment_id"] == experiment_id
    assert body["items"][0]["research_question"] == definition["research_question"]

    detail = client.get(f"/provider/experiments/{experiment_id}")
    assert detail.status_code == 200
    assert detail.json()["experiment"]["experiment_id"] == experiment_id
    assert detail.json()["variants"][0]["variant_id"] == variant["variant_id"]
    assert detail.json()["variants"][0]["params_sha256"] == variant["params_sha256"]

    missing = client.get("/provider/experiments/no-such-experiment")
    assert missing.status_code == 404



def test_provider_catalog_is_select_only() -> None:
    """The new catalog must not write, and must not re-expose Backtest facts."""
    source = pathlib.Path(provider_api.__file__).read_text(encoding="utf-8").upper()
    for forbidden in ("INSERT ", "UPDATE ", "DELETE ", "TRUNCATE", "DROP ", "ALTER "):
        assert forbidden not in source, f"provider catalog contains {forbidden.strip()}"
    # schema-qualified references only: a column named backtest_runtime_version
    # is Strategy's own metadata, not a read of Backtest's tables.
    foreign_tables = (
        "FROM BACKTEST.",
        "BACKTEST.ORDER_EVENT",
        "BACKTEST.FILL_EVENT",
        "BACKTEST.TRADE_LIFECYCLE",
        "BACKTEST.CASH_LEDGER",
        "BACKTEST.EQUITY_POINT",
        "BACKTEST.POSITION_SNAPSHOT",
        "BACKTEST.BACKTEST_RUN",
        "BACKTEST.RUN_MANIFEST",
    )
    for foreign in foreign_tables:
        assert foreign not in source, (
            f"provider catalog reads {foreign.strip()}; trade facts belong to "
            "Backtest's own read API"
        )
