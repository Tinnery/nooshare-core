r"""squash: market schema current form as a single revision

Revision ID: 0001_squash_current
Revises: None
Create Date: 2026-12-04

The 12-step incremental chain (20261203_9e9d08a0bcd5 .. 20261204dc3b4d5e6f7a)
was NEVER replayed incrementally against any persistent database: the shared
dev DB has never been migrated (market schema = 0 tables) and test databases
are created fresh per run. The chain was fake history — its decision record
lives in git history and TECHNICAL_DECISIONS.md, which is the repo's standing
"no in-DB audit chain; rely on VCS + logs" ruling applied to schema DDL.

This single revision materializes the schema in its CURRENT form.

WP-00 amendment (2026-12-05) — frozen literal DDL
-------------------------------------------------
The original form of this revision built the tables through
``Base.metadata.create_all(bind)`` and tore them down with ``drop_all``, which
made the emitted DDL follow whatever the ORM said *at run time*. That is not an
immutable migration: an unrelated ORM edit silently changed what revision 0001
produces, and ``alembic check`` could never distinguish "the model moved" from
"the schema drifted".

User authorization (2026-12-05 04:56, one-time exemption) — the ruling is that
this is not a relaxation of migration immutability but the repair of an initial
revision that had never reached a persistent database: ``nooshare_dev``'s market
schema was still empty (re-verified at authorization time: ``\dt market.*``
returns no tables), and execution against a throwaway CI database is not a
persistent deployment.

Scope of the exemption, and nothing beyond it:

* dynamic ``create_all()`` -> the literal DDL this revision now owns;
* ``drop_all()`` -> explicit, reviewable reverse DDL;
* the accepted 11-table model is unchanged — no table added or removed, no
  business semantics edited;
* validated on an isolated PostgreSQL: fresh install, upgrade, downgrade,
  re-upgrade, and ``alembic check``;
* verified that a later ORM change no longer alters what 0001 emits.

Not covered: editing an already-deployed migration, refactoring the ORM
alongside this change, any DDL/DML against ``nooshare_dev``, or treating this
as standing permission to rewrite migration history.

Once WP-00 is accepted this revision becomes genuinely frozen history, and
every later schema change goes through a new forward migration.

Provenance of ``_MARKET_SCHEMA_DDL``: ``pg_dump --schema-only --no-owner
--no-privileges`` of a database built by the pre-amendment revision, restricted
to market-schema tables, constraints, indexes and comments. Trigger functions
and triggers are excluded because this revision already spells them out as
literal SQL; ``public.alembic_version`` is excluded because Alembic owns it.
Acceptance requires a byte-identical ``pg_dump`` diff between the
``create_all`` product and this literal DDL product.

The five interval-overlap trigger functions remain explicit SQL (SQLAlchemy
cannot declare PL/pgSQL): pg_advisory_xact_lock per listing + self-exclusion by
the real PK per operation. Derived from the external-review fix
(20261204da1f2e3b4c5d); the pre-review buggy bodies are not recreated.

The 2026-12-04 entity-boundary ruling (design TD §13) was applied by editing
the ORM and this single revision, not by stacking a 0002: the branch has never
been merged and never migrated a persistent database, so a second revision
would again be history nobody replayed.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0001_squash_current"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# Frozen literal DDL — tables, constraints, indexes, comments. Objects are
# separated by a blank-line pair so the block stays diffable against pg_dump
# output; _statements() splits on exactly that separator. Order matters: all
# CREATE TABLEs precede the ALTER TABLE constraints, and the foreign keys last
# reference market.listing, which the table block already created.
_MARKET_SCHEMA_DDL = """
CREATE TABLE market.corporate_action (
    listing_id uuid NOT NULL,
    action_type_code text NOT NULL,
    effective_date date NOT NULL,
    asset_class text DEFAULT 'stock'::text NOT NULL,
    cash_dividend_per_10 numeric(12,4),
    rights_price numeric(12,4),
    bonus_and_capitalization_per_10 numeric(12,4),
    rights_shares_per_10 numeric(12,4),
    CONSTRAINT ck_corporate_action_action_type_domain CHECK ((action_type_code = 'ex_dividend_rights'::text)),
    CONSTRAINT ck_corporate_action_asset_class_stock_scope CHECK ((asset_class = 'stock'::text)),
    CONSTRAINT ck_corporate_action_bonus_capitalization_nonnegative CHECK ((bonus_and_capitalization_per_10 >= (0)::numeric)),
    CONSTRAINT ck_corporate_action_cash_dividend_nonnegative CHECK ((cash_dividend_per_10 >= (0)::numeric)),
    CONSTRAINT ck_corporate_action_ex_dividend_terms_required CHECK (((action_type_code <> 'ex_dividend_rights'::text) OR ((cash_dividend_per_10 IS NOT NULL) AND (rights_price IS NOT NULL) AND (bonus_and_capitalization_per_10 IS NOT NULL) AND (rights_shares_per_10 IS NOT NULL)))),
    CONSTRAINT ck_corporate_action_rights_price_nonnegative CHECK ((rights_price >= (0)::numeric)),
    CONSTRAINT ck_corporate_action_rights_shares_nonnegative CHECK ((rights_shares_per_10 >= (0)::numeric))
);


