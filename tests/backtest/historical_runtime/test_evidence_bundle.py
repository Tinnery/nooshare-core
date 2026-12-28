"""Run Input Evidence Bundle (B4): content is frozen, verified and recoverable.

Acceptance from the construction plan (B4): "in a test where the current market
data values are revised, the Run can still recover its original inputs from its
frozen evidence; if it cannot, the replay level must honestly show LIMITED".
"""

from __future__ import annotations

import base64
import gzip
import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import pytest

from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.historical_runtime.clock import DailyBarStore, DailyClock, TradingCalendar
from nooshare_core.backtest.historical_runtime.evidence_bundle import (
    BUNDLE_SCHEMA_VERSION,
    ENCODING_JSON,
    ENCODING_JSON_GZIP_BASE64,
    REQUIRED_FOR_FULL,
    EvidenceItem,
    EvidenceItemName,
    InputEvidenceBundle,
    build_run_evidence_bundle,
    canonical_json,
    canonicalize,
    content_digest,
)
from nooshare_core.backtest.historical_runtime.kernel_execution import (
    FixedSharesAllocation,
    KernelExecutionConfig,
    ListingIdentity,
)
from nooshare_core.backtest.historical_runtime.manifest import (
    Replayability,
    RunManifest,
    result_content_hash,
)
from nooshare_core.backtest.historical_runtime.market_loader import SOURCE_HFQ, SOURCE_RAW
from nooshare_core.backtest.historical_runtime.models import Bar, Signal, SignalAction, StrategyRunRef
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from nooshare_core.backtest.historical_runtime.universe import Universe
from tests.backtest.builders.b0_market_inputs import (
    B0_END,
    B0_LISTING,
    B0_START,
    DualSeriesFixture,
    build_dual_series_fixture,
)
from tests.backtest.builders.trusted_clock_factory import seal_test_clock
from tests.backtest.builders.validated_test_runners import FixtureCanonicalPortfolioRunner

JAN02, JAN03, JAN05, JAN08 = (
    date(2024, 1, 2),
    date(2024, 1, 3),
    date(2024, 1, 5),
    date(2024, 1, 8),
)


# --- item mechanics -----------------------------------------------------------


def test_canonicalize_is_lossless_and_deterministic() -> None:
    value = {
        "d": Decimal("11.000000"),
        "date": JAN02,
        "nested": ({"b": 1, "a": [1, 2]},),
        "enum": SignalAction.EXIT,
        "bytes": b"\x00\xff",
    }
    text = canonical_json(value)
    assert text == canonical_json(value)
    assert json.loads(text) == {
        "d": "11.000000",
        "date": "2024-01-02",
        "nested": [{"a": [1, 2], "b": 1}],
        "enum": "EXIT",
        "bytes": {"$bytes_hex": "00ff"},
    }


def test_embedded_item_verifies_and_decodes() -> None:
    item = EvidenceItem.embed(
        EvidenceItemName.CALENDAR, source_ref="official", schema_version="cal/1",
        rows=[{"trade_date": "2024-01-02"}], date_range=(JAN02, JAN02),
    )
    assert item.recoverable
    assert item.encoding == ENCODING_JSON
    assert item.row_count == 1
    assert item.decode() == [{"trade_date": "2024-01-02"}]
    assert item.to_dict()["date_range"] == ["2024-01-02", "2024-01-02"]
    again = EvidenceItem.from_dict(item.to_dict())
    assert again == item and again.recoverable


def test_large_content_is_gzipped_and_still_verifies() -> None:
    rows = [{"i": i, "v": "x" * 200} for i in range(1000)]
    item = EvidenceItem.embed(
        EvidenceItemName.EXECUTION_BARS, source_ref="raw", schema_version="raw/1", rows=rows,
    )
    assert item.encoding == ENCODING_JSON_GZIP_BASE64
    assert item.recoverable
    assert item.decode() == rows
    # The digest is over the canonical text, not the compressed transport form.
    assert item.content_sha256 == content_digest(canonical_json(rows))
    assert gzip.decompress(base64.b64decode(item.content)) == canonical_json(rows).encode()


def test_reference_only_item_is_not_replay_evidence() -> None:
    item = EvidenceItem.reference_only(
        EvidenceItemName.PLUGIN_ARTIFACT, source_ref="x.whl",
        schema_version="3", content_sha256="a" * 64,
    )
    assert item.content is None
    assert item.verify() is False
    assert item.recoverable is False
    with pytest.raises(ValueError, match="reference-only"):
        item.decode()


