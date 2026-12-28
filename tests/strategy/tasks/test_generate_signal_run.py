"""GenerateSignalRun Task tests — real clock, real theses, stubbed SQL.

Only two collaborators are replaced:

  * the market session openers, pointed at a synthetic ``DailyClock`` through
    Backtest's OWN public session API, so as-of truncation, warmup handling and
    input fingerprints are the real thing;
  * ``persist_strategy_run``, captured instead of written.

Everything under test is production code: preflight, manifest freezing, warmup
filtering, per-signal validation, canonical ordering and the content hash.

The attack cases matter as much as the happy path — a thesis that emits a foreign
listing, a future date, a duplicate or an unquantized score must be refused
before publication, not repaired on the way in.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from nooshare_core.backtest.historical_runtime.api import (
    SOURCE_HFQ,
    CalendarCoverageError,
    open_historical_session,
    open_multi_session,
)
from nooshare_core.backtest.historical_runtime.clock import (
    DailyBarStore,
    DailyClock,
    TradingCalendar,
)
from nooshare_core.backtest.historical_runtime.models import Bar, Signal, SignalAction
from nooshare_core.backtest.historical_runtime.plugin import PLUGIN_CONTRACT_VERSION
from nooshare_core.backtest.historical_runtime.universe import Universe

from nooshare_core.strategy.contract.artifact import PluginArtifact
from nooshare_core.strategy.experiments.research_policy import (
    ST_FACT_COVERAGE_FLOOR,
    ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE,
    ST_POLICY_ID_INCLUDE_CONTROL,
)
from nooshare_core.strategy.infrastructure.feature_reader import (
    CHANGE_POINT_PRODUCT,
    FeatureRequest,
    FeatureRequestSet,
    FeatureSeries,
    FeatureSeriesSet,
)
from nooshare_core.strategy.infrastructure.signal_dataset_writer import SignalValidationError
from nooshare_core.strategy.infrastructure.st_fact_reader import (
    STFactSnapshot,
    STInterval,
)
from nooshare_core.strategy.tasks import generate_signal_run as task
from nooshare_core.strategy.tasks.generate_signal_run import (
    SignalRunPreflightError,
    SignalRunRequest,
    generate_signal_run,
    plan_signal_run,
)
from nooshare_core.strategy.theses.catalog import ThesisSpec
from nooshare_core.strategy.theses.sma.params import SmaCrossParams
from nooshare_core.strategy.theses.thesis import (
    Thesis,
    params_from_mapping,
    params_sha256,
)
from nooshare_core.strategy.universes import catalog as universe_catalog
from nooshare_core.strategy.universes.dataset import UniverseDataset
from nooshare_core.strategy.universes.membership import MembershipInterval

LISTING_A = str(uuid.UUID("6f1a2b3c-4d5e-4f60-8a7b-9c0d1e2f3a40"))
LISTING_B = str(uuid.UUID("6f1a2b3c-4d5e-4f60-8a7b-9c0d1e2f3a41"))
FOREIGN = str(uuid.UUID("00000000-0000-0000-0000-0000000000ff"))
DAYS = [date(2024, 1, d) for d in (2, 3, 4, 5, 8, 9, 10, 11)]
# Golden cross on Jan5 (index 3), death cross on Jan10 (index 6); Jan11 stays
# below but is not a *crossing* day, so it emits nothing.
CLOSES_A = [10, 10, 10, 12, 14, 12, 10, 10]
DB_URL = "postgresql://unused@127.0.0.1:1/none"


def _clock(series: dict[str, list[float]] | None = None) -> DailyClock:
    series = series or {LISTING_A: CLOSES_A}
    bars = [
        Bar(
            listing_id=listing_id,
            trade_date=DAYS[index],
            open=Decimal(str(close)),
            high=Decimal(str(close + 1)),
            low=Decimal(str(close - 1)),
            close=Decimal(str(close)),
            volume=1000,
        )
        for listing_id, closes in series.items()
        for index, close in enumerate(closes)
    ]
    return DailyClock(
        calendar=TradingCalendar(trading_days=list(DAYS)),
        bar_store=DailyBarStore(bars=bars),
        source_product="test.bars",
        calendar_source="official",
    )


def _install(
    monkeypatch,
    clock: DailyClock,
    feature_rows: list[tuple] | None = None,
    *,
    features_by_column: dict[str, list[tuple]] | None = None,
):
    """Route the Task's market/feature/persistence calls at the fixtures."""
    captured: dict = {}

    def fake_single(
        db_url, listing_id, start_date, end_date, source_product=SOURCE_HFQ,
        warmup_days=0, calendar_start=None,
    ):
        captured.setdefault("calendar_starts", []).append(calendar_start)
        return open_historical_session(
            clock, listing_id, start_date, end_date, source_product,
            warmup_days=warmup_days, calendar_start=calendar_start,
        )

    def fake_multi(
        db_url, universe, start_date, end_date, source_product=SOURCE_HFQ,
        warmup_days=0, calendar_start=None,
    ):
        captured.setdefault("calendar_starts", []).append(calendar_start)
        return open_multi_session(
            clock, universe, start_date, end_date, source_product,
            warmup_days=warmup_days, calendar_start=calendar_start,
        )

    class _FakeReader:
        def __init__(self, db_url):
            captured["reader_db_url"] = db_url

        def _rows_for(self, request):
            source = (
                features_by_column.get(request.column, [])
                if features_by_column is not None
                else (feature_rows or [])
            )
            return [
                tuple(row)
                for row in source
                if request.start_date <= row[1] <= request.end_date
                and row[0] in request.listing_ids
            ]

        def read(self, request):
            captured.setdefault("feature_requests", []).append(request)
            return FeatureSeries.from_rows(request, self._rows_for(request))

        def read_many(self, request_set):
            captured.setdefault("feature_request_sets", []).append(request_set)
            return FeatureSeriesSet(
                request_set,
                tuple(
                    FeatureSeries.from_rows(request, self._rows_for(request))
                    for request in request_set.requests
                ),
            )

    def fake_persist(
        db_url, *, record, signals, dataset, selections=(), decision_days=()
    ):
        captured["db_url"] = db_url
        captured["record"] = record
        captured["signals"] = list(signals)
        captured["selections"] = list(selections)
        captured["decision_days"] = list(decision_days)
        captured["dataset"] = dataset

    monkeypatch.setattr(task, "open_market_session", fake_single)
    monkeypatch.setattr(task, "open_multi_market_session", fake_multi)
    monkeypatch.setattr(task, "FeatureReader", _FakeReader)
    monkeypatch.setattr(task, "persist_strategy_run", fake_persist)
    return captured


