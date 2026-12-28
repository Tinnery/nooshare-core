"""CLI tests (unit + disposable local database + moto/tunnel integration)."""

from __future__ import annotations

import json
import os
import socket
import stat
from pathlib import Path

import boto3
import pytest
from botocore.config import Config as BotocoreConfig
from moto import mock_aws

from nooshare_core.cli import main

pytestmark = pytest.mark.integration_mock

FAKE_STUNNEL = r"""#!/usr/bin/env python3
import re
import signal
import socket
import sys
import time

config_path = sys.argv[1]
text = open(config_path, encoding="utf-8").read()
match = re.search(r"accept\s*=\s*([^:]+):(\d+)", text)
host, port = match.group(1), int(match.group(2))
sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.bind((host, port))
sock.listen(5)

def stop(*args):
    try:
        sock.close()
    finally:
        sys.exit(0)

signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
while True:
    time.sleep(0.2)
"""


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.startswith(("STUNNEL_", "RUSTFS_", "PG")) or key in {
            "NOOSHARE_ENV", "NOOSHARE_TEST_DATABASE",
            "NOOSHARE_PRIMARY_WRITE_AUTHORIZED", "NOOSHARE_CONFIRM_PRIMARY_WRITE",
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


def _fake_binary(tmp_path: Path) -> Path:
    script = tmp_path / "fake_stunnel"
    script.write_text(FAKE_STUNNEL, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_help_version_and_usage_error(capsys):
    code, out, err = _run(capsys, ["--help"])
    assert code == 0
    assert "config" in out and "migration" in out and "tunnel" in out and "rustfs" in out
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
    monkeypatch.setenv("STUNNEL_HOST", "127.0.0.1")
    monkeypatch.setenv("STUNNEL_PORT", "27002")
    monkeypatch.setenv("STUNNEL_PSK_IDENTITY", "k-ci")
    monkeypatch.setenv("STUNNEL_PSK_KEY", "psk-secret-value")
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
    assert payload["stunnel"]["psk_key_configured"] is True
    assert payload["rustfs"]["secret_key_configured"] is True
    for secret in (
        "pg-secret-value",
        "psk-secret-value",
        "access-secret-value",
        "rustfs-secret-value",
    ):
        assert secret not in out
        assert secret not in err

    table_code, table_out, _ = _run(capsys, ["config", "check"])
    assert table_code == 0
    for secret in (
        "pg-secret-value",
        "psk-secret-value",
        "access-secret-value",
        "rustfs-secret-value",
    ):
        assert secret not in table_out


def test_config_check_warnings_and_invalid_endpoint(monkeypatch, capsys):
    monkeypatch.setenv("PGHOST", "localhost")
    monkeypatch.setenv("PGUSER", "nooshare")
    monkeypatch.setenv("NOOSHARE_ENV", "primary")
    monkeypatch.delenv("PGPASSWORD", raising=False)
    monkeypatch.setenv("STUNNEL_HOST", "127.0.0.1")
    monkeypatch.setenv("STUNNEL_PG_SNI", "pg.noos.com")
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
    monkeypatch.setenv("PGDATABASE", "nooshare")
    monkeypatch.setenv("PGCONNECT_TIMEOUT", "1")
    code, out, err = _run(capsys, ["db", "check", "--json"])
    assert code == 1
    assert out == ""
    assert "never-print-this-password" not in err
    payload = json.loads(err)
    assert payload["ok"] is False
    assert "connection failed" in payload["error"].lower()


def test_rustfs_commands(monkeypatch, capsys):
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


def test_tunnel_commands(tmp_path, monkeypatch, capsys):
    binary = _fake_binary(tmp_path)
    port = _free_port()
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("STUNNEL_HOST", "127.0.0.1")
    monkeypatch.setenv("STUNNEL_PORT", "27002")
    monkeypatch.setenv("STUNNEL_PSK_IDENTITY", "k-ci")
    monkeypatch.setenv("STUNNEL_PSK_KEY", "cli-psk-secret")
    monkeypatch.setenv("STUNNEL_PG_SNI", "pg.noos.com")
    monkeypatch.setenv("STUNNEL_LOCAL_PG_PORT", str(port))
    monkeypatch.setenv("STUNNEL_BINARY", str(binary))
    monkeypatch.setenv("STUNNEL_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("STUNNEL_STARTUP_TIMEOUT", "5")

    code, out, err = _run(capsys, ["tunnel", "status", "--json"])
    assert code == 1
    assert json.loads(out)["running"] is False

    code, out, err = _run(capsys, ["tunnel", "start", "--json"])
    assert code == 0
    assert "cli-psk-secret" not in out and "cli-psk-secret" not in err
    payload = json.loads(out)
    assert payload["running"] is True
    assert payload["ready"] is True

    code, _, err = _run(capsys, ["tunnel", "start", "--json"])
    assert code == 1
    assert "already running" in err.lower()
    assert "cli-psk-secret" not in err

    code, out, _ = _run(capsys, ["tunnel", "status", "--json"])
    assert code == 0
    assert json.loads(out)["ready"] is True

    code, out, err = _run(capsys, ["tunnel", "stop", "--json"])
    assert code == 0
    assert json.loads(out)["stopped"] is True
    assert not (runtime / "stunnel.psk").exists()

    code, out, _ = _run(capsys, ["tunnel", "status", "--json"])
    assert code == 1
    assert json.loads(out)["running"] is False


def test_migration_commands(disposable_database, monkeypatch, capsys):
    _set_pg_env(monkeypatch, disposable_database)

    code, out, err = _run(capsys, ["migration", "current", "--json"])
    assert code == 0
    assert err == ""
    assert json.loads(out)["current"] is None

    code, out, _ = _run(capsys, ["migration", "history", "--json"])
    assert code == 0
    revisions = json.loads(out)["revisions"]
    assert [item["revision"] for item in revisions] == ["0001_finance_schema"]

    code, out, _ = _run(capsys, ["migration", "upgrade", "--json"])
    assert code == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["current"] == "0001_finance_schema"

    code, out, _ = _run(capsys, ["migration", "current", "--json"])
    assert code == 0
    assert json.loads(out)["current"] == "0001_finance_schema"

    code, out, _ = _run(capsys, ["migration", "downgrade", "base", "--json"])
    assert code == 0
    assert json.loads(out)["current"] is None

    code, _, _ = _run(capsys, ["migration", "upgrade", "head"])
    assert code == 0
