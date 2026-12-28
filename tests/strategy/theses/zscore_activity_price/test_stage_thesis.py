"""Hand-computable tests for the ZScore -> Activity -> Price stage study."""

from __future__ import annotations

import uuid
from dataclasses import fields
from datetime import date, timedelta
from decimal import Decimal

import pytest
from nooshare_core.backtest.historical_runtime.clock import DailyBarStore, TradingCalendar
from nooshare_core.backtest.historical_runtime.cross_section import CrossSectionContext
from nooshare_core.backtest.historical_runtime.models import Bar
from nooshare_core.backtest.historical_runtime.universe import Universe

# Imported before the thesis package: the pre-existing catalog <-> plugin cycle
# (experiments.persistence -> theses.catalog -> thesis packages) only resolves
# once nooshare_strategy.experiments has finished initialising.
import nooshare_core.strategy.experiments.change_point  # noqa: F401  isort: skip
from nooshare_core.strategy.infrastructure.feature_reader import FeatureSlice, FeatureSliceSet
from nooshare_core.strategy.theses.context import ThesisContext
from nooshare_core.strategy.theses.thesis import params_sha256
from nooshare_core.strategy.theses.zscore_activity_price.params import (
    ARM_NAMES,
    ZScoreActivityPriceParams,
)
from nooshare_core.strategy.theses.zscore_activity_price.plugin import (
    ACTIVITY_COLUMN,
    BASELINE_COLUMN,
    RETURN_COLUMN,
    ZScoreActivityPriceThesis,
)

L1, L2 = str(uuid.UUID(int=1)), str(uuid.UUID(int=2))
LISTINGS = (L1, L2)
# One CUSUM step with allowance 0.5: 10.0 - 0.5 = 9.5 >= 5.0 crosses at once and
# resets; 0.0 never accumulates; 1.1 accumulates 0.6 per step and crosses on the
# 9th consecutive observation (5.4 >= 5.0).
CROSS = 10.0
NEG = -10.0
QUIET = 0.0


def _weekdays(count: int, start: date = date(2024, 1, 2)) -> list[date]:
    days: list[date] = []
    current = start
    while len(days) < count:
        if current.weekday() < 5:
            days.append(current)
        current += timedelta(days=1)
    return days


def _context(
    day: date,
    days: list[date],
    z: dict[str, float | None] | None,
    amount: dict[str, float | None] | None,
    ret: dict[str, float | None] | None,
    missing_bars: set[tuple[str, date]] | None = None,
) -> ThesisContext:
    missing = missing_bars or set()
    bars = [
        Bar(
            listing_id=listing,
            trade_date=bar_day,
            open=Decimal(10),
            high=Decimal(11),
            low=Decimal(9),
            close=Decimal(10),
            volume=1000,
        )
        for listing in LISTINGS
        for bar_day in days
        if (listing, bar_day) not in missing
    ]
    market = CrossSectionContext(
        as_of_date=day,
        universe=Universe.of(LISTINGS),
        _bar_store=DailyBarStore(bars=bars),
        calendar=TradingCalendar(trading_days=days),
    )
    slices = []
    for column, values in (
        (BASELINE_COLUMN, z),
        (ACTIVITY_COLUMN, amount),
        (RETURN_COLUMN, ret),
    ):
        if values is None:
            continue
        slices.append(
            FeatureSlice(
                trade_date=day,
                column=column,
                values={
                    listing: Decimal(str(value))
                    for listing, value in values.items()
                    if value is not None
                },
                observed_listings=frozenset(values),
            )
        )
    return ThesisContext(market=market, features=FeatureSliceSet(trade_date=day, slices=tuple(slices)))


def _rows(days: list[date], **per_listing: dict[int, float]) -> list[dict[str, float]]:
    """A per-day row for each listing from {day_index: value}; default QUIET."""
    rows: list[dict[str, float]] = []
    for index in range(len(days)):
        rows.append(
            {listing: spec.get(index, QUIET) for listing, spec in per_listing.items()}
        )
    return rows


def _drive(thesis: ZScoreActivityPriceThesis, days: list[date], *, z=None, amount=None, ret=None,
           missing_bars: set[tuple[str, date]] | None = None) -> dict[date, object]:
    result = {}
    for index, day in enumerate(days):
        result[day] = thesis.generate_decision(
            _context(
                day,
                days,
                None if z is None else z[index],
                None if amount is None else amount[index],
                None if ret is None else ret[index],
                missing_bars,
            )
        )
    return result


def _signals(batches: dict[date, object]) -> list[tuple[date, str, str]]:
    out = []
    for day in sorted(batches):
        for signal in batches[day].signals:
            assert signal.signal_date == day
            out.append((day, signal.listing_id, signal.reason))
    return out


def _arm(arm: str, **overrides) -> ZScoreActivityPriceThesis:
    return ZScoreActivityPriceThesis("srun-test", ZScoreActivityPriceParams(arm=arm, **overrides))


# ----------------------------------------------------------------- params
def test_every_parameter_field_is_in_the_canonical_snapshot():
    params = ZScoreActivityPriceParams()
    assert set(params.canonical()) == {f.name for f in fields(ZScoreActivityPriceParams)}


