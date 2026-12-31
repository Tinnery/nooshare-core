"""Opt-in, sanitized telemetry for historical PostgreSQL read batches.

The diagnostics are disabled by default and enabled only by the owner-authorized
Pro historical-backtest workflow. Never include a DSN, credentials, bind values,
listing identifiers, SQL text, or raw exception messages in these events.
"""

from __future__ import annotations

import json
import os
from time import perf_counter
from typing import Any

_ENV_FLAG = "NOOSHARE_PG_READ_DIAGNOSTICS"
_EVENT_PREFIX = "NOOSHARE_PG_READ_DIAGNOSTIC="


def diagnostics_enabled() -> bool:
    """Whether structured read diagnostics are explicitly enabled."""
    return os.environ.get(_ENV_FLAG) == "1"


def emit_read_diagnostic(event: str, **fields: Any) -> None:
    """Emit one machine-readable event containing only caller-approved fields."""
    if not diagnostics_enabled():
        return
    payload = {"event": event, **fields}
    print(
        _EVENT_PREFIX + json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str),
        flush=True,
    )


def read_connection_identity(connection: Any) -> dict[str, Any]:
    """Read non-sensitive identity fields for the current PostgreSQL backend."""
    if not diagnostics_enabled():
        return {}
    started = perf_counter()
    try:
        row = connection.execute(
            """
            SELECT pg_backend_pid() AS backend_pid,
                   pg_postmaster_start_time()::text AS postmaster_started_at,
                   current_setting('server_version') AS server_version
            """
        ).fetchone()
    except Exception as exc:  # noqa: BLE001 - diagnostics must preserve the original error
        emit_read_diagnostic(
            "connection_identity_failed",
            exception_type=type(exc).__name__,
            sqlstate=getattr(exc, "sqlstate", None),
            elapsed_ms=round((perf_counter() - started) * 1000, 3),
        )
        raise
    if row is None:
        return {}
    return {
        "backend_pid": row[0],
        "postmaster_started_at": str(row[1]),
        "server_version": str(row[2]),
    }