def test_tampered_content_fails_verification() -> None:
    item = EvidenceItem.embed(
        EvidenceItemName.SIGNAL_DATASET, source_ref="lab", schema_version="p0.v1",
        rows=[{"action": "ENTRY"}],
    )
    tampered = EvidenceItem(**{**item.__dict__, "content": item.content.replace("ENTRY", "EXIT")})
    assert tampered.verify() is False
    assert tampered.recoverable is False


# --- replay level is derived, never asserted --------------------------------


def test_replay_level_requires_every_required_input_recoverable() -> None:
    def item(name, recoverable=True):
        if recoverable:
            return EvidenceItem.embed(name, source_ref="s", schema_version="v", rows=[{}])
        return EvidenceItem.reference_only(
            name, source_ref="s", schema_version="v", content_sha256="0" * 64
        )

    empty = InputEvidenceBundle()
    assert empty.replayability() == Replayability.UNAVAILABLE

    partial = InputEvidenceBundle(items=(item(EvidenceItemName.SIGNAL_DATASET),))
    assert partial.replayability() == Replayability.LIMITED
    assert "execution_bars_raw: absent" in partial.limitations()

    required = InputEvidenceBundle(items=()).required_names()
    assert set(required) == set(REQUIRED_FOR_FULL)
    # A signal-only run never consumed plugin inputs and does not require them.
    assert EvidenceItemName.PLUGIN_ARTIFACT not in required
    assert EvidenceItemName.STRATEGY_RUN_PARAMS not in required
    everything = InputEvidenceBundle(items=tuple(item(n) for n in required))
    assert everything.replayability() == Replayability.FULL
    assert everything.limitations() == []

    # A plugin-driven run requires the artifact AND the factory params. That
    # requirement is carried by the ``plugin_driven`` flag the runner set from
    # what executed — not inferred from whether an item happens to be present.
    driven = InputEvidenceBundle(
        items=everything.items, plugin_driven=True
    )
    assert driven.replayability() == Replayability.LIMITED
    assert driven.limitations() == ["plugin_artifact: absent", "strategy_run_params: absent"]
    with_ref = driven.with_item(
        EvidenceItem.reference_only(
            EvidenceItemName.PLUGIN_ARTIFACT, source_ref="s", schema_version="v",
            content_sha256="0" * 64,
        )
    )
    assert with_ref.replayability() == Replayability.LIMITED  # hash alone is never FULL
    assert with_ref.limitations() == [
        "plugin_artifact: not recoverable", "strategy_run_params: absent"
    ]
    full = with_ref.with_item(item(EvidenceItemName.PLUGIN_ARTIFACT)).with_item(
        item(EvidenceItemName.STRATEGY_RUN_PARAMS)
    )
    assert full.replayability() == Replayability.FULL
    assert full.to_dict()["replayability"] == "FULL"
    assert full.to_dict()["plugin_driven"] is True
    assert InputEvidenceBundle.from_dict(full.to_dict()) == full

    # Stripping the artifact item from a plugin-driven bundle does not make the
    # requirement disappear — the old presence-based inference did exactly that.
    stripped = InputEvidenceBundle(
        items=tuple(i for i in full.items if i.name != "plugin_artifact"),
        plugin_driven=True,
    )
    assert stripped.replayability() == Replayability.LIMITED
    assert "plugin_artifact: absent" in stripped.limitations()

    # Bundles written before the flag existed fall back to the artifact item.
    legacy = full.to_dict()
    del legacy["plugin_driven"]
    assert InputEvidenceBundle.from_dict(legacy).plugin_driven is True


@pytest.mark.parametrize("name", REQUIRED_FOR_FULL)
def test_removing_or_tampering_any_required_input_downgrades_full(name) -> None:
    def item(n):
        return EvidenceItem.embed(n, source_ref="s", schema_version="v", rows=[{"v": n.value}])

    full = InputEvidenceBundle(items=tuple(item(n) for n in REQUIRED_FOR_FULL))
    assert full.replayability() == Replayability.FULL

    without = InputEvidenceBundle(items=tuple(i for i in full.items if i.name != name.value))
    assert without.replayability() == Replayability.LIMITED
    assert f"{name.value}: absent" in without.limitations()

    target = full.item(name)
    assert target is not None
    tampered = EvidenceItem(
        **{**target.__dict__, "content": target.content.replace(name.value, "x")}
    )
    assert tampered.verify() is False
    edited = full.with_item(tampered)
    assert edited.replayability() == Replayability.LIMITED
    assert f"{name.value}: not recoverable" in edited.limitations()

    # A reference-only stand-in (digest known, content not frozen) is not evidence.
    reference = EvidenceItem.reference_only(
        name, source_ref="s", schema_version="v", content_sha256=target.content_sha256
    )
    assert full.with_item(reference).replayability() == Replayability.LIMITED


