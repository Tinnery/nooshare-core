"""High-level stunnel tunnel manager: start, stop, status and readiness checks."""

from __future__ import annotations

import logging
import os
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import TunnelConfig
from .exceptions import (
    TunnelAlreadyRunningError,
    TunnelError,
    TunnelPortInUseError,
    TunnelProcessExitedError,
    TunnelReadinessError,
)
from .process import ProcessManager

logger = logging.getLogger(__name__)


def check_tcp_readiness(host: str, port: int, *, timeout: float = 2.0) -> bool:
    """Return True when a TCP connection to host:port succeeds."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


@dataclass(frozen=True, slots=True)
class TunnelStatus:
    running: bool
    ready: bool
    pid: int | None
    local_host: str
    local_port: int
    runtime_dir: str
    state: str
    log_path: str
    exit_code: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "ready": self.ready,
            "pid": self.pid,
            "local_host": self.local_host,
            "local_port": self.local_port,
            "runtime_dir": self.runtime_dir,
            "state": self.state,
            "log_path": self.log_path,
            "exit_code": self.exit_code,
        }


class TunnelManager:
    """Manage the lifecycle of a local stunnel client process."""

    def __init__(
        self, config: TunnelConfig, *, process_manager: ProcessManager | None = None
    ) -> None:
        self.config = config
        self.config.validate()
        self.runtime_dir = Path(config.runtime_dir)
        self.psk_path = config.psk_path
        self.config_path = config.config_path
        self.log_path = config.log_path
        self.pid_path = config.pid_path
        self._process = process_manager or ProcessManager(
            self.runtime_dir, stop_timeout=config.stop_timeout
        )

    @classmethod
    def from_settings(cls, settings: Any) -> "TunnelManager":
        return cls(TunnelConfig.from_settings(settings))

    def _sanitize(self, text: str) -> str:
        if self.config.psk_key:
            text = text.replace(self.config.psk_key, "<redacted>")
        return text

    def _write_secret_file(self, path: Path, content: str) -> None:
        flags = os.O_CREAT | os.O_WRONLY | os.O_TRUNC
        fd = os.open(path, flags, 0o600)
        try:
            os.write(fd, content.encode("utf-8"))
        finally:
            os.close(fd)
        try:
            path.chmod(0o600)
        except OSError:
            pass

    def _prepare_runtime_files(self) -> None:
        self._process.ensure_runtime_dir()
        self._write_secret_file(self.psk_path, self.config.psk_line + "\n")
        self._write_secret_file(self.config_path, self.config.render_stunnel_config())

    def _cleanup_secret_files(self) -> None:
        for path in (self.psk_path, self.config_path):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass

    def _port_bindable(self) -> bool:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.config.local_host, self.config.local_pg_port))
            return True
        except OSError:
            return False
        finally:
            sock.close()

    def _readiness(self) -> bool:
        return check_tcp_readiness(self.config.local_host, self.config.local_pg_port, timeout=0.5)

    def _status_locked(self) -> TunnelStatus:
        info = self._process.status()
        running = info.running
        ready = self._readiness() if running else False
        state = "running" if running and ready else "starting" if running else "stopped"
        if not running and (info.exit_code is not None or info.stale_pid):
            state = "exited"
        return TunnelStatus(
            running=running,
            ready=ready,
            pid=info.pid,
            local_host=self.config.local_host,
            local_port=self.config.local_pg_port,
            runtime_dir=str(self.runtime_dir),
            state=state,
            log_path=str(self.log_path),
            exit_code=info.exit_code,
        )

    def status(self) -> TunnelStatus:
        with self._process.lock():
            return self._status_locked()

    def check_readiness(self, *, timeout: float = 2.0) -> bool:
        return check_tcp_readiness(
            self.config.local_host, self.config.local_pg_port, timeout=timeout
        )

    def _wait_until_ready(self) -> None:
        deadline = time.monotonic() + self.config.startup_timeout
        while time.monotonic() < deadline:
            code = self._process.poll()
            if code is not None:
                tail = self._sanitize(self._process.read_log_tail())
                raise TunnelProcessExitedError(
                    f"Tunnel process exited during startup with code {code}",
                    returncode=code,
                    log_tail=tail,
                )
            if self._readiness():
                return
            time.sleep(0.05)
        code = self._process.poll()
        if code is not None:
            tail = self._sanitize(self._process.read_log_tail())
            raise TunnelProcessExitedError(
                f"Tunnel process exited during startup with code {code}",
                returncode=code,
                log_tail=tail,
            )
        raise TunnelReadinessError(
            f"Tunnel did not become ready on "
            f"{self.config.local_host}:{self.config.local_pg_port} "
            f"within {self.config.startup_timeout:.1f}s"
        )

    def start(self) -> TunnelStatus:
        self.config.validate()
        self._process.ensure_runtime_dir()
        with self._process.lock():
            current = self._process.status()
            if current.running:
                raise TunnelAlreadyRunningError(f"Tunnel is already running (pid {current.pid})")
            if self._port_bindable() is False or self._readiness():
                raise TunnelPortInUseError(
                    f"Local port {self.config.local_pg_port} is already in use"
                )
            self._prepare_runtime_files()
            try:
                self._process.spawn(
                    [self.config.binary, str(self.config_path)],
                    marker=str(self.config_path),
                )
                self._wait_until_ready()
            except BaseException:
                self._process.terminate(timeout=self.config.stop_timeout)
                self._cleanup_secret_files()
                raise
            status = self._status_locked()
            logger.info(
                "Tunnel started pid=%s local=%s:%s",
                status.pid,
                status.local_host,
                status.local_port,
            )
            return status

    def stop(self) -> bool:
        with self._process.lock():
            try:
                stopped = self._process.terminate(timeout=self.config.stop_timeout)
            finally:
                self._cleanup_secret_files()
            if stopped:
                logger.info("Tunnel stopped")
            return stopped

    def restart(self) -> TunnelStatus:
        self.stop()
        return self.start()

    def __enter__(self) -> "TunnelManager":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            self.stop()
        except TunnelError:
            pass