@pytest.mark.parametrize("arm", ARM_NAMES)
def test_each_arm_and_each_controlled_variable_has_its_own_identity(arm):
    base = ZScoreActivityPriceParams(arm=arm).canonical()
    assert params_sha256(base) == params_sha256(ZScoreActivityPriceParams(arm=arm).canonical())
    for field in ("z_to_activity_window_days", "z_to_price_window_days",
                  "activity_to_price_window_days", "refractory_days", "top_n"):
        changed = dict(base)
        changed[field] += 1
        assert params_sha256(changed) != params_sha256(base), field
    identities = {
        params_sha256(ZScoreActivityPriceParams(arm=name).canonical()) for name in ARM_NAMES
    }
    assert len(identities) == len(ARM_NAMES)


def test_feature_requests_follow_the_arm():
    universe = Universe.of(LISTINGS)
    zap = ZScoreActivityPriceParams(arm="ZAP").feature_request_set(universe, date(2024, 1, 2), date(2024, 3, 1))
    assert [r.column for r in zap.requests] == ["close_zscore", ACTIVITY_COLUMN, RETURN_COLUMN]
    assert zap.requests[0].period == 20
    ap = ZScoreActivityPriceParams(arm="AP").feature_request_set(universe, date(2024, 1, 2), date(2024, 3, 1))
    assert [r.column for r in ap.requests] == [ACTIVITY_COLUMN, RETURN_COLUMN]
    assert ZScoreActivityPriceParams(arm="Z").feature_request_set(
        universe, date(2024, 1, 2), date(2024, 3, 1)
    ).requests[0].column == "close_zscore"


def test_rejects_bad_values():
    with pytest.raises(ValueError, match="arm must be"):
        ZScoreActivityPriceParams(arm="ZAPX")
    with pytest.raises(ValueError, match="top_n must be >= 1"):
        ZScoreActivityPriceParams(top_n=0)
    with pytest.raises(ValueError, match="must be finite"):
        ZScoreActivityPriceParams(cusum_threshold=float("nan"))


# ----------------------------------------------------------------- Stage 1
def test_z_arm_emits_once_per_known_false_to_true_entry_and_respects_refractory():
    days = _weekdays(60)
    # Day 0 is a known non-member day. Top-N on days 1-3 (entry on day 1), out
    # 4-31, in again 32-34 (suppressed: lag 31 <= 40), out 35-50, in 51-53
    # (lag 50 > 40 -> new entry).
    z = _rows(days, **{L1: {i: 2.5 for i in (1, 2, 3, 32, 33, 34, 51, 52, 53)}})
    thesis = _arm("Z")
    batches = _drive(thesis, days, z=z)
    signals = _signals(batches)
    assert [(day, lid) for day, lid, _ in signals] == [(days[1], L1), (days[51], L1)]
    assert "zscore_activity_price:Z:z=" in signals[0][2] and ":a=" not in signals[0][2]
    snapshot = thesis.state_snapshot()
    assert snapshot["z_entry_count"] == 3
    assert snapshot["z_suppressed_count"] == 1
    assert snapshot["terminal_counts"]["Z_ENTRY"] == 2
    assert snapshot["emitted_signal_count"] == 2


def test_unknown_previous_membership_never_manufactures_an_entry():
    days = _weekdays(12)
    # Day 0: in Top-N with no known previous day -> no entry. Day 1: still in -> no
    # entry. Day 2: out (False). Day 3: no bar -> UNKNOWN. Day 4: in -> still no
    # entry (previous UNKNOWN). Day 5: out. Day 6: in -> entry.
    z = _rows(days, **{L1: {0: 2.5, 1: 2.5, 4: 2.5, 6: 2.5}})
    thesis = _arm("Z")
    batches = _drive(thesis, days, z=z, missing_bars={(L1, days[3])})
    signals = _signals(batches)
    assert [day for day, _, _ in signals] == [days[6]]


def test_missing_feature_day_is_unknown_not_false():
    days = _weekdays(6)
    # In on day 0 (prev None), feature missing on day 1 (UNKNOWN), in on day 2.
    z = [{L1: 2.5, L2: 0.0}, {L2: 0.0}, {L1: 2.5, L2: 0.0}, {L1: 2.5, L2: 0.0}, {L2: 0.0}, {L2: 0.0}]
    thesis = _arm("Z")
    signals = _signals(_drive(thesis, days, z=z))
    assert signals == []
    assert thesis.state_snapshot()["z_entry_count"] == 0