def _artifact() -> PluginArtifact:
    """A dirty-tree artifact: identity resolution itself is covered elsewhere.

    ``tests/signal_generation/test_run_identity.py`` owns the VERIFIED /
    UNVERIFIED rules; these tests only need a well-formed identity so the Task
    can run, and a dirty-tree build is honestly recorded as UNVERIFIED.
    """
    return PluginArtifact(
        plugin_id="sma-cross",
        plugin_version="0.2.0",
        path=Path("unused.whl"),
        sha256="a" * 64,
        strategy_repo_commit_hash="b" * 40,
        contract_version=PLUGIN_CONTRACT_VERSION,
        tree_clean=False,
        built_at=datetime.now(UTC),
    )


def _request(**overrides) -> SignalRunRequest:
    kwargs: dict = {
        "thesis_id": "sma-cross",
        "artifact": _artifact(),
        "universe": Universe.of([LISTING_A]),
        "start_date": DAYS[0],
        "end_date": DAYS[-1],
        "db_url": DB_URL,
        "st_policy": "st-policy-v2:include-control",
        "params": {"short_window": 2, "long_window": 3},
        "strategy_run_id": "srun-task",
    }
    kwargs.update(overrides)
    return SignalRunRequest(**kwargs)


def _dataset(
    *,
    start: date = DAYS[0],
    end: date = DAYS[-1],
    listing_b_from: date | None = None,
) -> UniverseDataset:
    """A one- or two-listing dataset with an explicit join day for LISTING_B."""
    end_exclusive = end + timedelta(days=1)
    intervals = [
        MembershipInterval(
            listing_id=LISTING_A, valid_from=start, valid_to_exclusive=end_exclusive
        )
    ]
    if listing_b_from is not None:
        intervals.append(
            MembershipInterval(
                listing_id=LISTING_B,
                valid_from=listing_b_from,
                valid_to_exclusive=end_exclusive,
            )
        )
    return UniverseDataset(
        dataset_id="8ad7a4b6-8f9c-4d2a-9e1b-2c3d4e5f6a7b",
        definition=universe_catalog.A_SHARE_COMMON_STOCKS,
        start_date=start,
        end_date=end,
        intervals=tuple(intervals),
        source_fingerprints=(
            {
                "kind": "listing_source",
                "source_product": "market.listing",
                "row_count": 2,
            },
        ),
        strategy_repo_commit_hash="b" * 40,
    )


def _install_dataset_reader(monkeypatch, dataset: UniverseDataset) -> None:
    """Point the Task's Reader at one in-memory published dataset."""

    class _FakeDatasetReader:
        def __init__(self, db_url):
            self._db_url = db_url

        def get(self, dataset_id):
            assert str(dataset_id).lower() == dataset.dataset_id.lower()
            return dataset

    monkeypatch.setattr(task, "UniverseDatasetReader", _FakeDatasetReader)


def _dataset_request(dataset: UniverseDataset, **overrides) -> SignalRunRequest:
    kwargs: dict = {
        "universe": None,
        "universe_dataset_id": dataset.dataset_id,
    }
    kwargs.update(overrides)
    return _request(**kwargs)


class _RogueThesis(Thesis):
    """A thesis that breaks one rule, to prove the Task refuses it."""

    NAME = "Rogue"
    PLUGIN_ID = "rogue"
    PLUGIN_VERSION = "0.0.1"

    def __init__(self, strategy_run_id, params=None, emit=None):
        super().__init__(strategy_run_id)
        self._emit = emit

    def generate_signals(self, context):
        return self._emit(context)


def _rogue_spec(monkeypatch, emit) -> ThesisSpec:
    spec = ThesisSpec(
        plugin_id="rogue",
        name="Rogue",
        plugin_version="0.0.1",
        input_mode="market",
        produces_exits=True,
        params_type=SmaCrossParams,
        factory=lambda run_id, params: _RogueThesis(run_id, params, emit),
    )
    monkeypatch.setattr(task, "resolve", lambda _id: spec)
    return spec


class _RecordingThesis(Thesis):
    """Records each decision day's candidate set, then emits nothing."""

    NAME = "Recording"
    PLUGIN_ID = "recording"
    PLUGIN_VERSION = "0.0.1"

    def __init__(self, strategy_run_id, seen):
        super().__init__(strategy_run_id)
        self._seen = seen

    def generate_signals(self, context):
        self._seen.append((context.as_of_date, context.listing_ids))
        return []


def _recording_spec(monkeypatch, seen) -> ThesisSpec:
    spec = ThesisSpec(
        plugin_id="recording",
        name="Recording",
        plugin_version="0.0.1",
        input_mode="market",
        produces_exits=True,
        params_type=SmaCrossParams,
        factory=lambda run_id, params: _RecordingThesis(run_id, seen),
    )
    monkeypatch.setattr(task, "resolve", lambda _id: spec)
    return spec


# --- happy path ------------------------------------------------------------


def test_market_only_run_publishes_the_expected_dataset(monkeypatch):
    captured = _install(monkeypatch, _clock())
    result = generate_signal_run(_request())

    assert [(s.signal_date, s.action) for s in captured["signals"]] == [
        (DAYS[3], SignalAction.ENTRY),
        (DAYS[6], SignalAction.EXIT),
    ]
    assert result.row_count == result.signal_count == 2
    assert result.entry_count == 1 and result.exit_count == 1
    assert result.ordering == "signal_date,listing_id,action"
    assert result.content_hash == captured["dataset"].content_hash
    assert result.identity_verification == "UNVERIFIED"  # dirty-tree artifact

    record = captured["record"]
    assert record.plugin_id == "sma-cross"
    assert record.params == {"short_window": 2, "long_window": 3}
    assert record.param_schema_version == "1"
    assert record.universe_listing_ids == (LISTING_A,)
    assert record.universe_content_hash == Universe.of([LISTING_A]).content_hash()
    assert record.start_date == DAYS[0] and record.end_date == DAYS[-1]
    assert record.price_convention == "hfq"
    assert record.exit_policy is None  # SMA emits EXIT, so no policy is required
    assert [fp["kind"] for fp in record.input_fingerprints] == ["market"]
    assert record.input_fingerprints[0]["row_count"] == len(DAYS)


