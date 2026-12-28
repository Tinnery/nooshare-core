"""B1 stage 0: sealed provenance gate, its threat model, and replayed attack vectors."""

from __future__ import annotations

import importlib
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from nooshare_core.backtest.historical_runtime import market_loader
from nooshare_core.warehouse.repositories.backtest import market_data
from nooshare_core.backtest.historical_runtime.clock import DailyBarStore, DailyClock
from nooshare_core.backtest.historical_runtime.manifest import (
    InputEvidenceFingerprint,
    RunManifest,
)
from nooshare_core.backtest.historical_runtime.market_loader import SOURCE_HFQ, SOURCE_RAW
from nooshare_core.backtest.historical_runtime.models import Signal, SignalAction, StrategyRunRef
from nooshare_core.backtest.historical_runtime.provenance import (
    ProvenanceSeal,
    issue_clock_seal,
    verify,
    verify_test_clock,
)
from nooshare_core.backtest.historical_runtime.runner import resolve_market_inputs
from nooshare_core.backtest.historical_runtime.runner import BacktestRunner
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from tests.backtest.builders.b0_market_inputs import (
    B0_END,
    B0_HALT_DAY,
    B0_LISTING,
    B0_OFFICIAL_DAYS,
    B0_START,
    build_dual_series_fixture,
)
from tests.backtest.builders.validated_test_runners import (
    FixtureBacktestRunner,
    resolve_test_market_inputs,
)

INITIAL_CASH = Decimal("100000")
JAN03 = date(2024, 1, 3)
_LOADER_LISTING = "00000000-0000-0000-0000-000000000001"
_BAR_DAYS = [d for d in B0_OFFICIAL_DAYS if d != B0_HALT_DAY]
_RAW_ROWS = [(d, "10", "11", "9", "10", 1000) for d in _BAR_DAYS]
_HFQ_ROWS = [(d, "20", "22", "18", "20", 1000) for d in _BAR_DAYS]
_CALENDAR_ROWS = [(d,) for d in B0_OFFICIAL_DAYS]


@pytest.fixture
def dual():
    return build_dual_series_fixture()


def _dataset(listing_id: str = B0_LISTING) -> SignalDataset:
    return SignalDataset.of(
        [Signal("srun-seal", listing_id, B0_START, SignalAction.ENTRY)],
        strategy_run_id="srun-seal",
    )


class _FakeResult:
    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple]:
        return self._rows


class _FakeConnection:
    """DB-free stand-in so the loader path can be tested deterministically."""

    def execute(self, sql: str, params: tuple) -> _FakeResult:
        if "market.trading_calendar" in sql:
            return _FakeResult(_CALENDAR_ROWS)
        if "daily_bar_hfq" in sql:
            return _FakeResult(_HFQ_ROWS)
        return _FakeResult(_RAW_ROWS)

    def __enter__(self) -> "_FakeConnection":
        return self

    def __exit__(self, *args: object) -> bool:
        return False


# --- Required positive/negative cases -------------------------------------


def test_hand_built_clock_with_forged_labels_is_rejected(dual) -> None:
    """① Hard-coded source/calendar labels without a seal are not evidence."""
    clock = DailyClock(
        calendar=dual.calendar,
        bar_store=DailyBarStore(list(dual.raw_bars)),
        source_product=SOURCE_RAW,
        calendar_source="official",
    )
    assert clock.seal is None
    with pytest.raises(ValueError, match="sealed provenance"):
        resolve_market_inputs(clock, None)

    runner = BacktestRunner(clock, B0_LISTING, INITIAL_CASH, "forge")
    with pytest.raises(ValueError, match="sealed provenance"):
        runner.run(_dataset(), B0_START, B0_END)


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_product", SOURCE_HFQ),
        ("calendar_source", "bars"),
        ("content_digest", "0" * 64),
        ("_token", object()),
        ("issuer_signature", "0" * 64),
    ],
)
def test_object_setattr_tamper_breaks_verification(dual, field: str, value: object) -> None:
    """② Every seal field, including signature, is covered by verification."""
    clock = dual.execution_clock()
    assert verify(clock) is True
    object.__setattr__(clock.seal, field, value)
    assert verify(clock) is False
    with pytest.raises(ValueError, match="seal verification failed"):
        resolve_test_market_inputs(clock, None)