COMMENT ON TABLE market.corporate_action IS 'Corporate actions: one event type per listing per effective date. Natural key (listing_id, action_type_code, effective_date) — several action types may share a date. Admitted type: ex_dividend_rights (tong.gbbq category=1), four non-null non-negative values in original per-10-share units; c3 is bonus+capitalization combined (bonus_and_capitalization_per_10). Each type binds its own terms columns with a CHECK. Stock scope enforced via composite FK on (listing_id, asset_class). No status, no announcement/record/payment dates, no version/lineage/write-time. No backfill here.';


COMMENT ON COLUMN market.corporate_action.action_type_code IS 'Action type; value domain CHECK-bound (today: ex_dividend_rights).';


COMMENT ON COLUMN market.corporate_action.asset_class IS 'Scope pin: stock-only facts. CHECK-locked to ''stock''; composite FK target listing(listing_id, asset_class).';


CREATE TABLE market.daily_adjustment_factor (
    listing_id uuid NOT NULL,
    trade_date date NOT NULL,
    adjustment_method text NOT NULL,
    adjustment_factor numeric(24,12) NOT NULL,
    CONSTRAINT ck_daily_adjustment_factor_adjustment_method_domain CHECK ((adjustment_method = 'HFQ'::text)),
    CONSTRAINT ck_daily_adjustment_factor_factor_positive CHECK ((adjustment_factor > (0)::numeric))
);


COMMENT ON TABLE market.daily_adjustment_factor IS 'Current adjustment factor; natural key (listing_id, trade_date, adjustment_method). Only HFQ is stored (anchored at 1.0 on the listing''s first bar; multiply raw price). QFQ is derived at read time as HFQ(d)/HFQ(latest) and is not stored. No factor set, no version, no write-time.';


CREATE TABLE market.daily_bar (
    listing_id uuid NOT NULL,
    trade_date date NOT NULL,
    open_price numeric(20,8) NOT NULL,
    high_price numeric(20,8) NOT NULL,
    low_price numeric(20,8) NOT NULL,
    close_price numeric(20,8) NOT NULL,
    volume_quantity numeric(24,6),
    turnover_amount numeric(28,8),
    prev_close_price numeric(20,8),
    CONSTRAINT ck_daily_bar_amount_nonnegative CHECK (((turnover_amount IS NULL) OR (turnover_amount >= (0)::numeric))),
    CONSTRAINT ck_daily_bar_ohlc_ordering CHECK (((high_price >= low_price) AND (high_price >= open_price) AND (high_price >= close_price) AND (low_price <= open_price) AND (low_price <= close_price))),
    CONSTRAINT ck_daily_bar_volume_nonnegative CHECK (((volume_quantity IS NULL) OR (volume_quantity >= (0)::numeric)))
);


COMMENT ON TABLE market.daily_bar IS 'Canonical daily bars; one row per (listing, trade_date).';


CREATE TABLE market.intraday_bar (
    listing_id uuid NOT NULL,
    trade_date date NOT NULL,
    interval_seconds integer NOT NULL,
    bar_start_at timestamp with time zone NOT NULL,
    bar_end_at timestamp with time zone NOT NULL,
    open_price numeric(20,8) NOT NULL,
    high_price numeric(20,8) NOT NULL,
    low_price numeric(20,8) NOT NULL,
    close_price numeric(20,8) NOT NULL,
    volume_quantity numeric(24,6),
    turnover_amount numeric(28,8),
    CONSTRAINT ck_intraday_bar_amount_nonnegative CHECK (((turnover_amount IS NULL) OR (turnover_amount >= (0)::numeric))),
    CONSTRAINT ck_intraday_bar_end_after_start CHECK ((bar_end_at > bar_start_at)),
    CONSTRAINT ck_intraday_bar_interval_positive CHECK ((interval_seconds > 0)),
    CONSTRAINT ck_intraday_bar_ohlc_ordering CHECK (((high_price >= low_price) AND (high_price >= open_price) AND (high_price >= close_price) AND (low_price <= open_price) AND (low_price <= close_price))),
    CONSTRAINT ck_intraday_bar_volume_nonnegative CHECK (((volume_quantity IS NULL) OR (volume_quantity >= (0)::numeric)))
);


