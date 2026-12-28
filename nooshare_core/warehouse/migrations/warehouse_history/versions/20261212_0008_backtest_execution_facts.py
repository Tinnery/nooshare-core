r"""backtest execution facts: full canonical-kernel event chain + run immutability.

Revision ID: 0008_backtest_execution_facts
Revises: 0007
Create Date: 2026-12-12

BacktestRun persisted only a summary (counts + final cash/equity), so a reader
could not reconstruct *why* a run produced its numbers. This revision adds the
canonical kernel's event chain as physical tables and makes a published run
immutable:

  backtest.order_event             requested vs filled, status, reject reason
  backtest.fill_event              price + every cost component + net cash
  backtest.trade_lifecycle         entry/exit lifecycle, OPEN stays OPEN
  backtest.trade_fill_allocation   which Fill entered/exited which Trade
  backtest.exit_event              exit intention lifecycle incl. abandoned
  backtest.cash_ledger             append-only, seq-ordered cash movements
  backtest.position_snapshot       daily holdings + explicit price_stale flag
  backtest.equity_point            daily cash + market value = total asset
  backtest.execution_deviation     every unexecuted target with its reason
  backtest.validation_result       per-check PASS/FAIL of independent validation

run_manifest gains the event counts, the execution-semantics disclosure
(engine, allocation policy, costs, rules, fill policy) and a result content hash
used to distinguish an identical re-publication from a conflicting one.

Immutability: a BEFORE UPDATE trigger rejects any modification of a published
run or its facts — correcting a result means a new backtest_run_id. DELETE is
deliberately still allowed (child rows cascade) so DEV test hygiene and
authorized clean-up remain possible; deleting published research data is an
operation-authorization matter (workenv policies/pro-host.md §5.1), not a
schema-level one.

Fill integrity: a BEFORE INSERT trigger on fill_event rejects a Fill whose
cumulative shares would exceed its Order's requested shares, and a Fill that
references an unknown Order, so no writer can publish an over-filled order.

Additive and idempotent: safe to apply out-of-band on nooshare_dev, where the
warehouse ledger has not been replayed. backtest.* holds no production history.

Authorized-by: user (DEV DDL for backtest.*; 2026-12-11)
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0008_backtest_execution_facts"
down_revision: Union[str, None] = "0007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

IMMUTABLE_TABLES = (
    "backtest_run",
    "run_manifest",
    "order_event",
    "fill_event",
    "trade_fill_allocation",
    "trade_lifecycle",
    "exit_event",
    "cash_ledger",
    "position_snapshot",
    "equity_point",
    "execution_deviation",
    "validation_result",
)

_CREATE = (
    # ---- orders -----------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS backtest.order_event (
        order_id            TEXT PRIMARY KEY,
        backtest_run_id     TEXT NOT NULL
            REFERENCES backtest.backtest_run(backtest_run_id) ON DELETE CASCADE,
        listing_id          UUID NOT NULL,
        side                TEXT NOT NULL,
        status              TEXT NOT NULL,
        reason              TEXT NOT NULL DEFAULT '',
        requested_shares    INTEGER NOT NULL,
        filled_shares       INTEGER NOT NULL DEFAULT 0,
        target_weight       NUMERIC(20,8) NOT NULL DEFAULT 0,
        decision_date       DATE NOT NULL,
        execution_date      DATE NOT NULL,
        signal_id           TEXT NOT NULL DEFAULT '',
        trade_id            TEXT NOT NULL DEFAULT '',
        exit_event_id       TEXT NOT NULL DEFAULT '',
        trigger_type        TEXT NOT NULL DEFAULT '',
        trigger_price       NUMERIC(28,8),
        intraday_timestamp  TIMESTAMPTZ,
        recorded_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT ck_order_event_side_domain CHECK (side IN ('BUY','SELL')),
        CONSTRAINT ck_order_event_status_domain CHECK (status IN
            ('PENDING','FILLED','PARTIALLY_FILLED','REJECTED','SKIPPED','CANCELLED')),
        CONSTRAINT ck_order_event_no_overfill CHECK (filled_shares <= requested_shares),
        CONSTRAINT ck_order_event_non_negative_request CHECK (requested_shares >= 0)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_order_event_run ON backtest.order_event(backtest_run_id)",
    """
    CREATE INDEX IF NOT EXISTS ix_order_event_run_date
        ON backtest.order_event(backtest_run_id, execution_date)
    """,
    # ---- fills ------------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS backtest.fill_event (
        fill_id             TEXT PRIMARY KEY,
        order_id            TEXT NOT NULL REFERENCES backtest.order_event(order_id)
            ON DELETE CASCADE,
        backtest_run_id     TEXT NOT NULL
            REFERENCES backtest.backtest_run(backtest_run_id) ON DELETE CASCADE,
        listing_id          UUID NOT NULL,
        side                TEXT NOT NULL,
        shares              INTEGER NOT NULL,
        price               NUMERIC(28,8) NOT NULL,
        commission          NUMERIC(28,8) NOT NULL DEFAULT 0,
        stamp_duty          NUMERIC(28,8) NOT NULL DEFAULT 0,
        transfer_fee        NUMERIC(28,8) NOT NULL DEFAULT 0,
        slippage            NUMERIC(28,8) NOT NULL DEFAULT 0,
        net_cash            NUMERIC(28,8) NOT NULL,
        trade_date          DATE NOT NULL,
        fill_seq            INTEGER NOT NULL DEFAULT 0,
        trade_id            TEXT NOT NULL DEFAULT '',
        exit_event_id       TEXT NOT NULL DEFAULT '',
        intraday_timestamp  TIMESTAMPTZ,
        CONSTRAINT ck_fill_event_side_domain CHECK (side IN ('BUY','SELL')),
        CONSTRAINT ck_fill_event_positive_shares CHECK (shares > 0)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_fill_event_run ON backtest.fill_event(backtest_run_id)",
    "CREATE INDEX IF NOT EXISTS ix_fill_event_order ON backtest.fill_event(order_id)",
    # ---- trade lifecycle --------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS backtest.trade_lifecycle (
        trade_id            TEXT PRIMARY KEY,
        backtest_run_id     TEXT NOT NULL
            REFERENCES backtest.backtest_run(backtest_run_id) ON DELETE CASCADE,
        listing_id          UUID NOT NULL,
        initial_signal_id   TEXT NOT NULL DEFAULT '',
        opened_date         DATE NOT NULL,
        closed_date         DATE,
        status              TEXT NOT NULL DEFAULT 'OPEN',
        entry_qty           INTEGER NOT NULL DEFAULT 0,
        exit_qty            INTEGER NOT NULL DEFAULT 0,
        open_qty            INTEGER NOT NULL DEFAULT 0,
        avg_entry_price     NUMERIC(28,8) NOT NULL DEFAULT 0,
        avg_exit_price      NUMERIC(28,8) NOT NULL DEFAULT 0,
        gross_pnl           NUMERIC(28,8) NOT NULL DEFAULT 0,
        net_pnl             NUMERIC(28,8) NOT NULL DEFAULT 0,
        gross_return        NUMERIC(20,8) NOT NULL DEFAULT 0,
        net_return          NUMERIC(20,8) NOT NULL DEFAULT 0,
        total_cost          NUMERIC(28,8) NOT NULL DEFAULT 0,
        holding_days        INTEGER NOT NULL DEFAULT 0,
        exit_reason         TEXT NOT NULL DEFAULT 'OPEN',
        CONSTRAINT ck_trade_lifecycle_status_domain
            CHECK (status IN ('OPEN','CLOSED','UNRESOLVED')),
        CONSTRAINT ck_trade_lifecycle_non_negative_entry CHECK (entry_qty >= 0),
        CONSTRAINT ck_trade_lifecycle_non_negative_exit CHECK (exit_qty >= 0),
        CONSTRAINT ck_trade_lifecycle_non_negative_open CHECK (open_qty >= 0)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_trade_lifecycle_run ON backtest.trade_lifecycle(backtest_run_id)",
    # ---- allocations ------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS backtest.trade_fill_allocation (
        trade_id            TEXT NOT NULL
            REFERENCES backtest.trade_lifecycle(trade_id) ON DELETE CASCADE,
        fill_id             TEXT NOT NULL REFERENCES backtest.fill_event(fill_id)
            ON DELETE CASCADE,
        allocation_role     TEXT NOT NULL,
        backtest_run_id     TEXT NOT NULL
            REFERENCES backtest.backtest_run(backtest_run_id) ON DELETE CASCADE,
        allocated_qty       INTEGER NOT NULL,
        PRIMARY KEY (trade_id, fill_id, allocation_role),
        CONSTRAINT ck_trade_fill_allocation_role_domain
            CHECK (allocation_role IN ('ENTRY','EXIT')),
        CONSTRAINT ck_trade_fill_allocation_non_negative_allocation
            CHECK (allocated_qty >= 0)
    )
    """,
    # ---- exit events ------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS backtest.exit_event (
        exit_event_id       TEXT PRIMARY KEY,
        backtest_run_id     TEXT NOT NULL
            REFERENCES backtest.backtest_run(backtest_run_id) ON DELETE CASCADE,
        trade_id            TEXT NOT NULL DEFAULT '',
        listing_id          UUID,
        decision_date       DATE NOT NULL,
        reason              TEXT NOT NULL,
        reference_price     NUMERIC(28,8) NOT NULL DEFAULT 0,
        stop_price          NUMERIC(28,8) NOT NULL DEFAULT 0,
        take_price          NUMERIC(28,8) NOT NULL DEFAULT 0,
        status              TEXT NOT NULL DEFAULT 'pending',
        trigger_type        TEXT NOT NULL DEFAULT 'gap',
        triggered_at        TIMESTAMPTZ,
        CONSTRAINT ck_exit_event_status_domain
            CHECK (status IN ('pending','partial','complete','abandoned'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_exit_event_run ON backtest.exit_event(backtest_run_id)",
    # ---- cash ledger ------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS backtest.cash_ledger (
        backtest_run_id     TEXT NOT NULL
            REFERENCES backtest.backtest_run(backtest_run_id) ON DELETE CASCADE,
        seq                 INTEGER NOT NULL,
        trade_date          DATE NOT NULL,
        kind                TEXT NOT NULL,
        listing_id          UUID,
        shares              INTEGER NOT NULL DEFAULT 0,
        cash_delta          NUMERIC(28,8) NOT NULL,
        balance_after       NUMERIC(28,8),
        note                TEXT NOT NULL DEFAULT '',
        intraday_timestamp  TIMESTAMPTZ,
        PRIMARY KEY (backtest_run_id, seq),
        CONSTRAINT ck_cash_ledger_kind_domain
            CHECK (kind IN ('BUY','SELL','MARK','CASH','ADJUSTMENT')),
        CONSTRAINT ck_cash_ledger_non_negative_seq CHECK (seq >= 0)
    )
    """,
    # ---- position snapshots ----------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS backtest.position_snapshot (
        backtest_run_id     TEXT NOT NULL
            REFERENCES backtest.backtest_run(backtest_run_id) ON DELETE CASCADE,
        trade_date          DATE NOT NULL,
        listing_id          UUID NOT NULL,
        shares              INTEGER NOT NULL,
        avg_cost            NUMERIC(28,8) NOT NULL DEFAULT 0,
        last_price          NUMERIC(28,8) NOT NULL DEFAULT 0,
        market_value        NUMERIC(28,8) NOT NULL DEFAULT 0,
        price_stale         BOOLEAN NOT NULL DEFAULT FALSE,
        PRIMARY KEY (backtest_run_id, trade_date, listing_id),
        CONSTRAINT ck_position_snapshot_non_negative_shares CHECK (shares >= 0)
    )
    """,
    # ---- equity points ----------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS backtest.equity_point (
        backtest_run_id     TEXT NOT NULL
            REFERENCES backtest.backtest_run(backtest_run_id) ON DELETE CASCADE,
        trade_date          DATE NOT NULL,
        point_seq           INTEGER NOT NULL DEFAULT 0,
        cash                NUMERIC(28,8) NOT NULL,
        market_value        NUMERIC(28,8) NOT NULL DEFAULT 0,
        total_asset         NUMERIC(28,8) NOT NULL,
        nav                 NUMERIC(20,8) NOT NULL DEFAULT 0,
        cumulative_return   NUMERIC(20,8) NOT NULL DEFAULT 0,
        PRIMARY KEY (backtest_run_id, trade_date),
        CONSTRAINT ck_equity_point_non_negative_seq CHECK (point_seq >= 0)
    )
    """,
    # ---- deviations -------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS backtest.execution_deviation (
        backtest_run_id     TEXT NOT NULL
            REFERENCES backtest.backtest_run(backtest_run_id) ON DELETE CASCADE,
        seq                 INTEGER NOT NULL,
        trade_date          DATE NOT NULL,
        listing_id          UUID NOT NULL,
        target_weight       NUMERIC(20,8) NOT NULL DEFAULT 0,
        target_shares       INTEGER NOT NULL DEFAULT 0,
        filled_shares       INTEGER NOT NULL DEFAULT 0,
        reason              TEXT NOT NULL,
        PRIMARY KEY (backtest_run_id, seq),
        CONSTRAINT ck_execution_deviation_non_negative_seq CHECK (seq >= 0),
        CONSTRAINT ck_execution_deviation_no_overfill CHECK (filled_shares <= target_shares)
    )
    """,
    # ---- validation results ----------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS backtest.validation_result (
        backtest_run_id     TEXT NOT NULL
            REFERENCES backtest.backtest_run(backtest_run_id) ON DELETE CASCADE,
        check_id            TEXT NOT NULL,
        status              TEXT NOT NULL,
        expected            TEXT,
        actual              TEXT,
        message             TEXT,
        validated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (backtest_run_id, check_id),
        CONSTRAINT ck_validation_result_status_domain CHECK (status IN ('PASS','FAIL'))
    )
    """,
    # ---- manifest disclosure columns -------------------------------------
    "ALTER TABLE backtest.run_manifest ADD COLUMN IF NOT EXISTS trade_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE backtest.run_manifest ADD COLUMN IF NOT EXISTS exit_event_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE backtest.run_manifest ADD COLUMN IF NOT EXISTS deviation_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE backtest.run_manifest ADD COLUMN IF NOT EXISTS equity_point_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE backtest.run_manifest ADD COLUMN IF NOT EXISTS ledger_entry_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE backtest.run_manifest ADD COLUMN IF NOT EXISTS execution_engine TEXT",
    "ALTER TABLE backtest.run_manifest ADD COLUMN IF NOT EXISTS execution_semantics JSONB",
    "ALTER TABLE backtest.run_manifest ADD COLUMN IF NOT EXISTS fill_policy TEXT",
    "ALTER TABLE backtest.run_manifest ADD COLUMN IF NOT EXISTS result_content_hash TEXT",
    "ALTER TABLE backtest.run_manifest ADD COLUMN IF NOT EXISTS published_at TIMESTAMPTZ",
    # ---- immutability -----------------------------------------------------
    # RAISE ... USING MESSAGE (no % placeholders) so the statement is identical
    # under alembic online execution and offline --sql generation, which escapes
    # '%' to '%%' and would otherwise change the plpgsql format string.
    """
    CREATE OR REPLACE FUNCTION backtest.reject_run_mutation() RETURNS trigger
    LANGUAGE plpgsql AS $fn$
    BEGIN
        RAISE EXCEPTION USING MESSAGE =
            'backtest.' || TG_TABLE_NAME || ' is immutable: ' || TG_OP ||
            ' is rejected; publish a new backtest_run_id instead of overwriting a completed run';
    END;
    $fn$
    """,
    # ---- fill integrity ---------------------------------------------------
    # A Fill must reference an existing Order and the cumulative filled shares
    # may never exceed that Order's requested shares. Enforced in the database
    # so no writer can publish an over-filled order.
    """
    CREATE OR REPLACE FUNCTION backtest.fill_within_order() RETURNS trigger
    LANGUAGE plpgsql AS $fn$
    DECLARE
        requested INTEGER;
        already   INTEGER;
    BEGIN
        SELECT o.requested_shares INTO requested
        FROM backtest.order_event o WHERE o.order_id = NEW.order_id;
        IF requested IS NULL THEN
            RAISE EXCEPTION USING MESSAGE =
                'fill ' || NEW.fill_id || ' references unknown order ' || NEW.order_id;
        END IF;
        SELECT COALESCE(SUM(f.shares), 0) INTO already
        FROM backtest.fill_event f WHERE f.order_id = NEW.order_id;
        IF already + NEW.shares > requested THEN
            RAISE EXCEPTION USING MESSAGE =
                'fill ' || NEW.fill_id || ' would overfill order ' || NEW.order_id ||
                ': cumulative ' || (already + NEW.shares) || ' > requested ' || requested;
        END IF;
        RETURN NEW;
    END;
    $fn$
    """,
)

_DROP_TABLES = (
    "validation_result",
    "execution_deviation",
    "equity_point",
    "position_snapshot",
    "cash_ledger",
    "exit_event",
    "trade_fill_allocation",
    "trade_lifecycle",
    "fill_event",
    "order_event",
)

_DROP_COLUMNS = (
    "published_at",
    "result_content_hash",
    "fill_policy",
    "execution_semantics",
    "execution_engine",
    "ledger_entry_count",
    "equity_point_count",
    "deviation_count",
    "exit_event_count",
    "trade_count",
)


def upgrade() -> None:
    for statement in _CREATE:
        op.execute(statement)
    for table in IMMUTABLE_TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS no_silent_overwrite ON backtest.{table}")
        op.execute(
            f"CREATE TRIGGER no_silent_overwrite BEFORE UPDATE ON backtest.{table} "
            "FOR EACH ROW EXECUTE FUNCTION backtest.reject_run_mutation()"
        )
    op.execute("DROP TRIGGER IF EXISTS fill_within_order ON backtest.fill_event")
    op.execute(
        "CREATE TRIGGER fill_within_order BEFORE INSERT ON backtest.fill_event "
        "FOR EACH ROW EXECUTE FUNCTION backtest.fill_within_order()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS fill_within_order ON backtest.fill_event")
    for table in IMMUTABLE_TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS no_silent_overwrite ON backtest.{table}")
    for column in _DROP_COLUMNS:
        op.execute(f"ALTER TABLE backtest.run_manifest DROP COLUMN IF EXISTS {column}")
    for table in _DROP_TABLES:
        op.execute(f"DROP TABLE IF EXISTS backtest.{table} CASCADE")
    op.execute("DROP FUNCTION IF EXISTS backtest.fill_within_order()")
    op.execute("DROP FUNCTION IF EXISTS backtest.reject_run_mutation()")
