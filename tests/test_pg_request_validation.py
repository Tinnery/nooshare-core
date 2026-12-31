import pytest

from nooshare_core.warehouse.executor.request_execution import ExecutionError, validate_request


BASE = {
    "schema_version": "nooshare-core.pg-execute.request.v1",
    "request_id": "6a5a9fca-5ea5-4e75-8dd5-f1b6b478be9a",
    "mode": "write",
    "sql": "UPDATE market.daily_bar SET close = close WHERE id = 1",
    "commit": False,
}


def test_write_request_defaults_to_rollback():
    result = validate_request(dict(BASE))
    assert result["commit"] is False


def test_write_commit_requires_confirmation_phrase():
    request = {**BASE, "commit": True}
    with pytest.raises(ExecutionError) as error:
        validate_request(request)
    assert error.value.code == "COMMIT_REQUIRES_EXPLICIT_CONFIRMATION"


def test_write_commit_accepts_explicit_confirmation():
    request = {**BASE, "commit": True, "commit_confirmation": "COMMIT"}
    result = validate_request(request)
    assert result["commit"] is True


def test_read_request_cannot_commit():
    request = {
        **BASE,
        "mode": "read",
        "sql": "SELECT 1",
        "commit": True,
        "commit_confirmation": "COMMIT",
    }
    with pytest.raises(ExecutionError) as error:
        validate_request(request)
    assert error.value.code == "READ_REQUEST_CANNOT_COMMIT"


def test_request_rejects_unrecognized_fields():
    with pytest.raises(ExecutionError) as error:
        validate_request({**BASE, "allow_unbounded_write": True})
    assert error.value.code == "REQUEST_HAS_UNSUPPORTED_FIELDS"



def test_probe_request_accepts_only_fixed_temp_table_roundtrip_marker():
    from nooshare_core.warehouse.executor.request_execution import PROBE_SQL_MARKER

    request = {
        "schema_version": "nooshare-core.pg-execute.request.v1",
        "request_id": "f4dbd651-40fb-4bdb-b4ba-20f0d47a4ba6",
        "mode": "probe",
        "sql": PROBE_SQL_MARKER,
        "commit": False,
    }
    result = validate_request(request)
    assert result["mode"] == "probe"
    assert result["commit"] is False


def test_probe_request_rejects_arbitrary_sql():
    request = {
        "schema_version": "nooshare-core.pg-execute.request.v1",
        "request_id": "f4dbd651-40fb-4bdb-b4ba-20f0d47a4ba6",
        "mode": "probe",
        "sql": "DELETE FROM market.daily_bar",
        "commit": False,
    }
    with pytest.raises(ExecutionError) as error:
        validate_request(request)
    assert error.value.code == "PROBE_SQL_MARKER_INVALID"


@pytest.mark.parametrize(
    "extra",
    [
        {"commit": True, "commit_confirmation": "COMMIT"},
        {"commit": False, "commit_confirmation": "COMMIT"},
    ],
)
def test_probe_request_always_rejects_commit(extra):
    from nooshare_core.warehouse.executor.request_execution import PROBE_SQL_MARKER

    request = {
        "schema_version": "nooshare-core.pg-execute.request.v1",
        "request_id": "f4dbd651-40fb-4bdb-b4ba-20f0d47a4ba6",
        "mode": "probe",
        "sql": PROBE_SQL_MARKER,
        **extra,
    }
    with pytest.raises(ExecutionError) as error:
        validate_request(request)
    assert error.value.code == "PROBE_MUST_ROLLBACK"
