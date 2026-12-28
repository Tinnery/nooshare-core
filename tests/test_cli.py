"""CLI tests (unit + disposable local database + moto/tunnel integration)."""

from __future__ import annotations

import json
import os

import boto3
import pytest
from botocore.config import Config as BotocoreConfig
from moto import mock_aws

from nooshare_core.cli import main

pytestmark = pytest.mark.integration_mock


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.startswith(("RUSTFS_", "PG")) or key in {
            "NOOSHARE_ENV", "NOOSHARE_TEST_DATABASE",
            "NOOSHARE_PRIMARY_WRITE_AUTHORIZED", "NOOSHARE_CONFIRM_PRIMARY_WRITE",
            "NOOSHARE_DEV_DDL_AUTHORIZED", "NOOSHARE_CONFIRM_DEV_DDL",
        }:
            monkeypatch.delenv(key, raising=False)


def _run(capsys, argv):
    code = main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _set_pg_env(monkeypatch, config):
    monkeypatch.setenv("NOOSHARE_ENV", config.environment)
    if config.environment == "test":
        monkeypatch.setenv("NOOSHARE_TEST_DATABASE", config.database)
    monkeypatch.setenv("PGHOST", config.host)
    monkeypatch.setenv("PGPORT", str(config.port))
    monkeypatch.setenv("PGUSER", config.user)
    monkeypatch.setenv("PGPASSWORD", config.password)
    monkeypatch.setenv("PGDATABASE", config.database)
    monkeypatch.setenv("PGCONNECT_TIMEOUT", str(config.connect_timeout))


def test_help_version_and_usage_error(capsys):
    code, out, err = _run(capsys, ["--help"])
    assert code == 0
    assert "config" in out and "migration" in out and "rustfs" in out
    assert err == ""
    code, out, _ = _run(capsys, ["--version"])
    assert code == 0
    assert "nooshare-core" in out
    code, _, err = _run(capsys, ["not-a-command"])
    assert code == 2
    assert "invalid choice" in err


def test_config_check_never_prints_secrets(monkeypatch, capsys):
    monkeypatch.setenv("PGHOST", "127.0.0.1")
    monkeypatch.setenv("PGPORT", "5432")
    monkeypatch.setenv("PGUSER", "nooshare")
    monkeypatch.setenv("PGPASSWORD", "pg-secret-value")
    monkeypatch.setenv("NOOSHARE_ENV", "primary")
    monkeypatch.setenv("RUSTFS_ENDPOINT", "http://localhost:9000")
    monkeypatch.setenv("RUSTFS_ACCESS_KEY", "access-secret-value")
    monkeypatch.setenv("RUSTFS_SECRET_KEY", "rustfs-secret-value")
    monkeypatch.setenv("RUSTFS_BUCKET", "nooshare")

    code, out, err = _run(capsys, ["config", "check", "--json"])
    assert code == 0
    assert err == ""
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["warnings"] == []
    assert payload["postgres"]["password_configured"] is True
    assert payload["rustfs"]["secret_key_configured"] is True
    for secret in (
        "pg-secret-value",
        "access-secret-value",
        "rustfs-secret-value",
    ):
        assert secret not in out
        assert secret not in err

    table_code, table_out, _ = _run(capsys, ["config", "check"])
    assert table_code == 0
    for secret in (
        "pg-secret-value",
        "access-secret-value",
        "rustfs-secret-value",
    ):
        assert secret not in table_out


def test_config_check_warnings_and_invalid_endpoint(monkeypatch, capsys):
    monkeypatch.setenv("PGHOST", "localhost")
    monkeypatch.setenv("PGUSER", "nooshare")
    monkeypatch.setenv("NOOSHARE_ENV", "primary")
    monkeypatch.delenv("PGPASSWORD", raising=False)
    monkeypatch.setenv("RUSTFS_ENDPOINT", "not-a-url")
    code, out, _ = _run(capsys, ["config", "check", "--json"])
    assert code == 1
    payload = json.loads(out)
    assert payload["ok"] is False
    assert any("endpoint" in item for item in payload["errors"])
    assert any("PGPASSWORD" in item for item in payload["warnings"])


def test_reference_commands(capsys):
    code, out, _ = _run(capsys, ["reference", "list", "--json"])
    assert code == 0
    payload = json.loads(out)
    assert payload["count"] == 2
    assert {item["kind"] for item in payload["datasets"]} == {"raw", "normalized"}

    code, out, _ = _run(capsys, ["reference", "list", "--kind", "raw"])
    assert code == 0
    assert "worldbank_countries_raw" in out

    code, out, _ = _run(capsys, ["reference", "verify", "--json"])
    assert code == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert all(item["ok"] for item in payload["results"])

    code, out, _ = _run(capsys, ["--json", "reference", "verify"])
    assert code == 0
    assert json.loads(out)["ok"] is True

    code, _, err = _run(capsys, ["reference", "verify", "missing-dataset", "--json"])
    assert code == 1
    assert "not found" in err