def test_the_report_is_json_serialisable_and_complete(monkeypatch):
    _install(monkeypatch, _clock())
    report = generate_signal_run(_request()).to_dict()
    text = json.dumps(report)  # must not raise

    for key in (
        "strategy_run_id",
        "plugin_id",
        "plugin_version",
        "params",
        "params_sha256",
        "universe",
        "input_fingerprints",
        "strategy_repo_commit_hash",
        "plugin_artifact_sha256",
        "contract_version",
        "identity_verification",
        "signal_dataset_schema_version",
        "signal_dataset_content_hash",
        "signal_dataset_row_count",
        "signal_dataset_ordering",
    ):
        assert key in report, key
    assert report["universe"]["content_hash"] == Universe.of([LISTING_A]).content_hash()
    assert report["params_sha256"] == params_sha256(
        {"short_window": 2, "long_window": 3}
    )
    assert json.loads(text)["strategy_run_id"] == "srun-task"


def test_the_same_run_id_and_params_hash_identically(monkeypatch):
    _install(monkeypatch, _clock())
    first = generate_signal_run(_request())
    _install(monkeypatch, _clock())
    second = generate_signal_run(_request())
    assert first.content_hash == second.content_hash

    _install(monkeypatch, _clock())
    other = generate_signal_run(_request(params={"short_window": 3, "long_window": 4}))
    assert other.content_hash != first.content_hash


# --- preflight -------------------------------------------------------------


def test_unknown_thesis_is_refused(monkeypatch):
    _install(monkeypatch, _clock())
    with pytest.raises(ValueError, match="unknown thesis"):
        plan_signal_run(_request(thesis_id="not-a-thesis"))


def test_unknown_parameter_is_refused_not_ignored(monkeypatch):
    _install(monkeypatch, _clock())
    with pytest.raises(ValueError, match="unknown parameter"):
        plan_signal_run(_request(params={"short_window": 2, "longg_window": 3}))


def test_inverted_window_is_refused(monkeypatch):
    _install(monkeypatch, _clock())
    with pytest.raises(SignalRunPreflightError, match="after end_date"):
        plan_signal_run(_request(start_date=DAYS[-1], end_date=DAYS[0]))


def test_entry_only_thesis_requires_an_explicit_exit_policy(monkeypatch):
    rows = [(LISTING_A, day, 3.0) for day in DAYS]
    _install(monkeypatch, _clock({LISTING_A: CLOSES_A}), rows)
    request = _request(
        thesis_id="zscore",
        params={"zscore_type": "close", "period": 20, "entry_threshold": 2.0},
    )
    with pytest.raises(SignalRunPreflightError, match="exit-policy"):
        plan_signal_run(request)

    captured = _install(monkeypatch, _clock({LISTING_A: CLOSES_A}), rows)
    result = generate_signal_run(
        SignalRunRequest(**{**request.__dict__, "exit_policy": "hold-to-end"})
    )
    assert captured["record"].exit_policy == "hold-to-end"
    assert result.plan.exit_policy == "hold-to-end"


def test_unknown_exit_policy_is_refused(monkeypatch):
    _install(monkeypatch, _clock())
    with pytest.raises(SignalRunPreflightError, match="unknown exit policy"):
        plan_signal_run(_request(exit_policy="take-profit-10%"))


def test_warmup_shortfall_is_refused(monkeypatch):
    _install(monkeypatch, _clock())
    with pytest.raises(SignalRunPreflightError, match="warmup trading days"):
        generate_signal_run(_request(start_date=DAYS[2], warmup_days=100))


def test_a_feature_read_that_returns_nothing_is_refused(monkeypatch):
    _install(monkeypatch, _clock({LISTING_A: CLOSES_A}), [])
    request = _request(
        thesis_id="zscore",
        params={"zscore_type": "close", "period": 99, "entry_threshold": 2.0},
        exit_policy="hold-to-end",
    )
    with pytest.raises(SignalRunPreflightError, match="no close_zscore rows"):
        generate_signal_run(request)


# --- features --------------------------------------------------------------


def test_feature_input_is_read_and_fingerprinted(monkeypatch):
    rows = [(LISTING_A, day, 3.0) for day in DAYS]
    captured = _install(monkeypatch, _clock({LISTING_A: CLOSES_A}), rows)
    result = generate_signal_run(
        _request(
            thesis_id="zscore",
            params={"zscore_type": "close", "period": 20, "entry_threshold": 2.0},
            exit_policy="hold-to-end",
        )
    )

    request = captured["feature_requests"][0]
    assert request.product == "indicators.listing_zscore"
    assert request.column == "close_zscore" and request.period == 20
    assert request.listing_ids == (LISTING_A,)

    kinds = [fp["kind"] for fp in result.input_fingerprints]
    assert kinds == ["market", "feature"]
    feature_fp = result.input_fingerprints[1]
    assert feature_fp["source_product"] == "indicators.listing_zscore"
    assert feature_fp["row_count"] == len(DAYS)
    assert feature_fp["date_range"] == [DAYS[0].isoformat(), DAYS[-1].isoformat()]
    assert result.entry_count == len(DAYS) and result.exit_count == 0


# --- warmup ----------------------------------------------------------------


def test_warmup_drives_state_but_is_not_published(monkeypatch):
    """A stateful thesis behaves differently with warmup — and publishes none of it.

    ZScore Top-N with cooldown 2 over a listing that is above threshold every
    day: without warmup it is selected on Jan4 and Jan9; with two warmup days it
    is selected on Jan2 (driven, dropped) and then published on Jan5 and Jan10.

    The parameters isolate the cooldown behaviour this test is about: the
    Phase 9-11 confirmation window and holding period are set to their minimum
    so that the first observation qualifies and a dropped member can exit the
    next trading day.
    """
    rows = [(LISTING_A, day, 3.0) for day in DAYS]
    params = {
        "zscore_type": "close",
        "period": 20,
        "entry_threshold": 2.0,
        "top_n": 1,
        "cooldown_days": 2,
        "stop_loss_pct": None,
        "max_positions": 1,
        "hold_days": 1,
        "verification_window_days": 1,
    }
    base = {
        "thesis_id": "zscore-topn",
        "params": params,
        "start_date": DAYS[2],
        "exit_policy": "hold-to-end",
    }

    plain_captured = _install(monkeypatch, _clock({LISTING_A: CLOSES_A}), rows)
    plain = generate_signal_run(_request(**base))
    plain_days = [signal.signal_date for signal in plain_captured["signals"]]

    warm_captured = _install(monkeypatch, _clock({LISTING_A: CLOSES_A}), rows)
    warmed = generate_signal_run(_request(**base, warmup_days=2))
    warmed_days = [signal.signal_date for signal in warm_captured["signals"]]

    # Jan4 is the first published ENTRY; Jan9 is a retained target member, so
    # it appears in the selection snapshot but emits no second ENTRY event.
    assert plain_days == [DAYS[2]]
    assert warmed_days == [DAYS[3]]  # warmup cooldown delays the first selection
    assert [row.signal_date for row in plain_captured["selections"]] == DAYS[2:8]
    assert [row.signal_date for row in warm_captured["selections"]] == DAYS[3:8]
    assert plain.first_signal_date == DAYS[2]
    assert warmed.first_signal_date == DAYS[3]
    assert warmed.content_hash != plain.content_hash
    # every published signal is inside the output window
    assert all(day >= DAYS[2] for day in warmed_days)
    assert warmed.plan.warmup_days == 2
    # the thesis state that produced it is part of the run evidence
    assert warmed.thesis_state == {LISTING_A: DAYS[3].isoformat()}


