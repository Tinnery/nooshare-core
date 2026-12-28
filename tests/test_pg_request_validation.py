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