def test_fact_rows_distinguish_not_provided_from_loaded_empty() -> None:
    from nooshare_core.backtest.historical_runtime.evidence_bundle import (
        FACT_STATUS_EMPTY,
        FACT_STATUS_LOADED,
        FACT_STATUS_NOT_PROVIDED,
        _fact_rows,
    )

    # No fact source configured: recorded as such, never as "the facts are empty".
    assert _fact_rows(None, fact_set="limit_rules") == [
        {"fact_set": "limit_rules", "status": FACT_STATUS_NOT_PROVIDED, "row_count": 0}
    ]
    # A source that returned nothing: an explicit empty fact set.
    assert _fact_rows({}, fact_set="trading_status") == [
        {"fact_set": "trading_status", "status": FACT_STATUS_EMPTY, "row_count": 0}
    ]
    assert _fact_rows([], fact_set="corporate_actions") == [
        {"fact_set": "corporate_actions", "status": FACT_STATUS_EMPTY, "row_count": 0}
    ]
    rows = _fact_rows({"L1": {"x": Decimal("1.5")}}, fact_set="listing_identities")
    assert rows[0] == {
        "fact_set": "listing_identities", "status": FACT_STATUS_LOADED, "row_count": 1
    }
    assert rows[1] == {"listing_id": "L1", "fact": {"x": "1.5"}}

    # A dataclass resolver with one empty mapping field: the field's emptiness is
    # a recorded row, not an omitted one.
    @dataclass(frozen=True)
    class Resolver:
        intervals: dict
        policy: str = "strict"

    rows = _fact_rows(Resolver(intervals={}), fact_set="limit_rules")
    assert rows[0]["row_count"] == 2
    assert {"field": "intervals", "fact": {}} in rows
    assert {"field": "policy", "fact": "strict"} in rows


def test_recover_refuses_unverifiable_items() -> None:
    bundle = InputEvidenceBundle(items=(
        EvidenceItem.reference_only(
            EvidenceItemName.CALENDAR, source_ref="s", schema_version="v", content_sha256="0" * 64
        ),
    ))
    with pytest.raises(ValueError, match="not recoverable"):
        bundle.recover(EvidenceItemName.CALENDAR)
    with pytest.raises(ValueError, match="not in the bundle"):
        bundle.recover(EvidenceItemName.SIGNAL_DATASET)


# --- B4 acceptance: revised source data, original inputs recovered ------------


def _runner(dual: DualSeriesFixture, run_id: str) -> FixtureCanonicalPortfolioRunner:
    return FixtureCanonicalPortfolioRunner(
        clock=dual.research_clock(),
        universe=Universe.of([B0_LISTING]),
        initial_cash=Decimal("100000"),
        backtest_run_id=run_id,
        config=KernelExecutionConfig(
            allocation=FixedSharesAllocation(100),
            cost_model=CostModel(0.0, 0.0, 0.0, 0.0),
            listing_identities={B0_LISTING: ListingIdentity(B0_LISTING, "sh", "688001")},
        ),
        raw_execution_clock=dual.execution_clock(),
    )


def _dataset() -> SignalDataset:
    return SignalDataset.of(
        [Signal("srun-ev", B0_LISTING, JAN02, SignalAction.ENTRY)], strategy_run_id="srun-ev"
    )


def _ref(dataset: SignalDataset) -> StrategyRunRef:
    return StrategyRunRef("srun-ev", dataset.schema_version, dataset.content_hash())