def test_non_trading_output_start_keeps_warmup_and_resets_published_state(monkeypatch):
    """A Saturday start uses prior trading sessions for warmup and the next
    market session as the first published decision day.
    """
    rows = [(LISTING_A, day, 3.0) for day in DAYS]
    captured = _install(monkeypatch, _clock({LISTING_A: CLOSES_A}), rows)
    saturday = date(2024, 1, 6)
    result = generate_signal_run(
        _request(
            thesis_id="zscore-topn",
            # Explicit isolation values for the same reason as the warmup test
            # above: this test verifies warmup and cooldown only.
            params={
                "zscore_type": "close",
                "period": 20,
                "entry_threshold": 2.0,
                "top_n": 1,
                "cooldown_days": 2,
                "stop_loss_pct": None,
                "max_positions": 1,
                "hold_days": 1,
                "verification_window_days": 1,
            },
            start_date=saturday,
            end_date=DAYS[-1],
            warmup_days=1,
        )
    )

    # Friday Jan 5 is the one requested warmup session. Monday Jan 8 starts
    # publication; the warmup target must not survive as a published selection.
    assert result.plan.start_date == saturday
    assert captured["record"].start_date == saturday
    assert captured["decision_days"] == DAYS[4:]
    assert [row.signal_date for row in captured["selections"]] == DAYS[6:]
    # The Friday warmup ENTRY is discarded. Cooldown still applies, so the
    # first published ENTRY is Wednesday Jan 10, not Monday Jan 8.
    assert [signal.signal_date for signal in captured["signals"]] == [DAYS[6]]
    assert result.first_signal_date == DAYS[6]
    assert result.plan.warmup_days == 1


def test_cpo_task_run_binds_stage_evidence_and_published_boundary(monkeypatch):
    """The real GenerateSignalRun loop resolves the deferred no-arg boundary.

    Warmup advances the Z -> Activity state; the first published decision day
    records the explicit boundary before processing that day, and every event
    carries the run identity frozen at preflight.
    """
    days = DAYS
    feature_rows = {
        "close_zscore": [
            (LISTING_A, day, 2.5 if index == 1 else 0.0)
            for index, day in enumerate(days)
        ],
        "turnover_log_robust_z": [
            (LISTING_A, day, 10.0 if index == 2 else 0.0)
            for index, day in enumerate(days)
        ],
        "residual_return_robust_z": [
            (LISTING_A, day, 10.0 if index == 3 else 0.0)
            for index, day in enumerate(days)
        ],
    }
    captured = _install(
        monkeypatch,
        _clock(),
        features_by_column=feature_rows,
    )
    result = generate_signal_run(
        _request(
            thesis_id="zscore-activity-price",
            params={"arm": "ZAP"},
            exit_policy="hold-to-end",
            start_date=DAYS[2],
            end_date=DAYS[-1],
            warmup_days=2,
            strategy_run_id="srun-cpo-task",
            feature_producer_run_id="00000000-0000-4000-8000-000000000123",
            feature_version="cpo-feature-v1",
            feature_source_fingerprint="a" * 64,
        )
    )

    evidence = result.thesis_state["event_evidence"]
    assert evidence["schema_version"] == "cpo-event-evidence-v1"
    assert evidence["strategy_run_id"] == "srun-cpo-task"
    assert evidence["cohort_window"] == {
        "start_date": DAYS[2].isoformat(),
        "end_date": DAYS[-1].isoformat(),
    }
    assert evidence["driven_window"] == {
        "start_date": DAYS[0].isoformat(),
        "end_date": DAYS[-1].isoformat(),
    }
    assert evidence["warmup_days"] == 2
    assert evidence["published_window_start_date"] == DAYS[2].isoformat()
    assert evidence["boundary"]["begun"] is True
    assert evidence["boundary"]["published_start_date"] == DAYS[2].isoformat()
    assert evidence["boundary"]["warmup_end_date"] == DAYS[1].isoformat()
    assert evidence["boundary"]["open_chain_count"] == 1

    boundary_records = [
        record
        for record in evidence["event_records"]
        if record["event_type"] == "PUBLISHED_WINDOW_BOUNDARY"
    ]
    assert len(boundary_records) == 1
    assert boundary_records[0]["event_date"] == DAYS[2].isoformat()
    assert boundary_records[0]["window"] == "published"
    assert boundary_records[0]["details"]["warmup_end_date"] == DAYS[1].isoformat()
    assert boundary_records[0]["details"]["open_chain_count"] == 1
    assert boundary_records[0]["details"]["open_chains"][0]["listing_id"] == LISTING_A

    assert len(evidence["events"]) == 1
    chain = evidence["events"][0]
    assert chain["opened_window"] == "warmup"
    assert chain["terminal_window"] == "published"
    assert chain["crossed_published_boundary"] is True
    assert chain["terminal_status"] == "PRICE_CONFIRMED"
    assert chain["signal_emitted"] is True
    assert chain["signal_stage"] == "PRICE_CONFIRMATION"
    assert chain["signal_date"] == DAYS[3].isoformat()
    assert [signal.signal_date for signal in captured["signals"]] == [DAYS[3]]

    record_state = captured["record"].result_summary["thesis_state"]
    assert record_state["event_evidence"] == evidence
    assert evidence["event_evidence_sha256"] == evidence["canonical_evidence_sha256"]
    assert [record["kind"] for record in evidence["input_fingerprints"]] == [
        "market",
        "feature",
        "feature",
        "feature",
    ]


