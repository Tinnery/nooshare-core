"""Golden Path with the real Go Producer, not inserted z-score fixtures.

The chain under test is the production one:

    market.daily_bar / daily_bar_hfq
      -> nooshare-indicators Producer (go build, --dsn, --zscore-periods)
      -> indicators.listing_zscore
      -> Strategy FeatureReader -> ZScoreTopN -> v2 Signal Dataset
      -> Backtest PgSignalDatasetReader -> equal-weight selection target
      -> persisted orders / fills / cash / equity

The fixture price series is hand-designed for the V2 include-T period-10 window:
nine baseline closes around 18.20–18.28, then a 20.00 observation (the only close
z-score above 2.0), then two 19.90 observations. The expected Strategy decision is
one ENTRY on the spike day followed by one EXIT on the next decision day. A
separate Python rolling-window Oracle (current observation included, ddof=1)
recomputes every Producer value; the test never trusts the Producer to validate
itself.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import statistics
import subprocess
import uuid
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.accounting.money import D
from nooshare_core.backtest.historical_runtime import read_api
from nooshare_core.backtest.historical_runtime.pg import PgSignalDatasetReader
from nooshare_core.backtest.historical_runtime.plugin import PLUGIN_CONTRACT_VERSION
from nooshare_core.backtest.historical_runtime.universe import Universe
from nooshare_core.backtest.tasks.run_portfolio_backtest import run_portfolio_backtest

from nooshare_core.strategy.contract.artifact import build_plugin_artifact, repo_commit
from nooshare_core.strategy.tasks.generate_signal_run import (
    SignalRunRequest,
    generate_signal_run,
)
from nooshare_core.strategy.theses import catalog
from tests.strategy.integration.conftest import REPOS_ROOT, REQUIRE_DB, REQUIRE_INDICATORS

TOPN = catalog.resolve("zscore-topn")
LISTING_ID = uuid.UUID("a1a2a3a4-a5a6-47a8-9aaa-abacadaeafb0")
SYMBOL = "600901"
PERIOD = 10
THRESHOLD = 2.0
INITIAL_CASH = Decimal(100000)


def _weekdays(start: date, count: int) -> list[date]:
    days: list[date] = []
    current = start
    while len(days) < count:
        if current.weekday() < 5:
            days.append(current)
        current += timedelta(days=1)
    return days


DAYS = _weekdays(date(2024, 3, 1), 12)
CLOSES = [
    18.20, 18.21, 18.22, 18.23, 18.24,
    18.25, 18.26, 18.27, 18.28,
    20.00, 19.90, 19.90,
]
# Independent volume design: non-zero std at indices 9–10, and a constant
# 10-observation window (indices 2–11) at index 11 to exercise the zero-variance
# NULL branch through the real Producer.
VOLUMES = [1000.0, 2000.0] + [500.0] * 10
# Raw execution opens: the entry executes the day after the spike close (index 9),
# and the exit executes the day after the exit decision (index 10). Both opens are
# inside the 10% band measured against the immediately preceding close.
OPENS = CLOSES.copy()

SPIKE = DAYS[9]
EXIT_DECISION = DAYS[10]


def _install_market(conn) -> None:
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO market.listing (
            listing_id, exchange_code, symbol_code, asset_class, list_date
        ) VALUES (%s, 'sh', %s, 'stock', %s)
        ON CONFLICT (listing_id) DO NOTHING
        """,
        (LISTING_ID, SYMBOL, DAYS[0]),
    )
    cur.execute(
        """
        INSERT INTO market.listing_price_limit (
            listing_id, asset_class, effective_from, effective_to, limit_applies, limit_ratio
        ) VALUES (%s, 'stock', %s, NULL, TRUE, '10.0000')
        ON CONFLICT (listing_id, effective_from) DO NOTHING
        """,
        (LISTING_ID, date(2020, 1, 2)),
    )
    cur.executemany(
        """
        INSERT INTO market.trading_calendar (trade_date, is_trading_day)
        VALUES (%s, TRUE)
        ON CONFLICT (trade_date) DO NOTHING
        """,
        [(day,) for day in DAYS],
    )
    for index, day in enumerate(DAYS):
        open_price = OPENS[index]
        close_price = CLOSES[index]
        high = max(open_price, close_price) + 0.5
        low = min(open_price, close_price) - 0.5
        volume = VOLUMES[index]
        cur.execute(
            """
            INSERT INTO market.daily_bar (
                listing_id, trade_date, open_price, high_price, low_price,
                close_price, volume_quantity, turnover_amount, prev_close_price
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NULL)
            ON CONFLICT (listing_id, trade_date) DO NOTHING
            """,
            (
                LISTING_ID,
                day,
                str(open_price),
                str(high),
                str(low),
                str(close_price),
                volume,
                str(round(close_price * volume, 2)),
            ),
        )
        cur.execute(
            """
            INSERT INTO market.daily_adjustment_factor (
                listing_id, trade_date, adjustment_method, adjustment_factor
            ) VALUES (%s, %s, 'HFQ', '1')
            ON CONFLICT (listing_id, trade_date, adjustment_method) DO NOTHING
            """,
            (LISTING_ID, day),
        )
        cur.execute(
            """
            INSERT INTO market.daily_bar_hfq (
                listing_id, trade_date, adjustment_method, open_price, high_price,
                low_price, close_price, volume_quantity, turnover_amount
            ) VALUES (%s, %s, 'HFQ', %s, %s, %s, %s, %s, %s)
            ON CONFLICT (listing_id, trade_date) DO NOTHING
            """,
            (
                LISTING_ID,
                day,
                str(open_price),
                str(high),
                str(low),
                str(close_price),
                volume,
                str(round(close_price * volume, 2)),
            ),
        )
    cur.close()
    conn.commit()