def test_manifest_carries_a_verifiable_bundle_for_every_consumed_input() -> None:
    dual = build_dual_series_fixture()
    runner = _runner(dual, "ev-full")
    manifest = runner.run(_dataset(), B0_START, B0_END, _ref(_dataset()))

    assert manifest.replayability == Replayability.FULL
    assert manifest.input_evidence_bundle["schema_version"] == BUNDLE_SCHEMA_VERSION
    bundle = InputEvidenceBundle.from_dict(manifest.input_evidence_bundle)
    assert all(bundle.verify().values())

    dataset_rows = bundle.recover(EvidenceItemName.SIGNAL_DATASET)
    assert dataset_rows == [canonicalize(s) for s in _dataset().signals]

    research = bundle.recover(EvidenceItemName.RESEARCH_BARS)
    assert [(r["trade_date"], r["close"]) for r in research] == [
        ("2024-01-02", "20"), ("2024-01-03", "22"), ("2024-01-05", "26"), ("2024-01-08", "28"),
    ]
    execution = bundle.recover(EvidenceItemName.EXECUTION_BARS)
    # The halt day has no bar for the listing (the kernel sees an empty day
    # map); the official day itself is frozen in the calendar item, so together
    # they reproduce exactly what the kernel was handed.
    assert [r["date"] for r in execution] == [20240102, 20240103, 20240105, 20240108]
    assert [r["close"] for r in execution] == ["10", "11", "13", "14"]  # Raw basis
    assert bundle.recover(EvidenceItemName.CALENDAR) == [{"trade_date": d.isoformat()} for d in (
        JAN02, JAN03, date(2024, 1, 4), JAN05, JAN08)]
    config = bundle.recover(EvidenceItemName.EXECUTION_CONFIG)[0]
    assert config["execution_engine"] == manifest.execution_engine
    assert config["universe"] == [B0_LISTING]
    assert config["execution_semantics"] == manifest.execution_semantics
    assert bundle.recover(EvidenceItemName.STRATEGY_RUN_REF)[0]["strategy_run_id"] == "srun-ev"


def test_revised_market_data_does_not_change_what_the_run_froze() -> None:
    """B4: after the source bars are 'revised', the bundle still yields the originals."""
    dual = build_dual_series_fixture()
    runner = _runner(dual, "ev-revised")
    manifest = runner.run(_dataset(), B0_START, B0_END, _ref(_dataset()))
    frozen = InputEvidenceBundle.from_dict(manifest.input_evidence_bundle)
    original_execution = frozen.recover(EvidenceItemName.EXECUTION_BARS)
    original_research = frozen.recover(EvidenceItemName.RESEARCH_BARS)

    # Simulate an upstream revision of the current market data: the clock's
    # store now serves different values (a 10x "correction" of Jan08).
    revised_bars = tuple(
        Bar(b.listing_id, b.trade_date, b.open, b.high, b.low,
            Decimal("140") if b.trade_date == JAN08 else b.close, b.volume)
        for b in dual.execution_clock().bar_store.all_bars()
    )
    revised_clock = seal_test_clock(
        DailyClock(
            TradingCalendar(list(dual.calendar.trading_days)), DailyBarStore(list(revised_bars)),
            source_product=SOURCE_RAW, calendar_source="official",
        ),
        source_product=SOURCE_RAW,
    )
    assert revised_clock.bar_store.get_bar(B0_LISTING, JAN08).close == Decimal("140")
    assert original_execution[-1]["close"] == "14"  # frozen before the revision

    # A NEW run over the revised data is a new computation, not a replay...
    revised_runner = _runner(dual, "ev-revised-2")
    revised_runner.raw_execution_clock = revised_clock
    revised_manifest = revised_runner.run(_dataset(), B0_START, B0_END, _ref(_dataset()))
    assert revised_manifest.final_equity != manifest.final_equity
    # ...and its output digest differs because the input digests differ.
    assert result_content_hash(revised_manifest) != result_content_hash(manifest)

    # The original run's evidence is untouched and still recovers its inputs.
    recovered = InputEvidenceBundle.from_dict(manifest.input_evidence_bundle)
    assert recovered.recover(EvidenceItemName.EXECUTION_BARS) == original_execution
    assert recovered.recover(EvidenceItemName.RESEARCH_BARS) == original_research
    assert recovered.recover(EvidenceItemName.EXECUTION_BARS)[-1]["close"] == "14"
    assert all(recovered.verify().values())


def test_manifest_without_a_bundle_stays_limited() -> None:
    manifest = RunManifest(
        backtest_run_id="legacy", strategy_run_ref=StrategyRunRef("s", "v", "h"),
        listing_id=None, start_date=JAN02, end_date=JAN02, initial_cash=Decimal("1"),
    )
    assert manifest.replayability == Replayability.LIMITED
    assert manifest.to_dict()["input_evidence_bundle"] is None