# --- attack cases ----------------------------------------------------------


def test_a_signal_for_a_foreign_listing_is_refused(monkeypatch):
    captured = _install(monkeypatch, _clock())
    _rogue_spec(
        monkeypatch,
        lambda ctx: [
            Signal("srun-task", FOREIGN, ctx.as_of_date, SignalAction.ENTRY)
        ],
    )
    with pytest.raises(SignalValidationError, match="not in the run universe"):
        generate_signal_run(_request(thesis_id="rogue"))
    assert "record" not in captured  # nothing was published


def test_a_future_dated_signal_is_refused(monkeypatch):
    _install(monkeypatch, _clock())

    def emit(ctx):
        from datetime import timedelta

        return [
            Signal(
                "srun-task",
                LISTING_A,
                ctx.as_of_date + timedelta(days=1),
                SignalAction.ENTRY,
            )
        ]

    _rogue_spec(monkeypatch, emit)
    with pytest.raises(SignalRunPreflightError, match="dated a signal"):
        generate_signal_run(_request(thesis_id="rogue"))


def test_a_duplicate_signal_is_refused(monkeypatch):
    _install(monkeypatch, _clock())
    _rogue_spec(
        monkeypatch,
        lambda ctx: [
            Signal("srun-task", LISTING_A, ctx.as_of_date, SignalAction.ENTRY),
            Signal("srun-task", LISTING_A, ctx.as_of_date, SignalAction.ENTRY),
        ],
    )
    with pytest.raises(SignalValidationError, match="duplicate signal"):
        generate_signal_run(_request(thesis_id="rogue"))


def test_an_unquantized_score_is_refused(monkeypatch):
    _install(monkeypatch, _clock())
    _rogue_spec(
        monkeypatch,
        lambda ctx: [
            Signal(
                "srun-task",
                LISTING_A,
                ctx.as_of_date,
                SignalAction.ENTRY,
                score=1.0 / 3.0,  # not representable at NUMERIC(20,8)
            )
        ],
    )
    with pytest.raises(SignalValidationError, match="not quantized"):
        generate_signal_run(_request(thesis_id="rogue"))


def test_a_signal_from_another_run_is_refused(monkeypatch):
    _install(monkeypatch, _clock())
    _rogue_spec(
        monkeypatch,
        lambda ctx: [
            Signal("srun-someone-else", LISTING_A, ctx.as_of_date, SignalAction.ENTRY)
        ],
    )
    with pytest.raises(SignalValidationError, match="belongs to run"):
        generate_signal_run(_request(thesis_id="rogue"))


# --- explicit ST research policy ------------------------------------------


def test_missing_or_unknown_st_policy_is_refused_at_preflight(monkeypatch):
    captured = _install(monkeypatch, _clock())
    with pytest.raises(SignalRunPreflightError, match="explicit ST research policy"):
        plan_signal_run(_request(st_policy=None))
    with pytest.raises(SignalRunPreflightError, match="unknown ST research policy"):
        plan_signal_run(_request(st_policy="st-policy-v2:exclude"))
    assert captured == {}


def test_include_control_policy_is_frozen_without_reading_st_facts(monkeypatch):
    captured = _install(monkeypatch, _clock())

    def fail_reader(_db_url):
        pytest.fail("include-control must not read ST facts")

    monkeypatch.setattr(task, "STFactReader", fail_reader)
    result = generate_signal_run(
        _request(st_policy=ST_POLICY_ID_INCLUDE_CONTROL)
    )
    policy = result.plan.research_policy
    assert policy["policy"]["policy_id"] == ST_POLICY_ID_INCLUDE_CONTROL
    assert policy["policy"]["st"]["excludes_st"] is False
    assert len(policy["policy_sha256"]) == 64
    assert result.to_dict()["research_policy"] == policy
    assert captured["record"].result_summary["research_policy"] == policy
    assert [fp["kind"] for fp in result.input_fingerprints] == ["market"]


def test_exclude_policy_fails_closed_before_coverage_floor(monkeypatch):
    captured = _install(monkeypatch, _clock())
    with pytest.raises(SignalRunPreflightError, match="NOT COVERED"):
        plan_signal_run(
            _request(
                st_policy=ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE,
                start_date=date(2019, 12, 31),
            )
        )
    assert captured == {}
    assert ST_FACT_COVERAGE_FLOOR == date(2020, 1, 2)


def test_exclude_policy_drops_st_listing_on_the_signal_date_only(monkeypatch):
    seen_excluded: list[tuple[date, tuple[str, ...]]] = []
    _install(
        monkeypatch,
        _clock({LISTING_A: CLOSES_A, LISTING_B: CLOSES_A}),
    )
    _recording_spec(monkeypatch, seen_excluded)
    policy = task.parse_st_policy(ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE)

    class _FakeSTFactReader:
        def __init__(self, db_url):
            self._db_url = db_url

        def read(self, policy_arg, listing_ids, start_date, end_date):
            assert policy_arg == policy
            assert tuple(listing_ids) == tuple(sorted((LISTING_A, LISTING_B)))
            return STFactSnapshot(
                policy=policy_arg,
                listing_ids=tuple(listing_ids),
                start_date=start_date,
                end_date=end_date,
                intervals=(
                    STInterval(
                        listing_id=LISTING_B,
                        effective_from=DAYS[2],
                        effective_to=DAYS[3],
                    ),
                ),
            )

    monkeypatch.setattr(task, "STFactReader", _FakeSTFactReader)
    result = generate_signal_run(
        _request(
            thesis_id="recording",
            params={"short_window": 2, "long_window": 3},
            universe=Universe.of([LISTING_A, LISTING_B]),
            st_policy=ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE,
        )
    )

    assert seen_excluded == [
        (DAYS[0], (LISTING_A, LISTING_B)),
        (DAYS[1], (LISTING_A, LISTING_B)),
        (DAYS[2], (LISTING_A,)),
        (DAYS[3], (LISTING_A,)),
        (DAYS[4], (LISTING_A, LISTING_B)),
        (DAYS[5], (LISTING_A, LISTING_B)),
        (DAYS[6], (LISTING_A, LISTING_B)),
        (DAYS[7], (LISTING_A, LISTING_B)),
    ]
    kinds = [fp["kind"] for fp in result.input_fingerprints]
    assert kinds == ["market", "risk_status_facts"]
    fact_fp = result.input_fingerprints[1]
    assert fact_fp["source_product"] == "market.listing_risk_status"
    assert fact_fp["row_count"] == 1
    assert result.plan.research_policy["policy"]["policy_id"] == (
        ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE
    )
    assert result.plan.research_policy["policy"]["st"]["excludes_st"] is True


