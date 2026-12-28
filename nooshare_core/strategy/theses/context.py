"""ThesisContext — the research-side view handed to a Thesis.

Backtest owns the market side (``DecisionContext``: the as-of bar view for one
decision day). Strategy layers on the one thing a market context must not know
about — the decision-day feature slice read from published Indicator products —
and delegates every market accessor unchanged.

Three properties matter, and all are tested:

  * the wrapper satisfies the same ``DecisionContext`` shape, so one Thesis
    implementation serves the single-listing and the cross-sectional mode;
  * feature access is deliberately narrow. ``feature(listing_id, column)``
    returns ONE value for the decision day and refuses a slice dated any other
    day, so a Thesis cannot reach a future feature even by accident. A rolling
    window has to come from a feature product that already encodes it — that is
    Indicators' job, not the research path's;
  * when a day's Universe membership is supplied, it is the only candidate set.
    ``listing_ids`` / ``tradable_listings()`` exclude non-members, and every
    listing-scoped accessor refuses a non-member explicitly. Returning ``None``
    or ``0`` for a non-member would look like a missing/valid value and let a
    Thesis treat an out-of-scope listing as a research object.

The membership view is a tuple of IDs computed by the GenerateSignalRun Task
from the published UniverseDataset (``members_on(decision_day)``). The context
itself never queries the dataset; it only enforces the set it was handed, which
keeps this module pure and testable. ``None`` means "no daily constraint" — the
legacy static universe semantics, where every runtime listing is eligible every
day.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Protocol

from nooshare_core.backtest.historical_runtime.context import DecisionContext
from nooshare_core.backtest.historical_runtime.models import Bar


class ListingNotInUniverseError(ValueError):
    """A Thesis reached for a listing outside the decision day's Universe.

    This is a refusal, not a missing value: the listing may have a bar and a
    feature value on that day, but it is not part of the research sample, so
    exposing either would silently change the study population. It subclasses
    ``ValueError`` because the caller asked for something the context does not
    cover — the same family as Backtest's unknown-listing refusal.
    """


class DecisionDayFeatures(Protocol):
    """Read-only feature values for ONE decision day.

    Implemented by ``infrastructure.feature_reader.FeatureSlice``. Declared as a
    Protocol here so the research layer does not depend on the reader's storage
    choices, and so tests can supply hand-written slices.
    """

    @property
    def trade_date(self) -> date:
        """The decision day these values belong to."""
        ...

    def columns(self) -> tuple[str, ...]:
        """Feature columns this slice carries."""
        ...

    def value(self, listing_id: str, column: str) -> float | None:
        """The value for one listing, or None when the feature is missing.

        Missing means missing: never reported as 0.0 and never carried forward
        from an earlier day.
        """
        ...

    def status(self, listing_id: str, column: str) -> str | None:
        """The explicit source status for the observation, when the product has one."""
        ...


@dataclass(frozen=True)
class ThesisContext:
    """Market decision context + the decision-day feature slice + daily members."""

    market: DecisionContext
    features: DecisionDayFeatures | None = None
    eligible_listing_ids: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.market, DecisionContext):
            raise TypeError(
                "ThesisContext.market must satisfy Backtest's DecisionContext; "
                f"got {type(self.market).__name__}"
            )
        if self.features is not None and self.features.trade_date != self.market.as_of_date:
            raise ValueError(
                "feature slice is dated "
                f"{self.features.trade_date.isoformat()} but the decision day is "
                f"{self.market.as_of_date.isoformat()}: refusing to mix days"
            )
        if self.eligible_listing_ids is not None:
            eligible = tuple(self.eligible_listing_ids)
            if any(not isinstance(listing_id, str) for listing_id in eligible):
                raise TypeError("eligible_listing_ids must contain listing-id strings")
            if len(set(eligible)) != len(eligible):
                raise ValueError("eligible_listing_ids must be de-duplicated")
            unknown = set(eligible) - set(self.market.listing_ids)
            if unknown:
                # The runtime Universe is the dataset's full union, so this means
                # the session was built from a different sample; dropping the
                # unknown IDs would silently shrink the Universe.
                raise ValueError(
                    "eligible_listing_ids contains listings the market context "
                    f"does not cover: {', '.join(sorted(unknown))}"
                )
            object.__setattr__(self, "eligible_listing_ids", eligible)

    # --- daily Universe membership ------------------------------------------

    def _eligible(self) -> tuple[str, ...]:
        if self.eligible_listing_ids is None:
            return self.market.listing_ids
        return self.eligible_listing_ids

    def _is_eligible(self, listing_id: str) -> bool:
        if self.eligible_listing_ids is None:
            return listing_id in self.market.listing_ids
        return listing_id in self.eligible_listing_ids

    def _require_eligible(self, listing_id: str) -> None:
        if not self._is_eligible(listing_id):
            raise ListingNotInUniverseError(
                f"listing {listing_id} is not a member of the Universe on "
                f"{self.market.as_of_date.isoformat()}"
            )

    # --- market delegation (unchanged semantics, unchanged as-of truncation) ---

    @property
    def as_of_date(self) -> date:
        return self.market.as_of_date

    @property
    def listing_ids(self) -> tuple[str, ...]:
        """The decision day's Universe members covered by the market context."""
        eligible = set(self._eligible())
        return tuple(
            listing_id
            for listing_id in self.market.listing_ids
            if listing_id in eligible
        )

    def is_tradable(self, listing_id: str) -> bool:
        """Universe member AND tradable on the decision day.

        A suspended or limit-locked member stays in the Universe; it is simply
        not tradable today. The two facts must not collapse into one.
        """
        return self._is_eligible(listing_id) and self.market.is_tradable(listing_id)

    def tradable_listings(self) -> list[str]:
        """The subset of the day's Universe members that traded."""
        return [
            listing_id
            for listing_id in self.market.tradable_listings()
            if self._is_eligible(listing_id)
        ]

    def get_current_bar(self, listing_id: str) -> Bar | None:
        self._require_eligible(listing_id)
        return self.market.get_current_bar(listing_id)

    def get_bars(self, listing_id: str, lookback: int | None = None) -> list[Bar]:
        """History for an eligible listing, including days before it entered.

        Membership is a decision-day fact, not a history filter: a listing that
        joined the Universe in 2020 may still need its 2019 bars for a rolling
        window on a 2020 decision day.
        """
        self._require_eligible(listing_id)
        return self.market.get_bars(listing_id, lookback)

    def get_close_series(
        self, listing_id: str, lookback: int | None = None
    ) -> list[tuple[date, float]]:
        self._require_eligible(listing_id)
        return self.market.get_close_series(listing_id, lookback)

    def next_trading_day(self) -> date | None:
        return self.market.next_trading_day()

    def trading_days_since(self, day: date) -> int:
        return self.market.trading_days_since(day)

    # --- feature access (Strategy-owned, decision day only) ---

    def feature_columns(self) -> tuple[str, ...]:
        """Feature columns this run declared; empty for a market-only thesis."""
        return () if self.features is None else self.features.columns()

    def feature(self, listing_id: str, column: str) -> float | None:
        """The decision-day value of one published feature for one listing.

        Raises instead of guessing: a non-member is refused before its feature
        value is even looked up, a run that declared no features cannot serve
        any, and a column that was not requested is a caller bug, not a missing
        value.
        """
        self._require_eligible(listing_id)
        if self.features is None:
            raise ValueError(
                f"this run declared no feature inputs; {column!r} is not available"
            )
        if column not in self.features.columns():
            raise KeyError(
                f"feature {column!r} was not requested for this run; available: "
                f"{', '.join(self.features.columns())}"
            )
        return self.features.value(listing_id, column)

    def feature_status(self, listing_id: str, column: str) -> str:
        """Return the input product's reason code without collapsing missing states."""
        self._require_eligible(listing_id)
        if self.features is None:
            raise ValueError(
                f"this run declared no feature inputs; {column!r} is not available"
            )
        if column not in self.features.columns():
            raise KeyError(
                f"feature {column!r} was not requested for this run; available: "
                f"{', '.join(self.features.columns())}"
            )
        status_reader = getattr(self.features, "status", None)
        if callable(status_reader):
            status = status_reader(listing_id, column)
            if status is not None:
                return status
        value = self.features.value(listing_id, column)
        return "VALID" if value is not None else "ROW_MISSING"


__all__ = ["DecisionDayFeatures", "ListingNotInUniverseError", "ThesisContext"]