def test_result_hash_binds_inputs_by_digest_not_by_embedded_bulk() -> None:
    dual = build_dual_series_fixture()
    manifest = _runner(dual, "ev-hash").run(_dataset(), B0_START, B0_END, _ref(_dataset()))
    once = result_content_hash(manifest)
    assert once == result_content_hash(manifest)  # deterministic
    # Same items with the same digests but a different transport encoding hash
    # alike: the digest, not the gzip container, is the identity.
    bundle = InputEvidenceBundle.from_dict(manifest.input_evidence_bundle)
    same = InputEvidenceBundle(items=tuple(
        EvidenceItem(**{**i.__dict__, "encoding": "json"}) for i in bundle.items
    ))
    other = manifest
    other.input_evidence_bundle = same.to_dict()
    assert result_content_hash(other) == once


def test_bundle_builder_records_seals_and_plugin_reference() -> None:
    dual = build_dual_series_fixture()
    research, execution = dual.research_clock(), dual.execution_clock()
    bundle = build_run_evidence_bundle(
        strategy_run_ref=StrategyRunRef(
            "s", "p0.v1", "h", plugin_artifact_hash="f" * 64, contract_version="3"
        ),
        dataset=_dataset(), research_clock=research, execution_clock=execution,
        days=list(research.calendar.trading_days), execution_bars_by_date={},
        execution_semantics={"exit_policy": "signal-exits"}, execution_engine="e",
        start_date=B0_START, end_date=B0_END, universe_listings=[B0_LISTING],
        identity_facts={B0_LISTING: ListingIdentity(B0_LISTING, "sh", "688001")},
        limit_facts=None, suspension_facts=None, corporate_actions=(),
        plugin_identity={"plugin_artifact_hash": "f" * 64, "contract_version": "3"},
    )
    items = {i.name: i for i in bundle.items}
    assert items["research_bars_hfq"].source_ref.startswith(f"{SOURCE_HFQ}/official")
    assert items["execution_bars_raw"].source_ref.startswith(f"{SOURCE_RAW}/official")
    assert "trust_domain=test_fixture" in items["research_bars_hfq"].source_ref
    assert items["plugin_artifact"].content is None
    assert items["plugin_artifact"].content_sha256 == "f" * 64
    identity = {"listing_id": B0_LISTING, "exchange": "sh", "symbol_code": "688001", "is_st": False}
    assert items["listing_identities"].decode() == [
        {"fact_set": "listing_identities", "status": "loaded", "row_count": 1},
        {"listing_id": B0_LISTING, "fact": identity},
    ]
    # Facts that were not configured are recorded as not provided — distinct
    # from a loaded-but-empty set — and are still explicit, recoverable content.
    assert items["limit_rules"].decode() == [
        {"fact_set": "limit_rules", "status": "not_provided", "row_count": 0}
    ]
    assert items["corporate_actions"].decode() == [
        {"fact_set": "corporate_actions", "status": "empty", "row_count": 0}
    ]
    assert bundle.plugin_driven is True
    # A plugin-driven bundle without the factory params is LIMITED even once the
    # artifact bytes are attached: the plugin cannot be rebuilt identically.
    assert bundle.replayability() == Replayability.LIMITED
    assert "strategy_run_params: not recoverable" in bundle.limitations()
    assert "plugin_artifact: not recoverable" in bundle.limitations()


# --- plugin-driven runs: the factory's exact inputs are recoverable -----------


class _ExitPlugin:
    """Minimal portfolio-aware plugin for a runner-level evidence test."""

    def plugin_id(self) -> str:
        return "fixture-thesis"

    def plugin_version(self) -> str:
        return "0.1.0"

    def generate_signals(self, context):  # pragma: no cover - never called by the Host
        raise AssertionError("the Host never calls generate_signals")

    def manage_positions(self, context, portfolio_snapshot):
        from nooshare_core.backtest.historical_runtime.models import IntentType, TradeIntent

        if context.as_of_date == JAN05:
            return [TradeIntent(IntentType.EXIT, B0_LISTING, "fixture exit")]
        return []


PLUGIN_PARAMS = {"exit_on": "2024-01-05", "top_n": 3, "nested": {"universe": ["000001.SZ"], "k": 2}}


def _plugin_ref(dataset: SignalDataset) -> StrategyRunRef:
    return StrategyRunRef(
        dataset.strategy_run_id, dataset.schema_version, dataset.content_hash(),
        plugin_artifact_hash="a" * 64, strategy_repo_commit="b" * 40,
        contract_version="3", plugin_id="fixture-thesis", plugin_version="0.1.0",
    )