def test_top_n_truncates_deterministically_on_ties():
    many = tuple(str(uuid.UUID(int=i)) for i in range(1, 12))
    days = _weekdays(3)
    bars = [
        Bar(listing_id=l, trade_date=d, open=Decimal(10), high=Decimal(11), low=Decimal(9),
            close=Decimal(10), volume=1000)
        for l in many for d in days
    ]
    thesis = ZScoreActivityPriceThesis(
        "srun-test", ZScoreActivityPriceParams(arm="Z", top_n=10)
    )
    emitted = []
    for day in days:
        context = ThesisContext(
            market=CrossSectionContext(
                as_of_date=day,
                universe=Universe.of(many),
                _bar_store=DailyBarStore(bars=bars),
                calendar=TradingCalendar(trading_days=days),
            ),
            features=FeatureSliceSet(
                trade_date=day,
                slices=(FeatureSlice(trade_date=day, column=BASELINE_COLUMN,
                                     values={l: Decimal("2.5") for l in many},
                                     observed_listings=frozenset(many)),),
            ),
        )
        emitted.extend(thesis.generate_decision(context).signals)
    # Day 0 has no known previous day; day 1 sees prev=False for the truncated
    # 11th listing only if it was excluded on day 0 -- it was, so it never enters.
    assert [s.listing_id for s in emitted] == []


# ----------------------------------------------------------------- ZAP
def test_zap_confirms_only_after_activity_onset_and_later_price_crossing():
    days = _weekdays(20)
    z = _rows(days, **{L1: {1: 2.5, 2: 2.5, 3: 2.5}})
    amount = _rows(days, **{L1: {4: CROSS}})
    ret = _rows(days, **{L1: {7: CROSS}})
    thesis = _arm("ZAP")
    batches = _drive(thesis, days, z=z, amount=amount, ret=ret)
    signals = _signals(batches)
    assert [(d, lid) for d, lid, _ in signals] == [(days[7], L1)]
    reason = signals[0][2]
    assert reason.startswith(f"zscore_activity_price:ZAP:z={days[1].isoformat()}:a={days[4].isoformat()}")
    assert ":activity_lag=3:price_lag=3:" in reason
    assert reason.endswith(":opposing=0")
    snapshot = thesis.state_snapshot()
    assert snapshot["terminal_counts"]["PRICE_CONFIRMED"] == 1
    assert snapshot["activity_onset_count"] == 1
    assert snapshot["open_chain_count"] == 0
    evidence = snapshot["event_evidence"]
    assert evidence["schema_version"] == "cpo-event-evidence-v1"
    assert len(evidence["events"]) == 1
    chain = evidence["events"][0]
    assert chain["z_date"] == days[1].isoformat()
    assert chain["activity_date"] == days[4].isoformat()
    assert chain["price_confirmation_date"] == days[7].isoformat()
    assert chain["terminal_status"] == "PRICE_CONFIRMED"
    assert chain["signal_emitted"] is True
    # The publication target set contains every ENTRY name.
    assert [s.listing_id for s in batches[days[7]].selections] == [L1]


def test_same_day_activity_crossing_is_counted_but_never_the_onset():
    days = _weekdays(20)
    z = _rows(days, **{L1: {1: 2.5, 2: 2.5, 3: 2.5}})
    amount = _rows(days, **{L1: {1: CROSS, 5: CROSS}})
    ret = _rows(days, **{L1: {8: CROSS}})
    thesis = _arm("ZAP")
    signals = _signals(_drive(thesis, days, z=z, amount=amount, ret=ret))
    assert [d for d, _, _ in signals] == [days[8]]
    assert f"a={days[5].isoformat()}:activity_lag=4:price_lag=3" in signals[0][2]
    snapshot = thesis.state_snapshot()
    assert snapshot["same_day_activity_count"] == 1
    assert snapshot["activity_onset_count"] == 1


def test_same_day_price_crossing_at_onset_is_not_a_confirmation():
    days = _weekdays(20)
    z = _rows(days, **{L1: {1: 2.5, 2: 2.5, 3: 2.5}})
    amount = _rows(days, **{L1: {4: CROSS}})
    ret = _rows(days, **{L1: {4: CROSS, 6: CROSS}})
    thesis = _arm("ZAP")
    signals = _signals(_drive(thesis, days, z=z, amount=amount, ret=ret))
    assert [d for d, _, _ in signals] == [days[6]]
    assert ":price_lag=2:" in signals[0][2]
    assert thesis.state_snapshot()["same_day_price_count"] == 1


def test_activity_timeout_closes_the_chain_after_the_window():
    days = _weekdays(30)
    z = _rows(days, **{L1: {1: 2.5, 2: 2.5, 3: 2.5}})
    thesis = _arm("ZAP")
    signals = _signals(_drive(thesis, days, z=z, amount=_rows(days, **{L1: {}}),
                              ret=_rows(days, **{L1: {}})))
    assert signals == []
    snapshot = thesis.state_snapshot()
    assert snapshot["terminal_counts"]["ACTIVITY_TIMEOUT"] == 1
    assert snapshot["open_chain_count"] == 0


def test_price_timeout_and_opposing_price_event_are_distinct_terminal_states():
    days = _weekdays(40)
    z = _rows(days, **{L1: {1: 2.5, 2: 2.5, 3: 2.5}})
    amount = _rows(days, **{L1: {4: CROSS}})
    quiet_ret = _rows(days, **{L1: {}})
    opposing_ret = _rows(days, **{L1: {6: NEG}})
    timeout = _arm("ZAP")
    assert _signals(_drive(timeout, days, z=z, amount=amount, ret=quiet_ret)) == []
    assert timeout.state_snapshot()["terminal_counts"]["PRICE_TIMEOUT"] == 1
    assert timeout.state_snapshot()["terminal_counts"]["OPPOSING_PRICE_EVENT"] == 0
    opposing = _arm("ZAP")
    assert _signals(_drive(opposing, days, z=z, amount=amount, ret=opposing_ret)) == []
    assert opposing.state_snapshot()["terminal_counts"]["OPPOSING_PRICE_EVENT"] == 1
    assert opposing.state_snapshot()["terminal_counts"]["PRICE_TIMEOUT"] == 0