COMMENT ON TABLE market.intraday_bar IS 'Canonical intraday bars; one row per (listing, date, interval, start).';


CREATE TABLE market.listing (
    listing_id uuid NOT NULL,
    exchange_code text NOT NULL,
    symbol_code text NOT NULL,
    asset_class text NOT NULL,
    list_date date,
    delist_date date,
    CONSTRAINT ck_listing_asset_class_domain CHECK ((asset_class = ANY (ARRAY['stock'::text, 'bond'::text, 'etf'::text, 'block'::text, 'index'::text, 'repo'::text, 'bstock'::text]))),
    CONSTRAINT ck_listing_delist_after_list CHECK (((delist_date IS NULL) OR (list_date IS NULL) OR (delist_date >= list_date))),
    CONSTRAINT ck_listing_exchange_code_domain CHECK ((exchange_code = ANY (ARRAY['sh'::text, 'sz'::text, 'bj'::text]))),
    CONSTRAINT ck_listing_symbol_code_format CHECK ((symbol_code ~ '^[0-9]{6}$'::text))
);


CREATE TABLE market.listing_name_history (
    listing_id uuid NOT NULL,
    effective_from date NOT NULL,
    effective_to date,
    display_name text NOT NULL,
    CONSTRAINT ck_listing_name_history_display_name_nonempty CHECK ((display_name <> ''::text)),
    CONSTRAINT ck_listing_name_history_name_interval_sane CHECK (((effective_to IS NULL) OR (effective_to >= effective_from)))
);


COMMENT ON TABLE market.listing_name_history IS 'Market-valid display name history; no write-time or version columns. effective_to is last valid day (inclusive), NULL = still current.';


CREATE TABLE market.listing_price_limit (
    listing_id uuid NOT NULL,
    asset_class text DEFAULT 'stock'::text NOT NULL,
    effective_from date NOT NULL,
    effective_to date,
    limit_applies boolean NOT NULL,
    limit_ratio numeric(9,4),
    CONSTRAINT ck_listing_price_limit_asset_class_stock_scope CHECK ((asset_class = 'stock'::text)),
    CONSTRAINT ck_listing_price_limit_limit_applies_matches_ratio CHECK ((limit_applies = (limit_ratio IS NOT NULL))),
    CONSTRAINT ck_listing_price_limit_limit_ratio_positive CHECK (((limit_ratio IS NULL) OR (limit_ratio > (0)::numeric))),
    CONSTRAINT ck_listing_price_limit_price_limit_interval_sane CHECK (((effective_to IS NULL) OR (effective_to >= effective_from)))
);


COMMENT ON TABLE market.listing_price_limit IS 'Per-listing daily price-limit intervals (ju.limit_ratio, unit percent kept verbatim: 5.0 ST / 10.0 main board / 20.0 ChiNext+STAR); effective_to is last valid day (inclusive), NULL = still in force. A covering row is an explicit fact: limit_applies=TRUE means the band applies at limit_ratio; limit_applies=FALSE (limit_ratio NULL) means the exchange applied NO price limit (e.g. a new listing''s first five trading days, which upstream encodes as an absent row). No covering row = UNKNOWN. Stock scope enforced via composite FK on (listing_id, asset_class). ST linkage is already baked into upstream ratios, so no risk-status dimension. Not a venue-level rule matrix: no wildcard segments, no tick/lot/T+1 constants. No backfill here.';


COMMENT ON COLUMN market.listing_price_limit.asset_class IS 'Scope pin: stock-only facts. CHECK-locked to ''stock''; composite FK target listing(listing_id, asset_class).';


COMMENT ON COLUMN market.listing_price_limit.limit_applies IS 'TRUE: the daily price band applies (limit_ratio > 0). FALSE: the exchange applied no price limit on these dates (limit_ratio NULL).';


COMMENT ON COLUMN market.listing_price_limit.limit_ratio IS 'Daily limit in PERCENT, verbatim (5.0 = 5%).';


