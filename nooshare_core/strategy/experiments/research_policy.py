"""Explicit, versioned Strategy research policy — ST filtering first.

A market fact (``market.listing_risk_status``) answers whether a listing was ST
on a historical date. Whether a strategy's research sample excludes ST names is
a Strategy research-policy decision, NOT part of the base Universe Definition.
Keeping it separate means:

  * the base Universe Dataset identity stays unchanged when an ST policy is
    added or compared;
  * two Variants in one Experiment can run one include-ST control and one
    exclude-ST arm without pretending they use different Universes;
  * the policy is named, versioned and hashed on every run manifest instead of
    being an implicit SQL filter hidden in a loader.

The policy only claims ``valid_time`` semantics because the source facts have
no ``known_at`` / revision chain. Coverage gaps are not NORMAL: the exclude
policy fails closed outside the declared fact coverage domain/date floor.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date
from typing import Any

RESEARCH_POLICY_SCHEMA_VERSION = "2"
ST_RESEARCH_POLICY_VERSION = "st-policy-v2"

ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE = (
    f"{ST_RESEARCH_POLICY_VERSION}:exclude-on-signal-date"
)
ST_POLICY_ID_INCLUDE_CONTROL = f"{ST_RESEARCH_POLICY_VERSION}:include-control"

ST_POLICY_IDS = (
    ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE,
    ST_POLICY_ID_INCLUDE_CONTROL,
)

ST_POLICY_LAYER = "strategy_research_policy"
ST_POLICY_DECISION_DATE_FIELD = "signal_date"
ST_FACT_SOURCE = "market.listing_risk_status"
ST_FACT_TEMPORAL_SEMANTICS = "valid_time"
ST_FACT_KNOWN_AT_PIT = False
ST_FACT_COVERAGE_FLOOR = date(2020, 1, 2)
# The ST fact snapshot observes through the last trading day of its artifact's
# #dates segment (2026-12-31 in the 2026-12-21 capture). Dates after it are
# NOT COVERED: an open interval (effective_to NULL) must never be extrapolated
# past the horizon, and a closed interval must never be read as NORMAL there.
# The source name makes the provenance explicit until an acquisition sidecar
# can attest the capture date directly.
ST_FACT_COVERAGE_CEILING = date(2026, 12, 31)
ST_FACT_CEILING_SOURCE = "artifact_dates_max"
ST_FACT_CEILING_SEMANTICS = "inclusive"
ST_FACT_COVERED_ASSET_CLASSES = ("stock",)
ST_FACT_COVERED_EXCHANGES = ("sh", "sz")
ST_MISSING_STATUS = "UNKNOWN"
ST_COVERAGE_GAP_BEHAVIOR = "fail_closed"


@dataclass(frozen=True)
class STResearchPolicy:
    """One versioned ST research policy choice.

    ``mode`` is ``exclude_on_signal_date`` (exclude a listing on a decision day
    whose valid-time ST interval contains that signal date) or
    ``include_control`` (deliberately keep ST names; control arm). Both variants
    use the same base Universe and share the same fact-coverage declaration.
    """

    policy_id: str
    mode: str

    def __post_init__(self) -> None:
        if self.policy_id not in ST_POLICY_IDS:
            raise ValueError(
                f"unknown ST research policy {self.policy_id!r}; expected one of "
                f"{', '.join(ST_POLICY_IDS)}"
            )
        expected = (
            "exclude_on_signal_date"
            if self.policy_id == ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE
            else "include_control"
        )
        if self.mode != expected:
            raise ValueError("ST policy mode does not match its versioned policy_id")

    @property
    def excludes_st(self) -> bool:
        return self.policy_id == ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE

    @property
    def uses_st_facts(self) -> bool:
        return self.excludes_st

    def canonical(self) -> dict[str, Any]:
        """Deterministic policy representation; policy changes get a new ID."""
        return {
            "schema_version": RESEARCH_POLICY_SCHEMA_VERSION,
            "policy_id": self.policy_id,
            "policy_version": ST_RESEARCH_POLICY_VERSION,
            "layer": ST_POLICY_LAYER,
            "st": {
                "mode": self.mode,
                "excludes_st": self.excludes_st,
                "decision_date_field": ST_POLICY_DECISION_DATE_FIELD,
                "fact_source": ST_FACT_SOURCE,
                "fact_temporal_semantics": ST_FACT_TEMPORAL_SEMANTICS,
                "known_at_pit": ST_FACT_KNOWN_AT_PIT,
                "coverage_floor": ST_FACT_COVERAGE_FLOOR.isoformat(),
                "coverage_ceiling": ST_FACT_COVERAGE_CEILING.isoformat(),
                "ceiling_source": ST_FACT_CEILING_SOURCE,
                "ceiling_semantics": ST_FACT_CEILING_SEMANTICS,
                "covered_asset_classes": list(ST_FACT_COVERED_ASSET_CLASSES),
                "covered_exchanges": list(ST_FACT_COVERED_EXCHANGES),
                "missing_status": ST_MISSING_STATUS,
                "coverage_gap_behavior": ST_COVERAGE_GAP_BEHAVIOR,
            },
        }

    def policy_sha256(self) -> str:
        canonical = json.dumps(
            self.canonical(), sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def to_manifest(self) -> dict[str, Any]:
        return {"policy": self.canonical(), "policy_sha256": self.policy_sha256()}


def parse_st_policy(value: str | None) -> STResearchPolicy:
    """Parse an explicit versioned ST policy ID; omission is refused."""
    if value is None or not str(value).strip():
        raise ValueError(
            "an explicit ST research policy is required (--st-policy); expected one of "
            f"{', '.join(ST_POLICY_IDS)}"
        )
    if value == ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE:
        return STResearchPolicy(
            policy_id=value, mode="exclude_on_signal_date"
        )
    if value == ST_POLICY_ID_INCLUDE_CONTROL:
        return STResearchPolicy(policy_id=value, mode="include_control")
    raise ValueError(
        f"unknown ST research policy {value!r}; expected one of "
        f"{', '.join(ST_POLICY_IDS)}"
    )


__all__ = [
    "RESEARCH_POLICY_SCHEMA_VERSION",
    "ST_COVERAGE_GAP_BEHAVIOR",
    "ST_FACT_CEILING_SEMANTICS",
    "ST_FACT_CEILING_SOURCE",
    "ST_FACT_COVERAGE_CEILING",
    "ST_FACT_COVERAGE_FLOOR",
    "ST_FACT_COVERED_ASSET_CLASSES",
    "ST_FACT_COVERED_EXCHANGES",
    "ST_FACT_KNOWN_AT_PIT",
    "ST_FACT_SOURCE",
    "ST_FACT_TEMPORAL_SEMANTICS",
    "ST_MISSING_STATUS",
    "ST_POLICY_DECISION_DATE_FIELD",
    "ST_POLICY_IDS",
    "ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE",
    "ST_POLICY_ID_INCLUDE_CONTROL",
    "ST_POLICY_LAYER",
    "ST_RESEARCH_POLICY_VERSION",
    "STResearchPolicy",
    "parse_st_policy",
]
