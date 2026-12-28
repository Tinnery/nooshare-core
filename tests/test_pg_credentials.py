import pytest

from nooshare_data.executor.inspect_pg_permissions import postgres_connection_args
from nooshare_data.executor.issue_runner import _postgres_connection_config


@pytest.mark.parametrize(
    "builder",
    [postgres_connection_args, _postgres_connection_config],
)
def test_pro_connections_use_explicit_secret_password(monkeypatch, builder):
    monkeypatch.setenv("PRO_PG_PASSWORD", "test-only-secret")
    args = builder()
    assert args["password"] == "test-only-secret"
    assert args["passfile"] == "/dev/null"


@pytest.mark.parametrize(
    "builder",
    [postgres_connection_args, _postgres_connection_config],
)
def test_pro_connections_fail_closed_without_secret(monkeypatch, builder):
    monkeypatch.delenv("PRO_PG_PASSWORD", raising=False)
    monkeypatch.setenv("PG_PASSWORD", "must-not-be-used-as-fallback")

    with pytest.raises(ValueError, match="PRO_PG_PASSWORD_MISSING"):
        builder()