CREATE TABLE market.listing_risk_status (
    listing_id uuid NOT NULL,
    asset_class text DEFAULT 'stock'::text NOT NULL,
    effective_from date NOT NULL,
    effective_to date,
    risk_status_code text NOT NULL,
    CONSTRAINT ck_listing_risk_status_asset_class_stock_scope CHECK ((asset_class = 'stock'::text)),
    CONSTRAINT ck_listing_risk_status_risk_interval_sane CHECK (((effective_to IS NULL) OR (effective_to >= effective_from))),
    CONSTRAINT ck_listing_risk_status_risk_status_code_evidence_bound CHECK ((risk_status_code = 'ST'::text))
);


COMMENT ON TABLE market.listing_risk_status IS 'Market-valid ST warning intervals; effective_to is last valid day (inclusive), NULL = still in force. NORMAL = no covering row. Stock scope enforced via composite FK on (listing_id, asset_class). No reason/write-time/state column. No backfill here.';


COMMENT ON COLUMN market.listing_risk_status.asset_class IS 'Scope pin: stock-only facts. CHECK-locked to ''stock''; composite FK target listing(listing_id, asset_class).';


CREATE TABLE market.listing_share_capital (
    listing_id uuid NOT NULL,
    asset_class text DEFAULT 'stock'::text NOT NULL,
    effective_from date NOT NULL,
    effective_to date,
    total_shares_10k numeric(18,4) NOT NULL,
    float_shares_10k numeric(18,4) NOT NULL,
    CONSTRAINT ck_listing_share_capital_asset_class_stock_scope CHECK ((asset_class = 'stock'::text)),
    CONSTRAINT ck_listing_share_capital_float_shares_10k_within_total CHECK ((float_shares_10k <= total_shares_10k)),
    CONSTRAINT ck_listing_share_capital_share_capital_interval_sane CHECK (((effective_to IS NULL) OR (effective_to >= effective_from))),
    CONSTRAINT ck_listing_share_capital_share_counts_10k_nonnegative CHECK (((total_shares_10k >= (0)::numeric) AND (float_shares_10k >= (0)::numeric)))
);


COMMENT ON TABLE market.listing_share_capital IS 'Share-capital validity intervals (ju.valuation capitalization/circulating_cap, unit 10k shares kept verbatim and explicit in the _10k column names); effective_to is last valid day (inclusive), NULL = still in force. Stock scope enforced via composite FK on (listing_id, asset_class). Market cap and turnover are derivable (capitalization x close; volume / float) and are NOT stored. Free-float has no upstream source and no column. No backfill here.';


COMMENT ON COLUMN market.listing_share_capital.asset_class IS 'Scope pin: stock-only facts. CHECK-locked to ''stock''; composite FK target listing(listing_id, asset_class).';


CREATE TABLE market.listing_trading_status (
    listing_id uuid NOT NULL,
    effective_from date NOT NULL,
    effective_to date,
    CONSTRAINT ck_listing_trading_status_trading_interval_sane CHECK (((effective_to IS NULL) OR (effective_to >= effective_from)))
);


COMMENT ON TABLE market.listing_trading_status IS 'Market-valid trading suspension intervals; effective_to is last suspended day (inclusive), NULL = still suspended. Normal trading = no covering row. Only the suspension event is modelled: no status code (upstream paused is boolean and uncollected), no reason/write-time/state column. No backfill.';


CREATE TABLE market.trading_calendar (
    trade_date date NOT NULL,
    is_trading_day boolean NOT NULL,
    CONSTRAINT ck_trading_calendar_weekend_closed CHECK (((NOT is_trading_day) OR (EXTRACT(isodow FROM trade_date) <= (5)::numeric)))
);


COMMENT ON TABLE market.trading_calendar IS 'One open/closed market fact per calendar date; closed dates are stored. No venue/session/version/write-time. No backfill: upstream has no closed-day rows.';


ALTER TABLE ONLY market.corporate_action
    ADD CONSTRAINT pk_corporate_action PRIMARY KEY (listing_id, action_type_code, effective_date);


ALTER TABLE ONLY market.daily_adjustment_factor
    ADD CONSTRAINT pk_daily_adjustment_factor PRIMARY KEY (listing_id, trade_date, adjustment_method);


ALTER TABLE ONLY market.daily_bar
    ADD CONSTRAINT pk_daily_bar PRIMARY KEY (listing_id, trade_date);