def test_clock_data_tamper_breaks_verification(dual) -> None:
    """A bar edit after sealing is detected by digest recomputation."""
    clock = dual.execution_clock()
    original = clock.bar_store.get_bar(B0_LISTING, JAN03)
    assert original is not None
    clock.bar_store._data[B0_LISTING][JAN03] = replace(original, close=Decimal("999"))
    assert verify(clock) is False


def test_loader_issued_clocks_pass_gate(monkeypatch) -> None:
    """③ Loader-sealed clocks pass the production gate with independent seals."""
    monkeypatch.setattr(
        market_data.psycopg, "connect", lambda *args, **kwargs: _FakeConnection()
    )
    research, raw = market_loader.load_dual_market_clocks(
        "fake-db", _LOADER_LISTING, B0_START, B0_END
    )
    assert research.seal.trust_domain == "loader"
    assert raw.seal.trust_domain == "loader"
    assert research.seal.content_digest != raw.seal.content_digest
    assert verify(research) is True and verify(raw) is True
    resolved_research, resolved_execution = resolve_market_inputs(research, raw)
    assert (resolved_research, resolved_execution) == (research, raw)


def test_production_gate_rejects_test_fixture_seal(dual) -> None:
    """④ Production gate refuses test_fixture; the diff-test gate accepts it."""
    research = dual.research_clock()
    raw = dual.execution_clock()
    assert research.seal.trust_domain == "test_fixture"
    assert raw.seal.trust_domain == "test_fixture"
    with pytest.raises(ValueError, match="trust_domain"):
        resolve_market_inputs(research, raw)
    with pytest.raises(ValueError, match="trust_domain"):
        BacktestRunner(
            research, B0_LISTING, INITIAL_CASH, "prod-refuses-fixture",
            raw_execution_clock=raw,
        ).run(_dataset(), B0_START, B0_END)

    resolve_test_market_inputs(research, raw)
    assert verify_test_clock(research) is True and verify_test_clock(raw) is True
    runner = FixtureBacktestRunner(
        research, B0_LISTING, INITIAL_CASH, "diff-fixture",
        raw_execution_clock=raw,
    )
    manifest = runner.run(_dataset(), B0_START, B0_END)
    provenance = manifest.to_dict()["input_provenance"]
    assert provenance["execution"]["trust_domain"] == "test_fixture"
    assert provenance["research"]["trust_domain"] == "test_fixture"
    assert provenance["execution"]["source_product"] == SOURCE_RAW
    assert provenance["research"]["source_product"] == SOURCE_HFQ
    assert manifest.input_separation == "dual_provenanced"


def _bare_manifest(
    *,
    execution_seal: object,
    research_seal: object,
    fingerprint_count: int,
) -> RunManifest:
    """Manifest with explicit seal slots and a controlled fingerprint count."""
    fingerprints = [
        InputEvidenceFingerprint(
            source_product=SOURCE_RAW,
            listing_id=B0_LISTING,
            date_range=(B0_START, B0_END),
            row_count=1,
            content_hash=f"h{i}",
        )
        for i in range(fingerprint_count)
    ]
    return RunManifest(
        backtest_run_id="sep-test",
        strategy_run_ref=StrategyRunRef("srun", "p0.1", "0" * 64),
        listing_id=B0_LISTING,
        start_date=B0_START,
        end_date=B0_END,
        initial_cash=INITIAL_CASH,
        input_fingerprints=fingerprints,
        execution_provenance=execution_seal,
        research_provenance=research_seal,
    )


def test_input_separation_comes_from_seals_not_fingerprint_count(dual) -> None:
    """⑤ Dual vs single is decided by two distinct seals, not by list length."""
    research_seal = dual.research_clock().seal
    execution_seal = dual.execution_clock().seal
    assert research_seal is not None and execution_seal is not None

    dual_manifest = _bare_manifest(
        execution_seal=execution_seal, research_seal=research_seal, fingerprint_count=2
    )
    assert dual_manifest.input_separation == "dual_provenanced"

    single_manifest = _bare_manifest(
        execution_seal=execution_seal, research_seal=None, fingerprint_count=2
    )
    assert single_manifest.input_separation == "single_legacy"

    same_source_seal = dual.clock_for(dual.hfq_bars, SOURCE_RAW).seal
    assert same_source_seal is not None
    same_source_manifest = _bare_manifest(
        execution_seal=execution_seal, research_seal=same_source_seal, fingerprint_count=2
    )
    assert same_source_manifest.input_separation == "single_legacy"
    assert len(same_source_manifest.input_fingerprints) == 2


