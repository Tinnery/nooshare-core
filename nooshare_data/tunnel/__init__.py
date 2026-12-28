"""Reusable stunnel tunnel lifecycle management."""

from .config import TunnelConfig
from .exceptions import (
    TunnelAlreadyRunningError,
    TunnelConfigurationError,
    TunnelError,
    TunnelPortInUseError,
    TunnelProcessExitedError,
    TunnelReadinessError,
    TunnelStopError,
)
from .manager import TunnelManager, TunnelStatus, check_tcp_readiness
from .process import ProcessInfo, ProcessManager

__all__ = [
    "ProcessInfo",
    "ProcessManager",
    "TunnelAlreadyRunningError",
    "TunnelConfig",
    "TunnelConfigurationError",
    "TunnelError",
    "TunnelManager",
    "TunnelPortInUseError",
    "TunnelProcessExitedError",
    "TunnelReadinessError",
    "TunnelStatus",
    "TunnelStopError",
    "check_tcp_readiness",
]
