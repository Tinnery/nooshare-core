"""Owner-issued encrypted Pro PostgreSQL request runner."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

import psycopg

from nooshare_data.executor.postgres import ExecutionError, execute_request, validate_request
from nooshare_data.executor.request_crypto import (
    RequestCryptoError,
    assert_private_key_matches_public_file,
    encrypt_result,
    parse_issue_body,
    decrypt_request,
)
from nooshare_data.executor.sql_policy import SQLPolicyError, validate_sql


def _safe_event() -> dict[str, Any]:
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    if not event_path:
        raise ValueError("GITHUB_EVENT_PATH_MISSING")
    event = json.loads(Path(event_path).read_text(encoding="utf-8"))
    issue = event.get("issue") if isinstance(event, dict) else None
    if not isinstance(issue, dict):
        raise ValueError("OWNER_ISSUE_EVENT_REQUIRED")
    if (issue.get("user") or {}).get("login") != "Tinnery":
        raise ValueError("REQUEST_ACTOR_NOT_AUTHORIZED")
    if not str(issue.get("title", "")).startswith("[pro-pg-execute]"):
        raise ValueError("REQUEST_TITLE_NOT_AUTHORIZED")
    return issue


def _write_manifest(output_dir: Path, manifest: dict[str, Any]) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "manifest.json").write_text(
        json.dumps(manifest, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def _postgres_connection_config() -> dict[str, Any]:
    """Build an explicit password-authenticated connection using the Actions secret."""
    password = os.environ.get("PRO_PG_PASSWORD", "")
    if not password:
        raise ExecutionError("PRO_PG_PASSWORD_MISSING")
    return {
        "host": os.environ.get("PGHOST", "127.0.0.1"),
        "port": int(os.environ.get("PGPORT", "15432")),
        "user": os.environ.get("PGUSER", "nooshare"),
        "dbname": os.environ.get("PGDATABASE", "nooshare"),
        "password": password,
        "passfile": "/dev/null",
    }


def main() -> int:
    output_dir = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "pro-pg-execute"
    output_dir.mkdir(parents=True, exist_ok=True)
    result_path = output_dir / "result.enc"
    request_id = "unavailable"
    status = "failed"
    result_public_key_b64 = ""
    encrypted_result = False
    failure_code = "EXECUTION_FAILED"

    try:
        issue = _safe_event()
        encrypted_request, result_public_key_b64 = parse_issue_body(issue.get("body") or "")
        private_key_value = os.environ.get("PRO_PG_REQUEST_PRIVATE_KEY", "")
        public_key_path = Path(__file__).with_name("pro_pg_request_public.pem")
        assert_private_key_matches_public_file(private_key_value, public_key_path)
        decrypted = decrypt_request(encrypted_request, private_key_value)
        request = validate_request(decrypted)
        request_id = request["request_id"]
        statement = validate_sql(request["sql"], request["mode"])

        connection_config = _postgres_connection_config()
        result = execute_request(connection_config, request, statement["statement_type"])
        result_bytes = encrypt_result(result, result_public_key_b64)
        result_path.write_bytes(result_bytes)
        encrypted_result = True
        status = "success"
        failure_code = ""
        print(f"PRO_PG_EXECUTION_COMPLETE request_id={request_id} mode={request['mode']}")
    except (RequestCryptoError, ExecutionError, SQLPolicyError) as error:
        failure_code = error.code
        status = "failed"
        print(f"PRO_PG_EXECUTION_FAILED code={failure_code}")
    except psycopg.Error as error:
        failure_code = f"POSTGRES_SQLSTATE_{error.sqlstate or 'UNKNOWN'}"
        status = "failed"
        print(f"PRO_PG_EXECUTION_FAILED code={failure_code}")
    except Exception:
        failure_code = "INTERNAL_ERROR"
        status = "failed"
        print("PRO_PG_EXECUTION_FAILED code=INTERNAL_ERROR")

    if status != "success" and result_public_key_b64:
        try:
            error_payload = {
                "schema_version": "nooshare-data.pg-execute.result.v1",
                "request_id": request_id,
                "status": "failed",
                "error_code": failure_code,
            }
            result_bytes = encrypt_result(error_payload, result_public_key_b64)
            result_path.write_bytes(result_bytes)
            encrypted_result = True
        except Exception:
            encrypted_result = False

    digest = hashlib.sha256(result_path.read_bytes()).hexdigest() if result_path.exists() else None
    _write_manifest(
        output_dir,
        {
            "schema_version": "nooshare-data.pg-execute.manifest.v1",
            "request_id": request_id,
            "status": status,
            "error_code": failure_code or None,
            "encrypted_result": encrypted_result,
            "result_sha256": digest,
            "result_bytes": result_path.stat().st_size if result_path.exists() else 0,
        },
    )
    return 0 if status == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
