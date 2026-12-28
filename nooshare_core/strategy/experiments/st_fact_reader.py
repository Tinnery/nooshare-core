"""Strategy read-only access to historical ST market facts.

The market fact source is ``market.listing_risk_status`` (Warehouse schema):
one inclusive valid-time interval per ST warning, ``effective_to IS NULL``
meaning open-ended per the source contract. Strategy owns the research policy
(see ``experiments.research_policy``) and only reads the published fact.

Fail-closed coverage contract used by the exclude policy:

  * dates before ``ST_FACT_COVERAGE_FLOOR`` (2020-01-02, the acquisition export
    start's first trading day) are NOT COVERED — never treated as NORMAL;
  * every requested listing must exist in ``market.listing`` and be within the
    policy's covered domain (stock, sh/sz); BSE or non-stock listings are
    UNKNOWN coverage, never NORMAL;
  * overlapping ST intervals for one listing are a conflict, not a winner.

Within the covered domain/date floor the source contract defines absence of a
covering row as NORMAL; the open-ended-interval data-quality limitation of the
current DEV facts is reported separately in R1.4/D5 and is not hidden here by
inventing an end date.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import date

from nooshare_core.strategy.experiments.research_policy import (
    ST_FACT_CEILING_SOURCE,
    ST_FACT_COVERAGE_CEILING,
    ST_FACT_COVERAGE_FLOOR,
    STResearchPolicy,
)
from nooshare_core.warehouse.repositories.market.st_facts import read_st_fact_rows

ST_FACTS_PRODUCT = "market.listing_risk_status"


class STFactCoverageError(ValueError):
    """ST facts cannot answer the requested listing/date window (UNKNOWN)."""


@dataclass(frozen=True)
class STInterval:
    listing_id: str
    effective_from: date
    effective_to: date | None

    def contains(self, day: date) -> bool:
        return self.effective_from <= day and (
            self.effective_to is None or day <= self.effective_to
        )


@dataclass(frozen=True)
class STFactSnapshot:
    """Bounded ST intervals plus the exact universe/window they cover."""

    policy: STResearchPolicy
    listing_ids: tuple[str, ...]
    start_date: date
    end_date: date
    intervals: tuple[STInterval, ...]

    def __post_init__(self) -> None:
        if self.end_date > _coverage_ceiling():
            raise STFactCoverageError(
                "ST fact snapshot window ends "
                f"{self.end_date.isoformat()}, beyond the observation horizon "
                f"{_coverage_ceiling().isoformat()}; facts after the horizon are UNKNOWN"
            )

    def is_st(self, listing_id: str, day: date) -> bool:
        if day > _coverage_ceiling():
            raise STFactCoverageError(
                f"day {day.isoformat()} is beyond the ST fact observation horizon "
                f"{_coverage_ceiling().isoformat()} (UNKNOWN, not NORMAL)"
            )
        return any(
            interval.listing_id == listing_id and interval.contains(day)
            for interval in self.intervals
        )

    def status(self, listing_id: str, day: date) -> str:
        """Return ST or NORMAL only inside the validated covered window."""
        if not self.start_date <= day <= self.end_date:
            raise STFactCoverageError(
                f"day {day} is outside the ST fact snapshot window "
                f"[{self.start_date}, {self.end_date}]"
            )
        if listing_id not in self._listing_id_set:
            raise STFactCoverageError(
                f"listing {listing_id} is outside the ST fact snapshot scope"
            )
        return "ST" if self.is_st(listing_id, day) else "NORMAL"

    @property
    def _listing_id_set(self) -> frozenset[str]:
        return frozenset(self.listing_ids)

    def content_hash(self) -> str:
        canonical = json.dumps(
            {
                "source_product": ST_FACTS_PRODUCT,
                "listing_ids": list(self.listing_ids),
                "start_date": self.start_date.isoformat(),
                "end_date": self.end_date.isoformat(),
                "intervals": [
                    [
                        item.listing_id,
                        item.effective_from.isoformat(),
                        None if item.effective_to is None else item.effective_to.isoformat(),
                    ]
                    for item in sorted(
                        self.intervals,
                        key=lambda item: (item.listing_id, item.effective_from),
                    )
                ],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def fingerprint(self) -> dict[str, object]:
        listing_field = (
            self.listing_ids[0]
            if len(self.listing_ids) == 1
            else f"universe[{len(self.listing_ids)}]"
        )
        return {
            "kind": "risk_status_facts",
            "source_product": ST_FACTS_PRODUCT,
            "listing_id": listing_field,
            "date_range": [self.start_date.isoformat(), self.end_date.isoformat()],
            "row_count": len(self.intervals),
            "content_hash": self.content_hash(),
        }


class STFactReader:
    """Read-only query over ``market.listing_risk_status``."""

    def __init__(self, db_url: str) -> None:
        self._db_url = db_url

    def read(
        self,
        policy: STResearchPolicy,
        listing_ids: tuple[str, ...],
        start_date: date,
        end_date: date,
    ) -> STFactSnapshot:
        if not listing_ids:
            raise STFactCoverageError("ST facts need a non-empty listing set")
        if start_date > end_date:
            raise STFactCoverageError("ST fact window start is after end")
        if start_date < _coverage_floor():
            raise STFactCoverageError(
                "ST research policy coverage starts "
                f"{_coverage_floor().isoformat()}; requested window starts "
                f"{start_date.isoformat()} (NOT COVERED, not NORMAL)"
            )
        if end_date > _coverage_ceiling():
            raise STFactCoverageError(
                "ST research policy coverage ends "
                f"{_coverage_ceiling().isoformat()} (observation horizon, "
                f"{ST_FACT_CEILING_SOURCE}); requested window ends "
                f"{end_date.isoformat()} (NOT COVERED, not NORMAL)"
            )
        ordered_ids = tuple(sorted(listing_ids))
        uuids = [uuid.UUID(item) for item in ordered_ids]
        listing_rows, rows = read_st_fact_rows(
            self._db_url, uuids, start_date, end_date
        )
        by_id = {row[0]: (row[1], row[2]) for row in listing_rows}
        missing = [item for item in ordered_ids if item not in by_id]
        out_of_domain = [
            item
            for item in ordered_ids
            if item in by_id
            and (
                by_id[item][0] not in policy.canonical()["st"]["covered_asset_classes"]
                or by_id[item][1] not in policy.canonical()["st"]["covered_exchanges"]
            )
        ]
        if missing or out_of_domain:
            details = []
            if missing:
                details.append(f"{len(missing)} listing(s) missing from market.listing")
            if out_of_domain:
                details.append(
                    f"{len(out_of_domain)} listing(s) outside stock sh/sz coverage"
                )
            raise STFactCoverageError(
                "ST fact coverage is UNKNOWN for this Universe: " + "; ".join(details)
            )
        intervals = tuple(
            STInterval(listing_id=row[0], effective_from=row[1], effective_to=row[2])
            for row in rows
        )
        previous: dict[str, date | None] = {}
        for item in intervals:
            if item.listing_id in previous:
                prior_to = previous[item.listing_id]
                if prior_to is None or item.effective_from <= prior_to:
                    raise STFactCoverageError(
                        "overlapping ST intervals for listing "
                        f"{item.listing_id} on {item.effective_from.isoformat()}"
                    )
            previous[item.listing_id] = item.effective_to
        return STFactSnapshot(
            policy=policy,
            listing_ids=ordered_ids,
            start_date=start_date,
            end_date=end_date,
            intervals=intervals,
        )


def _coverage_ceiling() -> date:
    return ST_FACT_COVERAGE_CEILING


def _coverage_floor() -> date:
    return ST_FACT_COVERAGE_FLOOR


__all__ = [
    "ST_FACTS_PRODUCT",
    "STFactCoverageError",
    "STFactReader",
    "STFactSnapshot",
    "STInterval",
]
