"""ZScore Top-N Cooldown thesis — cross-sectional, stateful, ENTRY / EXIT events.

Selection rule, applied once per decision day:

  1. candidates — listings that traded that day and whose published z-score is
     strictly above ``entry_threshold``;
  2. verification — for each candidate, its last ``verification_window_days``
     feature observations must all be above ``entry_threshold``. The window
     counts the listing's own observations on the days it traded: a day without
     a bar (a suspension) is not an observation and does not advance the
     window, while a traded day whose feature is missing is an observation that
     is not above the threshold and therefore breaks the window;
  3. rank — z-score descending, ties broken by ``listing_id`` ascending, so the
     order never depends on query or dict ordering;
  4. take up to ``min(top_n, max_positions)`` listings from that ranking, skipping
     any that are still cooling;
  5. only the listings actually selected update the cooldown state. A candidate
     that lost the top-N cut is not "used up".

Cooldown is counted in TRADING days on the Backtest calendar via
``context.trading_days_since``: with ``cooldown_days=21`` a listing selected on
day D is still cooling on D+21 and eligible again on D+22. Counting bars or
``generate_signals`` calls instead would release a halted listing early, because
a suspension produces no bar while the market day still elapsed.

Hold period: once a member is entered, it must be held for at least ``hold_days``
trading days, counted with ``context.trading_days_since(entry_date)`` — the
trading days in ``(entry_date, decision_day]``, so the entry day itself is not
counted. While fewer than ``hold_days`` trading days have elapsed, neither a
stop-loss nor a dropped-from-target EXIT is generated for that member; a member
that leaves the target inside its holding period emits no EXIT event.

Every decision day publishes an explicit ranked selection snapshot; ENTRY and
EXIT events record only changes to that target — a member entering it, a member
leaving it, or a stop-loss once ``stop_loss_pct`` is set. How the Backtest Host
applies EXIT events is the exit policy recorded on the StrategyRun.

State lives on the instance and the GenerateSignalRun Task builds one instance
per run. ``state_snapshot()`` makes the cooldown state serialisable for the run's
evidence, and a later run may continue it explicitly through ``restore_state()``,
which restores only ``last_entry`` and ``previous_selection``. The confirmation
window history, entry dates and entry prices start empty in every new instance.
``calendar_coverage_start()`` reports the earliest restored ``last_entry`` so the
Host's official trading calendar covers the cooldown count across a run split.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date

from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction
from nooshare_core.backtest.historical_runtime.plugin import StrategyPlugin  # noqa: F401  (contract conformance)
from nooshare_core.backtest.historical_runtime.signal_dataset import Selection

from nooshare_core.strategy.theses.context import ListingNotInUniverseError, ThesisContext
from nooshare_core.strategy.theses.thesis import DecisionBatch, Thesis, quantize_score
from nooshare_core.strategy.theses.zscore_topn.params import ZScoreTopNParams


@dataclass(frozen=True)
class CooldownState:
    """Explicit history needed to continue a strategy instance.

    ``last_entry`` is the last *published ENTRY* per listing; ``previous_selection``
    is the target set at the last historical decision day. A retained target
    member is not re-signalled and remains eligible even while its entry
    cooldown is still running; a name outside the previous target must wait out
    the cooldown before it can re-enter.
    """

    last_entry: Mapping[str, date] = field(default_factory=dict)
    previous_selection: frozenset[str] = frozenset()


class ZScoreTopNThesis(Thesis):
    """Cross-sectional z-score ranking with a trading-day cooldown."""

    NAME = "ZScore Top-N Cooldown"
    PLUGIN_ID = "zscore-topn"
    PLUGIN_VERSION = "0.1.0"

    def __init__(
        self,
        strategy_run_id: str,
        params: ZScoreTopNParams | None = None,
        cooldown_state: CooldownState | None = None,
    ) -> None:
        super().__init__(strategy_run_id)
        self.params = params if params is not None else ZScoreTopNParams()
        state = cooldown_state or CooldownState()
        self._last_entry: dict[str, date] = dict(state.last_entry)
        self._entry_prices: dict[str, float] = {}  # Track entry prices for stop-loss
        self._entry_dates: dict[str, date] = {}  # Track entry dates for hold_days
        self._zscore_history: dict[str, list[float | None]] = {}  # Track z-score history for verification
        self._initial_previous_selection: set[str] = set(state.previous_selection)
        self._previous_selection: set[str] = set(state.previous_selection)
        self._initial_previous_rows: dict[str, Selection] = {
            listing_id: Selection(date.min, listing_id, rank, None)
            for rank, listing_id in enumerate(
                sorted(self._initial_previous_selection), start=1
            )
        }
        self._previous_rows: dict[str, Selection] = dict(self._initial_previous_rows)

    def begin_published_window(self) -> None:
        """Reset target continuation to the *published* history at output start.

        Warmup days advance cooldown state and z-score history but are not part
        of the published dataset. Their selection changes must not suppress the
        first published ENTRY for a name that has no published membership yet.
        """
        self._previous_selection = set(self._initial_previous_selection)
        self._previous_rows = dict(self._initial_previous_rows)

    def generate_decision(self, context: ThesisContext) -> DecisionBatch:
        column = self.params.column
        
        # Update z-score history for all tradable listings
        for listing_id in context.tradable_listings():
            value = context.feature(listing_id, column)
            if listing_id not in self._zscore_history:
                self._zscore_history[listing_id] = []
            self._zscore_history[listing_id].append(value)
        
        candidates: list[tuple[str, float]] = []
        for listing_id in context.tradable_listings():
            value = context.feature(listing_id, column)
            if value is None:
                continue  # missing feature is missing, never 0.0
            if value <= self.params.entry_threshold:
                continue  # strict inequality: equal to the threshold is not a signal
            
            # Verification check: need verification_window_days consecutive days above threshold
            if self.params.verification_window_days > 0:
                history = self._zscore_history.get(listing_id, [])
                if len(history) < self.params.verification_window_days:
                    continue  # Not enough history
                # Check last N days
                recent = history[-self.params.verification_window_days:]
                # All recent values must be above threshold (None counts as not above)
                if not all(v is not None and v > self.params.entry_threshold for v in recent):
                    continue
            
            candidates.append((listing_id, value))

        # Descending score, then ascending listing_id: a total order, so the
        # selected set does not depend on how the rows arrived.
        candidates.sort(key=lambda item: (-item[1], item[0]))

        if not context.tradable_listings() and self._previous_selection:
            # No observable candidate today (e.g. a market-wide suspension or a
            # missing feature slice). Do not liquidate the target: carry the
            # previous ranked set forward as an explicit snapshot, with no new
            # ENTRY/EXIT events. A genuinely empty target with no history still
            # produces an explicit empty decision day below.
            prior = sorted(
                self._previous_rows.values(), key=lambda row: (row.rank, row.listing_id)
            )
            rows = tuple(
                Selection(
                    signal_date=context.as_of_date,
                    listing_id=row.listing_id,
                    rank=row.rank,
                    score=row.score,
                )
                for row in prior
            )
            self._previous_rows = {row.listing_id: row for row in rows}
            return DecisionBatch(rows, ())

        # Use min(top_n, max_positions) as the effective limit
        effective_limit = min(self.params.top_n, self.params.max_positions)
        
        selected: list[tuple[str, float]] = []
        for listing_id, value in candidates:
            if len(selected) >= effective_limit:
                break
            # A retained member stays in the target set; cooldown only blocks a
            # name that is outside the prior target from re-entering.
            if (
                listing_id not in self._previous_selection
                and self._is_cooling(listing_id, context)
            ):
                continue
            selected.append((listing_id, value))

        # Stop-loss check: MUST happen BEFORE building selections, because
        # SelectionDecisionAdapter only looks at selections snapshot to determine
        # target weights. If a position hits stop-loss, it must be removed from
        # selected list so it won't appear in selections.
        stop_loss_signals: list[Signal] = []
        stopped_out_listings: set[str] = set()
        if self.params.stop_loss_pct is not None:
            for listing_id in list(self._entry_prices.keys()):
                entry_price = self._entry_prices.get(listing_id)
                if entry_price is None:
                    continue
                
                # Check hold_days: don't exit if still in holding period
                entry_date = self._entry_dates.get(listing_id)
                if entry_date is not None and self.params.hold_days > 0:
                    days_held = context.trading_days_since(entry_date)
                    if days_held < self.params.hold_days:
                        continue  # Still in holding period, don't exit
                
                # Try to get current price; if listing is delisted (not in Universe),
                # treat it as a forced exit
                try:
                    current_series = context.get_close_series(listing_id, 1)
                    if not current_series or len(current_series) == 0:
                        continue
                    # get_close_series returns list[tuple[date, float]]
                    current_price = current_series[-1][1]
                    # Calculate return since entry
                    pnl_pct = (current_price - entry_price) / entry_price
                    # Check if stop-loss triggered
                    if pnl_pct <= self.params.stop_loss_pct:
                        stop_loss_signals.append(
                            Signal(
                                strategy_run_id=self.strategy_run_id,
                                listing_id=listing_id,
                                signal_date=context.as_of_date,
                                action=SignalAction.EXIT,
                                score=None,
                                reason=f"zscore_topn:stop_loss:pnl={pnl_pct:.2%}",
                            )
                        )
                        stopped_out_listings.add(listing_id)
                        # Remove from tracking
                        del self._entry_prices[listing_id]
                        if listing_id in self._entry_dates:
                            del self._entry_dates[listing_id]
                        # Also remove from previous_selection to allow re-entry
                        if listing_id in self._previous_selection:
                            self._previous_selection.remove(listing_id)
                except ListingNotInUniverseError:
                    # Listing has been delisted or is no longer in Universe.
                    # Do NOT generate EXIT signal - the framework validation
                    # requires EXIT signals to be for universe members only.
                    # The backtest engine will handle delisting automatically.
                    # Just clean up our internal tracking state.
                    stopped_out_listings.add(listing_id)
                    # Remove from tracking
                    del self._entry_prices[listing_id]
                    if listing_id in self._entry_dates:
                        del self._entry_dates[listing_id]
                    # Also remove from previous_selection
                    if listing_id in self._previous_selection:
                        self._previous_selection.remove(listing_id)

        # Filter out stopped-out listings from selected list
        if stopped_out_listings:
            selected = [
                (listing_id, value)
                for listing_id, value in selected
                if listing_id not in stopped_out_listings
            ]

        selections = tuple(
            Selection(
                signal_date=context.as_of_date,
                listing_id=listing_id,
                rank=rank,
                score=quantize_score(value),
            )
            for rank, (listing_id, value) in enumerate(selected, start=1)
        )
        current = {listing_id for listing_id, _ in selected}

        signals: list[Signal] = []
        for rank, (listing_id, value) in enumerate(selected, start=1):
            if listing_id in self._previous_selection:
                continue  # retained target member: no new event
            self._last_entry[listing_id] = context.as_of_date
            self._entry_dates[listing_id] = context.as_of_date  # Track entry date
            # Record entry price for stop-loss tracking
            if self.params.stop_loss_pct is not None:
                close_series = context.get_close_series(listing_id, 1)
                if close_series and len(close_series) > 0:
                    # get_close_series returns list[tuple[date, float]]
                    self._entry_prices[listing_id] = close_series[-1][1]
            signals.append(
                Signal(
                    strategy_run_id=self.strategy_run_id,
                    listing_id=listing_id,
                    signal_date=context.as_of_date,
                    action=SignalAction.ENTRY,
                    score=quantize_score(value),
                    reason=(
                        f"zscore_topn:rank={rank}:"
                        f"{column}_{self.params.period}>{self.params.entry_threshold}"
                    ),
                )
            )
        
        # Generate EXIT signals for dropped positions, with hold_days check
        for listing_id in sorted(self._previous_selection - current):
            # Check hold_days: don't exit if still in holding period
            entry_date = self._entry_dates.get(listing_id)
            if entry_date is not None and self.params.hold_days > 0:
                days_held = context.trading_days_since(entry_date)
                if days_held < self.params.hold_days:
                    continue  # Still in holding period, don't exit
            
            signals.append(
                Signal(
                    strategy_run_id=self.strategy_run_id,
                    listing_id=listing_id,
                    signal_date=context.as_of_date,
                    action=SignalAction.EXIT,
                    score=None,
                    reason="zscore_topn:dropped_from_target",
                )
            )
            # Clean up entry price and date tracking when position is exited
            if listing_id in self._entry_prices:
                del self._entry_prices[listing_id]
            if listing_id in self._entry_dates:
                del self._entry_dates[listing_id]

        self._previous_selection = current
        self._previous_rows = {row.listing_id: row for row in selections}
        # Combine stop-loss signals with normal signals
        all_signals = stop_loss_signals + signals
        return DecisionBatch(tuple(selections), tuple(all_signals))

    def generate_signals(self, context: ThesisContext) -> Sequence[Signal]:
        """Legacy callers receive the event stream; GenerateSignalRun uses the batch."""
        return self.generate_decision(context).signals

    def _is_cooling(self, listing_id: str, context: ThesisContext) -> bool:
        last_entry = self._last_entry.get(listing_id)
        if last_entry is None:
            return False
        return context.trading_days_since(last_entry) <= self.params.cooldown_days

    def restore_state(self, state: Mapping[str, object]) -> None:
        """Restore strategy state from an explicit historical Signal Dataset.
        
        Restores:
        - last_entry: cooldown tracking per listing
        - previous_selection: current target set
        - entry_prices: stop-loss tracking (NEW)
        - entry_dates: hold_days tracking (NEW)
        - zscore_history: verification window tracking (NEW)
        """
        last_entry = state.get("last_entry", {})
        previous = state.get("previous_selection", [])
        if not isinstance(last_entry, Mapping):
            raise TypeError("cooldown state last_entry must be a mapping")
        parsed: dict[str, date] = {}
        for listing_id, raw in last_entry.items():
            if not isinstance(listing_id, str):
                raise TypeError("cooldown state listing_id must be a string")
            parsed[listing_id] = date.fromisoformat(str(raw))
        if not isinstance(previous, (list, tuple)):
            raise TypeError("cooldown state previous_selection must be a sequence")
        self._last_entry = parsed
        self._previous_selection = {str(item) for item in previous}
        self._initial_previous_selection = set(self._previous_selection)
        self._initial_previous_rows = {
            listing_id: Selection(date.min, listing_id, rank, None)
            for rank, listing_id in enumerate(sorted(self._previous_selection), start=1)
        }
        self._previous_rows = dict(self._initial_previous_rows)
        
        # Restore entry prices for stop-loss tracking
        entry_prices_raw = state.get("entry_prices", {})
        if isinstance(entry_prices_raw, Mapping):
            self._entry_prices = {str(k): float(v) for k, v in entry_prices_raw.items()}
        else:
            self._entry_prices = {}
        
        # Restore entry dates for hold_days tracking
        entry_dates_raw = state.get("entry_dates", {})
        if isinstance(entry_dates_raw, Mapping):
            self._entry_dates = {
                str(k): date.fromisoformat(str(v)) 
                for k, v in entry_dates_raw.items()
            }
        else:
            self._entry_dates = {}
        
        # Restore zscore history for verification window
        zscore_history_raw = state.get("zscore_history", {})
        if isinstance(zscore_history_raw, Mapping):
            self._zscore_history = {
                str(k): list(v) if isinstance(v, (list, tuple)) else []
                for k, v in zscore_history_raw.items()
            }
        else:
            self._zscore_history = {}

    def calendar_coverage_start(self) -> date | None:
        """Earliest trading-calendar date this instance's restored state needs.

        The cooldown is measured with ``context.trading_days_since(last_entry)``,
        so the Host's official trading calendar must cover back to the oldest
        restored last ENTRY — regardless of how the run's own start date splits
        the calendar. The GenerateSignalRun Task forwards this date to the
        Historical Runtime as the session's ``calendar_start``; the Host loads
        the official trading calendar over that range without widening the
        market-data window.
        """
        if not self._last_entry:
            return None
        return min(self._last_entry.values())

    def state_snapshot(self) -> dict[str, object]:
        """Serializable copy of the strategy state for cross-run continuity.
        
        Saves:
        - last_entry: cooldown tracking per listing
        - entry_prices: stop-loss tracking
        - entry_dates: hold_days tracking
        - zscore_history: verification window tracking
        """
        return {
            "last_entry": {
                listing_id: day.isoformat()
                for listing_id, day in sorted(self._last_entry.items())
            },
            "entry_prices": dict(self._entry_prices),
            "entry_dates": {
                listing_id: d.isoformat() 
                for listing_id, d in self._entry_dates.items()
            },
            "zscore_history": dict(self._zscore_history),
        }