# --- dry run ---------------------------------------------------------------


def test_dry_run_freezes_the_manifest_and_writes_nothing(monkeypatch):
    captured = _install(monkeypatch, _clock())
    plan = plan_signal_run(_request())

    assert captured == {}  # no session opened, no feature read, no persistence
    assert plan.strategy_run_id == "srun-task"
    assert plan.thesis["plugin_id"] == "sma-cross"
    assert plan.params == {"short_window": 2, "long_window": 3}
    assert plan.universe_content_hash == Universe.of([LISTING_A]).content_hash()
    assert plan.feature_request is None

    report = json.loads(json.dumps(plan.to_dict()))
    assert report["dry_run"] is True and report["persisted"] is False


def test_dry_run_of_a_feature_thesis_declares_the_feature_request(monkeypatch):
    _install(monkeypatch, _clock({LISTING_A: CLOSES_A}))
    plan = plan_signal_run(
        _request(
            thesis_id="zscore-topn",
            params={"zscore_type": "volume", "period": 5, "entry_threshold": 1.5, "top_n": 3},
            exit_policy="signal-exits",
        )
    )
    assert plan.feature_request == {
        "product": "indicators.listing_zscore",
        "column": "volume_zscore",
        "period": 5,
        "listing_count": 1,
        "start_date": DAYS[0].isoformat(),
        "end_date": DAYS[-1].isoformat(),
    }


def test_multi_listing_universe_uses_the_cross_section_session(monkeypatch):
    clock = _clock({LISTING_A: CLOSES_A, LISTING_B: CLOSES_A})
    captured = _install(monkeypatch, clock)
    result = generate_signal_run(
        _request(universe=Universe.of([LISTING_A, LISTING_B]), strategy_run_id="srun-multi")
    )
    assert set(result.listing_ids) == {LISTING_A, LISTING_B}
    assert result.row_count == 4  # the same 2 signals per listing
    assert captured["record"].universe_content_hash == (
        Universe.of([LISTING_A, LISTING_B]).content_hash()
    )
    assert captured["record"].input_fingerprints[0]["listing_id"].startswith("universe[2]")


# --- UniverseDataset mode --------------------------------------------------


def test_exactly_one_universe_input_is_required(monkeypatch):
    _install(monkeypatch, _clock())
    with pytest.raises(SignalRunPreflightError, match="exactly one Universe input"):
        plan_signal_run(_request(universe=None))

    dataset = _dataset()
    with pytest.raises(SignalRunPreflightError, match="exactly one Universe input"):
        plan_signal_run(
            _request(
                universe=Universe.of([LISTING_A]),
                universe_dataset_id=dataset.dataset_id,
            )
        )


def test_dataset_dry_run_freezes_identity_without_claiming_warmup_was_checked(monkeypatch):
    dataset = _dataset()
    _install(monkeypatch, _clock())
    _install_dataset_reader(monkeypatch, dataset)

    plan = plan_signal_run(
        _dataset_request(
            dataset,
            start_date=DAYS[2],
            warmup_days=2,
        )
    )

    assert plan.universe_source == "universe_dataset"
    assert plan.universe_dataset_id == dataset.dataset_id
    assert plan.universe_listing_ids == dataset.all_listing_ids
    assert plan.universe_content_hash == dataset.membership_content_hash()
    assert plan.universe_manifest["definition_id"] == "a-share-common-stocks"
    assert plan.universe_manifest["definition_version"] == "1"
    assert plan.universe_manifest["membership_content_hash"] == (
        dataset.membership_content_hash()
    )
    assert plan.universe_manifest["source_fingerprints"]

    report = plan.to_dict()
    assert report["universe"]["universe_dataset_id"] == dataset.dataset_id
    assert report["universe_coverage"]["warmup_coverage_checked"] is False
    assert report["universe_coverage"]["coverage_start_date"] == DAYS[0].isoformat()
    assert "warmup_coverage_note" in report["universe_coverage"]


def test_dataset_run_freezes_the_identity_on_the_record_and_report(monkeypatch):
    dataset = _dataset()
    captured = _install(monkeypatch, _clock())
    _install_dataset_reader(monkeypatch, dataset)

    result = generate_signal_run(_dataset_request(dataset))
    record = captured["record"]

    assert record.universe_dataset_id == dataset.dataset_id
    assert record.universe_listing_ids == (LISTING_A,)
    assert record.universe_content_hash == dataset.membership_content_hash()
    assert record.universe_manifest["source"] == "universe_dataset"
    assert record.universe_manifest["date_range"] == [
        DAYS[0].isoformat(),
        DAYS[-1].isoformat(),
    ]
    assert record.universe_manifest["listing_ids"] == [LISTING_A]
    assert record.universe_manifest["source_fingerprints"] == [
        {
            "kind": "listing_source",
            "source_product": "market.listing",
            "row_count": 2,
        }
    ]

    assert result.universe_coverage["warmup_coverage_checked"] is True
    assert result.universe_coverage["driven_start_date"] == DAYS[0].isoformat()
    assert result.universe_coverage["driven_end_date"] == DAYS[-1].isoformat()
    report = result.to_dict()
    assert report["universe_dataset_id"] == dataset.dataset_id
    assert report["universe"]["membership_content_hash"] == (
        dataset.membership_content_hash()
    )
    assert json.loads(json.dumps(report))["universe_source"] == "universe_dataset"


def test_dataset_mode_reads_features_for_the_union_over_the_driven_window(monkeypatch):
    dataset = _dataset(listing_b_from=DAYS[3])
    rows = [
        (listing_id, day, 3.0)
        for listing_id in (LISTING_A, LISTING_B)
        for day in DAYS
    ]
    captured = _install(monkeypatch, _clock({LISTING_A: CLOSES_A, LISTING_B: CLOSES_A}), rows)
    _install_dataset_reader(monkeypatch, dataset)

    generate_signal_run(
        _dataset_request(
            dataset,
            thesis_id="zscore",
            params={"zscore_type": "close", "period": 20, "entry_threshold": 2.0},
            exit_policy="hold-to-end",
            start_date=DAYS[2],
            warmup_days=2,
        )
    )

    request = captured["feature_requests"][0]
    assert request.listing_ids == (LISTING_A, LISTING_B)
    assert request.start_date == DAYS[0]
    assert request.end_date == DAYS[-1]


