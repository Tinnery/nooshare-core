"""Backtest Result Read API — the Host's public read contract.

Read-only projections of published ``backtest.*`` facts for consumers such as
Studio. Framework-agnostic by design: this module returns plain data and never
imports FastAPI or any HTTP layer, so Backtest does not acquire a web framework
as a core dependency. A consumer that wants HTTP wraps these functions; a
consumer that wants a CLI prints them.

Contract rules:
  * every function is a read-only query — nothing here can trigger a backtest, mutate a
    run or create data;
  * results are paginated with a stable ordering, so two readers see the same
    page;
  * values are returned exactly as persisted (Decimal as string, dates as ISO),
    because recomputing a metric in the read layer would create a second source
    of truth;
  * a missing run yields ``None`` / an empty page, never a synthesized placeholder.

Row key sets are part of the contract and are pinned by
``tests/historical_runtime/test_read_api_contract.py``.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from nooshare_core.warehouse.repositories.backtest import read_queries as queries
from nooshare_core.warehouse.repositories.backtest.read_queries import (
    ALLOCATION_COLUMNS,
    CASH_COLUMNS,
    DEVIATION_COLUMNS,
    EQUITY_COLUMNS,
    EVALUATION_SUMMARY_COLUMNS,
    EXIT_EVENT_COLUMNS,
    FILL_COLUMNS,
    ORDER_COLUMNS,
    POSITION_COLUMNS,
    RUN_DETAIL_COLUMNS,
    RUN_SUMMARY_COLUMNS,
    TRADE_COLUMNS,
    VALIDATION_COLUMNS,
)

if TYPE_CHECKING:  # imported lazily at runtime to keep this module import-light
    from nooshare_core.backtest.historical_runtime.evidence_bundle import EvidenceItem
    from nooshare_core.backtest.historical_runtime.manifest import InputEvidenceFingerprint

DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 1000


@dataclass(frozen=True)
class Page:
    """One page of a read contract: rows plus enough metadata to keep paging."""

    items: list[dict[str, Any]]
    limit: int
    offset: int
    returned: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "items": self.items,
            "limit": self.limit,
            "offset": self.offset,
            "returned": self.returned,
        }


def _jsonable(value: Any) -> Any:
    """Project a database value onto JSON-safe primitives without recomputing."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def _project(row: dict[str, Any]) -> dict[str, Any]:
    return {name: _jsonable(value) for name, value in row.items()}


def _clamp(limit: int, offset: int) -> tuple[int, int]:
    return max(1, min(int(limit), MAX_PAGE_SIZE)), max(0, int(offset))


# --- BacktestRun -------------------------------------------------------------

def list_backtest_runs(
    db_url: str,
    *,
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
    strategy_run_id: str | None = None,
) -> Page:
    """BacktestRun list, newest first, optionally filtered by StrategyRun."""
    limit, offset = _clamp(limit, offset)
    items = [
        _project(row)
        for row in queries.query_backtest_runs(
            db_url, limit=limit, offset=offset, strategy_run_id=strategy_run_id
        )
    ]
    return Page(items=items, limit=limit, offset=offset, returned=len(items))


def get_backtest_run(db_url: str, backtest_run_id: str) -> dict[str, Any] | None:
    """One run: identity, consumed StrategyRun reference and execution semantics."""
    row = queries.query_backtest_run(db_url, backtest_run_id)
    return None if row is None else _project(row)


def get_run_manifest(db_url: str, backtest_run_id: str) -> dict[str, Any] | None:
    """The frozen manifest document as published (input evidence and semantics)."""
    row = queries.query_run_manifest(db_url, backtest_run_id)
    if row is None:
        return None
    return {
        name: _jsonable(value) for name, value in row.items()
    }


FINGERPRINT_CONTENT_VERIFIED = "content_verified"
FINGERPRINT_CONTENT_MISMATCH = "content_mismatch"
FINGERPRINT_MAPPING_AMBIGUOUS = "mapping_ambiguous"
FINGERPRINT_CONTENT_UNAVAILABLE = "content_unavailable"
# A manifest without an Evidence Bundle (published before B4) carries
# fingerprints whose *shape* can be checked but whose *content* nothing can be
# compared against. That is a historical state, reported as such — never as
# verified.
FINGERPRINT_STRUCTURE_ONLY = "structurally_valid_content_unverified"

_FINGERPRINT_ROLE_ITEMS = {
    "execution": "execution_bars_raw",
    "research": "research_bars_hfq",
}


