"""Process lifecycle primitives for the tunnel manager."""

from __future__ import annotations

import errno
import fcntl
import os
import signal
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .exceptions import TunnelAlreadyRunningError, TunnelError, TunnelStopError


@dataclass(frozen=True, slots=True)
class ProcessInfo:
    pid: int | None
    running: bool
    exit_code: int | None = None
    stale_pid: bool = False


class ProcessManager:
    """Manage a single detached process identified by a runtime-dir PID file."""

    def __init__(self, runtime_dir: Path, *, stop_timeout: float = 5.0) -> None:
        self.runtime_dir = Path(runtime_dir)
        self.stop_timeout = stop_timeout
        self.pid_path = self.runtime_dir / "stunnel.pid"
        self.log_path = self.runtime_dir / "stunnel.log"
        self.lock_path = self.runtime_dir / "tunnel.lock"
        self._handle: subprocess.Popen[bytes] | None = None
        self._marker: str | None = str(self.runtime_dir / "stunnel.conf")

    def ensure_runtime_dir(self) -> None:
        self.runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            self.runtime_dir.chmod(0o700)
        except OSError:
            pass

    @contextmanager
    def lock(self) -> Iterator[None]:
        self.ensure_runtime_dir()
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.chmod(self.lock_path, 0o600)
        except OSError:
            pass
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def read_pid(self) -> int | None:
        try:
            raw = self.pid_path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None
        except OSError:
            return None
        try:
            pid = int(raw)
        except ValueError:
            return None
        return pid if pid > 0 else None

    def write_pid(self, pid: int) -> None:
        self.ensure_runtime_dir()
        fd = os.open(self.pid_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        try:
            os.write(fd, f"{pid}\n".encode("ascii"))
        finally:
            os.close(fd)
        try:
            self.pid_path.chmod(0o600)
        except OSError:
            pass

    def _remove_pid_file(self) -> None:
        try:
            self.pid_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError as exc:
            if exc.errno == errno.ESRCH:
                return False
            return True
        # Treat zombies as no longer running.
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            fields = stat.rsplit(")", 1)[-1].split()
            if fields and fields[0] == "Z":
                return False
        except OSError:
            pass
        return True

    def _pid_matches_marker(self, pid: int, marker: str | None) -> bool:
        if not marker:
            return True
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            # /proc unavailable or unreadable: fall back to existence check.
            return True
        if not raw:
            return False
        args = [item.decode("utf-8", errors="replace") for item in raw.split(b"\x00") if item]
        return marker in args or any(marker in item for item in args)

    def status(self) -> ProcessInfo:
        exit_code = self._handle.poll() if self._handle is not None else None
        pid = self.read_pid()
        if pid is None:
            return ProcessInfo(pid=None, running=False, exit_code=exit_code)
        alive = self._pid_alive(pid)
        matches = alive and self._pid_matches_marker(pid, self._marker)
        if alive and matches:
            return ProcessInfo(pid=pid, running=True, exit_code=None)
        stale = True
        self._remove_pid_file()
        # If the tracked handle exited, reap it and report its real exit code.
        if self._handle is not None and exit_code is None:
            exit_code = self._handle.poll()
            if exit_code is None:
                try:
                    exit_code = self._handle.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    exit_code = None
        return ProcessInfo(pid=None, running=False, exit_code=exit_code, stale_pid=stale)

    def spawn(self, command: list[str], *, marker: str) -> subprocess.Popen[bytes]:
        self.ensure_runtime_dir()
        info = self.status()
        if info.running:
            raise TunnelAlreadyRunningError(f"Tunnel process is already running (pid {info.pid})")
        self._handle = None
        self._marker = marker
        try:
            log_handle = open(self.log_path, "ab", buffering=0)
        except OSError as exc:
            raise TunnelError("Unable to open tunnel log file") from exc
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        except OSError as exc:
            raise TunnelError("Unable to start tunnel process") from exc
        finally:
            log_handle.close()
        self._handle = process
        self.write_pid(process.pid)
        return process

    def poll(self) -> int | None:
        if self._handle is not None:
            return self._handle.poll()
        info = self.status()
        if info.running:
            return None
        return info.exit_code if info.exit_code is not None else -1

    def terminate(self, *, timeout: float | None = None) -> bool:
        timeout = self.stop_timeout if timeout is None else timeout
        pid = self.read_pid()
        if pid is None:
            self._reap_handle()
            return False
        alive = self._pid_alive(pid)
        matches = alive and self._pid_matches_marker(pid, self._marker)
        if not alive or not matches:
            self._remove_pid_file()
            self._reap_handle()
            return False
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            self._remove_pid_file()
            self._reap_handle()
            return False
        except OSError as exc:
            raise TunnelStopError("Unable to signal tunnel process") from exc
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._reap_handle() is not None or not self._pid_alive(pid):
                self._remove_pid_file()
                return True
            time.sleep(0.05)
        if self._pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError as exc:
                raise TunnelStopError("Unable to terminate tunnel process") from exc
            kill_deadline = time.monotonic() + 2.0
            while time.monotonic() < kill_deadline and self._pid_alive(pid):
                time.sleep(0.05)
            self._reap_handle()
        self._remove_pid_file()
        return True

    def _reap_handle(self) -> int | None:
        if self._handle is None:
            return None
        code = self._handle.poll()
        if code is None:
            try:
                code = self._handle.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                return None
        return code

    def read_log_tail(self, max_chars: int = 4000) -> str:
        try:
            text = self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        return text[-max_chars:]