def test_loader_sealed_clocks_drive_full_runner(monkeypatch) -> None:
    """⑥ Lightweight loader-seal E2E: production runner accepts the dual clocks."""
    monkeypatch.setattr(
        market_data.psycopg, "connect", lambda *args, **kwargs: _FakeConnection()
    )
    research, raw = market_loader.load_dual_market_clocks(
        "fake-db", _LOADER_LISTING, B0_START, B0_END
    )
    runner = BacktestRunner(
        research,
        _LOADER_LISTING,
        INITIAL_CASH,
        "provenance-loader-e2e",
        raw_execution_clock=raw,
    )
    manifest = runner.run(_dataset(_LOADER_LISTING), B0_START, B0_END)
    assert manifest.input_separation == "dual_provenanced"
    provenance = manifest.to_dict()["input_provenance"]
    assert provenance["execution"]["trust_domain"] == "loader"
    assert provenance["research"]["trust_domain"] == "loader"


# --- Replayed QA attack vectors -------------------------------------------


def test_private_seal_token_is_not_importable() -> None:
    """B3a: `from provenance import _SEAL_TOKEN` must fail."""
    module = importlib.import_module(
        "nooshare_core.backtest.historical_runtime.provenance"
    )
    with pytest.raises(AttributeError):
        getattr(module, "_SEAL_TOKEN")
    with pytest.raises(ImportError):
        exec(
            "from nooshare_core.backtest.historical_runtime.provenance import _SEAL_TOKEN",
            {},
        )


def test_direct_seal_construction_is_rejected(dual) -> None:
    """B3b: copying every visible field still fails the private-token check."""
    clock = dual.execution_clock()
    original = clock.seal
    forged = ProvenanceSeal(
        source_product=original.source_product,
        calendar_source=original.calendar_source,
        content_digest=original.content_digest,
        trust_domain="loader",
        _token=object(),
        issuer_signature=original.issuer_signature,
    )
    clock.seal = forged
    assert verify(clock) is False
    with pytest.raises(ValueError, match="seal verification failed"):
        resolve_market_inputs(clock, None)


def test_trust_domain_tamper_breaks_signature(dual) -> None:
    """B3c: rewriting trust_domain to loader breaks the HMAC binding."""
    clock = dual.execution_clock()
    object.__setattr__(clock.seal, "trust_domain", "loader")
    assert verify(clock) is False
    with pytest.raises(ValueError, match="seal verification failed"):
        resolve_test_market_inputs(clock, None)


def test_name_spoof_without_trusted_real_file_is_rejected(dual) -> None:
    """B2: spoofing __name__ alone cannot pass the real-file whitelist."""
    clock = dual.execution_clock()
    spoof_file = "/tmp/spoofed_trusted_clock_factory.py"
    spoof_globals = {
        "__name__": "tests.builders.trusted_clock_factory",
        "__file__": spoof_file,
        "BARS": clock.bar_store,
        "CAL": clock.calendar,
    }
    code = (
        "from nooshare_core.backtest.historical_runtime.provenance import issue_clock_seal\n"
        "issue_clock_seal(source_product='market.daily_bar', "
        "calendar_source='official', bar_store=BARS, calendar=CAL, "
        "trust_domain='test_fixture')\n"
    )
    with pytest.raises(ValueError, match="trusted test builders"):
        exec(compile(code, spoof_file, "exec"), spoof_globals)


def test_unauthorized_seal_issuance_is_rejected(dual) -> None:
    """An untrusted module cannot mint either domain."""
    clock = dual.execution_clock()
    for domain in ("loader", "test_fixture"):
        with pytest.raises(ValueError):
            issue_clock_seal(
                source_product=SOURCE_RAW,
                calendar_source="official",
                bar_store=clock.bar_store,
                calendar=clock.calendar,
                trust_domain=domain,
            )