def test_db_check_and_inspect(disposable_database, monkeypatch, capsys):
    _set_pg_env(monkeypatch, disposable_database)
    code, out, err = _run(capsys, ["db", "check", "--json"])
    assert code == 0
    assert err == ""
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["target"]["database_configured"] is True
    if disposable_database.password:
        assert disposable_database.password not in out
    assert disposable_database.host not in out
    assert str(disposable_database.port) not in out

    code, out, _ = _run(capsys, ["db", "inspect", "--json"])
    assert code == 0
    payload = json.loads(out)
    assert payload["database"] == disposable_database.database
    assert "public" in payload["schemas"]


def test_db_check_failure_is_sanitized(monkeypatch, capsys):
    monkeypatch.setenv("PGHOST", "127.0.0.1")
    monkeypatch.setenv("PGPORT", "1")
    monkeypatch.setenv("PGUSER", "nooshare")
    monkeypatch.setenv("PGPASSWORD", "never-print-this-password")
    monkeypatch.setenv("NOOSHARE_ENV", "primary")
    monkeypatch.setenv("PGCONNECT_TIMEOUT", "1")
    code, out, err = _run(capsys, ["db", "check", "--json"])
    assert code == 1
    assert out == ""
    assert "never-print-this-password" not in err
    payload = json.loads(err)
    assert payload["ok"] is False
    assert "connection failed" in payload["error"].lower()


def test_rustfs_commands(monkeypatch, capsys):
    # NOOSHARE_ENV is required to construct Settings at all (PostgresConfig is
    # built eagerly), even though the rustfs commands never touch PostgreSQL.
    monkeypatch.setenv("NOOSHARE_ENV", "dev")
    monkeypatch.setenv("RUSTFS_ENDPOINT", "http://s3.amazonaws.com")
    monkeypatch.setenv("RUSTFS_ACCESS_KEY", "cli-access-key")
    monkeypatch.setenv("RUSTFS_SECRET_KEY", "cli-secret-key")
    monkeypatch.setenv("RUSTFS_BUCKET", "cli-bucket")
    with mock_aws():
        raw = boto3.client(
            "s3",
            endpoint_url="http://s3.amazonaws.com",
            aws_access_key_id="cli-access-key",
            aws_secret_access_key="cli-secret-key",
            region_name="us-east-1",
            config=BotocoreConfig(signature_version="s3v4", s3={"addressing_style": "path"}),
        )
        raw.create_bucket(Bucket="cli-bucket")
        code, out, err = _run(capsys, ["rustfs", "check", "--json"])
        assert code == 0
        assert err == ""
        payload = json.loads(out)
        assert payload["ok"] is True
        assert payload["bucket_configured"] is True
        assert payload["endpoint_configured"] is True
        assert "cli-access-key" not in out
        assert "cli-secret-key" not in out
        assert "s3.amazonaws.com" not in out

        code, out, _ = _run(capsys, ["rustfs", "buckets", "--json"])
        assert code == 0
        payload = json.loads(out)
        assert "cli-bucket" in [item["name"] for item in payload["buckets"]]



def test_migration_commands(disposable_database, monkeypatch, capsys):
    _set_pg_env(monkeypatch, disposable_database)

    code, out, err = _run(capsys, ["migration", "current", "--json"])
    assert code == 0
    assert err == ""
    payload = json.loads(out)
    assert payload["histories"]["warehouse"]["current"] is None
    assert payload["histories"]["finance"]["current"] is None

    code, out, _ = _run(
        capsys, ["migration", "history", "--history", "finance", "--json"]
    )
    assert code == 0
    payload = json.loads(out)
    assert payload["history"] == "finance"
    assert [item["revision"] for item in payload["revisions"]] == [
        "0001_finance_schema"
    ]

    code, out, _ = _run(capsys, ["migration", "upgrade", "--json"])
    assert code == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["histories"]["warehouse"]["current"] == "0021_core_shape_parity"
    assert payload["histories"]["finance"]["current"] == "0001_finance_schema"

    code, out, _ = _run(
        capsys, ["migration", "current", "--history", "finance", "--json"]
    )
    assert code == 0
    assert json.loads(out)["current"] == "0001_finance_schema"

    code, out, _ = _run(
        capsys, ["migration", "downgrade", "base", "--history", "finance", "--json"]
    )
    assert code == 0
    assert json.loads(out)["current"] is None

    code, out, _ = _run(
        capsys, ["migration", "downgrade", "base", "--history", "warehouse", "--json"]
    )
    assert code == 0
    assert json.loads(out)["current"] is None

    code, out, _ = _run(capsys, ["migration", "upgrade", "--history", "finance"])
    assert code == 0
    assert "upgraded to head" in out


def test_help_version_and_usage_error_does_not_mention_tunnel(capsys):
    code, out, err = _run(capsys, ["--help"])
    assert code == 0
    assert "tunnel" not in out
    assert err == ""