@pytest.fixture(scope="module")
def producer_db(warehouse_indicators_db: str) -> str:
    with psycopg.connect(warehouse_indicators_db) as conn:
        _install_market(conn)
    return warehouse_indicators_db


@pytest.fixture(scope="session")
def producer_binary(tmp_path_factory) -> Path:
    repo = Path(
        os.environ.get("INDICATORS_REPO", REPOS_ROOT / "nooshare-indicators")
    )
    go = shutil.which("go")
    if go is None or not (repo / "compute" / "indicators" / "go.mod").is_file():
        reason = f"Go toolchain or Indicators checkout unavailable ({repo})"
        if REQUIRE_INDICATORS:
            pytest.fail(f"NOOSHARE_REQUIRE_INDICATORS=1 but {reason}")
        pytest.skip(
            f"{reason}; this producer-owned integration is run in nooshare-indicators"
        )
    output = tmp_path_factory.mktemp("producer") / "producer"
    completed = subprocess.run(
        [go, "build", "-o", str(output), "."],
        cwd=repo / "compute" / "indicators",
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if completed.returncode != 0:
        pytest.fail(
            f"Go Producer build failed:\n{completed.stdout}\n{completed.stderr}"
        )
    return output


def _run_producer(binary: Path, db_url: str) -> None:
    completed = subprocess.run(
        [
            str(binary),
            "--dsn",
            db_url,
            "--start-date",
            DAYS[0].strftime("%Y%m%d"),
            "--zscore-periods",
            str(PERIOD),
            "zscore",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if completed.returncode != 0:
        pytest.fail(
            "Go Producer failed:\n"
            f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
        )


def _oracle(values: list[float], period: int) -> list[float | None]:
    """Independent V2 rolling z-score: current observation in [t-N+1, t]."""
    out: list[float | None] = []
    for index, current in enumerate(values):
        if index + 1 < period:
            out.append(None)
            continue
        window = values[index - period + 1 : index + 1]
        std = statistics.stdev(window)
        if std == 0:
            out.append(None)
            continue
        out.append((current - statistics.fmean(window)) / std)
    return out


def test_the_producer_is_the_source_of_every_feature_value(
    producer_db: str, producer_binary: Path
) -> None:
    _run_producer(producer_binary, producer_db)

    want_close = _oracle(CLOSES, PERIOD)
    want_volume = _oracle(VOLUMES, PERIOD)
    with psycopg.connect(producer_db) as conn:
        rows = conn.execute(
            "SELECT trade_date, close_zscore, volume_zscore "
            "FROM indicators.listing_zscore "
            "WHERE listing_id = %s AND period = %s ORDER BY trade_date",
            (LISTING_ID, PERIOD),
        ).fetchall()

    assert [row[0] for row in rows] == DAYS
    for index, (_, close_z, volume_z) in enumerate(rows):
        for label, got, want in (
            ("close", close_z, want_close[index]),
            ("volume", volume_z, want_volume[index]),
        ):
            if want is None:
                assert got is None, f"{label}[{index}] should be NULL, got {got}"
            else:
                assert got is not None, f"{label}[{index}] should be {want}, got NULL"
                assert abs(float(got) - want) <= 1e-6, (
                    f"{label}[{index}] got {got}, independent Oracle {want}"
                )

    # The hand-designed selection claim: exactly the spike day is above 2.0;
    # warmup periods are NULL, and a zero-variance window is NULL as well.
    assert [index for index, value in enumerate(want_close) if value is not None] == [9, 10, 11]
    assert [index for index, value in enumerate(want_volume) if value is not None] == [9, 10]
    assert want_close[9] > THRESHOLD
    assert want_close[10] < THRESHOLD and want_close[11] < THRESHOLD
    assert want_volume[11] is None
    assert _oracle([10.0] * PERIOD, PERIOD)[-1] is None
    above = [
        index for index, value in enumerate(want_close)
        if value is not None and value > THRESHOLD
    ]
    assert above == [9]


def test_the_real_producer_drives_strategy_and_backtest(
    producer_db: str, producer_binary: Path, tmp_path_factory
) -> None:
    _run_producer(producer_binary, producer_db)

    artifact = build_plugin_artifact(
        TOPN.plugin_id,
        TOPN.plugin_version,
        contract_version=PLUGIN_CONTRACT_VERSION,
        output_dir=tmp_path_factory.mktemp("producer-artifacts"),
        require_clean_tree=False,
    )
    _, tree_clean = repo_commit()
    if REQUIRE_DB and not tree_clean:
        pytest.fail("CI must build artifacts from a clean checkout")

    strategy_run_id = f"srun-producer-{uuid.uuid4().hex[:10]}"
    result = generate_signal_run(
        SignalRunRequest(
            thesis_id=TOPN.plugin_id,
            universe=Universe.of([str(LISTING_ID)]),
            start_date=DAYS[0],
            end_date=DAYS[-1],
            db_url=producer_db,
            st_policy="st-policy-v2:include-control",
            params={
                "zscore_type": "close",
                "period": PERIOD,
                "entry_threshold": THRESHOLD,
                "top_n": 1,
                "cooldown_days": 0,
                # This test verifies the real Producer -> Strategy -> Backtest
                # chain on a hand-designed spike, not the Phase 9-11 confirmation
                # window or holding period: the producer publishes only three
                # non-null observations, so both are at their minimum and the
                # position cap equals top_n.
                "stop_loss_pct": None,
                "max_positions": 1,
                "hold_days": 1,
                "verification_window_days": 1,
            },
            strategy_run_id=strategy_run_id,
            artifact=artifact,
        )
    )

    assert result.schema_version == "p0.v2"
    assert result.row_count == 2
    assert result.entry_count == 1 and result.exit_count == 1
    assert result.decision_day_count == len(DAYS)
    assert result.selection_row_count == 1
    assert result.first_signal_date == SPIKE

    with psycopg.connect(producer_db) as conn:
        signals = conn.execute(
            "SELECT signal_date, signal_type FROM strategy_lab.signal_dataset "
            "WHERE strategy_run_id = %s ORDER BY ordinal",
            (strategy_run_id,),
        ).fetchall()
        selections = conn.execute(
            "SELECT signal_date, listing_id FROM strategy_lab.signal_selection "
            "WHERE strategy_run_id = %s",
            (strategy_run_id,),
        ).fetchall()
        decision_days = conn.execute(
            "SELECT count(*) FROM strategy_lab.signal_selection_day "
            "WHERE strategy_run_id = %s",
            (strategy_run_id,),
        ).fetchone()[0]

    assert signals == [(SPIKE, "ENTRY"), (EXIT_DECISION, "EXIT")]
    assert selections == [(SPIKE, LISTING_ID)]
    assert decision_days == len(DAYS)

    # The Strategy read the Producer's rows, not a fixture with the same shape.
    feature_fingerprint = next(
        fp for fp in result.input_fingerprints if fp["kind"] == "feature"
    )
    with psycopg.connect(producer_db) as conn:
        non_null_features = conn.execute(
            "SELECT trade_date, close_zscore FROM indicators.listing_zscore "
            "WHERE listing_id = %s AND period = %s AND close_zscore IS NOT NULL "
            "ORDER BY trade_date",
            (LISTING_ID, PERIOD),
        ).fetchall()
    assert feature_fingerprint["source_product"] == "indicators.listing_zscore"
    assert feature_fingerprint["listing_id"] == str(LISTING_ID)
    assert feature_fingerprint["row_count"] == 3 == len(non_null_features)
    assert feature_fingerprint["date_range"] == [
        DAYS[9].isoformat(), DAYS[11].isoformat(),
    ]
    feature_payload = {
        "request": {
            "product": "indicators.listing_zscore",
            "column": "close_zscore",
            "period": PERIOD,
            "listing_count": 1,
            "start_date": DAYS[0].isoformat(),
            "end_date": DAYS[-1].isoformat(),
        },
        "rows": [
            [str(LISTING_ID), trade_date.isoformat(), str(value)]
            for trade_date, value in non_null_features
        ],
    }
    expected_feature_hash = hashlib.sha256(
        json.dumps(
            feature_payload, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()
    assert feature_fingerprint["content_hash"] == expected_feature_hash

    reader = PgSignalDatasetReader(producer_db)
    dataset = reader.read(strategy_run_id)
    assert dataset.content_hash() == result.content_hash
    assert dataset.selection_on(SPIKE)[0].listing_id == str(LISTING_ID)
    assert dataset.selection_on(DAYS[0]) == ()
    assert dataset.selection_on(EXIT_DECISION) == ()

    backtest_run_id = f"bt-producer-{uuid.uuid4().hex[:10]}"
    outcome = run_portfolio_backtest(
        producer_db,
        strategy_run_id,
        backtest_run_id=backtest_run_id,
        initial_cash=INITIAL_CASH,
        cost_model=CostModel(0.0, 0.0, 0.0, 0.0),
    )

    assert outcome.publication == "published"
    assert outcome.validation_passed is True, outcome.failed_checks
    assert outcome.dataset_content_hash == result.content_hash
    assert outcome.manifest.execution_semantics["decision_model"] == "selection_snapshot"

    with psycopg.connect(producer_db) as conn:
        fills = conn.execute(
            "SELECT trade_date, side, shares, price FROM backtest.fill_event "
            "WHERE backtest_run_id = %s ORDER BY fill_seq",
            (backtest_run_id,),
        ).fetchall()
        stored = conn.execute(
            "SELECT strategy_run_id, strategy_run_schema_version, "
            "strategy_run_content_hash FROM backtest.backtest_run "
            "WHERE backtest_run_id = %s",
            (backtest_run_id,),
        ).fetchone()

    assert [(row[0], row[1], row[2]) for row in fills] == [
        (DAYS[10], "BUY", 5000),
        (DAYS[11], "SELL", 5000),
    ]
    assert [Decimal(row[3]) for row in fills] == [Decimal("19.9"), Decimal("19.9")]
    assert stored == (strategy_run_id, "p0.v2", result.content_hash)
    assert outcome.manifest.final_cash == Decimal(100000)

    # Phase 0: the persisted event chain must be recoverable through a fresh
    # database read, field by field — not just by row counts.
    facts = {
        name: read_api.list_execution_facts(
            producer_db, backtest_run_id, name, limit=1000
        )
        for name in (
            "orders",
            "fills",
            "trades",
            "allocations",
            "cash_ledger",
            "positions",
            "equity",
            "validations",
            "deviations",
            "exit_events",
        )
    }
    assert facts["orders"].returned == outcome.counts.orders == 2
    assert facts["fills"].returned == outcome.counts.fills == 2
    assert facts["trades"].returned == outcome.counts.trades == 1
    assert facts["allocations"].returned == outcome.counts.allocations == 2

    order_rows = facts["orders"].items
    assert [
        (row["side"], row["status"], row["requested_shares"], row["filled_shares"])
        for row in order_rows
    ] == [("BUY", "FILLED", 5000, 5000), ("SELL", "FILLED", 5000, 5000)]

    fill_rows = facts["fills"].items
    assert [
        (row["side"], row["shares"], D(row["price"]), D(row["net_cash"]))
        for row in fill_rows
    ] == [
        ("BUY", 5000, Decimal("19.9"), Decimal(-99500)),
        ("SELL", 5000, Decimal("19.9"), Decimal(99500)),
    ]

    trade_rows = facts["trades"].items
    assert len(trade_rows) == 1
    assert trade_rows[0]["status"] == "CLOSED"
    assert (
        trade_rows[0]["entry_qty"],
        trade_rows[0]["exit_qty"],
        trade_rows[0]["open_qty"],
    ) == (5000, 5000, 0)

    assert {
        (row["allocation_role"], row["allocated_qty"])
        for row in facts["allocations"].items
    } == {("ENTRY", 5000), ("EXIT", 5000)}

    ledger_rows = facts["cash_ledger"].items
    trade_rows_ledger = [
        (row["kind"], D(row["cash_delta"]), D(row["balance_after"]))
        for row in ledger_rows
        if row["kind"] in ("BUY", "SELL")
    ]
    assert trade_rows_ledger == [
        ("BUY", Decimal(-99500), Decimal(500)),
        ("SELL", Decimal(99500), Decimal(100000)),
    ]
    trade_cash = sum(
        (D(row["cash_delta"]) for row in ledger_rows if row["kind"] in ("BUY", "SELL")),
        Decimal(0),
    )
    assert INITIAL_CASH + trade_cash == D(ledger_rows[-1]["balance_after"])
    assert D(ledger_rows[-1]["balance_after"]) == outcome.manifest.final_cash

    position_rows = facts["positions"].items
    assert position_rows
    assert {row["shares"] for row in position_rows} == {5000}
    assert outcome.manifest.final_positions == {}

    equity_rows = facts["equity"].items
    assert len(equity_rows) == len(DAYS)
    assert D(equity_rows[-1]["cash"]) == outcome.manifest.final_cash
    assert D(equity_rows[-1]["total_asset"]) == outcome.manifest.final_equity
    assert outcome.manifest.final_equity == Decimal(100000)
    assert {row["status"] for row in facts["validations"].items} == {"PASS"}

    # This target-based run has no stop/take ExitEvent and no rejected order.
    # Those two families are not claimed as covered here; the Backtest
    # execution-fact fixture exercises both with non-empty rows.
    assert facts["deviations"].returned == outcome.counts.deviations == 0
    assert facts["exit_events"].returned == outcome.counts.exit_events == 0
