"""Tunnel manager tests (unit + local fake-process integration)."""

from __future__ import annotations

import os
import shutil
import signal
import socket
import stat
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

import importlib.util
from pathlib import Path as _Path

_SCRIPT = _Path(__file__).resolve().parents[1] / "scripts" / "ci" / "pro_tunnel.py"
_spec = importlib.util.spec_from_file_location("pro_tunnel_ci", _SCRIPT)
assert _spec is not None and _spec.loader is not None
_ci = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _ci
_spec.loader.exec_module(_ci)
TunnelAlreadyRunningError = _ci.TunnelAlreadyRunningError
TunnelConfig = _ci.TunnelConfig
TunnelConfigurationError = _ci.TunnelConfigurationError
TunnelManager = _ci.TunnelManager
TunnelPortInUseError = _ci.TunnelPortInUseError
TunnelProcessExitedError = _ci.TunnelProcessExitedError
TunnelReadinessError = _ci.TunnelReadinessError
check_tcp_readiness = _ci.check_tcp_readiness

pytestmark = pytest.mark.integration_mock

FAKE_STUNNEL = r"""#!/usr/bin/env python3
import os
import re
import signal
import socket
import sys
import time

if os.environ.get("FAKE_STUNNEL_EXIT_CODE"):
    sys.stderr.write("simulated failure\n")
    sys.exit(int(os.environ["FAKE_STUNNEL_EXIT_CODE"]))

config_path = sys.argv[1]
text = open(config_path, encoding="utf-8").read()
match = re.search(r"accept\s*=\s*([^:]+):(\d+)", text)
if not match:
    sys.stderr.write("missing accept line\n")
    sys.exit(2)
host, port = match.group(1), int(match.group(2))

if os.environ.get("FAKE_STUNNEL_NEVER_READY"):
    while True:
        time.sleep(0.2)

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


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _fake_binary(tmp_path: Path) -> Path:
    script = tmp_path / "fake_stunnel"
    script.write_text(FAKE_STUNNEL, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


def _config(
    tmp_path: Path, binary: Path, *, port: int | None = None, timeout: float = 5.0
) -> TunnelConfig:
    return TunnelConfig(
        host="127.0.0.1",
        port=27002,
        psk_identity="k-ci",
        psk_key="secret-psk-value-123",
        pg_sni="pg.noos.com",
        local_host="127.0.0.1",
        local_pg_port=port or _free_port(),
        binary=str(binary),
        runtime_dir=tmp_path / "runtime",
        startup_timeout=timeout,
        stop_timeout=1.0,
    )


def test_config_render_hides_secret_and_validates(tmp_path):
    config = _config(tmp_path, Path("/bin/true"))
    rendered = config.render_stunnel_config()
    assert "secret-psk-value-123" not in rendered
    assert "PSKsecrets = " in rendered
    assert "connect = 127.0.0.1:27002" in rendered
    assert "sni = pg.noos.com" in rendered
    assert "secret-psk-value-123" not in repr(config)
    assert config.safe_dict()["psk_key_configured"] is True
    with pytest.raises(TunnelConfigurationError):
        TunnelConfig(psk_key="").validate()
    with pytest.raises(TunnelConfigurationError):
        TunnelConfig(psk_identity="bad:identity", psk_key="x").validate()
    with pytest.raises(TunnelConfigurationError):
        TunnelConfig(port=0, psk_key="x").validate()


def test_start_status_duplicate_stop_and_cleanup(tmp_path, monkeypatch):
    binary = _fake_binary(tmp_path)
    monkeypatch.delenv("FAKE_STUNNEL_EXIT_CODE", raising=False)
    monkeypatch.delenv("FAKE_STUNNEL_NEVER_READY", raising=False)
    config = _config(tmp_path, binary)
    manager = TunnelManager(config)

    assert manager.status().running is False
    status = manager.start()
    assert status.running is True
    assert status.ready is True
    assert status.pid is not None
    assert manager.check_readiness(timeout=1.0) is True
    assert check_tcp_readiness("127.0.0.1", config.local_pg_port, timeout=1.0) is True

    psk_path = config.psk_path
    assert psk_path.exists()
    assert stat.S_IMODE(psk_path.stat().st_mode) == 0o600
    assert "secret-psk-value-123" in psk_path.read_text(encoding="utf-8")
    assert stat.S_IMODE(config.config_path.stat().st_mode) == 0o600
    assert "secret-psk-value-123" not in config.config_path.read_text(encoding="utf-8")

    second_manager = TunnelManager(config)
    with pytest.raises(TunnelAlreadyRunningError):
        second_manager.start()
    assert second_manager.status().pid == status.pid
    assert psk_path.exists()

    stopped = manager.stop()
    assert stopped is True
    assert manager.status().running is False
    assert manager.status().ready is False
    assert not psk_path.exists()
    assert not config.config_path.exists()
    assert not config.pid_path.exists()
    assert check_tcp_readiness("127.0.0.1", config.local_pg_port, timeout=0.3) is False
    assert manager.stop() is False


def test_abnormal_exit_during_startup_is_detected(tmp_path, monkeypatch):
    binary = _fake_binary(tmp_path)
    monkeypatch.setenv("FAKE_STUNNEL_EXIT_CODE", "7")
    config = _config(tmp_path, binary, timeout=2.0)
    manager = TunnelManager(config)
    with pytest.raises(TunnelProcessExitedError) as error:
        manager.start()
    assert error.value.returncode == 7
    assert not config.psk_path.exists()
    assert not config.config_path.exists()
    assert manager.status().running is False


def test_readiness_timeout_cleans_up_process(tmp_path, monkeypatch):
    binary = _fake_binary(tmp_path)
    monkeypatch.delenv("FAKE_STUNNEL_EXIT_CODE", raising=False)
    monkeypatch.setenv("FAKE_STUNNEL_NEVER_READY", "1")
    config = _config(tmp_path, binary, timeout=0.4)
    manager = TunnelManager(config)
    started = time.monotonic()
    with pytest.raises(TunnelReadinessError):
        manager.start()
    assert time.monotonic() - started < 3.0
    assert manager.status().running is False
    assert not config.psk_path.exists()
    assert not config.config_path.exists()
    assert not config.pid_path.exists()


def test_port_in_use_is_rejected(tmp_path, monkeypatch):
    binary = _fake_binary(tmp_path)
    monkeypatch.delenv("FAKE_STUNNEL_EXIT_CODE", raising=False)
    monkeypatch.delenv("FAKE_STUNNEL_NEVER_READY", raising=False)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    try:
        port = listener.getsockname()[1]
        config = _config(tmp_path, binary, port=port)
        manager = TunnelManager(config)
        with pytest.raises(TunnelPortInUseError):
            manager.start()
        assert not config.psk_path.exists()
    finally:
        listener.close()


def test_status_detects_abnormal_exit_after_start(tmp_path, monkeypatch):
    binary = _fake_binary(tmp_path)
    monkeypatch.delenv("FAKE_STUNNEL_EXIT_CODE", raising=False)
    monkeypatch.delenv("FAKE_STUNNEL_NEVER_READY", raising=False)
    config = _config(tmp_path, binary)
    manager = TunnelManager(config)
    status = manager.start()
    assert status.pid is not None
    os.kill(status.pid, signal.SIGKILL)
    deadline = time.monotonic() + 3.0
    final = manager.status()
    while time.monotonic() < deadline and final.running:
        time.sleep(0.05)
        final = manager.status()
    assert final.running is False
    assert final.state == "exited"
    assert final.exit_code is not None
    manager.stop()
    assert not config.psk_path.exists()


@pytest.mark.integration_local
def test_real_stunnel_binary_config_start_and_stop(tmp_path):
    binary = shutil.which("stunnel") or shutil.which("stunnel4")
    if not binary:
        pytest.skip("stunnel binary not installed")
    config = replace(
        _config(tmp_path, Path(binary)),
        psk_key="0123456789abcdef0123456789abcdef",
        host="127.0.0.1",
        port=1,
    )
    manager = TunnelManager(config)
    try:
        status = manager.start()
        assert status.running is True and status.ready is True
        log_text = config.log_path.read_text(encoding="utf-8", errors="replace")
        assert "Configuration successful" in log_text
        assert config.psk_key not in log_text
        assert manager.stop() is True
        assert manager.status().running is False
        assert not config.psk_path.exists()
    finally:
        manager.stop()


def test_from_settings_maps_stunnel_config(tmp_path):
    class SettingsLike:
        host = "127.0.0.1"
        port = 27002
        psk_identity = "id"
        psk_key = "key"
        pg_sni = "pg.noos.com"
        local_pg_port = 15432
        binary = sys.executable
        runtime_dir = str(tmp_path / "runtime")
        startup_timeout = 3.0
        stop_timeout = 1.0

    config = TunnelConfig.from_settings(SettingsLike())
    assert config.runtime_dir == tmp_path / "runtime"
    assert config.binary == sys.executable
    assert config.psk_key == "key"