ALTER TABLE ONLY market.intraday_bar
    ADD CONSTRAINT pk_intraday_bar PRIMARY KEY (listing_id, trade_date, interval_seconds, bar_start_at);


ALTER TABLE ONLY market.listing
    ADD CONSTRAINT pk_listing PRIMARY KEY (listing_id);


ALTER TABLE ONLY market.listing_name_history
    ADD CONSTRAINT pk_listing_name_history PRIMARY KEY (listing_id, effective_from);


ALTER TABLE ONLY market.listing_price_limit
    ADD CONSTRAINT pk_listing_price_limit PRIMARY KEY (listing_id, effective_from);


ALTER TABLE ONLY market.listing_risk_status
    ADD CONSTRAINT pk_listing_risk_status PRIMARY KEY (listing_id, effective_from);


ALTER TABLE ONLY market.listing_share_capital
    ADD CONSTRAINT pk_listing_share_capital PRIMARY KEY (listing_id, effective_from);


ALTER TABLE ONLY market.listing_trading_status
    ADD CONSTRAINT pk_listing_trading_status PRIMARY KEY (listing_id, effective_from);


ALTER TABLE ONLY market.trading_calendar
    ADD CONSTRAINT pk_trading_calendar PRIMARY KEY (trade_date);


ALTER TABLE ONLY market.listing
    ADD CONSTRAINT uq_listing_exchange_symbol UNIQUE (exchange_code, symbol_code);


ALTER TABLE ONLY market.listing
    ADD CONSTRAINT uq_listing_id_asset_class UNIQUE (listing_id, asset_class);


CREATE INDEX ix_intraday_bar_listing_interval_start ON market.intraday_bar USING btree (listing_id, interval_seconds, bar_start_at);


ALTER TABLE ONLY market.corporate_action
    ADD CONSTRAINT fk_corporate_action_listing_scope FOREIGN KEY (listing_id, asset_class) REFERENCES market.listing(listing_id, asset_class);


ALTER TABLE ONLY market.daily_adjustment_factor
    ADD CONSTRAINT fk_daily_adjustment_factor_listing_id_listing FOREIGN KEY (listing_id) REFERENCES market.listing(listing_id);


ALTER TABLE ONLY market.daily_bar
    ADD CONSTRAINT fk_daily_bar_listing_id_listing FOREIGN KEY (listing_id) REFERENCES market.listing(listing_id);


ALTER TABLE ONLY market.intraday_bar
    ADD CONSTRAINT fk_intraday_bar_listing_id_listing FOREIGN KEY (listing_id) REFERENCES market.listing(listing_id);


ALTER TABLE ONLY market.listing_name_history
    ADD CONSTRAINT fk_listing_name_history_listing_id_listing FOREIGN KEY (listing_id) REFERENCES market.listing(listing_id);


ALTER TABLE ONLY market.listing_price_limit
    ADD CONSTRAINT fk_listing_price_limit_listing_scope FOREIGN KEY (listing_id, asset_class) REFERENCES market.listing(listing_id, asset_class);


ALTER TABLE ONLY market.listing_risk_status
    ADD CONSTRAINT fk_listing_risk_status_listing_scope FOREIGN KEY (listing_id, asset_class) REFERENCES market.listing(listing_id, asset_class);


ALTER TABLE ONLY market.listing_share_capital
    ADD CONSTRAINT fk_listing_share_capital_listing_scope FOREIGN KEY (listing_id, asset_class) REFERENCES market.listing(listing_id, asset_class);


ALTER TABLE ONLY market.listing_trading_status
    ADD CONSTRAINT fk_listing_trading_status_listing_id_listing FOREIGN KEY (listing_id) REFERENCES market.listing(listing_id);