def _evidence_bar(value: dict[str, Any]) -> SimpleNamespace | None:
    """Project one decoded evidence row onto the fields ``bar_canonical`` reads.

    Research rows are frozen ``Bar`` objects (``listing_id``, ISO ``trade_date``);
    execution rows are frozen kernel bars (``symbol``, ``date`` as YYYYMMDD int).
    """
    listing_id = value.get("listing_id", value.get("symbol"))
    raw_date = value.get("trade_date", value.get("date"))
    if listing_id is None or raw_date is None:
        return None
    if isinstance(raw_date, int):
        trade_date = date(raw_date // 10000, raw_date // 100 % 100, raw_date % 100)
    else:
        trade_date = date.fromisoformat(str(raw_date))
    return SimpleNamespace(
        listing_id=str(listing_id),
        trade_date=trade_date,
        open=Decimal(str(value["open"])),
        high=Decimal(str(value["high"])),
        low=Decimal(str(value["low"])),
        close=Decimal(str(value["close"])),
        volume=None if value.get("volume") is None else int(value["volume"]),
    )


def fingerprint_digest_from_evidence(
    fingerprint: InputEvidenceFingerprint,
    item: EvidenceItem,
    universe_listings: list[str] | None,
) -> tuple[str, int]:
    """Recompute a fingerprint's ``content_hash`` from frozen evidence rows.

    Mirrors how the fingerprint was produced (``api.bars_content_hash`` over
    the bars the session delivered in ``[start, end]``): research rows are
    filtered to the fingerprint's date range because the research store also
    freezes warmup bars. A universe-scoped fingerprint (``listing_id`` equal to
    the universe tag) combines the universe membership hash with the bars hash
    exactly as ``MultiListingSession.input_fingerprint`` does; a single-listing
    fingerprint hashes only that listing's bars.

    Returns ``(content_hash, bar_count)``. Raises ``ValueError`` when a row
    cannot be projected (a malformed bar is not silently skipped).
    """
    from nooshare_core.backtest.historical_runtime.api import bars_content_hash
    from nooshare_core.backtest.historical_runtime.universe import Universe

    start, end = fingerprint.date_range
    bars: list[SimpleNamespace] = []
    for value in item.decode():
        try:
            bar = _evidence_bar(value)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"evidence row is not a bar: {value!r}: {exc}") from exc
        if bar is None:
            raise ValueError(f"evidence row lacks listing/date fields: {value!r}")
        if start <= bar.trade_date <= end:
            bars.append(bar)
    if universe_listings is not None:
        universe = Universe.of(universe_listings)
        if fingerprint.listing_id == universe.tag():
            members = set(universe.listing_ids)
            bars = [bar for bar in bars if bar.listing_id in members]
            combined = hashlib.sha256(
                (universe.content_hash() + bars_content_hash(bars)).encode("utf-8")
            ).hexdigest()
            return combined, len(bars)
    bars = [bar for bar in bars if bar.listing_id == fingerprint.listing_id]
    return bars_content_hash(bars), len(bars)


