"""Feature Reader — Strategy's only path to published Indicator products.

Indicators owns feature computation; Strategy owns deciding what to do with the
published values. This module is that boundary: a read-only query over a
declared feature product, plus the evidence (a five-field fingerprint) that the
run actually consumed those rows.

Three rules, each covered by a test:

  * values are read, never recomputed — no rolling window, no z-score formula,
    no fill; a NULL stays a missing value;
  * the series is range-bounded at load time and a slice exposes exactly one
    decision day, so a Thesis cannot reach a future feature;
  * what was consumed is fingerprinted, so a StrategyRun can be checked against
    the feature rows it used instead of trusting a caller-supplied label.

Table and column names come from a closed allowlist (``_PRODUCTS``); only values
are ever parameterised, so a request cannot inject an identifier.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal

from nooshare_core.warehouse.repositories.indicators.feature_data import (
    FeatureRowQuery,
    read_feature_rows,
)


ZSCORE_PRODUCT = "indicators.listing_zscore"
CHANGE_POINT_PRODUCT = "indicators.listing_change_point_features"


@dataclass(frozen=True)
class _ProductSpec:
    """A published feature product Strategy is allowed to read."""

    table: str
    columns: tuple[str, ...]
    period_column: str | None
    status_columns: Mapping[str, str] | None = None


_PRODUCTS: dict[str, _ProductSpec] = {
    ZSCORE_PRODUCT: _ProductSpec(
        table="indicators.listing_zscore",
        columns=("close_zscore", "volume_zscore"),
        period_column="period",
    ),
    CHANGE_POINT_PRODUCT: _ProductSpec(
        table="indicators.listing_change_point_features",
        columns=("turnover_log_robust_z", "residual_return_robust_z"),
        period_column=None,
        status_columns={
            "turnover_log_robust_z": "turnover_status",
            "residual_return_robust_z": "return_status",
        },
    ),
}


def known_products() -> tuple[str, ...]:
    """Feature products this reader can address (deterministic order)."""
    return tuple(sorted(_PRODUCTS))


def known_columns(product: str) -> tuple[str, ...]:
    spec = _require_product(product)
    return spec.columns


def _require_product(product: str) -> _ProductSpec:
    try:
        return _PRODUCTS[product]
    except KeyError:
        raise ValueError(
            f"unknown feature product {product!r}; known: {', '.join(known_products())}"
        ) from None


@dataclass(frozen=True)
class FeatureRequest:
    """One declared feature input for one run window."""

    product: str
    column: str
    listing_ids: tuple[str, ...]
    start_date: date
    end_date: date
    period: int | None = None
    producer_run_id: str | None = None
    feature_version: str | None = None
    source_fingerprint: str | None = None

    def __post_init__(self) -> None:
        spec = _require_product(self.product)
        if self.column not in spec.columns:
            raise ValueError(
                f"column {self.column!r} is not published by {self.product}; "
                f"known: {', '.join(spec.columns)}"
            )
        if spec.period_column is not None and (self.period is None or self.period < 1):
            raise ValueError(
                f"{self.product} is period-scoped; period must be a positive int"
            )
        identity = (self.producer_run_id, self.feature_version, self.source_fingerprint)
        if any(value is not None for value in identity) and not all(value is not None for value in identity):
            raise ValueError("feature source identity requires producer_run_id, feature_version and source_fingerprint together")
        if self.producer_run_id is not None:
            try:
                uuid.UUID(self.producer_run_id)
            except (ValueError, AttributeError):
                raise ValueError("producer_run_id must be a UUID") from None
            if not self.feature_version or not self.feature_version.strip():
                raise ValueError("feature_version must be non-empty")
            fingerprint = self.source_fingerprint or ""
            if len(fingerprint) != 64 or any(ch not in "0123456789abcdef" for ch in fingerprint):
                raise ValueError("source_fingerprint must be a lowercase SHA-256 hex digest")
        if not self.listing_ids:
            raise ValueError("a feature request needs at least one listing_id")
        if len(set(self.listing_ids)) != len(self.listing_ids):
            raise ValueError("listing_ids must be de-duplicated before requesting")
        if self.start_date > self.end_date:
            raise ValueError(
                f"start_date {self.start_date} is after end_date {self.end_date}"
            )

    def canonical(self) -> dict[str, object]:
        result: dict[str, object] = {
            "product": self.product,
            "column": self.column,
            "period": self.period,
            "listing_count": len(self.listing_ids),
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
        }
        if self.product == CHANGE_POINT_PRODUCT:
            result.update({
                "producer_run_id": self.producer_run_id,
                "feature_version": self.feature_version,
                "source_fingerprint": self.source_fingerprint,
            })
        return result


@dataclass(frozen=True)
class FeatureRequestSet:
    """A fixed collection of feature inputs for the same listings and window."""

    requests: tuple[FeatureRequest, ...]

    def __post_init__(self) -> None:
        if not self.requests:
            raise ValueError("a feature request set must contain at least one request")
        first = self.requests[0]
        columns: set[str] = set()
        for request in self.requests:
            if (
                request.listing_ids != first.listing_ids
                or request.start_date != first.start_date
                or request.end_date != first.end_date
            ):
                raise ValueError(
                    "all feature requests in a set must share listing_ids and date window"
                )
            if request.column in columns:
                raise ValueError(
                    f"duplicate feature column in request set: {request.column!r}"
                )
            columns.add(request.column)

    def canonical(self) -> dict[str, object]:
        return {
            "request_set_version": "1",
            "requests": [request.canonical() for request in self.requests],
        }

    def bind_product_identity(
        self,
        product: str,
        *,
        producer_run_id: str,
        feature_version: str,
        source_fingerprint: str,
    ) -> FeatureRequestSet:
        """Bind requests to one exact immutable product publication."""
        if not any(request.product == product for request in self.requests):
            raise ValueError(f"request set does not include {product!r}")
        bound = tuple(
            replace(
                request,
                producer_run_id=producer_run_id,
                feature_version=feature_version,
                source_fingerprint=source_fingerprint,
            )
            if request.product == product
            else request
            for request in self.requests
        )
        return FeatureRequestSet(bound)


@dataclass(frozen=True)
class FeatureFingerprint:
    """Five-field input evidence for a feature read, plus its kind.

    Same field set as Backtest's market ``InputEvidenceFingerprint`` so a
    StrategyRun's ``input_fingerprints`` list stays homogeneous; ``kind`` tells a
    reader which input a fingerprint describes.
    """

    source_product: str
    listing_id: str
    date_range: tuple[date, date]
    row_count: int
    content_hash: str
    kind: str = "feature"
    producer_run_id: str | None = None
    feature_version: str | None = None
    source_fingerprint: str | None = None

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            "kind": self.kind,
            "source_product": self.source_product,
            "listing_id": self.listing_id,
            "date_range": [self.date_range[0].isoformat(), self.date_range[1].isoformat()],
            "row_count": self.row_count,
            "content_hash": self.content_hash,
        }
        if self.producer_run_id is not None:
            result.update({
                "producer_run_id": self.producer_run_id,
                "feature_version": self.feature_version,
                "source_fingerprint": self.source_fingerprint,
            })
        return result


@dataclass(frozen=True)
class FeatureSlice:
    """One decision day's values for one feature column.

    Satisfies ``theses.context.DecisionDayFeatures``: this is the only feature
    surface a Thesis sees, and it holds a single day by construction.
    """

    trade_date: date
    column: str
    values: Mapping[str, Decimal]
    statuses: Mapping[str, str] = field(default_factory=dict)
    observed_listings: frozenset[str] = frozenset()

    def columns(self) -> tuple[str, ...]:
        return (self.column,)

    def value(self, listing_id: str, column: str) -> float | None:
        if column != self.column:
            raise KeyError(
                f"slice carries {self.column!r} only, got {column!r}"
            )
        found = self.values.get(listing_id)
        return None if found is None else float(found)

    def status(self, listing_id: str, column: str) -> str | None:
        if column != self.column:
            raise KeyError(
                f"slice carries {self.column!r} only, got {column!r}"
            )
        explicit = self.statuses.get(listing_id)
        if explicit is not None:
            return explicit
        if listing_id in self.observed_listings:
            return "NULL_VALUE" if listing_id not in self.values else "VALID"
        return "ROW_MISSING"


@dataclass(frozen=True)
class FeatureSliceSet:
    """Several declared feature columns for one decision day only."""

    trade_date: date
    slices: tuple[FeatureSlice, ...]

    def columns(self) -> tuple[str, ...]:
        return tuple(sorted(item.column for item in self.slices))

    def value(self, listing_id: str, column: str) -> float | None:
        for item in self.slices:
            if item.column == column:
                return item.value(listing_id, column)
        raise KeyError(
            f"feature {column!r} is not in this slice; available: "
            f"{', '.join(self.columns())}"
        )

    def status(self, listing_id: str, column: str) -> str | None:
        for item in self.slices:
            if item.column == column:
                return item.status(listing_id, column)
        raise KeyError(
            f"feature {column!r} is not in this slice; available: "
            f"{', '.join(self.columns())}"
        )


@dataclass(frozen=True)
class FeatureSeries:
    """The rows one request returned, validated and range-bounded."""

    request: FeatureRequest
    rows: tuple[tuple[str, date, Decimal], ...]
    observations: tuple[tuple[str, date, Decimal | None, str | None], ...] = ()

    @classmethod
    def from_rows(
        cls, request: FeatureRequest, rows: Iterable[Sequence]
    ) -> FeatureSeries:
        """Build a series from raw ``(listing_id, trade_date, value)`` rows.

        Fail-closed validation: a row outside the requested window, for an
        unrequested listing, or duplicated for one (listing, day) means the read
        is not what the run declared, so it is refused instead of trimmed.
        """
        allowed = set(request.listing_ids)
        cleaned: list[tuple[str, date, Decimal]] = []
        observations: list[tuple[str, date, Decimal | None, str | None]] = []
        seen: set[tuple[str, date]] = set()
        for row in rows:
            listing_id, trade_date, value = str(row[0]), row[1], row[2]
            status = None if len(row) < 4 or row[3] is None else str(row[3])
            if listing_id not in allowed:
                raise ValueError(
                    f"feature row for unrequested listing {listing_id!r}"
                )
            if not request.start_date <= trade_date <= request.end_date:
                raise ValueError(
                    f"feature row dated {trade_date} is outside "
                    f"[{request.start_date}, {request.end_date}]"
                )
            key = (listing_id, trade_date)
            if key in seen:
                raise ValueError(
                    f"duplicate feature row for {listing_id} on {trade_date}"
                )
            # Validate row identity even when the value is NULL. Otherwise a
            # NULL row followed by a populated row for the same key is silently
            # accepted because the NULL used to be skipped before deduplication.
            seen.add(key)
            numeric_value = None if value is None else Decimal(str(value))
            observations.append((listing_id, trade_date, numeric_value, status))
            if numeric_value is not None:
                cleaned.append((listing_id, trade_date, numeric_value))
        cleaned.sort(key=lambda item: (item[1], item[0]))
        observations.sort(key=lambda item: (item[1], item[0]))
        return cls(
            request=request,
            rows=tuple(cleaned),
            observations=tuple(observations),
        )

    @property
    def row_count(self) -> int:
        """Backward-compatible count of valid numeric feature observations."""
        return len(self.rows)

    @property
    def valid_value_count(self) -> int:
        return len(self.rows)

    @property
    def source_row_count(self) -> int:
        """All source rows, including NULL values and explicit status codes."""
        return len(self._all_observations())

    def _all_observations(self) -> tuple[tuple[str, date, Decimal | None, str | None], ...]:
        if self.observations:
            return self.observations
        return tuple((listing_id, day, value, None) for listing_id, day, value in self.rows)

    def days(self) -> tuple[date, ...]:
        """Decision days with a source row, including explicit missing values."""
        seen: dict[date, None] = {}
        for _, trade_date, _, _ in self._all_observations():
            seen.setdefault(trade_date, None)
        return tuple(seen)

    def slice(self, decision_date: date) -> FeatureSlice:
        """The values for one decision day — never a window, never the future.

        from_rows canonicalizes observations by (trade_date, listing_id).
        Binary-search that ordered sequence so each daily decision visits only
        the rows for its own date instead of rescanning the entire history.
        """
        observations = self._all_observations()
        if self.observations:
            first = bisect_left(
                observations, decision_date, key=lambda item: item[1]
            )
            last = bisect_right(
                observations, decision_date, key=lambda item: item[1]
            )
            day_observations = observations[first:last]
        else:
            # Backward compatibility for callers that construct FeatureSeries
            # directly with legacy three-field rows: unlike from_rows(), that
            # constructor path does not promise canonical ordering.
            day_observations = tuple(
                item for item in observations if item[1] == decision_date
            )

        values: dict[str, Decimal] = {}
        statuses: dict[str, str] = {}
        observed_listings: set[str] = set()
        for listing_id, trade_date, value, status in day_observations:
            observed_listings.add(listing_id)
            if value is not None:
                values[listing_id] = value
            if status is not None:
                statuses[listing_id] = status
        return FeatureSlice(
            trade_date=decision_date,
            column=self.request.column,
            values=values,
            statuses=statuses,
            observed_listings=frozenset(observed_listings),
        )

    def content_hash(self) -> str:
        """SHA-256 over the request identity and the product's declared evidence.

        Legacy products without explicit status columns keep their original
        numeric-row hash contract. The change-point product has declared status
        columns, so its NULL observations and status codes are part of identity.
        """
        spec = _require_product(self.request.product)
        digest = hashlib.sha256()
        # This is byte-equivalent to json.dumps({"request": ..., "rows": ...},
        # sort_keys=True, separators=(",", ":")), but does not allocate a second
        # list of millions of row arrays or one enormous canonical JSON string.
        digest.update(b'{"request":')
        digest.update(
            json.dumps(
                self.request.canonical(),
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        digest.update(b',"rows":[')
        first = True
        if spec.status_columns is None:
            observations = (
                (listing_id, trade_date, value, None)
                for listing_id, trade_date, value in self.rows
            )
            include_status = False
        else:
            observations = self._all_observations()
            include_status = True

        for listing_id, trade_date, value, status in observations:
            if not first:
                digest.update(b",")
            row: list[object] = [
                listing_id,
                trade_date.isoformat(),
                None if value is None else str(value),
            ]
            if include_status:
                row.append(status)
            digest.update(
                json.dumps(row, separators=(",", ":")).encode("utf-8")
            )
            first = False
        digest.update(b"]}")
        return digest.hexdigest()

    def fingerprint(self) -> FeatureFingerprint:
        """Input evidence for this read.

        ``date_range`` is the range actually observed, not the range requested:
        an empty read has no range and raises, because a run that consumed
        nothing must not publish a fingerprint that looks like it did.
        """
        if not self.rows:
            raise ValueError(
                f"no {self.request.column} rows for {self.request.product} in "
                f"[{self.request.start_date}, {self.request.end_date}]"
            )
        # Preserve the established fingerprint date_range semantics: only
        # valid numeric feature observations determine the range. NULL/status
        # rows remain part of content_hash(), so missingness still changes
        # input identity without shifting the published valid-data range.
        dates = tuple(dict.fromkeys(trade_date for _, trade_date, _ in self.rows))
        listing_field = (
            self.request.listing_ids[0]
            if len(self.request.listing_ids) == 1
            else f"universe[{len(self.request.listing_ids)}]"
        )
        return FeatureFingerprint(
            source_product=self.request.product,
            listing_id=listing_field,
            date_range=(dates[0], dates[-1]),
            row_count=self.row_count,
            content_hash=self.content_hash(),
            producer_run_id=self.request.producer_run_id,
            feature_version=self.request.feature_version,
            source_fingerprint=self.request.source_fingerprint,
        )


@dataclass(frozen=True)
class FeatureSeriesSet:
    """A repeatable-read set of aligned feature series."""

    request_set: FeatureRequestSet
    series: tuple[FeatureSeries, ...]

    def __post_init__(self) -> None:
        if len(self.series) != len(self.request_set.requests):
            raise ValueError("feature series count does not match request set")

    def slice(self, decision_date: date) -> FeatureSliceSet:
        return FeatureSliceSet(
            trade_date=decision_date,
            slices=tuple(item.slice(decision_date) for item in self.series),
        )

    def fingerprints(self) -> tuple[FeatureFingerprint, ...]:
        return tuple(item.fingerprint() for item in self.series)


class FeatureReader:
    """Read-only access to published feature products."""

    def __init__(self, db_url: str) -> None:
        self._db_url = db_url

    def read(self, request: FeatureRequest) -> FeatureSeries:
        """Execute one request and return its validated series."""
        result = self.read_many(FeatureRequestSet((request,)))
        return result.series[0]

    def read_many(self, request_set: FeatureRequestSet) -> FeatureSeriesSet:
        """Read the requested columns from one repeatable-read Warehouse snapshot."""
        for request in request_set.requests:
            if request.product == CHANGE_POINT_PRODUCT and (
                request.producer_run_id is None
                or request.feature_version is None
                or request.source_fingerprint is None
            ):
                raise ValueError(
                    "CPO feature reads require producer_run_id, feature_version "
                    "and source_fingerprint for one immutable publication"
                )
        queries: list[FeatureRowQuery] = []
        for request in request_set.requests:
            spec = _require_product(request.product)
            if (
                request.product == CHANGE_POINT_PRODUCT
                and (
                    request.producer_run_id is None
                    or request.feature_version is None
                    or request.source_fingerprint is None
                )
            ):
                raise ValueError(
                    "CPO feature reads require an exact COMPLETE producer run identity"
                )
            queries.append(
                FeatureRowQuery(
                    table=spec.table,
                    column=request.column,
                    listing_ids=tuple(uuid.UUID(x) for x in request.listing_ids),
                    start_date=request.start_date,
                    end_date=request.end_date,
                    period_column=spec.period_column,
                    period=request.period,
                    status_column=(
                        None
                        if spec.status_columns is None
                        else spec.status_columns.get(request.column)
                    ),
                    cpo_identity=(
                        (
                            uuid.UUID(request.producer_run_id),
                            request.feature_version,
                            request.source_fingerprint,
                        )
                        if request.product == CHANGE_POINT_PRODUCT
                        else None
                    ),
                )
            )
        all_rows = read_feature_rows(self._db_url, queries)
        series = tuple(
            FeatureSeries.from_rows(request, rows)
            for request, rows in zip(request_set.requests, all_rows, strict=True)
        )
        return FeatureSeriesSet(request_set=request_set, series=series)

__all__ = [
    "CHANGE_POINT_PRODUCT",
    "ZSCORE_PRODUCT",
    "FeatureFingerprint",
    "FeatureReader",
    "FeatureRequest",
    "FeatureRequestSet",
    "FeatureSeries",
    "FeatureSeriesSet",
    "FeatureSlice",
    "FeatureSliceSet",
    "known_columns",
    "known_products",
]