def test_activity_crossing_before_the_z_candidate_is_never_paired_retroactively():
    days = _weekdays(30)
    z = _rows(days, **{L1: {5: 2.5, 6: 2.5, 7: 2.5}})
    amount = _rows(days, **{L1: {2: CROSS}})  # before the entry on day 5
    thesis = _arm("ZAP")
    assert _signals(_drive(thesis, days, z=z, amount=amount, ret=_rows(days, **{L1: {}}))) == []
    assert thesis.state_snapshot()["terminal_counts"]["ACTIVITY_TIMEOUT"] == 1


def test_detector_state_is_continuous_across_top_n_membership():
    days = _weekdays(20)
    # Entry on day 5; activity accumulates 1.1 from day 0 and crosses on the 9th
    # observation (day 8) -- the detector was never paused while out of Top-N.
    z = _rows(days, **{L1: {5: 2.5, 6: 2.5, 7: 2.5}})
    amount = _rows(days, **{L1: {i: 1.1 for i in range(9)}})
    thesis = _arm("ZA")
    signals = _signals(_drive(thesis, days, z=z, amount=amount, ret=_rows(days, **{L1: {}})))
    assert [d for d, _, _ in signals] == [days[8]]
    assert f"a={days[8].isoformat()}:activity_lag=3" in signals[0][2]
    assert thesis.state_snapshot()["terminal_counts"]["ACTIVITY_ONSET"] == 1


def test_repeated_activity_crossings_do_not_move_the_first_onset():
    days = _weekdays(20)
    z = _rows(days, **{L1: {1: 2.5, 2: 2.5, 3: 2.5}})
    amount = _rows(days, **{L1: {4: CROSS, 5: CROSS, 6: CROSS}})
    ret = _rows(days, **{L1: {8: CROSS}})
    thesis = _arm("ZAP")
    signals = _signals(_drive(thesis, days, z=z, amount=amount, ret=ret))
    assert f"a={days[4].isoformat()}:activity_lag=3:price_lag=4" in signals[0][2]
    assert thesis.state_snapshot()["repeated_activity_count"] == 2


def test_za_emits_at_the_onset_day_without_a_price_stage():
    days = _weekdays(20)
    z = _rows(days, **{L1: {1: 2.5, 2: 2.5, 3: 2.5}})
    amount = _rows(days, **{L1: {5: CROSS}})
    ret = _rows(days, **{L1: {2: CROSS, 7: CROSS}})
    thesis = _arm("ZA")
    signals = _signals(_drive(thesis, days, z=z, amount=amount, ret=ret))
    assert [(d, lid) for d, lid, _ in signals] == [(days[5], L1)]
    assert signals[0][2].startswith(f"zscore_activity_price:ZA:z={days[1].isoformat()}:a={days[5].isoformat()}")
    assert "price_lag" not in signals[0][2]


def test_zp_confirms_price_from_the_z_candidate_without_an_activity_stage():
    days = _weekdays(20)
    z = _rows(days, **{L1: {1: 2.5, 2: 2.5, 3: 2.5}})
    ret = _rows(days, **{L1: {1: CROSS, 5: CROSS}})
    thesis = _arm("ZP")
    signals = _signals(_drive(thesis, days, z=z, amount=None, ret=ret))
    assert [d for d, _, _ in signals] == [days[5]]
    assert signals[0][2].startswith(f"zscore_activity_price:ZP:z={days[1].isoformat()}:price_lag=4")
    assert ":a=" not in signals[0][2]
    assert thesis.state_snapshot()["terminal_counts"]["PRICE_CONFIRMED"] == 1
    assert thesis.state_snapshot()["same_day_price_count"] == 1


# ----------------------------------------------------------------- AP
def test_ap_starts_at_an_activity_onset_with_its_own_refractory():
    days = _weekdays(60)
    amount = _rows(days, **{L1: {2: CROSS, 20: CROSS, 43: CROSS}})
    ret = _rows(days, **{L1: {5: CROSS, 45: CROSS}})
    thesis = _arm("AP")
    signals = _signals(_drive(thesis, days, z=None, amount=amount, ret=ret))
    assert [(d, lid) for d, lid, _ in signals] == [(days[5], L1), (days[45], L1)]
    assert signals[0][2].startswith(f"zscore_activity_price:AP:a={days[2].isoformat()}:price_lag=3")
    assert "z=20" not in signals[0][2]
    snapshot = thesis.state_snapshot()
    assert snapshot["ap_suppressed_count"] == 1
    assert snapshot["activity_onset_count"] == 2
    assert snapshot["terminal_counts"]["PRICE_CONFIRMED"] == 2