def test_membership_restricts_every_decision_day_including_warmup(monkeypatch):
    dataset = _dataset(listing_b_from=DAYS[3])
    seen: list[tuple[date, tuple[str, ...]]] = []
    _install(monkeypatch, _clock({LISTING_A: CLOSES_A, LISTING_B: CLOSES_A}))
    _install_dataset_reader(monkeypatch, dataset)
    _recording_spec(monkeypatch, seen)

    generate_signal_run(
        _dataset_request(
            dataset,
            thesis_id="recording",
            params={"short_window": 2, "long_window": 3},
            start_date=DAYS[2],
            warmup_days=2,
        )
    )

    assert [day for day, _ in seen[:3]] == DAYS[:3]
    assert [members for _, members in seen[:3]] == [
        (LISTING_A,),
        (LISTING_A,),
        (LISTING_A,),
    ]
    # LISTING_B joins on Jan5: it is absent before, present from that day on.
    assert seen[3] == (DAYS[3], (LISTING_A, LISTING_B))
    assert all(LISTING_B in members for _, members in seen[3:])
    assert all(LISTING_B not in members for _, members in seen[:3])


def test_a_dataset_that_does_not_cover_warmup_is_refused_before_features(monkeypatch):
    dataset = _dataset(start=DAYS[2])
    captured = _install(monkeypatch, _clock())
    _install_dataset_reader(monkeypatch, dataset)

    with pytest.raises(SignalRunPreflightError, match="does not contain the driven window"):
        generate_signal_run(
            _dataset_request(dataset, start_date=DAYS[2], warmup_days=1)
        )

    assert captured.get("feature_requests") is None
    assert "record" not in captured


def test_a_dataset_that_does_not_cover_the_output_window_is_refused_at_plan(monkeypatch):
    dataset = _dataset(end=DAYS[3])
    _install(monkeypatch, _clock())
    _install_dataset_reader(monkeypatch, dataset)

    with pytest.raises(SignalRunPreflightError, match="does not contain the requested window"):
        plan_signal_run(_dataset_request(dataset))


def test_a_signal_on_a_non_member_day_is_refused_for_the_whole_batch(monkeypatch):
    dataset = _dataset(listing_b_from=DAYS[3])
    captured = _install(monkeypatch, _clock({LISTING_A: CLOSES_A, LISTING_B: CLOSES_A}))
    _install_dataset_reader(monkeypatch, dataset)
    _rogue_spec(
        monkeypatch,
        lambda ctx: [
            Signal("srun-task", LISTING_A, ctx.as_of_date, SignalAction.ENTRY),
            Signal("srun-task", LISTING_B, ctx.as_of_date, SignalAction.ENTRY),
        ],
    )

    with pytest.raises(SignalValidationError, match="not a member of the universe on"):
        generate_signal_run(
            _dataset_request(
                dataset,
                thesis_id="rogue",
                start_date=DAYS[2],
            )
        )
    assert "record" not in captured


def _stub_experiment(monkeypatch, research_scope=None):
    """Stub the Experiment read the variant-bound preflight performs for R2.1.

    ``research_scope`` defaults to a legacy free-form scope, which keeps the
    run identity-incomplete exactly as before the ResearchPlan contract existed.
    """
    from nooshare_core.strategy.experiments.definitions import ExperimentDefinition

    experiment = ExperimentDefinition(
        experiment_id="exp-unit-experiment",
        experiment_key="unit-experiment",
        name="Unit Experiment",
        research_question="q",
        hypothesis="h",
        definition_version="1",
        created_source="unit-test",
        research_scope={"window": "2024"} if research_scope is None else research_scope,
    )
    monkeypatch.setattr(task, "get_experiment", lambda db_url, experiment_id: experiment)
    return experiment


def _variant_definition():
    """A catalog-valid immutable Top-N Variant without requiring PostgreSQL."""
    from nooshare_core.strategy.theses import catalog

    plugin = catalog.resolve("zscore-topn")
    typed_params = params_from_mapping(
        plugin.params_type,
        {
            "zscore_type": "close",
            "period": 20,
            "entry_threshold": 2.0,
            "top_n": 10,
            "cooldown_days": 21,
            "stop_loss_pct": None,
        },
    )
    params = typed_params.canonical()
    return SimpleNamespace(
        experiment_id="exp-unit-variant",
        variant_id="var-unit-variant",
        plugin_id=plugin.plugin_id,
        plugin_version=plugin.plugin_version,
        param_schema_version=typed_params.schema_version,
        params=params,
        params_sha256=params_sha256(params),
    )


def test_variant_bound_preflight_uses_catalogued_plugin_and_frozen_parameters(monkeypatch):
    captured = _install(monkeypatch, _clock())
    variant = _variant_definition()
    monkeypatch.setattr(task, "get_experiment_variant", lambda db_url, variant_id: variant)
    _stub_experiment(monkeypatch)
    dataset = _dataset()
    _install_dataset_reader(monkeypatch, dataset)

    request = _dataset_request(
        dataset,
        thesis_id=None,
        variant_id=variant.variant_id,
        params={},
    )
    plan = plan_signal_run(request)

    assert captured == {}  # no market session, features, or write during preflight
    # A legacy free-form scope yields no plan and an explicit incompleteness verdict.
    assert plan.research_plan is None
    assert plan.research_plan_sha256 is None
    assert plan.identity_completeness == "INCOMPLETE_LEGACY_RESEARCH_SCOPE"
    assert plan.experiment_id == variant.experiment_id
    assert plan.variant_id == variant.variant_id
    assert plan.universe_dataset_id == dataset.dataset_id
    assert plan.thesis["plugin_id"] == variant.plugin_id
    assert plan.thesis["plugin_version"] == variant.plugin_version
    assert plan.params == variant.params
    assert plan.params_sha256 == variant.params_sha256


def test_variant_bound_preflight_rejects_the_legacy_static_universe(monkeypatch):
    captured = _install(monkeypatch, _clock())
    variant = _variant_definition()
    monkeypatch.setattr(task, "get_experiment_variant", lambda db_url, variant_id: variant)

    with pytest.raises(
        SignalRunPreflightError, match="require a published UniverseDataset"
    ):
        plan_signal_run(
            _request(
                thesis_id=None,
                variant_id=variant.variant_id,
                params={},
            )
        )

    assert captured == {}  # refused before any session, read, or write


