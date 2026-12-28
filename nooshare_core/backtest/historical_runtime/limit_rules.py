"""Price-limit facts for the execution day: value type, resolver protocol, coverage.

``market.listing_price_limit`` is the authoritative per-listing PIT record. Its
data contract (see the warehouse ORM comment on that table) is explicit:

  * a covering row is a FACT — ``limit_applies=TRUE`` means the band applies at
    ``limit_ratio``, stored in percent verbatim (5.0 ST / 10.0 main board /
    20.0 ChiNext+STAR);
  * ``limit_applies=FALSE`` (ratio NULL) means the exchange applied NO price
    limit that day — a new listing's first trading days;
  * **no covering row means UNKNOWN**, not "main board, so 10%".

Two rules follow, and this module exists to keep them from being forgotten:

  1. a derived board-prefix ratio is an approximation, never a fact. It may be
     used only when a run explicitly authorises it, and it is labelled
     ``derived`` everywhere it is used;
  2. UNKNOWN stays UNKNOWN. It is counted, disclosed, and under the default
     strict policy it refuses the trade instead of guessing a band — refusing is
     recoverable and visible, a fabricated band is neither.

Only value types, the resolver protocol and the coverage counters live here, so
the market loader (PostgreSQL) and the kernel adapter (which fills execution
bars) can share them without an import cycle — the same split ``identity.py``
uses. Counting coverage (``summarize_limit_rules``) lives in the kernel adapter,
not here: it needs the IPO-window rule semantics, and ``domain.rules`` may only
be imported by that adapter (enforced by
``tests/unit/test_architecture_boundaries.py``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Protocol

POLICY_STRICT = "strict"
"""No PIT record for a security-day -> UNKNOWN -> refuse to price-limit-check it."""

POLICY_DERIVED_AUTHORIZED = "derived_authorized"
"""The run explicitly authorises board-prefix derived bands where PIT is silent.

This is a disclosure-level choice, not a convenience default: a run that uses it
publishes ``limit_rule_source`` as ``derived``/``mixed`` so a reader can tell the
bands were approximated.
"""

LIMIT_RULE_POLICIES = (POLICY_STRICT, POLICY_DERIVED_AUTHORIZED)


@dataclass(frozen=True)
class LimitRuleFact:
    """One PIT interval of ``market.listing_price_limit``."""

    effective_from: date
    effective_to: date | None  # inclusive last valid day; None = still in force
    applies: bool
    ratio_percent: Decimal | None

    @property
    def ratio(self) -> float | None:
        """The band as a fraction: stored percent 10.0000 -> 0.10."""
        if self.ratio_percent is None:
            return None
        return float(self.ratio_percent) / 100.0

    def covers(self, day: date) -> bool:
        """Whether ``day`` falls inside this interval (bounds inclusive)."""
        if day < self.effective_from:
            return False
        return self.effective_to is None or day <= self.effective_to


class LimitRuleFactsResolver(Protocol):
    """PIT source of price-limit facts (implemented by the market loader)."""

    def covering_rules(self, listing_id: str, day: date) -> tuple[LimitRuleFact, ...]:
        """Every PIT interval covering ``day``.

        Empty means UNKNOWN (no covering row). More than one means the intervals
        overlap, which is a data defect: the caller must treat it as UNKNOWN and
        count it, never pick a winner silently.
        """

    def list_date_for(self, listing_id: str) -> date | None:
        """Marketdata listing date, used for the derived IPO no-limit window."""


@dataclass
class LimitRuleCoverage:
    """What a run actually used, counted from the execution bars it built.

    The disclosure must come from the rules that were loaded and applied, not
    from configuration or from what the code intends — so every counter here is
    derived by walking the built bars (see ``summarize_limit_rules``).
    """

    total_security_days: int = 0
    pit_table_security_days: int = 0
    derived_security_days: int = 0
    missing_rule_security_days: int = 0
    conflicting_rule_security_days: int = 0
    unresolved_security_days: int = 0
    reference_price_unknown_security_days: int = 0
    no_limit_security_days: int = 0
    ipo_window_security_days: int = 0
    ipo_window_no_limit_days: int = 0

    @property
    def limit_rule_source(self) -> str:
        """Aggregate provenance of the bands this run used."""
        if self.total_security_days == 0:
            return "unavailable"
        if self.pit_table_security_days and self.derived_security_days:
            return "mixed"
        if self.pit_table_security_days:
            return "pit_table"
        if self.derived_security_days:
            return "derived"
        return "unavailable"

    @property
    def ipo_no_limit_honored(self) -> bool | None:
        """Whether every *evaluable* IPO no-limit day was treated as no-limit.

        Only security-days whose band did NOT come from the PIT table are
        evaluated: a covering PIT row is the authority, so the board-derived IPO
        window has no say there. ``None`` when the run had no such day (nothing
        is claimed); ``False`` when at least one day inside a derived IPO window
        did not get ``no_limit`` — e.g. strict policy with no PIT row, where
        refusing is correct but must not be reported as honored.
        """
        if self.ipo_window_security_days == 0:
            return None
        return self.ipo_window_no_limit_days == self.ipo_window_security_days

    def to_dict(self) -> dict[str, object]:
        return {
            "total_security_days": self.total_security_days,
            "pit_table_security_days": self.pit_table_security_days,
            "derived_security_days": self.derived_security_days,
            "missing_rule_security_days": self.missing_rule_security_days,
            "conflicting_rule_security_days": self.conflicting_rule_security_days,
            "unresolved_security_days": self.unresolved_security_days,
            "reference_price_unknown_security_days": self.reference_price_unknown_security_days,
            "no_limit_security_days": self.no_limit_security_days,
            "ipo_window_security_days": self.ipo_window_security_days,
        }


__all__ = [
    "LIMIT_RULE_POLICIES",
    "POLICY_DERIVED_AUTHORIZED",
    "POLICY_STRICT",
    "LimitRuleCoverage",
    "LimitRuleFact",
    "LimitRuleFactsResolver",
]