def test_ap_price_timeout_without_any_crossing():
    days = _weekdays(40)
    thesis = _arm("AP")
    batches = _drive(thesis, days, z=None, amount=_rows(days, **{L1: {2: CROSS}}),
                     ret=_rows(days, **{L1: {}}))
    assert _signals(batches) == []
    assert thesis.state_snapshot()["terminal_counts"]["PRICE_TIMEOUT"] == 1


def test_open_chain_of_a_listing_leaving_the_universe_is_data_blocked():
    days = _weekdays(8)
    thesis = _arm("AP")
    amount = _rows(days, **{L1: {2: CROSS}})
    ret = _rows(days, **{L1: {}})
    for index, day in enumerate(days):
        context = _context(day, days, None, amount[index], ret[index])
        if index == 4:
            # L1 is no longer a Universe member: its open chain cannot be judged.
            context = ThesisContext(
                market=context.market,
                features=context.features,
                eligible_listing_ids=(L2,),
            )
        thesis.generate_decision(context)
    snapshot = thesis.state_snapshot()
    assert snapshot["terminal_counts"]["DATA_BLOCKED"] == 1
    assert snapshot["open_chain_count"] == 0


def test_no_bar_day_advances_the_window_without_a_detector_update():
    days = _weekdays(8)
    thesis = _arm("ZAP")
    z = _rows(days, **{L1: {1: 2.5, 2: 2.5, 3: 2.5}})
    amount = _rows(days, **{L1: {4: CROSS}})
    ret = _rows(days, **{L1: {5: CROSS}})
    # L1 has no bar on day 4: the activity crossing there is not observed.
    signals = _signals(_drive(thesis, days, z=z, amount=amount, ret=ret,
                              missing_bars={(L1, days[4])}))
    assert signals == []
    snapshot = thesis.state_snapshot()
    assert snapshot["activity_onset_count"] == 0
    assert snapshot["open_chain_count"] == 1  # still awaiting, window not yet over


# ----------------------------------------------------------------- invariants
def test_days_must_be_strictly_increasing():
    days = _weekdays(3)
    thesis = _arm("Z")
    thesis.generate_decision(_context(days[0], days, {L1: 1.0, L2: 1.0}, None, None))
    with pytest.raises(ValueError, match="strictly increasing"):
        thesis.generate_decision(_context(days[0], days, {L1: 1.0, L2: 1.0}, None, None))


def test_state_snapshot_is_deterministic_and_not_restorable():
    days = _weekdays(12)
    z = _rows(days, **{L1: {1: 2.5, 2: 2.5}})
    a = _arm("ZAP")
    b = _arm("ZAP")
    _drive(a, days, z=z, amount=_rows(days, **{L1: {3: CROSS}}), ret=_rows(days, **{L1: {5: CROSS}}))
    _drive(b, days, z=z, amount=_rows(days, **{L1: {3: CROSS}}), ret=_rows(days, **{L1: {5: CROSS}}))
    assert a.state_snapshot() == b.state_snapshot()
    assert a.state_snapshot()["restorable"] is False
    fresh = _arm("ZAP")
    assert a.state_snapshot()["detector_state_sha256"] != fresh.state_snapshot()["detector_state_sha256"]


# ------------------------------------------------------------ ledger contract
import json


def _bind(thesis: ZScoreActivityPriceThesis, **overrides) -> ZScoreActivityPriceThesis:
    values = {
        "experiment_id": "exp-cpo-1",
        "variant_id": "var-cpo-1",
        "universe_manifest": {
            "source": "universe_dataset",
            "universe_dataset_id": "00000000-0000-4000-8000-000000000777",
            "membership_content_hash": "1" * 64,
            "listing_ids": list(LISTINGS),
        },
        "universe_dataset_id": "00000000-0000-4000-8000-000000000777",
        "universe_membership_hash": "1" * 64,
        "universe_listing_ids": LISTINGS,
        "cohort_start_date": date(2024, 1, 2),
        "cohort_end_date": date(2024, 3, 1),
        "driven_start_date": date(2023, 12, 1),
        "driven_end_date": date(2024, 3, 1),
        "warmup_days": 10,
        "input_fingerprints": (
            {
                "kind": "feature",
                "source_product": "indicators.listing_change_point_features",
                "producer_run_id": "00000000-0000-4000-8000-000000000123",
                "feature_version": "cpo-feature-v1",
                "source_fingerprint": "a" * 64,
                "content_hash": "b" * 64,
            },
        ),
        "research_plan_sha256": "c" * 64,
        "identity_completeness": "COMPLETE",
        "source_product": "market.daily_bar_hfq",
        "exit_policy": "hold-to-end",
        "strategy_repo_commit_hash": "d" * 40,
        "plugin_artifact_sha256": "e" * 64,
        "contract_version": "2",
    }
    values.update(overrides)
    thesis.bind_run_context(**values)
    return thesis


