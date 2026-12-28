"""Tunnel management exceptions."""

from __future__ import annotations


class TunnelError(Exception):
    """Base class for tunnel management failures."""


class TunnelConfigurationError(TunnelError):
    """Invalid tunnel configuration."""


class TunnelAlreadyRunningError(TunnelError):
    """A tunnel is already running for this runtime directory."""


class TunnelPortInUseError(TunnelError):
    """The configured local listener port is already occupied."""


class TunnelProcessExitedError(TunnelError):
    """The tunnel process exited unexpectedly."""

    def __init__(self, message: str, *, returncode: int | None = None, log_tail: str = ""):
        super().__init__(message)
        self.returncode = returncode
        self.log_tail = log_tail


class TunnelReadinessError(TunnelError):
    """The local tunnel listener did not become ready in time."""


class TunnelStopError(TunnelError):
    """The tunnel process could not be stopped."""
