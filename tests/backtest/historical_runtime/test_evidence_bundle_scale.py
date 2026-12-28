"""Evidence Bundle at representative scale — measured, not asserted by feel.

The bundle freezes every bar a run consumed as canonical JSON, gzip + base64.
This test builds one through the production builder at a scale a one-year,
few-hundred-listing universe produces and RECORDS what it costs: item rows,
raw (canonical JSON) size, compressed size, build time, peak memory during
build, and persist + readback + verify time. The numbers are printed and
attached to the JUnit report (``record_property``); nothing here claims
market-scale (thousands of listings) behaviour, which was not measured.
"""

from __future__ import annotations

import base64
import json
import time
import tracemalloc
from datetime import date, timedelta
from decimal import Decimal

import pytest

from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.domain.models import Bar as KernelBar
from nooshare_core.backtest.historical_runtime import market_loader
from nooshare_core.backtest.historical_runtime.clock import DailyClock, TradingCalendar
from nooshare_core.backtest.historical_runtime.evidence_bundle import (
    ENCODING_JSON_GZIP_BASE64,
    InputEvidenceBundle,
    build_run_evidence_bundle,
)
from nooshare_core.backtest.historical_runtime.kernel_execution import (
    EXECUTION_ENGINE,
    FixedSharesAllocation,
    KernelExecutionConfig,
    ListingIdentity,
)
from nooshare_core.backtest.historical_runtime.manifest import Replayability, StrategyRunRef
from nooshare_core.backtest.historical_runtime.models import Bar, Signal, SignalAction
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset

# Representative scale: one year of trading days for a mid-size universe.
LISTINGS = 500
DAYS = 250
SRUN = "srun-scale"
START = date(2024, 1, 2)


def _trading_days(count: int) -> list[date]:
    days: list[date] = []
    current = START
    while len(days) < count:
        if current.isoweekday() <= 5:
            days.append(current)
        current += timedelta(days=1)
    return days


def _sealed(bars: list[Bar], calendar: TradingCalendar, product: str) -> DailyClock:
    # The production loader's own seal-issuing helper: loader seals may only be
    # minted from the loader module, so the builder is invoked through it.
    return market_loader._sealed_clock(
        bars=bars, calendar=calendar, source_product=product, calendar_source="official"
    )