def _ev_digest(snapshot: dict) -> str:
    import hashlib as _hashlib
    evidence = snapshot["event_evidence"]
    payload = {
        key: value
        for key, value in evidence.items()
        if key not in ("event_evidence_sha256", "canonical_evidence_sha256")
    }
    canonical = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )
    return _hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_event_ledger_binds_every_run_identity_field_and_blocks_late_binding():
    days = _weekdays(4)
    z = _rows(days, **{L1: {1: 2.5, 2: 2.5}})

    def _drive_bound(thesis):
        _bind(thesis)
        _drive(thesis, days, z=z)
        return thesis.state_snapshot()

    baseline = _drive_bound(_arm("Z"))
    evidence = baseline["event_evidence"]
    assert evidence["event_evidence_sha256"] == _ev_digest(baseline)
    assert evidence["canonical_evidence_sha256"] == evidence["event_evidence_sha256"]
    assert evidence["experiment_id"] == "exp-cpo-1"
    assert evidence["variant_id"] == "var-cpo-1"
    assert evidence["universe_dataset_id"] == "00000000-0000-4000-8000-000000000777"
    assert evidence["universe_membership_hash"] == "1" * 64
    assert evidence["cohort_window"]["start_date"] == "2024-01-02"
    assert evidence["driven_window"]["end_date"] == "2024-03-01"
    assert evidence["input_fingerprints"][0]["producer_run_id"] == (
        "00000000-0000-4000-8000-000000000123"
    )
    assert evidence["input_fingerprints"][0]["feature_version"] == "cpo-feature-v1"
    assert evidence["input_fingerprints"][0]["source_fingerprint"] == "a" * 64
    assert evidence["warmup_days"] == 10
    assert evidence["events"][0]["signal_stage"] == "Z_CANDIDATE"

    variants = {
        "experiment_id": {"experiment_id": "exp-cpo-2"},
        "variant_id": {"variant_id": "var-cpo-2"},
        "universe_manifest": {
            "universe_manifest": {
                "source": "universe_dataset",
                "universe_dataset_id": "00000000-0000-4000-8000-000000000777",
                "membership_content_hash": "1" * 64,
                "listing_ids": list(LISTINGS),
                "extra": "changed",
            }
        },
        "universe_dataset_id": {"universe_dataset_id": "00000000-0000-4000-8000-000000000778"},
        "universe_membership_hash": {"universe_membership_hash": "2" * 64},
        "universe_listing_ids": {"universe_listing_ids": (L1,)},
        "cohort_start_date": {"cohort_start_date": date(2024, 1, 3)},
        "cohort_end_date": {"cohort_end_date": date(2024, 3, 2)},
        "driven_start_date": {"driven_start_date": date(2023, 12, 2)},
        "driven_end_date": {"driven_end_date": date(2024, 3, 2)},
        "warmup_days": {"warmup_days": 11},
        "input_fingerprints": {
            "input_fingerprints": ({"kind": "market", "content_hash": "f" * 64},)
        },
        "research_plan_sha256": {"research_plan_sha256": "9" * 64},
        "identity_completeness": {"identity_completeness": "LEGACY"},
        "source_product": {"source_product": "market.daily_bar_raw"},
        "exit_policy": {"exit_policy": "signal-exits"},
        "strategy_repo_commit_hash": {"strategy_repo_commit_hash": "f" * 40},
        "plugin_artifact_sha256": {"plugin_artifact_sha256": "8" * 64},
        "contract_version": {"contract_version": "3"},
    }
    baseline_digest = evidence["event_evidence_sha256"]
    baseline_event_id = evidence["event_records"][0]["event_id"]
    for name, override in variants.items():
        thesis = _arm("Z")
        _bind(thesis, **override)
        _drive(thesis, days, z=z)
        changed = thesis.state_snapshot()["event_evidence"]
        assert changed["event_evidence_sha256"] != baseline_digest, name
        assert changed["event_records"][0]["event_id"] != baseline_event_id, name

    # run id, arm and params are outside bind_run_context but equally bound
    for thesis in (
        ZScoreActivityPriceThesis("srun-other", ZScoreActivityPriceParams(arm="Z")),
        _arm("Z", top_n=9),
    ):
        _bind(thesis)
        _drive(thesis, days, z=z)
        assert thesis.state_snapshot()["event_evidence"]["event_evidence_sha256"] != baseline_digest

    late = _arm("Z")
    _drive(late, days[:1], z=_rows(days[:1], **{L1: {0: 0.0}}))
    with pytest.raises(ValueError, match="before the first decision"):
        _bind(late)


def test_replay_is_byte_identical_and_batch_stream_share_the_ledger():
    days = _weekdays(20)
    z = _rows(days, **{L1: {1: 2.5, 2: 2.5, 3: 2.5}})
    amount = _rows(days, **{L1: {4: CROSS}})
    ret = _rows(days, **{L1: {7: CROSS, 8: CROSS}})

    first = _arm("ZAP")
    second = _arm("ZAP")
    _bind(first)
    _bind(second)
    _drive(first, days, z=z, amount=amount, ret=ret)
    _drive(second, days, z=z, amount=amount, ret=ret)
    first_snapshot = first.state_snapshot()
    second_snapshot = second.state_snapshot()
    encode = lambda value: json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    assert encode(first_snapshot) == encode(second_snapshot)
    assert first_snapshot["event_evidence"]["event_evidence_sha256"] == _ev_digest(
        first_snapshot
    )

    # repeated snapshot does not append or mutate the frozen evidence
    assert encode(first.state_snapshot()) == encode(first_snapshot)
    assert len(first_snapshot["event_evidence"]["event_records"]) == len(
        second_snapshot["event_evidence"]["event_records"]
    )

    # legacy generate_signals adapter traverses the same state machine
    streaming = _arm("ZAP")
    _bind(streaming)
    replay = _arm("ZAP")
    _bind(replay)
    streamed_signals = []
    replayed_signals = []
    for index, day in enumerate(days):
        context = _context(day, days, z[index], amount[index], ret[index])
        streamed_signals.extend(streaming.generate_signals(context))
        replayed_signals.extend(replay.generate_decision(context).signals)
    assert streamed_signals == replayed_signals
    assert encode(streaming.state_snapshot()) == encode(replay.state_snapshot())


