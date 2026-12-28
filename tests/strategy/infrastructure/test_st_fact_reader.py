"""Explicit ST research policy and ST fact reader coverage contract."""

from __future__ import annotations

from datetime import date

import pytest

from nooshare_core.strategy.experiments.research_policy import (
    ST_FACT_COVERAGE_CEILING,
    ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE,
    ST_POLICY_ID_INCLUDE_CONTROL,
    ST_RESEARCH_POLICY_VERSION,
    STResearchPolicy,
    parse_st_policy,
)
from nooshare_core.strategy.infrastructure.st_fact_reader import (
    STFactCoverageError,
    STFactReader,
    STFactSnapshot,
    STInterval,
)

L1 = "11111111-1111-4111-8111-000000000001"
L2 = "11111111-1111-4111-8111-000000000002"
START = date(2024, 1, 2)
END = date(2024, 1, 10)


def test_policy_requires_explicit_versioned_id_and_is_stable():
    with pytest.raises(ValueError, match="explicit ST research policy"):
        parse_st_policy(None)
    with pytest.raises(ValueError, match="unknown ST research policy"):
        parse_st_policy("st-policy-v2:exclude")
    exclude = parse_st_policy(ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE)
    include = parse_st_policy(ST_POLICY_ID_INCLUDE_CONTROL)
    assert exclude.excludes_st is True and include.excludes_st is False
    assert exclude.policy_sha256() == parse_st_policy(
        ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE
    ).policy_sha256()
    assert exclude.policy_sha256() != include.policy_sha256()
    manifest = exclude.to_manifest()
    assert manifest["policy"]["layer"] == "strategy_research_policy"
    assert manifest["policy"]["st"]["decision_date_field"] == "signal_date"
    assert manifest["policy"]["st"]["fact_temporal_semantics"] == "valid_time"
    assert manifest["policy"]["st"]["known_at_pit"] is False
    assert manifest["policy"]["st"]["coverage_floor"] == "2020-01-02"
    assert manifest["policy"]["st"]["coverage_ceiling"] == "2026-12-31"
    assert manifest["policy"]["st"]["ceiling_source"] == "artifact_dates_max"
    assert manifest["policy"]["st"]["ceiling_semantics"] == "inclusive"
    assert manifest["policy"]["st"]["missing_status"] == "UNKNOWN"
    assert ST_RESEARCH_POLICY_VERSION == "st-policy-v2"
    assert manifest["policy"]["policy_version"] == "st-policy-v2"


def test_policy_mode_must_match_policy_id():
    with pytest.raises(ValueError, match="mode does not match"):
        STResearchPolicy(policy_id=ST_POLICY_ID_INCLUDE_CONTROL, mode="exclude")


def test_snapshot_distinguishes_st_normal_and_unknown():
    policy = parse_st_policy(ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE)
    snapshot = STFactSnapshot(
        policy=policy,
        listing_ids=(L1, L2),
        start_date=START,
        end_date=END,
        intervals=(STInterval(L1, date(2024, 1, 3), date(2024, 1, 5)),),
    )
    assert snapshot.status(L1, date(2024, 1, 3)) == "ST"
    assert snapshot.status(L1, date(2024, 1, 5)) == "ST"
    assert snapshot.status(L1, date(2024, 1, 6)) == "NORMAL"
    with pytest.raises(STFactCoverageError, match="outside the ST fact snapshot window"):
        snapshot.status(L1, date(2024, 1, 11))
    with pytest.raises(STFactCoverageError, match="outside the ST fact snapshot scope"):
        snapshot.status("33333333-3333-4333-8333-000000000003", date(2024, 1, 3))
    fp = snapshot.fingerprint()
    assert fp["kind"] == "risk_status_facts"
    assert fp["row_count"] == 1
    assert fp["listing_id"] == "universe[2]"
    assert len(fp["content_hash"]) == 64


def test_reader_fails_closed_before_the_coverage_floor_without_connecting():
    policy = parse_st_policy(ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE)
    reader = STFactReader("postgresql://nouser@127.0.0.1:1/none")
    with pytest.raises(STFactCoverageError, match="NOT COVERED"):
        reader.read(policy, (L1,), date(2019, 12, 31), END)


def test_v1_policy_identities_are_not_accepted_as_v2():
    """A v1 identity must not silently resolve to the v2 contract."""
    for legacy in ("st-policy-v1:exclude-on-signal-date", "st-policy-v1:include-control"):
        with pytest.raises(ValueError, match="unknown ST research policy"):
            parse_st_policy(legacy)


def test_reader_refuses_a_window_beyond_the_coverage_ceiling_without_connecting():
    policy = parse_st_policy(ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE)
    reader = STFactReader("postgresql://nouser@127.0.0.1:1/none")
    beyond = date.fromordinal(ST_FACT_COVERAGE_CEILING.toordinal() + 1)
    with pytest.raises(STFactCoverageError, match="NOT COVERED"):
        reader.read(policy, (L1,), START, beyond)


def test_snapshot_cannot_claim_coverage_beyond_the_ceiling():
    policy = parse_st_policy(ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE)
    beyond = date.fromordinal(ST_FACT_COVERAGE_CEILING.toordinal() + 1)
    with pytest.raises(STFactCoverageError, match="observation horizon"):
        STFactSnapshot(
            policy=policy,
            listing_ids=(L1,),
            start_date=START,
            end_date=beyond,
            intervals=(),
        )


def test_is_st_does_not_extrapolate_an_open_interval_past_the_ceiling():
    """A still-open interval (effective_to NULL) is UNKNOWN after the horizon."""
    policy = parse_st_policy(ST_POLICY_ID_EXCLUDE_ON_SIGNAL_DATE)
    snapshot = STFactSnapshot(
        policy=policy,
        listing_ids=(L1, L2),
        start_date=START,
        end_date=date(2024, 1, 10),
        intervals=(STInterval(L1, date(2024, 1, 3), None),),
    )
    beyond = date.fromordinal(ST_FACT_COVERAGE_CEILING.toordinal() + 1)
    with pytest.raises(STFactCoverageError, match="observation horizon"):
        snapshot.is_st(L1, beyond)
    # status() checks the snapshot window first; either way it refuses to answer.
    with pytest.raises(STFactCoverageError):
        snapshot.status(L1, beyond)