def _verify_fingerprint_contents(
    fingerprints: list[InputEvidenceFingerprint],
    manifest_doc: dict[str, Any],
    issues: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Map each fingerprint to its Evidence Item and compare content digests.

    The mapping is by the clock the fingerprint was bound to: the manifest's
    ``input_provenance`` seals name the execution and research source products,
    which are the ``schema_version`` of the ``execution_bars_raw`` and
    ``research_bars_hfq`` items. Without a unique mapping the fingerprint is
    reported as unverified — a round-trip through the serializer proves nothing
    about content and is not treated as verification.
    """
    results: list[dict[str, Any]] = []
    bundle_dict = manifest_doc.get("input_evidence_bundle")
    if not bundle_dict:
        for idx, fp in enumerate(fingerprints):
            results.append({
                "index": idx,
                "source_product": fp.source_product,
                "status": FINGERPRINT_STRUCTURE_ONLY,
                "detail": "manifest has no input evidence bundle to compare against",
            })
        return results

    from nooshare_core.backtest.historical_runtime.evidence_bundle import (
        EvidenceItemName,
        InputEvidenceBundle,
    )

    bundle = InputEvidenceBundle.from_dict(bundle_dict)
    seals = manifest_doc.get("input_provenance") or {}
    universe_listings: list[str] | None = None
    config_item = bundle.item(EvidenceItemName.EXECUTION_CONFIG)
    if config_item is not None and config_item.recoverable:
        config_rows = config_item.decode()
        if config_rows and isinstance(config_rows[0].get("universe"), list):
            universe_listings = [str(x) for x in config_rows[0]["universe"]]

    for idx, fp in enumerate(fingerprints):
        entry: dict[str, Any] = {"index": idx, "source_product": fp.source_product}
        roles = [
            role for role, item_name in _FINGERPRINT_ROLE_ITEMS.items()
            if (seals.get(role) or {}).get("source_product") == fp.source_product
        ]
        if len(roles) == 1:
            names = [_FINGERPRINT_ROLE_ITEMS[roles[0]]]
        else:
            names = [
                name for name in _FINGERPRINT_ROLE_ITEMS.values()
                if (bundle.item(name) is not None
                    and bundle.item(name).schema_version == fp.source_product)  # type: ignore[union-attr]
            ]
        if len(names) > 1:
            entry.update(status=FINGERPRINT_MAPPING_AMBIGUOUS,
                         detail=f"source product maps to several evidence items: {names}")
            issues.append({"issue": "fingerprint_mapping_ambiguous", "index": idx,
                           "source_product": fp.source_product, "candidates": names})
            results.append(entry)
            continue
        item = bundle.item(names[0]) if names else None
        entry["evidence_item"] = names[0] if names else None
        if item is None or not item.recoverable:
            entry.update(
                status=FINGERPRINT_CONTENT_UNAVAILABLE,
                detail="no recoverable evidence item holds the content this fingerprint covers",
            )
            issues.append({"issue": "fingerprint_content_unavailable", "index": idx,
                           "source_product": fp.source_product})
            results.append(entry)
            continue
        try:
            digest, bar_count = fingerprint_digest_from_evidence(fp, item, universe_listings)
        except ValueError as exc:
            entry.update(status=FINGERPRINT_CONTENT_UNAVAILABLE, detail=str(exc))
            issues.append({"issue": "fingerprint_content_unavailable", "index": idx,
                           "source_product": fp.source_product, "error": str(exc)})
            results.append(entry)
            continue
        entry["recomputed_content_hash"] = digest
        entry["recomputed_row_count"] = bar_count
        if digest != fp.content_hash:
            entry.update(status=FINGERPRINT_CONTENT_MISMATCH,
                         detail="content hash of the frozen evidence differs from the fingerprint")
            issues.append({"issue": "fingerprint_content_mismatch", "index": idx,
                           "source_product": fp.source_product,
                           "fingerprint_content_hash": fp.content_hash,
                           "evidence_content_hash": digest})
        elif bar_count != fp.row_count:
            entry.update(status=FINGERPRINT_CONTENT_MISMATCH,
                         detail="frozen evidence holds a different number of bars")
            issues.append({"issue": "fingerprint_row_count_mismatch", "index": idx,
                           "source_product": fp.source_product,
                           "fingerprint_row_count": fp.row_count, "evidence_row_count": bar_count})
        else:
            entry.update(status=FINGERPRINT_CONTENT_VERIFIED,
                         detail="content digest recomputed from frozen evidence matches")
        results.append(entry)
    return results


def get_run_manifest_verified(
    db_url: str, backtest_run_id: str
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Read back a manifest and verify its input fingerprints against content.

    Returns:
        A tuple of (manifest_dict, verification_issues).
        If manifest_dict is None, the manifest was not found.

        Each reconstructed fingerprint is mapped to the Evidence Item that
        holds the bars it covered and its ``content_hash`` is recomputed from
        the frozen rows (``raw["fingerprint_verification"]``). Issues are
        reported for a content mismatch, an ambiguous mapping, and content
        that a bundle should hold but does not; a manifest without a bundle is
        reported as ``structurally_valid_content_unverified`` — a historical
        state, not a verification. ``raw["fingerprints_content_verified"]`` is
        True only when every fingerprint was recomputed and matched.
    """
    from nooshare_core.backtest.historical_runtime.manifest import InputEvidenceFingerprint

    raw = get_run_manifest(db_url, backtest_run_id)
    if raw is None:
        return None, [{"issue": "manifest_not_found", "backtest_run_id": backtest_run_id}]

    issues: list[dict[str, Any]] = []

    # Reconstruct and structurally validate fingerprints
    fingerprints_raw = raw.get("input_fingerprints") or []
    reconstructed: list[InputEvidenceFingerprint] = []
    for idx, fp_dict in enumerate(fingerprints_raw):
        try:
            reconstructed.append(InputEvidenceFingerprint.from_dict(fp_dict))
        except (KeyError, ValueError, TypeError) as exc:
            issues.append({
                "issue": "fingerprint_reconstruction_failed",
                "index": idx,
                "error": str(exc),
            })

    # Verify manifest document structure
    manifest_doc = raw.get("manifest") or {}
    if not manifest_doc.get("backtest_run_id"):
        issues.append({"issue": "manifest_missing_backtest_run_id"})
    if not manifest_doc.get("strategy_run_ref"):
        issues.append({"issue": "manifest_missing_strategy_run_ref"})

    # Verify fingerprint content against the frozen Evidence Bundle
    verification = _verify_fingerprint_contents(reconstructed, manifest_doc, issues)

    raw["verified_fingerprints"] = [fp.to_dict() for fp in reconstructed]
    raw["fingerprint_verification"] = verification
    raw["fingerprints_content_verified"] = bool(reconstructed) and all(
        entry["status"] == FINGERPRINT_CONTENT_VERIFIED for entry in verification
    ) and not any(i["issue"] == "fingerprint_reconstruction_failed" for i in issues)
    raw["verification_issues"] = issues
    return raw, issues


# --- execution facts ---------------------------------------------------------


def list_execution_facts(
    db_url: str,
    backtest_run_id: str,
    fact: str,
    *,
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
    filters: dict[str, Any] | None = None,
) -> Page:
    """Paginated read of one fact family of a run."""
    limit, offset = _clamp(limit, offset)
    rows = queries.query_execution_facts(
        db_url,
        backtest_run_id,
        fact,
        limit=limit,
        offset=offset,
        filters=filters,
    )
    items = [_project(row) for row in rows]
    return Page(items=items, limit=limit, offset=offset, returned=len(items))


def count_execution_facts(db_url: str, backtest_run_id: str) -> dict[str, int]:
    """Row counts per fact family — what a detail page needs to size its paging."""
    return queries.query_execution_fact_counts(db_url, backtest_run_id)


# --- Signal Evaluation reads -------------------------------------------------


def list_signal_evaluations(
    db_url: str,
    *,
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
    strategy_run_id: str | None = None,
) -> Page:
    """Signal Evaluation runs, newest first."""
    limit, offset = _clamp(limit, offset)
    items = [
        _project(row)
        for row in queries.query_signal_evaluations(
            db_url, limit=limit, offset=offset, strategy_run_id=strategy_run_id
        )
    ]
    return Page(items=items, limit=limit, offset=offset, returned=len(items))


def get_signal_evaluation(db_url: str, evaluation_run_id: str) -> dict[str, Any] | None:
    """One evaluation: identity, semantics, per-horizon summaries."""
    detail = queries.query_signal_evaluation(db_url, evaluation_run_id)
    if detail is None:
        return None
    result = {
        name: _jsonable(value)
        for name, value in detail.items()
        if name != "summaries"
    }
    result["summaries"] = [_project(row) for row in detail["summaries"]]
    return result


def list_forward_returns(
    db_url: str,
    evaluation_run_id: str,
    *,
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
    horizon_days: int | None = None,
    status: str | None = None,
    listing_id: str | None = None,
) -> Page:
    """Per-signal forward returns, including the honest non-observations."""
    limit, offset = _clamp(limit, offset)
    rows = queries.query_forward_returns(
        db_url,
        evaluation_run_id,
        limit=limit,
        offset=offset,
        horizon_days=horizon_days,
        status=status,
        listing_id=listing_id,
    )
    items = [_project(row) for row in rows]
    return Page(items=items, limit=limit, offset=offset, returned=len(items))

__all__ = [
    "ALLOCATION_COLUMNS",
    "CASH_COLUMNS",
    "DEFAULT_PAGE_SIZE",
    "DEVIATION_COLUMNS",
    "EQUITY_COLUMNS",
    "EVALUATION_SUMMARY_COLUMNS",
    "EXIT_EVENT_COLUMNS",
    "FILL_COLUMNS",
    "MAX_PAGE_SIZE",
    "ORDER_COLUMNS",
    "POSITION_COLUMNS",
    "Page",
    "RUN_DETAIL_COLUMNS",
    "RUN_SUMMARY_COLUMNS",
    "TRADE_COLUMNS",
    "VALIDATION_COLUMNS",
    "count_execution_facts",
    "get_backtest_run",
    "get_run_manifest",
    "get_run_manifest_verified",
    "get_signal_evaluation",
    "list_backtest_runs",
    "list_execution_facts",
    "list_forward_returns",
    "list_signal_evaluations",
]