@pytest.mark.parametrize(
    "arm, scenario, terminal_status, signal_stage",
    [
        ("Z", {"z": {1: 2.5, 2: 2.5}}, "Z_ENTRY", "Z_CANDIDATE"),
        ("ZA", {"z": {1: 2.5, 2: 2.5}, "amount": {4: CROSS}}, "ACTIVITY_ONSET", "ACTIVITY_ONSET"),
        ("ZP", {"z": {1: 2.5, 2: 2.5}, "ret": {4: CROSS}}, "PRICE_CONFIRMED", "PRICE_CONFIRMATION"),
        (
            "ZAP",
            {"z": {1: 2.5, 2: 2.5, 3: 2.5}, "amount": {4: CROSS}, "ret": {7: CROSS}},
            "PRICE_CONFIRMED",
            "PRICE_CONFIRMATION",
        ),
        ("AP", {"amount": {2: CROSS}, "ret": {5: CROSS}}, "PRICE_CONFIRMED", "PRICE_CONFIRMATION"),
    ],
)
def test_signal_emission_maps_to_the_unique_stage_of_each_arm(
    arm, scenario, terminal_status, signal_stage
):
    days = _weekdays(20)
    thesis = _arm(arm)
    _bind(thesis)
    z = None if "z" not in scenario else _rows(days, **{L1: scenario["z"]})
    amount = None if "amount" not in scenario else _rows(days, **{L1: scenario["amount"]})
    ret = None if "ret" not in scenario else _rows(days, **{L1: scenario["ret"]})
    result = _drive(thesis, days, z=z, amount=amount, ret=ret)
    assert len(_signals(result)) == 1
    snapshot = thesis.state_snapshot()
    evidence = snapshot["event_evidence"]
    assert len(evidence["events"]) == 1
    chain = evidence["events"][0]
    assert chain["terminal_status"] == terminal_status
    assert chain["signal_emitted"] is True
    assert chain["signal_stage"] == signal_stage
    emitted_stage_records = [
        record
        for record in evidence["event_records"]
        if record.get("category") == "stage" and record.get("signal_emitted")
    ]
    assert len(emitted_stage_records) == 1
    assert emitted_stage_records[0]["signal_stage"] == signal_stage
    assert emitted_stage_records[0]["chain_id"] == chain["event_id"]
    emit_day = emitted_stage_records[0]["event_date"]
    assert emitted_stage_records[0]["signal_date"] == emit_day
    assert chain["signal_date"] == emit_day
    assert all(
        record.get("signal_emitted") is not True
        for record in evidence["event_records"]
        if record.get("category") in ("terminal", "diagnostic", "suppressed", "boundary")
    )
    assert snapshot["emitted_signal_count"] == 1
    assert evidence["signal_emitted_count"] == 1


def test_warmup_published_boundary_and_open_chain_are_explicit():
    days = _weekdays(12)
    z = _rows(days, **{L1: {1: 2.5, 2: 2.5, 3: 2.5}})
    amount = _rows(days, **{L1: {4: CROSS}})
    ret = _rows(days, **{L1: {6: CROSS}})
    thesis = _arm("ZAP")
    _bind(thesis)
    for index in range(3):
        thesis.generate_decision(
            _context(days[index], days, z[index], amount[index], ret[index])
        )
    assert thesis.state_snapshot()["event_evidence"]["boundary"]["begun"] is False
    thesis.begin_published_window(days[3])
    thesis.begin_published_window(days[3])  # idempotent
    for index in range(3, len(days)):
        thesis.generate_decision(
            _context(days[index], days, z[index], amount[index], ret[index])
        )
    snapshot = thesis.state_snapshot()
    evidence = snapshot["event_evidence"]
    boundary = evidence["boundary"]
    assert boundary["begun"] is True
    assert boundary["published_start_date"] == days[3].isoformat()
    assert boundary["warmup_end_date"] == days[2].isoformat()
    assert boundary["open_chain_count"] == 1
    boundary_records = [
        record
        for record in evidence["event_records"]
        if record.get("event_type") == "PUBLISHED_WINDOW_BOUNDARY"
    ]
    assert len(boundary_records) == 1
    assert boundary_records[0]["category"] == "boundary"
    assert boundary_records[0]["window"] == "published"
    chain = evidence["events"][0]
    assert chain["opened_window"] == "warmup"
    assert chain["terminal_window"] == "published"
    assert chain["crossed_published_boundary"] is True
    origin = next(
        record
        for record in evidence["event_records"]
        if record.get("category") == "stage" and record.get("is_chain_origin")
    )
    assert origin["window"] == "warmup"