def test_variant_bound_preflight_rejects_parameter_overrides_before_variant_read(monkeypatch):
    _install(monkeypatch, _clock())
    monkeypatch.setattr(
        task,
        "get_experiment_variant",
        lambda *_: pytest.fail("the Variant reader must not be opened for an invalid override"),
    )
    with pytest.raises(SignalRunPreflightError, match="overrides are not allowed"):
        plan_signal_run(
            _request(
                thesis_id=None,
                variant_id="var-unit-variant",
                params={"top_n": 5},
            )
        )


def test_variant_bound_preflight_rejects_a_conflicting_thesis_id(monkeypatch):
    _install(monkeypatch, _clock())
    variant = _variant_definition()
    monkeypatch.setattr(task, "get_experiment_variant", lambda *_: variant)
    _stub_experiment(monkeypatch)
    with pytest.raises(SignalRunPreflightError, match="does not match Variant Plugin"):
        plan_signal_run(
            _request(
                thesis_id="sma-cross",
                variant_id=variant.variant_id,
                params={},
            )
        )



# --- historical state: calendar coverage requirement -------------------------


ZSCORE_PARAMS = {
    "zscore_type": "close",
    "period": 20,
    "entry_threshold": 2.0,
    "top_n": 1,
    "cooldown_days": 2,
    "stop_loss_pct": None,
    "max_positions": 1,
    "hold_days": 1,
    "verification_window_days": 1,
}


def _zscore_history(history_day: date, last_entry_day: date):
    return SimpleNamespace(
        strategy_run_id="srun-history",
        plugin_id="zscore-topn",
        params=dict(ZSCORE_PARAMS),
        content_hash="f" * 64,
        last_decision_day=history_day,
        cooldown_state=lambda: {
            "last_entry": {LISTING_A: last_entry_day.isoformat()},
            "previous_selection": [LISTING_A],
        },
    )


def test_restored_state_declares_calendar_start_to_the_session(monkeypatch):
    rows = [(LISTING_A, day, 3.0) for day in DAYS]
    captured = _install(monkeypatch, _clock({LISTING_A: CLOSES_A}), rows)
    history = _zscore_history(DAYS[1], DAYS[0])
    monkeypatch.setattr(task, "load_history_signal_dataset", lambda *_: history)
    result = generate_signal_run(
        _request(
            thesis_id="zscore-topn",
            params=dict(ZSCORE_PARAMS),
            start_date=DAYS[2],
            exit_policy="hold-to-end",
            historical_signal_run_id="srun-history",
        )
    )
    # The oldest restored last ENTRY is forwarded as the calendar requirement.
    assert captured["calendar_starts"] == [DAYS[0]]
    assert result.plan.historical_signal_run_id == "srun-history"
    kinds = [fp["kind"] for fp in captured["record"].input_fingerprints]
    assert kinds == ["market", "calendar", "feature"]
    calendar = captured["record"].input_fingerprints[1]
    assert calendar["requested_calendar_start"] == DAYS[0].isoformat()
    assert calendar["calendar_start_date"] == DAYS[0].isoformat()
    assert calendar["calendar_end_date"] == DAYS[-1].isoformat()
    assert calendar["market_data_start_date"] == DAYS[2].isoformat()
    assert calendar["calendar_source"] == "official"
    assert calendar["calendar_requirement_met"] is True


def test_calendar_coverage_failure_is_a_preflight_error(monkeypatch):
    _install(monkeypatch, _clock())

    def refuse(*_args, **_kwargs):
        raise CalendarCoverageError(
            "official trading calendar coverage starts at 2024-01-02, after the "
            "requested calendar start 2023-12-01"
        )

    monkeypatch.setattr(task, "open_market_session", refuse)
    with pytest.raises(SignalRunPreflightError, match="trading calendar coverage"):
        generate_signal_run(_request())


def test_restored_state_without_calendar_requirement_is_refused(monkeypatch):
    rows = [(LISTING_A, day, 3.0) for day in DAYS]
    _install(monkeypatch, _clock({LISTING_A: CLOSES_A}), rows)
    history = _zscore_history(DAYS[1], DAYS[0])
    monkeypatch.setattr(task, "load_history_signal_dataset", lambda *_: history)
    from nooshare_core.strategy.theses.zscore_topn.thesis import ZScoreTopNThesis

    monkeypatch.delattr(ZScoreTopNThesis, "calendar_coverage_start")
    with pytest.raises(SignalRunPreflightError, match="calendar_coverage_start"):
        generate_signal_run(
            _request(
                thesis_id="zscore-topn",
                params=dict(ZSCORE_PARAMS),
                start_date=DAYS[2],
                exit_policy="hold-to-end",
                historical_signal_run_id="srun-history",
            )
        )


def test_cpo_feature_run_identity_is_required_and_frozen_outside_variant_params():
    request = _request(
        feature_producer_run_id=None,
        feature_version=None,
        feature_source_fingerprint=None,
    )
    feature_request = FeatureRequest(
        product=CHANGE_POINT_PRODUCT,
        column="turnover_log_robust_z",
        listing_ids=(LISTING_A,),
        start_date=DAYS[0],
        end_date=DAYS[-1],
        period=None,
    )
    request_set = FeatureRequestSet((feature_request,))

    with pytest.raises(SignalRunPreflightError, match="requires feature_producer_run_id"):
        task._bind_cpo_feature_identity(request_set, request)

    bound = task._bind_cpo_feature_identity(
        request_set,
        _request(
            feature_producer_run_id="00000000-0000-4000-8000-000000000123",
            feature_version="cpo-feature-v1",
            feature_source_fingerprint="d" * 64,
        ),
    )
    assert bound.requests[0].producer_run_id == "00000000-0000-4000-8000-000000000123"
    assert bound.requests[0].feature_version == "cpo-feature-v1"
    assert bound.requests[0].source_fingerprint == "d" * 64
    assert bound.canonical()["requests"][0]["feature_version"] == "cpo-feature-v1"


def test_cpo_source_identity_is_rejected_for_non_cpo_run():
    request_set = FeatureRequestSet((
        FeatureRequest(
            product="indicators.listing_zscore",
            column="close_zscore",
            listing_ids=(LISTING_A,),
            start_date=DAYS[0],
            end_date=DAYS[-1],
            period=20,
        ),
    ))
    with pytest.raises(SignalRunPreflightError, match="does not request the CPO product"):
        task._bind_cpo_feature_identity(
            request_set,
            _request(
                feature_producer_run_id="00000000-0000-4000-8000-000000000123",
                feature_version="cpo-feature-v1",
                feature_source_fingerprint="d" * 64,
            ),
        )
