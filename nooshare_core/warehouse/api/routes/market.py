"""Market data API routes — read-only listing and bar queries."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from nooshare_core.warehouse.api.deps import get_db
from nooshare_core.warehouse.schema.market import DailyBar, IntradayBar, Listing

router = APIRouter(prefix="/market", tags=["market"])


# === Response Models ===
class ListingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    listing_id: uuid.UUID
    exchange_code: str
    symbol_code: str
    asset_class: str
    list_date: date | None = None
    delist_date: date | None = None


class DailyBarResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    listing_id: uuid.UUID
    trade_date: date
    open_price: Decimal
    high_price: Decimal
    low_price: Decimal
    close_price: Decimal
    volume_quantity: Decimal | None = None
    turnover_amount: Decimal | None = None
    prev_close_price: Decimal | None = None


class IntradayBarResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    listing_id: uuid.UUID
    trade_date: date
    interval_seconds: int
    bar_start_at: datetime
    bar_end_at: datetime
    open_price: Decimal
    high_price: Decimal
    low_price: Decimal
    close_price: Decimal
    volume_quantity: Decimal | None = None
    turnover_amount: Decimal | None = None


# === Endpoints ===
@router.get("/listings", response_model=list[ListingResponse])
def list_listings(
    exchange_code: Annotated[str | None, Query(description="Filter by exchange: sh/sz/bj")] = None,
    asset_class: Annotated[str | None, Query(description="Filter by asset class: stock/etf/index/bond/block/repo/bstock")] = None,
    db: Session = Depends(get_db),
):
    """List securities with optional filters."""
    stmt = select(Listing)
    if exchange_code:
        stmt = stmt.where(Listing.exchange_code == exchange_code)
    if asset_class:
        stmt = stmt.where(Listing.asset_class == asset_class)
    return db.scalars(stmt).all()


@router.get("/listings/{listing_id}", response_model=ListingResponse)
def get_listing(listing_id: uuid.UUID, db: Session = Depends(get_db)):
    """Get a single listing by ID."""
    return db.get(Listing, listing_id)


@router.get("/bars/daily", response_model=list[DailyBarResponse])
def get_daily_bars(
    listing_id: Annotated[uuid.UUID, Query(description="Listing UUID")],
    start_date: Annotated[date | None, Query(description="Start date (inclusive)")] = None,
    end_date: Annotated[date | None, Query(description="End date (inclusive)")] = None,
    limit: Annotated[int, Query(ge=1, le=5000, description="Max rows")] = 500,
    db: Session = Depends(get_db),
):
    """Query daily bars for a listing."""
    stmt = select(DailyBar).where(DailyBar.listing_id == listing_id)
    if start_date:
        stmt = stmt.where(DailyBar.trade_date >= start_date)
    if end_date:
        stmt = stmt.where(DailyBar.trade_date <= end_date)
    stmt = stmt.order_by(DailyBar.trade_date.desc()).limit(limit)
    return db.scalars(stmt).all()


@router.get("/bars/intraday", response_model=list[IntradayBarResponse])
def get_intraday_bars(
    listing_id: Annotated[uuid.UUID, Query(description="Listing UUID")],
    trade_date: Annotated[date, Query(description="Trade date")],
    interval_seconds: Annotated[int | None, Query(description="Interval in seconds: 60/300/900/1800/3600")] = None,
    limit: Annotated[int, Query(ge=1, le=10000, description="Max rows")] = 1000,
    db: Session = Depends(get_db),
):
    """Query intraday bars for a listing on a specific date."""
    stmt = select(IntradayBar).where(
        IntradayBar.listing_id == listing_id,
        IntradayBar.trade_date == trade_date
    )
    if interval_seconds:
        stmt = stmt.where(IntradayBar.interval_seconds == interval_seconds)
    stmt = stmt.order_by(IntradayBar.bar_start_at).limit(limit)
    return db.scalars(stmt).all()