def test_chain_open_at_run_end_keeps_stage_and_emits_open_chain_record():
    days = _weekdays(6)
    z = _rows(days, **{L1: {1: 2.5, 2: 2.5, 3: 2.5}})
    amount = _rows(days, **{L1: {4: CROSS}})
    thesis = _arm("ZAP")
    _bind(thesis)
    _drive(thesis, days, z=z, amount=amount, ret=_rows(days, **{L1: {}}))
    snapshot = thesis.state_snapshot()
    evidence = snapshot["event_evidence"]
    chain = evidence["events"][0]
    assert chain["terminal_status"] == "PENDING_AT_RUN_END"
    assert chain["terminal_date"] is None
    assert chain["open_at_run_end"] is True
    assert chain["current_stage"] == "AWAITING_PRICE_CONFIRMATION"
    assert chain["observed_through_date"] == days[-1].isoformat()
    assert chain["signal_emitted"] is False
    open_records = [
        record
        for record in evidence["event_records"]
        if record.get("category") == "open_chain"
    ]
    assert len(open_records) == 1
    assert open_records[0]["event_type"] == "OPEN_CHAIN_AT_RUN_END"
    assert open_records[0]["chain_id"] == chain["event_id"]
    assert open_records[0]["terminal_status"] == "PENDING_AT_RUN_END"
    assert open_records[0]["observed_through_date"] == days[-1].isoformat()
    assert open_records[0]["window"] == "warmup"
    assert open_records[0]["universe_membership_hash"] == "1" * 64
    assert open_records[0]["input_fingerprints_sha256"]
    assert evidence["counts"]["open_chain_record_count"] == 1
    assert snapshot["open_chain_count"] == 1
    assert snapshot["terminal_counts"]["ACTIVITY_TIMEOUT"] == 0
    assert snapshot["terminal_counts"]["PRICE_TIMEOUT"] == 0


def test_open_chain_reentry_is_suppressed_and_recorded_not_overwritten():
    days = _weekdays(60)
    z = _rows(days, **{L1: {1: 2.5, 42: 2.5}})
    amount = _rows(days, **{L1: {21: CROSS}})
    ret = _rows(days, **{L1: {}})
    thesis = _arm("ZAP")
    _bind(thesis)
    _drive(thesis, days, z=z, amount=amount, ret=ret)
    snapshot = thesis.state_snapshot()
    evidence = snapshot["event_evidence"]
    assert len(evidence["events"]) == 1
    assert evidence["events"][0]["terminal_status"] == "PRICE_TIMEOUT"
    assert snapshot["terminal_counts"]["ACTIVITY_TIMEOUT"] == 0
    suppressed = [
        record
        for record in evidence["event_records"]
        if record.get("category") == "suppressed"
        and record.get("reason") == "OPEN_CHAIN"
    ]
    assert len(suppressed) == 1
    assert suppressed[0]["listing_id"] == L1
    assert suppressed[0]["event_date"] == days[42].isoformat()
    assert suppressed[0]["details"]["open_chain_id"] == evidence["events"][0]["event_id"]


def test_refractory_suppression_is_kept_in_ledger():
    days = _weekdays(12)
    z = _rows(days, **{L1: {1: 2.5, 8: 2.5}})
    thesis = _arm("Z")
    _bind(thesis)
    _drive(thesis, days, z=z)
    snapshot = thesis.state_snapshot()
    evidence = snapshot["event_evidence"]
    suppressed = [
        record
        for record in evidence["event_records"]
        if record.get("category") == "suppressed"
        and record.get("reason") == "REFRACTORY"
    ]
    assert len(suppressed) == 1
    assert suppressed[0]["event_type"] == "SUPPRESSED_Z_CANDIDATE"
    assert suppressed[0]["event_date"] == days[8].isoformat()
    assert evidence["counts"]["refractory_event_count"] == 1
    assert len(evidence["refractory_records"]) == 1
    assert snapshot["z_entry_count"] == 2
    assert snapshot["z_suppressed_count"] == 1
    assert snapshot["terminal_counts"]["Z_ENTRY"] == 1


def test_same_day_negative_price_does_not_become_an_opposing_event():
    days = _weekdays(30)
    z = _rows(days, **{L1: {1: 2.5, 2: 2.5, 3: 2.5}})
    amount = _rows(days, **{L1: {4: CROSS}})
    ret = _rows(days, **{L1: {4: NEG}})
    thesis = _arm("ZAP")
    _bind(thesis)
    _drive(thesis, days, z=z, amount=amount, ret=ret)
    snapshot = thesis.state_snapshot()
    chain = snapshot["event_evidence"]["events"][0]
    assert chain["opposing_price"] is False
    assert chain["terminal_status"] == "PRICE_TIMEOUT"
    assert snapshot["opposing_price_crossing_count"] == 0
    assert snapshot["same_day_price_count"] == 1