"""

_STATEMENT_SEPARATOR = "\n\n\n"


def _statements() -> list[str]:
    """Split the frozen DDL block into individually executable statements."""
    return [s.strip() for s in _MARKET_SCHEMA_DDL.split(_STATEMENT_SEPARATOR) if s.strip()]


# Reverse-dependency drop order for downgrade(). Derived from the FK graph: the
# nine listing-scoped tables reference market.listing; trading_calendar has no
# foreign key. Dropping in this order needs no CASCADE and leaves no dangling
# reference behind.
_DROP_ORDER = (
    "corporate_action",
    "daily_adjustment_factor",
    "daily_bar",
    "intraday_bar",
    "listing_name_history",
    "listing_price_limit",
    "listing_risk_status",
    "listing_share_capital",
    "listing_trading_status",
    "listing",
    "trading_calendar",
)


# (function name, table name, row alias, human label) for all five interval
# tables — same tuples as the external-review fix migration.
_INTERVAL_TABLES = [
    ("listing_name_no_overlap", "listing_name_history", "h", "name"),
    ("listing_risk_no_overlap", "listing_risk_status", "r", "ST"),
    ("listing_trading_no_overlap", "listing_trading_status", "r", "suspension"),
    ("listing_share_capital_no_overlap", "listing_share_capital", "r", "share-capital"),
    ("listing_price_limit_no_overlap", "listing_price_limit", "r", "price-limit"),
]


def _trigger_body(func: str, table: str, alias: str, label: str) -> str:
    # Body derived from 20261204da1f2e3b4c5d with one further fix (2026-12-04,
    # found by the UPSERT behaviour tests): self-exclusion is by PK per
    # operation. INSERT — including the BEFORE INSERT leg of
    # INSERT .. ON CONFLICT DO UPDATE — skips the row carrying NEW's key (if
    # it exists it is the row the conflict path updates, and the BEFORE UPDATE
    # leg re-validates it); UPDATE skips the OLD key. The previous form excluded
    # nothing on INSERT, so correcting an interval through UPSERT was rejected
    # as overlapping its own previous version.
    return f"""
        CREATE OR REPLACE FUNCTION market.{func}()
        RETURNS trigger AS $$
        BEGIN
            -- P1-1 fix: serialize interval writes per listing. Without this
            -- lock two concurrent transactions can both pass the existence
            -- check (neither sees the other's uncommitted row) and commit
            -- overlapping intervals. xact-scoped: released at commit/rollback.
            PERFORM pg_advisory_xact_lock(hashtextextended(NEW.listing_id::text, 42));
            IF EXISTS (
                SELECT 1
                FROM market.{table} {alias}
                WHERE {alias}.listing_id = NEW.listing_id
                  -- Exclude the row being written by its real PK:
                  --   INSERT -> NEW's key; UPDATE -> OLD's key (P1-3: when
                  --   UPDATE moves effective_from the stored row still has
                  --   the old key, and excluding by NEW let a row reject
                  --   itself).
                  AND ROW({alias}.listing_id, {alias}.effective_from) IS DISTINCT FROM
                      ROW(CASE WHEN TG_OP = 'INSERT' THEN NEW.listing_id ELSE OLD.listing_id END,
                          CASE WHEN TG_OP = 'INSERT' THEN NEW.effective_from ELSE OLD.effective_from END)
                  AND daterange({alias}.effective_from, {alias}.effective_to, '[]')
                      && daterange(NEW.effective_from, NEW.effective_to, '[]')
            ) THEN
                RAISE EXCEPTION
                    'overlapping {label} interval for listing %: [%..%] conflicts with existing row',
                    NEW.listing_id, NEW.effective_from, NEW.effective_to;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
    """


def _create_trigger_sql(func: str, table: str) -> str:
    return f"""
        CREATE TRIGGER trg_{func}
        BEFORE INSERT OR UPDATE ON market.{table}
        FOR EACH ROW EXECUTE FUNCTION market.{func}();
    """


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS market")
    # Tables, constraints, indexes and every COMMENT come from the frozen
    # literal DDL above — this revision owns them, so an ORM edit can no longer
    # change what 0001 emits.
    for statement in _statements():
        op.execute(statement)
    # Functions after the tables they reference, triggers after the functions.
    for func, table, alias, label in _INTERVAL_TABLES:
        op.execute(_trigger_body(func, table, alias, label))
        op.execute(_create_trigger_sql(func, table))


def downgrade() -> None:
    # Explicit reverse DDL instead of drop_all(): every dropped object is named,
    # in an order derived from the measured FK graph. Triggers go first so no
    # trigger can fire against a half-dropped table; DROP TABLE would take them
    # with it, but naming them keeps the reversal reviewable.
    for func, table, _alias, _label in _INTERVAL_TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS trg_{func} ON market.{table}")
    for table in _DROP_ORDER:
        op.execute(f"DROP TABLE IF EXISTS market.{table}")
    # Functions outlive their tables, so they are dropped explicitly afterwards.
    for func, _table, _alias, _label in _INTERVAL_TABLES:
        op.execute(f"DROP FUNCTION IF EXISTS market.{func}()")
    op.execute("DROP SCHEMA IF EXISTS market CASCADE")
