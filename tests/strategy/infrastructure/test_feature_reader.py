"""Feature Reader contract tests (pure logic — no database, no network).

The SQL path itself is covered by the cross-repo integration job against a real
``indicators.listing_zscore`` table. What is pinned here is the part that keeps
the research path honest without a database: request validation, row validation,
single-day slicing, and fingerprint determinism.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from nooshare_core.strategy.infrastructure.feature_reader import (
    CHANGE_POINT_PRODUCT,
    ZSCORE_PRODUCT,
    FeatureReader,
    FeatureRequest,
    FeatureRequestSet,
    FeatureSeries,
    FeatureSeriesSet,
    known_columns,
    known_products,
)

LISTING_A = "6f1a2b3c-4d5e-4f60-8a7b-9c0d1e2f3a40"
LISTING_B = "6f1a2b3c-4d5e-4f60-8a7b-9c0d1e2f3a41"
DAY1, DAY2, DAY3 = date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)


def _request(**overrides) -> FeatureRequest:
    kwargs: dict = {
        "product": ZSCORE_PRODUCT,
        "column": "close_zscore",
        "listing_ids": (LISTING_A, LISTING_B),
        "start_date": DAY1,
        "end_date": DAY3,
        "period": 20,
    }
    kwargs.update(overrides)
    return FeatureRequest(**kwargs)


def _series(rows) -> FeatureSeries:
    return FeatureSeries.from_rows(_request(), rows)


# --- request validation ----------------------------------------------------


def test_known_products_and_columns_are_closed_lists():
    assert known_products() == tuple(sorted((ZSCORE_PRODUCT, CHANGE_POINT_PRODUCT)))
    assert known_columns(ZSCORE_PRODUCT) == ("close_zscore", "volume_zscore")


def test_unknown_product_is_refused():
    with pytest.raises(ValueError, match="unknown feature product"):
        _request(product="indicators.not_a_product")


def test_unpublished_column_is_refused():
    with pytest.raises(ValueError, match="not published by"):
        _request(column="close_hfq_rolling_zscore")


def test_period_is_required_for_a_period_scoped_product():
    with pytest.raises(ValueError, match="period-scoped"):
        _request(period=None)
    with pytest.raises(ValueError, match="period-scoped"):
        _request(period=0)


def test_empty_and_duplicated_universes_are_refused():
    with pytest.raises(ValueError, match="at least one listing_id"):
        _request(listing_ids=())
    with pytest.raises(ValueError, match="de-duplicated"):
        _request(listing_ids=(LISTING_A, LISTING_A))


def test_inverted_window_is_refused():
    with pytest.raises(ValueError, match="after end_date"):
        _request(start_date=DAY3, end_date=DAY1)


# --- row validation --------------------------------------------------------


def test_rows_outside_the_request_are_refused_not_trimmed():
    with pytest.raises(ValueError, match="outside"):
        _series([(LISTING_A, date(2024, 1, 8), Decimal("1.5"))])


def test_rows_for_unrequested_listings_are_refused():
    with pytest.raises(ValueError, match="unrequested listing"):
        _series([("00000000-0000-0000-0000-000000000000", DAY1, Decimal("1.5"))])


def test_duplicate_rows_are_refused():
    with pytest.raises(ValueError, match="duplicate feature row"):
        _series(
            [
                (LISTING_A, DAY1, Decimal("1.5")),
                (LISTING_A, DAY1, Decimal("1.6")),
            ]
        )


def test_null_values_stay_missing_and_are_not_counted():
    series = _series(
        [
            (LISTING_A, DAY1, Decimal("2.5")),
            (LISTING_B, DAY1, None),
        ]
    )
    assert series.row_count == 1  # valid numeric feature rows, legacy contract
    assert series.valid_value_count == 1
    assert series.source_row_count == 2  # including explicit NULL observations
    day_slice = series.slice(DAY1)
    assert day_slice.value(LISTING_B, "close_zscore") is None
    assert day_slice.status(LISTING_B, "close_zscore") == "NULL_VALUE"
    assert day_slice.status(LISTING_A, "close_zscore") == "VALID"
    assert day_slice.status("00000000-0000-0000-0000-000000000000", "close_zscore") == "ROW_MISSING"


def test_rows_are_ordered_by_day_then_listing():
    series = _series(
        [
            (LISTING_B, DAY2, Decimal("1.0")),
            (LISTING_A, DAY1, Decimal("2.0")),
            (LISTING_A, DAY2, Decimal("3.0")),
        ]
    )
    assert [(lid, day) for lid, day, _ in series.rows] == [
        (LISTING_A, DAY1),
        (LISTING_A, DAY2),
        (LISTING_B, DAY2),
    ]
    assert series.days() == (DAY1, DAY2)


# --- slicing ---------------------------------------------------------------


def test_slice_exposes_one_decision_day_only():
    series = _series(
        [
            (LISTING_A, DAY1, Decimal("1.0")),
            (LISTING_A, DAY2, Decimal("2.0")),
            (LISTING_A, DAY3, Decimal("3.0")),
        ]
    )
    middle = series.slice(DAY2)
    assert middle.trade_date == DAY2
    assert middle.columns() == ("close_zscore",)
    assert middle.value(LISTING_A, "close_zscore") == 2.0
    # A day with no rows is an empty slice, not an error and not a carry-forward.
    assert series.slice(date(2024, 1, 5)).value(LISTING_A, "close_zscore") is None



def test_legacy_direct_series_with_unsorted_rows_remains_supported():
    series = FeatureSeries(
        request=_request(),
        rows=(
            (LISTING_B, DAY3, Decimal("3.0")),
            (LISTING_A, DAY1, Decimal("1.0")),
            (LISTING_A, DAY2, Decimal("2.0")),
        ),
    )

    assert series.slice(DAY1).value(LISTING_A, "close_zscore") == 1.0
    assert series.slice(DAY2).value(LISTING_A, "close_zscore") == 2.0


def test_slice_refuses_a_column_it_does_not_carry():
    series = _series([(LISTING_A, DAY1, Decimal("1.0"))])
    with pytest.raises(KeyError):
        series.slice(DAY1).value(LISTING_A, "volume_zscore")



def test_slice_uses_binary_search_over_date_ordered_observations():
    class CountingTuple(tuple):
        def __new__(cls, values):
            instance = super().__new__(cls, values)
            instance.iterations = 0
            instance.scalar_reads = 0
            return instance

        def __iter__(self):
            self.iterations += 1
            return super().__iter__()

        def __getitem__(self, index):
            if not isinstance(index, slice):
                self.scalar_reads += 1
            return super().__getitem__(index)

    start = date(2020, 1, 1)
    days = tuple(start + timedelta(days=index) for index in range(4096))
    rows = tuple(
        (LISTING_A, day, Decimal(index))
        for index, day in enumerate(days)
    )
    observations = CountingTuple(
        (listing_id, day, value, "VALID")
        for listing_id, day, value in rows
    )
    series = FeatureSeries(
        request=_request(start_date=days[0], end_date=days[-1]),
        rows=rows,
        observations=observations,
    )

    target_index = 2048
    day_slice = series.slice(days[target_index])

    assert day_slice.value(LISTING_A, "close_zscore") == float(target_index)
    assert day_slice.status(LISTING_A, "close_zscore") == "VALID"
    assert observations.iterations == 0
    assert observations.scalar_reads < 40


# --- fingerprint -----------------------------------------------------------


def test_fingerprint_is_deterministic_and_input_order_independent():
    rows = [
        (LISTING_A, DAY1, Decimal("1.0")),
        (LISTING_B, DAY1, Decimal("2.0")),
        (LISTING_A, DAY2, Decimal("3.0")),
    ]
    first = _series(rows).fingerprint()
    second = _series(list(reversed(rows))).fingerprint()

    assert first.content_hash == second.content_hash
    assert first.row_count == 3
    assert first.date_range == (DAY1, DAY2)
    assert first.source_product == ZSCORE_PRODUCT
    assert first.kind == "feature"
    assert first.to_dict()["date_range"] == ["2024-01-02", "2024-01-03"]


def test_fingerprint_changes_with_any_consumed_value():
    base = _series([(LISTING_A, DAY1, Decimal("1.0"))]).fingerprint()
    changed_value = _series([(LISTING_A, DAY1, Decimal("1.1"))]).fingerprint()
    changed_column = FeatureSeries.from_rows(
        _request(column="volume_zscore"), [(LISTING_A, DAY1, Decimal("1.0"))]
    ).fingerprint()
    changed_period = FeatureSeries.from_rows(
        _request(period=5), [(LISTING_A, DAY1, Decimal("1.0"))]
    ).fingerprint()

    assert changed_value.content_hash != base.content_hash
    assert changed_column.content_hash != base.content_hash
    assert changed_period.content_hash != base.content_hash


def test_empty_read_has_no_fingerprint():
    with pytest.raises(ValueError, match="no close_zscore rows"):
        _series([]).fingerprint()


def test_reader_refuses_an_unknown_product_before_touching_the_database():
    reader = FeatureReader("postgresql://unused@127.0.0.1:1/does_not_exist")
    with pytest.raises(ValueError, match="unknown feature product"):
        reader.read(_request(product="indicators.not_a_product"))


def test_duplicate_rows_are_refused_when_the_first_value_is_null():
    # A NULL row still occupies its (listing, day) identity. A later populated
    # row must not turn an ambiguous database result into an accepted feature.
    with pytest.raises(ValueError, match="duplicate feature row"):
        _series(
            [
                (LISTING_A, DAY1, None),
                (LISTING_A, DAY1, Decimal("1.5")),
            ]
        )


def test_feature_request_set_requires_one_shared_scope():
    first = _request()
    second = _request(column="volume_zscore")
    request_set = FeatureRequestSet((first, second))
    assert request_set.canonical()["request_set_version"] == "1"
    assert len(request_set.canonical()["requests"]) == 2

    with pytest.raises(ValueError, match="share listing_ids and date window"):
        FeatureRequestSet((first, _request(start_date=DAY2)))

    with pytest.raises(ValueError, match="duplicate feature column"):
        FeatureRequestSet((first, first))


def test_feature_series_set_exposes_multiple_columns_for_one_day_only():
    amount_request = _request(
        product="indicators.listing_change_point_features",
        column="turnover_log_robust_z",
        period=None,
    )
    return_request = _request(
        product="indicators.listing_change_point_features",
        column="residual_return_robust_z",
        period=None,
    )
    request_set = FeatureRequestSet((amount_request, return_request))
    series_set = FeatureSeriesSet(
        request_set=request_set,
        series=(
            FeatureSeries.from_rows(
                amount_request, [(LISTING_A, DAY1, Decimal("2.0"))]
            ),
            FeatureSeries.from_rows(
                return_request, [(LISTING_A, DAY1, Decimal("1.5"))]
            ),
        ),
    )
    day = series_set.slice(DAY1)
    assert day.trade_date == DAY1
    assert day.columns() == ("residual_return_robust_z", "turnover_log_robust_z")
    assert day.value(LISTING_A, "turnover_log_robust_z") == 2.0
    assert day.value(LISTING_A, "residual_return_robust_z") == 1.5
    with pytest.raises(KeyError, match="not in this slice"):
        day.value(LISTING_A, "close_zscore")
    assert len(series_set.fingerprints()) == 2


def test_change_point_feature_product_is_closed_and_unperiodized():
    assert "indicators.listing_change_point_features" in known_products()
    assert known_columns("indicators.listing_change_point_features") == (
        "turnover_log_robust_z",
        "residual_return_robust_z",
    )
    with pytest.raises(ValueError, match="period-scoped"):
        FeatureRequest(
            product="indicators.listing_zscore",
            column="close_zscore",
            listing_ids=(LISTING_A,),
            start_date=DAY1,
            end_date=DAY3,
            period=None,
        )


def test_change_point_feature_statuses_survive_slice_and_fingerprint():
    amount_request = _request(
        product=CHANGE_POINT_PRODUCT,
        column="turnover_log_robust_z",
        period=None,
    )
    warmup = FeatureSeries.from_rows(
        amount_request,
        [
            (LISTING_A, DAY1, None, "WARMUP"),
            (LISTING_B, DAY1, Decimal("2.0"), "VALID"),
        ],
    )
    zero_mad = FeatureSeries.from_rows(
        amount_request,
        [
            (LISTING_A, DAY1, None, "ZERO_MAD"),
            (LISTING_B, DAY1, Decimal("2.0"), "VALID"),
        ],
    )
    day_slice = warmup.slice(DAY1)
    assert day_slice.value(LISTING_A, "turnover_log_robust_z") is None
    assert day_slice.status(LISTING_A, "turnover_log_robust_z") == "WARMUP"
    assert day_slice.status(LISTING_B, "turnover_log_robust_z") == "VALID"
    assert warmup.row_count == 1
    assert warmup.valid_value_count == 1
    assert warmup.source_row_count == 2
    assert warmup.fingerprint().content_hash != zero_mad.fingerprint().content_hash


def test_feature_series_set_preserves_each_feature_missing_reason():
    amount_request = _request(
        product=CHANGE_POINT_PRODUCT,
        column="turnover_log_robust_z",
        period=None,
    )
    return_request = _request(
        product=CHANGE_POINT_PRODUCT,
        column="residual_return_robust_z",
        period=None,
    )
    request_set = FeatureRequestSet((amount_request, return_request))
    series_set = FeatureSeriesSet(
        request_set=request_set,
        series=(
            FeatureSeries.from_rows(
                amount_request, [(LISTING_A, DAY1, None, "ZERO_MAD")]
            ),
            FeatureSeries.from_rows(
                return_request, [(LISTING_A, DAY1, None, "BETA_WARMUP")]
            ),
        ),
    )
    features = series_set.slice(DAY1)
    assert features.status(LISTING_A, "turnover_log_robust_z") == "ZERO_MAD"
    assert features.status(LISTING_A, "residual_return_robust_z") == "BETA_WARMUP"
    assert features.status(LISTING_B, "turnover_log_robust_z") == "ROW_MISSING"



def test_cpo_requests_are_bound_to_one_exact_immutable_producer_run():
    requests = FeatureRequestSet((
        _request(
            product=CHANGE_POINT_PRODUCT,
            column="turnover_log_robust_z",
            period=None,
        ),
        _request(
            product=CHANGE_POINT_PRODUCT,
            column="residual_return_robust_z",
            period=None,
        ),
    ))
    run_id = "00000000-0000-4000-8000-000000000123"
    source_fingerprint = "a" * 64
    bound = requests.bind_product_identity(
        CHANGE_POINT_PRODUCT,
        producer_run_id=run_id,
        feature_version="cpo-feature-v1",
        source_fingerprint=source_fingerprint,
    )
    assert all(item.producer_run_id == run_id for item in bound.requests)
    assert all(item.feature_version == "cpo-feature-v1" for item in bound.requests)
    assert all(item.source_fingerprint == source_fingerprint for item in bound.requests)
    canonical = bound.canonical()
    assert all(
        item["producer_run_id"] == run_id
        and item["feature_version"] == "cpo-feature-v1"
        and item["source_fingerprint"] == source_fingerprint
        for item in canonical["requests"]
    )


def test_cpo_feature_request_rejects_partial_source_identity():
    with pytest.raises(ValueError, match="requires producer_run_id"):
        _request(
            product=CHANGE_POINT_PRODUCT,
            column="turnover_log_robust_z",
            period=None,
            producer_run_id="00000000-0000-4000-8000-000000000123",
        )


def test_cpo_feature_fingerprint_exposes_exact_source_identity():
    request = _request(
        product=CHANGE_POINT_PRODUCT,
        column="turnover_log_robust_z",
        period=None,
        producer_run_id="00000000-0000-4000-8000-000000000123",
        feature_version="cpo-feature-v1",
        source_fingerprint="b" * 64,
    )
    series = FeatureSeries.from_rows(
        request, [(LISTING_A, DAY1, Decimal("2.0"), "OK")]
    )
    fingerprint = series.fingerprint().to_dict()
    assert fingerprint["producer_run_id"] == request.producer_run_id
    assert fingerprint["feature_version"] == "cpo-feature-v1"
    assert fingerprint["source_fingerprint"] == "b" * 64


def test_cpo_reader_refuses_unbound_request_before_opening_database():
    request = _request(
        product=CHANGE_POINT_PRODUCT,
        column="turnover_log_robust_z",
        period=None,
    )
    reader = FeatureReader("postgresql://unused@127.0.0.1:1/does_not_exist")
    with pytest.raises(ValueError, match="one immutable publication"):
        reader.read_many(FeatureRequestSet((request,)))


def test_cpo_reader_joins_only_the_exact_complete_producer_run(monkeypatch):
    from contextlib import nullcontext

    captured = {}

    class Result:
        def fetchall(self):
            return []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def transaction(self):
            return nullcontext()

        def execute(self, sql, params=None):
            if "SELECT f.listing_id::text" in sql:
                captured["sql"] = sql
                captured["params"] = params
            return Result()

    monkeypatch.setattr(
        "nooshare_core.warehouse.repositories.indicators.feature_data.psycopg.connect",
        lambda _url: Connection(),
    )
    request = _request(
        product=CHANGE_POINT_PRODUCT,
        column="turnover_log_robust_z",
        period=None,
    )
    bound = FeatureRequestSet((request,)).bind_product_identity(
        CHANGE_POINT_PRODUCT,
        producer_run_id="00000000-0000-4000-8000-000000000123",
        feature_version="cpo-feature-v1",
        source_fingerprint="c" * 64,
    )
    result = FeatureReader("postgresql://unused").read_many(bound)
    assert result.series[0].request.producer_run_id == "00000000-0000-4000-8000-000000000123"
    sql = captured["sql"]
    assert "JOIN indicators.change_point_feature_run AS r" in sql
    assert "r.status = 'COMPLETE'" in sql
    assert "f.producer_run_id = %(producer_run_id)s" in sql
    assert "f.feature_version = %(feature_version)s" in sql
    assert "f.source_fingerprint = %(source_fingerprint)s" in sql
    assert captured["params"]["feature_version"] == "cpo-feature-v1"
    assert captured["params"]["source_fingerprint"] == "c" * 64



def test_streaming_feature_hash_matches_legacy_zscore_json_contract():
    import hashlib
    import json

    series = _series(
        [
            (LISTING_B, DAY2, Decimal("2.50")),
            (LISTING_A, DAY1, Decimal("1.25")),
            (LISTING_A, DAY2, None),
        ]
    )
    legacy_rows = [
        [listing_id, trade_date.isoformat(), str(value)]
        for listing_id, trade_date, value in series.rows
    ]
    canonical = json.dumps(
        {"request": series.request.canonical(), "rows": legacy_rows},
        sort_keys=True,
        separators=(",", ":"),
    )
    assert series.content_hash() == hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_streaming_feature_hash_matches_legacy_status_json_contract():
    import hashlib
    import json

    request = _request(
        product=CHANGE_POINT_PRODUCT,
        column="turnover_log_robust_z",
        period=None,
    )
    series = FeatureSeries.from_rows(
        request,
        [
            (LISTING_B, DAY2, None, "WARMUP"),
            (LISTING_A, DAY1, Decimal("1.25"), "VALID"),
        ],
    )
    legacy_rows = [
        [
            listing_id,
            trade_date.isoformat(),
            None if value is None else str(value),
            status,
        ]
        for listing_id, trade_date, value, status in series._all_observations()
    ]
    canonical = json.dumps(
        {"request": series.request.canonical(), "rows": legacy_rows},
        sort_keys=True,
        separators=(",", ":"),
    )
    assert series.content_hash() == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