def _build() -> tuple[InputEvidenceBundle, dict[str, int], float, float]:
    days = _trading_days(DAYS)
    calendar = TradingCalendar(trading_days=days)
    listings = [f"{600000 + i:06d}.SH" for i in range(LISTINGS)]
    research_bars: list[Bar] = []
    execution_bars: dict[int, dict[str, KernelBar]] = {}
    for d_i, day in enumerate(days):
        ymd = day.year * 10000 + day.month * 100 + day.day
        day_map: dict[str, KernelBar] = {}
        for l_i, listing in enumerate(listings):
            px = Decimal(10 + (d_i * 7 + l_i) % 50) / Decimal(4)
            research_bars.append(
                Bar(
                    listing_id=listing,
                    trade_date=day,
                    open=px * 2,
                    high=px * 2 + 1,
                    low=px * 2 - 1,
                    close=px * 2,
                    volume=1000 + l_i,
                )
            )
            day_map[listing] = KernelBar(
                date=ymd,
                symbol=listing,
                open=px,
                high=px + Decimal("0.5"),
                low=px - Decimal("0.5"),
                close=px,
                volume=1000 + l_i,
                mark_price=px,
                pre_close=px,
                canonical_id=listing,
                exchange="sh",
                limit_up_price=px * Decimal("1.1"),
                limit_down_price=px * Decimal("0.9"),
                trading_days_since_list=100 + d_i,
                list_date=20200101,
            )
        execution_bars[ymd] = day_map
    research = _sealed(research_bars, calendar, "market.daily_bar_hfq")
    execution = _sealed(list(research_bars), calendar, "market.daily_bar")
    dataset = SignalDataset.of(
        [
            Signal(SRUN, listing, days[0], SignalAction.ENTRY)
            for listing in listings[::10]  # one ENTRY signal per ten listings
        ],
        strategy_run_id=SRUN,
    )
    ref = StrategyRunRef(SRUN, dataset.schema_version, dataset.content_hash())
    identities = {listing: ListingIdentity(listing, "sh", listing[:6]) for listing in listings}
    config = KernelExecutionConfig(
        allocation=FixedSharesAllocation(100),
        cost_model=CostModel(0.0, 0.0, 0.0, 0.0),
        listing_identities=identities,
    )

    tracemalloc.start()
    t0 = time.perf_counter()
    bundle = build_run_evidence_bundle(
        strategy_run_ref=ref,
        dataset=dataset,
        research_clock=research,
        execution_clock=execution,
        days=days,
        execution_bars_by_date=execution_bars,
        execution_semantics={"decision_model": "signal_events"},
        execution_engine=EXECUTION_ENGINE,
        start_date=days[0],
        end_date=days[-1],
        universe_listings=listings,
        identity_facts=identities,
        limit_facts=config.limit_facts,
        suspension_facts=config.suspension_facts,
        corporate_actions=(),
    )
    build_seconds = time.perf_counter() - t0
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    raw_bytes = compressed_bytes = item_rows = 0
    for item in bundle.items:
        item_rows += item.row_count
        if item.encoding == ENCODING_JSON_GZIP_BASE64:
            compressed_bytes += len(base64.b64decode(item.content))
        else:
            compressed_bytes += len(item.content)
        raw_bytes += len(item.canonical_text())
    sizes = {
        "listings": LISTINGS,
        "trading_days": DAYS,
        "research_bar_rows": len(research_bars),
        "execution_bar_rows": sum(len(m) for m in execution_bars.values()),
        "signal_rows": len(dataset.signals),
        "total_item_rows": item_rows,
        "raw_json_bytes": raw_bytes,
        "gzip_bytes": compressed_bytes,
    }
    return bundle, sizes, build_seconds, peak


@pytest.fixture(scope="module")
def built():
    return _build()


def test_scale_bundle_is_full_and_verifies(built):
    bundle, sizes, _, _ = built
    assert bundle.replayability() == Replayability.FULL
    assert all(bundle.verify().values())
    assert sizes["research_bar_rows"] == sizes["execution_bar_rows"] == LISTINGS * DAYS


def test_scale_bundle_records_its_cost(built, record_property, capsys):
    bundle, sizes, build_seconds, peak = built

    # Persist: the JSONB document the database would hold. Readback: parse it,
    # rebuild the bundle and re-verify every item's content digest.
    t0 = time.perf_counter()
    document = json.dumps(bundle.to_dict(), separators=(",", ":"), sort_keys=True)
    persist_seconds = time.perf_counter() - t0
    t1 = time.perf_counter()
    restored = InputEvidenceBundle.from_dict(json.loads(document))
    assert all(restored.verify().values())
    assert restored == bundle
    readback_seconds = time.perf_counter() - t1

    measurements = {
        **{k: v for k, v in sizes.items()},
        "document_bytes": len(document),
        "build_seconds": round(build_seconds, 3),
        "build_peak_memory_mib": round(peak / 2**20, 1),
        "persist_json_seconds": round(persist_seconds, 3),
        "readback_verify_seconds": round(readback_seconds, 3),
        "raw_to_gzip_ratio": round(sizes["raw_json_bytes"] / max(sizes["gzip_bytes"], 1), 1),
    }
    for key, value in measurements.items():
        record_property(key, value)
    print("\nEvidence Bundle scale measurement:", json.dumps(measurements, indent=2))

    # Only sanity bounds that would indicate a regression in the encoder itself;
    # these are not a scalability claim.
    assert sizes["gzip_bytes"] < sizes["raw_json_bytes"]
    assert measurements["raw_to_gzip_ratio"] > 2
