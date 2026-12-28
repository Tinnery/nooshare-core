"""Flat Listing identity + market name history (2026-12-04 ADRs).

Identity (flat listing):
  Single table covering seven asset classes: stock / bond / etf / block /
  index / repo / bstock. Six columns; no Issuer/Instrument/Venue tables
  (zero consumers grep-hit those fields).

  UNIQUE(exchange_code, symbol_code): same code cannot exist twice in one
  exchange. Current design does NOT support re-listing with the same code
  after delisting; if real evidence appears, evolve to a time-bounded model.

Name history (market fact, NOT write history):
  listing_name_history records the *market-valid* history of a listing's
  display name — e.g. 000001 深发展A -> 平安银行 on 2012-08-02. This is a
  market fact that must survive any decision to discard quote-version /
  PIT / write-time history: a backtest on 2010 must show the name that was
  valid on that trade date.

  Upstream evidence (ju.name_history, nooshare_dev 2026-12-04):
    4,398 rows, 1,247 codes with >=2 names (max 13 for 600234); fields are
    stock_code / org_name / new_name / start_date / pub_date — there is NO
    end_date, so effective_to is derived from the next start_date minus one
    day at load time. pub_date (disclosure) is deliberately NOT stored —
    it is a source/publication concern, not a market-validity fact.

  ST/*ST label changes are stored verbatim as display_name (user ruling
  2026-12-04): a 2010 report showed the ST-prefixed name, so filtering them
  would erase a real historical display value.

  Validity convention: effective_from is INCLUSIVE; effective_to is the
  LAST valid day (INCLUSIVE), NULL means still current. daterange(from,to,'[]')
  is normalised by PostgreSQL to [from,to+1), so adjacent intervals
  (to = next from - 1 day) do not overlap. Overlap is rejected by a DB-level
  BEFORE INSERT/UPDATE trigger (an EXCLUDE USING gist would be preferred,
  but this PG install ships no extensions, so btree_gist is unavailable).

  NO write-time columns: no recorded_at, available_at, revision_no,
  pub_date, or version chain. A name change adds a new validity row; it
  does not mutate the interval of an existing row unless the upstream
  corrects a historical fact.

Both tables carry NO state/version/lineage columns. list_date/delist_date
and effective_from/effective_to are real market facts; when a row happened
to be inserted is not, and belongs in load logs.
"""

import uuid
from datetime import date

from sqlalchemy import CheckConstraint, Date, ForeignKey, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from nooshare_core.warehouse.schema.base import MARKET_SCHEMA, Base


class Listing(Base):
    """Flat listing identity covering seven asset classes.

    This is the unified market code identity record for current product use,
    covering all seven asset classes. This is NOT claiming that indices, repos,
    etc. are all "securities listings" in financial-legal semantics — they are
    unified under this table because consumers only need four dimensions:
    exchange + code + asset_class + list/delist dates.

    Identity value domains are DB-enforced (external review P1-2, 2026-12-04).
    Evidence (tong.symbol_meta, 14,616 rows, measured 2026-12-04):
      exchange_code  exactly three exchanges trade these codes: sh / sz / bj.
                     XSHE/XSHG-style ISO-ish forms are explicitly NOT part of
                     this contract; adapters normalize at the boundary.
      asset_class    seven measured classes: stock / bond / etf / block /
                     index / repo / bstock (6,166/2,875/2,870/1,325/815/390/167).
      symbol_code    every upstream code is a 6-digit numeric string, so the
                     format is enforced; the (exchange_code, symbol_code)
                     UNIQUE pair is the natural key.
    """

    __tablename__ = "listing"
    __table_args__ = (
        UniqueConstraint("exchange_code", "symbol_code", name="uq_listing_exchange_symbol"),
        # Referenced by the composite stock-scope FKs on the four stock-only
        # fact tables (risk_status / share_capital / price_limit /
        # corporate_action): those tables pin asset_class = 'stock' and carry
        # FK (listing_id, asset_class) -> this pair.
        UniqueConstraint("listing_id", "asset_class", name="uq_listing_id_asset_class"),
        CheckConstraint(
            "exchange_code IN ('sh', 'sz', 'bj')",
            name="exchange_code_domain",
        ),
        CheckConstraint(
            "asset_class IN ('stock', 'bond', 'etf', 'block', 'index', 'repo', 'bstock')",
            name="asset_class_domain",
        ),
        CheckConstraint(
            "symbol_code ~ '^[0-9]{6}$'",
            name="symbol_code_format",
        ),
        CheckConstraint(
            "delist_date IS NULL OR list_date IS NULL OR delist_date >= list_date",
            name="delist_after_list",
        ),
        {"schema": MARKET_SCHEMA},
    )

    listing_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    exchange_code: Mapped[str] = mapped_column(Text, nullable=False)
    symbol_code: Mapped[str] = mapped_column(Text, nullable=False)
    asset_class: Mapped[str] = mapped_column(Text, nullable=False)
    list_date: Mapped[date | None] = mapped_column(Date)
    delist_date: Mapped[date | None] = mapped_column(Date)


class ListingNameHistory(Base):
    """Market-valid display name history for one listing.

    One row per (listing, effective_from). Adjacent intervals are allowed;
    overlapping intervals for the same listing are rejected by a DB-level
    trigger (btree_gist is unavailable on this PG 18.1 install, so a
    EXCLUDE USING gist constraint cannot be used).

    Query a name at a trade date:
        SELECT display_name FROM market.listing_name_history
        WHERE listing_id = :lid AND :d BETWEEN effective_from
              AND COALESCE(effective_to, 'infinity'::date);
    """

    __tablename__ = "listing_name_history"
    __table_args__ = (
        CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name="name_interval_sane",
        ),
        CheckConstraint("display_name <> ''", name="display_name_nonempty"),
        {
            "schema": MARKET_SCHEMA,
            "comment": (
                "Market-valid display name history; no write-time or version columns. "
                "effective_to is last valid day (inclusive), NULL = still current."
            ),
        },
    )

    listing_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{MARKET_SCHEMA}.listing.listing_id"),
        primary_key=True,
    )
    effective_from: Mapped[date] = mapped_column(Date, primary_key=True)
    effective_to: Mapped[date | None] = mapped_column(Date)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
