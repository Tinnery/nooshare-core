"""Owner-issued encrypted Pro PostgreSQL request runner."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import psycopg

from nooshare_core.config import DEV_DATABASE, PRIMARY_DATABASE, PostgresConfig, load_settings
from nooshare_core.warehouse.executor.request_execution import (
    PROBE_SQL_MARKER,
    ExecutionError,
    execute_request,
    validate_request,
)
from nooshare_core.warehouse.executor.request_crypto import (
    RequestCryptoError,
    assert_private_key_matches_public_file,
    encrypt_result,
    parse_issue_body,
    decrypt_request,
)
from nooshare_core.warehouse.executor.sql_policy import SQLPolicyError, validate_sql


AUDIT_ISSUE_TARGETS = {
    "[pro-pg-audit:primary]": ("primary", PRIMARY_DATABASE),
    "[pro-pg-audit:stable]": ("audit", "nooshare_stable"),
    "[pro-pg-audit:validation]": ("audit", "nooshare_validation"),
}


def resolve_issue_target(title: str) -> tuple[str, str, bool]:
    """Resolve an exact issue title to one supported database target."""
    if title.startswith("[pro-pg-execute]"):
        return "dev", DEV_DATABASE, False
    target = AUDIT_ISSUE_TARGETS.get(title)
    if target is None:
        raise ExecutionError("REQUEST_TITLE_NOT_AUTHORIZED")
    return target[0], target[1], True


def validate_issue_target(
    title: str,
    request: dict[str, Any],
    postgres: PostgresConfig,
    *,
    audit_only_flag: str | None = None,
) -> None:
    """Bind the owner issue title, runtime selector, and exact database identity."""
    expected_environment, expected_database, audit_only = resolve_issue_target(title)
    if postgres.environment != expected_environment or postgres.database != expected_database:
        raise ExecutionError("ISSUE_DATABASE_TARGET_MISMATCH")
    expected_flag = "1" if audit_only else "0"
    observed_flag = audit_only_flag if audit_only_flag is not None else os.environ.get("NOOSHARE_AUDIT_ONLY", "0")
    if observed_flag != expected_flag:
        raise ExecutionError("ISSUE_AUDIT_MODE_MISMATCH")
    if audit_only and (request.get("mode") != "read" or request.get("commit", False)):
        raise ExecutionError("AUDIT_REQUEST_MUST_BE_READ_ONLY")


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
    title = str(issue.get("title", ""))
    if not title.startswith("[pro-pg-execute]") and title not in AUDIT_ISSUE_TARGETS:
        raise ValueError("REQUEST_TITLE_NOT_AUTHORIZED")
    return issue


def _write_manifest(output_dir: Path, manifest: dict[str, Any]) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "manifest.json").write_text(
        json.dumps(manifest, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def postgres_failure_code(error: psycopg.Error) -> str:
    """Return a safe PostgreSQL error code without exposing its message."""
    error_type = type(error).__name__.upper()
    sqlstate = error.sqlstate or "UNKNOWN"
    return "POSTGRES_" + error_type + "_SQLSTATE_" + sqlstate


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
        if request["mode"] == "probe":
            if request["sql"] != PROBE_SQL_MARKER:
                raise ExecutionError("PROBE_SQL_MARKER_INVALID")
            statement_type = "TEMP_TABLE_ROUNDTRIP_PROBE"
        else:
            statement = validate_sql(request["sql"], request["mode"])
            statement_type = statement["statement_type"]

        postgres = load_settings().postgres
        validate_issue_target(str(issue.get("title", "")), request, postgres)
        connection_config = postgres.psycopg_kwargs()
        result = execute_request(
            connection_config,
            request,
            statement_type,
            expected_database=postgres.database,
        )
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
        failure_code = postgres_failure_code(error)
        status = "failed"
        print(f"PRO_PG_EXECUTION_FAILED code={failure_code}")
    except Exception as error:
        # Expose only the exception class, never its message or traceback.
        # This allows operational diagnosis without leaking connection details.
        failure_code = f"INTERNAL_ERROR_{type(error).__name__}"
        status = "failed"
        print(f"PRO_PG_EXECUTION_FAILED code={failure_code}")

    if status != "success" and result_public_key_b64:
        try:
            error_payload = {
                "schema_version": "nooshare-core.pg-execute.result.v1",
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
            "schema_version": "nooshare-core.pg-execute.manifest.v1",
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
