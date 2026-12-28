#!/usr/bin/env python3
"""CI adapter for the reusable nooshare_data.tunnel module.

Uses only the Python standard library plus the local package so it can run in
lightweight CI jobs before runtime dependencies are installed.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from nooshare_data.tunnel import TunnelConfig, TunnelManager  # noqa: E402


def _config_from_env() -> TunnelConfig:
    raw_psk = os.environ.get("STUNNEL_PSK", "")
    if not re.fullmatch(r"[^:\r\n]+:[^\r\n]+", raw_psk):
        raise SystemExit("STUNNEL_PSK_MISSING_OR_INVALID")
    identity, key = raw_psk.split(":", 1)
    host = os.environ.get("STUNNEL_HOST", "").strip()
    if not host:
        raise SystemExit("STUNNEL_HOST_MISSING")
    return TunnelConfig(
        host=host,
        port=int(os.environ.get("STUNNEL_PORT", "27002")),
        psk_identity=identity,
        psk_key=key,
        pg_sni=os.environ.get("STUNNEL_PG_SNI", "pg.noos.com"),
        local_host="127.0.0.1",
        local_pg_port=int(os.environ.get("STUNNEL_LOCAL_PORT", "15432")),
        binary=os.environ.get("STUNNEL_BINARY", "stunnel"),
        runtime_dir=Path(os.environ.get("STUNNEL_RUNTIME_DIR", "/tmp/nooshare-tunnel")),
        startup_timeout=float(os.environ.get("STUNNEL_STARTUP_TIMEOUT", "20")),
    )


def main(argv: list[str]) -> int:
    action = argv[1] if len(argv) > 1 else "status"
    manager = TunnelManager(_config_from_env())
    if action == "start":
        status = manager.start()
        print(f"STUNNEL_STARTED pid={status.pid} local={status.local_host}:{status.local_port}")
        return 0
    if action == "stop":
        stopped = manager.stop()
        print(f"STUNNEL_STOPPED stopped={stopped}")
        return 0
    if action == "status":
        status = manager.status()
        print(f"STUNNEL_STATUS running={status.running} ready={status.ready} pid={status.pid}")
        return 0 if status.running and status.ready else 1
    raise SystemExit(f"Unknown action: {action}")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