def _plugin_runner(dual: DualSeriesFixture, run_id: str) -> FixtureCanonicalPortfolioRunner:
    runner = _runner(dual, run_id)
    object.__setattr__(runner.config, "exit_policy", "manage_positions")
    return runner


def test_plugin_run_records_params_and_rebuilds_the_factory_arguments() -> None:
    dual = build_dual_series_fixture()
    from nooshare_core.backtest.historical_runtime.plugin_artifact import recover_plugin_factory_args

    dataset = _dataset()
    manifest = _plugin_runner(dual, "ev-plugin-params").run(
        dataset, B0_START, B0_END, _plugin_ref(dataset), _ExitPlugin(),
        strategy_run_params=PLUGIN_PARAMS,
    )
    bundle = InputEvidenceBundle.from_dict(manifest.input_evidence_bundle)
    assert bundle.plugin_driven is True
    assert bundle.replayability() == Replayability.LIMITED  # artifact bytes not attached yet
    assert bundle.limitations() == ["plugin_artifact: not recoverable"]

    recovered = bundle.recover_strategy_run_params()
    assert recovered == PLUGIN_PARAMS
    run_id, params = recover_plugin_factory_args(bundle)
    assert (run_id, params) == ("srun-ev", PLUGIN_PARAMS)
    # The same factory call as the original load: the plugin is rebuilt from the
    # recovered arguments with an identical parameter snapshot.
    assert dict(params) == dict(PLUGIN_PARAMS)

    # Attaching the (verified) artifact bytes completes the required set.
    artifact = EvidenceItem.embed(
        EvidenceItemName.PLUGIN_ARTIFACT, source_ref="x.whl", schema_version="wheel/x/1",
        rows=[{"wheel_sha256": "a" * 64, "wheel_bytes_b64": base64.b64encode(b"PK").decode()}],
    )
    complete = bundle.with_item(artifact)
    assert complete.replayability() == Replayability.FULL
    assert complete.limitations() == []


def test_tampered_params_fail_their_own_hash_even_if_the_item_is_rehashed() -> None:
    dual = build_dual_series_fixture()
    dataset = _dataset()
    manifest = _plugin_runner(dual, "ev-plugin-tamper").run(
        dataset, B0_START, B0_END, _plugin_ref(dataset), _ExitPlugin(),
        strategy_run_params=PLUGIN_PARAMS,
    )
    bundle = InputEvidenceBundle.from_dict(manifest.input_evidence_bundle)
    item = bundle.item(EvidenceItemName.STRATEGY_RUN_PARAMS)
    assert item is not None
    edited_rows = item.decode()
    edited_rows[0]["params"]["top_n"] = 99  # a different strategy parameter
    rehashed = EvidenceItem.embed(  # consistent item digest ...
        EvidenceItemName.STRATEGY_RUN_PARAMS, source_ref=item.source_ref,
        schema_version=item.schema_version, rows=edited_rows, date_range=item.date_range,
    )
    edited = bundle.with_item(rehashed)
    assert edited.item(EvidenceItemName.STRATEGY_RUN_PARAMS).verify()  # ... passes the item check
    with pytest.raises(ValueError, match="params_sha256"):
        edited.recover_strategy_run_params()
    from nooshare_core.backtest.historical_runtime.plugin_artifact import (
        ArtifactPreflightError,
        recover_plugin_factory_args,
    )

    with pytest.raises(ArtifactPreflightError, match="params_sha256"):
        recover_plugin_factory_args(edited)


def test_plugin_run_without_params_or_under_another_policy_is_refused() -> None:
    dual = build_dual_series_fixture()
    from nooshare_core.backtest.historical_runtime.runner import PreflightError

    dataset = _dataset()
    # The runner is the execution entry, so the gate lives here too: a plugin
    # handed to a non-manage_positions run is refused, not silently ignored.
    with pytest.raises(PreflightError, match="never calls manage_positions"):
        _runner(dual, "ev-gate-policy").run(
            dataset, B0_START, B0_END, _plugin_ref(dataset), _ExitPlugin(),
            strategy_run_params=PLUGIN_PARAMS,
        )
    with pytest.raises(PreflightError, match="strategy_run_params"):
        _plugin_runner(dual, "ev-gate-params").run(
            dataset, B0_START, B0_END, _plugin_ref(dataset), _ExitPlugin()
        )
