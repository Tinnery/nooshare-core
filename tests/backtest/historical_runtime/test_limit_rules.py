"""Price-limit facts -> execution bars -> gate decisions (no database).

These tests pin the G1 contract: the band a run executes under must come from
``market.listing_price_limit`` PIT facts, a day with no covering interval is
UNKNOWN (never a board-prefix guess), and the disclosure is counted from the
bars that were actually built.

The attack cases matter more than the happy path: a missing rule that silently
becomes "main board, so 10%" is exactly the failure that lets a backtest buy a
stock at a price the exchange would never have allowed.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from nooshare_core.backtest.domain.rules import (
    ALLOW,
    R_LIMIT_REF_UNKNOWN,
    R_LIMIT_RULE_MISSING,
    R_OPEN_LIMIT_UP,
    RuleSet,
)
from nooshare_core.backtest.historical_runtime.clock import (
    DailyBarStore,
    DailyClock,
    TradingCalendar,
)
from nooshare_core.backtest.historical_runtime.identity import ListingIdentity
from nooshare_core.backtest.historical_runtime.kernel_execution import (
    build_kernel_bars,
    summarize_limit_rules,
)
from nooshare_core.backtest.historical_runtime.limit_rules import (
    POLICY_DERIVED_AUTHORIZED,
    POLICY_STRICT,
    LimitRuleFact,
)
from nooshare_core.backtest.historical_runtime.models import Bar

D0, D1, D2, D3 = (
    date(2024, 1, 2),
    date(2024, 1, 3),
    date(2024, 1, 4),
    date(2024, 1, 5),
)
DAYS = [D0, D1, D2, D3]
MAIN_BOARD = "600004"
CHINEXT = "300750"


class _Facts:
    """Minimal LimitRuleFactsResolver over hand-written intervals."""

    def __init__(self, intervals=None, list_dates=None):
        self._intervals = intervals or {}
        self._list_dates = list_dates or {}

    def covering_rules(self, listing_id, day):
        return tuple(
            fact for fact in self._intervals.get(listing_id, ()) if fact.covers(day)
        )

    def list_date_for(self, listing_id):
        return self._list_dates.get(listing_id)


def _fact(applies=True, ratio="10.0000", start=D0, end=None):
    return LimitRuleFact(
        effective_from=start,
        effective_to=end,
        applies=applies,
        ratio_percent=None if ratio is None else Decimal(ratio),
    )


def _clock(closes: dict[str, dict[date, float]]):
    bars = [
        Bar(
            listing_id=listing_id,
            trade_date=day,
            open=Decimal(str(close)),
            high=Decimal(str(close)),
            low=Decimal(str(close)),
            close=Decimal(str(close)),
            volume=1_000_000,
        )
        for listing_id, by_day in closes.items()
        for day, close in by_day.items()
    ]
    return DailyClock(
        calendar=TradingCalendar(trading_days=list(DAYS)),
        bar_store=DailyBarStore(bars=bars),
        source_product="test.raw",
        calendar_source="official",
    )


class _Identity:
    def __init__(self, mapping):
        self._mapping = mapping

    def identity_for(self, listing_id):
        return self._mapping.get(listing_id)

    def is_st_on(self, listing_id, day):
        return False


def _bars(clock, listing_ids, facts=None, policy=POLICY_STRICT, identities=None):
    return build_kernel_bars(
        clock,
        DAYS,
        listing_ids,
        None,
        _Identity(identities) if identities else None,
        limit_facts=facts,
        limit_rule_policy=policy,
    )


def _bar_on(bars, listing_id, day):
    return bars[int(day.strftime("%Y%m%d"))][listing_id]


# --- fact semantics --------------------------------------------------------


def test_ratio_is_stored_in_percent_and_used_as_a_fraction():
    assert _fact(ratio="10.0000").ratio == 0.10
    assert _fact(ratio="5.0000").ratio == 0.05
    assert _fact(ratio="20.0000").ratio == 0.20
    assert _fact(applies=False, ratio=None).ratio is None


def test_interval_bounds_are_inclusive_and_null_means_still_in_force():
    bounded = _fact(start=D1, end=D2)
    assert not bounded.covers(D0)
    assert bounded.covers(D1) and bounded.covers(D2)
    assert not bounded.covers(D3)

    open_ended = _fact(start=D1, end=None)
    assert open_ended.covers(D3)
    assert open_ended.covers(date(2030, 1, 1))


# --- PIT facts drive the band ---------------------------------------------


def test_a_pit_band_is_priced_from_the_raw_pre_close():
    clock = _clock({MAIN_BOARD: {D0: 10.0, D1: 10.5, D2: 10.5, D3: 10.5}})
    facts = _Facts({MAIN_BOARD: (_fact(ratio="10.0000"),)})
    bars = _bars(clock, [MAIN_BOARD], facts)

    bar = _bar_on(bars, MAIN_BOARD, D1)
    assert bar.limit_rule_source == "pit_table"
    assert bar.pre_close == 10.0
    assert bar.limit_up_price == 11.0
    assert bar.limit_down_price == 9.0
    assert bar.no_limit is False


def test_a_pit_no_limit_day_is_not_priced_as_a_band():
    clock = _clock({MAIN_BOARD: {D0: 10.0, D1: 13.0, D2: 13.0, D3: 13.0}})
    facts = _Facts({MAIN_BOARD: (_fact(applies=False, ratio=None),)})
    bars = _bars(clock, [MAIN_BOARD], facts)

    bar = _bar_on(bars, MAIN_BOARD, D1)
    assert bar.limit_rule_source == "pit_table"
    assert bar.no_limit is True
    assert bar.limit_up_price is None and bar.limit_down_price is None
    # an IPO-style +30% open is tradable when the exchange set no band
    assert RuleSet().can_buy(bar) == ALLOW


def test_a_changing_pit_ratio_is_resolved_per_execution_day():
    clock = _clock({MAIN_BOARD: {D0: 10.0, D1: 10.0, D2: 10.0, D3: 10.0}})
    facts = _Facts(
        {
            MAIN_BOARD: (
                _fact(ratio="10.0000", start=D0, end=D1),
                _fact(ratio="5.0000", start=D2, end=None),
            )
        }
    )
    bars = _bars(clock, [MAIN_BOARD], facts)

    assert _bar_on(bars, MAIN_BOARD, D1).limit_up_price == 11.0
    # ST-style 5% band on the later interval: 10.00 -> 10.50
    assert _bar_on(bars, MAIN_BOARD, D2).limit_up_price == 10.5
    assert _bar_on(bars, MAIN_BOARD, D3).limit_up_price == 10.5


# --- UNKNOWN stays UNKNOWN -------------------------------------------------


def test_no_covering_interval_is_unknown_and_never_derived_under_strict():
    """The attack case: a +30% open with no PIT row must not get a 10% band."""
    clock = _clock({MAIN_BOARD: {D0: 10.0, D1: 13.0, D2: 13.0, D3: 13.0}})
    bars = _bars(
        clock,
        [MAIN_BOARD],
        _Facts(),  # no intervals at all
        identities={
            MAIN_BOARD: ListingIdentity(
                listing_id=MAIN_BOARD, exchange="sh", symbol_code=MAIN_BOARD
            )
        },
    )

    bar = _bar_on(bars, MAIN_BOARD, D1)
    assert bar.limit_rule_source == "missing"
    assert bar.limit_up_price is None and bar.no_limit is False
    # RuleSet must NOT fall back to its own board-prefix derivation here
    assert RuleSet().can_buy(bar) == R_LIMIT_RULE_MISSING


def test_derived_bands_need_explicit_authorisation():
    clock = _clock({MAIN_BOARD: {D0: 10.0, D1: 10.2, D2: 10.2, D3: 10.2}})
    identities = {
        MAIN_BOARD: ListingIdentity(
            listing_id=MAIN_BOARD, exchange="sh", symbol_code=MAIN_BOARD
        )
    }

    strict = _bar_on(
        _bars(clock, [MAIN_BOARD], _Facts(), POLICY_STRICT, identities), MAIN_BOARD, D1
    )
    assert strict.limit_rule_source == "missing"
    assert RuleSet().can_buy(strict) == R_LIMIT_RULE_MISSING

    authorized = _bar_on(
        _bars(clock, [MAIN_BOARD], _Facts(), POLICY_DERIVED_AUTHORIZED, identities),
        MAIN_BOARD,
        D1,
    )
    assert authorized.limit_rule_source == "derived"
    assert authorized.limit_up_price == 11.0  # main board 10% of pre_close 10.00
    assert RuleSet().can_buy(authorized) == ALLOW


def test_overlapping_intervals_are_a_conflict_not_a_choice():
    clock = _clock({MAIN_BOARD: {D0: 10.0, D1: 10.2, D2: 10.2, D3: 10.2}})
    facts = _Facts(
        {
            MAIN_BOARD: (
                _fact(ratio="10.0000", start=D0, end=D2),
                _fact(ratio="20.0000", start=D1, end=None),
            )
        }
    )
    bar = _bar_on(_bars(clock, [MAIN_BOARD], facts), MAIN_BOARD, D1)
    assert bar.limit_rule_source == "conflict"
    assert bar.limit_up_price is None
    assert RuleSet().can_buy(bar) == R_LIMIT_RULE_MISSING


def test_a_limit_up_open_is_still_rejected_when_the_band_comes_from_pit():
    clock = _clock({MAIN_BOARD: {D0: 10.0, D1: 11.0, D2: 11.0, D3: 11.0}})
    facts = _Facts({MAIN_BOARD: (_fact(ratio="10.0000"),)})
    bar = _bar_on(_bars(clock, [MAIN_BOARD], facts), MAIN_BOARD, D1)
    assert RuleSet().can_buy(bar) == R_OPEN_LIMIT_UP


def test_a_missing_pre_close_is_a_different_unknown_than_a_missing_rule():
    """两种不可判定必须分开报：缺规则事实 vs 缺参考价，修复责任不同。"""
    clock = _clock({MAIN_BOARD: {D0: 10.0, D1: 10.2, D2: 10.2, D3: 10.2}})
    facts = _Facts({MAIN_BOARD: (_fact(ratio="10.0000"),)})

    # D0 has no previous bar: the rule is known (pit_table), the reference is not.
    known_rule = _bar_on(_bars(clock, [MAIN_BOARD], facts), MAIN_BOARD, D0)
    assert known_rule.limit_rule_source == "pit_table"
    assert known_rule.limit_up_price is None
    assert RuleSet().can_buy(known_rule) == R_LIMIT_REF_UNKNOWN

    # No covering interval at all: the rule itself is unknown.
    unknown_rule = _bar_on(_bars(clock, [MAIN_BOARD], _Facts()), MAIN_BOARD, D1)
    assert unknown_rule.limit_rule_source == "missing"
    assert RuleSet().can_buy(unknown_rule) == R_LIMIT_RULE_MISSING

    coverage = summarize_limit_rules(_bars(clock, [MAIN_BOARD], facts))
    assert coverage.reference_price_unknown_security_days == 1


# --- listing lifecycle -----------------------------------------------------


def test_list_date_yields_trading_day_count_starting_at_one():
    clock = _clock({MAIN_BOARD: {D0: 10.0, D1: 10.2, D2: 10.2, D3: 10.2}})
    facts = _Facts(
        {MAIN_BOARD: (_fact(ratio="10.0000"),)}, list_dates={MAIN_BOARD: D0}
    )
    bars = _bars(clock, [MAIN_BOARD], facts)

    assert _bar_on(bars, MAIN_BOARD, D0).trading_days_since_list == 1
    assert _bar_on(bars, MAIN_BOARD, D1).trading_days_since_list == 2
    assert _bar_on(bars, MAIN_BOARD, D3).trading_days_since_list == 4
    assert _bar_on(bars, MAIN_BOARD, D0).list_date == 20240102


def test_an_ipo_window_without_pit_is_reported_not_honored():
    """Strict + no PIT + inside the derived IPO window -> refused, and disclosed."""
    clock = _clock({CHINEXT: {D0: 10.0, D1: 12.0, D2: 12.0, D3: 12.0}})
    identities = {
        CHINEXT: ListingIdentity(listing_id=CHINEXT, exchange="sz", symbol_code=CHINEXT)
    }
    facts = _Facts({}, list_dates={CHINEXT: D0})  # listed on D0, no limit rows
    bars = _bars(clock, [CHINEXT], facts, POLICY_STRICT, identities)

    coverage = summarize_limit_rules(bars)
    # ChiNext 的无限制期是上市后前 5 个交易日，fixture 的 4 天全部落在窗口内
    assert coverage.ipo_window_security_days == 4
    assert coverage.ipo_no_limit_honored is False
    assert RuleSet().can_buy(_bar_on(bars, CHINEXT, D0)) == R_LIMIT_RULE_MISSING


def test_the_same_ipo_window_is_honored_when_authorised():
    clock = _clock({CHINEXT: {D0: 10.0, D1: 12.0, D2: 12.0, D3: 12.0}})
    identities = {
        CHINEXT: ListingIdentity(listing_id=CHINEXT, exchange="sz", symbol_code=CHINEXT)
    }
    facts = _Facts({}, list_dates={CHINEXT: D0})
    bars = _bars(clock, [CHINEXT], facts, POLICY_DERIVED_AUTHORIZED, identities)

    coverage = summarize_limit_rules(bars)
    assert coverage.no_limit_security_days >= 1
    assert coverage.ipo_no_limit_honored is True


def test_a_pit_covered_ipo_day_is_not_judged_by_the_derived_window():
    """PIT is the authority: a first day with an explicit band is not a miss."""
    clock = _clock({MAIN_BOARD: {D0: 10.0, D1: 10.2, D2: 10.2, D3: 10.2}})
    identities = {
        MAIN_BOARD: ListingIdentity(
            listing_id=MAIN_BOARD, exchange="sh", symbol_code=MAIN_BOARD
        )
    }
    facts = _Facts(
        {MAIN_BOARD: (_fact(ratio="10.0000"),)}, list_dates={MAIN_BOARD: D0}
    )
    coverage = summarize_limit_rules(_bars(clock, [MAIN_BOARD], facts, POLICY_STRICT, identities))
    assert coverage.ipo_window_security_days == 0
    assert coverage.ipo_no_limit_honored is None  # nothing to evaluate, nothing claimed


# --- disclosure ------------------------------------------------------------


def test_coverage_counts_come_from_the_bars_that_were_built():
    clock = _clock(
        {
            MAIN_BOARD: {D0: 10.0, D1: 10.2, D2: 10.2, D3: 10.2},
            CHINEXT: {D0: 10.0, D1: 10.2, D2: 10.2, D3: 10.2},
        }
    )
    identities = {
        MAIN_BOARD: ListingIdentity(
            listing_id=MAIN_BOARD, exchange="sh", symbol_code=MAIN_BOARD
        ),
        CHINEXT: ListingIdentity(
            listing_id=CHINEXT, exchange="sz", symbol_code=CHINEXT
        ),
    }
    facts = _Facts({MAIN_BOARD: (_fact(ratio="10.0000"),)})  # CHINEXT uncovered
    bars = _bars(
        clock, [MAIN_BOARD, CHINEXT], facts, POLICY_DERIVED_AUTHORIZED, identities
    )
    coverage = summarize_limit_rules(bars)

    assert coverage.total_security_days == 8
    assert coverage.pit_table_security_days == 4
    assert coverage.derived_security_days == 4
    assert coverage.missing_rule_security_days == 0
    assert coverage.limit_rule_source == "mixed"
    assert coverage.to_dict()["conflicting_rule_security_days"] == 0


def test_coverage_reports_unavailable_when_nothing_was_resolved():
    clock = _clock({MAIN_BOARD: {D0: 10.0, D1: 10.2, D2: 10.2, D3: 10.2}})
    bars = _bars(clock, [MAIN_BOARD], _Facts(), POLICY_STRICT)
    coverage = summarize_limit_rules(bars)
    assert coverage.missing_rule_security_days == 4
    assert coverage.limit_rule_source == "unavailable"
    assert coverage.ipo_no_limit_honored is None


# --- compatibility and input validation -----------------------------------


def test_callers_without_limit_facts_keep_the_historical_behaviour():
    """No facts resolver -> nothing is resolved here and RuleSet derives as before."""
    clock = _clock({MAIN_BOARD: {D0: 10.0, D1: 10.2, D2: 10.2, D3: 10.2}})
    bars = build_kernel_bars(clock, DAYS, [MAIN_BOARD])
    bar = _bar_on(bars, MAIN_BOARD, D1)
    assert bar.limit_rule_source == ""
    assert bar.limit_up_price is None
    assert bar.trading_days_since_list is None
    # the legacy path still derives from pre_close inside RuleSet
    assert RuleSet().can_buy(bar) == ALLOW


def test_an_unknown_policy_is_refused():
    clock = _clock({MAIN_BOARD: {D0: 10.0, D1: 10.2, D2: 10.2, D3: 10.2}})
    with pytest.raises(ValueError, match="unknown limit_rule_policy"):
        build_kernel_bars(
            clock, DAYS, [MAIN_BOARD], None, None,
            limit_facts=_Facts(), limit_rule_policy="whatever",
        )
